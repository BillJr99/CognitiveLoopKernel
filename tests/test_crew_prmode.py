"""Tests for direct-PR ship mode (s10): open, poll and merge a pull request.

Every command goes through an injected :class:`FakeRunner`, so these tests use
no gh, no git push, no network and no model call. Task folders and worktree
paths are real directories under ``tmp_path`` only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from clk_harness.config import Paths
from clk_harness.orchestration.crew.modes import ShipPolicy
from clk_harness.orchestration.crew.prmode import (
    PR_BODY_FILE,
    PR_TITLE_FILE,
    CommandResult,
    PrStatus,
    _record_pr,
    merge_pr,
    open_pr,
    poll_pr,
)
from clk_harness.orchestration.crew.state import create_task, task_dir


class FakeRunner:
    """Record commands and return canned results; missing programs raise."""

    def __init__(
        self,
        *,
        missing: Sequence[str] = (),
        results: Optional[Dict[Tuple[str, ...], CommandResult]] = None,
    ) -> None:
        self.calls: List[Tuple[List[str], Optional[Path]]] = []
        self.missing = set(missing)
        self.results: Dict[Tuple[str, ...], CommandResult] = dict(results or {})
        self.results.setdefault(("git", "remote", "get-url", "origin"),
                                CommandResult(0, "https://github.com/acme/repo.git", ""))

    def __call__(self, argv: Sequence[str], cwd: Optional[Path] = None) -> CommandResult:
        args = [str(part) for part in argv]
        self.calls.append((args, None if cwd is None else Path(cwd)))
        if args[0] in self.missing:
            raise FileNotFoundError(args[0])
        return self.results.get(tuple(args), CommandResult(0, "", ""))

    def commands(self, program: str) -> List[List[str]]:
        return [args for args, _ in self.calls if args[0] == program]

    def subcommands(self, program: str, verb: str) -> List[List[str]]:
        """Every call to ``program`` whose argv names ``verb`` (``gh pr create`` or ``git push``)."""
        return [args for args, _ in self.calls if args[0] == program and verb in args[1:]]


def _paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path)


def _task(
    paths: Paths,
    tmp_path: Path,
    *,
    task_id: str = "slice1",
    title: str = "Add thing",
    branch: str = "clk/slice1",
    worktree: Optional[Path] = None,
) -> object:
    wt = worktree if worktree is not None else tmp_path / "wt" / task_id
    wt.mkdir(parents=True, exist_ok=True)
    return create_task(
        paths, task_id,
        title=title, shape="ship", mode="direct-pr", branch=branch,
        worktree=str(wt), profile="default",
    )


def test_open_pr_command_shape(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr", branch_prefix="clk/")
    url = "https://github.com/acme/repo/pull/7"
    title = "[crew] slice1: Add thing"
    body = "Crew slice `slice1` on `clk/slice1`."
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", "clk/slice1", "--title", title, "--body", body): CommandResult(
            0, url + "\n", ""
        ),
    })

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is True
    assert result.degraded is False
    assert result.url == url
    # The remote probe runs first, then the push; both run in the slice worktree.
    assert fake.commands("git") == [
        ["git", "remote", "get-url", "origin"],
        ["git", "push", "-u", "origin", "HEAD:clk/slice1"],
    ]
    assert fake.subcommands("gh", "create") == [
        ["gh", "pr", "create", "--head", "clk/slice1", "--title", title, "--body", body]
    ]
    assert fake.calls[0][1] == Path(task.worktree)
    assert fake.calls[-1][1] == Path(task.worktree)


def test_pr_manual_uses_crewmate_text(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path, task_id="slice2", title="Generated title")
    directory = task_dir(paths, "slice2")
    (directory / PR_TITLE_FILE).write_text("Crewmate title\n", encoding="utf-8")
    (directory / PR_BODY_FILE).write_text("Crewmate body\n", encoding="utf-8")
    policy = ShipPolicy(mode="direct-pr", pr_manual=True)
    url = "https://github.com/acme/repo/pull/8"
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", "clk/slice1", "--title", "Crewmate title",
         "--body", "Crewmate body"): CommandResult(0, url + "\n", ""),
    })

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is True
    create = fake.subcommands("gh", "create")
    assert len(create) == 1
    assert "Crewmate title" in create[0]
    assert "Crewmate body" in create[0]
    assert "Generated title" not in create[0]


def test_yolo_merges_only_when_green(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url, state="open")
    policy = ShipPolicy(mode="direct-pr", yolo=True)
    fake = FakeRunner()

    blocked = merge_pr(paths, task, PrStatus(state="OPEN", merge_state="BLOCKED"), runner=fake)
    assert blocked.ok is False
    assert "green" in blocked.reason
    assert fake.subcommands("gh", "merge") == []

    unstable = merge_pr(paths, task, PrStatus(state="OPEN", merge_state="UNSTABLE"), runner=fake)
    assert unstable.ok is False
    assert fake.subcommands("gh", "merge") == []

    closed = merge_pr(paths, task, PrStatus(state="CLOSED"), runner=fake)
    assert closed.ok is False
    assert fake.subcommands("gh", "merge") == []

    already = merge_pr(
        paths,
        task,
        PrStatus(state="MERGED", merged=True, available=True, target=url),
        runner=fake,
    )
    assert already.ok is True
    assert fake.subcommands("gh", "merge") == []

    fake.results[("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid")] = CommandResult(
        0, '{"state":"MERGED"}', ""
    )
    green = merge_pr(
        paths,
        task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url, head_oid="abc"),
        runner=fake,
    )
    assert green.ok is True
    assert green.reason == "merged"
    assert fake.subcommands("gh", "merge") == [["gh", "pr", "merge", url, "--merge", "--match-head-commit", "abc"]]
    assert policy.yolo is True


def test_poll_pr_binds_the_status_to_the_url_it_read(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url, state="open")
    fake = FakeRunner(results={
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN", "headRefOid": "abc"}), ""
        ),
    })

    status = poll_pr(paths, task, runner=fake)

    assert status.available is True
    assert status.target == url


def test_merge_pr_refuses_a_status_read_from_another_pr(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    recorded = "https://github.com/acme/repo/pull/7"
    other = "https://github.com/acme/repo/pull/8"
    _record_pr(paths, task, recorded, state="open")
    fake = FakeRunner()

    result = merge_pr(
        paths,
        task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=other),
        runner=fake,
    )

    assert result.ok is False
    assert "not" in result.reason and other in result.reason
    assert fake.subcommands("gh", "merge") == []


def test_merge_pr_refuses_an_unavailable_or_untargeted_status(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url, state="open")
    fake = FakeRunner()

    unavailable = merge_pr(
        paths, task, PrStatus(state="OPEN", merge_state="CLEAN"), runner=fake
    )
    assert unavailable.ok is False
    assert "target" in unavailable.reason
    assert fake.subcommands("gh", "merge") == []


def test_open_pr_rejects_an_empty_create_output(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr", branch_prefix="clk/")
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", "clk/slice1", "--title", "[crew] slice1: Add thing",
         "--body", "Crew slice `slice1` on `clk/slice1`."): CommandResult(0, "\n", ""),
    })

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is False
    assert result.degraded is False
    assert "no PR url" in result.reason
    meta = json.loads((task_dir(paths, "slice1") / "meta.json").read_text(encoding="utf-8"))
    assert not str(meta.get("pr_url") or "")


def test_no_gh_degrades_to_local_only(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr")
    fake = FakeRunner(missing=("gh",))

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is False
    assert result.degraded is True
    assert "gh" in result.reason.lower()
    assert fake.subcommands("gh", "create") == []
    assert fake.subcommands("git", "push") == []


def test_no_remote_degrades(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr")
    fake = FakeRunner(results={
        ("git", "remote", "get-url", "origin"): CommandResult(1, "", "no such remote"),
    })

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is False
    assert result.degraded is True
    assert "remote" in result.reason.lower()
    assert fake.subcommands("git", "push") == []
    assert fake.subcommands("gh", "create") == []


def test_poll_pr_reads_state_and_merge_status(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url)
    payload = json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN", "headRefOid": "abc"})
    fake = FakeRunner(results={
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(0, payload, ""),
    })

    status = poll_pr(paths, task, runner=fake)

    assert status.state == "OPEN"
    assert status.merge_state == "CLEAN"
    assert status.merged is False
    assert status.available is True
    assert fake.subcommands("gh", "view") == [["gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"]]

def test_open_pr_uses_explicit_branch_ref(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path, branch="feat/custom")
    policy = ShipPolicy(mode="direct-pr", branch_prefix="clk/")
    url = "https://github.com/acme/repo/pull/7"
    title = "[crew] slice1: Add thing"
    body = "Crew slice `slice1` on `feat/custom`."
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", "feat/custom", "--title", title, "--body", body): CommandResult(
            0, url + "\n", ""
        ),
    })

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is True
    assert fake.commands("git") == [
        ["git", "remote", "get-url", "origin"],
        ["git", "push", "-u", "origin", "HEAD:feat/custom"],
    ]
    assert fake.subcommands("gh", "create") == [
        ["gh", "pr", "create", "--head", "feat/custom", "--title", title, "--body", body],
    ]


def test_poll_and_merge_use_recorded_pr_url(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr")
    url = "https://github.com/acme/repo/pull/7"
    title = "[crew] slice1: Add thing"
    body = "Crew slice `slice1` on `clk/slice1`."
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", "clk/slice1", "--title", title, "--body", body): CommandResult(
            0, url + "\n", ""
        ),
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN", "headRefOid": "abc"}), ""
        ),
        ("gh", "pr", "merge", url, "--merge", "--match-head-commit", "abc"): CommandResult(0, "", ""),
    })

    opened = open_pr(paths, task, policy, runner=fake)
    assert opened.ok is True
    status = poll_pr(paths, task, runner=fake)
    assert status.state == "OPEN"
    fake.results[("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid")] = CommandResult(
        0, '{"state":"MERGED"}', ""
    )
    merged = merge_pr(paths, task, status, runner=fake)
    assert merged.ok is True
    view = ["gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"]
    assert fake.subcommands("gh", "view") == [view, view]
    assert fake.subcommands("gh", "merge") == [["gh", "pr", "merge", url, "--merge", "--match-head-commit", "abc"]]


def test_merge_pr_records_merged_state(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr")
    url = "https://github.com/acme/repo/pull/7"
    title = "[crew] slice1: Add thing"
    body = "Crew slice `slice1` on `clk/slice1`."
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", "clk/slice1", "--title", title, "--body", body): CommandResult(
            0, url + "\n", ""
        ),
        ("gh", "pr", "merge", url, "--merge", "--match-head-commit", "abc"): CommandResult(0, "", ""),
    })

    opened = open_pr(paths, task, policy, runner=fake)
    assert opened.ok is True
    fake.results[("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid")] = CommandResult(
        0, '{"state":"MERGED"}', ""
    )
    merged = merge_pr(
        paths,
        task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url, head_oid="abc"),
        runner=fake,
    )
    assert merged.ok is True
    meta = json.loads((task_dir(paths, "slice1") / "meta.json").read_text(encoding="utf-8"))
    assert meta["pr_url"] == url
    assert meta["pr_state"] == "merged"


def test_rejected_push_never_permits_local_merge(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    fake = FakeRunner(results={
        ("git", "push", "-u", "origin", "HEAD:clk/slice1"): CommandResult(1, "", "rejected"),
    })
    result = open_pr(paths, task, ShipPolicy(mode="direct-pr"), runner=fake)
    assert not result.ok and not result.degraded
    assert "rejected" in result.reason


def test_clean_status_without_head_cannot_merge(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.prmode import _record_pr

    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url)
    fake = FakeRunner()
    status = PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url)
    assert not merge_pr(paths, task, status, runner=fake).ok
    assert not fake.subcommands("gh", "merge")


def test_permission_error_is_not_a_missing_cli(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew import prmode

    def refuse(*args, **kwargs):
        raise PermissionError("access denied")

    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    monkeypatch.setattr(prmode.subprocess, "run", refuse)
    result = open_pr(paths, task, ShipPolicy(mode="direct-pr"))
    assert not result.ok and not result.degraded


def test_abandoned_merge_intent_allows_retry_only_after_live_check(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.state import create_task, task_dir

    paths = Paths(tmp_path)
    task = create_task(paths, "retry", title="Retry", worktree=str(tmp_path))
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url)
    path = task_dir(paths, task.id) / "meta.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "pr_merge_requested": "abc"}))
    calls = []

    def run(argv, cwd=None):
        if argv[0] == "git":
            return CommandResult(0, "github.com:acme/repo.git", "")
        calls.append(argv[2])
        if argv[1] == "api":
            assert argv[argv.index("--hostname") + 1] == "github.com"
            pr = {"id": "node", "headRefOid": "abc", "state": "OPEN",
                  "isInMergeQueue": len(calls) == 1, "autoMergeRequest": None}
            return CommandResult(0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), "")
        return CommandResult(0, '{"state":"MERGED"}', "")

    status = PrStatus(state="OPEN", available=True, merge_state="CLEAN", target=url, head_oid="abc")
    assert not merge_pr(paths, task, status, runner=run).ok
    assert merge_pr(paths, task, status, runner=run).ok
    assert calls == ["graphql", "graphql", "merge", "view"]


def test_withdraw_on_recorded_enterprise_host(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew import prmode

    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://git.example.org/acme/repo/pull/7"
    calls = []

    def run(argv, cwd=None):
        if argv[:2] == ["git", "remote"]:
            return CommandResult(0, "ssh://git.example.org/acme/repo.git", "")
        if argv[1] != "api":
            return CommandResult(0, url, "")
        calls.append(argv)
        assert argv[argv.index("--hostname") + 1] == "git.example.org"
        pr = {"id": "node", "state": "OPEN", "isInMergeQueue": len(calls) == 1, "autoMergeRequest": None}
        return CommandResult(0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), "")

    monkeypatch.setattr(prmode, "run_command", run)
    assert open_pr(paths, task, ShipPolicy(mode="direct-pr"), runner=run).url == url
    assert prmode.withdraw_merge(paths, task) == "clear"
    assert len(calls) == 3 and any("dequeuePullRequest" in arg for arg in calls[1])


def test_mismatched_pr_host_refused_at_creation_and_on_restart(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew import prmode

    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://other.example.org/acme/repo/pull/7"
    calls = []

    def run(argv, cwd=None):
        assert argv[1] != "api"
        calls.append(argv)
        return CommandResult(0, "github-work:acme/repo.git" if argv[0] == "git" else url, "")

    monkeypatch.setattr(prmode, "run_command", run)
    for _ in range(2):
        result = open_pr(paths, task, ShipPolicy(mode="direct-pr"), runner=run)
        assert not result.ok and not result.degraded
        assert prmode._recorded_pr_url(paths, task) == url
        assert result.url == url and url in result.reason
    assert sum(args[1] == "push" for args in calls) == 1
    assert sum(args[:3] == ["gh", "pr", "create"] for args in calls) == 1
    status = PrStatus(state="OPEN", available=True, merge_state="CLEAN", target=url, head_oid="abc")
    assert not merge_pr(paths, task, status, runner=run).ok
    assert not any(args[:3] == ["gh", "pr", "merge"] for args in calls)
    assert prmode.withdraw_merge(paths, task) == "unknown"


def test_open_reuses_recorded_pr_without_push_or_create(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url)
    fake = FakeRunner()
    result = open_pr(paths, task, ShipPolicy(mode="direct-pr"), runner=fake)
    assert result.ok and result.url == url
    assert not fake.subcommands("git", "push")
    assert not fake.subcommands("gh", "create")


def test_poll_pr_requires_recorded_url(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    # meta.json has no pr_url; there is no recorded PR to inspect.
    fake = FakeRunner(results={
        ("gh", "pr", "view", "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', ""
        ),
    })

    status = poll_pr(paths, task, runner=fake)

    assert status.available is False
    assert fake.subcommands("gh", "view") == []


def test_poll_pr_uses_explicit_target(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/9"
    fake = FakeRunner(results={
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', ""
        ),
    })

    status = poll_pr(paths, task, target=url, runner=fake)

    assert status.available is True
    assert status.state == "OPEN"
    assert fake.subcommands("gh", "view") == [
        ["gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"]
    ]


def test_merge_pr_requires_target(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    fake = FakeRunner()

    result = merge_pr(paths, task, PrStatus(state="OPEN", merge_state="CLEAN"), runner=fake)

    assert result.ok is False
    assert "url" in result.reason.lower()
    assert fake.subcommands("gh", "merge") == []


def test_merge_pr_uses_explicit_target(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/9"
    fake = FakeRunner(results={
        ("gh", "pr", "merge", url, "--merge", "--match-head-commit", "abc"): CommandResult(0, "", ""),
    })

    fake.results[("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid")] = CommandResult(
        0, '{"state":"MERGED"}', ""
    )
    result = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url, head_oid="abc"),
        target=url, runner=fake,
    )

    assert result.ok is True
    assert fake.subcommands("gh", "merge") == [["gh", "pr", "merge", url, "--merge", "--match-head-commit", "abc"]]


def test_an_unbound_clean_status_issues_no_merge(tmp_path: Path) -> None:
    """A status that was never read must not authorize merging the recorded PR."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url, state="open")
    fake = FakeRunner()

    result = merge_pr(paths, task, PrStatus(state="OPEN", merge_state="CLEAN"), runner=fake)

    assert result.ok is False
    assert "target" in result.reason
    assert fake.subcommands("gh", "merge") == []
    meta = json.loads((task_dir(paths, task.id) / "meta.json").read_text(encoding="utf-8"))
    assert meta["pr_state"] == "open"


def test_a_clean_status_for_one_pr_cannot_authorize_merging_another(tmp_path: Path) -> None:
    """Poll 9, then try to merge 7 with that status: refused, and 7 is not touched."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    seven = "https://github.com/acme/repo/pull/7"
    nine = "https://github.com/acme/repo/pull/9"
    fake = FakeRunner(results={
        ("gh", "pr", "view", nine, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), ""
        ),
        ("gh", "pr", "merge", seven, "--merge"): CommandResult(0, "", ""),
    })
    status = poll_pr(paths, task, runner=fake, target=nine)
    assert status.target == nine
    merged = merge_pr(paths, task, status, runner=fake, target=seven)
    assert merged.ok is False
    assert "refusing to merge" in merged.reason
    assert fake.commands("gh") == [] or all("merge" not in c for c in fake.commands("gh"))


def test_the_recorded_merged_state_names_the_inspected_pr(tmp_path: Path) -> None:
    """An already-merged PR recorded under 9 is not rewritten as merged for 7."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    seven = "https://github.com/acme/repo/pull/7"
    nine = "https://github.com/acme/repo/pull/9"
    fake = FakeRunner(results={
        ("gh", "pr", "view", nine, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, json.dumps({"state": "MERGED", "mergeStateStatus": "CLEAN"}), ""
        ),
    })
    status = poll_pr(paths, task, runner=fake, target=nine)
    result = merge_pr(paths, task, status, runner=fake, target=seven)
    assert result.ok is False
    assert "refusing to merge" in result.reason
    meta = json.loads((task_dir(paths, task.id) / "meta.json").read_text(encoding="utf-8"))
    assert meta.get("pr_url", "") != nine
    assert meta.get("pr_state") != "merged"


def test_runner_stays_positional(tmp_path: Path) -> None:
    """The pre-fix call shapes `poll_pr(p, t, fake)` still reach the injected runner."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url, state="open")
    fake = FakeRunner(results={
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), ""
        ),
    })
    status = poll_pr(paths, task, fake)
    assert status.available is True
    assert fake.subcommands("gh", "view") == [["gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"]]
    # The same positional shape works for merge.
    fake.results[("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid")] = CommandResult(
        0, '{"state":"MERGED"}', ""
    )
    merged = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url, head_oid="abc"),
        fake,
    )
    assert merged.ok is True
    assert merged.reason == "merged"


def test_open_pr_with_empty_output_records_nothing(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr")
    fake = FakeRunner(results={
        ("git", "push", "-u", "origin", task.branch): CommandResult(0, "", ""),
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): CommandResult(0, task.branch + "\n", ""),
        ("git", "rev-list", "--left-right", "--count", f"origin/{task.branch}...HEAD"): CommandResult(
            0, "0\t1\n", ""
        ),
        ("gh", "pr", "create", "--head", task.branch, "--title", "[crew] slice1: Add thing",
         "--body", "Crew slice `slice1` on `clk/slice1`."): CommandResult(0, "", ""),
    })
    result = open_pr(paths, task, policy, runner=fake)
    assert result.ok is False
    assert result.degraded is False
    assert "no PR url" in result.reason
    meta = json.loads((task_dir(paths, task.id) / "meta.json").read_text(encoding="utf-8"))
    assert "pr_url" not in meta and "pr_state" not in meta


def test_poll_and_merge_run_from_the_repo_root(tmp_path: Path) -> None:
    """gh runs from the repo root, so a removed slice worktree cannot break the poll."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    url = "https://github.com/acme/repo/pull/7"
    _record_pr(paths, task, url, state="open")
    fake = FakeRunner(results={
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), ""
        ),
    })

    status = poll_pr(paths, task, runner=fake)
    assert status.available is True
    assert fake.calls[-1][0][:3] == ["gh", "pr", "view"]
    assert fake.calls[-1][1] == paths.root

    fake.results[("gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid")] = CommandResult(
        0, '{"state":"MERGED"}', ""
    )
    merged = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url, head_oid="abc"),
        runner=fake,
    )
    assert merged.ok is True
    assert fake.calls[-2][0][:3] == ["gh", "pr", "merge"]
    assert fake.calls[-2][1] == paths.root
    assert fake.calls[-1][0][:3] == ["gh", "pr", "view"]
    assert fake.calls[-1][1] == paths.root


def test_merged_status_without_a_target_is_not_recorded(tmp_path: Path) -> None:
    """A merged status that names no PR must not authorize recording one as merged."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    _record_pr(paths, task, "https://github.com/acme/repo/pull/7", state="open")

    result = merge_pr(paths, task, PrStatus(state="MERGED", merged=True), runner=FakeRunner())

    assert result.ok is False
    assert "target" in result.reason
    meta = json.loads((task_dir(paths, task.id) / "meta.json").read_text(encoding="utf-8"))
    assert meta.get("pr_state") == "open"


def test_a_failed_pr_create_stops_shipping(tmp_path: Path) -> None:
    """A push that succeeded but a PR that failed must not leave the slice unresolved."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    policy = ShipPolicy(mode="direct-pr")
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", task.branch, "--title", "[crew] slice1: Add thing",
         "--body", "Crew slice `slice1` on `clk/slice1`."): CommandResult(1, "", "gh: no repository"),
    })

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is False
    assert result.degraded is False
    assert "create" in result.reason.lower()


def test_an_unreadable_override_is_reported(tmp_path: Path) -> None:
    """A PR_TITLE.md that exists but cannot be read writes a status line."""
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    directory = task_dir(paths, "slice1")
    (directory / PR_TITLE_FILE).mkdir()
    policy = ShipPolicy(mode="direct-pr", pr_manual=True)
    url = "https://github.com/acme/repo/pull/9"
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", task.branch, "--title", "[crew] slice1: Add thing",
         "--body", "Crew slice `slice1` on `clk/slice1`."): CommandResult(0, url + "\n", ""),
    })

    result = open_pr(paths, task, policy, runner=fake)

    assert result.ok is True
    log = (paths.state / "crew" / "slice1" / "status.log").read_text(encoding="utf-8")
    assert "PR_TEXT_FALLBACK" in log

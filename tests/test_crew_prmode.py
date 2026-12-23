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
    url = "https://github.com/acme/repo/pull/9"
    fake = FakeRunner(results={
        ("gh", "pr", "create", "--head", task.branch, "--title", "Crewmate title",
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

    already = merge_pr(paths, task, PrStatus(state="MERGED", merged=True), runner=fake)
    assert already.ok is True
    assert fake.subcommands("gh", "merge") == []

    (task_dir(paths, "slice1") / "meta.json").write_text(
        '{"id":"slice1","pr_url":"https://github.com/acme/repo/pull/7","pr_state":"open"}',
        encoding="utf-8",
    )
    green = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True,
                 target="https://github.com/acme/repo/pull/7"),
        runner=fake,
    )
    assert green.ok is True
    assert green.reason == "merged"
    assert fake.subcommands("gh", "merge") == [
        ["gh", "pr", "merge", "https://github.com/acme/repo/pull/7", "--merge"]
    ]
    assert policy.yolo is True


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
    (task_dir(paths, "slice1") / "meta.json").write_text(
        json.dumps({"id": "slice1", "pr_url": url, "pr_state": "open"}),
        encoding="utf-8",
    )
    payload = json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"})
    fake = FakeRunner(results={
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus"): CommandResult(0, payload, ""),
    })

    status = poll_pr(paths, task, runner=fake)

    assert status.state == "OPEN"
    assert status.merge_state == "CLEAN"
    assert status.merged is False
    assert status.available is True
    assert fake.subcommands("gh", "view") == [["gh", "pr", "view", url, "--json", "state,mergeStateStatus"]]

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
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), ""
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
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), ""
        ),
        ("gh", "pr", "merge", url, "--merge"): CommandResult(0, "", ""),
    })

    opened = open_pr(paths, task, policy, runner=fake)
    assert opened.ok is True
    status = poll_pr(paths, task, runner=fake, target=url)
    assert status.state == "OPEN"
    merged = merge_pr(paths, task, status, runner=fake)
    assert merged.ok is True
    assert fake.subcommands("gh", "view") == [["gh", "pr", "view", url, "--json", "state,mergeStateStatus"]]
    assert fake.subcommands("gh", "merge") == [["gh", "pr", "merge", url, "--merge"]]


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
        ("gh", "pr", "merge", url, "--merge"): CommandResult(0, "", ""),
    })

    opened = open_pr(paths, task, policy, runner=fake)
    assert opened.ok is True
    merged = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url),
        runner=fake,
    )
    assert merged.ok is True
    meta = json.loads((task_dir(paths, "slice1") / "meta.json").read_text(encoding="utf-8"))
    assert meta["pr_url"] == url
    assert meta["pr_state"] == "merged"


def test_poll_pr_requires_recorded_url(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    # meta.json has no pr_url; there is no recorded PR to inspect.
    fake = FakeRunner(results={
        ("gh", "pr", "view", "--json", "state,mergeStateStatus"): CommandResult(
            0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', ""
        ),
    })

    status = poll_pr(paths, task, runner=fake)

    assert status.available is False
    assert fake.subcommands("gh", "view") == []


def test_poll_pr_uses_explicit_target(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths, tmp_path)
    fake = FakeRunner(results={
        ("gh", "pr", "view", "https://github.com/acme/repo/pull/9", "--json", "state,mergeStateStatus"): CommandResult(
            0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', ""
        ),
    })

    status = poll_pr(paths, task, target="https://github.com/acme/repo/pull/9", runner=fake)

    assert status.available is True
    assert status.state == "OPEN"
    assert fake.subcommands("gh", "view") == [
        ["gh", "pr", "view", "https://github.com/acme/repo/pull/9", "--json", "state,mergeStateStatus"]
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
        ("gh", "pr", "merge", url, "--merge"): CommandResult(0, "", ""),
    })

    result = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url),
        target=url, runner=fake,
    )

    assert result.ok is True
    assert fake.subcommands("gh", "merge") == [["gh", "pr", "merge", url, "--merge"]]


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
        ("gh", "pr", "view", nine, "--json", "state,mergeStateStatus"): CommandResult(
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
        ("gh", "pr", "view", nine, "--json", "state,mergeStateStatus"): CommandResult(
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
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), ""
        ),
    })
    status = poll_pr(paths, task, fake)
    assert status.available is True
    assert fake.subcommands("gh", "view") == [["gh", "pr", "view", url, "--json", "state,mergeStateStatus"]]
    # The same positional shape works for merge.
    merged = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url),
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
    assert result.degraded is True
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
        ("gh", "pr", "view", url, "--json", "state,mergeStateStatus"): CommandResult(
            0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), ""
        ),
    })

    status = poll_pr(paths, task, runner=fake)
    assert status.available is True
    assert fake.calls[-1][0][:3] == ["gh", "pr", "view"]
    assert fake.calls[-1][1] == paths.root

    merged = merge_pr(
        paths, task,
        PrStatus(state="OPEN", merge_state="CLEAN", available=True, target=url),
        runner=fake,
    )
    assert merged.ok is True
    assert fake.calls[-1][0][:3] == ["gh", "pr", "merge"]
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


def test_a_failed_pr_create_degrades_to_local_only(tmp_path: Path) -> None:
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
    assert result.degraded is True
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

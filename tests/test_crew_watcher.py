"""Tests for the zero-token crew watcher (s11).

Pure filesystem and fake clock; no git, tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Optional

from clk_harness.config import Paths
from clk_harness.orchestration.crew import markers
from clk_harness.orchestration.crew.state import create_task, load_task
from clk_harness.orchestration.crew.watcher import Watcher


def _wake_path(paths: Paths) -> Path:
    return paths.state / "crew" / "wake_queue.jsonl"


def _triage_path(paths: Paths) -> Path:
    return paths.state / "crew" / "watch_triage.log"


def _read_wakes(paths: Paths) -> list:
    path = _wake_path(paths)
    if not path.is_file():
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    import json

    return [json.loads(line) for line in lines]


def test_done_marker_emits_one_wake_only(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="done task")
    markers.write_marker(paths, "t1", "DONE", "finished")
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 100.0)
    watcher.tick()
    watcher.tick()
    wakes = _read_wakes(paths)
    assert len(wakes) == 1
    assert wakes[0]["task_id"] == "t1"
    assert wakes[0]["kind"] == "done"


def test_dead_backend_emits_dead_wake(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="dead task")
    watcher = Watcher(paths, alive_fn=lambda task: False, now=lambda: 100.0)
    watcher.tick()
    wakes = _read_wakes(paths)
    assert len(wakes) == 1
    assert wakes[0]["kind"] == "dead"


def test_stale_after_heartbeat_gap(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="stale task")
    hb = markers.heartbeat(paths, "t1")
    os.utime(hb, (100.0, 100.0))
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 200.0, heartbeat_s=10.0)
    watcher.tick()
    wakes = _read_wakes(paths)
    assert len(wakes) == 1
    assert wakes[0]["kind"] == "stale"


def test_benign_tick_logs_triage_not_wake(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="running task")
    hb = markers.heartbeat(paths, "t1")
    os.utime(hb, (100.0, 100.0))
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 101.0, heartbeat_s=10.0)
    watcher.tick()
    assert _read_wakes(paths) == []
    assert _triage_path(paths).is_file()
    assert _triage_path(paths).read_text(encoding="utf-8").strip()
    assert watcher._classified_counts["running"] == 1


def test_watcher_makes_no_provider_call(tmp_path: Path, monkeypatch) -> None:
    import socket
    import subprocess

    import clk_harness.providers as providers

    calls = []
    monkeypatch.setattr(
        providers, "available_providers", lambda *a, **k: calls.append("called") or []
    )
    monkeypatch.setattr(socket, "socket", lambda *a, **k: calls.append("socket"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append("subprocess"))
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="benign")
    markers.heartbeat(paths, "t1")
    os.utime(markers._marker_path(paths, "t1", "HEARTBEAT"), (100.0, 100.0))
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 101.0, heartbeat_s=10.0)
    watcher.tick()
    assert calls == []


def test_start_reconciles(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "dead", title="dead")
    watcher = Watcher(paths, alive_fn=lambda task: False, now=lambda: 100.0)
    stop = threading.Event()
    stop.set()
    watcher.run(stop)
    assert load_task(paths, "dead").status == "dead"
    log = (paths.state / "crew" / "dead" / "status.log").read_text(encoding="utf-8")
    assert "DEAD" in log


def test_the_runner_wait_does_not_swallow_actionable_wakes(tmp_path: Path) -> None:
    """A blocked wake must survive the runner's done-only drain."""
    import json as _json

    from clk_harness.orchestration.crew.watcher import drain_wakes, wake_queue_path

    paths = Paths(tmp_path)
    queue = wake_queue_path(paths)
    queue.parent.mkdir(parents=True, exist_ok=True)
    line = _json.dumps({"task_id": "t1", "kind": "blocked", "reason": "r"}) + "\n"
    queue.write_text(line, encoding="utf-8")

    wakes = drain_wakes(paths, task_id="t1", kind="done", timeout=0)
    assert wakes == []
    remaining = _read_wakes(paths)
    assert [item["kind"] for item in remaining] == ["blocked"]

def test_drain_done_filter_keeps_actionable_events(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.watcher import drain_wakes

    paths = Paths(tmp_path)
    create_task(paths, "t1", title="blocked task")
    markers.write_marker(paths, "t1", "BLOCKED", "needs help")
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 100.0)
    watcher.tick()
    assert drain_wakes(paths, task_id="t1", kind="done") == []
    assert len(_read_wakes(paths)) == 1
    drained = drain_wakes(paths)
    assert [item["kind"] for item in drained] == ["blocked"]
    assert _read_wakes(paths) == []

def test_pr_opened_task_polled_on_tick(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    create_task(paths, "t1", title="pr task", worktree=str(tmp_path / "wt"))
    (tmp_path / "wt").mkdir()
    (paths.state / "crew" / "t1" / "meta.json").write_text(
        '{"id":"t1","pr_url":"https://github.com/acme/repo/pull/7","pr_state":"open"}',
        encoding="utf-8",
    )
    append_status(paths, "t1", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    calls = []

    def runner(argv, cwd=None):
        calls.append(list(argv))
        if argv[:2] == ["git", "remote"]:
            return CommandResult(0, "https://github.com/acme/repo.git", "")
        if argv[:3] == ["gh", "pr", "view"]:
            if any(call[2] == "merge" for call in calls):
                return CommandResult(0, '{"state":"MERGED"}', "")
            return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN","headRefOid":"abc"}', "")
        if argv[:3] == ["gh", "pr", "merge"]:
            return CommandResult(0, "", "")
        return CommandResult(0, "", "")

    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 100.0, pr_runner=runner, pr_yolo=True)
    watcher.tick()

    assert any(cmd[:3] == ["gh", "pr", "view"] for cmd in calls)
    assert any(cmd[:3] == ["gh", "pr", "merge"] for cmd in calls)
    log = (paths.state / "crew" / "t1" / "status.log").read_text(encoding="utf-8")
    assert "PR_MERGED" in log


def _pr_watcher(paths: Paths, runner, *, now: float = 100.0, yolo: bool = False) -> Watcher:
    return Watcher(paths, alive_fn=lambda task: True, now=lambda: now, pr_runner=runner, pr_yolo=yolo)


def _record_pr(paths: Paths, task_id: str, url: str, *, state: str = "open", pr_yolo: Optional[bool] = None) -> None:
    meta_path = paths.state / "crew" / task_id / "meta.json"
    raw = json.loads(meta_path.read_text(encoding="utf-8"))
    raw["pr_url"] = url
    raw["pr_state"] = state
    if pr_yolo is not None:
        raw["pr_yolo"] = pr_yolo
    meta_path.write_text(json.dumps(raw), encoding="utf-8")


def test_watcher_persists_effective_policy_across_pending_to_clean(tmp_path: Path) -> None:
    """A task's own yolo policy drives the merge, not a global watcher flag."""
    import json

    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status, create_task

    paths = Paths(tmp_path)
    auto_wt = tmp_path / "wt-auto"
    create_task(
        paths,
        "auto",
        title="auto merge",
        shape="ship",
        mode="direct-pr+yolo",
        branch="clk/auto",
        worktree=str(auto_wt),
    )
    auto_wt.mkdir()
    _record_pr(paths, "auto", "https://github.com/acme/repo/pull/7")
    append_status(paths, "auto", "PR_OPENED", "https://github.com/acme/repo/pull/7")

    views = {"n": 0}

    def runner(argv, cwd=None):
        if argv[:2] == ["git", "remote"]:
            return CommandResult(0, "https://github.com/acme/repo.git", "")
        args = list(argv)
        if args[:3] == ["gh", "pr", "view"]:
            views["n"] += 1
            if views["n"] == 3:
                return CommandResult(0, '{"state":"MERGED"}', "")
            merge_state = "BLOCKED" if views["n"] == 1 else "CLEAN"
            payload = {"state": "OPEN", "mergeStateStatus": merge_state, "headRefOid": "abc"}
            return CommandResult(0, json.dumps(payload), "")
        if args[:3] == ["gh", "pr", "merge"]:
            return CommandResult(0, "", "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner)
    watcher.tick()
    assert "PR_MERGED" not in (paths.state / "crew" / "auto" / "status.log").read_text(encoding="utf-8")
    watcher.tick()
    assert "PR_MERGED" in (paths.state / "crew" / "auto" / "status.log").read_text(encoding="utf-8")


def test_watcher_manual_pr_never_merges(tmp_path: Path) -> None:
    """A manual task's policy is not overridden by the watcher default."""
    import json

    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status, create_task

    paths = Paths(tmp_path)
    manual_wt = tmp_path / "wt-manual"
    create_task(
        paths,
        "manual",
        title="manual merge",
        shape="ship",
        mode="direct-pr",
        branch="clk/manual",
        worktree=str(manual_wt),
    )
    manual_wt.mkdir()
    _record_pr(paths, "manual", "https://github.com/acme/repo/pull/8")
    append_status(paths, "manual", "PR_OPENED", "https://github.com/acme/repo/pull/8")

    def runner(argv, cwd=None):
        args = list(argv)
        if args[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN"}), "")
        if args[:3] == ["gh", "pr", "merge"]:
            return CommandResult(0, "", "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=True)
    watcher.tick()
    log = (paths.state / "crew" / "manual" / "status.log").read_text(encoding="utf-8")
    assert "PR_MERGED" not in log
    assert "PR_OPENED" in log


def test_watcher_cleanup_uses_injected_runner(tmp_path: Path) -> None:
    """Merged cleanup goes through the injected runner, never subprocess."""
    import json

    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status, create_task

    paths = Paths(tmp_path)
    wt = tmp_path / "wt-cleanup"
    wt.mkdir()
    create_task(paths, "clean", title="cleanup", shape="ship", mode="direct-pr", branch="clk/clean", worktree=str(wt))
    _record_pr(paths, "clean", "https://github.com/acme/repo/pull/9", pr_yolo=True)
    append_status(paths, "clean", "PR_OPENED", "https://github.com/acme/repo/pull/9")
    calls = []

    def runner(argv, cwd=None):
        if argv[:2] == ["git", "remote"]:
            return CommandResult(0, "https://github.com/acme/repo.git", "")
        args = list(argv)
        calls.append(args)
        if args[:3] == ["gh", "pr", "view"]:
            if any(call[:3] == ["gh", "pr", "merge"] for call in calls):
                return CommandResult(0, '{"state":"MERGED"}', "")
            return CommandResult(0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN", "headRefOid": "abc"}), "")
        if args[:3] == ["gh", "pr", "merge"]:
            return CommandResult(0, "", "")
        if args[:2] == ["git", "worktree"]:
            return CommandResult(0, "", "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=True)
    watcher.tick()
    assert ["git", "worktree", "remove", str(wt)] in calls


def test_crew_block_policy_governs_a_task_without_its_own_mode(tmp_path: Path) -> None:
    """A project-level ship_mode/direct-pr in the crew block must be honored."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    create_task(paths, "t1", title="plain task", worktree=str(tmp_path / "wt"))
    (tmp_path / "wt").mkdir()
    (paths.state / "crew" / "t1" / "meta.json").write_text(
        '{"id":"t1","pr_url":"https://github.com/acme/repo/pull/7","pr_state":"open"}',
        encoding="utf-8",
    )
    append_status(paths, "t1", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    calls = []

    def runner(argv, cwd=None):
        if argv[:2] == ["git", "remote"]:
            return CommandResult(0, "https://github.com/acme/repo.git", "")
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN","headRefOid":"abc"}', "")
        return CommandResult(0, "", "")

    watcher = Watcher(
        paths,
        alive_fn=lambda task: True,
        now=lambda: 100.0,
        pr_runner=runner,
        pr_yolo=False,
        config={"crew": {"ship_mode": "direct-pr", "yolo": True}},
    )
    watcher.tick()

    assert any(cmd[:3] == ["gh", "pr", "merge"] for cmd in calls)


def test_manual_pr_is_reported_once(tmp_path: Path) -> None:
    """A manual PR stays under observation with one report."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "manual", title="manual", shape="ship", mode="direct-pr",
        branch="clk/manual", worktree=str(wt),
    )
    _record_pr(paths, "manual", "https://github.com/acme/repo/pull/8")
    append_status(paths, "manual", "PR_OPENED", "https://github.com/acme/repo/pull/8")
    calls = []

    def runner(argv, cwd=None):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=True)
    watcher.tick()
    watcher.tick()

    views = [cmd for cmd in calls if cmd[:3] == ["gh", "pr", "view"]]
    assert len(views) == 2
    log = (paths.state / "crew" / "manual" / "status.log").read_text(encoding="utf-8")
    assert log.count("PR_POLLED") == 1
    assert "PR_MERGED" not in log


def test_poll_without_a_recorded_url_stops(tmp_path: Path) -> None:
    """A PR_WAITING task whose url vanished is reported once, not polled forever."""
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "lost", title="lost", shape="ship", mode="direct-pr+yolo",
        branch="clk/lost", worktree=str(wt),
    )
    append_status(paths, "lost", "PR_WAITING", "waiting")
    calls = []

    def runner(argv, cwd=None):
        calls.append(list(argv))
        return None

    watcher = _pr_watcher(paths, runner)
    watcher.tick()
    watcher.tick()

    assert calls == []
    log = (paths.state / "crew" / "lost" / "status.log").read_text(encoding="utf-8")
    assert "PR_LOST" in log


def test_dead_task_pr_is_not_polled(tmp_path: Path) -> None:
    """A dead backend's PR is not polled on every tick."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "dead", title="dead", shape="ship", mode="direct-pr",
        branch="clk/dead", worktree=str(wt),
    )
    _record_pr(paths, "dead", "https://github.com/acme/repo/pull/9")
    append_status(paths, "dead", "PR_OPENED", "https://github.com/acme/repo/pull/9")
    calls = []

    def runner(argv, cwd=None):
        calls.append(list(argv))
        return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', "")

    alive = {"ok": True}
    watcher = Watcher(paths, alive_fn=lambda task: alive["ok"], now=lambda: 100.0, pr_runner=runner, pr_yolo=False)
    watcher.start()
    alive["ok"] = False
    watcher.tick()

    assert calls == []


def test_watcher_rejects_a_stale_status_when_a_replacement_pr_appears(tmp_path: Path) -> None:
    """A replacement PR written during the poll must not authorize merging the old one."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "t1", title="stale", shape="ship", mode="direct-pr",
        branch="clk/t1", worktree=str(wt),
    )
    _record_pr(paths, "t1", "https://github.com/acme/repo/pull/7", pr_yolo=False)
    append_status(paths, "t1", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    calls = []

    def runner(argv, cwd=None):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"]:
            # The replacement PR appears while the old PR is being inspected.
            _record_pr(paths, "t1", "https://github.com/acme/repo/pull/9", pr_yolo=True)
            return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=False)
    watcher.tick()

    assert not any(cmd[:3] == ["gh", "pr", "merge"] for cmd in calls)
    log = (paths.state / "crew" / "t1" / "status.log").read_text(encoding="utf-8")
    assert "PR_MERGED" not in log
    meta = json.loads((paths.state / "crew" / "t1" / "meta.json").read_text(encoding="utf-8"))
    assert meta["pr_url"] == "https://github.com/acme/repo/pull/9"
    assert meta["pr_state"] == "open"


def test_watcher_rejects_a_stale_merged_status_when_a_replacement_pr_appears(tmp_path: Path) -> None:
    """A replacement PR must not let an old PR's merged report overwrite the new url."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "t1", title="stale merged", shape="ship", mode="direct-pr",
        branch="clk/t1", worktree=str(wt),
    )
    _record_pr(paths, "t1", "https://github.com/acme/repo/pull/7", pr_yolo=False)
    append_status(paths, "t1", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    calls = []

    def runner(argv, cwd=None):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"]:
            _record_pr(paths, "t1", "https://github.com/acme/repo/pull/9", pr_yolo=False)
            return CommandResult(0, '{"state":"MERGED","mergeStateStatus":"CLEAN"}', "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=False)
    watcher.tick()

    assert not any(cmd[:3] == ["gh", "pr", "merge"] for cmd in calls)
    log = (paths.state / "crew" / "t1" / "status.log").read_text(encoding="utf-8")
    assert "PR_MERGED" not in log
    meta = json.loads((paths.state / "crew" / "t1" / "meta.json").read_text(encoding="utf-8"))
    assert meta["pr_url"] == "https://github.com/acme/repo/pull/9"
    assert meta["pr_state"] == "open"


def test_watcher_retries_a_failed_poll_and_keeps_the_manual_report(tmp_path: Path) -> None:
    """A failed view is retryable; PR_POLLED is reserved for an actual report."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "t1", title="manual", shape="ship", mode="direct-pr",
        branch="clk/t1", worktree=str(wt),
    )
    _record_pr(paths, "t1", "https://github.com/acme/repo/pull/7", pr_yolo=False)
    append_status(paths, "t1", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    views = {"n": 0}

    def runner(argv, cwd=None):
        if argv[:3] == ["gh", "pr", "view"]:
            views["n"] += 1
            if views["n"] == 1:
                return CommandResult(1, "", "gh: not found")
            return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN"}', "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=False)
    watcher.tick()
    assert views["n"] == 1
    log = (paths.state / "crew" / "t1" / "status.log").read_text(encoding="utf-8")
    assert "PR_POLLED" not in log

    watcher.tick()
    assert views["n"] == 2
    log = (paths.state / "crew" / "t1" / "status.log").read_text(encoding="utf-8")
    assert log.count("PR_POLLED") == 1
    assert "state=OPEN merge_state=CLEAN" in log


def test_a_closed_pr_is_terminal(tmp_path: Path) -> None:
    """A PR closed without merging stops being polled instead of waiting forever."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "closed", title="closed", shape="ship", mode="direct-pr+yolo",
        branch="clk/closed", worktree=str(wt),
    )
    _record_pr(paths, "closed", "https://github.com/acme/repo/pull/7", pr_yolo=True)
    append_status(paths, "closed", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    views = {"n": 0}

    def runner(argv, cwd=None):
        if argv[:3] == ["gh", "pr", "view"]:
            views["n"] += 1
            return CommandResult(0, '{"state":"CLOSED","mergeStateStatus":"BLOCKED"}', "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=True)
    watcher.tick()
    watcher.tick()

    log = (paths.state / "crew" / "closed" / "status.log").read_text(encoding="utf-8")
    assert "PR_LOST" in log
    assert views["n"] == 1


def test_a_waiting_pr_writes_its_status_once(tmp_path: Path) -> None:
    """A red PR is still polled, but its status line is not appended every tick."""
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "wait", title="wait", shape="ship", mode="direct-pr+yolo",
        branch="clk/wait", worktree=str(wt),
    )
    _record_pr(paths, "wait", "https://github.com/acme/repo/pull/7", pr_yolo=True)
    append_status(paths, "wait", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    views = {"n": 0}

    def runner(argv, cwd=None):
        if argv[:3] == ["gh", "pr", "view"]:
            views["n"] += 1
            return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"BLOCKED"}', "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=True)
    watcher.tick()
    watcher.tick()

    log = (paths.state / "crew" / "wait" / "status.log").read_text(encoding="utf-8")
    assert log.count("PR_WAITING") == 1
    assert views["n"] == 2


def test_an_unconfirmed_merged_pr_is_not_recorded(tmp_path: Path, monkeypatch) -> None:
    """The already-merged path must honor merge_pr's result, like the yolo path."""
    from clk_harness.orchestration.crew import watcher as watcher_mod
    from clk_harness.orchestration.crew.prmode import CommandResult, PrResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    create_task(
        paths, "merged", title="merged", shape="ship", mode="direct-pr+yolo",
        branch="clk/merged", worktree=str(wt),
    )
    _record_pr(paths, "merged", "https://github.com/acme/repo/pull/7", pr_yolo=True)
    append_status(paths, "merged", "PR_OPENED", "https://github.com/acme/repo/pull/7")
    monkeypatch.setattr(
        watcher_mod, "merge_pr",
        lambda *args, **kwargs: PrResult(ok=False, degraded=False, reason="confirm failed"),
    )

    def runner(argv, cwd=None):
        if argv[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, '{"state":"MERGED","mergeStateStatus":"CLEAN"}', "")
        return CommandResult(0, "", "")

    watcher = _pr_watcher(paths, runner, yolo=True)
    watcher.tick()

    log = (paths.state / "crew" / "merged" / "status.log").read_text(encoding="utf-8")
    assert "PR_MERGED" not in log
    assert "PR_WAITING" in log


def test_replacement_during_merge_keeps_its_status_and_worktree(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.prmode import _record_pr as record
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    task = create_task(paths, "swap", title="swap", shape="ship", mode="direct-pr+yolo",
                       branch="clk/swap", worktree=str(wt))
    record(paths, task, "https://github.com/acme/repo/pull/7", pr_yolo=True)
    append_status(paths, task.id, "PR_OPENED", "https://github.com/acme/repo/pull/7")
    calls = []

    def runner(argv, cwd=None):
        if argv[:2] == ["git", "remote"]:
            return CommandResult(0, "https://github.com/acme/repo.git", "")
        calls.append(argv)
        if argv[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN","headRefOid":"abc"}', "")
        if argv[:4] == ["gh", "pr", "merge", "https://github.com/acme/repo/pull/7"]:
            record(paths, task, "https://github.com/acme/repo/pull/9", pr_yolo=False)
            append_status(paths, task.id, "PR_OPENED", "https://github.com/acme/repo/pull/9")
        return CommandResult(0, "", "")

    _pr_watcher(paths, runner).tick()
    directory = paths.state / "crew" / task.id
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    assert (meta["pr_url"], meta["pr_state"], meta["pr_yolo"]) == ("https://github.com/acme/repo/pull/9", "open", False)
    assert [cmd[2] for cmd in calls] == ["view", "merge"]
    log = (directory / "status.log").read_text(encoding="utf-8")
    assert log.count("PR_OPENED") == 2
    assert "PR_MERGED" not in log and "PR_WAITING" not in log


def test_manual_view_retries_incomplete_or_invalid_state(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.prmode import CommandResult
    from clk_harness.orchestration.crew.state import append_status

    paths = Paths(tmp_path)
    create_task(paths, "retry", title="retry", shape="ship", mode="direct-pr",
                branch="clk/retry", worktree=str(tmp_path))
    _record_pr(paths, "retry", "7", pr_yolo=False)
    append_status(paths, "retry", "PR_OPENED", "7")
    replies = iter(['{}', '{"state":"UNKNOWN"}', '{"state":"OPEN","mergeStateStatus":"CLEAN"}', '{"state":"CLOSED"}'])
    calls = []

    def runner(argv, cwd=None):
        calls.append(argv[2])
        return CommandResult(0, next(replies), "")

    watcher = _pr_watcher(paths, runner)
    for _ in range(4):
        watcher.tick()
    log = (paths.state / "crew" / "retry" / "status.log").read_text(encoding="utf-8")
    assert calls == ["view"] * 4
    assert "PR_CLOSED" in log
    assert log.count("PR_POLLED") == 1
    assert "state=OPEN merge_state=CLEAN" in log


def test_dead_task_does_not_escalate_the_wedge_ladder(tmp_path: Path) -> None:
    """A dead backend already gets its own dead wake; it must not also count as wedged (review L1)."""
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="dead task")
    hb = markers.heartbeat(paths, "t1")
    os.utime(hb, (100.0, 100.0))
    watcher = Watcher(
        paths,
        alive_fn=lambda task: False,
        now=lambda: 200.0,
        heartbeat_s=10.0,
        config={"crew": {"busy_turn_max_s": 50.0}},
    )
    watcher.tick()
    wakes = _read_wakes(paths)
    assert [w["kind"] for w in wakes] == ["dead"]
    assert all("wedge" not in w["kind"] for w in wakes)
    assert "PERMANENTLY_WEDGED" not in (paths.state / "crew" / "t1" / "status.log").read_text(encoding="utf-8")


def test_stale_task_still_escalates_the_wedge_ladder(tmp_path: Path) -> None:
    """The wedge ladder is for a task that stays running; stale still escalates."""
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="stale task")
    hb = markers.heartbeat(paths, "t1")
    os.utime(hb, (100.0, 100.0))
    watcher = Watcher(
        paths,
        alive_fn=lambda task: True,
        now=lambda: 200.0,
        heartbeat_s=10.0,
        stale_s=10.0,
        config={"crew": {"busy_turn_max_s": 50.0}},
    )
    watcher.tick()
    kinds = [w["kind"] for w in _read_wakes(paths)]
    assert "stale" in kinds
    assert "wedge" in kinds


def test_cancel_during_poll_prevents_merge(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.prmode import CommandResult, _record_pr
    from clk_harness.orchestration.crew.state import append_status, fold_status

    paths = Paths(tmp_path)
    task = create_task(paths, "pending", title="pending", worktree=str(tmp_path))
    _record_pr(paths, task, "https://github.com/acme/repo/pull/7")
    append_status(paths, task.id, "PR_OPENED", "")
    calls = []

    def runner(argv, cwd=None):
        calls.append(argv[2])
        if argv[2] == "view":
            append_status(paths, task.id, "CANCELLED", "cancel during poll")
        return CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN","headRefOid":"abc"}', "")

    Watcher(paths, pr_runner=runner, pr_yolo=True)._poll_pr_task(task)
    assert calls == ["view"]
    assert fold_status(paths, task.id)["status"] == "CANCELLED"


def test_replaced_pr_stays_pending(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew.prmode import CommandResult, _record_pr
    from clk_harness.orchestration.crew.state import append_status, fold_status

    paths = Paths(tmp_path)
    task = create_task(paths, "pending", title="pending", worktree=str(tmp_path))
    _record_pr(paths, task, "https://github.com/acme/repo/pull/7")
    append_status(paths, task.id, "PR_OPENED", "")

    def runner(argv, cwd=None):
        _record_pr(paths, task, "https://github.com/acme/repo/pull/8")
        return CommandResult(0, '{"state":"MERGED"}', "")

    cleaned = []
    watcher = Watcher(paths, pr_runner=runner)
    monkeypatch.setattr(watcher, "_cleanup_pr_worktree", cleaned.append)
    watcher._poll_pr_task(task)
    assert not cleaned
    assert fold_status(paths, task.id)["status"] == "PR_OPENED"


def test_manual_pr_recovers_and_observes_close(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.prmode import CommandResult, _record_pr
    from clk_harness.orchestration.crew.state import append_status, fold_status

    paths = Paths(tmp_path)
    task = create_task(paths, "pending", title="pending", worktree=str(tmp_path))
    _record_pr(paths, task, "https://github.com/acme/repo/pull/7")
    append_status(paths, task.id, "PR_OPENED", "")
    replies = iter([CommandResult(1, "", "offline"),
                    CommandResult(0, '{"state":"OPEN","mergeStateStatus":"CLEAN","headRefOid":"abc"}', ""),
                    CommandResult(0, '{"state":"CLOSED"}', "")])

    def runner(argv, cwd=None):
        assert argv[2] == "view"
        return next(replies)

    watcher = Watcher(paths, pr_runner=runner)
    for _ in range(4):
        watcher._poll_pr_task(task)
    assert fold_status(paths, task.id)["status"] == "PR_CLOSED"


def test_watcher_archives_merged_branch(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew.runner import CrewRunner
    from clk_harness.orchestration.crew.worktrees import wt_dir

    paths = Paths(tmp_path)
    directory = wt_dir(paths, "slice")
    task = create_task(paths, "slice", title="slice", branch="clk/slice", worktree=str(directory))
    calls = []
    monkeypatch.setattr(CrewRunner, "_git", lambda self, args: calls.append(args) or "")
    Watcher(paths)._cleanup_pr_worktree(task)
    assert any(args[:3] == ["branch", "-m", "clk/slice"] for args in calls)


def test_merge_queue_waits_for_confirmed_merge(tmp_path: Path, monkeypatch) -> None:
    import json

    from clk_harness.orchestration.crew.prmode import CommandResult, _record_pr
    from clk_harness.orchestration.crew.state import append_status, fold_status, task_dir

    paths = Paths(tmp_path)
    task = create_task(paths, "queue", title="queued", worktree=str(tmp_path))
    _record_pr(paths, task, "https://github.com/acme/repo/pull/7")
    append_status(paths, task.id, "PR_OPENED", "")
    states = iter(['{"state":"OPEN","mergeStateStatus":"CLEAN","headRefOid":"abc"}',
                   '{"state":"OPEN","mergeStateStatus":"BLOCKED"}', '{"state":"MERGED"}'])
    calls = []

    def runner(argv, cwd=None):
        if argv[:2] == ["git", "remote"]:
            return CommandResult(0, "https://github.com/acme/repo.git", "")
        calls.append(argv[2])
        return CommandResult(0, next(states) if argv[2] == "view" else "queued", "")

    cleaned = []
    watcher = Watcher(paths, pr_runner=runner, pr_yolo=True)
    monkeypatch.setattr(watcher, "_cleanup_pr_worktree", cleaned.append)
    watcher._poll_pr_task(task)
    assert fold_status(paths, task.id)["status"] == "PR_WAITING"
    assert json.loads((task_dir(paths, task.id) / "meta.json").read_text())["pr_state"] == "open"
    assert not cleaned
    watcher._poll_pr_task(task)
    assert calls == ["view", "merge", "view", "view"]
    assert fold_status(paths, task.id)["status"] == "PR_MERGED"
    assert cleaned == [task]

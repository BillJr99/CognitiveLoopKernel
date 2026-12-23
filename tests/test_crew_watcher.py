"""Tests for the zero-token crew watcher (s11).

Pure filesystem and fake clock; no git, tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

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

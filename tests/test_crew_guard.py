"""Tests for the turn-end guard (s13).

Pure filesystem and fakes; no git, tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration.crew import guard
from clk_harness.orchestration.crew.state import append_status, create_task


def test_blocks_when_inflight_and_no_watcher(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="in flight")
    verdict = guard.should_block_stop(paths, watcher_alive_fn=lambda paths: False)
    assert verdict.blocked is True
    assert verdict.in_flight == ["crew:t1"]
    assert verdict.watcher_healthy is False
    assert "crew:t1" in verdict.reason


def test_allows_when_nothing_inflight(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    task = create_task(paths, "t1", title="finished")
    append_status(paths, task.id, "DONE", "committed")
    verdict = guard.should_block_stop(paths, watcher_alive_fn=lambda paths: False)
    assert verdict.blocked is False
    assert verdict.in_flight == []


def test_budget_exhaustion_fails_open_and_logs(tmp_path: Path, caplog) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="in flight")
    budget = guard.Budget(limit=1)
    budget.spend()
    started: list = []

    result = guard.ensure_watcher(
        paths,
        budget=budget,
        watcher_alive_fn=lambda paths: False,
        start=lambda paths: started.append(paths),
    )

    assert result is False
    assert started == []
    assert "budget" in caplog.text.lower()


def test_hook_script_exit_zero_without_state(tmp_path: Path) -> None:
    if shutil.which("sh") is None:
        pytest.skip("sh needed")
    script = Path(__file__).resolve().parents[1] / "clk_harness" / "templates" / "guard_hook.sh"
    result = subprocess.run(
        ["sh", str(script)],
        cwd=tmp_path,
        input="",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0


def test_mission_guard_blocks_before_done(tmp_path: Path, monkeypatch) -> None:
    """The mission guard reports a block instead of silently rewriting done."""
    from clk_harness.orchestration import mission as mission_mod

    runner = mission_mod.MissionRunner.__new__(mission_mod.MissionRunner)
    runner.paths = Paths(tmp_path)
    plan = mission_mod.MissionPlan()
    monkeypatch.setattr(mission_mod._crew_guard, "ensure_watcher", lambda paths: False)
    monkeypatch.setattr(
        mission_mod._crew_guard,
        "should_block_stop",
        lambda paths: mission_mod._crew_guard.GuardVerdict(blocked=True, reason="in flight"),
    )
    assert runner._turn_end_guard(plan) is False
    # The caller decides what to persist; the guard only reports the block.
    assert plan.status != "stalled"

    monkeypatch.setattr(
        mission_mod._crew_guard,
        "should_block_stop",
        lambda paths: mission_mod._crew_guard.GuardVerdict(blocked=False),
    )
    assert runner._turn_end_guard(plan) is True


@pytest.mark.parametrize("marker", ["DONE", "MERGED", "FAILED"])
def test_terminal_marker_resets_budget_for_next_task(tmp_path: Path, marker: str) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "old", title="previous slice")
    guard._save_budget(paths, guard.Budget(limit=3, used=3))
    append_status(paths, "old", marker)
    assert guard.ensure_watcher(paths, watcher_alive_fn=lambda _: False, start=lambda _: None)
    create_task(paths, "new", title="next slice")
    verdict = guard.should_block_stop(paths, watcher_alive_fn=lambda _: False)
    assert verdict.in_flight == ["crew:new"]
    assert verdict.blocked


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize(("argv", "local", "healthy"), [
    (b"/bin/clk\0watch\0", True, True),
    (b"python3\0/bin/clk\0watch\0--poll-s\x002.0\0", True, True),
    (b"python\0-m\0clk_harness.cli\0watch\0", True, True),
    (b"python\0-m\0clk_harness.cli\0watch\0", False, False),
    (b"/bin/clk\0watch\0", False, False),
    (b"/bin/sleep\x00100\0", True, False),
    (b"sh\0-c\0echo clk watch\0", True, False),
    (b"clk\0watch\0--once\0", True, False),
])
def test_watcher_requires_local_command(tmp_path, monkeypatch, recorded, argv, local, healthy):
    paths = Paths(tmp_path)
    proc = tmp_path / "proc"
    entry = proc / "123"
    entry.mkdir(parents=True)
    (entry / "cwd").symlink_to(tmp_path if local else proc)
    (entry / "cmdline").write_bytes(argv)
    monkeypatch.setattr(guard, "Path", lambda name: proc if name == "/proc" else Path(name))
    if recorded:
        pid = guard.watcher_pid_path(paths)
        pid.parent.mkdir(parents=True)
        pid.write_text("123")
        monkeypatch.setattr(guard.os, "kill", lambda *_: None)
    assert guard.watcher_healthy(paths) is healthy


def test_inaccessible_pid_is_not_proof_of_health(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    pid = guard.watcher_pid_path(paths)
    pid.parent.mkdir(parents=True)
    pid.write_text("123")
    monkeypatch.setattr(guard, "Path", lambda _: tmp_path / "missing")

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(guard.os, "kill", denied)
    assert not guard.watcher_healthy(paths)


@pytest.mark.parametrize("body", ["[1]", "null", "{", "{}", '{"used":-1}', '{"used":true}'])
def test_bad_budget_fails_open_without_restarting(tmp_path, body, caplog):
    paths = Paths(tmp_path)
    create_task(paths, "task", title="running")
    guard._budget_path(paths).write_text(body)
    verdict = guard.should_block_stop(paths, watcher_alive_fn=lambda _: False)
    assert not verdict.blocked
    assert "exhausted" in verdict.reason
    assert "budget" in caplog.text


def test_restart_limit_survives_reload(tmp_path, monkeypatch, caplog):
    paths = Paths(tmp_path)
    create_task(paths, "task", title="running")
    monkeypatch.setattr(guard, "_guard_budget", lambda _: 1)
    starts = []
    for _ in range(2):
        assert not guard.ensure_watcher(paths, watcher_alive_fn=lambda _: False, start=starts.append)
    assert starts == [paths]
    assert guard._load_budget(paths, 1).exhausted
    verdict = guard.should_block_stop(paths, watcher_alive_fn=lambda _: False)
    assert not verdict.blocked
    assert "failing open" in caplog.text


def test_interrupted_budget_replace_preserves_previous_count(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    create_task(paths, "task", title="running")
    guard._save_budget(paths, guard.Budget(used=2))

    def interrupted(*args):
        raise OSError("interrupted")

    monkeypatch.setattr(guard.os, "replace", interrupted)
    guard._save_budget(paths, guard.Budget(used=3))
    assert guard._load_budget(paths, 3).used == 2


def test_resuming_granted_mission_cannot_demote_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from clk_harness.orchestration import mission

    paths = Paths(tmp_path)
    plan = mission.MissionPlan(status="done", phases=[mission.PhaseSpec(id="one", status="done")])
    mission.save_plan(paths, plan)
    (paths.state / "done_granted.md").write_text("granted")
    runner = mission.MissionRunner.__new__(mission.MissionRunner)
    runner.paths = paths
    runner.runner = SimpleNamespace(clk_cfg={})
    monkeypatch.setattr(runner, "_turn_end_guard", lambda _: False)
    assert runner.run("already complete", resume=True).status == "done"
    assert mission.load_plan(paths).status == "done"

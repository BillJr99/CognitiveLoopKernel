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

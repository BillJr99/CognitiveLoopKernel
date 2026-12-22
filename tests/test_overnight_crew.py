"""Tests for the overnight run's crew DONE/BLOCKED markers."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_overnight_core import FakeGit, _FakeEval, _FakeProvider, _make_runner, _scripted

from clk_harness.config import Paths
from clk_harness.orchestration.crew.state import task_dir
from clk_harness.orchestration.overnight import OvernightConfig, OvernightRun
from clk_harness.providers.base import AgentResponse

TASK_ID = "nightly-1"


def _crew_env(
    paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
    task_id: str = TASK_ID,
    destination: Path | None = None,
) -> Path:
    directory = task_dir(paths, task_id)
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLK_TASK_ID", task_id)
    monkeypatch.setenv("CLK_CREW_DIR", str(destination if destination is not None else directory))
    return directory


def _run(paths: Paths, *, ok: bool = True, max_iterations: int = 5) -> OvernightRun:
    return OvernightRun(
        paths,
        OvernightConfig(run_name="nightly", max_iterations=max_iterations),
        runner=_make_runner(paths, _FakeProvider(_scripted(6))),
        evaluator=_FakeEval(ok=ok),
        git=FakeGit(),
    )


def test_abort_writes_blocked_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(tmp_path)
    directory = _crew_env(paths, monkeypatch)
    bad = [AgentResponse(ok=False, text="", error="invalid api key")] * 3
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="nightly", max_iterations=5),
        runner=_make_runner(paths, _FakeProvider(bad)),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    marker = directory / "BLOCKED"
    assert marker.exists()
    assert "invalid api key" not in marker.read_text(encoding="utf-8").lower()


def test_done_marker_has_end_state_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(tmp_path)
    directory = _crew_env(paths, monkeypatch)
    result = _run(paths, ok=True, max_iterations=1).run(dry_run=True)
    assert result.status == "complete"
    marker = directory / "DONE"
    assert marker.exists()
    text = marker.read_text(encoding="utf-8").strip()
    assert text == str(paths.state / "overnight" / "nightly" / "end-state.json")
    assert Path(text).exists()


def test_standalone_run_writes_no_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLK_CREW_DIR", raising=False)
    monkeypatch.delenv("CLK_TASK_ID", raising=False)
    paths = Paths(tmp_path)
    result = _run(paths, ok=True, max_iterations=1).run(dry_run=True)
    assert result.status == "complete"
    assert not (paths.state / "crew").exists()


def test_invalid_crew_destination_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    monkeypatch.setenv("CLK_TASK_ID", TASK_ID)
    monkeypatch.setenv("CLK_CREW_DIR", str(outside))
    result = _run(paths, ok=True, max_iterations=1).run(dry_run=True)
    assert result.status == "complete"
    assert not (outside / "DONE").exists()
    assert not (paths.state / "crew").exists()

def test_two_overnight_runs_parallel_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two different overnight names contend for one slot; only one admitted, then slot frees."""
    from clk_harness.orchestration.crew.worktrees import release_slot, reserve_slot

    paths = Paths(tmp_path)
    (paths.state / "overnight" / "a").mkdir(parents=True, exist_ok=True)
    (paths.state / "overnight" / "b").mkdir(parents=True, exist_ok=True)

    assert reserve_slot(paths, "a", max_parallel=1) is True
    assert reserve_slot(paths, "b", max_parallel=1) is False
    release_slot(paths, "a")
    assert reserve_slot(paths, "b", max_parallel=1) is True
    release_slot(paths, "b")


def test_bearings_lists_overnight_runs(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.digest import bearings
    from clk_harness.orchestration.crew.state import create_task

    paths = Paths(tmp_path)
    create_task(paths, "nightly-1", title="nightly overnight", shape="overnight", branch="overnight/nightly-1")
    b = bearings(paths)
    fleet_ids = [item["id"] for item in b.fleet]
    assert "nightly-1" in fleet_ids
    overnight = [item for item in b.fleet if item["id"] == "nightly-1"][0]
    assert overnight["shape"] == "overnight"

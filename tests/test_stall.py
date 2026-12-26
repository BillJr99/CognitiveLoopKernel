"""Stall detection: idle workers, prompts sitting, and ready-card sweeps."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _stall(paths: Paths, clock: FakeClock):
    from clk_harness.team.stall import StallDetector

    return StallDetector(paths, clock=clock)


def test_idle_worker_nudged(paths: Paths) -> None:
    clock = FakeClock()
    detector = _stall(paths, clock)
    worker = {"name": "w1", "provider": "local", "last_activity": clock.time() - 60}
    assert detector.needs_nudge(worker, minutes=30) is False
    clock.advance(30 * 60 + 1)
    assert detector.needs_nudge(worker, minutes=30) is True


def test_prompt_sitting_flagged(paths: Paths) -> None:
    clock = FakeClock()
    detector = _stall(paths, clock)
    prompt = {"id": "prompt-1", "added": ""}
    assert detector.sitting_minutes(prompt) == 0
    prompt["added"] = datetime.fromtimestamp(clock.time()).isoformat()
    clock.advance(45 * 60)
    assert detector.sitting_minutes(prompt) >= 45
    assert detector.sitting(prompt, minutes=30) is True


def test_sweep_finds_ready_cards(paths: Paths) -> None:
    from clk_harness.board import Board

    board = Board(paths)
    board.new(cid="clk-a", title="a", goal="g")
    board.new(cid="clk-b", title="b", goal="g", depends_on=["clk-a"])
    clock = FakeClock()
    detector = _stall(paths, clock)
    sweep = detector.sweep(board)
    assert sweep["ready"] == ["clk-a"], sweep
    assert sweep["waiting"] == ["clk-b"], sweep


def test_no_nudge_before_the_timer(paths: Paths) -> None:
    clock = FakeClock()
    detector = _stall(paths, clock)
    worker = {"name": "w2", "last_activity": clock.time()}
    clock.advance(29 * 60)
    assert detector.needs_nudge(worker, minutes=30) is False


def test_nudge_minutes_default_from_config(paths: Paths) -> None:
    from clk_harness.team.stall import DEFAULT_NUDGE_MINUTES

    clock = FakeClock()
    detector = _stall(paths, clock)
    assert detector.nudge_minutes() == DEFAULT_NUDGE_MINUTES

"""Handoff: write open cards and outstanding work, resume from it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _handoff(paths: Paths):
    from clk_harness.team.handoff import HandoffWriter

    return HandoffWriter(paths)


def test_write_records_open_cards_and_watchers(paths: Paths) -> None:
    from clk_harness.board import Board

    board = Board(paths)
    board.new(cid="clk-a", title="open card", goal="g")
    board.move("clk-a", "doing", owner="w1", provider="local")
    hand = _handoff(paths)
    path = hand.write(
        open_cards=["clk-a"],
        watchers=["team://w1"],
        context_pct=62,
        notes="mid-merge",
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["open_cards"] == ["clk-a"]
    assert data["watchers"] == ["team://w1"]
    assert data["context_pct"] == 62
    assert data["notes"] == "mid-merge"


def test_resume_reads_the_handoff(paths: Paths) -> None:
    hand = _handoff(paths)
    hand.write(open_cards=["clk-x"], watchers=[], context_pct=40, notes="")
    state = hand.read()
    assert state["open_cards"] == ["clk-x"]
    assert state["context_pct"] == 40


def test_resume_e2e_from_handoff(paths: Paths) -> None:
    """Write a real handoff, then resume into the same open cards."""
    from clk_harness.board import Board

    board = Board(paths)
    board.new(cid="clk-1", title="first", goal="g")
    board.new(cid="clk-2", title="second", goal="g", depends_on=["clk-1"])
    hand = _handoff(paths)
    hand.write(open_cards=["clk-1", "clk-2"], watchers=["team://w1"], context_pct=55)

    resumed = hand.read()
    assert resumed["open_cards"] == ["clk-1", "clk-2"]
    for cid in resumed["open_cards"]:
        assert board.show(cid)["status"] != "done"


def test_missing_handoff_is_reported(paths: Paths) -> None:
    hand = _handoff(paths)
    assert hand.read() is None
    assert hand.path.exists() is False


def test_handoff_at_context_triggers_a_write(paths: Paths) -> None:
    hand = _handoff(paths)
    assert hand.due_for_handoff(context_pct=93, threshold=90) is True
    assert hand.due_for_handoff(context_pct=50, threshold=90) is False

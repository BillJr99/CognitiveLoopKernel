"""Board module: card store, WIP limits, evidence-to-close check."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


@pytest.fixture
def board(paths: Paths):
    from clk_harness import board as board_mod

    return board_mod.Board(paths)


def _slice_card(board, cid: str = "clk-x1", title: str = "x"):
    return board.new(cid=cid, title=title, goal="goal-1")


def test_goal_groups_slices(board) -> None:
    goal = board.new_goal("goal-1", title="Ship it")
    a = _slice_card(board, "clk-a", "a")
    b = _slice_card(board, "clk-b", "b")
    board.set_parent(a["id"], goal["id"])
    board.set_parent(b["id"], goal["id"])
    grouped = board.by_goal(goal["id"])
    assert {c["id"] for c in grouped} == {"clk-a", "clk-b"}
    assert all(c["goal"] == "goal-1" for c in grouped)


def test_goal_done_needs_acceptance_checks(board) -> None:
    goal = board.new_goal("goal-1", title="Ship it")
    a = _slice_card(board, "clk-a", "a")
    board.set_parent(a["id"], goal["id"])
    st = board.goal_status(goal["id"])
    assert st["done"] == 0
    assert st["complete"] is False


def test_move_flow(board) -> None:
    card = _slice_card(board)
    assert card["status"] == "backlog"
    board.move(card["id"], "doing", owner="w1")
    assert board.show(card["id"])["status"] == "doing"
    assert board.show(card["id"])["owner"] == "w1"
    board.move(card["id"], "blocked", reason="outside condition")
    assert board.show(card["id"])["status"] == "blocked"
    assert board.show(card["id"])["reason"]
    board.move(card["id"], "backlog")


def test_wip_limit_refused(board) -> None:
    board.new(cid="clk-1", title="one", goal="g")
    board.move("clk-1", "doing", owner="w1")
    board.new(cid="clk-2", title="two", goal="g")
    with pytest.raises(Exception):
        board.move("clk-2", "doing", owner="w1")


def test_force_overrides_limit(board) -> None:
    board.new(cid="clk-1", title="one", goal="g")
    board.move("clk-1", "doing", owner="w1")
    board.new(cid="clk-2", title="two", goal="g")
    board.move("clk-2", "doing", owner="w1", force=True)
    assert board.show("clk-2")["status"] == "doing"


def test_waiting_needs_card_ids(board) -> None:
    a = _slice_card(board, "clk-a", "a")
    b = _slice_card(board, "clk-b", "b")
    board.move(b["id"], "waiting", on=["clk-a"])
    assert board.show(b["id"])["status"] == "waiting"
    assert board.show(b["id"])["depends_on"] == ["clk-a"]
    with pytest.raises(Exception):
        board.move(a["id"], "waiting")


def test_close_refused_without_evidence(board, tmp_path: Path) -> None:
    card = _slice_card(board)
    with pytest.raises(Exception):
        board.close(card["id"], sha=None, gate=None, reviewer="other")
    with pytest.raises(Exception):
        board.close(card["id"], sha="deadbeef", gate=None, reviewer="other")


def _git_init(repo: Path) -> None:
    """Init a repo with a local identity, so commits work on any machine."""
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for key, value in (("user.email", "clk@example.invalid"), ("user.name", "clk")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def test_close_refused_same_provider_review(board, paths: Paths) -> None:
    repo = paths.root
    _git_init(repo)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (paths.logs / "gate.log").write_text(f"passed\nsha={sha}\nexit=0\n", encoding="utf-8")
    card = _slice_card(board)
    board.move(card["id"], "doing", owner="w1", provider="same")
    with pytest.raises(Exception):
        board.close(card["id"], sha=sha, gate="gate.log", reviewer="same")
    board.close(card["id"], sha=sha, gate="gate.log", reviewer="other")
    assert board.show(card["id"])["status"] == "done"


def test_board_history_on_clk_board_ref(board, paths: Paths) -> None:
    repo = paths.root
    _git_init(repo)
    _slice_card(board)
    out = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%H", "refs/clk/board"],
        check=True, capture_output=True, text=True,
    )
    assert out.stdout.strip(), "board history ref refs/clk/board has no commits"
    assert (Path(repo) / ".clk" / "board" / "cards").exists()


def test_secret_value_refused_in_note(board) -> None:
    card = _slice_card(board)
    with pytest.raises(Exception):
        board.note(card["id"], "key OPENAI_API_KEY=sk-live-abcdef123456")
    board.note(card["id"], "used the provider key by variable name only")
    notes = board.show(card["id"])["notes"]
    assert notes and "OPENAI_API_KEY=sk-live" not in notes[-1]["text"]


def test_card_store_roundtrips_json(board, paths: Paths) -> None:
    _slice_card(board, "clk-j", "json card")
    raw = json.loads((paths.board / "cards" / "clk-j.json").read_text(encoding="utf-8"))
    assert raw["id"] == "clk-j"
    assert raw["title"] == "json card"


def test_cards_are_timestamped_for_ordering(board) -> None:
    a = _slice_card(board, "clk-1", "first")
    b = _slice_card(board, "clk-2", "second")
    assert a["created"] <= b["created"]


def test_list_and_json_shape(board, capsys) -> None:
    _slice_card(board, "clk-l", "listed")
    board.print_view()
    text = capsys.readouterr().out
    assert "clk-l" in text
    payload = json.loads(board.to_json())
    assert "clk-l" in payload["columns"]["backlog"]

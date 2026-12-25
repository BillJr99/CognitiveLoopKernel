"""Board module: card store, WIP limits, evidence-to-close check."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import List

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


# --- H1: the flock is released, so another process runs after this one ------


def _flock_state(lock_path: str) -> str:
    """Ask a second process whether it can take the board lock right now."""
    code = (
        "import fcntl,pathlib,sys\n"
        "h=pathlib.Path(sys.argv[1]).open('a+')\n"
        "try:\n"
        "    fcntl.flock(h.fileno(), fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
        "    print('acquired')\n"
        "except OSError:\n"
        "    print('blocked')\n"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", code, lock_path], capture_output=True, text=True, timeout=30
    ).stdout.strip()


def test_a_second_process_waits_only_while_the_lock_is_held(paths: Paths) -> None:
    from clk_harness.board import board_lock

    paths.ensure()
    lock = str(paths.board / ".board.lock")
    with board_lock(paths):
        assert _flock_state(lock) == "blocked"
    # Leaving the outermost acquisition drops the flock: no process holds it.
    assert _flock_state(lock) == "acquired"


def test_a_nested_lock_does_not_release_the_flock_early(paths: Paths) -> None:
    from clk_harness.board import board_lock

    paths.ensure()
    lock = str(paths.board / ".board.lock")
    with board_lock(paths):
        with board_lock(paths):
            pass
        # Still held by the outer acquisition.
        assert _flock_state(lock) == "blocked"
    assert _flock_state(lock) == "acquired"


def test_an_exception_in_the_lock_releases_it(paths: Paths) -> None:
    from clk_harness.board import board_lock

    paths.ensure()
    lock = str(paths.board / ".board.lock")
    with pytest.raises(RuntimeError):
        with board_lock(paths):
            raise RuntimeError("boom")
    assert _flock_state(lock) == "acquired"


def test_two_processes_leave_and_take_in_turn(tmp_path: Path) -> None:
    """First process leaves the lock and keeps running; the second then takes it."""
    d = tmp_path / "b"
    d.mkdir()
    code = (
        "import sys,types,pathlib\n"
        "sys.path.insert(0,'.')\n"
        "from clk_harness.board import board_lock\n"
        "P=types.SimpleNamespace(board=pathlib.Path(sys.argv[1]))\n"
        "with board_lock(P): pass\n"
        "print('left')\n"
    )
    first = subprocess.run(
        [sys.executable, "-B", "-c", code, str(d)], capture_output=True, text=True, timeout=30
    )
    assert first.stdout.strip() == "left", first.stderr
    second = subprocess.run(
        [sys.executable, "-B", "-c", code, str(d)], capture_output=True, text=True, timeout=30
    )
    assert second.stdout.strip() == "left", second.stderr


def test_one_board_releases_while_another_waits(tmp_path: Path) -> None:
    """A second board in this process is released while the first waits for a process.

    The depth guard must not be held across ``flock``: if it were, the release of
    board B would sit behind the flock of board A, and two boards in two
    processes could wait on each other.
    """
    import threading
    import time

    from clk_harness.board import board_lock

    root_a = Paths(root=tmp_path / "a")
    root_b = Paths(root=tmp_path / "b")
    root_a.ensure()
    root_b.ensure()

    # Another process holds board A's lock, so this one waits for it.
    hold = subprocess.Popen(
        [
            sys.executable, "-B", "-c",
            "import fcntl,pathlib,sys,time\n"
            "h=pathlib.Path(sys.argv[1]).open('a+')\n"
            "fcntl.flock(h.fileno(), fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(8)\n",
            str(root_a.board / ".board.lock"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert hold.stdout is not None
        assert hold.stdout.readline().strip() == "held"
        entered = threading.Event()
        release_result: List[str] = []

        def take_a() -> None:
            with board_lock(root_a):
                entered.set()

        waiter = threading.Thread(target=take_a)
        waiter.start()
        assert not entered.wait(timeout=1), "board A should be waiting for the other process"

        # Board B has no such blocker: releasing it must not wait behind A.
        start = time.monotonic()
        with board_lock(root_b):
            with board_lock(root_b):
                pass
        elapsed = time.monotonic() - start
        release_result.append("released")
        assert elapsed < 1.0, (elapsed, release_result)
    finally:
        hold.kill()
        hold.wait(timeout=5)

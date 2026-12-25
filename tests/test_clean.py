"""Clean tests: retire finished worktrees, leave active and foreign ones alone."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.team.clean import Cleaner


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _team_json(paths: Paths, rows) -> None:
    target = paths.clk / "team.json"
    target.write_text(json.dumps({"worktrees": rows}, indent=2), encoding="utf-8")


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for key, value in (("user.email", "clk@example.invalid"), ("user.name", "clk")):
        subprocess.run(["git", "-C", str(root), "config", key, value], check=True)


def test_clean_skips_active_worktree(paths: Paths) -> None:
    from clk_harness.board import Board

    wt = paths.root.parent / "active-wt"
    wt.mkdir(parents=True, exist_ok=True)
    _init_repo(wt)
    board = Board(paths)
    board.new(cid="clk-a", title="a")
    board.move("clk-a", "doing", owner="w1", provider="local")
    _team_json(paths, [{"path": str(wt), "owner": "w1"}])

    cleaner = Cleaner(paths)
    result = cleaner.retire()
    assert result["retired"] == []
    assert result["kept"] == [str(wt)]
    assert wt.exists()


def test_retires_finished_worktree_and_logs_provenance(paths: Paths) -> None:
    from clk_harness.board import Board

    wt = paths.root.parent / "done-wt"
    wt.mkdir(parents=True, exist_ok=True)
    _init_repo(wt)
    board = Board(paths)
    _init_repo(paths.root)
    subprocess.run(
        ["git", "-C", str(paths.root), "commit", "-q", "--allow-empty", "-m", "base"], check=True
    )
    paths.logs.mkdir(parents=True, exist_ok=True)
    (paths.logs / "gate.log").write_text("passed\n", encoding="utf-8")
    board.new(cid="clk-b", title="b")
    board.move("clk-b", "doing", owner="w1", provider="local")
    board.close(
        "clk-b",
        sha=_head(paths.root),
        gate="gate.log",
        reviewer="other",
    )
    _team_json(paths, [{"path": str(wt), "owner": "w1"}])

    cleaner = Cleaner(paths)
    result = cleaner.retire()
    assert len(result["retired"]) == 1, result
    assert not wt.exists()
    provenance = (paths.clk / "recycle" / "PROVENANCE.log").read_text(encoding="utf-8")
    assert "done-wt" in provenance


def test_recycle_provenance_line(paths: Paths) -> None:
    wt = paths.root.parent / "prov-wt"
    wt.mkdir(parents=True, exist_ok=True)
    _team_json(paths, [{"path": str(wt), "owner": "gone"}])
    cleaner = Cleaner(paths)
    cleaner.retire()
    log = paths.clk / "recycle" / "PROVENANCE.log"
    lines = log.read_text(encoding="utf-8").splitlines()
    assert any(line.strip().startswith("2") and "prov-wt" in line for line in lines)


def test_foreign_tab_left_alone(paths: Paths) -> None:
    """A path nobody owns is never retired."""
    foreign = paths.root.parent / "foreign-wt"
    foreign.mkdir(parents=True, exist_ok=True)
    _team_json(paths, [{"path": str(foreign), "owner": ""}])
    cleaner = Cleaner(paths)
    result = cleaner.retire()
    assert foreign.exists()
    assert result["retired"] == []


def test_missing_worktree_is_ignored(paths: Paths) -> None:
    _team_json(paths, [{"path": str(paths.root.parent / "nope"), "owner": "x"}])
    cleaner = Cleaner(paths)
    result = cleaner.retire()
    assert result == {"retired": [], "kept": []}


def test_git_worktree_list_runs(paths: Paths) -> None:
    _init_repo(paths.root)
    cleaner = Cleaner(paths)
    listed = cleaner.git_worktree_list()
    assert str(paths.root) in listed

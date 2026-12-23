"""Tests for the crew git worktree manager (clk_harness.orchestration.crew.worktrees)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration.crew import worktrees
from clk_harness.orchestration.crew.state import create_task
from clk_harness.orchestration.crew.worktrees import CapGate, max_parallel

needs_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git needed"
)


def _paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path)


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=root, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "CLK Harness"],
        cwd=root, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "clk@example.com"],
        cwd=root, check=True, capture_output=True,
    )
    (root / "README.md").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "initial"],
        cwd=root, check=True, capture_output=True,
    )


def _repo(tmp_path: Path) -> Paths:
    _init_repo(tmp_path)
    return _paths(tmp_path)


@needs_git
def test_create_makes_branch_and_dir(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    create_task(paths, "t1", title="Ship it")
    wt = worktrees.create(paths, "t1")
    assert wt.is_dir()
    assert (wt / "README.md").is_file()
    branches = subprocess.run(
        ["git", "branch", "--list", "clk/t1"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    ).stdout
    assert "clk/t1" in branches


@needs_git
def test_remove_cleans_worktree_and_keeps_branch(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    create_task(paths, "t1", title="Ship it")
    wt = worktrees.create(paths, "t1")
    assert wt.is_dir()
    worktrees.remove(paths, "t1")
    assert not wt.exists()
    branches = subprocess.run(
        ["git", "branch", "--list", "clk/t1"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    ).stdout
    assert "clk/t1" in branches


@needs_git
def test_for_worktree_keeps_state_dir(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    create_task(paths, "t1", title="Ship it")
    wt = worktrees.create(paths, "t1")
    scoped = Paths.for_worktree(paths, wt)
    assert scoped.root == wt
    assert scoped.state == paths.state
    assert (scoped.state / "crew" / "t1").is_dir()


@needs_git
def test_list_orphans_finds_unregistered_dir(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    create_task(paths, "t1", title="Ship it")
    stray = paths.state / "crew" / "t1" / "wt"
    stray.mkdir(parents=True)
    found = worktrees.list_orphans(paths)
    assert stray in found


def test_cap_blocks_fourth_then_releases() -> None:
    gate = CapGate(3)
    assert gate.acquire(timeout=0)
    assert gate.acquire(timeout=0)
    assert gate.acquire(timeout=0)
    assert gate.acquire(timeout=0.1) is False
    gate.release()
    assert gate.acquire(timeout=0)
    gate.release()
    gate.release()
    gate.release()


def test_max_parallel_defaults_to_three() -> None:
    assert max_parallel({}) == 3
    assert max_parallel({"crew": {}}) == 3
    assert max_parallel({"crew": {"max_parallel": 1}}) == 1
    assert max_parallel({"crew": {"max_parallel": "bogus"}}) == 3


def test_capgate_extra_release_raises() -> None:
    gate = CapGate(1)
    with pytest.raises(ValueError):
        gate.release()


def test_slot_gate_without_fcntl_fails_clearly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without fcntl the slot gate must raise WorktreeError, not AttributeError."""
    monkeypatch.setattr(worktrees, "fcntl", None)
    paths = _paths(tmp_path)
    with pytest.raises(worktrees.WorktreeError):
        worktrees.reserve_slot(paths, "t1")
    with pytest.raises(worktrees.WorktreeError):
        worktrees.release_slot(paths, "t1")

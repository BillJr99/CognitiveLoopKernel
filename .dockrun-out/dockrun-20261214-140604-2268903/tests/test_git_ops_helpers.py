"""Offline tests for the pure git helpers in clk_harness/git_ops.py.

Real temporary repositories, local only. No network, no pushing, no model calls.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from clk_harness import git_ops

# The precheck container is python:3.12-slim, which has no git. The real-repo tests
# skip there; the pure checks and the have_git probes still run.
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def run(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, check=check, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    run(root, "init", "-q")
    run(root, "symbolic-ref", "HEAD", "refs/heads/main")
    run(root, "config", "user.name", "CLK Test")
    run(root, "config", "user.email", "clk-test@local.invalid")
    return root


def commit(root: Path, name: str, text: str, message: str) -> str:
    (root / name).write_text(text, encoding="utf-8")
    run(root, "add", "--", name)
    run(root, "commit", "-q", "-m", message)
    return run(root, "rev-parse", "HEAD").stdout.strip()


def test_have_git_matches_which():
    assert git_ops.have_git() == (shutil.which("git") is not None)


def test_have_git_false_when_which_finds_nothing(monkeypatch):
    monkeypatch.setattr(git_ops.shutil, "which", lambda _: None)
    assert git_ops.have_git() is False


@needs_git
def test_status_porcelain_clean_dirty_and_untracked(repo: Path):
    assert git_ops.status_porcelain(repo) == ""
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    assert "??" in git_ops.status_porcelain(repo)
    commit(repo, "a.txt", "one\n", "add a")
    assert git_ops.status_porcelain(repo) == ""
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    assert " M a.txt" in git_ops.status_porcelain(repo)


def test_status_porcelain_outside_a_repo_is_empty(tmp_path: Path):
    assert git_ops.status_porcelain(tmp_path) == ""


@needs_git
def test_has_remote(repo: Path):
    assert git_ops.has_remote(repo) is False
    run(repo, "remote", "add", "origin", "file:///tmp/clk-no-such-remote.git")
    assert git_ops.has_remote(repo) is True
    assert git_ops.has_remote(repo, "upstream") is False


def test_has_remote_outside_a_repo_is_false(tmp_path: Path):
    assert git_ops.has_remote(tmp_path) is False


@needs_git
def test_commits_ahead_without_an_upstream_is_zero(repo: Path):
    commit(repo, "a.txt", "one\n", "add a")
    assert git_ops.commits_ahead(repo) == 0


@needs_git
def test_commits_ahead_counts_local_commits(repo: Path):
    base = commit(repo, "a.txt", "one\n", "base")
    run(repo, "remote", "add", "origin", "file:///tmp/clk-no-such-remote.git")
    run(repo, "update-ref", "refs/remotes/origin/main", base)
    run(repo, "config", "branch.main.remote", "origin")
    run(repo, "config", "branch.main.merge", "refs/heads/main")
    assert git_ops.commits_ahead(repo) == 0
    commit(repo, "b.txt", "two\n", "second")
    assert git_ops.commits_ahead(repo) == 1
    run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert git_ops.commits_ahead(repo) == 0


@needs_git
def test_changed_files_since_lists_the_diff(repo: Path):
    base = commit(repo, "a.txt", "one\n", "base")
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    (repo / "b.txt").write_text("new\n", encoding="utf-8")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "change")
    assert set(git_ops.changed_files_since(repo, base)) == {"a.txt", "b.txt"}


@needs_git
def test_changed_files_since_a_missing_ref_is_empty(repo: Path):
    commit(repo, "a.txt", "one\n", "base")
    assert git_ops.changed_files_since(repo, "0" * 40) == []


def test_filter_internal():
    for path in (".clk/state.json", ".git/config", "node_modules/pkg/index.js", "__pycache__/x.pyc"):
        assert git_ops._filter_internal(path) is True
    for path in ("src/main.py", "docs/notes.md", ".clkish/file", "node_modules_extra/file"):
        assert git_ops._filter_internal(path) is False


@needs_git
def test_ensure_local_identity_sets_defaults(tmp_path: Path):
    root = tmp_path / "fresh"
    root.mkdir()
    run(root, "init", "-q")
    run(root, "symbolic-ref", "HEAD", "refs/heads/main")
    run(root, "config", "user.name", "")
    run(root, "config", "user.email", "")
    git_ops._ensure_local_identity(root)
    assert run(root, "config", "user.name").stdout.strip() == "CLK Harness"
    assert run(root, "config", "user.email").stdout.strip() == "clk@local.invalid"


@needs_git
def test_ensure_local_identity_keeps_existing_values(repo: Path):
    run(repo, "config", "user.name", "Custom Name")
    run(repo, "config", "user.email", "custom@local.invalid")
    git_ops._ensure_local_identity(repo)
    assert run(repo, "config", "user.name").stdout.strip() == "Custom Name"
    assert run(repo, "config", "user.email").stdout.strip() == "custom@local.invalid"

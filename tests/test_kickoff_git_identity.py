"""CLK_GIT_NAME / CLK_GIT_EMAIL must never rewrite the user's global git config."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from clk_harness import kickoff


def _git(home: Path, *args: str) -> str:
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", *args], env=env, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_identity_leaves_global_config_alone(tmp_path: Path) -> None:
    subprocess.run(["git", "config", "--file", str(tmp_path / ".gitconfig"), "user.name", "Real Person"], check=True)
    env = {"HOME": str(tmp_path), "CLK_GIT_NAME": "CLK", "CLK_GIT_EMAIL": "clk@x.invalid"}
    kickoff._apply_git_identity(env)
    assert _git(tmp_path, "config", "--global", "user.name") == "Real Person"
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == "CLK"
    assert env["GIT_AUTHOR_EMAIL"] == env["GIT_COMMITTER_EMAIL"] == "clk@x.invalid"


def test_git_identity_unset_changes_nothing() -> None:
    env: dict = {}
    kickoff._apply_git_identity(env)
    assert env == {}

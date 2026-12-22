"""Tests for `clk "prompt"` (slice 2: prompt-driven project creation).

`clk "prompt"` creates a slug folder in the cwd, git init, `.clk/` state
(no harness copy) and `.gitignore`, commits `PROMPT.md` on `main`, and
starts the loop (TUI, or `--headless`). `kickoff.sh`, `clk kickoff` and
`--setup` are deprecation-warning aliases for the new path.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import pytest

from clk_harness import cli as cli_mod

ROOT = Path(__file__).resolve().parents[1]


def _run_clk(*args, cwd: Path, stdin: str = "") -> subprocess.CompletedProcess:
    """Run the real CLI in a subprocess with the shell provider."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["CLK_DISABLE_API"] = "1"
    env["CLK_PROVIDER"] = "shell"
    return subprocess.run(
        [sys.executable, "-m", "clk_harness.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        input=stdin,
        check=False,
    )


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    return tmp_path


# ---------------------------------------------------------------------------
# prompt -> slug folder + git + PROMPT.md
# ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_prompt_creates_slug_folder_git_main_promptmd(workdir: Path) -> None:
    proc = _run_clk("build a budget app", cwd=workdir)
    assert proc.returncode == 0, proc.stderr

    slug = workdir / "build-a-budget-app"
    assert slug.is_dir()
    assert (slug / ".git").exists()
    assert (slug / ".clk").is_dir()
    assert (slug / ".gitignore").is_file()
    assert (slug / "PROMPT.md").is_file()
    assert "build a budget app" in (slug / "PROMPT.md").read_text()

    # PROMPT.md committed on main
    log = subprocess.run(
        ["git", "log", "--oneline", "-1"],
        cwd=str(slug), capture_output=True, text=True, check=False,
    )
    assert log.returncode == 0
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(slug), capture_output=True, text=True, check=False,
    )
    assert status.stdout.strip() == "", status.stdout
    assert (slug / "PROMPT.md").exists()


def test_no_harness_copy(workdir: Path) -> None:
    proc = _run_clk("test prompt", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    slug = workdir / "test-prompt"
    assert slug.is_dir()
    assert not (slug / ".clk" / "harness").exists()
    assert not (slug / ".clk" / "venv").exists()


# ---------------------------------------------------------------------------
# multiple prompts
# ---------------------------------------------------------------------------

def test_multiple_prompts_parsed(workdir: Path) -> None:
    proc = _run_clk("alpha one", "beta two", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    slug = workdir / "alpha-one"
    assert slug.is_dir(), list(workdir.iterdir())
    content = (slug / "PROMPT.md").read_text()
    assert "alpha one" in content
    assert "beta two" in content
    assert "Additional Goals" in content


# ---------------------------------------------------------------------------
# -f FILE (headings and line blocks)
# ---------------------------------------------------------------------------

def test_f_file_splits_headings_and_blocks(workdir: Path) -> None:
    spec = workdir / "spec.md"
    spec.write_text(
        "# First Goal\n"
        "Do the first thing.\n\n"
        "## Second Goal\n"
        "Do the second thing.\n\n"
        "A standalone block of text."
    )
    proc = _run_clk("-f", str(spec), "--name", "from-file", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    slug = workdir / "from-file"
    assert slug.is_dir()
    content = (slug / "PROMPT.md").read_text()
    assert "First Goal" in content
    assert "Second Goal" in content
    assert "standalone block" in content


# ---------------------------------------------------------------------------
# --name
# ---------------------------------------------------------------------------

def test_name_from_first_prompt(workdir: Path) -> None:
    proc = _run_clk("design a calculator", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    # slug derived from first prompt
    assert (workdir / "design-a-calculator").is_dir()


def test_name_flag(workdir: Path) -> None:
    proc = _run_clk("--name", "budget-app", "build a budget", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    slug = workdir / "budget-app"
    assert slug.is_dir()
    assert "build a budget" in (slug / "PROMPT.md").read_text()


# ---------------------------------------------------------------------------
# file and stdin
# ---------------------------------------------------------------------------

def test_file_and_stdin(workdir: Path) -> None:
    spec = workdir / "spec.txt"
    spec.write_text("prompt from file")
    proc = _run_clk("-f", str(spec), "--name", "file-proj", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    assert (workdir / "file-proj" / "PROMPT.md").is_file()


# ---------------------------------------------------------------------------
# provider detection
# ---------------------------------------------------------------------------

def test_no_provider_exit_message() -> None:
    ns = argparse.Namespace(file=None, name=None, headless=False, separate=False, prompts=["x"])
    err = io.StringIO()
    with patch.object(cli_mod, "detect_provider_choice", return_value=None):
        with redirect_stderr(err):
            rc = cli_mod.cmd_prompt(ns)
    assert rc == 2
    assert "provider" in err.getvalue().lower()


# ---------------------------------------------------------------------------
# deprecation aliases
# ---------------------------------------------------------------------------

@pytest.fixture
def kickoff_dir(workdir: Path) -> Path:
    # Kickoff writes setup progress beside the imported package. Give the
    # subprocess its own package so later tests cannot inherit that project.
    shutil.copytree(ROOT / "clk_harness", workdir / "clk_harness",
                    ignore=shutil.ignore_patterns("__pycache__"))
    return workdir


def test_kickoff_alias_warns(kickoff_dir: Path) -> None:
    proc = _run_clk("kickoff", "test idea", cwd=kickoff_dir)
    assert "deprecated" in proc.stderr.lower()
    assert "clk" in proc.stderr.lower()


def test_setup_alias_warns(kickoff_dir: Path) -> None:
    had_project = (ROOT / ".clk").is_dir()
    proc = _run_clk("kickoff", "--setup", cwd=kickoff_dir)
    assert (ROOT / ".clk").is_dir() == had_project
    # Warning is printed before the interactive wizard is attempted.
    assert "deprecated" in proc.stderr.lower()


# ---------------------------------------------------------------------------
# fix round 1: findings from review-cheap-9ffc2e6a428f-pi.md
# ---------------------------------------------------------------------------

def test_prompt_project_is_initialized(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _run_clk("build a budget app", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    slug = workdir / "build-a-budget-app"
    # The app recognizes a project by .clk/config/clk.config.json.
    assert (slug / ".clk" / "config" / "clk.config.json").is_file()
    monkeypatch.chdir(slug)
    assert cli_mod.is_initialized(cli_mod.project_paths())


def test_prompt_persists_detected_provider(workdir: Path) -> None:
    proc = _run_clk("build a budget app", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    slug = workdir / "build-a-budget-app"
    cfg = json.loads((slug / ".clk" / "config" / "clk.config.json").read_text(encoding="utf-8"))
    assert cfg["default_provider"] == "shell"
    providers = json.loads((slug / ".clk" / "config" / "providers.json").read_text(encoding="utf-8"))
    assert providers["active"] == "shell"


def test_piped_stdin_creates_project(workdir: Path) -> None:
    proc = _run_clk(cwd=workdir, stdin="build from stdin\n")
    assert proc.returncode == 0, proc.stderr
    slug = workdir / "build-from-stdin"
    assert slug.is_dir()
    assert "build from stdin" in (slug / "PROMPT.md").read_text()


def test_name_flag_rejects_path(workdir: Path) -> None:
    proc = _run_clk("--name", "../escape", "build a budget", cwd=workdir)
    assert proc.returncode != 0
    assert not (workdir.parent / "escape").exists()


def test_taken_slug_fails_instead_of_reusing(workdir: Path) -> None:
    for name in ("budget-app", "budget-app-2", "budget-app-3"):
        (workdir / name).mkdir()
    original = workdir / "budget-app" / "PROMPT.md"
    original.write_text("original")
    proc = _run_clk("--name", "budget-app", "build a budget", cwd=workdir)
    assert proc.returncode != 0
    assert original.read_text() == "original"


def test_headless_is_documented_stub(workdir: Path) -> None:
    proc = _run_clk("build a budget app", "--headless", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    assert "not implemented" in proc.stderr.lower()
    assert "P2-1c" in proc.stderr


def test_f_file_keeps_body_with_its_heading(workdir: Path) -> None:
    spec = workdir / "spec.md"
    spec.write_text(
        "# First Goal\n"
        "Do the first thing.\n\n"
        "## Second Goal\n"
        "Do the second thing.\n"
    )
    proc = _run_clk("-f", str(spec), "--name", "from-file", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    content = (workdir / "from-file" / "PROMPT.md").read_text()
    primary = content.split("## Primary Goal", 1)[1].split("## Additional Goals", 1)[0]
    assert "First Goal" in primary
    assert "Do the first thing." in primary
    additional = content.split("## Additional Goals", 1)[1]
    assert "Do the first thing." not in additional


def test_slug_is_ascii(workdir: Path) -> None:
    proc = _run_clk("café app", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    assert (workdir / "caf-app").is_dir()


def test_concurrent_slug_creation_reports_name_taken(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLK_PROVIDER", "shell")
    mkdir = Path.mkdir

    def competing_mkdir(path, *args, **kwargs):
        if path.parent == tmp_path:
            mkdir(path)
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", competing_mkdir)
    args = argparse.Namespace(file=None, name="budget", headless=True, prompts=["build"])

    assert cli_mod.cmd_prompt(args) == 1
    assert "Name taken" in capsys.readouterr().err
    for name in ("budget", "budget-2", "budget-3"):
        assert list((tmp_path / name).iterdir()) == []


def test_prompt_restores_cwd_and_ignores_local_env_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLK_PROVIDER", "shell")
    for name in ("first", "second"):
        args = argparse.Namespace(file=None, name=name, headless=True, prompts=["build"])
        assert cli_mod.cmd_prompt(args) == 0
        assert Path.cwd() == tmp_path
    for root in (tmp_path / "first", tmp_path / "second"):
        ignored = subprocess.run(
            ["git", "check-ignore", ".env", ".env.backup", ".env.production", ".env.example"],
            cwd=root, capture_output=True, text=True, check=False,
        )
        assert ignored.stdout.splitlines() == [".env", ".env.backup", ".env.production"]


def test_prompt_persists_fallback_api_mode(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLK_PROVIDER", raising=False)
    choice = cli_mod.detect_provider_choice(
        env={"OPENAI_API_KEY": "fixture-value"}, which=lambda _: None,
    )
    monkeypatch.setattr(cli_mod, "detect_provider_choice", lambda: choice)
    args = argparse.Namespace(file=None, name="fallback", headless=True, prompts=["build"])
    assert cli_mod.cmd_prompt(args) == 0
    config = (tmp_path / "fallback/.clk/config/providers.json").read_text()
    assert "fixture-value" not in config
    providers = json.loads(config)
    assert providers["active"] == "codex"
    assert providers["providers"]["codex"]["mode"] == "api"
    assert providers["providers"]["codex"]["api_key_env"] == "OPENAI_API_KEY"


def test_explicit_prompt_command_uses_the_supplied_goal(workdir: Path) -> None:
    proc = _run_clk("prompt", "--headless", "--json", "build a budget app", cwd=workdir)
    assert proc.returncode == 0, proc.stderr
    assert (workdir / "build-a-budget-app" / "PROMPT.md").is_file()
    assert not (workdir / "prompt").exists()


def test_json_without_headless_is_refused(workdir: Path) -> None:
    """`--json` is only valid together with `--headless`; mixing prose and JSON breaks callers."""
    proc = _run_clk("--json", "--name", "demo", "build a budget app", cwd=workdir)
    assert proc.returncode == 2, proc.stderr
    assert "--headless" in proc.stderr
    assert not list(workdir.glob("*/PROMPT.md"))

"""Tests for the two run wrappers (slice 2b).

``scripts/clk-run.sh`` runs clk from a checkout through a local venv;
``scripts/clk-docker.sh`` is the default way to run clk and re-executes it
inside the container with only the project folder mounted. Both are thin
wrappers, so these tests drive the real shell scripts and inspect the
commands they print or run.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLK_RUN = ROOT / "scripts" / "clk-run.sh"
CLK_DOCKER = ROOT / "scripts" / "clk-docker.sh"

KEY_VARS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


def _run_script(
    script: Path,
    *args: str,
    cwd: Path,
    env_extra: dict | None = None,
    home: Path | None = None,
) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["BASH_ENV"] = ""
    if home is not None:
        env["HOME"] = str(home)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(script), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _stub_checkout(tmp_path: Path) -> Path:
    """A fake checkout whose ``.venv/bin/clk`` prints its args and env."""
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / ".venv" / "bin").mkdir(parents=True)
    shutil.copy2(CLK_RUN, checkout / "scripts" / "clk-run.sh")
    stub = checkout / ".venv" / "bin" / "clk"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'CLK_YOLO=%s\\n\' "${CLK_YOLO:-}"\n'
        'printf \'ARG=%s\\n\' "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return checkout


def _fake_id(tmp_path: Path) -> Path:
    """A fake ``id`` so the uid/gid assertions do not depend on the runner."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "id"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  -u|-g) echo 1000;;\n"
        "  *) echo 1000;;\n"
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bin_dir


def _docker_tokens(stdout: str) -> list[str]:
    return shlex.split(stdout)


def _values(tokens: list[str], flag: str) -> list[str]:
    return [tokens[i + 1] for i, part in enumerate(tokens) if part == flag and i + 1 < len(tokens)]


# ---------------------------------------------------------------------------
# clk-run.sh
# ---------------------------------------------------------------------------


def test_run_script_help(tmp_path: Path) -> None:
    checkout = _stub_checkout(tmp_path)
    result = _run_script(checkout / "scripts" / "clk-run.sh", "--help", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "--help" in result.stdout


def test_run_script_headless_shell_provider(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / ".venv" / "bin").mkdir(parents=True)
    shutil.copy2(CLK_RUN, checkout / "scripts" / "clk-run.sh")
    stub = checkout / ".venv" / "bin" / "clk"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'export PYTHONPATH="{ROOT}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
        'exec python3 -m clk_harness.cli "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)

    project = tmp_path / "project"
    project.mkdir()
    result = _run_script(
        checkout / "scripts" / "clk-run.sh",
        "--headless",
        "build a budget app",
        cwd=project,
        env_extra={"CLK_PROVIDER": "shell", "CLK_DISABLE_API": "1"},
    )
    assert result.returncode == 0, result.stderr
    slug = project / "build-a-budget-app"
    assert slug.is_dir()
    assert (slug / "PROMPT.md").is_file()


def test_native_warns_without_yolo(tmp_path: Path) -> None:
    checkout = _stub_checkout(tmp_path)
    script = checkout / "scripts" / "clk-run.sh"

    plain = _run_script(script, cwd=tmp_path)
    assert plain.returncode == 0, plain.stderr
    assert "NOT skipped" in plain.stderr
    assert "CLK_YOLO=" in plain.stdout

    with_yolo = _run_script(script, "--yolo", cwd=tmp_path)
    assert with_yolo.returncode == 0, with_yolo.stderr
    assert "NOT skipped" not in with_yolo.stderr
    assert "CLK_YOLO=1" in with_yolo.stdout
    assert "ARG=--yolo" not in with_yolo.stdout


# ---------------------------------------------------------------------------
# clk-docker.sh dry run
# ---------------------------------------------------------------------------


def test_docker_dry_run_mounts(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".config" / "clk").mkdir(parents=True)
    (home / ".config" / "clk" / "config.yaml").write_text("", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / ".mcp.json").write_text("{}", encoding="utf-8")

    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        cwd=work,
        home=home,
        env_extra={"PATH": f"{_fake_id(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    assert result.returncode == 0, result.stderr
    mounts = _values(_docker_tokens(result.stdout), "-v")
    assert f"{work}:/work" in mounts
    assert any(mount.endswith(":ro") and ".config/clk" in mount for mount in mounts)
    assert f"{work}/.mcp.json:/work/.mcp.json:ro" in mounts


def test_docker_dry_run_env_names_only(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    env_extra = {name: "" for name in KEY_VARS}
    env_extra["ANTHROPIC_API_KEY"] = "sk-ant-test"

    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        cwd=work,
        home=tmp_path / "home",
        env_extra=env_extra,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "-e ANTHROPIC_API_KEY" in out
    assert "sk-ant-test" not in out
    # Only the bare name form: no ``-e VAR=value`` anywhere.
    assert "=" not in out
    for name in KEY_VARS:
        if name != "ANTHROPIC_API_KEY":
            assert f"-e {name}" not in out


def test_docker_dry_run_mounts_only_work_and_config(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".config" / "clk").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()

    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        cwd=work,
        home=home,
        env_extra={"PATH": f"{_fake_id(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    assert result.returncode == 0, result.stderr
    tokens = _docker_tokens(result.stdout)
    mounts = _values(tokens, "-v")

    # The project folder is the only read-write mount; every other mount is ro.
    assert f"{work}:/work" in mounts
    for mount in mounts:
        if mount != f"{work}:/work":
            assert mount.endswith(":ro"), mount
    # Never the home folder itself, the docker socket, ssh keys or privileges.
    assert not any(mount.split(":", 1)[0] == str(home) for mount in mounts)
    joined = " ".join(tokens)
    assert "docker.sock" not in joined
    assert ".ssh" not in joined
    assert "--privileged" not in tokens


def test_docker_user_not_root(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        cwd=work,
        home=tmp_path / "home",
        env_extra={"PATH": f"{_fake_id(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    assert result.returncode == 0, result.stderr
    users = _values(_docker_tokens(result.stdout), "--user")
    assert users == ["1000:1000"]
    assert "root" not in users[0]


# ---------------------------------------------------------------------------
# Container mode: yolo flags and the safety-hook default
# ---------------------------------------------------------------------------


def test_yolo_flags_table_per_provider() -> None:
    from clk_harness.providers.base import YOLO_FLAGS, yolo_args

    assert YOLO_FLAGS["claude"] == ["--dangerously-skip-permissions"]
    assert any("bypass" in flag or "full-auto" in flag for flag in YOLO_FLAGS["codex"])
    assert any("yolo" in flag for flag in YOLO_FLAGS["gemini"])
    assert YOLO_FLAGS["pi"] == []
    assert "opencode" in YOLO_FLAGS

    # Native runs keep the provider's own permission prompts.
    assert yolo_args("claude", environ={}) == []
    # The container (or an explicit native --yolo) skips them.
    assert yolo_args("claude", environ={"CLK_IN_DOCKER": "1"}) == YOLO_FLAGS["claude"]
    assert yolo_args("codex", environ={"CLK_YOLO": "1"}) == YOLO_FLAGS["codex"]


def test_hook_default_off_in_container_on_native() -> None:
    from clk_harness.container import safety_hook_enabled

    assert safety_hook_enabled(environ={"CLK_IN_DOCKER": "1"}) is False
    assert safety_hook_enabled(environ={}) is True
    # The config can override either way.
    assert safety_hook_enabled({"team": {"hook": True}}, environ={"CLK_IN_DOCKER": "1"}) is True
    assert safety_hook_enabled({"team": {"hook": False}}, environ={}) is False


def test_dockerfile_installs_herdr_tmux_and_provider_clis() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for needle in (
        "herdr",
        "tmux",
        "CLK_PROVIDERS",
        "@anthropic-ai/claude-code",
        "@openai/codex",
        "@google/gemini-cli",
        "@mariozechner/pi-coding-agent",
        "opencode-ai",
        "CLK_IN_DOCKER=1",
        "USER clk",
    ):
        assert needle in text, needle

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

import pytest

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


def _fake_docker(tmp_path: Path, *, image_exists: bool = False) -> tuple[Path, Path]:
    """A fake ``docker`` that logs every call and answers ``image inspect``."""
    bin_dir = tmp_path / "docker-bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    stub = bin_dir / "docker"
    stub.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >> "$DOCKER_LOG"\n'
        'if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then\n'
        f"  exit {0 if image_exists else 1}\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bin_dir, log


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


# ---------------------------------------------------------------------------
# Fix round 1: build/pull, entrypoint, uv target, hook wiring, preset yolo
# ---------------------------------------------------------------------------


def _fake_uv(tmp_path: Path) -> tuple[Path, Path]:
    """A fake ``uv`` that logs its calls and creates the venv clk stub."""
    bin_dir = tmp_path / "uv-bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    stub = bin_dir / "uv"
    stub.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >> "$UV_LOG"\n'
        'if [ "$1" = "venv" ]; then\n'
        "  mkdir -p \"$2/bin\"\n"
        "  printf '#!/bin/sh\\necho CLK\\n' > \"$2/bin/clk\"\n"
        "  chmod +x \"$2/bin/clk\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bin_dir, log


def _config_with_providers(home: Path, *names: str) -> None:
    cfg = home / ".config" / "clk" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    lines = ["providers:"]
    for name in names:
        lines.append(f"  {name}: {{ type: cli, command: {name} }}")
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_dockerfile_entrypoint_is_absolute() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    # A relative exec-form entrypoint resolves against the container workdir
    # (/work), which has no kickoff.sh.
    assert 'ENTRYPOINT ["/app/kickoff.sh"]' in text


def test_docker_builds_missing_image_with_configured_providers(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _config_with_providers(home, "claude", "gemini", "mystery")
    work = tmp_path / "work"
    work.mkdir()
    bin_dir, log = _fake_docker(tmp_path, image_exists=False)

    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        cwd=work,
        home=home,
        env_extra={
            "PATH": f"{_fake_id(tmp_path)}{os.pathsep}{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "DOCKER_LOG": str(log),
        },
    )
    assert result.returncode == 0, result.stderr
    assert "build" in result.stderr
    assert "CLK_PROVIDERS=" in result.stderr
    assert "claude" in result.stderr
    assert "gemini" in result.stderr
    assert "mystery" not in result.stderr


def test_docker_dry_run_skips_build_when_image_exists(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    bin_dir, _ = _fake_docker(tmp_path, image_exists=True)

    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        cwd=work,
        home=home,
        env_extra={
            "PATH": f"{bin_dir}{os.pathsep}{_fake_id(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "build" not in result.stderr
    assert "pull" not in result.stderr


def test_docker_custom_image_is_never_built(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    bin_dir, _ = _fake_docker(tmp_path, image_exists=False)

    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        cwd=work,
        home=home,
        env_extra={
            "CLK_IMAGE": "example/clk:1",
            "PATH": f"{bin_dir}{os.pathsep}{_fake_id(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "build" not in result.stderr
    assert "pull" not in result.stderr


def test_run_script_uv_installs_into_the_checkout_venv(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    shutil.copy2(CLK_RUN, checkout / "scripts" / "clk-run.sh")
    bin_dir, log = _fake_uv(tmp_path)

    result = _run_script(
        checkout / "scripts" / "clk-run.sh",
        cwd=tmp_path,
        env_extra={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "UV_LOG": str(log),
        },
    )
    assert result.returncode == 0, result.stderr
    assert "CLK" in result.stdout
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == f"venv {checkout}/.venv"
    pip_line = next(line for line in lines if line.startswith("pip "))
    assert f"--python {checkout}/.venv/bin/python" in pip_line
    assert f"-e {checkout}" in pip_line


def test_run_script_preset_yolo_silences_warning(tmp_path: Path) -> None:
    checkout = _stub_checkout(tmp_path)
    result = _run_script(
        checkout / "scripts" / "clk-run.sh",
        cwd=tmp_path,
        env_extra={"CLK_YOLO": "1"},
    )
    assert result.returncode == 0, result.stderr
    assert "NOT skipped" not in result.stderr
    assert "CLK_YOLO=1" in result.stdout


def test_safety_hook_config_changes_yolo_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clk_harness.container import safety_hook_enabled
    from clk_harness.providers import base

    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    (project / ".clk").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    monkeypatch.chdir(project)

    # Native default: hook on, provider prompts kept.
    assert safety_hook_enabled() is True
    assert base.yolo_args("claude") == []

    # Container default: hook off, prompts skipped.
    assert safety_hook_enabled(environ={"CLK_IN_DOCKER": "1"}) is False
    assert base.yolo_args("gemini", environ={"CLK_IN_DOCKER": "1"}) == ["--approval-mode=yolo"]

    # The project config overrides either default.
    (project / ".clk" / "config.yaml").write_text("team:\n  hook: false\n", encoding="utf-8")
    assert safety_hook_enabled() is False
    assert base.yolo_args("codex") == base.YOLO_FLAGS["codex"]

    # An explicit config argument wins over the file.
    assert safety_hook_enabled({"team": {"hook": True}}) is True
    # An explicit --yolo still wins over the hook.
    assert base.yolo_args("claude", environ={"CLK_YOLO": "1"}) == base.YOLO_FLAGS["claude"]


def test_pytest_docker_marker_is_registered() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "markers" in text
    assert "docker:" in text


@pytest.mark.docker
def test_docker_run_sees_only_work_and_entrypoint_starts(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker not available")
    image = f"clk-test-{os.getpid()}"
    build = subprocess.run(
        [docker, "build", "-t", image, str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    if build.returncode != 0:
        pytest.skip("image build failed")
    work = tmp_path / "work"
    work.mkdir()
    (work / "marker.txt").write_text("x", encoding="utf-8")
    try:
        run = subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "--entrypoint",
                "sh",
                "-v",
                f"{work}:/work",
                "-w",
                "/work",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                image,
                "-c",
                "test -f /work/marker.txt && test ! -S /var/run/docker.sock && echo WORK-ONLY",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        assert "WORK-ONLY" in run.stdout
        help_run = subprocess.run(
            [docker, "run", "--rm", image, "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert help_run.returncode == 0, help_run.stderr
        assert "usage" in (help_run.stdout + help_run.stderr).lower()

        # A bare prompt must reach cmd_prompt through the launcher, creating
        # the slug folder in the mounted project folder (not the deprecated
        # kickoff workspace).
        prompt_run = subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "--entrypoint",
                "/app/scripts/clk",
                "-v",
                f"{work}:/work",
                "-w",
                "/work",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-e",
                "CLK_PROVIDER=shell",
                image,
                "build a budget app",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert prompt_run.returncode == 0, prompt_run.stderr
        assert (work / "build-a-budget-app" / "PROMPT.md").is_file()
    finally:
        subprocess.run([docker, "rmi", image], capture_output=True, check=False)


# ---------------------------------------------------------------------------
# Fix round 2: launcher entrypoint, trailing newline, hook environ
# ---------------------------------------------------------------------------


def test_docker_run_uses_the_clk_launcher_entrypoint(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    result = _run_script(
        CLK_DOCKER,
        "--dry-run",
        "budget",
        cwd=work,
        home=tmp_path / "home",
        env_extra={"PATH": f"{_fake_id(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    assert result.returncode == 0, result.stderr
    tokens = _docker_tokens(result.stdout)
    assert _values(tokens, "--entrypoint") == ["/app/scripts/clk"]
    # The prompt is passed through to the launcher, not to kickoff.
    assert tokens[-1] == "budget"


def test_dockerfile_sets_the_container_project_root() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ENV CLK_PROJECT_ROOT=/work" in text


def test_docker_script_ends_with_a_newline() -> None:
    assert CLK_DOCKER.read_text(encoding="utf-8").endswith("\n")


def test_safety_hook_reads_the_supplied_environ(tmp_path: Path) -> None:
    from clk_harness.container import safety_hook_enabled

    home = tmp_path / "home"
    (home / ".config" / "clk").mkdir(parents=True)
    (home / ".config" / "clk" / "config.yaml").write_text(
        "team:\n  hook: false\n", encoding="utf-8"
    )
    project = tmp_path / "project"
    (project / ".clk").mkdir(parents=True)
    (project / ".clk" / "config.yaml").write_text(
        "team:\n  hook: true\n", encoding="utf-8"
    )
    env = {"HOME": str(home), "PWD": str(project), "CLK_IN_DOCKER": "1"}
    assert safety_hook_enabled(environ=env) is True


def test_safety_hook_logs_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clk_harness import container

    home = tmp_path / "home"
    (home / ".config" / "clk").mkdir(parents=True)
    (home / ".config" / "clk" / "config.yaml").write_text(
        "providers:\n  claude: { api_key: nope }\n", encoding="utf-8"
    )
    project = tmp_path / "project"
    (project / ".clk").mkdir(parents=True)
    env = {"HOME": str(home), "PWD": str(project), "CLK_IN_DOCKER": "1"}

    warnings = []

    class _Recorder:
        def warning(self, msg, *args):
            warnings.append(msg % args if args else msg)

    monkeypatch.setattr(container, "get_logger", lambda name: _Recorder())
    assert container.safety_hook_enabled(environ=env) is False
    assert warnings

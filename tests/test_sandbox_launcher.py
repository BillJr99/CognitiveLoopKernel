"""Tests for the overnight container launcher (clk_harness.orchestration.sandbox_launcher)."""

from __future__ import annotations

import shutil
from typing import Any, Dict, List, Sequence

import pytest

from clk_harness.orchestration.sandbox_launcher import (
    SandboxLauncherError,
    build_docker_command,
    docker_runner,
    launch,
    resolve_image,
)


class FakeRunner:
    """Records the command it is given and returns a fixed exit code."""

    def __init__(self, code: int = 0) -> None:
        self.commands: List[List[str]] = []
        self.code = code

    def __call__(self, cmd: Sequence[str]) -> int:
        self.commands.append([str(part) for part in cmd])
        return self.code


def _cfg(**container: Any) -> Dict[str, Any]:
    return {"overnight": {"container": dict(container)}}


def _values(cmd: Sequence[str], flag: str) -> List[str]:
    return [cmd[i + 1] for i, part in enumerate(cmd) if part == flag]


def test_mount_only_worktree(tmp_path) -> None:
    cmd = build_docker_command(_cfg(), str(tmp_path), [], ["clk", "overnight"])
    mounts = _values(cmd, "--mount")
    assert mounts == [f"type=bind,source={tmp_path},target=/work"]


def test_no_home_no_socket() -> None:
    cmd = build_docker_command(_cfg(), "/tmp/wt", [], ["clk", "overnight"])
    assert not any("docker.sock" in part for part in cmd)
    assert not any(part.startswith("source=/home/") for part in cmd)
    assert not any(part.startswith("/home/") for part in cmd)


def test_env_by_name_only_no_values() -> None:
    cmd = build_docker_command(
        _cfg(), "/tmp/wt", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"], ["clk", "overnight"]
    )
    envs = _values(cmd, "--env")
    assert envs == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    assert all("=" not in name for name in envs)
    assert not any("sk-" in part for part in cmd)


def test_hardening_flags_present() -> None:
    cmd = build_docker_command(_cfg(), "/tmp/wt", [], ["clk", "overnight"])
    assert "--rm" in cmd
    assert _values(cmd, "--cap-drop") == ["ALL"]
    assert _values(cmd, "--security-opt") == ["no-new-privileges"]
    assert _values(cmd, "--user") == ["clk"]


def test_limits_from_config() -> None:
    cmd = build_docker_command(_cfg(memory="8g", cpus=4, pids=1024), "/tmp/wt", [], ["clk", "overnight"])
    assert _values(cmd, "--memory") == ["8g"]
    assert _values(cmd, "--cpus") == ["4"]
    assert _values(cmd, "--pids-limit") == ["1024"]


def test_allowlist_option_adds_network() -> None:
    plain = build_docker_command(_cfg(), "/tmp/wt", [], ["clk", "overnight"])
    assert "--network" not in plain
    allow = build_docker_command(
        _cfg(allow_hosts=["api.anthropic.com"]), "/tmp/wt", [], ["clk", "overnight"]
    )
    assert _values(allow, "--network") == ["clk-overnight"]


def test_missing_docker_reports_clearly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(SandboxLauncherError) as exc:
        docker_runner(["docker", "run"])
    assert "docker" in str(exc.value).lower()


def test_launch_prints_and_runs_the_command(tmp_path) -> None:
    runner = FakeRunner(code=7)
    cfg = _cfg(memory="2g")
    rc = launch(runner, cfg, str(tmp_path), ["ANTHROPIC_API_KEY"], ["clk", "overnight", "--dry-run"])
    assert rc == 7
    assert len(runner.commands) == 1
    assert runner.commands[0][0] == "docker"
    assert runner.commands[0][-1] == "--dry-run"


def test_resolve_image_default_and_config() -> None:
    assert resolve_image({}) == "clk"
    assert resolve_image(_cfg(image="clk:nightly")) == "clk:nightly"


def test_env_names_from_config() -> None:
    cmd = build_docker_command(_cfg(env_names=["ANTHROPIC_API_KEY"]), "/tmp/wt", None, ["clk", "overnight"])
    assert _values(cmd, "--env") == ["ANTHROPIC_API_KEY"]


def test_omitted_env_names_reads_config() -> None:
    cmd = build_docker_command(_cfg(env_names=["ANTHROPIC_API_KEY"]), "/tmp/wt")
    assert _values(cmd, "--env") == ["ANTHROPIC_API_KEY"]


def test_explicit_empty_list_overrides_config() -> None:
    cmd = build_docker_command(_cfg(env_names=["ANTHROPIC_API_KEY"]), "/tmp/wt", [], ["clk"])
    assert _values(cmd, "--env") == []


def test_env_names_reject_a_value_on_the_command_line() -> None:
    with pytest.raises(SandboxLauncherError):
        build_docker_command(_cfg(), "/tmp/wt", ["KEY=secret"], ["clk", "overnight"])


def test_rejection_does_not_echo_the_value() -> None:
    for names, sentinel in ((["KEY=secret"], "secret"), (["BAD NAME"], "BAD NAME")):
        with pytest.raises(SandboxLauncherError) as exc:
            build_docker_command(_cfg(), "/tmp/wt", names, ["clk"])
        assert sentinel not in str(exc.value)
    with pytest.raises(SandboxLauncherError) as exc:
        build_docker_command(_cfg(env_names=["KEY=secret"]), "/tmp/wt", None, ["clk"])
    assert "secret" not in str(exc.value)


def test_scalar_string_is_rejected_not_iterated() -> None:
    with pytest.raises(SandboxLauncherError):
        build_docker_command(_cfg(), "/tmp/wt", "ABC", ["clk", "overnight"])  # type: ignore[arg-type]


@pytest.mark.parametrize("names", [["ABC", None], ["ABC", True], ["ABC", 7]])
def test_non_string_items_are_rejected(names: list) -> None:
    with pytest.raises(SandboxLauncherError):
        build_docker_command(_cfg(), "/tmp/wt", names, ["clk", "overnight"])


def test_malformed_names_fail_before_the_runner() -> None:
    runner = FakeRunner()
    with pytest.raises(SandboxLauncherError):
        launch(runner, _cfg(env_names=["KEY=secret"]), "/tmp/wt", None, ["clk"])
    assert runner.commands == []


def test_trailing_newline_name_is_rejected() -> None:
    with pytest.raises(SandboxLauncherError):
        build_docker_command(_cfg(), "/tmp/wt", ["ABC\n"], ["clk", "overnight"])


@pytest.mark.parametrize("name", ["1BAD", "BAD NAME", "BAD-NAME", ""])
def test_env_names_reject_invalid_names(name: str) -> None:
    with pytest.raises(SandboxLauncherError):
        build_docker_command(_cfg(), "/tmp/wt", [name], ["clk", "overnight"])


@pytest.mark.parametrize("bad", ["", False, 0, {}])
def test_malformed_configured_env_names_are_rejected(bad: Any) -> None:
    runner = FakeRunner()
    with pytest.raises(SandboxLauncherError):
        launch(runner, _cfg(env_names=bad), "/tmp/wt", None, ["clk"])
    assert runner.commands == []

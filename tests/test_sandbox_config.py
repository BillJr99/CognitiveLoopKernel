"""Sandbox config resolution (slice 7, sandbox part).

No real docker, git, model or network call: the docker lookup and probe
are fakes passed straight into the resolver.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from clk_harness.orchestration import sandbox


def _host(tmp_path: Path) -> str:
    """A path that does not exist, so ``in_container`` sees a host (tests run in Docker)."""
    return str(tmp_path / "no-dockerenv")


def test_sandbox_auto_falls_back_with_warning(tmp_path: Path) -> None:
    # No docker on PATH: auto becomes none and warns exactly once.
    mode, warning = sandbox.resolve_sandbox_mode(
        {},
        dockerenv_path=_host(tmp_path),
        which=lambda name: None,
        probe=lambda: False,
    )
    assert mode == "none"
    assert warning == "Docker not found; running commands locally"


def test_sandbox_auto_uses_docker_when_available(tmp_path: Path) -> None:
    mode, warning = sandbox.resolve_sandbox_mode(
        {"sandbox": "auto"},
        dockerenv_path=_host(tmp_path),
        which=lambda name: "/usr/bin/docker" if name == "docker" else None,
        probe=lambda: True,
    )
    assert mode == "docker"
    assert warning is None


def test_sandbox_explicit_docker_still_falls_back(tmp_path: Path) -> None:
    mode, warning = sandbox.resolve_sandbox_mode(
        {"sandbox": "docker"},
        dockerenv_path=_host(tmp_path),
        which=lambda name: None,
        probe=lambda: False,
    )
    assert mode == "none"
    assert warning == "Docker not found; running commands locally"


def test_sandbox_inside_container_is_always_none(tmp_path: Path) -> None:
    # Inside CLK's own container there is no nested docker: force none and
    # never warn, even when a docker binary happens to be visible.
    mode, warning = sandbox.resolve_sandbox_mode(
        {"sandbox": "docker"},
        environ={"CLK_IN_CONTAINER": "1"},
        which=lambda name: "/usr/bin/docker",
        probe=lambda: True,
    )
    assert mode == "none"
    assert warning is None


def test_sandbox_reads_project_yaml(tmp_path: Path) -> None:
    cfg_dir = tmp_path / ".clk"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.yaml").write_text(yaml.safe_dump({"sandbox": "none"}), encoding="utf-8")
    mode, warning = sandbox.project_sandbox_mode(
        tmp_path, dockerenv_path=_host(tmp_path), which=lambda name: None
    )
    assert mode == "none"
    assert warning is None


def test_sandbox_explicit_none_never_probes_docker(tmp_path: Path) -> None:
    probed: list = []

    def _probe() -> bool:
        probed.append(True)
        return True

    mode, warning = sandbox.resolve_sandbox_mode(
        {"sandbox": "none"},
        dockerenv_path=_host(tmp_path),
        which=lambda name: "/usr/bin/docker",
        probe=_probe,
    )
    assert mode == "none"
    assert warning is None
    assert probed == []

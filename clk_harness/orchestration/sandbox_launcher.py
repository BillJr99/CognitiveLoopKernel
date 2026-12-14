"""Container launcher for hands-off (overnight) runs.

When ``clk overnight`` runs outside CLK's Docker container, it re-executes
itself inside the CLK image through one injectable docker runner
(:func:`launch`). The command mounts only the target worktree read-write at
``/work`` (never the host home or the docker socket), runs non-root with
``--cap-drop ALL``, ``--no-new-privileges``, ``--pids-limit``, ``--memory``
and ``--cpus`` from ``overnight.container``, and always passes ``--rm``.
Provider variables are passed by name only (``--env NAME``; values never
appear on the command line or in logs). When ``overnight.container.allow_hosts``
is set, a user-defined network is used; the default is the normal bridge,
with a warning in the docs.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any, Callable, List, Mapping, Optional, Sequence

from ..log import get_logger

logger = get_logger(__name__)

#: The CLK image an overnight run re-executes into.
DEFAULT_IMAGE = "clk"
#: Where the target worktree is mounted inside the container.
WORKTREE_TARGET = "/work"
#: The non-root user the container runs as (created by the Dockerfile).
CONTAINER_USER = "clk"
#: The user-defined network used when an allowlist is configured.
DEFAULT_ALLOW_NETWORK = "clk-overnight"
#: A bare environment variable name; a value (``KEY=secret``) never matches.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SandboxLauncherError(Exception):
    """The overnight container could not be launched."""


def _container_cfg(cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    """The ``overnight.container`` block, or an empty mapping."""
    return ((cfg.get("overnight") or {}).get("container") or {})


def resolve_image(cfg: Mapping[str, Any]) -> str:
    """The image name from ``overnight.container.image`` or the default."""
    return str(_container_cfg(cfg).get("image") or DEFAULT_IMAGE)


def _validated_env_names(names: Sequence[str]) -> List[str]:
    """Check every provider variable name; a value or invalid name is refused."""
    out: List[str] = []
    for name in names:
        text = str(name)
        if not _ENV_NAME_RE.match(text):
            raise SandboxLauncherError(
                f"invalid provider variable name {text!r}: expected a bare environment "
                "variable name (no '=' or spaces), so no value reaches the command line"
            )
        out.append(text)
    return out


def build_docker_command(
    cfg: Mapping[str, Any],
    worktree: str,
    env_names: Optional[Sequence[str]] = None,
    argv: Sequence[str] = (),
) -> List[str]:
    """Build the ``docker run`` argv for an overnight re-exec.

    Mounts only ``worktree`` at ``/work``; never the host home or the docker
    socket. Provider variables are passed by name only; a name carrying a
    value is refused. The container runs non-root with the hardening flags
    and the limits from ``overnight.container``, and always ``--rm``.
    """
    container = _container_cfg(cfg)
    raw = list(env_names) if env_names is not None else list(container.get("env_names") or [])
    names = _validated_env_names(raw)
    cmd = [
        "docker", "run", "--rm",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", CONTAINER_USER,
        "--pids-limit", str(container.get("pids") or 512),
        "--memory", str(container.get("memory") or "4g"),
        "--cpus", str(container.get("cpus") or 2),
        "--mount", f"type=bind,source={worktree},target={WORKTREE_TARGET}",
        "--workdir", WORKTREE_TARGET,
    ]
    for name in names:
        cmd += ["--env", str(name)]
    if container.get("allow_hosts"):
        cmd += ["--network", str(container.get("network") or DEFAULT_ALLOW_NETWORK)]
    cmd.append(resolve_image(cfg))
    cmd += [str(part) for part in argv]
    return cmd


def docker_runner(cmd: Sequence[str]) -> int:
    """The default runner: run docker, with a clear error when it is missing."""
    if shutil.which("docker") is None:
        raise SandboxLauncherError(
            "docker was not found on PATH; overnight mode re-executes inside the CLK container"
        )
    try:
        return subprocess.run([str(part) for part in cmd], check=False).returncode
    except FileNotFoundError as exc:
        raise SandboxLauncherError(
            "docker was not found on PATH; overnight mode re-executes inside the CLK container"
        ) from exc


def launch(
    runner: Callable[[Sequence[str]], Any],
    cfg: Mapping[str, Any],
    worktree: str,
    env_names: Optional[Sequence[str]] = None,
    argv: Sequence[str] = (),
) -> Any:
    """Print the exact command (env names only) and run it through ``runner``."""
    cmd = build_docker_command(cfg, worktree, env_names, argv)
    logger.info("overnight container: %s", " ".join(cmd))
    return runner(cmd)

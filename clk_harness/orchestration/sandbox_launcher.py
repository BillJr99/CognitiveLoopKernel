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
from collections.abc import Sequence as _SequenceABC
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


def _validated_env_names(names: Sequence[Any]) -> List[str]:
    """Check every provider variable name; a value or invalid name is refused.

    The exception names the offending index, never the item, so a rejected
    value cannot reach a traceback or the log.
    """
    out: List[str] = []
    for index, name in enumerate(names):
        if not isinstance(name, str):
            raise SandboxLauncherError(
                f"invalid provider variable at index {index}: expected a string "
                f"environment variable name, got {type(name).__name__}"
            )
        if _ENV_NAME_RE.fullmatch(name) is None:
            raise SandboxLauncherError(
                f"invalid provider variable name at index {index}: expected a bare "
                "environment variable name (no '=' or spaces), so no value reaches "
                "the command line"
            )
        out.append(name)
    return out


def _env_name_list(cfg: Mapping[str, Any], env_names: Optional[Sequence[str]]) -> List[str]:
    """The provider variable names to pass, validated as a collection of strings.

    A bare string is a malformed collection (it would otherwise iterate into
    single characters); ``None`` falls back to ``overnight.container.env_names``.
    """
    container = _container_cfg(cfg)
    raw = container.get("env_names", []) if env_names is None else env_names
    if isinstance(raw, (str, bytes)) or not isinstance(raw, _SequenceABC):
        raise SandboxLauncherError(
            "provider variable names must be a sequence of strings (a bare string or scalar is not a list)"
        )
    return _validated_env_names(list(raw))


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
    names = _env_name_list(cfg, env_names)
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


def docker_runner_background(cmd: Sequence[str], *, log_path: Optional[str] = None) -> "subprocess.Popen[Any]":
    """Start docker without waiting; stdout/stderr go to ``log_path`` (or /dev/null)."""
    if shutil.which("docker") is None:
        raise SandboxLauncherError(
            "docker was not found on PATH; overnight mode re-executes inside the CLK container"
        )
    handle_out: Any = None
    if log_path:
        try:
            handle_out = open(log_path, "ab")
        except OSError as exc:
            raise SandboxLauncherError(
                f"could not open the overnight log file {log_path}: {exc}"
            ) from exc
    try:
        handle = subprocess.Popen(
            [str(part) for part in cmd],
            stdin=subprocess.DEVNULL,
            stdout=handle_out if handle_out is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        if handle_out is not None:
            handle_out.close()
        return handle
    except OSError as exc:
        if handle_out is not None:
            handle_out.close()
        raise SandboxLauncherError(
            "docker was not found on PATH; overnight mode re-executes inside the CLK container"
        ) from exc


def launch_background(
    runner: Callable[..., Any],
    cfg: Mapping[str, Any],
    worktree: str,
    env_names: Optional[Sequence[str]] = None,
    argv: Sequence[str] = (),
    *,
    log_path: Optional[str] = None,
) -> Any:
    """Start the container and return the background handle promptly."""
    cmd = build_docker_command(cfg, worktree, env_names, argv)
    logger.info("overnight container: %s", " ".join(cmd))
    return runner(cmd, log_path=log_path)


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

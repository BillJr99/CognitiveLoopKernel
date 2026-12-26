"""Container guard for hands-off (overnight) runs.

Overnight mode may only run inside CLK's Docker container, where a runaway
loop can only hurt a throwaway filesystem. :func:`in_container` is true
when ``CLK_IN_CONTAINER=1`` (set in the Dockerfile) or ``/.dockerenv``
exists. :func:`require_container` raises :class:`SandboxRefused` outside
the container unless the explicit opt-out flag (or
``CLK_OVERNIGHT_UNSANDBOXED=1``) is given, and returns a loud warning
string the caller records in the run notes and end-state.

No docker needed to test: pass ``environ`` and ``dockerenv_path`` fakes.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Tuple

from ..log import get_logger

logger = get_logger(__name__)

#: Set to ``1`` in the Dockerfile; marks CLK's own container.
MARKER_ENV = "CLK_IN_CONTAINER"
#: Present in almost every Docker container; the fallback marker.
MARKER_FILE = "/.dockerenv"
#: Explicit opt-out for runs outside the container (tests, debugging).
OVERRIDE_ENV = "CLK_OVERNIGHT_UNSANDBOXED"
#: CLI spelling of the same opt-out (wired by the surfaces slice).
OVERRIDE_FLAG = "--i-know-this-is-unsandboxed"
#: Printed when a run wants Docker but Docker is not usable on this host.
DOCKER_MISSING_WARNING = "Docker not found; running commands locally"


def _probe_docker() -> bool:
    """True when ``docker info`` answers successfully."""
    try:
        result = subprocess.run(
            ["docker", "info"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def docker_available(
    *,
    which: Optional[Callable[[str], Optional[str]]] = None,
    probe: Optional[Callable[[], bool]] = None,
) -> bool:
    """True when a docker binary is on PATH and ``docker info`` works."""
    finder = shutil.which if which is None else which
    if finder("docker") is None:
        return False
    checker = _probe_docker if probe is None else probe
    return bool(checker())


class SandboxRefused(Exception):
    """An overnight run was refused outside the container."""


@dataclass
class SandboxedRun:
    """One sandboxed script run.

    ``insufficient`` means the script did not run or gave no usable verdict:
    no policy, no script, no worktree, a denied or asking command, a timeout
    or a crash. It is never a pass and never a fail.
    """

    returncode: Optional[int]
    output: str
    insufficient: bool
    reason: str = ""
    stderr: str = ""


#: The only environment a checker script ever sees. Never a provider key.
_CHECKER_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}


def _checker_env(scratch: Path) -> dict:
    """A short allow-list environment: PATH, HOME=scratch, LANG. Nothing else."""
    return {
        "PATH": os.environ.get("PATH", _CHECKER_ENV["PATH"]),
        "HOME": str(scratch),
        "LANG": os.environ.get("LANG", _CHECKER_ENV["LANG"]),
    }


def _checker_container_command(
    worktree: Path, script_name: str, scratch: Path, image: str
) -> list:
    """The throwaway container: no network, read-only worktree, scratch writable."""
    return [
        "docker", "run", "--rm",
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "clk",
        "--pids-limit", "256",
        "--memory", "1g",
        "--cpus", "1",
        "--mount", f"type=bind,source={worktree},target=/work,readonly",
        "--mount", f"type=bind,source={scratch},target=/scratch",
        "--workdir", "/work",
        "--entrypoint", "python3",
        "--env", f"PATH={_CHECKER_ENV['PATH']}",
        "--env", "HOME=/scratch",
        "--env", f"LANG={_CHECKER_ENV['LANG']}",
        image,
        f"/scratch/{script_name}",
    ]


def _default_container_runner(cmd) -> "subprocess.CompletedProcess":
    return subprocess.run([str(part) for part in cmd], capture_output=True, text=True, check=False)


def run_sandboxed(
    script: Path,
    worktree: Path,
    *,
    timeout: int = 120,
    policy: Any = None,
    environ: Optional[Mapping[str, str]] = None,
    dockerenv_path: Optional[str] = None,
    in_container_fn: Optional[Callable[..., bool]] = None,
    docker_available_fn: Optional[Callable[[], bool]] = None,
    container_runner: Optional[Callable[[list], "subprocess.CompletedProcess"]] = None,
    image: str = "clk",
) -> SandboxedRun:
    """Run [script] in [worktree] behind a real boundary, with a timeout.

    The script runs only when a boundary exists: already inside CLK's
    container, or a throwaway container with no network, the worktree mounted
    read-only, a writable scratch dir and the short allow-list environment.
    Otherwise the result is insufficient ("no sandbox") and the script does
    not run at all. A denied or asking command, a timeout or a crash is also
    insufficient. The verdict is read from stdout only.
    """
    script = Path(script)
    worktree = Path(worktree)
    if policy is None:
        return SandboxedRun(None, "", True, "no policy")
    if not script.is_file():
        return SandboxedRun(None, "", True, "no script")
    if not worktree.is_dir():
        return SandboxedRun(None, "", True, "no worktree")
    verdict = policy.check(action="shell", target=f"{sys.executable} {shlex.quote(str(script))}")
    if not verdict.allowed:
        return SandboxedRun(None, "", True, verdict.reason or "policy refused")

    scratch = Path(tempfile.mkdtemp(prefix="clk-checker-"))
    try:
        # The container runs as the non-root clk user, so the scratch dir must
        # be writable by it.
        try:
            os.chmod(scratch, 0o777)
        except OSError:
            pass
        inside = (in_container_fn or in_container)(
            environ=environ, dockerenv_path=dockerenv_path,
        )
        if inside:
            try:
                r = subprocess.run(
                    [sys.executable, str(script)], cwd=str(worktree),
                    capture_output=True, text=True, timeout=timeout,
                    env=_checker_env(scratch),
                )
            except subprocess.TimeoutExpired:
                return SandboxedRun(None, "", True, "timeout")
            except Exception as exc:
                return SandboxedRun(None, "", True, str(exc))
            return SandboxedRun(r.returncode, r.stdout or "", False, "", r.stderr or "")

        available = (docker_available_fn or docker_available)()
        if not available:
            return SandboxedRun(None, "", True, "no sandbox")
        staged = scratch / script.name
        try:
            staged.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception as exc:
            return SandboxedRun(None, "", True, f"could not stage the script: {exc}")
        cmd = _checker_container_command(worktree, staged.name, scratch, image)
        runner = container_runner or _default_container_runner
        try:
            r = runner(cmd)
        except Exception as exc:
            return SandboxedRun(None, "", True, str(exc))
        return SandboxedRun(r.returncode, r.stdout or "", False, "", r.stderr or "")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def in_container(
    *,
    environ: Optional[Mapping[str, str]] = None,
    dockerenv_path: Optional[str] = None,
) -> bool:
    """True inside CLK's container: the env marker or the dockerenv file."""
    env = environ if environ is not None else os.environ
    if env.get(MARKER_ENV) == "1":
        return True
    try:
        return Path(dockerenv_path if dockerenv_path is not None else MARKER_FILE).exists()
    except OSError:
        return False


def resolve_sandbox_mode(
    cfg: Mapping[str, Any],
    *,
    environ: Optional[Mapping[str, str]] = None,
    dockerenv_path: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    probe: Optional[Callable[[], bool]] = None,
) -> Tuple[str, Optional[str]]:
    """Resolve ``sandbox: docker|none|auto`` to the mode a run should use.

    Returns ``(mode, warning)``. Inside CLK's own container the answer is
    always ``none`` (no nested Docker). ``auto`` picks Docker when it is
    usable and otherwise falls back to ``none`` with
    :data:`DOCKER_MISSING_WARNING`. An explicit ``docker`` falls back the
    same way when Docker is missing.
    """
    if in_container(environ=environ, dockerenv_path=dockerenv_path):
        return "none", None
    raw = str((cfg or {}).get("sandbox") or "auto").strip().lower()
    # An explicit opt-out must not pay for a docker probe it will discard.
    if raw == "none":
        return "none", None
    available = docker_available(which=which, probe=probe)
    if available:
        return "docker", None
    return "none", DOCKER_MISSING_WARNING


def project_sandbox_mode(
    root: Path,
    *,
    environ: Optional[Mapping[str, str]] = None,
    dockerenv_path: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    probe: Optional[Callable[[], bool]] = None,
) -> Tuple[str, Optional[str]]:
    """Resolve the sandbox mode from the project's YAML config."""
    from ..user_config import load_config

    cfg = load_config(Path(root))
    return resolve_sandbox_mode(
        cfg,
        environ=environ,
        dockerenv_path=dockerenv_path,
        which=which,
        probe=probe,
    )


def require_container(
    *,
    allow_override: bool = False,
    environ: Optional[Mapping[str, str]] = None,
    dockerenv_path: Optional[str] = None,
) -> Optional[str]:
    """Refuse an overnight run outside the container; None when allowed.

    Returns a loud warning string when the run proceeds on an explicit
    override (``allow_override`` or ``CLK_OVERNIGHT_UNSANDBOXED=1``);
    returns None inside the container.
    """
    if in_container(environ=environ, dockerenv_path=dockerenv_path):
        return None
    env = environ if environ is not None else os.environ
    if allow_override or env.get(OVERRIDE_ENV) == "1":
        warning = (
            "UNSANDBOXED overnight run: not inside CLK's Docker container "
            f"(explicit override via {OVERRIDE_FLAG} or {OVERRIDE_ENV}=1). "
            "A runaway loop can change this host: watch it closely."
        )
        logger.warning("overnight: %s", warning)
        return warning
    raise SandboxRefused(
        "overnight mode refuses to run outside CLK's Docker container "
        "(no CLK_IN_CONTAINER=1, no /.dockerenv). If you really mean it, "
        f"pass {OVERRIDE_FLAG} or set {OVERRIDE_ENV}=1."
    )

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
from pathlib import Path
from typing import Mapping, Optional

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


class SandboxRefused(Exception):
    """An overnight run was refused outside the container."""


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

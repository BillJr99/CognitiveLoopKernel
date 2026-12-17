"""Container detection and the safety-hook default.

The Docker image sets ``CLK_IN_DOCKER=1``; native runs do not set it. The
safety hook defaults to ON for native runs and OFF inside the container,
because the container boundary already isolates the run. A config value
(``team.hook``) overrides either default.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .log import get_logger


def in_docker(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Return True when the run is inside the clk container."""
    env = os.environ if environ is None else environ
    return env.get("CLK_IN_DOCKER") == "1"


def _config_hook(environ: Mapping[str, str]) -> Optional[bool]:
    """Read ``team.hook`` from the merged user/project config, if present."""
    try:
        from .config import find_project_root
        from .user_config import load_config

        # A caller-supplied environment also supplies the project location; the
        # process environment keeps using the real cwd (PWD can go stale after
        # os.chdir).
        if environ is os.environ:
            root = find_project_root()
        else:
            start = environ.get("PWD")
            root = find_project_root(Path(start)) if start else find_project_root()
        config = load_config(root, environ=environ)
    except Exception as exc:
        get_logger(__name__).warning(
            "could not read team.hook from the config: %s", exc
        )
        return None
    team = config.get("team") if isinstance(config, dict) else None
    if isinstance(team, dict) and isinstance(team.get("hook"), bool):
        return team["hook"]
    return None


def safety_hook_enabled(
    config: Optional[Dict[str, Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    """Resolve the safety-hook default, honoring an explicit config override."""
    env = os.environ if environ is None else environ
    if isinstance(config, dict):
        team = config.get("team")
        if isinstance(team, dict) and isinstance(team.get("hook"), bool):
            return team["hook"]
    else:
        override = _config_hook(env)
        if override is not None:
            return override
    return not in_docker(env)

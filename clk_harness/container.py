"""Container detection and the safety-hook default.

The Docker image sets ``CLK_IN_DOCKER=1``; native runs do not set it. The
safety hook defaults to ON for native runs and OFF inside the container,
because the container boundary already isolates the run. A config value
(``team.hook``) overrides either default.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional


def in_docker(environ: Optional[Dict[str, str]] = None) -> bool:
    """Return True when the run is inside the clk container."""
    env = os.environ if environ is None else environ
    return env.get("CLK_IN_DOCKER") == "1"


def safety_hook_enabled(
    config: Optional[Dict[str, Any]] = None,
    environ: Optional[Dict[str, str]] = None,
) -> bool:
    """Resolve the safety-hook default, honoring an explicit config override."""
    if isinstance(config, dict):
        team = config.get("team")
        if isinstance(team, dict) and isinstance(team.get("hook"), bool):
            return team["hook"]
    return not in_docker(environ)

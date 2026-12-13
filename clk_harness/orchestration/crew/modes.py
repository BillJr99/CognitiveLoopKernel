"""Per-project ship modes for crew tasks.

``crew.ship_mode`` says where finished work goes: ``local-only`` (stay on the
machine) or ``direct-pr`` (push a branch and open a PR). Modifiers travel in
the same string (``direct-pr+yolo branch=feat/ pr=manual``); every structured
key is optional and overrides the string when both are set. A task whose mode
is the ``local-only`` default defers to the project string; any other task
mode wins. The read-only ``scout`` shape always stays local.

Pure data: no git calls, no processes, no network, no model calls.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from ...log import get_logger
from .state import CrewTask

logger = get_logger(__name__)

#: Ship modes a project or task may name.
MODE_LOCAL_ONLY = "local-only"
MODE_DIRECT_PR = "direct-pr"
_KNOWN_MODES = (MODE_LOCAL_ONLY, MODE_DIRECT_PR)

#: Defaults for the ``crew`` block in clk.config.json; every key optional.
DEFAULT_SHIP_MODE = MODE_LOCAL_ONLY
DEFAULT_YOLO = False
DEFAULT_BRANCH_PREFIX = "clk/"
DEFAULT_PR_MANUAL = False


@dataclass
class ShipPolicy:
    """The effective ship policy for one task."""

    mode: str = MODE_LOCAL_ONLY
    #: Merge without asking.
    yolo: bool = DEFAULT_YOLO
    #: Branch prefix for pushed work.
    branch_prefix: str = DEFAULT_BRANCH_PREFIX
    #: The crewmate writes the PR title and body itself.
    pr_manual: bool = DEFAULT_PR_MANUAL


def parse_mode(spec: Optional[str]) -> ShipPolicy:
    """Parse ``'direct-pr+yolo branch=feat/ pr=manual'`` into a policy.

    Unknown modes fall back to ``local-only`` with a warning; unknown
    modifiers and keys are ignored with a warning.
    """
    policy = ShipPolicy()
    if not spec or not spec.strip():
        return policy
    tokens = spec.split()
    head, *rest = tokens
    parts = head.split("+")
    mode = parts[0].lower()
    if mode in _KNOWN_MODES:
        policy.mode = mode
    else:
        logger.warning("crew: unknown ship mode %r, falling back to %s", parts[0], MODE_LOCAL_ONLY)
    for modifier in parts[1:]:
        if modifier.lower() == "yolo":
            policy.yolo = True
        else:
            logger.warning("crew: unknown ship modifier %r, ignoring", modifier)
    for token in rest:
        if "=" not in token:
            logger.warning("crew: ignoring ship option without '=': %r", token)
            continue
        key, _, value = token.partition("=")
        key = key.lower()
        if key == "branch":
            if value:
                policy.branch_prefix = value
            else:
                logger.warning("crew: ignoring empty branch= prefix")
        elif key == "pr":
            if value.lower() == "manual":
                policy.pr_manual = True
            else:
                logger.warning("crew: unknown pr= value %r, ignoring", value)
        else:
            logger.warning("crew: unknown ship option %r, ignoring", key)
    return policy


def effective_policy(clk_cfg: Dict[str, Any], task: CrewTask) -> ShipPolicy:
    """The ship policy for one task: project default, task override.

    The project string comes from ``clk_cfg["crew"]["ship_mode"]`` (every
    key optional); explicit ``yolo`` / ``branch_prefix`` / ``pr_manual``
    keys beat the same modifiers packed in the string. A task whose mode
    is empty or the ``local-only`` default defers to the project string;
    any other task mode wins as its own spec. ``scout`` tasks are
    read-only investigations and always stay local-only.
    """
    block = clk_cfg.get("crew") or {}
    if not isinstance(block, dict):
        logger.warning("crew: ignoring non-object crew block")
        block = {}
    raw_ship = block.get("ship_mode", DEFAULT_SHIP_MODE)
    ship_mode = raw_ship if isinstance(raw_ship, str) and raw_ship.strip() else DEFAULT_SHIP_MODE
    task_mode = (task.mode or "").strip()
    spec = task.mode if task_mode and task_mode.lower() != MODE_LOCAL_ONLY else ship_mode
    policy = parse_mode(spec)
    if "yolo" in block:
        policy.yolo = bool(block["yolo"])
    if "branch_prefix" in block:
        prefix = block["branch_prefix"]
        if isinstance(prefix, str) and prefix:
            policy.branch_prefix = prefix
        else:
            logger.warning("crew: ignoring empty branch_prefix")
    if "pr_manual" in block:
        policy.pr_manual = bool(block["pr_manual"])
    if task.shape == "scout":
        policy.mode = MODE_LOCAL_ONLY
    return policy

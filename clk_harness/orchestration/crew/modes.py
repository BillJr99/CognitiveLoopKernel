"""Per-project ship modes for crew tasks.

``crew.ship_mode`` says where finished work goes: ``local-only`` (stay on the
machine) or ``direct-pr`` (push a branch and open a PR). Modifiers travel in
the same string (``direct-pr+yolo branch=feat/ pr=manual``). Every structured
key is optional: a key present in the block overrides the string, and a
modifier named in the task string overrides both. A task whose mode is the
``local-only`` default defers to the project string; any other task mode wins.
The read-only ``scout`` shape always stays local.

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


def _parse_with_explicit(spec: Optional[str]) -> tuple[ShipPolicy, set]:
    """Parse a mode spec, reporting which modifiers the string set itself."""
    policy = ShipPolicy()
    explicit: set = set()
    if not spec or not spec.strip():
        return policy, explicit
    tokens = spec.split()
    head, *rest = tokens
    parts = head.split("+")
    mode = parts[0].lower()
    if mode in _KNOWN_MODES:
        policy.mode = mode
    else:
        logger.warning("crew: unknown ship mode %r, falling back to %s", parts[0], MODE_LOCAL_ONLY)
        return policy, explicit
    for modifier in parts[1:]:
        if modifier.lower() == "yolo":
            policy.yolo = True
            explicit.add("yolo")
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
                explicit.add("branch_prefix")
            else:
                logger.warning("crew: ignoring empty branch= prefix")
        elif key == "pr":
            if value.lower() == "manual":
                policy.pr_manual = True
                explicit.add("pr_manual")
            else:
                logger.warning("crew: unknown pr= value %r, ignoring", value)
        else:
            logger.warning("crew: unknown ship option %r, ignoring", key)
    return policy, explicit


def parse_mode(spec: Optional[str]) -> ShipPolicy:
    """Parse ``'direct-pr+yolo branch=feat/ pr=manual'`` into a policy.

    Unknown modes fall back to ``local-only`` with a warning; unknown
    modifiers and keys are ignored with a warning.
    """
    policy, _ = _parse_with_explicit(spec)
    return policy


def effective_policy(clk_cfg: Dict[str, Any], task: CrewTask) -> ShipPolicy:
    """The ship policy for one task: project default, task override.

    Layering, weakest first: built-in defaults, then the project
    ``ship_mode`` string, then explicitly present project structured keys,
    then the task spec's own explicit fields when its mode is not the
    ``local-only`` default. Presence is explicitness: generated defaults
    carry no structured keys, so any key found in the block beats the
    string, and any modifier named in the task string beats both.
    ``local-only`` always implies no yolo and no manual PR — that clamps
    unknown modes and read-only ``scout`` tasks alike.
    """
    block = clk_cfg.get("crew") or {}
    if not isinstance(block, dict):
        logger.warning("crew: ignoring non-object crew block")
        block = {}
    raw_ship = block.get("ship_mode", DEFAULT_SHIP_MODE)
    ship_mode = raw_ship if isinstance(raw_ship, str) and raw_ship.strip() else DEFAULT_SHIP_MODE
    policy, _ = _parse_with_explicit(ship_mode)
    for key, field in (
        ("yolo", "yolo"),
        ("branch_prefix", "branch_prefix"),
        ("pr_manual", "pr_manual"),
    ):
        if key not in block:
            continue
        value = block[key]
        if field == "branch_prefix":
            if not isinstance(value, str) or not value:
                logger.warning("crew: ignoring empty branch_prefix")
                continue
            policy.branch_prefix = value
        else:
            setattr(policy, field, bool(value))
    task_mode = (task.mode or "").strip()
    if task_mode and task_mode.lower() != MODE_LOCAL_ONLY:
        task_policy, task_explicit = _parse_with_explicit(task_mode)
        policy.mode = task_policy.mode
        for field in ("yolo", "branch_prefix", "pr_manual"):
            if field in task_explicit:
                setattr(policy, field, getattr(task_policy, field))
    if task.shape == "scout":
        policy.mode = MODE_LOCAL_ONLY
    if policy.mode == MODE_LOCAL_ONLY:
        policy.yolo = False
        policy.pr_manual = False
    return policy


def effective_crew_policy(crew_block: Dict[str, Any], task: CrewTask) -> ShipPolicy:
    """Resolve one project's ``crew`` block against a task.

    The same block is stored under ``clk_cfg['crew']`` in some callers and passed
    bare in others; wrapping it here keeps both shapes resolving identically.
    """
    return effective_policy({"crew": dict(crew_block or {})}, task)

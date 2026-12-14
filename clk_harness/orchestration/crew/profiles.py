"""Per-task harness dispatch profiles for crew tasks.

``crew.profiles`` maps a profile name to its harness settings; ``crew.routing``
maps a task kind (``ship``, ``scout``, ``review``, ``docs``, ``overnight``,
``default``) to a profile. :func:`resolve_profile` picks the winner:
explicit override first, then the routed profile, then ``default``, then the
built-in default. An ``agents.json`` per-agent provider pin arrives as an
override mapping (``{"provider": ...}``) and wins over the profile.

No processes, no network, no model calls.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Union

from ...log import get_logger

logger = get_logger(__name__)

#: Profile used when routing names nothing usable.
DEFAULT_PROFILE_NAME = "default"


@dataclass
class DispatchProfile:
    """Where and how one crew task runs."""

    provider: Optional[str] = None
    model: Optional[str] = None
    launcher: str = "pi"
    backend: str = "auto"
    timeout_s: Optional[int] = None


def _coerce_profile(raw: Any, name: str) -> DispatchProfile:
    if not isinstance(raw, dict):
        logger.warning("crew: profile %r is not an object, using defaults", name)
        return DispatchProfile()
    launcher = raw.get("launcher", "pi")
    if not isinstance(launcher, str) or not launcher:
        logger.warning("crew: profile %r has a bad launcher, using 'pi'", name)
        launcher = "pi"
    backend = raw.get("backend", "auto")
    if not isinstance(backend, str) or not backend:
        logger.warning("crew: profile %r has a bad backend, using 'auto'", name)
        backend = "auto"
    timeout = raw.get("timeout_s")
    if timeout is not None:
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            logger.warning("crew: profile %r has a bad timeout_s, ignoring", name)
            timeout = None
    provider = raw.get("provider")
    model = raw.get("model")
    return DispatchProfile(
        provider=str(provider) if provider is not None else None,
        model=str(model) if model is not None else None,
        launcher=launcher,
        backend=backend,
        timeout_s=timeout,
    )


def resolve_profile(
    clk_cfg: Optional[Dict[str, Any]],
    task_kind: str,
    override: Optional[Union[str, Mapping[str, Any]]] = None,
) -> DispatchProfile:
    """Return the effective dispatch profile for a task kind.

    Precedence: an override mapping (the ``agents.json`` provider pin
    arrives this way) beats an override profile name, which beats the
    routed profile, which beats ``default``, which beats the built-in
    default. Unknown names warn and fall back.
    """
    block = (clk_cfg or {}).get("crew") or {}
    if not isinstance(block, dict):
        logger.warning("crew: ignoring non-object crew block")
        block = {}
    profiles = block.get("profiles") or {}
    if not isinstance(profiles, dict):
        logger.warning("crew: ignoring non-object crew.profiles")
        profiles = {}
    routing = block.get("routing") or {}
    if not isinstance(routing, dict):
        logger.warning("crew: ignoring non-object crew.routing")
        routing = {}

    name: Optional[str] = None
    pin: Optional[Mapping[str, Any]] = None
    if isinstance(override, Mapping):
        pin = override
    elif isinstance(override, str) and override:
        name = override
    elif override is not None:
        logger.warning("crew: ignoring non-string, non-mapping override %r", override)

    if name is None:
        routed = routing.get(task_kind, routing.get("default", DEFAULT_PROFILE_NAME))
        name = str(routed) if isinstance(routed, str) and routed else DEFAULT_PROFILE_NAME

    raw = profiles.get(name)
    if not isinstance(raw, dict):
        if name != DEFAULT_PROFILE_NAME:
            logger.warning("crew: unknown profile %r, falling back to %r", name, DEFAULT_PROFILE_NAME)
        raw = profiles.get(DEFAULT_PROFILE_NAME)
        if not isinstance(raw, dict):
            if name != DEFAULT_PROFILE_NAME or profiles.get(DEFAULT_PROFILE_NAME) is not None:
                logger.warning("crew: no usable default profile, using built-ins")
            raw = {}
    profile = _coerce_profile(raw, name)

    if pin:
        for field in ("provider", "model", "launcher", "backend", "timeout_s"):
            if field not in pin or pin[field] is None:
                continue
            value = pin[field]
            if field == "timeout_s":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    logger.warning("crew: ignoring bad pinned timeout_s %r", pin[field])
                    continue
            elif not isinstance(value, str) or not value:
                logger.warning("crew: ignoring bad pinned %s %r", field, value)
                continue
            setattr(profile, field, value)
    return profile

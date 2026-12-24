"""Quota monitor and holds.

A provider at or above its ``hold_at`` fraction (0.95 by default) takes no new
work until it drops. A rate-limited provider is swapped for its fallback at
once rather than waiting. Readers cover both API usage and the recorded spend.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

DEFAULT_HOLD_AT = 0.95

#: HTTP status that means "slow down now".
RATE_LIMIT_STATUS = 429


@dataclass
class Usage:
    """How much of a provider's allowance is spent, as a 0..1 fraction."""

    provider: str
    used: float = 0.0
    limit: float = 0.0
    source: str = ""

    @property
    def fraction(self) -> float:
        if self.limit <= 0:
            return self.used
        return self.used / self.limit


@dataclass
class QuotaMonitor:
    """Tracks usage per provider and decides who is held."""

    hold_at: float = DEFAULT_HOLD_AT
    usage: Dict[str, Usage] = field(default_factory=dict)
    rate_limited: Dict[str, bool] = field(default_factory=dict)
    #: A provider's own ``hold_at`` replaces the global default.
    per_provider_hold_at: Dict[str, float] = field(default_factory=dict)

    def set_usage(self, usage: Usage) -> None:
        self.usage[usage.provider] = usage

    def mark_rate_limited(self, provider: str, *, limited: bool = True) -> None:
        self.rate_limited[provider] = limited

    def is_held(self, provider: str) -> Optional[str]:
        """The reason a provider takes no work, or None when it is free."""
        if self.rate_limited.get(provider):
            return "rate limited"
        entry = self.usage.get(provider)
        ceiling = self.per_provider_hold_at.get(provider, self.hold_at)
        if entry is not None and entry.fraction >= ceiling:
            return f"at {entry.fraction:.0%} of its allowance (hold at {ceiling:.0%})"
        return None

    def holds(self, providers: Sequence[str]) -> Dict[str, str]:
        return {
            name: reason
            for name in providers
            if (reason := self.is_held(name)) is not None
        }

    def filter_free(self, providers: Sequence[str]) -> List[str]:
        return [name for name in providers if self.is_held(name) is None]


def swap_on_rate_limit(
    provider: str,
    candidates: Sequence[str],
    monitor: QuotaMonitor,
) -> Optional[str]:
    """The first candidate that is neither rate-limited nor held, if any."""
    for name in candidates:
        if monitor.is_held(name) is None:
            return name
    return None


def read_api_usage(path: Path, provider: str) -> Optional[Usage]:
    """Read one provider's usage from a JSON file shaped like ``{name: {used, limit}}``."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    block = data.get(provider) if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return None
    try:
        return Usage(
            provider=provider,
            used=float(block.get("used", 0.0)),
            limit=float(block.get("limit", 0.0)),
            source=str(path),
        )
    except (TypeError, ValueError):
        return None


def read_spend(spend: Dict[str, float], provider: str, limit: float) -> Usage:
    """Turn a recorded USD spend mapping into a :class:`Usage`."""
    return Usage(provider=provider, used=float(spend.get(provider, 0.0)), limit=float(limit), source="pricing")


def from_config(config: Dict[str, Any]) -> QuotaMonitor:
    """Build a monitor from ``routing.*`` and ``providers.<n>.hold_at``."""
    routing = config.get("routing") if isinstance(config, dict) else None
    hold_at = DEFAULT_HOLD_AT
    if isinstance(routing, dict):
        raw = routing.get("hold_at")
        if isinstance(raw, (int, float)):
            hold_at = float(raw)
    providers = config.get("providers") if isinstance(config, dict) else None
    thresholds: Dict[str, float] = {}
    if isinstance(providers, dict):
        for name, block in providers.items():
            if isinstance(block, dict) and isinstance(block.get("hold_at"), (int, float)):
                thresholds[name] = float(block["hold_at"])
    return QuotaMonitor(hold_at=hold_at, per_provider_hold_at=thresholds)

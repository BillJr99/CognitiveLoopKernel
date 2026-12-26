"""Cost-tier routing: cheapest capable, allowed, unheld provider."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from ..pricing import lookup

#: Data classes a card may carry. ``restricted`` is the tightest.
DATA_CLASSES = ("public", "private", "restricted")

#: Roles the routing function serves. ``plan`` prefers strength over cost.
ROLES = ("code", "plan", "review")


class NoProviderAvailable(Exception):
    """No provider can take this work under its constraints."""


@dataclass
class Provider:
    """One routable provider entry from the config."""

    name: str
    tier: str = "metered"
    cost_rank: Optional[int] = None
    data: Sequence[str] = ("public",)
    roles: Sequence[str] = ROLES
    fallbacks: Sequence[str] = ()
    model: str = ""
    pricing_overrides: Dict[str, Any] = field(default_factory=dict)
    local: bool = False

    def allows(self, data_class: str) -> bool:
        return data_class in self.data


@dataclass
class RoutingDecision:
    provider: str
    reason: str = ""


def _cost(provider: Provider) -> float:
    """Effective cost key: an explicit rank wins, then the pricing table."""
    if provider.cost_rank is not None:
        return float(provider.cost_rank)
    price = lookup(provider.name, provider.model or None, provider.pricing_overrides)
    # Blended per-token cost, small enough to compare and stable as a sort key.
    return round(price.input_per_1k + price.output_per_1k, 6)


def _strength(provider: Provider) -> float:
    """Strength key for planning: local first is wrong, so invert cost."""
    return -_cost(provider)


def pick(
    role: str,
    data_class: str = "public",
    providers: Sequence[Provider] = (),
    holds: Optional[Dict[str, str]] = None,
    *,
    allowed: Optional[Sequence[str]] = None,
) -> RoutingDecision:
    """Choose one provider for ``role``.

    ``restricted`` work goes only to a provider that lists it; when none does
    the caller blocks the card rather than sending it to a public route.
    """
    holds = holds or {}
    candidates = [
        p for p in providers
        if p.allows(data_class) and (allowed is None or p.name in allowed)
    ]
    usable = [p for p in candidates if role in p.roles]
    if not usable:
        raise NoProviderAvailable(
            f"no provider takes {role} work for the {data_class} data class"
        )
    free = [p for p in usable if not holds.get(p.name)]
    pool = free or usable

    if role == "plan":
        chosen = max(pool, key=_strength)
        reason = "strongest available provider for planning"
    else:
        chosen = min(pool, key=lambda p: (_cost(p), p.name))
        reason = f"cheapest provider that takes {data_class} {role} work"
        if holds.get(chosen.name):
            reason += f" ({chosen.name} is held; it is the only option)"
    return RoutingDecision(provider=chosen.name, reason=reason)


def blocked_reason(
    role: str,
    data_class: str,
    providers: Sequence[Provider],
    holds: Optional[Dict[str, str]] = None,
) -> str:
    """Why no provider could take the work, for the card's blocked column."""
    holds = holds or {}
    if not any(p.allows(data_class) for p in providers):
        return f"no provider lists the {data_class} data class"
    capable = [p for p in providers if p.allows(data_class)]
    if not any(role in p.roles for p in capable):
        return f"no provider with {data_class} data takes {role} work"
    held = [p.name for p in capable if holds.get(p.name)]
    return f"every capable provider is held: {', '.join(sorted(held))}"


def fallback_chain(provider: Provider, providers: Sequence[Provider]) -> List[str]:
    """The provider's own fallbacks that exist, in the order configured."""
    by_name = {p.name: p for p in providers}
    return [name for name in provider.fallbacks if name in by_name]


def parse_providers(config: Dict[str, Any]) -> List[Provider]:
    """Read ``providers.<n>`` blocks from a CLK config mapping."""
    raw = config.get("providers") or {}
    out: List[Provider] = []
    if not isinstance(raw, dict):
        return out
    for name, block in raw.items():
        if not isinstance(block, dict):
            continue
        out.append(
            Provider(
                name=name,
                tier=str(block.get("tier") or "metered"),
                cost_rank=block.get("cost_rank"),
                data=tuple(block.get("data") or ("public",)),
                roles=tuple(block.get("roles") or ROLES),
                fallbacks=tuple(block.get("fallbacks") or ()),
                model=str(block.get("model") or ""),
                pricing_overrides=dict(block),
                local=bool(block.get("local")),
            )
        )
    return out

"""Routing tests: cost order, data classes, holds and fallbacks."""

from __future__ import annotations

import pytest

from clk_harness.team.routing import (
    NoProviderAvailable,
    Provider,
    blocked_reason,
    fallback_chain,
    parse_providers,
    pick,
)


def _providers():
    return [
        Provider(name="local", cost_rank=0, data=("public", "private", "restricted")),
        Provider(name="router", cost_rank=1, data=("public",), fallbacks=("vendor",)),
        Provider(name="vendor", cost_rank=3, data=("public", "private"), roles=("code", "review")),
    ]


def test_cheapest_pick() -> None:
    decision = pick("code", "public", _providers())
    assert decision.provider == "local"
    assert "cheapest" in decision.reason


def test_cost_rank_overrides_pricing() -> None:
    # codex has no explicit rank here, so pricing decides; give the pricier one
    # a low rank and it must win even though its table price is higher.
    providers = [Provider(name="gemini"), Provider(name="codex", cost_rank=0)]
    decision = pick("code", "public", providers)
    assert decision.provider == "codex"


def test_private_never_to_public_provider() -> None:
    providers = [
        Provider(name="pub", cost_rank=0, data=("public",)),
        Provider(name="priv", cost_rank=9, data=("public", "private")),
    ]
    decision = pick("code", "private", providers)
    assert decision.provider == "priv"


def test_restricted_local_only() -> None:
    providers = _providers()
    decision = pick("code", "restricted", providers)
    assert decision.provider == "local"
    # A provider that does not list restricted can never take it.
    with pytest.raises(NoProviderAvailable):
        pick("code", "restricted", [p for p in providers if p.name != "local"])


def test_no_provider_blocks_card() -> None:
    providers = [Provider(name="pub", data=("public",))]
    reason = blocked_reason("code", "restricted", providers)
    assert "restricted" in reason


def test_role_filters_candidates() -> None:
    providers = [Provider(name="coder", roles=("code",)), Provider(name="planner", roles=("plan",))]
    assert pick("plan", "public", providers).provider == "planner"
    assert pick("code", "public", providers).provider == "coder"


def test_fallback_chain_keeps_configured_order() -> None:
    providers = _providers()
    chain = fallback_chain(providers[1], providers)
    assert chain == ["vendor"]
    assert fallback_chain(providers[0], providers) == []


def test_parse_providers_reads_the_config_block() -> None:
    config = {
        "providers": {
            "local": {"tier": "free", "cost_rank": 0, "data": ["public", "private"]},
            "router": {"data": ["public"], "fallbacks": ["vendor-b"]},
        }
    }
    parsed = parse_providers(config)
    by_name = {p.name: p for p in parsed}
    assert by_name["local"].cost_rank == 0
    assert by_name["local"].allows("private")
    assert by_name["router"].fallbacks == ("vendor-b",)

"""Quota tests: hold thresholds, rate-limit swaps and usage readers."""

from __future__ import annotations

import json

from clk_harness.team.quota import (
    DEFAULT_HOLD_AT,
    QuotaMonitor,
    Usage,
    read_api_usage,
    read_spend,
    swap_on_rate_limit,
)


def test_hold_at_95() -> None:
    monitor = QuotaMonitor()
    assert monitor.hold_at == DEFAULT_HOLD_AT == 0.95
    monitor.set_usage(Usage(provider="vendor", used=94, limit=100))
    assert monitor.is_held("vendor") is None
    monitor.set_usage(Usage(provider="vendor", used=95, limit=100))
    assert "95%" in (monitor.is_held("vendor") or "")


def test_per_provider_hold_threshold() -> None:
    monitor = QuotaMonitor(hold_at=0.5)
    monitor.set_usage(Usage(provider="vendor", used=6, limit=10))
    assert monitor.is_held("vendor") is not None


def test_429_swaps_to_fallback() -> None:
    monitor = QuotaMonitor()
    monitor.mark_rate_limited("primary")
    assert monitor.is_held("primary") == "rate limited"
    assert swap_on_rate_limit("primary", ["primary", "secondary"], monitor) == "secondary"


def test_swap_finds_nothing_when_all_are_held() -> None:
    monitor = QuotaMonitor()
    monitor.mark_rate_limited("a")
    monitor.mark_rate_limited("b")
    assert swap_on_rate_limit("a", ["a", "b"], monitor) is None


def test_holds_map_lists_every_held_provider() -> None:
    monitor = QuotaMonitor()
    monitor.mark_rate_limited("router")
    monitor.set_usage(Usage(provider="vendor", used=1.0, limit=1.0))
    holds = monitor.holds(["router", "vendor", "local"])
    assert set(holds) == {"router", "vendor"}
    assert monitor.filter_free(["router", "vendor", "local"]) == ["local"]


def test_read_api_usage_parses_json(tmp_path) -> None:
    path = tmp_path / "usage.json"
    path.write_text(json.dumps({"vendor": {"used": 80, "limit": 100}}), encoding="utf-8")
    usage = read_api_usage(path, "vendor")
    assert usage is not None
    assert usage.fraction == 0.8
    assert read_api_usage(path, "absent") is None


def test_read_api_usage_tolerates_bad_file(tmp_path) -> None:
    path = tmp_path / "usage.json"
    path.write_text("{not json", encoding="utf-8")
    assert read_api_usage(path, "vendor") is None
    assert read_api_usage(tmp_path / "missing.json", "vendor") is None


def test_read_spend_uses_a_usd_limit() -> None:
    usage = read_spend({"vendor": 3.0}, "vendor", 5.0)
    assert usage.fraction == 0.6


def test_monitor_reads_routing_hold_from_config() -> None:
    from clk_harness.team.quota import from_config

    monitor = from_config({"routing": {"hold_at": 0.5}})
    assert monitor.hold_at == 0.5

"""Tests for crew dispatch profiles (clk_harness.orchestration.crew.profiles)."""

from __future__ import annotations

import logging

from clk_harness.orchestration.crew.profiles import (
    DispatchProfile,
    resolve_profile,
)

FAST = {"launcher": "tmux", "provider": "codex", "model": "gpt-5", "backend": "tmux", "timeout_s": 600}


def _cfg(**crew) -> dict:
    return {"crew": crew}


def test_routing_by_kind() -> None:
    cfg = _cfg(
        profiles={"default": {"launcher": "pi", "provider": None}, "fast": FAST},
        routing={"ship": "fast"},
    )
    assert resolve_profile(cfg, "ship") == DispatchProfile(
        launcher="tmux", provider="codex", model="gpt-5", backend="tmux", timeout_s=600
    )
    assert resolve_profile(cfg, "scout") == DispatchProfile(launcher="pi", provider=None)


def test_override_wins() -> None:
    cfg = _cfg(
        profiles={"default": {"launcher": "pi"}, "fast": FAST},
        routing={"ship": "default"},
    )
    assert resolve_profile(cfg, "ship", override="fast").launcher == "tmux"


def test_unknown_profile_falls_back_to_default(caplog) -> None:
    cfg = _cfg(
        profiles={"default": {"launcher": "pi"}},
        routing={"ship": "nope"},
    )
    with caplog.at_level(logging.WARNING, logger="clk_harness.orchestration.crew.profiles"):
        profile = resolve_profile(cfg, "ship")
    assert profile == DispatchProfile(launcher="pi", provider=None)
    assert any("nope" in message for message in caplog.messages)


def test_agent_pin_wins_over_profile() -> None:
    cfg = _cfg(
        profiles={"default": {"launcher": "pi", "provider": "codex"}},
        routing={},
    )
    profile = resolve_profile(cfg, "ship", override={"provider": "pinned"})
    assert profile.provider == "pinned"
    assert profile.launcher == "pi"


def test_bad_agent_pin_values_are_ignored(caplog) -> None:
    cfg = _cfg(
        profiles={"default": {"launcher": "pi", "provider": "codex"}},
        routing={},
    )
    with caplog.at_level(logging.WARNING, logger="clk_harness.orchestration.crew.profiles"):
        profile = resolve_profile(
            cfg,
            "ship",
            override={"provider": 42, "launcher": "", "model": None, "timeout_s": "90"},
        )
    assert profile == DispatchProfile(provider="codex", launcher="pi", timeout_s=90)
    assert any("provider" in message for message in caplog.messages)


def test_builtin_default_when_no_crew_block() -> None:
    assert resolve_profile({}, "overnight") == DispatchProfile(launcher="pi", provider=None)
    assert resolve_profile({"crew": None}, "ship") == DispatchProfile(launcher="pi", provider=None)

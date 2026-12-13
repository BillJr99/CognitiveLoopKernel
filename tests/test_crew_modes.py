"""Tests for per-project ship modes (clk_harness.orchestration.crew.modes)."""

from __future__ import annotations

import logging

from clk_harness.orchestration.crew.modes import (
    ShipPolicy,
    effective_policy,
    parse_mode,
)
from clk_harness.orchestration.crew.state import CrewTask


def _task(**fields) -> CrewTask:
    base = {"id": "t1", "title": "Ship it"}
    base.update(fields)
    return CrewTask(**base)


def test_parse_mode_modifiers() -> None:
    policy = parse_mode("direct-pr+yolo branch=feat/ pr=manual")
    assert policy == ShipPolicy(
        mode="direct-pr", yolo=True, branch_prefix="feat/", pr_manual=True
    )
    assert parse_mode("direct-pr") == ShipPolicy(mode="direct-pr")
    assert parse_mode("") == ShipPolicy()
    assert parse_mode(None) == ShipPolicy()


def test_default_is_local_only_no_yolo() -> None:
    policy = effective_policy({}, _task())
    assert policy.mode == "local-only"
    assert policy.yolo is False
    assert policy.branch_prefix == "clk/"
    assert policy.pr_manual is False


def test_unknown_mode_falls_back_local_only_with_warning(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="clk_harness.orchestration.crew.modes"):
        policy = parse_mode("teleport+yolo")
    assert policy.mode == "local-only"
    assert any("teleport" in message for message in caplog.messages)


def test_task_mode_overrides_project_default() -> None:
    cfg = {"crew": {"ship_mode": "local-only"}}
    policy = effective_policy(cfg, _task(mode="direct-pr"))
    assert policy.mode == "direct-pr"


def test_scout_shape_stays_local_only() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr+yolo"}}
    policy = effective_policy(cfg, _task(mode="direct-pr", shape="scout"))
    assert policy.mode == "local-only"


def test_explicit_crew_keys_beat_string_modifiers() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr+yolo", "yolo": False}}
    policy = effective_policy(cfg, _task())
    assert policy.mode == "direct-pr"
    assert policy.yolo is False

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
    assert policy.yolo is False
    assert policy.pr_manual is False
    assert any("teleport" in message for message in caplog.messages)


def test_task_mode_overrides_project_default() -> None:
    cfg = {"crew": {"ship_mode": "local-only"}}
    policy = effective_policy(cfg, _task(mode="direct-pr"))
    assert policy.mode == "direct-pr"


def test_scout_shape_stays_local_only() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr+yolo", "pr_manual": True}}
    policy = effective_policy(cfg, _task(mode="direct-pr", shape="scout"))
    assert policy.mode == "local-only"
    assert policy.yolo is False
    assert policy.pr_manual is False


def test_explicit_crew_keys_beat_string_modifiers() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr", "yolo": True}}
    policy = effective_policy(cfg, _task())
    assert policy.mode == "direct-pr"
    assert policy.yolo is True


def test_default_keys_do_not_clobber_string_modifiers() -> None:
    from clk_harness.config import DEFAULT_CLK_CONFIG

    cfg = {"crew": dict(DEFAULT_CLK_CONFIG["crew"], ship_mode="direct-pr+yolo branch=feat/ pr=manual")}
    policy = effective_policy(cfg, _task())
    assert policy.mode == "direct-pr"
    assert policy.yolo is True
    assert policy.branch_prefix == "feat/"
    assert policy.pr_manual is True


def test_task_spec_modifiers_survive_project_defaults() -> None:
    from clk_harness.config import DEFAULT_CLK_CONFIG

    cfg = {"crew": dict(DEFAULT_CLK_CONFIG["crew"])}
    policy = effective_policy(cfg, _task(mode="direct-pr+yolo branch=hotfix/ pr=manual"))
    assert policy.mode == "direct-pr"
    assert policy.yolo is True
    assert policy.branch_prefix == "hotfix/"
    assert policy.pr_manual is True


def test_project_key_fills_modifier_the_task_spec_leaves_unset() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr", "yolo": True, "branch_prefix": "feat/"}}
    policy = effective_policy(cfg, _task(mode="direct-pr"))
    assert policy.mode == "direct-pr"
    assert policy.yolo is True
    assert policy.branch_prefix == "feat/"


def test_explicit_yolo_false_beats_string_yolo() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr+yolo", "yolo": False}}
    policy = effective_policy(cfg, _task())
    assert policy.mode == "direct-pr"
    assert policy.yolo is False


def test_explicit_branch_prefix_beats_string_branch() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr branch=feat/", "branch_prefix": "rel/"}}
    policy = effective_policy(cfg, _task())
    assert policy.mode == "direct-pr"
    assert policy.branch_prefix == "rel/"


def test_task_string_leaves_unmentioned_project_modifiers_alone() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr+yolo"}}
    policy = effective_policy(cfg, _task(mode="direct-pr pr=manual"))
    assert policy.mode == "direct-pr"
    assert policy.yolo is True
    assert policy.pr_manual is True


def test_task_yolo_beats_project_yolo_false() -> None:
    cfg = {"crew": {"ship_mode": "direct-pr", "yolo": False}}
    policy = effective_policy(cfg, _task(mode="direct-pr+yolo"))
    assert policy.mode == "direct-pr"
    assert policy.yolo is True


def test_effective_crew_policy_matches_the_outer_config() -> None:
    """The watcher's bare crew block and the runner's outer config resolve identically."""
    from clk_harness.orchestration.crew.modes import effective_crew_policy

    block = {"ship_mode": "direct-pr", "yolo": True}
    task = _task(mode="local-only")
    assert effective_crew_policy(block, task) == effective_policy({"crew": block}, task)

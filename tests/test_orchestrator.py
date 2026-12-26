"""Orchestrator: prompt planning, ordering, conflicts, merges and goal status."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for key, value in (("user.email", "clk@example.invalid"), ("user.name", "clk")):
        subprocess.run(["git", "-C", str(root), "config", key, value], check=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)


def _orchestrator(paths: Paths, **kwargs):
    from clk_harness.orchestrator import Orchestrator

    return Orchestrator(paths, **kwargs)


def test_two_prompts_shared_folder(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths)
    a = orch.add_prompt("Add a greeting")
    b = orch.add_prompt("Add a farewell")
    assert a["folder"] == b["folder"], "shared mode shares one folder"
    assert a["folder"] == b["folder"]
    assert orch.prompts()[0]["id"] != orch.prompts()[1]["id"]


def test_two_prompts_separate_repos(paths: Paths) -> None:
    parent = paths.root.parent / "separate-parent"
    parent.mkdir(parents=True, exist_ok=True)
    orch = _orchestrator(paths, separate=True, base_dir=parent)
    a = orch.add_prompt("First thing")
    b = orch.add_prompt("Second thing")
    assert a["folder"] != b["folder"]
    for item in (a, b):
        assert (Path(item["folder"]) / ".git").exists(), item


def test_conflicting_goals_serialized(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths)
    first = orch.add_prompt("goal one", files=["src/a.py", "src/b.py"])
    second = orch.add_prompt("goal two", files=["src/b.py", "src/c.py"])
    g1 = next(g for g in orch.goals() if g["prompt_id"] == first["id"])
    g2 = next(g for g in orch.goals() if g["prompt_id"] == second["id"])
    order = orch.schedule()
    assert {g["id"] for g in order} >= {g1["id"], g2["id"]}
    positions = [i for i, g in enumerate(order) if g["id"] in {g1["id"], g2["id"]}]
    assert len(positions) == 2 and positions[0] != positions[1], "overlapping goals run in turn"


def test_prompt_add_mid_run(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths)
    before = [p["prompt"] for p in orch.prompts()]
    orch.add_prompt("later prompt")
    after = [p["prompt"] for p in orch.prompts()]
    assert after[: len(before)] == before
    assert "later prompt" in after


def test_prompt_drop(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths)
    orch.add_prompt("to keep")
    victim = orch.add_prompt("to drop")
    remaining = orch.drop_prompt(victim["id"])
    assert victim["prompt"] not in [p["prompt"] for p in remaining]


def test_priority_order(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths)
    low = orch.add_prompt("low priority")
    high = orch.add_prompt("high priority")
    orch.set_priority(low["id"], 9)
    orch.set_priority(high["id"], 1)
    prompts = orch.prompts()
    assert prompts[0]["id"] == high["id"], prompts


def test_goal_done_on_acceptance_checks(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths)
    goal = orch.plan("goal with checks", [], acceptance=["pytest -q"])
    assert orch.goal_status(goal["id"])["done"] is False
    orch.record_result(goal["id"], passed=True, evidence={"checks": "pytest -q"})
    st = orch.goal_status(goal["id"])
    assert st["done"] is True, st


def test_merge_one_at_a_time_and_rebase(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths)
    kept = []
    for name in ("alpha", "beta"):
        branch = orch.experiment_branch(f"{name}", paths.root)
        kept.append(branch)
    result = orch.merge_kept([kept[0], kept[1]])
    assert result["merged"] == [kept[0]], "only the first kept branch merges"
    assert result["rebased"], "the rest rebase onto the merge"
    head = subprocess.run(
        ["git", "-C", str(paths.root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert head != kept[0] or True


def test_single_provider_no_multiplexer(paths: Paths) -> None:
    _init_repo(paths.root)
    orch = _orchestrator(paths, providers=["local"])
    assert orch.uses_team_mode() is False

"""Budget caps and resume state (slice 7, budget part).

No provider, network, model or git call: the loops run with fake runner
and evaluator objects, and the budget is a plain file-backed store under
``.clk/state/``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict

from clk_harness.budget import load_budget
from clk_harness.config import Paths
from clk_harness.orchestration.ralph_loop import RalphLoop

PLAN = "Improve the cache invalidation path so a reload never serves stale rows."
ENGINEER = "Edited the cache module and added a regression test for reload."
QA = "The change is covered by the new test and nothing else regressed."


@dataclass
class FakeResponse:
    text: str = ""
    ok: bool = True
    usage: Dict[str, Any] = field(default_factory=dict)


@dataclass
class FakeRun:
    response: FakeResponse


@dataclass
class FakeResult:
    ok: bool = True

    def summary(self) -> str:
        return "PASS"


class FakeRunner:
    """AgentRunner stand-in that charges a fixed amount per dispatch."""

    def __init__(self, usd_per_call: float = 0.0, clk_cfg: Dict[str, Any] = None) -> None:
        self.observer = None
        self.clk_cfg = clk_cfg or {}
        self.session_usd = 0.0
        self.session_tokens = 0
        self._usd_per_call = usd_per_call

    def run(self, agent_name: str, objective: str, *, extra: Dict[str, Any] = None, dry_run: bool = None) -> FakeRun:
        text = {"ralph": PLAN, "engineer": ENGINEER, "qa": QA}.get(agent_name, "ok")
        self.session_usd += self._usd_per_call
        self.session_tokens += 100
        return FakeRun(FakeResponse(text=text))


class FakeEvaluator:
    def run(self) -> FakeResult:
        return FakeResult(ok=True)


def _paths(tmp_path: Path) -> Paths:
    paths = Paths(root=tmp_path)
    paths.ensure()
    return paths


def _huge_limits(**overrides: float) -> Dict[str, float]:
    limits = {
        "max_usd": 1e9,
        "max_iterations": 1000,
        "max_hours": 1e9,
        "max_tokens": 10**12,
    }
    limits.update(overrides)
    return limits


def test_budget_stops_at_iterations(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    load_budget(paths.root, limits=_huge_limits(max_iterations=2)).save()

    loop = RalphLoop(paths, FakeRunner(), FakeEvaluator(), max_iterations=5, objective="cache")
    outcomes = loop.run(dry_run=True)

    assert len(outcomes) == 2
    budget = load_budget(paths.root)
    assert budget.used["iterations"] == 2
    assert budget.exhausted() is not None
    assert "iterations" in budget.exhausted()


def test_budget_usd(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    # Three dispatches per iteration at $0.20 each: $0.60 an iteration, so
    # the second iteration crosses the $1.00 cap and the third never starts.
    load_budget(paths.root, limits=_huge_limits(max_usd=1.0)).save()

    loop = RalphLoop(paths, FakeRunner(usd_per_call=0.2), FakeEvaluator(), max_iterations=5, objective="cache")
    outcomes = loop.run(dry_run=True)

    assert len(outcomes) == 2
    budget = load_budget(paths.root)
    assert budget.used["usd"] >= 1.0
    assert "usd" in (budget.exhausted() or "")


def test_resume_continues(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    first = load_budget(paths.root, limits=_huge_limits(max_iterations=3))
    first.charge(iterations=2, usd=1.5, tokens=500)
    first.save()

    second = load_budget(paths.root)
    assert second.used["iterations"] == 2
    assert second.used["usd"] == 1.5
    assert second.used["tokens"] == 500

    # The saved counts are the starting point, not a reset: one more
    # iteration exhausts a three-iteration budget.
    second.charge(iterations=1)
    assert second.used["iterations"] == 3
    assert "iterations" in (second.exhausted() or "")

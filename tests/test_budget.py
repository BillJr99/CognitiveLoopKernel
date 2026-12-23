"""Budget caps and resume state (slice 7, budget part).

No provider, network, model or git call: the loops run with fake runner
and evaluator objects, and the budget is a plain file-backed store under
``.clk/state/``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict

import pytest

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
        self.calls: list = []

    def run(self, agent_name: str, objective: str, *, extra: Dict[str, Any] = None, dry_run: bool = None) -> FakeRun:
        self.calls.append(agent_name)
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

    # A second loop process loads the same file and continues the count.
    runner = FakeRunner()
    loop = RalphLoop(paths, runner, FakeEvaluator(), max_iterations=5, objective="cache")
    # The saved counts are exactly what the resumed loop sees, not a reset.
    assert loop.budget.used == {"usd": 1.5, "iterations": 2.0, "tokens": 500.0}
    outcomes = loop.run(dry_run=True)
    assert len(outcomes) == 1

    # One more iteration (three dispatches at $0 and 100 tokens each) exhausts
    # the three-iteration cap; the recorded spend matches the deltas exactly.
    assert loop.budget.used == {"usd": 1.5, "iterations": 3.0, "tokens": 800.0}
    second = load_budget(paths.root)
    assert second.used == loop.budget.used
    assert "iterations" in (second.exhausted() or "")


def test_corrupt_budget_state_is_not_zeroed(tmp_path: Path) -> None:
    from clk_harness.budget import BudgetError, budget_path

    paths = _paths(tmp_path)
    target = budget_path(paths.root)
    torn = '{"used": {"iterations": 2},'
    target.write_text(torn, encoding="utf-8")  # torn write

    with pytest.raises(BudgetError):
        load_budget(paths.root)

    # The loop refuses to run on the unusable store, makes no dispatch, and
    # leaves the bad file for recovery.
    runner = FakeRunner()
    loop = RalphLoop(paths, runner, FakeEvaluator(), max_iterations=2, objective="cache")
    assert loop.budget_error is not None
    assert loop.run(dry_run=True) == []
    assert runner.calls == []
    assert target.read_text(encoding="utf-8") == torn


def test_counting_runner_forwards_session_totals(tmp_path: Path) -> None:
    from clk_harness.orchestration.overnight import _CountingRunner

    inner = FakeRunner(usd_per_call=0.2)
    wrapper = _CountingRunner(inner, lambda total: None)
    inner.session_usd += 1.25
    inner.session_tokens += 40
    assert wrapper.session_usd == 1.25
    assert wrapper.session_tokens == 40


def test_workflow_runner_waits_before_stall_rescue(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.workflow.engine import WorkflowRunner
    from clk_harness.orchestration.workflow.stages import Workflow, WorkflowStage

    paths = _paths(tmp_path)
    load_budget(paths.root, limits=_huge_limits(max_usd=1.0)).save()
    runner = FakeRunner(clk_cfg={
        "supervise": {"max_consecutive_no_progress": 1},
        "robustness": {},
        "provider_retry": {},
        "mission": {},
    })
    wr = WorkflowRunner(paths, runner)  # type: ignore[arg-type]
    cycles: list = []

    def stalled_cycle(workflow, *, dry_run=None, cycle=1):
        cycles.append(cycle)
        runner.session_usd += 1.0  # the cycle itself crosses the cap
        runner.session_tokens += 100
        result = SimpleNamespace(
            committed=False,
            run=SimpleNamespace(
                files_written=[],
                response=SimpleNamespace(ok=True, text="PROGRESS: no"),
            ),
        )
        return [result]

    wr._run_once = stalled_cycle  # type: ignore[method-assign]
    wf = Workflow(name="w", description="", stages=[WorkflowStage(id="s", agent="engineer", objective="x")])
    wr.run(wf)
    # Only the stalled cycle ran; the rescue dispatch never happened, because the
    # cycle's own spend had already reached the cap.
    assert cycles == [1]
    assert runner.calls == []
    assert wr.budget.used["usd"] == 1.0


def test_workflow_runner_respects_budget(tmp_path: Path) -> None:
    from clk_harness.orchestration.workflow.engine import WorkflowRunner
    from clk_harness.orchestration.workflow.stages import Workflow

    paths = _paths(tmp_path)
    saved = load_budget(paths.root, limits=_huge_limits(max_usd=1.0))
    saved.charge(usd=1.0)
    saved.save()

    runner = FakeRunner()
    runner.clk_cfg = {}
    wr = WorkflowRunner(paths, runner)  # type: ignore[arg-type]
    cycles: list = []
    wr._run_once = lambda *a, **k: cycles.append(1) or []  # type: ignore[method-assign]
    results = wr.run(Workflow(name="empty", description="", stages=[]))
    assert results == []
    assert cycles == []


@pytest.mark.parametrize("state", [
    '{"used":',
    '{"used": [1]}',
    '{"limits": []}',
    '{"used": {"usd": "lots"}}',
    '{"limits": {"max_iterations": {}}}',
    '{"used": {"tokens": null}}',
    '{"limits": {"max_usd": "NaN"}}',
])
def test_workflow_refuses_corrupt_budget(tmp_path: Path, state: str, monkeypatch) -> None:
    from clk_harness.budget import budget_path
    from clk_harness.orchestration.workflow.engine import WorkflowRunner
    from clk_harness.orchestration.workflow.stages import Workflow, WorkflowStage

    paths = _paths(tmp_path)
    target = budget_path(paths.root)
    target.write_text(state, encoding="utf-8")
    runner = FakeRunner()
    workflow = Workflow(name="w", description="", stages=[WorkflowStage(id="s", agent="engineer", objective="x")])
    wr = WorkflowRunner(paths, runner)  # type: ignore[arg-type]
    monkeypatch.setattr(wr, "_run_once", lambda *a, **kw: pytest.fail("unexpected workflow cycle"))
    assert wr.budget_error is not None
    assert wr.run(workflow) == []
    assert runner.calls == []
    assert target.read_text(encoding="utf-8") == state


@pytest.mark.parametrize("block", ["{max_usd: lots}", "[1]"])
def test_bad_project_budget_stops_all_loops(tmp_path: Path, block: str) -> None:
    from clk_harness.budget import budget_path
    from clk_harness.orchestration.autoresearch_loop import AutoresearchLoop
    from clk_harness.orchestration.workflow.engine import WorkflowRunner
    from clk_harness.orchestration.workflow.stages import Workflow
    from clk_harness.user_config import project_config_path

    paths = _paths(tmp_path)
    project_config_path(paths.root).write_text(f"budget: {block}\n", encoding="utf-8")
    runner = FakeRunner()
    for loop in (RalphLoop, AutoresearchLoop):
        instance = loop(paths, runner, FakeEvaluator(), objective="cache")
        assert instance.budget_error is not None
        assert instance.run(dry_run=True) == []
    wr = WorkflowRunner(paths, runner)  # type: ignore[arg-type]
    assert wr.budget_error is not None
    assert wr.run(Workflow(name="w", description="", stages=[])) == []
    assert runner.calls == []
    assert not budget_path(paths.root).exists()


@pytest.mark.parametrize("limit", [{"max_usd": 1}, {"max_tokens": 100}])
@pytest.mark.parametrize("validated", [True, False])
def test_workflow_stops_before_next_stage_or_recovery(tmp_path, monkeypatch, limit, validated):
    from types import SimpleNamespace

    from clk_harness.orchestration.workflow.engine import WorkflowRunner
    from clk_harness.orchestration.workflow.stages import Workflow, WorkflowStage

    paths = _paths(tmp_path)
    saved = load_budget(paths.root, limits=_huge_limits(**limit))
    saved.charge(usd=0.5, tokens=50)
    saved.save()
    runner = FakeRunner(usd_per_call=0.75)
    workflow = Workflow(name="w", description="", stages=[
        WorkflowStage(id="a", agent="engineer", objective="x"),
        WorkflowStage(id="b", agent="qa", objective="y", depends_on=["a"]),
    ])
    wr = WorkflowRunner(paths, runner)

    def stage(s, *args):
        run = runner.run(s.agent, s.objective)
        return SimpleNamespace(stage=s, run=run, validated=validated, committed=True)

    monkeypatch.setattr(wr, "_run_stage", stage)
    monkeypatch.setattr(wr, "_dispatch_recovery", lambda *a, **kw: pytest.fail("recovery after cap"))
    wr.run(workflow)
    assert runner.calls == ["engineer"]
    assert load_budget(paths.root).used == {"usd": 1.25, "tokens": 150, "iterations": 1}


def test_overlapping_budget_writes_use_distinct_files(tmp_path, monkeypatch):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from clk_harness.budget import _atomic_write

    target = tmp_path / "budget.json"
    replace = os.replace
    ready = Barrier(2)

    def overlap(src, dst):
        ready.wait(timeout=5)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", overlap)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(_atomic_write, target, text) for text in ("{}", '{"used": {}}')]
        for write in writes:
            write.result()
    assert target.read_text() in ("{}", '{"used": {}}')
    assert list(tmp_path.iterdir()) == [target]


def test_budget_saves_merge_only_unsaved_charges(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    paths = _paths(tmp_path)
    initial = load_budget(paths.root)
    initial.charge(usd=1, iterations=1, tokens=10)
    initial.save()
    workers = [load_budget(paths.root) for _ in range(4)]
    for worker in workers:
        worker.charge(usd=0.25, iterations=1, tokens=50)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda worker: worker.save(), workers))
    workers[0].save()
    workers[1].charge(tokens=10)
    workers[1].save()
    assert load_budget(paths.root).used == {"usd": 2, "tokens": 220, "iterations": 5}


@pytest.mark.parametrize("panel", [False, True])
def test_critic_at_cap_prevents_revision(tmp_path, monkeypatch, panel):
    from clk_harness.orchestration.workflow.engine import WorkflowRunner
    from clk_harness.orchestration.workflow.stages import Workflow, WorkflowStage

    paths = _paths(tmp_path)
    load_budget(paths.root, limits=_huge_limits(max_tokens=200)).save()
    runner = FakeRunner()
    runner.agents_cfg = {"agents": {"critic": {}}}
    runner._observer_log = lambda *args: None
    wr = WorkflowRunner(paths, runner)
    stage = WorkflowStage(id="a", agent="engineer", objective="work")
    workflow = Workflow(name="w", description="", stages=[stage])

    def critique(*args):
        runner.run("critic", "review")
        return ("revise", 0.1, "revise")

    monkeypatch.setattr(wr, "_dispatch_critic", critique)
    monkeypatch.setattr(wr, "_dispatch_lens_critic", lambda *args: ("quality", *critique(*args)))
    monkeypatch.setattr(wr, "_debate_lenses", lambda stage: ["quality"])
    review = wr._debate_loop if panel else wr._refine_loop
    review(workflow, stage, runner.run("engineer", "work"), "", False)
    assert runner.calls == ["engineer", "critic"]


def test_idle_workflow_refreshes_spending_before_dispatch(tmp_path, monkeypatch):
    from clk_harness.orchestration.workflow.engine import WorkflowRunner
    from clk_harness.orchestration.workflow.stages import Workflow, WorkflowStage

    paths = _paths(tmp_path)
    other = load_budget(paths.root, limits=_huge_limits(max_tokens=100))
    other.save()
    runner = FakeRunner()
    workflow = WorkflowRunner(paths, runner)
    other.charge(tokens=100)
    other.save()
    monkeypatch.setattr(workflow, "_run_once", lambda *a, **kw: pytest.fail("dispatch over shared cap"))
    monkeypatch.setattr("clk_harness.budget._atomic_write", lambda *a: pytest.fail("idle refresh wrote budget"))
    assert workflow.run(Workflow(name="w", description="", stages=[
        WorkflowStage(id="a", agent="engineer", objective="work"),
    ])) == []
    assert workflow.budget.used["tokens"] == 100

"""Slice 4: scoring, keep/discard decisions, and the run log."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.experiments import ExperimentsAPI
from clk_harness.git_ops import init_repo
from clk_harness.orchestration.evaluator import EvalResult

# ---------------------------------------------------------------------------
# score / decide
# ---------------------------------------------------------------------------


def test_gate_fail_scores_zero(tmp_path: Path) -> None:
    from clk_harness.orchestration.scoring import score

    failed = EvalResult(ok=False)
    assert score(failed, metric_value=0.99, rubric_score=1.0) == 0.0


def test_score_is_the_weighted_gate_metric_and_rubric() -> None:
    from clk_harness.orchestration.scoring import score

    passed = EvalResult(ok=True)
    # The gate weight (0.6) is the full pass credit; a passing run scores the
    # normalized weighted sum of gate, metric and rubric.
    assert score(passed, metric_value=0.6, rubric_score=0.8) == pytest.approx(
        (0.6 + 0.2 * 0.6 + 0.2 * 0.8) / 1.0
    )
    # A missing signal keeps its share at zero; the denominator is always the
    # full weight sum, so an unmeasured run cannot outscore a measured one and a
    # main branch without a metric does not look perfect.
    assert score(passed, metric_value=None, rubric_score=0.8) == pytest.approx(
        0.6 + 0.2 * 0.8
    )


def test_parse_score_reads_a_line_after_prose() -> None:
    """The critic may write prose before its SCORE line."""
    from clk_harness.orchestration.scoring import parse_score

    assert parse_score("Looks good overall.\nSCORE: 0.4\n") == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# compare_signals: fair comparison, same signals on both sides
# ---------------------------------------------------------------------------


def test_same_rubric_no_improvement_discards() -> None:
    """Experiment with same signals as main is not kept, whatever the rubric."""
    from clk_harness.orchestration.scoring import compare_signals

    for rubric in (0.10, 1.0):
        outcome, reason = compare_signals(
            True, False,       # exp: gate green, not weak
            True, False,       # main: gate green, not weak
            None, None,        # metric unmeasured on both sides
            rubric, rubric,    # same rubric on both sides
            margin=0.02,
        )
        assert outcome == "discard", f"rubric {rubric}: {reason}"


def test_real_metric_gain_over_margin_keeps() -> None:
    """A real metric gain beyond the margin is kept."""
    from clk_harness.orchestration.scoring import compare_signals

    outcome, reason = compare_signals(
        True, False,   # exp: gate green
        True, False,   # main: gate green
        0.8, 0.2,      # exp metric clearly better
        0.5, 0.5,      # same rubric
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_rubric_missing_on_one_side_left_out_on_both() -> None:
    """Rubric unmeasured on one side: left out on BOTH, never compared."""
    from clk_harness.orchestration.scoring import compare_signals

    # Rubric measured for experiment but not main: left out on both.
    outcome, reason = compare_signals(
        True, False,   # exp: gate green
        True, False,   # main: gate green
        0.5, 0.5,      # same metric
        1.0, None,     # rubric only on experiment side
        margin=0.02,
    )
    assert outcome == "discard", reason
    # With no gate difference and no metric difference, it discards.

    # Rubric measured for main but not experiment: left out on both.
    outcome, reason = compare_signals(
        True, False,
        True, False,
        0.5, 0.5,
        None, 0.0,     # rubric only on main side
        margin=0.02,
    )
    assert outcome == "discard", reason


def test_greenfield_main_weak_experiment_green_keeps() -> None:
    """Main gate weak or red, experiment gate green: keep."""
    from clk_harness.orchestration.scoring import compare_signals

    # Main gate red (ok=False)
    outcome, reason = compare_signals(
        True, False,    # exp: gate green
        False, False,   # main: gate red
        None, None,
        None, None,
        margin=0.02,
    )
    assert outcome == "keep", reason

    # Main gate weak
    outcome, reason = compare_signals(
        True, False,    # exp: gate green
        True, True,     # main: gate weak
        None, None,
        None, None,
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_red_main_green_experiment_keeps() -> None:
    """Red main, green experiment: keep, regardless of other signals."""
    from clk_harness.orchestration.scoring import compare_signals

    outcome, reason = compare_signals(
        True, False,    # exp: gate green
        False, False,   # main: gate red
        0.2, 0.8,       # exp metric worse
        0.1, 1.0,       # exp rubric worse
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_no_comparable_signal_discards() -> None:
    """No signal measured on both sides: discard, reason names it."""
    from clk_harness.orchestration.scoring import compare_signals

    outcome, reason = compare_signals(
        None, False,   # exp gate unmeasured
        None, False,   # main gate unmeasured
        None, None,    # metric unmeasured
        0.5, None,     # rubric only on exp side: left out
        margin=0.02,
    )
    assert outcome == "discard"
    assert "no comparable signal" in reason


def test_weak_against_weak_decided_by_metric_rubric_only() -> None:
    """Both gates weak: gate weight drops out, metric/rubric decide."""
    from clk_harness.orchestration.scoring import compare_signals

    # Both weak, exp has better metric: keep.
    outcome, reason = compare_signals(
        True, True,    # exp: gate green but weak
        True, True,    # main: gate green but weak
        0.9, 0.1,      # exp metric much better
        None, None,
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_explicit_main_score_wins() -> None:
    """An explicit --main-score is the baseline; the loop does not rescore main."""
    from clk_harness.orchestration.autoresearch_loop import AutoresearchLoop
    from clk_harness.config import Paths
    from pathlib import Path as _P

    paths = Paths(root=_P("/tmp/nonexistent-for-test"))
    # Explicit main_score: loop must not dispatch a baseline critic.
    responses = {
        "ralph": "Q: What is open?",
        "analyst": "Finding: nothing.",
        "critic": "SCORE: 0.5",
    }

    class FakeRunner:
        def __init__(self):
            self.calls = []
            self.clk_cfg = {}

        def run(self, agent, objective, *, extra=None, dry_run=None):
            self.calls.append(agent)
            from dataclasses import dataclass
            @dataclass
            class R:
                text: str
                ok: bool = True
            return R(responses.get(agent, ""))

    class FakeEvaluator:
        def run(self):
            return EvalResult(ok=True)

    import tempfile
    with tempfile.TemporaryDirectory() as d:
        paths = Paths(root=_P(d))
        (paths.root / ".clk").mkdir(parents=True, exist_ok=True)
        runner = FakeRunner()
        loop = AutoresearchLoop(paths, runner, FakeEvaluator(), max_iterations=0, main_score=0.5)
        # main_score is set: loop should NOT dispatch a baseline critic at start
        # (with max_iterations=0 the loop body does not run, but main is scored
        # only when main_score is None)
        loop.run()
        # No baseline dispatch because explicit main_score was given
        assert "critic" not in [c for c in runner.calls if c == "critic"], \
            "explicit main_score must not cause a baseline critic dispatch"


def test_dry_run_dispatches_nothing() -> None:
    """A dry run must not run the gate, the metric, or a baseline dispatch."""
    from clk_harness.orchestration.scoring import Signals
    from pathlib import Path as _P
    import tempfile
    from dataclasses import dataclass, field
    from typing import List as _List

    @dataclass
    class _Resp:
        text: str = ""
        ok: bool = True

    @dataclass
    class _Run:
        response: _Resp
        files_written: _List[str] = field(default_factory=list)

    class FakeRunner:
        def __init__(self):
            self.calls = []
            self.clk_cfg = {}

        def run(self, agent, objective, *, extra=None, dry_run=None):
            self.calls.append((agent, dry_run))
            return _Run(_Resp(""))

    class FakeEvaluator:
        def __init__(self):
            self.calls = 0
        def run(self):
            self.calls += 1
            return EvalResult(ok=True)

    with tempfile.TemporaryDirectory() as d:
        paths = Paths(root=_P(d))
        (paths.root / ".clk").mkdir(parents=True, exist_ok=True)
        runner = FakeRunner()
        ev = FakeEvaluator()
        from clk_harness.orchestration.autoresearch_loop import AutoresearchLoop
        loop = AutoresearchLoop(paths, runner, ev, max_iterations=1)
        # Dry run: main scoring must not dispatch or evaluate anything.
        loop._score_main(dry_run=True)
        assert runner.calls == [], "a dry run must not dispatch a baseline critic"
        assert ev.calls == 0, "a dry run must not run the gate"

"""Karpathy-style autoresearch loop, driven by the ralph agent.

Repeatedly:
  1. ralph surveys what is known and picks the highest-value open question
  2. analyst investigates the question
  3. critic reviews the finding
  4. record the learning, regardless of pass/fail

Ralph handles both refinement mode (pick one improvement → implement →
validate) and research mode (survey → question → experiment → record).
This loop puts ralph in research mode by framing each iteration as an
autoresearch step.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..budget import Budget, BudgetError, load_budget
from ..config import Paths
from ..experiments import ExperimentsAPI
from ..git_ops import add_all
from ..git_ops import commit as git_commit
from ..log import get_logger, log, log_exception
from ..utils.activity_log import log_event
from . import response_quality as _response_quality
from .agent import AgentRunner
from .evaluator import EvalResult, Evaluator
from .scoring import MARGIN, bind_worktree, compare_signals, decide, metric_command, parse_score, run_metric, score, Signals

logger = get_logger(__name__)


@dataclass
class Experiment:
    index: int
    started_at: str
    finished_at: str
    question: str
    finding: str
    committed: bool
    score: float = 0.0
    main_score: float = 0.0
    reason: str = ""
    branch: Optional[str] = None
    signals: Optional["Signals"] = None


class AutoresearchLoop:
    def __init__(
        self,
        paths: Paths,
        runner: AgentRunner,
        evaluator: Evaluator,
        *,
        max_iterations: int = 10,
        margin: float = MARGIN,
        metric_cmd: Optional[str] = None,
        objective: str = "",
        main_score: Optional[float] = None,
    ) -> None:
        self.paths = paths
        self.runner = runner
        self.evaluator = evaluator
        self.max_iterations = max_iterations
        # Slice 4: one scored experiment per step, kept only on a real margin.
        self.margin = margin
        self.metric_cmd = metric_cmd if metric_cmd is not None else metric_command(paths.root)
        self.objective = objective
        self.main_score = main_score
        self.experiments = ExperimentsAPI(paths.root)
        self.experiments._objective = objective
        # Slice 7: caps on by default; resumed from .clk/state/budget.json.
        self.budget_error: Optional[str] = None
        try:
            self.budget: Budget = load_budget(paths.root)
        except BudgetError as exc:
            logger.warning("autoresearch: %s; refusing to run on an unusable budget store", exc)
            self.budget = Budget.create(paths.root, config={})
            self.budget.persist = False
            self.budget_error = str(exc)

    def _score_main(self, dry_run: bool = False) -> Signals:
        """Score main with the same signals as an experiment, at loop start.

        The rubric comes from the critic, the same agent role that scores
        each experiment's rubric. One dispatch, charged to the budget.
        A dry run measures nothing and dispatches nothing.
        """
        if dry_run:
            return Signals()
        main_gate = self.evaluator.run()
        main_metric = run_metric(self.paths.root, self.metric_cmd) if self.metric_cmd and main_gate.ok else None
        main_rubric = None
        before = self._session_totals()
        critic = self.runner.run(
            "critic",
            f"Score the current state of the project against the rubric.",
            extra={"loop": "autoresearch", "baseline": True},
            dry_run=False,
        )
        main_rubric = parse_score(critic.response.text or "")
        if main_rubric is None:
            # Ask once more, then the rubric is unmeasured.
            critic = self.runner.run(
                "critic",
                f"Score the current state of the project against the rubric. Reply with SCORE: <0..1>.",
                extra={"loop": "autoresearch", "baseline": True, "retry": True},
                dry_run=False,
            )
            main_rubric = parse_score(critic.response.text or "")
        self._charge_budget(before)
        return Signals(
            gate_ok=bool(main_gate.ok),
            gate_weak=bool(getattr(main_gate, "weak", False)),
            metric=main_metric,
            rubric=main_rubric,
        )

    def run(self, *, dry_run: bool = False) -> List[Experiment]:
        if self.budget_error is not None:
            logger.error(f"autoresearch: {self.budget_error}; not running")
            return []
        out: List[Experiment] = []
        api = ExperimentsAPI(self.paths.root)
        api._objective = self.objective
        # Score main once at loop start when the caller passed no main score.
        if self.main_score is None:
            self.main_signals = self._score_main(dry_run=dry_run)
        else:
            self.main_signals = Signals()
        for i in range(1, self.max_iterations + 1):
            reason = self.budget.exhausted()
            if reason:
                log(f"autoresearch: budget exhausted ({reason}); stopping")
                break
            before = self._session_totals()
            # One scored experiment on its own branch, so keep() has a real
            # line to merge and discard() leaves the branch for reference.
            active = None if dry_run else api.start(f"iter-{i}")
            exp = self._step(i, dry_run=dry_run, experiment=active)
            out.append(exp)
            self._charge_budget(before)
            self._record(exp)
            if active is not None:
                # Every real experiment is decided, committed or not: a failed gate
                # still records a discard with its branch kept for reference.
                exp_signals = exp.signals or Signals()
                main_signals = getattr(self, "main_signals", None) or Signals()
                outcome, cmp_reason = compare_signals(
                    exp_signals.gate_ok, exp_signals.gate_weak,
                    main_signals.gate_ok, main_signals.gate_weak,
                    exp_signals.metric, main_signals.metric,
                    exp_signals.rubric, main_signals.rubric,
                    self.margin,
                )
                if outcome == "keep" and not exp.committed:
                    outcome = "discard"
                if outcome == "keep":
                    try:
                        api.keep(active.n, exp.score, exp.reason)
                        # Main takes the kept experiment's signals, not only its number.
                        self.main_signals = exp_signals
                        self.main_score = max(self.main_score or 0.0, exp.score)
                    except Exception as exc:
                        log_exception("autoresearch.keep", exc)
                else:
                    try:
                        api.discard(active.n, exp.score, exp.reason)
                    except Exception as exc:
                        log_exception("autoresearch.discard", exc)
            if (self.paths.state / "done.md").exists():
                break
        return out

    def _robustness_cfg(self) -> Dict[str, Any]:
        return dict(self.runner.clk_cfg.get("robustness") or {})

    # -- budget helpers --------------------------------------------------

    def _session_totals(self) -> tuple:
        """Runner's session cost/token counters (0 when a fake omits them)."""
        usd = float(getattr(self.runner, "session_usd", 0.0) or 0.0)
        tokens = int(getattr(self.runner, "session_tokens", 0) or 0)
        return usd, tokens

    def _charge_budget(self, before: tuple) -> None:
        usd, tokens = self._session_totals()
        self.budget.charge(
            iterations=1,
            usd=max(0.0, usd - float(before[0])),
            tokens=max(0, tokens - int(before[1])),
        )
        self.budget.save()

    def _observer_log(self, line: str) -> None:
        """Mirror a status line to both the log file and the TUI status pane."""
        log(line)
        obs = getattr(self.runner, "observer", None)
        if obs is not None:
            try:
                obs.log(line)
            except Exception as _exc:
                logger.debug("observer log failed: %s", _exc)

    def _step(
        self, idx: int, *, dry_run: bool, experiment: Optional[Any] = None
    ) -> Experiment:
        started = datetime.now().isoformat(timespec="seconds")
        min_chars = int(self._robustness_cfg().get("min_response_chars") or 40)
        self._observer_log(f"autoresearch #{idx} :: survey :: dispatching ralph")
        survey = self.runner.run(
            "ralph",
            f"Autoresearch step #{idx}: survey state and propose next experiment.",
            extra={"iteration": idx, "loop": "autoresearch"},
            dry_run=dry_run,
        )
        survey_quality = _response_quality.score(survey.response.text, min_chars=min_chars)
        if not survey_quality.ok and not survey_quality.recoverable:
            log_event(
                self.paths,
                "autoresearch_step_skipped_low_quality",
                agent="ralph",
                iteration=idx,
                survey_quality=survey_quality.summary(),
                flags=list(survey_quality.flags),
            )
            log(
                f"autoresearch #{idx}: skipping — survey returned no usable text",
                level="WARN",
            )
            finished = datetime.now().isoformat(timespec="seconds")
            return Experiment(
                index=idx,
                started_at=started,
                finished_at=finished,
                question="(survey produced no question; step skipped)",
                finding="",
                committed=False,
            )
        question_lines = (survey.response.text or "").strip().splitlines()
        question = next(
            (ln for ln in question_lines if ln.strip().startswith(("Q:", "Question:", "Hypothesis:"))),
            f"Open question #{idx}",
        )

        # Everything the score depends on must run and be measured in the
        # experiment's own worktree, not main.
        measure_root = experiment.worktree if experiment is not None else self.paths.root
        wt_override = experiment.worktree if experiment is not None else None
        eval_result: Optional[Any] = None
        with bind_worktree(self.runner, self.evaluator, wt_override):
            self._observer_log(f"autoresearch #{idx} :: analyst :: investigating: {question[:60]}")
            analyst = self.runner.run(
                "analyst",
                f"Investigate: {question}",
                extra={"iteration": idx, "loop": "autoresearch"},
                dry_run=dry_run,
            )
            self._observer_log(f"autoresearch #{idx} :: critic :: reviewing findings")
            critic = self.runner.run(
                "critic",
                f"Critique findings on: {question}",
                extra={"iteration": idx, "loop": "autoresearch"},
                dry_run=dry_run,
            )

            finding_preview = (analyst.response.text or "")[:400]

            # Slice 4: score the result. A failed gate is 0.0 by definition, so a
            # broken build is discarded and its branch is left for reference.
            rubric_score = parse_score(critic.response.text or "")
            if not dry_run and analyst.response.ok:
                eval_result = self.evaluator.run()

        metric_value = (
            run_metric(measure_root, self.metric_cmd)
            if self.metric_cmd and eval_result is not None and eval_result.ok
            else None
        )
        value = score(
            eval_result if eval_result is not None else EvalResult(ok=False),
            metric_value,
            rubric_score,
        )
        # Fair comparison: only signals measured on both sides take part.
        exp_signals = Signals(
            gate_ok=bool(eval_result.ok) if eval_result is not None else None,
            gate_weak=bool(getattr(eval_result, "weak", False)) if eval_result is not None else False,
            metric=metric_value,
            rubric=rubric_score,
        )
        main_signals = getattr(self, "main_signals", None) or Signals()
        outcome, reason = compare_signals(
            exp_signals.gate_ok, exp_signals.gate_weak,
            main_signals.gate_ok, main_signals.gate_weak,
            exp_signals.metric, main_signals.metric,
            exp_signals.rubric, main_signals.rubric,
            self.margin,
        )
        if eval_result is not None and not eval_result.ok:
            reason = "gate failed"

        # Work lands on the experiment's own branch, so a discard leaves it for
        # reference and a keep has exactly that line to merge into main.
        commit_root = experiment.worktree if experiment is not None else self.paths.root
        n = experiment.n if experiment is not None else str(idx)

        committed = False
        if not dry_run and eval_result is not None and eval_result.ok:
            if add_all(commit_root):
                committed = git_commit(
                    commit_root,
                    agent="autoresearch",
                    objective=question,
                    files_changed=analyst.files_written,
                    validation=f"critic ok={critic.response.ok}; score={value:.3f}; "
                               f"eval={eval_result.summary()[:200]}",
                    next_step="select next question",
                    body_extra=finding_preview,
                )

        if not dry_run and outcome == "keep" and not committed:
            outcome = "discard"
            reason = "commit failed"

        if outcome == "discard":
            log_event(
                self.paths,
                "autoresearch_discard",
                agent="autoresearch",
                iteration=idx,
                score=value,
                main_score=self.main_score,
                reason=reason,
            )
            log(f"autoresearch #{idx}: discarded ({reason}); branch kept", level="WARN")

        exp_record = Experiment(
            index=idx,
            started_at=started,
            finished_at=datetime.now().isoformat(timespec="seconds"),
            question=question,
            finding=finding_preview,
            committed=committed,
            score=value,
            main_score=self.main_score,
            reason=reason,
            branch=(experiment.branch if experiment is not None else None),
            signals=exp_signals,
        )
        self.experiments.log_run(
            n,
            idea=question,
            score=value,
            main_score=self.main_score,
            outcome=outcome,
            reason=reason,
        )
        return exp_record



    def _record(self, exp: Experiment) -> None:
        try:
            self.paths.state.mkdir(parents=True, exist_ok=True)
            record = dict(exp.__dict__)
            # Signals is a dataclass; convert to a plain dict so json can write it.
            if isinstance(record.get("signals"), Signals):
                record["signals"] = {
                    "gate_ok": record["signals"].gate_ok,
                    "gate_weak": record["signals"].gate_weak,
                    "metric": record["signals"].metric,
                    "rubric": record["signals"].rubric,
                }
            with (self.paths.state / "experiments.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception as exc:
            log_exception("orchestration.autoresearch_loop._record", exc)

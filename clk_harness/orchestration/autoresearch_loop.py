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
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Dict, List, Optional, Union

from ..budget import Budget, BudgetError, load_budget
from ..config import Paths
from ..experiments import ExperimentsAPI
from ..git_ops import add_all, head_sha
from ..git_ops import commit as git_commit
from ..log import get_logger, log, log_exception
from ..utils.activity_log import log_event
from . import checker as _checker
from . import receipts as _receipts
from . import response_quality as _response_quality
from .agent import AgentRunner
from .evaluator import EvalResult, Evaluator
from .scoring import (
    MARGIN,
    Signals,
    bind_worktree,
    decide_run,
    load_allowed_removals,
    measure_main_gate,
    metric_command,
    parse_score,
    run_metric,
    score,
    score_main,
)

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
    outcome: str = ""
    regressions: Union[List[str], str] = "not checked"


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
        # The number to show for main: the explicit score, or the best kept
        # run. It never drives the decision in signals mode (round 3 H1).
        self.main_display: Optional[float] = main_score
        self.main_kept = False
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

    def run(self, *, dry_run: bool = False) -> List[Experiment]:
        if self.budget_error is not None:
            logger.error(f"autoresearch: {self.budget_error}; not running")
            return []
        out: List[Experiment] = []
        api = ExperimentsAPI(self.paths.root)
        api._objective = self.objective
        # Allowed test removals are read from the main tree only, never from
        # an experiment's worktree (slice 2b).
        self.allowed_removals = load_allowed_removals(self.paths.root)
        # Score main once at loop start when the caller passed no main score.
        # No baseline dispatch when the budget is already exhausted (M1).
        if self.main_score is None and not dry_run and not self.budget.exhausted():
            before = self._session_totals()
            try:
                self.main_signals = score_main(
                    self.runner, self.evaluator, "critic",
                    self.paths.root, self.metric_cmd, dry_run=dry_run,
                )
            except Exception as exc:
                # A baseline that cannot be measured leaves the signals empty;
                # the loop goes on (round 3 M2).
                log_exception("orchestration.autoresearch_loop.score_main", exc)
                self.main_signals = Signals()
            self._charge_budget(before)
        elif not dry_run and not self.budget.exhausted():
            # An explicit main_score decides by number alone, but the
            # test-by-test rule still needs main's ids: measure the gate alone,
            # with no metric, rubric or model dispatch (review H1).
            try:
                self.main_signals = measure_main_gate(self.evaluator, self.paths.root)
            except Exception as exc:
                log_exception("orchestration.autoresearch_loop.measure_main_gate", exc)
                self.main_signals = Signals()
        else:
            # A dry run measures nothing.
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
                # Every real experiment is decided, committed or not: a failed
                # gate still records a discard with its branch kept for
                # reference. The decision was made once, in _step (round 3 M1).
                outcome = exp.outcome or "discard"
                if outcome == "keep" and not exp.committed:
                    outcome = "discard"
                if outcome == "keep":
                    try:
                        api.keep(active.n, exp.score, exp.reason)
                        # Main takes the kept experiment's signals, not only its
                        # number; the number is for display only. A kept run with
                        # no ids (or another kind) leaves main's tests alone, so
                        # they stay protected (review M1).
                        if exp.signals is not None:
                            if exp.regressions == "not checked" and self.main_signals.tests:
                                # A kept run with no ids (or another kind) leaves
                                # main's tests alone, but the other signals still
                                # move on. Main with no tests takes the new ones,
                                # so protection starts (review M1 round 2).
                                self.main_signals = replace(exp.signals, tests=self.main_signals.tests)
                            else:
                                self.main_signals = exp.signals
                        self.main_kept = True
                        if self.main_score is not None:
                            self.main_score = max(self.main_score, exp.score)
                        self.main_display = max(self.main_display or 0.0, exp.score)
                    except Exception as exc:
                        log_exception("autoresearch.keep", exc)
                else:
                    api.discard(active.n, exp.score, exp.reason)
            if (self.paths.state / "done.md").exists():
                break
        return out

    def _robustness_cfg(self) -> Dict[str, Any]:
        return dict(self.runner.clk_cfg.get("robustness") or {})

    def _checker_enabled(self) -> bool:
        return bool((self.runner.clk_cfg.get("checker") or {}).get("enabled", False))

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

        # Everything the score depends on must run and be measured in the
        # experiment's own worktree, not main: the survey too, so the shell
        # stubs and any state it writes land on the experiment's tree and the
        # main tree stays as it was (round 2 H5).
        measure_root = experiment.worktree if experiment is not None else self.paths.root
        wt_override = experiment.worktree if experiment is not None else None
        eval_result: Optional[Any] = None
        with bind_worktree(self.runner, self.evaluator, wt_override):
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
            tests=dict(getattr(eval_result, "tests", {}) or {}) if eval_result is not None else {},
        )
        main_signals = getattr(self, "main_signals", None) or Signals()
        outcome, reason, regressions = decide_run(
            value, exp_signals, main_signals, self.main_score, self.margin,
            self.main_kept, allowed_removals=self.allowed_removals,
        )
        if eval_result is not None and not eval_result.ok:
            reason = "gate failed"

        # Work lands on the experiment's own branch, so a discard leaves it for
        # reference and a keep has exactly that line to merge into main.
        commit_root = experiment.worktree if experiment is not None else self.paths.root
        n = experiment.n if experiment is not None else str(idx)

        # The model verdict is decided before the commit: a FAIL blocks the
        # keep, and with no experiment worktree the commit would already be on
        # main (review H4). A response with no explicit PASS or FAIL leaves no
        # model receipt at all.
        model_verdict = None
        if not dry_run:
            critic_response = getattr(critic, "response", None)
            if bool(getattr(critic_response, "ok", False)):
                model_verdict = _receipts.parse_verdict(getattr(critic_response, "text", "") or "")
            if outcome == "keep" and model_verdict == "fail":
                outcome = "discard"
                reason = "receipt failed: critic"

        # Slice 4: a separate checker writes a test for a kept result. Off by
        # default. It runs in the experiment worktree before the commit; the
        # producer's changes are staged first, so the checker's own edits are
        # never committed with the result.
        checker_verdict = None
        checker_script = None
        staged_for_checker = False
        if (
            not dry_run and outcome == "keep"
            and eval_result is not None and eval_result.ok
            and self._checker_enabled() and not self.budget.exhausted()
        ):
            staged_for_checker = add_all(commit_root)
            chk = _checker.run_checker(
                self.paths,
                experiment.worktree if experiment is not None else None,
                question, n,
                runner=self.runner,
                timeout=int((self.runner.clk_cfg.get("checker") or {}).get("timeout") or 120),
            )
            checker_verdict = chk.verdict
            checker_script = chk.script_path
            if checker_verdict == "fail":
                outcome = "discard"
                reason = "checker failed"

        def _do_commit() -> bool:
            return git_commit(
                commit_root,
                agent="autoresearch",
                objective=question,
                files_changed=analyst.files_written,
                validation=f"critic ok={critic.response.ok}; score={value:.3f}; "
                           f"eval={(eval_result.summary()[:200] if eval_result is not None else '')}",
                next_step="select next question",
                body_extra=finding_preview,
            )

        committed = False
        if (
            not dry_run and eval_result is not None and eval_result.ok
            and model_verdict != "fail" and checker_verdict != "fail"
        ):
            if staged_for_checker:
                committed = _do_commit()
            elif add_all(commit_root):
                committed = _do_commit()

        if not dry_run and outcome == "keep" and not committed:
            outcome = "discard"
            reason = "commit failed"

        if not dry_run and outcome == "keep" and committed:
            # A kept result records who verified it: the gate command (strong),
            # the critic when it gave an explicit verdict (weak), and the
            # checker script (strong, with its path).
            sha = head_sha(commit_root)
            if sha:
                _receipts.record_keep(
                    self.paths, n, sha,
                    producer="analyst", verifier="critic",
                    gate_ok=True,
                    model_verdict=model_verdict,
                )
                if checker_verdict == "pass" and checker_script:
                    _receipts.record_checker(
                        self.paths, n, sha, "analyst", checker_script,
                    )

        if outcome == "discard":
            log_event(
                self.paths,
                "autoresearch_discard",
                agent="autoresearch",
                iteration=idx,
                score=value,
                main_score=self.main_display or 0.0,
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
            main_score=self.main_display or 0.0,
            reason=reason,
            branch=(experiment.branch if experiment is not None else None),
            signals=exp_signals,
            outcome=outcome,
            regressions=regressions,
        )
        self.experiments.log_run(
            n,
            idea=question,
            score=value,
            main_score=self.main_display or 0.0,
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
                    "tests": dict(record["signals"].tests),
                }
            with (self.paths.state / "experiments.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception as exc:
            log_exception("orchestration.autoresearch_loop._record", exc)

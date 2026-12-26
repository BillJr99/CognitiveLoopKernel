"""Ralph / gnhf-style iterative loop.

Each iteration:
  1. fresh-context Ralph agent reads ``.clk/state/*`` and the latest commits
  2. picks one measurable improvement
  3. dispatches an engineer + qa pass
  4. validation runs
  5. if validation passes, the iteration is committed
  6. otherwise the working tree is reset to the pre-iteration HEAD

When ``robustness.plateau_window`` consecutive iterations stop showing
improvement, the loop escalates (forces consensus fan-out on the next
plan/engineer/qa via ``careful=true`` in extra), then reframes (asks the
chief to re-author the workflow), and finally terminates gracefully
rather than burning the full iteration budget. Same protocol applies
to regression — a failing iteration that follows a passing run
triggers a critic dispatch before the next plan.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Union

from ..budget import Budget, BudgetError, load_budget
from ..config import Paths
from ..experiments import ExperimentsAPI
from ..git_ops import add_all, has_changes, head_sha
from ..git_ops import commit as git_commit
from ..log import get_logger, log, log_exception
from ..utils.activity_log import log_event
from . import checker as _checker
from . import receipts as _receipts
from . import response_quality as _response_quality
from .agent import AgentRunner
from .evaluator import Evaluator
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
class IterationOutcome:
    index: int
    started_at: str
    finished_at: str
    objective: str
    improved: bool
    committed: bool
    eval_summary: str
    sha_before: Optional[str]
    sha_after: Optional[str]
    score: float = 0.0
    main_score: float = 0.0
    reason: str = ""
    branch: Optional[str] = None
    signals: Optional["Signals"] = None
    outcome: str = ""
    regressions: Union[List[str], str] = "not checked"


class RalphLoop:
    def __init__(
        self,
        paths: Paths,
        runner: AgentRunner,
        evaluator: Evaluator,
        *,
        max_iterations: int = 20,
        on_outcome: Optional[Callable[[IterationOutcome], Optional[str]]] = None,
        prompt_extra: Optional[
            Union[Dict[str, Any], Callable[[int, List[IterationOutcome]], Dict[str, Any]]]
        ] = None,
        margin: float = MARGIN,
        metric_cmd: Optional[str] = None,
        objective: str = "",
        main_score: Optional[float] = None,
    ) -> None:
        self.paths = paths
        self.runner = runner
        self.evaluator = evaluator
        self.max_iterations = max_iterations
        # Slice 4: score each iteration and keep only a real improvement.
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
        # Slice 7: caps on by default; the file-backed store resumes with the
        # project so a restarted `clk` keeps the spend it already used.
        self.budget_error: Optional[str] = None
        try:
            self.budget: Budget = load_budget(paths.root)
        except BudgetError as exc:
            logger.warning("ralph: %s; refusing to run on an unusable budget store", exc)
            self.budget = Budget.create(paths.root, config={})
            self.budget.persist = False
            self.budget_error = str(exc)
        # Optional wrapper hooks (the overnight loop uses both; default runs
        # behave exactly as before). ``on_outcome`` sees every recorded
        # outcome and may return ``"stop"`` to end the loop after it.
        # ``prompt_extra`` adds keys to each iteration's prompt ``extra`` —
        # either a fixed mapping or a callable of (index, past outcomes).
        self.on_outcome = on_outcome
        self.prompt_extra = prompt_extra

    def _observer_log(self, line: str) -> None:
        """Mirror a status line to both the log file and the TUI status pane."""
        log(line)
        obs = getattr(self.runner, "observer", None)
        if obs is not None:
            try:
                obs.log(line)
            except Exception as _exc:
                logger.debug("observer log failed: %s", _exc)

    def run(self, *, dry_run: bool = False) -> List[IterationOutcome]:
        if self.budget_error is not None:
            logger.error(f"ralph: {self.budget_error}; not running")
            return []
        outcomes: List[IterationOutcome] = []
        plateau_streak = 0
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
                    self.runner, self.evaluator, "qa",
                    self.paths.root, self.metric_cmd, dry_run=dry_run,
                )
            except Exception as exc:
                # A baseline that cannot be measured leaves the signals empty;
                # the loop goes on (round 3 M2).
                log_exception("orchestration.ralph_loop.score_main", exc)
                self.main_signals = Signals()
            self._charge_budget(before)
        elif not dry_run and not self.budget.exhausted():
            # An explicit main_score decides by number alone, but the
            # test-by-test rule still needs main's ids: measure the gate alone,
            # with no metric, rubric or model dispatch (review H1).
            try:
                self.main_signals = measure_main_gate(self.evaluator, self.paths.root)
            except Exception as exc:
                log_exception("orchestration.ralph_loop.measure_main_gate", exc)
                self.main_signals = Signals()
        else:
            # A dry run measures nothing.
            self.main_signals = Signals()
        for i in range(1, self.max_iterations + 1):
            reason = self.budget.exhausted()
            if reason:
                log(f"ralph: budget exhausted ({reason}); stopping")
                break
            before = self._session_totals()
            # One scored experiment on its own branch, as autoresearch does.
            active = None if dry_run else api.start(f"iter-{i}")
            adaptive_extra = self._adaptive_extra(outcomes)
            if self.prompt_extra is not None:
                if callable(self.prompt_extra):
                    hook_extra = self.prompt_extra(i, outcomes)
                else:
                    hook_extra = self.prompt_extra
                if hook_extra:
                    adaptive_extra = {**adaptive_extra, **hook_extra}
            outcome = self._iterate(
                i, dry_run=dry_run, adaptive_extra=adaptive_extra, experiment=active,
            )
            outcomes.append(outcome)
            self._charge_budget(before)
            self._record(outcome)
            if active is not None:
                # The decision was made once, in _iterate, by the one rule for
                # both modes; here it is only acted on (round 3 M1).
                decided = outcome.outcome or "discard"
                if decided == "keep" and not outcome.committed:
                    decided = "discard"
                try:
                    if decided == "keep":
                        api.keep(active.n, outcome.score, outcome.reason)
                        # main takes the kept experiment's signals, not only its
                        # number; the number is for display only. A kept run with
                        # no ids (or another kind) leaves main's tests alone, so
                        # they stay protected (review M1).
                        if outcome.signals is not None:
                            if outcome.regressions == "not checked" and self.main_signals.tests:
                                # A kept run with no ids (or another kind) leaves
                                # main's tests alone, but the other signals still
                                # move on. Main with no tests takes the new ones,
                                # so protection starts (review M1 round 2).
                                self.main_signals = replace(outcome.signals, tests=self.main_signals.tests)
                            else:
                                self.main_signals = outcome.signals
                        self.main_kept = True
                        if self.main_score is not None:
                            self.main_score = max(self.main_score, outcome.score)
                        self.main_display = max(self.main_display or 0.0, outcome.score)
                    else:
                        api.discard(active.n, outcome.score, outcome.reason)
                except Exception as exc:
                    log_exception("ralph.decide", exc)
            if self.on_outcome is not None and self.on_outcome(outcome) == "stop":
                break
            if self._is_done():
                log("ralph: completion criteria met; stopping")
                break
            # Plateau / regression detection runs only when we have
            # enough history; on the first few iterations we let the
            # loop warm up.
            verdict = self._progress_verdict(outcomes)
            if verdict == "plateau":
                plateau_streak += 1
                self._handle_plateau(i, plateau_streak, dry_run=dry_run)
                if self._should_terminate_for_plateau(plateau_streak):
                    self._write_plateau_done(i, plateau_streak)
                    break
            elif verdict == "regressing":
                plateau_streak = 0
                self._handle_regression(i, dry_run=dry_run)
            else:
                plateau_streak = 0
        return outcomes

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

    # -- adaptive helpers ------------------------------------------------

    def _robustness_cfg(self) -> Dict[str, Any]:
        return dict(self.runner.clk_cfg.get("robustness") or {})

    def _checker_enabled(self) -> bool:
        return bool((self.runner.clk_cfg.get("checker") or {}).get("enabled", False))

    def _plateau_window(self) -> int:
        try:
            return max(2, int(self._robustness_cfg().get("plateau_window") or 3))
        except (TypeError, ValueError):
            return 3

    def _plateau_action(self) -> str:
        action = str(self._robustness_cfg().get("plateau_action") or "escalate_then_reframe").lower()
        return action

    def _progress_verdict(self, outcomes: List[IterationOutcome]) -> str:
        """Return one of ``"improving" | "plateau" | "regressing"``."""
        window = self._plateau_window()
        if len(outcomes) < window:
            return "improving"
        recent = outcomes[-window:]
        improvements = sum(1 for o in recent if o.improved)
        if improvements == 0:
            return "plateau"
        # Regression: last iteration failed after at least one prior
        # iteration in the window passed.
        if not recent[-1].improved and any(o.improved for o in recent[:-1]):
            return "regressing"
        return "improving"

    def _adaptive_extra(self, outcomes: List[IterationOutcome]) -> Dict[str, Any]:
        """Extra fields injected into the next iteration's dispatches.

        Right now this is just the ``careful`` flag: when we're stuck,
        force consensus fan-out (the wrapper in
        :class:`AgentRunner.run` treats ``careful=true`` as a trigger
        for ``auto_consensus`` and ``auto_refine``).
        """
        if not outcomes or self._progress_verdict(outcomes) == "improving":
            return {}
        return {"careful": True, "loop_adaptive": True}

    def _handle_plateau(self, idx: int, streak: int, *, dry_run: bool) -> None:
        action = self._plateau_action()
        log_event(
            self.paths,
            "ralph_plateau_detected",
            agent="ralph",
            iteration=idx,
            streak=streak,
            action=action,
        )
        log(
            f"ralph: plateau detected at iteration {idx} (streak={streak}); "
            f"action={action}",
            level="WARN",
        )
        if action in ("escalate_only", "escalate_then_reframe"):
            # Escalation is already wired via _adaptive_extra setting
            # careful=true on the next iteration; just record the intent.
            log_event(self.paths, "ralph_plateau_escalate", agent="ralph", iteration=idx)
            self._observer_log(
                f"ralph #{idx} :: plateau escalate :: enabling consensus fan-out (streak={streak})"
            )
        if action in ("reframe_only", "escalate_then_reframe") and streak >= 2 and not dry_run:
            try:
                self._observer_log(
                    f"ralph #{idx} :: plateau reframe :: dispatching chief to re-cast workflow "
                    f"(streak={streak})"
                )
                self.runner.run(
                    "chief",
                    (
                        f"Plateau dispatch — Ralph has run {streak} consecutive "
                        "iterations without measurable improvement. Re-cast roles "
                        "or re-author the engineering workflow with a "
                        "PROPOSE_WORKFLOW so the next iterations attempt a "
                        "qualitatively different approach (new metric, new "
                        "experiment family). Avoid another marginal tweak."
                    ),
                    extra={
                        "phase": "recovery",
                        "loop": "ralph",
                        "iteration": idx,
                        "plateau_streak": streak,
                    },
                    dry_run=dry_run,
                )
            except Exception as exc:
                log_exception("orchestration.ralph_loop._handle_plateau.reframe", exc)

    def _handle_regression(self, idx: int, *, dry_run: bool) -> None:
        log_event(self.paths, "ralph_regression_detected", agent="ralph", iteration=idx)
        log(f"ralph: regression detected at iteration {idx}", level="WARN")
        self._observer_log(f"ralph #{idx} :: regression detected :: dispatching critic")
        if dry_run:
            return
        # Ask the critic to look at what just broke before we plan the
        # next iteration. The critic posts to the blackboard and
        # subsequent ralph runs will see it via $blackboard_digest.
        try:
            self.runner.run(
                "critic",
                (
                    f"Ralph regression check — the iteration before #{idx + 1} "
                    "regressed (it ran but did not improve the metric, after a "
                    "prior passing run). Read the latest commit and the "
                    "evaluator output, identify what broke, and post a brief "
                    "POST: critique block so the next ralph iteration avoids "
                    "the same trap."
                ),
                extra={"phase": "recovery", "loop": "ralph", "iteration": idx},
                dry_run=dry_run,
            )
        except Exception as exc:
            log_exception("orchestration.ralph_loop._handle_regression", exc)

    def _should_terminate_for_plateau(self, streak: int) -> bool:
        action = self._plateau_action()
        # Off → never terminate from plateau detection.
        if action in ("off", "false", "0", ""):
            return False
        # After the escalate + reframe attempts plus two more chances to
        # break out, give up gracefully.
        return streak >= max(2, self._plateau_window()) + 2

    def _write_plateau_done(self, idx: int, streak: int) -> None:
        try:
            self.paths.state.mkdir(parents=True, exist_ok=True)
            (self.paths.state / "done.md").write_text(
                f"# Ralph plateau termination\n\n"
                f"Stopped at iteration {idx} after {streak} consecutive "
                "iterations without measurable improvement.\n"
                "Escalation + reframe attempts did not break the plateau, "
                "so the loop terminated gracefully rather than burning the "
                "remaining iteration budget.\n",
                encoding="utf-8",
            )
            log_event(
                self.paths,
                "ralph_plateau_terminated",
                agent="ralph",
                iteration=idx,
                streak=streak,
            )
        except Exception as exc:
            log_exception("orchestration.ralph_loop._write_plateau_done", exc)

    def _iterate(
        self,
        idx: int,
        *,
        dry_run: bool,
        adaptive_extra: Optional[Dict[str, Any]] = None,
        experiment: Optional[Any] = None,
    ) -> IterationOutcome:
        started = datetime.now().isoformat(timespec="seconds")
        before = head_sha(self.paths.root)
        objective = f"Ralph iteration #{idx}: select and execute one measurable improvement."
        base_extra: Dict[str, Any] = {"iteration": idx, "loop": "ralph"}
        base_extra.update(adaptive_extra or {})

        # 1. Plan with Ralph
        self._observer_log(f"ralph #{idx} :: plan :: dispatching ralph")
        plan = self.runner.run(
            "ralph",
            objective,
            extra=base_extra,
            dry_run=dry_run,
        )

        # Quality guard: a Ralph that returned empty / malformed
        # planner output can't drive a productive iteration, so we
        # short-circuit rather than re-using whatever stray line happens
        # to be at index 0.
        plan_quality = _response_quality.score(
            plan.response.text,
            min_chars=int((self._robustness_cfg().get("min_response_chars") or 40)),
        )
        eng_obj_lines = (plan.response.text or "").strip().splitlines()
        if not plan_quality.ok and not plan_quality.recoverable:
            eng_obj_text = ""
        else:
            eng_obj_text = eng_obj_lines[0] if eng_obj_lines else ""
        if not eng_obj_text:
            log_event(
                self.paths,
                "ralph_iteration_skipped_low_quality",
                agent="ralph",
                iteration=idx,
                plan_quality=plan_quality.summary(),
                flags=list(plan_quality.flags),
            )
            log(
                f"ralph #{idx}: skipping — planner returned no usable objective",
                level="WARN",
            )
            finished = datetime.now().isoformat(timespec="seconds")
            return IterationOutcome(
                index=idx,
                started_at=started,
                finished_at=finished,
                objective="(planner produced no objective; iteration skipped)",
                improved=False,
                committed=False,
                eval_summary="skipped: planner low quality",
                sha_before=before,
                sha_after=before,
            )

        # 2. Engineer one slice, 3. QA pass, 4. Validate in the experiment worktree.
        work_root = experiment.worktree if experiment is not None else self.paths.root
        wt_override = experiment.worktree if experiment is not None else None
        engineer_extra = dict(base_extra)
        engineer_extra["from"] = "ralph"
        with bind_worktree(self.runner, self.evaluator, wt_override):
            self._observer_log(f"ralph #{idx} :: engineer :: {eng_obj_text[:60]}")
            engineer = self.runner.run(
                "engineer",
                eng_obj_text,
                extra=engineer_extra,
                dry_run=dry_run,
            )

            # 3. QA pass
            self._observer_log(f"ralph #{idx} :: qa :: dispatching audit pass")
            qa = self.runner.run(
                "qa",
                f"Audit changes from iteration #{idx} and validate.",
                extra=base_extra,
                dry_run=dry_run,
            )

            # 4. Validate via configured checks
            eval_result = self.evaluator.run()

        # Slice 4: score, keep only a real margin, and log every run.
        metric_value = (
            run_metric(work_root, self.metric_cmd)
            if self.metric_cmd and eval_result.ok
            else None
        )
        rubric_score = parse_score(qa.response.text or "")
        value = score(eval_result, metric_value, rubric_score)
        # Fair comparison: only signals measured on both sides take part.
        exp_signals = Signals(
            gate_ok=bool(eval_result.ok),
            gate_weak=bool(getattr(eval_result, "weak", False)),
            metric=metric_value,
            rubric=rubric_score,
            tests=dict(getattr(eval_result, "tests", {}) or {}),
        )
        main_signals = getattr(self, "main_signals", None) or Signals()
        outcome, reason, regressions = decide_run(
            value, exp_signals, main_signals, self.main_score, self.margin,
            self.main_kept, allowed_removals=self.allowed_removals,
        )
        if not eval_result.ok:
            reason = "gate failed"

        # Work lands on the experiment's own branch, so a discard leaves it for
        # reference and a keep merges exactly that line into main.
        commit_root = experiment.worktree if experiment is not None else self.paths.root
        n = experiment.n if experiment is not None else str(idx)

        # The model verdict is decided before the commit: a FAIL blocks the
        # keep, and with no experiment worktree the commit would already be on
        # main (review H4). A response with no explicit PASS or FAIL leaves no
        # model receipt at all.
        model_verdict = None
        if not dry_run:
            qa_response = getattr(qa, "response", None)
            if bool(getattr(qa_response, "ok", False)):
                model_verdict = _receipts.parse_verdict(getattr(qa_response, "text", "") or "")
            if outcome == "keep" and model_verdict == "fail":
                outcome = "discard"
                reason = "receipt failed: qa"

        # Slice 4: a separate checker writes a test for a kept result. Off by
        # default. It runs in the experiment worktree before the commit; the
        # producer's changes are staged first, so the checker's own edits are
        # never committed with the result.
        checker_verdict = None
        checker_script = None
        staged_for_checker = False
        if (
            not dry_run and outcome == "keep"
            and eval_result.ok and engineer.response.ok and has_changes(commit_root)
            and self._checker_enabled() and not self.budget.exhausted()
        ):
            staged_for_checker = add_all(commit_root)
            chk = _checker.run_checker(
                self.paths,
                experiment.worktree if experiment is not None else None,
                eng_obj_text, n,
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
                agent="ralph",
                objective=eng_obj_text,
                files_changed=engineer.files_written,
                validation=eval_result.summary(),
                next_step="select next improvement",
                body_extra=f"iteration {idx}; qa ok={qa.response.ok}; score={value:.3f}",
            )

        committed = False
        if not dry_run and model_verdict != "fail" and checker_verdict != "fail":
            if eval_result.ok and engineer.response.ok and has_changes(commit_root):
                if staged_for_checker:
                    committed = _do_commit()
                elif add_all(commit_root):
                    committed = _do_commit()
            elif not eval_result.ok:
                # No hard reset: run() records a discard and the branch is kept.
                log(f"ralph #{idx}: discarded ({reason}); branch kept", level="WARN")

        if not dry_run and outcome == "keep" and not committed:
            outcome = "discard"
            reason = "commit failed"

        if not dry_run and outcome == "keep" and committed:
            # A kept result records who verified it: the gate command (strong),
            # qa when it gave an explicit verdict (weak), and the checker
            # script (strong, with its path).
            sha = head_sha(commit_root)
            if sha:
                _receipts.record_keep(
                    self.paths, n, sha,
                    producer="engineer", verifier="qa",
                    gate_ok=bool(eval_result.ok),
                    model_verdict=model_verdict,
                )
                if checker_verdict == "pass" and checker_script:
                    _receipts.record_checker(
                        self.paths, n, sha, "engineer", checker_script,
                    )

        self.experiments.log_run(
            n,
            idea=eng_obj_text,
            score=value,
            main_score=self.main_score or 0.0,
            outcome=outcome,
            reason=reason,
        )
        finished = datetime.now().isoformat(timespec="seconds")
        return IterationOutcome(
            index=idx,
            started_at=started,
            finished_at=finished,
            objective=eng_obj_text,
            improved=eval_result.ok and engineer.response.ok,
            committed=committed,
            eval_summary=eval_result.summary(),
            sha_before=before,
            sha_after=head_sha(commit_root),
            score=value,
            main_score=self.main_display or 0.0,
            signals=exp_signals,
            outcome=outcome,
            reason=reason,
            regressions=regressions,
            branch=(experiment.branch if experiment is not None else None),
        )

    def _is_done(self) -> bool:
        return (self.paths.state / "done.md").exists()

    def _record(self, outcome: IterationOutcome) -> None:
        try:
            self.paths.state.mkdir(parents=True, exist_ok=True)
            record = dict(outcome.__dict__)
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
            # Write PROGRESS.md to the project root so agents can read and
            # append to it (agents cannot write .clk/state/ via ACTIONs).
            progress = self.paths.root / "PROGRESS.md"
            line = (
                f"- iter {outcome.index} @ {outcome.finished_at} "
                f"improved={outcome.improved} committed={outcome.committed} :: {outcome.objective}\n"
            )
            with progress.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception as exc:
            log_exception("orchestration.ralph_loop._record", exc)

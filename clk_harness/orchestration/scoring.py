"""Slice 4: score an experiment, decide keep or discard, and log the run.

One score in ``0..1`` combines three signals:

* the gate (the existing :class:`Evaluator`): a failed gate is always 0.0,
* the optional metric command from ``.clk/eval.yaml`` (``metric``),
* the critic's rubric score (``.clk/rubric.md``), read by the critic agent
  and returned as ``SCORE: <0..1>``.

An experiment is kept only when it beats ``main_score`` by at least
``MARGIN`` (default 0.02). Every run is appended to
``.clk/runs/log.jsonl``; the improvement prompt reads the last N entries.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

from ..config import Paths
from ..log import log
from ..utils.logging_utils import log_exception
from .evaluator import EvalResult, regressions

#: Default keep threshold over main: keep only on >= 0.02 improvement.
MARGIN = 0.02

#: Weights for the three signals. The gate is binary, so it contributes
#: its full weight only when it passes.
WEIGHT_GATE = 0.6
WEIGHT_METRIC = 0.2
WEIGHT_RUBRIC = 0.2

_SCORE_RE = re.compile(
    r"^[ \t]*SCORE\s*:\s*([0-9]*\.?[0-9]+)", re.IGNORECASE | re.MULTILINE
)


@dataclass
class Signals:
    """Signals (gate, metric, rubric) for a run, used for fair comparison."""
    gate_ok: Optional[bool] = None     # None = not measured
    gate_weak: bool = False            # True if gate EvalResult.weak
    metric: Optional[float] = None      # None = not measured
    rubric: Optional[float] = None      # None = not measured
    tests: Dict[str, str] = field(default_factory=dict)  # id -> passed|failed|skipped


@contextmanager
def bind_worktree(
    runner: Any,
    evaluator: Any,
    work_root: Optional[Path],
) -> Iterator[None]:
    """Bind ``runner.paths`` and ``evaluator.root`` to ``work_root`` for one step."""
    if work_root is None:
        yield
        return
    orig_paths = getattr(runner, "paths", None)
    orig_eval_root = getattr(evaluator, "root", None)
    if orig_paths is not None:
        runner.paths = Paths.for_worktree(orig_paths, work_root)
    if orig_eval_root is not None:
        evaluator.root = work_root
    try:
        yield
    finally:
        if orig_paths is not None:
            runner.paths = orig_paths
        if orig_eval_root is not None:
            evaluator.root = orig_eval_root


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def score(
    gate_result: Any,
    metric_value: Optional[float],
    rubric_score: Optional[float],
    weights: Optional[Dict[str, float]] = None,
) -> float:
    """Return one ``0..1`` score for an experiment.

    ``gate_result`` is an ``EvalResult`` (or anything with ``.ok``). A failed
    gate scores exactly ``0.0``, regardless of the other signals. With a
    passing gate the result is the weighted sum of the gate (as 1.0), the
    metric and the rubric; a missing signal contributes its share of the
    weight times zero rather than being renormalized, so an unmeasured run
    cannot look better than a measured one.
    """
    w_gate = float((weights or {}).get("gate", WEIGHT_GATE))
    w_metric = float((weights or {}).get("metric", WEIGHT_METRIC))
    w_rubric = float((weights or {}).get("rubric", WEIGHT_RUBRIC))

    ok = bool(getattr(gate_result, "ok", False))
    if not ok:
        return 0.0
    total = w_gate
    if metric_value is not None:
        total += w_metric * _clamp(metric_value)
    if rubric_score is not None:
        total += w_rubric * _clamp(rubric_score)

    # Divide by the full weight sum, never just the present signals: a run missing
    # one signal must not be renormalized up to look better than a measured one.
    weight_sum = w_gate + w_metric + w_rubric
    if weight_sum <= 0:
        return 0.0
    return _clamp(total / weight_sum)


def decide(score: float, main_score: float, margin: float = MARGIN) -> str:
    """Return ``"keep"`` when ``score`` beats ``main_score`` by ``margin``."""
    return "keep" if float(score) - float(main_score) >= margin else "discard"

def compare_signals(
    exp_gate_ok: Optional[bool], exp_gate_weak: bool,
    main_gate_ok: Optional[bool], main_gate_weak: bool,
    exp_metric: Optional[float], main_metric: Optional[float],
    exp_rubric: Optional[float], main_rubric: Optional[float],
    margin: float = MARGIN,
    main_kept: bool = False,
) -> tuple:
    """Compare experiment signals against main signals on the same basis.

    Returns (outcome, reason) where outcome is "keep" or "discard".
    Only signals measured on BOTH sides take part in the comparison;
    a signal missing on either side is left out on both.
    """
    # A red experiment is discarded first, before any other rule.
    if exp_gate_ok is False:
        return "discard", "experiment gate red"

    # Greenfield: main gate weak or red, experiment gate real and green = keep.
    if (main_gate_ok is False or main_gate_weak) and exp_gate_ok is True and not exp_gate_weak:
        return "keep", "greenfield: main gate weak or red, experiment gate green"

    # An overnight success with only the gate measured: both green and nothing
    # measured against it, so it commits once (round 1 M3). A later round with
    # the same bare signals is not an improvement.
    if (
        not main_kept
        and exp_gate_ok is True and main_gate_ok is True
        and not exp_gate_weak and not main_gate_weak
        and exp_metric is None and main_metric is None
        and exp_rubric is None and main_rubric is None
    ):
        return "keep", "both gates green; no metric or rubric measured"

    # Weak against weak: decided by metric/rubric only (no gate weight).
    both_weak = exp_gate_weak and main_gate_weak

    # Use only signals measured on both sides.
    exp_total = 0.0
    main_total = 0.0
    signals_used = []

    if not both_weak and exp_gate_ok is not None and main_gate_ok is not None:
        exp_total += WEIGHT_GATE * (1.0 if exp_gate_ok else 0.0)
        main_total += WEIGHT_GATE * (1.0 if main_gate_ok else 0.0)
        signals_used.append("gate")

    if exp_metric is not None and main_metric is not None:
        exp_total += WEIGHT_METRIC * _clamp(exp_metric)
        main_total += WEIGHT_METRIC * _clamp(main_metric)
        signals_used.append("metric")

    if exp_rubric is not None and main_rubric is not None:
        exp_total += WEIGHT_RUBRIC * _clamp(exp_rubric)
        main_total += WEIGHT_RUBRIC * _clamp(main_rubric)
        signals_used.append("rubric")

    # No signal measured on both sides and gates equal: discard.
    if not signals_used:
        return "discard", "no comparable signal"

    reason = f"score {exp_total:.3f} vs main {main_total:.3f} (margin {margin:.3f}, signals: {', '.join(signals_used)})"
    if exp_total - main_total >= margin:
        return "keep", reason
    return "discard", reason


def _baseline_worktree(root: Path):
    """A throwaway worktree of main to score the baseline in, or None."""
    import subprocess
    import tempfile

    wt: Optional[Path] = None
    try:
        wt_dir = root / ".clk" / "worktrees"
        wt_dir.mkdir(parents=True, exist_ok=True)
        wt = Path(tempfile.mkdtemp(prefix="baseline-", dir=str(wt_dir)))
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(wt), "HEAD"],
            cwd=str(root), check=True, capture_output=True, text=True,
        )
        return wt
    except Exception as exc:
        log_exception("orchestration.scoring.score_main.worktree", exc)
        if wt is not None:
            try:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt)],
                    cwd=str(root), capture_output=True,
                )
            except Exception:
                pass
        return None


def _remove_baseline(root: Path, wt: Optional[Path]) -> None:
    """Remove a throwaway baseline worktree, ignoring a failure to do so."""
    if wt is None:
        return
    import subprocess

    try:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt)],
            cwd=str(root), capture_output=True,
        )
    except Exception:
        pass


def _measure_main(
    runner: Any,
    evaluator: Any,
    role: str,
    root: Path,
    metric_cmd: Optional[str],
) -> Signals:
    """One baseline measurement: the gate, the metric, then the rubric."""
    main_gate = evaluator.run()
    main_metric = run_metric(root, metric_cmd) if metric_cmd and main_gate.ok else None
    main_rubric = None
    r1 = runner.run(
        role,
        "Score the current state of the project against the rubric.",
        extra={"loop": "baseline", "baseline": True},
        dry_run=False,
    )
    main_rubric = parse_score(r1.response.text or "")
    if main_rubric is None:
        # Ask once more, then the rubric is unmeasured.
        r2 = runner.run(
            role,
            "Score the current state of the project against the rubric. Reply with SCORE: <0..1>.",
            extra={"loop": "baseline", "baseline": True, "retry": True},
            dry_run=False,
        )
        main_rubric = parse_score(r2.response.text or "")
    return Signals(
        gate_ok=bool(main_gate.ok),
        gate_weak=bool(getattr(main_gate, "weak", False)),
        metric=main_metric,
        rubric=main_rubric,
        tests=dict(getattr(main_gate, "tests", {}) or {}),
    )


def score_main(
    runner: Any,
    evaluator: Any,
    role: str,
    root: Path,
    metric_cmd: Optional[str],
    dry_run: bool = False,
) -> Signals:
    """Score main with the same signals as an experiment, at loop start.

    The rubric comes from [role], the same agent role that scores each
    experiment's rubric (critic in autoresearch, qa in ralph). One dispatch,
    charged to the budget by the caller. A dry run measures nothing and
    dispatches nothing.

    The baseline runs in its own worktree, as an experiment does, so a gate
    or a provider that writes files leaves the main tree as it was (round 2
    H5).
    """
    if dry_run:
        return Signals()
    root = Path(root)
    wt = _baseline_worktree(root)
    try:
        if wt is None:
            return _measure_main(runner, evaluator, role, root, metric_cmd)
        with bind_worktree(runner, evaluator, wt):
            return _measure_main(runner, evaluator, role, wt, metric_cmd)
    finally:
        _remove_baseline(root, wt)


def measure_main_gate(evaluator: Any, root: Path) -> Signals:
    """Measure main's gate alone, for the explicit ``--main-score`` mode.

    No metric, no rubric and no model dispatch: the explicit number still
    decides everything except the test-by-test rule, which needs main's test
    ids. The gate runs in a throwaway worktree, as an experiment's does. A gate
    that cannot be measured leaves the signals empty, so the record says
    ``regressions: "not checked"`` and the loop goes on.
    """
    root = Path(root)
    wt = _baseline_worktree(root)
    try:
        if wt is None:
            gate = evaluator.run()
        else:
            with bind_worktree(None, evaluator, wt):
                gate = evaluator.run()
    except Exception as exc:
        log_exception("orchestration.scoring.measure_main_gate", exc)
        return Signals()
    finally:
        _remove_baseline(root, wt)
    return Signals(
        gate_ok=bool(getattr(gate, "ok", False)),
        gate_weak=bool(getattr(gate, "weak", False)),
        tests=dict(getattr(gate, "tests", {}) or {}),
    )


def _test_kind(tests: Dict[str, str]) -> Optional[str]:
    """The kind of ids in [tests], or None when there are none.

    ``command:<cmd>`` ids come from a non-pytest command; everything else is a
    per-test id. Only ids of the same kind are comparable.
    """
    if not tests:
        return None
    return "command" if all(t.startswith("command:") for t in tests) else "test"


def _name_ids(ids: List[str]) -> str:
    """Name up to five ids, then the count still hidden."""
    shown = ", ".join(ids[:5])
    if len(ids) > 5:
        shown += f", +{len(ids) - 5} more"
    return shown


def regression_check(
    exp_tests: Dict[str, str],
    main_tests: Dict[str, str],
    allowed: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[List[str]], str]:
    """Apply the test-by-test rule (slice 2b).

    Returns ``(blocking, note)``. ``blocking`` is None when the rule does not
    apply (a side has no ids, or the id kinds differ), else the sorted ids that
    passed on main and now failed, were skipped or went missing, minus the
    allowed removals. ``note`` names the allowed removals that were used.
    """
    allowed = allowed or {}
    kind_exp = _test_kind(exp_tests)
    kind_main = _test_kind(main_tests)
    if kind_exp is None or kind_main is None or kind_exp != kind_main:
        log("test regressions not checked: both sides need ids of the same kind")
        return None, ""
    raw = regressions(
        EvalResult(ok=True, tests=dict(main_tests)),
        EvalResult(ok=True, tests=dict(exp_tests)),
    )
    used = [(tid, allowed[tid]) for tid in raw if tid in allowed]
    blocking = [tid for tid in raw if tid not in allowed]
    note = ""
    if used:
        note = "allowed removals: " + ", ".join(f"{tid} ({why})" for tid, why in used)
    return blocking, note


def load_allowed_removals(root: Path) -> Dict[str, str]:
    """Read ``.clk/allowed-test-removals.json`` from the main tree.

    The file is a list of ``{id, reason}``. An entry without an id or a reason
    is ignored with a log line. Only the main tree is read, never an
    experiment's worktree, so the agent under test cannot excuse itself.
    """
    path = Path(root) / ".clk" / "allowed-test-removals.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, list):
        return {}
    out: Dict[str, str] = {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        tid = entry.get("id")
        why = entry.get("reason")
        if not tid or not why:
            log("allowed-test-removals: ignored an entry without an id or a reason")
            continue
        out[str(tid)] = str(why)
    return out


def decide_run(
    exp_score: float,
    exp_signals: Signals,
    main_signals: Signals,
    main_score: Optional[float],
    margin: float = MARGIN,
    main_kept: bool = False,
    allowed_removals: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Union[List[str], str]]:
    """Decide one run once, for the record and for the loop's action.

    An explicit number decides by number alone; otherwise the same
    :func:`compare_signals` gives both the outcome and its reason, so the two
    can never disagree (round 3 M1). A test that passed on main and now
    failed, was skipped or went missing discards first, after a red experiment
    gate, and no score, rubric or explicit number outvotes it (slice 2b). The
    third value is the record's ``regressions``: a list of blocking ids, or
    ``"not checked"`` when the rule did not apply.
    """
    if exp_signals.gate_ok is False:
        return "discard", "experiment gate red", "not checked"
    blocking, note = regression_check(
        exp_signals.tests, main_signals.tests, allowed_removals
    )
    if blocking:
        reason = f"regressions: {len(blocking)} ({_name_ids(blocking)})"
        if note:
            reason = f"{reason}; {note}"
        return "discard", reason, blocking
    if main_score is not None:
        outcome = "keep" if decide(exp_score, main_score, margin) == "keep" else "discard"
        reason = f"score {exp_score:.3f} vs main {main_score:.3f} (margin {margin:.3f})"
    else:
        outcome, reason = compare_signals(
            exp_signals.gate_ok, exp_signals.gate_weak,
            main_signals.gate_ok, main_signals.gate_weak,
            exp_signals.metric, main_signals.metric,
            exp_signals.rubric, main_signals.rubric,
            margin,
            main_kept,
        )
    if note:
        reason = f"{reason}; {note}"
    return outcome, reason, blocking if blocking is not None else "not checked"


def parse_score(text: str) -> Optional[float]:
    """Read a critic's ``SCORE: <0..1>`` line, or ``None`` when absent."""
    if not text:
        return None
    match = _SCORE_RE.search(text)
    if not match:
        return None
    try:
        return _clamp(float(match.group(1)))
    except ValueError:
        return None


def draft_rubric(paths: Any) -> bool:
    """Create ``.clk/rubric.md`` from ``PROMPT.md`` when it is missing.

    Returns ``True`` when the file was written. An existing rubric is left
    alone: the chief drafts it once and the user owns it afterwards.
    """
    rubric_path = Path(paths.root) / ".clk" / "rubric.md"
    if rubric_path.exists():
        return False
    prompt_path = Path(paths.root) / "PROMPT.md"
    if not prompt_path.is_file():
        return False

    body = prompt_path.read_text(encoding="utf-8")
    lines = ["# Rubric", "", "Score the result 0..1 against these criteria.", ""]
    current: list = []
    for raw in body.splitlines():
        if raw.startswith("#"):
            if current:
                lines.extend(current)
                lines.append("")
                current = []
            continue
        if raw.strip():
            current.append(raw.strip())
    if current:
        lines.extend(current)
        lines.append("")
    lines.extend([
        "",
        "Reply with a single line: `SCORE: <0..1>`.",
        "",
    ])
    rubric_path.parent.mkdir(parents=True, exist_ok=True)
    rubric_path.write_text("\n".join(lines), encoding="utf-8")
    return True


def metric_command(root: Path) -> Optional[str]:
    """The optional metric command from ``.clk/eval.yaml``, if configured."""
    path = Path(root) / ".clk" / "eval.yaml"
    if not path.is_file():
        return None
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    cmd = data.get("metric")
    return str(cmd) if cmd else None


def run_metric(root: Path, command: Optional[str]) -> Optional[float]:
    """Run the metric command and read its last numeric token, or ``None``."""
    if not command:
        return None
    import subprocess

    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=300,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    numbers = re.findall(r"-?\d+(?:\.\d+)?", result.stdout or "")
    if not numbers:
        return None
    try:
        return _clamp(float(numbers[-1]))
    except ValueError:
        return None

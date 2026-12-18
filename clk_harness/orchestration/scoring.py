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

import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from ..config import Paths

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

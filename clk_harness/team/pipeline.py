"""Promotion pipeline: verify, gate, review, re-review and merge.

Every step is decided by a script, never by a model-typed verdict. The score
and the gate outcome are read back from log files, so a worker cannot claim a
pass it did not earn.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ..log import get_logger
from ..orchestration.scoring import decide
from .routing import Provider, pick

logger = get_logger(__name__)


class PipelineError(Exception):
    """A blocked promotion, with the reason for the card."""


@dataclass
class GateResult:
    """What the phase 1 gate actually produced."""

    passed: bool
    detail: str = ""


@dataclass
class ReviewResult:
    """A review's verdict and which provider gave it."""

    provider: str
    accepted: bool
    notes: str = ""


@dataclass
class PipelineState:
    """One card's place in the pipeline."""

    card_id: str
    sha: str
    providers: Sequence[Provider] = ()
    author_provider: str = ""
    reviewer: str = ""
    review_count: int = 0
    last_reviewed_sha: str = ""
    reasons: List[str] = field(default_factory=list)


# --- git ---------------------------------------------------------------


def _git(root: Path, args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True)


def sha_exists(root: Path, sha: str) -> bool:
    """Whether ``sha`` names a commit in this repository."""
    if not (root / ".git").exists():
        return False
    result = _git(root, ["cat-file", "-e", f"{sha}^{{commit}}"])
    return result.returncode == 0


def head_sha(root: Path) -> Optional[str]:
    result = _git(root, ["rev-parse", "HEAD"])
    return result.stdout.strip() if result.returncode == 0 else None


def delta_range(root: Path, base: str, head: str) -> Tuple[str, ...]:
    """Commits reachable from ``head`` but not ``base``.

    A re-review is scoped to exactly this range, so a reviewer cannot be sent
    the whole history again.
    """
    if not sha_exists(root, base) or not sha_exists(root, head):
        raise PipelineError("cannot scope a review: base or head sha is missing")
    result = _git(root, ["rev-list", "--reverse", f"{base}..{head}"])
    if result.returncode != 0:
        raise PipelineError(f"could not list {base}..{head}: {result.stderr.strip()}")
    return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())


# --- gate --------------------------------------------------------------


def read_gate_log(path: Path) -> GateResult:
    """Read a gate log. Only a literal pass line counts as a pass."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return GateResult(False, "no gate log")
    low = text.lower()
    if "fail" in low or "error" in low:
        return GateResult(False, "gate log reports a failure")
    if "pass" in low:
        return GateResult(True)
    return GateResult(False, "gate log does not report a pass")


def read_score_log(path: Path) -> Optional[float]:
    """Read the score a gate log recorded, or None when absent."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    import re

    match = re.search(r"SCORE:\s*([0-9.]+)", text)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    return max(0.0, min(1.0, value))


def run_gate(root: Path, command: Sequence[str], log_path: Path) -> GateResult:
    """Run the gate and record its output; the log decides the outcome.

    The exact command line is judged first, so a gate that would delete
    something or run an unreadable shell line is stopped before it starts.
    """
    from .launch import authorize_launch

    refusal = authorize_launch(command, cwd=root)
    if refusal:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            f"gate refused: {refusal}\nsha={head_sha(root) or ''}\nexit=1\n",
            encoding="utf-8",
        )
        return GateResult(False, refusal)

    completed = subprocess.run(list(command), cwd=str(root), capture_output=True, text=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # The last two lines tie the log to the commit it ran on, so a pass from an
    # earlier run cannot be offered as evidence for a later one.
    log_path.write_text(
        completed.stdout
        + completed.stderr
        + f"\nsha={head_sha(root) or ''}\nexit={completed.returncode}\n",
        encoding="utf-8",
    )
    result = read_gate_log(log_path)
    if completed.returncode != 0 and result.passed:
        # A non-zero exit contradicts the log; the script wins.
        return GateResult(False, f"gate exited {completed.returncode}")
    return result


# --- review routing ----------------------------------------------------


def choose_reviewer(
    state: PipelineState,
    *,
    data_class: str = "public",
) -> str:
    """The provider that reviews this card.

    Strictly cross-provider: the author's own provider never reviews its work.
    With only two providers, one of them is held, there is no eligible reviewer
    and the caller waits rather than accepting a same-provider review.
    """
    if not state.providers:
        raise PipelineError("no providers configured")
    eligible = [p.name for p in state.providers if p.name != state.author_provider]
    if not eligible:
        raise PipelineError("the author's provider is the only provider; no cross-provider review")
    chosen = pick("review", data_class, [p for p in state.providers if p.name in eligible])
    return chosen.provider


def holds_reason(state: PipelineState, monitor: Dict[str, str]) -> Optional[str]:
    """Why every cross-provider reviewer is unavailable, or None if one is free."""
    eligible = [p.name for p in state.providers if p.name != state.author_provider]
    if not eligible:
        return "no provider other than the author's exists"
    free = [name for name in eligible if not monitor.get(name)]
    if free:
        return None
    held = sorted(name for name in eligible if monitor.get(name))
    return f"every eligible reviewer is held: {', '.join(held)}"


# --- merge rule --------------------------------------------------------


def may_merge(score: float, main_score: float, margin: float = 0.02) -> bool:
    """The keep rule: a candidate merges only when it beats main by the margin."""
    return decide(score, main_score, margin) == "keep"


def merge(root: Path, branch: str, into: str = "main") -> str:
    """Fast-forward ``into`` to ``branch`` when it can, else refuse."""
    current = _git(root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if current != into:
        checkout = _git(root, ["checkout", into])
        if checkout.returncode != 0:
            raise PipelineError(f"could not check out {into}")
    result = _git(root, ["merge", "--ff-only", branch])
    if result.returncode != 0:
        raise PipelineError(f"could not fast-forward {into} to {branch}: {result.stderr.strip()}")
    return head_sha(root) or ""


def review_is_delta_only(last_reviewed_sha: str, head: str) -> bool:
    """Whether a re-review would cover only the new commits."""
    return bool(last_reviewed_sha) and last_reviewed_sha != head

def authorize_command(command: Sequence[str], *, cwd: Optional[Path] = None) -> Optional[str]:
    """Refusal reason for a command CLK itself runs, or None.

    Gates, merges and card commands go through here so the exact string is
    judged rather than whatever a caller remembered to pass.
    """
    from .launch import authorize_launch

    return authorize_launch(command, cwd=cwd)

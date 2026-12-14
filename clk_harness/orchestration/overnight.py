"""Overnight (hands-off) loop core, gnhf-style, on top of RalphLoop.

One run = one dedicated branch (``overnight/<run>`` by default) started from
a clean tree. Each iteration is one small change: success appends a shared
notes entry that is injected into the next iteration's prompt; failure is
reverted by RalphLoop, and a commit failure keeps the work for a repair
iteration. Three consecutive failures, a blown cap, or a provider error
aborts the run. Every run writes ``end-state.json`` and ``summary()`` prints
an exit summary with review commands. A run resumes its existing branch when
its end state names one.

No tmux, no pi, no gh, no docker, no network, no model calls of its own.
Git goes through the small :class:`OvernightGit` facade so tests can fake
it; pass ``git=None`` (the default) to shell out to real git.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, cast

from ..config import Paths
from ..log import get_logger
from .agent import AgentRun, AgentRunner
from .ralph_loop import IterationOutcome, RalphLoop

logger = get_logger(__name__)

#: Overnight state lives here: ``.clk/state/overnight/<run>/``.
RUNS_DIRNAME = "overnight"
#: Shared memory, appended per successful iteration.
NOTES_FILE = "notes.md"
#: Machine-readable sidecar written at the end of every run.
END_STATE_FILE = "end-state.json"


class OvernightError(Exception):
    """The overnight run refuses to start or continue."""


@dataclass
class OvernightConfig:
    """Knobs for one overnight run; every field has a working default."""

    run_name: str = "nightly"
    branch_prefix: str = "overnight/"
    branch: Optional[str] = None
    max_iterations: int = 20
    max_tokens: int = 200_000
    max_hours: float = 8.0
    max_consecutive_failures: int = 3


@dataclass
class OvernightResult:
    """What one :meth:`OvernightRun.run` call did."""

    status: str  # "complete" | "aborted"
    reason: str
    branch: Optional[str]
    iterations: int
    tokens: int
    elapsed_s: float
    last_sha: Optional[str]


class OvernightGit:
    """The git surface an overnight run needs; tests fake it."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _run(self, *args: str) -> str:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=self.root,
                check=True,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise OvernightError(f"overnight: git {' '.join(args)} failed: {exc}") from exc
        return result.stdout

    def is_repo(self) -> bool:
        try:
            subprocess.run(
                ["git", "rev-parse", "--git-dir"],
                cwd=self.root,
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.CalledProcessError):
            return False
        return True

    def is_clean(self) -> bool:
        return self._run("status", "--porcelain").strip() == ""

    def head_sha(self) -> Optional[str]:
        try:
            return self._run("rev-parse", "HEAD").strip() or None
        except OvernightError:
            return None

    def current_branch(self) -> Optional[str]:
        try:
            name = self._run("rev-parse", "--abbrev-ref", "HEAD").strip()
        except OvernightError:
            return None
        return None if name in ("", "HEAD") else name

    def ensure_branch(self, branch: str) -> None:
        probe = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=self.root,
            capture_output=True,
        )
        if probe.returncode == 0:
            self._run("checkout", branch)
        else:
            self._run("checkout", "-b", branch)

    def diff_stat(self, base: Optional[str]) -> str:
        if not base:
            return "(no base commit)"
        try:
            return self._run("diff", "--stat", f"{base}..HEAD").strip() or "(no changes)"
        except OvernightError as exc:
            return f"(diff unavailable: {exc})"


class _CountingRunner:
    """Wraps a runner and sums reported ``total_tokens`` per dispatch."""

    def __init__(self, inner: Any, on_tokens: Callable[[int], None]) -> None:
        self._inner = inner
        self._on_tokens = on_tokens

    def run(
        self,
        agent_name: str,
        objective: str,
        *,
        extra: Optional[Dict[str, Any]] = None,
        dry_run: Optional[bool] = None,
    ) -> AgentRun:
        result = self._inner.run(agent_name, objective, extra=extra, dry_run=dry_run)
        usage = getattr(getattr(result, "response", None), "usage", None) or {}
        try:
            total = int(usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            total = 0
        if total > 0:
            self._on_tokens(total)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_inner"), name)


def load_end_state(paths: Paths, run_name: str) -> Optional[Dict[str, Any]]:
    """Read a run's ``end-state.json``; ``None`` when missing or corrupt."""
    path = paths.state / RUNS_DIRNAME / run_name / END_STATE_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("overnight: cannot read %s: %s", path, exc)
        return None
    return raw if isinstance(raw, dict) else None


class OvernightRun:
    """One hands-off run: dedicated branch, notes memory, caps, end state."""

    def __init__(
        self,
        paths: Paths,
        config: OvernightConfig,
        *,
        runner: Any,
        evaluator: Any,
        git: Optional[OvernightGit] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.paths = paths
        self.config = config
        self.runner = runner
        self.evaluator = evaluator
        self.git = git if git is not None else OvernightGit(paths.root)
        self.clock = clock
        self._dir = paths.state / RUNS_DIRNAME / config.run_name
        self._tokens = 0
        self._fail_streak = 0
        self._completed = 0
        self._stop: Optional[str] = None
        self._branch: Optional[str] = None
        self._base_sha: Optional[str] = None
        self._run_start = 0.0

    def _resume_branch(self) -> Optional[str]:
        state = load_end_state(self.paths, self.config.run_name)
        if not state:
            return None
        branch = state.get("branch")
        if isinstance(branch, str) and branch:
            logger.info("overnight: resuming run %s on branch %s", self.config.run_name, branch)
            return branch
        return None

    def _read_notes(self) -> str:
        try:
            return (self._dir / NOTES_FILE).read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except OSError as exc:
            logger.warning("overnight: cannot read notes: %s", exc)
            return ""

    def _append_notes(self, outcome: IterationOutcome) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().isoformat(timespec="seconds")
        entry = (
            f"## iter {outcome.index} @ {stamp}\n"
            f"- objective: {outcome.objective}\n"
            f"- sha: {outcome.sha_after or 'n/a'}\n"
            f"- eval: {outcome.eval_summary}\n"
        )
        with (self._dir / NOTES_FILE).open("a", encoding="utf-8") as fh:
            fh.write(entry)
        logger.info("overnight: notes appended for iteration %d", outcome.index)

    def _count_tokens(self, total: int) -> None:
        self._tokens += total

    def _prompt_extra(self, idx: int, outcomes: List[IterationOutcome]) -> Dict[str, Any]:
        del idx, outcomes
        notes = self._read_notes()
        return {"overnight_notes": notes} if notes.strip() else {}

    def _on_outcome(self, outcome: IterationOutcome) -> Optional[str]:
        self._completed += 1
        if outcome.improved:
            self._fail_streak = 0
            self._append_notes(outcome)
        else:
            self._fail_streak += 1
        if self._fail_streak >= self.config.max_consecutive_failures:
            self._stop = (
                f"{self._fail_streak} consecutive failures; aborting "
                f"(cap {self.config.max_consecutive_failures})"
            )
            return "stop"
        if self._tokens >= self.config.max_tokens:
            self._stop = (
                f"token cap reached ({self._tokens} >= {self.config.max_tokens})"
            )
            return "stop"
        elapsed_h = (self.clock() - self._run_start) / 3600
        if elapsed_h >= self.config.max_hours:
            self._stop = (
                f"time cap reached ({elapsed_h:.2f}h >= {self.config.max_hours}h)"
            )
            return "stop"
        return None

    def _write_end_state(self, status: str, reason: str) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        end = {
            "run": self.config.run_name,
            "status": status,
            "reason": reason,
            "branch": self._branch,
            "base_sha": self._base_sha,
            "iterations": self._completed,
            "tokens": self._tokens,
            "elapsed_s": round(self.clock() - self._run_start, 1),
            "last_sha": self.git.head_sha(),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        (self._dir / END_STATE_FILE).write_text(json.dumps(end, indent=2) + "\n", encoding="utf-8")

    def run(self, *, dry_run: bool = False) -> OvernightResult:
        """Run the loop; always writes ``end-state.json`` first on the way out."""
        if not self.git.is_repo():
            raise OvernightError(f"overnight: {self.paths.root} is not a git repository")
        if not self.git.is_clean():
            raise OvernightError("overnight: refusing to start on a dirty tree; commit or stash first")
        branch = (
            self.config.branch
            or self._resume_branch()
            or f"{self.config.branch_prefix}{self.config.run_name}"
        )
        self.git.ensure_branch(branch)
        self._branch = branch
        self._base_sha = self.git.head_sha()
        self._run_start = self.clock()
        loop = RalphLoop(
            self.paths,
            cast(AgentRunner, _CountingRunner(self.runner, self._count_tokens)),
            self.evaluator,
            max_iterations=self.config.max_iterations,
            on_outcome=self._on_outcome,
            prompt_extra=self._prompt_extra,
        )
        try:
            loop.run(dry_run=dry_run)
        except Exception as exc:
            reason = f"provider error: {exc}"
            self._write_end_state("aborted", reason)
            raise
        if self._stop is not None:
            self._write_end_state("aborted", self._stop)
            return self._result("aborted", self._stop)
        self._write_end_state("complete", "loop ended")
        return self._result("complete", "loop ended")

    def _result(self, status: str, reason: str) -> OvernightResult:
        return OvernightResult(
            status=status,
            reason=reason,
            branch=self._branch,
            iterations=self._completed,
            tokens=self._tokens,
            elapsed_s=round(self.clock() - self._run_start, 1),
            last_sha=self.git.head_sha(),
        )

    def summary(self) -> str:
        """Exit summary: branch, elapsed, iterations, tokens, diff, review cmds."""
        state = load_end_state(self.paths, self.config.run_name) or {}
        branch = state.get("branch") or self._branch or "(not started)"
        base = state.get("base_sha") or self._base_sha
        diff = self.git.diff_stat(base)
        lines = [
            f"overnight {self.config.run_name}: {state.get('status', 'unknown')} "
            f"({state.get('reason', 'no end state yet')})",
            f"branch: {branch}",
            f"elapsed: {state.get('elapsed_s', '?')}s, "
            f"iterations: {state.get('iterations', '?')}, "
            f"tokens: {state.get('tokens', '?')}",
            f"last sha: {state.get('last_sha', '?')}",
            f"diff stat vs {base or 'nothing'}:",
            diff,
            "review:",
            f"  git diff {base}...{branch} --stat",
            f"  git log --oneline {base}..{branch}",
        ]
        return "\n".join(lines)

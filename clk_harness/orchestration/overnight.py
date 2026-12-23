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

import contextlib
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar, cast

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from ..config import Paths
from ..log import get_logger
from ..providers.base import track_spawned_processes
from .agent import AgentRun, AgentRunner
from .crew.markers import write_marker
from .crew.state import task_dir
from .overnight_wait import (
    DEFAULT_USAGE_WAIT_S,
    PERMANENT,
    RETRY_BASE_S,
    RETRY_CAP_S,
    RETRYABLE,
    USAGE_LIMIT,
    InterruptHandler,
    OvernightForceStop,
    classify_error,
    parse_reset,
    wait_until,
)
from .ralph_loop import IterationOutcome, RalphLoop
from .sandbox import require_container

logger = get_logger(__name__)

#: Overnight state lives here: ``.clk/state/overnight/<run>/``.
RUNS_DIRNAME = "overnight"
#: Shared memory, appended per successful iteration.
NOTES_FILE = "notes.md"
#: Machine-readable sidecar written at the end of every run.
END_STATE_FILE = "end-state.json"
#: Active-run marker holding the current run_id while a run is in flight.
ACTIVE_RUN_FILE = "ACTIVE"
#: Advisory lock file serializing same-name starts across processes.
START_LOCK_FILE = ".start.lock"
#: A run name is one path segment: no ``..``, no separators, 1-64 characters.
SAFE_RUN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_T = TypeVar("_T")
_START_LOCKS_GUARD = threading.Lock()
_START_LOCKS: Dict[str, threading.Lock] = {}


def validate_run_name(run_name: str) -> str:
    """Return a safe overnight run name, or raise :class:`OvernightError`.

    Every surface that builds a run directory or log path from a name goes
    through here, so ``..`` and separators can never escape ``state`` or
    ``logs``.
    """
    name = (run_name or "nightly").strip()
    if not SAFE_RUN_NAME.fullmatch(name) or ".." in name:
        raise OvernightError(f"invalid overnight run_name: {run_name!r}")
    return name


class OvernightError(Exception):
    """The overnight run refuses to start or continue."""


class OvernightAlreadyRunningError(OvernightError):
    """Another overnight run with the same name is still active."""


@contextlib.contextmanager
def _overnight_start_lock(run_dir: Path) -> Iterator[None]:
    """Serialize same-name starts both in-process and across processes."""
    run_dir.mkdir(parents=True, exist_ok=True)
    key = str(run_dir.resolve())
    with _START_LOCKS_GUARD:
        tlock = _START_LOCKS.get(key)
        if tlock is None:
            tlock = threading.Lock()
            _START_LOCKS[key] = tlock
    with tlock:
        lock_file = run_dir / START_LOCK_FILE
        with lock_file.open("a+", encoding="utf-8") as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def get_active_run_id(paths: Paths, run_name: str) -> Optional[str]:
    """Return the active run_id for ``run_name``, or ``None`` if idle/finished."""
    run_dir = paths.state / RUNS_DIRNAME / run_name
    active_path = run_dir / ACTIVE_RUN_FILE
    try:
        active_id = active_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not active_id:
        return None
    end_state = load_end_state(paths, run_name)
    if end_state and str(end_state.get("run_id") or "").strip() == active_id:
        return None
    return active_id


def clear_active_run(paths: Paths, run_name: str, run_id: str = "") -> None:
    """Clear ``ACTIVE`` for ``run_name`` when it belongs to ``run_id``."""
    run_dir = paths.state / RUNS_DIRNAME / run_name
    active_path = run_dir / ACTIVE_RUN_FILE
    if not active_path.exists():
        return
    with _overnight_start_lock(run_dir):
        try:
            current = active_path.read_text(encoding="utf-8").strip()
        except OSError:
            return
        if not run_id or current == run_id:
            try:
                active_path.unlink(missing_ok=True)
            except OSError:
                pass


def run_serialized_start(
    paths: Paths,
    run_name: str,
    run_id: str,
    launch: Callable[[], _T],
) -> _T:
    """Serialize same-name starts, reject overlaps, and retire a stale STOP only on success.

    If a previous run is still active, raises :class:`OvernightAlreadyRunningError`
    without touching ``STOP``. Otherwise moves any stale ``STOP`` aside, writes
    ``ACTIVE`` and then calls ``launch``; if either raises, ``ACTIVE`` is rolled
    back and the previous ``STOP`` is restored (unless a newer ``STOP`` was written).
    """
    run_dir = paths.state / RUNS_DIRNAME / run_name
    stop_path = run_dir / "STOP"
    retiring_path = run_dir / f".STOP.retiring.{run_id}"
    with _overnight_start_lock(run_dir):
        active_id = get_active_run_id(paths, run_name)
        if active_id is not None:
            raise OvernightAlreadyRunningError(
                f"overnight run '{run_name}' is already active (run_id={active_id})"
            )
        active_path = run_dir / ACTIVE_RUN_FILE
        moved_stop = False
        try:
            os.replace(str(stop_path), str(retiring_path))
            moved_stop = True
        except FileNotFoundError:
            pass

        def _restore_stop() -> None:
            if moved_stop and retiring_path.exists() and not stop_path.exists():
                try:
                    os.replace(str(retiring_path), str(stop_path))
                except OSError:
                    pass

        # Publish the reservation before launching so a fast worker's cleanup finds it.
        try:
            active_path.write_text(f"{run_id}\n", encoding="utf-8")
        except BaseException:
            active_path.unlink(missing_ok=True)
            _restore_stop()
            raise
        try:
            result = launch()
        except BaseException:
            try:
                if active_path.read_text(encoding="utf-8").strip() == run_id:
                    active_path.unlink(missing_ok=True)
            except OSError:
                pass
            _restore_stop()
            raise
        if moved_stop:
            try:
                retiring_path.unlink(missing_ok=True)
            except OSError:
                pass
        return result


def require_reservation(paths: Paths, run_name: str, run_id: str) -> None:
    """Admit a child start only when its parent reserved exactly ``run_id``."""
    run_dir = paths.state / RUNS_DIRNAME / run_name
    with _overnight_start_lock(run_dir):
        active_id = get_active_run_id(paths, run_name)
    if active_id != run_id:
        raise OvernightError(
            f"run_id {run_id} has no matching reservation for '{run_name}' (active: {active_id or 'none'})"
        )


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
    max_wait_h: float = 8.0
    stop_file: Optional[str] = None
    allow_unsandboxed: bool = False
    #: Correlates one start with its ``end-state.json`` when a run name is reused.
    run_id: str = ""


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
    """Wraps a runner: sums ``total_tokens`` and keeps the latest error."""

    def __init__(self, inner: Any, on_tokens: Callable[[int], None]) -> None:
        self._inner = inner
        self._on_tokens = on_tokens
        self._last_error = ""

    @property
    def paths(self) -> Any:
        return self._inner.paths

    @paths.setter
    def paths(self, value: Any) -> None:
        # bind_worktree assigns paths; the wrapped runner must see it.
        self._inner.paths = value

    def take_last_error(self) -> str:
        """The latest failed response's error text, cleared on read."""
        err, self._last_error = self._last_error, ""
        return err

    def run(
        self,
        agent_name: str,
        objective: str,
        *,
        extra: Optional[Dict[str, Any]] = None,
        dry_run: Optional[bool] = None,
    ) -> AgentRun:
        result = self._inner.run(agent_name, objective, extra=extra, dry_run=dry_run)
        response = getattr(result, "response", None)
        usage = getattr(response, "usage", None) or {}
        try:
            total = int(usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            total = 0
        if total > 0:
            self._on_tokens(total)
        if response is not None and not response.ok:
            err = getattr(response, "error", None)
            if err:
                self._last_error = str(err)
        return result

    @property
    def session_usd(self) -> float:
        """Forward the wrapped runner's spend so loops can charge it."""
        return float(getattr(self._inner, "session_usd", 0.0) or 0.0)

    @property
    def session_tokens(self) -> int:
        """Forward the wrapped runner's token count."""
        return int(getattr(self._inner, "session_tokens", 0) or 0)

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


def assigned_crew_task(paths: Paths, run_name: str = "") -> Optional[Tuple[str, Path]]:
    """Return ``(task_id, dir)`` when this run is assigned to a crew task.

    Primary contract: ``CLK_TASK_ID`` and ``CLK_CREW_DIR`` name the task's own
    folder. Fallback: an overnight crew task registered as ``overnight-<run_name>``.
    """
    task_id = os.environ.get("CLK_TASK_ID", "").strip()
    raw_dir = os.environ.get("CLK_CREW_DIR", "").strip()
    if task_id and raw_dir:
        try:
            expected = task_dir(paths, task_id).resolve()
            target = Path(raw_dir).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if target != expected or not target.is_dir():
            logger.warning(
                "overnight: CLK_CREW_DIR does not match task %s; skipping crew marker",
                task_id,
            )
            return None
        return task_id, target
    if run_name:
        candidate = f"overnight-{run_name}"
        try:
            target = task_dir(paths, candidate).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if target.is_dir():
            return candidate, target
    return None


def overnight_checkout(paths: Paths, run_name: str, branch: str) -> Paths:
    """Create or reuse the checkout where the worker sees the mounted repository."""
    from .crew.worktrees import wt_dir

    directory = wt_dir(paths, f"overnight-{run_name}")
    git = OvernightGit(paths.root)
    if directory.resolve() != directory.absolute():
        raise OvernightError("overnight worktree path contains a symbolic link")
    if directory.exists():
        checkout = OvernightGit(directory)
        if (
            not (directory / ".git").is_file()
            or checkout.current_branch() != branch
            or checkout._run("rev-parse", "--path-format=absolute", "--git-common-dir")
            != git._run("rev-parse", "--path-format=absolute", "--git-common-dir")
        ):
            raise OvernightError(f"existing overnight worktree does not match {branch}")
    else:
        git._run("check-ref-format", "--branch", branch)
        exists = git._run("branch", "--list", branch).strip()
        args = [str(directory), branch] if exists else ["-b", branch, str(directory), "HEAD"]
        git._run("worktree", "add", *args)
    return Paths.for_worktree(paths, directory)


def start_overnight_task(
    paths: Paths, run_name: str, run_id: str, objective: str, resume: Optional[str],
    isolated: bool, launch: Callable[[Paths], _T], *, docker: bool = False,
) -> _T:
    """Reserve the name and crew slot together. Only the worker checks out files."""
    from .crew.worktrees import wt_dir

    def admit() -> _T:
        branch = overnight_branch(paths, run_name, resume)
        directory = wt_dir(paths, f"overnight-{run_name}") if isolated else None
        task = register_overnight_crew_task(
            paths, run_name=run_name, run_id=run_id, objective=objective, branch=branch,
            worktree=str(directory) if directory else "",
        )
        if task is None:
            raise OvernightAlreadyRunningError(f"overnight run {run_name!r} refused: crew cap full")
        try:
            worker = overnight_checkout(paths, run_name, branch) if isolated and not docker else paths
            return launch(worker)
        except BaseException:
            release_overnight_crew_task(paths, run_name, run_id)
            raise

    return run_serialized_start(paths, run_name, run_id, admit)


def overnight_branch(paths: Paths, run_name: str, resume: Optional[str]) -> str:
    if resume:
        return resume
    previous = (load_end_state(paths, run_name) or {}).get("branch")
    return previous if isinstance(previous, str) and previous else f"overnight/{run_name}"


def register_overnight_crew_task(
    paths: Paths,
    *,
    run_name: str,
    objective: str,
    branch: Optional[str],
    worktree: Optional[str],
    run_id: str = "",
) -> Optional[str]:
    """Register an overnight run as a crew task and reserve one slot.

    Returns the task id when admitted, or None when the crew cap is full.
    Idempotent for an already-registered run name.
    """
    from .crew.state import create_task
    from .crew.state import task_dir as crew_task_dir
    from .crew.worktrees import max_parallel as crew_max_parallel
    from .crew.worktrees import reserve_slot

    task_id = f"overnight-{run_name}"
    if crew_task_dir(paths, task_id).is_dir():
        # Idempotent for an already-registered run, but only while it still holds a
        # slot: a slot reclaimed under a full cap must not let the run proceed.
        if reserve_slot(
            paths, task_id, owner=run_id, max_parallel=crew_max_parallel(_load_clk_cfg(paths))
        ):
            return task_id
        return None
    max_p = crew_max_parallel(_load_clk_cfg(paths))
    branch_name = branch or f"overnight/{run_name}"

    def _create() -> None:
        create_task(
            paths,
            task_id,
            title=(objective or f"overnight {run_name}").strip()[:120],
            shape="overnight",
            branch=branch_name,
            worktree=worktree or "",
            profile="overnight",
        )
    # The task is created while the slot flock is held, so two processes
    # registering the same name cannot both create it: the loser sees the slot
    # already there and takes the idempotent path. create_task emits the single
    # CREATED line, so the acceptance check sees exactly one per admitted run.
    if not reserve_slot(paths, task_id, max_parallel=max_p, then=_create, owner=run_id):
        return None
    return task_id


def release_overnight_crew_task(paths: Paths, run_name: str, run_id: str) -> None:
    from .crew.worktrees import release_slot

    release_slot(paths, f"overnight-{run_name}", owner=run_id)


def _load_clk_cfg(paths: Paths) -> Dict[str, Any]:
    try:
        from ..config import load_clk_config

        return load_clk_config(paths)
    except Exception:
        return {}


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
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        interrupts: Optional[InterruptHandler] = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.runner = runner
        self.evaluator = evaluator
        self.git = git if git is not None else OvernightGit(paths.root)
        self.clock = clock
        # Wall clock (epoch seconds) for parsing absolute reset moments;
        # ``clock`` is monotonic uptime for sleeps and elapsed time.
        self.wall_clock = wall_clock
        self.sleep = sleep
        self._dir = paths.state / RUNS_DIRNAME / config.run_name
        self.interrupts = interrupts or InterruptHandler()
        stop_file = (
            Path(config.stop_file)
            if config.stop_file is not None
            else self._dir / "STOP"
        )
        if self.interrupts.stop_file is None:
            self.interrupts.stop_file = stop_file
        self._counting = _CountingRunner(self.runner, self._count_tokens)
        self._tokens = 0
        self._fail_streak = 0
        self._retry_streak = 0
        self._completed = 0
        self._stop: Optional[str] = None
        self._stop_status = "aborted"
        self._unsandboxed_warning: Optional[str] = None
        self._branch: Optional[str] = None
        self._base_sha: Optional[str] = None
        self._run_start = 0.0
        self._run_id = config.run_id or uuid.uuid4().hex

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

    @staticmethod
    def _short(text: str, limit: int = 160) -> str:
        flat = " ".join(str(text or "").split())
        return flat if len(flat) <= limit else flat[:limit] + "..."

    def _interrupt_state(self) -> Optional[str]:
        """Force-stop raises; graceful stop returns "stop"; else None."""
        state = self.interrupts.poll()
        if state == "force":
            raise OvernightForceStop("force-stop requested during iteration")
        if state == "graceful":
            self._stop = (
                f"stop requested; finishing after iteration {self._completed}"
            )
            self._stop_status = "complete"
            return "stop"
        return None

    def _heartbeat(self, elapsed: float, remaining: float) -> None:
        logger.info(
            "overnight: waiting on usage reset (%.0fs elapsed, %.0fs left)",
            elapsed,
            remaining,
        )

    def _wait_for_reset(self, err: str) -> Optional[str]:
        """Sleep to a usage reset; abort when it lies beyond max_wait_h."""
        if self.interrupts.poll() is not None:
            return None
        mono_now = self.clock()
        wall_now = self.wall_clock()
        cap_s = self.config.max_wait_h * 3600
        reset = parse_reset(err, wall_now)
        if reset is not None and reset - wall_now > cap_s:
            self._stop = (
                f"usage reset is beyond max_wait_h "
                f"({self.config.max_wait_h}h); aborting"
            )
            return "stop"
        wait_s = min(reset - wall_now, cap_s) if reset is not None else min(
            DEFAULT_USAGE_WAIT_S, cap_s
        )
        target = mono_now + max(wait_s, 0.0)
        logger.info(
            "overnight: usage limit; waiting until reset (%.0fs)",
            target - mono_now,
        )
        wait_until(
            target,
            now=self.clock,
            sleep=self.sleep,
            heartbeat=self._heartbeat,
            # Any stop (graceful SIGINT/STOP file as well as force) ends the
            # wait at once; the loop honors it on the next iteration check.
            stop=lambda: self.interrupts.poll() is not None,
        )
        return None

    def _backoff(self) -> None:
        """Sleep an exponential beat before the next iteration."""
        self._retry_streak += 1
        delay = min(RETRY_BASE_S * 2 ** (self._retry_streak - 1), RETRY_CAP_S)
        logger.info("overnight: retryable error; backing off %.0fs", delay)
        self.sleep(delay)

    def _handle_failure(self, outcome: IterationOutcome) -> Optional[str]:
        """Classify a failed iteration: wait, back off, abort, or count it."""
        err = self._counting.take_last_error() or outcome.eval_summary
        kind = classify_error(err)
        if kind == USAGE_LIMIT:
            self._retry_streak = 0
            return self._wait_for_reset(err)
        if kind == RETRYABLE:
            self._backoff()
        elif kind == PERMANENT:
            self._stop = f"permanent provider error; aborting: {self._short(err)}"
            return "stop"
        self._fail_streak += 1
        return None

    def _check_caps(self) -> Optional[str]:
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

    def _on_outcome(self, outcome: IterationOutcome) -> Optional[str]:
        self._completed += 1
        if outcome.improved:
            self._fail_streak = 0
            self._retry_streak = 0
            self._append_notes(outcome)
        else:
            stop = self._handle_failure(outcome)
            if stop is not None:
                return stop
        interrupted = self._interrupt_state()
        if interrupted is not None:
            return interrupted
        return self._check_caps()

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
            "unsandboxed_override": self._unsandboxed_warning,
            "run_id": self._run_id,
        }
        (self._dir / END_STATE_FILE).write_text(json.dumps(end, indent=2) + "\n", encoding="utf-8")
        self._publish_crew_marker(status, reason)
        try:
            release_overnight_crew_task(self.paths, self.config.run_name, self._run_id)
        except Exception:
            pass

    def _publish_crew_marker(self, status: str, reason: str) -> None:
        """Report the finished run to its crew task, when one is assigned."""
        assigned = assigned_crew_task(self.paths, self.config.run_name)
        if assigned is None:
            return
        task_id, _ = assigned
        if status == "complete":
            marker, text = "DONE", str(self._dir / END_STATE_FILE)
        else:
            marker = "BLOCKED"
            # Never echo the abort reason: a provider message can carry a host
            # or token (review finding on _publish_crew_marker).
            text = "overnight aborted"
        try:
            write_marker(self.paths, task_id, marker, text)
        except (OSError, ValueError) as exc:
            logger.warning("overnight: cannot write crew %s marker: %s", marker, exc)

    def run(self, *, dry_run: bool = False) -> OvernightResult:
        """Run the loop; always writes ``end-state.json`` first on the way out."""
        try:
            return self._run_body(dry_run=dry_run)
        finally:
            clear_active_run(self.paths, self.config.run_name, self._run_id)
            # The slot is released here, not only in _write_end_state: a run
            # that dies before the loop (bad config, a refused start) must not
            # keep its reserved slot and fill the cap with dead runs.
            try:
                release_overnight_crew_task(self.paths, self.config.run_name, self._run_id)
            except Exception:  # noqa: BLE001 - cleanup must never mask the real result
                pass

    def _run_body(self, *, dry_run: bool = False) -> OvernightResult:
        if not self.git.is_repo():
            raise OvernightError(f"overnight: {self.paths.root} is not a git repository")
        if not self.git.is_clean():
            raise OvernightError("overnight: refusing to start on a dirty tree; commit or stash first")
        # A CLI run without --run-id gets a random id; print it so a caller can correlate it with
        # end-state.json (review L1 of 6dc356282f32: only the REST path sets a known id).
        logger.info("overnight: run %s id %s", self.config.run_name, self._run_id)
        # Hands-off mode may only run live inside the container. Dry runs
        # neither commit nor apply actions, so the guard skips them.
        self._unsandboxed_warning = None
        if not dry_run:
            self._unsandboxed_warning = require_container(
                allow_override=self.config.allow_unsandboxed
            )
        branch = (
            self.config.branch
            or self._resume_branch()
            or f"{self.config.branch_prefix}{self.config.run_name}"
        )
        self.git.ensure_branch(branch)
        self._branch = branch
        self._base_sha = self.git.head_sha()
        if self._unsandboxed_warning is not None:
            self._dir.mkdir(parents=True, exist_ok=True)
            with (self._dir / NOTES_FILE).open("a", encoding="utf-8") as fh:
                fh.write(f"## Unsandboxed override\n{self._unsandboxed_warning}\n")
        self._run_start = self.clock()
        loop = RalphLoop(
            self.paths,
            cast(AgentRunner, self._counting),
            self.evaluator,
            max_iterations=self.config.max_iterations,
            on_outcome=self._on_outcome,
            prompt_extra=self._prompt_extra,
        )
        previous_sigint = None
        self.interrupts.start_watching()
        try:
            try:
                previous_sigint = signal.signal(signal.SIGINT, self.interrupts.handle_sigint)
            except (ValueError, OSError, RuntimeError):
                previous_sigint = None  # not on the main thread; STOP file still works
            # Track provider process groups for the whole loop so a second
            # interrupt (force-stop) kills the in-flight provider subtree.
            # Groups are forgotten as their child exits, so killpg never
            # sees a recycled pid.
            with track_spawned_processes(
                self.interrupts.note_pgid, self.interrupts.forget_pgid
            ):
                loop.run(dry_run=dry_run)
        except OvernightForceStop as exc:
            reason = f"force-stopped: {exc}"
            self._write_end_state("aborted", reason)
            return self._result("aborted", reason)
        except Exception as exc:
            reason = f"provider error: {exc}"
            self._write_end_state("aborted", reason)
            raise
        finally:
            self.interrupts.stop_watching()
            if previous_sigint is not None:
                try:
                    signal.signal(signal.SIGINT, previous_sigint)
                except (ValueError, OSError, RuntimeError):
                    pass
        if self._stop is not None:
            self._write_end_state(self._stop_status, self._stop)
            return self._result(self._stop_status, self._stop)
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

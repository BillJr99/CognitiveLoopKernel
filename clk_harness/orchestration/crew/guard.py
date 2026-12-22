"""Turn-end guard for CLK's own supervisor loops.

A mission loop, the chief supervise loop or a TUI worker may not stop while
crew or overnight tasks are still in flight and no healthy watcher exists to
drain their wakes. :func:`should_block_stop` reports whether the stop must be
blocked; :func:`ensure_watcher` restarts the watcher first, bounded by
``crew.guard_budget`` (default 3), then fails open with a loud log line. The
guard never kills or restarts a task itself.

``clk_harness/templates/guard_hook.sh`` is the optional Claude Code Stop-hook
front end: it exits 0 when there is no state to protect, and otherwise blocks
the stop with this module's reason.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from ...config import Paths, load_clk_config
from ...log import get_logger
from .state import STATUS_DEAD, crew_dir, fold_status, list_tasks

logger = get_logger(__name__)

#: Default number of watcher restarts before the guard fails open.
DEFAULT_GUARD_BUDGET = 3
#: File recording the pid of the watcher this guard started.
WATCHER_PID_FILE = "watcher.pid"
#: File recording how many watcher restarts this incident has spent.
GUARD_BUDGET_FILE = "guard_budget.json"

#: A probe: ``fn(paths) -> bool`` (watcher alive) or ``fn(paths) -> List[str]``.
WatcherProbe = Callable[[Paths], bool]
InFlightProbe = Callable[[Paths], List[str]]


@dataclass
class GuardVerdict:
    """Whether a stop may proceed, and why not."""

    blocked: bool = False
    reason: str = ""
    in_flight: List[str] = field(default_factory=list)
    watcher_healthy: bool = False

    def summary(self) -> str:
        if not self.blocked:
            return "turn-end guard: clear to stop"
        return "turn-end guard: BLOCKED: " + self.reason


@dataclass
class Budget:
    """Bounded watcher restarts; exhausted means fail open."""

    limit: int = DEFAULT_GUARD_BUDGET
    used: int = 0

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit

    def spend(self) -> bool:
        """Record one restart; ``False`` when the budget is already exhausted."""
        if self.exhausted:
            return False
        self.used += 1
        return True


def watcher_pid_path(paths: Paths) -> Path:
    """Path to the recorded watcher pid."""
    return crew_dir(paths) / WATCHER_PID_FILE


def _budget_path(paths: Paths) -> Path:
    return crew_dir(paths) / GUARD_BUDGET_FILE


def _load_budget(paths: Paths, limit: int) -> Budget:
    try:
        raw = json.loads(_budget_path(paths).read_text(encoding="utf-8"))
        used = int(raw.get("used", 0))
    except (OSError, ValueError, TypeError):
        used = 0
    return Budget(limit=limit, used=max(0, used))


def _save_budget(paths: Paths, budget: Budget) -> None:
    try:
        _budget_path(paths).write_text(
            json.dumps({"used": budget.used, "limit": budget.limit}) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("guard: could not record budget: %s", exc)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _proc_has_watcher() -> bool:
    """True when a ``clk watch`` process is visible under ``/proc``."""
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        cmdline = raw.replace(b"\0", b" ").decode("utf-8", "ignore")
        if "clk watch" in cmdline or "clk_harness.cli watch" in cmdline:
            return True
    return False


def watcher_healthy(paths: Paths) -> bool:
    """True when a recorded watcher pid is alive, or one is running anyway."""
    try:
        pid = int(watcher_pid_path(paths).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = 0
    if pid > 0 and _pid_alive(pid):
        return True
    return _proc_has_watcher()


def _active_overnight_runs(paths: Paths) -> List[str]:
    """Overnight run names with an ``ACTIVE`` file and no matching end state."""
    try:
        from ..overnight import RUNS_DIRNAME, get_active_run_id
    except Exception as exc:  # noqa: BLE001 - guard must not fail on an import issue
        logger.debug("guard: overnight import unavailable: %s", exc)
        return []
    base = paths.state / RUNS_DIRNAME
    if not base.is_dir():
        return []
    names: List[str] = []
    for run_dir in base.iterdir():
        if run_dir.is_dir() and get_active_run_id(paths, run_dir.name):
            names.append(run_dir.name)
    return sorted(names)


def in_flight(paths: Paths) -> List[str]:
    """Crew tasks and overnight runs that are still running.

    A crew task is in flight while it is not reconciled dead and its newest
    status marker is not ``DONE``; an overnight run while its ``ACTIVE`` run id
    has no matching ``end-state.json``.
    """
    active: List[str] = []
    for task in list_tasks(paths):
        if task.status == STATUS_DEAD:
            continue
        folded = fold_status(paths, task.id)
        if str(folded.get("status") or "") == "DONE":
            continue
        active.append(f"crew:{task.id}")
    active.extend(f"overnight:{name}" for name in _active_overnight_runs(paths))
    return active


def should_block_stop(
    paths: Paths,
    *,
    in_flight_fn: Optional[InFlightProbe] = None,
    watcher_alive_fn: Optional[WatcherProbe] = None,
    budget: Optional[Budget] = None,
) -> GuardVerdict:
    """Report whether the stop must be blocked.

    Blocked when at least one crew or overnight task is in flight and no
    healthy watcher exists, unless the restart budget is exhausted (then the
    guard fails open). Both probes are injectable for tests.
    """
    active_fn: InFlightProbe = in_flight_fn or in_flight
    alive_fn: WatcherProbe = watcher_alive_fn or watcher_healthy
    try:
        active = list(active_fn(paths))
    except Exception as exc:  # noqa: BLE001 - a bad probe must not fake a clear stop
        logger.warning("guard: in-flight probe failed: %s", exc)
        active = ["unknown"]
    try:
        alive = bool(alive_fn(paths))
    except Exception as exc:  # noqa: BLE001
        logger.warning("guard: watcher probe failed: %s", exc)
        alive = False
    active_budget = budget if budget is not None else _load_budget(paths, _guard_budget(paths))
    blocked = bool(active) and not alive
    reason = ""
    if blocked and active_budget.exhausted:
        blocked = False
        reason = (
            f"guard budget exhausted ({active_budget.used}/{active_budget.limit}); "
            f"failing open with {len(active)} task(s) in flight"
        )
        logger.warning("guard: %s", reason)
    elif blocked:
        reason = (
            f"{len(active)} task(s) in flight ({', '.join(active)}) "
            "and no live watcher"
        )
    return GuardVerdict(
        blocked=blocked,
        reason=reason,
        in_flight=active,
        watcher_healthy=alive,
    )


def _guard_budget(paths: Paths) -> int:
    try:
        raw = load_clk_config(paths)
    except Exception as exc:  # noqa: BLE001
        logger.warning("guard: could not load config: %s", exc)
        raw = {}
    block = raw.get("crew") if isinstance(raw, dict) else None
    try:
        limit = int((block or {}).get("guard_budget", DEFAULT_GUARD_BUDGET))
    except (TypeError, ValueError):
        limit = DEFAULT_GUARD_BUDGET
    return limit if limit > 0 else DEFAULT_GUARD_BUDGET


def _default_start(paths: Paths) -> Optional[int]:
    """Start ``clk watch`` detached and record its pid; ``None`` on failure."""
    import shutil
    import sys

    clk = shutil.which("clk")
    argv = [clk, "watch"] if clk else [sys.executable, "-m", "clk_harness.cli", "watch"]
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(paths.root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        logger.warning("guard: could not start watcher: %s", exc)
        return None
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if proc.poll() is not None:
            logger.warning("guard: watcher exited immediately with code %s", proc.returncode)
            return None
        time.sleep(0.1)
    try:
        watcher_pid_path(paths).write_text(str(proc.pid), encoding="utf-8")
    except OSError as exc:
        logger.warning("guard: could not record watcher pid %s: %s", proc.pid, exc)
    logger.info("guard: started watcher pid %s", proc.pid)
    return proc.pid


def ensure_watcher(
    paths: Paths,
    *,
    budget: Optional[Budget] = None,
    watcher_alive_fn: Optional[WatcherProbe] = None,
    start: Optional[Callable[[Paths], Optional[int]]] = None,
) -> bool:
    """Make sure a live watcher exists while work is in flight.

    Returns ``True`` when a watcher is running (or nothing is in flight) and
    ``False`` when the budget is exhausted or the watcher could not be started,
    which lets the caller block the stop (or fail open, per the caller).
    """
    active = in_flight(paths)
    if not active:
        _save_budget(paths, Budget(limit=_guard_budget(paths)))
        return True
    alive_fn: WatcherProbe = watcher_alive_fn or watcher_healthy
    if alive_fn(paths):
        return True
    limit = _guard_budget(paths)
    active_budget = budget if budget is not None else _load_budget(paths, limit)
    if not active_budget.spend():
        logger.warning(
            "guard: crew.guard_budget=%d exhausted; failing open with in-flight: %s",
            active_budget.limit,
            ", ".join(active),
        )
        return False
    starter = start or _default_start
    started = starter(paths)
    if budget is None:
        _save_budget(paths, active_budget)
    if started is None:
        logger.warning("guard: watcher did not start; in-flight: %s", ", ".join(active))
        return False
    return True

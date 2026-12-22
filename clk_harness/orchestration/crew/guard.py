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
    """Read the restart budget; a missing or invalid file means exhausted.

    A torn or corrupt ``guard_budget.json`` must not silently reset the
    count to zero, so it fails open (exhausted) instead.
    """
    exhausted = Budget(limit=limit, used=limit)
    try:
        text = _budget_path(paths).read_text(encoding="utf-8")
    except FileNotFoundError:
        return Budget(limit=limit, used=0)
    except OSError:
        return exhausted
    try:
        raw = json.loads(text)
    except ValueError:
        return exhausted
    if not isinstance(raw, dict):
        return exhausted
    used = raw.get("used")
    if isinstance(used, bool) or not isinstance(used, int) or used < 0:
        return exhausted
    return Budget(limit=limit, used=min(used, limit))


def _save_budget(paths: Paths, budget: Budget) -> None:
    """Atomically record the restart budget (temp file plus replace)."""
    path = _budget_path(paths)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps({"used": budget.used, "limit": budget.limit}) + "\n", encoding="utf-8"
        )
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("guard: could not record budget: %s", exc)
        try:
            tmp.unlink()
        except OSError:
            pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False
    return True


def _is_watcher_argv(argv: List[str]) -> bool:
    """True when ``argv`` is a ``clk watch`` / ``python -m clk_harness.cli watch``.

    The ``--once`` form runs a single tick and exits, so it is not a watcher.
    """
    if not argv:
        return False
    for i, part in enumerate(argv):
        if part == "-m" and i + 2 < len(argv):
            if argv[i + 1] == "clk_harness.cli" and argv[i + 2] == "watch":
                return "--once" not in argv
    for i in range(len(argv) - 1):
        if Path(argv[i]).name == "clk" and argv[i + 1] == "watch":
            return "--once" not in argv
    return False


def _proc_watcher(root: Path, entry: Path) -> bool:
    """True when ``entry`` is a watcher process whose cwd is ``root``."""
    try:
        if (entry / "cwd").resolve() != root:
            return False
        raw = (entry / "cmdline").read_bytes()
    except OSError:
        return False
    argv = [part.decode("utf-8", "ignore") for part in raw.split(b"\0") if part]
    return _is_watcher_argv(argv)


def _scan_proc_for_watcher(root: Path) -> bool:
    """True when any process under ``/proc`` is a watcher for ``root``."""
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return False
    for entry in entries:
        if entry.name.isdigit() and _proc_watcher(root, entry):
            return True
    return False


def _read_pid(paths: Paths) -> int:
    try:
        return int(watcher_pid_path(paths).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def watcher_healthy(paths: Paths) -> bool:
    """True only for a live watcher process bound to this project.

    The recorded pid is accepted only when its ``/proc`` entry is a
    ``clk watch`` command whose cwd is this project; otherwise the scan
    looks for one. A recycled pid or another checkout's watcher cannot
    make this project look guarded.
    """
    root = paths.root.resolve()
    pid = _read_pid(paths)
    if pid > 0 and _pid_alive(pid) and _proc_watcher(root, Path("/proc") / str(pid)):
        return True
    return _scan_proc_for_watcher(root)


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
    status marker is not terminal (``DONE``, ``MERGED``, ``FAILED``); an
    overnight run while its ``ACTIVE`` run id has no matching
    ``end-state.json``.
    """
    active: List[str] = []
    for task in list_tasks(paths):
        if task.status == STATUS_DEAD:
            continue
        folded = fold_status(paths, task.id)
        if str(folded.get("status") or "") in ("DONE", "MERGED", "FAILED", "DEAD"):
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
    # The restart is only an attempt; health is confirmed by the probe.
    return bool(alive_fn(paths))

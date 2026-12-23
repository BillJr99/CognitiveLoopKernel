"""Git worktree manager for crew tasks.

Each task gets an isolated checkout under ``.clk/state/crew/<id>/wt`` on a
branch named ``<prefix><id>`` from the current HEAD. Removal detaches the
worktree and deletes its directory but keeps the branch. ``list_orphans``
finds worktree directories git no longer tracks (and tracked ones whose
task record is gone) so a sweep can reclaim them.

Pure subprocess git: no network calls are made (worktree add from local
HEAD), no model calls.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

try:  # fcntl is unavailable on some platforms; the slot gate is Linux-only.
    import fcntl
except ImportError:  # pragma: no cover - platform guard
    fcntl = None  # type: ignore[assignment]

from ...config import Paths
from ...log import get_logger
from .state import crew_dir, task_dir

logger = get_logger(__name__)

#: Default branch prefix for task worktrees.
DEFAULT_BRANCH_PREFIX = "clk/"

#: Default cap for concurrent crew worktrees.
DEFAULT_MAX_PARALLEL = 3

#: The worktree directory name inside a task folder.
WT_DIR_NAME = "wt"


class WorktreeError(Exception):
    """A worktree operation failed."""


def _git(args: List[str], cwd: Path) -> str:
    if shutil.which("git") is None:
        raise WorktreeError("git not found on PATH")
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise WorktreeError(f"git failed to start: {exc}") from exc
    if result.returncode != 0:
        raise WorktreeError(
            f"git {' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout


def wt_dir(paths: Paths, task_id: str) -> Path:
    """The worktree directory for a task (``.clk/state/crew/<id>/wt``)."""
    return task_dir(paths, task_id) / WT_DIR_NAME


def create(paths: Paths, task_id: str, *, branch_prefix: str = DEFAULT_BRANCH_PREFIX) -> Path:
    """Check out a worktree for a task on ``<prefix><id>`` from HEAD."""
    directory = wt_dir(paths, task_id)
    if directory.exists():
        raise WorktreeError(f"worktree already exists: {directory}")
    branch = f"{branch_prefix}{task_id}"
    _git(["worktree", "add", "-b", branch, str(directory)], cwd=paths.root)
    logger.info("crew: created worktree %s on %s", directory, branch)
    return directory


def remove(paths: Paths, task_id: str) -> None:
    """Detach a task's worktree and delete its directory; keep the branch."""
    directory = wt_dir(paths, task_id)
    if not directory.exists():
        _git(["worktree", "prune"], cwd=paths.root)
        logger.info("crew: pruned missing worktree for %s", task_id)
        return
    _git(["worktree", "remove", "--force", str(directory)], cwd=paths.root)
    logger.info("crew: removed worktree %s", directory)


def _registered(root: Path) -> Set[Path]:
    out = _git(["worktree", "list", "--porcelain"], cwd=root)
    found: Set[Path] = set()
    for line in out.splitlines():
        if line.startswith("worktree "):
            found.add(Path(line[len("worktree "):].strip()).resolve())
    return found


def list_orphans(paths: Paths) -> List[Path]:
    """Worktree dirs git no longer tracks, and tracked ones with no task record."""
    base = crew_dir(paths)
    if not base.is_dir():
        return []
    registered = _registered(paths.root)
    orphans: List[Path] = []
    for child in base.iterdir():
        if not child.is_dir():
            continue
        wt = child / WT_DIR_NAME
        if wt.is_dir() and wt.resolve() not in registered:
            orphans.append(wt)
    for reg in registered:
        try:
            rel = reg.relative_to(base.resolve())
        except ValueError:
            continue
        if len(rel.parts) == 2 and rel.parts[1] == WT_DIR_NAME:
            if not (base / rel.parts[0] / "meta.json").is_file():
                orphans.append(reg)
    return sorted(set(orphans))


def max_parallel(clk_cfg: Optional[Dict[str, Any]]) -> int:
    """Concurrent crew worktrees allowed (``crew.max_parallel``, default 3)."""
    block = (clk_cfg or {}).get("crew") or {}
    if not isinstance(block, dict):
        return DEFAULT_MAX_PARALLEL
    try:
        return max(1, int(block.get("max_parallel", DEFAULT_MAX_PARALLEL)))
    except (TypeError, ValueError):
        logger.warning("crew: bad max_parallel %r, using %d", block.get("max_parallel"), DEFAULT_MAX_PARALLEL)
        return DEFAULT_MAX_PARALLEL

def _slots_dir(paths: Paths) -> Path:
    d = crew_dir(paths) / "slots"
    d.mkdir(parents=True, exist_ok=True)
    return d


#: A slot file older than this is reclaimable even when its run is not live,
#: so a crashed run cannot pin the cap forever.
STALE_SLOT_S = 24 * 3600


def _require_flock() -> None:
    """The slot gate needs a flock; without fcntl say so instead of raising AttributeError."""
    if fcntl is None:  # pragma: no cover - platform guard
        raise WorktreeError("crew slots require fcntl (Linux-only)")


def reserve_slot(
    paths: Paths,
    name: str,
    *,
    max_parallel: int = DEFAULT_MAX_PARALLEL,
    then: Optional[Callable[[], None]] = None,
    owner: str = "",
) -> bool:
    """Atomically reserve one concurrent slot across processes.

    Uses marker files under ``.clk/state/crew/slots/`` guarded by one flock so
    independent callers cannot take the same last slot. Slot files older than
    ``STALE_SLOT_S`` are reclaimed first, so a crashed run does not pin a slot.

    ``then``, when given, runs while the flock is held, immediately after the
    slot file is created and only for the caller that created it. A caller that
    finds the slot already there returns True without running it, so a
    same-name registration performed under ``then`` happens exactly once. If
    ``then`` raises, the new slot file is removed again.
    """
    _require_flock()
    slots = _slots_dir(paths)
    limit = max(1, int(max_parallel))
    lock_path = slots / ".lock"
    lock_path.touch(exist_ok=True)

    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            existing = sorted(p for p in slots.iterdir() if p.is_file() and p.name != ".lock")
            mine = slots / name
            if mine.exists():
                # A serialized same-name restart takes over the old marker.
                if owner:
                    mine.write_text(owner, encoding="utf-8")
                return True
            _reclaim_stale_slots(slots, existing)
            existing = sorted(p for p in slots.iterdir() if p.is_file() and p.name != ".lock")
            if len(existing) >= limit:
                return False
            fd = os.open(str(mine), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(owner or name)
            if then is not None:
                try:
                    then()
                except BaseException:
                    with contextlib.suppress(OSError):
                        mine.unlink()
                    raise
            return True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _reclaim_stale_slots(slots: Path, existing: List[Path], *, now: Optional[float] = None) -> None:
    """Drop slot files whose mtime is older than ``STALE_SLOT_S``."""
    import time as _time

    stamp = _time.time() if now is None else now
    for path in existing:
        try:
            if stamp - path.stat().st_mtime > STALE_SLOT_S:
                path.unlink()
        except OSError:
            continue


def release_slot(paths: Paths, name: str, *, owner: str = "") -> None:
    """Release a reserved slot (no-op if absent)."""
    _require_flock()
    slots = crew_dir(paths) / "slots"
    if not slots.exists():
        return
    lock_path = slots / ".lock"
    lock_path.touch(exist_ok=True)

    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            try:
                marker = slots / name
                if marker.read_text(encoding="utf-8") == (owner or name):
                    marker.unlink()
            except FileNotFoundError:
                pass
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)



class CapGate:
    """A semaphore cap for concurrent crew worktrees."""

    def __init__(self, limit: int = DEFAULT_MAX_PARALLEL) -> None:
        self._sem = threading.BoundedSemaphore(max(1, int(limit)))

    def acquire(self, timeout: Optional[float] = None) -> bool:
        """Take a slot; with a timeout, ``False`` instead of waiting."""
        if timeout is None:
            self._sem.acquire()
            return True
        return self._sem.acquire(timeout=max(0.0, timeout))

    def release(self) -> None:
        """Give a slot back."""
        self._sem.release()

    def __enter__(self) -> "CapGate":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()

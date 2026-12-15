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

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from ...config import Paths
from ...log import get_logger
from .state import crew_dir, task_dir

logger = get_logger(__name__)

#: Default branch prefix for task worktrees.
DEFAULT_BRANCH_PREFIX = "clk/"

#: Where a successfully merged slice's branch is renamed, so the clk/ namespace stays free for a
#: later plan with new slice ids. Renaming keeps the commit reachable (branch deletion is not done).
ARCHIVED_BRANCH_PREFIX = "merged/clk/"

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


def create(
    paths: Paths,
    task_id: str,
    *,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    reset_branch: bool = False,
) -> Path:
    """Check out a worktree for a task on ``<prefix><id>`` from HEAD."""
    directory = wt_dir(paths, task_id)
    if directory.exists():
        raise WorktreeError(f"worktree already exists: {directory}")
    branch = f"{branch_prefix}{task_id}"
    flag = "-B" if reset_branch else "-b"
    _git(["worktree", "add", flag, branch, str(directory)], cwd=paths.root)
    logger.info("crew: created worktree %s on %s", directory, branch)
    return directory


def archive_branch(paths: Paths, task_id: str) -> None:
    """Rename a merged slice's ``clk/<id>`` branch out of the ``clk/`` namespace.

    A successful merge leaves the branch behind; renaming it keeps the merged commit reachable
    while freeing the ``clk/`` name for a later plan (the worktree is recreated with ``-B``). A repeat
    run of the same id finds the archived name taken, so it uses the next free suffix. Branch
    deletion is not used.
    """
    branch = f"{DEFAULT_BRANCH_PREFIX}{task_id}"
    base = f"{ARCHIVED_BRANCH_PREFIX}{task_id}"
    names = set(_git(["branch", "--format=%(refname:short)"], cwd=paths.root).split())
    candidate = base
    n = 2
    while candidate in names:
        candidate = f"{base}-{n}"
        n += 1
    try:
        _git(["branch", "-m", branch, candidate], cwd=paths.root)
        logger.info("crew: archived branch %s -> %s", branch, candidate)
    except WorktreeError:
        logger.debug("crew: no branch %s to archive", branch)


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

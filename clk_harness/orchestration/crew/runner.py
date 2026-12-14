"""Parallel crew runner: split, launch, merge.

The chief's plan phase may write a CREW plan to ``.clk/state/crew/plan.json`` (documented in the
chief prompt). :func:`split_check` proves the slices' file sets are disjoint; :class:`CrewRunner`
runs up to ``crew.max_parallel`` ship tasks at once, each in its own worktree through a Launcher
(pi via tmux) or the headless fallback, then merges each finished slice back in order with a
structured ``[crew]`` commit. A merge conflict sends one repair dispatch, then falls back to running
that slice serially on the merged tree.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ...config import Paths
from ...log import get_logger
from .state import META_FILE, append_status, create_task, save_json, task_dir
from .worktrees import create as create_worktree

logger = get_logger(__name__)

#: The crew plan file the chief's plan phase writes.
PLAN_RELATIVE_PATH = ("crew", "plan.json")


class MergeConflict(Exception):
    """`git merge --no-ff` reported a conflict (or otherwise failed)."""


def _plan_path(paths: Paths) -> Path:
    return paths.state.joinpath(*PLAN_RELATIVE_PATH)


def load_plan(paths: Paths) -> Optional[Dict[str, Any]]:
    """The parsed crew plan, or ``None`` when the chief did not write one."""
    path = _plan_path(paths)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("crew: unreadable plan %s: %s", path, exc)
        return None


def split_check(plan: Optional[Dict[str, Any]], root: Optional[Path] = None) -> str:
    """``"crew"`` when at least two slices have pairwise disjoint file sets, else ``"single"``.

    Each slice needs at least one file. Two slices sharing a file (or a glob that expands to a file
    another slice lists) are not independent, so the mission runs as one workflow, exactly as before.
    """
    slices = (plan or {}).get("slices") or []
    if len(slices) < 2:
        return "single"
    seen: Dict[str, str] = {}
    for slice_spec in slices:
        files = slice_spec.get("files") or []
        if not files:
            return "single"
        for pattern in files:
            key = str(pattern)
            if key in seen and seen[key] != slice_spec.get("id"):
                return "single"
            seen[key] = str(slice_spec.get("id"))
    return "crew"


class CrewRunner:
    """Run a disjoint set of crew slices in parallel worktrees and merge them in order."""

    def __init__(
        self,
        paths: Paths,
        agent_runner: Any = None,
        *,
        launcher: Any = None,
        backend: Any = None,
        enabled: bool = True,
        auto_split: bool = True,
        max_parallel: int = 3,
        clock: Callable[[], float] = time.monotonic,
        gauntlet: Optional[Callable[[Path], List[str]]] = None,
        repair: Optional[Callable[[Any], None]] = None,
        serial: Optional[Callable[[Any], Any]] = None,
        lock: Optional[threading.Lock] = None,
        timeout: float = 600.0,
    ) -> None:
        self.paths = paths
        self.agent_runner = agent_runner
        self.launcher = launcher
        self.backend = backend
        self.enabled = enabled
        self.auto_split = auto_split
        self.max_parallel = max(1, int(max_parallel))
        self.clock = clock
        self.gauntlet = gauntlet
        self.repair = repair
        self.serial = serial
        self._lock = lock or threading.Lock()
        self.timeout = timeout

    def _load_plan(self) -> Optional[Dict[str, Any]]:
        return load_plan(self.paths)

    def maybe_run(self, plan_phase: Any = None) -> Optional[List[Any]]:
        """The crew results when a disjoint plan is present, else ``None`` (today's behaviour)."""
        if not self.enabled or not self.auto_split:
            return None
        plan = self._load_plan()
        if plan is None or split_check(plan, self.paths.root) != "crew":
            return None
        return self.run(plan)

    def run(self, plan: Dict[str, Any]) -> List[Any]:
        """Create a task and worktree per slice, launch up to the cap, then merge in order."""
        slices = plan.get("slices") or []
        tasks = []
        for index, slice_spec in enumerate(slices):
            task_id = str(slice_spec.get("id") or f"slice{index}")
            task = create_task(
                self.paths, task_id,
                title=str(slice_spec.get("objective") or task_id),
                shape="ship", mode="local-only", profile="default",
            )
            worktree = create_worktree(self.paths, task_id)
            task.worktree = str(worktree)
            save_json(task_dir(self.paths, task_id) / META_FILE, task.to_dict())
            append_status(self.paths, task_id, "STARTED", task.title)
            tasks.append(task)

        with ThreadPoolExecutor(max_workers=self.max_parallel) as pool:
            futures = {pool.submit(self._launch_and_wait, task): task for task in tasks}
            for future in as_completed(futures):
                future.result()

        return [self.merge_task(task) for task in tasks]

    def _launch_and_wait(self, task: Any) -> bool:
        if self.launcher is None:
            raise RuntimeError("crew: no launcher configured for a split plan")
        self.launcher.launch(task, backend=self.backend, paths=self.paths)
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            if (task_dir(self.paths, task.id) / "DONE").is_file():
                return True
            time.sleep(0.02)
        logger.warning("crew: task %s did not report DONE in %.0fs", task.id, self.timeout)
        return False

    def merge_task(self, task: Any) -> Any:
        """Merge one finished slice; a conflict gets one repair, then the serial fallback."""
        with self._lock:
            if self.gauntlet:
                problems = self.gauntlet(Path(task.worktree))
                if problems:
                    append_status(self.paths, task.id, "FAILED", "; ".join(problems))
                    return "failed"
            try:
                self._git(["merge", "--no-ff", f"clk/{task.id}", "-m", f"[crew] {task.id}: {task.title}"])
            except MergeConflict as exc:
                logger.warning("crew: merge of %s conflicted: %s", task.id, exc)
                if self.repair is not None:
                    self.repair(task)
                if self.serial is not None:
                    append_status(self.paths, task.id, "SERIAL", "conflict fell back to serial")
                    return self.serial(task)
                append_status(self.paths, task.id, "CONFLICT", "merge conflict")
                return "failed"
            append_status(self.paths, task.id, "MERGED", task.title)
            return "merged"

    def _git(self, args: List[str]) -> str:
        try:
            result = subprocess.run(
                ["git", *args], cwd=str(self.paths.root), capture_output=True, text=True,
            )
        except OSError as exc:
            raise MergeConflict(str(exc)) from exc
        if result.returncode != 0:
            raise MergeConflict(result.stderr.strip() or result.stdout.strip())
        return result.stdout

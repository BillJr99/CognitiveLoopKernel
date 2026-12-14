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

import glob
import json
import os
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


def _expand_files(files: List[Any], root: Optional[Path]) -> set:
    """Each file pattern as a normalized path: the glob's matches when it has any, else the pattern."""
    out: set = set()
    for pattern in files:
        text = str(pattern)
        matches = glob.glob(str(root / text), recursive=True) if root is not None else []
        if matches:
            out.update(os.path.normpath(match) for match in matches)
        else:
            # Normalize a literal path against the same root as the glob matches, so a literal and
            # a glob that resolves to the same file compare equal.
            out.add(os.path.normpath(str(root / text)) if root is not None else os.path.normpath(text))
    return out


def split_check(plan: Optional[Dict[str, Any]], root: Optional[Path] = None) -> str:
    """``"crew"`` when at least two slices have pairwise disjoint file sets, else ``"single"``.

    Each slice needs at least one file. Two slices sharing a file (or a glob that expands to a file
    another slice lists) are not independent, so the mission runs as one workflow, exactly as before.
    """
    slices = (plan or {}).get("slices") or []
    if len(slices) < 2:
        return "single"
    sets: List[set] = []
    for slice_spec in slices:
        if slice_spec.get("depends_on"):
            return "single"
        files = slice_spec.get("files") or []
        if not files:
            return "single"
        sets.append(_expand_files(files, root))
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            if sets[i] & sets[j]:
                return "single"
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
        headless: Optional[Callable[[Any], None]] = None,
        agent_name: str = "engineer",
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
        self.headless = headless
        self.agent_name = agent_name

    def _load_plan(self) -> Optional[Dict[str, Any]]:
        return load_plan(self.paths)

    def maybe_run(self, plan_phase: Any = None) -> Optional[List[Any]]:
        """The crew results when a disjoint plan is present, else ``None`` (today's behaviour)."""
        if not self.enabled or not self.auto_split:
            return None
        logger.debug("crew: maybe_run for phase %s", getattr(plan_phase, "id", plan_phase))
        plan = self._load_plan()
        if plan is None or split_check(plan, self.paths.root) != "crew":
            return None
        return self.run(plan)

    def run(self, plan: Dict[str, Any]) -> List[Any]:
        """Create a task and worktree per slice, launch up to the cap, then merge in order."""
        if split_check(plan, self.paths.root) != "crew":
            return []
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

        finished: Dict[str, bool] = {}
        with ThreadPoolExecutor(max_workers=self.max_parallel) as pool:
            futures = {pool.submit(self._launch_and_wait, task): task for task in tasks}
            for future in as_completed(futures):
                task = futures[future]
                finished[task.id] = bool(future.result())

        results: List[Any] = []
        for task in tasks:
            if not finished.get(task.id):
                append_status(self.paths, task.id, "TIMEOUT", "did not report DONE")
                results.append("timeout")
                continue
            results.append(self.merge_task(task))
        return results

    def _launch_and_wait(self, task: Any) -> bool:
        if self.launcher is None:
            self._headless(task)
            # The headless fallback runs to completion; mark it done so this poll returns instead of
            # waiting out the timeout for a marker the fallback never writes.
            (task_dir(self.paths, task.id) / "DONE").write_text("done\n", encoding="utf-8")
        else:
            self.launcher.launch(task, backend=self.backend, paths=self.paths)
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            if (task_dir(self.paths, task.id) / "DONE").is_file():
                return True
            time.sleep(0.02)
        logger.warning("crew: task %s did not report DONE in %.0fs", task.id, self.timeout)
        return False

    def _headless(self, task: Any) -> None:
        """The headless fallback: the existing AgentRunner ACTION loop on the worktree Paths."""
        if self.headless is not None:
            self.headless(task)
            return
        if self.agent_runner is None:
            raise RuntimeError("crew: no launcher and no agent runner for a split plan")
        from ..agent.runner import AgentRunner

        worktree_paths = Paths(root=Path(task.worktree))
        agent_runner = AgentRunner(
            worktree_paths, self.agent_runner.agents_cfg, self.agent_runner.providers_cfg,
            self.agent_runner.clk_cfg, self.agent_runner.observer,
        )
        agent_runner.run(self.agent_name, task.title)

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
                # Leave the main repo clean before a repair or the serial fallback.
                self._abort_merge()
                if self.repair is not None:
                    self.repair(task)
                    try:
                        self._git(["merge", "--no-ff", f"clk/{task.id}",
                                   "-m", f"[crew] {task.id}: {task.title}"])
                    except MergeConflict:
                        self._abort_merge()
                    else:
                        append_status(self.paths, task.id, "MERGED", task.title)
                        return "merged"
                if self.serial is not None:
                    append_status(self.paths, task.id, "SERIAL", "conflict fell back to serial")
                    return self.serial(task)
                append_status(self.paths, task.id, "CONFLICT", "merge conflict")
                return "failed"
            append_status(self.paths, task.id, "MERGED", task.title)
            return "merged"

    def _abort_merge(self) -> None:
        """Best-effort `git merge --abort`; a failed abort is ignored."""
        try:
            self._git(["merge", "--abort"])
        except MergeConflict:
            pass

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

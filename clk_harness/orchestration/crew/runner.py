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
import inspect
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ...config import Paths
from ...log import get_logger
from .modes import MODE_DIRECT_PR, ShipPolicy, effective_policy
from .prmode import (
    MARK_PR_DEGRADED,
    MARK_PR_MERGED,
    MARK_PR_OPENED,
    MARK_PR_SKIPPED,
    _pr_lock,
    _recorded_pr_url,
    merge_pr,
    open_pr,
    poll_pr,
    run_command,
)
from .prmode import Runner as GitRunner
from .state import (
    META_FILE,
    append_status,
    append_status_if,
    create_task,
    fold_status,
    operation_lock,
    save_json,
    serial_lock,
    task_dir,
)
from .watcher import drain_wakes
from .worktrees import DEFAULT_BRANCH_PREFIX, WorktreeError, wt_dir

logger = get_logger(__name__)

#: The crew plan file the chief's plan phase writes.
PLAN_RELATIVE_PATH = ("crew", "plan.json")

#: Where a successfully merged slice's branch is renamed, so the ``clk/`` namespace stays free for a
#: later plan with new slice ids. Renaming keeps the commit reachable (branch deletion is not done).
ARCHIVED_BRANCH_PREFIX = "merged/clk/"

#: The merge_task result when a PR opened but the merge is left to a later poll.
RESULT_PR_OPEN = "pr-open"


def _run_succeeded(result: Any) -> bool:
    """Interpret an AgentRunner or callback return value as success/failure."""
    if result is None:
        return True
    if isinstance(result, bool):
        return result
    response = getattr(result, "response", None)
    if response is not None:
        return bool(getattr(response, "ok", False))
    if hasattr(result, "ok"):
        return bool(getattr(result, "ok"))
    return bool(result)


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
    slices = (plan or {}).get("slices")
    # A malformed plan (slices not a list of objects, ids missing/repeated) falls back to the
    # normal workflow instead of raising mid-mission.
    if not isinstance(slices, list) or len(slices) < 2:
        return "single"
    if any(not isinstance(slice_spec, dict) for slice_spec in slices):
        return "single"
    ids = [str(slice_spec.get("id") or "") for slice_spec in slices]
    if any(not sid for sid in ids) or len(set(ids)) != len(ids):
        return "single"
    sets: List[set] = []
    for slice_spec in slices:
        if slice_spec.get("depends_on"):
            return "single"
        files = slice_spec.get("files")
        if not isinstance(files, list) or not files or any(
            not isinstance(f, str) or not f.strip() for f in files
        ):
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
        repair: Optional[Callable[..., Any]] = None,
        serial: Optional[Callable[[Any], Any]] = None,
        lock: Optional[threading.Lock] = None,
        timeout: float = 600.0,
        headless: Optional[Callable[[Any], Any]] = None,
        agent_name: str = "engineer",
        clk_cfg: Optional[Dict[str, Any]] = None,
        git_runner: GitRunner = run_command,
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
        self.clk_cfg = clk_cfg
        self.git_runner = git_runner

    def _load_plan(self) -> Optional[Dict[str, Any]]:
        return load_plan(self.paths)

    def _record_project_pr_yolo(self, task: Any) -> None:
        """Record the project's yolo policy on a direct-PR slice at creation.

        The slice is created ``local-only`` so its own mode does not override the
        project default during setup; recording the resolved policy here means the
        watcher reads one authoritative value instead of guessing from the mode.
        """
        policy = effective_policy(dict(self.clk_cfg or {}), task)
        if policy.mode != MODE_DIRECT_PR:
            return
        meta_path = task_dir(self.paths, task.id) / META_FILE
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        raw["pr_yolo"] = bool(policy.yolo)
        save_json(meta_path, raw)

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
        ordered_slots: List[Any] = []
        tasks = []
        for index, slice_spec in enumerate(slices):
            task_id = str(slice_spec.get("id") or f"slice{index}")
            occupied = self._slice_is_occupied(task_id)
            if occupied is not None:
                logger.warning("crew: refusing slice %s (%s); existing work preserved", task_id, occupied)
                ordered_slots.append(None)
                continue
            task = create_task(
                self.paths, task_id,
                title=str(slice_spec.get("objective") or task_id),
                shape="ship", mode="local-only", profile="default",
            )
            done_marker = task_dir(self.paths, task_id) / "DONE"
            if done_marker.exists():
                done_marker.unlink()
            worktree = self._create_worktree(task_id)
            task.worktree = str(worktree)
            save_json(task_dir(self.paths, task_id) / META_FILE, task.to_dict())
            self._record_project_pr_yolo(task)
            append_status(self.paths, task_id, "STARTED", task.title)
            tasks.append(task)
            ordered_slots.append(task)

        outcomes: Dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=self.max_parallel) as pool:
            futures = {pool.submit(self._launch_and_wait, task): task for task in tasks}
            for future in as_completed(futures):
                task = futures[future]
                outcomes[task.id] = str(future.result())

        results: List[Any] = []
        for task in ordered_slots:
            if task is None:
                results.append("failed")
                continue
            outcome = outcomes.get(task.id)
            if outcome == "failed":
                append_status(self.paths, task.id, "FAILED", "headless execution failed")
                results.append("failed")
                continue
            if outcome != "done":
                append_status(self.paths, task.id, "TIMEOUT", "did not report DONE")
                results.append("timeout")
                continue
            results.append(self.merge_task(task))
        return results

    def _launch_and_wait(self, task: Any) -> str:
        if self.launcher is None:
            try:
                ok = self._headless(task)
            except Exception as exc:  # noqa: BLE001 - a broken fallback marks this slice failed
                logger.warning("crew: headless run failed for %s: %s", task.id, exc)
                return "failed"
            if not ok:
                logger.warning("crew: headless task %s failed", task.id)
                return "failed"
            # The headless fallback runs to completion; mark it done so this poll returns instead of
            # waiting out the timeout for a marker the fallback never writes.
            (task_dir(self.paths, task.id) / "DONE").write_text("done\n", encoding="utf-8")
            return "done"
        try:
            self.launcher.launch(task, backend=self.backend, paths=self.paths)
        except Exception as exc:  # noqa: BLE001 - one bad slice must not abort the run
            logger.warning("crew: launch failed for %s: %s", task.id, exc)
            return "failed"
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            if (task_dir(self.paths, task.id) / "DONE").is_file():
                return "done"
            remaining = max(0.0, deadline - self.clock())
            wakes = drain_wakes(self.paths, task_id=task.id, kind="done", timeout=min(0.05, remaining))
            if any(str(item.get("kind")) == "done" for item in wakes):
                return "done"
        logger.warning("crew: task %s did not report DONE in %.0fs", task.id, self.timeout)
        return "timeout"

    def _headless(self, task: Any) -> bool:
        """The headless fallback: the existing AgentRunner ACTION loop on the worktree Paths."""
        if self.headless is not None:
            return _run_succeeded(self.headless(task))
        if self.agent_runner is None:
            raise RuntimeError("crew: no launcher and no agent runner for a split plan")
        from ..agent.runner import AgentRunner

        worktree_paths = Paths.for_worktree(self.paths, Path(task.worktree))
        agent_runner = AgentRunner(
            worktree_paths, self.agent_runner.agents_cfg, self.agent_runner.providers_cfg,
            self.agent_runner.clk_cfg, self.agent_runner.observer,
        )
        return _run_succeeded(agent_runner.run(self.agent_name, task.title))

    def _check_slice(self, task: Any, *, repaired: bool = False) -> Optional[str]:
        """Run checks without blocking cancellation, then publish failures atomically."""
        worktree = Path(task.worktree)
        if self._worktree_dirty(worktree):
            problems = ["worktree has uncommitted changes" + (" after repair" if repaired else "")]
        else:
            problems = self.gauntlet(worktree) if self.gauntlet else []
        with operation_lock(self.paths, task.id):
            if fold_status(self.paths, task.id).get("status") == "CANCELLED":
                return "cancelled"
            if problems:
                append_status(self.paths, task.id, "FAILED", "; ".join(problems))
                return "failed"
        return None

    def merge_task(self, task: Any) -> Any:
        """Ship one finished slice via a PR or a local merge."""
        with self._lock:
            outcome = self._check_slice(task)
            if outcome:
                return outcome
            policy = effective_policy(dict(self.clk_cfg or {}), task)
            if policy.mode == MODE_DIRECT_PR:
                return self._ship_direct_pr(task, policy)
            return self._merge_local(task)

    def _ship_direct_pr(self, task: Any, policy: ShipPolicy) -> Any:
        """Push the branch and open a PR; degrade to the local merge when gh or a remote is absent.

        Without ``yolo`` the runner opens the PR and returns ``pr-open``, leaving
        the merge to a later poll. With ``yolo`` it requests a merge for a green
        PR and records ``PR_WAITING`` until a poll confirms the merge.
        """
        with operation_lock(self.paths, task.id):
            if fold_status(self.paths, task.id).get("status") == "CANCELLED":
                return "cancelled"
            result = open_pr(self.paths, task, policy)
            if result.degraded:
                append_status(self.paths, task.id, MARK_PR_DEGRADED, result.reason)
                logger.warning("crew: %s degrades to local-only: %s", task.id, result.reason)
                append_status(self.paths, task.id, MARK_PR_SKIPPED, "local merge ran in place of PR")
            elif not result.ok:
                append_status(self.paths, task.id, "FAILED", result.reason)
                logger.warning("crew: %s could not open a PR: %s", task.id, result.reason)
                return "failed"
            else:
                append_status(self.paths, task.id, MARK_PR_OPENED, result.url or result.reason)
                logger.info("crew: opened PR for %s: %s", task.id, result.url)
                if not policy.yolo:
                    return RESULT_PR_OPEN
        if result.degraded:
            return self._merge_local(task)
        status = poll_pr(self.paths, task)
        with operation_lock(self.paths, task.id):
            current = fold_status(self.paths, task.id).get("status")
            if current != MARK_PR_OPENED:
                return str(current).lower()
            if _recorded_pr_url(self.paths, task) != result.url:
                return RESULT_PR_OPEN
            merged = merge_pr(self.paths, task, status)
            with _pr_lock(self.paths, task):
                if _recorded_pr_url(self.paths, task) != result.url:
                    return RESULT_PR_OPEN
                if merged.ok:
                    append_status(self.paths, task.id, MARK_PR_MERGED, result.url)
                    self._cleanup_merged_slice(task)
                    return "merged"
                append_status(self.paths, task.id, "PR_WAITING", merged.reason)
                logger.info("crew: PR for %s not green yet: %s", task.id, merged.reason)
                return "pr-waiting"

    def _merge_local(self, task: Any) -> Any:
        """Fence each merge attempt separately so cancellation can interrupt repair."""
        branch = f"clk/{task.id}"
        for attempt in range(2):
            with operation_lock(self.paths, task.id):
                if fold_status(self.paths, task.id).get("status") == "CANCELLED":
                    return "cancelled"
                if self._merge_in_progress():
                    append_status(self.paths, task.id, "FAILED", "merge already in progress")
                    return "failed"
                try:
                    self._git(["merge", "--no-ff", branch, "-m", f"[crew] {task.id}: {task.title}"])
                except MergeConflict as exc:
                    logger.warning("crew: merge of %s conflicted: %s", task.id, exc)
                    if not self._merge_in_progress():
                        append_status(self.paths, task.id, "FAILED", f"merge error: {exc}")
                        return "failed"
                    conflict = {
                        "files": self._conflicted_files(),
                        "error": str(exc),
                        "branch": branch,
                        "worktree": str(task.worktree),
                    }
                    if not self._abort_merge():
                        append_status(self.paths, task.id, "FAILED", "merge abort failed")
                        return "failed"
                else:
                    append_status(self.paths, task.id, "MERGED", task.title)
                    self._cleanup_merged_slice(task)
                    return "merged"
            if attempt or self.repair is None or not self._call_repair(task, conflict):
                break
            if fold_status(self.paths, task.id).get("status") == "CANCELLED":
                return "cancelled"
            outcome = self._check_slice(task, repaired=True)
            if outcome:
                return outcome
        with ExitStack() as stack:
            try:
                stack.enter_context(serial_lock(self.paths, task.id))
            except BlockingIOError:
                return "running"
            with operation_lock(self.paths, task.id):
                if fold_status(self.paths, task.id).get("status") == "CANCELLED":
                    return "cancelled"
                if self.serial is None:
                    append_status(self.paths, task.id, "CONFLICT", "merge conflict")
                    return "failed"
                append_status(self.paths, task.id, "SERIAL", "conflict fell back to serial")
            try:
                result = self.serial(task)
            except Exception:
                append_status_if(self.paths, task.id, "FAILED", "serial fallback failed", "SERIAL")
                raise
            final = "DONE" if _run_succeeded(result) else "FAILED"
            append_status_if(self.paths, task.id, final, "serial fallback finished", "SERIAL")
            return result

    def _branch_exists(self, branch: str) -> bool:
        try:
            self._git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
        except MergeConflict:
            return False
        return True

    def _slice_is_occupied(self, task_id: str) -> Optional[str]:
        """Return a reason if this slice id still has a live worktree or unmerged clk/ branch."""
        directory = wt_dir(self.paths, task_id)
        if directory.exists():
            return f"worktree already exists: {directory}"
        branch = f"{DEFAULT_BRANCH_PREFIX}{task_id}"
        if self._branch_exists(branch):
            return f"unmerged branch already exists: {branch}"
        return None

    def _worktree_dirty(self, worktree: Path) -> bool:
        """True if the slice worktree has staged, unstaged, or untracked changes (or cannot be checked)."""
        try:
            result = subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=all"],
                cwd=str(worktree),
                capture_output=True,
                text=True,
            )
        except OSError:
            return True
        if result.returncode != 0:
            return True
        return bool(result.stdout.strip())

    def _create_worktree(self, task_id: str) -> Path:
        """Check out a fresh slice worktree on a new ``clk/<id>`` branch (never resetting existing ones)."""
        directory = wt_dir(self.paths, task_id)
        if directory.exists():
            raise WorktreeError(f"worktree already exists: {directory}")
        branch = f"{DEFAULT_BRANCH_PREFIX}{task_id}"
        try:
            self._git(["worktree", "add", "-b", branch, str(directory)])
        except MergeConflict as exc:
            raise WorktreeError(str(exc)) from exc
        logger.info("crew: created worktree %s on %s", directory, branch)
        return directory

    def _archive_branch(self, task_id: str) -> None:
        """Rename a merged slice's ``clk/<id>`` branch out of the ``clk/`` namespace.

        A successful merge leaves the branch behind; renaming it keeps the merged commit reachable
        while freeing the ``clk/`` name for a later plan. A repeat run of the same id finds the
        archived name taken, so it uses the next free suffix. Branch deletion is not used.
        """
        branch = f"{DEFAULT_BRANCH_PREFIX}{task_id}"
        base = f"{ARCHIVED_BRANCH_PREFIX}{task_id}"
        try:
            names = set(self._git(["branch", "--format=%(refname:short)"]).split())
        except MergeConflict:
            names = set()
        candidate = base
        n = 2
        while candidate in names:
            candidate = f"{base}-{n}"
            n += 1
        try:
            self._git(["branch", "-m", branch, candidate])
            logger.info("crew: archived branch %s -> %s", branch, candidate)
        except MergeConflict:
            logger.debug("crew: no branch %s to archive", branch)

    def _cleanup_merged_slice(self, task: Any) -> None:
        """Detach a clean merged slice's worktree (non-forced) and archive its branch."""
        directory = Path(task.worktree) if task.worktree else wt_dir(self.paths, task.id)
        if directory.exists():
            try:
                self._git(["worktree", "remove", str(directory)])
            except MergeConflict as exc:
                logger.warning("crew: leaving worktree %s intact: %s", directory, exc)
                return
        else:
            try:
                self._git(["worktree", "prune"])
            except MergeConflict:
                pass
        self._archive_branch(task.id)

    def _call_repair(self, task: Any, conflict: Dict[str, Any]) -> bool:
        repair = self.repair
        if repair is None:
            return False
        sig = inspect.signature(repair)
        params = list(sig.parameters.values())
        accepts_conflict = len(params) >= 2 or any(
            p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            for p in params
        )
        res = repair(task, conflict) if accepts_conflict else repair(task)
        return _run_succeeded(res)

    def _merge_in_progress(self) -> bool:
        try:
            self._git(["rev-parse", "-q", "--verify", "MERGE_HEAD"])
        except MergeConflict:
            return False
        return True

    def _conflicted_files(self) -> List[str]:
        try:
            out = self._git(["diff", "--name-only", "--diff-filter=U"])
        except MergeConflict:
            return []
        return [line.strip() for line in out.splitlines() if line.strip()]

    def _abort_merge(self) -> bool:
        """Run `git merge --abort` and confirm MERGE_HEAD is cleared."""
        try:
            self._git(["merge", "--abort"])
        except MergeConflict:
            return False
        return not self._merge_in_progress()

    def _git(self, args: List[str]) -> str:
        try:
            result = self.git_runner(["git", *args], cwd=self.paths.root)
        except OSError as exc:
            raise MergeConflict(str(exc)) from exc
        if result.returncode != 0:
            raise MergeConflict(result.stderr.strip() or result.stdout.strip())
        return result.stdout

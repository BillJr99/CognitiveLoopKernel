"""Zero-token crew watcher.

A plain file-polling loop classifies crew tasks from their markers, HEARTBEAT
files and backend liveness, writes actionable wakes to
``.clk/state/crew/wake_queue.jsonl`` and absorbs benign ticks into
``.clk/state/crew/watch_triage.log``. It never calls a model or provider.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ...config import Paths, load_clk_config
from ...log import get_logger
from .backends import BackendHandle
from .markers import HEARTBEAT, MarkerRead, read_marker
from .modes import MODE_DIRECT_PR, effective_crew_policy
from .prmode import (
    MARK_PR_LOST,
    MARK_PR_MERGED,
    MARK_PR_OPENED,
    MARK_PR_WAITING,
    _pr_lock,
    _recorded_pr_url,
    merge_pr,
    poll_pr,
    run_command,
)
from .state import (
    STATUS_DEAD,
    CrewTask,
    append_status,
    crew_dir,
    fold_status,
    list_tasks,
    task_dir,
)
from .state import reconcile as reconcile_tasks
from .wedge import Runner, WedgeLadder, file_age, worktree_age

logger = get_logger(__name__)

DEFAULT_POLL_S = 5.0
DEFAULT_HEARTBEAT_S = 60.0
WAKE_QUEUE_FILE = "wake_queue.jsonl"
TRIAGE_LOG_FILE = "watch_triage.log"

# Public aliases used by tests and callers.
WAKE_QUEUE = WAKE_QUEUE_FILE
TRIAGE_LOG = TRIAGE_LOG_FILE

_QUEUE_LOCK = threading.Lock()
Clock = Callable[[], float]


@contextlib.contextmanager
def _queue_file_lock(paths: Paths):
    """Serialise queue read-modify-write and append across threads and processes."""
    with _QUEUE_LOCK:
        lock_path = crew_dir(paths) / ".wake_queue.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def wake_queue_path(paths: Paths) -> Path:
    """Path to the durable wake queue."""
    return crew_dir(paths) / WAKE_QUEUE_FILE


def triage_log_path(paths: Paths) -> Path:
    """Path to the benign-tick triage log."""
    return crew_dir(paths) / TRIAGE_LOG_FILE


def _positive(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _crew_config(paths: Paths, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    try:
        raw = config if config is not None else load_clk_config(paths)
    except Exception as exc:  # noqa: BLE001 - watcher must not fail on a bad config
        logger.warning("watcher: could not load config: %s", exc)
        raw = {}
    block = raw.get("crew") if isinstance(raw, dict) else None
    return block if isinstance(block, dict) else {}


def classify(
    task: CrewTask,
    *,
    marker: Optional[MarkerRead] = None,
    alive: Optional[bool] = None,
    heartbeat_age: Optional[float] = None,
    stale_s: float = DEFAULT_HEARTBEAT_S,
) -> str:
    """Classify one task as done, blocked, needs-decision, dead, stale or running.

    An explicit marker is the crewmate's report and takes priority over
    liveness/heartbeat inference. With no marker, a dead backend or a task
    already marked dead is ``dead``; an alive task whose heartbeat is at or
    beyond ``stale_s`` is ``stale``; otherwise it is ``running``.
    """
    if marker is not None:
        if marker.name == "DONE":
            return "done"
        if marker.name == "BLOCKED":
            return "blocked"
        if marker.name == "NEEDS_DECISION":
            return "needs-decision"
    if alive is False or task.status == STATUS_DEAD:
        return "dead"
    if heartbeat_age is not None and heartbeat_age >= stale_s:
        return "stale"
    return "running"


def _read_queue_lines(paths: Paths) -> List[Dict[str, Any]]:
    path = wake_queue_path(paths)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("watcher: cannot read %s: %s", path, exc)
        return []
    events: List[Dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            logger.warning("watcher: skipping malformed wake line")
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def _write_queue_lines(paths: Paths, lines: List[str]) -> None:
    path = wake_queue_path(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text("".join(lines), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("watcher: cannot rewrite wake queue: %s", exc)
        try:
            tmp.unlink()
        except OSError:
            pass


def drain_wakes(
    paths: Paths,
    *,
    task_id: Optional[str] = None,
    kind: Optional[str] = None,
    timeout: float = 0.0,
) -> List[Dict[str, Any]]:
    """Drain actionable wakes from the queue, optionally waiting up to ``timeout``.

    With no ``task_id``/``kind`` every queued event is acknowledged and
    returned. Filters remove only matching events; other events stay in the
    queue for their consumer. A drained event is acknowledged (removed), so the
    watcher's heartbeat backstop will not re-surface it. When ``timeout`` is
    positive, this waits for a matching event using short filesystem polls.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        selected: List[Dict[str, Any]] = []
        with _queue_file_lock(paths):
            path = wake_queue_path(paths)
            raw_lines: List[str] = []
            try:
                raw_lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            except FileNotFoundError:
                raw_lines = []
            except OSError as exc:
                logger.warning("watcher: cannot read %s: %s", path, exc)
                raw_lines = []
            kept: List[str] = []
            for line in raw_lines:
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    logger.warning("watcher: dropping malformed wake line")
                    continue
                if not isinstance(item, dict):
                    continue
                matches_task = task_id is None or str(item.get("task_id")) == task_id
                matches_kind = kind is None or str(item.get("kind")) == kind
                if matches_task and matches_kind:
                    selected.append(item)
                else:
                    kept.append(line if line.endswith("\n") else line + "\n")
            if selected:
                _write_queue_lines(paths, kept)
        if selected or timeout <= 0 or time.monotonic() >= deadline:
            return selected
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))


class Watcher:
    """Poll crew state and turn actionable changes into durable wakes."""

    def __init__(
        self,
        paths: Paths,
        *,
        backend: Any = None,
        alive_fn: Optional[Callable[[CrewTask], bool]] = None,
        now: Clock = time.time,
        poll_s: Optional[float] = None,
        heartbeat_s: Optional[float] = None,
        stale_s: Optional[float] = None,
        config: Optional[Dict[str, Any]] = None,
        pr_runner: Any = None,
        pr_yolo: bool = False,
        runner: Optional[Runner] = None,
        wedge: Optional[WedgeLadder] = None,
    ) -> None:
        self.paths = paths
        self.backend = backend
        self.alive_fn = alive_fn
        self.now = now
        self.wedge = wedge if wedge is not None else WedgeLadder(paths, config=config, now=now, runner=runner)
        crew = _crew_config(paths, config)
        self.crew_config = crew
        self.poll_s = _positive(poll_s if poll_s is not None else crew.get("poll_s", DEFAULT_POLL_S), DEFAULT_POLL_S)
        self.heartbeat_s = _positive(
            heartbeat_s if heartbeat_s is not None else crew.get("heartbeat_s", DEFAULT_HEARTBEAT_S),
            DEFAULT_HEARTBEAT_S,
        )
        stale_value = stale_s if stale_s is not None else crew.get("stale_s", self.heartbeat_s)
        self.stale_s = _positive(stale_value, self.heartbeat_s)
        self.pr_runner = pr_runner if pr_runner is not None else run_command
        self.pr_yolo = bool(pr_yolo)
        self._started = False
        self._event_seq = 0
        self._run_id = uuid.uuid4().hex[:8]
        self._last_signature: Dict[str, Tuple[str, str, str, str]] = {}
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._classified_counts: Counter[str] = Counter()

    def _handle(self, task: CrewTask) -> BackendHandle:
        raw: Dict[str, Any] = {}
        try:
            meta = json.loads((task_dir(self.paths, task.id) / "meta.json").read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                raw = meta
        except (OSError, ValueError):
            pass
        log = raw.get("log")
        return BackendHandle(
            kind=task.backend or getattr(self.backend, "kind", "") or "headless",
            task_id=task.id,
            pid=raw.get("pid") if isinstance(raw.get("pid"), int) else None,
            log=Path(log) if isinstance(log, str) and log else None,
            target=raw.get("target") if isinstance(raw.get("target"), str) else None,
        )

    def _alive(self, task: CrewTask) -> bool:
        if self.alive_fn is not None:
            try:
                return bool(self.alive_fn(task))
            except Exception as exc:  # noqa: BLE001 - liveness probe failure means dead
                logger.warning("watcher: alive probe failed for %s: %s", task.id, exc)
                return False
        if self.backend is not None:
            try:
                return bool(self.backend.alive(self._handle(task)))
            except Exception as exc:  # noqa: BLE001
                logger.warning("watcher: backend probe failed for %s: %s", task.id, exc)
                return False
        handle = self._handle(task)
        if handle.pid is not None and handle.pid > 0:
            try:
                os.kill(handle.pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                return True
            except OSError:
                return False
            return True
        return task.status != STATUS_DEAD

    def _heartbeat_age(self, task: CrewTask) -> Optional[float]:
        path = task_dir(self.paths, task.id) / HEARTBEAT
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("watcher: cannot stat heartbeat for %s: %s", task.id, exc)
            return None
        return max(0.0, self.now() - mtime)

    def start(self) -> None:
        """Run restart reconciliation once before the first tick."""
        if self._started:
            return
        self._started = True
        try:
            reconcile_tasks(self.paths, self._alive)
        except Exception as exc:  # noqa: BLE001 - keep the watcher alive
            logger.warning("watcher: start reconcile failed: %s", exc)

    def reconcile(self) -> List[CrewTask]:
        """Public restart reconciliation using the watcher's liveness probe."""
        return reconcile_tasks(self.paths, self._alive)

    def _append_wake(self, event: Dict[str, Any]) -> None:
        path = wake_queue_path(self.paths)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with _queue_file_lock(self.paths):
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    def _log_triage(self, task: CrewTask, classification: str, marker: Optional[MarkerRead]) -> None:
        path = triage_log_path(self.paths)
        path.parent.mkdir(parents=True, exist_ok=True)
        reason = marker.reason if marker is not None else ""
        line = f"{self.now():.3f} {task.id} {classification}"
        if reason:
            line += f" {reason}"
        with _QUEUE_LOCK:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()

    def _wedge_event(
        self, task: CrewTask, heartbeat_age: Optional[float]
    ) -> Optional[Dict[str, Any]]:
        """Escalate a stale task through the wedge ladder.

        The ladder owns the count, the terminal mark and the alarm; this only
        turns its result into the same durable wake shape as any other. A dead
        task is excluded: it already gets its own dead wake.
        """
        handle = self._handle(task)
        event = self.wedge.check(
            task,
            heartbeat_age=heartbeat_age,
            worktree_age=worktree_age(task.worktree, self.now()),
            output_age=file_age(handle.log, self.now()),
        )
        if event is None:
            return None
        self._event_seq += 1
        event_id = f"{task.id}:{self._run_id}:wedge:{self._event_seq}"
        wake: Dict[str, Any] = {
            "id": event_id,
            "event_id": event_id,
            "ts": self.now(),
            "task_id": task.id,
            "task": task.id,
            "title": task.title,
            "kind": event["kind"],
            "classification": event["kind"],
            "state": event["kind"],
            "actionable": True,
            "message": event["message"],
            "wedge_count": event["count"],
            "terminal": event["terminal"],
        }
        self._append_wake(wake)
        logger.info("watcher: wedge wake %s %s", task.id, event["kind"])
        return wake

    def _message(self, task: CrewTask, classification: str, marker: Optional[MarkerRead]) -> str:
        if marker is not None and marker.reason:
            return f"{classification}: {marker.reason}"
        if classification == "dead":
            return "dead: backend is not alive"
        if classification == "stale":
            return f"stale: no heartbeat within {self.stale_s:g}s"
        return classification

    def _emit(
        self,
        task: CrewTask,
        classification: str,
        marker: Optional[MarkerRead],
        signature: Tuple[str, str, str, str],
    ) -> Dict[str, Any]:
        self._event_seq += 1
        event_id = f"{task.id}:{self._run_id}:{self._event_seq}"
        event: Dict[str, Any] = {
            "id": event_id,
            "event_id": event_id,
            "ts": self.now(),
            "task_id": task.id,
            "task": task.id,
            "title": task.title,
            "kind": classification,
            "classification": classification,
            "state": classification,
            "actionable": True,
            "message": self._message(task, classification, marker),
            "marker": marker.name if marker is not None else None,
            "reason": marker.reason if marker is not None else "",
        }
        self._append_wake(event)
        self._last_signature[task.id] = signature
        self._pending[task.id] = {
            "event_id": event_id,
            "signature": signature,
            "last_emit": self.now(),
            "event": event,
        }
        logger.info("watcher: wake %s %s", task.id, classification)
        return event

    def _cleanup_pr_worktree(self, task: CrewTask) -> None:
        worktree = str(getattr(task, "worktree", "") or "")
        if not worktree:
            return
        wt = Path(worktree)
        if not wt.exists():
            return
        try:
            res = self.pr_runner(
                ["git", "worktree", "remove", worktree],
                cwd=self.paths.root,
            )
            if res.returncode != 0:
                logger.debug("watcher: could not remove worktree %s: %s", worktree, res.stderr.strip())
        except Exception as exc:  # noqa: BLE001
            logger.debug("watcher: worktree cleanup failed for %s: %s", task.id, exc)

    def _pr_yolo_for(self, task: CrewTask) -> bool:
        """The merge policy for one PR: recorded on the task, then its mode, then the default.

        A policy recorded when the PR opened (or when the slice was created) wins,
        so a later tick does not re-read the project config. A task with its own
        ``direct-pr`` mode then uses that mode. Only a task with no policy of its
        own falls back to the watcher's ``pr_yolo`` constructor flag.
        """
        meta_path = task_dir(self.paths, task.id) / "meta.json"
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict) and raw.get("pr_yolo") is not None:
            return bool(raw.get("pr_yolo"))
        # `crew_config` is the crew block; the shared helper wraps it so this
        # resolves exactly like the runner's outer config.
        policy = effective_crew_policy(dict(self.crew_config or {}), task)
        if policy.mode == MODE_DIRECT_PR:
            return bool(policy.yolo)
        return bool(self.pr_yolo)

    def _record_pr_waiting(self, task: CrewTask, reason: str, last_status: str) -> None:
        """Record a PR that is not green yet once, so a red PR does not grow the log every tick.

        The PR is still polled on every tick; only the status line is deduped, so
        ``status.log`` keeps one ``PR_WAITING`` entry while the checks stay red.
        """
        if last_status == MARK_PR_WAITING:
            return
        append_status(self.paths, task.id, MARK_PR_WAITING, reason)

    def _poll_pr_task(self, task: CrewTask) -> None:
        if self._alive(task) is False or getattr(task, "status", None) == STATUS_DEAD:
            return
        folded = fold_status(self.paths, task.id)
        status = str(folded.get("status") or "")
        if status not in {MARK_PR_OPENED, MARK_PR_WAITING}:
            return
        target = _recorded_pr_url(self.paths, task)
        if not target:
            # The recorded PR url is gone, so there is nothing left to poll. Report
            # it once instead of polling every tick with no PR to merge.
            append_status(self.paths, task.id, MARK_PR_LOST, "no recorded PR url to poll")
            return
        yolo_before = self._pr_yolo_for(task)
        pr_status = poll_pr(self.paths, task, runner=self.pr_runner, target=target)
        # A replacement PR can appear while the poll runs, and the poll's result
        # then describes a PR the task no longer tracks. Read the url and the
        # policy together and reject a stale result before any success path acts.
        if (
            _recorded_pr_url(self.paths, task) != target
            or self._pr_yolo_for(task) != yolo_before
        ):
            return
        if not pr_status.available:
            # The view failed (gh missing or rejected); the poll is retryable, so
            # do not spend the one manual report on it.
            return
        if pr_status.state == "CLOSED":
            # A closed PR never goes green, so it is terminal. Report it once
            # instead of polling and appending a line every tick forever.
            append_status(
                self.paths, task.id, MARK_PR_LOST,
                f"PR closed without merging: state={pr_status.state}",
            )
            return
        if yolo_before or pr_status.merged or pr_status.state == "MERGED":
            merged = merge_pr(
                self.paths, task, pr_status, runner=self.pr_runner,
                target=target,
            )
            with _pr_lock(self.paths, task):
                if _recorded_pr_url(self.paths, task) != target:
                    return
                if merged.ok:
                    append_status(self.paths, task.id, MARK_PR_MERGED, merged.reason)
                    self._cleanup_pr_worktree(task)
                else:
                    self._record_pr_waiting(task, merged.reason, status)
        else:
            # Manual PR: report what the poll saw once, but never merge. Recording
            # PR_POLLED makes it the last marker, so later ticks do not poll again.
            reason = f"state={pr_status.state} merge_state={pr_status.merge_state}"
            self._log_triage(task, "pr-waiting", MarkerRead(name="PR_WAITING", reason=reason))
            append_status(self.paths, task.id, "PR_POLLED", reason)

    def tick(self) -> List[Dict[str, Any]]:
        """One poll: classify every task, log benign ticks and queue wakes."""
        self.start()
        emitted: List[Dict[str, Any]] = []
        queue_ids = {str(item.get("event_id") or item.get("id")) for item in _read_queue_lines(self.paths)}
        for task_id in list(self._pending):
            if self._pending[task_id]["event_id"] not in queue_ids:
                self._pending.pop(task_id, None)
        for task in list_tasks(self.paths):
            try:
                self._poll_pr_task(task)
            except Exception as exc:  # noqa: BLE001 - one bad task must not stop the sweep
                logger.warning("watcher: PR poll failed for %s: %s", task.id, exc)
            try:
                marker = read_marker(self.paths, task.id)
                alive = self._alive(task)
                age = self._heartbeat_age(task)
            except Exception as exc:  # noqa: BLE001 - one bad task must not stop the sweep
                logger.warning("watcher: task %s skipped: %s", task.id, exc)
                continue
            classification = classify(
                task,
                marker=marker,
                alive=alive,
                heartbeat_age=age,
                stale_s=self.stale_s,
            )
            self._classified_counts[classification] += 1
            if classification == "stale":
                wedge_event = self._wedge_event(task, age)
                if wedge_event is not None:
                    emitted.append(wedge_event)
            signature: Tuple[str, str, str, str] = (
                classification,
                marker.name if marker is not None else "",
                marker.reason if marker is not None else "",
                marker.detail if marker is not None else "",
            )
            if classification == "running":
                self._log_triage(task, classification, marker)
                self._last_signature.pop(task.id, None)
                self._pending.pop(task.id, None)
                continue
            pending = self._pending.get(task.id)
            if pending is not None:
                if pending["signature"] != signature:
                    emitted.append(self._emit(task, classification, marker, signature))
                elif self.now() - float(pending["last_emit"]) >= self.heartbeat_s:
                    event = dict(pending["event"])
                    event["ts"] = self.now()
                    event["resurfaced"] = True
                    self._append_wake(event)
                    pending["last_emit"] = self.now()
                    emitted.append(event)
                continue
            if self._last_signature.get(task.id) == signature:
                # Already emitted and drained/acknowledged; do not re-emit it.
                continue
            emitted.append(self._emit(task, classification, marker, signature))
        return emitted

    def run(self, stop_event: threading.Event) -> None:
        """Run reconciliation and poll ticks until ``stop_event`` is set."""
        self.start()
        while not stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - watcher loop must survive a tick failure
                logger.warning("watcher: tick failed: %s", exc)
            if stop_event.wait(self.poll_s):
                break

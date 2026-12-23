"""Durable crew task registry.

One folder per task under ``.clk/state/crew/<id>/`` with a ``meta.json`` and an
append-only ``status.log``, plus a fold that yields a task's open decisions and
current state. Pure data: no processes, no network, no model calls.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ...config import Paths, save_json
from ...log import get_logger

logger = get_logger(__name__)

#: The shapes a crew task can take (s03/s04 build on these).
SHAPES = ("ship", "scout", "overnight")

META_FILE = "meta.json"
STATUS_LOG = "status.log"
SERIAL_INTERRUPTED = "interrupted during serial fallback"

#: A task that is registered and not yet finished.
STATUS_OPEN = "open"
#: A task whose backend is gone; set by :func:`reconcile`.
STATUS_DEAD = "dead"

#: ``status.log`` markers.
MARK_CREATED = "CREATED"
MARK_NEEDS_DECISION = "NEEDS_DECISION"
MARK_DECISION_MADE = "DECISION_MADE"
MARK_DEAD = "DEAD"

# "<iso timestamp> <MARKER> [text]"
_LINE_RE = re.compile(r"^(?P<ts>\S+)\s+(?P<marker>[A-Z][A-Z_]*)(?:\s+(?P<text>.*))?$")

#: A task id is one path segment of safe slug characters (no separators, no ``.``/``..``).
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

#: A ``status.log`` marker: a leading letter, then capitals and underscores.
_STATUS_RE = re.compile(r"^[A-Z][A-Z_]*$")


def _validate_task_id(task_id: str) -> str:
    """Reject an id that is empty, a dot segment, or contains a path separator."""
    if not isinstance(task_id, str) or not task_id or task_id in (".", "..") or not _TASK_ID_RE.match(task_id):
        raise ValueError(f"invalid crew task id: {task_id!r}")
    return task_id


Clock = Callable[[], str]


@dataclass
class CrewTask:
    """One crew task's durable record (``meta.json``)."""

    id: str
    title: str = ""
    shape: str = "ship"
    mode: str = "local-only"
    branch: str = ""
    worktree: str = ""
    backend: str = ""
    profile: str = ""
    created: str = ""
    status: str = STATUS_OPEN

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "CrewTask":
        return cls(
            id=str(raw.get("id") or ""),
            title=str(raw.get("title") or ""),
            shape=str(raw.get("shape") or "ship"),
            mode=str(raw.get("mode") or "local-only"),
            branch=str(raw.get("branch") or ""),
            worktree=str(raw.get("worktree") or ""),
            backend=str(raw.get("backend") or ""),
            profile=str(raw.get("profile") or ""),
            created=str(raw.get("created") or ""),
            status=str(raw.get("status") or STATUS_OPEN),
        )


def crew_dir(paths: Paths) -> Path:
    """The crew registry root: ``.clk/state/crew``."""
    return paths.state / "crew"


def task_dir(paths: Paths, task_id: str) -> Path:
    return crew_dir(paths) / _validate_task_id(task_id)


def _clock(clock: Optional[Clock]) -> Clock:
    return clock or (lambda: datetime.now().isoformat(timespec="seconds"))


def create_task(
    paths: Paths,
    task_id: Optional[str] = None,
    *,
    clock: Optional[Clock] = None,
    **fields: Any,
) -> CrewTask:
    """Register a task: create its folder, write ``meta.json`` and log its creation."""
    now = _clock(clock)()
    task_id = task_id or now.replace("-", "").replace(":", "")
    task = CrewTask(id=task_id, created=now, **fields)
    directory = task_dir(paths, task_id)
    directory.mkdir(parents=True, exist_ok=True)
    save_json(directory / META_FILE, task.to_dict())
    append_status(paths, task_id, MARK_CREATED, task.title, clock=clock)
    logger.debug("crew: created task %s", task_id)
    return task


def load_task(paths: Paths, task_id: str) -> Optional[CrewTask]:
    """Load one task's ``meta.json``; ``None`` when it is missing or unreadable."""
    path = task_dir(paths, task_id) / META_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("crew: skipping unreadable task %s: %s", task_id, exc)
        return None
    if not isinstance(raw, dict) or not raw.get("id"):
        logger.warning("crew: skipping task %s with no id", task_id)
        return None
    return CrewTask.from_dict(raw)


def list_tasks(paths: Paths) -> List[CrewTask]:
    """Every readable task, oldest creation first; a corrupt folder is skipped."""
    base = crew_dir(paths)
    if not base.is_dir():
        return []
    tasks: List[CrewTask] = []
    for child in base.iterdir():
        if not child.is_dir():
            continue
        task = load_task(paths, child.name)
        if task is not None:
            tasks.append(task)
    return sorted(tasks, key=lambda task: (task.created, task.id))


@contextlib.contextmanager
def crew_file_lock(path: Path, *, blocking: bool = True):
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def status_lock(paths: Paths, task_id: str):
    return crew_file_lock(task_dir(paths, task_id) / ".status.lock")


def operation_lock(paths: Paths, task_id: str):
    """Serialize cancellation with merge authorization through terminal status publication."""
    return crew_file_lock(task_dir(paths, task_id) / ".operation.lock")


def serial_lock(paths: Paths, task_id: str):
    """A live callback owns the lock until it exits or the kernel closes its file."""
    return crew_file_lock(task_dir(paths, task_id) / ".serial.lock", blocking=False)


def append_status(
    paths: Paths,
    task_id: str,
    status: str,
    text: str = "",
    *,
    clock: Optional[Clock] = None,
) -> None:
    """Append one line to the task's append-only ``status.log``."""
    with status_lock(paths, task_id):
        _append_status(paths, task_id, status, text, clock)


def append_status_if(
    paths: Paths,
    task_id: str,
    status: str,
    text: str,
    if_status: str,
    *,
    clock: Optional[Clock] = None,
) -> bool:
    """Append ``status`` only while the task's folded status is still ``if_status``.

    Returns ``False`` (and writes nothing) when another writer moved the task on, so a
    cancel cannot overwrite a ``MERGED`` or ``DONE`` marker that landed after its read.
    """
    with status_lock(paths, task_id):
        if str(fold_status(paths, task_id).get("status") or "") != if_status:
            return False
        _append_status(paths, task_id, status, text, clock)
        return True


def _append_status(
    paths: Paths,
    task_id: str,
    status: str,
    text: str,
    clock: Optional[Clock],
) -> None:
    if not _STATUS_RE.match(status):
        raise ValueError(f"invalid crew status marker: {status!r}")
    # A marker line is one line: an embedded newline or carriage return is a space, so a
    # caller cannot forge a later marker (or corrupt a fold) through the text.
    text = text.replace("\r", " ").replace("\n", " ")
    directory = task_dir(paths, task_id)
    directory.mkdir(parents=True, exist_ok=True)
    line = f"{_clock(clock)()} {status}" + (f" {text}" if text else "")
    with (directory / STATUS_LOG).open("a", encoding="utf-8") as handle:
        handle.write(line.rstrip("\n") + "\n")
    logger.debug("crew: %s %s %s", task_id, status, text)


def _lines(paths: Paths, task_id: str) -> List[str]:
    path = task_dir(paths, task_id) / STATUS_LOG
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("crew: cannot read %s: %s", path, exc)
        return []


def open_decisions(paths: Paths, task_id: str) -> List[str]:
    """The reasons from ``NEEDS_DECISION`` lines no later ``DECISION_MADE`` has closed."""
    open_reasons: List[str] = []
    for line in _lines(paths, task_id):
        match = _LINE_RE.match(line.strip())
        if not match:
            continue
        marker = match.group("marker")
        if marker == MARK_NEEDS_DECISION:
            open_reasons.append(match.group("text") or "")
        elif marker == MARK_DECISION_MADE and open_reasons:
            open_reasons.pop()
    return open_reasons


def fold_status(paths: Paths, task_id: str) -> Dict[str, Any]:
    """A task's current state and its open decisions, read from ``status.log``."""
    status = STATUS_OPEN
    detail = ""
    for line in _lines(paths, task_id):
        match = _LINE_RE.match(line.strip())
        if match:
            status = match.group("marker")
            detail = match.group("text") or ""
    return {
        "id": task_id,
        "status": status,
        "serial_interrupted": status == "FAILED" and detail == SERIAL_INTERRUPTED,
        "serial_finished": status in {"DONE", "FAILED"} and detail in {
            "serial fallback failed", "serial fallback finished",
        },
        "open_decisions": open_decisions(paths, task_id),
        "lines": len(_lines(paths, task_id)),
    }


def reconcile(paths: Paths, alive_fn: Callable[[CrewTask], bool]) -> List[CrewTask]:
    """Adopt the live tasks and mark the dead ones, so the registry matches reality."""
    tasks: List[CrewTask] = []
    for task in list_tasks(paths):
        state = fold_status(paths, task.id)
        if state["status"] == "SERIAL":
            try:
                with serial_lock(paths, task.id):
                    append_status_if(paths, task.id, "FAILED", SERIAL_INTERRUPTED, "SERIAL")
            except BlockingIOError:
                pass  # A runner still owns the main-tree callback.
            tasks.append(task)
            continue
        if state["serial_interrupted"] or state["serial_finished"]:
            tasks.append(task)
            continue
        if task.status == STATUS_DEAD:
            tasks.append(task)
            continue
        if alive_fn(task):
            tasks.append(task)
            continue
        logger.info("crew: marking %s dead", task.id)
        task.status = STATUS_DEAD
        save_json(task_dir(paths, task.id) / META_FILE, task.to_dict())
        append_status(paths, task.id, MARK_DEAD, "no live backend")
        tasks.append(load_task(paths, task.id) or task)
    return tasks

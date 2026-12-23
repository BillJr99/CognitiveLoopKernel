"""Web-UI crew endpoints: task list/detail/report/cancel, bearings, ahoy, mode.

Read-only views fold the durable registry under ``.clk/state/crew/`` into
JSON for the Crew tab. Cancel appends a ``CANCELLED`` marker to the task's
``status.log`` (the branch and worktree stay in place); mode writes the
``quiet``/``afk`` flags. Every mutation emits a ``crew_task_*`` or
``crew_mode_changed`` activity event so the existing SSE stream shows it.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from fastapi import Query
from pydantic import BaseModel

from ..config import load_json
from ..log import get_logger
from ..orchestration.crew import digest, prmode
from ..orchestration.crew.state import (
    append_status_if,
    fold_status,
    list_tasks,
    load_task,
    operation_lock,
    task_dir,
)
from ..utils.activity_log import log_event
from .router import _api, _require_workspace, router

logger = get_logger(__name__)

#: The status.log marker a cancel writes. The backend may still be running;
#: the watcher marks it dead later if it never stops.
CANCELLED = "CANCELLED"

#: Statuses that are over. Cancel refuses these instead of appending a CANCELLED marker
#: that would flip a finished task's folded state.
_TERMINAL = {"DONE", "DEAD", "CANCELLED", "MERGED", "PR_MERGED", "PR_CLOSED", "FAILED"}


class ModeUpdate(BaseModel):
    """PUT body: only the flags present change."""

    quiet: Optional[bool] = None
    afk: Optional[bool] = None


def _heartbeat_age(paths: Any, task_id: str) -> Optional[float]:
    """Seconds since the task's HEARTBEAT file was touched, or None."""
    try:
        return max(0.0, time.time() - (task_dir(paths, task_id) / "HEARTBEAT").stat().st_mtime)
    except OSError:
        return None


def _task_json(paths: Any, task: Any) -> Dict[str, Any]:
    """The API shape of one crew task: its record plus folded live state."""
    folded = fold_status(paths, task.id)
    raw = dict(load_json(task_dir(paths, task.id) / "meta.json", default={}))
    data = task.to_dict()
    data.update(
        {
            "state": folded.get("status") or data.get("status"),
            "serial_interrupted": folded["serial_interrupted"],
            "open_decisions": folded.get("open_decisions") or [],
            "heartbeat_age": _heartbeat_age(paths, task.id),
            # s10's prmode writes pr_url; the bare pr key is kept for an older record.
            "pr": raw.get("pr_url") or raw.get("pr") or "",
        }
    )
    return data


def _load_task(paths: Any, task_id: str) -> Optional[Any]:
    """Load a task, treating an invalid id as missing so the route answers 404, not 500."""
    try:
        return load_task(paths, task_id)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Digests and mode. Declared before ``/{task_id}`` so they are not captured.
# ---------------------------------------------------------------------------

@router.get("/api/workspaces/{workspace_id}/crew/bearings")
def crew_bearings(workspace_id: str) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    result = digest.bearings(paths)
    return {"ok": True, "bearings": result.to_dict(), "text": result.text}


@router.get("/api/workspaces/{workspace_id}/crew/ahoy")
def crew_ahoy(
    workspace_id: str,
    since: Optional[str] = Query(None),
) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    result = digest.ahoy(paths, since)
    return {"ok": True, "ahoy": result.to_dict(), "text": result.text}


@router.get("/api/workspaces/{workspace_id}/crew/mode")
def crew_get_mode(workspace_id: str) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    return {"ok": True, "mode": digest.get_mode(paths).to_dict()}


@router.put("/api/workspaces/{workspace_id}/crew/mode")
def crew_put_mode(workspace_id: str, body: ModeUpdate) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    mode = digest.set_mode(paths, quiet=body.quiet, afk=body.afk)
    log_event(paths, "crew_mode_changed", quiet=mode.quiet, afk=mode.afk)
    return {"ok": True, "mode": mode.to_dict()}


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

@router.get("/api/workspaces/{workspace_id}/crew")
def crew_list(workspace_id: str) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    tasks: List[Dict[str, Any]] = [_task_json(paths, task) for task in list_tasks(paths)]
    return {"ok": True, "tasks": tasks, "count": len(tasks)}


@router.get("/api/workspaces/{workspace_id}/crew/{task_id}")
def crew_get(workspace_id: str, task_id: str) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    task = _load_task(paths, task_id)
    if task is None:
        raise _api()._err("task_not_found", f"Task {task_id!r} not found.", 404)
    return {"ok": True, "task": _task_json(paths, task)}


@router.get("/api/workspaces/{workspace_id}/crew/{task_id}/report")
def crew_report(workspace_id: str, task_id: str) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    task = _load_task(paths, task_id)
    if task is None:
        raise _api()._err("task_not_found", f"Task {task_id!r} not found.", 404)
    report = task_dir(paths, task_id) / digest.REPORT_FILE
    if not report.is_file():
        raise _api()._err("report_not_found", f"Task {task_id!r} has no report yet.", 404)
    return {"ok": True, "report": report.read_text(encoding="utf-8")}


@router.post("/api/workspaces/{workspace_id}/crew/{task_id}/cancel")
def crew_cancel(workspace_id: str, task_id: str) -> Dict[str, Any]:
    paths = _require_workspace(workspace_id)
    task = _load_task(paths, task_id)
    if task is None:
        raise _api()._err("task_not_found", f"Task {task_id!r} not found.", 404)
    with operation_lock(paths, task_id):
        folded = fold_status(paths, task_id)
        state = str(folded.get("status") or "")
        if state in _TERMINAL and not folded["serial_interrupted"]:
            raise _api()._err("task_finished", f"Task {task_id!r} is {state}; cancel is a no-op.", 409)
        if state == "SERIAL":
            raise _api()._err("serial_running", "This task is already running on the main tree.", 409)
        outcome = prmode.withdraw_merge(paths, task)
        if outcome == "merged":
            append_status_if(paths, task_id, prmode.MARK_PR_MERGED, "merged on GitHub", state)
            raise _api()._err("pr_merged", "GitHub already merged this pull request.", 409)
        if outcome == "unknown":
            raise _api()._err(
                "merge_pending", "Cancellation unconfirmed. GitHub may still merge this pull request.", 409,
            )
        if outcome != "clear":
            raise _api()._err("merge_pending", outcome, 409)
        if not append_status_if(
            paths, task_id, CANCELLED, "cancelled from the web console", state
        ):
            # A writer moved the task between the read above and the locked append. A terminal
            # marker (MERGED, DONE, ...) stays final; a nonterminal one means retry the cancel.
            now = str(fold_status(paths, task_id).get("status") or "")
            if now in _TERMINAL:
                raise _api()._err("task_finished", f"Task {task_id!r} is {now}; cancel is a no-op.", 409)
            raise _api()._err("task_busy", f"Task {task_id!r} changed to {now}; retry the cancel.", 409)
    log_event(paths, "crew_task_cancelled", task_id=task_id, title=task.title)
    logger.info("crew: %s cancelled from the web console", task_id)
    updated = load_task(paths, task_id) or task
    return {"ok": True, "task": _task_json(paths, updated)}

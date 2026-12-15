"""Crew orchestration: durable task registry, markers, backends and launchers.

s01 ships the durable registry (:mod:`clk_harness.orchestration.crew.state`).

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

from .backends import (
    Backend,
    BackendError,
    BackendHandle,
    HeadlessBackend,
    HerdrBackend,
    TmuxBackend,
    select_backend,
)
from .profiles import (
    DispatchProfile,
    resolve_profile,
)
from .state import (
    SHAPES,
    STATUS_DEAD,
    STATUS_OPEN,
    CrewTask,
    append_status,
    create_task,
    crew_dir,
    fold_status,
    list_tasks,
    load_task,
    open_decisions,
    reconcile,
    task_dir,
)

__all__ = [
    "SHAPES",
    "STATUS_DEAD",
    "STATUS_OPEN",
    "Backend",
    "BackendError",
    "BackendHandle",
    "CrewTask",
    "DispatchProfile",
    "HeadlessBackend",
    "HerdrBackend",
    "TmuxBackend",
    "append_status",
    "create_task",
    "crew_dir",
    "fold_status",
    "list_tasks",
    "load_task",
    "open_decisions",
    "reconcile",
    "resolve_profile",
    "select_backend",
    "task_dir",
]

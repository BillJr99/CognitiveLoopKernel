"""Per-worker message queue.

A worker that is busy holds its messages; they go out only once it is idle. A
draft (text the operator typed but did not send) blocks new sends, so nothing
is ever typed over an unfinished prompt.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional

from .mux import Multiplexer, MuxError, WorkerHandle


class QueueBusy(Exception):
    """The worker is busy and the caller asked for an immediate send."""


@dataclass
class _Pending:
    text: str
    at: float = 0.0


@dataclass
class WorkerQueue:
    """The mailbox of one worker."""

    handle: WorkerHandle
    pending: Deque[str] = field(default_factory=deque)
    draft: str = ""

    def queued(self) -> int:
        return len(self.pending)

    def hold(self, text: str) -> None:
        self.pending.append(text)

    def take(self) -> Optional[str]:
        if not self.pending:
            return None
        return self.pending.popleft()


class MessageQueue:
    """Holds messages per worker until that worker is idle."""

    def __init__(self, mux: Multiplexer) -> None:
        self.mux = mux
        self._queues: Dict[str, WorkerQueue] = {}
        self._lock = threading.Lock()

    def register(self, handle: WorkerHandle) -> WorkerQueue:
        with self._lock:
            queue = self._queues.get(handle.name)
            if queue is None:
                queue = WorkerQueue(handle=handle)
                self._queues[handle.name] = queue
            return queue

    def send(self, name: str, text: str, *, block: bool = True) -> str:
        """Send ``text`` to a worker, or hold it while the worker is busy."""
        queue = self._queue(name)
        if queue.draft.strip():
            # Never type over an unsent draft.
            queue.hold(text)
            return "held: draft"
        try:
            idle = self.mux.is_idle(queue.handle)
        except MuxError:
            # Fail closed: an unreadable worker is treated as busy rather than
            # typing into a pane we cannot see.
            if not block:
                raise QueueBusy(f"worker {name} state is unknown")
            queue.hold(text)
            return "held: unknown"
        if not idle:
            if not block:
                raise QueueBusy(f"worker {name} is busy")
            queue.hold(text)
            return "held: busy"
        # The new text goes out first so the backlog keeps its order after it.
        self.mux.send(queue.handle, text)
        self.drain(name)
        return "sent"

    def drain(self, name: str) -> List[str]:
        """Send everything held for a worker that has become idle."""
        queue = self._queue(name)
        sent: List[str] = []
        if queue.draft.strip():
            return sent
        try:
            idle = self.mux.is_idle(queue.handle)
        except MuxError:
            idle = False
        if not idle:
            return sent
        while queue.pending:
            text = queue.take()
            if text is None:
                break
            self.mux.send(queue.handle, text)
            sent.append(text)
        return sent

    def set_draft(self, name: str, text: str) -> None:
        """Record a draft so later sends wait instead of typing over it."""
        self._queue(name).draft = text

    def clear_draft(self, name: str) -> None:
        self._queue(name).draft = ""
        self.drain(name)

    def busy_workers(self) -> List[str]:
        return [name for name, queue in self._queues.items() if queue.pending]

    def _queue(self, name: str) -> WorkerQueue:
        with self._lock:
            queue = self._queues.get(name)
            if queue is None:
                raise KeyError(f"no such worker: {name}")
            return queue

"""Message queue: holds while busy, never types over a draft."""

from __future__ import annotations

from typing import List

import pytest

from clk_harness.team.mux import MuxError, WorkerHandle
from clk_harness.team.queue import MessageQueue, QueueBusy


class FakeMux:
    """A multiplexer whose idleness and sends the test controls."""

    kind = "fake"

    def __init__(self, idle: bool = True) -> None:
        self.idle = idle
        self.sent: List[str] = []
        self.raise_on_idle = False

    def is_idle(self, handle: WorkerHandle) -> bool:
        if self.raise_on_idle:
            raise MuxError("no such worker")
        return self.idle

    def send(self, handle: WorkerHandle, text: str) -> None:
        self.sent.append(text)
        self.idle = True


def _queue(mux: FakeMux, name: str = "w1") -> MessageQueue:
    queue = MessageQueue(mux)  # type: ignore[arg-type]
    queue.register(WorkerHandle(name=name, backend="fake"))
    return queue


def test_queue_holds_while_busy() -> None:
    mux = FakeMux(idle=False)
    queue = _queue(mux)
    assert queue.send("w1", "first") == "held: busy"
    assert queue.send("w1", "second") == "held: busy"
    assert mux.sent == []
    assert queue.busy_workers() == ["w1"]

    mux.idle = True
    sent = queue.drain("w1")
    assert sent == ["first", "second"]
    assert queue.busy_workers() == []


def test_queue_never_types_over_draft() -> None:
    mux = FakeMux(idle=True)
    queue = _queue(mux)
    queue.set_draft("w1", "half-written prompt")
    assert queue.send("w1", "new message") == "held: draft"
    assert mux.sent == []

    queue.clear_draft("w1")
    assert mux.sent == ["new message"]


def test_send_rejects_when_blocking_is_off() -> None:
    mux = FakeMux(idle=False)
    queue = _queue(mux)
    with pytest.raises(QueueBusy):
        queue.send("w1", "urgent", block=False)


def test_busy_worker_flushes_on_send_after_idle() -> None:
    mux = FakeMux(idle=False)
    queue = _queue(mux)
    queue.send("w1", "held")
    mux.idle = True
    assert queue.send("w1", "fresh") == "sent"
    assert mux.sent == ["fresh", "held"]


def test_idle_failure_treats_worker_as_busy() -> None:
    mux = FakeMux()
    mux.raise_on_idle = True
    queue = _queue(mux)
    assert queue.send("w1", "probe") == "held: unknown"


def test_unknown_worker_raises() -> None:
    queue = _queue(FakeMux())
    with pytest.raises(KeyError):
        queue.send("nope", "hello")


def test_queue_counts_pending() -> None:
    mux = FakeMux(idle=False)
    queue = _queue(mux)
    queue.send("w1", "a")
    queue.send("w1", "b")
    assert queue._queues["w1"].queued() == 2
    assert len(mux.sent) == 0

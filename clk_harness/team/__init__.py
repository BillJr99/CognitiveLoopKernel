"""Multiplexer adapters: one worker handle per backend.

The coordinator talks to workers through :class:`Multiplexer` only. Three
backends exist, and ``team.backend`` picks one (``auto`` tries them in the
order herdr, tmux, headless):

* :class:`~clk_harness.team.mux_herdr.HerdrMux` drives an installed ``herdr``
  CLI (tab create/list/close, pane run/send-text/read/wait-output, agent
  prompt/wait/list). Nothing is bundled; when the CLI is absent ``auto`` falls
  back to tmux.
* :class:`~clk_harness.team.mux_tmux.TmuxMux` runs one tmux window per worker.
* :class:`~clk_harness.team.mux_headless.HeadlessMux` runs a plain subprocess
  with a log file, for CI and containers.

Every backend exposes the same four operations, so the message queue in
``queue.py`` never needs to know which one it drives.
"""

from __future__ import annotations

from .mux import AUTO_ORDER, Multiplexer, MuxError, WorkerHandle, select_mux
from .mux_headless import HeadlessMux
from .mux_herdr import HerdrMux
from .mux_tmux import TmuxMux
from .queue import MessageQueue, QueueBusy

__all__ = [
    "Multiplexer",
    "WorkerHandle",
    "MuxError",
    "HeadlessMux",
    "TmuxMux",
    "HerdrMux",
    "AUTO_ORDER",
    "select_mux",
    "MessageQueue",
    "QueueBusy",
]

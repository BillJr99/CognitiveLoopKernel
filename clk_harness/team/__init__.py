"""Team-mode support: board integration, routing, quotas and the multiplexer."""

from __future__ import annotations

from .mux import AUTO_ORDER, Multiplexer, MuxError, WorkerHandle, select_mux
from .mux_headless import HeadlessMux
from .mux_herdr import HerdrMux
from .mux_tmux import TmuxMux
from .queue import MessageQueue, QueueBusy
from .quota import DEFAULT_HOLD_AT, QuotaMonitor, Usage, from_config
from .routing import (
    DATA_CLASSES,
    ROLES,
    NoProviderAvailable,
    Provider,
    RoutingDecision,
    blocked_reason,
    fallback_chain,
    parse_providers,
    pick,
)
from .session import SessionManager, WorkerRecord, load_session

__all__ = [
    "AUTO_ORDER",
    "MuxError",
    "Multiplexer",
    "WorkerHandle",
    "select_mux",
    "HeadlessMux",
    "TmuxMux",
    "HerdrMux",
    "MessageQueue",
    "QueueBusy",
    "DEFAULT_HOLD_AT",
    "QuotaMonitor",
    "Usage",
    "from_config",
    "DATA_CLASSES",
    "ROLES",
    "NoProviderAvailable",
    "Provider",
    "RoutingDecision",
    "blocked_reason",
    "fallback_chain",
    "parse_providers",
    "pick",
    "SessionManager",
    "WorkerRecord",
    "load_session",
]

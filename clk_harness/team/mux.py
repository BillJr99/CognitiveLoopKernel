"""The multiplexer contract and the auto-selection rule.

A multiplexer opens a worker, sends it text, reads its recent output, says
whether it is idle, and closes it. Backends live in ``mux_headless``,
``mux_tmux`` and ``mux_herdr``; :func:`select_mux` picks one.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence


class MuxError(Exception):
    """A multiplexer operation failed."""


@dataclass
class WorkerHandle:
    """An open worker. Opaque to callers; the backend interprets it."""

    name: str
    backend: str
    target: Optional[str] = None
    pid: Optional[int] = None
    log: Optional[Path] = None
    extra: dict = field(default_factory=dict)


class Multiplexer(Protocol):
    """What the coordinator needs from a terminal multiplexer."""

    kind: str

    def available(self) -> bool:
        """Whether this backend can run here."""
        ...

    def open_worker(self, name: str, command: Sequence[str], cwd: Path) -> WorkerHandle:
        """Start a worker running ``command`` in ``cwd``."""
        ...

    def send(self, handle: WorkerHandle, text: str) -> None:
        """Type ``text`` into the worker's input."""
        ...

    def read(self, handle: WorkerHandle, lines: int = 200) -> str:
        """Recent output from the worker."""
        ...

    def is_idle(self, handle: WorkerHandle) -> bool:
        """Whether the worker has no prompt or draft waiting."""
        ...

    def close(self, handle: WorkerHandle) -> None:
        """Stop the worker and release what it holds."""
        ...


def _binary_present(name: str) -> bool:
    return shutil.which(name) is not None






def default_builders(herdr_binary: str = "herdr") -> Dict[str, Any]:


    """Backend name to zero-argument builder, in ``auto`` order."""
    from .mux_headless import HeadlessMux
    from .mux_herdr import HerdrMux
    from .mux_tmux import TmuxMux

    return {
        "herdr": lambda: HerdrMux(binary=herdr_binary),
        "tmux": TmuxMux,
        "headless": HeadlessMux,
    }


def select_mux(
    preference: str = "auto",
    *,
    herdr_binary: str = "herdr",
    builders: Optional[Dict[str, Any]] = None,
) -> Multiplexer:
    """Build the multiplexer for ``preference``.

    ``auto`` tries herdr, then tmux, then a headless subprocess, skipping any
    whose binary is missing. An explicit name builds that backend even when it
    is unavailable, so the caller sees the failure rather than a silent swap.
    ``builders`` is injectable so tests can drive an unavailable binary.
    """
    registry = default_builders(herdr_binary) if builders is None else builders
    if preference != "auto":
        try:
            return registry[preference]()
        except KeyError as exc:
            raise MuxError(f"unknown backend: {preference}") from exc
    for name in AUTO_ORDER:
        builder = registry.get(name)
        if builder is None:
            continue
        mux = builder()
        if mux.available():
            return mux
    raise MuxError("no multiplexer backend is available")


AUTO_ORDER: List[str] = ["herdr", "tmux", "headless"]

"""Handoff: record open work, and resume from it.

A handoff file is written when the context gets full (``team.handoff_at_context``,
default 90 percent) and read at the next session's start. It names the cards that
were still open, what was outstanding, and any watchers that had to keep an eye
on something, so a new worker picks up the same picture instead of guessing.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Paths
from ..log import get_logger

logger = get_logger(__name__)

HANDOFF_FILE = "handoff.json"

#: Context percentage at which a handoff is due.
DEFAULT_HANDOFF_AT_CONTEXT = 90


@dataclass
class Handoff:
    """One recorded handoff."""

    written: str = ""
    context_pct: int = 0
    open_cards: List[str] = field(default_factory=list)
    outstanding: List[str] = field(default_factory=list)
    watchers: List[str] = field(default_factory=list)
    notes: str = ""

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)


class HandoffWriter:
    """Writes and reads ``.clk/handoff.json`` for one project."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths

    @property
    def path(self) -> Path:
        return self.paths.clk / HANDOFF_FILE

    # --- writing ---------------------------------------------------------

    def write(
        self,
        *,
        open_cards: Optional[List[str]] = None,
        outstanding: Optional[List[str]] = None,
        watchers: Optional[List[str]] = None,
        context_pct: int = 0,
        notes: str = "",
    ) -> Path:
        """Record the current handoff."""
        record = Handoff(
            written=datetime.now().isoformat(timespec="seconds"),
            context_pct=int(context_pct),
            open_cards=list(open_cards or []),
            outstanding=list(outstanding or []),
            watchers=list(watchers or []),
            notes=notes,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(record.to_json(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        logger.info("handoff: wrote %s with %d open card(s)", self.path.name, len(record.open_cards))
        return self.path

    def due_for_handoff(self, context_pct: float, threshold: Optional[float] = None) -> bool:
        """Whether the context has reached the configured handoff point."""
        limit = DEFAULT_HANDOFF_AT_CONTEXT if threshold is None else float(threshold)
        try:
            from ..config import load_clk_config

            team = load_clk_config(self.paths).get("team") or {}
            value = team.get("handoff_at_context")
            if isinstance(value, (int, float)):
                limit = float(value)
        except Exception as exc:  # noqa: BLE001 - a bad config keeps the default
            logger.warning("handoff: could not read team.handoff_at_context: %s", exc)
        return float(context_pct) >= limit

    # --- reading ---------------------------------------------------------

    def read(self) -> Optional[Dict[str, Any]]:
        """The last handoff, or None when none was written."""
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("handoff: could not read %s: %s", self.path, exc)
            return None
        return data if isinstance(data, dict) else None

    def clear(self) -> None:
        """Drop the handoff once its work is closed."""
        self.path.unlink(missing_ok=True)

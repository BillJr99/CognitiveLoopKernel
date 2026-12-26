"""Stall detection: workers sitting idle and prompts waiting.

A *stall* is work that is ready but not moving. The detector never fixes
anything; it reports what a coordinator sweep should look at: a worker whose
last activity is older than ``team.nudge_minutes``, a prompt that has sat for
longer than the same budget, and the board cards whose dependencies are now
clear.
"""

from __future__ import annotations

import time as _time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol

from ..board import BoardError
from ..config import Paths
from ..log import get_logger

logger = get_logger(__name__)

#: Minutes of idleness before a worker needs a nudge.
DEFAULT_NUDGE_MINUTES = 30


class Clock(Protocol):
    """What the detector needs from a clock, so tests can drive one."""

    def time(self) -> float:
        ...


class SystemClock:
    def time(self) -> float:
        return _time.time()


def _parse(value: str) -> Optional[float]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


class StallDetector:
    """Reports stalls against one project's clock."""

    def __init__(self, paths: Paths, *, clock: Optional[Clock] = None) -> None:
        self.paths = paths
        self.clock = clock if clock is not None else SystemClock()

    # --- budget ----------------------------------------------------------

    def nudge_minutes(self) -> int:
        """The configured idle budget, defaulting to ``DEFAULT_NUDGE_MINUTES``."""
        try:
            from ..config import load_clk_config

            team = load_clk_config(self.paths).get("team") or {}
            value = team.get("nudge_minutes")
            if isinstance(value, (int, float)):
                return int(value)
        except Exception as exc:  # noqa: BLE001 - a bad config keeps the default
            logger.warning("stall: could not read team.nudge_minutes: %s", exc)
        return DEFAULT_NUDGE_MINUTES

    # --- workers ---------------------------------------------------------

    def needs_nudge(self, worker: Dict[str, Any], minutes: Optional[int] = None) -> bool:
        """Whether a worker has been idle longer than the budget."""
        budget = self.nudge_minutes() if minutes is None else int(minutes)
        last = worker.get("last_activity")
        if not last:
            return True
        stamp = last if isinstance(last, (int, float)) else _parse(str(last))
        if stamp is None:
            return True
        return (self.clock.time() - float(stamp)) > budget * 60

    def idle_workers(self, workers: List[Dict[str, Any]]) -> List[str]:
        """Names of workers past the idle budget."""
        return [w["name"] for w in workers if self.needs_nudge(w)]

    # --- prompts ---------------------------------------------------------

    def sitting_minutes(self, prompt: Dict[str, Any]) -> float:
        """How long a prompt has waited, in minutes."""
        stamp = _parse(str(prompt.get("added") or ""))
        if stamp is None:
            return 0.0
        return max(0.0, (self.clock.time() - stamp) / 60)

    def sitting(self, prompt: Dict[str, Any], minutes: Optional[int] = None) -> bool:
        """Whether a prompt has waited longer than the budget."""
        budget = self.nudge_minutes() if minutes is None else int(minutes)
        return self.sitting_minutes(prompt) > budget

    # --- board sweep -----------------------------------------------------

    def sweep(self, board: Any) -> Dict[str, List[str]]:
        """Cards whose dependencies are done, plus the ones still held back.

        ``ready`` is what a coordinator may start now. ``waiting`` names cards
        with a dependency that is not ``done`` yet.
        """
        ready: List[str] = []
        waiting: List[str] = []
        try:
            cards = board.list_cards()
        except BoardError:
            return {"ready": ready, "waiting": waiting}
        by_id = {c["id"]: c for c in cards}
        for card in cards:
            if card.get("status") != "backlog":
                continue
            deps = card.get("depends_on") or []
            if all(by_id.get(dep, {}).get("status") == "done" for dep in deps):
                ready.append(card["id"])
            elif deps:
                waiting.append(card["id"])
        return {"ready": sorted(ready), "waiting": sorted(waiting)}

    def report(self, board: Any, workers: List[Dict[str, Any]], prompts: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Everything a coordinator sweep needs, in one call."""
        sweep = self.sweep(board)
        return {
            "idle_workers": self.idle_workers(workers),
            "sitting_prompts": [p.get("id", "") for p in prompts if self.sitting(p)],
            **sweep,
        }

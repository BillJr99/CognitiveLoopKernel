"""Wedge ladder and alarm for crew tasks.

A crew task that stays alive but stops making progress (no heartbeat, no
worktree write and no backend output) past ``crew.busy_turn_max_s`` escalates a
count. At ``crew.wedge_max`` the task is marked ``PERMANENTLY_WEDGED`` and emits
one terminal wake. The alarm fires at most once per window through the channels
listed in ``crew.wedge_alarm``: ``log`` (always), ``command:<cmd>`` (the summary
as argv 1 and on stdin, timeout 10 s), ``telegram`` (only when a sender is
registered) and ``none``. The ladder never kills or restarts a task.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from ...config import Paths, load_clk_config
from ...log import get_logger
from .state import STATUS_LOG, CrewTask, append_status, task_dir

logger = get_logger(__name__)

#: Default quiet time before a task counts as wedged (seconds).
DEFAULT_BUSY_TURN_MAX_S = 600.0
#: Default number of repeats before a task is permanently wedged.
DEFAULT_WEDGE_MAX = 3
#: Default minimum gap between two alarms for one task (seconds).
DEFAULT_ALARM_WINDOW_S = 300.0
#: How long a ``command:`` alarm may run before it is abandoned.
COMMAND_TIMEOUT_S = 10.0

#: Status marker written when a task reaches ``wedge_max``.
MARK_PERMANENTLY_WEDGED = "PERMANENTLY_WEDGED"

CHANNEL_LOG = "log"
CHANNEL_NONE = "none"
CHANNEL_TELEGRAM = "telegram"
COMMAND_PREFIX = "command:"

#: A command runner: ``runner(argv, input=..., timeout=...)``.
Runner = Callable[..., Any]
#: Alarm sink: ``notify(summary, channels, runner)``.
Notifier = Callable[[str, Iterable[str], Optional[Runner]], List[str]]

#: Telegram delivery hook, registered by the Telegram integration (s15).
_TELEGRAM_SENDER: Optional[Callable[[str], None]] = None


def set_telegram_sender(sender: Optional[Callable[[str], None]]) -> None:
    """Register (or clear) the Telegram delivery hook.

    The bot integration registers a sender that pushes to subscribed chats;
    without one the ``telegram`` channel is skipped, so the ladder makes no
    network call of its own.
    """
    global _TELEGRAM_SENDER
    _TELEGRAM_SENDER = sender


def _notify_telegram(summary: str) -> None:
    if _TELEGRAM_SENDER is None:
        logger.debug("wedge: telegram not configured; skipping")
        return
    try:
        _TELEGRAM_SENDER(summary)
    except Exception as exc:  # noqa: BLE001 - an alarm must not stop the ladder
        logger.warning("wedge: telegram alarm failed: %s", exc)


def _run_command(summary: str, command: str, runner: Optional[Runner]) -> None:
    argv = [command, summary]
    active_runner: Runner = runner if runner is not None else subprocess.run
    try:
        active_runner(argv, input=summary.encode("utf-8"), timeout=COMMAND_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logger.warning(
            "wedge: alarm command timed out after %ss: %s", COMMAND_TIMEOUT_S, command
        )
    except Exception as exc:  # noqa: BLE001 - an alarm must not stop the ladder
        logger.warning("wedge: alarm command failed: %s: %s", command, exc)
    else:
        logger.info("wedge: alarm command ran: %s", command)


def notify(
    summary: str,
    channels: Iterable[str],
    runner: Optional[Runner] = None,
) -> List[str]:
    """Fire one alarm through ``channels`` and return the channels attempted.

    ``log`` is always emitted (here, at WARNING) whether or not it is listed.
    ``command:<cmd>`` runs ``<cmd>`` with the summary as argv 1 and on stdin;
    ``telegram`` only delivers when a sender is registered; ``none`` and an
    empty channel do nothing.
    """
    logger.warning("wedge alarm: %s", summary)
    attempted: List[str] = []
    for raw in channels or []:
        channel = str(raw).strip()
        if not channel or channel in (CHANNEL_LOG, CHANNEL_NONE):
            continue
        if channel == CHANNEL_TELEGRAM:
            attempted.append(channel)
            _notify_telegram(summary)
            continue
        if channel.startswith(COMMAND_PREFIX):
            attempted.append(channel)
            _run_command(summary, channel[len(COMMAND_PREFIX) :], runner)
            continue
        logger.warning("wedge: unknown alarm channel %r", channel)
    return attempted


def file_age(path: Optional[Path], now: float) -> Optional[float]:
    """Age in seconds of a file's mtime, or ``None`` when it is missing."""
    if path is None:
        return None
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        return None
    return max(0.0, now - mtime)


def worktree_age(
    worktree: str, now: float, *, max_entries: int = 2000
) -> Optional[float]:
    """Age in seconds of the newest write under ``worktree``.

    The scan is bounded so a large tree cannot stall a poll; the root itself is
    always included. ``None`` when the worktree is unset or missing.
    """
    if not worktree:
        return None
    root = Path(worktree)
    try:
        if not root.exists():
            return None
    except OSError:
        return None
    newest: Optional[float] = None
    seen = 0
    stack: List[Path] = [root]
    while stack and seen < max_entries:
        current = stack.pop()
        try:
            stat = current.stat()
        except OSError:
            continue
        seen += 1
        if newest is None or stat.st_mtime > newest:
            newest = stat.st_mtime
        if current.is_dir():
            try:
                stack.extend(current.iterdir())
            except OSError:
                continue
    if newest is None:
        return None
    return max(0.0, now - newest)


def _positive(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _crew_config(paths: Paths, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    try:
        raw = config if config is not None else load_clk_config(paths)
    except Exception as exc:  # noqa: BLE001 - the ladder must not fail on a bad config
        logger.warning("wedge: could not load config: %s", exc)
        raw = {}
    block = raw.get("crew") if isinstance(raw, dict) else None
    return block if isinstance(block, dict) else {}


def _channels(raw: Any) -> List[str]:
    if raw is None:
        return [CHANNEL_LOG]
    if isinstance(raw, str):
        parts = [piece.strip() for piece in raw.replace(",", " ").split()]
    elif isinstance(raw, (list, tuple)):
        parts = [str(piece).strip() for piece in raw]
    else:
        logger.warning("wedge: ignoring malformed crew.wedge_alarm %r", raw)
        return [CHANNEL_LOG]
    return [piece for piece in parts if piece]


class WedgeLadder:
    """Count a task's quiet repeats and escalate to one terminal wake."""

    def __init__(
        self,
        paths: Paths,
        *,
        config: Optional[Dict[str, Any]] = None,
        now: Callable[[], float] = time.time,
        runner: Optional[Runner] = None,
        notify_fn: Notifier = notify,
    ) -> None:
        self.paths = paths
        self.now = now
        self.runner = runner
        self.notify_fn = notify_fn
        crew = _crew_config(paths, config)
        self.busy_turn_max_s = _positive(
            crew.get("busy_turn_max_s", DEFAULT_BUSY_TURN_MAX_S), DEFAULT_BUSY_TURN_MAX_S
        )
        self.wedge_max = _positive_int(
            crew.get("wedge_max", DEFAULT_WEDGE_MAX), DEFAULT_WEDGE_MAX
        )
        self.alarm_window_s = _positive(
            crew.get("wedge_alarm_window_s", DEFAULT_ALARM_WINDOW_S),
            DEFAULT_ALARM_WINDOW_S,
        )
        self.channels = _channels(crew.get("wedge_alarm"))
        self._counts: Dict[str, int] = {}
        self._last_alarm: Dict[str, float] = {}
        self._terminal: set = set()

    def _is_terminal(self, task_id: str) -> bool:
        if task_id in self._terminal:
            return True
        try:
            text = (task_dir(self.paths, task_id) / STATUS_LOG).read_text(encoding="utf-8")
        except OSError:
            return False
        if MARK_PERMANENTLY_WEDGED in text:
            self._terminal.add(task_id)
            return True
        return False

    def _wedged(
        self,
        *,
        heartbeat_age: Optional[float],
        worktree_age: Optional[float],
        output_age: Optional[float],
    ) -> bool:
        """True when no signal has moved within ``busy_turn_max_s``.

        An unknown age (no heartbeat file, no worktree, no backend log) counts
        as quiet; if every signal is unknown there is no evidence either way,
        so the task is not wedged.
        """
        ages = (heartbeat_age, worktree_age, output_age)
        if all(age is None for age in ages):
            return False
        return all(
            age is None or age >= self.busy_turn_max_s for age in ages
        )

    def _mark_terminal(self, task: CrewTask) -> None:
        self._terminal.add(task.id)
        count = self._counts.get(task.id, 0)
        try:
            append_status(
                self.paths,
                task.id,
                MARK_PERMANENTLY_WEDGED,
                f"no progress for {count} wedge checks",
            )
        except Exception as exc:  # noqa: BLE001 - the wake still goes out
            logger.warning(
                "wedge: could not mark %s %s: %s", task.id, MARK_PERMANENTLY_WEDGED, exc
            )

    def _message(self, task: CrewTask, count: int, terminal: bool) -> str:
        if terminal:
            return (
                f"PERMANENTLY-WEDGED: {task.id} made no progress for "
                f"{count} checks (limit {self.wedge_max})"
            )
        return (
            f"wedge {count}/{self.wedge_max}: {task.id} has no heartbeat, "
            f"worktree write or backend output for {self.busy_turn_max_s:g}s"
        )

    def _maybe_alarm(self, task_id: str, message: str) -> None:
        now = float(self.now())
        last = self._last_alarm.get(task_id)
        if last is not None and now - last < self.alarm_window_s:
            return
        self._last_alarm[task_id] = now
        try:
            self.notify_fn(message, self.channels, self.runner)
        except Exception as exc:  # noqa: BLE001 - an alarm must not stop the ladder
            logger.warning("wedge: alarm failed for %s: %s", task_id, exc)

    def check(
        self,
        task: CrewTask,
        *,
        heartbeat_age: Optional[float] = None,
        worktree_age: Optional[float] = None,
        output_age: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Escalate one task; return a wake event dict, or ``None``.

        Call with the task's heartbeat, worktree and backend-output ages. A
        task with no progress escalates the count; at ``wedge_max`` it is
        marked ``PERMANENTLY_WEDGED`` and never escalates again. Fresh
        progress resets the count.
        """
        if self._is_terminal(task.id):
            return None
        if not self._wedged(
            heartbeat_age=heartbeat_age,
            worktree_age=worktree_age,
            output_age=output_age,
        ):
            self._counts.pop(task.id, None)
            return None
        count = self._counts.get(task.id, 0) + 1
        self._counts[task.id] = count
        terminal = count >= self.wedge_max
        if terminal:
            self._mark_terminal(task)
        message = self._message(task, count, terminal)
        self._maybe_alarm(task.id, message)
        logger.warning("wedge: %s", message)
        return {
            "task_id": task.id,
            "title": task.title,
            "kind": "permanently-wedged" if terminal else "wedge",
            "classification": "permanently-wedged" if terminal else "wedge",
            "state": "permanently-wedged" if terminal else "wedge",
            "count": count,
            "wedge_count": count,
            "terminal": terminal,
            "message": message,
        }

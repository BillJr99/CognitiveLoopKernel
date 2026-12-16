"""Overnight resilience: error classification, reset parsing, waits, interrupts.

When a provider fails mid-run, :func:`classify_error` decides whether the
failure is a usage/rate window (wait for the reset instead of counting a
failure), a transient blip (exponential backoff, then count it), or a
permanent error (abort at once). :func:`parse_reset` reads the reset time
out of the error text; :func:`wait_until` sleeps to it with heartbeats.
:class:`InterruptHandler` turns a first SIGINT (or a STOP file) into a
graceful stop after the current iteration and a second SIGINT into a
force-stop that kills the provider process group. Real signals are never
sent here; tests call the handler directly.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..log import get_logger

logger = get_logger(__name__)

#: :func:`classify_error` outcomes.
USAGE_LIMIT = "usage_limit"
RETRYABLE = "retryable"
PERMANENT = "permanent"
UNKNOWN = "unknown"

#: Wait this long for a usage reset when the text names no reset time.
DEFAULT_USAGE_WAIT_S = 300.0
#: First retryable backoff step; doubles per consecutive retryable, capped.
RETRY_BASE_S = 2.0
RETRY_CAP_S = 120.0


_PERMANENT_RES = [
    re.compile(r"invalid\s*(api\s*)?key"),
    re.compile(r"unauthori[sz]ed"),
    re.compile(r"authentication\s+failed"),
    re.compile(r"incorrect\s+api\s+key"),
    re.compile(r"\b401\b"),
    re.compile(r"\b403\b"),
    re.compile(r"insufficient\s+(credit|funds|balance|quota)"),
    re.compile(r"\b(no|low|zero)\s+credit\b"),
    re.compile(r"\bbilling\b"),
    re.compile(r"account\s+(suspended|deactivated|disabled|deleted|expired)"),
]

_USAGE_RES = [
    re.compile(r"usage[\s_-]*limit"),
    re.compile(r"rate[\s_-]*limit"),
    re.compile(r"ratelimit"),
    re.compile(r"too\s+many\s+requests"),
    re.compile(r"\b429\b"),
    re.compile(r"resets?\s+at\b"),
    re.compile(r"\breset\s+at\b"),
    re.compile(r"try\s+again\s+(in|later)"),
    re.compile(r"retry[\s_-]*after"),
    re.compile(r"retry\s+in\b"),
    re.compile(r"\boverloaded\b"),
    re.compile(r"\bcapacity\b"),
    re.compile(r"5\s*-?\s*hour"),
    re.compile(r"\bthrottl"),
    re.compile(r"(?:hourly|daily)\s+limit"),
]

_RETRYABLE_RES = [
    re.compile(r"timed?\s*out|timeout"),
    re.compile(r"temporar\w*"),
    re.compile(r"\btry\s+again\b"),
    re.compile(r"\b50[0234]\b"),
    re.compile(r"bad\s+gateway"),
    re.compile(r"service\s+unavailable"),
    re.compile(r"gateway\s+timeout"),
    re.compile(r"internal\s+error"),
    re.compile(r"econn|eai_again|epipe|enotfound|enet"),
    re.compile(r"socket\s+(hang\s*up|closed|reset|timeout)"),
    re.compile(r"connection\s+(reset|refused|aborted|closed)"),
    re.compile(r"broken\s+pipe"),
    re.compile(r"fetch\s+failed"),
    re.compile(r"\bdns\b"),
    re.compile(r"network\s+(error|unreachable|failure)"),
]

_RESET_AFTER_RE = re.compile(r"retry[\s_-]*after\s*[:=]\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_RESET_DELTA_RE = re.compile(
    r"(?:retry(?:\s*-?\s*after)?|reset|resets|wait|try\s+again)\s+(?:in\s+)?"
    r"(\d+(?:\.\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b",
    re.IGNORECASE,
)
_RESET_CLOCK_AMPM_RE = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([AaPp])\.?\s*[Mm]\.?",
    re.IGNORECASE,
)
_RESET_CLOCK_24_RE = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2}):(\d{2})(?!\s*[AaPp])", re.IGNORECASE
)
_RESET_ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)\b")
_RESET_EPOCH_RE = re.compile(r"\b(1[0-9]{9}|[2-9][0-9]{9})\b")

_UNIT_S = {
    "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
    "m": 60.0, "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0,
    "h": 3600.0, "hr": 3600.0, "hrs": 3600.0, "hour": 3600.0, "hours": 3600.0,
}


def classify_error(
    text: Optional[str],
    *,
    status: Optional[int] = None,
    headers: Optional[Dict[str, Any]] = None,
) -> str:
    """Sort a provider failure into usage_limit / retryable / permanent / unknown.

    Permanent (bad key, no credit) wins over usage windows, which win over
    transient blips; anything else counts as an ordinary failure. ``status``
    is an HTTP-ish code when one is known; ``headers`` may carry values
    like a Retry-After line.
    """
    haystack = " ".join(
        [str(text or "")]
        + [f"{key} {value}" for key, value in (headers or {}).items()]
        + ([str(status)] if status is not None else [])
    ).lower()
    if any(rx.search(haystack) for rx in _PERMANENT_RES):
        return PERMANENT
    if status == 429 or any(rx.search(haystack) for rx in _USAGE_RES):
        return USAGE_LIMIT
    if any(rx.search(haystack) for rx in _RETRYABLE_RES):
        return RETRYABLE
    return UNKNOWN


def _next_clock_time(hour: int, minute: int, now: float) -> float:
    """Next local occurrence of ``hour:minute`` strictly after ``now``."""
    current = datetime.fromtimestamp(now).astimezone()
    candidate = current.replace(hour=hour % 24, minute=minute, second=0, microsecond=0)
    if candidate.timestamp() <= now:
        candidate = candidate + timedelta(days=1)
    return candidate.timestamp()


def parse_reset(text: Optional[str], now: float) -> Optional[float]:
    """Read a reset moment out of provider error text, as epoch seconds.

    Tries, in order: an explicit Retry-After, a relative delta ("retry in
    90 seconds"), a clock time ("resets at 7:00 PM", next occurrence), an
    ISO datetime, then a bare epoch. ``None`` when nothing parses.
    """
    if not text:
        return None
    match = _RESET_AFTER_RE.search(text)
    if match:
        return now + float(match.group(1))
    match = _RESET_DELTA_RE.search(text)
    if match:
        return now + float(match.group(1)) * _UNIT_S[match.group(2).lower()]
    match = _RESET_CLOCK_AMPM_RE.search(text)
    if match:
        hour = int(match.group(1)) % 12
        if match.group(3).upper() == "P":
            hour += 12
        return _next_clock_time(hour, int(match.group(2) or 0), now)
    match = _RESET_CLOCK_24_RE.search(text)
    if match:
        return _next_clock_time(int(match.group(1)), int(match.group(2)), now)
    match = _RESET_ISO_RE.search(text)
    if match:
        try:
            return datetime.fromisoformat(match.group(1).replace(" ", "T")).timestamp()
        except ValueError:
            pass
    match = _RESET_EPOCH_RE.search(text)
    if match:
        return float(match.group(1))
    return None


def wait_until(
    target: float,
    *,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    heartbeat: Optional[Callable[[float, float], None]] = None,
    heartbeat_every: float = 60.0,
    stop: Optional[Callable[[], bool]] = None,
) -> bool:
    """Sleep until ``now() >= target`` with periodic heartbeats.

    Sleeps in chunks so a heartbeat fires at least every
    ``heartbeat_every`` seconds. Returns True on reaching the target,
    False when ``stop()`` fires first.
    """
    heartbeat = heartbeat or (lambda _elapsed, _remaining: None)
    begin = now()
    while True:
        remaining = target - now()
        if remaining <= 0:
            return True
        if stop is not None and stop():
            return False
        sleep(min(remaining, heartbeat_every))
        heartbeat(now() - begin, target - now())


class OvernightForceStop(Exception):
    """A second interrupt demands the run stop at once."""


class InterruptHandler:
    """First SIGINT (or a STOP file) stops gracefully; second force-stops.

    Call :meth:`handle_sigint` directly in tests — no real signal is ever
    sent here. Production installs it as the SIGINT handler for the run.

    Limitation: once a provider session leader exits and is reaped, group
    liveness is checked by numeric session/group ID; PID wraparound reuse
    of that ID after the group empties is an accepted limitation.
    """

    def __init__(
        self,
        *,
        kill_pg: Optional[Callable[[int], None]] = None,
        pgid_alive: Optional[Callable[[int], bool]] = None,
        stop_file: Optional[Path | str] = None,
    ) -> None:
        self.interrupts = 0
        self.graceful = False
        self._force = False
        self._pgids: List[int] = []
        self._pgid_procs: Dict[int, Any] = {}
        # The watcher thread prunes and kills while the main thread notes and forgets; one lock
        # keeps those compound sequences from interleaving (M1, review of 6dc356282f32).
        self._lock = threading.RLock()
        self._kill_pg = kill_pg or self._default_kill_pg
        self._pgid_alive = pgid_alive or self._default_pgid_alive
        self.stop_file = Path(stop_file) if stop_file is not None else None
        self._watch_stop: Optional[threading.Event] = None
        self._watch_thread: Optional[threading.Thread] = None

    @staticmethod
    def _default_kill_pg(pgid: int) -> None:
        with contextlib.suppress(OSError, ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)

    @staticmethod
    def _default_pgid_alive(pgid: int) -> bool:
        """True when at least one live non-zombie process belongs to session/group ``pgid``."""
        proc_root = Path("/proc")
        if proc_root.is_dir():
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat = (entry / "stat").read_text(encoding="ascii", errors="replace")
                except OSError:
                    continue
                rparen = stat.rfind(")")
                if rparen < 0:
                    continue
                fields = stat[rparen + 2 :].split()
                if len(fields) >= 4 and fields[0] != "Z":
                    try:
                        if int(fields[2]) == pgid and int(fields[3]) == pgid:
                            return True
                    except ValueError:
                        continue
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return True

    def note_pgid(self, pgid: int, proc: Any = None) -> None:
        """Remember a provider process group (and optional Popen handle) to kill on force-stop."""
        with self._lock:
            if pgid not in self._pgids:
                self._pgids.append(pgid)
            if proc is not None:
                self._pgid_procs[pgid] = proc

    def forget_pgid(self, pgid: int) -> None:
        """Drop a group only once no live members remain in that session/group."""
        with self._lock:
            if self._pgid_alive(pgid):
                return
            if pgid in self._pgids:
                self._pgids.remove(pgid)
            self._pgid_procs.pop(pgid, None)

    def _prune_exited_pgids(self) -> None:
        """Drop any tracked process whose leader exited and whose session/group is now empty."""
        with self._lock:
            for pgid, proc in list(self._pgid_procs.items()):
                try:
                    if proc.poll() is not None and not self._pgid_alive(pgid):
                        if pgid in self._pgids:
                            self._pgids.remove(pgid)
                        self._pgid_procs.pop(pgid, None)
                except Exception:
                    continue

    @property
    def force_requested(self) -> bool:
        return self._force

    def handle_sigint(self, signum: Any = None, frame: Any = None) -> str:
        """Record one interrupt; raise on the second."""
        del signum, frame
        self.interrupts += 1
        if self.interrupts == 1:
            self.graceful = True
            logger.info("overnight: interrupt received; finishing the current iteration")
            return "graceful"
        self._force_kill()
        raise OvernightForceStop("second interrupt; force-stopped")

    def _force_kill(self) -> None:
        """Mark the run force-stopped and kill every tracked provider group."""
        with self._lock:
            self._force = True
            self._prune_exited_pgids()
            for pgid in list(self._pgids):
                try:
                    self._kill_pg(pgid)
                except Exception as exc:  # keep killing the rest; run still ends
                    logger.warning("overnight: force-stop kill of pgid %d failed: %s", pgid, exc)

    def start_watching(self) -> None:
        """Watch the STOP file during a run; a force marker kills the in-flight provider.

        ``poll`` is checked between iterations, so a provider blocked mid-iteration would
        otherwise run on after a force request. This daemon thread closes that gap.
        """
        if self._watch_thread is not None:
            return
        stop = threading.Event()
        self._watch_stop = stop
        self._watch_thread = threading.Thread(target=self._watch, args=(stop,), daemon=True)
        self._watch_thread.start()

    def stop_watching(self) -> None:
        """Stop the force monitor; safe to call when it was never started."""
        stop = self._watch_stop
        thread = self._watch_thread
        self._watch_stop = None
        self._watch_thread = None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout=2)

    def _watch(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if self.poll() == "force":
                # Keep watching after the kill: a provider spawned after a marker that arrived
                # before any group was noted must still be stopped (M2, review of 6dc356282f32).
                self._force_kill()
            stop.wait(0.5)

    def _read_stop_file(self) -> Optional[str]:
        if self.stop_file is None:
            return None
        try:
            if self.stop_file.exists():
                marker = self.stop_file.read_text(encoding="utf-8").strip().lower()
                return "force" if marker.startswith("force") else "graceful"
        except OSError as exc:
            logger.warning("overnight: cannot read STOP file: %s", exc)
        return None

    def poll(self) -> Optional[str]:
        """'force' / 'graceful' / None from flags and the STOP file."""
        self._prune_exited_pgids()
        if self._force:
            return "force"
        file_stop = self._read_stop_file()
        if file_stop == "force":
            return "force"
        if self.graceful:
            return "graceful"
        return file_stop

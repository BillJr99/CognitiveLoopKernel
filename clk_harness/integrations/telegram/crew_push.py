"""Push crew wake notices to subscribed private chats.

A notice goes only to the private chat of an allowed user. Such a chat has the
user's own ID, so group IDs (negative) never pass the allowlist. Subscription,
workspace and mode are checked again before every send.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple
from urllib.parse import urlsplit

from ...config import Paths
from ...orchestration.crew.digest import Mode, get_mode
from .formatters import TELEGRAM_MAX, chunk, redact_token, safe_error

log = logging.getLogger("clk.telegram")

POLL_S = 2.0
BACKOFF_MAX_S = 300.0
#: Receipts kept per chat for notices that have already left the queue.
SEEN_PER_CHAT = 2_000
#: Notices that /quiet holds back. Every other kind is urgent.
ROUTINE_KINDS = frozenset({"done", "stale"})
#: Progress of a rejected notice whose replacement has not gone out yet.
REPLACEMENT_DUE = -1
REPLACEMENT = "A crew notice could not be shown."


def workspace_root(workspace: Optional[str]) -> Optional[Path]:
    """The project root for a workspace id, when it exists on this host."""
    if not workspace:
        return None
    root = Path(os.environ.get("CLK_WORKSPACES_DIR", "/workspaces")) / workspace
    return root if root.is_dir() else None


def api_is_local(client: Any) -> bool:
    """True when the configured API runs on this computer.

    Crew state is read from local files, so with a remote API it would be the
    wrong computer's crew.
    """
    url = getattr(client, "base_url", None)
    if not url:
        return True
    host = (urlsplit(str(url)).hostname or "").lower()
    if host in ("localhost", socket.gethostname().lower()):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def note_rate_limit(state: Any, exc: Exception, now: float) -> bool:
    """Record Telegram's wait time on the state every sender shares.

    True when ``exc`` is a rate limit.
    """
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is None:
        return False
    total = getattr(retry_after, "total_seconds", None)
    seconds = float(total() if total else retry_after)
    state.rate_limited_until = max(state.rate_limited_until, now + seconds)
    return True


def _kind(item: Dict[str, Any]) -> str:
    return str(item.get("kind") or item.get("classification") or "wake")


def format_wake(item: Dict[str, Any]) -> str:
    """One wake-queue event as a short chat message."""
    task = str(item.get("task_id") or item.get("task") or "?")
    message = str(item.get("message") or "")
    head = f"Crew {_kind(item)}: {task}"
    return f"{head}\n{message}" if message else head


def _json_dict(line: bytes) -> Dict[str, Any]:
    """One JSON object per line; anything unreadable is an empty dict."""
    try:
        item = json.loads(line.decode("utf-8"))
    except ValueError:  # includes UnicodeDecodeError
        return {}
    return item if isinstance(item, dict) else {}


class Workspace:
    """One workspace's wake queue, read incrementally, and its receipts."""

    def __init__(self, root: Path) -> None:
        self.root = root
        crew = root / ".clk" / "state" / "crew"
        self.queue = crew / "wake_queue.jsonl"
        self.receipts = crew / "wake_seen.jsonl"
        #: Queued events that some chat may still need, oldest first.
        self.events: Dict[str, Dict[str, Any]] = {}
        #: Ids of every event now in the queue, released ones included.
        self.queued: Set[str] = set()
        #: Delivered event ids per chat, oldest first.
        self.seen: Dict[int, Dict[str, None]] = {}
        #: (chat, event id) -> next part to send, or REPLACEMENT_DUE.
        self.progress: Dict[Tuple[int, str], int] = {}
        self._offset = 0
        self._last = b""  # the last line read, to notice a rewritten queue
        self._loaded = False

    def read(self, chats: Iterable[int] = ()) -> None:
        """Take in what is new in the queue; start over if it was rewritten.

        A chat in ``chats`` that still needs a released event, such as a new
        subscriber, has the whole queue read again.
        """
        if not self._loaded:
            self._load_receipts()
        self._read_new()
        released = self.queued - self.events.keys()
        if any(released - self.seen.get(chat, {}).keys() for chat in chats):
            self._reset()
            self._read_new()

    def _read_new(self) -> None:
        try:
            with self.queue.open("rb") as handle:
                handle.seek(self._offset - len(self._last))
                if handle.read(len(self._last)) != self._last:
                    handle.seek(0)
                    self._reset()
                data = handle.read()
        except FileNotFoundError:
            self._reset()
            return
        data = data[: data.rfind(b"\n") + 1]  # leave a half-written line for later
        if not data:
            return
        lines = data.splitlines(keepends=True)
        self._offset += len(data)
        self._last = lines[-1]
        for line in lines:
            item = _json_dict(line)
            event_id = str(item.get("id") or item.get("event_id") or "")
            if event_id:
                self.events[event_id] = item
                self.queued.add(event_id)

    def _reset(self) -> None:
        self.events, self.queued, self._offset, self._last = {}, set(), 0, b""

    def release(self, chats: Iterable[int]) -> None:
        """Forget the content of events that every one of ``chats`` has seen."""
        seen = [self.seen.get(chat, {}) for chat in chats]
        for event_id in list(self.events):
            if all(event_id in ids for ids in seen):
                del self.events[event_id]

    def _load_receipts(self) -> None:
        try:
            data = self.receipts.read_bytes()
        except FileNotFoundError:
            data = b""
        for line in data.splitlines():
            item = _json_dict(line)
            chat, event_id = item.get("chat"), item.get("id")
            if not (isinstance(chat, int) and isinstance(event_id, str) and event_id):
                continue
            if isinstance(item.get("next"), int):
                self.progress[(chat, event_id)] = item["next"]
            else:
                self.seen.setdefault(chat, {})[event_id] = None
                self.progress.pop((chat, event_id), None)
        self._loaded = True

    def record(self, chat_id: int, event_id: str) -> None:
        """Remember one delivered event; a failed write only risks a repeat."""
        self.seen.setdefault(chat_id, {})[event_id] = None
        self.progress.pop((chat_id, event_id), None)
        self._append({"chat": chat_id, "id": event_id})

    def record_progress(self, chat_id: int, event_id: str, next_part: int) -> None:
        """Remember how far a notice got, so a restart does not repeat it."""
        self.progress[(chat_id, event_id)] = next_part
        self._append({"chat": chat_id, "id": event_id, "next": next_part})

    def _append(self, receipt: Dict[str, Any]) -> None:
        try:
            with self.receipts.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(receipt) + "\n")
        except OSError as exc:
            log.warning("crew receipt write failed for %s: %s", self.root, safe_error(exc))

    def compact(self) -> None:
        """Drop old receipts, never one whose event is still queued."""
        dropped = False
        for ids in self.seen.values():
            gone = [event_id for event_id in ids if event_id not in self.queued]
            for event_id in gone[:-SEEN_PER_CHAT]:
                del ids[event_id]
                dropped = True
        if not dropped:
            return
        self.progress = {key: n for key, n in self.progress.items() if key[1] in self.queued}
        receipts: list = [
            {"chat": chat, "id": event_id} for chat, ids in self.seen.items() for event_id in ids
        ]
        receipts += [
            {"chat": chat, "id": event_id, "next": n}
            for (chat, event_id), n in self.progress.items()
        ]
        tmp = self.receipts.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r) + "\n" for r in receipts), encoding="utf-8")
        os.replace(tmp, self.receipts)


def _is_rejected(exc: Exception) -> bool:
    """True when Telegram refuses this message's content, so it never goes through."""
    return type(exc).__name__ == "BadRequest" and not _is_definite(exc)


def _plain(text: str) -> str:
    """The text without control characters, for one more try."""
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def _is_definite(exc: Exception) -> bool:
    """True when this recipient can never receive: blocked, or no such chat.

    Matched by class name because python-telegram-bot is optional.
    """
    name = type(exc).__name__
    return name == "Forbidden" or (name == "BadRequest" and "chat not found" in str(exc).lower())


class CrewPusher:
    """Sends each subscribed chat the wake notices of its workspace while afk."""

    def __init__(self, state: Any, bot: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.state = state
        self.bot = bot
        self.clock = clock
        self.workspaces: Dict[Path, Workspace] = {}
        self._backoff: Dict[int, Tuple[float, float]] = {}  # chat -> (until, delay)

    async def run(self) -> None:
        while True:
            try:
                await self.poll()
            except Exception as exc:  # a bad workspace id must not end the task
                log.warning("crew push poll failed: %s", safe_error(exc))
            await asyncio.sleep(POLL_S)

    def _mode(self, chat_id: int, root: Path) -> Optional[Mode]:
        """The workspace mode if this chat may be sent its notices now."""
        state = self.state
        if chat_id not in state.subscribers or chat_id not in state.allowlist:
            return None
        if not api_is_local(state.client) or workspace_root(state.workspace_for(chat_id)) != root:
            return None
        mode = get_mode(Paths(root=root))
        return mode if mode.afk else None

    async def poll(self) -> None:
        """One pass: each workspace is read once, however many chats share it."""
        targets: Dict[Path, list] = {}
        for chat_id in sorted(self.state.subscribers):
            try:
                root = workspace_root(self.state.workspace_for(chat_id))
                if root is not None and self._mode(chat_id, root):
                    targets.setdefault(root, []).append(chat_id)
            except Exception as exc:  # one bad workspace must not stop the rest
                log.warning("crew push for chat %s failed: %s", chat_id, safe_error(exc))
        for root, chats in targets.items():
            try:
                workspace = self.workspaces.setdefault(root, Workspace(root))
                await asyncio.to_thread(workspace.read, chats)
                for chat_id in chats:
                    await self._deliver(chat_id, workspace)
                workspace.release(chats)
                await asyncio.to_thread(workspace.compact)
            except Exception as exc:  # one bad workspace must not stop the rest
                log.warning("crew push for %s failed: %s", root, safe_error(exc))

    async def _deliver(self, chat_id: int, workspace: Workspace) -> None:
        until = max(self.state.rate_limited_until, self._backoff.get(chat_id, (0.0, 0.0))[0])
        if self.clock() < until:
            return
        for event_id, item in list(workspace.events.items()):
            if event_id in workspace.seen.get(chat_id, ()):
                continue
            parts = chunk(redact_token(format_wake(item), self.state.token), TELEGRAM_MAX)
            done = workspace.progress.get((chat_id, event_id), 0)
            result = "sent"
            if done != REPLACEMENT_DUE:
                for index in range(done, len(parts)):
                    result = await self._send(chat_id, workspace.root, item, parts[index])
                    if result != "sent":
                        break
                    if index + 1 < len(parts):
                        await asyncio.to_thread(
                            workspace.record_progress, chat_id, event_id, index + 1
                        )
                if result == "rejected":
                    log.warning("crew notice to %s dropped: BadRequest", chat_id)
                    done = REPLACEMENT_DUE
                    await asyncio.to_thread(workspace.record_progress, chat_id, event_id, done)
            if done == REPLACEMENT_DUE:
                # Seen only once this has gone out (or is itself rejected).
                result = await self._send(chat_id, workspace.root, item, REPLACEMENT)
            if result == "stop":
                return
            if result != "held":
                await asyncio.to_thread(workspace.record, chat_id, event_id)

    async def _send(self, chat_id: int, root: Path, item: Dict[str, Any], text: str) -> str:
        """Send one message: "sent", "held" (quiet), "rejected" or "stop".

        A rejected message gets one more try as plain text.
        """
        for attempt in (text, _plain(text)):
            mode = self._mode(chat_id, root)
            if mode is None or self.clock() < self.state.rate_limited_until:
                return "stop"
            if mode.quiet and _kind(item).lower() in ROUTINE_KINDS:
                return "held"  # until quiet is off
            try:
                await self.bot.send_message(chat_id=chat_id, text=attempt)
            except Exception as exc:
                if _is_rejected(exc):
                    continue
                self._failed(chat_id, exc)
                return "stop"
            self._backoff.pop(chat_id, None)
            return "sent"
        return "rejected"

    def _failed(self, chat_id: int, exc: Exception) -> None:
        """Back off, or turn the chat off. The notice stays unseen."""
        log.warning("crew notice to %s failed: %s", chat_id, safe_error(exc))
        if note_rate_limit(self.state, exc, self.clock()):
            return
        if _is_definite(exc):
            self.state.subscribers.discard(chat_id)
            log.warning("chat %s cannot be reached; unsubscribed until it subscribes again", chat_id)
        else:
            delay = min(self._backoff.get(chat_id, (0.0, 0.0))[1] * 2 or POLL_S, BACKOFF_MAX_S)
            self._backoff[chat_id] = (self.clock() + delay, delay)

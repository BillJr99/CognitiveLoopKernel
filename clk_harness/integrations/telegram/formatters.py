"""Message formatting helpers for the Telegram bot.

Telegram caps a single text message at 4096 characters. Long output is
chunked into multiple sends. A token-redaction helper guards against
accidentally echoing the bot's HTTP API token into chat (Telegram tokens
look like ``\\d+:[A-Za-z0-9_-]{30,}``).
"""

from __future__ import annotations

import re
from typing import Any, Iterable, List, Mapping, Optional

from ...orchestration.crew.digest import Bearings

TELEGRAM_MAX = 4096
_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")


def redact_token(text: str, token: Optional[str] = None) -> str:
    """Replace Telegram bot tokens in ``text`` with ``[REDACTED]``."""
    out = _TOKEN_RE.sub("[REDACTED]", text)
    if token:
        out = out.replace(token, "[REDACTED]")
    return out


def chunk(text: str, limit: int = TELEGRAM_MAX) -> List[str]:
    """Split ``text`` into messages no larger than ``limit`` chars.

    Prefers line boundaries; falls back to hard-slicing if any single line
    exceeds the limit.
    """
    if len(text) <= limit:
        return [text]
    parts: List[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            # Flush current, then hard-slice the over-long line.
            if current:
                parts.append(current)
                current = ""
            for i in range(0, len(line), limit):
                parts.append(line[i : i + limit])
            continue
        if len(current) + len(line) > limit:
            parts.append(current)
            current = line
        else:
            current += line
    if current:
        parts.append(current)
    return parts


def code_block(text: str, lang: str = "") -> str:
    """Wrap ``text`` in a Markdown code fence for monospace display."""
    return f"```{lang}\n{text}\n```"


def tail(lines: Iterable[str], n: int) -> List[str]:
    """Return the last ``n`` lines from an iterable."""
    buf: List[str] = []
    for line in lines:
        buf.append(line)
        if len(buf) > n:
            buf.pop(0)
    return buf


def safe_error(exc: BaseException) -> str:
    """The type and HTTP status of an error, for logs.

    Never the message: a transport error can hold the request URL, and a
    Telegram URL holds the bot token.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    name = type(exc).__name__
    return f"{name} status={status}" if status else name


def format_bearings(bearings: Bearings, *, token: Optional[str] = None) -> str:
    """Format a crew bearings digest for Telegram chat.

    The four sections Fleet, Needs you, Recently done and Next, one task per
    line.
    """
    lines = ["Crew bearings", ""]
    lines.append("Fleet:")
    for entry in bearings.fleet:
        lines.append(
            f"- {entry['id']} {entry['title']} "
            f"[{entry['shape']}/{entry['status']}] "
            f"backend={entry['backend']} branch={entry['branch']}"
        )
    lines.append("")
    lines.append("Needs you:")
    for entry in bearings.needs_you:
        lines.append(f"- {entry['id']}: {entry['reason']}")
    lines.append("")
    lines.append("Recently done:")
    for entry in bearings.recently_done:
        lines.append(f"- {entry['id']}: {entry['summary']} ({entry['at']})")
    lines.append("")
    lines.append("Next:")
    for entry in bearings.next:
        lines.append(f"- {entry['id']}: {entry['title']}")
    return redact_token("\n".join(lines), token)


def format_overnight_summary(
    end_state: Mapping[str, Any],
    *,
    run_name: str = "nightly",
    token: Optional[str] = None,
) -> str:
    """Format an overnight run's ``end-state.json`` dict for Telegram chat."""
    status = str(end_state.get("status") or "unknown")
    reason = str(end_state.get("reason") or "")
    branch = str(end_state.get("branch") or "n/a")
    iterations = end_state.get("iterations", 0)
    tokens = end_state.get("tokens", 0)
    elapsed_s = end_state.get("elapsed_s", 0.0)
    last_sha = str(end_state.get("last_sha") or "n/a")
    lines = [
        f"Overnight run `{run_name}`: {status}",
        f"Reason: {reason}" if reason else "",
        f"Branch: `{branch}` (HEAD `{last_sha}`)",
        f"Iterations: {iterations} | Tokens: {tokens} | Elapsed: {elapsed_s:.1f}s",
    ]
    return redact_token("\n".join(line for line in lines if line), token)

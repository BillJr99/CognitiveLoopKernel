"""Done/blocked marker protocol for crewmates.

A crewmate reports by writing small files under ``.clk/state/crew/<id>/``,
never by screen scraping: ``DONE`` when finished, ``BLOCKED`` with a reason
when stuck, ``NEEDS_DECISION`` (first line = reason, rest = detail) when it
needs a call from the operator, plus ``HEARTBEAT`` touched while it is alive.
The reader returns the newest marker and folds it into ``status.log``.

Pure files: no processes, no network, no model calls.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ...config import Paths
from ...log import get_logger
from .state import STATUS_LOG, CrewTask, append_status, task_dir

logger = get_logger(__name__)

#: The report files a crewmate may write.
MARKER_NAMES = ("DONE", "BLOCKED", "NEEDS_DECISION")

#: The liveness file a crewmate touches while it runs.
HEARTBEAT = "HEARTBEAT"

#: Ties on modification time break toward completion first.
_PRIORITY = ("DONE", "BLOCKED", "NEEDS_DECISION")


@dataclass
class MarkerRead:
    """The newest marker file found for a task."""

    name: str
    reason: str = ""
    detail: str = ""


def _check_name(name: str) -> str:
    if name not in (*MARKER_NAMES, HEARTBEAT):
        raise ValueError(f"unknown crew marker: {name!r}")
    return name


def _marker_path(paths: Paths, task_id: str, name: str) -> Path:
    return task_dir(paths, task_id) / _check_name(name)


def write_marker(paths: Paths, task_id: str, marker: str, text: str = "") -> Path:
    """Write a marker file atomically (temp file plus rename)."""
    if marker not in MARKER_NAMES:
        raise ValueError(f"unknown crew marker: {marker!r}")
    directory = task_dir(paths, task_id)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / marker
    tmp = directory / f".{marker}.{os.getpid()}.tmp"
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    logger.debug("crew: %s wrote %s", task_id, marker)
    return target


def touch(paths: Paths, task_id: str, name: str) -> Path:
    """Create or refresh the timestamp of a marker file."""
    path = _marker_path(paths, task_id, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    logger.debug("crew: %s touched %s", task_id, name)
    return path


def heartbeat(paths: Paths, task_id: str) -> Path:
    """Mark the crewmate alive: touch its ``HEARTBEAT`` file."""
    return touch(paths, task_id, HEARTBEAT)


def _present(paths: Paths, task_id: str) -> List[Tuple[str, float]]:
    directory = task_dir(paths, task_id)
    found: List[Tuple[str, float]] = []
    for name in MARKER_NAMES:
        path = directory / name
        try:
            found.append((name, path.stat().st_mtime_ns))
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("crew: cannot stat %s: %s", path, exc)
    return found


def _read_text(path: Path) -> Tuple[str, str]:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("crew: cannot read %s: %s", path, exc)
        return "", ""
    lines = content.splitlines()
    if not lines:
        return "", ""
    return lines[0], "\n".join(lines[1:])


_MARKER_LINE_RE = re.compile(r"^[A-Z][A-Z_]*$")


def _latest_entry(paths: Paths, task_id: str) -> Optional[Tuple[str, str]]:
    """The newest ``(status, note)`` in ``status.log``; ``None`` when empty."""
    path = task_dir(paths, task_id) / STATUS_LOG
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("crew: cannot read %s: %s", path, exc)
        return None
    for line in reversed(content.splitlines()):
        # Split on the two literal space delimiters append_status writes
        # (``<ts> <MARKER>[ <note>]``), so a note's own leading spaces
        # survive the round trip and dedup keeps working for them.
        _, sep, rest = line.partition(" ")
        if not sep:
            continue
        marker, sep2, note = rest.partition(" ")
        if _MARKER_LINE_RE.match(marker):
            return marker, note if sep2 else ""
    return None


def read_marker(paths: Paths, task_id: str) -> Optional[MarkerRead]:
    """Return the newest marker file and fold it into ``status.log``.

    Newest wins by modification time; exact ties break toward completion
    (``DONE``, then ``BLOCKED``, then ``NEEDS_DECISION``). A repeated poll
    of an unchanged marker appends nothing. ``None`` when the task has no
    marker file yet.
    """
    present = _present(paths, task_id)
    if not present:
        return None
    order: Dict[str, int] = {name: rank for rank, name in enumerate(_PRIORITY)}
    name = sorted(present, key=lambda item: (item[1], -order[item[0]]), reverse=True)[0][0]
    reason, detail = _read_text(task_dir(paths, task_id) / name)
    note = reason if not detail else f"{reason}\n{detail}"
    flat = note.replace("\r", " ").replace("\n", " ")
    if _latest_entry(paths, task_id) != (name, flat):
        append_status(paths, task_id, name, note)
    logger.info("crew: %s reports %s: %s", task_id, name, reason)
    return MarkerRead(name=name, reason=reason, detail=detail)


def instructions_text(task: CrewTask) -> str:
    """The exact paragraph briefs give a crewmate about how to report."""
    return (
        "Report by writing small files, never by screen scraping. "
        f"Your crew folder is .clk/state/crew/{task.id}/: "
        "write DONE with a one-line summary when the work is finished, "
        "write BLOCKED with the reason on its first line when you are stuck, "
        "write NEEDS_DECISION with the reason on the first line and the detail "
        "on the following lines when you need a call from the operator, "
        "and touch HEARTBEAT every few minutes while you run so the reader "
        "knows you are alive. The reader takes the newest of DONE, BLOCKED, "
        "and NEEDS_DECISION and appends it to status.log."
    )

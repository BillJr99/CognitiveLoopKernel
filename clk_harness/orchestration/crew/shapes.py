"""Task shapes for crew work: ship (full actions) vs scout (read-only).

A scout investigates without touching the tree: its prompt forbids mutating
ACTION blocks (refused by ``apply_actions`` with ``read_only=True``), and
its text answer is saved to ``report.md`` with a Decisions inventory section.
Ship tasks keep full actions and are unchanged by this module.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

from ...config import Paths
from ...log import get_logger
from .state import task_dir

logger = get_logger(__name__)

#: Task shapes with different action rights (``state.SHAPES`` also tracks
#: ``overnight`` as a registered shape for overnight crew runs).
SHAPES = ("ship", "scout", "overnight")

#: Refusing every file or shell mutation for these shapes.
READ_ONLY_SHAPES = ("scout",)

#: Overnight runs report through end-state markers, not scout reports.
OVERNIGHT_SHAPES = ("overnight",)

#: The report file a scout's answer is saved to.
REPORT_FILE = "report.md"

_DECISIONS_HEAD_RE = re.compile(r"(?m)^##\s+Decisions\s*$")
_SECTION_HEAD_RE = re.compile(r"(?m)^##\s+\S")


def scout_preamble() -> str:
    """The read-only instruction block prepended to a scout's prompt."""
    return (
        "You are a SCOUT on a read-only investigation: look, do not touch. "
        "Emit no ACTION: write, ACTION: edit, ACTION: append, ACTION: delete, "
        "or ACTION: run blocks — the harness rejects every mutating action "
        "for a read-only scout, so proposing one only wastes the turn. "
        "Read files, run no commands, change nothing. End your answer with "
        "a '## Decisions' section listing each decision, recommendation, "
        "or open question as a bullet."
    )


def parse_decisions(text: str) -> List[str]:
    """The bullets under the first ``## Decisions`` heading, if any."""
    match = _DECISIONS_HEAD_RE.search(text)
    if not match:
        return []
    rest = text[match.end():]
    end = _SECTION_HEAD_RE.search(rest)
    body = rest[: end.start()] if end else rest
    decisions: List[str] = []
    for line in body.splitlines():
        bullet = re.match(r"^(?:[-*]|\d+[.)])\s+(.*\S)\s*$", line.strip())
        if bullet:
            decisions.append(bullet.group(1))
    return decisions


def _without_decisions(text: str) -> str:
    """``text`` minus its first Decisions section (rebuilt canonically)."""
    match = _DECISIONS_HEAD_RE.search(text)
    if not match:
        return text
    rest = text[match.end():]
    end = _SECTION_HEAD_RE.search(rest)
    tail = rest[end.start():] if end else ""
    return text[: match.start()] + tail


def save_report(paths: Paths, task_id: str, text: str) -> Path:
    """Save a scout's answer as ``report.md`` with a Decisions inventory."""
    directory = task_dir(paths, task_id)
    directory.mkdir(parents=True, exist_ok=True)
    decisions = parse_decisions(text)
    body = _without_decisions(text).rstrip("\n")
    inventory = "\n".join(f"- {item}" for item in decisions) if decisions else "(none recorded)"
    path = directory / REPORT_FILE
    path.write_text(f"{body}\n\n## Decisions\n{inventory}\n", encoding="utf-8")
    logger.info("crew: %s scout report saved (%d decisions)", task_id, len(decisions))
    return path

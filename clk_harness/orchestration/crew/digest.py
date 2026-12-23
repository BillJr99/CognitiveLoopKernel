"""Pure digest logic for ``/ahoy``, ``/bearings``, ``/quiet`` and ``/afk``.

``bearings`` folds the crew registry into the four sections the operator
asks for — Fleet, Needs you, Recently done, Next — as both text and JSON.
``ahoy`` recaps the activity stream since the operator's last real message
and appends the open decisions ordered by impact (blocked, then
needs-decision, then a scout's open questions). ``quiet`` and ``afk`` are
two flags in ``.clk/state/crew/mode.json``: quiet suppresses routine wakes
from the chat, afk routes escalations to Telegram/log and lets the watcher
auto-ack benign events.

Everything here is pure file reads and one small JSON write for the mode:
no processes, no network, no model calls, no git.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ...config import Paths, load_json, save_json
from ...log import get_logger
from .shapes import parse_decisions
from .state import (
    MARK_DEAD,
    STATUS_DEAD,
    STATUS_LOG,
    STATUS_OPEN,
    CrewTask,
    crew_dir,
    crew_file_lock,
    fold_status,
    list_tasks,
    task_dir,
)

logger = get_logger(__name__)

#: The crew mode file: ``.clk/state/crew/mode.json``.
MODE_FILE = "mode.json"

#: The scout report file its open questions are read from.
REPORT_FILE = "report.md"

#: The four bearings sections, in order.
SECTION_FLEET = "Fleet"
SECTION_NEEDS_YOU = "Needs you"
SECTION_RECENTLY_DONE = "Recently done"
SECTION_NEXT = "Next"

#: Impact ranks for open decisions: blocked first, then needs-decision,
#: then a scout's open questions.
IMPACT_BLOCKED = "blocked"
IMPACT_NEEDS_DECISION = "needs-decision"
IMPACT_SCOUT = "scout"
_IMPACT_ORDER = {IMPACT_BLOCKED: 0, IMPACT_NEEDS_DECISION: 1, IMPACT_SCOUT: 2}

#: How many entries the Recently done and Next sections list.
_SECTION_LIMIT = 5

#: ``<iso timestamp> <MARKER> [text]`` — the shape ``append_status`` writes.
_LINE_RE = re.compile(r"^(?P<ts>\S+)\s+(?P<marker>[A-Z][A-Z_]*)(?:\s+(?P<text>.*))?$")

Clock = Callable[[], str]


# ---------------------------------------------------------------------------
# quiet / afk
# ---------------------------------------------------------------------------


@dataclass
class Mode:
    """The crew chat mode: quiet and afk flags."""

    quiet: bool = False
    afk: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"quiet": self.quiet, "afk": self.afk}

    @classmethod
    def from_dict(cls, raw: Any) -> "Mode":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            quiet=bool(raw.get("quiet", False)),
            afk=bool(raw.get("afk", False)),
        )


def mode_path(paths: Paths) -> Path:
    """The crew mode file: ``.clk/state/crew/mode.json``."""
    return crew_dir(paths) / MODE_FILE


def get_mode(paths: Paths) -> Mode:
    """Read the crew mode; missing or corrupt file means both flags off."""
    return Mode.from_dict(load_json(mode_path(paths), default={}))


def set_mode(
    paths: Paths,
    *,
    quiet: Optional[bool] = None,
    afk: Optional[bool] = None,
) -> Mode:
    """Persist quiet/afk. Only the flags given change; the rest are kept."""
    with crew_file_lock(mode_path(paths).with_suffix(".lock")):
        mode = get_mode(paths)
        if quiet is not None:
            mode.quiet = bool(quiet)
        if afk is not None:
            mode.afk = bool(afk)
        save_json(mode_path(paths), mode.to_dict(), backup=False)
    logger.info("crew: mode quiet=%s afk=%s", mode.quiet, mode.afk)
    return mode


# ---------------------------------------------------------------------------
# bearings
# ---------------------------------------------------------------------------


@dataclass
class Bearings:
    """The four bearings sections as structured data plus their text."""

    fleet: List[Dict[str, Any]]
    needs_you: List[Dict[str, Any]]
    recently_done: List[Dict[str, Any]]
    next: List[Dict[str, Any]]
    text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fleet": self.fleet,
            "needs_you": self.needs_you,
            "recently_done": self.recently_done,
            "next": self.next,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)


def _last_status(paths: Paths, task_id: str) -> Dict[str, str]:
    """The newest ``status.log`` line as ``{ts, marker, text}``, or blanks."""
    path = task_dir(paths, task_id) / STATUS_LOG
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {"ts": "", "marker": "", "text": ""}
    for line in reversed(lines):
        match = _LINE_RE.match(line.strip())
        if match:
            return match.groupdict()
    return {"ts": "", "marker": "", "text": ""}


def _is_dead(status: str, task: CrewTask) -> bool:
    """True for a reconciled dead task: the ``status.log`` marker or the ``meta.json`` status."""
    return status == MARK_DEAD or task.status == STATUS_DEAD


def _needs_reason(status: str, reasons: List[str], last: Dict[str, str], dead: bool) -> str:
    if status == "BLOCKED":
        return last.get("text") or "blocked"
    if dead:
        return "no live backend"
    return "; ".join(reasons)


def bearings(paths: Paths) -> Bearings:
    """Fold the crew registry into Fleet, Needs you, Recently done, Next.

    Fleet lists every task; Needs you lists the blocked, dead and
    open-decision tasks; Recently done lists the newest ``DONE`` tasks;
    Next lists the still-open tasks in creation order.
    """
    fleet: List[Dict[str, Any]] = []
    needs_you: List[Dict[str, Any]] = []
    recently_done: List[Dict[str, Any]] = []
    upcoming: List[Dict[str, Any]] = []

    for task in list_tasks(paths):
        folded = fold_status(paths, task.id)
        status = str(folded.get("status") or STATUS_OPEN)
        reasons = [str(reason) for reason in folded.get("open_decisions") or []]
        last = _last_status(paths, task.id)
        title = task.title or task.id
        dead = _is_dead(status, task)

        fleet.append(
            {
                "id": task.id,
                "title": title,
                "shape": task.shape,
                "status": status,
                "backend": task.backend,
                "branch": task.branch,
            }
        )

        if status == "BLOCKED" or dead or reasons:
            needs_you.append(
                {
                    "id": task.id,
                    "title": title,
                    "reason": _needs_reason(status, reasons, last, dead),
                    "impact": IMPACT_BLOCKED if status == "BLOCKED" or dead else IMPACT_NEEDS_DECISION,
                }
            )
        elif status == "DONE":
            recently_done.append(
                {
                    "id": task.id,
                    "title": title,
                    "summary": last.get("text") or "",
                    "at": last.get("ts") or "",
                }
            )
        else:
            upcoming.append(
                {
                    "id": task.id,
                    "title": title,
                    "shape": task.shape,
                    "branch": task.branch,
                    "created": task.created,
                }
            )

    recently_done.sort(key=lambda entry: entry["at"], reverse=True)
    upcoming.sort(key=lambda entry: (entry["created"], entry["id"]))
    recently_done = recently_done[:_SECTION_LIMIT]
    upcoming = upcoming[:_SECTION_LIMIT]

    lines: List[str] = [SECTION_FLEET]
    for entry in fleet:
        lines.append(
            f"- {entry['id']} {entry['title']} [{entry['shape']}/{entry['status']}] "
            f"backend={entry['backend']} branch={entry['branch']}"
        )
    lines.append(SECTION_NEEDS_YOU)
    for entry in needs_you:
        lines.append(f"- {entry['id']}: {entry['reason']}")
    lines.append(SECTION_RECENTLY_DONE)
    for entry in recently_done:
        lines.append(f"- {entry['id']}: {entry['summary']} ({entry['at']})")
    lines.append(SECTION_NEXT)
    for entry in upcoming:
        lines.append(f"- {entry['id']}: {entry['title']}")

    return Bearings(
        fleet=fleet,
        needs_you=needs_you,
        recently_done=recently_done,
        next=upcoming,
        text="\n".join(lines) + "\n",
    )


def write_bearings_file(paths: Paths, *, clock: Optional[Clock] = None) -> Path:
    """Write the bearings text to ``.clk/state/bearings-<date>.md``."""
    now = (clock or (lambda: datetime.now().isoformat(timespec="seconds")))()
    target = paths.state / f"bearings-{str(now)[:10]}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(bearings(paths).text, encoding="utf-8")
    logger.info("crew: bearings written to %s", target)
    return target


# ---------------------------------------------------------------------------
# ahoy
# ---------------------------------------------------------------------------


@dataclass
class Ahoy:
    """The recap since the operator's last message plus the open decisions."""

    since: Optional[str]
    recap: List[str]
    decisions: List[Dict[str, Any]]
    text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"since": self.since, "recap": self.recap, "decisions": self.decisions}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)


def _activity_since(paths: Paths, since: str) -> List[Dict[str, Any]]:
    """Activity log events whose ``ts`` is after ``since``."""
    path = paths.logs / "activity.jsonl"
    if not path.exists():
        return []
    events: List[Dict[str, Any]] = []
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("crew: cannot read %s: %s", path, exc)
        return []
    for line in content.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and str(obj.get("ts") or "") > since:
            events.append(obj)
    return events


def _event_line(event: Dict[str, Any]) -> str:
    ts = str(event.get("ts") or "")
    kind = str(event.get("event") or "event")
    detail = event.get("message") or event.get("summary") or event.get("reason") or event.get("kind") or ""
    return f"- {ts} {kind}" + (f": {detail}" if detail else "")


def open_decisions(paths: Paths) -> List[Dict[str, Any]]:
    """Every open decision across the crew, ordered by impact.

    blocked > needs-decision > scout questions. A blocked task is one
    whose newest marker is ``BLOCKED``; a needs-decision task still has a
    ``NEEDS_DECISION`` reason no ``DECISION_MADE`` closed; a scout's open
    questions are the bullets in its report's Decisions section, read for a
    finished (``DONE``) scout too. Dead tasks are skipped.
    """
    entries: List[Dict[str, Any]] = []
    for task in list_tasks(paths):
        folded = fold_status(paths, task.id)
        status = str(folded.get("status") or STATUS_OPEN)
        reasons = [str(reason) for reason in folded.get("open_decisions") or []]
        title = task.title or task.id

        if _is_dead(status, task):
            continue
        if status == "BLOCKED":
            entries.append(
                {
                    "impact": IMPACT_BLOCKED,
                    "task": task.id,
                    "title": title,
                    "text": _last_status(paths, task.id).get("text") or "blocked",
                }
            )
        elif reasons:
            entries.append(
                {
                    "impact": IMPACT_NEEDS_DECISION,
                    "task": task.id,
                    "title": title,
                    "text": "; ".join(reasons),
                }
            )
        if task.shape == "scout":
            report = task_dir(paths, task.id) / REPORT_FILE
            try:
                text = report.read_text(encoding="utf-8")
            except OSError:
                continue
            for question in parse_decisions(text):
                entries.append(
                    {
                        "impact": IMPACT_SCOUT,
                        "task": task.id,
                        "title": title,
                        "text": question,
                    }
                )

    entries.sort(key=lambda entry: (_IMPACT_ORDER[entry["impact"]], entry["task"]))
    return entries


def ahoy(paths: Paths, since: Optional[str] = None) -> Ahoy:
    """The recap since the operator's last real message, plus open decisions.

    ``since`` is the ISO timestamp of the operator's last real message. When
    it is missing (the operator has not spoken yet) there is no recap to
    bound, so the command falls back to the full bearings digest.
    """
    decisions = open_decisions(paths)
    if not since:
        return Ahoy(since=since, recap=[], decisions=decisions, text=bearings(paths).text)

    since = str(since)
    recap = [_event_line(event) for event in _activity_since(paths, since)]
    lines: List[str] = [f"Since {since}"]
    lines.extend(recap)
    lines.append("Open decisions")
    for entry in decisions:
        lines.append(f"- [{entry['impact']}] {entry['task']}: {entry['text']}")
    return Ahoy(since=since, recap=recap, decisions=decisions, text="\n".join(lines) + "\n")

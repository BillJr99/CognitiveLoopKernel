"""Session manager: the tabs and worktrees a team run opened.

``.clk/team.json`` is the inventory. ``clk attach`` reopens from it and
``clk stop`` closes only what it lists, so a session this harness did not
create is never touched.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..config import Paths
from ..log import get_logger
from .mux import Multiplexer, MuxError, WorkerHandle, select_mux

logger = get_logger(__name__)

TEAM_FILE = "team.json"


@dataclass
class WorkerRecord:
    """One worker this run opened."""

    name: str
    provider: str
    command: List[str] = field(default_factory=list)
    cwd: str = ""
    backend: str = ""
    pid: Optional[int] = None
    target: Optional[str] = None
    opened: str = ""

    def handle(self) -> WorkerHandle:
        return WorkerHandle(
            name=self.name,
            backend=self.backend or "headless",
            target=self.target,
            pid=self.pid,
        )


class SessionManager:
    """Opens workers through a multiplexer and records them in ``team.json``."""

    def __init__(self, paths: Paths, mux: Optional[Multiplexer] = None) -> None:
        self.paths = paths
        self.mux: Multiplexer = mux if mux is not None else select_mux()
        self._handles: Dict[str, WorkerHandle] = {}

    # --- inventory -------------------------------------------------------

    @property
    def team_file(self) -> Path:
        return self.paths.clk / TEAM_FILE

    def _load(self) -> Dict[str, Any]:
        if not self.team_file.exists():
            return {"workers": []}
        try:
            data = json.loads(self.team_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"workers": []}
        return data if isinstance(data, dict) else {"workers": []}

    def _save(self, record: WorkerRecord) -> None:
        data = self._load()
        workers = [w for w in data.get("workers", []) if w.get("name") != record.name]
        payload = asdict(record)
        payload["opened"] = datetime.now().isoformat(timespec="seconds")
        workers.append(payload)
        data["workers"] = workers
        self.team_file.parent.mkdir(parents=True, exist_ok=True)
        self.team_file.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # --- lifecycle -------------------------------------------------------

    def open_worker(
        self,
        name: str,
        command: Sequence[str],
        *,
        cwd: Optional[Path] = None,
        provider: str = "",
    ) -> WorkerHandle:
        handle = self.mux.open_worker(name, list(command), Path(cwd) if cwd else self.paths.root)
        self._handles[name] = handle
        self._save(
            WorkerRecord(
                name=name,
                provider=provider,
                command=[str(part) for part in command],
                cwd=str(cwd) if cwd else str(self.paths.root),
                backend=handle.backend,
                pid=handle.pid,
                target=handle.target,
            )
        )
        return handle

    def handles(self) -> List[WorkerHandle]:
        """Handles this manager opened."""
        return list(self._handles.values())

    def recorded(self) -> List[WorkerRecord]:
        return [WorkerRecord(**w) for w in self._load().get("workers", [])]

    def close_all(self) -> List[str]:
        """Close exactly the workers this manager opened."""
        closed: List[str] = []
        for name, handle in list(self._handles.items()):
            try:
                self.mux.close(handle)
            except MuxError as exc:
                logger.warning("session: could not close %s: %s", name, exc)
            self._handles.pop(name, None)
            closed.append(name)
        data = self._load()
        remaining = [w for w in data.get("workers", []) if w.get("name") not in set(closed)]
        data["workers"] = remaining
        if remaining:
            self.team_file.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        else:
            with __import__("contextlib").suppress(OSError):
                self.team_file.unlink()
        return closed


def load_session(paths: Paths, mux: Optional[Multiplexer] = None) -> SessionManager:
    """Reopen a saved session's workers on a multiplexer."""
    session = SessionManager(paths, mux=mux)
    for record in session.recorded():
        handle = record.handle()
        session._handles[record.name] = handle
    return session

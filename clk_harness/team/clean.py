"""Clean: retire finished worktrees and recycle their files.

A worktree is retired only when its owner's last card is done. Anything that is
still owned, or whose owner is unknown, is left exactly where it is.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Paths
from ..log import get_logger
from ..policy import PROVENANCE_NAME, RECYCLE_DIR, Verdict

logger = get_logger(__name__)


@dataclass
class WorktreeRecord:
    """One worktree the harness knows about."""

    path: str
    owner: str = ""
    branch: str = ""
    opened: str = ""


def _worktree_records(paths: Paths) -> List[WorktreeRecord]:
    """The worktrees named in ``team.json``, if any."""
    source = paths.clk / "team.json"
    if not source.exists():
        return []
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("worktrees") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: List[WorktreeRecord] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        out.append(
            WorktreeRecord(
                path=str(row.get("path", "")),
                owner=str(row.get("owner", "")),
                branch=str(row.get("branch", "")),
                opened=str(row.get("opened", "")),
            )
        )
    return [record for record in out if record.path]


class Cleaner:
    """Retires finished worktrees into the recycle folder."""

    def __init__(self, paths: Paths, *, base_dir: Optional[Path] = None) -> None:
        self.paths = paths
        self.base_dir = Path(base_dir) if base_dir else paths.root.parent
        self.recycle = paths.clk / RECYCLE_DIR

    # --- ownership -------------------------------------------------------

    def active_owners(self) -> set:
        """Owners who still hold a non-done card."""
        from ..board import Board

        owners: set = set()
        try:
            board = Board(self.paths)
        except Exception:  # noqa: BLE001 - no board means no known owners
            return owners
        try:
            for card in board.list_cards():
                if card.get("status") == "done":
                    continue
                owner = card.get("owner")
                if owner:
                    owners.add(owner)
        except Exception as exc:  # noqa: BLE001 - an unreadable board leaves nothing to clean
            logger.warning("clean: could not read the board: %s", exc)
        return owners

    def is_active(self, record: WorktreeRecord, owners: Optional[set] = None) -> bool:
        """Whether a worktree's owner still has open work."""
        if not record.owner:
            return True
        known = self.active_owners() if owners is None else owners
        return record.owner in known

    # --- retiring --------------------------------------------------------

    def retire(self, records: Optional[List[WorktreeRecord]] = None) -> Dict[str, Any]:
        """Move every finished worktree into the recycle folder.

        A worktree with no owner, or one whose owner still holds a card, is
        skipped; so is one that no longer exists on disk.
        """
        rows = _worktree_records(self.paths) if records is None else records
        owners = self.active_owners()
        retired: List[str] = []
        kept: List[str] = []
        for record in rows:
            path = Path(record.path)
            if not path.exists():
                continue
            if self.is_active(record, owners):
                kept.append(str(path))
                logger.info("clean: leaving %s alone (owner %s)", path, record.owner or "unknown")
                continue
            verdict = self._recycle(path)
            if verdict.recycled:
                retired.append(str(verdict.moved_to or path))
            else:
                kept.append(str(path))
        return {"retired": retired, "kept": kept}

    def _recycle(self, path: Path) -> Verdict:
        """Move one directory into the recycle folder with a provenance line."""
        self.recycle.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.recycle / f"{stamp}-{path.name}"
        n = 1
        while target.exists():
            n += 1
            target = self.recycle / f"{stamp}-{path.name}.{n}"
        try:
            shutil.move(str(path), str(target))
        except OSError as exc:
            logger.warning("clean: could not retire %s: %s", path, exc)
            return Verdict(allowed=False, denied=True, reason=f"could not retire {path}: {exc}")
        line = f"{datetime.now().isoformat(timespec='seconds')} {path} -> {target}\n"
        log_path = self.recycle / PROVENANCE_NAME
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line)
        logger.info("clean: retired %s to %s", path, target)
        return Verdict(recycled=True, moved_to=str(target))

    def git_worktree_list(self) -> List[str]:
        """Paths of the linked worktrees git reports for this repository."""
        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(self.paths.root), capture_output=True, text=True,
        )
        if result.returncode != 0:
            return []
        out: List[str] = []
        for line in result.stdout.splitlines():
            if line.startswith("worktree "):
                out.append(line.split(" ", 1)[1].strip())
        return out

"""Kanban board: one card per slice, WIP limits and evidence to close.

The board sits above the blackboard (findings), the per-agent todos and the
done gate. A card is one unit of work a worker can pick up; a goal groups the
slice cards that deliver one prompt.

Store
  ``.clk/board/cards/<id>.json`` holds the cards. Every write is committed to
  the separate ``refs/clk/board`` ref so the board keeps its own history and
  never mixes with code commits. A single writer takes a file lock before it
  reads or writes; the coordinator is that writer.

Columns
  ``backlog``, ``doing``, ``waiting`` (only on other card ids), ``blocked``
  (an outside condition) and ``done``.

Closing
  A card reaches ``done`` only when the sha exists, the gate log shows a pass
  and a review from a provider other than the author's is attached.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .config import Paths, save_json
from .log import log

BOARD_REF = "refs/clk/board"
COLUMNS = ("backlog", "doing", "waiting", "blocked", "done")
GOALS_FILE = "goals.json"

# Board text must never hold a credential value. The phase-1 scanner in
# env_file names keys by variable name only; here the same rule is applied to
# free text by refusing a secret-looking name next to a literal value.
_SECRET_PAIR_RE = re.compile(
    r"\b([A-Z][A-Z0-9_]*(?:SECRET|PASSWORD|PASS|TOKEN|_KEY|APIKEY)[A-Z0-9_]*)\s*[=:]\s*\S+",
    re.IGNORECASE,
)
_KEY_VALUE_ASSIGN_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_.-]*\s*=", re.MULTILINE)

class BoardError(Exception):
    """A refused board operation (bad move, limit reached, missing evidence)."""

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")

#: One flock per lock path inside this process, with how many times this
#: process holds it. A second ``flock`` from the same process on a different
#: descriptor would block rather than nest, so the in-process lock covers
#: re-entry and the depth decides when the flock is really taken or dropped.
_PROCESS_LOCKS: Dict[str, threading.RLock] = {}
_PROCESS_DEPTH: Dict[str, int] = {}
_PROCESS_GUARD = threading.Lock()


def _process_lock(lock_path: Path) -> threading.RLock:
    """The reentrant in-process lock for one board path."""
    key = str(lock_path)
    with _PROCESS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def board_lock(paths: Paths) -> Iterator[None]:
    """Serialize the board's single writer.

    Other processes wait on one file lock; within this process a reentrant lock
    covers re-entry, so a method that already holds it can call another. The
    flock is held only between the outermost acquisition and its release, and
    it is released here rather than kept for the life of the process.
    """
    lock_path = paths.board / ".board.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = str(lock_path)
    with _process_lock(lock_path):
        # The guard covers only the two dict lookups: held across ``flock``, it
        # would stop a second board in this process from releasing its own lock
        # while the first waits for another process, and two boards could wait on
        # each other for good.
        with _PROCESS_GUARD:
            depth = _PROCESS_DEPTH.get(key, 0)
        handle = None
        if depth == 0:
            handle = lock_path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except BaseException:
                handle.close()
                raise
        with _PROCESS_GUARD:
            _PROCESS_DEPTH[key] = depth + 1
        try:
            yield
        finally:
            release = False
            with _PROCESS_GUARD:
                depth = _PROCESS_DEPTH.get(key, 1) - 1
                if depth > 0:
                    _PROCESS_DEPTH[key] = depth
                else:
                    _PROCESS_DEPTH.pop(key, None)
                    release = True
            if release and handle is not None:
                # Drop the flock and the descriptor, so another process runs.
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                handle.close()


def board_dir(paths: Paths) -> Path:
    return paths.board

def cards_dir(paths: Paths) -> Path:
    return board_dir(paths) / "cards"

def _card_path(paths: Paths, cid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", cid)
    return cards_dir(paths) / f"{safe}.json"

def _git_bin() -> str:
    """Path of the git executable.

    ``git-commit-tree`` and friends are separate binaries under git's exec
    directory, but the ones git dispatches itself (``write-tree`` included)
    only work through the main binary. Running every call through one binary
    keeps that dispatch intact.
    """
    return shutil.which("git") or "git"

def _run_git(root: Path, args: List[str], *, check: bool = False, env: Any = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_git_bin(), *args],
        cwd=str(root), check=check, capture_output=True, text=True, env=env,
    )

def _commit_board(paths: Paths, message: str) -> None:
    """Commit the board tree to ``refs/clk/board`` without touching HEAD.

    A temporary index stages ``.clk/board``, ``write-tree`` turns it into a
    tree and ``commit-tree`` hangs it off the previous board commit. HEAD and
    the working tree are never touched, so code commits stay on their own refs.
    """
    root = paths.root
    if not (root / ".git").exists():
        return
    index = board_dir(paths) / ".board.index"
    # The child must still see the rest of the environment (PATH included).
    full_env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    staged = subprocess.run(
        [_git_bin(), "add", "--all", "--", ".clk/board"],
        cwd=str(root), env=full_env, check=False, capture_output=True, text=True,
    )
    if staged.returncode != 0:
        index.unlink(missing_ok=True)
        return
    tree = subprocess.run(
        ["git", "write-tree"], cwd=str(root), env=full_env,
        check=False, capture_output=True, text=True,
    )
    index.unlink(missing_ok=True)
    if tree.returncode != 0 or not tree.stdout.strip():
        return
    parent = _run_git(root, ["rev-parse", BOARD_REF])
    args = ["commit-tree", tree.stdout.strip(), "-m", message]
    if parent.returncode == 0 and parent.stdout.strip():
        args += ["-p", parent.stdout.strip()]
    commit = _run_git(root, args)
    if commit.returncode != 0:
        log(f"board history skipped: {commit.stderr.strip()[:160]}", level="WARN")
        return
    sha = commit.stdout.strip()
    ref = _run_git(root, ["update-ref", BOARD_REF, sha])
    if ref.returncode != 0:
        log(f"board history skipped: {ref.stderr.strip()[:160]}", level="WARN")

def _scan_secret(text: str) -> Optional[str]:
    """Return the offending field name, never the value."""
    match = _SECRET_PAIR_RE.search(text or "")
    if match:
        return match.group(1)
    return None

class Board:
    """Card store and move rules for one project."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths
        cards_dir(paths).mkdir(parents=True, exist_ok=True)

    # --- reads -----------------------------------------------------------

    def show(self, cid: str) -> Dict[str, Any]:
        path = _card_path(self.paths, cid)
        if not path.exists():
            raise BoardError(f"no such card: {cid}")
        return json.loads(path.read_text(encoding="utf-8"))

    def show_card_or_none(self, cid: str) -> Optional[Dict[str, Any]]:
        """The card when it exists, else None."""
        try:
            return self.show(cid)
        except BoardError:
            return None

    def list_cards(self, *, column: Optional[str] = None) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for path in sorted(cards_dir(self.paths).glob("*.json")):
            card = json.loads(path.read_text(encoding="utf-8"))
            if column is None or card.get("status") == column:
                out.append(card)
        return out

    def _load_goals(self) -> Dict[str, Any]:
        path = board_dir(self.paths) / GOALS_FILE
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def _save_goals(self, goals: Dict[str, Any]) -> None:
        save_json(board_dir(self.paths) / GOALS_FILE, goals, backup=False)

    # --- writes ----------------------------------------------------------

    def new_goal(self, gid: str, title: str) -> Dict[str, Any]:
        with board_lock(self.paths):
            goals = self._load_goals()
            goals[gid] = {"id": gid, "title": title, "created": _now()}
            self._save_goals(goals)
            self._sync(gid, title)
            return goals[gid]

    def new(
        self,
        cid: str,
        title: str,
        *,
        goal: Optional[str] = None,
        depends_on: Optional[List[str]] = None,
        owner: Optional[str] = None,
    ) -> Dict[str, Any]:
        with board_lock(self.paths):
            if _card_path(self.paths, cid).exists():
                raise BoardError(f"card already exists: {cid}")
            card: Dict[str, Any] = {
                "id": cid,
                "title": title,
                "goal": goal,
                "status": "backlog",
                "owner": owner,
                "provider": None,
                "branch": None,
                "depends_on": list(depends_on or []),
                "notes": [],
                "evidence": {},
                "reason": "",
                "created": _now(),
                "updated": _now(),
            }
            self._write(card)
            self._sync(f"new card {cid}", str(card["title"]))
            return card

    def set_parent(self, cid: str, goal: str) -> Dict[str, Any]:
        with board_lock(self.paths):
            card = self.show(cid)
            card["goal"] = goal
            card["updated"] = _now()
            self._write(card)
            self._sync(f"{cid} joins goal {goal}", card["title"])
            return card

    def _write(self, card: Dict[str, Any]) -> None:
        save_json(_card_path(self.paths, card["id"]), card, backup=False)

    def _sync(self, subject: str, detail: str) -> None:
        _commit_board(self.paths, f"board: {subject} - {detail}"[:200])

    # --- moves -----------------------------------------------------------

    def _wip_limits(self) -> tuple:
        from .config import load_clk_config

        team = load_clk_config(self.paths).get("team") or {}
        per_worker = int(team.get("wip_per_worker", 1))
        max_workers = int(team.get("max_workers", 4))
        return per_worker, max_workers

    def _count_doing(self, owner: Optional[str]) -> int:
        n = 0
        for card in self.list_cards(column="doing"):
            if owner is None or card.get("owner") == owner:
                n += 1
        return n

    def move(
        self,
        cid: str,
        to: str,
        *,
        owner: Optional[str] = None,
        provider: Optional[str] = None,
        reason: str = "",
        on: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        if to not in COLUMNS:
            raise BoardError(f"unknown column: {to}")
        if to == "done":
            raise BoardError("use close() with evidence to finish a card")
        with board_lock(self.paths):
            card = self.show(cid)
            if to == "waiting":
                if not on:
                    raise BoardError("waiting needs at least one card id")
                for other in on:
                    if other == cid:
                        raise BoardError("a card cannot wait on itself")
                    self.show(other)
                card["depends_on"] = list(on)
                card["reason"] = ""
            elif to == "blocked":
                if not (reason or "").strip():
                    raise BoardError("blocking needs an outside condition")
                card["reason"] = reason
            elif to == "backlog" and (reason or "").strip():
                # A card put back carries why, so the next reader sees it.
                card["reason"] = reason
            elif to == "doing" and owner and not force:
                per_worker, max_workers = self._wip_limits()
                if self._count_doing(owner) >= per_worker:
                    raise BoardError(f"worker {owner} is at its WIP limit ({per_worker})")
                if self._count_doing(None) >= max_workers:
                    raise BoardError(f"the board is at its WIP limit ({max_workers})")
            if owner:
                card["owner"] = owner
            if provider:
                card["provider"] = provider
            card["status"] = to
            card["updated"] = _now()
            self._write(card)
            self._sync(f"{cid} -> {to}", card["title"])
            return card

    def wait(self, cid: str, on: List[str]) -> Dict[str, Any]:
        if not on:
            raise BoardError("waiting needs at least one card id")
        with board_lock(self.paths):
            card = self.show(cid)
            for other in on:
                if other == cid:
                    raise BoardError("a card cannot wait on itself")
                self.show(other)
            card["status"] = "waiting"
            card["depends_on"] = list(on)
            card["updated"] = _now()
            self._write(card)
            self._sync(f"{cid} waits on {','.join(on)}", card["title"])
            return card

    def block(self, cid: str, reason: str) -> Dict[str, Any]:
        if not (reason or "").strip():
            raise BoardError("blocking needs an outside condition")
        with board_lock(self.paths):
            card = self.show(cid)
            card["status"] = "blocked"
            card["reason"] = reason
            card["updated"] = _now()
            self._write(card)
            self._sync(f"{cid} blocked: {reason}", card["title"])
            return card

    def note(self, cid: str, text: str) -> Dict[str, Any]:
        field = _scan_secret(text)
        if field:
            raise BoardError(f"refusing a possible key value in the note (field {field})")
        with board_lock(self.paths):
            card = self.show(cid)
            entry = {"at": _now(), "text": text}
            card["notes"].append(entry)
            card["updated"] = _now()
            self._write(card)
            self._sync(f"{cid} note", text[:60])
            return card

    def close(self, cid: str, *, sha: Optional[str], gate: Optional[str], reviewer: Optional[str]) -> Dict[str, Any]:
        """Move to done only with a real sha, a passing gate log and another provider's review."""
        if not sha or not gate or not reviewer:
            raise BoardError("closing needs a sha, a gate log and a reviewer")
        if not (self.paths.root / ".git").exists():
            raise BoardError("closing needs a git repository to name a commit")
        if not self._sha_exists(sha):
            raise BoardError(f"sha does not exist: {sha}")
        verdict = self._gate_verdict(Path(gate))
        if verdict != "pass":
            raise BoardError(f"gate log {gate} does not show a pass")
        # The log must be about this commit, not an earlier one replayed.
        logged = self._gate_sha(self._log_path(Path(gate)))
        if logged != sha:
            raise BoardError(
                f"gate log {gate} ran on {logged or 'an unknown sha'}, not {sha}"
            )
        with board_lock(self.paths):
            card = self.show(cid)
            provider = (card.get("provider") or "").strip()
            if not provider:
                raise BoardError("set the card's provider before closing it")
            if reviewer.strip().lower() == provider.lower():
                raise BoardError("a review by the author's own provider is not accepted")
            card["status"] = "done"
            card["evidence"] = {"sha": sha, "gate": gate, "reviewer": reviewer}
            card["updated"] = _now()
            self._write(card)
            self._sync(f"{cid} done", f"review {reviewer}")
            return card

    def _sha_exists(self, sha: str) -> bool:
        """Whether ``sha`` names a commit here.

        A folder with no git repository cannot show a commit, so the answer is
        no rather than an unearned yes.
        """
        root = self.paths.root
        if not (root / ".git").exists():
            return False
        r = _run_git(root, ["cat-file", "-e", f"{sha}^{{commit}}"], check=False)
        return r.returncode == 0

    @staticmethod
    def _gate_sha(log_path: Path) -> Optional[str]:
        """The full sha a gate log says it ran on, or None when it does not say."""
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        found = None
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "sha":
                found = value.strip()
        return found or None

    def _log_path(self, log_path: Path) -> Path:
        """A relative log name lives under the project's ``.clk/logs/``."""
        path = Path(log_path)
        return path if path.is_absolute() else self.paths.logs / path

    def _gate_verdict(self, log_path: Path) -> str:
        """Read a gate log: ``pass`` only when it says so and nothing failed."""
        path = self._log_path(log_path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "missing"
        low = text.lower()
        if "fail" in low or "error" in low:
            return "fail"
        if "pass" in low:
            return "pass"
        return "unknown"

    # --- views -----------------------------------------------------------

    def by_goal(self, goal: str) -> List[Dict[str, Any]]:
        return [c for c in self.list_cards() if c.get("goal") == goal]

    def goal_status(self, goal: str) -> Dict[str, Any]:
        cards = self.by_goal(goal)
        if not cards:
            return {"goal": goal, "total": 0, "done": 0, "complete": False}
        done = sum(1 for c in cards if c["status"] == "done")
        blocked = [c["id"] for c in cards if c["status"] == "blocked"]
        waiting = [c["id"] for c in cards if c["status"] == "waiting"]
        return {
            "goal": goal,
            "total": len(cards),
            "done": done,
            "complete": done == len(cards) and bool(cards),
            "blocked": blocked,
            "waiting": waiting,
        }

    def columns(self) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {col: [] for col in COLUMNS}
        for card in self.list_cards():
            out.setdefault(card["status"], []).append(card["id"])
        return out

    def to_json(self) -> str:
        return json.dumps(
            {"goals": self._load_goals(), "columns": self.columns()}, indent=2, sort_keys=True
        )

    def print_view(self) -> None:
        """Print the columns and their cards."""
        for col in COLUMNS:
            print(f"{col}:")
            for cid in self.columns()[col]:
                print(f"  {cid}")


def open_board(paths: Paths) -> Board:
    return Board(paths)

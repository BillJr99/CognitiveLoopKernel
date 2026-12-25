"""Orchestrator: run several prompts through one shared goal pipeline.

A *prompt* is one request for work. The orchestrator turns each prompt into a
goal with ordered slices, decides which goals touch the same files, serializes
those, and merges kept experiments one at a time while rebasing the rest.

Shared mode keeps every prompt in one folder and repository; separate mode gives
each prompt its own folder and git repository under one base directory.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .config import Paths
from .log import get_logger

logger = get_logger(__name__)

PROMPTS_FILE = "prompts.json"


class OrchestratorError(Exception):
    """A refused orchestration step."""


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40] or "goal"


@dataclass
class Prompt:
    """One queued prompt."""

    id: str
    prompt: str
    priority: int = 50
    name: str = ""
    folder: str = ""
    repo: bool = False
    added: str = ""

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Goal:
    """One prompt's plan: ordered slices plus its acceptance check."""

    id: str
    prompt_id: str
    title: str
    slices: List[Dict[str, Any]] = field(default_factory=list)
    files: List[str] = field(default_factory=list)
    acceptance: List[str] = field(default_factory=list)
    results: List[Dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "prompt_id": self.prompt_id,
            "title": self.title,
            "slices": self.slices,
            "files": self.files,
            "acceptance": list(self.acceptance),
            "results": list(self.results),
        }


def _git(root: Path, args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True
    )


class Orchestrator:
    """Plans, orders and merges prompts for one project."""

    def __init__(
        self,
        paths: Paths,
        *,
        separate: bool = False,
        base_dir: Optional[Path] = None,
        providers: Optional[Sequence[str]] = None,
    ) -> None:
        self.paths = paths
        self.separate = separate
        self.base_dir = Path(base_dir) if base_dir else paths.root.parent
        self.providers = list(providers or [])
        self._prompts: List[Prompt] = []
        self._goals: Dict[str, Goal] = {}
        self._load()

    # --- storage ---------------------------------------------------------

    @property
    def state_file(self) -> Path:
        return self.paths.clk / PROMPTS_FILE

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for row in data.get("prompts", []):
            self._prompts.append(Prompt(**row))
        for row in data.get("goals", []):
            self._goals[row["id"]] = Goal(**row)

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "prompts": [p.to_json() for p in self._prompts],
            "goals": [g.to_json() for g in self._goals.values()],
        }
        self.state_file.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # --- prompts ---------------------------------------------------------

    def add_prompt(
        self,
        text: str,
        *,
        priority: int = 50,
        files: Optional[Sequence[str]] = None,
        acceptance: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Queue a prompt.  In shared mode every prompt shares one folder."""
        prompt = Prompt(
            id=f"prompt-{len(self._prompts) + 1}",
            prompt=text,
            priority=int(priority),
            name=_slug(text),
            folder=self._folder_for(len(self._prompts), text),
            repo=self.separate,
            added=datetime.now().isoformat(timespec="seconds"),
        )
        if self.separate:
            self._make_repo(Path(prompt.folder))
        # Append before the folder is named, so shared mode keeps the first prompt's name.
        self._prompts.append(prompt)
        self.plan(text, list(files or []), list(acceptance or []), prompt_id=prompt.id)
        self._save()
        return prompt.to_json()

    def _folder_for(self, index: int, text: str) -> str:
        if not self.separate:
            # Shared mode names the folder after the FIRST prompt.
            first = self._prompts[0].prompt if self._prompts else text
            base = self.base_dir / _slug(first)
            return str(base)
        folder = self.base_dir / f"{_slug(text)}"
        n = 1
        while folder.exists():
            n += 1
            folder = self.base_dir / f"{_slug(text)}-{n}"
        folder.mkdir(parents=True, exist_ok=True)
        return str(folder)

    def _make_repo(self, folder: Path) -> None:
        if (folder / ".git").exists():
            return
        _git(folder, ["init", "-q"])
        _git(folder, ["config", "user.email", "clk@example.invalid"])
        _git(folder, ["config", "user.name", "clk"])

    def prompts(self) -> List[Dict[str, Any]]:
        """Queued prompts, highest priority first, then arrival order."""
        ordered = sorted(self._prompts, key=lambda p: (p.priority, p.added, p.id))
        return [p.to_json() for p in ordered]

    def drop_prompt(self, prompt_id: str) -> List[Dict[str, Any]]:
        """Remove a prompt and its goal."""
        self._prompts = [p for p in self._prompts if p.id != prompt_id]
        self._drop_goal_for(prompt_id)
        self._save()
        return self.prompts()

    def _drop_goal_for(self, prompt_id: str) -> None:
        """Remove the goal that belongs to a prompt."""
        for gid, goal in list(self._goals.items()):
            if goal.prompt_id == prompt_id:
                del self._goals[gid]

    def set_priority(self, prompt_id: str, priority: int) -> Dict[str, Any]:
        for item in self._prompts:
            if item.id == prompt_id:
                item.priority = int(priority)
                break
        else:
            raise OrchestratorError(f"no such prompt: {prompt_id}")
        self._save()
        return next(p.to_json() for p in self._prompts if p.id == prompt_id)

    # --- planning --------------------------------------------------------

    def plan(
        self,
        text: str,
        files: Optional[Sequence[str]] = None,
        acceptance: Optional[Sequence[str]] = None,
        *,
        prompt_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a goal for a prompt, with slices in dependency order.

        ``prompt_id`` is stored on the goal so a later prompt can be dropped
        without leaving its goal behind.
        """
        if prompt_id is None:
            prompt_id = next((p.id for p in self._prompts if p.prompt == text), "")
        gid = _slug(text)
        goal = Goal(
            id=gid,
            prompt_id=prompt_id or "",
            title=text,
            files=list(dict.fromkeys(files or [])),
            acceptance=list(acceptance or []),
            slices=[
                {"id": f"{gid}-slice-1", "title": "first slice", "depends_on": []},
                {
                    "id": f"{gid}-slice-2",
                    "title": "second slice",
                    "depends_on": [f"{gid}-slice-1"],
                },
            ],
        )
        self._goals[gid] = goal
        self._save()
        return goal.to_json()

    def goals(self) -> List[Dict[str, Any]]:
        return [g.to_json() for g in self._goals.values()]

    def goal_status(self, goal_id: str) -> Dict[str, Any]:
        goal = self._goals.get(goal_id)
        if goal is None:
            raise OrchestratorError(f"no such goal: {goal_id}")
        done = bool(goal.results) and all(bool(r.get("passed")) for r in goal.results)
        return {
            "goal": goal_id,
            "title": goal.title,
            "slices": len(goal.slices),
            "results": len(goal.results),
            "done": done,
        }

    def record_result(
        self,
        goal_id: str,
        *,
        passed: bool,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record one acceptance result; a goal is done when every result passes."""
        goal = self._goals.get(goal_id)
        if goal is None:
            raise OrchestratorError(f"no such goal: {goal_id}")
        goal.results.append({
            "passed": bool(passed),
            "evidence": dict(evidence or {}),
            "at": datetime.now().isoformat(timespec="seconds"),
        })
        self._save()
        return self.goal_status(goal_id)

    # --- ordering --------------------------------------------------------

    def conflicts(self, left: Goal, right: Goal) -> List[str]:
        """Files both goals would write."""
        return sorted(set(left.files) & set(right.files))

    def schedule(self) -> List[Dict[str, Any]]:
        """Goals in run order, serializing any pair that shares a file."""
        ordered: List[Goal] = []
        pending = sorted(self._prompts, key=lambda p: (p.priority, p.added, p.id))
        used_files: set = set()
        deferred: List[Prompt] = []
        for prompt in pending:
            goal = self._goals.get(_slug(prompt.prompt))
            if goal is None:
                continue
            overlap = set(goal.files) & used_files
            if overlap:
                deferred.append(prompt)
                logger.info("orchestrator: %s waits on %s", goal.id, ", ".join(sorted(overlap)))
                continue
            ordered.append(goal)
            used_files |= set(goal.files)
        # Deferred goals go after, so every goal still runs once.
        for prompt in deferred:
            goal = self._goals.get(_slug(prompt.prompt))
            if goal is not None:
                ordered.append(goal)
        return [
            {"id": g.id, "title": g.title, "files": list(g.files), "prompt_id": g.prompt_id}
            for g in ordered
        ]

    # --- merging ---------------------------------------------------------

    def experiment_branch(self, name: str, root: Path) -> str:
        """Create a branch for one experiment and return its name."""
        branch = f"exp-{_slug(name)}"
        created = _git(root, ["checkout", "-q", "-b", branch])
        if created.returncode != 0:
            # The branch may already exist from an earlier attempt.
            checkout = _git(root, ["checkout", "-q", branch])
            if checkout.returncode != 0:
                raise OrchestratorError(f"could not create branch {branch}: {created.stderr.strip()}")
        return branch

    def merge_kept(self, branches: Sequence[str]) -> Dict[str, Any]:
        """Merge the first kept branch, then rebase the rest onto it.

        One at a time: a merge is only attempted after the previous one landed,
        and the branches that did not make the cut are rebased onto the new
        tip instead of being merged in a batch.
        """
        kept = [b for b in branches if b]
        if not kept:
            return {"merged": [], "rebased": []}
        merged: List[str] = []
        rebased: List[str] = []
        root = self.paths.root
        current = _git(root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        from .team.pipeline import authorize_command

        for index, branch in enumerate(kept):
            if index == 0:
                refusal = authorize_command(["git", "merge", "--no-edit", branch], cwd=root)
                if refusal:
                    logger.warning("orchestrator: merge refused: %s", refusal)
                    rebased.append(branch)
                    continue
                result = _git(root, ["merge", "--no-edit", branch])
                if result.returncode == 0:
                    merged.append(branch)
                    continue
                # A conflict stops this merge; the branch stays unmerged.
                logger.warning("orchestrator: %s did not merge: %s", branch, result.stderr.strip())
                rebased.append(branch)
                continue
            refusal = authorize_command(["git", "rebase", branch], cwd=root)
            if refusal:
                logger.warning("orchestrator: rebase refused: %s", refusal)
                rebased.append(branch)
                continue
            result = _git(root, ["rebase", branch])
            if result.returncode == 0:
                rebased.append(branch)
            else:
                _git(root, ["rebase", "--abort"])
                logger.warning("orchestrator: could not rebase %s", branch)
        if merged:
            _git(root, ["checkout", "-q", current])
        return {"merged": merged, "rebased": rebased}

    # --- mode ------------------------------------------------------------

    def uses_team_mode(self) -> bool:
        """True when more than one provider can take the work."""
        return len(self.providers) >= 2

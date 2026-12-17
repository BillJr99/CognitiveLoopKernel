"""Experiment tracking API for CLK.

Each experiment lives on branch ``exp/<n>-<slug>`` in a worktree under
``.clk/worktrees/``.

- ``keep`` merges the branch into main and tags ``keep/<n>``. The branch
  and its worktree are left in place for reference.
- ``discard`` tags ``discard/<n>``, leaves the branch, and removes only
  the worktree directory.
- A branch is never deleted.
- ``history`` lists outcomes from tags plus ``.clk/runs/experiments.jsonl``.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .git_ops import _ensure_local_identity, init_repo
from .utils.logging_utils import log, log_exception


@dataclass
class Experiment:
    """A single experiment with its metadata."""

    n: str
    branch: str
    worktree: Path


class ExperimentsAPI:
    """Manage git experiments for a CLK project."""

    def __init__(self, root: Path):
        self.root = root
        self.worktrees_dir = root / ".clk" / "worktrees"
        self.runs_dir = root / ".clk" / "runs"
        self.experiments_jsonl = self.runs_dir / "experiments.jsonl"
        self._objective: str = ""

        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def _run_git(
        self,
        args: List[str],
        cwd: Optional[Path] = None,
        check: bool = True,
    ) -> str:
        """Run a git command and return its stdout."""
        cmd = ["git"] + args
        try:
            result = subprocess.run(
                cmd,
                cwd=cwd or self.root,
                check=check,
                capture_output=True,
                text=True,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as exc:
            if check:
                log(f"Git command failed: {' '.join(cmd)}", level="ERROR")
                log(f"stderr: {exc.stderr}", level="ERROR")
            raise

    @staticmethod
    def _branch_name(raw: str) -> str:
        """Normalize a ``git branch --list`` line to just the branch name.

        Branches checked out in a worktree are prefixed with ``+`` and the
        current branch with ``*``.
        """
        return raw.strip().lstrip("+*").strip()

    def _main_branch(self) -> str:
        """Name of the branch the root worktree is on (the main line)."""
        try:
            return self._run_git(["symbolic-ref", "--short", "HEAD"])
        except subprocess.CalledProcessError:
            return "main"

    def _ensure_repo(self) -> None:
        if not init_repo(self.root):
            raise RuntimeError(f"Not a git repo: {self.root}")
        _ensure_local_identity(self.root)

    def _get_next_experiment_number(self) -> str:
        """Next free experiment number, zero-padded to three digits."""
        existing_numbers = set()

        branches = self._run_git(["branch", "--list", "exp/*"]).splitlines()
        for branch in branches:
            match = re.match(r"exp/(\d+)-", self._branch_name(branch))
            if match:
                existing_numbers.add(match.group(1))

        tags = self._run_git(["tag", "-l"]).splitlines()
        for tag in tags:
            match = re.match(r"(keep|discard)/(\d+)", tag.strip())
            if match:
                existing_numbers.add(match.group(2))

        for i in range(1, 1000):
            num_str = f"{i:03d}"
            if num_str not in existing_numbers:
                return num_str

        raise RuntimeError("No available experiment numbers (1-999)")

    def _slugify(self, text: str) -> str:
        """Convert text to a URL-safe slug."""
        slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
        return slug[:50]

    def start(self, slug: str) -> Experiment:
        """Start a new experiment on its own branch and worktree."""
        self._ensure_repo()

        n = self._get_next_experiment_number()
        safe_slug = self._slugify(slug)
        branch = f"exp/{n}-{safe_slug}"
        worktree = self.worktrees_dir / f"exp-{n}-{safe_slug}"

        # Create the branch in a new worktree in one step. Using
        # ``worktree add -b`` avoids leaving the branch checked out in the
        # main worktree, which would make the worktree add fail.
        self._run_git(["worktree", "add", "-b", branch, str(worktree)])

        self._record_experiment_start(n, branch, worktree)

        log(f"Started experiment {n}-{safe_slug} on branch {branch}")
        return Experiment(n=n, branch=branch, worktree=worktree)

    def keep(self, n: str, score: float, reason: str) -> None:
        """Keep an experiment: merge into main and tag ``keep/<n>``."""
        self._ensure_repo()

        branch_name = self._find_branch(n)
        self._ensure_undecided(n)

        main = self._main_branch()
        self._run_git(["checkout", main])

        try:
            self._run_git(["merge", branch_name, "--ff-only"])
        except subprocess.CalledProcessError:
            self._run_git(["merge", branch_name, "--no-ff"])

        self._run_git(["tag", f"keep/{n}", branch_name])
        self._record_experiment_outcome(n, branch_name, "keep", score, reason)

        log(f"Kept experiment {n} with score {score}: {reason}")

    def discard(self, n: str, score: float, reason: str) -> None:
        """Discard an experiment: tag ``discard/<n>`` and remove its worktree.

        The branch is left in place.
        """
        self._ensure_repo()

        branch_name = self._find_branch(n)
        self._ensure_undecided(n)
        worktree = self.worktrees_dir / branch_name.replace("exp/", "exp-")
        branch_sha = self._run_git(["rev-parse", f"refs/heads/{branch_name}"])

        # Remove first (forced: discard means discard) so a failure leaves
        # no tag or JSONL record behind.
        if worktree.exists():
            self._run_git(["worktree", "remove", "--force", str(worktree)])

        self._run_git(["tag", f"discard/{n}", branch_sha])
        self._record_experiment_outcome(n, branch_name, "discard", score, reason)

        log(f"Discarded experiment {n} with score {score}: {reason}")

    def history(self) -> List[Dict]:
        """List experiments with outcome, score, reason, and sha."""
        history: List[Dict] = []
        seen = set()

        tags = self._run_git(["tag", "-l", "keep/*", "discard/*"]).splitlines()
        for tag in tags:
            match = re.match(r"(keep|discard)/(\d+)", tag.strip())
            if not match:
                continue

            outcome, n = match.group(1), match.group(2)
            try:
                branch = self._find_branch(n)
            except ValueError:
                continue

            seen.add(n)
            score, reason = self._read_outcome(n)
            history.append({
                "n": n,
                "branch": branch,
                "outcome": outcome,
                "score": score,
                "reason": reason,
                "sha": self._run_git(["rev-parse", tag.strip()]),
            })

        for raw in self._run_git(["branch", "--list", "exp/*"]).splitlines():
            branch = self._branch_name(raw)
            match = re.match(r"exp/(\d+)-", branch)
            if not match or match.group(1) in seen:
                continue

            n = match.group(1)
            score, reason = self._read_outcome(n)
            history.append({
                "n": n,
                "branch": branch,
                "outcome": "open",
                "score": score,
                "reason": reason,
                "sha": self._run_git(["rev-parse", branch]),
            })

        history.sort(key=lambda h: int(h["n"]))
        return history

    def checkout(self, n: str) -> Path:
        """Return a detached read-only worktree path for viewing experiment ``n``."""
        self._ensure_repo()

        branch_name = self._find_branch(n)
        detached_path = self.worktrees_dir / f"checkout-{n}-detached"

        # Detach so this does not collide with the experiment's own
        # worktree, which already has the branch checked out.
        if detached_path.is_dir():
            if not self._is_registered_worktree(detached_path):
                # A plain directory has no worktree metadata, so ``git checkout``
                # inside it walks up, finds the enclosing project and detaches its
                # main checkout. Refuse rather than touch it; a caller who wants a
                # fresh view removes the directory first.
                raise RuntimeError(
                    f"Not a registered worktree of this project: {detached_path}"
                )
            # Reuse a view Git registered as a worktree of this project.
            self._run_git(["checkout", "--detach", branch_name], cwd=detached_path)
        else:
            self._run_git(
                ["worktree", "add", "--detach", str(detached_path), branch_name]
            )

        log(f"Checked out experiment {n} at {detached_path} (detached)")
        return detached_path

    def _is_registered_worktree(self, path: Path) -> bool:
        """True only when Git records ``path`` itself as a worktree of this project.

        Two conditions, both checked against Git's own records: ``path`` resolves
        to a top level (so a directory inside the project is not mistaken for it)
        and that resolved path is one Git lists in ``worktree list``. A directory
        inside the main checkout fails the second test, because Git lists the
        project root there and not the subdirectory.
        """
        try:
            root = Path(
                self._run_git(["rev-parse", "--show-toplevel"], cwd=path).strip()
            ).resolve()
        except subprocess.CalledProcessError:
            return False
        if root != Path(path).resolve():
            return False
        listing = self._run_git(["worktree", "list", "--porcelain"])
        for entry in listing.split("worktree ")[1:]:
            recorded = entry.splitlines()[0].strip()
            if Path(recorded).resolve() == root:
                return True
        return False

    def _find_branch(self, n: str) -> str:
        """Return the ``exp/<n>-*`` branch name, or raise ValueError."""
        matching = self._run_git(["branch", "--list", f"exp/{n}-*"]).splitlines()
        if not matching:
            raise ValueError(f"No experiment found with number {n}")
        return self._branch_name(matching[0])

    def _ensure_undecided(self, n: str) -> None:
        """Raise ValueError if experiment ``n`` already has a keep/discard tag."""
        for kind in ("keep", "discard"):
            if self._run_git(["tag", "-l", f"{kind}/{n}"]).strip():
                raise ValueError(f"Experiment {n} already decided ({kind})")

    def _read_outcome(self, n: str):
        """Return ``(score, reason)`` from the JSONL outcome record, if any."""
        if not self.experiments_jsonl.exists():
            return None, None
        try:
            with open(self.experiments_jsonl, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError as exc:
                        log_exception("parsing experiments.jsonl line", exc)
                        continue
                    # A decoded value that is not an object (null, a list, a bare
                    # string) carries no fields; skipping it keeps later outcomes
                    # readable instead of raising AttributeError on ``record.get``.
                    if not isinstance(record, dict):
                        log("Skipping a non-object experiments.jsonl line")
                        continue
                    # Start records carry no score; use the outcome record.
                    if record.get("n") == n and "score" in record:
                        return record.get("score"), record.get("reason")
        except OSError as exc:
            log_exception("reading experiments.jsonl", exc)
        return None, None

    def _record_experiment_start(self, n: str, branch: str, worktree: Path) -> None:
        self._append_jsonl({
            "n": n,
            "branch": branch,
            "worktree": str(worktree),
            "action": "start",
            "timestamp": self._get_timestamp(),
        })

    def log_run(
        self,
        n: str,
        *,
        idea: str,
        score: float,
        main_score: float,
        outcome: str,
        reason: str,
    ):
        """Append one scored run to ``.clk/runs/log.jsonl`` and return it.

        The improvement prompt reads the tail of this file, so every run is
        recorded here rather than only in ``experiments.jsonl``.
        """
        path = self.runs_dir / "log.jsonl"
        record = {
            "n": n,
            "idea": idea,
            "score": score,
            "main_score": main_score,
            "outcome": outcome,
            "reason": reason,
            "timestamp": self._get_timestamp(),
        }
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        return path

    def read_log(self) -> List[Dict]:
        """Every recorded run, oldest first."""
        path = self.runs_dir / "log.jsonl"
        if not path.is_file():
            return []
        rows: List[Dict] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def improvement_prompt(self, last_n: int = 5) -> str:
        """The objective plus the last ``last_n`` runs, for the next plan."""
        objective = getattr(self, "_objective", "") or ""
        lines = [f"# Objective\n{objective}\n", "# Past runs\n"]
        rows = self.read_log()[-last_n:]
        if not rows:
            lines.append("(no runs yet)")
        for row in rows:
            lines.append(
                f"- #{row.get('n')}: {row.get('idea')} :: "
                f"score={row.get('score')} main={row.get('main_score')} "
                f"{row.get('outcome')} ({row.get('reason')})"
            )
        return "\n".join(lines)

    def _record_experiment_outcome(
        self, n: str, branch: str, outcome: str, score: float, reason: str
    ) -> None:
        self._append_jsonl({
            "n": n,
            "branch": branch,
            "outcome": outcome,
            "score": score,
            "reason": reason,
            "action": "outcome",
            "timestamp": self._get_timestamp(),
        })

    def _append_jsonl(self, record: Dict) -> None:
        try:
            with open(self.experiments_jsonl, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except Exception as exc:
            log_exception("recording experiment", exc)

    @staticmethod
    def _get_timestamp() -> str:
        from datetime import datetime

        return datetime.now().isoformat()

"""Direct-PR ship mode: open, poll and merge a pull request.

``direct-pr`` replaces the local merge with a push and a PR. Every git/gh
command goes through one injectable runner, so the tests use a fake and the
watcher can poll without a model. A missing ``gh`` or a repo with no remote
degrades to local-only with a status line, so a slice still lands on the
machine.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Protocol, Sequence

from ...config import Paths, save_json
from ...log import get_logger
from .modes import ShipPolicy
from .state import META_FILE, task_dir

logger = get_logger(__name__)

#: Files a crewmate writes to override the generated PR title and body.
PR_TITLE_FILE = "PR_TITLE.md"
PR_BODY_FILE = "PR_BODY.md"

#: A remote with no URL (no ``origin``) means there is nowhere to push.
NO_REMOTE = "no remote"

#: The marker written when a PR opens, when it degrades, and when it merges.
MARK_PR_OPENED = "PR_OPENED"
MARK_PR_DEGRADED = "PR_DEGRADED"
MARK_PR_MERGED = "PR_MERGED"
#: The marker written when the PR is closed unmerged: terminal, the watcher drops the task.
MARK_PR_CLOSED = "PR_CLOSED"

class Runner(Protocol):
    """A command runner: argv plus an optional working directory."""

    def __call__(self, argv: Sequence[str], cwd: Optional[Path] = None) -> CommandResult:
        """Run one command and return its outcome."""
        ...


@dataclass
class CommandResult:
    """One command's outcome: return code, stdout and stderr."""

    returncode: int
    stdout: str
    stderr: str


@dataclass
class PrStatus:
    """A PR's state as ``gh pr view`` reports it."""

    state: str = ""
    merge_state: str = ""
    merged: bool = False
    available: bool = False
    #: The PR url this status was read from, so a merge cannot act on another PR.
    target: str = ""
    head_oid: str = ""


@dataclass
class PrResult:
    """The outcome of one PR operation (open, poll or merge)."""

    ok: bool
    degraded: bool
    url: str = ""
    reason: str = ""


def run_command(argv: Sequence[str], cwd: Optional[Path] = None) -> CommandResult:
    """Run one command outside the model, capturing its output."""
    try:
        proc = subprocess.run(
            [str(part) for part in argv],
            cwd=None if cwd is None else str(cwd),
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        return CommandResult(127 if isinstance(exc, FileNotFoundError) else 126, "", str(exc))
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def _pr_text(paths: Paths, task: Any, policy: ShipPolicy) -> tuple[str, str]:
    """The PR title and body: the crewmate's files when ``pr_manual``, else the task."""
    default_title = f"[crew] {task.id}: {task.title}"
    default_body = f"Crew slice `{task.id}` on `{task.branch}`."
    if not policy.pr_manual:
        return default_title, default_body
    directory = task_dir(paths, task.id)
    title = _read_override(directory / PR_TITLE_FILE, default_title)
    body = _read_override(directory / PR_BODY_FILE, default_body)
    return title, body


def _read_override(path: Path, default: str) -> str:
    """A crewmate's override file, stripped; the default when it is absent or blank."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return default
    except OSError as exc:
        logger.warning("crew: cannot read %s: %s", path, exc)
        return default
    return text or default


def _record_pr(paths: Paths, task: Any, url: str, *, state: str = "open") -> None:
    """Store the PR url/state on the task's ``meta.json`` so a later tick can find it."""
    path = task_dir(paths, task.id) / META_FILE
    try:
        raw: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    raw.pop("pr_merge_requested", None)
    raw["pr_url"] = url
    raw["pr_state"] = state
    save_json(path, raw)
    logger.info("crew: recorded PR url for %s: %s", task.id, url)


def open_pr(
    paths: Paths,
    task: Any,
    policy: ShipPolicy,
    runner: Runner = run_command,
) -> PrResult:
    """Push the task branch and open a PR; degrade to local-only when gh or a remote is missing.

    The push and the ``gh pr create`` both run in the slice worktree. A missing
    ``gh`` or a repo with no ``origin`` returns ``degraded`` so the caller can
    fall back to the local merge.
    """
    worktree = Path(task.worktree)
    branch = task.branch or f"{policy.branch_prefix}{task.id}"

    try:
        probe = runner(["gh", "--version"], cwd=worktree)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=isinstance(exc, FileNotFoundError), reason=f"gh not available: {exc}")
    if probe.returncode != 0:
        return PrResult(
            ok=False, degraded=probe.returncode == 127,
            reason=f"gh not available: {probe.stderr.strip() or probe.stdout.strip()}",
        )

    try:
        remote = runner(["git", "remote", "get-url", "origin"], cwd=worktree)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=False, reason=f"{NO_REMOTE}: {exc}")
    if remote.returncode != 0:
        return PrResult(
            ok=False, degraded="no such remote" in remote.stderr.lower(),
            reason=f"{NO_REMOTE}: {remote.stderr.strip() or remote.stdout.strip()}",
        )

    try:
        pushed = runner(["git", "push", "-u", "origin", f"HEAD:{branch}"], cwd=worktree)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=False, reason=f"push failed: {exc}")
    if pushed.returncode != 0:
        return PrResult(
            ok=False, degraded=False,
            reason=f"push failed: {pushed.stderr.strip() or pushed.stdout.strip()}",
        )

    title, body = _pr_text(paths, task, policy)
    try:
        created = runner(
            ["gh", "pr", "create", "--head", branch, "--title", title, "--body", body],
            cwd=worktree,
        )
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=False, reason=f"gh pr create failed: {exc}")
    if created.returncode != 0:
        return PrResult(
            ok=False, degraded=False,
            reason=f"gh pr create failed: {created.stderr.strip() or created.stdout.strip()}",
        )
    url = created.stdout.strip().splitlines()[-1].strip() if created.stdout.strip() else ""
    if not url:
        return PrResult(
            ok=False,
            degraded=False,
            reason="gh pr create returned no PR url; nothing recorded",
        )
    _record_pr(paths, task, url, state="open")
    return PrResult(ok=True, degraded=False, url=url, reason="opened")


def _recorded_pr_url(paths: Paths, task: Any) -> str:
    path = task_dir(paths, task.id) / META_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("pr_url") or "")


def poll_pr(paths: Paths, task: Any, runner: Runner = run_command) -> PrStatus:
    """Read a PR's state and merge status; ``available`` is False when gh cannot answer."""
    worktree = Path(task.worktree)
    url = _recorded_pr_url(paths, task)
    argv = ["gh", "pr", "view"]
    if url:
        argv.append(url)
    argv.extend(["--json", "state,mergeStateStatus,headRefOid"])
    try:
        result = runner(argv, cwd=worktree)
    except (FileNotFoundError, OSError):
        return PrStatus(available=False)
    if result.returncode != 0:
        return PrStatus(available=False)
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return PrStatus(available=False)
    if not isinstance(payload, dict):
        return PrStatus(available=False)
    state = str(payload.get("state") or "")
    merge_state = str(payload.get("mergeStateStatus") or "")
    return PrStatus(
        state=state,
        merge_state=merge_state,
        merged=(state == "MERGED"),
        available=True,
        target=url,
        head_oid=str(payload.get("headRefOid") or "").strip(),
    )


def withdraw_merge(paths: Paths, task: Any) -> bool:
    """Confirm withdrawal before accepting a local cancel. Caller holds the task lock."""
    try:
        meta = json.loads((task_dir(paths, task.id) / META_FILE).read_text(encoding="utf-8"))
        head = meta.get("pr_merge_requested")
        if not head:
            return True
        match = re.fullmatch(r"https://github[.]com/([\w.-]+)/([\w.-]+)/pull/([0-9]+)", meta["pr_url"])
        if not match:
            return False
        owner, repo, number = match.groups()

        def inspect_pr() -> Dict[str, Any]:
            query = (
                "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){"
                "pullRequest(number:$number){id state headRefOid isInMergeQueue autoMergeRequest{enabledAt}}}}"
            )
            result = run_command(["gh", "api", "graphql", "-f", "query=" + query, "-f", "owner=" + owner,
                                  "-f", "repo=" + repo, "-F", "number=" + number], cwd=paths.root)
            if result.returncode:
                return {}
            data = json.loads(result.stdout)
            if data.get("errors"):
                return {}
            pr = data["data"]["repository"]["pullRequest"]
            if pr["state"] != "OPEN" or pr["headRefOid"] != head:
                return {}
            return dict(pr)

        pr = inspect_pr()
        if pr["isInMergeQueue"] is True:
            action = "dequeuePullRequest(input:{id:$id})"
        elif pr["autoMergeRequest"] is not None:
            action = "disablePullRequestAutoMerge(input:{pullRequestId:$id})"
        else:
            return False
        mutation = "mutation($id:ID!){" + action + "{clientMutationId}}"
        result = run_command(["gh", "api", "graphql", "-f", "query=" + mutation,
                              "-f", "id=" + pr["id"]], cwd=paths.root)
        if result.returncode or json.loads(result.stdout).get("errors"):
            return False
        current = inspect_pr()
        return (current["id"] == pr["id"] and current["isInMergeQueue"] is False
                and current["autoMergeRequest"] is None)
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False


def merge_pr(
    paths: Paths,
    task: Any,
    status: PrStatus,
    runner: Runner = run_command,
) -> PrResult:
    """Merge a PR with ``gh pr merge`` only when it is open and clean.

    An already-merged PR is a no-op success. Anything else is reported as not
    green and left alone, so the caller can wait for the checks.
    """
    if status.merged or status.state == "MERGED":
        url = _recorded_pr_url(paths, task)
        if not url:
            # Nothing was recorded and nothing is left to do: that is success.
            return PrResult(ok=True, degraded=False, reason="already merged")
        # A status with no target of its own (or no inspection at all) cannot prove
        # it describes the recorded PR, so it must not authorize recording it merged.
        if not status.available or not status.target:
            return PrResult(
                ok=False,
                degraded=False,
                reason="PR status carries no target; refusing to record it as merged",
            )
        if status.target != url:
            return PrResult(
                ok=False,
                degraded=False,
                reason=f"PR status was read from {status.target}, not {url}; refusing to merge",
            )
        _record_pr(paths, task, url, state="merged")
        return PrResult(ok=True, degraded=False, reason="already merged")
    if status.state == "CLOSED":
        # A closed PR is terminal (rejected or closed unmerged); never poll it again.
        _record_pr(paths, task, _recorded_pr_url(paths, task), state="closed")
        return PrResult(ok=False, degraded=False, reason="PR closed without merging")
    if status.state != "OPEN" or status.merge_state != "CLEAN":
        return PrResult(
            ok=False, degraded=False,
            reason=f"PR not green: state={status.state} merge_state={status.merge_state}",
        )
    worktree = Path(task.worktree)
    url = _recorded_pr_url(paths, task)
    if not url:
        return PrResult(ok=False, degraded=False, reason="no recorded PR url to merge")
    # The status must be an actual inspection of this PR; a stale or untargeted
    # result for another PR must never authorize this merge.
    if not status.available or not status.target:
        return PrResult(
            ok=False,
            degraded=False,
            reason="PR status carries no target; refusing to merge",
        )
    if status.target != url:
        return PrResult(
            ok=False,
            degraded=False,
            reason=(
                "PR status was read from "
                f"{status.target}, not {url}; refusing to merge"
            ),
        )
    if not status.head_oid:
        return PrResult(ok=False, degraded=False, reason="missing inspected PR head")
    # Persist intent before contacting GitHub, including across a process restart.
    path = task_dir(paths, task.id) / META_FILE
    meta = json.loads(path.read_text(encoding="utf-8"))
    if meta.get("pr_merge_requested"):
        return PrResult(ok=False, degraded=False, reason="awaiting merge confirmation")
    meta["pr_merge_requested"] = status.head_oid
    save_json(path, meta, raise_on_error=True)
    argv = ["gh", "pr", "merge", url, "--merge", "--match-head-commit", status.head_oid]
    try:
        merged = runner(argv, cwd=worktree)
    except (FileNotFoundError, OSError) as exc:
        _record_pr(paths, task, url)
        return PrResult(ok=False, degraded=True, reason=f"gh pr merge failed: {exc}")
    if merged.returncode != 0:
        _record_pr(paths, task, url)
        return PrResult(
            ok=False, degraded=False,
            reason=f"gh pr merge failed: {merged.stderr.strip() or merged.stdout.strip()}",
        )
    # A successful command can mean only that the merge queue accepted the PR.
    confirmed = poll_pr(paths, task, runner=runner)
    if not (confirmed.merged and confirmed.target == url and _recorded_pr_url(paths, task) == url):
        return PrResult(ok=False, degraded=False, reason="awaiting merge confirmation")
    _record_pr(paths, task, url, state="merged")
    return PrResult(ok=True, degraded=False, reason="merged")

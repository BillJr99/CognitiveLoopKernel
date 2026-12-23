"""Direct-PR ship mode: open, poll and merge a pull request.

``direct-pr`` replaces the local merge with a push and a PR. Every git/gh
command goes through one injectable runner, so the tests use a fake and the
watcher can poll without a model. A missing ``gh`` or a repo with no remote
degrades to local-only with a status line, so a slice still lands on the
machine.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import fcntl
import json
import math
import re
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Protocol, Sequence
from urllib.parse import urlsplit

from ...config import Paths, save_json
from ...log import get_logger
from .modes import ShipPolicy
from .state import META_FILE, append_status, task_dir

logger = get_logger(__name__)

#: Files a crewmate writes to override the generated PR title and body.
PR_TITLE_FILE = "PR_TITLE.md"
PR_BODY_FILE = "PR_BODY.md"

#: A remote with no URL (no ``origin``) means there is nowhere to push.
NO_REMOTE = "no remote"

#: The markers written as a PR moves through open, poll, merge or give up.
MARK_PR_OPENED = "PR_OPENED"
MARK_PR_DEGRADED = "PR_DEGRADED"
MARK_PR_LOST = "PR_LOST"
MARK_PR_SKIPPED = "PR_SKIPPED"
MARK_PR_MERGED = "PR_MERGED"
#: A PR whose checks are not green yet; recorded once while the watcher waits.
MARK_PR_WAITING = "PR_WAITING"
#: A crewmate's title/body file that exists but could not be read, so the generated text was used.
MARK_PR_TEXT_FALLBACK = "PR_TEXT_FALLBACK"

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

    def note(path: Path, exc: OSError) -> None:
        append_status(paths, task.id, MARK_PR_TEXT_FALLBACK, f"{path.name}: {exc}")

    title = _read_override(directory / PR_TITLE_FILE, default_title, note=note)
    body = _read_override(directory / PR_BODY_FILE, default_body, note=note)
    return title, body


def _read_override(
    path: Path,
    default: str,
    *,
    note: Optional[Callable[[Path, OSError], None]] = None,
) -> str:
    """A crewmate's override file, stripped; the default when it is absent or blank.

    A file that exists but cannot be read is reported through ``note`` (a status
    line) as well as the log, so the fallback to the generated text is visible.
    """
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return default
    except OSError as exc:
        logger.warning("crew: cannot read %s: %s", path, exc)
        if note is not None:
            note(path, exc)
        return default
    return text or default


@contextmanager
def _pr_lock(paths: Paths, task: Any) -> Iterator[None]:
    """Serialize PR updates across processes, even when save_json replaces meta.json."""
    directory = task_dir(paths, task.id)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".pr.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _record_pr(
    paths: Paths,
    task: Any,
    url: str,
    *,
    state: str = "open",
    pr_yolo: Optional[bool] = None,
) -> bool:
    """Store the PR url/state on the task's ``meta.json`` so a later tick can find it.

    ``pr_yolo`` records the merge policy that was in force when the PR opened, so
    a later tick does not have to re-read the project config.
    """
    with _pr_lock(paths, task):
        path = task_dir(paths, task.id) / META_FILE
        try:
            raw: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        if raw.get("pr_url") not in (None, "", url) and state in {"merged", "closed"}:
            return False
        raw.pop("pr_merge_requested", None)
        raw.pop("pr_merge_requested_at", None)
        raw["pr_url"] = url
        raw["pr_state"] = state
        if pr_yolo is not None:
            raw["pr_yolo"] = bool(pr_yolo)
        save_json(path, raw)
    logger.info("crew: recorded PR url for %s: %s", task.id, url)
    return True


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
    recorded = _recorded_pr_url(paths, task)
    if recorded:
        try:
            _origin_target(paths, recorded, runner)
        except (ValueError, OSError):
            return _unverified_pr(recorded)
        return PrResult(ok=True, degraded=False, url=recorded, reason="already opened")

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
    # Creation already succeeded. Keep the URL even when an SSH alias prevents verification.
    _record_pr(paths, task, url, state="open", pr_yolo=policy.yolo)
    try:
        _pr_target(url, remote.stdout)
    except ValueError:
        return _unverified_pr(url)
    return PrResult(ok=True, degraded=False, url=url, reason="opened")


def _unverified_pr(url: str) -> PrResult:
    return PrResult(ok=False, degraded=False, url=url, reason=f"Cannot verify PR host against origin: {url}")


def _recorded_pr_url(paths: Paths, task: Any) -> str:
    path = task_dir(paths, task.id) / META_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("pr_url") or "")


def poll_pr(
    paths: Paths,
    task: Any,
    runner: Runner = run_command,
    *,
    target: Optional[str] = None,
) -> PrStatus:
    """Read a PR's state and merge status; ``available`` is False when there is no target.

    The recorded PR url is the default target; an explicit ``target`` overrides it.
    Without either, ``gh pr view`` would fall back to the current branch, which can
    inspect a different PR, so the call is refused. The call runs from the repo
    root, not the slice worktree, so a worktree removed after the PR opened
    cannot turn the poll into a missing-directory failure.
    """
    url = target or _recorded_pr_url(paths, task)
    if not url:
        return PrStatus(available=False)
    argv = ["gh", "pr", "view", url, "--json", "state,mergeStateStatus,headRefOid"]
    try:
        result = runner(argv, cwd=paths.root)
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
    if state not in {"OPEN", "CLOSED", "MERGED"}:
        return PrStatus(available=False)
    merge_state = str(payload.get("mergeStateStatus") or "")
    return PrStatus(
        state=state,
        merge_state=merge_state,
        merged=(state == "MERGED"),
        available=True,
        target=url,
        head_oid=str(payload.get("headRefOid") or "").strip(),
    )


def _pr_target(url: str, origin: str) -> tuple[str, str, str, str]:
    """Validate the HTTPS PR target against an HTTPS, SSH or scp-style origin."""
    match = re.fullmatch(r"https://([A-Za-z0-9][A-Za-z0-9.-]*)/([\w.-]+)/([\w.-]+)/pull/([0-9]+)", url)
    if not match:
        raise ValueError("unsupported PR URL")
    host, owner, repo, number = match.groups()
    origin = origin.strip()
    if origin.startswith(("https://", "ssh://")):
        remote_host = urlsplit(origin).hostname
    else:
        scp = re.fullmatch(r"(?:[^@/:]+@)?([\w.-]+):.+", origin)
        remote_host = scp.group(1) if scp else None
    if not remote_host or remote_host.lower() != host.lower():
        raise ValueError("PR host differs from origin")
    return host.lower(), owner, repo, number


def _origin_target(paths: Paths, url: str, runner: Runner) -> tuple[str, str, str, str]:
    remote = runner(["git", "remote", "get-url", "origin"], cwd=paths.root)
    if remote.returncode:
        raise ValueError("origin unavailable")
    return _pr_target(url, remote.stdout)


def _inspect_merge(paths: Paths, url: str, runner: Runner) -> tuple[str, Dict[str, Any]]:
    """Read the recorded PR on its own host. Incomplete replies never mean idle."""
    host, owner, repo, number = _origin_target(paths, url, runner)
    query = (
        "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){"
        "pullRequest(number:$number){id state headRefOid isInMergeQueue autoMergeRequest{enabledAt}}}}"
    )
    result = runner(["gh", "api", "graphql", "--hostname", host, "-f", "query=" + query, "-f", "owner=" + owner,
                     "-f", "repo=" + repo, "-F", "number=" + number], cwd=paths.root)
    if result.returncode:
        raise ValueError("PR lookup failed")
    data = json.loads(result.stdout)
    if data.get("errors"):
        raise ValueError("PR query failed")
    pr = data["data"]["repository"]["pullRequest"]
    if not pr["id"] or pr["state"] not in {"OPEN", "MERGED", "CLOSED"}:
        raise ValueError("unknown PR state")
    if pr["state"] == "OPEN" and (
        not isinstance(pr["isInMergeQueue"], bool) or "autoMergeRequest" not in pr
    ):
        raise ValueError("unknown merge state")
    return host, dict(pr)


def _idle(pr: Dict[str, Any]) -> bool:
    return pr["state"] == "OPEN" and not pr["isInMergeQueue"] and pr["autoMergeRequest"] is None


def _settling_seconds(meta: Dict[str, Any]) -> int:
    """An idle queue may not yet reflect an in-flight merge request."""
    stamp = meta.get("pr_merge_requested_at")
    if not meta.get("pr_merge_requested") or isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return 0
    now = time.time()
    if not now - 10 < stamp <= now:
        return 0
    return math.ceil(10 - (now - stamp))


def withdraw_merge(paths: Paths, task: Any) -> str:
    """Reconcile even older PRs that have no intent marker. Caller holds the task lock."""
    try:
        meta = json.loads((task_dir(paths, task.id) / META_FILE).read_text(encoding="utf-8"))
        url = meta.get("pr_url") or meta.get("pr")
        if not url:
            return "unknown" if meta.get("pr_merge_requested") else "clear"
        host, pr = _inspect_merge(paths, url, run_command)
        remaining = _settling_seconds(meta)
        if _idle(pr) and remaining:
            unit = "second" if remaining == 1 else "seconds"
            return f"Merge request still settling, try again in {remaining} {unit}."
        if pr["state"] == "OPEN" and not _idle(pr):
            if pr["isInMergeQueue"]:
                action = "dequeuePullRequest(input:{id:$id})"
            else:
                action = "disablePullRequestAutoMerge(input:{pullRequestId:$id})"
            mutation = "mutation($id:ID!){" + action + "{clientMutationId}}"
            # Even a failed reply may have taken effect. Verify on GitHub.
            run_command(["gh", "api", "graphql", "--hostname", host, "-f", "query=" + mutation,
                         "-f", "id=" + pr["id"]], cwd=paths.root)
            _, current = _inspect_merge(paths, url, run_command)
            if current["id"] != pr["id"]:
                return "unknown"
            pr = current
        if pr["state"] == "MERGED":
            _record_pr(paths, task, url, state="merged")
            return "merged"
        if pr["state"] == "CLOSED" or _idle(pr):
            _record_pr(paths, task, url, state=pr["state"].lower())
            return "clear"
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return "unknown"
    return "unknown"


def merge_pr(
    paths: Paths,
    task: Any,
    status: PrStatus,
    runner: Runner = run_command,
    *,
    target: Optional[str] = None,
) -> PrResult:
    """Merge a PR with ``gh pr merge`` only when it is open and clean.

    An already-merged PR is a no-op success. Anything else is reported as not
    green and left alone, so the caller can wait for the checks.
    """
    recorded = _recorded_pr_url(paths, task)
    url = target or recorded
    if not url and (status.merged or status.state == "MERGED"):
        return PrResult(ok=True, degraded=False, reason="already merged")
    if status.state not in {"MERGED", "CLOSED"} and not status.merged and (
        status.state != "OPEN" or status.merge_state != "CLEAN"
    ):
        return PrResult(ok=False, degraded=False,
                        reason=f"PR not green: state={status.state} merge_state={status.merge_state}")
    if not url:
        return PrResult(ok=False, degraded=False, reason="no recorded PR url to merge")
    if not status.available or not status.target:
        return PrResult(ok=False, degraded=False, reason="PR status carries no target; refusing to merge")
    if status.target != url or (recorded and recorded != url):
        return PrResult(ok=False, degraded=False,
                        reason=f"PR status was read from {status.target}, not {recorded or url}; refusing to merge")
    if status.merged or status.state == "MERGED":
        if not _record_pr(paths, task, url, state="merged"):
            return PrResult(ok=False, degraded=False, reason="tracked PR changed")
        return PrResult(ok=True, degraded=False, reason="already merged")
    if status.state == "CLOSED":
        _record_pr(paths, task, url, state="closed")
        return PrResult(ok=False, degraded=False, reason="PR closed without merging")
    if not status.head_oid:
        return PrResult(ok=False, degraded=False, reason="missing inspected PR head")
    # Persist intent before contacting GitHub, including across a process restart.
    path = task_dir(paths, task.id) / META_FILE
    meta = json.loads(path.read_text(encoding="utf-8"))
    if meta.get("pr_merge_requested"):
        try:
            _, pr = _inspect_merge(paths, url, runner)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return PrResult(ok=False, degraded=False, reason="cannot verify pending merge")
        if pr["state"] == "MERGED":
            if not _record_pr(paths, task, url, state="merged"):
                return PrResult(ok=False, degraded=False, reason="tracked PR changed")
            return PrResult(ok=True, degraded=False, reason="already merged")
        if not _idle(pr) or _settling_seconds(meta) or pr.get("headRefOid") != status.head_oid:
            return PrResult(ok=False, degraded=False, reason="awaiting merge confirmation")
    else:
        try:
            _origin_target(paths, url, runner)
        except (ValueError, OSError):
            return _unverified_pr(url)
    with _pr_lock(paths, task):
        meta = json.loads(path.read_text(encoding="utf-8"))
        if meta.get("pr_url") not in (None, "", url):
            return PrResult(ok=False, degraded=False, reason="tracked PR changed")
        meta["pr_url"] = url
        meta["pr_merge_requested"] = status.head_oid
        meta["pr_merge_requested_at"] = time.time()
        save_json(path, meta, raise_on_error=True)
    argv = ["gh", "pr", "merge", url, "--merge", "--match-head-commit", status.head_oid]
    try:
        merged = runner(argv, cwd=paths.root)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=True, reason=f"gh pr merge failed: {exc}")
    if merged.returncode != 0:
        return PrResult(
            ok=False, degraded=False,
            reason=f"gh pr merge failed: {merged.stderr.strip() or merged.stdout.strip()}",
        )
    # A successful command can mean only that the merge queue accepted the PR.
    if _recorded_pr_url(paths, task) != url:
        return PrResult(ok=False, degraded=False, reason="tracked PR changed")
    confirmed = poll_pr(paths, task, runner=runner, target=url)
    if not (confirmed.merged and confirmed.target == url and _recorded_pr_url(paths, task) == url):
        return PrResult(ok=False, degraded=False, reason="awaiting merge confirmation")
    if not _record_pr(paths, task, url, state="merged"):
        return PrResult(ok=False, degraded=False, reason="tracked PR changed")
    return PrResult(ok=True, degraded=False, reason="merged")

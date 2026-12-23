"""Telegram bot entry point for CLK.

Run via ``clk-telegram-bot`` (console script) or ``python -m
clk_harness.integrations.telegram.bot``. Long-polls Telegram, dispatches
commands to the local CLK REST API, and pushes live activity-log events
to subscribed chats.

Environment variables:
    CLK_TELEGRAM_BOT_TOKEN     - bot token from @BotFather (required)
    CLK_TELEGRAM_ALLOWED_USERS - comma-separated numeric user IDs
    CLK_API_HOST / CLK_API_PORT - where the local REST API is listening
    CLK_TELEGRAM_WORKSPACE     - default workspace ID for commands
    CLK_TELEGRAM_ACTIVITY_LOG  - explicit path to activity.jsonl (else
                                 auto-detected per workspace)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Set

from ...config import Paths
from .auth import is_allowed, load_allowlist
from .clk_client import CLKClient, default_base_url
from .formatters import TELEGRAM_MAX, chunk, code_block, format_bearings, format_overnight_summary, redact_token, tail
from .streamer import Coalescer, format_event, interesting_events

log = logging.getLogger("clk.telegram")

# python-telegram-bot is an optional dependency. Import lazily so that
# importing this module for unit tests (which mock out the bot) does not
# require the package to be installed.
try:  # pragma: no cover
    from telegram.ext import (
        ApplicationBuilder,
        CommandHandler,
        MessageHandler,
        filters,
    )

    _PTB_AVAILABLE = True
except BaseException:  # pragma: no cover
    # Catch broadly: importing python-telegram-bot pulls in cryptography,
    # which can fail with pyo3_runtime.PanicException on misconfigured
    # systems. We treat any import-time failure as "not available" so the
    # rest of the module (and --check-config) still works.
    _PTB_AVAILABLE = False


HELP_TEXT = """\
CLK Telegram bot commands:
  /help                 - this message
  /status               - workspaces + recent task summary
  /run <objective>      - kick off a single CLK run
  /loop [args]          - kick off the Ralph/autoresearch loop
  /overnight <obj>|stop|status - run, stop, or inspect an overnight loop
  /plan <topic>         - run the planning workflow
  /idea <text>          - capture an idea
  /cancel [task_id]     - cancel a running task (latest if omitted)
  /tail [N]             - last N activity-log events (default 20)
  /ahoy                 - crew recap since your last message plus open decisions
  /bearings [file]      - four-section crew digest (Fleet / Needs you / Recently done / Next)
  /quiet [off]          - suppress routine crew wakes in chat
  /afk [off]            - route escalations to Telegram/log while away
  /crew                 - list crew tasks: state, backend, branch, PR
  /subscribe            - start receiving live event pushes here
  /unsubscribe          - stop pushes
  /workspace <id>       - set default workspace for this chat
Plain text (no slash) is treated as /run <text>.
"""


# ---------------------------------------------------------------------------
# Bot-wide state container
# ---------------------------------------------------------------------------


class BotState:
    def __init__(
        self,
        client: CLKClient,
        allowlist: Set[int],
        *,
        workspace: Optional[str],
        activity_log: Optional[Path],
        token: Optional[str] = None,
    ) -> None:
        self.client = client
        self.allowlist = allowlist
        self.workspace = workspace
        self.activity_log = activity_log
        self.token = token
        self.subscribers: Set[int] = set()
        self.chat_workspace: dict[int, str] = {}
        self.last_task_id: Optional[str] = None

    def workspace_for(self, chat_id: int) -> Optional[str]:
        return self.chat_workspace.get(chat_id, self.workspace)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _reply(update, text: str, *, token: Optional[str] = None) -> None:
    """Reply, redacting any bot token and chunking to Telegram limits."""
    body = redact_token(text, token)
    for piece in chunk(body, TELEGRAM_MAX):
        await update.effective_chat.send_message(piece)


def _state(context) -> BotState:
    return context.application.bot_data["state"]


def _user_id(update) -> Optional[int]:
    if update is None or update.effective_user is None:
        return None
    return update.effective_user.id


async def _watch_overnight_completion(
    state: BotState,
    chat: Any,
    workspace: str,
    run_name: str,
    run_id: str,
    *,
    poll_interval: float = 30.0,
    max_hours: float = 8.0,
    margin_seconds: float = 1800.0,
    max_attempts: Optional[int] = None,
    clock: Any = time.monotonic,
    sleep: Any = asyncio.sleep,
) -> None:
    """Poll a started run and send its summary when this run's id appears.

    The run name is reused, so the previous run's ``end-state.json`` is still there when a
    new run starts. Only an end state carrying the run id this start returned is this run's;
    anything else is ignored. The wait is bounded by the run's ``max_hours`` budget plus a
    safety margin (or ``max_attempts`` when explicitly provided) so a failed launch cannot
    poll forever while long runs still deliver their completion summary.
    """
    deadline = clock() + max(0.0, float(max_hours)) * 3600.0 + max(0.0, float(margin_seconds))
    attempts = 0
    while True:
        if max_attempts is not None:
            if attempts >= max_attempts:
                return
        elif clock() >= deadline:
            return
        attempts += 1
        await sleep(poll_interval)
        try:
            r = await state.client._c().get(
                f"/api/workspaces/{workspace}/overnight",
                params={"run_name": run_name},
            )
            r.raise_for_status()
            data = r.json()
        except Exception as exc:  # a transient API error is not the end of the run
            log.warning("overnight completion watch for %s failed: %s", run_name, exc)
            continue
        end_state = data.get("end_state")
        if isinstance(end_state, dict) and end_state.get("run_id") == run_id:
            summary = format_overnight_summary(end_state, run_name=run_name, token=state.token)
            try:
                await chat.send_message(redact_token(summary, state.token))
            except Exception as exc:
                log.warning(
                    "overnight completion notice to chat %s failed: %s",
                    getattr(chat, "id", "?"),
                    exc,
                )
            return


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


async def cmd_start(update, context) -> None:  # pragma: no cover - thin wrapper
    state = _state(context)
    uid = _user_id(update)
    allowed = is_allowed(uid, state.allowlist)
    if allowed:
        await _reply(
            update,
            f"Hello! You are user ID `{uid}` and are allowlisted.\n\n{HELP_TEXT}",
            token=state.token,
        )
    else:
        await _reply(
            update,
            f"Your user ID is `{uid}`. Ask the operator to add it to "
            "CLK_TELEGRAM_ALLOWED_USERS to use this bot.",
            token=state.token,
        )


async def cmd_help(update, context) -> None:  # pragma: no cover
    await _reply(update, HELP_TEXT, token=_state(context).token)


async def cmd_status(update, context) -> None:  # pragma: no cover
    state = _state(context)
    try:
        ws = await state.client.list_workspaces()
        lines = ["Workspaces:"]
        for w in ws[:20]:
            lines.append(f"  - {w.get('id') or w.get('name') or w}")
        lines.append(f"\nDefault workspace: {state.workspace_for(update.effective_chat.id) or '(none)'}")
        lines.append(f"Last task: {state.last_task_id or '(none)'}")
        await _reply(update, "\n".join(lines), token=state.token)
    except Exception as exc:
        await _reply(update, f"Error contacting CLK API: {exc}", token=state.token)


async def _start_command(update, context, command: str, args_text: str) -> None:
    state = _state(context)
    chat_id = update.effective_chat.id
    workspace = state.workspace_for(chat_id)
    if not workspace:
        try:
            ws = await state.client.create_workspace()
            workspace = ws.get("id") or ws.get("workspace_id") or ws.get("name")  # type: ignore[assignment]
            state.chat_workspace[chat_id] = workspace  # type: ignore[assignment]
        except Exception as exc:
            await _reply(update, f"No workspace and could not create one: {exc}", token=state.token)
            return
    args = [a for a in args_text.strip().split() if a] if args_text else []
    try:
        resp = await state.client.start_task(workspace, command, args=args)  # type: ignore[arg-type]
        task_id = resp.get("task_id") or resp.get("id") or "?"
        state.last_task_id = task_id
        await _reply(
            update,
            f"Started `{command}` in `{workspace}` (task `{task_id}`).",
            token=state.token,
        )
    except Exception as exc:
        await _reply(update, f"Failed to start `{command}`: {exc}", token=state.token)


async def cmd_run(update, context) -> None:  # pragma: no cover
    text = " ".join(context.args) if context.args else ""
    await _start_command(update, context, "run", text)


async def cmd_loop(update, context) -> None:  # pragma: no cover
    text = " ".join(context.args) if context.args else ""
    await _start_command(update, context, "loop", text)


async def cmd_overnight(update, context) -> None:  # pragma: no cover
    state = _state(context)
    chat_id = update.effective_chat.id
    workspace = state.workspace_for(chat_id)
    if not workspace:
        await _reply(update, "No workspace selected. Use /workspace <id> first.", token=state.token)
        return
    args = list(context.args or [])
    sub = args[0].lower() if args else "status"
    try:
        if sub == "stop":
            run_name = args[1] if len(args) > 1 else "nightly"
            r = await state.client._c().post(
                f"/api/workspaces/{workspace}/overnight/stop",
                json={"run_name": run_name},
            )
            r.raise_for_status()
            await _reply(update, f"Overnight stop requested for `{run_name}` in `{workspace}`.", token=state.token)
            return
        if sub == "status":
            run_name = args[1] if len(args) > 1 else "nightly"
            r = await state.client._c().get(
                f"/api/workspaces/{workspace}/overnight",
                params={"run_name": run_name},
            )
            r.raise_for_status()
            data = r.json()
            end_state = data.get("end_state")
            if isinstance(end_state, dict):
                summary = format_overnight_summary(end_state, run_name=run_name, token=state.token)
                await _reply(update, summary, token=state.token)
            else:
                status = data.get("status", "idle")
                await _reply(update, f"Overnight `{run_name}` in `{workspace}`: {status}", token=state.token)
            return
        objective = " ".join(args).strip()
        r = await state.client._c().post(
            f"/api/workspaces/{workspace}/overnight",
            json={"objective": objective},
        )
        r.raise_for_status()
        data = r.json()
        run_name = str(data.get("run_name") or "nightly")
        run_id = str(data.get("run_id") or "")
        # The POST response never carries this run's end state (the previous run's file is
        # still there), so report the start and let the watcher correlate by run id.
        await _reply(update, f"Overnight `{run_name}` in `{workspace}`: started", token=state.token)
        if run_id:
            asyncio.create_task(
                _watch_overnight_completion(state, update.effective_chat, workspace, run_name, run_id)
            )
    except Exception as exc:
        await _reply(update, f"Overnight error: {exc}", token=state.token)


async def cmd_plan(update, context) -> None:  # pragma: no cover
    text = " ".join(context.args) if context.args else ""
    await _start_command(update, context, "plan", text)


async def cmd_idea(update, context) -> None:  # pragma: no cover
    text = " ".join(context.args) if context.args else ""
    await _start_command(update, context, "idea", text)


async def cmd_cancel(update, context) -> None:  # pragma: no cover
    state = _state(context)
    tid = (context.args[0] if context.args else None) or state.last_task_id
    if not tid:
        await _reply(update, "No task to cancel.", token=state.token)
        return
    try:
        await state.client.cancel_task(tid)
        await _reply(update, f"Cancelled task `{tid}`.", token=state.token)
    except Exception as exc:
        await _reply(update, f"Cancel failed: {exc}", token=state.token)


async def cmd_tail(update, context) -> None:  # pragma: no cover
    state = _state(context)
    n = 20
    if context.args:
        try:
            n = max(1, min(200, int(context.args[0])))
        except ValueError:
            pass
    path = state.activity_log
    if path is None or not path.exists():
        await _reply(update, "No activity log available.", token=state.token)
        return
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        last = tail(fh, n)
    text = code_block("".join(last) or "(empty)")
    await _reply(update, text, token=state.token)


async def cmd_ahoy(update, context) -> None:  # pragma: no cover
    state = _state(context)
    paths = _crew_paths(state, update.effective_chat.id)
    if paths is None:
        await _reply(update, "No workspace set. Use /workspace <id>.", token=state.token)
        return
    from ...orchestration.crew.digest import ahoy

    await _reply(update, code_block(ahoy(paths).text.rstrip()), token=state.token)


async def cmd_bearings(update, context) -> None:  # pragma: no cover
    state = _state(context)
    paths = _crew_paths(state, update.effective_chat.id)
    if paths is None:
        await _reply(update, "No workspace set. Use /workspace <id>.", token=state.token)
        return
    from ...orchestration.crew.digest import bearings, write_bearings_file

    arg = context.args[0] if context.args else ""
    if arg == "file":
        path = write_bearings_file(paths)
        await _reply(update, f"Bearings written to `{path}`.", token=state.token)
    elif arg:
        await _reply(update, "Usage: /bearings [file]", token=state.token)
    else:
        text = format_bearings(bearings(paths), token=state.token)
        await _reply(update, text, token=state.token)


async def cmd_quiet(update, context) -> None:  # pragma: no cover
    state = _state(context)
    paths = _crew_paths(state, update.effective_chat.id)
    if paths is None:
        await _reply(update, "No workspace set. Use /workspace <id>.", token=state.token)
        return
    from ...orchestration.crew.digest import set_mode

    arg = (context.args[0] if context.args else "").lower()
    if arg not in ("", "on", "off"):
        await _reply(update, "Usage: /quiet [off]", token=state.token)
        return
    mode = set_mode(paths, quiet=arg != "off")
    await _reply(update, f"quiet={'on' if mode.quiet else 'off'}", token=state.token)


async def cmd_afk(update, context) -> None:  # pragma: no cover
    state = _state(context)
    paths = _crew_paths(state, update.effective_chat.id)
    if paths is None:
        await _reply(update, "No workspace set. Use /workspace <id>.", token=state.token)
        return
    from ...orchestration.crew.digest import set_mode

    arg = (context.args[0] if context.args else "").lower()
    if arg not in ("", "on", "off"):
        await _reply(update, "Usage: /afk [off]", token=state.token)
        return
    mode = set_mode(paths, afk=arg != "off")
    await _reply(update, f"afk={'on' if mode.afk else 'off'}", token=state.token)


async def cmd_crew(update, context) -> None:  # pragma: no cover
    state = _state(context)
    paths = _crew_paths(state, update.effective_chat.id)
    if paths is None:
        await _reply(update, "No workspace set. Use /workspace <id>.", token=state.token)
        return
    from ...orchestration.crew.digest import bearings

    fleet = bearings(paths).fleet
    if not fleet:
        await _reply(update, "crew: no tasks", token=state.token)
        return
    lines = [f"crew: {len(fleet)} task(s)"]
    for entry in fleet:
        pr = _crew_pr(paths, str(entry["id"]))
        suffix = f" pr={pr}" if pr else ""
        lines.append(
            f"- {entry['id']} {entry['title']} [{entry['status']}] "
            f"backend={entry['backend']} branch={entry['branch']}{suffix}"
        )
    await _reply(update, code_block("\n".join(lines)), token=state.token)


async def cmd_subscribe(update, context) -> None:  # pragma: no cover
    state = _state(context)
    state.subscribers.add(update.effective_chat.id)
    await _reply(update, "Subscribed to live event pushes.", token=state.token)


async def cmd_unsubscribe(update, context) -> None:  # pragma: no cover
    state = _state(context)
    state.subscribers.discard(update.effective_chat.id)
    await _reply(update, "Unsubscribed from live event pushes.", token=state.token)


async def cmd_workspace(update, context) -> None:  # pragma: no cover
    state = _state(context)
    if not context.args:
        await _reply(
            update,
            f"Current workspace: {state.workspace_for(update.effective_chat.id) or '(none)'}",
            token=state.token,
        )
        return
    state.chat_workspace[update.effective_chat.id] = context.args[0]
    await _reply(update, f"Workspace set to `{context.args[0]}`.", token=state.token)


async def on_plain_text(update, context) -> None:  # pragma: no cover
    text = (update.message.text or "").strip() if update.message else ""
    if not text:
        return
    await _start_command(update, context, "run", text)


async def on_denied(update, context) -> None:  # pragma: no cover
    state = _state(context)
    uid = _user_id(update)
    log.warning("denied update from user_id=%s", uid)
    await _reply(
        update,
        f"Not allowlisted. Your user ID is `{uid}`. Ask the operator to add it.",
        token=state.token,
    )


# ---------------------------------------------------------------------------
# Background pusher: activity log -> subscribers
# ---------------------------------------------------------------------------


async def _push_loop(application, state: BotState) -> None:  # pragma: no cover
    if state.activity_log is None:
        log.info("no activity log path; push loop disabled")
        return
    coalescer = Coalescer()
    async for evt in interesting_events(state.activity_log):
        msg = coalescer.feed(evt) or format_event(evt)
        if not state.subscribers:
            continue
        body = redact_token(msg, state.token)
        for chat_id in list(state.subscribers):
            try:
                await application.bot.send_message(chat_id=chat_id, text=body[:TELEGRAM_MAX])
            except Exception as exc:
                log.warning("send_message to %s failed: %s", chat_id, exc)


def _format_wake(item: Dict[str, Any]) -> str:
    """One wake-queue event as a short chat line."""
    kind = str(item.get("kind") or item.get("classification") or "wake")
    task = str(item.get("task_id") or item.get("task") or "?")
    message = str(item.get("message") or "")
    head = f"Crew {kind}: {task}"
    return f"{head}\n{message}" if message else head


def _seen_path(root: Path) -> Path:
    """The pushed-event log for one workspace, so a restart does not replay old wakes."""
    return root / ".clk" / "state" / "crew" / "wake_seen.jsonl"


def _load_seen(path: Path) -> Dict[int, Set[str]]:
    """Event ids already pushed, per chat. Malformed lines are ignored."""
    seen: Dict[int, Set[str]] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return seen
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        chat_id, event_id = item.get("chat"), item.get("id")
        if isinstance(chat_id, int) and isinstance(event_id, str) and event_id:
            seen.setdefault(chat_id, set()).add(event_id)
    return seen


#: The seen log is read back on a restart to skip old wakes; keep it bounded.
_SEEN_LOG_MAX_LINES = 2_000


def _trim_wake_seen_log(path: Path) -> None:
    """Keep the newest `_SEEN_LOG_MAX_LINES` lines, rewriting atomically."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("crew wake seen-log read failed for %s: %s", path, exc)
        return
    if len(lines) <= _SEEN_LOG_MAX_LINES:
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text("\n".join(lines[-_SEEN_LOG_MAX_LINES:]) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("crew wake seen-log trim failed for %s: %s", path, exc)
        try:
            tmp.unlink()
        except OSError:
            pass


def _record_seen(path: Path, chat_id: int, event_id: str) -> None:
    """Remember one delivered event durably; a failed write only risks a repeat."""
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"chat": chat_id, "id": event_id}) + "\n")
            handle.flush()
    except OSError as exc:
        log.warning("crew wake seen-log write failed for %s: %s", path, exc)
    _trim_wake_seen_log(path)

async def _push_crew_wakes(application, state: BotState) -> None:  # pragma: no cover
    """Push each chat's crew wakes (including wedge alarms) while it is afk.

    The seen log is per chat, so two chats sharing one workspace each get the
    wake, and it is read back on a restart so the existing backlog is not
    replayed. The loop polls once before its first sleep, then every two seconds.
    """
    seen_by_root: Dict[Path, Dict[int, Set[str]]] = {}
    failures: Dict[int, int] = {}
    dead: Set[int] = set()
    while True:
        for chat_id, root in sorted(_wake_targets(state).items()):
            if root is None or chat_id in dead:
                continue
            try:
                paths = Paths(root=root)
                if not _chat_should_push(paths):
                    continue
                queue = root / ".clk" / "state" / "crew" / "wake_queue.jsonl"
                lines = queue.read_text(encoding="utf-8").splitlines() if queue.exists() else []
            except Exception as exc:  # noqa: BLE001 - a bad read must not kill the pusher
                log.warning("crew wake push read failed for %s: %s", root, exc)
                continue
            root_seen = seen_by_root.get(root)
            if root_seen is None:
                root_seen = _load_seen(_seen_path(root))
                seen_by_root[root] = root_seen
            seen_for_chat = root_seen.setdefault(chat_id, set())
            for line in lines:
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(item, dict):
                    continue
                event_id = str(item.get("id") or item.get("event_id") or "")
                if not event_id or event_id in seen_for_chat:
                    continue
                body = redact_token(_format_wake(item), state.token)
                try:
                    await application.bot.send_message(chat_id=chat_id, text=body[:TELEGRAM_MAX])
                except Exception as exc:
                    # Leave the event unseen so the next poll (or a restart) retries it.
                    n = failures.get(chat_id, 0) + 1
                    failures[chat_id] = n
                    log.warning("send_message to %s failed (attempt %s/5): %s", chat_id, n, exc)
                    if n >= 5:
                        log.warning("give up retrying send for %s after 5 failed attempts", chat_id)
                        dead.add(chat_id)
                        break
                    continue
                failures.pop(chat_id, None)
                seen_for_chat.add(event_id)
                _record_seen(_seen_path(root), chat_id, event_id)
        await asyncio.sleep(2.0)


# ---------------------------------------------------------------------------
# App construction
# ---------------------------------------------------------------------------


def _activity_log_path(workspace: Optional[str]) -> Optional[Path]:
    explicit = os.environ.get("CLK_TELEGRAM_ACTIVITY_LOG")
    if explicit:
        return Path(explicit)
    workspaces_dir = Path(os.environ.get("CLK_WORKSPACES_DIR", "/workspaces"))
    if workspace:
        candidate = workspaces_dir / workspace / ".clk" / "logs" / "activity.jsonl"
        return candidate
    return None


def _workspace_root(workspace: Optional[str]) -> Optional[Path]:
    """The project root for a workspace id, when it exists on this host."""
    if not workspace:
        return None
    root = Path(os.environ.get("CLK_WORKSPACES_DIR", "/workspaces")) / workspace
    return root if root.is_dir() else None


def _crew_paths(state: "BotState", chat_id: int) -> Optional[Paths]:
    """Paths for the chat's workspace, or ``None`` when it is not set/missing."""
    root = _workspace_root(state.workspace_for(chat_id))
    return Paths(root=root) if root is not None else None


def _wake_targets(state: "BotState") -> Dict[int, Optional[Path]]:
    """Each subscriber chat's workspace root (``None`` when unset/missing)."""
    return {
        chat_id: _workspace_root(state.workspace_for(chat_id))
        for chat_id in state.subscribers
    }


def _chat_should_push(paths: Paths) -> bool:
    """True when the workspace wants crew wakes: afk and not quiet."""
    from ...orchestration.crew.digest import get_mode

    mode = get_mode(paths)
    return bool(mode.afk and not mode.quiet)


def _crew_pr(paths: Paths, task_id: str) -> str:
    """The task's PR url from its meta.json, or an empty string."""
    from ...orchestration.crew.state import task_dir

    try:
        meta = json.loads((task_dir(paths, task_id) / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(meta, dict):
        return ""
    return str(meta.get("pr_url") or meta.get("pr") or "")


def build_application(
    token: str,
    state: "BotState",
):  # pragma: no cover - exercised via run_bot integration
    if not _PTB_AVAILABLE:
        raise RuntimeError(
            "python-telegram-bot is not installed. Install with: pip install '.[telegram]'"
        )
    app = ApplicationBuilder().token(token).build()
    app.bot_data["state"] = state

    allow_filter = filters.User(user_id=list(state.allowlist)) if state.allowlist else filters.User(user_id=[0])

    app.add_handler(CommandHandler("start", cmd_start, filters=allow_filter))
    app.add_handler(CommandHandler("help", cmd_help, filters=allow_filter))
    app.add_handler(CommandHandler("status", cmd_status, filters=allow_filter))
    app.add_handler(CommandHandler("run", cmd_run, filters=allow_filter))
    app.add_handler(CommandHandler("loop", cmd_loop, filters=allow_filter))
    app.add_handler(CommandHandler("overnight", cmd_overnight, filters=allow_filter))
    app.add_handler(CommandHandler("plan", cmd_plan, filters=allow_filter))
    app.add_handler(CommandHandler("idea", cmd_idea, filters=allow_filter))
    app.add_handler(CommandHandler("cancel", cmd_cancel, filters=allow_filter))
    app.add_handler(CommandHandler("tail", cmd_tail, filters=allow_filter))
    app.add_handler(CommandHandler("ahoy", cmd_ahoy, filters=allow_filter))
    app.add_handler(CommandHandler("bearings", cmd_bearings, filters=allow_filter))
    app.add_handler(CommandHandler("quiet", cmd_quiet, filters=allow_filter))
    app.add_handler(CommandHandler("afk", cmd_afk, filters=allow_filter))
    app.add_handler(CommandHandler("crew", cmd_crew, filters=allow_filter))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe, filters=allow_filter))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe, filters=allow_filter))
    app.add_handler(CommandHandler("workspace", cmd_workspace, filters=allow_filter))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & allow_filter, on_plain_text))
    app.add_handler(MessageHandler(filters.ALL & ~allow_filter, on_denied))

    return app


async def run_bot(
    token: str,
    *,
    allowlist: Set[int],
    workspace: Optional[str],
    base_url: Optional[str] = None,
) -> None:  # pragma: no cover
    activity = _activity_log_path(workspace)
    client = CLKClient(base_url=base_url or default_base_url())
    state = BotState(
        client=client,
        allowlist=allowlist,
        workspace=workspace,
        activity_log=activity,
        token=token,
    )
    app = build_application(token, state)

    async with client:
        await app.initialize()
        await app.start()
        push_task = asyncio.create_task(_push_loop(app, state))
        crew_task = asyncio.create_task(_push_crew_wakes(app, state))
        try:
            await app.updater.start_polling()
            # Block forever; the polling task keeps running.
            await asyncio.Event().wait()
        finally:
            push_task.cancel()
            crew_task.cancel()
            await app.updater.stop()
            await app.stop()
            await app.shutdown()


# ---------------------------------------------------------------------------
# Console entry
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clk-telegram-bot", description=__doc__)
    p.add_argument("--token", default=os.environ.get("CLK_TELEGRAM_BOT_TOKEN"))
    p.add_argument(
        "--allow-user",
        action="append",
        type=int,
        default=[],
        help="numeric Telegram user ID (may repeat)",
    )
    p.add_argument("--workspace", default=os.environ.get("CLK_TELEGRAM_WORKSPACE"))
    p.add_argument("--base-url", default=os.environ.get("CLK_API_BASE_URL"))
    p.add_argument(
        "--check-config",
        action="store_true",
        help="validate configuration (token, allowlist) and exit",
    )
    p.add_argument("--log-level", default="INFO")
    return p


def main(argv: Optional[list] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO))

    token = args.token
    allowlist = load_allowlist(extra_ids=args.allow_user)

    if args.check_config:
        if not token:
            print("CLK_TELEGRAM_BOT_TOKEN is not set", file=sys.stderr)
            return 2
        if not allowlist:
            print("CLK_TELEGRAM_ALLOWED_USERS is empty (no users allowlisted)", file=sys.stderr)
            return 3
        print(f"ok: token present, {len(allowlist)} user(s) allowlisted")
        return 0

    if not token:
        print("error: --token or CLK_TELEGRAM_BOT_TOKEN is required", file=sys.stderr)
        return 2
    if not allowlist:
        print(
            "error: allowlist is empty. Set CLK_TELEGRAM_ALLOWED_USERS or pass --allow-user.",
            file=sys.stderr,
        )
        return 3

    asyncio.run(
        run_bot(
            token,
            allowlist=allowlist,
            workspace=args.workspace,
            base_url=args.base_url,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

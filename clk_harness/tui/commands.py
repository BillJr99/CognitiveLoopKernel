"""Worker thread: executes TUI jobs (slash commands) off the UI thread.
"""

from __future__ import annotations

import difflib
import json
import os
import queue
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import (
    Paths,
    save_json,
)
from ..experiments import ExperimentsAPI
from ..git_ops import (
    add_all,
    commits_ahead,
    has_changes,
    has_remote,
    is_repo,
)
from ..git_ops import (
    commit as git_commit,
)
from ..git_ops import (
    push as git_push,
)
from ..log import get_logger, log_exception
from ..mcp_client import (
    MCP_CONFIG_NAME,
    MCPError,
    check_server_env,
    load_config_file,
    load_servers,
)
from ..orchestration import (
    AgentRunner,
    AutoresearchLoop,
    Evaluator,
    MissionRunner,
    RalphLoop,
    RoleProposal,
    WorkflowRunner,
    casting_objective,
    is_baseline,
    load_workflow,
    register_role,
    remove_role,
    render_roster_summary,
)
from ..orchestration.scoring import draft_rubric, metric_command, run_metric
from ..orchestration.scoring import score as score_run
from ..pricing import format_usd
from ..user_config import (
    ConfigError,
    _check_no_literals,
    _load_file,
    load_config,
    project_config_path,
    save_config,
)
from .dashboard import DashboardState
from .theme import _format_tokens

logger = get_logger(__name__)

#: Slash commands routed through ``Job("slash", text)`` (see app._dispatch).
SLASH_COMMANDS = {
    "provider",
    "model",
    "models",
    "mcp",
    "prompt",
    "prompts",
    "board",
    "history",
    "keep",
    "discard",
    "eval",
    "rubric",
    "budget",
    "pause",
    "resume",
    "status",
    "stop",
}


def _coerce_scalar(text: str) -> Any:
    """Parse a ``key=value`` token as bool, int, float or plain string."""
    low = text.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def _kv_args(args: List[str]) -> Dict[str, Any]:
    """Turn ``key=value`` tokens into a mapping; bare tokens are ignored."""
    out: Dict[str, Any] = {}
    for token in args:
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        if key:
            out[key] = _coerce_scalar(value)
    return out


_MCP_ADD_USAGE = "usage: /mcp add <name> [command=..|url=..] [args=a,b] [env.NAME=$VAR]"


def run_headless_slash(paths: Any, lines: List[str], emit: Any = print) -> int:
    """Run piped slash commands without a TUI and print each reply line.

    Used by ``cat "/provider add ..." | clk`` and ``clk --headless`` reading stdin.
    Only the pure/config commands make sense here; loops are not started.
    """
    from ..orchestration import Evaluator
    from .dashboard import DashboardState

    root = paths.root if isinstance(paths, Paths) else Path(paths)
    state = DashboardState(
        ["chief"],
        paths=Paths(root=root),
        agents_cfg={"agents": {"chief": {"provider": "shell"}}},
    )
    state.provider = "shell"
    worker = Worker.__new__(Worker)
    worker.paths = Paths(root=root)
    worker.state = state
    worker.clk_cfg = {}
    worker.providers_cfg = {}
    worker.runner = _StubHeadlessRunner()  # type: ignore[assignment]
    worker.evaluator = Evaluator(root)
    worker._last_eval_score = 0.0
    failed = False
    for raw in lines:
        line = (raw or "").strip()
        if not line or line.startswith("#"):
            continue
        parts = line[1:].split(maxsplit=1)
        command = parts[0].lower() if parts else ""
        if not line.startswith("/") or command not in SLASH_COMMANDS:
            emit(f"not a command: {line}")
            failed = True
            continue
        try:
            worker._do_slash(line[1:])
        except (ConfigError, OSError) as exc:
            state.add_log(str(exc), level="ERROR")
        for entry in state.log:
            # Pause and stop log their successful state changes as warnings.
            if entry.level == "ERROR" or (entry.level == "WARN" and command not in {"pause", "stop"}):
                failed = True
                emit(entry.text)
        state.log.clear()
        for _, text in state.conversation:
            if text:
                emit(text)
        state.conversation.clear()
    return int(failed)


class _StubHeadlessRunner:
    observer = None
    clk_cfg: Dict[str, Any] = {}

    def run(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the headless slash path does not dispatch agents")


def _diff_lines(old: str, new: str) -> List[str]:
    """Added/removed lines of a unified diff, without the +++/--- header."""
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
    return [
        line
        for line in diff
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    ]


@dataclass
class Job:
    kind: str  # idea | run | loop | stop | provider | quit | status
    payload: Any = None


def _crew_rows(paths: Paths) -> List[Dict[str, Any]]:
    """Crew tasks as rows for /crew: id, title, state, backend, branch, pr."""
    from ..orchestration.crew.state import fold_status, list_tasks, task_dir

    rows: List[Dict[str, Any]] = []
    for task in list_tasks(paths):
        folded = fold_status(paths, task.id)
        pr = ""
        try:
            meta = json.loads((task_dir(paths, task.id) / "meta.json").read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                pr = str(meta.get("pr_url") or meta.get("pr") or "")
        except (OSError, ValueError):
            pass
        rows.append(
            {
                "id": task.id,
                "title": task.title,
                "state": str(folded.get("status") or "CREATED"),
                "backend": task.backend,
                "branch": task.branch,
                "pr": pr,
            }
        )
    return rows


def _crew_counts(paths: Paths) -> Tuple[int, int]:
    """(running, blocked) crew tasks, read from the registry.

    The wake queue holds every undrained event, so it cannot answer "how many
    tasks are running or blocked"; the registry can.
    """
    from ..orchestration.crew.state import STATUS_DEAD, fold_status, list_tasks

    running = 0
    blocked = 0
    for task in list_tasks(paths):
        if task.status == STATUS_DEAD:
            continue
        status = str(fold_status(paths, task.id).get("status") or "")
        if status in ("BLOCKED", "NEEDS_DECISION"):
            blocked += 1
        elif status in ("DONE", "MERGED", "FAILED", "DEAD"):
            continue
        else:
            running += 1
    return (running, blocked)


class Worker(threading.Thread):
    daemon = True

    def __init__(
        self,
        paths: Paths,
        runner: AgentRunner,
        evaluator: Evaluator,
        state: DashboardState,
        clk_cfg: Dict[str, Any],
        providers_cfg: Dict[str, Any],
    ) -> None:
        super().__init__(name="clk-worker")
        self.paths = paths
        self.runner = runner
        self.evaluator = evaluator
        self.state = state
        self.clk_cfg = clk_cfg
        self.providers_cfg = providers_cfg
        self.q: queue.Queue[Job] = queue.Queue()
        self._alive = True
        # Last /eval score, used when /keep or /discard is given no score.
        self._last_eval_score: float = 0.0

    def submit(self, job: Job) -> None:
        self.q.put(job)

    def stop(self) -> None:
        self._alive = False
        self.q.put(Job("quit"))

    # --- main loop -------------------------------------------------------

    def run(self) -> None:
        while self._alive:
            self._refresh_crew()
            try:
                job = self.q.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self._dispatch(job)
            except Exception as exc:
                log_exception("tui.Worker.run", exc)
                self.state.add_log(f"worker error: {exc}", level="ERROR")
                self.state.set_phase("idle", busy=False)

    def _dispatch(self, job: Job) -> None:
        if job.kind == "quit":
            self._alive = False
            return
        if job.kind == "idea":
            self._do_idea(job.payload or "")
        elif job.kind == "cast":
            self._do_cast()
        elif job.kind == "run":
            self._do_workflow(job.payload or "engineering")
        elif job.kind == "mission":
            self._do_mission()
        elif job.kind == "overnight":
            self._do_overnight(job.payload or {})
        elif job.kind == "loop":
            payload = job.payload or {}
            self._do_loop(
                mode=payload.get("mode", "ralph"),
                n=int(payload.get("n", self.clk_cfg.get("max_iterations") or 5)),
            )
        elif job.kind == "stop":
            self.state.request_stop()
        elif job.kind == "provider":
            self._do_set_provider(job.payload or "shell")
        elif job.kind == "status":
            self._emit_status()
        elif job.kind == "roles":
            self._do_roles(job.payload or {})
        elif job.kind == "abort":
            # /abort runs in the curses thread (not the worker) because
            # the worker is blocked on the very subprocess we're killing.
            # No-op here; see TuiApp._do_abort.
            pass
        elif job.kind == "install":
            self._do_install(job.payload or "")
        elif job.kind == "configure":
            self._do_configure(job.payload or "")
        elif job.kind == "github":
            self._do_github()
        elif job.kind == "undo":
            self._do_undo(bool((job.payload or {}).get("confirm")))
        elif job.kind == "doctor":
            self._do_doctor(bool((job.payload or {}).get("fix")))
        elif job.kind == "diag":
            self._do_diag()
        elif job.kind == "tutorial":
            self._do_tutorial()
        elif job.kind == "workspaces":
            self._do_workspaces(job.payload or {})
        elif job.kind == "gauntlet":
            self._do_gauntlet(str(job.payload or ""))
        elif job.kind == "ahoy":
            self._do_ahoy(str(job.payload or ""))
        elif job.kind == "bearings":
            self._do_bearings(str(job.payload or ""))
        elif job.kind == "quiet":
            self._do_quiet(str(job.payload or ""))
        elif job.kind == "afk":
            self._do_afk(str(job.payload or ""))
        elif job.kind == "crew":
            self._do_crew(str(job.payload or ""))
        elif job.kind == "slash":
            self._do_slash(str(job.payload or ""))

    # --- handlers --------------------------------------------------------

    def _do_idea(self, idea: str) -> None:
        idea = idea.strip()
        if not idea:
            return
        self.state.set_phase("idea", busy=True)
        self.state.set_idea(idea)
        title = idea.split(".")[0][:80] or idea[:80]
        try:
            save_json(
                self.paths.state / "idea.json",
                {
                    "title": title,
                    "statement": idea,
                    "captured_at": datetime.now().isoformat(timespec="seconds"),
                    "tags": [],
                },
            )
            (self.paths.state / "system_brief.md").write_text(
                f"# System brief\n\n**Title:** {title}\n\n## Idea\n{idea}\n",
                encoding="utf-8",
            )
            self.state.add_system_message(
                f"got it — idea captured as '{title}'. The chief will cast a "
                f"team next; agent cards above will turn yellow as they start."
            )
            self._maybe_commit("clk-tui-idea", f"Capture idea: {title}", "idea captured", ".clk/state/idea.json")
        except Exception as exc:
            log_exception("tui.Worker._do_idea", exc)
            self.state.add_log(f"idea save failed: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)

    def _do_cast(self) -> None:
        idea_path = self.paths.state / "idea.json"
        if not idea_path.exists():
            self.state.add_log("cast skipped: no idea captured yet", level="WARN")
            return
        try:
            payload = json.loads(idea_path.read_text(encoding="utf-8"))
            title = payload.get("title") or "Untitled idea"
            statement = payload.get("statement") or ""
        except Exception as exc:
            log_exception("tui.Worker._do_cast.read_idea", exc)
            return
        self.state.set_phase("casting", busy=True)
        try:
            objective = casting_objective(title, statement)
            self.runner.run("chief", objective, extra={"phase": "casting"})
            self.state.add_system_message(
                "casting :: " + render_roster_summary(self.paths).replace("\n", " | ")[:240]
            )
        except Exception as exc:
            log_exception("tui.Worker._do_cast", exc)
            self.state.add_log(f"casting failed: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)

    def _do_roles(self, payload: Dict[str, Any]) -> None:
        action = payload.get("action") or "list"
        if action == "list":
            summary = render_roster_summary(self.paths)
            for line in summary.splitlines():
                self.state.add_log(line, level="SYSTEM")
            return
        name = payload.get("name") or ""
        if action == "add":
            prop = RoleProposal(name=name, role=payload.get("role", ""), provider=payload.get("provider"))
            ok, status = register_role(
                self.paths,
                prop,
                agents_cfg=self.runner.agents_cfg,
                on_change=lambda n, s: self.state.upsert_agent(
                    n, role=prop.role, baseline=is_baseline(n), status=s
                ),
            )
            self.state.add_log(f"roles add {name}: {status}", level="SYSTEM" if ok else "WARN")
            return
        if action == "remove":
            ok, status = remove_role(
                self.paths,
                name,
                agents_cfg=self.runner.agents_cfg,
                on_change=lambda n, s: self.state.drop_agent(n) if s == "removed" else None,
            )
            self.state.add_log(f"roles remove {name}: {status}", level="SYSTEM" if ok else "WARN")
            return
        self.state.add_log(f"unknown roles action: {action}", level="WARN")

    def _do_workflow(self, name: str) -> None:
        wf_path = self.paths.workflows / f"{name}.yaml"
        if not wf_path.exists():
            self.state.add_log(
                f"workflow '{name}' not found — try /run engineering or check "
                f".clk/config/workflows/ for the available list",
                level="WARN",
            )
            return
        self.state.set_phase(f"workflow:{name}", busy=True)
        self.state.add_system_message(
            f"starting workflow '{name}' — the chief will cast a team and "
            f"dispatch agents stage by stage. Watch the cards above for live progress."
        )
        any_failure = False
        try:
            wf = load_workflow(wf_path)
            wf_runner = WorkflowRunner(self.paths, self.runner)
            wf_runner.run(wf)
        except Exception as exc:
            any_failure = True
            log_exception("tui.Worker._do_workflow", exc)
            self.state.add_log(f"workflow '{name}' hit an error: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)
            # Friendly post-flight summary. Always tell the user what
            # they can do next — even on failure — so they're never
            # stuck wondering "is something broken? what do I do?".
            with self.state.lock:
                tot = self.state.total_tokens
                usd = self.state.total_usd
                files = self.state.total_files
                err_kind = self.state.last_error_kind
                err_cmd = self.state.last_error_command
            if any_failure or err_kind:
                self.state.add_system_message(
                    f"workflow '{name}' finished with issues. session tokens={_format_tokens(tot)} "
                    f"cost={format_usd(usd)} files={files}"
                )
                if err_cmd:
                    self.state.add_system_message(
                        f"suggested next step: {err_cmd}  (or /provider <other> to switch)"
                    )
                else:
                    self.state.add_system_message(
                        "suggested next step: /status to inspect, /undo to roll back, "
                        "or type a follow-up message"
                    )
            else:
                self.state.add_system_message(
                    f"workflow '{name}' complete. session tokens={_format_tokens(tot)} "
                    f"cost={format_usd(usd)} files={files}"
                )
                self.state.add_system_message(
                    "next steps: type a follow-up message to keep going, "
                    "/loop ralph 5 to refine, /undo to revert, or /quit to exit."
                )

    def _do_overnight(self, payload: Dict[str, Any]) -> None:
        """Handle /overnight <objective>|stop|status inside the TUI worker."""
        from ..orchestration import sandbox, sandbox_launcher
        from ..orchestration.overnight import (
            RUNS_DIRNAME,
            OvernightAlreadyRunningError,
            OvernightError,
            load_end_state,
            run_serialized_start,
            validate_run_name,
        )
        from ..utils.activity_log import log_event

        action = str(payload.get("action") or "status").lower()
        try:
            run_name = validate_run_name(str(payload.get("run_name") or "nightly").strip() or "nightly")
        except OvernightError as exc:
            self.state.add_log(f"overnight: {exc}", level="WARN")
            return

        if action == "status":
            end_state = load_end_state(self.paths, run_name)
            stop_file = self.paths.state / RUNS_DIRNAME / run_name / "STOP"
            if end_state:
                self.state.add_log(
                    f"overnight ({run_name}): {end_state.get('status')} "
                    f"branch={end_state.get('branch') or 'n/a'} "
                    f"iters={end_state.get('iterations', 0)} "
                    f"reason={end_state.get('reason') or ''}",
                    level="INFO",
                )
            elif stop_file.is_file():
                self.state.add_log(f"overnight ({run_name}): stop requested", level="INFO")
            else:
                self.state.add_log(f"overnight ({run_name}): idle", level="INFO")
            return

        if action == "stop":
            run_dir = self.paths.state / RUNS_DIRNAME / run_name
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "STOP").write_text("stop\n", encoding="utf-8")
            log_event(self.paths, "overnight_stop_requested", run_name=run_name)
            self.state.add_log(f"overnight ({run_name}): graceful stop requested", level="INFO")
            return

        objective = str(payload.get("objective") or "").strip()
        if not objective:
            self.state.add_log("usage: /overnight <objective> | stop | status", level="WARN")
            return

        self.state.set_phase("overnight", busy=True)
        try:
            run_id = uuid.uuid4().hex
            argv = ["clk", "overnight", objective]
            if run_name != "nightly":
                argv += ["--run-name", run_name]
            argv += ["--run-id", run_id]
            log_path = self.paths.logs / f"overnight-{run_name}.log"
            handle = run_serialized_start(
                self.paths,
                run_name,
                run_id,
                lambda: sandbox_launcher.launch_background(
                    sandbox_launcher.docker_runner_background,
                    self.clk_cfg,
                    str(self.paths.root),
                    argv=argv,
                    log_path=str(log_path),
                ),
            )
            log_event(self.paths, "overnight_started", run_name=run_name, objective=objective, containerized=True)
            self.state.add_log(
                f"overnight ({run_name}) started (pid {getattr(handle, 'pid', 'n/a')}); log: {log_path}",
                level="INFO",
            )
        except (OvernightAlreadyRunningError, sandbox_launcher.SandboxLauncherError, sandbox.SandboxRefused) as exc:
            log_event(self.paths, "overnight_refused", run_name=run_name, reason=str(exc))
            self.state.add_log(f"overnight refused: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)

    def _do_mission(self) -> None:
        """Drive the autonomous mission (charter -> plan -> phases -> done)."""
        self.state.stop_for_new_loop()
        self.state.set_phase("mission", busy=True)
        self.state.add_system_message(
            "starting autonomous mission — the chief writes a charter and plan, "
            "then drives the lifecycle to a code-gated done. Watch the cards above; "
            "type /stop to end after the current cycle."
        )
        any_failure = False
        try:
            mr = MissionRunner(self.paths, self.runner, self.evaluator)
            plan = mr.run()
            self.state.add_system_message(
                f"mission {plan.status}: "
                f"{sum(1 for p in plan.phases if p.status == 'done')}/{len(plan.phases)} "
                f"phases done, {plan.total_cycles_used} cycles."
            )
            if plan.status != "done" and (plan.done_gate_last or {}).get("failures"):
                self.state.add_system_message(
                    "done-gate unmet: " + ", ".join(plan.done_gate_last["failures"])
                )
        except Exception as exc:
            any_failure = True
            log_exception("tui.Worker._do_mission", exc)
            self.state.add_log(f"mission hit an error: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)
            if not any_failure:
                self.state.add_system_message(
                    "next steps: type a follow-up to extend the mission, "
                    "/loop ralph 5 to refine, /undo to revert, or /quit."
                )

    def _do_loop(self, mode: str, n: int) -> None:
        self.state.stop_for_new_loop()
        self.state.set_phase(f"loop:{mode}", busy=True)
        self.state.add_system_message(
            f"starting {mode} loop for up to {n} iterations. "
            f"Type /stop to end after the current cycle, or /abort to kill a stuck call."
        )
        interrupted = False
        completed = 0
        try:
            if mode == "ralph":
                # We can't preempt mid-iteration, but we can check between iterations
                # by running one iteration at a time.
                for i in range(1, n + 1):
                    if self.state.is_stop_requested():
                        interrupted = True
                        self.state.add_log(
                            f"loop interrupted after iteration {i - 1} of {n}",
                            level="WARN",
                        )
                        break
                    self.state.iteration_count = i
                    self.state.add_system_message(
                        f"ralph iteration {i}/{n} — refining the previous output"
                    )
                    sub = RalphLoop(self.paths, self.runner, self.evaluator, max_iterations=1)
                    sub.run()
                    completed = i
            else:
                for i in range(1, n + 1):
                    if self.state.is_stop_requested():
                        interrupted = True
                        self.state.add_log(
                            f"loop interrupted after iteration {i - 1} of {n}",
                            level="WARN",
                        )
                        break
                    self.state.iteration_count = i
                    self.state.add_system_message(
                        f"autoresearch iteration {i}/{n} — exploring open questions"
                    )
                    asub = AutoresearchLoop(self.paths, self.runner, self.evaluator, max_iterations=1)
                    asub.run()
                    completed = i
        except Exception as exc:
            log_exception("tui.Worker._do_loop", exc)
            self.state.add_log(f"loop hit an error and stopped: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)
            verb = "stopped" if interrupted else "complete"
            self.state.add_system_message(
                f"{mode} loop {verb} after {completed} iteration(s). "
                f"Type /status for the breakdown, /loop {mode} {n} to keep going, "
                f"or a follow-up message to redirect."
            )

    def _do_gauntlet(self, arg: str) -> None:
        """`/gauntlet [on|off|quick|standard|rigorous|status]` — runtime toggle.

        Writes through to ``clk.config.json`` so the change survives a
        restart, and updates the live ``clk_cfg`` the runner holds so it
        takes effect on the very next dispatch rather than the next session.
        """
        from ..orchestration.gauntlet import PRESET_ROUNDS, resolve_settings

        token = (arg or "").strip().lower()
        cfg_path = self.paths.config / "clk.config.json"

        def _report(note: str = "") -> None:
            live = resolve_settings(self.clk_cfg)
            state = "on" if live.enabled else "off"
            prefix = f"{note} " if note else ""
            budget = live.max_dispatches or "unlimited"
            self.state.add_log(
                f"{prefix}gauntlet: {state}, preset={live.preset} "
                f"({live.rounds} critique round(s) max), scope={live.scope}, "
                f"dispatch budget={budget}",
                level="SYS",
            )

        if token in ("", "status"):
            _report()
            return

        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log_exception("tui._do_gauntlet.read", exc)
            self.state.add_log(f"could not read clk.config.json: {exc}", level="ERROR")
            return

        block = dict(cfg.get("gauntlet") or {})
        if token in ("on", "true", "yes", "enable", "enabled"):
            block["enabled"] = True
        elif token in ("off", "false", "no", "disable", "disabled"):
            block["enabled"] = False
        elif token in PRESET_ROUNDS:
            # Naming a preset also switches the loop on — asking for
            # `rigorous` while it is off is never what someone means.
            block["preset"] = token
            block["enabled"] = True
        else:
            self.state.add_log(
                f"/gauntlet: unknown option '{token}'. "
                f"use on | off | {' | '.join(sorted(PRESET_ROUNDS))} | status",
                level="WARN",
            )
            return

        cfg["gauntlet"] = block
        try:
            save_json(cfg_path, cfg)
        except OSError as exc:
            log_exception("tui._do_gauntlet.save", exc)
            self.state.add_log(f"could not save clk.config.json: {exc}", level="ERROR")
            return

        # Update the live config objects so the next dispatch sees it.
        self.clk_cfg["gauntlet"] = block
        try:
            self.runner.clk_cfg["gauntlet"] = block
        except (AttributeError, TypeError) as exc:
            logger.debug("gauntlet: runner clk_cfg not updatable: %s", exc)

        # An explicit /gauntlet beats a GAUNTLET_LOOP left in the
        # environment, which would otherwise win at resolve time.
        os.environ["GAUNTLET_LOOP"] = "true" if block.get("enabled", True) else "false"
        if block.get("preset"):
            os.environ["CLK_GAUNTLET_PRESET"] = str(block["preset"])

        _report("updated —")

    def _refresh_crew(self) -> None:
        """Update the dashboard Crew line from the crew registry."""
        try:
            running, blocked = _crew_counts(self.paths)
        except Exception:  # noqa: BLE001 - the Crew line is cosmetic
            return
        quiet = afk = False
        try:
            from ..orchestration.crew.digest import get_mode

            mode = get_mode(self.paths)
            quiet, afk = mode.quiet, mode.afk
        except Exception:  # noqa: BLE001
            pass
        self.state.set_crew(running, blocked, quiet=quiet, afk=afk)

    def _do_ahoy(self, arg: str) -> None:
        """`/ahoy` — recap since the operator's last message plus decisions."""
        from ..orchestration.crew.digest import ahoy

        if (arg or "").strip():
            self.state.add_log("usage: /ahoy (no arguments)", level="WARN")
            return
        try:
            text = ahoy(self.paths).text
        except Exception as exc:  # noqa: BLE001
            log_exception("tui._do_ahoy", exc)
            self.state.add_log(f"/ahoy failed: {exc}", level="ERROR")
            return
        self.state.add_log(text.rstrip("\n"), level="SYS")

    def _do_bearings(self, arg: str) -> None:
        """`/bearings [file]` — the four-section crew digest, or write it."""
        from ..orchestration.crew.digest import bearings, write_bearings_file

        token = (arg or "").strip().lower()
        if token not in ("", "file"):
            self.state.add_log("usage: /bearings [file]", level="WARN")
            return
        try:
            if token == "file":
                path = write_bearings_file(self.paths)
                self.state.add_log(f"bearings written to {path}", level="SYS")
            else:
                self.state.add_log(bearings(self.paths).text.rstrip("\n"), level="SYS")
        except Exception as exc:  # noqa: BLE001
            log_exception("tui._do_bearings", exc)
            self.state.add_log(f"/bearings failed: {exc}", level="ERROR")

    def _do_quiet(self, arg: str) -> None:
        """`/quiet [off]` — suppress routine crew wakes in chat."""
        from ..orchestration.crew.digest import set_mode

        token = (arg or "").strip().lower()
        if token not in ("", "on", "off"):
            self.state.add_log("usage: /quiet [off]", level="WARN")
            return
        try:
            mode = set_mode(self.paths, quiet=token != "off")
        except Exception as exc:  # noqa: BLE001
            log_exception("tui._do_quiet", exc)
            self.state.add_log(f"/quiet failed: {exc}", level="ERROR")
            return
        self.state.add_log(
            f"quiet={'on' if mode.quiet else 'off'} afk={'on' if mode.afk else 'off'}",
            level="SYS",
        )

    def _do_afk(self, arg: str) -> None:
        """`/afk [off]` — route escalations to Telegram/log and auto-ack."""
        from ..orchestration.crew.digest import set_mode

        token = (arg or "").strip().lower()
        if token not in ("", "on", "off"):
            self.state.add_log("usage: /afk [off]", level="WARN")
            return
        try:
            mode = set_mode(self.paths, afk=token != "off")
        except Exception as exc:  # noqa: BLE001
            log_exception("tui._do_afk", exc)
            self.state.add_log(f"/afk failed: {exc}", level="ERROR")
            return
        self.state.add_log(
            f"quiet={'on' if mode.quiet else 'off'} afk={'on' if mode.afk else 'off'}",
            level="SYS",
        )

    def _do_crew(self, arg: str) -> None:
        """`/crew` — list tasks with state, backend, branch and PR."""
        if (arg or "").strip():
            self.state.add_log("usage: /crew (no arguments)", level="WARN")
            return
        rows = _crew_rows(self.paths)
        if not rows:
            self.state.add_log("crew: no tasks", level="SYS")
            return
        self.state.add_log(f"crew: {len(rows)} task(s)", level="SYS")
        for row in rows:
            pr = f" pr={row['pr']}" if row["pr"] else ""
            self.state.add_log(
                f"- {row['id']} {row['title']} [{row['state']}] "
                f"backend={row['backend']} branch={row['branch']}{pr}",
                level="SYS",
            )

    def _do_set_provider(self, name: str) -> None:
        try:
            cfg_path = self.paths.config / "providers.json"
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if name not in (data.get("providers") or {}):
                self.state.add_log(
                    f"'{name}' isn't a known provider. valid: "
                    f"{', '.join(sorted((data.get('providers') or {}).keys()))}",
                    level="WARN",
                )
                return
            old_name = self.state.provider or "(unset)"
            data["active"] = name
            save_json(cfg_path, data)
            self.providers_cfg = data
            self.runner.providers_cfg = data
            with self.state.lock:
                self.state.provider = name
                # New provider — clear stale error hints so the bar doesn't
                # keep suggesting /install <old_provider>.
                self.state.last_error_kind = ""
                self.state.last_error_command = ""
            # Check that the new provider is actually usable so we can
            # warn before the user's next call fails.
            try:
                from ..providers import available_providers as _ap
                avail = _ap(data)
                if avail.get(name):
                    self.state.add_system_message(
                        f"provider: {old_name} → {name}  (ready)"
                    )
                else:
                    self.state.add_system_message(
                        f"provider: {old_name} → {name}  (NOT ready — try /install {name} or /configure {name})"
                    )
                    with self.state.lock:
                        self.state.last_error_kind = "not_installed"
                        self.state.last_error_command = f"/install {name}"
            except Exception:
                self.state.add_system_message(f"provider switched to {name}")
        except Exception as exc:
            log_exception("tui.Worker._do_set_provider", exc)
            self.state.add_log(f"provider switch failed: {exc}", level="ERROR")

    def _emit_status(self) -> None:
        snap = self.state.snapshot()
        # Header: short narrative the user can read at a glance.
        phase = snap.get("phase") or "idle"
        busy = snap.get("busy")
        provider = snap.get("provider") or "shell"
        agents = snap.get("agents") or {}
        narrative = (
            f"working on '{phase}'" if busy else f"idle (last phase: '{phase}')"
        )
        self.state.add_system_message(
            "--- session snapshot ---"
        )
        self.state.add_system_message(
            f"  status     {narrative}"
        )
        self.state.add_system_message(
            f"  provider   {provider}"
        )
        self.state.add_system_message(
            f"  agents     {len(agents)} ({', '.join(sorted(agents.keys())) or 'none yet'})"
        )
        # Cost breakdown — same numbers the title bar shows, but split by
        # provider so the user can see where the spend went.
        with self.state.lock:
            usd = self.state.total_usd
            per = dict(self.state.cost_per_provider)
            tot = self.state.total_tokens
            files = self.state.total_files
            idea = self.state.idea[:80]
        self.state.add_system_message(
            f"  tokens     {_format_tokens(tot)}    files written: {files}"
        )
        self.state.add_system_message(f"  est. cost  {format_usd(usd)}")
        if per:
            for p, amount in sorted(per.items()):
                if amount > 0:
                    self.state.add_system_message(f"    - {p:<10} {format_usd(amount)}")
        if idea:
            self.state.add_system_message(f"  idea       {idea}")
        self.state.add_system_message(
            "------------------------"
        )

    # ----- config slash commands --------------------------------------------

    def _config_path(self) -> Path:
        """The YAML file these commands read and write (project scope)."""
        return project_config_path(self.paths.root)

    def _project_yaml(self) -> Dict[str, Any]:
        """Edit only the project layer. Inherited settings belong to the user."""
        return _load_file(self._config_path())

    def _write_yaml(self, cfg: Dict[str, Any], note: str) -> bool:
        """Save the YAML config and echo the diff. A refused literal writes nothing."""
        path = self._config_path()
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        try:
            save_config(path, cfg)
        except ConfigError as exc:
            self.state.add_log(f"{note} refused: {exc}", level="WARN")
            return False
        new = path.read_text(encoding="utf-8")
        self.state.add_system_message(f"{note}: wrote {path}")
        for line in _diff_lines(old, new):
            self.state.add_system_message(f"  {line}")
        return True

    def _do_slash(self, text: str) -> None:
        """Route a raw slash command (without the leading ``/``)."""
        parts = (text or "").split()
        if not parts:
            return
        cmd, args = parts[0].lower(), parts[1:]
        if cmd == "provider":
            self._do_provider(args)
        elif cmd == "model":
            self._do_model(args)
        elif cmd == "models":
            self._do_model(["list"])
        elif cmd == "mcp":
            self._do_mcp(args)
        elif cmd == "board":
            self._do_board(args)
        elif cmd in ("prompt", "prompts"):
            self._do_prompt(args)
        elif cmd == "history":
            self._do_history()
        elif cmd == "keep":
            self._do_keep(args)
        elif cmd == "discard":
            self._do_discard(args)
        elif cmd == "eval":
            self._do_eval()
        elif cmd == "rubric":
            self._do_rubric()
        elif cmd == "budget":
            self._do_budget(args)
        elif cmd == "pause":
            self.state.pause()
            self.state.add_system_message("paused: the loop stops after the current cycle.")
        elif cmd == "resume":
            self.state.resume()
            self.state.add_system_message("resumed.")
        elif cmd == "status":
            self._emit_status()
        elif cmd == "stop":
            self.state.request_stop()
            self.state.add_system_message("stop requested: the loop ends after the current cycle.")

    def _do_prompt(self, args: List[str]) -> None:
        """`/prompt add ...`, `/prompts`, `/prompt drop <n>`, `/prompt priority`."""
        from ..orchestrator import Orchestrator

        action = args[0] if args else "list"
        try:
            orch = Orchestrator(self.paths)
            if action == "add":
                item = orch.add_prompt(" ".join(args[1:]))
                self.state.add_system_message(f"queued {item['id']}: {item['prompt']}")
                return
            if action == "drop":
                target = args[1]
                remaining = orch.drop_prompt(target)
                self.state.add_system_message(
                    f"dropped {target}; {len(remaining)} prompt(s) remain"
                )
                return
            if action == "priority":
                item = orch.set_priority(args[1], int(args[2]))
                self.state.add_system_message(f"{item['id']} priority {item['priority']}")
                return
            for index, goal in enumerate(orch.schedule(), start=1):
                self.state.add_system_message(
                    f"{index}. {goal['id']} [{', '.join(goal['files']) or '-'}]"
                )
            for item in orch.prompts():
                self.state.add_system_message(
                    f"{item['id']} p{item['priority']} {item['folder']} :: {item['prompt']}"
                )
        except Exception as exc:  # noqa: BLE001 - a slash command reports, never crashes
            self.state.add_log(str(exc), level="WARN")

    def _do_board(self, args: List[str]) -> None:
        """`/board` shows the columns; `/board <id>` shows one card."""
        from .. import board as board_mod

        try:
            board = board_mod.Board(self.paths)
            if not args:
                board.print_view()
                return
            card = board.show(args[0])
        except board_mod.BoardError as exc:
            self.state.add_log(str(exc), level="WARN")
            return
        lines = [
            f"{card['id']} [{card['status']}] {card['title']}",
            f"goal: {card.get('goal') or '-'}  owner: {card.get('owner') or '-'}"
            f"  provider: {card.get('provider') or '-'}",
        ]
        if card.get("depends_on"):
            lines.append("waits on: " + ", ".join(card["depends_on"]))
        for entry in card.get("notes") or []:
            lines.append(f"note {entry['at']}: {entry['text']}")
        evidence = card.get("evidence") or {}
        if evidence:
            lines.append(f"evidence: sha={evidence.get('sha')} reviewer={evidence.get('reviewer')}")
        self.state.add_system_message("\n".join(lines))

    def _do_provider(self, args: List[str]) -> None:
        action = (args[0] if args else "list").lower()
        rest = args[1:]
        if action == "list":
            providers = load_config(self.paths.root).get("providers") or {}
            if not providers:
                self.state.add_system_message("providers: none configured")
                return
            for name in sorted(providers):
                spec = providers[name] if isinstance(providers[name], dict) else {}
                bits = [f"type={spec.get('type', '?')}"]
                if spec.get("api_key_env"):
                    bits.append(f"key_env={spec['api_key_env']}")
                if spec.get("base_url"):
                    bits.append(f"url={spec['base_url']}")
                if spec.get("command"):
                    bits.append(f"command={spec['command']}")
                self.state.add_system_message(f"  {name}: {', '.join(bits)}")
            return
        if action == "add":
            if not rest:
                self.state.add_log(
                    "usage: /provider add <name> [type] [key=value ...]", level="WARN"
                )
                return
            name = rest[0]
            ptype = next((t for t in rest[1:] if "=" not in t), "openai-compatible")
            block: Dict[str, Any] = {"type": ptype}
            block.update(_kv_args(rest[1:]))
            cfg = self._project_yaml()
            cfg.setdefault("providers", {})[name] = block
            self._write_yaml(cfg, f"/provider add {name}")
            return
        if action == "remove":
            if not rest:
                self.state.add_log("usage: /provider remove <name>", level="WARN")
                return
            name = rest[0]
            cfg = self._project_yaml()
            providers = cfg.get("providers") or {}
            if name not in providers:
                self.state.add_log(f"/provider remove: '{name}' is not configured", level="WARN")
                return
            del providers[name]
            self._write_yaml(cfg, f"/provider remove {name}")
            return
        self.state.add_log(f"unknown provider action: {action}", level="WARN")

    def _do_model(self, args: List[str]) -> None:
        action = (args[0] if args else "list").lower()
        rest = args[1:]
        if action == "list":
            cfg = load_config(self.paths.root)
            models = cfg.get("models") or {}
            default = cfg.get("default_model")
            if not models:
                self.state.add_system_message("models: none configured")
                return
            for name in sorted(models):
                spec = models[name] if isinstance(models[name], dict) else {}
                bits = [f"provider={spec.get('provider', '?')}"]
                if spec.get("id"):
                    bits.append(f"id={spec['id']}")
                marker = "* " if name == default else "  "
                self.state.add_system_message(f"{marker}{name}: {', '.join(bits)}")
            return
        if action == "add":
            if not rest:
                self.state.add_log("usage: /model add <name> <provider> [key=value ...]", level="WARN")
                return
            name = rest[0]
            provider = next((t for t in rest[1:] if "=" not in t), "")
            if not provider:
                self.state.add_log("usage: /model add <name> <provider> [key=value ...]", level="WARN")
                return
            block: Dict[str, Any] = {"provider": provider}
            block.update(_kv_args(rest[1:]))
            cfg = self._project_yaml()
            cfg.setdefault("models", {})[name] = block
            self._write_yaml(cfg, f"/model add {name}")
            return
        if action == "use":
            if not rest:
                self.state.add_log("usage: /model use <name>", level="WARN")
                return
            name = rest[0]
            if name not in (load_config(self.paths.root).get("models") or {}):
                self.state.add_log(f"/model use: '{name}' is not a known model", level="WARN")
                return
            cfg = self._project_yaml()
            cfg["default_model"] = name
            self._write_yaml(cfg, f"/model use {name}")
            return
        self.state.add_log(f"unknown model action: {action}", level="WARN")

    def _mcp_load(self, *, editing: bool = False) -> Optional[Tuple[str, Path, Dict[str, Any], Dict[str, Any]]]:
        """The store :func:`clk_harness.mcp_client.load_servers` reads, or ``None`` if unreadable.

        Returns ``(kind, path, servers, payload)``: ``servers`` is exactly what ``load_servers``
        validates, and ``payload`` is the whole ``.mcp.json`` object (so unrelated top-level fields
        survive a write) or the YAML config mapping. A malformed or invalid store refuses instead
        of being replaced by an empty one.
        """
        path = self.paths.root / MCP_CONFIG_NAME
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self.state.add_log(f"/mcp: cannot read {path}: {exc}", level="WARN")
                return None
            try:
                servers = load_config_file(self.paths.root)
            except MCPError as exc:
                self.state.add_log(f"/mcp: {exc}", level="WARN")
                return None
            return "file", path, servers, payload
        try:
            cfg = load_config(self.paths.root)
            servers = load_servers(self.paths.root, cfg)
            if editing:
                # Match the effective layout without copying inherited server definitions.
                nested = isinstance(cfg.get("mcp"), dict) and cfg["mcp"].get("config") is not None
                cfg = self._project_yaml()
                if nested:
                    cfg.setdefault("mcp", {}).setdefault("config", {})
                servers = load_servers(self.paths.root, cfg)
        except (ConfigError, MCPError) as exc:
            self.state.add_log(f"/mcp: {exc}", level="WARN")
            return None
        return "yaml", self._config_path(), servers, cfg

    def _mutate_mcp(self, note: str, mutate: Any) -> bool:
        """Apply ``mutate(servers)`` to the live MCP store and show the diff, or refuse.

        The read and the write are two steps, so two concurrent editors could lose
        one write; this TUI command is the only writer today, and a future caller
        that allows concurrency must serialise it (a file lock around both steps).
        """
        loaded = self._mcp_load(editing=True)
        if loaded is None:
            return False
        kind, path, servers, payload = loaded
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        try:
            mutate(servers)
            if kind == "file":
                out = dict(payload) if isinstance(payload, dict) else {}
                out["mcpServers"] = servers
                for spec in servers.values():
                    if not isinstance(spec, dict):
                        raise MCPError(f"{path}: every server must be a mapping")
                # Refuse a literal secret in any scalar field, using the same
                # key-like rule as the YAML store; `env` is checked separately.
                # A forbidden-looking key whose value is a $VAR reference is a
                # variable name, not a pasted key, so it is allowed through.
                import re as _re

                env_ref = _re.compile(r"^\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)$")
                clean = {
                    name: {
                        key: value
                        for key, value in spec.items()
                        if key != "env"
                        and not (
                            str(key).lower() in ("api_key", "key", "token", "secret", "password")
                            and isinstance(value, str)
                            and env_ref.match(value)
                        )
                    }
                    for name, spec in servers.items()
                }
                _check_no_literals(clean, "", path)
                for spec in servers.values():
                    check_server_env(spec.get("env"), path)
                path.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            else:
                cfg = payload
                block = cfg.setdefault("mcp", {})
                # The YAML store nests under `mcp:` (and under `mcp.config` when that block
                # exists); the flat `.mcp.json` store uses its top level. `load_servers`
                # accepts both, so the two stores may differ in shape.
                inner = block.get("config") if isinstance(block, dict) else None
                target = inner if inner is not None else block
                target["mcpServers"] = servers
                save_config(path, cfg)
        except (ConfigError, MCPError, OSError, ValueError) as exc:
            self.state.add_log(f"{note} refused: {exc}", level="WARN")
            return False
        new = path.read_text(encoding="utf-8")
        self.state.add_system_message(f"{note}: wrote {path}")
        for line in _diff_lines(old, new):
            self.state.add_system_message(f"  {line}")
        return True

    def _do_mcp(self, args: List[str]) -> None:
        action = (args[0] if args else "list").lower()
        rest = args[1:]
        if action == "list":
            loaded = self._mcp_load()
            if loaded is None:
                return
            _kind, _path, servers, _payload = loaded
            if not servers:
                self.state.add_system_message("mcp: no servers configured")
                return
            for name in sorted(servers):
                server_spec = servers[name] if isinstance(servers[name], dict) else {}
                target = server_spec.get("url") or server_spec.get("command") or "?"
                self.state.add_system_message(f"  {name}: {target}")
            return
        if action == "add":
            if not rest:
                self.state.add_log(_MCP_ADD_USAGE, level="WARN")
                return
            name = rest[0]
            opts = _kv_args(rest[1:])
            command = opts.pop("command", None)
            url = opts.pop("url", None)
            if not command and not url:
                self.state.add_log(_MCP_ADD_USAGE, level="WARN")
                return
            spec: Dict[str, Any] = {}
            if command:
                spec["command"] = str(command)
            if url:
                spec["type"] = "http"
                spec["url"] = str(url)
            mcp_args = opts.pop("args", None)
            if mcp_args:
                spec["args"] = [part for part in str(mcp_args).split(",") if part]
            env = {key[4:]: value for key, value in opts.items() if key.startswith("env.")}
            if env:
                spec["env"] = env
            spec.update({key: value for key, value in opts.items() if not key.startswith("env.")})

            def _add(servers: Dict[str, Any]) -> None:
                servers[name] = spec

            self._mutate_mcp(f"/mcp add {name}", _add)
            return
        if action == "remove":
            if not rest:
                self.state.add_log("usage: /mcp remove <name>", level="WARN")
                return
            name = rest[0]
            loaded = self._mcp_load(editing=True)
            if loaded is None:
                return
            _kind, _path, servers, _payload = loaded
            if name not in servers:
                self.state.add_log(f"/mcp remove: '{name}' is not configured", level="WARN")
                return

            def _remove(current: Dict[str, Any]) -> None:
                current.pop(name, None)

            self._mutate_mcp(f"/mcp remove {name}", _remove)
            return
        self.state.add_log(f"unknown mcp action: {action}", level="WARN")

    def _do_history(self) -> None:
        try:
            rows = ExperimentsAPI(self.paths.root).history()
        except Exception as exc:
            log_exception("tui.Worker._do_history", exc)
            self.state.add_log(f"history error: {exc}", level="ERROR")
            return
        if not rows:
            self.state.add_system_message("history: no experiments yet")
            return
        for row in rows:
            score = row.get("score")
            score_txt = "" if score is None else f" score={score}"
            line = f"  #{row['n']} {row['outcome']} {row['branch']}{score_txt}"
            if row.get("reason"):
                line += f" ({row['reason']})"
            self.state.add_system_message(line)

    def _do_keep(self, args: List[str]) -> None:
        self._decide_experiment("keep", args)

    def _do_discard(self, args: List[str]) -> None:
        self._decide_experiment("discard", args)

    def _decide_experiment(self, action: str, args: List[str]) -> None:
        """``/keep [n] [score] [reason...]`` (ditto ``/discard``)."""
        api = ExperimentsAPI(self.paths.root)
        n = args[0] if args else ""
        if not n:
            try:
                open_rows = [r for r in api.history() if r.get("outcome") == "open"]
            except Exception as exc:
                log_exception("tui.Worker._decide_experiment.history", exc)
                self.state.add_log(f"/{action}: cannot read history: {exc}", level="ERROR")
                return
            if not open_rows:
                self.state.add_log(f"/{action}: no open experiment; give its number", level="WARN")
                return
            n = open_rows[-1]["n"]
        try:
            score = float(args[1]) if len(args) > 1 else float(self._last_eval_score)
        except ValueError:
            self.state.add_log(f"/{action}: score must be a number", level="WARN")
            return
        reason = " ".join(args[2:]) if len(args) > 2 else f"/{action}"
        try:
            getattr(api, action)(n, score, reason)
        except Exception as exc:
            log_exception(f"tui.Worker._decide_experiment.{action}", exc)
            self.state.add_log(f"/{action} failed: {exc}", level="ERROR")
            return
        self.state.add_system_message(f"{action}ed experiment {n} (score={score})")

    def _do_eval(self) -> None:
        """Score the current state now and remember it for /keep and /discard."""
        try:
            gate = self.evaluator.run()
        except Exception as exc:
            log_exception("tui.Worker._do_eval", exc)
            self.state.add_log(f"eval error: {exc}", level="ERROR")
            return
        root = self.paths.root
        metric_value = run_metric(root, metric_command(root))
        value = score_run(gate, metric_value, None)
        self._last_eval_score = value
        metric_txt = "n/a" if metric_value is None else f"{metric_value}"
        self.state.add_system_message(
            f"eval: gate={'PASS' if gate.ok else 'FAIL'} metric={metric_txt} score={value:.3f}"
        )
        if not gate.ok:
            for line in gate.summary().splitlines():
                self.state.add_system_message(f"  {line}")

    def _do_rubric(self) -> None:
        root = self.paths.root
        drafted = draft_rubric(self.paths)
        path = root / ".clk" / "rubric.md"
        if not path.is_file():
            self.state.add_system_message("rubric: none yet and no PROMPT.md to draft one from")
            return
        verb = "drafted" if drafted else "showing"
        self.state.add_system_message(f"rubric ({verb}): {path}")
        for line in path.read_text(encoding="utf-8").splitlines()[:40]:
            self.state.add_system_message(f"  {line}")

    def _do_budget(self, args: List[str]) -> None:
        if not args:
            budget = load_config(self.paths.root).get("budget") or {}
            if not budget:
                self.state.add_system_message("budget: not set")
                return
            for key, value in sorted(budget.items()):
                self.state.add_system_message(f"  {key}: {value}")
            return
        cfg = self._project_yaml()
        block = dict(cfg.get("budget") or {})
        block.update(_kv_args(args))
        cfg["budget"] = block
        self._write_yaml(cfg, "/budget")

    # ----- subprocess helpers used by /install /configure /doctor ----------

    def _run_capture(self, cmd: List[str], cwd: Optional[Path] = None) -> Tuple[int, str, str]:
        """Run a subprocess, stream its output into the log pane, and
        return (rc, stdout, stderr). Used by /install, /configure, etc.
        These commands are interactive (they prompt y/N, ask for keys)
        so we do NOT capture stdin — the subprocess inherits ours and
        runs against /dev/tty when sourced functions need it.
        """
        import subprocess
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except Exception as exc:
            log_exception("tui.Worker._run_capture", exc)
            return 1, "", str(exc)
        out_lines: List[str] = []
        err_lines: List[str] = []
        # Drain both pipes line-by-line so the log pane sees progress.
        import threading as _t
        def _pump(stream, sink, level):
            try:
                for line in stream:
                    line = line.rstrip()
                    if line:
                        sink.append(line)
                        self.state.add_log(line, level=level)
            except Exception as _exc:
                logger.debug("output pump stopped: %s", _exc)
        t1 = _t.Thread(target=_pump, args=(proc.stdout, out_lines, "INFO"), daemon=True)
        t2 = _t.Thread(target=_pump, args=(proc.stderr, err_lines, "WARN"), daemon=True)
        t1.start()
        t2.start()
        rc = proc.wait()
        t1.join(timeout=1)
        t2.join(timeout=1)
        return rc, "\n".join(out_lines), "\n".join(err_lines)

    def _script(self, name: str) -> Path:
        # Locate scripts/<name> relative to the harness install.
        return Path(__file__).resolve().parent.parent / "scripts" / name

    # ----- /install ---------------------------------------------------------

    def _do_install(self, tool: str) -> None:
        tool = (tool or "").strip()
        if not tool:
            self.state.add_log("install: no tool specified", level="WARN")
            return
        self.state.set_phase(f"install {tool}", busy=True)
        try:
            script = self._script("install_tool.sh")
            if not script.exists():
                self.state.add_log(f"install: {script} not found", level="ERROR")
                return
            rc, _out, err = self._run_capture(["bash", str(script), "install", tool, "--prompt"])
            if rc == 0:
                self.state.add_system_message(f"install {tool}: done")
                # Clear the not_installed hint so the bar updates.
                with self.state.lock:
                    if self.state.last_error_kind == "not_installed":
                        self.state.last_error_kind = ""
                        self.state.last_error_command = ""
            else:
                self.state.add_log(f"install {tool}: rc={rc} {err[:200]}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)

    # ----- /configure -------------------------------------------------------

    def _do_configure(self, tool: str) -> None:
        tool = (tool or "").strip()
        if not tool:
            self.state.add_log("configure: no tool specified", level="WARN")
            return
        self.state.set_phase(f"configure {tool}", busy=True)
        try:
            script = self._script("install_tool.sh")
            rc, _out, err = self._run_capture(["bash", str(script), "configure", tool])
            if rc == 0:
                self.state.add_system_message(f"configure {tool}: done")
                with self.state.lock:
                    if self.state.last_error_kind == "auth":
                        self.state.last_error_kind = ""
                        self.state.last_error_command = ""
            else:
                self.state.add_log(f"configure {tool}: rc={rc} {err[:200]}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)

    # ----- /github ----------------------------------------------------------

    def _do_github(self) -> None:
        # GitHub re-link from inside the TUI. We don't re-run the full
        # wizard here — we just print the current state and the
        # instructions. The wizard prompts via /dev/tty which the curses
        # screen has already taken over, so attempting an interactive
        # prompt from within the TUI would corrupt the display.
        self.state.set_phase("github", busy=True)
        try:
            root = self.paths.root
            rc, out, _ = self._run_capture(["git", "-C", str(root), "remote", "-v"])
            self.state.add_system_message("current git remotes:")
            for line in (out or "").splitlines():
                self.state.add_system_message(f"  {line}")
            self.state.add_system_message(
                "to (re-)link a remote, /quit then run: ./kickoff.sh --setup"
            )
            self.state.add_system_message(
                "the wizard's GitHub block handles create | existing | skip safely from /dev/tty"
            )
        finally:
            self.state.set_phase("idle", busy=False)

    # ----- /undo ------------------------------------------------------------

    def _do_undo(self, confirm: bool) -> None:
        root = self.paths.root
        try:
            if has_changes(root):
                self.state.add_log(
                    "undo refused: uncommitted changes in the workspace. "
                    "Commit or stash first.",
                    level="WARN",
                )
                return
            # Show the diff of HEAD before doing anything.
            rc, out, err = self._run_capture(
                ["git", "-C", str(root), "log", "-1", "--stat"]
            )
            if rc != 0:
                self.state.add_log(f"undo: cannot read HEAD: {err}", level="ERROR")
                return
            if not confirm:
                self.state.add_system_message("last commit (HEAD):")
                for line in (out or "").splitlines()[:40]:
                    self.state.add_system_message(f"  {line}")
                self.state.add_system_message(
                    "type /undo confirm to revert this commit (creates a new revert commit)"
                )
                return
            rc, _out, err = self._run_capture(
                ["git", "-C", str(root), "revert", "--no-edit", "HEAD"]
            )
            if rc == 0:
                self.state.add_system_message("undo: HEAD reverted with a new commit.")
            else:
                self.state.add_log(f"undo: revert failed: {err}", level="ERROR")
        except Exception as exc:
            log_exception("tui.Worker._do_undo", exc)
            self.state.add_log(f"undo error: {exc}", level="ERROR")

    # ----- /doctor ----------------------------------------------------------

    def _do_doctor(self, fix: bool) -> None:
        self.state.set_phase("doctor", busy=True)
        try:
            from ..config import load_clk_config as _lcc
            from ..config import load_providers_config as _lpc
            from ..providers import available_providers
            prov_cfg = _lpc(self.paths)
            clk_cfg = _lcc(self.paths)
            auth_mode = (clk_cfg.get("auth_mode") or "cli").lower() if isinstance(clk_cfg, dict) else "cli"
            findings: List[Tuple[str, str, str]] = []  # (level, name, message)
            avail = available_providers(prov_cfg)
            active = prov_cfg.get("active") or clk_cfg.get("default_provider") or "shell"
            for name, ok in avail.items():
                if ok:
                    findings.append(("ok", name, "available"))
                else:
                    findings.append(("warn" if name != active else "fail", name, "unavailable"))
            # Known-bad combos.
            import os as _os
            if active == "claude" and auth_mode == "apikey" and not _os.environ.get("ANTHROPIC_API_KEY"):
                findings.append(("fail", "anthropic_key", "CLK_AUTH_MODE=apikey but ANTHROPIC_API_KEY is unset"))
            if active == "codex" and auth_mode == "apikey" and not _os.environ.get("OPENAI_API_KEY"):
                findings.append(("fail", "openai_key", "CLK_AUTH_MODE=apikey but OPENAI_API_KEY is unset"))
            # Git / GitHub.
            if not is_repo(self.paths.root):
                findings.append(("warn", "git", "no git repo at project root; auto-commit disabled"))
            # Emit.
            for level, name, msg in findings:
                self.state.add_system_message(f"doctor :: [{level:<4}] {name}: {msg}")
            failures = [f for f in findings if f[0] == "fail"]
            if not failures:
                self.state.add_system_message("doctor: all checks passed.")
                return
            if not fix:
                self.state.add_system_message(
                    f"doctor: {len(failures)} failure(s). Re-run as /doctor --fix to attempt repairs."
                )
                return
            for _, name, _ in failures:
                if name in ("anthropic_key", "openai_key"):
                    self.state.add_system_message(
                        f"doctor --fix: run /configure {active} to set the missing API key"
                    )
                elif name == active:
                    self.state.add_system_message(f"doctor --fix: run /install {name}")
        except Exception as exc:
            log_exception("tui.Worker._do_doctor", exc)
            self.state.add_log(f"doctor error: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)

    # ----- /diag ------------------------------------------------------------

    def _do_diag(self) -> None:
        import tarfile
        import time as _time
        ts = _time.strftime("%Y%m%d-%H%M%S")
        out_path = self.paths.root / f"clk-diag-{ts}.tar.gz"
        self.state.set_phase("diag", busy=True)
        try:
            # Build a redacted .env first in a tempfile.
            env_path = self.paths.root / ".env"
            redacted = None
            if env_path.exists():
                redacted_lines = []
                for line in env_path.read_text(encoding="utf-8").splitlines():
                    if "=" in line and not line.lstrip().startswith("#"):
                        k, v = line.split("=", 1)
                        if any(s in k.upper() for s in ("KEY", "TOKEN", "SECRET", "PASS")):
                            v = f"<redacted: {len(v)} chars>"
                        redacted_lines.append(f"{k}={v}")
                    else:
                        redacted_lines.append(line)
                redacted = self.paths.state / ".env.redacted"
                redacted.write_text("\n".join(redacted_lines) + "\n", encoding="utf-8")

            with tarfile.open(out_path, "w:gz") as tf:
                # Pick up logs (last ~5MB total), state, last 3 runs.
                for sub in ("logs", "state"):
                    d = self.paths.clk / sub
                    if d.exists():
                        tf.add(d, arcname=f".clk/{sub}")
                runs_dir = self.paths.runs
                if runs_dir.exists():
                    runs = sorted([p for p in runs_dir.glob("*") if p.is_dir()],
                                  reverse=True)[:3]
                    for r in runs:
                        tf.add(r, arcname=f".clk/runs/{r.name}")
                if redacted and redacted.exists():
                    tf.add(redacted, arcname=".env.redacted")
            if redacted and redacted.exists():
                redacted.unlink()
            self.state.add_system_message(f"diag: wrote {out_path}")
            self.state.add_system_message("share this tarball in your bug report (API keys are redacted)")
        except Exception as exc:
            log_exception("tui.Worker._do_diag", exc)
            self.state.add_log(f"diag error: {exc}", level="ERROR")
        finally:
            self.state.set_phase("idle", busy=False)

    # ----- /tutorial --------------------------------------------------------

    def _do_tutorial(self) -> None:
        # Switch to the shell provider, sandbox state under
        # .clk/state/.tutorial/, run one engineering cycle, restore.
        original_provider = self.state.provider
        try:
            with self.state.lock:
                self.state.in_tutorial = True
            self.state.add_system_message(
                "tutorial: switching to the shell provider; nothing will be charged."
            )
            self._do_set_provider("shell")
            self.state.add_system_message(
                "tutorial: idea = 'Add a hello() function to greeter.py'"
            )
            self._do_idea("Add a hello() function to greeter.py")
            self._do_workflow("engineering")
            self.state.add_system_message("tutorial: done. Type /quit, or type an idea to keep going.")
            # Mark seen so the welcome banner stops mentioning the tutorial.
            try:
                if self.paths and self.paths.state:
                    (self.paths.state / ".seen-tutorial").write_text("seen\n", encoding="utf-8")
            except Exception as _exc:
                logger.debug("could not persist tutorial marker: %s", _exc)
        except Exception as exc:
            log_exception("tui.Worker._do_tutorial", exc)
            self.state.add_log(f"tutorial error: {exc}", level="ERROR")
        finally:
            with self.state.lock:
                self.state.in_tutorial = False
            # Restore the user's previous provider if it was something other than shell.
            if original_provider and original_provider != "shell":
                self._do_set_provider(original_provider)

    # ----- /workspaces ------------------------------------------------------

    def _do_workspaces(self, payload: Dict[str, Any]) -> None:
        action = (payload.get("action") or "list").lower()
        args = payload.get("args") or []
        # Workspaces live one dir above the kickoff dir (the kickoff was
        # created under <repo>/workspace/kickoff-<ts>). Walk up to find
        # the workspace/ parent.
        kickoff_dir = self.paths.root
        ws_parent = (
            kickoff_dir.parent
            if kickoff_dir.parent.name == "workspace"
            else (kickoff_dir / ".." / "..").resolve() / "workspace"
        )
        if action == "list":
            if not ws_parent.exists():
                self.state.add_system_message("workspaces: no workspace/ dir found")
                return
            count = 0
            for d in sorted(ws_parent.glob("kickoff-*"), reverse=True):
                if not d.is_dir():
                    continue
                count += 1
                idea = ""
                idea_path = d / ".clk" / "state" / "idea.json"
                if idea_path.exists():
                    try:
                        idea = (json.loads(idea_path.read_text(encoding="utf-8")).get("title") or "")[:60]
                    except Exception:
                        idea = ""
                marker = "* " if d.resolve() == kickoff_dir.resolve() else "  "
                self.state.add_system_message(f"{marker}{d.name} :: {idea}")
            if count == 0:
                self.state.add_system_message("workspaces: no kickoff dirs yet")
        elif action == "rename":
            if len(args) < 2:
                self.state.add_log("workspaces rename: usage /workspaces rename <old> <new>", level="WARN")
                return
            old, new = ws_parent / args[0], ws_parent / args[1]
            if not old.exists():
                self.state.add_log(f"workspaces rename: {old} not found", level="WARN")
                return
            if new.exists():
                self.state.add_log(f"workspaces rename: {new} already exists", level="WARN")
                return
            old.rename(new)
            self.state.add_system_message(f"workspaces: renamed {args[0]} -> {args[1]}")
        elif action == "switch":
            self.state.add_system_message(
                "workspaces switch: /quit this TUI, then cd into the target dir and run ./.clk/scripts/clk tui"
            )
        elif action == "clean":
            self.state.add_system_message(
                "workspaces clean: run `./kickoff.sh --clean 7d` from the repo root — "
                "it prompts before deleting."
            )
        else:
            self.state.add_log(f"workspaces: unknown action {action}", level="WARN")

    def _maybe_commit(self, agent: str, objective: str, validation: str, *files: str) -> None:
        try:
            if not is_repo(self.paths.root):
                return
            if not has_changes(self.paths.root):
                return
            if not add_all(self.paths.root):
                return
            ok = git_commit(
                self.paths.root,
                agent=agent,
                objective=objective,
                files_changed=list(files),
                validation=validation,
                next_step="continue conversation",
            )
            if not ok:
                return
            # Push to GitHub if the user opted in (CLK_GITHUB_PUSH_ON_COMMIT=true)
            # and there's actually a remote. Errors are non-fatal — the
            # commit is local-only until the user can push themselves.
            import os
            push_on_commit = os.environ.get("CLK_GITHUB_PUSH_ON_COMMIT", "false").lower() == "true"
            if push_on_commit and has_remote(self.paths.root):
                self.state.add_log("pushing commit to origin…", level="SYSTEM")
                if git_push(self.paths.root):
                    self.state.add_log("push succeeded.", level="SYSTEM")
                else:
                    self.state.add_log(
                        "push failed — commit is still saved locally. /github to re-check the remote.",
                        level="WARN",
                    )
            # Refresh the title-bar ahead counter either way so the user
            # can see at a glance how many unpushed commits they have.
            try:
                ahead = commits_ahead(self.paths.root)
                with self.state.lock:
                    self.state.github_ahead = ahead
            except Exception as _exc:
                logger.debug("could not refresh unpushed-commit counter: %s", _exc)
        except Exception as exc:
            log_exception("tui.Worker._maybe_commit", exc)


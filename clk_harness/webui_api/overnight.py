"""Web-UI REST endpoints for hands-off overnight runs.

Exposes:
* ``POST /api/workspaces/{workspace_id}/overnight`` - start an overnight run
  through :mod:`clk_harness.orchestration.sandbox_launcher` so the container
  guard always applies.
* ``GET /api/workspaces/{workspace_id}/overnight`` - read status from
  ``.clk/state/overnight/<run>/end-state.json`` and check whether ``STOP`` is
  present.
* ``POST /api/workspaces/{workspace_id}/overnight/stop`` - write the graceful
  ``STOP`` file for a run and emit ``overnight_stop_requested`` to
  ``activity.jsonl``.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from pydantic import BaseModel

from ..config import Paths, load_clk_config
from ..log import get_logger, log_exception
from ..orchestration import sandbox, sandbox_launcher
from ..orchestration.overnight import (
    END_STATE_FILE,
    RUNS_DIRNAME,
    OvernightAlreadyRunningError,
    OvernightError,
    clear_active_run,
    load_end_state,
    run_serialized_start,
    validate_run_name,
)
from ..utils.activity_log import log_event
from .router import _require_workspace, router

logger = get_logger(__name__)

class OvernightStartRequest(BaseModel):
    objective: str = ""
    run_name: str = "nightly"
    max_iterations: Optional[int] = None
    max_tokens: Optional[int] = None
    max_hours: Optional[float] = None
    worktree: bool = False
    push: bool = False
    resume: Optional[str] = None
    allow_unsandboxed: bool = False


class OvernightStopRequest(BaseModel):
    run_name: str = "nightly"
    force: bool = False


def _drop_crew_task(paths: Paths, run_name: str) -> None:
    """Roll back a crew task registered for a refused start (best effort)."""
    try:
        from ..orchestration.overnight import release_overnight_crew_task

        release_overnight_crew_task(paths, run_name)
    except Exception:  # noqa: BLE001 - cleanup must not mask the refusal
        pass


def _validate_run_name(run_name: str) -> str:
    try:
        return validate_run_name(run_name)
    except OvernightError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _build_argv(req: OvernightStartRequest, run_name: str, run_id: str = "") -> List[str]:
    argv: List[str] = ["clk", "overnight"]
    if req.objective.strip():
        argv.append(req.objective.strip())
    if req.max_iterations is not None:
        argv += ["--max-iterations", str(req.max_iterations)]
    if req.max_tokens is not None:
        argv += ["--max-tokens", str(req.max_tokens)]
    if req.max_hours is not None:
        argv += ["--max-hours", str(req.max_hours)]
    if req.worktree:
        argv.append("--worktree")
    if req.push:
        argv.append("--push")
    if req.resume:
        argv += ["--resume", req.resume]
    if run_name != "nightly":
        argv += ["--run-name", run_name]
    if run_id:
        argv += ["--run-id", run_id]
    return argv


def _list_runs(paths: Paths) -> List[Dict[str, Any]]:
    base = paths.state / RUNS_DIRNAME
    if not base.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        state = load_end_state(paths, child.name)
        stop_requested = (child / "STOP").is_file()
        out.append({
            "run_name": child.name,
            "status": (state or {}).get("status") or ("stopping" if stop_requested else "idle"),
            "stop_requested": stop_requested,
            "end_state": state,
        })
    return out


@router.get("/api/workspaces/{workspace_id}/overnight")
async def get_overnight_status(
    workspace_id: str,
    run_name: str = "nightly",
) -> Dict[str, Any]:
    """Read overnight status from ``end-state.json`` and report all runs."""
    paths = _require_workspace(workspace_id)
    target = _validate_run_name(run_name)
    state = load_end_state(paths, target)
    run_dir = paths.state / RUNS_DIRNAME / target
    stop_requested = (run_dir / "STOP").is_file()
    status = (state or {}).get("status") or ("stopping" if stop_requested else "idle")
    return {
        "ok": True,
        "workspace_id": workspace_id,
        "run_name": target,
        "status": status,
        "stop_requested": stop_requested,
        "end_state": state,
        "end_state_path": str(run_dir / END_STATE_FILE),
        "runs": _list_runs(paths),
    }


def _start_in_container_async(
    paths: Paths, cfg: Dict[str, Any], run_name: str, req: "OvernightStartRequest", run_id: str = ""
) -> None:
    """Start the in-container loop on a daemon thread so the API returns promptly."""
    from ..cli import _capture_idea, _make_evaluator, _make_runner
    from ..orchestration.overnight import OvernightConfig, OvernightRun

    # The loop reads the workspace idea (agent prompts load idea.json/system_brief.md),
    # so a run started here must capture its objective like the CLI does, or a workspace
    # with an old idea runs the wrong task. Fail closed if writing the objective fails.
    if req.objective.strip():
        _capture_idea(paths, req.objective.strip())

    ov_cfg = OvernightConfig(
        run_name=run_name,
        run_id=run_id,
        branch=req.resume or None,
        max_iterations=int(req.max_iterations) if req.max_iterations is not None else 20,
        max_tokens=int(req.max_tokens) if req.max_tokens is not None else 200_000,
        max_hours=float(req.max_hours) if req.max_hours is not None else 8.0,
        allow_unsandboxed=req.allow_unsandboxed,
    )

    def _target() -> None:
        try:
            OvernightRun(paths, ov_cfg, runner=_make_runner(paths), evaluator=_make_evaluator(paths)).run()
        except Exception as exc:  # background thread: record and stop
            log_event(paths, "overnight_aborted", run_name=run_name, reason=str(exc))
        finally:
            clear_active_run(paths, run_name, run_id)
            # The crew task and its slot live exactly as long as the run.
            try:
                from ..orchestration.overnight import release_overnight_crew_task

                release_overnight_crew_task(paths, run_name)
            except Exception:  # noqa: BLE001 - cleanup must not mask the result
                pass

    threading.Thread(target=_target, daemon=True).start()


@router.post("/api/workspaces/{workspace_id}/overnight")
async def start_overnight(
    workspace_id: str,
    req: OvernightStartRequest,
) -> Dict[str, Any]:
    """Launch an overnight run via ``sandbox_launcher`` so the container rule applies."""
    paths = _require_workspace(workspace_id)
    run_name = _validate_run_name(req.run_name)
    if req.push:
        raise HTTPException(status_code=400, detail="--push is not supported yet")
    if req.worktree:
        # Recorded gap (s22): the isolated worktree is not created or bound through
        # the container launch yet; see docs/QUICKSTART.md.
        raise HTTPException(status_code=400, detail="--worktree is not supported yet")
    if not req.objective.strip() and not req.resume:
        raise HTTPException(status_code=400, detail="objective or resume branch is required")
    cfg = load_clk_config(paths)
    run_id = uuid.uuid4().hex
    argv = _build_argv(req, run_name, run_id)
    if not sandbox.in_container() and not req.allow_unsandboxed:
        try:
            log_path = paths.logs / f"overnight-{run_name}.log"

            def _launch() -> object:
                from ..orchestration.overnight import register_overnight_crew_task, release_overnight_crew_task
                admitted = register_overnight_crew_task(
                    paths,
                    run_name=run_name,
                    objective=req.objective.strip(),
                    branch=req.resume or f"overnight/{run_name}",
                    worktree="",
                )
                if admitted is None:
                    raise OvernightAlreadyRunningError(f"overnight run {run_name!r} refused: crew cap full")
                try:
                    return sandbox_launcher.launch_background(
                        sandbox_launcher.docker_runner_background,
                        cfg,
                        str(paths.root),
                        argv=argv,
                        log_path=str(log_path),
                    )
                except Exception:
                    release_overnight_crew_task(paths, run_name)
                    raise

            run_serialized_start(paths, run_name, run_id, _launch)
            log_event(
                paths,
                "overnight_started",
                run_name=run_name,
                objective=req.objective.strip(),
                containerized=True,
            )
        except OvernightAlreadyRunningError as exc:
            log_event(paths, "overnight_refused", run_name=run_name, reason=str(exc))
            _drop_crew_task(paths, run_name)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (sandbox_launcher.SandboxLauncherError, sandbox.SandboxRefused) as exc:
            log_event(paths, "overnight_refused", run_name=run_name, reason=str(exc))
            _drop_crew_task(paths, run_name)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "workspace_id": workspace_id,
            "run_name": run_name,
            "run_id": run_id,
            "status": "started",
            "returncode": 0,
            "end_state": None,
        }

    try:
        sandbox.require_container(allow_override=req.allow_unsandboxed)
    except sandbox.SandboxRefused as exc:
        log_event(paths, "overnight_refused", run_name=run_name, reason=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if sandbox.in_container() or req.allow_unsandboxed:
        # Inside the container (or an unsandboxed override) this request is the run:
        # register it as a crew task and take one slot before the loop starts, so the
        # watcher sees ``overnight-<run>`` and ``crew.max_parallel`` applies. The slot is
        # released by the loop's own finally and again here if startup fails.
        from ..orchestration.overnight import register_overnight_crew_task

        admitted = register_overnight_crew_task(
            paths,
            run_name=run_name,
            objective=req.objective.strip(),
            branch=req.resume or f"overnight/{run_name}",
            worktree="",
        )
        if admitted is None:
            reason = f"overnight run {run_name!r} refused: crew cap full"
            log_event(paths, "overnight_refused", run_name=run_name, reason=reason)
            raise HTTPException(status_code=409, detail=reason)
        try:
            run_serialized_start(
                paths,
                run_name,
                run_id,
                lambda: _start_in_container_async(paths, cfg, run_name, req, run_id),
            )
        except OvernightAlreadyRunningError as exc:
            _drop_crew_task(paths, run_name)
            log_event(paths, "overnight_refused", run_name=run_name, reason=str(exc))
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            _drop_crew_task(paths, run_name)
            log_exception("webui_api.overnight.start_in_container", exc)
            log_event(paths, "overnight_aborted", run_name=run_name, reason=str(exc))
            raise HTTPException(status_code=500, detail=f"failed to start overnight run: {exc}") from exc
    log_event(
        paths,
        "overnight_started",
        run_name=run_name,
        objective=req.objective.strip(),
        containerized=sandbox.in_container(),
    )
    return {
        "ok": True,
        "workspace_id": workspace_id,
        "run_name": run_name,
        "run_id": run_id,
        "status": "started",
        "argv": argv,
        "end_state": None,
    }


@router.post("/api/workspaces/{workspace_id}/overnight/stop")
async def stop_overnight(
    workspace_id: str,
    req: Optional[OvernightStopRequest] = None,
) -> Dict[str, Any]:
    """Write the ``STOP`` marker file for an overnight run."""
    paths = _require_workspace(workspace_id)
    body = req or OvernightStopRequest()
    run_name = _validate_run_name(body.run_name)
    run_dir: Path = paths.state / RUNS_DIRNAME / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    stop_path = run_dir / "STOP"
    stop_path.write_text("force\n" if body.force else "stop\n", encoding="utf-8")
    log_event(paths, "overnight_stop_requested", run_name=run_name, force=body.force)
    logger.info("overnight: wrote STOP file %s", stop_path)
    return {
        "ok": True,
        "workspace_id": workspace_id,
        "run_name": run_name,
        "stop_file": str(stop_path),
        "force": body.force,
    }

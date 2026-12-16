"""Red-first regression tests for clk-firstmate-s21 delta review round 4 (M1-M4, L1)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from clk_harness.cli import _capture_idea
from clk_harness.config import Paths
from clk_harness.integrations.telegram.bot import BotState, _watch_overnight_completion
from clk_harness.orchestration.overnight import RUNS_DIRNAME
from clk_harness.orchestration.overnight_wait import InterruptHandler
from clk_harness.webui_api import overnight as ov_api


def _make_workspace(root: Path, ws_id: str = "ws-r4") -> Paths:
    ws = root / ws_id
    paths = Paths(root=ws)
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.state.mkdir(parents=True, exist_ok=True)
    paths.logs.mkdir(parents=True, exist_ok=True)
    return paths


def test_m1_failed_idea_or_brief_write_fails_request_without_launching_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    (paths.state / "idea.json").write_text(json.dumps({"title": "old", "statement": "old task"}), encoding="utf-8")

    # _capture_idea must not silently swallow system_brief.md write errors.
    orig_write_text = Path.write_text

    def fail_brief(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name == "system_brief.md":
            raise OSError("disk full")
        return orig_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_brief)
    with pytest.raises(OSError, match="disk full"):
        _capture_idea(paths, "new task")

    # REST start must fail before spawning a worker thread when _capture_idea fails.
    monkeypatch.setattr(ov_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr(ov_api.sandbox, "in_container", lambda **kw: True)
    launched: List[bool] = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: launched.append(True))

    req = ov_api.OvernightStartRequest(objective="new task", allow_unsandboxed=True)
    with pytest.raises(HTTPException):
        asyncio.run(ov_api.start_overnight("ws-r4", req))
    assert launched == [], "worker thread must not launch when objective capture fails"


def test_m2_force_stop_file_takes_precedence_after_first_sigint(tmp_path: Path) -> None:
    stop_file = tmp_path / "STOP"
    killed: List[int] = []
    handler = InterruptHandler(kill_pg=killed.append, stop_file=stop_file)
    handler.note_pgid(4242)

    # First SIGINT sets graceful=True.
    handler.handle_sigint(2, None)
    assert handler.poll() == "graceful"

    # A subsequent REST force marker must still return "force" and kill the blocked provider.
    stop_file.write_text("force\n", encoding="utf-8")
    assert handler.poll() == "force"


def test_m3_telegram_watcher_waits_past_two_hours_up_to_run_budget(tmp_path: Path) -> None:
    now = [0.0]

    async def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    class _FakeResp:
        def __init__(self, payload: Dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Dict[str, Any]:
            return self._payload

    class _FakeHttp:
        async def get(self, url: str, params: Dict[str, Any]) -> _FakeResp:
            # Finish at 3 hours (10,800s), past the old 2-hour cap (240 * 30s = 7,200s).
            if now[0] >= 10_800.0:
                return _FakeResp({"end_state": {"run_id": "run-3h", "status": "completed", "iterations": 5}})
            return _FakeResp({"end_state": None})

    sent: List[str] = []

    class _FakeChat:
        id = 1

        async def send_message(self, text: str) -> None:
            sent.append(text)

    state = BotState(token="tok", allowlist=set(), client=SimpleNamespace(_c=lambda: _FakeHttp()),
                     workspace="ws-r4", activity_log=None)
    asyncio.run(
        _watch_overnight_completion(
            state,
            _FakeChat(),
            "ws-r4",
            "nightly",
            "run-3h",
            poll_interval=30.0,
            max_hours=8.0,
            clock=lambda: now[0],
            sleep=fake_sleep,
        )
    )
    assert len(sent) == 1, f"expected late 3h summary to be delivered, got {sent}"
    assert "completed" in sent[0].lower()


def test_m4_consecutive_start_retires_previous_force_stop_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    run_dir = paths.state / RUNS_DIRNAME / "nightly"
    run_dir.mkdir(parents=True, exist_ok=True)
    stop_file = run_dir / "STOP"
    stop_file.write_text("force\n", encoding="utf-8")

    monkeypatch.setattr(ov_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr(ov_api.sandbox, "in_container", lambda **kw: True)
    monkeypatch.setattr(ov_api, "_start_in_container_async", lambda *a, **k: None)

    req = ov_api.OvernightStartRequest(objective="second run", run_name="nightly", allow_unsandboxed=True)
    res = asyncio.run(ov_api.start_overnight("ws-r4", req))
    assert res["ok"] is True
    assert not stop_file.exists(), "stale STOP marker from prior forced run must be retired before starting next run"

    # A stop arriving *after* acceptance must still be preserved.
    asyncio.run(ov_api.stop_overnight("ws-r4", ov_api.OvernightStopRequest(run_name="nightly", force=True)))
    assert stop_file.exists()


def test_l1_watch_thread_survives_delayed_start_after_stop_watching(tmp_path: Path) -> None:
    handler = InterruptHandler(stop_file=tmp_path / "STOP")
    errors: List[BaseException] = []
    started = threading.Event()
    proceed = threading.Event()

    orig_watch = handler._watch

    def delayed_watch(*args: Any, **kwargs: Any) -> None:
        started.set()
        proceed.wait(timeout=2.0)
        try:
            orig_watch(*args, **kwargs)
        except BaseException as exc:  # pragma: no cover - test assertion
            errors.append(exc)

    handler._watch = delayed_watch  # type: ignore[method-assign]
    handler.start_watching()
    assert started.wait(timeout=2.0)
    # Stop clears _watch_stop before the delayed thread enters _watch.
    t = handler._watch_thread
    handler._watch_stop.set()  # type: ignore[union-attr]
    handler._watch_stop = None
    handler._watch_thread = None
    proceed.set()
    assert t is not None
    t.join(timeout=2.0)
    assert errors == [], f"_watch raised when _watch_stop was cleared before entry: {errors}"

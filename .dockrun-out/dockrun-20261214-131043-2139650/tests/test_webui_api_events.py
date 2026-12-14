"""Tests for the web-UI activity endpoints (clk_harness/webui_api/events.py).

Event parsing (activity history), tailing (harness logs) and SSE formatting
(the activity stream), driven directly against a tmp_path workspace with no
network and no real server.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from clk_harness.config import Paths
from clk_harness.webui_api import events


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    paths = Paths(root=tmp_path)
    paths.ensure()
    monkeypatch.setattr(events, "_require_workspace", lambda workspace_id: paths)
    return paths


def _seed_activity(paths: Paths, rows: List[Dict[str, Any]]) -> None:
    log = paths.logs / "activity.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _write_log(paths: Paths, name: str, lines: List[str], mtime: float) -> None:
    p = paths.logs / name
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(p, (mtime, mtime))


class _FakeRequest:
    def __init__(self) -> None:
        self.disconnected = False

    async def is_disconnected(self) -> bool:
        return self.disconnected


# ---------------------------------------------------------------------------
# Activity history: parsing and normalising
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_activity_parses_and_normalizes_events(ws: Paths) -> None:
    _seed_activity(ws, [
        {"event": "agent_dispatch", "agent": "engineer", "run_id": "r1"},
        {"event": "agent_response", "agent": "engineer", "run_id": "r1", "ok": True,
         "tokens_in": 10, "tokens_out": 5},
        {"event": "git_commit", "message": "init"},
    ])
    body = await events.get_activity("ws", offset=0, limit=500, kinds=None)
    assert body["ok"] is True
    assert body["count"] == 3
    kinds = [e["kind"] for e in body["events"]]
    assert kinds == ["agent_dispatch", "agent_response", "git_commit"]
    # Normalisation: seq, severity and category come from the raw record.
    assert [e["seq"] for e in body["events"]] == [0, 1, 2]
    assert body["events"][0]["severity"] == "info"
    assert body["events"][0]["category"] == "dispatch"
    assert body["events"][1]["severity"] == "success"
    assert body["events"][2]["category"] == "git"
    # The raw record is carried through for the UI.
    assert body["events"][2]["payload"]["message"] == "init"


@pytest.mark.asyncio
async def test_activity_kinds_filter_trims_spaces(ws: Paths) -> None:
    _seed_activity(ws, [
        {"event": "agent_dispatch", "agent": "a"},
        {"event": "git_commit", "message": "init"},
        {"event": "prompt_sent", "agent": "a"},
    ])
    body = await events.get_activity("ws", offset=0, limit=500, kinds="git_commit, agent_dispatch")
    assert body["ok"] is True
    assert [e["kind"] for e in body["events"]] == ["agent_dispatch", "git_commit"]
    assert body["count"] == 2


@pytest.mark.asyncio
async def test_activity_limit_caps_the_page(ws: Paths) -> None:
    _seed_activity(ws, [{"event": "git_commit", "message": str(i)} for i in range(5)])
    body = await events.get_activity("ws", offset=0, limit=2, kinds=None)
    assert body["ok"] is True
    assert body["count"] == 2
    assert [e["payload"]["message"] for e in body["events"]] == ["0", "1"]


@pytest.mark.asyncio
async def test_activity_missing_log_is_empty(ws: Paths) -> None:
    body = await events.get_activity("ws", offset=0, limit=500, kinds=None)
    assert body == {"ok": True, "events": [], "next_offset": 0, "count": 0}


# ---------------------------------------------------------------------------
# Harness logs: bounded tailing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_harness_logs_tails_newest_file_last(ws: Paths) -> None:
    _write_log(ws, "a.log", ["a1", "a2"], 1000.0)
    _write_log(ws, "b.log", ["b1", "b2"], 2000.0)
    body = await events.get_harness_logs("ws", tail=3)
    assert body["ok"] is True
    assert body["count"] == 3
    # The oldest file's earlier lines are dropped; the newest file's lines stay last.
    assert [(e["file"], e["line"]) for e in body["lines"]] == [
        ("a.log", "a2"), ("b.log", "b1"), ("b.log", "b2"),
    ]


@pytest.mark.asyncio
async def test_harness_logs_small_file_keeps_every_line(ws: Paths) -> None:
    _write_log(ws, "init.log", ["one", "two", "three"], 1000.0)
    body = await events.get_harness_logs("ws", tail=10)
    assert body["count"] == 3
    assert [e["line"] for e in body["lines"]] == ["one", "two", "three"]


@pytest.mark.asyncio
async def test_harness_logs_bounded_read_of_a_large_file(ws: Paths) -> None:
    # 20 lines of 99 bytes each (100 with the newline). tail=5 reads only the
    # last 5*120 bytes, so the entry list is the tail, never the whole file.
    lines = [f"{i:02d} " + "x" * 96 for i in range(1, 21)]
    assert len(lines[0]) == 99
    _write_log(ws, "big.log", lines, 1000.0)
    body = await events.get_harness_logs("ws", tail=5)
    assert body["count"] == 5
    assert [e["line"][:2] for e in body["lines"]] == ["16", "17", "18", "19", "20"]


@pytest.mark.asyncio
async def test_harness_logs_skips_blank_lines_and_non_log_files(ws: Paths) -> None:
    _write_log(ws, "run.log", ["first", "", "  ", "last"], 1000.0)
    (ws.logs / "notes.txt").write_text("not a log\n", encoding="utf-8")
    body = await events.get_harness_logs("ws", tail=10)
    assert body["count"] == 2
    assert [e["line"] for e in body["lines"]] == ["first", "last"]
    assert all(e["file"] == "run.log" for e in body["lines"])


@pytest.mark.asyncio
async def test_harness_logs_missing_dir_is_empty(ws: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fresh = Paths(root=tmp_path / "fresh")
    fresh.ensure()
    fresh.logs.rmdir()
    monkeypatch.setattr(events, "_require_workspace", lambda workspace_id: fresh)
    body = await events.get_harness_logs("ws", tail=10)
    assert body == {"ok": True, "lines": [], "count": 0}


# ---------------------------------------------------------------------------
# Activity stream: SSE formatting
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stream_from_start_emits_normalized_data_frames(ws: Paths) -> None:
    _seed_activity(ws, [
        {"event": "agent_dispatch", "agent": "a", "run_id": "r1"},
        {"event": "git_commit", "message": "init"},
    ])
    resp = await events.stream_activity("ws", _FakeRequest(), from_="start")
    assert resp.media_type == "text/event-stream"
    assert resp.headers["Cache-Control"] == "no-cache"
    frames: List[str] = []
    async for chunk in resp.body_iterator:
        frames.append(chunk)
        if len(frames) >= 2:
            break
    assert all(f.startswith("data: ") and f.endswith("\n\n") for f in frames)
    payloads = [json.loads(f[len("data: "):]) for f in frames]
    assert [p["kind"] for p in payloads] == ["agent_dispatch", "git_commit"]
    assert [p["seq"] for p in payloads] == [0, 1]


@pytest.mark.asyncio
async def test_stream_keeps_alive_when_idle(ws: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(events.asyncio, "sleep", _no_sleep)
    resp = await events.stream_activity("ws", _FakeRequest(), from_="end")
    frames: List[str] = []
    async for chunk in resp.body_iterator:
        frames.append(chunk)
        if chunk.startswith(": keepalive"):
            break
    assert frames == [": keepalive\n\n"]

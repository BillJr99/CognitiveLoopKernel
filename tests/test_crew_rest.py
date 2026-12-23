"""In-process ASGI tests for the crew REST surface (webui_api/crew.py).

Drives ``clk_harness.api.app`` through httpx ASGITransport, like
tests/test_webui_api.py: no server, no subprocess, no network, no model.
Crew tasks are created directly through the durable registry
(:mod:`clk_harness.orchestration.crew.state`).
"""

from __future__ import annotations

import json
import os
import uuid
from typing import AsyncIterator

import pytest
import pytest_asyncio

os.environ.setdefault("CLK_WORKSPACES_DIR", "/tmp/clk-workspaces-crew-rest-test")

from fastapi import HTTPException  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from clk_harness import api  # noqa: E402
from clk_harness.api import app  # noqa: E402
from clk_harness.config import Paths  # noqa: E402
from clk_harness.orchestration.crew import state as crew_state  # noqa: E402
from clk_harness.webui_api import crew as crew_api  # noqa: E402


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _make_workspace(client: AsyncClient) -> str:
    r = await client.post("/api/workspaces", json={"name": f"crew-{uuid.uuid4().hex[:8]}"})
    assert r.status_code == 201, r.text
    return r.json()["workspace_id"]


def _paths(workspace_id: str) -> Paths:
    paths = Paths(root=api._workspace_path(workspace_id))
    paths.ensure()
    return paths


def _activity(paths: Paths) -> list:
    path = paths.logs / "activity.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def test_list_empty_then_one_task(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"

    r = await client.get(base)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["tasks"] == []

    paths = _paths(wid)
    crew_state.create_task(
        paths,
        "task-1",
        title="Ship the parser",
        shape="ship",
        backend="claude",
        branch="feat/parser",
    )
    r = await client.get(base)
    assert r.status_code == 200
    tasks = r.json()["tasks"]
    assert [t["id"] for t in tasks] == ["task-1"]
    assert tasks[0]["title"] == "Ship the parser"
    assert tasks[0]["branch"] == "feat/parser"


async def test_get_task_and_report_404_for_missing(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")

    r = await client.get(f"{base}/task-1")
    assert r.status_code == 200
    assert r.json()["task"]["id"] == "task-1"

    # No report written yet, and no such task at all: both 404.
    r = await client.get(f"{base}/task-1/report")
    assert r.status_code == 404
    r = await client.get(f"{base}/nope/report")
    assert r.status_code == 404


async def test_report_returns_text_when_present(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "scout-1", title="Survey", shape="scout")
    (crew_state.task_dir(paths, "scout-1") / "report.md").write_text(
        "# Report\n\n## Decisions\n- pick A\n", encoding="utf-8"
    )

    r = await client.get(f"{base}/scout-1/report")
    assert r.status_code == 200
    assert "pick A" in r.json()["report"]


async def test_cancel_marks_status(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")

    r = await client.post(f"{base}/task-1/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    folded = crew_state.fold_status(paths, "task-1")
    assert folded["status"] == "CANCELLED"
    assert r.json()["task"]["state"] == "CANCELLED"


async def test_mode_roundtrip(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew/mode"

    r = await client.put(base, json={"quiet": True})
    assert r.status_code == 200
    assert r.json()["mode"]["quiet"] is True
    assert r.json()["mode"]["afk"] is False

    r = await client.get(base)
    assert r.status_code == 200
    assert r.json()["mode"] == {"quiet": True, "afk": False}

    r = await client.put(base, json={"afk": True})
    assert r.json()["mode"] == {"quiet": True, "afk": True}


async def test_events_visible_in_activity(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")

    await client.post(f"{base}/task-1/cancel")
    await client.put(f"{base}/mode", json={"quiet": True})

    lines = (paths.logs / "activity.jsonl").read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines if line.strip()]
    kinds = {event.get("event") for event in events}
    assert any(str(kind).startswith("crew_task_") for kind in kinds)
    assert "crew_mode_changed" in kinds


async def test_task_pr_field_reads_pr_url(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")
    (crew_state.task_dir(paths, "task-1") / "meta.json").write_text(
        json.dumps({"id": "task-1", "pr_url": "https://example.invalid/pr/7"}),
        encoding="utf-8",
    )
    r = await client.get(f"{base}/task-1")
    assert r.status_code == 200
    assert r.json()["task"]["pr"] == "https://example.invalid/pr/7"


async def test_task_id_that_fails_validation_is_404(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    with pytest.raises(HTTPException) as exc:
        crew_api.crew_get(wid, "..")
    assert exc.value.status_code == 404


async def test_cancel_on_a_finished_task_is_refused(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")
    crew_state.append_status(paths, "task-1", "DONE", "committed")

    r = await client.post(f"{base}/task-1/cancel")
    assert r.status_code == 409
    assert crew_state.fold_status(paths, "task-1")["status"] == "DONE"


async def test_cancel_cannot_overwrite_a_merge_that_landed_first(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")
    crew_state.append_status(paths, "task-1", "STARTED", "running")
    # The route read STARTED; a runner merges before the cancel's append. The conditional
    # append sees MERGED and writes nothing, so MERGED stays final.
    crew_state.append_status(paths, "task-1", "MERGED", "merged")
    ok = crew_state.append_status_if(
        paths, "task-1", crew_api.CANCELLED, "cancelled from the web console", "STARTED"
    )
    assert ok is False
    assert crew_state.fold_status(paths, "task-1")["status"] == "MERGED"
    r = await client.post(f"{base}/task-1/cancel")
    assert r.status_code == 409
    assert not any(event.get("event") == "crew_task_cancelled" for event in _activity(paths))


async def test_cancel_reports_a_nonterminal_change_as_retryable(client: AsyncClient, monkeypatch) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")

    real = crew_state.append_status_if
    def raced(paths, task_id, status, text, if_status, **kwargs):
        # The runner starts the task between the route's read and its locked append.
        crew_state.append_status(paths, task_id, "STARTED", "running")
        return real(paths, task_id, status, text, if_status, **kwargs)

    monkeypatch.setattr(crew_api, "append_status_if", raced)
    r = await client.post(f"{base}/task-1/cancel")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "task_busy"
    assert crew_state.fold_status(paths, "task-1")["status"] == "STARTED"
    assert not any(event.get("event") == "crew_task_cancelled" for event in _activity(paths))


async def test_cancel_refuses_a_merge_that_lands_during_the_request(client: AsyncClient, monkeypatch) -> None:
    wid = await _make_workspace(client)
    base = f"/api/workspaces/{wid}/crew"
    paths = _paths(wid)
    crew_state.create_task(paths, "task-1", title="Ship it")

    real = crew_state.append_status_if
    def raced(paths, task_id, status, text, if_status, **kwargs):
        crew_state.append_status(paths, task_id, "MERGED", "merged")
        return real(paths, task_id, status, text, if_status, **kwargs)

    monkeypatch.setattr(crew_api, "append_status_if", raced)
    r = await client.post(f"{base}/task-1/cancel")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "task_finished"
    assert crew_state.fold_status(paths, "task-1")["status"] == "MERGED"
    assert not any(event.get("event") == "crew_task_cancelled" for event in _activity(paths))


def test_blocking_crew_routes_use_thread_pool() -> None:
    import inspect

    for route in crew_api.router.routes:
        if route.endpoint.__module__ == crew_api.__name__:
            assert not inspect.iscoroutinefunction(route.endpoint), route.path


@pytest.mark.asyncio
async def test_cannot_cancel_merged_pr(client: AsyncClient) -> None:
    wid = await _make_workspace(client)
    paths = _paths(wid)
    crew_state.create_task(paths, "merged", title="merged")
    crew_state.append_status(paths, "merged", "PR_MERGED", "")
    response = await client.post(f"/api/workspaces/{wid}/crew/merged/cancel")
    assert response.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("problems", [[], ["failed"]])
async def test_cancel_during_gauntlet_prevents_local_merge(client: AsyncClient, monkeypatch, problems) -> None:
    from clk_harness.orchestration.crew.runner import CrewRunner

    wid = await _make_workspace(client)
    paths = _paths(wid)
    task = crew_state.create_task(paths, "active", title="active", mode="local-only", worktree=str(paths.root))
    crew_state.append_status(paths, task.id, "RUNNING", "")

    def gauntlet(worktree):
        assert crew_api.crew_cancel(wid, task.id)["ok"]
        return problems

    calls = []
    runner = CrewRunner(paths, gauntlet=gauntlet)
    monkeypatch.setattr(runner, "_worktree_dirty", lambda directory: False)
    monkeypatch.setattr(runner, "_merge_in_progress", lambda: False)
    monkeypatch.setattr(runner, "_git", lambda args: calls.append(args) or "")
    result = runner.merge_task(task)
    assert not calls
    assert result == "cancelled"
    assert crew_state.fold_status(paths, task.id)["status"] == "CANCELLED"


@pytest.mark.asyncio
@pytest.mark.parametrize("queued,confirmed", [(True, False), (True, True), (False, True)])
async def test_cancel_pending_merge(client: AsyncClient, monkeypatch, queued, confirmed) -> None:
    from clk_harness.orchestration.crew import prmode

    wid = await _make_workspace(client)
    paths = _paths(wid)
    task = crew_state.create_task(paths, "queue", title="Queue", worktree=str(paths.root))
    url = "https://github.com/acme/repo/pull/7"
    prmode._record_pr(paths, task, url)
    status = prmode.PrStatus(state="OPEN", available=True, merge_state="CLEAN", target=url, head_oid="abc")
    mutations = []

    def run(argv, cwd=None):
        if argv[0] == "git":
            return prmode.CommandResult(0, "https://github.com/acme/repo.git", "")
        if argv[1] == "pr":
            return prmode.CommandResult(0, '{"state":"OPEN"}', "")
        assert argv[argv.index("--hostname") + 1] == "github.com"
        query = next(arg for arg in argv if arg.startswith("query="))
        if "mutation" in query:
            mutations.append(query)
            return prmode.CommandResult(0, '{"data":{}}', "")
        pending = not mutations or not confirmed
        pr = {"id": "node", "headRefOid": "abc", "state": "OPEN", "isInMergeQueue": queued and pending,
              "autoMergeRequest": {} if pending and not queued else None}
        return prmode.CommandResult(0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), "")

    monkeypatch.setattr(prmode, "run_command", run)
    assert not prmode.merge_pr(paths, task, status, runner=run).ok
    crew_state.append_status(paths, task.id, "PR_WAITING", "")
    response = await client.post(f"/api/workspaces/{wid}/crew/queue/cancel")
    if confirmed:
        assert response.status_code == 200
        assert crew_state.fold_status(paths, task.id)["status"] == "CANCELLED"
    else:
        assert response.status_code == 409
        assert "GitHub may still merge" in response.json()["error"]["message"]
        assert crew_state.fold_status(paths, task.id)["status"] == "PR_WAITING"
    assert len(mutations) == 1
    assert ("dequeuePullRequest" if queued else "disablePullRequestAutoMerge") in mutations[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["repair", "recheck", "serial"])
async def test_cancel_during_conflict_recovery(client: AsyncClient, monkeypatch, phase) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from clk_harness.orchestration.crew.runner import CrewRunner, MergeConflict

    wid = await _make_workspace(client)
    paths = _paths(wid)
    task = crew_state.create_task(paths, "repair", title="repair", mode="local-only", worktree=str(paths.root))
    entered, release = Event(), Event()
    attempts = []

    def block(task):
        entered.set()
        return release.wait(5)

    def gauntlet(worktree):
        if attempts and phase == "recheck":
            block(task)
            return ["failed after repair"]
        return []

    def merge(argv):
        attempts.append(argv)
        raise MergeConflict("conflict")

    runner = CrewRunner(paths, gauntlet=gauntlet, serial=block,
                        repair=block if phase == "repair" else lambda task: phase == "recheck")
    monkeypatch.setattr(runner, "_worktree_dirty", lambda directory: False)
    monkeypatch.setattr(runner, "_merge_in_progress", lambda: bool(attempts))
    monkeypatch.setattr(runner, "_git", merge)
    monkeypatch.setattr(runner, "_conflicted_files", lambda: [])
    monkeypatch.setattr(runner, "_abort_merge", lambda: True)
    with ThreadPoolExecutor(2) as pool:
        result = pool.submit(runner.merge_task, task)
        try:
            assert entered.wait(2)
            cancel = pool.submit(crew_api.crew_cancel, wid, task.id)
            if phase == "serial":
                from clk_harness.orchestration.crew.watcher import Watcher

                Watcher(paths, alive_fn=lambda _: False).start()
                assert crew_state.fold_status(paths, task.id)["status"] == "SERIAL"
                with pytest.raises(HTTPException) as refused:
                    cancel.result(timeout=1)
                assert refused.value.status_code == 409
                assert "already running on the main tree" in str(refused.value.detail)
            else:
                assert cancel.result(timeout=1)["ok"]
        finally:
            release.set()
        assert result.result(timeout=2) == (True if phase == "serial" else "cancelled")
    assert len(attempts) == 1
    assert crew_state.fold_status(paths, task.id)["status"] == ("DONE" if phase == "serial" else "CANCELLED")


@pytest.mark.parametrize("scenario", [
    "legacy", "unavailable", "merged", "closed", "stale", "delayed", "lost_reply", "merged_during_cancel",
])
async def test_cancel_reconciles_live_pr(client: AsyncClient, monkeypatch, scenario) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.crew import prmode

    wid = await _make_workspace(client)
    paths = _paths(wid)
    task = crew_state.create_task(paths, "waiting", title="Waiting", worktree=str(paths.root))
    url = "https://github.com/acme/repo/pull/7"
    prmode._record_pr(paths, task, url)
    path = crew_state.task_dir(paths, task.id) / "meta.json"
    if scenario in {"closed", "stale"}:
        path.write_text(json.dumps({**json.loads(path.read_text()), "pr_merge_requested": "abc"}))
    now = 100.0
    monkeypatch.setattr(prmode, "time", SimpleNamespace(time=lambda: now, sleep=lambda _: None))
    reads, mutations = [], []

    def run(argv, cwd=None):
        if argv[0] == "git":
            return prmode.CommandResult(0, "https://github.com/acme/repo.git", "")
        if argv[1] == "pr":
            return prmode.CommandResult(int(scenario == "lost_reply"), '{"state":"OPEN"}', "")
        if scenario == "unavailable":
            return prmode.CommandResult(1, "", "offline")
        if any("mutation" in arg for arg in argv):
            mutations.append(argv)
            return prmode.CommandResult(0, '{"data":{}}', "")
        reads.append(now)
        state = "OPEN"
        if scenario == "merged" or (scenario == "merged_during_cancel" and mutations):
            state = "MERGED"
        elif scenario == "closed":
            state = "CLOSED"
        queued = scenario in {"legacy", "lost_reply", "merged_during_cancel"} or (
            scenario == "delayed" and len(reads) > 1
        )
        pr = {"id": "node", "headRefOid": "abc", "state": state,
              "isInMergeQueue": queued and not mutations, "autoMergeRequest": None}
        return prmode.CommandResult(0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), "")

    monkeypatch.setattr(prmode, "run_command", run)
    if scenario in {"lost_reply", "delayed"}:
        status = prmode.PrStatus(state="OPEN", available=True, merge_state="CLEAN", target=url, head_oid="abc")
        assert not prmode.merge_pr(paths, task, status, runner=run).ok
        assert json.loads(path.read_text())["pr_merge_requested"] == "abc"
    crew_state.append_status(paths, task.id, "PR_WAITING", "")
    response = await client.post(f"/api/workspaces/{wid}/crew/waiting/cancel")
    if scenario == "delayed":
        assert response.status_code == 409 and "still settling" in response.text
        assert "10 seconds" in response.text and not mutations
        assert json.loads(path.read_text())["pr_merge_requested"] == "abc"
        now += 10
        response = await client.post(f"/api/workspaces/{wid}/crew/waiting/cancel")
    final = crew_state.fold_status(paths, task.id)["status"]
    if scenario == "unavailable":
        assert response.status_code == 409 and "GitHub may still merge" in response.text
        assert final == "PR_WAITING"
        return
    if scenario.startswith("merged"):
        assert response.status_code == 409 and "merged" in response.text.lower()
        assert final == "PR_MERGED"
    else:
        assert response.status_code == 200 and final == "CANCELLED"
    assert reads
    assert "pr_merge_requested" not in json.loads(path.read_text())
    assert len(mutations) == int(scenario in {"legacy", "lost_reply", "delayed", "merged_during_cancel"})
    if scenario == "delayed":
        assert reads == [100, 110, 110]


@pytest.mark.parametrize("timestamp", [100, 101, "bad", None])
async def test_idle_merge_window(client: AsyncClient, monkeypatch, timestamp) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.crew import prmode

    wid = await _make_workspace(client)
    paths = _paths(wid)
    task = crew_state.create_task(paths, "idle", title="Idle", worktree=str(paths.root))
    url = "https://github.com/acme/repo/pull/7"
    prmode._record_pr(paths, task, url)
    path = crew_state.task_dir(paths, task.id) / "meta.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "pr_merge_requested": "abc",
                                "pr_merge_requested_at": timestamp}))
    now = 100.0
    monkeypatch.setattr(prmode, "time", SimpleNamespace(time=lambda: now, sleep=lambda _: None))
    calls = []

    def run(argv, cwd=None):
        if argv[0] == "git":
            return prmode.CommandResult(0, "https://github.com/acme/repo.git", "")
        calls.append(argv[2])
        pr = {"id": "node", "headRefOid": "abc", "state": "OPEN",
              "isInMergeQueue": False, "autoMergeRequest": None}
        return prmode.CommandResult(0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), "")

    monkeypatch.setattr(prmode, "run_command", run)
    if timestamp == 100:
        now = 109.25
        status = prmode.PrStatus(state="OPEN", available=True, merge_state="CLEAN", target=url, head_oid="abc")
        assert prmode.merge_pr(paths, task, status, runner=run).reason == "awaiting merge confirmation"
        assert calls == ["graphql"]
        response = await client.post(f"/api/workspaces/{wid}/crew/idle/cancel")
        assert response.status_code == 409 and "1 second" in response.text
        assert json.loads(path.read_text())["pr_merge_requested_at"] == 100
        now = 110
    response = await client.post(f"/api/workspaces/{wid}/crew/idle/cancel")
    assert response.status_code == 200
    assert "pr_merge_requested" not in json.loads(path.read_text())


async def test_restart_recovers_interrupted_serial(client: AsyncClient) -> None:
    from clk_harness.orchestration.crew.watcher import Watcher

    wid = await _make_workspace(client)
    paths = _paths(wid)
    task = crew_state.create_task(paths, "serial", title="Serial")
    crew_state.append_status(paths, task.id, "SERIAL", "conflict fell back to serial")
    Watcher(paths).start()
    Watcher(paths, alive_fn=lambda _: False).start()
    assert crew_state.fold_status(paths, task.id)["status"] == "FAILED"
    log = (crew_state.task_dir(paths, task.id) / "status.log").read_text()
    assert log.count("FAILED interrupted during serial fallback") == 1
    response = await client.post(f"/api/workspaces/{wid}/crew/serial/cancel")
    assert response.status_code == 200

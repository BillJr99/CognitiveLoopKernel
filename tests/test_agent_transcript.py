"""Tests for clk_harness.orchestration.agent.transcript.

Covers the TranscriptMixin response-processing methods that the crew-scout
test does not: ``_apply_todos``, ``_apply_posts``, ``_apply_proposals`` and
``_route_blocking_questions``, plus the ``AgentSpec`` / ``AgentRun`` record
constructors. Every collaborator is a fake; no provider, git or network is
touched.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration.agent import transcript
from clk_harness.orchestration.agent.transcript import AgentRun, AgentSpec, TranscriptMixin
from clk_harness.providers.base import AgentResponse

META = frozenset({"consensus", "qa_answer", "delegate", "recovery"})


def _paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


class _Host(TranscriptMixin):
    """Minimal TranscriptMixin host: the attributes the mixin reads, plus stubs."""

    def __init__(
        self,
        paths: Paths,
        *,
        agents_cfg: dict | None = None,
        clk_cfg: dict | None = None,
        observer: object | None = None,
    ) -> None:
        self.paths = paths
        self.agents_cfg = agents_cfg if agents_cfg is not None else {"agents": {}}
        self.clk_cfg = clk_cfg if clk_cfg is not None else {}
        self.observer = observer
        self._proposals_lock = threading.RLock()
        self._todos_lock = threading.Lock()
        self._META_PHASES = META
        self.dispatched: list[dict] = []
        self.logs: list[str] = []

    def _dispatch_once(self, agent_name, objective, *, extra=None, dry_run=None):
        self.dispatched.append({"agent": agent_name, "objective": objective, "extra": extra, "dry_run": dry_run})
        return None

    def _observer_log(self, line: str) -> None:
        self.logs.append(line)


def _run(agent: str, text: str) -> AgentRun:
    return AgentRun(
        agent=agent,
        objective="objective",
        response=AgentResponse(ok=True, text=text),
        started_at="2026-01-01T00:00:00",
        finished_at="2026-01-01T00:01:00",
    )


def _post(pid: str, *, post_type: str = "note", target: str = "", urgency: str = "", body: str = "body"):
    return SimpleNamespace(id=pid, post_type=post_type, target_agent=target, urgency=urgency, body=body)


# -- AgentSpec / AgentRun --------------------------------------------------


def test_agent_spec_from_config_defaults() -> None:
    spec = AgentSpec.from_config("scout", {})
    assert spec.name == "scout"
    assert spec.prompt_file == "scout.md"
    assert spec.provider is None
    assert spec.role == ""
    assert spec.capabilities == []


def test_agent_spec_from_config_overrides() -> None:
    spec = AgentSpec.from_config(
        "scout",
        {"prompt": "scout.md", "provider": "claude", "role": "lead", "capabilities": ["a", "b"]},
    )
    assert spec.prompt_file == "scout.md"
    assert spec.provider == "claude"
    assert spec.role == "lead"
    assert spec.capabilities == ["a", "b"]


def test_agent_spec_from_config_empty_prompt_falls_back_to_the_name() -> None:
    assert AgentSpec.from_config("scout", {"prompt": "", "capabilities": None}).prompt_file == "scout.md"


def test_agent_run_defaults() -> None:
    run = AgentRun(agent="a", objective="o", response=AgentResponse(ok=True), started_at="s", finished_at="f")
    assert run.files_written == []
    assert run.file_mutations_applied == 0
    assert run.committed is False
    assert run.posts == []
    assert run.gauntlet_ran is False


def test_agent_run_mutable_defaults_are_not_shared() -> None:
    r1 = AgentRun(agent="a", objective="o", response=AgentResponse(ok=True), started_at="s", finished_at="f")
    r2 = AgentRun(agent="b", objective="o", response=AgentResponse(ok=True), started_at="s", finished_at="f")
    r1.files_written.append("x")
    r1.posts.append("p")
    assert r2.files_written == []
    assert r2.posts == []


# -- _apply_todos ----------------------------------------------------------


def test_apply_todos_persists_the_block(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple] = []

    def fake(paths, text, *, author, stage_id="", workflow=""):
        calls.append((author, stage_id, workflow, text))
        return object()

    monkeypatch.setattr(transcript._todos, "apply_todos_blocks", fake)
    host = _Host(_paths(tmp_path))
    host._apply_todos(_run("a", "stuff\nTODOS:\n- [ ] one\n"), {"stage_id": "s1", "workflow": "w1"})
    assert calls == [("a", "s1", "w1", "stuff\nTODOS:\n- [ ] one\n")]


def test_apply_todos_skips_without_marker_and_in_meta_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        transcript._todos, "apply_todos_blocks", lambda *a, **k: calls.append((a, k)) or object()
    )
    host = _Host(_paths(tmp_path))
    host._apply_todos(_run("a", "no block here"), {})
    host._apply_todos(_run("a", "TODOS:\n- [ ] one"), {"phase": "consensus"})
    assert calls == []


def test_apply_todos_swallows_a_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(transcript._todos, "apply_todos_blocks", boom)
    host = _Host(_paths(tmp_path))
    host._apply_todos(_run("a", "TODOS:\n- [ ] one"), {})  # must not raise


# -- _apply_posts ----------------------------------------------------------


def test_apply_posts_records_ids_and_routes_a_blocking_question(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posted = [
        _post("p1"),
        _post("q1", post_type="question", target="b", urgency="blocking", body="?"),
    ]
    monkeypatch.setattr(transcript._blackboard, "apply_post_blocks", lambda *a, **k: posted)
    monkeypatch.setattr(transcript, "log_event", lambda *a, **k: None)
    host = _Host(_paths(tmp_path), agents_cfg={"agents": {"b": {}}})
    run = _run("a", "POST: note\n...")
    host._apply_posts(run, {"stage_id": "s1"})
    assert run.posts == ["p1", "q1"]
    assert len(host.dispatched) == 1
    dispatch = host.dispatched[0]
    assert dispatch["agent"] == "b"
    assert dispatch["dry_run"] is False
    extra = dispatch["extra"]
    assert extra["phase"] == "qa_answer"
    assert extra["qa_chain"] == ["a"]
    assert extra["qa_question_id"] == "q1"
    assert extra["qa_asker"] == "a"
    assert extra["stage_id"] == "s1"


def test_apply_posts_skips_delegate_suppressed_and_missing_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        transcript._blackboard, "apply_post_blocks", lambda *a, **k: calls.append((a, k)) or []
    )
    host = _Host(_paths(tmp_path))
    host._apply_posts(_run("a", "POST: note"), {"phase": "delegate"})
    host._apply_posts(_run("a", "POST: note"), {"suppress_posts": True})
    host._apply_posts(_run("a", "no post here"), {})
    assert calls == []


def test_apply_posts_swallows_a_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(*a, **k):
        raise RuntimeError("board down")

    monkeypatch.setattr(transcript._blackboard, "apply_post_blocks", boom)
    host = _Host(_paths(tmp_path))
    host._apply_posts(_run("a", "POST: note"), {})  # must not raise


# -- _route_blocking_questions --------------------------------------------


def test_route_blocking_skips_meta_phase_unknown_self_cycle_and_async(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(transcript, "log_event", lambda *a, **k: None)
    host = _Host(_paths(tmp_path), agents_cfg={"agents": {"b": {}}})
    run = _run("a", "POST: question")
    q = _post("q1", post_type="question", target="b", urgency="blocking")

    host._route_blocking_questions(run, [q], {"phase": "consensus"})
    host._route_blocking_questions(run, [q], {})  # target known, routes below
    assert len(host.dispatched) == 1
    host.dispatched.clear()

    host._route_blocking_questions(run, [_post("q2", post_type="question", target="z", urgency="blocking")], {})
    host._route_blocking_questions(run, [_post("q3", post_type="question", target="a", urgency="blocking")], {})
    host._route_blocking_questions(run, [q], {"qa_chain": ["b"]})
    host._route_blocking_questions(
        run, [_post("q4", post_type="question", target="b", urgency="async")], {}
    )
    assert host.dispatched == []


def test_route_blocking_depth_cap_precedes_the_target_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    monkeypatch.setattr(transcript, "log_event", lambda paths, event, **k: events.append(event))
    host = _Host(
        _paths(tmp_path),
        agents_cfg={"agents": {}},
        clk_cfg={"robustness": {"max_qa_depth": 1}},
    )
    # The target is unknown, so only the depth cap can produce qa_chain_capped
    # here rather than qa_target_unknown.
    q = _post("q1", post_type="question", target="zzz", urgency="blocking")
    host._route_blocking_questions(_run("a", ""), [q], {"qa_chain": ["c"]})
    assert host.dispatched == []
    assert events == ["qa_chain_capped"]


def test_route_blocking_respects_the_depth_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    events: list[str] = []
    monkeypatch.setattr(transcript, "log_event", lambda paths, event, **k: events.append(event))
    host = _Host(
        _paths(tmp_path),
        agents_cfg={"agents": {"b": {}}},
        clk_cfg={"robustness": {"max_qa_depth": 1}},
    )
    q = _post("q1", post_type="question", target="b", urgency="blocking")
    # A non-cycle chain: the target is known and absent from the chain, so only
    # the depth cap can block the dispatch.
    host._route_blocking_questions(_run("a", ""), [q], {"qa_chain": ["c"]})
    assert host.dispatched == []
    assert events == ["qa_chain_capped"]


def test_route_blocking_counts_the_telemetry_exchange(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(transcript, "log_event", lambda *a, **k: None)

    class _Tel:
        def __init__(self) -> None:
            self.qa = 0

        def add_qa_exchange(self) -> None:
            self.qa += 1

    tel = _Tel()
    host = _Host(_paths(tmp_path), agents_cfg={"agents": {"b": {}}})
    q = _post("q1", post_type="question", target="b", urgency="blocking")
    host._route_blocking_questions(_run("a", ""), [q], {"telemetry": tel})
    assert tel.qa == 1
    assert host.logs == ["qa :: a → b :: q1"]


# -- _apply_proposals ------------------------------------------------------


class _Observer:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def roster_changed(self, name: str, status: str) -> None:
        self.calls.append((name, status))


class _Result:
    def __init__(self, empty: bool = False) -> None:
        self._empty = empty

    def is_empty(self) -> bool:
        return self._empty

    def summary(self) -> str:
        return "summary"


def test_apply_proposals_uses_the_configured_cap_and_reports_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict] = []

    def fake(paths, text, *, agents_cfg, max_dynamic, source_agent, on_change):
        calls.append(
            {
                "text": text,
                "agents_cfg": agents_cfg,
                "max_dynamic": max_dynamic,
                "source_agent": source_agent,
                "on_change": on_change,
            }
        )
        return _Result()

    monkeypatch.setattr(transcript._casting, "apply_response_proposals", fake)
    observer = _Observer()
    host = _Host(
        _paths(tmp_path),
        agents_cfg={"agents": {}},
        clk_cfg={"casting": {"max_dynamic_roles": 5}},
        observer=observer,
    )
    host._apply_proposals(_run("a", "PROPOSE_ROLE x"))
    assert len(calls) == 1
    assert calls[0]["text"] == "PROPOSE_ROLE x"
    assert calls[0]["max_dynamic"] == 5
    assert calls[0]["source_agent"] == "a"
    calls[0]["on_change"]("x", "added")
    assert observer.calls == [("x", "added")]


def test_apply_proposals_default_cap_and_no_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict] = []

    def fake(paths, text, *, agents_cfg, max_dynamic, source_agent, on_change):
        calls.append({"max_dynamic": max_dynamic})
        return _Result(empty=True)

    monkeypatch.setattr(transcript._casting, "apply_response_proposals", fake)
    host = _Host(_paths(tmp_path))
    host._apply_proposals(_run("a", "no proposals here"))
    host._apply_proposals(_run("a", "PROPOSE_WORKFLOW y"))
    assert calls == [{"max_dynamic": transcript._casting.DEFAULT_MAX_DYNAMIC_ROLES}]


def test_apply_proposals_swallows_an_observer_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict] = []

    def fake(paths, text, *, agents_cfg, max_dynamic, source_agent, on_change):
        calls.append({"on_change": on_change})
        return _Result()

    monkeypatch.setattr(transcript._casting, "apply_response_proposals", fake)

    class _Bad:
        def roster_changed(self, name, status):
            raise RuntimeError("observer down")

    host = _Host(_paths(tmp_path), observer=_Bad())
    host._apply_proposals(_run("a", "PROPOSE_ROLE x"))
    calls[0]["on_change"]("x", "added")  # must not raise


def test_consensus_sample_dispatch_run_id_matches_memory_and_transcript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    from clk_harness.orchestration.agent.runner import AgentRunner

    class _FakeProvider:
        def describe(self) -> str:
            return "fake"

        def invoke(self, req) -> AgentResponse:
            return AgentResponse(ok=True, text="sample answer")

    paths = _paths(tmp_path)
    runner = AgentRunner(
        paths=paths,
        agents_cfg={"agents": {"worker": {"prompt": "worker.md", "provider": "fake"}}},
        providers_cfg={"providers": {}},
        clk_cfg={},
    )
    monkeypatch.setattr(runner, "get_provider", lambda _name: _FakeProvider())
    monkeypatch.setattr(runner, "render_prompt", lambda _agent, obj, _extra: f"PROMPT: {obj}")

    result = runner._run_consensus_sample("vote", 1, "worker", "decide")
    assert result["ok"] is True

    activity = [
        json.loads(line)
        for line in (paths.logs / "activity.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    dispatch_events = [e for e in activity if e.get("event") == "consensus_sample_dispatch"]
    assert len(dispatch_events) == 1
    dispatch_run_id = dispatch_events[0]["run_id"]

    memory_lines = [
        json.loads(line)
        for line in (paths.state / "agent_memory.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(memory_lines) == 1
    assert memory_lines[0]["run_id"] == dispatch_run_id

    run_dir = paths.runs / dispatch_run_id
    assert (run_dir / "prompt.txt").is_file()
    assert (run_dir / "response.txt").read_text(encoding="utf-8") == "sample answer"
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["run_id"] == dispatch_run_id


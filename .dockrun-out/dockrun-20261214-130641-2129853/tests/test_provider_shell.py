"""Tests for clk_harness.providers.shell.ShellProvider (offline)."""

from __future__ import annotations

import os

from clk_harness.providers.base import AgentRequest
from clk_harness.providers.shell import ShellProvider


def _req(**kw) -> AgentRequest:
    base = {"agent": "deep", "prompt": "Fix the parser\nsecond line\nthird line"}
    base.update(kw)
    return AgentRequest(**base)


def test_available_is_always_true() -> None:
    assert ShellProvider(name="shell").available() is True


def test_dry_run_returns_stub_text_and_writes_nothing(tmp_path) -> None:
    provider = ShellProvider(name="shell")
    resp = provider.invoke(_req(dry_run=True, workdir=tmp_path))
    assert resp.ok is True
    assert "[shell-provider]" in resp.text
    assert "dry_run=True" in resp.text
    assert "deep" in resp.text
    assert resp.files_written == []
    assert resp.raw == {"dry_run": True}
    assert resp.usage.get("source") == "shell-estimate"
    # The dry run must not touch the worktree.
    assert list(tmp_path.rglob("*")) == []


def test_invoke_writes_a_stub_file(tmp_path) -> None:
    provider = ShellProvider(name="shell")
    resp = provider.invoke(_req(workdir=tmp_path))
    assert resp.ok is True
    assert resp.files_written == [os.path.join(".clk", "runs", "shell-stubs", "deep.md")]
    stub = tmp_path / ".clk" / "runs" / "shell-stubs" / "deep.md"
    text = stub.read_text(encoding="utf-8")
    assert text.startswith("# deep stub output")
    assert "Fix the parser" in text
    assert resp.raw == {"agent": "deep", "kind": "shell-stub"}
    assert resp.usage.get("source") == "shell-estimate"


def test_invoke_reports_an_unexpected_failure(monkeypatch, tmp_path) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("clk_harness.providers.shell.estimate_tokens", boom)
    provider = ShellProvider(name="shell")
    resp = provider.invoke(_req(dry_run=True, workdir=tmp_path))
    assert resp.ok is False
    assert "boom" in (resp.error or "")

"""Tests for clk_harness.providers.ollama (urllib faked, no network)."""

from __future__ import annotations

import json
import urllib.error

from clk_harness.providers import ollama
from clk_harness.providers.base import AgentRequest
from clk_harness.providers.ollama import OllamaProvider, list_models


class _FakeResponse:
    """Context manager standing in for urlopen's return value."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload


def _req(**kw) -> AgentRequest:
    base = {"agent": "deep", "prompt": "Hello"}
    base.update(kw)
    return AgentRequest(**base)


def _provider(**config) -> OllamaProvider:
    return OllamaProvider(name="ollama", config=config)


def test_list_models_returns_names(monkeypatch) -> None:
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        return _FakeResponse(json.dumps({"models": [{"name": "llama3.1"}, {"name": "qwen2"}]}).encode())

    monkeypatch.setattr(ollama.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: True)
    assert list_models("http://localhost:11434") == ["llama3.1", "qwen2"]
    assert seen["url"] == "http://localhost:11434/api/tags"


def test_list_models_falls_back_to_docker_host(monkeypatch) -> None:
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        return _FakeResponse(b'{"models": []}')

    monkeypatch.setattr(ollama.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: False)
    monkeypatch.setattr(
        ollama,
        "maybe_docker_host_fallback",
        lambda ep, label="ollama", timeout=1.0: "http://host.docker.internal:11434",
    )
    assert list_models("http://localhost:11434") == []
    assert seen["url"] == "http://host.docker.internal:11434/api/tags"


def test_list_models_returns_empty_on_error(monkeypatch) -> None:
    def boom(req, timeout=None):
        raise OSError("no network")

    monkeypatch.setattr(ollama.urllib.request, "urlopen", boom)
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: True)
    assert list_models("http://localhost:11434") == []


def test_available_true_when_endpoint_answers(monkeypatch) -> None:
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: True)
    assert _provider(endpoint="http://localhost:11434").available() is True


def test_available_false_when_endpoint_dead(monkeypatch) -> None:
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: False)
    monkeypatch.setattr(
        ollama, "maybe_docker_host_fallback", lambda ep, label="ollama", timeout=1.0: None
    )
    assert _provider(endpoint="http://localhost:11434").available() is False


def test_model_prefers_env_then_config_then_default(monkeypatch) -> None:
    monkeypatch.setenv("CLK_OLLAMA_MODEL", "from-env")
    assert _provider(model="from-config")._model() == "from-env"
    monkeypatch.delenv("CLK_OLLAMA_MODEL", raising=False)
    assert _provider(model="from-config")._model() == "from-config"
    assert _provider()._model() == "llama3.1"


def test_invoke_posts_and_parses(monkeypatch) -> None:
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append((req.full_url, req.data, timeout))
        return _FakeResponse(
            json.dumps({"response": "hi there", "prompt_eval_count": 3, "eval_count": 5}).encode()
        )

    monkeypatch.setattr(ollama.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: True)
    monkeypatch.delenv("CLK_OLLAMA_MODEL", raising=False)
    provider = _provider(endpoint="http://localhost:11434", model="llama3.1")
    resp = provider.invoke(_req(system="be nice", timeout_s=7))
    assert resp.ok is True
    assert resp.text == "hi there"
    assert resp.usage["input_tokens"] == 3
    assert resp.usage["output_tokens"] == 5
    assert resp.usage["source"] == "ollama-api"
    url, data, timeout = calls[0]
    assert url == "http://localhost:11434/api/generate"
    body = json.loads(data.decode())
    assert body == {"model": "llama3.1", "prompt": "Hello", "system": "be nice", "stream": False}
    assert timeout == 7


def test_invoke_dry_run_skips_http(monkeypatch) -> None:
    def fail_urlopen(*args, **kwargs):
        raise AssertionError("dry run must not open a connection")

    monkeypatch.setattr(ollama.urllib.request, "urlopen", fail_urlopen)
    provider = _provider()
    resp = provider.invoke(_req(dry_run=True))
    assert resp.ok is True
    assert "[ollama] dry-run" in resp.text
    assert resp.usage["source"] == "ollama-dry"


def test_invoke_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: False)
    monkeypatch.setattr(
        ollama, "maybe_docker_host_fallback", lambda ep, label="ollama", timeout=1.0: None
    )
    resp = _provider(endpoint="http://localhost:11434").invoke(_req())
    assert resp.ok is False
    assert "unreachable" in (resp.error or "")


def test_invoke_reports_http_error(monkeypatch) -> None:
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)

    monkeypatch.setattr(ollama.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ollama, "probe_endpoint", lambda ep, timeout=1.0: True)
    resp = _provider(endpoint="http://localhost:11434").invoke(_req())
    assert resp.ok is False
    assert "500" in (resp.error or "")

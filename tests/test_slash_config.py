"""Tests for the config slash commands in clk_harness.tui.commands.

The Worker runs handlers off the UI thread; here each ``_do_*`` handler
is called directly on a Worker built with ``__new__``, matching
tests/test_tui_worker.py. The commands write the project YAML config
(``.clk/config.yaml``) through ``user_config.save_config`` and echo the
diff into the dashboard conversation.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from clk_harness.config import Paths
from clk_harness.tui import DashboardState
from clk_harness.tui import commands as commands_mod
from clk_harness.tui.commands import Worker


class _StubRunner:
    providers_cfg: dict = {}


@pytest.fixture
def worker(tmp_path: Path) -> Worker:
    paths = Paths(root=tmp_path)
    paths.ensure()
    state = DashboardState(
        ["chief"],
        paths=paths,
        agents_cfg={"agents": {"chief": {"provider": "shell"}}},
    )
    state.provider = "shell"
    w = Worker.__new__(Worker)
    w.paths = paths
    w.state = state
    w.clk_cfg = {}
    w.providers_cfg = {}
    w.runner = _StubRunner()
    w._last_eval_score = 0.0
    return w


def _cfg(worker: Worker) -> dict:
    path = worker.paths.root / ".clk" / "config.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _conversation(worker: Worker) -> str:
    return "\n".join(text for _, text in worker.state.conversation if text)


def test_provider_add_writes_yaml_with_env_name(worker: Worker) -> None:
    worker._do_provider(["add", "anthropic", "anthropic", "api_key_env=MY_ANTHROPIC_KEY"])
    cfg = _cfg(worker)
    assert cfg["providers"]["anthropic"]["type"] == "anthropic"
    assert cfg["providers"]["anthropic"]["api_key_env"] == "MY_ANTHROPIC_KEY"
    # Only the variable name is stored, never a value.
    text = (worker.paths.root / ".clk" / "config.yaml").read_text(encoding="utf-8")
    assert "MY_ANTHROPIC_KEY" in text


def test_provider_add_refuses_literal_key(worker: Worker) -> None:
    secret = "sk-ant-secretvalue123"
    worker._do_provider(["add", "bad", "anthropic", f"api_key={secret}"])
    path = worker.paths.root / ".clk" / "config.yaml"
    assert not path.exists() or secret not in path.read_text(encoding="utf-8")
    logged = "\n".join(line.text for line in worker.state.log)
    assert "refused" in logged
    assert secret not in logged


def test_model_use_sets_default(worker: Worker) -> None:
    worker._do_provider(["add", "claude", "cli", "command=claude"])
    worker._do_model(["add", "sonnet", "claude", "id=claude-sonnet-4"])
    worker._do_model(["use", "sonnet"])
    cfg = _cfg(worker)
    assert cfg["default_model"] == "sonnet"
    assert cfg["models"]["sonnet"]["provider"] == "claude"


def test_models_alias(worker: Worker) -> None:
    worker._do_model(["add", "cheap", "shell"])
    worker._do_slash("models")
    assert "cheap" in _conversation(worker)


def test_mcp_add_writes_block(worker: Worker) -> None:
    worker._do_mcp(["add", "fs", "command=npx", "args=-y,@modelcontextprotocol/server-filesystem,."])
    cfg = _cfg(worker)
    server = cfg["mcp"]["mcpServers"]["fs"]
    assert server["command"] == "npx"
    assert server["args"] == ["-y", "@modelcontextprotocol/server-filesystem", "."]


def test_diff_shown(worker: Worker) -> None:
    worker._do_provider(["add", "one", "shell"])
    worker.state.conversation.clear()
    worker._do_provider(["add", "two", "ollama"])
    text = _conversation(worker)
    assert "wrote" in text
    assert any(line.strip().startswith("+") and "two" in line for line in text.splitlines())


def test_keep_discard_call_experiments(worker: Worker, monkeypatch) -> None:
    calls: list = []

    class _StubAPI:
        def __init__(self, root: Path) -> None:
            self.root = root

        def keep(self, n, score, reason):
            calls.append(("keep", n, score, reason))

        def discard(self, n, score, reason):
            calls.append(("discard", n, score, reason))

    monkeypatch.setattr(commands_mod, "ExperimentsAPI", _StubAPI)
    worker._do_keep(["007"])
    worker._do_discard(["008"])
    assert ("keep", "007", 0.0, "/keep") in calls
    assert ("discard", "008", 0.0, "/discard") in calls


def test_pause_resume_set_state_from_the_ui_thread(worker: Worker) -> None:
    from clk_harness.tui.app import TuiApp

    app = TuiApp(worker.state, worker)
    app._dispatch("/pause")
    assert worker.state.is_stop_requested()
    assert worker.state.is_paused()
    app._dispatch("/resume")
    assert not worker.state.is_stop_requested()
    assert not worker.state.is_paused()


def test_new_loop_clears_stop_but_keeps_pause(worker: Worker) -> None:
    worker.state.request_stop()
    worker._reset_stop_for_new_loop()
    assert not worker.state.is_stop_requested()

    worker.state.pause()
    worker._reset_stop_for_new_loop()
    assert worker.state.is_stop_requested()
    assert worker.state.is_paused()


def _write_mcp_json(worker: Worker, servers: dict) -> None:
    import json

    (worker.paths.root / ".mcp.json").write_text(
        json.dumps({"mcpServers": servers}), encoding="utf-8"
    )


def test_mcp_add_edits_mcp_json_when_present(worker: Worker) -> None:
    _write_mcp_json(worker, {"old": {"command": "x"}})
    worker._do_mcp(["add", "fs", "command=npx"])
    import json

    data = json.loads((worker.paths.root / ".mcp.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["fs"]["command"] == "npx"
    assert data["mcpServers"]["old"] == {"command": "x"}
    # The YAML path is untouched when .mcp.json is the live store.
    assert not (worker.paths.root / ".clk" / "config.yaml").exists()


def test_mcp_remove_edits_mcp_json_when_present(worker: Worker) -> None:
    _write_mcp_json(worker, {"fs": {"command": "npx"}, "docs": {"url": "https://example.test/mcp"}})
    worker._do_mcp(["remove", "fs"])
    import json

    data = json.loads((worker.paths.root / ".mcp.json").read_text(encoding="utf-8"))
    assert "fs" not in data["mcpServers"]
    assert "docs" in data["mcpServers"]
    worker._do_slash("mcp list")
    listed = [text.strip() for _, text in worker.state.conversation]
    assert any(line.startswith("docs:") for line in listed)
    assert not any(line.startswith("fs:") for line in listed)


def test_mcp_add_writes_yaml_only_without_mcp_json(worker: Worker) -> None:
    worker._do_mcp(["add", "fs", "command=npx"])
    cfg = _cfg(worker)
    assert cfg["mcp"]["mcpServers"]["fs"]["command"] == "npx"

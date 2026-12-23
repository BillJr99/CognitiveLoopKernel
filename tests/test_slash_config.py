"""Tests for the config slash commands in clk_harness.tui.commands.

The Worker runs handlers off the UI thread; here each ``_do_*`` handler
is called directly on a Worker built with ``__new__``, matching
tests/test_tui_worker.py. The commands write the project YAML config
(``.clk/config.yaml``) through ``user_config.save_config`` and echo the
diff into the dashboard conversation.
"""

from __future__ import annotations

import json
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


def test_mcp_add_refuses_a_literal_secret(worker: Worker) -> None:
    store = worker.paths.root / ".mcp.json"
    store.write_text(json.dumps({"mcpServers": {"fs": {"command": "npx"}}}), encoding="utf-8")
    secret = "sk-ant-secretvalue123"
    worker._do_mcp(["add", "bad", "command=npx", f"env.API_KEY={secret}"])
    text = store.read_text(encoding="utf-8")
    assert secret not in text, "a literal value was written"
    assert "bad" not in text
    logged = "\n".join(line.text for line in worker.state.log)
    assert "refused" in logged
    # a literal key is refused too
    worker._do_mcp(["add", "other", "command=npx", f"api_key={secret}"])
    assert "other" not in store.read_text(encoding="utf-8")


def test_mcp_add_keeps_an_env_var_reference(worker: Worker) -> None:
    store = worker.paths.root / ".mcp.json"
    store.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    worker._do_mcp(["add", "good", "command=npx", "env.API_KEY=$MY_KEY"])
    text = store.read_text(encoding="utf-8")
    assert "$MY_KEY" in text
    assert "good" in text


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
    worker.state.stop_for_new_loop()
    assert not worker.state.is_stop_requested()

    worker.state.pause()
    worker.state.stop_for_new_loop()
    assert worker.state.is_stop_requested()
    assert worker.state.is_paused()


def test_a_deliberate_pause_keeps_the_pending_stop(worker: Worker) -> None:
    """A paused loop keeps a pending /stop instead of dropping it with the clear."""
    worker.state.request_stop()
    worker.state.pause()
    worker.state.stop_for_new_loop()
    assert worker.state.is_stop_requested() is True
    assert worker.state.is_paused() is True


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


def test_mcp_add_refuses_an_unreadable_mcp_json(worker: Worker) -> None:
    import json

    path = worker.paths.root / ".mcp.json"
    broken = '{"version": 3, "mcpServers": {"old": {"command": "x"}}},'
    path.write_text(broken, encoding="utf-8")
    worker._do_mcp(["add", "fs", "command=npx"])
    assert path.read_text(encoding="utf-8") == broken, "a bad store must not be replaced"
    assert "fs" not in path.read_text(encoding="utf-8")
    logged = "\n".join(line.text for line in worker.state.log)
    assert "cannot read" in logged or "refused" in logged
    # and a valid-but-env-invalid store refuses too, without writing
    valid_bad_env = json.dumps({"version": 3, "mcpServers": {"old": {"command": "x", "env": {"TOKEN": "literal"}}}})
    path.write_text(valid_bad_env, encoding="utf-8")
    worker._do_mcp(["remove", "old"])
    assert path.read_text(encoding="utf-8") == valid_bad_env


def test_mcp_add_keeps_unrelated_mcp_json_fields(worker: Worker) -> None:
    import json

    path = worker.paths.root / ".mcp.json"
    path.write_text(json.dumps({"version": 3, "mcpServers": {"old": {"command": "x"}}}), encoding="utf-8")
    worker._do_mcp(["add", "fs", "command=npx"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 3, "unrelated top-level fields survive"
    assert data["mcpServers"]["old"] == {"command": "x"}
    assert data["mcpServers"]["fs"]["command"] == "npx"


def test_mcp_add_and_remove_update_the_nested_yaml_block(worker: Worker) -> None:
    from clk_harness.mcp_client import load_servers

    cfg_dir = worker.paths.root / ".clk"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.yaml").write_text(
        yaml.safe_dump({"mcp": {"config": {"mcpServers": {"old": {"command": "x"}}}}}),
        encoding="utf-8",
    )
    worker._do_mcp(["add", "fs", "command=npx"])
    servers = load_servers(worker.paths.root, _cfg(worker))
    assert servers["fs"]["command"] == "npx"
    assert servers["old"] == {"command": "x"}, "the inner block is updated, not a new flat one"
    assert "mcpServers" not in (_cfg(worker).get("mcp") or {})
    worker._do_mcp(["remove", "fs"])
    servers = load_servers(worker.paths.root, _cfg(worker))
    assert "fs" not in servers
    assert servers["old"] == {"command": "x"}


def test_mcp_add_refuses_a_literal_secret_in_any_server_field(worker: Worker) -> None:
    """A pasted key under any server field is refused before .mcp.json is written."""
    store = worker.paths.root / ".mcp.json"
    store.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    secret = "sk-ant-secretvalue123"
    worker._do_mcp(["add", "bad", "command=npx", f"apiKey=Bearer {secret}"])
    text = store.read_text(encoding="utf-8")
    assert secret not in text, "a key-like value was written"
    assert "bad" not in text
    logged = "\n".join(line.text for line in worker.state.log)
    assert "refused" in logged
    assert secret not in logged


def test_mcp_add_allows_a_var_reference_under_a_reserved_field_name(worker: Worker) -> None:
    store = worker.paths.root / ".mcp.json"
    store.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    worker._do_mcp(["add", "good", "command=npx", "token=$MY_TOKEN"])
    data = json.loads(store.read_text(encoding="utf-8"))
    assert data["mcpServers"]["good"]["token"] == "$MY_TOKEN"


def test_headless_stdin_runs_slash_commands(tmp_path: Path) -> None:
    from clk_harness.tui.commands import run_headless_slash

    paths = Paths(root=tmp_path)
    paths.ensure()
    out: list = []
    run_headless_slash(
        paths,
        ["/provider add anthropic anthropic api_key_env=MY_ANTHROPIC_KEY", "/provider list"],
        emit=out.append,
    )
    text = "\n".join(out)
    assert "MY_ANTHROPIC_KEY" in text
    cfg = _cfg_paths(paths)
    assert cfg["providers"]["anthropic"]["api_key_env"] == "MY_ANTHROPIC_KEY"


def _cfg_paths(paths: Paths) -> dict:
    return yaml.safe_load((paths.root / ".clk" / "config.yaml").read_text(encoding="utf-8"))


def test_slash_writes_only_project_overrides(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    user = worker.paths.root / "user.yaml"
    inherited = {
        "providers": {"personal": {"type": "shell"}},
        "models": {"shared": {"provider": "personal"}},
        "budget": {"hours": 4},
        "mcp": {"mcpServers": {"private": {"command": "local"}}},
    }
    user.write_text(yaml.safe_dump(inherited), encoding="utf-8")
    monkeypatch.setenv("CLK_CONFIG", str(user))
    for cmd in ("provider list", "mcp list", "model use shared", "provider add team cli",
                "model add new team", "budget tokens=50", "mcp add project command=echo"):
        worker._do_slash(cmd)
    assert "personal" in _conversation(worker)
    assert "private" in _conversation(worker)
    assert _cfg(worker) == {
        "default_model": "shared",
        "providers": {"team": {"type": "cli"}},
        "models": {"new": {"provider": "team"}},
        "budget": {"tokens": 50},
        "mcp": {"mcpServers": {"project": {"command": "echo"}}},
    }
    assert yaml.safe_load(user.read_text(encoding="utf-8")) == inherited


@pytest.mark.parametrize("line", ["not a command", "/unknown", "/", "/model use absent", "/provider add"])
def test_headless_batch_remembers_a_failure(tmp_path: Path, line: str) -> None:
    out: list[str] = []
    result = commands_mod.run_headless_slash(tmp_path, [line, "/pause"], emit=out.append)
    assert result != 0
    assert any("paused" in text for text in out)
    assert any("paused" not in text for text in out)


def test_headless_valid_batch_succeeds(tmp_path: Path) -> None:
    assert commands_mod.run_headless_slash(tmp_path, ["# comment", "", "/pause", "/resume", "/stop"]) == 0


def test_inherited_nested_servers_stay_visible_but_local_edits_stay_local(
    worker: Worker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = worker.paths.root / "user.yaml"
    user.write_text("mcp: {config: {mcpServers: {shared: {command: echo}}}}\n", encoding="utf-8")
    monkeypatch.setenv("CLK_CONFIG", str(user))
    worker._do_slash("mcp add local command=cat")
    assert _cfg(worker) == {"mcp": {"config": {"mcpServers": {"local": {"command": "cat"}}}}}
    worker.state.conversation.clear()
    worker._do_slash("mcp list")
    assert "shared" in _conversation(worker)
    assert "local" in _conversation(worker)

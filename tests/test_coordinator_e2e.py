"""Coordinator e2e: two shell providers on a temp repo, card to CODED."""

from __future__ import annotations

from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _config(two_providers: bool = True) -> dict:
    providers = {
        "shell-a": {"type": "shell", "data": ["public"], "roles": ["code"]},
        "shell-b": {"type": "shell", "data": ["public"], "roles": ["code", "review"]},
    }
    if not two_providers:
        providers = {"shell-a": providers["shell-a"]}
    return {
        "team": {"enabled": "auto"},
        "routing": {"code": "cheapest", "plan": "strongest"},
        "providers": providers,
    }


def test_team_auto_with_two_providers(paths: Paths) -> None:
    from clk_harness.team.coordinator import Coordinator

    coord = Coordinator(paths, config=_config())
    assert coord.team_mode() is True


def test_solo_flag_forces_single(paths: Paths) -> None:
    from clk_harness.team.coordinator import Coordinator

    coord = Coordinator(paths, config=_config(), solo=True)
    assert coord.team_mode() is False
    # One provider is not a team either.
    assert Coordinator(paths, config=_config(False)).team_mode() is False


def test_e2e_two_shell_providers_card_to_coded(paths: Paths, tmp_path: Path) -> None:
    from clk_harness.team.coordinator import Coordinator
    from clk_harness.team.mux_headless import HeadlessMux

    coord = Coordinator(paths, config=_config(), mux=HeadlessMux(log_dir=tmp_path / "logs"))  # type: ignore[arg-type]
    goal = coord.plan("ship a greeting")
    ready = coord.ready_cards(goal["id"])
    assert ready, "the plan must produce at least one ready card"
    card_id = ready[0]["id"]
    decision = coord.assign(card_id)
    assert decision.provider in {"shell-a", "shell-b"}
    brief = coord.write_brief(card_id, decision)
    assert brief.exists()
    worker = coord.start_worker(decision.provider)
    assert worker is not None
    reply = coord.run_card(card_id)
    assert "CODED" in reply
    coord.handle_reply(card_id, reply)
    card = coord.board.show(card_id)
    assert card["status"] == "doing"


def test_stop_closes_only_team_json_tabs(paths: Paths, tmp_path: Path) -> None:
    from clk_harness.team.coordinator import Coordinator
    from clk_harness.team.mux_headless import HeadlessMux
    from clk_harness.team.session import SessionManager

    # Force the headless backend so the test never needs a real multiplexer.
    def _headless():
        return HeadlessMux(log_dir=tmp_path / "logs")

    coord = Coordinator(paths, config=_config(), mux=_headless())  # type: ignore[arg-type]
    session = SessionManager(paths, mux=coord.mux)
    session.open_worker("w1", ["cat"], cwd=tmp_path)
    assert {h.name for h in session.handles()} == {"w1"}

    # A second manager owns its own handles; closing one leaves the other be.
    other = SessionManager(paths, mux=HeadlessMux(log_dir=tmp_path / "logs2"))
    other.open_worker("foreign", ["cat"], cwd=tmp_path)
    assert session.close_all() == ["w1"]
    assert {h.name for h in other.handles()} == {"foreign"}
    names = [r.name for r in other.recorded()]
    assert "w1" not in names


def test_brief_has_no_key_values(paths: Paths) -> None:
    from clk_harness.policy import scan_text
    from clk_harness.team.coordinator import Coordinator

    coord = Coordinator(paths, config=_config())
    goal = coord.plan("write docs")
    card = coord.ready_cards(goal["id"])[0]
    brief = coord.write_brief(card["id"], coord.assign(card["id"]))
    text = brief.read_text(encoding="utf-8")
    assert scan_text(text) is None
    assert "API_KEY" not in text.replace("api_key_env", "")


def test_worker_env_only_own_provider_key(paths: Paths) -> None:
    from clk_harness.team.coordinator import Coordinator

    config = _config()
    config["providers"]["shell-a"]["api_key_env"] = "SHELL_A_KEY"
    config["providers"]["shell-b"]["api_key_env"] = "SHELL_B_KEY"
    coord = Coordinator(paths, config=config)
    env_a = coord.worker_env("shell-a")
    assert "SHELL_A_KEY" in env_a
    assert "SHELL_B_KEY" not in env_a
    env_b = coord.worker_env("shell-b")
    assert "SHELL_B_KEY" in env_b
    assert "SHELL_A_KEY" not in env_b


def test_plan_orders_dependencies(paths: Paths) -> None:
    from clk_harness.team.coordinator import Coordinator

    coord = Coordinator(paths, config=_config())
    goal = coord.plan("build then document")
    cards = coord.board.by_goal(goal["id"])
    ids = [c["id"] for c in cards]
    assert len(ids) >= 2

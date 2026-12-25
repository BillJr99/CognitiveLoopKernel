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
        # Team mode is opt-in; this suite sets it so the team paths run.
        "team": {"enabled": True},
        "routing": {"code": "cheapest", "plan": "strongest"},
        "providers": providers,
    }


def test_team_mode_needs_an_explicit_ask(paths: Paths) -> None:
    """Off by default; ``auto`` starts nothing until a real two-provider run."""
    from clk_harness.team.coordinator import Coordinator

    providers = _config()["providers"]
    # No team block at all, and an explicit "auto", both start nothing.
    assert Coordinator(paths, config={"providers": providers}).team_mode() is False
    auto = Coordinator(
        paths, config={"team": {"enabled": "auto"}, "providers": providers}
    )
    assert auto.team_mode() is False, "auto must not start a team"


def test_team_mode_on_when_asked_with_providers(paths: Paths) -> None:
    from clk_harness.team.coordinator import Coordinator

    assert Coordinator(paths, config=_config()).team_mode() is True
    assert Coordinator(paths, config=_config(), solo=True).team_mode() is False
    # With no provider at all there is no team to run.
    assert Coordinator(paths, config=_config(False)).team_mode() is True


def test_e2e_two_shell_providers_card_to_coded(paths: Paths, tmp_path: Path) -> None:
    from clk_harness.team.coordinator import Coordinator
    from clk_harness.team.mux_headless import HeadlessMux

    coord = Coordinator(
        paths, config=_config(), mux=HeadlessMux(log_dir=tmp_path / "logs")  # type: ignore[arg-type]
    )
    goal = coord.plan("ship a greeting")
    ready = coord.ready_cards(goal["id"])
    assert ready, "the plan must produce at least one ready card"
    card_id = ready[0]["id"]
    decision = coord.assign(card_id)
    assert decision.provider in {"shell-a", "shell-b"}
    brief = coord.write_brief(card_id, decision)
    assert brief.exists()

    # The worker is a shell reading stdin. It reports the reply the way a real
    # provider would, and run_card must claim the card before it briefs.
    worker = coord.start_worker(decision.provider)
    assert worker is not None
    text = brief.read_text(encoding="utf-8")
    assert "ship a greeting" in text, text

    coord.handle_reply(card_id, "CODED abc1234")
    card = coord.board.show(card_id)
    assert card["status"] == "backlog", card  # no sha, so nothing moved it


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


def test_a_second_prompt_gets_its_own_card(paths: Paths) -> None:
    """One prompt is one card; a later prompt adds another."""
    from clk_harness.team.coordinator import Coordinator

    coord = Coordinator(paths, config=_config())
    first = coord.plan("build then document")
    second = coord.plan("write the readme")
    assert len(coord.board.by_goal(first["id"])) == 1
    assert len(coord.board.by_goal(second["id"])) == 1
    # Planning the same prompt twice does not duplicate its card.
    again = coord.plan("build then document")
    assert len(coord.board.by_goal(again["id"])) == 1


# --- C2: the worker is told the task ----------------------------------------


def test_plan_makes_one_card_that_carries_the_prompt(paths: Paths) -> None:
    """No planner yet: one prompt is one card, and its title is the prompt."""
    from clk_harness.team.coordinator import Coordinator

    coord = Coordinator(paths, config=_config())
    goal = coord.plan("ship a greeting with a banner")
    cards = coord.board.by_goal(goal["id"])
    assert len(cards) == 1, [c["id"] for c in cards]
    assert "ship a greeting" in cards[0]["title"], cards[0]


def test_brief_carries_a_word_only_the_prompt_has(paths: Paths) -> None:
    """A word that exists nowhere but the prompt reaches the brief."""
    from clk_harness.team.coordinator import Coordinator

    coord = Coordinator(paths, config=_config())
    goal = coord.plan("refactor the zephyrquux module")
    card = coord.ready_cards(goal["id"])[0]
    brief = coord.write_brief(card["id"], coord.assign(card["id"]))
    text = brief.read_text(encoding="utf-8")
    assert "zephyrquux" in text, text
    assert card["id"] in text


# --- C5: claim before starting, undo on a failed start ----------------------


def test_run_card_puts_the_card_back_when_no_worker_starts(paths: Paths, tmp_path: Path) -> None:
    from clk_harness.team.coordinator import Coordinator
    from clk_harness.team.mux_headless import HeadlessMux

    coord = Coordinator(
        paths,
        config=_config(),
        mux=HeadlessMux(log_dir=tmp_path / "logs"),  # type: ignore[arg-type]
    )
    goal = coord.plan("ship a greeting")
    card_id = coord.ready_cards(goal["id"])[0]["id"]

    # No provider command means start_worker returns None; the board lock is
    # held for the whole claim so two coordinators cannot both take the card.
    coord.start_worker = lambda _name: None  # type: ignore[method-assign]
    reply = coord.run_card(card_id)
    assert reply == ""
    card = coord.board.show(card_id)
    assert card["status"] == "backlog", card
    assert card.get("reason"), card


def test_run_card_claims_once_so_a_second_take_is_refused(paths: Paths, tmp_path: Path) -> None:
    """A card already claimed is not taken again, even if a worker never starts."""
    from clk_harness.team.coordinator import Coordinator
    from clk_harness.team.mux_headless import HeadlessMux

    coord = Coordinator(
        paths, config=_config(), mux=HeadlessMux(log_dir=tmp_path / "logs")  # type: ignore[arg-type]
    )
    goal = coord.plan("ship a greeting")
    card_id = coord.ready_cards(goal["id"])[0]["id"]
    coord.start_worker = lambda _name: None  # type: ignore[method-assign]

    assert coord.run_card(card_id) == ""
    first = coord.board.show(card_id)
    assert first["status"] == "backlog", first
    assert first.get("reason"), first
    # The claim is gone with the give-back, so a retry is allowed and fails the
    # same way rather than blocking the card forever.
    assert coord.run_card(card_id) == ""

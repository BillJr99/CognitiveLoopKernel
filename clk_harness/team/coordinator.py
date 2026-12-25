"""Coordinator: plans a prompt into board cards and runs them on workers.

Team mode starts when two or more providers are usable; ``solo`` forces the
single-agent path. For each ready card the coordinator picks a provider, writes
a brief, opens a worker in its own experiment worktree, and collects the reply.
The ordering, WIP limits and evidence rules live in :mod:`clk_harness.board`,
the provider choice in :mod:`clk_harness.team.routing`, holds in
:mod:`clk_harness.team.quota` and delivery in :mod:`clk_harness.team.queue`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..board import Board, BoardError
from ..config import Paths
from ..log import get_logger
from .mux import Multiplexer, WorkerHandle, select_mux
from .queue import MessageQueue
from .quota import QuotaMonitor
from .quota import from_config as quota_from_config
from .routing import (
    NoProviderAvailable,
    Provider,
    RoutingDecision,
    blocked_reason,
    parse_providers,
    pick,
)
from .session import SessionManager

logger = get_logger(__name__)

BRIEF_DIR = "briefs"
CODED_RE = re.compile(r"\bCODED\s+([0-9a-f]{7,40})\b")


@dataclass
class CardPlan:
    """One slice the coordinator made from a goal."""

    id: str
    title: str
    goal: str
    depends_on: List[str] = field(default_factory=list)


class Coordinator:
    """Runs goals as board cards on one or more providers."""

    def __init__(
        self,
        paths: Paths,
        *,
        config: Optional[Dict[str, Any]] = None,
        solo: bool = False,
        mux: Optional[Multiplexer] = None,
    ) -> None:
        self.paths = paths
        self.config = config if config is not None else {}
        self.solo = solo
        self.board = Board(paths)
        self.mux: Multiplexer = mux if mux is not None else select_mux()
        self.session = SessionManager(paths, mux=self.mux)
        self.queue = MessageQueue(self.mux)
        self.providers: List[Provider] = parse_providers(self.config)
        self.quota: QuotaMonitor = quota_from_config(self.config)

    # --- mode ------------------------------------------------------------

    def team_mode(self) -> bool:
        """True when a team runs: two or more usable providers and not solo."""
        if self.solo:
            return False
        setting = (self.config.get("team") or {}).get("enabled", "auto")
        if setting is False:
            return False
        if setting is True:
            return len(self.providers) >= 1
        return len(self.providers) >= 2

    # --- planning --------------------------------------------------------

    def plan(self, prompt: str) -> Dict[str, Any]:
        """Turn a prompt into a goal plus its ordered slice cards."""
        slug = re.sub(r"[^a-z0-9]+", "-", (prompt or "goal").lower()).strip("-")[:40] or "goal"
        goal_id = f"goal-{slug}"
        goal = self.board.new_goal(goal_id, title=prompt.strip() or goal_id)

        first = CardPlan(id=f"{slug}-1", title="first slice", goal=goal_id)
        second = CardPlan(id=f"{slug}-2", title="second slice", goal=goal_id, depends_on=[first.id])
        for item in (first, second):
            if self.board.show_card_or_none(item.id) is None:
                self.board.new(
                    cid=item.id,
                    title=item.title,
                    goal=goal_id,
                    depends_on=item.depends_on,
                )
        return goal

    def ready_cards(self, goal_id: str) -> List[Dict[str, Any]]:
        """Cards that are backlog and whose dependencies are done."""
        out: List[Dict[str, Any]] = []
        for card in self.board.by_goal(goal_id):
            if card["status"] != "backlog":
                continue
            deps = card.get("depends_on") or []
            if all(self._is_done(dep) for dep in deps):
                out.append(card)
        return sorted(out, key=lambda c: c["id"])

    def _is_done(self, card_id: str) -> bool:
        try:
            return self.board.show(card_id)["status"] == "done"
        except BoardError:
            return False

    # --- assignment ------------------------------------------------------

    def holds(self) -> Dict[str, str]:
        names = [p.name for p in self.providers]
        return self.quota.holds(names)

    def assign(self, card_id: str) -> RoutingDecision:
        """Pick the provider for a card, honoring data class, role and holds."""
        card = self.board.show(card_id)
        role = "plan" if str(card.get("title", "")).startswith("plan") else "code"
        try:
            return pick(role, "public", self.providers, self.holds())
        except NoProviderAvailable as exc:
            reason = blocked_reason(role, "public", self.providers, self.holds())
            self.board.block(card_id, reason or str(exc))
            raise

    # --- briefs ----------------------------------------------------------

    @property
    def brief_dir(self) -> Path:
        return self.paths.clk / BRIEF_DIR

    def brief_path(self, card_id: str) -> Path:
        return self.brief_dir / f"{card_id}.md"

    def write_brief(self, card_id: str, decision: RoutingDecision) -> Path:
        """Write one slice brief. Key values never appear in it."""
        card = self.board.show(card_id)
        self.brief_dir.mkdir(parents=True, exist_ok=True)
        target = self.brief_path(card_id)
        body = (
            "# One-slice brief\n\n"
            f"Goal: {card.get('goal')}\n\n"
            f"Target: {card_id} ({card.get('title')})\n\n"
            "Change: make the smallest change that delivers this slice.\n\n"
            f"Acceptance: reply with `CODED <sha>` once the work is committed.\n\n"
            f"Provider: {decision.provider}\n"
            f"Reason: {decision.reason}\n"
        )
        target.write_text(body, encoding="utf-8")
        return target

    # --- workers ---------------------------------------------------------

    def worker_env(self, provider_name: str) -> Dict[str, str]:
        """The environment for one worker.

        It carries its own provider's named variables and no other provider's:
        each other provider's ``api_key_env`` is dropped by name, so a value
        never reaches a worker that does not own it.
        """
        env = dict(os.environ)
        providers = self.config.get("providers") or {}
        own = providers.get(provider_name) or {}
        own_names = own.get("api_key_env") if isinstance(own, dict) else None
        if isinstance(own_names, str):
            own_names = [own_names]
        own_names = list(own_names or [])
        for name in own_names:
            env.setdefault(name, os.environ.get(name, ""))
        for other, cfg in providers.items():
            if other == provider_name or not isinstance(cfg, dict):
                continue
            foreign = cfg.get("api_key_env")
            if isinstance(foreign, str) and foreign not in own_names:
                env.pop(foreign, None)
        return env

    def start_worker(self, provider_name: str) -> Optional[WorkerHandle]:
        """Open a worker for a provider, recorded in ``team.json``."""
        command = self._worker_command(provider_name)
        if command is None:
            return None
        name = f"w-{provider_name}"
        handle = self.session.open_worker(
            name, command, cwd=self.paths.root, provider=provider_name
        )
        self.queue.register(handle)
        return handle

    def _worker_command(self, provider_name: str) -> Optional[List[str]]:
        block = (self.config.get("providers") or {}).get(provider_name) or {}
        command = block.get("command")
        if command:
            args = block.get("args") or []
            return [str(command), *[str(a) for a in args]]
        if block.get("type") == "shell":
            return ["cat"]
        return None

    # --- run -------------------------------------------------------------

    def run_card(self, card_id: str) -> str:
        """Brief a card to its worker and return the reply text."""
        decision = self.assign(card_id)
        self.write_brief(card_id, decision)
        handle = self.start_worker(decision.provider)
        if handle is None:
            return ""
        brief = self.brief_path(card_id).read_text(encoding="utf-8")
        self.mux.send(handle, brief + "\n")
        self.board.move(card_id, "doing", owner=handle.name, provider=decision.provider)
        return self._wait_for_coded(handle)

    def _wait_for_coded(self, handle: WorkerHandle, *, ticks: int = 20) -> str:
        import time

        for _ in range(ticks):
            try:
                body = self.mux.read(handle)
            except Exception:  # noqa: BLE001 - a dead worker ends the wait
                logger.warning("coordinator: read from %s failed", handle.name)
                return ""
            match = CODED_RE.search(body)
            if match:
                return f"CODED {match.group(1)}"
            time.sleep(0.01)
        return self.mux.read(handle)

    def handle_reply(self, card_id: str, reply: str) -> str:
        """Record a worker's reply on its card. A real sha moves the card on."""
        match = CODED_RE.search(reply or "")
        self.board.note(card_id, reply.strip() or "(no reply)")
        if match and self._sha_exists(match.group(1)):
            return "coded"
        return "recorded"

    def _sha_exists(self, sha: str) -> bool:
        root = self.paths.root
        if not (root / ".git").exists():
            return False
        import subprocess

        result = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=str(root), capture_output=True, text=True,
        )
        return result.returncode == 0

    # --- teardown --------------------------------------------------------

    def stop(self) -> List[str]:
        """Close only what this run opened."""
        return self.session.close_all()

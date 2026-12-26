"""Configuration management for CLK.

CLK keeps every artifact under ``.clk/`` inside the project directory.
This module owns:
  * locating the project root (the dir containing ``.clk/`` or the cwd)
  * reading and writing ``.clk/config/clk.config.json``
  * reading provider and agent registries
  * exposing a :class:`Paths` helper with absolute filesystem paths
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

CLK_DIR_NAME = ".clk"


@dataclass
class Paths:
    """Resolved filesystem layout for a CLK project.

    The harness lives under ``.clk/`` (config, state, logs, runs,
    blackboard, and the harness sources copied in by ``kickoff.sh``).
    The actual product the agents are building lives at the project
    root, side-by-side with the user's existing repo layout. Keeping
    them separate means:

      * Agents address files at the project root naturally — no
        ``workspace/`` indirection — and the project tree looks like
        a normal codebase.
      * Action paths emitted by agents resolve at project root but
        the harness rejects any path that targets ``.clk/`` so the
        sandbox stays intact.
      * The user can ``rm -rf .clk`` to reset all harness state
        (memory, runs, blackboard, harness sources) without touching
        the project itself.

    ``Paths.workspace`` is retained as an alias for ``Paths.root`` so
    older call sites keep working; new code should prefer ``root``.
    """

    root: Path
    clk: Path = field(init=False)
    config: Path = field(init=False)
    workflows: Path = field(init=False)
    prompts: Path = field(init=False)
    state: Path = field(init=False)
    logs: Path = field(init=False)
    tools: Path = field(init=False)
    venv: Path = field(init=False)
    runs: Path = field(init=False)
    backups: Path = field(init=False)
    cache: Path = field(init=False)
    blackboard: Path = field(init=False)
    board: Path = field(init=False)
    harness: Path = field(init=False)
    workspace: Path = field(init=False)

    def __post_init__(self) -> None:
        self.clk = self.root / CLK_DIR_NAME
        self.config = self.clk / "config"
        self.workflows = self.config / "workflows"
        self.prompts = self.clk / "prompts"
        self.state = self.clk / "state"
        self.logs = self.clk / "logs"
        self.tools = self.clk / "tools"
        self.venv = self.clk / "venv"
        self.runs = self.clk / "runs"
        self.backups = self.clk / "backups"
        self.cache = self.clk / "cache"
        self.blackboard = self.clk / "blackboard"
        self.board = self.clk / "board"
        self.harness = self.clk / "harness"
        # Backward-compat alias: agents now operate at the project root,
        # so paths.workspace == paths.root. Old call sites keep working.
        self.workspace = self.root

    @classmethod
    def for_worktree(cls, paths: "Paths", wt: Path | str) -> "Paths":
        """A Paths rooted at a worktree whose ``.clk`` tree stays on the main project.

        The crew worktree holds the checkout; state, logs, runs and config
        keep pointing at the project the task was created from.
        """
        inst = cls(Path(wt))
        inst.clk = paths.clk
        inst.config = paths.config
        inst.workflows = paths.workflows
        inst.prompts = paths.prompts
        inst.state = paths.state
        inst.logs = paths.logs
        inst.tools = paths.tools
        inst.venv = paths.venv
        inst.runs = paths.runs
        inst.backups = paths.backups
        inst.cache = paths.cache
        inst.blackboard = paths.blackboard
        inst.board = paths.board
        inst.harness = paths.harness
        inst.workspace = inst.root
        return inst

    def ensure(self) -> None:
        """Create all directories. Idempotent."""
        for p in [
            self.clk,
            self.config,
            self.workflows,
            self.prompts,
            self.state,
            self.logs,
            self.tools,
            self.runs,
            self.backups,
            self.cache,
            self.blackboard,
            self.board,
        ]:
            try:
                p.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                print(f"[config.Paths.ensure] failed to create {p}: {exc}", file=sys.stderr)
                traceback.print_exc()


def find_project_root(start: Optional[Path] = None) -> Path:
    """Walk up from ``start`` (default: cwd) looking for a ``.clk`` directory.

    Returns the directory that contains ``.clk`` if found, else ``start``.
    """
    here = (start or Path.cwd()).resolve()
    cur = here
    while True:
        if (cur / CLK_DIR_NAME).is_dir():
            return cur
        if cur.parent == cur:
            return here
        cur = cur.parent


def load_json(path: Path, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not path.exists():
        return dict(default or {})
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[config.load_json] failed to read {path}: {exc}", file=sys.stderr)
        traceback.print_exc()
        return dict(default or {})


def save_json(
    path: Path,
    data: Dict[str, Any],
    *,
    backup: bool = True,
    raise_on_error: bool = False,
) -> None:
    """Atomically write JSON to ``path``.

    Writes to a sibling tempfile, fsyncs, rotates the previous file to
    ``path.bak`` (when ``backup``), then renames into place. A Ctrl-C
    between any two of those steps leaves either the old file or the new
    file intact — never a torn write.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(data, indent=2, sort_keys=True) + "\n"
        tmp = path.with_name(path.name + ".tmp")
        # Use os.open so we can fsync the file descriptor before closing.
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, body.encode("utf-8"))
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)
        if backup and path.exists():
            try:
                path.replace(path.with_name(path.name + ".bak"))
            except OSError:
                pass
        os.replace(str(tmp), str(path))
    except Exception as exc:
        print(f"[config.save_json] failed to write {path}: {exc}", file=sys.stderr)
        traceback.print_exc()
        if raise_on_error:
            raise


# Default config payloads -----------------------------------------------------

DEFAULT_CLK_CONFIG: Dict[str, Any] = {
    "version": 1,
    "project_name": None,
    "default_provider": "shell",
    "default_workflow": "engineering",
    "max_iterations": 100,
    "dry_run": False,
    "auto_commit": True,
    "provider_timeout_s": 0,
    "provider_no_output_timeout_s": 0,
    "provider_retry": {
        "max_retries": 10,
        "backoff_s": 5,
        "stage_max_retries": 10,
        "stage_backoff_s": 30,
    },
    # The team grinds until ACTION:done — users decide when they're satisfied.
    # Set supervise.max_cycles low in clk.config.json only to hard-cap a run.
    "supervise": {
        "max_cycles": 100,
        "max_consecutive_no_progress": 8,
        # When the no-progress cap is hit, dispatch the chief once in
        # rescue mode (restructure / unblock / declare done) before the
        # supervise loop gives up.
        "stall_rescue": True,
    },
    "recovery": {
        # Chief recovery passes per stage: dispatched when a stage's
        # dependencies are unmet, and (below) when its outputs contract
        # goes unsatisfied.
        "max_per_stage": 3,
        # Dispatch the chief when a stage's declared outputs contract
        # (POST PRODUCES keys) goes unsatisfied, instead of warning only.
        "dispatch_on_unmet_outputs": True,
    },
    # Chief-drafted prompts. "dispatch" controls per-stage task-prompt
    # tightening (off | careful_only | always); "role" controls whether
    # the chief drafts real system prompts for scaffolded roles. Drafts
    # are disk-cached by input hash so repeated dispatches cost nothing.
    "meta_prompt": {
        "dispatch": "always",
        "role": "on",
    },
    "consensus": {
        "max_samples": 6,
        "max_parallel": 4,
    },
    "validation": {
        "max_files_per_batch": 25,
        "warn_files_per_batch": 5,
        # What to do when a stage's validation command fails:
        #   never   - keep the work in place; later cycles repair it
        #   careful - hard-rollback only stages marked careful: true (default)
        #   always  - hard-rollback every failed stage (legacy behavior)
        # Keeping work means batch commits survive, the Files tab shows the
        # latest state, and the supervise loop fixes problems forward.
        "rollback_on_failure": "careful",
        # FM4 — when a producing stage declares no validation command, derive
        # a real one from the project shape (pytest / npm test / compileall
        # smoke) instead of vacuously passing. Set false to restore the legacy
        # "no validation = pass" behavior.
        "auto_derive": True,
        # Explicit override for the derived command (null = auto-detect).
        "derived_command": None,
    },
    "casting": {
        "max_dynamic_roles": 12,
        "auto_cast_on_idea": True,
    },
    "robustness": {
        # Sub-sub-agent fan-out on dispatch.
        # off | on_careful (fan out only stages marked careful=true) | always.
        "auto_consensus": "on_careful",
        # Critic-judge inner refinement loop.
        # off | careful_only | all
        # FM3 — default is now "all": every producing stage gets at least one
        # critic pass so refinement actually fires without relying on the chief
        # remembering to mark a stage careful. Set back to "careful_only" to
        # reduce token cost.
        "auto_refine": "all",
        # Cap on automatic re-dispatch attempts after a quality failure.
        "max_quality_retries": 4,
        # Below this, responses are treated as suspect and may be re-run.
        "min_response_chars": 40,
        # Critic-judge loop bounds.
        "refine_max_rounds": 10,
        "refine_accept_threshold": 0.8,
        # Adversarial debate panel: instead of a single critic, spawn N
        # critics with distinct lenses that try to break the work and engage
        # with each other's critiques across rounds, then the worker revises.
        # off | careful_only (default) | all
        "debate": "careful_only",
        # The adversarial lenses (one critic per lens, fanned out in parallel).
        "debate_lenses": ["correctness", "security", "simplicity"],
        # Cap on debate rounds (each round = panel critique + worker revision).
        "debate_max_rounds": 2,
        # Inter-agent Q&A bounds.
        "qa_parallel_judges": 1,
        "max_qa_depth": 6,
        # Context-isolated DELEGATE sub-agents. Depth 1 = a worker may spawn an
        # isolated child for a bounded subtask, but that child cannot itself
        # delegate (one level deep) — bounds token cost and recursion.
        "max_delegate_depth": 1,
        # Ralph / autoresearch plateau detection.
        # A large window means the team runs many more iterations before the
        # harness decides there is no more improvement to extract.
        "plateau_window": 15,
        # escalate_then_reframe | escalate_only | reframe_only | off
        "plateau_action": "escalate_then_reframe",
    },
    # Autonomous mission driver: one objective -> full lifecycle to a
    # code-gated done, no human follow-up. Wraps the per-workflow loops with a
    # macro plan->execute->evaluate->refine->iterate loop.
    "mission": {
        "max_phases": 12,              # hard cap on phase advances (incl. inserts)
        "max_iterations_per_phase": 3, # outer repeat budget when a gate says "repeat"
        "max_total_cycles": 60,        # global cap across all phases (cost cap)
        "phase_gate": True,            # False -> advance on micro-loop completion
        "refine_required": True,       # a cycle must run >=1 refine before done-gate
        "auto_consensus_on_stall": True,  # fan-out consensus only after a stall
        "charter_first": True,         # author a charter before the plan
        "commit_trace": True,          # structured trace commits at boundaries
        "commit_granularity": "batch", # boundary | batch | coarse
        "min_cycles_before_done": 1,
        "telemetry_stdout": True,      # print the per-cycle summary line
        "on_budget_exhausted": "advance",  # advance (lenient) | fail (strict)
        "default_phases": ["discovery", "product", "engineering", "validation", "deployment"],
    },
    # Intra- and inter-agent deliberation (the team "thinks" before acting).
    "deliberation": {
        "enabled": True,
        "encourage_questions": True,
        "require_open_questions_resolved": True,
        "self_reflect_preamble": True,
        "min_debate_rounds": 1,
    },
    # Crew fleet (firstmate s08/s03): per-task dispatch profiles and where
    # finished work goes. Every profile key is optional; unknown profiles fall
    # back to "default". ship_mode alone carries the s03 defaults; structured
    # keys (yolo, branch_prefix, pr_manual) stay absent unless set explicitly.
    # A task whose mode is the local-only default defers to ship_mode, any
    # other task mode wins as its own spec, and the read-only scout shape
    # always stays local.
    "crew": {
        "profiles": {"default": {"launcher": "pi", "provider": None}},
        "routing": {},
        # local-only | direct-pr, plus +modifiers and "key=value" pairs
        # ("direct-pr+yolo branch=feat/ pr=manual").
        "ship_mode": "local-only",
    },
    # FM2 — machine-checkable completion gate. ACTION:done becomes a *request*;
    # the loop only stops (writes done_granted.md) when every enabled check
    # passes. Adaptive: tests-green is relaxed when no real test command exists.
    "done_gate": {
        "enabled": True,
        "require_tests_green": True,
        "require_deliverables": True,
        "min_deliverable_files": 1,
        "require_qa_pass": True,
        "require_ralph_pass": True,
        "forbid_todo_markers": False,
        "max_finish_attempts": 5,
    },
    # Slice 4 — a separate checker writes a test for a kept result. Off by
    # default: it costs a model call per keep. When on, a FAIL blocks the keep
    # before the commit and a pass leaves a command receipt with the script.
    "checker": {
        "enabled": False,
        "timeout": 120,
    },
    # FM1 — no-op guard. A producing stage that changed no files is
    # re-dispatched with an escalating repair preamble.
    "noop_guard": {
        "enabled": True,
        "max_redispatch": 2,
        "producing_agents": ["engineer", "ralph"],
        "treat_outputs_stage_as_producing": True,
    },
    # Layer 12 — the gauntlet loop. Wraps every non-meta dispatch: derive a
    # checkable acceptance answer key *before* judging, generate, critique
    # adversarially against that key, revise, then verify. On by default;
    # `--no-gauntlet`, GAUNTLET_LOOP=False, or CLK_ROBUSTNESS_GAUNTLET=off
    # turn it off and restore the pre-gauntlet dispatch path exactly.
    "gauntlet": {
        "enabled": True,
        # quick=1 round, standard=3 (default), rigorous=5.
        "preset": "standard",
        # Critique/revision rounds per dispatch. 0 = derive from the preset
        # (quick=1, standard=3, rigorous=5), so the default resolves to 3.
        "max_rounds": 0,
        # Total gauntlet dispatches allowed per session, across every agent.
        # A runaway guard: once spent, dispatches return their candidate
        # unwrapped rather than the loop burning an unbounded budget.
        # 0 = unlimited.
        "max_dispatches": 500,
        # all | careful_only | producing_only
        "scope": "all",
        # The critic must not be put through its own gauntlet.
        "exclude_agents": ["critic"],
        "critic": "critic",
        "answer_key": True,
        "final_verification": True,
        "accept_threshold": 0.8,
        # The gauntlet already threads a critic, so it retires the
        # auto_refine-driven critic pass to avoid critiquing twice.
        # Explicit `refine:` blocks in workflow YAML still run.
        "supersede_auto_refine": True,
        # Extra critique lenses layered on top of the preset's.
        "focus": [],
    },
    # Hands-off (overnight) container (s20): when a run is outside CLK's
    # Docker container, orchestration/sandbox_launcher.py re-executes it in
    # the CLK image. The launcher mounts only the target worktree at /work.
    "overnight": {
        "container": {
            # The CLK image to re-execute into (built from the Dockerfile).
            "image": "clk",
            # Resource caps applied to the container.
            "memory": "4g",
            "cpus": 2,
            "pids": 512,
            # Provider variables passed by NAME only (--env NAME); the values
            # stay in the host environment and never reach the command line.
            "env_names": [],
            # Optional network allowlist. When set, a user-defined network is
            # used (see docs/CONFIGURATION.md, "Overnight container"); when
            # null, the normal bridge is used and the docs carry a warning.
            "allow_hosts": None,
            "network": "clk-overnight",
        }
    },
    # Team mode: which providers take which work, and the safety-hook default.
    # Every key is optional; a project that sets none of them keeps the
    # single-provider behaviour.
    "team": {
        # Off until the user asks for a team (`team.enabled: true`), because a
        # real run on two providers has not been proven yet.
        "enabled": False,
        "backend": "auto",
        "max_workers": 4,
        "wip_per_worker": 1,
        "hook": True,
        # Minutes of idleness before a worker needs a nudge, and the context
        # percentage at which a handoff is written.
        "nudge_minutes": 30,
        "handoff_at_context": 90,
        # Elastic scale-up: off unless enabled; open one more worker only when
        # the queue is deep, load is under ratio x cores, memory and disk have
        # room, and max_workers allows it.
        "scale": {
            "enabled": False,
            "max_workers": 4,
            "load_ratio": 1.5,
            "min_mem_free": 20.0,
            "min_disk_free": 15.0,
            "queue_depth": 2,
        },
    },
    "routing": {
        # cheapest capable provider first, or strongest for planning.
        "code": "cheapest",
        "plan": "strongest",
        # A provider at or above this fraction of its allowance takes no work.
        "hold_at": 0.95,
    },
}

DEFAULT_PROVIDERS: Dict[str, Any] = {
    "providers": {
        "shell": {
            "type": "shell",
            "description": "Dummy provider that echoes prompts. Always available.",
            "command": None,
        },
        "claude": {
            "type": "claude",
            "description": "Claude Code CLI. Detected via 'claude' on PATH.",
            "command": "claude",
            "args": ["--print"],
        },
        "codex": {
            "type": "codex",
            "description": "OpenAI Codex CLI. Detected via 'codex' on PATH.",
            "command": "codex",
            "args": ["exec"],
        },
        "gemini": {
            "type": "gemini",
            "description": "Google Gemini CLI. Detected via 'gemini' on PATH.",
            "command": "gemini",
            "args": [],
        },
        "pi": {
            "type": "pi",
            "description": "Pi terminal harness. Cloned to .clk/tools/pi if needed.",
            "command": "pi",
            "args": [],
            "model": "",
            "api_key": "",
            "key_type": "openrouter",
        },
        "ollama": {
            "type": "ollama",
            "description": "Local Ollama HTTP API.",
            "endpoint": "http://localhost:11434",
            "model": "llama3.1",
        },
        "openwebui": {
            "type": "openwebui",
            "description": "OpenWebUI server (OpenAI-compatible HTTP). Set host/key/model on kickoff.",
            "endpoint": "http://localhost:8080",
            "api_key": "",
            "model": "",
        },
    },
    "active": "shell",
    # Optional routing fields (see PROVIDER_ROUTING_DEFAULTS); a provider block
    # that sets none of them keeps the single-provider behaviour.
}

#: Optional per-provider routing fields. A provider block that sets none of
#: them keeps the single-provider behaviour; ``data`` lists the classes it may
#: receive and only a provider that names ``restricted`` ever gets that work.
PROVIDER_ROUTING_DEFAULTS: Dict[str, Any] = {
    "tier": "metered",
    "cost_rank": None,
    "data": ["public"],
    "roles": ["code", "plan", "review"],
    "hold_at": None,
    "fallbacks": [],
}

DEFAULT_AGENTS: Dict[str, Any] = {
    # Only the immutable baseline ships in agents.json. The chief authors
    # the rest of the roster dynamically once an idea is captured, including
    # the `engineer` role.  Other prompt templates (engineer.md, researcher.md,
    # analyst.md, ...) still ship to disk as scaffolds so the chief can cast a
    # role with an empty PROMPT body and the existing file will be picked up.
    "agents": {
        "chief": {
            "prompt": "chief.md",
            "provider": None,
            "role": "decompose objectives, cast the team, author workflows",
        },
        "qa":    {"prompt": "qa.md",    "provider": None, "role": "test and audit changes (baseline validator)"},
        "ralph": {"prompt": "ralph.md", "provider": None, "role": "drive iterative refinement and autoresearch loops"},
    }
}


def write_default_configs(paths: Paths, project_name: Optional[str] = None) -> None:
    """Write default config files only if absent. Idempotent."""
    from .templates.prompts import PROMPTS
    from .utils.activity_log import log_event

    cfg_path = paths.config / "clk.config.json"
    if not cfg_path.exists():
        cfg = dict(DEFAULT_CLK_CONFIG)
        cfg["project_name"] = project_name or paths.root.name
        save_json(cfg_path, cfg)

    prov_path = paths.config / "providers.json"
    if not prov_path.exists():
        save_json(prov_path, DEFAULT_PROVIDERS)

    agents_path = paths.config / "agents.json"
    if not agents_path.exists():
        save_json(agents_path, DEFAULT_AGENTS)
        for name, cfg in sorted((DEFAULT_AGENTS.get("agents") or {}).items()):
            prompt_file = cfg.get("prompt") or f"{name}.md"
            prompt = PROMPTS.get(prompt_file, "")
            log_event(
                paths,
                "default_agent_created",
                agent=name,
                action="default_agent_created",
                prompt_file=prompt_file,
                role=cfg.get("role", ""),
                provider=cfg.get("provider"),
                system_prompt=prompt,
                prompt_chars=len(prompt),
            )


def load_clk_config(paths: Paths) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CLK_CONFIG)
    cfg.update(load_json(paths.config / "clk.config.json", DEFAULT_CLK_CONFIG))
    return cfg


def load_providers_config(paths: Paths) -> Dict[str, Any]:
    return load_json(paths.config / "providers.json", DEFAULT_PROVIDERS)


def load_agents_config(paths: Paths) -> Dict[str, Any]:
    return load_json(paths.config / "agents.json", DEFAULT_AGENTS)


def save_agents_config(paths: Paths, data: Dict[str, Any]) -> None:
    save_json(paths.config / "agents.json", data)


def save_providers_config(paths: Paths, data: Dict[str, Any]) -> None:
    save_json(paths.config / "providers.json", data)


def project_paths(start: Optional[Path] = None) -> Paths:
    return Paths(root=find_project_root(start))


def is_initialized(paths: Paths) -> bool:
    return (paths.config / "clk.config.json").exists()

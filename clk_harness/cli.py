"""CLK command-line interface.

Sub-commands:
  init        - bootstrap .clk/, configs, prompts, workflows, git repo
  kickoff     - bootstrap a self-contained kickoff workspace (port of kickoff.sh)
  idea        - capture an idea
  plan        - run the discovery + product workflows
  run         - drive the autonomous mission to a code-gated done (--once for one cycle)
  mission     - autonomous single-prompt mission (alias: auto): objective -> done
  loop        - repeat the Ralph (or autoresearch) loop
  status      - print harness status and recent activity
  providers   - list providers and availability
  configure   - edit configuration interactively or via --set key=value
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import uuid
import venv
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from .user_config import detect_provider_choice

try:
    from . import __version__
except ImportError:
    # A broken/partial install (e.g. a Docker layer-cache artifact that left an
    # empty package __init__.py) shouldn't make the whole CLI unimportable.
    __version__ = "0.0.0+unknown"
from .config import (
    Paths,
    is_initialized,
    load_agents_config,
    load_clk_config,
    load_providers_config,
    project_paths,
    save_json,
    write_default_configs,
)
from .git_ops import (
    add_all,
    has_changes,
    init_repo,
    is_repo,
)
from .git_ops import (
    commit as git_commit,
)
from .kickoff import cmd_kickoff
from .log import close_log, get_logger, init_log_file, log, log_exception
from .orchestration import (
    AgentRunner,
    AutoresearchLoop,
    Evaluator,
    MissionRunner,
    RalphLoop,
    RoleProposal,
    WorkflowRunner,
    casting_objective,
    list_roles,
    load_workflow,
    register_role,
    remove_role,
    render_roster_summary,
)
from .orchestration.scoring import MARGIN, metric_command, run_metric, score
from .providers import available_providers
from .templates import PROMPTS, WORKFLOWS

KNOWN_SUBCMDS = frozenset({
    "prompt", "init", "kickoff", "idea", "cast", "roles", "plan",
    "run", "mission", "auto", "loop", "tui", "web", "watch",
    "status", "providers", "configure", "doctor", "diag", "board",
    "prompts",
    "explain",
})

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _print_header(title: str) -> None:
    print(f"\n=== {title} ===")


def _ensure_initialized(paths: Paths) -> bool:
    if not is_initialized(paths):
        print("CLK is not initialized in this directory. Run `clk init` first.", file=sys.stderr)
        return False
    return True


def _materialize_prompts(paths: Paths) -> List[str]:
    written = []
    for name, body in PROMPTS.items():
        target = paths.prompts / name
        if not target.exists():
            try:
                target.write_text(body, encoding="utf-8")
                written.append(str(target.relative_to(paths.root)))
            except Exception as exc:
                log_exception("cli._materialize_prompts", exc)
    return written


def _materialize_workflows(paths: Paths) -> List[str]:
    written = []
    for name, body in WORKFLOWS.items():
        target = paths.workflows / name
        if not target.exists():
            try:
                target.write_text(body, encoding="utf-8")
                written.append(str(target.relative_to(paths.root)))
            except Exception as exc:
                log_exception("cli._materialize_workflows", exc)
    return written


def _ensure_gitignore(paths: Paths) -> bool:
    gi = paths.root / ".gitignore"
    block_marker = "# CLK local-only artifacts"
    block = textwrap.dedent(
        """\
        # CLK local-only artifacts
        .clk/venv/
        .clk/node/
        .clk/tools/
        .clk/logs/
        .clk/runs/
        .clk/state/agent_memory.jsonl
        .clk/state/experiments.jsonl
        .clk/backups/
        .clk/cache/
        """
    )
    try:
        if gi.exists():
            current = gi.read_text(encoding="utf-8")
            if block_marker in current:
                return False
            # If the whole .clk/ directory is already ignored (e.g. by kickoff),
            # the detailed block is redundant — skip it.
            existing_lines = {ln.strip() for ln in current.splitlines()}
            if ".clk/" in existing_lines or ".clk" in existing_lines:
                return False
            gi.write_text(current.rstrip() + "\n\n" + block, encoding="utf-8")
            return True
        gi.write_text(block, encoding="utf-8")
        return True
    except Exception as exc:
        log_exception("cli._ensure_gitignore", exc)
        return False


def _setup_local_venv(paths: Paths) -> bool:
    if paths.venv.exists():
        return False
    try:
        log(f"creating local venv at {paths.venv}")
        try:
            builder = venv.EnvBuilder(with_pip=True, clear=False, symlinks=True)
            builder.create(str(paths.venv))
        except (ImportError, ModuleNotFoundError, subprocess.CalledProcessError) as pip_exc:
            # ensurepip unavailable on some minimal images — venv raises CalledProcessError
            # when `python -m ensurepip` fails, or ImportError/ModuleNotFoundError when the
            # module is entirely absent; fall back to a no-pip venv in all cases.
            log_exception("cli._setup_local_venv.ensurepip", pip_exc)
            builder = venv.EnvBuilder(with_pip=False, clear=False, symlinks=True)
            builder.create(str(paths.venv))

        # Install requirements into the fresh venv so the harness and API work.
        # In the kickoff layout requirements.txt is not copied, but pyproject.toml
        # is — so fall back to a directory install when the file is absent.
        pip = paths.venv / "bin" / "pip"
        harness_dir = Path(__file__).parent.parent
        req = harness_dir / "requirements.txt"
        if pip.exists():
            if req.exists():
                log(f"installing requirements from {req}")
                cmd = [str(pip), "install", "--quiet", "-r", str(req)]
            elif (harness_dir / "pyproject.toml").exists():
                log(f"installing package from {harness_dir}")
                cmd = [str(pip), "install", "--quiet", str(harness_dir)]
            else:
                cmd = []
            if cmd:
                result = subprocess.run(cmd, check=False, capture_output=True, text=True)
                if result.returncode != 0:
                    log(
                        f"[WARN] pip install failed (exit {result.returncode}): "
                        f"{result.stderr.strip() or result.stdout.strip()}"
                    )
        return True
    except Exception as exc:
        log_exception("cli._setup_local_venv", exc)
        return False


def _make_runner(paths: Paths) -> AgentRunner:
    return AgentRunner(
        paths=paths,
        agents_cfg=load_agents_config(paths),
        providers_cfg=load_providers_config(paths),
        clk_cfg=load_clk_config(paths),
    )


def _make_evaluator(paths: Paths) -> Evaluator:
    cfg = load_clk_config(paths)
    checks = cfg.get("validation_checks") or []
    # FM4: when the user has not configured an explicit validation gate, do NOT
    # fall back to a vacuous "is the project still initialized" check (which
    # always passes and makes "evaluate" a no-op). Instead let the Evaluator
    # auto-derive a real command from the project shape (pytest / npm / smoke).
    val_cfg = cfg.get("validation") or {}
    auto_derive = bool(val_cfg.get("auto_derive", True))
    derived_command = val_cfg.get("derived_command")
    return Evaluator(
        root=paths.root,
        default_checks=checks,
        auto_derive=auto_derive,
        derived_command=derived_command,
    )


def cmd_prompts(args: argparse.Namespace) -> int:
    """Queue prompts into the orchestrator and show the run order."""
    from .orchestrator import Orchestrator

    paths = project_paths()
    orch = Orchestrator(paths, separate=bool(getattr(args, "separate", False)))
    action = getattr(args, "prompt_action", None)

    if action == "add":
        item = orch.add_prompt(
            args.text,
            priority=getattr(args, "priority", 50),
            files=getattr(args, "files", None) or [],
            acceptance=getattr(args, "acceptance", None) or [],
        )
        print(f"queued {item['id']}: {args.text}")
        return 0
    if action == "drop":
        orch.drop_prompt(args.id)
        print(f"dropped {args.id}")
        return 0
    if action == "priority":
        orch.set_priority(args.id, args.priority)
        print(f"{args.id} priority {args.priority}")
        return 0
    if action == "order":
        for index, goal in enumerate(orch.schedule(), start=1):
            files = ", ".join(goal["files"]) or "-"
            print(f"{index}. {goal['id']} [{files}]")
        return 0
    for item in orch.prompts():
        print(f"{item['id']} p{item['priority']} {item['folder']} :: {item['prompt']}")
    return 0




def cmd_explain(args: argparse.Namespace) -> int:
    """Print docs/HOW-IT-WORKS.md, the page that explains the system."""
    from pathlib import Path as _Path

    target = _Path(__file__).resolve().parent.parent / "docs" / "HOW-IT-WORKS.md"
    if not target.exists():
        print(f"HOW-IT-WORKS.md not found at {target}", file=sys.stderr)
        return 1
    sys.stdout.write(target.read_text(encoding="utf-8"))
    return 0




def cmd_board(args: argparse.Namespace) -> int:
    """Kanban board: list, show, new, move, note, wait, block and close."""
    from . import board as board_mod

    paths = project_paths()
    board = board_mod.Board(paths)
    action = getattr(args, "board_action", None) or "list"
    as_json = bool(getattr(args, "json", False))

    if action == "list":
        if as_json:
            print(board.to_json())
        else:
            board.print_view()
        return 0
    if as_json:
        print(board.to_json())
        return 0
    if action == "show":
        card = board.show(args.id)
        for key in ("id", "title", "goal", "status", "owner", "provider", "depends_on"):
            print(f"{key}: {card.get(key)}")
        for entry in card.get("notes") or []:
            print(f"note {entry['at']}: {entry['text']}")
        return 0
    if action == "new":
        goal = getattr(args, "goal", None)
        if goal:
            board.new_goal(goal, getattr(args, "title", None) or goal)
        board.new(args.id, args.title, goal=goal)
        print(f"created {args.id}")
        return 0
    if action == "move":
        board.move(
            args.id,
            args.to,
            owner=getattr(args, "owner", None),
            provider=getattr(args, "provider", None),
            reason=getattr(args, "reason", "") or "",
            on=getattr(args, "on", None),
            force=getattr(args, "force", False),
        )
        print(f"{args.id} -> {args.to}")
        return 0
    if action == "note":
        board.note(args.id, args.text)
        print(f"noted on {args.id}")
        return 0
    if action == "wait":
        board.wait(args.id, args.on)
        print(f"{args.id} waits on {','.join(args.on)}")
        return 0
    if action == "block":
        board.block(args.id, args.reason)
        print(f"{args.id} blocked")
        return 0
    if action == "close":
        board.close(
            args.id,
            sha=getattr(args, "sha", None),
            gate=getattr(args, "gate", None),
            reviewer=getattr(args, "reviewer", None),
        )
        print(f"{args.id} done")
        return 0
    print(f"unknown board action: {action}", file=sys.stderr)
    return 2




# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    paths = project_paths()
    paths.ensure()
    init_log_file(paths.logs, "init")
    log(f"clk init -> {paths.root}")

    write_default_configs(paths, project_name=args.name)
    prompts_written = _materialize_prompts(paths)
    workflows_written = _materialize_workflows(paths)
    gitignore_changed = _ensure_gitignore(paths)
    venv_created = _setup_local_venv(paths)
    repo_initialized = init_repo(paths.root)

    # Seed initial state files
    state = paths.state
    state.mkdir(parents=True, exist_ok=True)
    if not (state / "progress.md").exists():
        (state / "progress.md").write_text(
            f"# Progress\n\n- {datetime.now().isoformat(timespec='seconds')} :: harness initialized\n",
            encoding="utf-8",
        )
    if not (state / "decisions.md").exists():
        (state / "decisions.md").write_text("# Decisions\n\n", encoding="utf-8")

    summary_lines = [
        f"project_root: {paths.root}",
        f"prompts_written: {len(prompts_written)}",
        f"workflows_written: {len(workflows_written)}",
        f"gitignore_updated: {gitignore_changed}",
        f"venv_created: {venv_created}",
        f"git_repo: {repo_initialized}",
    ]
    log("\n".join(summary_lines))

    # Commit scaffold
    if repo_initialized and is_repo(paths.root) and has_changes(paths.root):
        if add_all(paths.root):
            git_commit(
                paths.root,
                agent="clk-init",
                objective="Initialize CLK harness scaffold",
                files_changed=prompts_written + workflows_written,
                validation="prompt and workflow templates materialized",
                next_step="run `clk idea \"<your idea>\"`",
            )

    print("CLK initialized.")
    print("\n".join("  " + ln for ln in summary_lines))
    print("\nNext: clk idea \"<your idea>\"")
    close_log()
    return 0


def _capture_idea(paths: Paths, statement: str, title: Optional[str] = None) -> str:
    """Persist an idea (idea.json + system_brief.md). Returns the title."""
    title = title or (statement.split(".")[0][:80] if statement else "Untitled idea")
    payload = {
        "title": title,
        "statement": statement,
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "tags": [],
    }
    save_json(paths.state / "idea.json", payload, raise_on_error=True)
    brief_path = paths.state / "system_brief.md"
    brief_path.write_text(
        f"# System brief\n\n**Title:** {title}\n\n## Idea\n{statement}\n\n"
        f"## Captured at\n{payload['captured_at']}\n",
        encoding="utf-8",
    )
    return title


def _prompts_from_markdown(content: str) -> List[str]:
    """One prompt per heading section, or per paragraph block when a section
    has no heading. A section keeps its heading and body together so the body
    is not also emitted as a separate goal."""
    import re
    prompts: List[str] = []
    for section in re.split(r"(?m)^(?=#{1,3}\s+)", content):
        section = section.strip()
        if not section:
            continue
        first_line = section.splitlines()[0]
        heading = re.match(r"^#{1,3}\s+(.+)$", first_line)
        if heading:
            title = heading.group(1).strip()
            body = section.split("\n", 1)[1].strip() if "\n" in section else ""
            prompts.append(f"{title}\n\n{body}" if body else title)
        else:
            for block in re.split(r"\n\s*\n", section):
                block = block.strip()
                if block:
                    prompts.append(block)
    return prompts


def cmd_prompt(args: argparse.Namespace) -> int:
    """Create new project from prompt(s).

    Creates slug folder, git init, .clk/ config and state (no harness copy)
    and .gitignore, commits PROMPT.md on main, starts loop (TUI or --headless).
    """
    from .git_ops import add as git_add
    from .git_ops import commit as git_commit
    from .git_ops import init_repo

    if getattr(args, "json", False) and not args.headless:
        print("--json requires --headless", file=sys.stderr)
        return 2

    # Detect provider (module-level import so tests can patch it)
    # Check CLK_PROVIDER env var first (used in tests and kickoff)
    clk_provider_env = os.environ.get("CLK_PROVIDER", "").strip()
    choice = (clk_provider_env, None) if clk_provider_env else detect_provider_choice()
    if choice is None:
        print("No provider detected. Please configure a provider first.", file=sys.stderr)
        return 2
    provider, api_var = choice
    if api_var and provider == "anthropic":
        provider = "claude"

    # Parse prompts from -f, piped stdin, or positional args
    import re
    prompts: List[str] = []
    if args.file:
        file_path = Path(args.file)
        if not file_path.exists():
            print(f"File not found: {args.file}", file=sys.stderr)
            return 1
        prompts = _prompts_from_markdown(file_path.read_text(encoding="utf-8"))
    elif not args.prompts and not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
        if piped.startswith("/"):
            from .tui.commands import run_headless_slash

            return run_headless_slash(project_paths(), piped.splitlines())
        if piped:
            prompts = [piped]
    else:
        prompts = list(args.prompts)

    if not prompts:
        print("No prompts provided.", file=sys.stderr)
        return 1

    # Generate slug from first prompt: ascii kebab-case, max ~4 words
    slug = re.sub(r"[^a-z0-9\s-]", "", prompts[0].lower())
    slug = re.sub(r"\s+", "-", slug.strip())
    slug_parts = slug.split("-")
    if len(slug_parts) > 4:
        slug = "-".join(slug_parts[:4])
    slug = slug.rstrip('-')
    if not slug:
        slug = "project"

    # Apply --name flag if given (overrides slug-derived folder name). A name
    # is a single directory name, never a path.
    if args.name:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", args.name):
            print(
                f"Invalid --name: {args.name!r}. Use a single directory name "
                "(letters, digits, dot, dash, underscore; no path separators).",
                file=sys.stderr,
            )
            return 1
        slug = args.name

    # Claim each name atomically, even when another prompt starts at the same time.
    original_cwd = Path.cwd()
    for candidate in (slug, f"{slug}-2", f"{slug}-3"):
        slug_path = original_cwd / candidate
        try:
            slug_path.mkdir()
        except FileExistsError:
            continue
        slug = candidate
        break
    else:
        print(
            f"Name taken: {slug} (and -2, -3) already exists in {original_cwd}.",
            file=sys.stderr,
        )
        return 1

    os.chdir(slug_path)

    try:
        init_repo(slug_path)

        # Write the config the app recognizes (.clk/config/clk.config.json is
        # what is_initialized checks) plus providers/agents, and persist the
        # detected provider so the TUI uses it.
        paths = Paths(root=slug_path)
        paths.ensure()
        write_default_configs(paths, project_name=slug)
        clk_cfg = load_clk_config(paths)
        clk_cfg["default_provider"] = provider
        save_json(paths.config / "clk.config.json", clk_cfg)
        providers_cfg = load_providers_config(paths)
        providers_cfg["active"] = provider
        if api_var:
            entry = providers_cfg["providers"].setdefault(provider, {})
            entry.update(mode="api", api_key_env=api_var)
            if provider == "openrouter":
                entry.update(type="codex", endpoint="https://openrouter.ai/api/v1/chat/completions")
        save_json(paths.config / "providers.json", providers_cfg)

        # Create .gitignore (standard CLK ignore patterns)
        gitignore_content = """# CLK state
.clk/
.env
.env.*
!.env.example
*.log
*.tmp
.DS_Store
Thumbs.db
"""
        Path(".gitignore").write_text(gitignore_content)

        # Create PROMPT.md
        prompt_content = "# Project Goals\n\n"
        prompt_content += f"## Primary Goal\n\n{prompts[0]}\n\n"

        # Add extra prompts as additional goals (if any)
        if len(prompts) > 1:
            prompt_content += "## Additional Goals\n\n"
            for i, prompt in enumerate(prompts[1:], 1):
                prompt_content += f"{i}. {prompt}\n\n"

        Path("PROMPT.md").write_text(prompt_content)

        # Commit PROMPT.md on main (git_commit does not stage)
        git_add(slug_path, ["PROMPT.md", ".gitignore"])
        git_commit(
            slug_path,
            agent="clk-init",
            objective="Initialize project with prompts",
            files_changed=["PROMPT.md"],
        )

        # Start loop: --headless takes precedence; if no TTY, return success
        # rather than starting TUI in non-interactive env
        if args.headless:
            if getattr(args, "json", False):
                print(json.dumps({"event": "project_created", "project": slug}))
                return 0
            # The headless loop itself is P2-1c (orchestrator); until then
            # --headless creates the project and exits.
            print(
                f"Headless loop not implemented yet (P2-1c); project {slug} created.",
                file=sys.stderr,
            )
            return 0
        elif not sys.stdout.isatty():
            # Non-interactive stdout (piped, etc.) - don't start TUI
            print(
                f"Project {slug} created. Use `clk` to resume or "
                "`clk --headless` for headless mode.",
                file=sys.stderr,
            )
            return 0
        else:
            # Interactive TTY: start TUI
            print(f"Starting TUI in {slug}/ with prompt: {prompts[0]}", file=sys.stderr)
            from .tui import run as tui_run
            return tui_run(initial_prompt=prompts[0])

    except Exception as exc:
        print(f"Error creating project: {exc}", file=sys.stderr)
        import traceback
        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        os.chdir(original_cwd)


def cmd_idea(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, "idea")

    title = args.title or (args.statement.split(".")[0][:80] if args.statement else "Untitled idea")
    payload = {
        "title": title,
        "statement": args.statement,
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "tags": args.tag or [],
    }
    save_json(paths.state / "idea.json", payload, raise_on_error=True)

    brief_path = paths.state / "system_brief.md"
    brief = textwrap.dedent(
        f"""\
        # System brief

        **Title:** {title}

        ## Idea
        {args.statement}

        ## Captured at
        {payload['captured_at']}

        ## Notes
        - This brief is the seed for all downstream agents.
        - Update with research findings, decisions, and constraints as the system evolves.
        """
    )
    try:
        brief_path.write_text(brief, encoding="utf-8")
    except Exception as exc:
        log_exception("cli.cmd_idea.brief", exc)

    if is_repo(paths.root) and has_changes(paths.root):
        if add_all(paths.root):
            git_commit(
                paths.root,
                agent="clk-idea",
                objective=f"Capture idea: {title}",
                files_changed=[".clk/state/idea.json", ".clk/state/system_brief.md"],
                validation="idea captured",
                next_step="run `clk cast` then `clk run`",
            )

    print(f"Idea captured: {title}")
    print(f"  -> {paths.state / 'idea.json'}")
    print(f"  -> {brief_path}")

    # Auto-cast: ask the chief to design the roster + workflow for this
    # idea. Skipped if the user disabled it in config.
    cfg = load_clk_config(paths)
    auto = bool(((cfg.get("casting") or {}).get("auto_cast_on_idea", True)))
    if auto and not getattr(args, "no_cast", False):
        try:
            print("\nRunning chief casting (auto)...")
            _run_casting(paths, statement=args.statement, title=title, dry_run=False)
        except Exception as exc:
            log_exception("cli.cmd_idea.auto_cast", exc)
            print(f"  casting failed: {exc}", file=sys.stderr)

    close_log()
    return 0


def _run_casting(paths: Paths, *, statement: str, title: str, dry_run: bool) -> None:
    """Invoke the chief in casting mode.

    The chief reads the current idea + roster and emits PROPOSE_ROLE /
    PROPOSE_WORKFLOW blocks; AgentRunner applies them automatically.
    """
    runner = _make_runner(paths)
    objective = casting_objective(title, statement)
    before_roster = list_roles(paths)
    run = runner.run(
        "chief",
        objective,
        extra={"phase": "casting"},
        dry_run=dry_run,
    )
    after_roster = list_roles(paths)
    added = sorted(set(after_roster) - set(before_roster))
    removed = sorted(set(before_roster) - set(after_roster))
    print(f"  chief casting ok={run.response.ok}")
    if added:
        print(f"  +roles: {', '.join(added)}")
    if removed:
        print(f"  -roles: {', '.join(removed)}")
    if not added and not removed:
        print("  (no roster changes - chief may have only updated existing roles or workflows)")
    print(render_roster_summary(paths))


def cmd_plan(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, "plan")

    runner = _make_runner(paths)
    wf_runner = WorkflowRunner(paths, runner)
    overall_ok = True
    for wf_name in ["discovery", "product"]:
        wf_path = paths.workflows / f"{wf_name}.yaml"
        if not wf_path.exists():
            log(f"workflow missing: {wf_path}", level="WARN")
            overall_ok = False
            continue
        try:
            wf = load_workflow(wf_path)
        except Exception as exc:
            log_exception("cli.cmd_plan.load_workflow", exc)
            overall_ok = False
            continue
        results = wf_runner.run(wf, dry_run=args.dry_run)
        for r in results:
            mark = "OK" if r.run.response.ok and r.validated else "FAIL"
            print(f"  [{wf_name}/{r.stage.id}] {mark} (committed={r.committed})")
            if not (r.run.response.ok and r.validated):
                overall_ok = False
    print("Plan complete." if overall_ok else "Plan completed with failures.")
    close_log()
    return 0 if overall_ok else 1


def _apply_mission_overrides(paths: Paths, args: argparse.Namespace) -> None:
    """Apply CLI --max-phases / --max-cycles overrides into the live config."""
    cfg = load_clk_config(paths)
    mission_cfg = dict(cfg.get("mission") or {})
    changed = False
    if getattr(args, "max_phases", None):
        mission_cfg["max_phases"] = int(args.max_phases)
        changed = True
    if getattr(args, "max_cycles", None):
        mission_cfg["max_total_cycles"] = int(args.max_cycles)
        changed = True
    if changed:
        cfg["mission"] = mission_cfg
        save_json(paths.config / "clk.config.json", cfg)


def _drive_mission(args: argparse.Namespace, *, log_label: str, objective: Optional[str]) -> int:
    """Run the autonomous mission to a code-gated done. Shared by run/mission."""
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, log_label)
    _apply_mission_overrides(paths, args)
    runner = _make_runner(paths)
    evaluator = _make_evaluator(paths)
    mr = MissionRunner(paths, runner, evaluator)
    plan = mr.run(
        objective,
        workflow=getattr(args, "workflow", None),
        resume=bool(getattr(args, "resume", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    done = sum(1 for p in plan.phases if p.status == "done")
    print(
        f"mission {plan.status}: {done}/{len(plan.phases)} phases done, "
        f"{plan.total_cycles_used} cycles used"
    )
    if plan.status == "done":
        print("done-gate granted — see .clk/state/done_granted.md")
    else:
        last = plan.done_gate_last or {}
        if last.get("failures"):
            print("done-gate unmet: " + ", ".join(last.get("failures") or []))
    close_log()
    # A dry run is a plan/preview, not a real completion — treat as success.
    return 0 if (getattr(args, "dry_run", False) or plan.status == "done") else 1


def cmd_run(args: argparse.Namespace) -> int:
    # Autonomy by default: `clk run` drives the full mission to a code-gated
    # done. `--once` restores the legacy single-workflow-pass behavior.
    wf_name_arg = getattr(args, "workflow", None)
    if wf_name_arg:
        paths = project_paths()
        if not _ensure_initialized(paths):
            return 2
        if Path(wf_name_arg).name != wf_name_arg:
            print("workflow not found: expected a name in .clk/config/workflows/", file=sys.stderr)
            return 2
        wf_path = paths.workflows / f"{wf_name_arg}.yaml"
        if not wf_path.is_file():
            print(
                f"workflow not found: {wf_path.relative_to(paths.root)}",
                file=sys.stderr,
            )
            return 2
        if getattr(args, "resume", False):
            print("--workflow cannot be combined with --resume. Resume the saved plan without --workflow.",
                  file=sys.stderr)
            return 2
    if not getattr(args, "once", False):
        wf_name = getattr(args, "workflow", None)
        if wf_name:
            wf_path = project_paths().workflows / f"{wf_name}.yaml"
            if not wf_path.exists():
                print(f"workflow not found: {wf_path}", file=sys.stderr)
                return 2
        return _drive_mission(args, log_label="run", objective=None)

    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, "run")

    runner = _make_runner(paths)
    wf_runner = WorkflowRunner(paths, runner)
    wf_name = wf_name_arg or load_clk_config(paths).get("default_workflow") or "engineering"
    wf_path = paths.workflows / f"{wf_name}.yaml"
    if not wf_path.exists():
        print(
            f"workflow not found: {wf_path.relative_to(paths.root)}",
            file=sys.stderr,
        )
        return 2
    try:
        wf = load_workflow(wf_path)
    except Exception as exc:
        log_exception("cli.cmd_run.load_workflow", exc)
        return 1
    results = wf_runner.run(wf, dry_run=args.dry_run)
    ok_count = sum(1 for r in results if r.run.response.ok and r.validated)
    fail_count = len(results) - ok_count
    print(f"workflow {wf_name}: {ok_count} ok, {fail_count} failed, {len(results)} total")
    close_log()
    return 0 if fail_count == 0 else 1


def cmd_mission(args: argparse.Namespace) -> int:
    """Autonomous single-prompt mission: one objective -> code-gated done."""
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    objective = getattr(args, "idea", None)
    # Capture the idea first so resumes / context have it on disk.
    if objective:
        try:
            _capture_idea(paths, objective)
        except Exception as exc:
            log_exception("cli.cmd_mission.capture_idea", exc)
    return _drive_mission(args, log_label="mission", objective=objective)


def build_overnight_argv(args: argparse.Namespace) -> List[str]:
    """Reconstruct the ``clk overnight`` argv for container re-execution."""
    argv: List[str] = ["clk", "overnight"]
    objective = getattr(args, "objective", None)
    if objective:
        argv.append(str(objective))
    if getattr(args, "max_iterations", None) is not None:
        argv += ["--max-iterations", str(args.max_iterations)]
    if getattr(args, "max_tokens", None) is not None:
        argv += ["--max-tokens", str(args.max_tokens)]
    if getattr(args, "max_hours", None) is not None:
        argv += ["--max-hours", str(args.max_hours)]
    if getattr(args, "worktree", False):
        argv.append("--worktree")
    if getattr(args, "push", False):
        argv.append("--push")
    if getattr(args, "resume", None):
        argv += ["--resume", str(args.resume)]
    run_name = getattr(args, "run_name", None)
    if run_name and run_name != "nightly":
        argv += ["--run-name", str(run_name)]
    run_id = getattr(args, "run_id", None)
    if run_id:
        argv += ["--run-id", str(run_id)]
    return argv


def cmd_overnight(args: argparse.Namespace) -> int:
    """Hands-off overnight loop; re-executes inside CLK's Docker container by default."""
    from .orchestration import sandbox, sandbox_launcher
    from .orchestration.overnight import (
        OvernightConfig,
        OvernightError,
        OvernightRun,
        clear_active_run,
        overnight_branch,
        overnight_checkout,
        release_overnight_crew_task,
        require_reservation,
        start_overnight_task,
        validate_run_name,
    )
    from .utils.activity_log import log_event

    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2

    cfg = load_clk_config(paths)
    objective = (getattr(args, "objective", None) or "").strip()
    resume = getattr(args, "resume", None)
    if not objective and not resume:
        print("overnight: provide an objective or --resume BRANCH", file=sys.stderr)
        return 2

    allow_unsandboxed = bool(getattr(args, "allow_unsandboxed", False)) or (
        os.environ.get(sandbox.OVERRIDE_ENV) == "1"
    )
    try:
        run_name = validate_run_name(str(getattr(args, "run_name", None) or "nightly"))
    except OvernightError as exc:
        print(f"overnight: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "push", False):
        print("overnight: --push is not supported yet", file=sys.stderr)
        return 2

    isolated = bool(getattr(args, "worktree", False))
    existing_run_id = str(getattr(args, "run_id", None) or "").strip()

    if not sandbox.in_container() and not allow_unsandboxed:
        run_id = existing_run_id or uuid.uuid4().hex
        argv = build_overnight_argv(args)
        if not existing_run_id:
            argv += ["--run-id", run_id]
        log_path = paths.logs / f"overnight-{run_name}.log"
        try:
            handle = start_overnight_task(
                paths, run_name, run_id, objective, resume, isolated,
                lambda project: sandbox_launcher.launch_background(
                    sandbox_launcher.docker_runner_background, cfg, str(project.root),
                    argv=argv, log_path=str(log_path),
                ),
                docker=True,
            )
            log_event(paths, "overnight_started", run_name=run_name, objective=objective, containerized=True)
            print(f"overnight started (pid {getattr(handle, 'pid', 'n/a')}); log: {log_path}", file=sys.stderr)
        except (OvernightError, sandbox_launcher.SandboxLauncherError, sandbox.SandboxRefused) as exc:
            log_event(paths, "overnight_refused", run_name=run_name, reason=str(exc))
            print(
                f"overnight refused outside container: {exc} "
                f"(pass {sandbox.OVERRIDE_FLAG} to override)",
                file=sys.stderr,
            )
            return 2
        return 0

    try:
        sandbox.require_container(allow_override=allow_unsandboxed)
    except sandbox.SandboxRefused as exc:
        log_event(paths, "overnight_refused", run_name=run_name, reason=str(exc))
        print(f"overnight refused: {exc}", file=sys.stderr)
        return 2

    init_log_file(paths.logs, f"overnight-{run_name}")
    # Reserve the run before touching idea.json, system_brief.md or STOP. A child started by a
    # parent (--run-id) must match the parent's reservation; a direct start makes its own.
    run_id = existing_run_id or uuid.uuid4().hex
    try:
        if existing_run_id:
            require_reservation(paths, run_name, run_id)
        else:
            def prepare_direct_run(worker: Paths) -> Paths:
                """Record the checkout selected for this start after admission succeeds."""
                from .orchestration.crew.state import META_FILE, load_task, task_dir

                task_id = f"overnight-{run_name}"
                task = load_task(worker, task_id)
                if task is None:
                    raise OvernightError(f"cannot read crew task {task_id}")
                branch = overnight_branch(worker, run_name, resume)
                worktree = str(worker.root) if isolated else ""
                if (task.branch, task.worktree) != (branch, worktree):
                    task.branch, task.worktree = branch, worktree
                    try:
                        save_json(task_dir(worker, task_id) / META_FILE, task.to_dict(), raise_on_error=True)
                    except OSError as exc:
                        raise OvernightError(f"cannot update crew task {task_id}: {exc}") from exc
                return worker

            paths = start_overnight_task(
                paths, run_name, run_id, objective, resume, isolated, prepare_direct_run,
            )
    except OvernightError as exc:
        log_event(paths, "overnight_refused", run_name=run_name, reason=str(exc))
        print(f"overnight refused: {exc}", file=sys.stderr)
        close_log()
        return 2
    try:
        if existing_run_id and isolated:
            try:
                paths = overnight_checkout(paths, run_name, overnight_branch(paths, run_name, resume))
            except OvernightError as exc:
                print(f"overnight failed: {exc}", file=sys.stderr)
                close_log()
                return 2
        if objective:
            try:
                _capture_idea(paths, objective)
            except Exception as exc:
                log_exception("cli.cmd_overnight.capture_idea", exc)
                log_event(paths, "overnight_aborted", run_name=run_name, reason=f"failed to capture idea: {exc}")
                print(f"overnight failed: could not capture objective: {exc}", file=sys.stderr)
                close_log()
                return 2
        runner = _make_runner(paths)
        evaluator = _make_evaluator(paths)
        ov_cfg = OvernightConfig(
            run_name=run_name,
            run_id=run_id,
            branch=resume or None,
            max_iterations=int(args.max_iterations) if getattr(args, "max_iterations", None) is not None else 20,
            max_tokens=int(args.max_tokens) if getattr(args, "max_tokens", None) is not None else 200_000,
            max_hours=float(args.max_hours) if getattr(args, "max_hours", None) is not None else 8.0,
            allow_unsandboxed=allow_unsandboxed,
        )
        log_event(
            paths,
            "overnight_started",
            run_name=run_name,
            objective=objective,
            containerized=sandbox.in_container(),
        )
        try:
            run = OvernightRun(paths, ov_cfg, runner=runner, evaluator=evaluator)
            result = run.run()
        except (OvernightError, sandbox.SandboxRefused) as exc:
            log_event(paths, "overnight_aborted", run_name=run_name, reason=str(exc))
            print(f"overnight failed: {exc}", file=sys.stderr)
            close_log()
            return 2
    finally:
        release_overnight_crew_task(paths, run_name, run_id)
        clear_active_run(paths, run_name, run_id)
    log_event(
        paths,
        "overnight_completed" if result.status == "complete" else "overnight_aborted",
        run_name=run_name,
        status=result.status,
        reason=result.reason,
        branch=result.branch,
        iterations=result.iterations,
        tokens=result.tokens,
    )
    print(run.summary())
    close_log()
    return 0 if result.status == "complete" else 1


def cmd_loop(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, f"loop-{args.mode}")

    runner = _make_runner(paths)
    evaluator = _make_evaluator(paths)
    max_iter = args.max_iterations or load_clk_config(paths).get("max_iterations") or 20

    objective = getattr(args, "objective", None) or load_clk_config(paths).get("objective") or ""
    # Read once so an explicit --margin 0 keeps its zero.
    margin_value = getattr(args, "margin", None)
    margin = MARGIN if margin_value is None else margin_value
    # A dry run never touches the gate or the metric command, so it cannot
    # score a baseline either.
    if getattr(args, "main_score", None) is not None:
        main_score = float(args.main_score)
    elif args.dry_run:
        main_score = 0.0  # dry run uses 0.0 as baseline; no scoring
    else:
        main_score = None  # loop will score main itself
        # The loop will score main itself

    if args.mode == "ralph":
        loop = RalphLoop(
            paths, runner, evaluator, max_iterations=max_iter,
            margin=margin,
            metric_cmd=getattr(args, "metric_command", None),
            objective=objective,
            main_score=main_score,
        )
        outcomes = loop.run(dry_run=args.dry_run)
        improved = sum(1 for o in outcomes if o.improved)
        committed = sum(1 for o in outcomes if o.committed)
        print(f"ralph loop: {improved}/{len(outcomes)} improved, {committed} committed")
    else:
        aloop = AutoresearchLoop(
            paths, runner, evaluator, max_iterations=max_iter,
            margin=margin,
            metric_cmd=getattr(args, "metric_command", None),
            objective=objective,
            main_score=main_score,
        )
        experiments = aloop.run(dry_run=args.dry_run)
        committed = sum(1 for e in experiments if e.committed)
        print(f"autoresearch loop: {len(experiments)} experiments, {committed} committed")
    close_log()
    return 0


def cmd_cast(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, "cast")
    idea_path = paths.state / "idea.json"
    title = "Untitled idea"
    statement = ""
    if idea_path.exists():
        try:
            payload = json.loads(idea_path.read_text(encoding="utf-8"))
            title = payload.get("title") or title
            statement = payload.get("statement") or ""
        except Exception as exc:
            log_exception("cli.cmd_cast.read_idea", exc)
    if not statement:
        print("No idea captured yet. Run `clk idea \"<your idea>\"` first.", file=sys.stderr)
        return 2
    _run_casting(paths, statement=statement, title=title, dry_run=args.dry_run)
    close_log()
    return 0


def cmd_roles(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    if args.action == "list":
        print(render_roster_summary(paths))
        return 0
    if args.action == "add":
        if not args.name:
            print("--name is required for `roles add`", file=sys.stderr)
            return 2
        prop = RoleProposal(name=args.name, role=args.role or "", provider=args.provider)
        ok, status = register_role(paths, prop)
        print(f"add {args.name}: {status}")
        return 0 if ok else 1
    if args.action == "remove":
        if not args.name:
            print("--name is required for `roles remove`", file=sys.stderr)
            return 2
        ok, status = remove_role(paths, args.name)
        print(f"remove {args.name}: {status}")
        return 0 if ok else 1
    print(f"unknown action: {args.action}", file=sys.stderr)
    return 2


def cmd_tui(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, "tui")
    try:
        from . import tui as _tui
    except Exception as exc:
        log_exception("cli.cmd_tui.import", exc)
        print(f"failed to import tui: {exc}", file=sys.stderr)
        return 1
    return _tui.run(initial_prompt=args.prompt)


def _build_webui(log=sys.stderr) -> bool:
    """Build the React web UI bundle with npm. Returns True on success."""
    import subprocess
    repo_root = Path(__file__).resolve().parent.parent
    webui_dir = repo_root / "webui"
    if not (webui_dir / "package.json").exists():
        print(f"[clk web] no webui/ project found at {webui_dir}", file=log)
        return False
    npm = shutil.which("npm")
    if not npm:
        print("[clk web] npm not found on PATH; cannot build the UI.", file=log)
        return False
    try:
        if not (webui_dir / "node_modules").exists():
            print("[clk web] installing web UI dependencies (npm ci)...", file=log)
            subprocess.run([npm, "ci"], cwd=str(webui_dir), check=True)
        print("[clk web] building web UI (npm run build)...", file=log)
        subprocess.run([npm, "run", "build"], cwd=str(webui_dir), check=True)
        return True
    except subprocess.CalledProcessError as exc:
        print(f"[clk web] build failed: {exc}", file=log)
        return False


def cmd_web(args: argparse.Namespace) -> int:
    """Launch the web frontend: a browser dashboard mirroring the TUI.

    Serves the React SPA + REST API via uvicorn in the foreground. Use
    ``--build`` to (re)compile the UI bundle first; without it, a prebuilt
    bundle is served, or a friendly "not built" page if absent.
    """
    try:
        import uvicorn  # noqa: F401

        from . import static_spa
        from .api import app, get_bind_host, get_bind_port
    except ImportError:
        print(
            "Error: web UI dependencies not installed. Run: "
            "pip install 'clk-harness[api]'",
            file=sys.stderr,
        )
        return 1

    host = args.host or get_bind_host()
    try:
        port = int(args.port) if args.port else get_bind_port()
    except (TypeError, ValueError):
        port = get_bind_port()

    if args.build or (not static_spa.spa_available() and not args.no_build):
        _build_webui()

    if not static_spa.spa_available():
        print(
            "[clk web] UI bundle not found — serving the API + a build-instructions "
            "page. Re-run with `clk web --build` (needs Node/npm).",
            file=sys.stderr,
        )

    url = f"http://{host}:{port}"
    print(f"[clk web] serving CLK web UI on {url}", file=sys.stderr)
    if host == "0.0.0.0":
        print(
            "[clk web] WARNING: bound to 0.0.0.0 (all interfaces) with NO auth. "
            "Use 127.0.0.1 for loopback-only access.",
            file=sys.stderr,
        )
    if not args.no_open:
        def _open():
            import time as _t
            import webbrowser
            _t.sleep(1.0)
            try:
                webbrowser.open(url)
            except Exception as _exc:
                logger.debug("could not open browser for %s: %s", url, _exc)
        threading.Thread(target=_open, daemon=True).start()

    import uvicorn as _uvicorn
    _uvicorn.run(app, host=host, port=port, log_level=os.environ.get("CLK_API_LOG_LEVEL", "info"))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """Run the zero-token crew watcher until interrupted (or one tick)."""
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    try:
        from .orchestration.crew.watcher import Watcher
    except Exception as exc:
        log_exception("cli.cmd_watch.import", exc)
        print(f"failed to import watcher: {exc}", file=sys.stderr)
        return 1
    kwargs = {}
    if getattr(args, "poll_s", None) is not None:
        kwargs["poll_s"] = args.poll_s
    if getattr(args, "heartbeat_s", None) is not None:
        kwargs["heartbeat_s"] = args.heartbeat_s
    watcher = Watcher(paths, **kwargs)
    if getattr(args, "once", False):
        watcher.tick()
        return 0
    stop = threading.Event()
    try:
        watcher.run(stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2

    cfg = load_clk_config(paths)
    prov_cfg = load_providers_config(paths)
    agents_cfg = load_agents_config(paths)

    _print_header("CLK status")
    print(f"version:           {__version__}")
    print(f"project_root:      {paths.root}")
    print(f"project_name:      {cfg.get('project_name')}")
    print(f"default_provider:  {cfg.get('default_provider')}")
    print(f"active_provider:   {prov_cfg.get('active')}")
    print(f"default_workflow:  {cfg.get('default_workflow')}")
    print(f"git_repo:          {is_repo(paths.root)}")
    print(f"agents:            {', '.join((agents_cfg.get('agents') or {}).keys())}")

    _print_header("Providers")
    for name, ok in available_providers(prov_cfg).items():
        marker = "available" if ok else "unavailable"
        print(f"  {name:<8} {marker}")

    _print_header("Recent runs")
    runs = sorted(paths.runs.glob("*"), reverse=True)[:5] if paths.runs.exists() else []
    if not runs:
        print("  (none)")
    else:
        for r in runs:
            print(f"  {r.name}")

    if (paths.state / "done.md").exists():
        _print_header("Completion")
        print(f"  done.md exists at {paths.state / 'done.md'}")

    return 0


def cmd_providers(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    prov_cfg = load_providers_config(paths)
    avail = available_providers(prov_cfg)
    print(json.dumps({"active": prov_cfg.get("active"), "available": avail}, indent=2))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Health-check every provider, validate .env, surface failures.

    Runs the same checks the TUI's /doctor command runs, but in a
    plain-stdout shape suitable for CI gating. Exit codes:
      0  all checks ok
      1  one or more checks fail (so this slots into CI pipelines)
      2  not initialized
    """
    import os as _os
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, "doctor")
    clk_cfg = load_clk_config(paths)
    prov_cfg = load_providers_config(paths)
    auth_mode = (clk_cfg.get("auth_mode") or "cli").lower() if isinstance(clk_cfg, dict) else "cli"
    avail = available_providers(prov_cfg)
    active = prov_cfg.get("active") or clk_cfg.get("default_provider") or "shell"

    findings: List[tuple] = []  # (level, name, message)
    for name, ok in sorted(avail.items()):
        if ok:
            findings.append(("ok", name, "available"))
        else:
            level = "fail" if name == active else "warn"
            findings.append((level, name, "unavailable"))
    if active == "claude" and auth_mode == "apikey" and not _os.environ.get("ANTHROPIC_API_KEY"):
        findings.append(("fail", "anthropic_key", "CLK_AUTH_MODE=apikey but ANTHROPIC_API_KEY is unset"))
    if active == "codex" and auth_mode == "apikey" and not _os.environ.get("OPENAI_API_KEY"):
        findings.append(("fail", "openai_key", "CLK_AUTH_MODE=apikey but OPENAI_API_KEY is unset"))
    if (
        active == "gemini"
        and auth_mode == "apikey"
        and not _os.environ.get("GEMINI_API_KEY")
        and not _os.environ.get("GOOGLE_API_KEY")
    ):
        findings.append(("fail", "gemini_key", "CLK_AUTH_MODE=apikey but GEMINI_API_KEY/GOOGLE_API_KEY are unset"))
    if not is_repo(paths.root):
        findings.append(("warn", "git", "no git repo at project root; auto-commit disabled"))

    print("clk doctor results:")
    print(f"  project_root:   {paths.root}")
    print(f"  active_provider: {active}")
    print(f"  auth_mode:       {auth_mode}")
    print()
    fails = 0
    for level, name, msg in findings:
        marker = {"ok": "✓ ok  ", "warn": "! warn", "fail": "✗ fail"}.get(level, "?     ")
        print(f"  {marker}  {name:<14} {msg}")
        if level == "fail":
            fails += 1

    if not fails:
        print("\nAll checks passed.")
        return 0

    print(f"\n{fails} failing check(s).")
    if getattr(args, "fix", False):
        print("Suggested repairs (each requires explicit confirmation in the wizard):")
        for level, name, _ in findings:
            if level != "fail":
                continue
            if name in ("anthropic_key", "openai_key", "gemini_key"):
                print(f"  - run ./scripts/install_tool.sh configure {active} to set the missing API key")
            elif name == active:
                print(f"  - run ./scripts/install_tool.sh install {name} to install the CLI")
    else:
        print("Re-run as `clk doctor --fix` to see the suggested repairs.")
    return 1


def cmd_diag(args: argparse.Namespace) -> int:
    """Bundle logs + state + redacted .env into a shareable tarball."""
    import tarfile
    import time as _time
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    init_log_file(paths.logs, "diag")
    ts = _time.strftime("%Y%m%d-%H%M%S")
    out_path = paths.root / f"clk-diag-{ts}.tar.gz"
    redacted = None
    env_path = paths.root / ".env"
    if env_path.exists():
        lines = []
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                if any(s in k.upper() for s in ("KEY", "TOKEN", "SECRET", "PASS")):
                    v = f"<redacted: {len(v)} chars>"
                lines.append(f"{k}={v}")
            else:
                lines.append(line)
        redacted = paths.state / ".env.redacted"
        redacted.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        with tarfile.open(out_path, "w:gz") as tf:
            for sub in ("logs", "state"):
                d = paths.clk / sub
                if d.exists():
                    tf.add(d, arcname=f".clk/{sub}")
            if paths.runs.exists():
                runs = sorted([p for p in paths.runs.glob("*") if p.is_dir()], reverse=True)[:3]
                for r in runs:
                    tf.add(r, arcname=f".clk/runs/{r.name}")
            if redacted and redacted.exists():
                tf.add(redacted, arcname=".env.redacted")
    finally:
        if redacted and redacted.exists():
            try:
                redacted.unlink()
            except Exception as _exc:
                logger.debug("diag: could not remove temp %s: %s", redacted, _exc)
    print(f"clk diag: wrote {out_path}")
    print("API keys are redacted; share this in your bug report.")
    return 0


def cmd_prompts(args: argparse.Namespace) -> int:
    """Queue prompts into the orchestrator and show the run order."""
    from .orchestrator import Orchestrator

    paths = project_paths()
    orch = Orchestrator(paths, separate=bool(getattr(args, "separate", False)))
    action = getattr(args, "prompt_action", None)

    if action == "add":
        item = orch.add_prompt(
            args.text,
            priority=getattr(args, "priority", 50),
            files=getattr(args, "files", None) or [],
            acceptance=getattr(args, "acceptance", None) or [],
        )
        print(f"queued {item['id']}: {args.text}")
        return 0
    if action == "drop":
        orch.drop_prompt(args.id)
        print(f"dropped {args.id}")
        return 0
    if action == "priority":
        orch.set_priority(args.id, args.priority)
        print(f"{args.id} priority {args.priority}")
        return 0
    if action == "order":
        for index, goal in enumerate(orch.schedule(), start=1):
            files = ", ".join(goal["files"]) or "-"
            print(f"{index}. {goal['id']} [{files}]")
        return 0
    for item in orch.prompts():
        print(f"{item['id']} p{item['priority']} {item['folder']} :: {item['prompt']}")
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    """Print docs/HOW-IT-WORKS.md, the page that explains the system."""
    from pathlib import Path as _Path

    target = _Path(__file__).resolve().parent.parent / "docs" / "HOW-IT-WORKS.md"
    if not target.exists():
        print(f"HOW-IT-WORKS.md not found at {target}", file=sys.stderr)
        return 1
    sys.stdout.write(target.read_text(encoding="utf-8"))
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    """Kanban board: list, show, new, move, note, wait, block and close."""
    from . import board as board_mod

    paths = project_paths()
    board = board_mod.Board(paths)
    action = getattr(args, "board_action", None) or "list"
    as_json = bool(getattr(args, "json", False))

    if action == "list":
        if as_json:
            print(board.to_json())
        else:
            board.print_view()
        return 0
    if as_json:
        print(board.to_json())
        return 0
    if action == "show":
        card = board.show(args.id)
        for key in ("id", "title", "goal", "status", "owner", "provider", "depends_on"):
            print(f"{key}: {card.get(key)}")
        for entry in card.get("notes") or []:
            print(f"note {entry['at']}: {entry['text']}")
        return 0
    if action == "new":
        goal = getattr(args, "goal", None)
        if goal:
            board.new_goal(goal, getattr(args, "title", None) or goal)
        board.new(args.id, args.title, goal=goal)
        print(f"created {args.id}")
        return 0
    if action == "move":
        board.move(
            args.id,
            args.to,
            owner=getattr(args, "owner", None),
            provider=getattr(args, "provider", None),
            reason=getattr(args, "reason", "") or "",
            on=getattr(args, "on", None),
            force=getattr(args, "force", False),
        )
        print(f"{args.id} -> {args.to}")
        return 0
    if action == "note":
        board.note(args.id, args.text)
        print(f"noted on {args.id}")
        return 0
    if action == "wait":
        board.wait(args.id, args.on)
        print(f"{args.id} waits on {','.join(args.on)}")
        return 0
    if action == "block":
        board.block(args.id, args.reason)
        print(f"{args.id} blocked")
        return 0
    if action == "close":
        board.close(
            args.id,
            sha=getattr(args, "sha", None),
            gate=getattr(args, "gate", None),
            reviewer=getattr(args, "reviewer", None),
        )
        print(f"{args.id} done")
        return 0
    print(f"unknown board action: {action}", file=sys.stderr)
    return 2


def cmd_configure(args: argparse.Namespace) -> int:
    paths = project_paths()
    if not _ensure_initialized(paths):
        return 2
    cfg = load_clk_config(paths)
    if args.set:
        for kv in args.set:
            if "=" not in kv:
                print(f"ignoring '{kv}' (expected key=value)", file=sys.stderr)
                continue
            k, v = kv.split("=", 1)
            v = v.strip()
            if v.lower() in ("true", "false"):
                cfg[k] = v.lower() == "true"
            elif v.isdigit():
                cfg[k] = int(v)
            else:
                cfg[k] = v
        save_json(paths.config / "clk.config.json", cfg)
    if args.show or not args.set:
        print(json.dumps(cfg, indent=2))
    return 0


# ---------------------------------------------------------------------------
# argparse plumbing
# ---------------------------------------------------------------------------


def _gauntlet_flags() -> argparse.ArgumentParser:
    """Shared --gauntlet / --no-gauntlet / --gauntlet-preset flags.

    Attached both to the root parser (so `clk --no-gauntlet run` works, like
    the existing `--no-api`) and, via ``parents=``, to every action
    sub-command (so `clk run --no-gauntlet` works too). Both default to None
    so "not given" is distinguishable from "given as off".
    """
    ap = argparse.ArgumentParser(add_help=False)
    # SUPPRESS, not None: the same parent is attached to the root parser and
    # to each sub-parser, and a sub-parser default would otherwise overwrite
    # the value the root already parsed from `clk --no-gauntlet run`. With
    # SUPPRESS the attribute is only set when the flag is actually given, so
    # both spellings work and the sub-command still wins when both are used.
    ap.add_argument(
        "--no-gauntlet", action="store_const", const=False, dest="gauntlet_override",
        default=argparse.SUPPRESS,
        help="Disable the gauntlet loop (equivalent to GAUNTLET_LOOP=false).",
    )
    ap.add_argument(
        "--gauntlet", action="store_const", const=True, dest="gauntlet_override",
        default=argparse.SUPPRESS,
        help="Force the gauntlet loop on (it is on by default).",
    )
    ap.add_argument(
        "--gauntlet-preset", choices=["quick", "standard", "rigorous"],
        default=argparse.SUPPRESS,
        help="Gauntlet intensity: quick=1 critique round, standard=3, rigorous=5.",
    )
    ap.add_argument(
        "--gauntlet-rounds", type=int, metavar="N", default=argparse.SUPPRESS,
        help=(
            "Critique/revision rounds per dispatch, overriding the preset. "
            "0 = use the preset (default: 3, from `standard`)."
        ),
    )
    ap.add_argument(
        "--gauntlet-max-dispatches", type=int, metavar="N", default=argparse.SUPPRESS,
        help=(
            "Total gauntlet dispatches allowed for the whole session "
            "(default 500). 0 = unlimited."
        ),
    )
    return ap


def build_parser() -> argparse.ArgumentParser:
    _g = _gauntlet_flags()
    p = argparse.ArgumentParser(
        prog="clk",
        description="Cognitive Loop Kernel - local-only multi-agent development harness.",
        parents=[_g],
    )
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument(
        "--no-hook",
        action="store_true",
        help=(
            "Run this invocation with the safety hook off. "
            "Equivalent to setting team.hook: false for one run."
        ),
    )
    p.add_argument(
        "--no-api",
        action="store_true",
        help=(
            "Do not auto-start the background REST API server. "
            "Must appear before the sub-command: `clk --no-api <cmd>`. "
            "Equivalent to setting CLK_DISABLE_API=1."
        ),
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize CLK in the current directory.")
    p_init.add_argument("--name", help="Project name (defaults to directory name).")
    p_init.set_defaults(func=cmd_init)

    # Slice 2: prompt subcommand for creating new projects
    p_prompt = sub.add_parser(
        "prompt",
        help="Create new project from prompt(s)",
        parents=[_g],
    )
    p_prompt.add_argument(
        "prompts",
        nargs="*",
        help="One or more prompts (first creates slug folder, others become additional goals)",
    )
    p_prompt.add_argument(
        "-f",
        "--file",
        help="Read prompts from file (split by headings and paragraph blocks)",
    )
    p_prompt.add_argument(
        "--name",
        help="Override slug folder name",
    )
    p_prompt.add_argument(
        "--headless",
        action="store_true",
        help="Create the project and exit without the TUI (the headless loop is "
             "not implemented yet; it arrives with P2-1c)",
    )
    p_prompt.add_argument(
        "--json",
        action="store_true",
        help="With --headless, write one JSON object per startup event to stdout.",
    )
    p_prompt.add_argument(
        "--separate",
        action="store_true",
        help="Separate prompts into different goals (not implemented yet)",
    )
    p_prompt.set_defaults(func=cmd_prompt)

    p_kick = sub.add_parser(
        "kickoff",
        parents=[_g],
        help="Bootstrap a self-contained kickoff workspace under ./workspace/ "
             "(driven by .env and optional --arg overrides).",
        description=(
            "Bootstrap a self-contained kickoff workspace under ./workspace/. "
            "Driven entirely by .env and optional --arg overrides; normal runs "
            "ask no questions. If required configuration is missing, kickoff "
            "prints exactly what is needed and offers to launch --setup. "
            "Configuration precedence (highest-to-lowest): --arg overrides -> "
            ".env file / shell env vars -> built-in defaults."
        ),
    )
    p_kick.add_argument("idea", nargs="?", help="Idea or problem statement.")
    p_kick.add_argument("--setup", action="store_true",
                        help="Interactive wizard to write or update .env.")
    p_kick.add_argument("--restore", action="store_true",
                        help="Restore .env from .env.bak (undo last --setup).")
    p_kick.add_argument("--list", action="store_true", dest="list_mode",
                        help="List past kickoff dirs under workspace/.")
    p_kick.add_argument("--clean", metavar="DURATION",
                        help="Delete kickoff dirs older than DURATION (e.g. 7d, 30m). "
                             "Always asks y/N before deleting.")
    p_kick.add_argument("--provider", help="Override CLK_PROVIDER.")
    p_kick.add_argument("--max-iterations", help="Override CLK_MAX_ITERATIONS.")
    p_kick.add_argument("--project-name", help="Override CLK_PROJECT_NAME.")
    p_kick.add_argument("--no-tui", action="store_const", const="true",
                        dest="no_tui_override",
                        help="Set CLK_NO_TUI=true (non-interactive pipeline).")
    p_kick.add_argument("--tui", action="store_const", const="false",
                        dest="no_tui_override",
                        help="Set CLK_NO_TUI=false (TUI dashboard, the default).")
    p_kick.add_argument("--run-install", action="store_true",
                        help="Set CLK_RUN_INSTALL=true.")
    p_kick.set_defaults(func=cmd_kickoff)

    p_idea = sub.add_parser("idea", help="Capture an idea.", parents=[_g])
    p_idea.add_argument("statement", help="The idea, problem statement, or vision.")
    p_idea.add_argument("--title", help="Short title for the idea.")
    p_idea.add_argument("--tag", action="append", help="Optional tag (repeatable).")
    p_idea.add_argument("--no-cast", action="store_true", help="Skip the automatic chief casting pass.")
    p_idea.set_defaults(func=cmd_idea)

    p_cast = sub.add_parser(
        "cast",
        help="Run the chief in casting mode (re-design the roster + workflow).",
        parents=[_g],
    )
    p_cast.add_argument("--dry-run", action="store_true")
    p_cast.set_defaults(func=cmd_cast)

    p_roles = sub.add_parser("roles", help="Inspect or edit the current roster.")
    p_roles.add_argument("action", choices=["list", "add", "remove"])
    p_roles.add_argument("--name", help="Role name (snake_case).")
    p_roles.add_argument("--role", help="One-line role description (for add).")
    p_roles.add_argument("--provider", help="Optional provider override.")
    p_roles.set_defaults(func=cmd_roles)

    p_plan = sub.add_parser("plan", help="Run discovery + product workflows.", parents=[_g])
    p_plan.add_argument("--dry-run", action="store_true")
    p_plan.set_defaults(func=cmd_plan)

    p_run = sub.add_parser(
        "run",
        parents=[_g],
        help="Drive the autonomous mission to a code-gated done (use --once for a single cycle).",
    )
    p_run.add_argument(
        "--workflow",
        help=(
            "Start a mission with one workflow from .clk/config/workflows/ "
            "or use --once for a single pass. Incompatible with --resume."
        ),
    )
    p_run.add_argument("--once", action="store_true",
                       help="Run a single workflow pass instead of the full mission (legacy).")
    p_run.add_argument("--resume", action="store_true", help="Resume an existing mission plan.")
    p_run.add_argument("--max-phases", type=int, help="Override mission.max_phases.")
    p_run.add_argument("--max-cycles", type=int, help="Override mission.max_total_cycles.")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_mission = sub.add_parser(
        "mission",
        parents=[_g],
        help="Autonomous single-prompt mission: one objective -> code-gated done.",
        aliases=["auto"],
    )
    p_mission.add_argument("idea", nargs="?", help="The mission objective (optional; uses captured idea).")
    p_mission.add_argument("--resume", action="store_true", help="Resume an existing mission plan.")
    p_mission.add_argument("--max-phases", type=int, help="Override mission.max_phases.")
    p_mission.add_argument("--max-cycles", type=int, help="Override mission.max_total_cycles.")
    p_mission.add_argument("--dry-run", action="store_true")
    p_mission.set_defaults(func=cmd_mission)

    p_overnight = sub.add_parser(
        "overnight",
        parents=[_g],
        help="Run a hands-off overnight loop inside CLK's container.",
    )
    p_overnight.add_argument("objective", nargs="?", help="The overnight objective (optional with --resume).")
    p_overnight.add_argument("--max-iterations", type=int, help="Maximum overnight iterations.")
    p_overnight.add_argument("--max-tokens", type=int, help="Maximum total tokens for the overnight run.")
    p_overnight.add_argument("--max-hours", type=float, help="Maximum wall-clock hours for the overnight run.")
    p_overnight.add_argument("--worktree", action="store_true", help="Run inside an isolated crew worktree.")
    p_overnight.add_argument("--push", action="store_true", help="Push the overnight branch when finished.")
    p_overnight.add_argument("--resume", metavar="BRANCH", help="Resume an existing overnight branch.")
    p_overnight.add_argument("--run-name", default="nightly", help="Overnight run name (default: nightly).")
    p_overnight.add_argument(
        "--run-id", default="", help="Correlate this run with its end-state.json.")
    p_overnight.add_argument(
        "--i-know-this-is-unsandboxed",
        action="store_true",
        dest="allow_unsandboxed",
        help="Allow running outside CLK's Docker container.",
    )
    p_overnight.set_defaults(func=cmd_overnight)

    p_loop = sub.add_parser("loop", help="Run a Ralph or autoresearch loop.", parents=[_g])
    p_loop.add_argument("--mode", choices=["ralph", "autoresearch"], default="ralph")
    p_loop.add_argument("--max-iterations", type=int)
    p_loop.add_argument("--dry-run", action="store_true")
    # Slice 4: keep an experiment only on a real margin over main.
    p_loop.add_argument(
        "--margin",
        type=float,
        default=None,
        help="keep threshold over the main score (default 0.02)",
    )
    p_loop.add_argument(
        "--metric-command",
        default=None,
        help="shell command whose last number is the metric (default: .clk/eval.yaml metric)",
    )
    p_loop.add_argument(
        "--objective",
        default=None,
        help="objective text for the scored run log and improvement prompt",
    )
    p_loop.add_argument(
        "--main-score",
        type=float,
        default=None,
        help="baseline score to beat (default: score main through the same gate)",
    )
    p_loop.set_defaults(func=cmd_loop)

    p_tui = sub.add_parser("tui", help="Launch the TUI dashboard.", parents=[_g])
    p_tui.add_argument("prompt", nargs="?", help="Optional initial idea / prompt.")
    p_tui.set_defaults(func=cmd_tui)

    p_watch = sub.add_parser("watch", help="Run the zero-token crew watcher.")
    p_watch.add_argument("--once", action="store_true", help="Run one poll tick and exit.")
    p_watch.add_argument("--poll-s", type=float, help="Seconds between polls (default crew.poll_s, 5).")
    p_watch.add_argument("--heartbeat-s", type=float, help="Heartbeat backstop/stale gap in seconds.")
    p_watch.set_defaults(func=cmd_watch)

    p_web = sub.add_parser(
        "web",
        help="Launch the web dashboard (browser UI mirroring the TUI).",
    )
    p_web.add_argument("--host", help="Bind host (default CLK_API_HOST or 127.0.0.1).")
    p_web.add_argument("--port", help="Bind port (default CLK_API_PORT or 8001).")
    p_web.add_argument("--build", action="store_true", help="Build the UI bundle first (needs npm).")
    p_web.add_argument("--no-build", action="store_true", help="Never auto-build, even if the bundle is missing.")
    p_web.add_argument("--no-open", action="store_true", help="Do not open a browser window.")
    p_web.set_defaults(func=cmd_web)

    p_status = sub.add_parser("status", help="Show harness status.")
    p_status.set_defaults(func=cmd_status)

    p_prov = sub.add_parser("providers", help="List providers and availability.")
    p_prov.set_defaults(func=cmd_providers)

    p_conf = sub.add_parser("configure", help="View or modify clk.config.json.")
    p_conf.add_argument("--set", action="append", default=[], help="key=value (repeatable).")
    p_conf.add_argument("--show", action="store_true")
    p_conf.set_defaults(func=cmd_configure)

    p_doc = sub.add_parser(
        "doctor",
        help="Health-check providers and config; exits non-zero on failures.",
    )
    p_doc.add_argument("--fix", action="store_true", help="Print suggested repairs (with confirmation).")
    p_doc.set_defaults(func=cmd_doctor)

    p_diag = sub.add_parser(
        "diag",
        help="Bundle logs + state + redacted .env into a tarball for bug reports.",
    )
    p_diag.set_defaults(func=cmd_diag)

    p_board = sub.add_parser("board", help="Kanban board: cards, moves and evidence.")
    p_board.add_argument("--json", action="store_true", help="Print the board as JSON.")
    p_board_sub = p_board.add_subparsers(dest="board_action")
    p_board_list = p_board_sub.add_parser("list", help="Show cards grouped by column.")
    p_board_list.add_argument("--json", action="store_true")
    p_board_show = p_board_sub.add_parser("show", help="Show one card.")
    p_board_show.add_argument("id")
    p_board_new = p_board_sub.add_parser("new", help="Create a card.")
    p_board_new.add_argument("id")
    p_board_new.add_argument("title")
    p_board_new.add_argument("--goal", help="Goal (epic) id this slice belongs to.")
    p_board_move = p_board_sub.add_parser("move", help="Move a card between columns.")
    p_board_move.add_argument("id")
    p_board_move.add_argument("to", choices=["backlog", "doing", "waiting", "blocked"])
    p_board_move.add_argument("--owner")
    p_board_move.add_argument("--provider", help="provider that authored the card's work")
    p_board_move.add_argument("--reason", help="outside condition for blocked")
    p_board_move.add_argument("--on", nargs="+", help="card ids for waiting")
    p_board_move.add_argument("--force", action="store_true")
    p_board_note = p_board_sub.add_parser("note", help="Append a timestamped note.")
    p_board_note.add_argument("id")
    p_board_note.add_argument("text")
    p_board_wait = p_board_sub.add_parser("wait", help="Put a card on waiting for other card ids.")
    p_board_wait.add_argument("id")
    p_board_wait.add_argument("on", nargs="+")
    p_board_block = p_board_sub.add_parser("block", help="Block a card on an outside condition.")
    p_board_block.add_argument("id")
    p_board_block.add_argument("reason")
    p_board_close = p_board_sub.add_parser("close", help="Close a card with its evidence.")
    p_board_close.add_argument("id")
    p_board_close.add_argument("--sha", required=True)
    p_board_close.add_argument("--gate", required=True)
    p_board_close.add_argument("--reviewer", required=True)
    p_board.set_defaults(func=cmd_board)

    p_explain = sub.add_parser(
        "explain", help="Print docs/HOW-IT-WORKS.md: roles, board, pipeline and defaults."
    )
    p_explain.set_defaults(func=cmd_explain)

    p_prompts = sub.add_parser(
        "prompts", help="Queue prompts into the orchestrator."
    )
    p_prompts.add_argument("--separate", action="store_true",
                           help="One project folder and git repo per prompt.")
    p_prompts_sub = p_prompts.add_subparsers(dest="prompt_action")
    p_prompts_add = p_prompts_sub.add_parser("add", help="Queue a prompt.")
    p_prompts_add.add_argument("text")
    p_prompts_add.add_argument("--priority", type=int, default=50)
    p_prompts_add.add_argument("--files", nargs="+")
    p_prompts_add.add_argument("--acceptance", nargs="+")
    p_prompts_drop = p_prompts_sub.add_parser("drop", help="Remove a queued prompt.")
    p_prompts_drop.add_argument("id")
    p_prompts_priority = p_prompts_sub.add_parser("priority", help="Set a prompt's priority.")
    p_prompts_priority.add_argument("id")
    p_prompts_priority.add_argument("priority", type=int)
    p_prompts_sub.add_parser("order", help="Show the run order.")
    p_prompts.set_defaults(func=cmd_prompts)

    return p


def _apply_gauntlet_flags(args: argparse.Namespace) -> None:
    """Translate --gauntlet / --no-gauntlet / --gauntlet-preset into the env.

    ``orchestration.gauntlet.resolve_settings`` already reads GAUNTLET_LOOP and
    CLK_GAUNTLET_PRESET live at dispatch time, so exporting here gives the CLI
    flags top precedence for every sub-command and every runner construction
    site without threading an override through twenty call sites. It also
    means the flags reach sub-processes (providers, the TUI worker) unchanged.
    """
    override = getattr(args, "gauntlet_override", None)
    if override is not None:
        os.environ["GAUNTLET_LOOP"] = "true" if override else "false"
    preset = getattr(args, "gauntlet_preset", None)
    if preset:
        os.environ["CLK_GAUNTLET_PRESET"] = str(preset)
    rounds = getattr(args, "gauntlet_rounds", None)
    if rounds is not None:
        os.environ["CLK_GAUNTLET_MAX_ROUNDS"] = str(int(rounds))
    budget = getattr(args, "gauntlet_max_dispatches", None)
    if budget is not None:
        os.environ["CLK_GAUNTLET_MAX_DISPATCHES"] = str(int(budget))


def main(argv: Optional[List[str]] = None) -> int:
    # Normalize argv: convert bare prompt invocation to prompt subcommand
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        # Bare `clk`: resume cwd project or open TUI prompt
        return cmd_resume_or_tui()

    first = argv[0]
    prompt_flags = ("-f", "--file", "--name", "--headless", "--json", "--separate")
    if first in prompt_flags or first.startswith(("--name=", "--file=")):
        argv = ["prompt"] + argv
    elif first.startswith("-") or first in ("--help", "--version"):
        # Global flags, let argparse handle naturally. (Also covers piped stdin
        # `cat spec.md | clk`: no prompt token, stdin handled in cmd_prompt.)
        pass
    elif first not in KNOWN_SUBCMDS:
        # Treat as prompt - prepend "prompt" subcommand
        argv = ["prompt"] + argv

    parser = build_parser()
    args = parser.parse_args(argv)
    _apply_gauntlet_flags(args)

    # Auto-start the REST API on a daemon thread so it is available during
    # normal CLI / TUI operation.  Falls back gracefully if the optional
    # [api] extras are not installed.  The `web` command runs its own
    # uvicorn server in the foreground, so skip the background launcher
    # there to avoid double-binding the port.
    if getattr(args, "func", None) is not cmd_web:
        try:
            from ._api_launcher import start_api_in_background
            start_api_in_background(disable=bool(getattr(args, "no_api", False)))
        except Exception as exc:  # noqa: BLE001 — must never block the CLI
            log_exception("cli.main.start_api", exc)

    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        log_exception("cli.main", exc)
        return 1


def cmd_resume_or_tui() -> int:
    """Handle bare `clk`: resume cwd project, create from piped stdin, or open TUI prompt."""

    # Read piped stdin once: either it is a batch of slash commands or the prompt.
    piped_text = None
    if not sys.stdin.isatty():
        piped_text = sys.stdin.read()
    if piped_text is not None and piped_text.strip().startswith("/"):
        from .tui.commands import run_headless_slash

        return run_headless_slash(project_paths(), piped_text.splitlines())

    # Check if we're in an initialized CLK project
    paths = project_paths()
    if is_initialized(paths) and (paths.root / ".clk").exists():
        # Resume existing project - start TUI with no prompt
        print("Resuming existing CLK project...", file=sys.stderr)
        from .tui import run as tui_run
        return tui_run()

    # Piped stdin with no prompt argument: treat it as the prompt.
    if piped_text is not None and piped_text.strip():
        piped = piped_text.strip()
        print("Creating project from piped prompt...", file=sys.stderr)
        ns = argparse.Namespace(
            file=None, name=None, headless=False, separate=False, prompts=[piped]
        )
        return cmd_prompt(ns)

    # No project initialized - open TUI prompt
    print("Opening TUI prompt...", file=sys.stderr)
    from .tui import run as tui_run
    return tui_run()


if __name__ == "__main__":
    sys.exit(main())

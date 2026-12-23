# Quick start

Part of the [CLK documentation](../README.md). Getting CLK running locally, and the lower-level CLI.

## Start here

```bash
uvx --from git+https://github.com/BillJr99/CognitiveLoopKernel clk "a local-first journaling app that summarizes my week"
```

That installs CLK into a throwaway tool environment, makes a project folder from the
prompt, and opens the dashboard. No clone and no install step.

The other ways, and when to use them:

| Way | Command | Use it when |
| --- | --- | --- |
| From GitHub, no install | `uvx --from git+https://github.com/BillJr99/CognitiveLoopKernel clk "..."` | One-off runs and CI |
| Native run script | `./scripts/clk-run.sh "..."` | You have a clone and want a local venv |
| Docker, the default | `./scripts/clk-docker.sh "..."` | You want the isolated container |
| From a clone | `pip install -e ".[api]"` then `clk "..."` | You develop CLK itself |

See the [README quick start](../README.md#quick-start) for what a run does and for the
project layout. Every tutorial ends with a **"You should now see…"** verification step.
If something differs, check the **Troubleshooting** notes inline in the section you
followed.

> **Want chat control?** After the first run, see the
> [Telegram Bot](TELEGRAM.md#telegram-bot) section to drive CLK from your phone with
> live status updates.

## The dashboard

The TUI shows live agent cards (idle / working / done / failed), a status log that
updates in place, and a ``>`` input field. Use it to type follow-ups; each message
dispatches another engineering cycle so the agents react to the new context.

| TUI command | Effect |
| --- | --- |
| free text | first message becomes the idea, then auto-runs casting + `engineering`; later messages append to the conversation and re-cast + re-run |
| `/help` (or F1, or `?` when empty) | open the in-place help overlay with every command listed |
| `/idea <text>` | replace the captured idea |
| `/cast` | force a fresh chief casting pass against the current state |
| `/roles list` | print the current roster (baseline + dynamic) |
| `/roles add NAME "role description"` | add a dynamic role (the chief usually does this for you) |
| `/roles drop NAME` | remove a dynamic role (baseline cannot be removed) |
| `/run [workflow]` | run a single workflow cycle (default `engineering`) |
| `/loop ralph 5` | start a Ralph refinement loop with 5 iterations |
| `/loop autoresearch 3` | start a research loop (ralph agent, research mode) |
| `/provider add\|list\|remove` | edit providers in the config file |
| `/model add\|list\|use` | edit models; `/models` lists them |
| `/mcp add\|list\|remove` | edit MCP servers |
| `/history` | list experiments with score and outcome |
| `/keep [n]` / `/discard [n]` | keep or discard an experiment now |
| `/eval` | score the current state |
| `/rubric` | show or draft `.clk/rubric.md` |
| `/budget` | show or set the budget caps |
| `/pause` / `/resume` | pause or resume after the current cycle |
| `/status` | print a narrative session snapshot |
| `/stop` | request the active loop to stop after the current iteration |
| `/gauntlet on\|off\|quick\|standard\|rigorous` | toggle the gauntlet loop or set its intensity, live |
| `/abort` | stop a running CLI subprocess (use when an agent is genuinely hung) |
| `/install [tool]` | install a missing provider CLI (claude, pi, ollama, …) |
| `/configure [tool]` | (re-)run a tool's first-use config |
| `/github` | inspect the current remote and link instructions for adding one |
| `/undo` | preview the last clk-authored commit; `/undo confirm` reverts it |
| `/doctor [--fix]` | health-check every provider, config and git state |
| `/diag` | bundle the logs, last runs and a redacted config into a tarball for bug reports |
| `/tutorial` | run a short sample idea on the `shell` provider, which costs nothing |
| `/workspaces list\|rename\|switch\|clean` | manage past project folders |
| `/quit` | exit the TUI |

PgUp/PgDn scroll the log pane; Backspace edits the input; Enter sends. The input area
wraps when you type past one row and the status log word-wraps every entry.

### Lower-level CLI

If you would rather drive the harness without the TUI:

```bash
clk "A local-first journaling app that summarizes my week"
clk idea "A local-first journaling app that summarizes my week"
clk plan
clk run
clk loop --max-iterations 10
clk status
clk providers
```

The `shell` provider is the default and always works, so you can exercise the whole
harness with no API keys. Switch providers by editing the config file, with the TUI's
`/provider` command, or:

```bash
clk configure --set default_provider=claude
```

### Overnight runs

Run a hands-off loop inside CLK's Docker container:

```bash
clk overnight "ship the nightly improvements" \
  --max-iterations 20 --max-tokens 200000 --max-hours 8 \
  [--resume BRANCH]
```

Outside CLK's container, `clk overnight` starts the container in the background and
returns with the container PID and log path; it does not hold the terminal open.
Add `--worktree` to check out `overnight/<run_name>`, or the branch given with
`--resume`, in `.clk/state/crew/overnight-<run_name>/wt`. The worker keeps the
original checkout on its current branch. Use distinct run names for parallel runs.
They share the project's CLK state and count toward `crew.max_parallel`. CLK still
rejects `--push`. Inside the container, the loop runs in the foreground. Pass
`--i-know-this-is-unsandboxed` (or set `CLK_OVERNIGHT_UNSANDBOXED=1`) only when you
explicitly want to bypass the container guard.

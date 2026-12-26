# Cognitive Loop Kernel (CLK)

Local-only multi-agent development harness. You describe an idea; CLK casts a team of
agents, they build it on a branch, and a gate reviews the work before it lands on `main`.
Every change is committed. Nothing leaves your machine.

> **Experimental software - use at your own risk.**
> CLK is a research prototype. It is not intended for, and has not been evaluated or
> deemed suitable for, any particular purpose, production use, or critical workload.
> No warranty is provided, express or implied. By using this software you accept all
> associated risks.
>
> Contributions, bug reports, and ideas are welcome. Open an issue or a pull request.

## Quick start

```bash
uvx --from git+https://github.com/BillJr99/CognitiveLoopKernel clk "a CLI that turns my bank CSVs into a monthly budget report"
```

That one command installs CLK into a throwaway tool environment, makes a short folder
name from the prompt, creates the folder, runs `git init`, writes the `.clk/` state and a
`.gitignore`, commits the prompt as `PROMPT.md`, and opens the dashboard. Replace the
prompt with your idea.

The same idea, typed into the dashboard:

```bash
clk
```

`clk` resumes the project in the current folder, or opens the prompt screen when the
folder is empty.

### Every way to run CLK

| Way | Command | Use it when |
| --- | --- | --- |
| From GitHub, no install | `uvx --from git+https://github.com/BillJr99/CognitiveLoopKernel clk "..."` | One-off runs and CI |
| Native run script | `./scripts/clk-run.sh "..."` | You have a clone and want a local venv |
| Docker, the default | `./scripts/clk-docker.sh "..."` | You want the isolated container |
| From a clone | `pip install -e ".[api]"` then `clk "..."` | You develop CLK itself |

`scripts/clk-run.sh` creates or reuses `.venv` in the checkout and runs `clk` from it. It
prints a warning unless you pass `--yolo`, because a native run keeps each provider's
permission prompts. `scripts/clk-docker.sh` builds an image with CLK, git, herdr, tmux
and the provider CLIs your config names, then runs CLK as your user with only the project
folder mounted read-write at `/work`, plus a read-only `~/.config/clk` and `.mcp.json`.
Keys are passed by variable name only, so no value is written to a command line or a file.
Inside the container every worker runs with permissions skipped; the container is the
safety boundary. Without Docker, CLK runs locally and prints a warning.

### Create a project

```bash
clk "a local-first journaling app"      # one prompt
clk "p1" "p2"                            # several goals in one project
clk -f spec.md                           # prompts from a file
cat spec.md | clk                        # prompts from stdin
clk --name budget "..."                  # fix the folder name
clk --separate "p1" "p2"                 # one folder per prompt
```

`clk --headless "..."` creates the project and exits without the dashboard.
`clk --headless --json "..."` prints one JSON object per startup event on stdout, for
example `{"event": "project_created", "project": "budget"}`. The `project` field is the
real folder name, including any suffix added to avoid an existing folder. Diagnostics go
to stderr. Headless startup does not run a mission.

### Run a mission

```bash
clk run --workflow engineering          # a mission with the engineering workflow
clk run --once                           # a single workflow pass
clk mission "..."                        # an autonomous mission from one objective
clk auto "..."                           # alias of mission
clk tui                                  # the dashboard, with an optional prompt
```

See [workflow configuration](docs/CONFIGURATION.md) for custom workflows.

## Configuration

CLK reads one YAML file. It looks in `./.clk/config.yaml` first, then
`~/.config/clk/config.yaml` (or the file named by `$CLK_CONFIG`). Project values override
user values. The file holds only environment variable *names* for keys; CLK refuses to
load a file with a literal key in it.

```yaml
default_model: claude/sonnet
providers:
  anthropic: { type: anthropic, api_key_env: ANTHROPIC_API_KEY }
  openrouter: { type: openai-compatible, base_url: https://openrouter.ai/api/v1,
                api_key_env: OPENROUTER_API_KEY }
  claude:     { type: cli, command: claude }
  local:      { type: ollama, base_url: http://localhost:11434 }
models:
  claude/sonnet: { provider: claude }
  cheap:         { provider: openrouter, id: openrouter/free }
budget: { max_usd: 5, max_iterations: 30, max_hours: 8 }
```

On first run with no config, CLK writes a commented starter file at
`~/.config/clk/config.yaml`. It then picks the first provider that works, in this order:
a logged-in `claude`, `codex` or `gemini` CLI on `PATH`; an API key in a known variable
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`); a local
Ollama. If none works, it stops and says what to set. It never asks you to paste a key and
never stores one.

The older `.env` file and the `CLK_*` variables still work. `.env.example` lists every
knob by name. The old entry points stay for one release: `kickoff.sh` and `clk kickoff`
are thin aliases that print a deprecation notice.

## Slash commands

The dashboard and the headless stdin both take slash commands. Type `/help` in the TUI.

| Command | What it does |
| --- | --- |
| `/provider add\|list\|remove` | Edit providers in the config file |
| `/model add\|list\|use` | Edit models; `/models` is shorthand for `/model list` |
| `/mcp add\|list\|remove` | Edit MCP servers |
| `/board [id]` | Show the kanban columns, or one card's evidence |
| `/prompts` | Show the queued prompts and the run order |
| `/prompt add \|drop \|priority` | Add, drop or reprioritize one prompt |
| `/history` | List experiments with score and outcome |
| `/keep [n]` | Keep an experiment now (merges to `main`) |
| `/discard [n]` | Discard an experiment now |
| `/eval` | Score the current state |
| `/rubric` | Show or draft `.clk/rubric.md` |
| `/budget` | Show or set the budget caps |
| `/pause` `/resume` | Pause or resume after the current cycle |
| `/status` | Show the active run |
| `/stop` | Stop after the current cycle |

The older commands stay: `/abort`, `/undo`, `/doctor`, `/gauntlet`, `/help`, `/install`,
`/configure`, `/loop`, `/watch`, `/web`, `/run`, `/overnight`, `/workspaces`, `/tutorial`.

## Reading order

`clk explain` prints `docs/HOW-IT-WORKS.md`, which names the roles, the board,
the pipeline and every default. `docs/config-reference.md` lists each config key
with its default, and `examples/team.yml` is a starting team configuration with
placeholder providers only.

## Team mode is off until you ask for it

Team mode (several providers taking cards from the board) starts only when a project sets
`team.enabled: true` in `.clk/config/clk.config.json`, or passes the matching flag. It is off by
default because a real run on two providers has not been proven yet; a project that never mentions
a team keeps single-provider behaviour. `examples/team.yml` shows the block.

## Team rules and the safety hook

`.clk/rules/AGENTS.md` holds the rule book for every worker: terse replies between
agents, smallest-change coding with tests still required. Each worktree gets symlinks to
it under the names its CLI reads (`CLAUDE.md`, `GEMINI.md`, `AGENTS.md`). A name the
project already owns is left alone, and those links are written into that worktree's
`info/exclude` so they never reach a commit.

### What the hook sees

The permission policy judges **only the command line this program runs itself**: a provider
launch, a worker start in any multiplexer, a gate, a merge or rebase, and a card command. It
reads argv, never a prompt. The program and its flags are the launch; the prompt argument and
standard input are data, so a prompt that says "sudo is not allowed here", "Set MAX_TOKEN=100"
or "read the .env file" runs normally.

What it does:

- Reading a credential path (`.ssh`, `.aws`, `.gnupg`, `.netrc`, `.config/gh`, `.env`) or
  writing a credential assignment such as `API_KEY=value` is refused outright. A value that is
  only digits, such as `MAX_TOKEN=100`, is not treated as a secret.
- A destructive command stops and asks. Programs are read by basename with environment
  assignments, wrappers (`env`, `command`, `nohup`, `time`, `timeout`, `nice`, `ionice`,
  `stdbuf`, `setsid`, each with its own options) and git's own `-c`/`-C`/`--git-dir` stripped
  first, so a configured push is still seen as the push it runs. A newline separates commands,
  so `echo a<newline>rm -rf x` is read as two.
- A download piped into a shell or interpreter, `dd ... of=/dev/...`, `mkfs*`, a recursive
  `chmod`/`chown` on `/` or the home folder, and any `git -c alias.*` invocation also ask.
- Shell syntax this module cannot resolve with confidence also asks: command substitution,
  backticks, a subshell, `eval`, `source`, dotting a file, `xargs`, `find -exec` or `-delete`,
  and an interpreter reading code from `-c`.
- At a terminal, an ask really asks and defaults to no. Without a terminal, an ask refuses.
- A plain file delete moves to `.clk/recycle/` and appends a provenance line naming what moved
  where.

What it does not see: commands an agent CLI runs by itself. Those are limited by that CLI's own
permission settings and by the container, not by this hook. For unattended work, run the team
inside the container.

The hook defaults to ON for native runs and OFF inside the container; `clk --no-hook` turns it
off for one invocation and `team.hook: false` in `.clk/config/clk.config.json` sets the project
default.
## MCP

CLK reads a standard `mcpServers` block, the shape Claude Code's `.mcp.json` uses:

```json
{ "mcpServers": {
    "fs":   { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."] },
    "docs": { "type": "http", "url": "https://example.com/mcp" } } }
```

It looks for `.mcp.json` in the project, then an `mcp:` key in the config file. For API
providers CLK starts the servers and lists their tools to the model; for CLI providers with
their own MCP support it passes the same file through. Add a server with `/mcp add`.

## Experiments and branches

`main` always holds the best result so far. Each experiment runs on `exp/<n>-<slug>` in a
worktree under `.clk/worktrees/`, so a crash cannot damage `main`.

- Keep: merge into `main`, tag `keep/<n>`, record the score.
- Discard: leave the branch, tag `discard/<n>`, record the score and reason.
- CLK never deletes branches.

An experiment is kept when it beats `main` by the margin, `0.02` by default. `/keep` and
`/discard` override the rule while the dashboard runs. `/history` lists every experiment
with its score and outcome.

## Scoring and the rubric

Each experiment ends with a score from 0 to 1, in three layers:

- Gate: the `Evaluator` checks (tests, build). A failure scores 0.
- Metric: a command in `.clk/eval.yaml` that prints one number.
- Rubric: `.clk/rubric.md`, drafted from the prompt on the first run and editable.

The improvement step reads `.clk/runs/log.jsonl` (what was tried, the score, why it won or
lost) so it does not repeat failed ideas.

The gate names each test, and a test that passed on `main` and now fails, is skipped or is
missing discards the run, whatever the metric or rubric says, and even when `--main-score`
is set. Remove a test on purpose by listing it in `.clk/allowed-test-removals.json` as
`{"id": ..., "reason": ...}`; that file is read only from `main`, and a used entry is
named in the run record. After a keep, main takes the kept run's tests, so the next round
is compared against them.

A kept result also leaves a receipt in `.clk/runs/receipts.jsonl`: who produced it, who
verified it (the gate command, or the critic/qa agent), the kind and strength, the
verdict and the time. The gate command is a strong receipt; a verifier's explicit PASS
or FAIL at the start of a line is a weak one, and a verifier that returns no explicit
verdict leaves no model receipt, so an outage does not throw away a good result. A receipt where the producer
equals the verifier does not count, a FAIL blocks a keep, passes do not outvote, and a
receipt for a commit outside HEAD's history does not count.

A kept result can also be checked by a separate agent that writes one test script. This is
off by default (`checker.enabled` in `clk.config.json`), because it costs a model call per
keep. When on, the checker sees only the requirement and where the result is, never the
producer's text, reasoning or score. Its script runs through `orchestration/sandbox.py`
only behind a throwaway container: no network, the worktree mounted read-only, a
writable scratch dir and a short allow-list environment (PATH, HOME, LANG; never
provider keys). Running directly is not a boundary, even inside CLK's own
container: the script would share user, network and /proc with CLK and could read
the provider keys from `/proc/<pid>/environ`. With no container the checker is
insufficient and the script does not run. A FAIL blocks the keep before the
commit; a crash, a timeout or no explicit PASS or FAIL is insufficient, so it
leaves no receipt and never blocks.

## Budgets

Budget caps are on by default: dollars, iterations, hours and tokens. A hard stop halts the
run when a cap is reached, and the state resumes on the next `clk`. Set them with `/budget`
or in the config file.

## Resume

Running `clk` in a project folder continues the last run from `.clk/state/`. A run that was
stopped, or a shell that lost its process, picks up where it left off.

## Headless and JSON

`clk --headless "..."` runs without the dashboard. With `--json` it prints one JSON object
per startup event, for scripts and CI. The headless loop itself is not implemented yet; it
arrives with phase 2.

## CLI reference

Global flags: `--version`, `--no-hook`, `--no-api`, `--gauntlet`, `--no-gauntlet`,
`--gauntlet-preset`, `--gauntlet-rounds`, `--gauntlet-max-dispatches`.

| Subcommand | Flags |
| --- | --- |
| `clk prompt "..."` | `-f`, `--file`, `--name`, `--headless`, `--json`, `--separate` |
| `clk kickoff "..."` | `--setup`, `--restore`, `--list`, `--clean`, `--provider`, `--max-iterations`, `--project-name`, `--no-tui`, `--tui`, `--run-install` |
| `clk init` | `--name` |
| `clk idea "..."` | `--title`, `--tag`, `--no-cast` |
| `clk cast` | `--dry-run` |
| `clk roles list\|add\|remove` | `--name`, `--role`, `--provider` |
| `clk plan` | `--dry-run` |
| `clk run` | `--workflow`, `--once`, `--resume`, `--max-phases`, `--max-cycles`, `--dry-run` |
| `clk mission` (`auto`) | `--resume`, `--max-phases`, `--max-cycles`, `--dry-run` |
| `clk overnight` | `--max-iterations`, `--max-tokens`, `--max-hours`, `--worktree`, `--push`, `--resume`, `--run-name`, `--run-id`, `--i-know-this-is-unsandboxed` |
| `clk loop` | `--mode`, `--max-iterations`, `--dry-run`, `--margin`, `--metric-command`, `--objective`, `--main-score` |
| `clk watch` | `--once`, `--poll-s`, `--heartbeat-s` |
| `clk web` | `--host`, `--port`, `--build`, `--no-build`, `--no-open` |
| `clk status` | |
| `clk providers` | |
| `clk configure` | `--set`, `--show` |
| `clk board [list\|show\|new\|move\|note\|wait\|block\|close]` | `--json`, `--goal`, `--owner`, `--provider`, `--reason`, `--on`, `--force`, `--sha`, `--gate`, `--reviewer` |
| `clk prompts [add\|drop\|priority\|order]` | `--separate`, `--priority`, `--files`, `--acceptance` |

## Orchestrator

Queue several prompts and run them as goals. In shared mode every prompt uses one
folder named after the first prompt; `--separate` makes one folder and git repo per
prompt under the same base directory. Goals that write a common file are serialized,
and kept experiments merge one at a time while the rest rebase onto each tip.

```
clk prompts                                # queued prompts, highest priority first
clk prompts add "add a greeting" --priority 10 --files src/a.py --acceptance "pytest -q"
clk prompts order                          # the run order, with file overlaps resolved
clk prompts drop <id>
clk prompts priority <id> <n>
```

<longcat_arg_value>
| `clk doctor` | `--fix` |
| `clk diag` | |
| `clk tui` | |

## Optional extras

The Telegram bot, the browser dashboard and the Pi extension stay as they are, behind
optional extras. `pip install -e ".[api]"` adds the REST API, `".[telegram]"` the bot,
`".[mcp]"` the MCP client and `".[dev]"` the test tools. The web UI is built with npm.

## No telemetry

CLK has no telemetry. It does not phone home, and it does not report usage. The only
network calls are the ones your providers and MCP servers make.

## Documentation

| I want to… | Read |
| --- | --- |
| Get running locally (Python) | [docs/QUICKSTART.md](docs/QUICKSTART.md) |
| Use the browser dashboard | [docs/WEBUI.md](docs/WEBUI.md) |
| Run in Docker / from a bare clone | [docs/KICKOFF.md](docs/KICKOFF.md) |
| Drive CLK from code (REST API) | [docs/REST_API.md](docs/REST_API.md) |
| Chat-control from my phone | [docs/TELEGRAM.md](docs/TELEGRAM.md) |
| Live in the terminal UI | [docs/TUI.md](docs/TUI.md) |
| Pick / configure an LLM provider | [docs/PROVIDERS.md](docs/PROVIDERS.md) |
| Tune cost guardrails & knobs | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| Tune or disable the gauntlet loop | [docs/CONFIGURATION.md#gauntlet-loop](docs/CONFIGURATION.md#gauntlet-loop) |
| Understand missions & orchestration | [docs/MISSIONS.md](docs/MISSIONS.md) |
| Run a parallel crew of slices | [docs/CREW.md](docs/CREW.md) |
| Run a hands-off overnight loop | [docs/OVERNIGHT.md](docs/OVERNIGHT.md) |
| Understand the design & layout | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Run the test suites | [docs/TESTING.md](docs/TESTING.md) |
| See what's new in this release | [docs/CHANGELOG.md](docs/CHANGELOG.md) |

## The gauntlet loop

Every agent and sub-agent dispatch runs through the **gauntlet**: the acceptance criteria
are written down *before* the work is judged, an adversarial critic attacks the result
against them, the agent revises, and a final pass verifies. It catches work that looks
finished but quietly dropped a requirement.

On by default at 3 critique rounds, stopping early as soon as a critique finds nothing
material. It never loses work: a broken critic, an empty critique, or a failed revision all
fall back to the best result already in hand.

```bash
clk --no-gauntlet run                  # off (also: GAUNTLET_LOOP=False)
clk run --gauntlet-preset rigorous     # quick=1, standard=3, rigorous=5 rounds
clk run --gauntlet-rounds 2            # exact round cap, ignoring the preset
clk run --gauntlet-max-dispatches 100  # session budget (default 500, 0 = unlimited)
```

Change it live with `/gauntlet off|quick|standard|rigorous` in the TUI, or
`/clk-gauntlet ...` in the Pi extension.

See [Robustness loops](docs/MISSIONS.md#robustness-loops) for the full stack and
[Configuration](docs/CONFIGURATION.md#gauntlet-loop) for every knob.

## Safety

- Failed work is never silently deleted. The Ralph loop reverts with
  `git reset --hard <pre-iter-sha>`; failed agent outputs remain in `.clk/runs/<run_id>/`.
- Operations that touch more than 5 files are logged before execution (warning) and
  refused above 25 (configurable).
- All exceptions are logged with `[location] message` and a full traceback.

## Acknowledgements

The crew fleet (the task registry, task shapes, the watcher, the turn-end
guard, ship modes, the `/ahoy` `/bearings` `/quiet` `/afk` digests, the wedge
alarm and dispatch profiles) is ported from
[firstmate](https://github.com/kunchenguid/firstmate), and the hands-off
overnight loop (the `notes.md` memory, the failure and wait rules,
`end-state.json` and the exit summary) is ported from
[gnhf](https://github.com/kunchenguid/gnhf), both MIT licensed, by Kun Chen.
Their MIT notices are reproduced in [THIRD_PARTY.md](THIRD_PARTY.md).

Recording the result of each test in the gate, comparing the experiment's
tests with main's test by test, keeping a receipt per verified result, and
having a separate checker write a test for a kept result follow ideas from
[omega](https://github.com/future-agi/omega) (Apache-2.0) by Future AGI. No
code was copied.

## License

MIT. See [LICENSE](LICENSE).

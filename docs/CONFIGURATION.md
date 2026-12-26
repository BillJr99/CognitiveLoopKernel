# Configuration

Part of the [CLK documentation](../README.md). Cost guardrails, customization points, and dry-run mode. Provider/`.env` setup lives in [QUICKSTART](QUICKSTART.md), [WEBUI](WEBUI.md), and [KICKOFF](KICKOFF.md).

## Cost guardrails

Title-bar dollar cost is computed from the per-provider table in
`clk_harness/pricing.py`:

| Provider | Default $/1k in | Default $/1k out |
|---|---|---|
| claude (sonnet-4-5)  | $0.003   | $0.015  |
| claude (haiku-latest)| $0.0008  | $0.004  |
| claude (opus-latest) | $0.015   | $0.075  |
| codex (gpt-4o)       | $0.0025  | $0.010  |
| codex (gpt-4o-mini)  | $0.00015 | $0.0006 |
| codex (o1)           | $0.015   | $0.060  |
| gemini (1.5-pro)     | $0.00125 | $0.005  |
| gemini (1.5-flash)   | $0.000075| $0.0003 |
| pi                   | $0.003   | $0.015  (blended default; override per route) |
| ollama / shell       | $0.00    | $0.00   |

**Override per project** by adding to `.clk/config/providers.json`:

```jsonc
"providers": {
  "pi": {
    "type": "pi",
    "pricing": { "input_per_1k": 0.002, "output_per_1k": 0.008 }
  }
}
```

Or per model:

```jsonc
"pricing_by_model": { "openrouter/free": { "input_per_1k": 0.0, "output_per_1k": 0.0 } }
```

`/status` prints the per-provider breakdown so you can see which
provider is eating the budget. Updated lazily from the same numbers
the title bar shows.

### Robustness-loop multipliers

The robustness loops (see **Robustness loops**) trade tokens for
quality. Use this table to pick a regime:

| Knob                                   | Worst-case multiplier per affected dispatch                              | Recommended starting point |
|----------------------------------------|--------------------------------------------------------------------------|----------------------------|
| `robustness.auto_consensus`            | `off` → ×1; `on_careful` → ×(N+1) on careful stages only; `always` → ×(N+1) on every dispatch (where N = `consensus.max_samples`, default 6) | `on_careful` (default)     |
| `robustness.auto_refine`               | `off` → ×1; `careful_only` → ×(1 + 1 worker revision + 1 critic) on careful stages; `all` → that on every producing stage | `all` (default - every producing stage refines) |
| `robustness.max_quality_retries`       | At most this many extra dispatches when a response fails the quality check; 0 disables | 4 (default)                |
| `robustness.refine_max_rounds`         | Cap on critic↔worker round-trips inside a refine loop                    | 10 (default)               |
| `robustness.debate`                    | `off` → ×1; `careful_only` → an adversarial panel (one critic per lens) on careful stages; `all` → on every producing stage | `careful_only` (default)   |
| `robustness.debate_lenses`             | Adversarial lenses (one parallel critic each) - more lenses = more critic dispatches per round | `[correctness, security, simplicity]` |
| `robustness.debate_max_rounds`         | Cap on debate rounds (panel critique + worker revision) per stage        | 2 (default)                |
| `robustness.max_qa_depth`              | Cap on inter-agent Q&A chain depth (each peer answer can ask one peer)   | 3 (default)                |
| `robustness.max_delegate_depth`        | Cap on DELEGATE sub-agent nesting; 1 = a worker may spawn one isolated child, but that child cannot itself delegate (each level can add a bounded child dispatch) | 1 (default)                |
| `robustness.plateau_window`            | How many no-improvement Ralph/autoresearch iterations before escalation  | 3 (default)                |
| `robustness.plateau_action`            | `off` disables adaptive loop termination entirely                        | `escalate_then_reframe`    |
| `gauntlet.enabled` / `gauntlet.preset` | `false` → ×1; `true` → ~×2 extra dispatches on a clean pass (critique + verification), up to ~×(2·rounds + 2) when the critic keeps asking for revisions. Rounds: `quick`=1, `standard`=3, `rigorous`=5 | `true`, `standard` (default) |
| `checker.enabled`                  | `false` → ×1; `true` → one extra checker dispatch per kept result          | `false` (default) |

Cost-minimal regime (closest to legacy CLK behavior, no extra tokens):

```jsonc
"robustness": {
  "auto_consensus": "off",
  "auto_refine": "off",
  "max_quality_retries": 0,
  "plateau_action": "off"
},
"gauntlet": { "enabled": false }
```

Or, without editing any file: `clk --no-gauntlet <cmd>`, `GAUNTLET_LOOP=False`,
or `/gauntlet off` in the TUI.

Cost-maximal "lean into the loop" regime (every dispatch fans out,
critic gates every careful stage, plateau detection on, Q&A protocol
fully open):

```jsonc
"robustness": {
  "auto_consensus": "always",
  "auto_refine": "all",
  "max_quality_retries": 3,
  "refine_max_rounds": 4,
  "plateau_action": "escalate_then_reframe"
},
"gauntlet": { "enabled": true, "preset": "rigorous", "supersede_auto_refine": false }
```

## Gauntlet loop

The gauntlet (layer 12 - see **Robustness loops**) wraps every agent and
sub-agent dispatch: acceptance criteria are written down before the work is
judged, a critic attacks the result against them, the agent revises, and a
final pass verifies. It is **on by default**.

| Knob                             | Meaning                                                                                          | Default      |
|----------------------------------|--------------------------------------------------------------------------------------------------|--------------|
| `gauntlet.enabled`               | Master switch. `false` restores the pre-gauntlet dispatch path exactly.                            | `true`       |
| `gauntlet.preset`                | Round cap and critique lenses: `quick` (1) \| `standard` (3) \| `rigorous` (5).                    | `standard`   |
| `gauntlet.max_rounds`            | Critique/revision rounds per dispatch, overriding the preset. `0` = derive from the preset, so this resolves to 3. | `0` (→ 3)    |
| `gauntlet.max_dispatches`        | Total gauntlet dispatches for the whole session. The round cap bounds one dispatch and resets on the next, so only this bounds a long run. `0` = unlimited. | `500`        |
| `gauntlet.scope`                 | Which dispatches are wrapped: `all` \| `careful_only` \| `producing_only`.                         | `all`        |
| `gauntlet.exclude_agents`        | Agents the gauntlet skips - the critic must not be put through its own gauntlet.                  | `["critic"]` |
| `gauntlet.critic`                | Role used to critique and verify. Falls back to `critic`, then `qa`, then a self-audit.           | `critic`     |
| `gauntlet.answer_key`            | Spend one dispatch deriving criteria when the worker emitted no `ANSWER_KEY` block.               | `true`       |
| `gauntlet.final_verification`    | Run the closing verification pass (plus one bounded repair).                                      | `true`       |
| `gauntlet.accept_threshold`      | Score at or above which a critic's `accept` verdict is believed.                                  | `0.8`        |
| `gauntlet.supersede_auto_refine` | Retire the `auto_refine` critic pass while the gauntlet runs, so work is not critiqued twice.     | `true`       |
| `gauntlet.focus`                 | Extra critique lenses layered on the preset's.                                                    | `[]`         |

Every knob has a `CLK_GAUNTLET_*` environment variable (see `.env.example`);
`GAUNTLET_LOOP` and `CLK_ROBUSTNESS_GAUNTLET` both map to
`gauntlet.enabled`, with `GAUNTLET_LOOP` winning when both are set.

**Turning it off**, in precedence order:

```bash
clk --no-gauntlet run          # or: clk run --no-gauntlet
GAUNTLET_LOOP=False clk run    # or: CLK_ROBUSTNESS_GAUNTLET=off
/gauntlet off                  # TUI, at runtime
/clk-gauntlet off              # Pi extension, at runtime
```

**Retuning it** without editing config:

```bash
clk run --gauntlet-preset rigorous     # 5 rounds instead of 3
clk run --gauntlet-rounds 2            # exact round cap, ignoring the preset
clk run --gauntlet-max-dispatches 100  # tighter session budget (0 = unlimited)
```

`/gauntlet quick|standard|rigorous` (TUI) and `/clk-gauntlet <preset>`
(Pi) change the intensity mid-session; `kickoff.sh --setup` asks about both
when you run the wizard.
## Checker (separate test writer)

`checker.enabled` (default `false`) adds a separate agent that writes one
test script for a kept result. It costs a model call per keep, so it is off
unless you turn it on.

| Knob              | Meaning                                                       | Default |
|-------------------|---------------------------------------------------------------|--------|
| `checker.enabled` | Dispatch a separate checker for each keep.                    | `false` |
| `checker.timeout` | Seconds the checker script may run before it is insufficient. | `120`   |

The checker sees only the requirement and where the result is, never the
producer's text, reasoning or score. Its script runs through
`orchestration/sandbox.py` only behind a throwaway container: no network, the
worktree mounted read-only, a writable scratch dir and a short allow-list
environment. Running directly is not a boundary, even inside CLK's own
container, because the script would share user, network and /proc with CLK.
With no container the checker is insufficient and the script does not run. A
FAIL blocks the keep before the commit. A crash, a timeout or no explicit PASS
or FAIL is insufficient and leaves no receipt.

## Crew dispatch profiles

Each crew task runs through a named profile: which provider and model, which
launcher, which backend, and how long to wait. `crew.routing` maps a task kind
(`ship`, `scout`, `review`, `docs`, `overnight`, `default`) to a profile; an
explicit override wins, then the routed profile, then `default`, then built-ins.
An `agents.json` per-agent provider pin still wins over the profile. Unknown
profile names warn and fall back to `default`.

| Knob                 | Meaning                                                                                           | Default                          |
|----------------------|---------------------------------------------------------------------------------------------------|----------------------------------|
| `crew.profiles`      | Maps a profile name to `{provider, model, launcher, backend, timeout_s}`.                         | `{default: {launcher: pi}}`      |
| `crew.routing`       | Maps a task kind to a profile name.                                                               | `{}`                             |

```json
{ "crew": {
    "profiles": { "default": {"launcher": "pi"}, "fast": {"launcher": "tmux", "provider": "codex"} },
    "routing": { "ship": "fast" }
} }
```

## Crew ship modes

Finished crew work stays on the machine (`local-only`) or pushes a branch
and opens a PR (`direct-pr`), per project with a per-task override. The
read-only `scout` shape always stays local.

| Knob                  | Meaning                                                                                          | Default        |
|-----------------------|--------------------------------------------------------------------------------------------------|----------------|
| `crew.ship_mode`      | `local-only` \\| `direct-pr`, plus `+modifiers` and `key=value` pairs (`direct-pr+yolo branch=feat/ pr=manual`). A task whose mode is the `local-only` default defers to this; any other task mode wins. | `local-only`   |
| `crew.yolo`           | Merge without asking. A present key overrides the `ship_mode` string; a modifier named in the task string overrides both. Absent unless the project sets it. | `false` |
| `crew.branch_prefix`  | Branch prefix for pushed work (same rule: a present key beats the string, the task string beats both). | `clk/`  |
| `crew.pr_manual`      | The crewmate writes the PR title and body itself (same rule).                                     | `false` |

Set it per project in `clk.config.json`:

```json
{ "crew": { "ship_mode": "direct-pr+yolo", "branch_prefix": "clk/" } }
```

In `direct-pr` mode a finished slice is pushed (`git push -u origin <branch>`)
and a PR is opened with `gh pr create`. The title and body come from the task,
or from `PR_TITLE.md` and `PR_BODY.md` in the task folder when `pr=manual`. The
PR url is recorded as `pr_url` in the task's `meta.json`, and the status log
gets `PR_OPENED` (or `PR_DEGRADED` when it falls back). Only a missing
`gh` binary or an absent `origin` permits a local merge. A rejected push or
failed PR creation stops the operation and records the failure.

The watcher retries incomplete views and checks open PRs until it sees a
merge or closure. A replacement PR keeps its own status and worktree.
The watcher reports a manual PR once and continues checking for closure. Without
`+yolo`, you merge the PR yourself. With `+yolo`, the runner and watcher
read `state,mergeStateStatus,headRefOid` together. For an open, clean PR,
`gh pr merge --merge --match-head-commit` pins the merge to that commit.
If the head changes, the watcher checks again before another attempt.
A successful cancellation prevents a pending poll from merging the PR.
A queued merge stays pending until the recorded PR reports `MERGED`.
When you cancel a task with a recorded PR, the crew checks GitHub even if
the task predates merge tracking. It removes a queued PR or disables
auto-merge, then checks GitHub again. Cancellation succeeds if the PR
closed without merging or is open with neither option active. If GitHub
already merged the PR, the task becomes `PR_MERGED`. If the crew cannot
verify the result, the console warns that GitHub may still merge the PR.

The crew records each merge attempt before sending it. A failed reply
leaves that record in place. For ten seconds an empty queue can mean the
request is still in flight. The console tells you how long to wait before
you cancel again. The crew also waits before retrying an idle PR and
verifies its head first. A missing, invalid or future timestamp does not
extend the wait.

The crew records the PR URL even if its host differs from the repository's
origin, for example when you use an SSH alias. In that case the error
includes the URL so you can inspect or close the PR. A retry reuses the
recorded URL without pushing or creating another PR. The hosts must match
before the crew can request a merge or withdraw it.
It sends queue and auto-merge requests to that same host, including on
GitHub Enterprise.

You can cancel during local checks or conflict repair. Once serial fallback
starts, the engineer works on the main tree and the console refuses cancellation.
The runner holds a file lock until the callback finishes. A second runner
that finds the lock busy returns `running` without repeating the callback.
If the process
exits early, the next watcher startup marks the interrupted task as failed.
You can cancel that task or retry after inspecting the main tree for partial
edits. A second watcher leaves a running callback alone.
After a verified merge, the watcher removes the clean worktree and
archives the branch so another plan can reuse the slice ID.

## Prompt startup

Set `CLK_PROVIDER` to choose a provider explicitly. Otherwise CLK checks
Claude, Codex and Gemini on PATH, then configured API variables, then local
Ollama. When an API fallback exists, CLK checks Claude and Codex login
status and checks whether Gemini can print its version. Each check has
three seconds. A failed check skips that candidate. CLK skips Claude
when its status reports only API key authentication. A version check cannot
confirm a Gemini login. CLK makes no model request during these checks.

For an API fallback, the project records the variable name in
`api_key_env` and uses API mode. The generated Git rules ignore local
environment files and allow `.env.example`. Files already committed stay
tracked.

Saving YAML keeps the supplied mapping order and places section and inline
comments above their keys. A quoted value that contains `#` stays a value, not a comment.
If the YAML scanner cannot read the old file, saving replaces it with the
validated settings and drops the old comments.

## Customization

- Edit prompts in `.clk/prompts/` to change agent behavior.
- Edit `.clk/config/agents.json` to bind specific agents to specific
  providers (e.g. `engineer` -> `claude`, `researcher` -> `ollama`).
- Edit `.clk/config/workflows/*.yaml` to add new stages or new
  workflows. Use `clk run --workflow NAME` to start a mission whose initial
  plan has one phase running `NAME.yaml`. The usual mission checks and
  retries still apply. Use `clk run --once --workflow NAME` for a single pass.
  Give the bare name, with no extension or folder. An unknown name
  exits with status 2 and `workflow not found`. Use `clk run --resume` on its
  own to continue a saved plan. Combining it with `--workflow` exits with status 2.
- `clk configure --set key=value` updates `.clk/config/clk.config.json`.
## Dry-run mode

Every loop and workflow command accepts `--dry-run`. Providers honor it
and skip side effects. Use it to preview prompt rendering and stage
ordering without writing files or committing.

## Overnight force-stop

On a second `SIGINT`, or on a `force` marker in the run's `STOP` file (the REST stop endpoint's `force` flag), overnight mode force-stops tracked provider process groups by numeric session/group ID. A monitor thread watches the file during the run, so a blocked provider is killed at once rather than after its iteration. Once a provider leader has exited and been reaped, theoretical PID wraparound reuse of that ID after the group empties is an accepted limitation.

## Overnight container

Overnight (hands-off) mode may only run live inside CLK's Docker container
(`clk_harness/orchestration/sandbox.py`). When `clk overnight` starts outside
it, `clk_harness/orchestration/sandbox_launcher.py` re-executes the same
command inside the CLK image through one injectable docker runner, in the
background (`launch_background`), so the CLI, REST route and TUI return
promptly while the container runs. The launcher prints the exact command
(env names only) and the log path before starting it. `--worktree` runs
in an isolated checkout. `--push` is rejected with exit code 2 until it is implemented.

Defaults in `.clk/config/clk.config.json`:

```jsonc
"overnight": {
  "container": {
    "image": "clk",          // the CLK image to re-execute into
    "memory": "4g",         // --memory
    "cpus": 2,               // --cpus
    "pids": 512,             // --pids-limit
    "env_names": [],        // provider variables passed by NAME only
    "allow_hosts": null,     // optional network allowlist (null = bridge)
    "network": "clk-overnight"
  }
}
```

### Threat model

The container is a sandbox for a runaway loop, not a boundary against a
hostile agent. The launcher mounts only the target worktree read-write at
`/work`; it never mounts the host home directory or `/var/run/docker.sock`,
so the run cannot read the host's files or start nested containers. It runs
as the non-root `clk` user with `--cap-drop ALL`,
`--security-opt no-new-privileges`, `--pids-limit`, `--memory` and `--cpus`,
and always passes `--rm`. Provider variables are passed by name only
(`--env NAME`); their values stay in the host environment and never appear
on the command line or in logs. The worktree is a dedicated git worktree, so
a run cannot dirty the main checkout.

### Network allowlist

By default the container uses the normal bridge network, which can reach
everything the host can. That is the documented default and it carries a
warning: an unrestricted overnight run can make network calls. Set
`overnight.container.allow_hosts` to a list of hosts to run with a
user-defined network instead:

```bash
docker network create --internal clk-overnight
docker network connect bridge clk-overnight   # only with a forwarding proxy
```

The launcher then passes `--network clk-overnight` (or
`overnight.container.network`). With `--internal` the network has no route off
the host; a forwarding proxy or a relay container is the documented way to
allow specific hosts, and the allowlist is enforced by that proxy, not by
Docker itself. Until the proxy is in place, treat an allowlisted run as
network-isolated, not as a host allowlist.

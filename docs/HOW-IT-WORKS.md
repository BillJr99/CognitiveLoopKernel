# How clk works

This is the page to read first. It names the roles, the board, the pipeline and
every default, so a new worker can start without guessing.

## Roles

| Role | What it does |
| --- | --- |
| Coordinator | Plans prompts into goals, picks a provider for each card, and merges kept work. One writer for each branch. |
| Worker | Takes one card at a time, writes the smallest change that solves it, and replies with its commit sha. |
| Reviewer | Reads another provider's work against the rubric and says accepted or changes needed. Never the author's own provider. |
| Gate | Runs the acceptance checks and records their output; the log decides pass or fail, not a model. |

A single machine may play all four. Team mode starts when two or more providers
can take the work; otherwise one worker does everything in order.

## The board

One card per slice. Cards live in `.clk/board/cards/<id>.json` and every write is
committed to its own `refs/clk/board` ref, so the board keeps a history and never
mixes with code commits.

Columns are `backlog`, `doing`, `waiting`, `blocked` and `done`. `waiting` takes
only other card ids. A move past a worker's WIP limit is refused unless forced;
the limits come from `team.wip_per_worker` (default 1) and `team.max_workers`
(default 4).

A card reaches `done` only with a commit that exists, a gate log that shows a
pass, and a review from a provider other than the author's. The command:

```
clk board list                 # cards grouped by column
clk board show <id>
clk board new <id> "title" --goal <goal>
clk board move <id> doing --owner w1 --provider local
clk board wait <id> <other-id>...
clk board block <id> "reason"
clk board close <id> --sha <sha> --gate gate.log --reviewer <provider>
```

A goal groups the slices that deliver one prompt. A goal is done when all of its
slices are done.

## The pipeline

```mermaid
flowchart LR
  prompt[prompt] --> plan[plan into cards]
  plan --> assign[assign provider]
  assign --> brief[write brief]
  brief --> work[worker runs the card]
  work --> gate[run acceptance checks]
  gate --> review[cross-provider review]
  review -->|accepted| merge[merge one at a time]
  review -->|changes needed| work
```

Each step is decided by a script or a file, never by a typed verdict. The score
and the gate outcome are read back from logs, so a worker cannot claim a pass it
did not earn. Kept experiments merge one at a time while the rest rebase onto
each new tip.

Provider choice follows `routing.code` (cheapest capable) and `routing.plan`
(strongest). A provider at or above `routing.hold_at` (default 0.95) of its
allowance takes no new work until it drops.

## Workers

Three multiplexers, chosen by `team.backend`:

| Backend | What it needs | Notes |
| --- | --- | --- |
| `herdr` | An installed terminal-agent CLI | First choice under `auto`. |
| `tmux` | `tmux` on this machine | One window per worker. |
| `headless` | Nothing | A detached subprocess with a log file; always available. |

Every worker command goes through one guard before it starts: the program and
flags are judged, the prompt argument is data. A refused command never runs.
Standard input and the prompt text are never inspected.

## Defaults

| Area | Default |
| --- | --- |
| Provider | `shell` |
| Max workers | `4` |
| WIP per worker | `1` |
| Idle nudge | `30` minutes |
| Handoff at | `90` percent context |
| Hold threshold | `0.95` of an allowance |
| Scale-up | off (`team.scale.enabled`) |
| Safety hook | on natively, off in the container |

## Housekeeping

`.clk/recycle/` holds files a plain delete removed. Every entry appends a line to
`.clk/recycle/PROVENANCE.log` naming what moved where. Finished worktrees are
retired into the same folder, and a worktree whose owner still has open work is
never touched.

`.clk/handoff.json` records the open cards, outstanding work and watchers when
the context reaches `team.handoff_at_context`. A new session reads it first.

## Where to go next

- `docs/config-reference.md` for every config key and its default.
- `examples/team.yml` for a starting team config.

# Crew fleet

Part of the [CLK documentation](../README.md). Parallel slice dispatch, the
durable task registry, the watcher, and the operator digests.

## What the crew does

The chief's plan phase may write a plan to `.clk/state/crew/plan.json`. The
crew layer reads it, proves the slices are safe to run in parallel, runs them
in their own worktrees, and merges each finished slice back in order. A plan
that is not safely parallel is left to the ordinary single loop, exactly as
before.

```json
{ "slices": [
  { "id": "alpha", "objective": "Ship the parser", "files": ["src/parse.py"] },
  { "id": "beta", "objective": "Ship the renderer", "files": ["src/render.py"] }
] }
```

## Split check

`split_check(plan, root)` returns `crew` only when every rule below holds, and
`single` otherwise:

- at least two slices;
- unique, non-empty string ids;
- no `depends_on` (the crew runs independent slices, not a dependency graph);
- non-empty string `files`, and the file sets are pairwise disjoint.

The disjoint-file rule is what makes parallel work safe: two slices never
write the same path, so the ordered merge cannot conflict on a shared file.
A malformed plan (slices not a list of objects, missing or repeated ids) also
falls back to `single` rather than raising mid-mission.

## Running the slices

`CrewRunner.run(plan)`:

1. Creates one crew task per slice with `shape="ship"`, `mode="local-only"`
   and `profile="default"`.
2. Gives each task its own worktree at `.clk/state/crew/<id>/wt` on branch
   `clk/<id>` and clears any stale `DONE` marker.
3. Launches up to `crew.max_parallel` tasks at once through a launcher (pi via
   tmux, or the headless fallback) or a backend.
4. Merges each finished slice back in slice order with a structured
   `[crew]` commit. A merge conflict sends one repair dispatch, then falls
   back to running that slice serially on the merged tree.

`maybe_run()` is the entry point the mission uses. It returns `None` when the
crew is disabled, when `auto_split` is off, when no plan exists, or when the
split check returns `single`. Only then does the normal workflow run.

Each finished task writes a `DONE` marker in `.clk/state/crew/<id>/`. The
runner's result list carries one entry per slice: `merged`, `failed`,
`timeout`, `cancelled`, `pr-open` or `pr-waiting` for a direct-PR slice,
`running` when the serial fallback is still in flight, or the serial
fallback's own return value.

## Task shapes

- `ship` keeps full actions (write, edit, run) and is the default.
- `scout` is read-only: its prompt forbids mutating `ACTION` blocks, and its
  text answer is saved to `report.md` with a Decisions inventory section.
- `overnight` is the shape a hands-off run registers (see
  [OVERNIGHT.md](OVERNIGHT.md)).

## Watcher

`clk watch` runs the zero-token watcher until interrupted (or one tick with
`--once`). It polls the registry, classifies each task as running, done, dead
or stale, and emits wakes that the chat and TUI drain. It never runs a model.

| Knob               | Meaning                                              | Default |
|--------------------|------------------------------------------------------|---------|
| `crew.poll_s`      | Seconds between polls.                               | `5`     |
| `crew.heartbeat_s` | Heartbeat backstop and stale gap in seconds.         | `60`    |
| `crew.stale_s`     | A task with no heartbeat this long is stale.         | `heartbeat_s` |

`--poll-s` and `--heartbeat-s` override the config for one run.

## Operator digests

Four TUI slash commands fold the registry for the operator:

- `/bearings` shows Fleet, Needs you, Recently done, and Next.
- `/ahoy` recaps the activity stream since the operator's last real message
  and appends the open decisions ordered by impact.
- `/quiet` suppresses routine wakes from the chat.
- `/afk` routes escalations to the log and Telegram and lets the watcher
  auto-ack benign events.

The same logic backs the REST `bearings` and `ahoy` endpoints. Everything here
is pure file reads plus one small `mode.json` write: no processes, no network,
no model calls, no git.

## Turn-end guard

A mission loop, the chief supervise loop or a TUI worker may not stop while
crew or overnight tasks are still in flight and no healthy watcher exists to
drain their wakes. `should_block_stop` reports whether the stop must be
blocked; `ensure_watcher` restarts the watcher first, bounded by
`crew.guard_budget` (default 3), then fails open with a loud log line. The
guard never kills or restarts a task itself.

## Wedge alarm

A crew task that stays alive but stops making progress (no heartbeat, no
worktree write, no backend output) past `crew.busy_turn_max_s` escalates a
count. At `crew.wedge_max` the task is marked `PERMANENTLY_WEDGED` and emits
one terminal wake. The alarm fires at most once per window through the
channels in `crew.wedge_alarm`: `log` (always), `command:<cmd>`, `telegram`
(only when a sender is registered) and `none`. The ladder never kills or
restarts a task.

## Config

Dispatch profiles (`crew.profiles`, `crew.routing`) are documented in
[CONFIGURATION.md](CONFIGURATION.md#crew-dispatch-profiles); ship modes
(`crew.ship_mode` and its modifiers) in
[CONFIGURATION.md](CONFIGURATION.md#crew-ship-modes). The runner also reads
`crew.max_parallel` (default 3) for the concurrent worktree cap. An overnight
run reserves one crew slot for its whole run (`register_overnight_crew_task`);
when the cap is full the start is refused until a slot frees.

## Attribution

The crew registry, task shapes, watcher, turn-end guard, ship modes, the
`/ahoy` `/bearings` `/quiet` `/afk` digests, the wedge alarm and dispatch
profiles are ported from
[firstmate](https://github.com/kunchenguid/firstmate) and
[gnhf](https://github.com/kunchenguid/gnhf), both MIT licensed, by Kun Chen.
Their MIT notices are reproduced in [THIRD_PARTY.md](../THIRD_PARTY.md).

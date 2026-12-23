# Overnight loop

Part of the [CLK documentation](../README.md). The hands-off loop: one run,
one branch, one small change per iteration, an exit summary you review in the
morning.

## What it does

`clk overnight "<objective>"` starts a run on a dedicated branch
(`overnight/<run>`, default run name `nightly`) from a clean tree. Each
iteration is one small change driven by a Ralph loop. A success appends a
shared `notes.md` entry that is injected into the next iteration's prompt; a
failure is reverted by the loop, and a commit failure keeps the work for a
repair iteration. Three consecutive failures, a blown cap, or a permanent
provider error aborts the run.

The run writes `.clk/state/overnight/<run>/end-state.json` at the end and
`summary()` prints an exit summary with the branch, elapsed time, iteration
and token counts, the last sha, a diff stat against the base, and the review
commands. A run resumes its existing branch when its end state names one, so
`--resume <branch>` continues instead of starting over.

## Command

```bash
clk overnight "Harden the retry path" --run-name retry-night
clk overnight --resume overnight/retry-night
```

| Flag | Meaning |
|------|---------|
| `--run-name` | Run name and state directory (default `nightly`). One path segment: no `..`, no separators, 1-64 characters. |
| `--max-iterations` | Cap the number of iterations. |
| `--max-tokens` | Cap total tokens for the run. |
| `--max-hours` | Cap wall-clock hours. |
| `--worktree` | Run inside an isolated crew worktree at `.clk/state/crew/overnight-<run>/wt`. |
| `--resume BRANCH` | Resume an existing overnight branch. |
| `--run-id` | Correlate this run with its `end-state.json`. |
| `--i-know-this-is-unsandboxed` | Allow running outside CLK's Docker container. |

`--push` is rejected with exit code 2 until it is implemented.

## State

All run state lives under `.clk/state/overnight/<run>/`:

- `notes.md`, the shared memory appended after each successful iteration.
- `end-state.json`, the machine-readable sidecar: status, reason, branch,
  base sha, iterations, tokens, elapsed seconds, last sha, run id.
- `ACTIVE`, present while a run is in flight; it holds the current `run_id`.
- `STOP`, written to request a graceful stop after the current iteration. A
  `force` marker (the REST stop endpoint's `force` flag, or a second `SIGINT`)
  force-stops tracked provider process groups at once.
- `.start.lock`, an advisory lock serializing same-name starts across
  processes.

## Failure and wait rules

`clk_harness/orchestration/overnight_wait.py` classifies each provider error:

- a usage or rate window (`429`, `usage limit`, `retry after`, `overloaded`)
  waits for the reset instead of counting a failure;
- a transient blip (timeout, `502`/`503`/`504`, `try again`) backs off
  exponentially from 2 seconds, capped at 120 seconds, then counts a failure;
- a permanent error (bad key, `401`/`403`, billing, suspended account) aborts
  at once.

Three consecutive failures abort the run. A first `SIGINT` stops gracefully
after the current iteration; a second force-stops.

## REST surface

The web UI exposes the same run through the router:

- `POST /api/workspaces/{workspace_id}/overnight` starts a run through the
  container guard so the sandbox always applies.
- `GET /api/workspaces/{workspace_id}/overnight` reads `end-state.json` and
  reports whether `STOP` is present.
- `POST /api/workspaces/{workspace_id}/overnight/stop` writes the graceful
  `STOP` file and logs `overnight_stop_requested`.

## Container

Overnight mode is expected to run inside CLK's Docker container. The
container defaults, the threat model and the network allowlist live in
[CONFIGURATION.md](CONFIGURATION.md#overnight-container); this page does not
repeat them. The crew slot an overnight run occupies is documented in
[CREW.md](CREW.md).

## Attribution

The hands-off loop, the `notes.md` memory, the failure and wait rules, the
end-state sidecar and the exit summary are ported from
[firstmate](https://github.com/kunchenguid/firstmate) and
[gnhf](https://github.com/kunchenguid/gnhf), both MIT licensed, by Kun Chen.
Their MIT notices are reproduced in [THIRD_PARTY.md](../THIRD_PARTY.md).

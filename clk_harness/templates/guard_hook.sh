#!/bin/sh
# CLK turn-end guard Stop hook (optional).
#
# Claude Code runs this when a session tries to stop. With no CLK state the
# hook exits 0. Otherwise it asks the guard: when crew or overnight work is in
# flight and no watcher is alive, it restarts the watcher once and blocks the
# stop with the guard's reason (exit 2). The guard fails open after
# crew.guard_budget restarts, so a broken watcher cannot trap the session.
set -u

input=$(cat)
cwd=$(printf '%s' "$input" | sed -n 's/.*"cwd"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
[ -n "$cwd" ] || cwd=$PWD
state="$cwd/.clk/state"
[ -d "$state" ] || exit 0

# Make the shipped package importable from a source checkout as well as an install.
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
project_root=$(dirname -- "$(dirname -- "$script_dir")")
PYTHONPATH="$project_root${PYTHONPATH:+:$PYTHONPATH}" python3 - "$cwd" <<'PY'
import json
import sys
from pathlib import Path

try:
    from clk_harness.config import project_paths
    from clk_harness.orchestration.crew import guard
except Exception as exc:  # noqa: BLE001 - a broken install must be a clear block
    print(f"guard hook: clk_harness unavailable: {exc}", file=sys.stderr)
    sys.exit(2)

paths = project_paths(Path(sys.argv[1]))
guard.ensure_watcher(paths)
verdict = guard.should_block_stop(paths)
if verdict.blocked:
    print(json.dumps({"decision": "block", "reason": verdict.reason}))
    print(verdict.reason, file=sys.stderr)
    sys.exit(2)
PY

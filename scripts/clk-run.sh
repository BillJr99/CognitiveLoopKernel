#!/usr/bin/env bash
# scripts/clk-run.sh - run clk from this checkout without installing it.
#
# Creates or reuses <checkout>/.venv, then execs the checkout's clk. Native
# runs keep each provider's permission prompts unless --yolo is passed; the
# flag is consumed here (clk itself has no global --yolo) and recorded as
# CLK_YOLO=1 for the provider layer.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv"

if [ ! -x "$VENV/bin/clk" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv "$VENV"
    uv pip install --python "$VENV/bin/python" -e "$ROOT"
  else
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install -e "$ROOT"
  fi
fi

yolo=0
args=()
for arg in "$@"; do
  if [ "$arg" = "--yolo" ]; then
    yolo=1
  else
    args+=("$arg")
  fi
done

if [ "$yolo" -eq 1 ]; then
  export CLK_YOLO=1
elif [ "${CLK_YOLO:-}" != "1" ]; then
  printf 'warning: permissions are NOT skipped unless --yolo is passed\n' >&2
fi

exec "$VENV/bin/clk" "${args[@]}"

#!/usr/bin/env bash
# scripts/clk-docker.sh - run clk inside the container (the default way).
#
# Mounts only the current project folder (read-write at /work) plus the clk
# config and .mcp.json read-only. Keys are passed by variable NAME only, so
# no value is ever written to a command line or a file. CLK_IMAGE overrides
# the image; --dry-run prints the docker command instead of running it.

set -euo pipefail

IMAGE="${CLK_IMAGE:-clk:latest}"
WORK="$PWD"
HOME_DIR="${HOME:-}"

dry_run=0
pass_args=()
for arg in "$@"; do
  if [ "$arg" = "--dry-run" ]; then
    dry_run=1
  else
    pass_args+=("$arg")
  fi
done

docker_args=(run --rm)
if [ -t 0 ] && [ -t 1 ]; then
  docker_args+=(-it)
fi
docker_args+=(-v "$WORK":/work -w /work --user "$(id -u):$(id -g)")

# Pass key variables through by name only; never -e NAME=value.
for name in ANTHROPIC_API_KEY OPENAI_API_KEY OPENROUTER_API_KEY GEMINI_API_KEY GOOGLE_API_KEY; do
  if [ -n "${!name:-}" ]; then
    docker_args+=(-e "$name")
  fi
done

# Read-only config and MCP file, when present.
if [ -n "$HOME_DIR" ] && [ -d "$HOME_DIR/.config/clk" ]; then
  docker_args+=(-v "$HOME_DIR/.config/clk":/home/clk/.config/clk:ro)
fi
if [ -f "$WORK/.mcp.json" ]; then
  docker_args+=(-v "$WORK/.mcp.json":/work/.mcp.json:ro)
fi

docker_args+=("$IMAGE")
docker_args+=("${pass_args[@]}")

if [ "$dry_run" -eq 1 ]; then
  printf 'docker'
  printf ' %q' "${docker_args[@]}"
  printf '\n'
  exit 0
fi

exec docker "${docker_args[@]}"

#!/usr/bin/env bash
# scripts/clk-docker.sh - run clk inside the container (the default way).
#
# Builds the image when it is not present locally (CLK_IMAGE overrides the
# image and is never built), mounts only the current project folder
# (read-write at /work) plus the clk config and .mcp.json read-only. Keys are
# passed by variable NAME only, so no value is ever written to a command line
# or a file. --dry-run prints the build decision and the docker command
# instead of running them.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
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

# Provider names from the config (user file, then project override). Only the
# names the Dockerfile knows about are passed on; the build arg is omitted
# when the config names none, so the image default applies.
config_providers() {
  local file
  for file in "$HOME_DIR/.config/clk/config.yaml" "$WORK/.clk/config.yaml"; do
    [ -f "$file" ] || continue
    awk '
      /^[[:space:]]*providers:[[:space:]]*$/ { inblock = 1; next }
      inblock && /^[[:space:]]*#/ { next }
      inblock && /^[^[:space:]]/ { inblock = 0 }
      inblock && /^[[:space:]]+[A-Za-z0-9_-]+[[:space:]]*:/ {
        line = $0
        sub(/^[[:space:]]+/, "", line)
        sub(/[[:space:]]*:.*$/, "", line)
        print line
      }
    ' "$file"
  done
}

provider_list=""
seen=" "
if [ -z "${CLK_IMAGE:-}" ]; then
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    case " claude codex gemini opencode pi " in
      *" $name "*) ;;
      *) continue ;;
    esac
    case "$seen" in
      *" $name "*) continue ;;
    esac
    seen="$seen$name "
    provider_list="${provider_list:+$provider_list,}$name"
  done < <(config_providers)
fi

build_args=()
if [ -n "$provider_list" ]; then
  build_args+=(--build-arg "CLK_PROVIDERS=$provider_list")
fi

prepare=()
if [ -z "${CLK_IMAGE:-}" ] && ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  prepare=(build -t "$IMAGE" "${build_args[@]}" "$REPO_ROOT")
fi

if [ ${#prepare[@]} -gt 0 ]; then
  if [ "$dry_run" -eq 1 ]; then
    printf 'would run: docker' >&2
    printf ' %q' "${prepare[@]}" >&2
    printf '\n' >&2
  else
    docker "${prepare[@]}"
  fi
fi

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

# The image entry point is the deprecated kickoff wrapper; invoke the launcher
# so a bare prompt reaches cmd_prompt instead of kickoff.
docker_args+=(--entrypoint /app/scripts/clk)
docker_args+=("$IMAGE")
docker_args+=("${pass_args[@]}")

if [ "$dry_run" -eq 1 ]; then
  printf 'docker'
  printf ' %q' "${docker_args[@]}"
  printf '\n'
  exit 0
fi

exec docker "${docker_args[@]}"

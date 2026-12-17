#!/usr/bin/env bash
# Run Docker Compose on P-21's measurement stack: Compose project browl-p21 (volumes browl-p21_*), app on port 8002,
# with browl-p21.env's settings (sign-in off) in place of the repo's .env. The developer's own stack (project browl) and
# S-5b's (browl-s5-*) are untouched.
# BROWL_SRC is the source tree the images are built from (default: this checkout). Phase 1 builds from a clean export of
# main, so edits in the checkout can't leak in:
#   git archive main | tar -x -C /some/dir/browl-main
#   BROWL_SRC=/some/dir/browl-main BROWL_VERSION=<version.sh's output for main> research/P-21/browl-p21.sh up -d --build
# PAGE_CACHE_SIZE, if set, is passed to the app (phase 2's branch images read it; see the README).
# Usage (any directory): research/P-21/browl-p21.sh <compose command...>
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=${BROWL_SRC:-$HERE/../..}
export BROWL_ENV_FILE=$HERE/browl-p21.env BROWL_PORT=8002
override=$(mktemp -t browl-p21.XXXXXX)
trap 'rm -f "$override"' EXIT
if [ -n "${PAGE_CACHE_SIZE:-}" ]; then
  printf 'services:\n  app:\n    environment:\n      PAGE_CACHE_SIZE: "%s"\n' "$PAGE_CACHE_SIZE" > "$override"
else
  printf 'services: {}\n' > "$override"
fi
docker compose --project-directory "$SRC" -f "$SRC/docker-compose.yml" -f "$override" -p browl-p21 "$@"

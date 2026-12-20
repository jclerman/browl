#!/usr/bin/env bash
# Run Docker Compose on P-24b's stack: the repo's docker-compose.yml with one-core.yml, as Compose project browl-p24b
# on port 8001, with p24b.env's settings. PAGE_CACHE_SIZE (default 0, the cache off) passes to the app; FUSEKI_CPUS
# (default 1) sets Fuseki's cores; INLINE=1 adds inline.yml, so `asyncio.to_thread` runs inline. The developer's own
# stack (project browl) is untouched.
# Usage (any directory): research/P-24b/p24b.sh <compose command...>, e.g. `up -d --build`.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
export BROWL_ENV_FILE=$HERE/p24b.env BROWL_PORT=8001 PAGE_CACHE_SIZE=${PAGE_CACHE_SIZE:-0} \
  FUSEKI_CPUS=${FUSEKI_CPUS:-1}
files=(-f "$HERE/../../docker-compose.yml" -f "$HERE/one-core.yml")
[ "${INLINE:-}" = 1 ] && files+=(-f "$HERE/inline.yml")
exec docker compose --project-directory "$HERE/../.." "${files[@]}" -p browl-p24b "$@"

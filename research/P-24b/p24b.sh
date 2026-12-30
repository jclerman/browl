#!/usr/bin/env bash
# Run Docker Compose on P-24b's stack: the repo's docker-compose.yml with one-core.yml, as Compose project browl-p24b,
# with p24b.env's settings. Settings, from the environment: P24B_PORT, its port (default 8001); PAGE_CACHE_SIZE, passed
# to the app (default 0, the cache off); FUSEKI_CPUS, Fuseki's cores (default 1); INLINE=1 adds inline.yml, so
# `asyncio.to_thread` runs inline. The port is published on 127.0.0.1 only, as sign-in is off (p24b.env). Any other
# stack, such as the developer's (project browl), is untouched.
# Usage (any directory): research/P-24b/p24b.sh <compose command...>, e.g. `up -d --build`.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
export P24B_PORT=${P24B_PORT:-8001}
export BROWL_ENV_FILE=$HERE/p24b.env BROWL_PORT=127.0.0.1:$P24B_PORT PAGE_CACHE_SIZE=${PAGE_CACHE_SIZE:-0} \
  FUSEKI_CPUS=${FUSEKI_CPUS:-1}
files=(-f "$HERE/../../docker-compose.yml" -f "$HERE/one-core.yml")
[ "${INLINE:-}" = 1 ] && files+=(-f "$HERE/inline.yml")
exec docker compose --project-directory "$HERE/../.." "${files[@]}" -p browl-p24b "$@"

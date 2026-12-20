#!/usr/bin/env bash
# P-24b with Fuseki on 4 cores, the app still on one: first, on the stack as it runs (Fuseki on one core), the queries
# Fuseki has in flight (inflight.py, label fuseki1); then Fuseki restarted with FUSEKI_CPUS=4, a warm-up, two
# unprofiled sweeps of 1, 2 and 4 clients (fuseki4-r1, fuseki4-r2), one with py-spy (fuseki4-prof), and the queries in
# flight again (fuseki4). Leaves Fuseki on 4 cores.
# Usage (from the repo root, the stock stack up): research/P-24b/fuseki4.sh
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
py() { poetry run python "$HERE/$1" "${@:2}"; }
py inflight.py --label fuseki1
FUSEKI_CPUS=4 "$HERE/p24b.sh" up -d >/dev/null 2>&1
until curl -sf -o /dev/null http://localhost:${P24B_PORT:-8001}/www.radlex.org/RID/RID13183; do sleep 2; done
py sweep.py warmup-fuseki4 --levels 4 --seconds 30 >/dev/null
for r in 1 2; do
  py sweep.py "fuseki4-r$r"
  sleep 10
done
py sweep.py fuseki4-prof --profile
sleep 10
py inflight.py --label fuseki4

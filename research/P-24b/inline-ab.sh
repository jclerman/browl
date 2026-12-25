#!/usr/bin/env bash
# P-24b's to_thread A/B on one core: the app with `asyncio.to_thread` run inline (INLINE=1, inline.yml), two sweeps of
# 1, 2 and 4 clients after a warm-up (inline-r1, inline-r2); then the stock app again, a warm-up and one sweep
# (base-r4), to check for drift since run-all.sh's. Leaves the stock app running. FUSEKI_CPUS (p24b.sh) passes through;
# PREFIX, if set, starts each run's label (e.g. fuseki4-).
# Usage (from the repo root, the stack up): research/P-24b/inline-ab.sh. Appends to research/P-24b/data/sweep.jsonl.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
pre=${PREFIX:-}
sweep() { poetry run python "$HERE/sweep.py" "$@"; }
restart() {  # restart the app, with or without INLINE, and wait until it serves
  INLINE=$1 "$HERE/p24b.sh" up -d app >/dev/null 2>&1
  until curl -sf -o /dev/null http://localhost:${P24B_PORT:-8001}/www.radlex.org/RID/RID13183; do sleep 2; done
}
restart 1
sweep "${pre}warmup-inline" --levels 4 --seconds 30 >/dev/null
for r in 1 2; do
  sweep "${pre}inline-r$r"
  sleep 10
done
restart 0
sweep "${pre}warmup" --levels 4 --seconds 30 >/dev/null
sweep "${pre}base-r4"

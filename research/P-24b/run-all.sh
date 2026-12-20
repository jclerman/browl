#!/usr/bin/env bash
# P-24b's one-core runs, in order, on a stack started fresh (p24b.sh): a 30 s warm-up at 4 clients (not kept); three
# unprofiled sweeps of 1, 2 and 4 clients (base-r1..3), for throughput and CPU; a sweep with py-spy sampling CPU
# (prof); and one with py-spy sampling every thread, waiting or not (idle). 60 s a level.
# Usage (from the repo root): research/P-24b/run-all.sh. Appends to research/P-24b/data/sweep.jsonl.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
sweep() { poetry run python "$HERE/sweep.py" "$@"; }
sweep warmup --levels 4 --seconds 30 >/dev/null
for r in 1 2 3; do
  sweep "base-r$r"
  sleep 10
done
sweep prof --profile
sleep 10
sweep idle --profile --idle

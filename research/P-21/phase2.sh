#!/usr/bin/env bash
# Phase 2's throughput matrix: for each (ranking, PAGE_CACHE_SIZE) in the order given, restart the app with that size
# (browl-p21.sh, images already built from this checkout), warm it up, and run loadgen.py's `load` at 1-16 clients
# with the page cache's hit counts (--cache-stats). A cache with entries is filled to steady state first
# (--prewarm-clients); with none, 30 s of load from 8 clients warms Fuseki and the OS's caches instead. Before and after
# each run the host's load average goes to data/load-branch.hostload.tsv, and after it the per-process CPU and memory
# (procs.py, a 1 s window) to data/load-branch.procs.jsonl.
# Usage (from the repo's root): research/P-21/phase2.sh REPEAT RANKING:SIZE ...
#   research/P-21/phase2.sh 1 usage:0 usage:1000 random:1000
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
repeat=$1
shift
out=$HERE/data/load-branch.jsonl
version=$(cd "$HERE/../.." && scripts/version.sh)
for run in "$@"; do
  ranking=${run%%:*} size=${run##*:}
  PAGE_CACHE_SIZE=$size BROWL_VERSION=$version "$HERE/browl-p21.sh" up -d --wait --force-recreate --no-deps app \
    >/dev/null 2>&1
  until curl -sf -o /dev/null http://localhost:8002/_browl/api/v1/caches; do sleep 2; done
  label=branch-r$repeat
  printf '%s\t%s\t%s\t%s\tbefore\t%s\n' "$(date +%s)" "$label" "$ranking" "$size" "$(sysctl -n vm.loadavg)" \
    >> "$HERE/data/load-branch.hostload.tsv"
  if [ "$size" = 0 ]; then
    "$HERE/run.sh" "$HERE/data/warmup-branch.jsonl" load data/uberon-entities.tsv --ranking "$ranking" --clients 8 \
      --warmup 0 --duration 30 --cache-size 0 --label "$label-warmup" >/dev/null
    warm=()
  else
    warm=(--prewarm-clients 8)
  fi
  "$HERE/run.sh" "$out" load data/uberon-entities.tsv --ranking "$ranking" --cache-size "$size" --label "$label" \
    --warmup 10 --duration 60 --clear-cache --cache-stats "${warm[@]}" >/dev/null
  printf '%s\t%s\t%s\t%s\tafter\t%s\n' "$(date +%s)" "$label" "$ranking" "$size" "$(sysctl -n vm.loadavg)" \
    >> "$HERE/data/load-branch.hostload.tsv"
  python3 "$HERE/procs.py" 1 --label "$label $ranking $size end" >> "$HERE/data/load-branch.procs.jsonl"
  echo "$(date '+%H:%M:%S') done $label $ranking $size" >&2
done

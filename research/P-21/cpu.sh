#!/usr/bin/env bash
# Phase 2's CPU split and memory check: for each PAGE_CACHE_SIZE given, restart the app with it, warm it up (with
# entries: fill the cache to steady state from 8 clients; with none: 30 s of load from 8 clients), then 16 clients,
# usage ranking, 15 s warm-up and 60 s measured (data/load-branch.jsonl, label branch-cpu), while procs.py samples each
# process's CPU over 40 s inside the measured window. uvicorn's RSS goes to data/load-branch.procs.jsonl right after the
# restart (empty cache), after the run (full), and after `DELETE caches` empties it.
# Usage (from the repo's root): research/P-21/cpu.sh SIZE ...
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
version=$(cd "$HERE/../.." && scripts/version.sh)
procs=$HERE/data/load-branch.procs.jsonl
for size in "$@"; do
  PAGE_CACHE_SIZE=$size BROWL_VERSION=$version "$HERE/browl-p21.sh" up -d --wait --force-recreate --no-deps app \
    >/dev/null 2>&1
  until curl -sf -o /dev/null http://localhost:8002/_browl/api/v1/caches; do sleep 2; done
  python3 "$HERE/procs.py" 1 --label "cpu $size fresh" >> "$procs"
  if [ "$size" = 0 ]; then
    warm=(--warmup 30)
  else
    warm=(--warmup 0 --clear-cache --cache-stats --prewarm-clients 8)
  fi
  "$HERE/run.sh" "$HERE/data/warmup-branch.jsonl" load data/uberon-entities.tsv --clients 8 --duration 1 \
    --cache-size "$size" --label branch-cpu-warmup "${warm[@]}" >/dev/null
  python3 "$HERE/procs.py" 40 --delay 25 --label "cpu $size 16 clients" >> "$procs" &
  sampler=$!
  printf '%s\tbranch-cpu\tusage\t%s\tbefore\t%s\n' "$(date +%s)" "$size" "$(sysctl -n vm.loadavg)" \
    >> "$HERE/data/load-branch.hostload.tsv"
  "$HERE/run.sh" "$HERE/data/load-branch.jsonl" load data/uberon-entities.tsv --clients 16 --warmup 15 --duration 60 \
    --cache-size "$size" --cache-stats --label branch-cpu >/dev/null
  printf '%s\tbranch-cpu\tusage\t%s\tafter\t%s\n' "$(date +%s)" "$size" "$(sysctl -n vm.loadavg)" \
    >> "$HERE/data/load-branch.hostload.tsv"
  wait "$sampler"
  python3 "$HERE/procs.py" 1 --label "cpu $size after run" >> "$procs"
  curl -sf -X DELETE http://localhost:8002/_browl/api/v1/caches
  sleep 5
  python3 "$HERE/procs.py" 1 --label "cpu $size after DELETE caches" >> "$procs"
  echo "$(date '+%H:%M:%S') done cpu $size" >&2
done

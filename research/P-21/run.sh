#!/usr/bin/env bash
# Run loadgen.py in a container on P-21's stack's network (the app's image has httpx2), appending its JSON lines to
# <out.jsonl>; for `load`, also sample the containers' CPU and memory with `docker stats` every ~2 s into
# <out>.stats.tsv (`time, container, CPU %, memory`), which summarize.py lines up with each point's window.
# Usage (from anywhere): research/P-21/run.sh <out.jsonl> <loadgen.py's arguments, after its ENTITIES...>
#   research/P-21/run.sh research/P-21/data/sweep-main.jsonl sweep data/uberon-entities.tsv --label main
#   research/P-21/run.sh research/P-21/data/load-main.jsonl load data/uberon-entities.tsv --ranking usage --label main
# ENTITIES is relative to research/P-21 (mounted at /p21 in the container).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
out=$1
shift
mode=$1
stats=${out%.jsonl}.stats.tsv
if [ "$mode" = load ]; then
  (
    while :; do
      now=$(date +%s)
      docker stats --no-stream --format '{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}' 2>/dev/null |
        grep -E '^browl-p21-(app-1|fuseki-1|loadgen)\b' | sed "s/^/$now\t/" >> "$stats"
    done
  ) &
  sampler=$!
  trap 'kill $sampler 2>/dev/null || true' EXIT
fi
docker run --rm --name browl-p21-loadgen --network browl-p21_default -v "$HERE:/p21:ro" -w /p21 browl-p21-app \
  python /p21/loadgen.py "$@" | tee -a "$out"

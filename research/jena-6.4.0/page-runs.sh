#!/usr/bin/env bash
# The page-throughput runs, interleaved: for each <version>:<onto>:<label> given, in order, stop every other stack of
# this comparison, recreate this one's containers (fresh JVMs, empty caches), warm up with 30 s from 8 clients
# (data/warmup.jsonl), then measure 1, 4 and 16 clients, 15 s warm-up and 60 s each (pages.sh). RANKING (default usage)
# is workload.py's ranking.
# Usage: research/jena-6.4.0/page-runs.sh 62:ub:ub-62-r1 64:ub:ub-64-r1 ...
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
for run in "$@"; do
  IFS=: read -r v onto label <<< "$run"
  for s in 62:ub 62:nc 64:ub 64:nc; do
    [ "$s" = "$v:$onto" ] || "$HERE/stack.sh" "${s%:*}" "${s#*:}" stop >/dev/null 2>&1
  done
  entities=P-21/data/uberon-entities.tsv
  [ "$onto" = nc ] && entities=jena-6.4.0/data/ncbitaxon-entities.tsv
  "$HERE/stack.sh" "$v" "$onto" up -d --wait --force-recreate >/dev/null 2>&1
  echo "$(date '+%H:%M:%S') start $label" >&2
  OUT=$HERE/data/warmup.jsonl "$HERE/pages.sh" "$v" "$onto" "$entities" "$label-warmup" --ranking "${RANKING:-usage}" \
    --clients 8 --warmup 0 --duration 30 2>/dev/null
  "$HERE/pages.sh" "$v" "$onto" "$entities" "$label" --ranking "${RANKING:-usage}" --clients 1,4,16 --warmup 15 \
    --duration 60
  echo "$(date '+%H:%M:%S') done $label" >&2
done

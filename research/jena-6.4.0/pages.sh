#!/usr/bin/env bash
# Page throughput on one stack (stack.sh), P-21 style: P-21's loadgen.py in a container of the stack's app image on its
# network, appending its JSON lines to data/pages.jsonl. Meanwhile sample.sh samples the containers' CPU and memory
# (data/pages.mem.tsv, phase pages:<label>). Before and after, the host's load average and Fuseki's System.gc() count
# go to data/pages.host.tsv.
# OUT, if set, is the file loadgen.py's lines go to instead (e.g. a warm-up's).
# Usage: research/jena-6.4.0/pages.sh <62|64> <ub|nc> <entities.tsv> <label> [loadgen.py load options...]
#   ENTITIES is a path relative to research/ (mounted at /r in the container), e.g. P-21/data/uberon-entities.tsv.
set -euo pipefail
v=$1 onto=$2 entities=$3 label=$4
shift 4
HERE=$(cd "$(dirname "$0")" && pwd -P)
project=browl-j$v-$onto
port=8${v}$([ "$onto" = ub ] && echo 1 || echo 2)
fuseki=$project-fuseki-1
gcs() { docker exec "$fuseki" sh -c 'grep -c "System.gc()" /tmp/gc.log || true'; }
host() { printf '%s\t%s\t%s\t%s\t%s\n' "$(date +%s)" "$label" "$1" "$(sysctl -n vm.loadavg)" "$(gcs)" >> "$HERE/data/pages.host.tsv"; }
"$HERE/stack.sh" "$v" "$onto" up -d --wait >/dev/null 2>&1
host before
"$HERE/sample.sh" "$project" "pages:$label" "$HERE/data/pages.mem.tsv" &
sampler=$!
trap 'kill $sampler 2>/dev/null || true' EXIT
docker run --rm --name "$project-loadgen" --network "${project}_default" -v "$HERE/..:/r:ro" -w /r/P-21 \
  "browl-jena$v-app" python /r/P-21/loadgen.py load "/r/$entities" --host "localhost:$port" --label "$label" "$@" \
  >> "${OUT:-$HERE/data/pages.jsonl}"
kill $sampler
host after

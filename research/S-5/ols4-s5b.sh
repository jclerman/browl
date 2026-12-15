#!/usr/bin/env bash
# S-5b's OLS4 side: load one ontology with ols4-load.sh, sampling memory, and keep each ontology's database in its own
# $OLS/out-<id>, so all of them stay loaded; serve one of them as Compose project ols4, timing `up` to serving.
# Usage (from anywhere, browl's stacks stopped):
#   OLS=<ols4 checkout> research/S-5/ols4-s5b.sh load <id> <prefix> <file> [hierarchical-property-IRI]
#   OLS=<ols4 checkout> research/S-5/ols4-s5b.sh serve <id>
# load: ONTO_URI and BASE_URI as ols4-load.sh. Replaces out's links into Nextflow's work directory with copies, and
#   deletes the work directory, $OLS/tmp, as the next load would. Writes research/S-5/data/s5b-ols4-<id>-{dataload.log,
#   trace.tsv,load.json,load-mem.tsv}; every container's memory is sampled, as the dataload runs each step in one of
#   its own.
# serve: moves the database being served (in $OLS/out, its id in out/.s5b-id) back to out-<its id>, and <id>'s into
#   out; starts PostgreSQL, the backend and the frontend; and records the time from `up` to serving and 20 s of idle
#   memory, 30 s after, in research/S-5/data/s5b-ols4-<id>-{serve.json,idle-mem.tsv}. Leaves the stack running.
set -euo pipefail
: "${OLS:?set OLS to the OLS4 checkout}"
cmd=$1 id=$2
shift 2
HERE=$(cd "$(dirname "$0")" && pwd -P)
DATA=$HERE/data
export HOST_UID HOST_GID
HOST_UID=$(id -u) HOST_GID=$(id -g)
DC="docker compose --project-directory $OLS -p ols4"
pre=$DATA/s5b-ols4-$id

park() {  # move the database in out to out-<its id>
  [ -d "$OLS/out" ] || return 0
  local current
  current=$(cat "$OLS/out/.s5b-id" 2>/dev/null) || { echo "$OLS/out has no .s5b-id; move it away by hand" >&2; exit 1; }
  [ ! -e "$OLS/out-$current" ] || { echo "$OLS/out-$current exists already" >&2; exit 1; }
  mv "$OLS/out" "$OLS/out-$current"
}

case $cmd in
  load)
    $DC down >/dev/null 2>&1 || true
    park
    [ ! -e "$OLS/out-$id" ] || { echo "$OLS/out-$id exists: remove it to reload $id" >&2; exit 1; }
    : > "$pre-load-mem.tsv"
    "$HERE/memsample.sh" "$pre-load-mem.tsv" load & sampler=$!
    trap 'kill $sampler 2>/dev/null || true' EXIT
    OUT_PREFIX=s5b-ols4-$id "$HERE/ols4-load.sh" "$id" "$@"
    kill $sampler; wait $sampler 2>/dev/null || true
    # out's entries are links into Nextflow's work directory, tmp, which the next load deletes: copy what they point to.
    cp -RL "$OLS/out" "$OLS/out.copy"
    rm -rf "$OLS/out" "$OLS/tmp"
    mv "$OLS/out.copy" "$OLS/out"
    echo "$id" > "$OLS/out/.s5b-id"
    python3 "$HERE/memsummary.py" "$pre-load-mem.tsv" > "$pre-load-mem.json"
    ;;
  serve)
    $DC down >/dev/null 2>&1 || true
    if [ "$(cat "$OLS/out/.s5b-id" 2>/dev/null)" != "$id" ]; then
      park
      mv "$OLS/out-$id" "$OLS/out"
    fi
    # The Compose file mounts out/text_tagger_db.bin, but the pipeline writes only the .gz (README).
    [ -e "$OLS/out/text_tagger_db.bin" ] || gunzip -c "$OLS/out/text_tagger_db.bin.gz" > "$OLS/out/text_tagger_db.bin"
    t0=$(python3 -c 'import time; print(time.time())')
    $DC up -d ols4-postgres ols4-backend ols4-frontend >/dev/null 2>&1
    until curl -fsS -o /dev/null "http://localhost:8080/api/v2/ontologies/$id" && curl -fsS -o /dev/null http://localhost:8081/
    do sleep 0.5; done
    t1=$(python3 -c 'import time; print(time.time())')
    : > "$pre-idle-mem.tsv"
    sleep 30
    "$HERE/memsample.sh" "$pre-idle-mem.tsv" idle ols4-ols4-postgres-1 ols4-ols4-backend-1 ols4-ols4-frontend-1 & s=$!
    sleep 20
    kill $s; wait $s 2>/dev/null || true
    pg=$(du -smL "$OLS/out/postgres" | cut -f1)
    python3 -c "import json, sys; print(json.dumps({'id': sys.argv[1], 'up_to_serving_s': round(float(sys.argv[3]) - float(sys.argv[2]), 1), 'postgres_mb': int(sys.argv[4])}))" \
      "$id" "$t0" "$t1" "$pg" | tee "$pre-serve.json"
    python3 "$HERE/memsummary.py" "$pre-idle-mem.tsv"
    ;;
esac

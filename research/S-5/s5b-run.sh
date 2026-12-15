#!/usr/bin/env bash
# S-5b's measurements in use, for one tool and ontology, its stack loaded and the other tool's stopped: browser page
# timings (pagetimes.py), server times (pageload.py serial) and search times (searchtimes.py), cold and warm, with one
# visitor and then under background load (pageload.py, 16 clients), sampling each container's memory throughout; then
# the client-count sweep (s5b-sweep.sh).
# Usage (from the repo root): research/S-5/s5b-run.sh browl|ols4 <onto> <iris-file> [n]
#   browl: the stack browl-s5-<onto> (browl-s5.sh). ols4: the Compose project ols4 in $OLS, serving <onto>'s database
#   (ols4-s5b.sh serve). n is the browser sample's size, 200 by default.
# Cold: the stack is stopped, the Docker VM's page cache dropped, and the stack started again, before the pass.
# Writes research/S-5/data/s5b-<tool>-<onto>-{pages.jsonl,server.jsonl,search.jsonl,background.jsonl,use-mem.tsv,
# use.log}. Leaves the stack running.
set -euo pipefail
tool=$1 onto=$2 iris=$3 n=${4:-200}
HERE=$(cd "$(dirname "$0")" && pwd -P)
DATA=$HERE/data
PY=$(poetry env info -p)/bin/python
pre=$DATA/s5b-$tool-$onto
mem=$pre-use-mem.tsv
log=$pre-use.log
LOAD_CLIENTS=16
LOAD_N=100

case $tool in
  browl)
    dc() { "$HERE/browl-s5.sh" "$onto" "$@"; }
    start() { dc start >/dev/null 2>&1; }
    ready() { curl -sfL -o /dev/null http://localhost:8001/; }
    containers=(browl-s5-$onto-app-1 browl-s5-$onto-fuseki-1 browl-s5-$onto-sandbox-1)
    kinds=(overview usage)
    ;;
  ols4)
    : "${OLS:?set OLS to the OLS4 checkout}"
    export HOST_UID HOST_GID
    HOST_UID=$(id -u) HOST_GID=$(id -g)
    dc() { docker compose --project-directory "$OLS" -p ols4 "$@"; }
    start() { dc up -d ols4-postgres ols4-backend ols4-frontend >/dev/null 2>&1; }
    ready() { curl -sf -o /dev/null "http://localhost:8080/api/v2/ontologies/$onto" && curl -sf -o /dev/null http://localhost:8081/; }
    containers=(ols4-ols4-postgres-1 ols4-ols4-backend-1 ols4-ols4-frontend-1)
    kinds=(overview)
    ;;
esac

say() { echo "$(date '+%H:%M:%S') $*" | tee -a "$log"; }
cold() {  # stop, drop the VM's page cache, start, and record how long the stack took to serve
  dc stop >/dev/null 2>&1
  docker run --rm --privileged busybox sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'
  local t0=$SECONDS
  start
  until ready; do sleep 0.5; done
  say "cold start: serving after $((SECONDS - t0)) s"
  sleep 10
}
sampler=
sample() { "$HERE/memsample.sh" "$mem" "$1" "${containers[@]}" & sampler=$!; }
unsample() { kill "$sampler" 2>/dev/null; wait "$sampler" 2>/dev/null || true; }
background=
loadgen() {  # background visitors: 16 clients on the pages not in the browser's sample
  "$PY" "$HERE/pageload.py" "$tool-page" "$onto" "$LOAD_CLIENTS" 0 "$bg_iris" >> "$pre-background.jsonl" & background=$!
  sleep 15
}
unload() { kill -INT "$background"; wait "$background" || true; }
trap 'unsample; [ -z "$background" ] || kill "$background" 2>/dev/null || true' EXIT
pages() {  # pages <label> <n>: a browser pass of each kind, a cold pass restarting the stack before each kind
  local label=$1 count=$2 kind
  for kind in "${kinds[@]}"; do
    [ "$label" = cold ] && cold
    say "pages $label $kind"
    "$PY" "$HERE/pagetimes.py" "$tool" "$onto" "$iris" "$count" "$label" "$pre-pages.jsonl" --kind "$kind" | tee -a "$log"
  done
}

mkdir -p "$DATA"
bg_iris=$DATA/s5b-iris-$onto-background.txt
"$PY" -c "
import sys; sys.path.insert(0, '$HERE')
from pathlib import Path
from pagetimes import sample
iris = Path('$iris').read_text().split()
chosen = set(sample(Path('$iris'), $n))
print('\n'.join(i for i in iris if i not in chosen))" > "$bg_iris"

# One visitor: cold, then warm; server times and search, cold and warm.
cold
sample idle; sleep 20; unsample
sample browse-alone
pages cold "$n"
pages warm "$n"
cold
say "server cold"; "$PY" "$HERE/pageload.py" "$tool-page" "$onto" serial "$n" "$iris" cold >> "$pre-server.jsonl"
say "server warm"; "$PY" "$HERE/pageload.py" "$tool-page" "$onto" serial "$n" "$iris" warm >> "$pre-server.jsonl"
cold
say "search cold"; "$PY" "$HERE/searchtimes.py" "$tool" "$onto" "$pre-search.jsonl" | tee -a "$log"
say "search warm"; "$PY" "$HERE/searchtimes.py" "$tool" "$onto" "$pre-search.jsonl" | tee -a "$log"
unsample

# Under load: warm browser passes over the sample's first LOAD_N pages while background visitors browse other pages.
# (Uberon's runs also had cold passes under load, and 200 pages; with 16 clients, caches warm within seconds.)
sample browse-load
loadgen
pages warm-load "$LOAD_N"
say "server under load"; "$PY" "$HERE/pageload.py" "$tool-page" "$onto" serial "$n" "$iris" warm-load >> "$pre-server.jsonl"
unload
unsample
trap - EXIT
say "sweep"
"$HERE/s5b-sweep.sh" "$tool" "$onto" | tee -a "$log"
say "done"
python3 "$HERE/memsummary.py" "$mem" | tee -a "$log"

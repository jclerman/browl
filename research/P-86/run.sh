#!/usr/bin/env bash
# One measured load on P-86's stack (stack.sh): recreate its containers, so that each starts with no memory used and
# memory.peak covers this run alone; start the samplers (sample.py, held.sh), and unless there's no request list, the
# page requests (traffic.py); after IDLE seconds of them (300) upload the ontology, and wait until the load is ready,
# the load before it deleted, and the Usage table built; then go on for TAIL seconds (180). Writes data/<label>.*:
# samples.jsonl, fuseki.tsv, app.tsv, requests.jsonl, app.log, fuseki.log, gc.log and state.txt (restarts, OOM kills).
# Usage: research/P-86/run.sh <label> <file> <stop_serving: true|false> [<request list>]
#   with FUSEKI_HEAP and FUSEKI_MEM_LIMIT as stack.sh's
set -euo pipefail
label=$1 file=$2 stop=$3 urls=${4:-}
HERE=$(cd "$(dirname "$0")" && pwd -P)
out=$HERE/data/$label
app=browl-p86-app-1 fuseki=browl-p86-fuseki-1
id() { docker inspect -f '{{.Id}}' "$1"; }
# Print an expression of the last sample, `s`, in which the job's state could be read.
last() { tail -n 9 "$out.samples.jsonl" | grep '"job": {' | tail -n 1 |
  python3 -c "import json, sys; s = json.loads(sys.stdin.read()); print($1)"; }

"$HERE/stack.sh" up -d --force-recreate --wait >/dev/null 2>&1
theirs=()
for name in browl-app-1 browl-fuseki-1; do  # the developer's own stack, only read, to record what else ran
  if [ "$(docker inspect -f '{{.State.Running}}' $name 2>/dev/null)" = true ]; then theirs+=("other-$name=$(id $name)"); fi
done
docker run -d --rm --name browl-p86-sampler --cgroupns host -v /sys/fs/cgroup:/sys/fs/cgroup:ro \
  -v browl-p86_data:/data -v browl-p86_jobs:/data/uploads:ro -v browl-p86_fuseki:/fuseki:ro -v "$HERE:/p86:ro" \
  browl-p86-app python -B /p86/sample.py "app=$(id $app)" "fuseki=$(id $fuseki)" "${theirs[@]}" >/dev/null
docker logs -f browl-p86-sampler > "$out.samples.jsonl" 2> "$out.sampler.err" &
"$HERE/held.sh" $fuseki > "$out.fuseki.tsv" 2>/dev/null &
"$HERE/held.sh" $app > "$out.app.tsv" 2>/dev/null &
trap 'docker rm -f browl-p86-sampler browl-p86-traffic >/dev/null 2>&1 || true; kill $(jobs -p) 2>/dev/null || true' EXIT
if [ -n "$urls" ]; then
  docker run -d --rm --name browl-p86-traffic --network browl-p86_default -v "$HERE:/p86:ro" \
    browl-p86-app python -B /p86/traffic.py http://app:8000 "/p86/${urls#"$HERE/"}" >/dev/null
  docker logs -f browl-p86-traffic > "$out.requests.jsonl" 2> "$out.traffic.err" &
  sleep "${IDLE:-300}"
fi
sleep 3
before=$(last "s['job']['generation']" 2>/dev/null || echo None)
echo "$(date +%s) upload starts, generation before: $before"
code=$(curl -sS -o /dev/null -w '%{http_code}' -F reasoner=none -F "stop_serving=$stop" -F "ontology=@$file" \
  http://localhost:8086/_browl/admin/upload)
[ "$code" = 303 ] || { echo "upload refused: HTTP $code" >&2; exit 1; }
echo "$(date +%s) uploaded"
until [ "$(last "s['job']['generation'] != $before and s['job']['finished_at'] is not None")" = True ]; do sleep 2; done
echo "$(date +%s) finished: $(last "s['job']")"
if [ "$(last "s['job']['failed_stage']")" = None ]; then
  until [ "$(last "f\"usages/{s['served']}.sqlite3\" in s['disk'] and sum(k.startswith('store/') for k in s['disk']) == 1")" = True ]
  do sleep 2; done
  echo "$(date +%s) usage table built, one store"
fi
sleep "${TAIL:-180}"
{
  docker inspect -f '{{.Name}} restarts={{.RestartCount}} oom={{.State.OOMKilled}} started={{.State.StartedAt}}' $app $fuseki
  sysctl -n vm.loadavg
} | tee "$out.state.txt"
docker logs $app > "$out.app.log" 2>&1
docker logs $fuseki > "$out.fuseki.log" 2>&1
docker cp $fuseki:/tmp/gc.log "$out.gc.log" >/dev/null
echo "$(date +%s) done"

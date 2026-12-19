#!/usr/bin/env bash
# Start one stack (stack.sh) and load an ontology into it through the admin upload, no reasoner, as P-21's load.sh does;
# wait for the usage table's background build. Samples the containers' memory and CPU meanwhile (sample.sh) and
# follows the job's steps (jobwatch.py, data/load.steps.jsonl), and appends one JSON line to data/loads.jsonl: the job's stage times (P-21's job.py), upload to ready and to the usage
# table, the TDB2 store's size, Fuseki's System.gc() count and the host's load average before and after.
# Usage: research/jena-6.4.0/load.sh <62|64> <ub|nc> <file> <label>
set -euo pipefail
v=$1 onto=$2 file=$3 label=$4
HERE=$(cd "$(dirname "$0")" && pwd -P)
P21=$HERE/../P-21
project=browl-j$v-$onto
app=$project-app-1 fuseki=$project-fuseki-1
url=http://localhost:8${v}$([ "$onto" = ub ] && echo 1 || echo 2)
now() { python3 -c 'import time; print(f"{time.time():.3f}")'; }
job() { docker exec -i "$app" python - < "$P21/job.py"; }
field() { python3 -c "import json, sys; v = json.load(sys.stdin)[sys.argv[1]]; print('' if v is None else v)" "$1"; }

"$HERE/stack.sh" "$v" "$onto" up -d --wait >/dev/null 2>&1
load_before=$(sysctl -n vm.loadavg)
before=$(job | field generation)
"$HERE/sample.sh" "$project" "load:$label" "$HERE/data/load.mem.tsv" &
sampler=$!
docker exec -i -e LABEL="$label" -e START="$before" "$app" python - < "$HERE/jobwatch.py" >> "$HERE/data/load.steps.jsonl" 2>/dev/null &
watcher=$!
trap 'kill $sampler $watcher 2>/dev/null || true' EXIT
t0=$(now)
code=$(curl -sS -o /dev/null -w '%{http_code}' -F reasoner=none -F "ontology=@$file" "$url/_browl/admin/upload")
[ "$code" = 303 ] || { echo "upload refused: HTTP $code" >&2; exit 1; }
until state=$(job) && [ "$(echo "$state" | field generation)" != "$before" ] && [ -n "$(echo "$state" | field finished_at)" ]
do sleep 1; done
t_ready=$(now)
[ -z "$(echo "$state" | field failed_stage)" ] || { echo "load failed: $state" >&2; exit 1; }
until [ -n "$(job | field usage_table_mtime)" ]; do sleep 1; done
t_usage=$(now)
kill $sampler
sleep 3; kill $watcher 2>/dev/null || true
state=$(job)
gen=$(echo "$state" | field generation)
store=$(docker exec "$fuseki" sh -c 'du -sm /fuseki/databases/* | sort -n | tail -1')
gcs=$(docker exec "$fuseki" sh -c 'grep -c "System.gc()" /tmp/gc.log || true')
python3 -c '
import json, sys
state = json.loads(sys.argv[1])
t0, t_ready, t_usage = map(float, sys.argv[2:5])
print(json.dumps({"label": sys.argv[5], "version": sys.argv[6], "file": sys.argv[7], "start": round(t0, 1), **state,
                  "upload_to_ready_s": round(t_ready - t0, 1), "upload_to_usage_table_s": round(t_usage - t0, 1),
                  "store": sys.argv[8], "fuseki_system_gc": int(sys.argv[9]),
                  "loadavg_before": sys.argv[10], "loadavg_after": sys.argv[11]}))
' "$state" "$t0" "$t_ready" "$t_usage" "$label" "$v" "$(basename "$file")" "$store" "$gcs" "$load_before" \
  "$(sysctl -n vm.loadavg)" | tee -a "$HERE/data/loads.jsonl"

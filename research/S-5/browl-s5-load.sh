#!/usr/bin/env bash
# Load an ontology into S-5b's browl stack for it through the admin upload, as an admin would (no reasoner), and record
# the job's stage times, the usage table's background build, disk use, and memory during the load and idle after it.
# Usage (from anywhere): research/S-5/browl-s5-load.sh <onto> <file> [reload]
# Starts the stack browl-s5-<onto> (browl-s5.sh), which must hold no ontology yet, and leaves it running. Writes
# research/S-5/data/s5b-browl-<onto>-{load.json,mem.tsv}. With `reload`, uploads the file again into the stack, which
# replaces the ontology it serves (a second load sample), and writes s5b-browl-<onto>-{load2.json,mem2.tsv}.
set -euo pipefail
onto=$1 file=$2 reload=${3:-}
HERE=$(cd "$(dirname "$0")" && pwd -P)
DATA=$HERE/data
DC="$HERE/browl-s5.sh $onto"
URL=http://localhost:8001
app=browl-s5-$onto-app-1 fuseki=browl-s5-$onto-fuseki-1 sandbox=browl-s5-$onto-sandbox-1
suffix=${reload:+2}
mem=$DATA/s5b-browl-$onto-mem$suffix.tsv
now() { python3 -c 'import time; print(f"{time.time():.3f}")'; }
job() { docker exec -i "$app" python - < "$HERE/browl-s5-job.py"; }
field() { python3 -c "import json, sys; v = json.load(sys.stdin)[sys.argv[1]]; print('' if v is None else v)" "$1"; }

mkdir -p "$DATA"
$DC up -d --wait >/dev/null
before=$(job | field generation)
[ -n "$reload" ] || [ -z "$before" ] || { echo "browl-s5-$onto already holds an ontology" >&2; exit 1; }
: > "$mem"
"$HERE/memsample.sh" "$mem" load "$app" "$fuseki" "$sandbox" & sampler=$!
trap 'kill $sampler 2>/dev/null || true' EXIT
sleep 3  # a few samples before the upload

t0=$(now)
code=$(curl -sS -o /dev/null -w '%{http_code}' -F reasoner=none -F "ontology=@$file" "$URL/_browl/admin/upload")
t_upload=$(now)
[ "$code" = 303 ] || { echo "upload refused: HTTP $code" >&2; exit 1; }
until state=$(job) && [ "$(echo "$state" | field generation)" != "$before" ] && [ -n "$(echo "$state" | field finished_at)" ]
do sleep 0.5; done
t_ready=$(now)
until [ "$(curl -sL -o /dev/null -w "%{http_code}" "$URL/")" = 200 ]; do sleep 0.2; done
t_serving=$(now)
until [ -n "$(job | field usage_table_mtime)" ]; do sleep 1; done
t_usage=$(now)
sleep 3
kill $sampler; wait $sampler 2>/dev/null || true

state=$(job)
[ -z "$(echo "$state" | field failed_stage)" ] || { echo "load failed: $state" >&2; exit 1; }
# Idle after the load: settle, then 20 s of samples.
sleep 30
"$HERE/memsample.sh" "$mem" idle-after-load "$app" "$fuseki" "$sandbox" & sampler=$!
sleep 20
kill $sampler; wait $sampler 2>/dev/null || true
trap - EXIT
disk=$(docker exec "$app" du -sm /fuseki/databases /data/derived /data/usages /data/uploads | awk '{print $1}' | paste -sd, -)

python3 - "$state" "$t0" "$t_upload" "$t_ready" "$t_serving" "$t_usage" "$disk" "$file" "$onto" > "$DATA/s5b-browl-$onto-load$suffix.json" <<'PY'
import json, sys
from datetime import datetime
state = json.loads(sys.argv[1])
t0, t_upload, t_ready, t_serving, t_usage = map(float, sys.argv[2:7])
store, derived, usages, uploads = map(int, sys.argv[7].split(","))
started = datetime.fromisoformat(state["started_at"]).timestamp()
finished = datetime.fromisoformat(state["finished_at"]).timestamp()
print(json.dumps({
    "onto": sys.argv[9], "file": sys.argv[8], "triples": state["triples"],
    "upload_request_s": round(t_upload - t0, 1),
    "job_s": round(finished - started, 1),
    "stage_s": {k: round(v, 1) for k, v in state["stage_seconds"].items()},
    "upload_to_ready_s": round(t_ready - t0, 1),
    "upload_to_serving_s": round(t_serving - t0, 1),
    "usage_table_build_s": round(state["usage_table_mtime"] - finished, 1),
    "usage_table_seen_s": round(t_usage - t0, 1),
    "disk_mb": {"store": store, "derived": derived, "usages": usages, "uploads": uploads},
}))
PY
cat "$DATA/s5b-browl-$onto-load$suffix.json"
python3 "$HERE/memsummary.py" "$mem"

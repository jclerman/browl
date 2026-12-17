#!/usr/bin/env bash
# Start P-21's stack (browl-p21.sh) and load an ontology into it through the admin upload, as an admin would (no
# reasoner), as S-5b's browl-s5-load.sh does; then wait for the usage table's background build, so measurements see
# every Usage tab served from it. Writes data/load-<label>.json (the job's state and timings).
# Usage (from anywhere; BROWL_SRC etc. as browl-p21.sh takes them): research/P-21/load.sh <file> <label>
set -euo pipefail
file=$1 label=$2
HERE=$(cd "$(dirname "$0")" && pwd -P)
URL=http://localhost:8002
app=browl-p21-app-1
now() { python3 -c 'import time; print(f"{time.time():.3f}")'; }
job() { docker exec -i "$app" python - < "$HERE/job.py"; }
field() { python3 -c "import json, sys; v = json.load(sys.stdin)[sys.argv[1]]; print('' if v is None else v)" "$1"; }

"$HERE/browl-p21.sh" up -d --wait >/dev/null 2>&1
before=$(job | field generation)
t0=$(now)
code=$(curl -sS -o /dev/null -w '%{http_code}' -F reasoner=none -F "ontology=@$file" "$URL/_browl/admin/upload")
[ "$code" = 303 ] || { echo "upload refused: HTTP $code" >&2; exit 1; }
until state=$(job) && [ "$(echo "$state" | field generation)" != "$before" ] && [ -n "$(echo "$state" | field finished_at)" ]
do sleep 1; done
t_ready=$(now)
[ -z "$(echo "$state" | field failed_stage)" ] || { echo "load failed: $state" >&2; exit 1; }
until [ -n "$(job | field usage_table_mtime)" ]; do sleep 1; done
t_usage=$(now)
state=$(job)
python3 -c '
import json, sys
state = json.loads(sys.argv[1])
t0, t_ready, t_usage = map(float, sys.argv[2:5])
print(json.dumps({"file": sys.argv[5], **state, "upload_to_ready_s": round(t_ready - t0, 1),
                  "upload_to_usage_table_s": round(t_usage - t0, 1)}))
' "$state" "$t0" "$t_ready" "$t_usage" "$(basename "$file")" | tee "$HERE/data/load-$label.json"

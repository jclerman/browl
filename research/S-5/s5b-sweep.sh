#!/usr/bin/env bash
# S-5b's client-count sweep for one tool and ontology, its stack loaded and running alone: pageload.py's whole pages
# (the background load's page mix and entities) from 1, 2, 4, 8, 16 and 32 clients, 30 s each, nothing else running,
# sampling each container's memory; for OLS4, also counting PostgreSQL's "too many clients" log lines at each level.
# Usage (from the repo root): research/S-5/s5b-sweep.sh browl|ols4 <onto>
# Needs research/S-5/data/s5b-iris-<onto>-background.txt (s5b-run.sh writes it). Writes
# research/S-5/data/s5b-<tool>-<onto>-{sweep.jsonl,sweep-mem.tsv}.
set -euo pipefail
tool=$1 onto=$2
HERE=$(cd "$(dirname "$0")" && pwd -P)
DATA=$HERE/data
PY=$(poetry env info -p)/bin/python
pre=$DATA/s5b-$tool-$onto
case $tool in
  browl) containers=(browl-s5-$onto-app-1 browl-s5-$onto-fuseki-1 browl-s5-$onto-sandbox-1) ;;
  ols4) containers=(ols4-ols4-postgres-1 ols4-ols4-backend-1 ols4-ols4-frontend-1) ;;
esac
iris=$DATA/s5b-iris-$onto-background.txt
[ -s "$iris" ]
too_many() { docker logs ols4-ols4-postgres-1 2>&1 | grep -c "too many clients" || true; }
for c in 1 2 4 8 16 32; do
  [ "$tool" = ols4 ] && before=$(too_many)
  "$HERE/memsample.sh" "$pre-sweep-mem.tsv" "sweep-$c" "${containers[@]}" & sampler=$!
  line=$("$PY" "$HERE/pageload.py" "$tool-page" "$onto" "$c" 30 "$iris" "sweep-$c")
  kill $sampler; wait $sampler 2>/dev/null || true
  if [ "$tool" = ols4 ]; then
    line=$(echo "$line" | python3 -c "import json, sys; r = json.load(sys.stdin); r['pg_too_many_clients'] = int(sys.argv[1]); print(json.dumps(r))" "$(($(too_many) - before))")
  fi
  echo "$line" | tee -a "$pre-sweep.jsonl"
  sleep 10
done
python3 "$HERE/memsummary.py" "$pre-sweep-mem.tsv"

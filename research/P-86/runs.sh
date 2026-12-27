#!/usr/bin/env bash
# The measured runs after the first two (load1, off1; README), in order, stopping if one fails or if the Docker VM's
# disk has less than 25 GB free, as a run needs up to 13 GB more. Runs in turns so that a drift in the host's speed
# doesn't favor one setting.
# Usage: research/P-86/runs.sh <file> <request list>
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
file=$1 urls=$2
one() {  # <label> <stop_serving>
  free=$(docker exec browl-p86-app-1 df -BG --output=avail /data | tail -1 | tr -dc 0-9)
  [ "$free" -ge 25 ] || { echo "only $free GB free in Docker's disk" >&2; exit 1; }
  "$HERE/run.sh" "$1" "$file" "$2" "$urls" > "$HERE/data/$1.run.log" 2>&1
}
one on1 true
FUSEKI_MEM_LIMIT=1536m one limit1 false
one on2 true
one off2 false

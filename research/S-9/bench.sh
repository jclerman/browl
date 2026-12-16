#!/bin/bash
# Host side: one fresh container per case, the same limits for every reasoner.
# usage: bench.sh NAME -- command...   (paths inside: /data, /data2, /bin2, /robot.jar, /out)
D=$(cd "$(dirname "$0")" && pwd)
R=$(cd "$D/.." && pwd)
name=$1; shift; [ "$1" = "--" ] && shift
mkdir -p "$D/out"
docker run --rm --name "s8-$name" --network none -e TMO="${TMO:-1800}" --cpus 8 --memory 6g --memory-swap 6g \
  -v "$D/data:/data:ro" -v "$R/P-29a/data/uberon.ofn:/data2/uberon.ofn:ro" \
  -v "$R/S-1/data/downloads/uberon.owl:/data2/uberon.owl:ro" -v "$D/bin/robot.jar:/robot.jar:ro" \
  -v "$D/bin:/bin2:ro" -v "$D:/scripts:ro" -v "$D/out:/out" \
  sabrina-bench /scripts/run_case.sh "$name" -- "$@"
printf '%s\trc=%s\t' "$name" "$(cat "$D/out/$name.rc")"
grep -E 'Elapsed|Maximum resident' "$D/out/$name.time" | sed 's/^\s*//' | tr '\n' '\t'; echo

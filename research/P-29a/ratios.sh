#!/usr/bin/env bash
# P-29a: how well gzip compresses an ontology in each syntax browl accepts (RDF/XML, Turtle, OWL Functional Syntax),
# to set the compressed upload's size cap from MAX_UPLOAD_BYTES.
# Usage: research/P-29a/ratios.sh <name> <source> [robot heap]; run from the repo root with robot.jar at
# .cache/robot.jar (`make robot-jar`). <source> is any syntax ROBOT reads; it's converted by ROBOT to each of the three
# (a file already at research/P-29a/data/<name>.<suffix> is reused). Results are appended to
# research/P-29a/data/results.tsv: name, syntax, bytes, then gzip's compressed bytes, ratio and seconds at levels 1, 6
# (gzip's default) and 9.
set -euo pipefail
name=$1 src=$2 heap=${3:-24g}
out=research/P-29a/data
mkdir -p "$out"
results="$out/results.tsv"
[ -f "$results" ] || printf 'name\tsyntax\tbytes\tgz1\tratio1\ts1\tgz6\tratio6\ts6\tgz9\tratio9\ts9\n' > "$results"
now() { python3 -c 'import time; print(time.time())'; }
for pair in owl:owl ttl:ttl ofn:ofn; do
  suffix=${pair%%:*} format=${pair##*:}
  file="$out/$name.$suffix"
  if [ ! -f "$file" ]; then
    t0=$(now)
    java "-Xmx$heap" -jar .cache/robot.jar convert --input "$src" --format "$format" --output "$file.tmp"
    /bin/mv -f "$file.tmp" "$file"
    echo "$name: robot convert to $suffix: $(python3 -c "print(f'{$(now) - $t0:.0f}')") s"
  fi
  bytes=$(stat -L -f %z "$file")
  row="$name\t$suffix\t$bytes"
  for level in 1 6 9; do
    t0=$(now)
    gz=$(gzip "-$level" -c "$file" | wc -c | tr -d ' ')
    secs=$(python3 -c "print(f'{$(now) - $t0:.1f}')")
    row="$row\t$gz\t$(python3 -c "print(f'{$bytes / $gz:.1f}')")\t$secs"
  done
  printf "$row\n" | tee -a "$results"
done

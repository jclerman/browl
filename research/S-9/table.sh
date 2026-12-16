#!/bin/bash
# usage: table.sh GLOB  -> Markdown rows: case | wall | peak RSS GB | CPU s (user + sys) | exit | strategy log
O=$(cd "$(dirname "$0")" && pwd)/out
echo "| case | wall | peak RSS (GB) | CPU (s) | exit | strategy log |"; echo "|---|---|---|---|---|---|"
for t in "$O"/$1.time; do
  n=$(basename "$t" .time)
  w=$(grep Elapsed "$t" | awk '{print $NF}')
  r=$(grep 'Maximum resident' "$t" | awk '{printf "%.2f", $NF/1048576}')
  c=$(awk '/User time|System time/{s+=$NF} END{printf "%.1f", s}' "$t")
  st=$(grep -ho 'HermiT existential strategy: [A-Z_]*' "$O/$n.stdout" "$O/$n.stderr" 2>/dev/null | head -1)
  echo "| $n | $w | $r | $c | $(cat "$O/$n.rc") | ${st:--} |"
done

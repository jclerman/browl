#!/usr/bin/env bash
# Sample a stack's containers every ~2 s until killed, appending to <out.tsv>: time, phase, container, CPU % (docker
# stats, of one core), and the cgroup's anon, file and memory.current in bytes (memory.stat; S-6 reads anon, not
# docker stats, as the store's mapped pages count in the latter).
# Usage: research/jena-6.4.0/sample.sh <project> <phase> <out.tsv> &
set -u
project=$1 phase=$2 out=$3
while :; do
  now=$(date +%s)
  docker stats --no-stream --format '{{.Name}}\t{{.CPUPerc}}' 2>/dev/null | grep "^$project-" |
    while IFS=$'\t' read -r name cpu; do
      m=$(docker exec "$name" sh -c 'grep -E "^(anon|file) " /sys/fs/cgroup/memory.stat | cut -d" " -f2 | tr "\n" "\t";
        cat /sys/fs/cgroup/memory.current' 2>/dev/null) || continue
      printf '%s\t%s\t%s\t%s\t%s\n' "$now" "$phase" "${name#"$project"-}" "${cpu%\%}" "$m"
    done >> "$out"
  sleep 1
done

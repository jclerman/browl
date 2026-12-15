#!/usr/bin/env bash
# Sample containers' memory once a second until killed: `docker stats`, and the cgroup's anonymous memory (memory.stat's
# `anon`, which leaves out the page cache; S-6). Appends `phase, container, MemUsage, anon bytes` lines to <out>.
# Usage: research/S-5/memsample.sh <out.tsv> <phase> <container...>
set -uo pipefail
out=$1 phase=$2
shift 2
while :; do
  docker stats --no-stream --format '{{.Name}}	{{.MemUsage}}' "$@" 2>/dev/null | while IFS=$'\t' read -r name usage; do
    anon=$(docker exec "$name" sh -c "grep '^anon ' /sys/fs/cgroup/memory.stat" 2>/dev/null | cut -d' ' -f2)
    [[ $anon =~ ^[0-9]+$ ]] || anon=
    printf '%s\t%s\t%s\t%s\n' "$phase" "$name" "$usage" "${anon:-}" >> "$out"
  done
  sleep 1
done

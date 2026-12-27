#!/usr/bin/env bash
# Every ~2 s until killed, print as TSV for a container's main process and its open files: the time; its resident
# memory, and the anonymous part of it, in kB (/proc/1/status); how many deleted files it has mapped; and the deleted
# files it has open, as `<bytes allocated>:<path>` separated by spaces: disk that `du` doesn't see.
# As root with every capability, as uvicorn's own user can't read its /proc/1/fd.
# Usage: research/P-86/held.sh <container> > <out.tsv> &
exec docker exec --privileged -u 0 "$1" sh -c 'while :; do
  held=$(ls -l /proc/1/fd 2>/dev/null | sed -n "s|.* \([0-9]*\) -> \(/.*\) (deleted)$|\1 \2|p" | while read -r fd path; do
    blocks=$(stat -L -c %b "/proc/1/fd/$fd" 2>/dev/null) && [ "$blocks" -gt 2000 ] && printf "%s:%s " $((blocks * 512)) "$path"
  done)
  printf "%s\t%s\t%s\t%s\t%s\n" "$(date +%s)" "$(sed -n "s/^VmRSS:[^0-9]*\([0-9]*\).*/\1/p" /proc/1/status)" \
    "$(sed -n "s/^RssAnon:[^0-9]*\([0-9]*\).*/\1/p" /proc/1/status)" \
    "$(grep -c "(deleted)$" /proc/1/maps)" "$held"
  sleep 2
done'

#!/usr/bin/env bash
# The loads, interleaved: for each <version>:<onto>:<label> given, in order, stop every other stack of this comparison,
# then load.sh. Usage: research/jena-6.4.0/loads.sh 62:nc:nc-62-1 64:nc:nc-64-1 ...
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
NC=$HERE/../S-3/data/ncbitaxon.owl
UB=$HERE/../S-1/data/downloads/uberon.owl
for run in "$@"; do
  IFS=: read -r v onto label <<< "$run"
  for s in 62:ub 62:nc 64:ub 64:nc; do
    [ "$s" = "$v:$onto" ] || "$HERE/stack.sh" "${s%:*}" "${s#*:}" stop >/dev/null 2>&1
  done
  file=$UB
  [ "$onto" = nc ] && file=$NC
  echo "$(date '+%H:%M:%S') start $label" >&2
  "$HERE/load.sh" "$v" "$onto" "$file" "$label" >/dev/null
  echo "$(date '+%H:%M:%S') done $label" >&2
done

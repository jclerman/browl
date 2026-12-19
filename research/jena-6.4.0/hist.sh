#!/usr/bin/env bash
# What Fuseki's heap holds during S-4's name-dictionary query: recreate the stack's Fuseki alone (browl's setting:
# jetty.xml, 1 GiB heap, 128 MB direct cap), start P-3's bulk queries, and DELAY seconds (default 20) into the
# dictionary query take `jcmd GC.heap_info` and a class histogram of live objects (`jcmd GC.class_histogram`, which
# runs a full GC first, so the query's timing isn't measured here). Outputs data/s6/<label>.{histo,heap,bulk}.txt.
# FUSEKI_IMAGE and S6_JCMD_IMAGE as s6.sh takes them.
# Usage (from the repo's root, browl-s6-jcmd built): research/jena-6.4.0/hist.sh <62|64> <ub|nc> <label>
set -euo pipefail
v=$1 onto=$2 label=$3
HERE=research/jena-6.4.0
out=$HERE/data/s6/$label
for s in 62:ub 62:nc 64:ub 64:nc; do
  [ "$s" = "$v:$onto" ] || "$HERE/stack.sh" "${s%:*}" "${s#*:}" stop >/dev/null 2>&1
done
project=browl-j$v-$onto
C=$project-fuseki-1
"$HERE/stack.sh" "$v" "$onto" stop app >/dev/null 2>&1
"$HERE/stack.sh" "$v" "$onto" up -d --wait --force-recreate --no-deps fuseki >/dev/null 2>&1
dataset=$(docker exec "$C" ls /fuseki/databases | sort -t- -k2 -n | tail -1)
docker run --rm --network "${project}_default" -v "$PWD/research:/r:ro" "browl-jena$v-app" \
  python /r/P-3/pageload.py "$dataset" bulk > "$out.bulk.txt" 2>&1 &
bulk=$!
sleep "${DELAY:-20}"
jcmd() { docker run --rm --pid=container:"$C" "${S6_JCMD_IMAGE:-browl-s6-jcmd}" jcmd 1 "$@"; }
jcmd GC.heap_info > "$out.heap.txt" 2>&1
jcmd GC.class_histogram > "$out.histo.txt" 2>&1
jcmd GC.heap_info >> "$out.heap.txt" 2>&1
wait $bulk
cat "$out.bulk.txt"

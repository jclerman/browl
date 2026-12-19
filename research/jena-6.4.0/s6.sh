#!/usr/bin/env bash
# S-6's Fuseki memory measurements (research/S-6/run.sh) on this comparison's stacks, interleaved: for each
# <version>:<onto>:<arm>:<label> given, in order, stop every other stack and this one's app (S-6 measures Fuseki alone),
# then run S-6's run.sh on the stack's Fuseki with the arm's setting, outputs in data/s6/. Arms:
#   pool:      browl's setting, S-6's recommended one: the image's jetty.xml, -XX:MaxDirectMemorySize=128m, 1 GiB heap.
#   nojetty:   Fuseki's own server setup (--port, no jetty.xml), with browl's -XX:MaxDirectMemorySize=128m.
#   default:   Fuseki's own server setup and no direct-memory cap: S-6's `default` arm.
#   pool768, pool896: `pool` with a 768 MiB or 896 MiB heap, for heap pressure.
#   poolcoh, pool768coh: `pool` and `pool768` with compact object headers (-XX:+UseCompactObjectHeaders, Java 25+).
# FUSEKI_IMAGE and S6_JCMD_IMAGE, if set, pick other images for Fuseki and jcmd (the Java 25 variant; README).
# The dataset is the stack's loaded generation's (gen-N); the IRI samples are S-6's (P-3's for NCBITaxon, S-5's for
# Uberon). Run from the repo's root. Usage: research/jena-6.4.0/s6.sh 62:nc:pool:nc-62-pool-1 ...
set -euo pipefail
HERE=research/jena-6.4.0
for run in "$@"; do
  IFS=: read -r v onto arm label <<< "$run"
  for s in 62:ub 62:nc 64:ub 64:nc; do
    [ "$s" = "$v:$onto" ] || "$HERE/stack.sh" "${s%:*}" "${s#*:}" stop >/dev/null 2>&1
  done
  project=browl-j$v-$onto
  # S-6's run.sh recreates Fuseki: never the developer's own stack (project browl).
  case $project in browl-j6[24]-ub | browl-j6[24]-nc) ;; *) echo "s6.sh: bad project $project" >&2; exit 2 ;; esac
  "$HERE/stack.sh" "$v" "$onto" stop app >/dev/null 2>&1
  "$HERE/stack.sh" "$v" "$onto" up -d --wait --no-deps fuseki >/dev/null 2>&1
  dataset=$(docker exec "$project-fuseki-1" ls /fuseki/databases | sort -t- -k2 -n | tail -1)
  if [ "$onto" = nc ]; then iris=research/P-3/data/iris.txt; else iris=research/S-5/data/iris-uberon.txt; fi
  case $arm in
    pool) setting=(JETTY=1 OPTS=-XX:MaxDirectMemorySize=128m) ;;
    pool768) setting=(JETTY=1 OPTS=-XX:MaxDirectMemorySize=128m HEAP=768m) ;;
    pool896) setting=(JETTY=1 OPTS=-XX:MaxDirectMemorySize=128m HEAP=896m) ;;
    poolcoh) setting=(JETTY=1 "OPTS=-XX:MaxDirectMemorySize=128m -XX:+UseCompactObjectHeaders") ;;
    pool768coh) setting=(JETTY=1 "OPTS=-XX:MaxDirectMemorySize=128m -XX:+UseCompactObjectHeaders" HEAP=768m) ;;
    nojetty) setting=(OPTS=-XX:MaxDirectMemorySize=128m) ;;
    default) setting=() ;;
    *) echo "unknown arm $arm" >&2; exit 2 ;;
  esac
  echo "$(date '+%H:%M:%S') start $label ($dataset) loadavg $(sysctl -n vm.loadavg)" >&2
  env ${setting[@]+"${setting[@]}"} S6_COMPOSE="$HERE/stack.sh $v $onto" S6_CONTAINER="$project-fuseki-1" \
    S6_NETWORK="${project}_default" S6_APP_IMAGE="browl-jena$v-app" S6_DATA="$HERE/data/s6" \
    research/S-6/run.sh "$label" "$dataset" "$iris" > /dev/null
  echo "$(date '+%H:%M:%S') done $label loadavg $(sysctl -n vm.loadavg)" >&2
done

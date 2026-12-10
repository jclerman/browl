#!/bin/bash
# P-35: renders and worker start-up under less CPU, and with busy loops alongside (README.md). Run from anywhere.
set -eu
cd "$(dirname "$0")/../.."
D=/work/research/P-35/data
JOPTS="-XX:+UseSerialGC -XX:TieredStopAtLevel=1 -XX:ReservedCodeCacheSize=32m -Xss512k"
run() { # label cpus hogs
  local hog=""; for _ in $(seq 1 "$3"); do hog="$hog python -c 'while 1: pass' & "; done
  docker run --rm --cpus="$2" --memory=4g -v "$PWD/research/P-35:/work/research/P-35" browl-p35 sh -c \
    "$hog python /work/research/P-35/boundary.py $D/uberon.pickle $D/hpo.pickle $D/uberon-largest.pickle $D/hpo-largest.pickle $D/synthetic.pickle --runs 3 --label throttle-$1 > /dev/null 2>&1; echo boundary-done-$1"
  docker run --rm --cpus="$2" --memory=4g -v "$PWD/research/P-35:/work/research/P-35" -e JAVA_TOOL_OPTIONS="$JOPTS" browl-p35 sh -c \
    "$hog python /work/research/P-35/startup.py --runs 5 --heap 64m" > research/P-35/data/throttle-$1-startup.txt 2>&1
  echo "startup-done-$1"
}
run cpu1 1 0
run cpu05 0.5 0
run cpu2-hog2 2 2
run cpu1-hog2 1 2
echo ALL-DONE

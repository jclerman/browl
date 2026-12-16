#!/bin/bash
# Downloads the test ontologies and builds SABRINA and the ROBOT branch, all in Docker.
# Uberon comes from S-1 (uberon.owl) and P-29a (uberon.ofn); run their fetch steps first.
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$D/data" "$D/bin" "$D/src"

curl -sSfL -o "$D/data/cl-basic.owl" http://purl.obolibrary.org/obo/cl/releases/2026-11-13/cl-basic.owl
curl -sSfL -o "$D/data/doid-merged.owl" http://purl.obolibrary.org/obo/doid/releases/2026-11-30/doid-merged.owl

# Image with GNU time, rdflib and the Lean toolchain SABRINA needs (3.85 GB).
docker build -t sabrina-bench "$D"

# SABRINA at the commit the note tested: v1.4.8 plus one commit.
[ -d "$D/src/sabrina" ] || git clone -q https://github.com/TheHugoHypothesis/sabrina-reasoner.git "$D/src/sabrina"
git -C "$D/src/sabrina" checkout -q 106a4600a7dffea1724164a6bb47d600310142a2
docker run --rm -v "$D/src/sabrina:/home/bench/repo" -v "$D/bin:/out" -w /home/bench/repo sabrina-bench \
  bash -c 'lake build sabrina-query && cp .lake/build/bin/sabrina-query /out/'

# ROBOT with the HermiT strategy options: jclerman/robot@5efe3ef.
[ -d "$D/src/robot" ] || git clone -q -b option-to-configure-hermit-strategy https://github.com/jclerman/robot.git "$D/src/robot"
docker run --rm -v "$D/src/robot:/src" -w /src maven:3.9-eclipse-temurin-11 mvn -q -DskipTests package
cp "$D/src/robot/bin/robot.jar" "$D/bin/robot.jar"

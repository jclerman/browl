#!/usr/bin/env bash
# Copy the developer's stack's loaded ontology (Compose project browl's volumes data, jobs and fuseki) into P-24b's
# (browl-p24b_*), so both serve the same store and derived database. The source stack is paused during the copy, so no
# write lands mid-copy, and unpaused after. P-24b's stack must be stopped.
# Usage (from the repo root): research/P-24b/clone-volumes.sh
set -euo pipefail
src=(browl-app-1 browl-fuseki-1)
docker pause "${src[@]}" >/dev/null
trap 'docker unpause "${src[@]}" >/dev/null' EXIT
for v in data jobs fuseki; do
  docker volume create "browl-p24b_$v" >/dev/null
  docker run --rm -v "browl_$v:/from:ro" -v "browl-p24b_$v:/to" busybox sh -c 'rm -rf /to/* && cp -a /from/. /to/'
  echo "copied browl_$v"
done

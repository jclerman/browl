#!/usr/bin/env bash
# Copy a running stack's loaded ontology (its volumes data, jobs and fuseki: the store, derived database and job state)
# into P-24b's (browl-p24b_*), so both serve the same ontology. The source's app and Fuseki are paused during the copy,
# so no write lands mid-copy, and unpaused after. P-24b's stack must be stopped. The volumes get Compose's labels, so
# `p24b.sh down -v` removes them.
# Usage (from the repo root): research/P-24b/clone-volumes.sh [project]   # the source's Compose project; default browl
set -euo pipefail
src=${1:-browl}
dst=browl-p24b
containers=("$src-app-1" "$src-fuseki-1")
docker pause "${containers[@]}" >/dev/null
trap 'docker unpause "${containers[@]}" >/dev/null' EXIT
for v in data jobs fuseki; do
  docker volume rm "${dst}_$v" >/dev/null 2>&1 || true
  docker volume create --label "com.docker.compose.project=$dst" --label "com.docker.compose.volume=$v" \
    "${dst}_$v" >/dev/null
  docker run --rm -v "${src}_$v:/from:ro" -v "${dst}_$v:/to" busybox cp -a /from/. /to/
  echo "copied ${src}_$v"
done

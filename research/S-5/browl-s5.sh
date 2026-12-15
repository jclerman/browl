#!/usr/bin/env bash
# Run Docker Compose on one of S-5b's browl stacks: the repo's docker-compose.yml as Compose project browl-s5-<onto>,
# so each ontology keeps its own volumes (browl-s5-<onto>_*), as browl serves one ontology per site. Images are built
# from the checkout; the app is on port 8001, with browl-s5.env's settings (sign-in off) in place of the repo's .env.
# The developer's own stack (project browl) is untouched. Run one stack at a time.
# Usage (any directory): research/S-5/browl-s5.sh <onto> <compose command...>, e.g. `uberon up -d --build`.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
onto=$1
shift
export BROWL_ENV_FILE=$HERE/browl-s5.env BROWL_PORT=8001
exec docker compose --project-directory "$HERE/../.." -f "$HERE/../../docker-compose.yml" -p "browl-s5-$onto" "$@"

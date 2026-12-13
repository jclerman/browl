#!/usr/bin/env bash
# Runs `browl demo` against real Docker and checks it (#241): the demo ontology is served, with an entity's axioms, on
# localhost only, with authentication off, from the demo's own Compose project and volumes; then removes the demo and
# checks its volumes are gone. The images are BROWL_IMAGE_TAG's, else the installed browl's version. Usage:
# scripts/check-demo.sh PORT BROWL..., BROWL... being the command to run, e.g. `browl` or `.venv/bin/browl`. It stops if
# a demo exists already, as it removes the demo afterwards. CI runs it on the images it built, and tests/test_cli.py on
# the published ones. The project and paths are browl/cli.py's DEMO_PROJECT and browl/routes.py's ROUTES, and the API's
# entity axioms, under the default reserved prefix.

set -euo pipefail

if [ $# -lt 2 ]; then
    echo "usage: $0 PORT BROWL..." >&2
    exit 2
fi
port=$1
shift
browl=("$@")
project=browl-demo
base=http://127.0.0.1:$port

volumes() {
    docker volume ls --quiet --filter "label=com.docker.compose.project=$project" | sort | tr '\n' ' '
}

if [ -n "$(docker compose ls --all --quiet --filter "name=^$project\$")" ] || [ -n "$(volumes)" ]; then
    echo "A demo exists already; remove it with \`browl demo --down\` first" >&2
    exit 1
fi

stop() {
    local status=$?
    if [ "$status" -ne 0 ]; then docker compose -p "$project" logs || true; fi
    "${browl[@]}" demo --down
    exit "$status"
}
trap stop EXIT

set -x
"${browl[@]}" demo --no-browser --port "$port"

grep -q '"Companion Animals Ontology"' <<<"$(curl -fsS "$base/_browl/api/v1/ontology")"
# An entity's axioms, which the render workers read with the OWLAPI, in the image's Java runtime (#266).
pets=https://example.org/pets
grep -Fq "\"manchester\":\"<$pets/Dog> SubClassOf <$pets/eats> some <$pets/PetFood>\"" \
    <<<"$(curl -fsS "$base/_browl/api/v1/entity/axioms?iri=$pets/Dog")"
# The site's root redirects to the demo ontology's home page (#259).
test "$(curl -sS -o /dev/null -w '%{http_code} %{redirect_url}' "$base/")" = "302 $base/example.org/pets"
# Authentication is off: the upload page answers, rather than redirecting to sign-in.
test "$(curl -sS -o /dev/null -w '%{http_code}' "$base/_browl/admin/upload")" = 200
test "$(docker compose -p "$project" port app 8000)" = "127.0.0.1:$port"
test "$(volumes)" = "${project}_data ${project}_fuseki ${project}_jobs ${project}_sandbox "

trap - EXIT
"${browl[@]}" demo --down
test -z "$(volumes)"

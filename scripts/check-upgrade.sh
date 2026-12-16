#!/usr/bin/env bash
# Checks an upgrade from the latest release (P-64): starts its published images with its own packaged compose file,
# loads the demo ontology with ELK, then switches the same Compose project, volumes kept, to the images under test with
# this checkout's packaged compose file, and checks that the ontology is still served, with a download whose ETag is
# its SHA-256, and that a new upload, reasoned in the sandbox, loads. Usage: scripts/check-upgrade.sh TAG PORT: TAG
# names the images under test, ghcr.io/jclerman/browl:TAG and ghcr.io/jclerman/browl-fuseki:TAG, which must be present
# locally; PORT is the app's host port. The release is the one GitHub marks latest (not a draft or pre-release), found
# with gh. It removes its Compose project and volumes at the end, so it stops if they exist already. CI runs it after a
# push to main.

set -euo pipefail
cd "$(dirname "$0")/.."

if [ $# -ne 2 ]; then
    echo "usage: $0 TAG PORT" >&2
    exit 2
fi
tag=$1
port=$2
project=browl-upgrade-check
base=http://localhost:$port
new_file=$PWD/browl/deploy/docker-compose.yml

volumes() {
    docker volume ls --quiet --filter "label=com.docker.compose.project=$project"
}

if [ -n "$(docker compose ls --all --quiet --filter "name=^$project\$")" ] || [ -n "$(volumes)" ]; then
    echo "Compose project $project exists already; remove it and its volumes first" >&2
    exit 1
fi

release=$(gh release view --json tagName --jq .tagName)
echo "Upgrading from $release to the images tagged $tag"

work=$(mktemp -d)
git show "$release:browl/deploy/docker-compose.yml" > "$work/old.yml"
printf 'BASE_URL=%s/\nAUTH_DISABLED=true\nBROWL_PORT=%s\n' "$base" "$port" > "$work/.env"
cat > "$work/upgrade.ttl" <<'EOF'
@prefix dcterms: <http://purl.org/dc/terms/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<https://example.org/upgrade> a owl:Ontology ;
    dcterms:title "Upgrade Check Ontology"@en .

<https://example.org/upgrade/A> a owl:Class .
<https://example.org/upgrade/B> a owl:Class ;
    rdfs:subClassOf <https://example.org/upgrade/A> .
EOF

# Compose on the project, with FILE, then the rest of the arguments; the settings are $work/.env.
compose() {
    local file=$1
    shift
    docker compose -p "$project" --project-directory "$work" -f "$file" "$@"
}

stop() {
    local status=$?
    if [ "$status" -ne 0 ]; then compose "$new_file" logs || true; fi
    compose "$new_file" down --volumes --remove-orphans
    rm -rf "$work"
    exit "$status"
}
trap stop EXIT

# Uploads FILE, to be reasoned with ELK, in the sandbox.
upload() {
    local code
    code=$(curl -sS -o "$work/response" -w '%{http_code}' -H 'Accept: application/json' \
        -F reasoner=elk -F "ontology=@$1" "$base/_browl/admin/upload")
    if [ "$code" != 303 ]; then
        echo "The upload of $1 was refused (HTTP $code): $(cat "$work/response")" >&2
        return 1
    fi
}

# Waits up to 4 min for the ontology the API serves to have TITLE.
wait_for() {
    for _ in $(seq 120); do
        if curl -fsS "$base/_browl/api/v1/ontology" 2>/dev/null | grep -Fq "\"$1\""; then
            return
        fi
        sleep 2
    done
    echo "The ontology $1 wasn't served" >&2
    return 1
}

# The demo ontology, with an entity's axioms, which the render workers read with the OWLAPI.
check_pets() {
    local pets=https://example.org/pets
    wait_for "Companion Animals Ontology"
    grep -Fq "\"manchester\":\"<$pets/Dog> SubClassOf <$pets/eats> some <$pets/PetFood>\"" \
        <<< "$(curl -fsS "$base/_browl/api/v1/entity/axioms?iri=$pets/Dog")"
}

# The served ontology's download, whose ETag is the SHA-256 of its bytes: for the release's load, as startup records
# it for a load stored before hashes were (P-61).
check_download() {
    local etag sum hasher=(sha256sum)
    curl -fsS -D "$work/headers" -o "$work/served" -H 'Accept-Encoding: identity' "$base/_browl/download/served"
    etag=$(tr -d '\r' < "$work/headers" | sed -n 's/^[Ee][Tt][Aa][Gg]: *//p')
    if ! command -v sha256sum > /dev/null; then hasher=(shasum -a 256); fi  # macOS's
    sum=$("${hasher[@]}" < "$work/served" | cut -d' ' -f1)
    if ! grep -Eq '^"[0-9a-f]{64}"$' <<< "$etag" || [ "$etag" != "\"$sum\"" ]; then
        echo "The served ontology's ETag, $etag, isn't the SHA-256 of its bytes, $sum" >&2
        return 1
    fi
}

echo "== Start $release and load the demo ontology"
BROWL_IMAGE_TAG=$release compose "$work/old.yml" pull --quiet
BROWL_IMAGE_TAG=$release compose "$work/old.yml" up -d --pull never --wait --wait-timeout 180
upload browl/deploy/pets.ttl
check_pets

echo "== Switch to the images tagged $tag, keeping the volumes"
BROWL_IMAGE_TAG=$tag compose "$new_file" up -d --pull never --wait --wait-timeout 180
compose "$new_file" exec -T app test -d /data/uploads/outbox
check_pets
check_download

echo "== Load another ontology"
upload "$work/upgrade.ttl"
wait_for "Upgrade Check Ontology"
echo "The upgrade from $release passed, in ${SECONDS}s"

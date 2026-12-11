#!/usr/bin/env bash
# Fail if any of the images named exists, so the release workflow never overwrites a version's images. Usage, with
# `docker login` done for the registry:
#   scripts/require-new-images.sh IMAGE:TAG...
#   scripts/require-new-images.sh --allow-same IMAGE:TAG DIGEST...
# With --allow-same it passes too if IMAGE:TAG is already an index of just the images IMAGE@DIGEST... (each an image,
# or an index with its attestations, as pushed by digest), so tagging can be re-run after it failed partway; it prints
# "IMAGE:TAG exists already, with the same images" then. Fails too on any other error from the registry, as it can't
# tell then.

set -euo pipefail

usage() {
    echo "usage: $0 IMAGE:TAG... | --allow-same IMAGE:TAG DIGEST..." >&2
    exit 2
}

# Whether an image exists; exits if the registry's error doesn't say it's absent.
exists() {
    local error
    if error=$(docker buildx imagetools inspect "$1" 2>&1 >/dev/null); then
        return 0
    fi
    # GHCR denies access to a package that doesn't exist yet. Safe to take as absent here, logged in with write access:
    # if the package existed and the token couldn't read it, pushing would fail.
    if grep -Eqi 'not found|denied|403|unauthorized' <<< "$error"; then
        return 1
    fi
    echo "Can't tell whether $1 exists: $error" >&2
    exit 1
}

# The digests of the manifests an index lists, sorted; none for an image.
manifests() {
    docker buildx imagetools inspect --raw "$1" | jq -r '.manifests[]?.digest' | sort
}

if [ "${1-}" = --allow-same ]; then
    if [ $# -lt 3 ]; then usage; fi
    image=$2
    shift 2
    if ! exists "$image"; then
        echo "$image doesn't exist yet"
        exit 0
    fi
    # Each digest's manifests if it's an index, else the digest itself.
    expected=$(for digest in "$@"; do
        parts=$(manifests "${image%:*}@$digest")
        echo "${parts:-$digest}"
    done | sort)
    if [ "$(manifests "$image")" != "$expected" ]; then
        echo "$image exists already, with other images" >&2
        exit 1
    fi
    echo "$image exists already, with the same images"
    exit 0
fi

if [ $# -eq 0 ]; then usage; fi
for image in "$@"; do
    if exists "$image"; then
        echo "$image exists already" >&2
        exit 1
    fi
    echo "$image doesn't exist yet"
done

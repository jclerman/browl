#!/usr/bin/env bash
# Fail if any of the images named exists, so the release workflow never overwrites a version's images. Usage:
# scripts/require-new-images.sh IMAGE:TAG..., with `docker login` done for the registry. Fails too if the registry's
# answer isn't "not found" (e.g. no access), as it can't tell then.

set -euo pipefail

for image in "$@"; do
    if error=$(docker buildx imagetools inspect "$image" 2>&1 >/dev/null); then
        echo "$image exists already" >&2
        exit 1
    elif ! grep -q 'not found' <<< "$error"; then
        echo "Can't tell whether $image exists: $error" >&2
        exit 1
    fi
    echo "$image doesn't exist yet"
done

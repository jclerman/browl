#!/bin/sh
# Print browl's version from git as poetry-dynamic-versioning computes it (pyproject.toml), for builds without Poetry
# (docs/CODING-STANDARDS.md, Versions). tests/test_version.py checks that the two agree: change them together.

set -e
cd "$(dirname "$0")/.."

# No git, no checkout (a source tarball), or one git refuses (owned by another user): the images' default version.
if ! git rev-parse --verify --quiet HEAD >/dev/null 2>&1; then
    echo "version.sh: not in a usable git checkout, so browl's version is 0.0.0+unknown" >&2
    echo 0.0.0+unknown
    exit 0
fi

# Each step as the plugin's (dunamai's from_git, with highest-tag) does it.
commit=$(git -c log.showsignature=false log -n 1 --format=%h)
case $(git describe --always --dirty) in
    *-dirty) dirty=dirty ;;
    *) dirty='' ;;
esac
# The highest release tag (X.Y.Z) merged into HEAD, wherever it is in the history.
tag=$(git for-each-ref --merged HEAD --format='%(refname:strip=2)' refs/tags/ |
    grep -Ex '[0-9]+\.[0-9]+\.[0-9]+' | sort -t . -k 1,1n -k 2,2n -k 3,3n | tail -n 1)
if [ -n "$tag" ]; then
    distance=$(git rev-list --count "refs/tags/$tag..HEAD")
else
    # No release tag, e.g. in a shallow clone: the plugin counts every commit from 0.0.0.
    tag=0.0.0
    distance=$(git rev-list --count HEAD)
fi

if [ "$distance" -eq 0 ]; then
    echo "$tag${dirty:++$dirty}"
else
    echo "$tag.post$distance.dev0+g$commit${dirty:+.$dirty}"
fi

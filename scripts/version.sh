#!/bin/sh
# Print browl's version from git as poetry-dynamic-versioning computes it (pyproject.toml), for builds without Poetry
# (docs/CODING-STANDARDS.md, Versions). tests/test_version.py checks that the two agree: change them together.

set -e
cd "$(dirname "$0")/.."
# shellcheck source=scripts/tag-grammar.sh
. scripts/tag-grammar.sh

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
# The highest release tag (X.Y.Z, or a pre-release's X.Y.ZaN, bN or rcN) merged into HEAD, wherever it is in the
# history, in PEP 440's order. sed puts a sort key before each: X.Y.Z, the stage (a 0, b 1, rc 2, a final 3), N.
tag=$(git for-each-ref --merged HEAD --format='%(refname:strip=2)' refs/tags/ |
    grep -Ex "$RELEASE_TAG" |
    sed -E -e 's/^[0-9.]+$/&.3.0 &/' -e 's/^([0-9.]+)a([0-9]+)$/\1.0.\2 &/' -e 's/^([0-9.]+)b([0-9]+)$/\1.1.\2 &/' \
        -e 's/^([0-9.]+)rc([0-9]+)$/\1.2.\2 &/' |
    sort -t . -k 1,1n -k 2,2n -k 3,3n -k 4,4n -k 5,5n | tail -n 1 | cut -d ' ' -f 2)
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

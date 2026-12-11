#!/bin/sh
# Check a GitHub release's tag, and decide whether its images get `latest`. Usage: scripts/release-tag.sh TAG
# PRERELEASE, the release's tag and its pre-release flag (true or false). Fails unless the tag is a release's (X.Y.Z,
# or a pre-release's X.Y.ZaN, bN or rcN) and the flag agrees with it, so neither puts `latest` on a pre-release. Then
# prints latest=true, for $GITHUB_OUTPUT, if the tag is the highest release that isn't a pre-release among this
# checkout's tags (fetch them first), else latest=false: a hotfix to an older line doesn't move `latest`.

set -eu
cd "$(dirname "$0")/.."
# shellcheck source=scripts/tag-grammar.sh
. scripts/tag-grammar.sh

if [ $# -ne 2 ]; then
    echo "usage: $0 TAG PRERELEASE" >&2
    exit 2
fi
tag=$1
prerelease=$2

# Whether all of $1, one line, matches the extended regular expression $2.
matches() {
    case $1 in *'
'*) return 1 ;;
    esac
    printf '%s\n' "$1" | grep -Exq "$2"
}

if ! matches "$tag" "$RELEASE_TAG"; then
    echo "$tag isn't a release tag (X.Y.Z, or X.Y.ZaN, bN or rcN)" >&2
    exit 1
fi
if matches "$tag" "$FINAL_TAG"; then tagged=false; else tagged=true; fi
if [ "$prerelease" != "$tagged" ]; then
    echo "The release's pre-release flag ($prerelease) doesn't match its tag, $tag" >&2
    exit 1
fi

highest=$(git tag --list | grep -Ex "$FINAL_TAG" | sort -t . -k 1,1n -k 2,2n -k 3,3n | tail -n 1)
if [ "$prerelease" = false ] && [ "$tag" = "$highest" ]; then latest=true; else latest=false; fi
echo "latest=$latest"
echo "latest: $latest (the highest release: ${highest:-none})" >&2

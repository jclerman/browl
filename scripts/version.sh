#!/bin/sh
# Print browl's version, from git, as poetry-dynamic-versioning computes it (pyproject.toml), for the hosts that build
# images without Poetry (`make up`, CI). tests/test_version.py checks that the two agree. Between releases, e.g.
# 0.1.0.post25.dev0+g2b1c719: 25 commits after the release tag 0.1.0, at commit 2b1c719; with .dirty after it when
# tracked files have uncommitted changes.

set -e
cd "$(dirname "$0")/.."

# With every tag excluded, describe gives the commit, and -dirty if tracked files have uncommitted changes.
commit=$(git describe --always --dirty --exclude '*')
case $commit in
    *-dirty) dirty=dirty commit=${commit%-dirty} ;;
    *) dirty='' ;;
esac

if description=$(git describe --tags --long --match '[0-9]*.[0-9]*.[0-9]*' 2>/dev/null); then
    # <tag>-<distance>-g<commit>
    description=${description%-*}
    distance=${description##*-}
    tag=${description%-*}
    # The glob also matches tags such as 0.2.0rc1, which the plugin's pattern doesn't.
    if ! printf '%s\n' "$tag" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+'; then
        echo "version.sh: the nearest tag, $tag, isn't a release tag (X.Y.Z)" >&2
        exit 1
    fi
else
    # No release tag, e.g. in a shallow clone: the plugin counts every commit from 0.0.0.
    tag=0.0.0
    distance=$(git rev-list --count HEAD)
fi

if [ "$distance" -eq 0 ]; then
    # A release, or one with uncommitted changes (0.1.0+dirty).
    echo "$tag${dirty:++$dirty}"
else
    echo "$tag.post$distance.dev0+g$commit${dirty:+.$dirty}"
fi

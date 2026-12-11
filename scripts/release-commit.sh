#!/bin/sh
# Fail unless a release's commit is on main or a release/* branch (a hotfix to an older line), so a release can't
# publish a commit that wasn't merged. Usage: scripts/release-commit.sh [COMMIT], HEAD by default. Reads the
# checkout's remote-tracking branches, origin/main and origin/release/*, so fetch them first.

set -eu
cd "$(dirname "$0")/.."

if [ $# -gt 1 ]; then
    echo "usage: $0 [COMMIT]" >&2
    exit 2
fi
commit=${1:-HEAD}

# A literal pattern also matches the refs under it.
for branch in $(git for-each-ref --format='%(refname:short)' refs/remotes/origin/main refs/remotes/origin/release/); do
    if git merge-base --is-ancestor "$commit" "$branch"; then
        echo "$commit is on $branch"
        exit 0
    fi
done
echo "$commit isn't on origin/main or an origin/release/* branch" >&2
exit 1

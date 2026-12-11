#!/usr/bin/env bash
# CI's and the release workflow's checks of the images they built, under Compose's image names: start them with
# .env.example's settings (a local BASE_URL, authentication off), check that scripts/check-stack.sh refuses a version
# the app doesn't report, run it, then stop them and remove their volumes, with their logs if anything failed. Usage:
# scripts/run-stack-checks.sh VERSION, the version the app must report. It writes .env, so it stops if there's one
# with other settings.

set -euo pipefail
cd "$(dirname "$0")/.."

if [ $# -ne 1 ]; then
    echo "usage: $0 VERSION" >&2
    exit 2
fi
version=$1

if [ -e .env ] && ! cmp -s .env .env.example; then
    echo ".env has settings of its own; move it away first" >&2
    exit 1
fi
cp .env.example .env

stop() {
    local status=$?
    if [ "$status" -ne 0 ]; then docker compose logs; fi
    docker compose down -v
    exit "$status"
}
trap stop EXIT

docker compose up -d --no-build --wait --wait-timeout 120

# A check that can't fail would pass a mislabelled image: this one must fail, at the version check, which comes before
# any check that changes the stack.
wrong=0.0.0+not-$version
if output=$(scripts/check-stack.sh "$wrong" 2>&1); then
    echo "$output"
    echo "check-stack.sh passed with the wrong version, $wrong" >&2
    exit 1
fi
if ! grep -Fq ", not $wrong" <<< "$output"; then
    echo "$output"
    echo "check-stack.sh failed with the wrong version, $wrong, but not at the version check" >&2
    exit 1
fi
echo "check-stack.sh refuses the wrong version, $wrong"

scripts/check-stack.sh "$version"

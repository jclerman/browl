#!/usr/bin/env bash
# Check that a built wheel has VERSION as its version, in the packaged compose file's two image tags, and in the README's
# links into the repo (the long description), none of which may be left on main.
#   scripts/check-wheel.sh WHEEL VERSION
set -euo pipefail

if [ $# -ne 2 ]; then
  echo "usage: $0 WHEEL VERSION" >&2
  exit 2
fi
wheel=$1
version=$2

metadata=$(unzip -p "$wheel" '*.dist-info/METADATA')
compose=$(unzip -p "$wheel" browl/deploy/docker-compose.yml)

fail() {
  echo "$wheel: $1" >&2
  exit 1
}

grep -Fqx "Version: $version" <<< "$metadata" || fail "its version isn't $version"
[ "$(grep -Fc "\${BROWL_IMAGE_TAG:-$version}" <<< "$compose")" = 2 ] ||
  fail "the packaged compose file's image tags aren't $version"
# The README's links are reference definitions, `[label]: URL`, which the long description keeps as written.
grep -Fq "]: https://github.com/jclerman/browl/blob/$version/" <<< "$metadata" ||
  fail "the README's links aren't to $version"
if grep -E '^\[[^]]+\]: https://[^ ]*jclerman/browl/(blob/)?main/' <<< "$metadata"; then
  fail "the README links above are to main"
fi

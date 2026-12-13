# The grammar of release tags (docs/CODING-STANDARDS.md, Versions), as extended regular expressions for `grep -Ex`:
# sourced by scripts/version.sh and scripts/release-tag.sh. pyproject.toml's pattern for poetry-dynamic-versioning, and
# browl/cli.py's RELEASE, are the same; tests/test_release.py checks that they agree.
# shellcheck shell=sh disable=SC2034

# A release's: X.Y.Z, with no leading zeros.
FINAL_TAG='(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
# A release's or a pre-release's, which adds PEP 440's aN, bN or rcN (0.2.0rc1).
RELEASE_TAG="$FINAL_TAG((a|b|rc)(0|[1-9][0-9]*))?"

"""Tests for the GitHub Actions workflows' pins that Dependabot can't keep in step on its own."""

import subprocess
import sys

from tests.conftest import ROOT


def test_coverage_image_matches_pinned_action() -> None:
    """Check that ci.yml's coverage image is upstream's build of the commit coverage-action-version.yml pins.

    Dependabot updates only that pin, so its PR fails here until `make coverage-action-image` updates the image.
    """
    script = ROOT / "scripts/coverage_action_image.py"
    result = subprocess.run([sys.executable, script, "--check"], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr

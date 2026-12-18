"""Point ci.yml's coverage job at the image of the action commit that coverage-action-version.yml pins.

Usage: `poetry run python scripts/coverage_action_image.py [--check]` (`make coverage-action-image`). Dependabot
updates the pin in coverage-action-version.yml but not the image, which ci.yml names by upstream's tag for the commit
and its digest. This looks up that tag's digest on GHCR and writes both into ci.yml. With `--check`, it only checks,
offline, that the image's tag is the pinned commit, and exits 1 if not (tests/test_workflows.py).
"""

import json
import logging
import sys
import urllib.request
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

ROOT = Path(__file__).parent.parent
CI = ROOT / ".github/workflows/ci.yml"
TRACKER = ROOT / ".github/workflows/coverage-action-version.yml"
ACTION = "py-cov-action/python-coverage-comment-action"
IMAGE = f"ghcr.io/{ACTION}"
# The digest of a multi-platform image is its index's.
MANIFEST_TYPES = "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"


def steps_using(workflow: Path, prefix: str) -> list[str]:
    """Return the `uses:` values in `workflow` that start with `prefix`."""
    jobs: dict[str, Any] = yaml.safe_load(workflow.read_text())["jobs"]
    return [
        step["uses"]
        for job in jobs.values()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith(prefix)
    ]


def pinned_commit() -> str:
    """Return the action's commit that coverage-action-version.yml pins."""
    (uses,) = steps_using(TRACKER, f"{ACTION}@")
    return uses.removeprefix(f"{ACTION}@")


def image_reference() -> str:
    """Return the coverage job's image, `IMAGE:COMMIT@sha256:DIGEST`, without its `docker://`."""
    (uses,) = steps_using(CI, f"docker://{IMAGE}:")
    return uses.removeprefix("docker://")


def digest(tag: str) -> str:
    """Return the digest of upstream's image `tag`, from GHCR's registry API, which allows anonymous pulls."""
    url = f"https://ghcr.io/token?scope=repository:{ACTION}:pull"
    with urllib.request.urlopen(url, timeout=30) as response:
        token = json.load(response)["token"]
    request = urllib.request.Request(
        f"https://ghcr.io/v2/{ACTION}/manifests/{tag}",
        method="HEAD",
        headers={"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return str(response.headers["Docker-Content-Digest"])


def main() -> int:
    """Update ci.yml's coverage image, or with `--check` only check it; return the exit status."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    commit, current = pinned_commit(), image_reference()
    tag = current.removeprefix(f"{IMAGE}:").split("@")[0]
    if "--check" in sys.argv[1:]:
        if tag != commit:
            logger.error("ci.yml's coverage image is %s, not %s: run `make coverage-action-image`", tag, commit)
            return 1
        return 0
    new = f"{IMAGE}:{commit}@{digest(commit)}"
    if new == current:
        logger.info("Already current: %s", new)
        return 0
    CI.write_text(CI.read_text().replace(f"docker://{current}", f"docker://{new}"))
    logger.info("Updated ci.yml's coverage image to %s", new)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Tests for the Fuseki image's own settings (`docker/fuseki`)."""

import re

import httpx2

from tests.conftest import ROOT
from tests.helpers import fuseki_dataset


def pinned(dockerfile: str, arg: str) -> str:
    """Return the default of `ARG <arg>=…` in a Dockerfile, as the Makefile's `jena` target reads it."""
    match = re.search(rf"^ARG {arg}=(\S+)$", (ROOT / dockerfile).read_text(), re.MULTILINE)
    assert match, f"no ARG {arg} in {dockerfile}"
    return match[1]


def test_jena_tools_match_fuseki() -> None:
    """Check that the app's Jena tools, whose loader writes the TDB2 stores Fuseki opens, are Fuseki's release."""
    assert pinned("Dockerfile", "JENA_VERSION") == pinned("docker/fuseki/Dockerfile", "FUSEKI_VERSION")


def test_service_refused(fuseki_url: str) -> None:
    """Check that Fuseki refuses SPARQL SERVICE, so no query can make it send requests to other hosts."""
    with fuseki_dataset(fuseki_url, {}) as name:
        response = httpx2.post(
            f"{fuseki_url}/{name}/sparql",
            data={"query": "SELECT * { SERVICE <http://example.invalid/sparql> { ?s ?p ?o } }"},
            headers={"Accept": "text/tab-separated-values"},
            timeout=30,
        )
    assert not response.is_success
    assert "SERVICE execution disabled" in response.text

"""Tests for the Fuseki image's own settings (`docker/fuseki`)."""

import re
from pathlib import Path

import httpx2
import pytest

from browl.fuseki import FusekiClient, NamedQuery, SparqlError
from browl.precache.core import sparql_file
from browl.rdf import IRI
from tests import conftest
from tests.conftest import ROOT, fuseki_docker
from tests.helpers import fuseki_dataset, until_sync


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


ENTITY = "http://example.org/é#A"
LONG = "x" * 1_000


async def logged_queries(tmp_path: Path, env: dict[str, str]) -> list[str]:
    """Return what a Fuseki container from the image, with `env`, logs of three queries, without the lines' times.

    They're a query from a file about `ENTITY`, sent as a form; a long one sent raw, with no prologue, whose text has a
    line separator; and one that fails, with a long message.
    """
    image, host_network = fuseki_docker()
    container, url = conftest._start_fuseki(image, tmp_path, host_network, env)
    try:
        with fuseki_dataset(url, {}) as dataset:
            async with httpx2.AsyncClient(base_url=url) as http:
                sparql = FusekiClient(http)
                await sparql.select(dataset, sparql_file("usage-count.rq").for_entity(ENTITY))
                triples = "".join(f'<x:s{i}> <x:p> "a\u2028b" .\n' for i in range(100_000))
                text = f"CONSTRUCT {{\n{triples}}}\nWHERE {{}}\n"
                query = NamedQuery("entity-rdf", text, prologue="", entity=IRI(ENTITY))
                await sparql.construct_as(dataset, query, "text/turtle")
                with pytest.raises(SparqlError, match="answered 400"):
                    await sparql.select(dataset, NamedQuery("broken", f"SELECT * {{ ?s {LONG}", prologue=""))
        until_sync(lambda: "DELETE dataset" in conftest._container_logs(container), "the log's last line")
        logs = conftest._container_logs(container)
    finally:
        conftest._remove_container(container)
    assert "main ERROR" not in logs  # Log4j's own errors, as for a setup it can't read
    assert " Start Fuseki" in logs
    return [line.split("] ", 1)[1] for line in logs.split("\n") if re.search(r" (Fuseki|Admin) .* \[\d+\] ", line)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "env",
    [{}, {"FUSEKI_LOG_QUERIES": "names"}, {"FUSEKI_LOG_QUERIES": "nmaes"}, {"FUSEKI_LOG_QUERIES": ""}],
    ids=["unset", "names", "unknown", "empty"],
)
async def test_logs_query_names(fuseki_url: str, tmp_path: Path, env: dict[str, str]) -> None:
    """Check that Fuseki logs a query's name, entity and duration, not its text, and a failed one's error whole (#384).

    An unknown `FUSEKI_LOG_QUERIES` does the same, rather than lose the log. It uses `fuseki_url` for its mark.
    """
    lines = await logged_queries(tmp_path, env)
    created, first, first_result, raw, raw_result, broken, error, broken_result, _ = lines
    assert "Create database" in created
    assert re.fullmatch(r"Fuseki +INFO +\[2\] Query = # usage-count\.rq <http://example\.org/.+#A>", first)
    assert re.fullmatch(r"Fuseki +INFO +\[2\] 200 OK \([\d.,]+ m?s\)", first_result)
    assert re.fullmatch(r"Fuseki +INFO +\[3\] Query = # entity-rdf <http://example\.org/.+#A>", raw)
    assert "[3] 200 OK (" in raw_result
    assert re.fullmatch(r"Fuseki +INFO +\[4\] Query = # broken", broken)
    assert re.match(r"Fuseki +WARN +\[4\] Parse error: ", error) and LONG in error  # not cut
    assert "[4] 400 Bad Request (" in broken_result


@pytest.mark.anyio
async def test_logs_query_text(fuseki_url: str, tmp_path: Path) -> None:
    """Check that with `FUSEKI_LOG_QUERIES=full`, Fuseki logs each request and its query's whole text."""
    lines = await logged_queries(tmp_path, {"FUSEKI_LOG_QUERIES": "full"})
    log = "\n".join(lines)
    assert len(re.findall(r"\[\d+\] POST http://", log)) == 3
    assert re.search(r"\[2\] Query = # usage-count\.rq <[^>]+> PREFIX owl: .* SELECT ", log)
    assert "<x:s99999>" in log
    assert f"[4] Query = # broken  SELECT * {{ ?s {LONG}" in log

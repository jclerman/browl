"""Tests for the Fuseki image's own settings (`docker/fuseki`)."""

import re
from pathlib import Path

import httpx2
import pytest

from browl.fuseki import FusekiAdmin, FusekiAdminError, FusekiClient, NamedQuery, SparqlError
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
HEAP = {"JDK_JAVA_OPTIONS": "-Xmx1g -XX:MaxDirectMemorySize=128m"}
"""What every deployment sets, as `browl/deploy/docker-compose.yml` does: it replaces the image's own, if it has one."""


async def logged_requests(tmp_path: Path, env: dict[str, str]) -> list[str]:
    """Return what a Fuseki container from the image, with `HEAP` and `env`, logs of seven requests, without the times.

    After the dataset's creation, they're:

    2. a query from a file about `ENTITY`, sent as a form;
    3. a long one sent raw, with no prologue, whose text has a line separator;
    4. one that fails, with a long message;
    5. a long one with no name, sent as a GET, as browl never does;
    6. an update, which browl never sends either;
    7. the registration of a store that can't be opened, which fails with an exception;
    8. the dataset's removal.
    """
    image, host_network = fuseki_docker()
    (tmp_path / "databases").mkdir()
    (tmp_path / "databases" / "damaged").touch()  # a file, not a store's directory
    container, url = conftest._start_fuseki(image, tmp_path, host_network, HEAP | env)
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
                unnamed = await http.get(f"/{dataset}/sparql", params={"query": f"SELECT * {{ ?s ?p ?{LONG} }}"})
                assert unnamed.is_success
                update = await http.post(f"/{dataset}/update", data={"update": "DELETE WHERE { ?s ?p ?o }"})
                assert update.is_success
                with pytest.raises(FusekiAdminError, match="answered 500"):
                    await FusekiAdmin(http).add("damaged")
        until_sync(lambda: "DELETE dataset" in conftest._container_logs(container), "the log's last line")
        logs = conftest._container_logs(container)
    finally:
        conftest._remove_container(container)
    assert "main ERROR" not in logs  # Log4j's own errors, as for a setup it can't read
    _, started, requests = logs.partition(" Start Fuseki\n")
    assert started
    return [re.sub(r"^\[[-:\d ]+\] ", "", line) for line in requests.split("\n")]


@pytest.mark.anyio
@pytest.mark.parametrize("env", [{}, {"FUSEKI_LOG_QUERIES": "nmaes"}], ids=["unset", "unknown"])
async def test_logs_query_names(fuseki_url: str, tmp_path: Path, env: dict[str, str]) -> None:
    """Check that Fuseki logs a query's name, entity and duration, not its text, and a failed one's error whole (#384).

    A query with no name is cut short, and only queries' request lines are left out. An unknown `FUSEKI_LOG_QUERIES`
    does the same, rather than lose the log. It uses `fuseki_url` for its mark.
    """
    lines = await logged_requests(tmp_path, env)
    entity = r"<http://example\.org/.+#A>"
    expected = [
        r"Admin +INFO +\[1\] Create database .*",
        rf"Fuseki +INFO +\[2\] Query = # usage-count\.rq {entity}",
        r"Fuseki +INFO +\[2\] 200 OK \([\d.,]+ m?s\)",
        rf"Fuseki +INFO +\[3\] Query = # entity-rdf {entity}",
        r"Fuseki +INFO +\[3\] 200 OK \(.*",
        r"Fuseki +INFO +\[4\] Query = # broken",
        rf"Fuseki +WARN +\[4\] Parse error: .*{LONG}.*",  # not cut
        r"Fuseki +INFO +\[4\] 400 Bad Request \(.*",
        r"Fuseki +INFO +\[5\] Query = (?=.{403}$)SELECT \* \{ \?s \?p \?x+\.\.\.",
        r"Fuseki +INFO +\[5\] 200 OK \(.*",
        r"Fuseki +INFO +\[6\] POST http://.+/update",
        r"Fuseki +INFO +\[6\] 200 OK \(.*",
        r"Admin +INFO +\[7\] Create database .*",
        r"Admin +WARN +\[7\] RC = 500 : .*",
        r"Admin +INFO +\[8\] DELETE dataset=.*",
    ]
    logged = [line for line in lines if re.match(r"\w+ +[A-Z]+ +\[\d+\] ", line)]
    assert len(logged) == len(expected), logged
    for line, pattern in zip(logged, expected, strict=True):
        assert re.fullmatch(pattern, line), pattern
    assert any(line.startswith("\tat org.apache.jena.") for line in lines)  # the exception's stack trace


@pytest.mark.anyio
async def test_logs_query_text(fuseki_url: str, tmp_path: Path) -> None:
    """Check that with `FUSEKI_LOG_QUERIES=full`, Fuseki logs each request and its query's whole text."""
    log = "\n".join(await logged_requests(tmp_path, {"FUSEKI_LOG_QUERIES": "full"}))
    assert re.findall(r"\[(\d+)\] (GET|POST) http://", log) == [
        ("2", "POST"),
        ("3", "POST"),
        ("4", "POST"),
        ("5", "GET"),
        ("6", "POST"),
    ]
    assert re.search(r"\[2\] Query = # usage-count\.rq <[^>]+> PREFIX owl: .* SELECT ", log)
    assert "<x:s99999>" in log
    assert f"[4] Query = # broken  SELECT * {{ ?s {LONG}" in log
    assert f"[5] Query = SELECT * {{ ?s ?p ?{LONG} }}" in log

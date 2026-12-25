"""Tests for helpers in `tests/helpers.py`."""

import asyncio
import itertools
import os
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from browl import render_worker
from browl.axioms import Fragment, fetch_fragment
from browl.fuseki import UNION_GRAPHS, FusekiAdmin, FusekiClient, NamedQuery, SelectResult, ping
from browl.loading import count_fuseki, dataset_name
from browl.precache.core import sparql_file
from browl.rdf import XSD, Literal
from tests import helpers
from tests.conftest import Build
from tests.helpers import (
    LiveServer,
    OwnServer,
    StandInError,
    TestClient,
    fresh_generation,
    make_app,
    named,
    new_dataset,
    new_test_dataset,
    serial,
    until,
    until_sync,
)
from tests.test_marks import INI

pytestmark = pytest.mark.anyio

ZERO = Literal("0", f"{XSD}integer")
COMMENTED = """# Select the rows where it holds: unlike COUNT(*), there's no GROUP BY.
SELECT ?s ?p
WHERE { ?s ?p ?o }
"""
"""A query whose comment mentions SELECT and COUNT(, which a parser of the text might take for the query's."""


@pytest.mark.parametrize(
    ("worker", "expected"),
    [(None, [0, 1, 2]), ("gw0", [0, 1, 2]), ("gw2", [20_000, 20_001, 20_002]), ("gw4", [40_000, 40_001, 40_002])],
    ids=["no-xdist", "gw0", "gw2", "replacement-gw4"],
)
def test_serial(monkeypatch: pytest.MonkeyPatch, worker: str | None, expected: list[int]) -> None:
    """Check that worker `gw<i>` counts up from i times 10,000, so no two workers' numbers meet (#205)."""
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    monkeypatch.setattr(helpers, "_serials", itertools.count())
    assert [serial() for _ in expected] == expected


def test_serial_block_runs_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a worker whose block is used up fails, rather than count into the next worker's (#205)."""
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    monkeypatch.setattr(helpers, "_serials", itertools.count(helpers.SERIAL_BLOCK - 1))
    assert serial() == 29_999
    with pytest.raises(RuntimeError, match="xdist worker gw2 has used all 10,000 of its serial numbers"):
        serial()


def test_fresh_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a generation is `serial`'s number past 900,000, clear of the app's own."""
    monkeypatch.setattr(helpers, "serial", lambda: 7)
    assert fresh_generation() == 900_007


async def test_new_dataset_skips_a_live_name(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a generation whose dataset is still live, as a crashed run's, is skipped for the next, on 409."""
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        taken = await new_dataset(http)
        free = fresh_generation()
        try:
            monkeypatch.setattr(helpers, "fresh_generation", iter([taken, free]).__next__)
            assert await new_dataset(http) == free
            assert (await http.get(f"/$/datasets/{dataset_name(free)}")).is_success
        finally:
            for generation in (taken, free):
                await http.delete(f"/$/datasets/{dataset_name(generation)}")


async def test_new_dataset_gives_up(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that after its tries all meet live datasets, it fails instead of trying forever."""
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        taken = await new_dataset(http)
        try:
            monkeypatch.setattr(helpers, "fresh_generation", iter([taken, taken]).__next__)
            with pytest.raises(AssertionError, match="no free test generation in 2 tries"):
                await new_dataset(http, tries=2)
        finally:
            await http.delete(f"/$/datasets/{dataset_name(taken)}")


def test_new_test_dataset_skips_a_live_name(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a test dataset's name that's still live, as a crashed run's, is skipped for the next, on 409."""
    with httpx2.Client(base_url=fuseki_url, timeout=60) as client:
        taken = new_test_dataset(client)
        number = int(taken.removeprefix("test-"))
        free = serial()
        try:
            monkeypatch.setattr(helpers, "serial", iter([number, free]).__next__)
            assert new_test_dataset(client) == f"test-{free}"
            assert client.get(f"/$/datasets/test-{free}").is_success
        finally:
            for name in (taken, f"test-{free}"):
                client.delete(f"/$/datasets/{name}")


def test_new_test_dataset_gives_up(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that after its tries all meet live datasets, it fails instead of trying forever."""
    with httpx2.Client(base_url=fuseki_url, timeout=60) as client:
        taken = new_test_dataset(client)
        number = int(taken.removeprefix("test-"))
        try:
            monkeypatch.setattr(helpers, "serial", iter([number, number]).__next__)
            with pytest.raises(AssertionError, match="no free test dataset name in 2 tries"):
                new_test_dataset(client, tries=2)
        finally:
            client.delete(f"/$/datasets/{taken}")


async def test_until() -> None:
    """Check that `until` lets other tasks run, returning once one makes its condition hold."""
    done: list[int] = []

    async def later() -> None:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        done.append(1)

    task = asyncio.create_task(later())
    await until(lambda: done, "the task")
    assert task.done()


async def test_until_holds_already() -> None:
    """Check that `until` returns at once, without yielding to other tasks, if its condition already holds."""
    ran: list[int] = []

    async def run() -> None:
        ran.append(1)

    task = asyncio.create_task(run())
    await until(lambda: True, "nothing")
    assert ran == []
    await task


async def test_until_truthy() -> None:
    """Check that `until` takes a condition's truthiness: waits while a list is empty, returns once it isn't."""
    items: list[int] = []
    asyncio.get_running_loop().call_later(0.01, items.append, 1)
    await until(lambda: items, "an item")
    assert items == [1]


async def test_until_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that `until` fails after `WAIT_S`, naming what it waited for."""
    monkeypatch.setattr(helpers, "WAIT_S", 0.02)
    with pytest.raises(AssertionError, match="timed out waiting for nothing"):
        await until(lambda: False, "nothing")


def test_until_sync() -> None:
    """Check that `until_sync` returns once another thread makes its condition hold."""
    done = threading.Event()
    threading.Timer(0.01, done.set).start()
    until_sync(done.is_set, "the thread")


def test_until_sync_holds_already(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that `until_sync` returns at once, without sleeping, if its condition already holds."""

    def no_sleep(seconds: float) -> None:
        raise AssertionError("slept")

    monkeypatch.setattr(helpers.time, "sleep", no_sleep)
    until_sync(lambda: True, "nothing")


def test_until_sync_truthy() -> None:
    """Check that `until_sync` takes a condition's truthiness: waits while a list is empty, returns once it isn't."""
    items: list[int] = []
    threading.Timer(0.01, items.append, [1]).start()
    until_sync(lambda: items, "an item")
    assert items == [1]


def test_until_sync_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that `until_sync` fails after `WAIT_S`, naming what it waited for."""
    monkeypatch.setattr(helpers, "WAIT_S", 0.02)
    with pytest.raises(AssertionError, match="timed out waiting for nothing"):
        until_sync(lambda: False, "nothing")


def test_client_call_unstarted() -> None:
    """Check that `TestClient.call` fails, saying why, outside `with`, where the client has no event loop to call on."""
    client = TestClient(FastAPI())
    with pytest.raises(RuntimeError, match="isn't started"):
        client.call(asyncio.sleep, 0)


@pytest.mark.parametrize(
    "request_",
    [
        render_worker.OverviewRequest(ntriples="", iri=f"{helpers.EX}A"),
        render_worker.UsageRequest(subject="", general="", iri=f"{helpers.EX}A", subjects={}),
        render_worker.UsageRequest(subject="", general="", iri=f"{helpers.EX}A", subjects={f"{helpers.EX}B": 1}),
    ],
    ids=["overview", "usage", "usage-with-subjects"],
)
def test_empty_reply(jvm: None, request_: render_worker.Request) -> None:
    """Check that `empty_reply`, which `LocalRenderer` gives without the JVM, is the reply the OWLAPI gives (#255)."""
    assert helpers.empty_reply(request_) == render_worker.handle(request_)


TRIPLE = f"<{helpers.EX}A> <{helpers.EX}p> <{helpers.EX}B> .\n"
"""A triple, which makes a render request one that `empty_reply` leaves to the OWLAPI."""


@pytest.mark.parametrize(
    "request_",
    [
        render_worker.OverviewRequest(ntriples=TRIPLE, iri=f"{helpers.EX}A"),
        *(
            render_worker.UsageRequest(subject="", general="", iri=f"{helpers.EX}A", subjects={}).model_copy(
                update={field: TRIPLE}
            )
            for field in ("subject", "general", "annotations", "assertions")
        ),
    ],
    ids=["overview", "usage-subject", "usage-general", "usage-annotations", "usage-assertions"],
)
def test_empty_reply_with_triples(request_: render_worker.Request) -> None:
    """Check that `empty_reply` gives no reply to a request with triples, which only the OWLAPI can render."""
    assert helpers.empty_reply(request_) is None


@pytest.mark.parametrize(
    ("overrides", "stand_in"),
    [({}, True), ({"FUSEKI_URL": "http://fuseki:3030"}, False), ({"FUSEKI_URL": "http://localhost:3030"}, False)],
    ids=["default", "explicit-default-host", "other-host"],
)
def test_make_app_stand_in(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], stand_in: bool
) -> None:
    """Check that `make_app` gives the stand-in Fuseki only for the default `FUSEKI_URL`, not one given explicitly.

    A test inside the Compose network gives its own Fuseki at the default host (`fuseki_url`).
    """
    transports = []
    monkeypatch.setattr(helpers, "create_app", lambda settings, **kwargs: transports.append(kwargs["fuseki_transport"]))
    helpers.make_app(settings=overrides)
    assert isinstance(transports[0], httpx2.MockTransport) is stand_in


def stand_in() -> httpx2.AsyncClient:
    """Return an HTTP client for the stand-in Fuseki, `empty_fuseki`."""
    return httpx2.AsyncClient(base_url="http://fuseki:3030", transport=httpx2.MockTransport(helpers.empty_fuseki))


def select(query: str | NamedQuery) -> Callable[[httpx2.AsyncClient], Awaitable[SelectResult]]:
    """Return a call that runs a SELECT query on the stand-in."""
    return lambda http: FusekiClient(http).select("ds", query if isinstance(query, NamedQuery) else named(query))


async def bulk(http: httpx2.AsyncClient) -> tuple[list[str], list[tuple[object, ...]]]:
    """Return the entities pre-caching hook's bulk query's variables, sorted, and its rows, from the stand-in."""
    async with FusekiClient(http).bulk_select(
        "ds", sparql_file("entity-list.rq"), default_graphs=UNION_GRAPHS
    ) as stream:
        return sorted(stream.variables), [row async for row in stream]


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (select("SELECT ?s ?p WHERE { ?s ?p ?o }"), SelectResult(("s", "p"), [])),
        (select(COMMENTED), SelectResult(("s", "p"), [])),
        (select("SELECT (COUNT (*) AS ?n) WHERE { ?s ?p ?o }"), SelectResult(("n",), [(ZERO,)])),
        (  # COUNT subqueries under a SELECT without one
            select(sparql_file("usage-count.rq").for_entity(f"{helpers.EX}a")),
            SelectResult(("object", "predicate", "self"), [(ZERO, ZERO, ZERO)]),
        ),
        (lambda http: count_fuseki(FusekiClient(http), "ds"), {}),  # a COUNT with GROUP BY: no rows
        (bulk, (["entity", "type"], [])),
        (  # DESCRIBE and CONSTRUCT queries
            lambda http: fetch_fragment(FusekiClient(http), "ds", f"{helpers.EX}a", UNION_GRAPHS, max_bytes=2**20),
            Fragment(b""),
        ),
        (ping, True),
        (lambda http: FusekiAdmin(http).datasets(), []),
        (lambda http: FusekiAdmin(http).add("ds"), None),
        (lambda http: FusekiAdmin(http).remove("ds"), None),
    ],
    ids=[
        "select",
        "commented",
        "count",
        "count-subqueries",
        "group-by",
        "bulk",
        "fragment",
        "ping",
        "admin-get",
        "admin-post",
        "admin-delete",
    ],
)
async def test_empty_fuseki(call: Callable[[httpx2.AsyncClient], Awaitable[object]], expected: object) -> None:
    """Check that the stand-in Fuseki answers as Fuseki with no data would, to browl's own clients (#255)."""
    async with stand_in() as http:
        assert await call(http) == expected


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (lambda http: http.get("/ds/data"), "empty_fuseki has no answer to GET /ds/data"),
        (select("SELECT WHERE"), "rdflib couldn't run a query"),
        (  # rdflib fails on an empty VALUES block, which browl never sends (https://github.com/RDFLib/rdflib/pull/3695)
            lambda http: FusekiClient(http).construct(
                "ds", named("CONSTRUCT { ?s ?p ?o } WHERE { VALUES (?s ?p ?o) { } }")
            ),
            "rdflib couldn't run a query",
        ),
        (select("ASK { ?s ?p ?o }"), "empty_answer doesn't answer ASK queries"),
        (select("SELECT ?s FROM <x:g> WHERE { ?s ?p ?o }"), "a query names its dataset in its text"),
    ],
    ids=["unknown-path", "unparsable", "empty-values", "ask", "dataset"],
)
async def test_empty_fuseki_fails(call: Callable[[httpx2.AsyncClient], Awaitable[object]], message: str) -> None:
    """Check that the stand-in Fuseki raises, and records, what it can't answer, so the test fails (#255)."""
    async with stand_in() as http:
        with pytest.raises(StandInError, match=message) as raised:
            await call(http)
    assert [str(raised.value)] == helpers.STAND_IN_FAILURES
    helpers.STAND_IN_FAILURES.clear()  # else `stand_in_answered` fails the test


@pytest.mark.parametrize(
    ("query", "graphs"),
    [
        ("SELECT ?s FROM <x:g> WHERE { ?s ?p ?o }", [("default", "x:g")]),
        ("SELECT ?s FROM NAMED <x:g> WHERE { GRAPH ?g { ?s ?p ?o } }", [("named", "x:g")]),
        ("SELECT * FROM <x:g> FROM NAMED <x:h> WHERE { ?s ?p ?o }", [("default", "x:g"), ("named", "x:h")]),
        ("CONSTRUCT { ?s ?p ?o } FROM <x:g> WHERE { ?s ?p ?o }", [("default", "x:g")]),
        ("CONSTRUCT FROM NAMED <x:g> WHERE { ?s ?p ?o }", [("named", "x:g")]),
        ("DESCRIBE <x:a> FROM <x:g>", [("default", "x:g")]),
        ("DESCRIBE ?s FROM NAMED <x:g> WHERE { ?s ?p ?o }", [("named", "x:g")]),
        ("SELECT ?s WHERE { ?s ?p ?o }", []),
        ("CONSTRUCT WHERE { ?s ?p ?o }", []),
        ("DESCRIBE <x:a>", []),
        (COMMENTED.replace("# Select", "# FROM <x:g>: select"), []),
    ],
)
def test_dataset_clause(query: str, graphs: list[tuple[str, str]]) -> None:
    """Check that a query's `FROM` and `FROM NAMED` clauses are found, in SELECT, CONSTRUCT and DESCRIBE queries."""
    clauses = helpers.dataset_clause(query)
    found = [(kind, str(clause[kind])) for clause in clauses for kind in ("default", "named") if kind in clause]
    assert found == graphs


async def test_fuseki_refuses_dataset() -> None:
    """Check that the stubbed Fuseki fails a query that names its dataset in its text, and records it."""
    async with helpers.fuseki("?s\n") as http:
        with pytest.raises(StandInError, match="a query names its dataset in its text") as raised:
            await select("SELECT ?s FROM <x:g> WHERE { ?s ?p ?o }")(http)
        assert await select("SELECT ?s WHERE { ?s ?p ?o }")(http) == SelectResult(("s",), [])
    assert [str(raised.value)] == helpers.STAND_IN_FAILURES
    helpers.STAND_IN_FAILURES.clear()  # else `stand_in_answered` fails the test


UNGATED = f"{helpers.STATIC_PREFIX}any"
"""A path served even with no ontology loaded."""


def test_shared_server_read_only(shared_server: Callable[[Build], LiveServer]) -> None:
    """Check that a shared server refuses requests that could change it, and doesn't expose its app."""
    reached: list[str] = []

    async def record(request: Request) -> Response:
        reached.append(request.method)
        return Response()

    def build(serve: Callable[[FastAPI], OwnServer]) -> OwnServer:
        app = make_app()
        app.router.routes.insert(0, Route(UNGATED, record, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]))
        return serve(app)

    server = shared_server(build)
    url = f"{server.url}{UNGATED}"
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = httpx2.request(method, url)
        assert (response.status_code, response.headers["Allow"]) == (405, "GET, HEAD")
    assert httpx2.get(url).status_code == httpx2.head(url).status_code == 200
    assert reached == ["GET", "HEAD"]
    assert not hasattr(server, "app") and not hasattr(server, "call")


def test_shared_server_data_dir(shared_server: Callable[[Build], LiveServer], data_dir: Path) -> None:
    """Check that each shared server has a `DATA_DIR` of its own, set in the environment only while it's built."""
    built = [shared_server(lambda serve: serve(make_app())) for _ in range(2)]
    assert len({data_dir, *(server.data_dir for server in built)}) == 3
    assert os.environ["DATA_DIR"] == str(data_dir)


def test_shared_server_page_cache_off(shared_server: Callable[[Build], LiveServer]) -> None:
    """Check that a server with its page cache on can't be shared."""
    with pytest.raises(AssertionError, match="page cache must be off"):
        shared_server(lambda serve: serve(make_app(settings={"PAGE_CACHE_SIZE": 10})))


def test_shared_server_build_unanswered(shared_server: Callable[[Build], LiveServer]) -> None:
    """Check that a shared server isn't built if the stand-in Fuseki couldn't answer it, even if the app went on."""

    def build(serve: Callable[[FastAPI], OwnServer]) -> OwnServer:
        with pytest.raises(StandInError):
            helpers.empty_fuseki(httpx2.Request("GET", "http://fuseki/nope"))
        return serve(make_app())

    with pytest.raises(pytest.fail.Exception, match="no answer to GET /nope"):
        shared_server(build)
    helpers.STAND_IN_FAILURES.clear()  # else `stand_in_answered` fails the test


def test_live_server_without_settings(live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that an app without settings is refused before its server starts, so none is left running."""
    threads = threading.active_count()
    with pytest.raises(AttributeError, match="settings"):
        live_server(FastAPI())
    assert threading.active_count() == threads


LATE_CONFTEST = "from tests.conftest import data_dir, shared_server, shared_servers, stand_in_answered\n"

LATE_REQUEST = """
import asyncio
import socket
import threading

import httpx2
import pytest
from starlette.responses import Response
from starlette.routing import Route

from tests import helpers

started, ended = threading.Event(), threading.Event()
PATH = "/unpatched"


async def late(request):
    started.set()
    while not ended.is_set():
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)  # slow work, which outlasts the test
    try:
        helpers.empty_fuseki(httpx2.Request("GET", "http://fuseki" + PATH))
    except helpers.StandInError:
        pass  # the app goes on
    return Response()


@pytest.fixture(scope="session")
def server(shared_server):
    def build(serve):
        app = helpers.make_app()
        app.router.routes.insert(0, Route(helpers.STATIC_PREFIX + "late", late))
        return serve(app)
    return shared_server(build)


def test_leaves_request(server, monkeypatch):
    monkeypatch.setitem(globals(), "PATH", "/patched")
    host, port = server.url.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port))) as client:
        client.sendall(f"GET {helpers.STATIC_PREFIX}late HTTP/1.1\\r\\nHost: {host}\\r\\n\\r\\n".encode())
        assert started.wait(helpers.WAIT_S)
    ended.set()


def test_next(server):
    pass
"""
"""A test that ends while a shared server still runs its request, which then goes wrong, and one after it."""


def test_shared_server_requests_finish(pytester: pytest.Pytester) -> None:
    """Check that a request to a shared server that outlasts its test fails that test, not the next, if it goes wrong.

    The test's patches last until the request has finished.
    """
    pytester.makeconftest(LATE_CONFTEST)
    pytester.makeini(INI)
    pytester.makepyfile(LATE_REQUEST)
    result = pytester.runpytest()
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(["*ERROR at teardown of test_leaves_request*", "*GET /patched*"])

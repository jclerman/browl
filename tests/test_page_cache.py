"""Tests for the page cache (DESIGN.md §2.10): its key, what it keeps and doesn't, eviction, and clearing."""

import asyncio
import dataclasses
import re
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from starlette.responses import Response, StreamingResponse

import browl.lookup
import browl.overview
import browl.usage_tab
from browl.auth import SESSION_COOKIE
from browl.axioms import Fragment
from browl.caches import CacheInfo
from browl.enums import AnnotationsLeftOut, EntityType, JobStage, Role
from browl.fuseki import FusekiClient, SparqlError
from browl.jobs import JobContext, JobState
from browl.jobtypes import StageError
from browl.lookup import POLL_ID
from browl.overview import Overview
from browl.page_cache import MAX_CACHED_PAGE_BYTES, CachedPage, cached_page, page_size
from browl.pager import PageNotFoundError
from browl.pages import NO_LINK, PANEL_HEADERS, OntologyLink, PageFrame
from browl.rdf import IRI
from browl.render import NoWorkerError
from browl.usage_tab import UsageTab
from tests.helpers import AUTH_ON, LOADED_AT, SEED_ADMIN, TestClient, make_app, session_cookie
from tests.test_lookup import ENTITIES, iri_link, run

pytestmark = pytest.mark.usefixtures("data_dir")

ENTITY = "/other.org/y"
"""A class's page, which is also an object property's."""
INDIVIDUAL = "http://other.org/rex"


@pytest.fixture
def app() -> FastAPI:
    """Return an app whose page cache holds 10 pages."""
    return make_app(settings={"PAGE_CACHE_SIZE": 10})


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, with `tests.test_lookup`'s ontology loaded."""
    with TestClient(app, follow_redirects=False) as test_client:
        run(test_client, app)
        yield test_client


def info(client: TestClient) -> CacheInfo:
    """Return the page cache's statistics."""
    return client.app.state.page_cache.cache_info()


@pytest.fixture
def overviews(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each IRI whose Overview tab is read, which a cached page doesn't."""
    read: list[str] = []
    real = browl.lookup.read_overview

    async def recorded(request: Request, state: JobState, iri: str, *, individual: bool = False) -> Overview:
        read.append(iri)
        return await real(request, state, iri, individual=individual)

    monkeypatch.setattr(browl.lookup, "read_overview", recorded)
    return read


def test_hit(client: TestClient, overviews: list[str]) -> None:
    """Check that a page is rendered once, then served from the cache as it was, the middleware's headers included."""
    first = client.get(ENTITY)
    second = client.get(ENTITY)
    assert overviews == ["http://other.org/y"]
    assert info(client) == CacheInfo(hits=1, misses=1, maxsize=10, currsize=1)
    assert (second.status_code, second.content) == (200, first.content)
    assert dict(second.headers) == dict(first.headers)
    assert "Content-Security-Policy" in second.headers


def test_panel_headers(client: TestClient) -> None:
    """Check that a cached panel keeps its own headers, and is cached apart from its page."""
    first = client.get(ENTITY, params={"panel": "1"})
    second = client.get(ENTITY, params={"panel": "1"})
    assert second.content == first.content
    assert all(second.headers[name] == value for name, value in PANEL_HEADERS.items())
    assert dict(second.headers) == dict(first.headers)
    assert client.get(ENTITY).content != first.content
    assert info(client).currsize == 2


@pytest.mark.parametrize(
    "paths",
    [
        # Parameters that don't name the page, or that it ignores, make no entries.
        [ENTITY, f"{ENTITY}?x=1", f"{ENTITY}?x=2&y=3", f"{ENTITY}?page=7", f"{ENTITY}?tab=overview"],
        ["/onto", "/onto?tab=usage", "/onto?x=1"],
        [iri_link("urn:example:fallback"), iri_link("urn:example:fallback") + "&x=1"],
        ["/_browl/hash?path=/other.org/vocab&fragment=C", "/_browl/hash?fragment=C&x=1&path=/other.org/vocab"],
        # The disambiguation page.
        ["/other.org/x", "/other.org/x?x=1"],
    ],
)
def test_key_ignores_other_parameters(client: TestClient, paths: list[str]) -> None:
    """Check that requests for one page, with any other parameters, share one entry."""
    pages = {client.get(path).content for path in paths}
    assert len(pages) == 1
    assert info(client) == CacheInfo(hits=len(paths) - 1, misses=1, maxsize=10, currsize=1)


def test_key_parts(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that each tab, page of a paged tab, panel, entity and hash fragment has its own entry."""

    async def two_pages(request: object, state: object, iri: str, page: int) -> UsageTab:
        return UsageTab(count=60, page=page, pages=2, groups=[])

    monkeypatch.setattr(browl.lookup, "read_usage_tab", two_pages)
    paths = [
        ENTITY,
        f"{ENTITY}?tab=usage",
        f"{ENTITY}?tab=usage&page=2",
        f"{ENTITY}?tab=usage&panel=1",
        f"{ENTITY}?tab=usage&page=2&panel=1",
        "/other.org/z",  # another entity's
        "/_browl/hash?path=/other.org/vocab&fragment=C",
        "/_browl/hash?path=/other.org/vocab&fragment=E",
    ]
    for path in paths:
        assert client.get(path).status_code == 200, path
    assert info(client) == CacheInfo(hits=0, misses=len(paths), maxsize=10, currsize=len(paths))


def test_roles(data_dir: Path) -> None:
    """Check that the signed-out, an account with no role, a user and an admin each get their own entry and frame."""
    app = make_app(settings=AUTH_ON | {"PAGE_CACHE_SIZE": 10})
    with TestClient(app) as client:
        run(client, app)
        app.state.accounts.add("user@example.org", Role.USER, SEED_ADMIN, datetime.now(UTC))
        pages = {}
        for email in (None, "someone@example.org", "user@example.org", SEED_ADMIN):
            client.cookies.clear()
            if email is not None:
                client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, email))
            pages[email] = client.get(ENTITY).text
            assert client.get(ENTITY).text == pages[email]
        assert info(client) == CacheInfo(hits=4, misses=4, maxsize=10, currsize=4)
    admin_link, tokens_link = (
        '<a href="/_browl/admin/upload">Admin</a>',
        '<a href="/_browl/admin/tokens"',
    )
    api_link = '<a href="/_browl/api-access">API</a>'
    # Each frame's "Sign out", "Sign in", admin and API links; none links the tokens page, which the API page does.
    parts = ("Sign out", ">Sign in</a>", admin_link, api_link, tokens_link)
    assert [[part in page for part in parts] for page in pages.values()] == [
        [False, True, False, True, False],
        [True, False, False, True, False],
        [True, False, False, True, False],
        [True, False, True, True, False],
    ]


def test_times(client: TestClient) -> None:
    """Check that a cached page holds its times in UTC, not in one visitor's time zone (P-72)."""
    first = client.get("/onto")
    again = client.get("/onto")
    assert info(client).hits == 1
    assert first.text == again.text
    assert re.findall(r"<time [^>]*>([^<]*)</time>", again.text) == [f"{LOADED_AT:%Y-%m-%d %H:%M} UTC"]


def test_generation(client: TestClient, app: FastAPI, overviews: list[str]) -> None:
    """Check that a page of a new generation is rendered afresh, the cache cleared as it's first served.

    While it loads, pages come from the cache.
    """
    old = client.get(ENTITY)
    cached: list[bytes] = []

    async def in_progress(context: JobContext) -> None:
        cached.append((await asyncio.to_thread(client.get, ENTITY)).content)

    app.state.jobs.register(JobStage.LOADING, in_progress)
    run(client, app, title="Another title")
    assert cached == [old.content]
    assert info(client) == CacheInfo(hits=0, misses=0, maxsize=10, currsize=0)
    new = client.get(ENTITY)
    assert len(overviews) == 2
    assert b"Another title" in new.content and b"Another title" not in old.content
    assert info(client).currsize == 1


def test_failed_load_keeps_cache(client: TestClient, app: FastAPI, overviews: list[str]) -> None:
    """Check that a load that fails leaves the pages cached, as they still show what's served."""
    client.get(ENTITY)

    async def fail(context: JobContext) -> None:
        raise StageError("boom")

    app.state.jobs.register(JobStage.LOADING, fail)
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)
    assert app.state.jobs.state.failed_stage is JobStage.LOADING
    assert client.get(ENTITY).status_code == 200
    assert len(overviews) == 1
    assert info(client).hits == 1


def test_off(data_dir: Path) -> None:
    """Check that `PAGE_CACHE_SIZE=0` turns the cache off."""
    app = make_app(settings={"PAGE_CACHE_SIZE": 0})
    with TestClient(app) as client:
        run(client, app)
        assert client.get(ENTITY).content == client.get(ENTITY).content
        assert info(client) == CacheInfo(hits=0, misses=0, maxsize=0, currsize=0)


def test_eviction(data_dir: Path, overviews: list[str]) -> None:
    """Check that the least recently used page is evicted once the cache is full."""
    app = make_app(settings={"PAGE_CACHE_SIZE": 2})
    with TestClient(app) as client:
        run(client, app)
        for path in [ENTITY, "/other.org/z", ENTITY, "/other.org/café", ENTITY, "/other.org/z"]:
            client.get(path)
        # café evicted z, which was used less recently than ENTITY, though it was cached later.
        assert overviews == [f"http://other.org/{name}" for name in ("y", "z", "café", "z")]
        assert info(client) == CacheInfo(hits=2, misses=4, maxsize=2, currsize=2)


@pytest.mark.parametrize(
    "path",
    [
        "/other.org/nothing",  # 404
        f"{ENTITY}?tab=none",  # 404
        f"{ENTITY}?tab=usage&page=1",  # redirected
        iri_link("http://other.org/y"),  # redirected to its own URL
        "/",  # redirected to the home page
    ],
)
def test_not_cached_status(client: TestClient, path: str) -> None:
    """Check that only 200s are cached."""
    assert client.get(path).status_code != 200
    assert info(client).currsize == 0


def fail_with(error: Exception) -> Callable[..., object]:
    """Return an async function that raises an error."""

    async def fail(*args: object, **kwargs: object) -> object:
        raise error

    return fail


@pytest.mark.parametrize(
    ("module", "name", "path"),
    [
        (browl.overview, "fetch_annotations", ENTITY),
        (browl.overview, "fetch_value_annotations", ENTITY),
        (browl.overview, "fetch_fragment", ENTITY),
        (browl.overview, "fetch_annotations", "/onto"),
        (browl.usage_tab, "count_usages", f"{ENTITY}?tab=usage"),
        (browl.usage_tab, "count_usages", f"{ENTITY}?tab=usage&panel=1"),
    ],
)
def test_not_cached_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, module: object, name: str, path: str
) -> None:
    """Check that a page a part of which failed isn't cached, so the next request renders it afresh."""
    real = getattr(module, name)
    monkeypatch.setattr(module, name, fail_with(SparqlError("no luck")))
    assert client.get(path).status_code == 200
    assert info(client).currsize == 0
    monkeypatch.setattr(module, name, real)
    client.get(path)
    assert info(client).currsize == 1


def test_not_cached_axioms_without_annotations(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that axioms shown without their annotations, as those couldn't be read, aren't cached."""
    real = browl.overview.fetch_fragment

    async def left_out(
        sparql: FusekiClient, dataset: str, iri: str, default_graphs: tuple[IRI, ...] = (), *, max_bytes: int
    ) -> Fragment:
        fragment = await real(sparql, dataset, iri, default_graphs, max_bytes=max_bytes)
        return dataclasses.replace(fragment, annotations_left_out=AnnotationsLeftOut.FAILED)

    monkeypatch.setattr(browl.overview, "fetch_fragment", left_out)
    assert client.get(ENTITY).status_code == 200
    assert info(client).currsize == 0


def test_not_cached_individual_types(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an individual's page whose types couldn't be read, for its column, isn't cached."""
    app = make_app(settings={"PAGE_CACHE_SIZE": 10})
    with TestClient(app) as client:
        run(client, app, entities=[*ENTITIES, (INDIVIDUAL, EntityType.NAMED_INDIVIDUAL)])
        path = INDIVIDUAL.removeprefix("http:/")
        real = browl.lookup.fetch_types
        monkeypatch.setattr(browl.lookup, "fetch_types", fail_with(SparqlError("no luck")))
        assert client.get(path).status_code == 200
        assert info(client).currsize == 0
        monkeypatch.setattr(browl.lookup, "fetch_types", real)
        client.get(path)
        assert info(client).currsize == 1


def test_not_cached_no_worker(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page whose axioms found no render worker free isn't cached."""
    renderer = client.app.state.renderer
    monkeypatch.setattr(renderer, "entity_axioms", fail_with(NoWorkerError("no worker free")))
    assert client.get(ENTITY).status_code == 200
    assert info(client).currsize == 0


def test_not_cached_preparing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a Usage tab still preparing isn't cached, as it changes once the usage table is ready."""
    monkeypatch.setattr(browl.usage_tab, "MAX_STREAMED_USAGES", 4)

    async def count(*args: object) -> int:
        return 10

    monkeypatch.setattr(browl.usage_tab, "count_usages", count)
    assert "Preparing" in client.get(ENTITY, params={"tab": "usage", "panel": "1"}).text
    assert info(client).currsize == 0


def test_not_cached_without_link(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page whose frame lacks the ontology's link, unread, isn't kept, nor served one kept with it."""
    client.get(ENTITY)
    real = PageFrame.ontology_link

    async def no_link(self: PageFrame, request: object) -> object:
        return NO_LINK

    monkeypatch.setattr(PageFrame, "ontology_link", no_link)
    assert b"The &lt;Onto&gt;" not in client.get(ENTITY).content
    assert info(client) == CacheInfo(hits=0, misses=2, maxsize=10, currsize=1)
    monkeypatch.setattr(PageFrame, "ontology_link", real)
    assert b"The &lt;Onto&gt;" in client.get(ENTITY).content
    assert info(client) == CacheInfo(hits=1, misses=2, maxsize=10, currsize=1)


def test_link_in_key(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page is cached apart for each ontology link its frame has.

    A load can become ready between the frame's reading the link and the route's reading the job state.
    """
    first = client.get(ENTITY)
    real = PageFrame.ontology_link

    async def other_link(self: PageFrame, request: Request) -> OntologyLink:
        return dataclasses.replace(await real(self, request), name="Another name", load=1)

    monkeypatch.setattr(PageFrame, "ontology_link", other_link)
    second = client.get(ENTITY)
    assert b"Another name" in second.content and b"Another name" not in first.content
    assert info(client) == CacheInfo(hits=0, misses=2, maxsize=10, currsize=2)


def test_not_cached_poll_past_last(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a poll's page past the last, which shows the first, isn't cached, so the page still 404s."""

    async def one_page(request: object, state: object, iri: str, page: int) -> UsageTab:
        if page > 1:
            raise PageNotFoundError(f"page {page} of 1")
        return UsageTab(count=10, page=page, pages=1, groups=[])

    monkeypatch.setattr(browl.lookup, "read_usage_tab", one_page)
    params = {"tab": "usage", "page": "2", "panel": "1"}
    assert client.get(ENTITY, params=params, headers={"HX-Trigger": POLL_ID}).status_code == 200
    assert client.get(ENTITY, params=params).status_code == 404
    assert info(client).currsize == 0


def test_not_cached_too_large(client: TestClient) -> None:
    """Check that a page over the per-page cap, with its headers, isn't kept but is counted, and one of that size is."""
    cache = client.app.state.page_cache
    client.get(ENTITY)
    size = cache.currbytes
    assert size > len(client.get(ENTITY).content)
    client.delete("/_browl/api/v1/caches")
    cache.maxentrybytes = size - 1
    client.get(ENTITY)
    client.get(ENTITY)
    assert (info(client).currsize, cache.rejected) == (0, 2)
    cache.maxentrybytes = size
    client.get(ENTITY)
    assert (info(client).currsize, cache.rejected, cache.largest) == (1, 2, size)
    client.delete("/_browl/api/v1/caches")
    assert (cache.rejected, cache.largest) == (0, None)


def test_not_cached_gated(data_dir: Path) -> None:
    """Check that the loading page, and admin pages, aren't cached, and that an entity's page is, once loaded."""
    app = make_app(settings={"PAGE_CACHE_SIZE": 10})
    with TestClient(app, follow_redirects=False) as client:
        assert client.get(ENTITY).status_code == 503  # loading
        assert client.get("/_browl/admin/upload").status_code == 200
        assert info(client).currsize == 0
        run(client, app)
        assert client.get("/_browl/admin/upload").status_code == 200
        assert info(client).currsize == 0
        assert client.get(ENTITY).status_code == 200
        assert info(client).currsize == 1


def test_latest_generation(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a newer job makes no difference to the cached home page, which shows only the served load."""
    client.get("/onto")
    jobs = client.app.state.jobs
    state: JobState = client.call(jobs.current)
    assert state.generation is not None
    newer = dataclasses.replace(state, generation=state.generation + 1)

    async def current() -> JobState:
        return newer

    monkeypatch.setattr(jobs, "current", current)
    client.get("/onto")
    assert info(client) == CacheInfo(hits=1, misses=1, maxsize=10, currsize=1)


def test_root_path(app: FastAPI) -> None:
    """Check that a page is cached apart for each root path the app is served under, as its links have it."""
    pages = []
    for root in ("", "/site"):
        with TestClient(app, root_path=root) as client:
            if not root:
                run(client, app)
            pages.append(client.get(f"{root}{ENTITY}").text)
    assert 'href="/site/' in pages[1] and 'href="/site/' not in pages[0]
    assert info(client) == CacheInfo(hits=0, misses=2, maxsize=10, currsize=2)


@pytest.mark.anyio
async def test_not_cached_streamed(app: FastAPI) -> None:
    """Check that a streamed response, which has no body to keep, isn't cached, and a plain one is."""
    request = Request({"type": "http", "app": app, "root_path": "", "path": "/", "headers": [], "query_string": b""})
    request.state.ontology_link = OntologyLink(name="Onto", load=1)

    async def chunks() -> AsyncIterator[bytes]:
        yield b"page"

    async def streamed() -> Response:
        return StreamingResponse(chunks())

    async def plain() -> Response:
        return Response(b"page")

    await cached_page(request, "streamed", streamed)
    assert app.state.page_cache.cache_info().currsize == 0
    await cached_page(request, "plain", plain)
    assert app.state.page_cache.cache_info().currsize == 1


def test_stats_route(client: TestClient) -> None:
    """Check that `GET api/v1/caches` reports the page cache's hits, misses and size."""
    client.get(ENTITY)
    client.get(ENTITY)
    response = client.get("/_browl/api/v1/caches")
    size = client.app.state.page_cache.currbytes
    stats = {
        "kind": "page",
        "name": "page",
        "hits": 1,
        "misses": 1,
        "maxsize": 10,
        "size": 1,
        "maxbytes": 64 * 1024 * 1024,
        "maxentrybytes": MAX_CACHED_PAGE_BYTES,
        "rejected": 0,
    }
    assert response.json()[0] == stats | {"bytes": size, "largest": size}
    assert size > 0
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("max_mb", "maxbytes", "max_page"),
    [(64, 64 * 1024 * 1024, MAX_CACHED_PAGE_BYTES), (1, 1024 * 1024, 256 * 1024), (0, None, MAX_CACHED_PAGE_BYTES)],
)
def test_byte_limit(data_dir: Path, max_mb: int, maxbytes: int | None, max_page: int) -> None:
    """Check that `PAGE_CACHE_MAX_MB` limits the cache's bytes, 0 not at all, and a page to a quarter at most."""
    cache = make_app(settings={"PAGE_CACHE_MAX_MB": max_mb}).state.page_cache
    assert (cache.maxbytes, cache.maxentrybytes) == (maxbytes, max_page)


def test_page_size() -> None:
    """Check that a page's size is its body's and its headers' bytes."""
    assert page_size(CachedPage(b"page", [(b"a", b"bc"), (b"d", b"")])) == 8


def test_cleared_by_admin_route(client: TestClient) -> None:
    """Check that `DELETE api/v1/caches` empties the cache and resets its statistics."""
    client.get(ENTITY)
    client.get(ENTITY)
    assert info(client).currsize == 1
    assert client.delete("/_browl/api/v1/caches").status_code == 204
    assert info(client) == CacheInfo(hits=0, misses=0, maxsize=10, currsize=0)

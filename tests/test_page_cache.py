"""Tests for the page cache (DESIGN.md §2.10): its key, what it keeps and doesn't, eviction, and clearing."""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI

import browl.lookup
import browl.overview
import browl.usage_tab
from browl.auth import SESSION_COOKIE
from browl.caches import CacheInfo
from browl.fuseki import SparqlError
from browl.pages import NO_LINK, PANEL_HEADERS, PageFrame
from browl.render import NoWorkerError
from browl.usage_tab import UsageTab
from tests.helpers import AUTH_ON, TestClient, make_app, session_cookie
from tests.test_lookup import iri_link, run

pytestmark = pytest.mark.usefixtures("data_dir")

ENTITY = "/other.org/y"
"""A class's page, which is also an object property's."""


@pytest.fixture
def app() -> FastAPI:
    """Return an app whose page cache holds 10 pages."""
    return make_app(PAGE_CACHE_SIZE=10)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, with `tests.test_lookup`'s ontology loaded."""
    with TestClient(app, follow_redirects=False) as test_client:
        run(test_client, app)
        yield test_client


def info(client: TestClient) -> CacheInfo:
    """Return the page cache's statistics."""
    return client.app.state.page_cache.cache_info()  # type: ignore[attr-defined,no-any-return]


@pytest.fixture
def overviews(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each IRI whose Overview tab is read, which a cached page doesn't."""
    read: list[str] = []
    real = browl.lookup.read_overview

    async def recorded(request: object, state: object, iri: str, **kwargs: bool) -> object:
        read.append(iri)
        return await real(request, state, iri, **kwargs)  # type: ignore[arg-type]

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
    """Check that the signed-out, a signed-in user and an admin each get their own entry, with their own frame."""
    app = make_app(PAGE_CACHE_SIZE=10, **AUTH_ON)
    with TestClient(app) as client:
        run(client, app)
        pages = {}
        for email in (None, "someone@example.org", AUTH_ON["SEED_ADMINS"][0]):
            client.cookies.clear()
            if email is not None:
                client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, email))
            pages[email] = client.get(ENTITY).text
            assert client.get(ENTITY).text == pages[email]
        assert info(client) == CacheInfo(hits=3, misses=3, maxsize=10, currsize=3)
    signed_out, user, admin = pages.values()
    assert "Admin sign-in" in signed_out and "Sign out" not in signed_out
    assert "Sign out" in user and 'class="admin-link"' not in user
    assert "Sign out" in admin and 'class="admin-link"' in admin


def test_generation(client: TestClient, app: FastAPI, overviews: list[str]) -> None:
    """Check that a page of a new generation is rendered afresh, though no load cleared the cache."""
    old = client.get(ENTITY)
    run(client, app, title="Another title")
    new = client.get(ENTITY)
    assert len(overviews) == 2
    assert b"Another title" in new.content and b"Another title" not in old.content
    assert info(client).currsize == 2


def test_off(data_dir: Path) -> None:
    """Check that `PAGE_CACHE_SIZE=0` turns the cache off."""
    app = make_app(PAGE_CACHE_SIZE=0)
    with TestClient(app) as client:
        run(client, app)
        assert client.get(ENTITY).content == client.get(ENTITY).content
        assert info(client) == CacheInfo(hits=0, misses=0, maxsize=0, currsize=0)


def test_eviction(data_dir: Path, overviews: list[str]) -> None:
    """Check that the least recently used page is evicted once the cache is full."""
    app = make_app(PAGE_CACHE_SIZE=2)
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


def test_not_cached_no_worker(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page whose axioms found no render worker free isn't cached."""
    renderer = client.app.state.renderer  # type: ignore[attr-defined]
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
    """Check that a page whose frame lacks the ontology's link, unread, isn't kept, and that a page kept is used."""
    client.get("/onto")
    real = PageFrame.ontology_link

    async def no_link(self: PageFrame, request: object) -> object:
        return NO_LINK

    monkeypatch.setattr(PageFrame, "ontology_link", no_link)
    assert b"The &lt;Onto&gt;" not in client.get(ENTITY).content
    assert b"The &lt;Onto&gt;" in client.get("/onto").content  # cached, with the link
    assert info(client) == CacheInfo(hits=1, misses=2, maxsize=10, currsize=1)
    monkeypatch.setattr(PageFrame, "ontology_link", real)
    client.get(ENTITY)
    assert info(client).currsize == 2


def test_cleared_by_admin_route(client: TestClient) -> None:
    """Check that `DELETE api/v1/caches` empties the cache and resets its statistics."""
    client.get(ENTITY)
    client.get(ENTITY)
    assert info(client).currsize == 1
    assert client.delete("/_browl/api/v1/caches").status_code == 204
    assert info(client) == CacheInfo(hits=0, misses=0, maxsize=10, currsize=0)

"""Tests for the Individuals tab on class pages and the list of every named individual (U-18, P-48)."""

import re
import sqlite3
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import closing

import pytest
from fastapi import FastAPI
from playwright.sync_api import Locator, Page, expect

import browl.individuals
import browl.lookup
from browl.derived import ALL_INDIVIDUALS
from browl.enums import EntityType, JobStage
from browl.individuals import MAX_MEMBER_TYPES, PAGE_MEMBERS, read_member_page
from browl.usage_tab import UsageTab
from tests.conftest import Build
from tests.helpers import LiveServer, OwnServer, TestClient, connect, derived_stage, make_app
from tests.test_browser import PHONE_FONTS, PHONE_WIDTHS, assert_fits_phone, bullets, expect_beside, settled
from tests.test_lookup import HASH_SCRIPT

pytestmark = pytest.mark.usefixtures("data_dir")

EX = "http://example.org/"
CLASS, INDIVIDUAL = EntityType.CLASS, EntityType.NAMED_INDIVIDUAL
MANY = [f"{EX}T{number}" for number in range(MAX_MEMBER_TYPES + 3)]
"""The types of the individual with more than its line shows."""
BIG = [f"{EX}big{number:03}" for number in range(PAGE_MEMBERS * 2 + 3)]
"""The members of a class with three pages of them."""
TIES = [
    *[(f"{EX}{name}", CLASS) for name in ("TieB", "TieA")],
    *[(f"{EX}{name}", INDIVIDUAL) for name in ("twinB", "twinA")],
]
"""Classes and individuals whose names tie but for case, each declared before the one whose IRI sorts first."""
ENTITIES = [
    *[(f"{EX}{name}", CLASS) for name in ("Animal", "Dog", "Cat", "Empty", "Big")],
    *[(iri, CLASS) for iri in MANY],
    *[(f"{EX}{name}", INDIVIDUAL) for name in ("rex", "fido", "tom", "zed", "many")],
    (f"{EX}pun", CLASS),  # punned: a class and an individual
    (f"{EX}pun", INDIVIDUAL),
    *[(iri, INDIVIDUAL) for iri in BIG],
]
NAMES = {
    f"{EX}rex": ("Rex", None),
    f"{EX}fido": ("fido", None),  # before Rex, by case-folded name
    f"{EX}tom": ("Tom", None),
    f"{EX}zed": ("Zed", None),  # no type
    f"{EX}many": ("Many", None),
    f"{EX}pun": ("Pun", None),
    f"{EX}Animal": ("Animal", None),
    f"{EX}Dog": ("Dog", None),
    f"{EX}Cat": ("Cat", None),
    f"{EX}Big": ("Big", None),
    **{iri: (iri.removeprefix(EX), None) for iri in BIG},
    **{iri: (f"Type {chr(ord('h') - number)}", None) for number, iri in enumerate(MANY)},  # by name, the reverse
    f"{EX}TieA": ("tie", None),
    f"{EX}TieB": ("Tie", None),
    f"{EX}twinA": ("twin", None),
    f"{EX}twinB": ("Twin", None),
}
TYPES = [
    (f"{EX}rex", f"{EX}Dog"),
    (f"{EX}rex", f"{EX}Animal"),  # an asserted indirect type: listed under both
    (f"{EX}rex", f"{EX}Dog"),  # a repeat, kept once
    (f"{EX}fido", f"{EX}Dog"),
    (f"{EX}tom", f"{EX}Cat"),
    (f"{EX}pun", f"{EX}Animal"),
    (f"{EX}tom", f"{EX}undeclared"),  # not a class entity: left out
    (f"{EX}nobody", f"{EX}Cat"),  # not an individual entity: left out
    (f"{EX}Dog", f"{EX}Animal"),  # a class, not an individual (as if punning the other way): left out
    *[(f"{EX}many", iri) for iri in MANY],
    *[(iri, f"{EX}Big") for iri in BIG],
    *[(f"{EX}{individual}", f"{EX}{class_}") for individual in ("twinB", "twinA") for class_ in ("TieB", "TieA")],
]
LINE = re.compile(r"<li>(.*?)</li>", re.DOTALL)
TAG = re.compile(r"<[^>]+>")


def run(
    client: TestClient,
    app: FastAPI,
    entities: list[tuple[str, EntityType]] = ENTITIES,
    types: list[tuple[str, str]] = TYPES,
) -> None:
    """Run a load job whose derived database holds the entities, with `NAMES` and the types."""
    stage = derived_stage(entities, f"{EX}onto", "Onto", names=NAMES, types=types)
    app.state.jobs.register(JobStage.PRE_CACHING, stage)
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)


@pytest.fixture
def app() -> FastAPI:
    """Return an app with default settings."""
    return make_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, with `ENTITIES` loaded."""
    with TestClient(app) as test_client:
        run(test_client, app)
        yield test_client


def lines(page: str) -> list[str]:
    """Return a page's member lines as text, whitespace collapsed."""
    return [" ".join(TAG.sub("", line).split()) for line in LINE.findall(page.split('class="member-list"', 1)[-1])]


def members(app: FastAPI, class_iri: str | None) -> list[tuple[int, str, int | None, int]]:
    """Return a class's `member` rows, or the stand-in's for None: (position, individual, type index, count)."""
    params: tuple[int] | tuple[str]
    with closing(connect(app.state.settings, 1)) as connection:
        if class_iri is None:
            where, params = "m.class = ?", (ALL_INDIVIDUALS,)
        else:
            where, params = "m.class = (SELECT id FROM entity WHERE iri = ? AND type = 'class')", (class_iri,)
        return connection.execute(
            "SELECT m.position, e.iri, m.type_index, m.type_count"
            " FROM member AS m JOIN entity AS e ON e.id = m.individual"
            f" WHERE {where} ORDER BY m.position",
            params,
        ).fetchall()


def test_member_table(client: TestClient, app: FastAPI) -> None:
    """Check `member`: each class's direct members by name from 0, each once, and every individual under the stand-in.

    An asserted indirect type lists the individual under both classes; a type or individual that isn't an entity of
    that kind is left out; an individual with no type is only under the stand-in.
    """
    # Each row has the individual's type index among its types by name, and its type count.
    assert members(app, f"{EX}Dog") == [(0, f"{EX}fido", 0, 1), (1, f"{EX}rex", 1, 2)]
    assert members(app, f"{EX}Animal") == [(0, f"{EX}pun", 0, 1), (1, f"{EX}rex", 0, 2)]
    assert members(app, f"{EX}Cat") == [(0, f"{EX}tom", 0, 1)]
    assert members(app, f"{EX}Empty") == []
    # MANY's sort in reverse: T0, "Type h", is last.
    assert [row[2:] for iri in MANY for row in members(app, iri)] == [(len(MANY) - 1 - n, len(MANY)) for n in range(8)]
    every = members(app, None)
    assert [position for position, *_ in every] == list(range(len(every)))
    assert [iri for _, iri, *_ in every] == [
        *BIG,
        f"{EX}fido",
        f"{EX}many",
        f"{EX}pun",
        f"{EX}rex",
        f"{EX}tom",
        f"{EX}zed",
    ]
    assert {index for _, _, index, _ in every} == {None}
    counts = {iri.removeprefix(EX): count for _, iri, _, count in every if not iri.startswith(f"{EX}big")}
    assert counts == {"fido": 1, "many": len(MANY), "pun": 1, "rex": 2, "tom": 1, "zed": 0}


def test_ties(app: FastAPI) -> None:
    """Check that individuals, and an individual's types, whose names tie but for case are ordered by IRI."""
    with TestClient(app) as client:
        run(client, app, entities=TIES)
        twins = [f"{EX}twinA", f"{EX}twinB"]
        assert [iri for _, iri, *_ in members(app, None)] == twins
        assert members(app, f"{EX}TieA") == [(0, twins[0], 0, 2), (1, twins[1], 0, 2)]
        assert members(app, f"{EX}TieB") == [(0, twins[0], 1, 2), (1, twins[1], 1, 2)]
        assert lines(client.get("/_browl/individuals").text) == ["twin tie, Tie", "Twin tie, Tie"]


def test_tab(client: TestClient) -> None:
    """Check a class's Individuals tab: labeled with its count, last; its members by name, each with its other types."""
    response = client.get("/Dog?tab=individuals")
    assert response.status_code == 200
    labels = re.findall(r'role="tab" id="tab-(\w+)"', response.text)
    assert labels == ["overview", "usage", "individuals"]
    assert ">Individuals (2)</a>" in response.text
    assert lines(response.text) == ["fido", "Rex Animal"]  # Dog isn't repeated on its own tab
    assert '<span class="member-types"><a href="/Animal">' in response.text
    assert '<a href="/rex"><bdi>Rex</bdi></a>' in response.text


@pytest.mark.parametrize("path", ["/Empty", "/rex", "/onto"])
def test_no_tab(client: TestClient, path: str) -> None:
    """Check that a class without members, an individual and the home page have no Individuals tab, and 404 it."""
    assert 'id="tab-individuals"' not in client.get(path).text
    assert client.get(f"{path}?tab=individuals&panel=1").status_code == 404


def test_many_types(client: TestClient) -> None:
    """Check that a line shows `MAX_MEMBER_TYPES` other types, by name, then counts the rest."""
    response = client.get("/T0?tab=individuals")
    names = [f"Type {chr(ord('h') - number)}" for number in range(1, len(MANY))][::-1]  # T0's own left out
    assert lines(response.text) == [f"Many {', '.join(names[:MAX_MEMBER_TYPES])}, +2 more"]
    # T7, "Type a", sorts first: the line shows the five after it, so it's left out before the limit.
    first = client.get("/T7?tab=individuals")
    names = [f"Type {chr(ord('h') - number)}" for number in range(len(MANY) - 1)][::-1]  # T7's own left out
    assert lines(first.text) == [f"Many {', '.join(names[:MAX_MEMBER_TYPES])}, +2 more"]
    listed = client.get("/_browl/individuals?page=3")
    shown = sorted(name for name, _ in (NAMES[iri] for iri in MANY))[:MAX_MEMBER_TYPES]
    assert f"Many {', '.join(shown)}, +3 more" in lines(listed.text)


def test_tab_paging(client: TestClient) -> None:
    """Check the tab's pages: 50 to a page, `page=1` redirected, past the last or malformed a 404, a panel alone."""
    first = client.get("/Big?tab=individuals")
    assert lines(first.text)[:2] == ["big000", "big001"] and len(lines(first.text)) == PAGE_MEMBERS
    assert 'aria-label="Individuals pages"' in first.text
    assert 'href="/Big?tab=individuals&amp;page=2"' in first.text
    assert 'hx-get="/Big?tab=individuals&amp;page=2&amp;panel=1"' in first.text
    last = client.get("/Big?tab=individuals&page=3")
    assert lines(last.text) == [iri.removeprefix(EX) for iri in BIG[2 * PAGE_MEMBERS :]]
    redirect = client.get("/Big?tab=individuals&page=1", follow_redirects=False)
    assert (redirect.status_code, redirect.headers["Location"]) == (301, "/Big?tab=individuals")
    assert client.get("/Big?tab=individuals&page=1&panel=1").status_code == 200
    assert client.get("/Big?tab=individuals&page=4&panel=1").status_code == 404
    for page in ("4", "0", "02", "x"):
        assert client.get(f"/Big?tab=individuals&page={page}").status_code == 404
    panel = client.get("/Big?tab=individuals&page=2&panel=1")
    assert panel.headers["X-Robots-Tag"] == "noindex"
    assert "<html" not in panel.text and lines(panel.text)[0] == f"big{PAGE_MEMBERS:03}"


def test_page_reads_bounded(client: TestClient, app: FastAPI) -> None:
    """Check that a page reads its lines' types in two statements, for the counts and the types.

    At most one type past a line's is read for each.
    """
    statements: list[str] = []
    with closing(connect(app.state.settings, 1)) as connection:
        (t0,) = connection.execute("SELECT id FROM entity WHERE iri = ? AND type = 'class'", (MANY[0],)).fetchone()
        connection.set_trace_callback(statements.append)
        read_member_page(connection, ALL_INDIVIDUALS, 3, "_browl", "/")
        read_member_page(connection, t0, 1, "_browl", "/")
        connection.set_trace_callback(None)
        reads = [statement for statement in statements if "FROM member" in statement]
        assert len(reads) == 8  # the count, the lines, then their types' counts and types, for each page
        assert len(connection.execute(reads[-1]).fetchall()) == MAX_MEMBER_TYPES + 1


@pytest.mark.parametrize("count", [PAGE_MEMBERS, PAGE_MEMBERS + 1])
def test_page_boundary(app: FastAPI, count: int) -> None:
    """Check that exactly a page of members has no second page, and one more has a second page of one line."""
    with TestClient(app) as client:
        run(client, app, entities=[(f"{EX}Big", CLASS), *[(iri, INDIVIDUAL) for iri in BIG[:count]]])
        second = client.get("/Big?tab=individuals&page=2")
        if count == PAGE_MEMBERS:
            assert second.status_code == 404
            assert 'class="pager"' not in client.get("/Big?tab=individuals").text
        else:
            assert lines(second.text) == [f"big{PAGE_MEMBERS:03}"]


def test_list(client: TestClient) -> None:
    """Check the list of every named individual: each once, untyped too, by name, paged, its link marked current."""
    response = client.get("/_browl/individuals")
    assert response.status_code == 200
    assert '<a href="/_browl/individuals" aria-current="page">Individuals</a>' in response.text
    assert '<summary>Browse<span class="current-browse">: Individuals</span></summary>' in response.text
    assert "<title>Individuals ·" in response.text
    shown = lines(response.text)
    assert len(shown) == PAGE_MEMBERS and shown[0] == "big000 Big"
    # More than a page: the range and the pager beside the heading, not the count.
    assert '<h1 id="individuals-name">Individuals</h1>' in response.text
    assert '<p class="note">Showing 1–50 of 109</p>' in response.text
    third = client.get("/_browl/individuals?page=3")
    assert '<p class="note">Showing 101–109 of 109</p>' in third.text
    last = lines(third.text)
    assert last[:4] == ["big100 Big", "big101 Big", "big102 Big", "fido Dog"]
    assert last[-4:] == ["Pun Animal", "Rex Animal, Dog", "Tom Cat", "Zed"]
    assert 'rel="next nofollow"' in response.text
    assert client.get("/_browl/individuals?page=4").status_code == 404
    assert client.get("/_browl/individuals?page=x").status_code == 404
    redirect = client.get("/_browl/individuals?page=1", follow_redirects=False)
    assert (redirect.status_code, redirect.headers["Location"]) == (301, "/_browl/individuals")
    panel = client.get("/_browl/individuals?page=2&panel=1")
    assert panel.status_code == 200 and "<html" not in panel.text
    assert "Showing 51–100 of 109" in panel.text  # the heading row is swapped with the page


def test_list_none(app: FastAPI) -> None:
    """Check that the list of an ontology with no individuals says "None.", and is still linked."""
    with TestClient(app) as client:
        run(client, app, entities=[(f"{EX}Animal", CLASS)])
        response = client.get("/_browl/individuals")
        assert response.status_code == 200
        assert '<p class="note">None.</p>' in response.text
        assert '<h1 id="individuals-name">Individuals</h1>' in response.text and "Showing" not in response.text
        assert '<a href="/_browl/individuals" aria-current="page">' in response.text
        assert client.get("/_browl/individuals?page=2").status_code == 404
        assert '<a href="/_browl/individuals">Individuals</a>' in client.get("/Animal").text
        assert 'id="tab-individuals"' not in client.get("/Animal").text


def test_fallback_redirect_keeps_page(client: TestClient) -> None:
    """Check that the fallback route's redirect to a class's own URL keeps the Individuals tab and its page."""
    assert client.get("/pun?tab=individuals").status_code == 404  # pun, the class, has no members
    fallback = "/_browl/iri?iri=http%3A%2F%2Fexample.org%2FDog&tab=individuals&page=2"
    redirect = client.get(fallback, follow_redirects=False)
    assert (redirect.status_code, redirect.headers["Location"]) == (302, "/Dog?tab=individuals&page=2")
    empty = client.get("/_browl/iri?iri=http%3A%2F%2Fexample.org%2FEmpty&tab=individuals", follow_redirects=False)
    assert (empty.status_code, empty.headers["Location"]) == (302, "/Empty")  # no members: the tab is dropped


def test_count_read_once(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page of a class's tab reads its member count once, as does the fallback route."""
    counted: list[int] = []

    def member_count(connection: sqlite3.Connection, class_id: int) -> int:
        counted.append(class_id)
        return count(connection, class_id)

    count = browl.individuals.member_count
    monkeypatch.setattr(browl.lookup, "member_count", member_count)
    monkeypatch.setattr(browl.individuals, "member_count", member_count)
    assert client.get("/Big?tab=individuals&page=2").status_code == 200
    assert len(counted) == 1
    assert client.get("/_browl/iri?iri=http%3A%2F%2Fexample.org%2FBig", follow_redirects=False).status_code == 302
    assert len(counted) == 2


HASHED = [
    (f"{EX}h", CLASS),
    (f"{EX}h#C", CLASS),
    (f"{EX}k", INDIVIDUAL),
    (f"{EX}k#C", CLASS),
    *[(iri, INDIVIDUAL) for iri in BIG[:2]],
]
"""Hash IRIs: at `/h` a class with members, and at `/k` an individual; each path's `#C` a class with members."""
HASHED_TYPES = [(iri, class_) for iri in BIG[:2] for class_ in (f"{EX}h", f"{EX}h#C", f"{EX}k#C")]


def test_hash_page_numbers(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the tab's pages on a page with the hash-IRI script, which its fragment's entity may also have.

    A page past the last or malformed shows the URL's own entity's first page, and the script; `page=1` is redirected
    away, even where the URL's own entity has no Individuals tab. The script's lookup pages through its own route.
    """
    monkeypatch.setattr(browl.individuals, "PAGE_MEMBERS", 1)
    with TestClient(app) as client:
        run(client, app, entities=HASHED, types=HASHED_TYPES)
        assert client.get("/h?tab=individuals&page=2").status_code == 200
        for page in ("3", "x"):
            hashed = client.get(f"/h?tab=individuals&page={page}")  # h#C's URL too
            assert hashed.status_code == 200 and HASH_SCRIPT in hashed.text
            assert lines(hashed.text)[0].startswith("big000 ")
        for path in ("/h", "/k"):
            redirect = client.get(f"{path}?tab=individuals&page=1", follow_redirects=False)
            assert (redirect.status_code, redirect.headers["Location"]) == (301, f"{path}?tab=individuals")
        params = {"path": "/h", "fragment": "C", "tab": "individuals"}
        panel = client.get("/_browl/hash", params=params)
        query = urllib.parse.urlencode({**params, "page": "2", "panel": "1"}).replace("&", "&amp;")
        assert f'hx-get="/_browl/hash?{query}"' in panel.text
        assert 'href="/h?tab=individuals&amp;page=2#C"' in panel.text
        assert client.get("/_browl/hash", params={**params, "page": "3"}).status_code == 404


def test_hash_pages_past_last_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page past the last on a page with the hash-IRI script, which shows the first, isn't cached.

    So a crawler walking `page=` doesn't fill the page cache.
    """
    monkeypatch.setattr(browl.individuals, "PAGE_MEMBERS", 1)
    app = make_app(settings={"PAGE_CACHE_SIZE": 10})
    with TestClient(app) as client:
        run(client, app, entities=HASHED, types=HASHED_TYPES)
        for page in ("2", "3", "4"):
            assert client.get(f"/h?tab=individuals&page={page}").status_code == 200
        assert app.state.page_cache.cache_info().currsize == 1


def test_fallback_url_tab(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check a class's Individuals tab at its fallback URL: its pager's links keep `iri=`."""
    monkeypatch.setattr(browl.individuals, "PAGE_MEMBERS", 1)
    entities = [("urn:example:C", CLASS), *[(iri, INDIVIDUAL) for iri in BIG[:2]]]
    with TestClient(app) as client:
        run(client, app, entities=entities, types=[(iri, "urn:example:C") for iri in BIG[:2]])
        url = "/_browl/iri?iri=urn%3Aexample%3AC&amp;tab=individuals"
        response = client.get("/_browl/iri?iri=urn:example:C&tab=individuals")
        assert response.status_code == 200
        assert ">Individuals (2)</a>" in response.text
        assert lines(response.text) == ["big000"]
        assert f'href="{url}&amp;page=2"' in response.text
        assert f'hx-get="{url}&amp;page=2&amp;panel=1"' in response.text


def test_punned_class(app: FastAPI) -> None:
    """Check that a class that's also an individual has the tab, listing its members."""
    entities = [(f"{EX}pun", CLASS), (f"{EX}pun", INDIVIDUAL), (f"{EX}rex", INDIVIDUAL), (f"{EX}Dog", CLASS)]
    with TestClient(app) as client:
        run(client, app, entities=entities, types=[(f"{EX}rex", f"{EX}pun"), (f"{EX}rex", f"{EX}Dog")])
        response = client.get("/pun?tab=individuals")
        assert response.status_code == 200 and ">Individuals (1)</a>" in response.text
        assert lines(response.text) == ["Rex Dog"]


# Paging in a browser: htmx swaps a page's panel in, and without JS the links and form load whole pages.

PANEL = re.compile(r"[?&]panel=1(&|$)")
NO_JS = pytest.mark.browser_context_args(java_script_enabled=False)
"""Run a test's `page` with JavaScript disabled."""
PAGED = pytest.mark.parametrize("first", ["/Big?tab=individuals", "/_browl/individuals"])
"""The tab's and the list's first pages."""


def serve_individuals(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server with `ENTITIES` loaded."""
    server = live_server(make_app())
    stage = derived_stage(ENTITIES, f"{EX}onto", "Onto", names=NAMES, types=TYPES)
    server.app.state.jobs.register(JobStage.PRE_CACHING, stage)
    server.call(server.app.state.jobs.start())
    server.call(server.app.state.jobs.wait())
    return server


@pytest.fixture(scope="session")
def server(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_individuals`' live server, shared."""
    return shared_server(serve_individuals)


def pager(page: Page) -> Locator:
    """Return the Individuals paging."""
    return page.get_by_role("navigation", name="Individuals pages")


def first_line(page: Page) -> Locator:
    """Return the first individual listed."""
    return page.locator(".member-list li").first


def nth(first: str, number: int) -> str:
    """Return the URL of a page of the tab or the list, given its first's."""
    return f"{first}{'&' if '?' in first else '?'}page={number}"


@PAGED
def test_htmx_paging(page: Page, server: LiveServer, first: str) -> None:
    """Check that Next and the form fetch only a page's panel and push its URL, and Back shows the page before."""
    page.goto(f"{server.url}{first}")
    page.evaluate("window.marker = 1")
    with page.expect_request(PANEL):
        pager(page).get_by_role("link", name="Next page").click()
    expect(page).to_have_url(f"{server.url}{nth(first, 2)}")
    expect(first_line(page)).to_have_text(re.compile(rf"^big{PAGE_MEMBERS:03}"))
    expect(page.locator("main h1")).to_have_count(1)  # the panel alone, not a page inside the page
    settled(page)
    with page.expect_request(PANEL):
        pager(page).get_by_role("spinbutton").fill("3")
        pager(page).get_by_role("spinbutton").press("Enter")
    expect(page).to_have_url(f"{server.url}{nth(first, 3)}")
    page.go_back()
    expect(first_line(page)).to_have_text(re.compile(rf"^big{PAGE_MEMBERS:03}"))
    assert page.evaluate("window.marker") == 1  # no page load


@NO_JS
@PAGED
def test_paging_without_javascript(page: Page, server: LiveServer, first: str) -> None:
    """Check that without JS, Next and the form load whole pages, the first one's URL without `page`."""
    page.goto(f"{server.url}{first}")
    pager(page).get_by_role("link", name="Next page").click()
    expect(page).to_have_url(f"{server.url}{nth(first, 2)}")
    expect(first_line(page)).to_have_text(re.compile(rf"^big{PAGE_MEMBERS:03}"))
    pager(page).get_by_role("spinbutton").fill("1")
    pager(page).get_by_role("spinbutton").press("Enter")
    expect(page).to_have_url(f"{server.url}{first}")
    expect(first_line(page)).to_have_text(re.compile(r"^big000"))


@PAGED
@pytest.mark.parametrize("font", PHONE_FONTS)
@pytest.mark.parametrize("width", PHONE_WIDTHS)
def test_list_fits_phone_width(font_page: Page, server: LiveServer, first: str, width: int, font: int) -> None:
    """Check that the tab and the list, with their pagers, fit a phone's width (#221)."""
    assert_fits_phone(font_page, f"{server.url}{first}", width, font)
    expect(pager(font_page)).to_be_visible()


def test_list_one_page(app: FastAPI) -> None:
    """Check that a list of one page has its count beside the heading, and no range or pager."""
    with TestClient(app) as client:
        run(client, app, entities=[(f"{EX}Dog", CLASS), (f"{EX}rex", INDIVIDUAL), (f"{EX}fido", INDIVIDUAL)])
        response = client.get("/_browl/individuals")
        assert '<h1 id="individuals-name">Individuals <small class="count">(2)</small></h1>' in response.text
        assert "Showing" not in response.text and 'class="pager"' not in response.text


@pytest.mark.parametrize("height", [800, 400])
def test_pager_stays_in_view(page: Page, server: LiveServer, height: int) -> None:
    """Check that the list's paging stays in view, under the navigation bar, once its last line is scrolled to.

    In a tall window the list scrolls in its panel; in a short one, the whole page scrolls.
    """
    page.set_viewport_size({"width": 1280, "height": height})
    page.goto(f"{server.url}/_browl/individuals")
    page.locator(".member-list li").last.scroll_into_view_if_needed()
    expect(page.locator(".member-list li").last).to_be_in_viewport()
    bar = page.locator(".site-bar").bounding_box()
    box = pager(page).bounding_box()
    assert bar is not None and box is not None
    assert bar["y"] + bar["height"] <= box["y"] + 1 and box["y"] + box["height"] <= height
    expect(pager(page).get_by_role("link", name="Next page")).to_be_in_viewport()


def test_pager_beside_heading(page: Page, server: LiveServer) -> None:
    """Check that the list's pager is in its heading's row, on its baseline."""
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{server.url}/_browl/individuals")
    expect_beside(page.locator(".list-head h1"), pager(page))


def test_individuals_bullets(page: Page, server: LiveServer) -> None:
    """Check that individuals have bullets, their text past them, but for an only one on one line (P-91)."""
    page.goto(f"{server.url}/Big?tab=individuals")
    assert bullets(page.locator(".member-list li")) == [True] * PAGE_MEMBERS
    item, name = first_line(page).bounding_box(), first_line(page).locator("a").first.bounding_box()
    assert item is not None and name is not None
    assert name["x"] > item["x"] + 4
    page.goto(f"{server.url}/Cat?tab=individuals")
    assert bullets(page.locator(".member-list li")) == [False]


def test_list_is_region(server: LiveServer, page: Page) -> None:
    """Check that the list's panel, which paging focuses, is a region named by its heading."""
    page.goto(f"{server.url}/_browl/individuals")
    expect(page.get_by_role("region", name="Individuals")).to_have_attribute("id", "tab-panel")


def test_paging_in_short_window_shows_top(page: Page, server: LiveServer) -> None:
    """Check that paging where the page scrolls, not the panel, shows the new page's top, under the heading row."""
    page.set_viewport_size({"width": 1280, "height": 400})
    page.goto(f"{server.url}/_browl/individuals")
    page.locator(".member-list li").last.scroll_into_view_if_needed()
    pager(page).get_by_role("link", name="Next page").click()
    expect(first_line(page)).to_have_text(re.compile(rf"^big{PAGE_MEMBERS:03}"))
    expect(first_line(page)).to_be_in_viewport()
    head = page.locator(".list-head").bounding_box()
    line = first_line(page).bounding_box()
    assert head is not None and line is not None
    assert head["y"] + head["height"] <= line["y"] + 1


def test_heading_row_below_wrapped_bar(page: Page, server: LiveServer) -> None:
    """Check that in a narrow, short window, where the navigation bar wraps, the heading row sticks below it."""
    page.set_viewport_size({"width": 480, "height": 400})
    page.goto(f"{server.url}/_browl/individuals")
    bar = page.locator(".site-bar")
    height = bar.evaluate("(bar) => bar.offsetHeight")
    assert height > 60  # wrapped: taller than the 3.25rem fallback
    page.locator(".member-list li").last.scroll_into_view_if_needed()
    expect(page.locator("html")).to_have_css("--site-bar-height", f"{height}px")
    bar_box, head = bar.bounding_box(), page.locator(".list-head").bounding_box()
    assert bar_box is not None and head is not None
    assert bar_box["y"] + bar_box["height"] <= head["y"] + 1


@pytest.mark.parametrize("first", ["usage", "individuals"])
def test_back_to_other_paged_tab(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    """Check that Back to a paged tab's entry from another paged tab loads that tab, not its panel under the other."""

    async def read_usage_tab(request: object, state: object, iri: str, page: int) -> UsageTab:
        return UsageTab(count=300, page=page, pages=3, groups=[])

    monkeypatch.setattr(browl.lookup, "read_usage_tab", read_usage_tab)
    other = "individuals" if first == "usage" else "usage"
    page.goto(f"{server.url}/Big?tab={first}")
    page.get_by_role("navigation", name=re.compile(r"pages$")).get_by_role("link", name="Next page").click()
    expect(page).to_have_url(f"{server.url}/Big?tab={first}&page=2")
    page.get_by_role("tab", name=re.compile(rf"^{other}", re.IGNORECASE)).click()
    expect(page).to_have_url(f"{server.url}/Big?tab={other}")
    page.go_back()
    expect(page).to_have_url(f"{server.url}/Big?tab={first}")
    selected = page.get_by_role("tab", selected=True)
    expect(selected).to_have_text(re.compile(rf"^{first}", re.IGNORECASE))
    expect(page.get_by_role("navigation", name=re.compile(rf"^{first} pages$", re.IGNORECASE))).to_be_visible()

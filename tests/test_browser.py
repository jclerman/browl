"""Browser tests: what only a browser running browl's scripts shows (the hash-IRI script, htmx, no-JS fallbacks).

They drive headless Chromium, or WebKit or Firefox (`make test-webkit`, `make test-firefox`), through Playwright
against the app on a live server: a shared one (`shared_server`), or, for a test that changes its state, its own
(`live_server`).
"""

import asyncio
import base64
import contextlib
import dataclasses
import functools
import gzip
import hashlib
import itertools
import json
import math
import re
import sqlite3
import threading
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx2
import pytest
import rdflib
from axe_playwright_python.sync_playwright import Axe
from fastapi import FastAPI, Response
from fastapi import Request as HTTPRequest
from playwright.sync_api import Dialog, FloatRect, Locator, Page, Request, Route, ViewportSize, expect
from playwright.sync_api import Error as PlaywrightError
from rdflib.namespace import OWL, RDF

import browl.admin
import browl.home
import browl.individuals
import browl.lookup
import browl.overview
import browl.pages
import browl.upload
import tests.helpers
from browl import owl
from browl.annotations import AnnotationValue, IRIValue, LiteralValue
from browl.auth import SESSION_COOKIE
from browl.connections import ConnectionStore, Grant, Tokens
from browl.derived import Meta
from browl.enums import Cancellable, EntityKind, EntityType, JobStage, Reasoner, Role, SiteState, TokenType
from browl.hierarchy import CHILD_PAGE
from browl.hierarchy_column import MAX_COLUMN_DEPTH, SELF_TYPED, IndividualTypes
from browl.home import Home
from browl.job_view import STAGE_LABELS, CancelOffer
from browl.jobs import AN_ADMIN, JobCancelledError, JobContext, JobState, StageFunction
from browl.jobtypes import ImportResult, StageError, UnregisteredTags
from browl.links import EntityLink
from browl.oauth_clients import Clients
from browl.overview import ReadAxioms
from browl.pager import PageNotFoundError
from browl.pages import mcp_url
from browl.precache.usage_table import Progress
from browl.rdf import IRI, RDFS, XSD
from browl.rdf import RDF as RDF_NS
from browl.search_page import PAGE_SIZE
from browl.trees import MAX_ADDRESS_CHARS, MAX_OPEN
from browl.upload import UploadError
from browl.usage_tab import UsageGroup, UsageTab
from tests.conftest import DATA, Build
from tests.helpers import (
    AUTH_ON,
    SEED_ADMIN,
    THEME_NAMES,
    WAIT_S,
    LiveServer,
    OwnServer,
    StaticServer,
    derived_stage,
    endless,
    iso,
    literals,
    make_app,
    no_axioms,
    no_value_annotations,
    service_tokens,
    session_cookie,
    tokens_of,
    until_sync,
    with_served,
    write_usage_counts,
)
from tests.stress import scaled
from tests.test_frame import contrast
from tests.test_pages import FakeTables
from tests.test_property_usages import COUNTS as USAGE_COUNTS
from tests.test_property_usages import stage as usages_stage
from tests.test_search_page import LABEL, SYNONYM, search_stage
from tests.test_search_page import MANY as MANY_ITEMS
from tests.test_trees import (
    EQUIVALENT,
    FULL_OPEN,
    KIDS,
    SUB_CLASS,
    SUB_PROPERTY,
    WIDE_ROOTS,
    broad_stage,
    full_stage,
    kid,
    tree_stage,
    wide_roots_stage,
)

pytestmark = pytest.mark.usefixtures("data_dir")

EX = "http://example.org"
SPECIAL = f"{EX}/vocab#f{{g}}"
"""A hash IRI whose fragment has characters RFC 3987 forbids, which Turtle can't hold."""
SPECIAL_PATH = f"{EX}/a|b^c"
"""An IRI whose path has characters RFC 3987 forbids, which only some browsers escape (#229)."""

TITLE = "Routing tests"
"""The ontology's title, its home page's heading."""

HASH_ROUTE = re.compile(r"/_browl/hash\?")

NO_JS = pytest.mark.browser_context_args(java_script_enabled=False)
"""Run a test's `page` with JavaScript disabled; its parser then shows `<noscript>`'s content."""

PHONE_FONTS = [
    pytest.param(16, id="default-font"),
    pytest.param(
        24,
        marks=pytest.mark.not_in(
            "webkit",
            reason="WebKit can't set its default font size, and a root font size doesn't move media queries' "
            "breakpoints",
        ),
        id="large-font",
    ),
]
"""Font sizes to check pages at: the browser's default, and a raised one (`font_page`)."""

ColorScheme = Literal["light", "dark"]
"""A color scheme the tests emulate (`page.emulate_media`), and a theme chosen on the switch other than "auto"."""


def routing_entities() -> tuple[str, list[tuple[str, EntityType]]]:
    """Return `tests/data/routing.ttl`'s ontology IRI and classes, `SPECIAL` and `SPECIAL_PATH`."""
    graph = rdflib.Graph().parse(DATA / "routing.ttl")
    ontology = str(next(graph.subjects(RDF.type, OWL.Ontology)))
    classes = sorted(str(iri) for iri in graph.subjects(RDF.type, OWL.Class))
    return ontology, [(iri, EntityType.CLASS) for iri in [*classes, SPECIAL, SPECIAL_PATH]]


def load_stage(server: OwnServer, stage: object) -> None:
    """Run a load job to its end, a stage building its derived database."""
    server.app.state.jobs.register(JobStage.PRE_CACHING, stage)
    server.call(server.app.state.jobs.start())
    server.call(server.app.state.jobs.wait())


def serve_stage(
    live_server: Callable[[FastAPI], OwnServer], stage: object, settings: Mapping[str, object] = {}
) -> OwnServer:
    """Return a live server for an app with these settings, with a stage's derived database loaded."""
    server = live_server(make_app(settings=settings))
    load_stage(server, stage)
    return server


def run_job(server: OwnServer) -> None:
    """Run a load job to its end, its derived database holding `routing_entities`."""
    ontology, entities = routing_entities()
    load_stage(server, derived_stage(entities, ontology, title=TITLE))


def gate(event: asyncio.Event) -> StageFunction:
    """Return a job stage that waits for an event, set on the server's loop (`release`)."""

    async def stage(context: JobContext) -> None:
        await event.wait()

    return stage


async def release(event: asyncio.Event) -> None:
    """Set an event, on the server's loop."""
    event.set()


never = endless()
"""Never answers, in place of a coroutine function."""


def start_endless_job(server: OwnServer) -> None:
    """Start a load job, and return once it's in its loading stage, where it stays until the app shuts down.

    It took down the ontology served, so the site shows "loading".
    """
    reached = threading.Event()
    server.app.state.jobs.register(JobStage.LOADING, endless(reached))
    server.call(server.app.state.jobs.start(stop_serving=True))
    assert reached.wait(WAIT_S)


def serve_routing(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server for an app whose entity URLs are all proxied, at /example.org/…, with the entities loaded.

    That's the manual setup `tests/data/routing.ttl` describes. Authentication is on, so the bar shows "Sign in",
    as to a visitor.
    """
    server = live_server(make_app(settings=AUTH_ON | {"BASE_URL": "http://localhost:8000/"}))
    run_job(server)
    return server


@pytest.fixture(scope="session")
def server(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_routing`'s live server, shared."""
    return shared_server(serve_routing)


@pytest.fixture
def own_server(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return `serve_routing`'s live server, for this test alone, which can change its state."""
    return serve_routing(live_server)


def fail_next_load(server: OwnServer) -> None:
    """Run a load job that fails, having taken down the ontology served, so the site is "not available"."""

    async def fail(context: JobContext) -> None:
        raise StageError("boom")

    server.app.state.jobs.register(JobStage.LOADING, fail)
    server.call(server.app.state.jobs.start(stop_serving=True))
    server.call(server.app.state.jobs.wait())


def sign_in(page: Page, server: LiveServer, email: str = SEED_ADMIN) -> None:
    """Sign the page's browser in with an email address, by default `serve_routing`'s seed admin's."""
    cookie = session_cookie(server.data_dir, email)
    page.context.add_cookies([{"name": SESSION_COOKIE, "value": cookie, "url": server.url}])


def page_until(page: Page, condition: Callable[[], bool], what: str) -> None:
    """Handle the page's events until a condition holds, failing after `WAIT_S`."""
    deadline = time.monotonic() + WAIT_S
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        page.wait_for_timeout(10)


def mark(page: Page) -> None:
    """Set a marker on the page's window, which a page load loses (`marked`)."""
    page.evaluate("window.marker = 1")


def marked(page: Page) -> bool:
    """Return whether the page's window still has the marker `mark` set, so it hasn't loaded again."""
    return page.evaluate("window.marker") == 1


def query_of(url: str) -> dict[str, list[str]]:
    """Return a URL's query parameters."""
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)


# The hash-IRI script (DESIGN.md §2.3, U-13, U-14)


def test_hash_prefix_shows_entity(page: Page, server: LiveServer) -> None:
    """Check that a hash prefix's page with a fragment shows that entity, and takes its title."""
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    expect(page).to_have_title(f"{iso(EX + '/vocab#Gamma')} · {iso('Routing tests')}")


@pytest.mark.parametrize("fragment", ["", "#Nope"])
def test_hash_prefix_not_found(page: Page, server: LiveServer, fragment: str) -> None:
    """Check that a hash prefix's page shows "not found" without a fragment, or with one no entity has."""
    page.goto(f"{server.url}/example.org/vocab{fragment}")
    expect(page.locator("main h1")).to_have_text("Not found")
    expect(page).to_have_title(f"Not found · {iso('Routing tests')}")


@NO_JS
def test_hash_prefix_without_javascript(page: Page, server: LiveServer) -> None:
    """Check that, without JavaScript, a hash prefix's page says it needs it."""
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    message = page.locator("main noscript p")  # Playwright's text matching skips <noscript>
    expect(message).to_be_visible()
    assert "needs JavaScript" in message.inner_text()


@pytest.mark.parametrize("how", ["assign", "click"])
def test_fragment_change_without_reload(page: Page, server: LiveServer, how: str) -> None:
    """Check that changing only the fragment, or following a link that does, shows the new entity without a reload."""
    page.goto(f"{server.url}/example.org/onto#Alpha")
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Alpha")
    mark(page)
    if how == "assign":
        page.evaluate("location.hash = 'Beta'")
    else:  # the link sits outside <main>, which the script replaces
        page.locator("header").evaluate(
            """(header) => header.insertAdjacentHTML("beforeend", '<a href="#Beta">B</a>')"""
        )
        page.click("header a[href='#Beta']")
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Beta")
    assert marked(page)


def test_root_goes_home(page: Page, server: LiveServer) -> None:
    """Check that the site's root, which no entity has, lands on the home page (#259)."""
    page.goto(f"{server.url}/")
    expect(page).to_have_url(f"{server.url}/example.org/onto")
    expect(page.locator("main h1")).to_have_text(TITLE)


@pytest.mark.parametrize(("fragment", "landing", "heading"), [("", "/onto", TITLE), ("#A", "/#A", f"{EX}/#A")])
def test_root_hash_prefix(
    page: Page, live_server: Callable[[FastAPI], OwnServer], fragment: str, landing: str, heading: str
) -> None:
    """Check that a root only hash entities share shows a fragment's entity, and goes home without a fragment.

    From a fragment's entity, emptying the fragment goes home too.
    """
    server = live_server(make_app(settings={"BASE_URL": f"{EX}/"}))
    server.app.state.jobs.register(
        JobStage.PRE_CACHING, derived_stage([(f"{EX}/#A", EntityType.CLASS)], f"{EX}/onto", title=TITLE)
    )
    server.call(server.app.state.jobs.start())
    server.call(server.app.state.jobs.wait())
    page.goto(f"{server.url}/{fragment}")
    expect(page.locator("main h1")).to_have_text(heading)
    expect(page).to_have_url(f"{server.url}{landing}")
    if fragment:
        page.evaluate("location.hash = ''")
        expect(page).to_have_url(f"{server.url}/onto")
        expect(page.locator("main h1")).to_have_text(TITLE)


def test_entity_and_hash_prefix(page: Page, server: LiveServer) -> None:
    """Check that a path that's an entity's and a hash prefix shows the entity, a fragment's, then its own again."""
    page.goto(f"{server.url}/example.org/thing")
    expect(page.locator("main h1")).to_have_text(f"{EX}/thing")
    page.evaluate("location.hash = 'Delta'")
    expect(page.locator("main h1")).to_have_text(f"{EX}/thing#Delta")
    expect(page).to_have_title(f"{iso(EX + '/thing#Delta')} · {iso('Routing tests')}")
    page.evaluate("location.hash = ''")
    expect(page.locator("main h1")).to_have_text(f"{EX}/thing")
    expect(page).to_have_title(f"{iso(EX + '/thing')} · {iso('Routing tests')}")


def test_shared_hash_entity(page: Page, server: LiveServer) -> None:
    """Check that a fragment that the http and https forms of an IRI share shows the choose page, linking both."""
    page.goto(f"{server.url}/example.org/vocab#Epsilon")
    expect(page.locator("main h1")).to_have_text("Choose an entity")
    expect(page.locator("main li code")).to_have_text([f"{EX}/vocab#Epsilon", "https://example.org/vocab#Epsilon"])


def test_query_passed_on(page: Page, server: LiveServer) -> None:
    """Check that the script passes the page's own query, such as the tab, on to the hash route."""
    with page.expect_request(HASH_ROUTE) as request:
        page.goto(f"{server.url}/example.org/vocab?tab=usage#Gamma")
    assert query_of(request.value.url) == {"tab": ["usage"], "path": ["/example.org/vocab"], "fragment": ["Gamma"]}


@pytest.mark.parametrize("new", ["Beta", ""])
def test_stale_response_ignored(page: Page, server: LiveServer, new: str) -> None:
    """Check that a hash route response for an earlier fragment never replaces what a newer one shows (#87, S2).

    The responses are held until the test lets them through, so the order doesn't depend on timing.
    """
    held: dict[str, Route] = {}
    page.route(HASH_ROUTE, lambda route: held.__setitem__(query_of(route.request.url)["fragment"][0], route))
    page.goto(f"{server.url}/example.org/onto#Alpha")
    page_until(page, lambda: "Alpha" in held, "the request for #Alpha")
    page.evaluate(f"location.hash = '{new}'")
    shown = f"{EX}/onto#Beta" if new else TITLE
    if new:
        page_until(page, lambda: new in held, f"the request for #{new}")
        page.wait_for_timeout(100)  # time for the aborted request's handler to run
        expect(page.locator("main h1")).to_have_text(TITLE)  # the served page, not an error
        held[new].continue_()
    expect(page.locator("main h1")).to_have_text(shown)
    stale = held["Alpha"]
    try:
        stale.continue_()
    except PlaywrightError:
        pass  # the script aborted it, so nothing arrives
    else:
        if response := stale.request.response():
            response.finished()
        page.wait_for_timeout(100)  # time for the script to handle it
    expect(page.locator("main h1")).to_have_text(shown)


def test_loading_reloads(page: Page, own_server: OwnServer) -> None:
    """Check that a fragment change while a load job runs, none served, reloads the page to "loading" (#87, C1)."""
    page.goto(f"{own_server.url}/example.org/onto")
    mark(page)
    start_endless_job(own_server)
    page.evaluate("location.hash = 'Alpha'")
    expect(page.locator("main h1")).to_have_text("Loading the ontology")
    expect(page.locator("#load-progress")).to_have_count(1)
    expect(page.locator('meta[http-equiv="refresh"]')).to_have_count(0)  # only in <noscript>, which JS leaves as text
    assert not marked(page)  # reloaded, not swapped in


def test_not_available_reloads(page: Page, own_server: OwnServer) -> None:
    """Check that a fragment change once a later load has failed with none served reloads the page."""
    page.goto(f"{own_server.url}/example.org/onto")
    mark(page)
    fail_next_load(own_server)
    page.evaluate("location.hash = 'Alpha'")
    expect(page.locator("main h1")).to_have_text("Not available")
    assert not marked(page)


def test_fetch_error(page: Page, server: LiveServer) -> None:
    """Check that a hash route request that fails shows an error in place of the content."""
    page.route(HASH_ROUTE, lambda route: route.abort())
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text("Error")
    expect(page).to_have_title("Error")


@pytest.mark.parametrize(
    "path",
    [f"/_browl/iri?iri={urllib.parse.quote(SPECIAL, safe='')}", "/example.org/vocab#f{g}"],
    ids=["redirect", "typed"],
)
def test_special_fragment_found(page: Page, server: LiveServer, path: str) -> None:
    """Check that a hash IRI with `{` `}` in its fragment is found, from the fallback route's redirect or a typed URL.

    The redirect's fragment is escaped, as stored; a typed one is raw in both Chromium and WebKit, and the hash route
    escapes it the same way (#229).
    """
    page.goto(f"{server.url}{path}")
    expect(page.locator("main h1")).to_have_text(SPECIAL)


@pytest.mark.parametrize(
    "path",
    ["/example.org/a|b^c", "/example.org/a%7Cb%5Ec", f"/_browl/iri?iri={urllib.parse.quote(SPECIAL_PATH, safe='')}"],
    ids=["typed", "escaped", "redirect"],
)
def test_special_path_found(page: Page, server: LiveServer, path: str) -> None:
    """Check that an IRI with `|` `^` in its path is found, typed raw or escaped, or from the fallback route's redirect.

    Browsers differ in which of them they escape, and the lookup escapes the rest (#229).
    """
    page.goto(f"{server.url}{path}")
    expect(page.locator("main h1")).to_have_text(SPECIAL_PATH)


def test_special_path_link(page: Page, server: LiveServer) -> None:
    """Check that a link to an IRI with `|` `^` raw in its path finds it, whichever the browser escapes (#229)."""
    page.goto(f"{server.url}/example.org/onto")
    page.evaluate(
        """href => {
            const link = document.createElement("a");
            link.href = href;
            link.id = "special-path";
            link.textContent = "special";
            document.body.append(link);
        }""",
        "/example.org/a|b^c",
    )
    page.locator("#special-path").click()
    expect(page.locator("main h1")).to_have_text(SPECIAL_PATH)


# htmx on the admin status (P-5, A-5)

STATUS = "/_browl/admin/status"
UPLOAD = "/_browl/admin/upload"
LOAD_PROGRESS = "/_browl/load-progress"
"""What the "loading" page polls."""
POLL_S = scaled(0.25)
"""How often the status polls in these tests, more often than the app's."""
REFRESH_S = 1
"""How often the no-JS pages refresh in these tests: a meta refresh reads only whole seconds."""


def wait_for_swap(page: Page, element_id: str) -> None:
    """Wait until a poll's response has been swapped in for an element, so the element is new."""
    page.evaluate("(id) => { document.getElementById(id).stale = true; }", element_id)
    swapped = "(id) => (element => element !== null && element.stale !== true)(document.getElementById(id))"
    page_until(page, lambda: page.evaluate(swapped, element_id), "a poll's response to be swapped in")


def assert_polls_stopped(page: Page) -> None:
    """Check that the page sends no poll for three of the tests' poll intervals.

    Only polls count: a request for something else, such as the logo, may still be on its way in a page just loaded.
    """
    polls: list[str] = []

    def record(request: Request) -> None:
        if urllib.parse.urlsplit(request.url).path in {STATUS, LOAD_PROGRESS}:
            polls.append(request.url)

    page.on("request", record)
    page.wait_for_timeout(POLL_S * 3 * 1000)
    assert polls == []


def assert_one_reload(page: Page, url: str, end: Callable[[], None]) -> None:
    """End a job, and check that the page loads its URL anew only once, though that's slower than several polls (#203).

    The fresh page is held until then: once a poll has found the job ended, a later one mustn't navigate again, which
    would abort it. Once this returns, check the fresh page's content, then that it's new (`marked`).
    """
    mark(page)
    held: list[Route] = []

    def hold(route: Route) -> None:
        if route.request.is_navigation_request():
            held.append(route)
        else:
            route.continue_()

    page.route(url, hold)
    with page.expect_request(lambda request: request.is_navigation_request()):
        end()
    page.wait_for_timeout(POLL_S * 4 * 1000)
    assert len(held) == 1
    held[0].continue_()


@pytest.fixture
def status_server(live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> OwnServer:
    """Return a live server for an app whose status polls every `POLL_S`, with no job yet."""
    monkeypatch.setattr(browl.admin, "STATUS_POLL_S", POLL_S)
    return live_server(make_app())


def test_status_polls_while_running(page: Page, status_server: OwnServer) -> None:
    """Check that the status shows each stage without a reload while a job runs, then loads anew once and stops."""
    jobs = status_server.app.state.jobs
    reasoned, loaded = asyncio.Event(), asyncio.Event()
    jobs.register(JobStage.REASONING, gate(reasoned))
    jobs.register(JobStage.LOADING, gate(loaded))
    jobs.register(JobStage.PRE_CACHING, derived_stage())
    status_server.call(jobs.start())
    watch_policy(page)
    page.goto(f"{status_server.url}{STATUS}")
    current = page.locator("#job-status .step-current .step-label")
    expect(page.locator("#job-status .step-skipped .step-label")).to_have_text("No Reasoner")
    expect(page.locator("#job-status .step-done")).to_have_count(2)
    expect(current).to_have_count(0)
    mark(page)
    status_server.call(release(reasoned))
    expect(current).to_have_text("Storing Triples")
    assert marked(page)
    with page.expect_navigation():
        status_server.call(release(loaded))
    assert not marked(page)
    expect(page.locator("#job-status .step-label").last).to_have_text("Published")
    assert page.url == f"{status_server.url}{STATUS}"
    assert_polls_stopped(page)
    assert violations(page) == []  # htmx works under the Content-Security-Policy


@pytest.mark.parametrize("cancelled", [False, True], ids=["running", "canceled"])
@pytest.mark.parametrize(("stage", "done"), [(JobStage.IMPORTS, 1), (JobStage.LOADING, 3)])
def test_stage_lines(page: Page, status_server: OwnServer, stage: JobStage, done: int, cancelled: bool) -> None:
    """Check that the lines between stages are done only as far as the load got, a skipped stage's included."""
    jobs = status_server.app.state.jobs
    jobs.register(stage, gate(asyncio.Event()))
    status_server.call(jobs.start())
    page.goto(f"{status_server.url}{STATUS}")
    expect(page.locator("#job-status .step-current .step-label")).to_have_text(STAGE_LABELS[stage].current)
    if cancelled:
        answer_dialogs(page)
        page.get_by_role("button", name="Cancel load").click()
        expect(page.locator("#job-status .step-canceled .step-label")).to_have_text(STAGE_LABELS[stage].canceled)
    expect(page.locator("#job-status .step-skipped")).to_have_count(1)
    # Found and measured in one call: a poll between the two would replace the steps, and a removed one has no style.
    lines = page.evaluate(
        """() => Array.from(document.querySelectorAll("#job-status .step:not(:last-child)"),
            (each) => getComputedStyle(each, "::after").backgroundColor)"""
    )
    assert lines == [token_color(page, "done-fg")] * done + [token_color(page, "border")] * (5 - done)


def test_slow_fresh_page_not_aborted(page: Page, status_server: OwnServer) -> None:
    """Check that once a poll finds the job ended, no later poll redirects, aborting a slow fresh page (#203)."""
    jobs = status_server.app.state.jobs
    loaded = asyncio.Event()
    jobs.register(JobStage.LOADING, gate(loaded))
    jobs.register(JobStage.PRE_CACHING, derived_stage())
    status_server.call(jobs.start())
    page.goto(f"{status_server.url}{STATUS}")
    expect(page.locator("#job-status .step-current .step-label")).to_have_text("Storing Triples")
    assert_one_reload(page, f"{status_server.url}{STATUS}", lambda: status_server.call(release(loaded)))
    expect(page.locator("#job-status .step-label").last).to_have_text("Published")
    assert not marked(page)


def test_background_polls_stop(page: Page, status_server: OwnServer) -> None:
    """Check that the status polls while a background build runs, without loading anew, and stops once it ends."""
    jobs = status_server.app.state.jobs
    status_server.call(jobs.start())
    status_server.call(jobs.wait())
    status_server.app.state.usage_tables = FakeTables(Progress(triples=200, scanned=50))
    page.goto(f"{status_server.url}{STATUS}")
    expect(page.locator(".background-title")).to_have_text("After publishing")
    mark(page)
    wait_for_swap(page, "job-status")  # a running poll's
    expect(page.locator(".background-title")).to_have_text("After publishing")
    status_server.app.state.usage_tables = FakeTables()  # the build has ended
    expect(page.locator(".background-title")).to_have_count(0)
    assert_polls_stopped(page)
    assert marked(page)  # swapped in, not loaded anew


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_header_shows_new_ontology(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that, once a load ends, the status and upload pages' header names and links the new ontology (#101)."""
    jobs = status_server.app.state.jobs
    jobs.register(JobStage.PRE_CACHING, derived_stage([], f"{EX}/old", title="Old ontology"))
    status_server.call(jobs.start())
    status_server.call(jobs.wait())
    loaded = asyncio.Event()
    jobs.register(JobStage.LOADING, gate(loaded))
    jobs.register(JobStage.PRE_CACHING, derived_stage([], f"{EX}/new", title="New ontology"))
    status_server.call(jobs.start())
    page.goto(f"{status_server.url}{path}")
    nav = page.get_by_role("navigation", name="Site")
    expect(nav.get_by_role("link", name="Old ontology")).to_be_visible()
    status_server.call(release(loaded))
    nav.get_by_role("link", name="New ontology").click()
    expect(page.locator("main h1")).to_have_text("New ontology")


def hold_removal(server: OwnServer) -> asyncio.Event:
    """Hold the deletion after a job's end, once a load has been replaced; return the gate that lets it go on."""
    jobs = server.app.state.jobs
    remove, removed = jobs._remove_unserved, asyncio.Event()

    async def held(state: JobState, retired: bool) -> None:
        if retired:
            await removed.wait()
        await remove(state, False)  # without the wait for requests

    jobs._remove_unserved = held
    return removed


def open_during_replacement(page: Page, server: OwnServer, path: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Open a page while a load that replaces another runs; return the gate that lets it end, and `hold_removal`'s.

    Waits until the page shows the stage the load is held at: a poll that brought it later would move what's below it,
    such as Cancel, from under the pointer (#397).
    """
    jobs = server.app.state.jobs
    load_stage(server, derived_stage())
    removed, loaded = hold_removal(server), asyncio.Event()
    jobs.register(JobStage.LOADING, gate(loaded))
    server.call(jobs.start())
    page.goto(f"{server.url}{path}")
    expect(page.locator("#job-status .pill")).to_have_text("Running")
    expect(page.locator("#job-status .step-current .step-label")).to_have_text("Storing Triples")
    mark(page)
    return loaded, removed


def replace_load(page: Page, server: OwnServer, path: str) -> asyncio.Event:
    """Open a page while a load that replaces another runs, and let that load end; return `hold_removal`'s gate."""
    loaded, removed = open_during_replacement(page, server, path)
    server.call(release(loaded))
    return removed


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_status_polls_while_removing(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that the pages say the previous ontology is being removed, and are then up to date.

    The status page loads anew, once; the upload page is updated in place, keeping what's chosen.
    """
    removed = replace_load(page, status_server, path)
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    expect(page.locator("#job-status .finishing")).to_have_text("Removing the previous ontology…")
    button = page.get_by_role("button", name="Upload")
    if path == UPLOAD:
        expect(button).to_be_disabled()
    wait_for_swap(page, "job-status")
    assert marked(page)
    page.goto(f"{status_server.url}{path}")  # a page opened meanwhile
    if path == UPLOAD:
        expect(button).to_be_disabled()
        expect(page.locator("#upload-wait")).to_contain_text("browl is removing the previous ontology")
    if path == UPLOAD:
        mark(page)
        status_server.call(release(removed))
    else:
        assert_one_reload(page, f"{status_server.url}{path}", lambda: status_server.call(release(removed)))
    expect(page.locator("#job-status .finishing")).to_have_count(0)
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    assert marked(page) == (path == UPLOAD)  # which is updated in place
    if path == UPLOAD:
        expect(button).to_be_enabled()
        expect(page.locator("#upload-wait")).to_have_count(0)
    assert_polls_stopped(page)


def test_load_finishing_noticed(page: Page, status_server: OwnServer) -> None:
    """Check that an open upload page's notice, help and Upload button say when the load is ready but still finishing.

    The page is updated in place, keeping what's chosen, and the polls leave the open help box open.
    """
    loaded, removed = open_during_replacement(page, status_server, UPLOAD)
    page.set_input_files("#ontology", DATA / "routing.ttl")
    notice, help_text = page.locator(".notice"), page.locator("#upload-wait")
    page.locator(".heading-line .help summary").click()
    wait_for_swap(page, "job-status")
    expect(help_text).to_be_visible()
    expect(help_text).to_have_text(REASON)
    status_server.call(release(loaded))
    expect(notice).to_have_text("Load finishing")
    finishing = "browl is removing the previous ontology; you can upload once that's done."
    expect(help_text).to_have_text(finishing)
    wait_for_swap(page, "job-status")
    expect(help_text).to_be_visible()
    button = page.get_by_role("button", name="Upload")
    button.click(force=True)
    assert bubble(page) == finishing
    expect(button).to_have_accessible_description(finishing)
    status_server.call(release(removed))
    expect(button).to_be_enabled()
    expect(notice).to_have_count(0)
    assert marked(page)
    assert chosen_files(page) == ["routing.ttl"]


def test_uploading_notice_kept(page: Page, status_server: OwnServer) -> None:
    """Check that a status that comes while the form is being sent doesn't replace the notice to stay on the page."""
    page.goto(f"{status_server.url}{UPLOAD}")
    start_endless_job(status_server)
    requests: list[Route] = []
    page.route(f"{status_server.url}{UPLOAD}", lambda route: requests.append(route))
    page.set_input_files("#ontology", DATA / "routing.ttl")
    page.get_by_role("button", name="Upload").click()
    # As the response to a poll sent before the click would.
    page.evaluate("(url) => htmx.ajax('GET', url, { target: '#job-status', swap: 'outerHTML' })", STATUS)
    expect(page.locator("#job-status .pill")).to_have_text("Running")
    page.wait_for_timeout(POLL_S * 1000)
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    assert [route.request.method for route in requests] == ["POST"]
    requests[0].abort()


@NO_JS
@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_status_refreshes_while_removing_without_javascript(
    page: Page, status_server: OwnServer, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Check that, without JavaScript, the pages refresh while the previous ontology is removed, and then stop."""
    monkeypatch.setattr(browl.admin, "STATUS_POLL_S", REFRESH_S)
    removed = replace_load(page, status_server, path)
    expect(page.locator("#job-status .finishing")).to_have_text("Removing the previous ontology…")
    page.wait_for_event("request", lambda request: request.is_navigation_request())
    status_server.call(release(removed))
    expect(page.locator("#job-status .finishing")).to_have_count(0)
    expect(page.locator('meta[http-equiv="refresh"]')).to_have_count(0)
    if path == UPLOAD:
        expect(page.get_by_role("button", name="Upload")).to_be_enabled()


def record_navigations(page: Page) -> list[tuple[str, str]]:
    """Return a list that records the page's navigations from now on, as (method, URL)."""
    navigations: list[tuple[str, str]] = []

    def record(request: Request) -> None:
        if request.is_navigation_request():
            navigations.append((request.method, request.url))

    page.on("request", record)
    return navigations


def refuse_upload(page: Page, server: OwnServer) -> tuple[asyncio.Event, list[tuple[str, str]]]:
    """Submit the upload form, loaded before a job started, while that job runs, so it's refused (409).

    Returns:
        The gate that lets the job end, and a list that records the page's navigations, as (method, URL), from just
        before the form is sent. Its POST is one only without JavaScript, as `static/upload.js` sends it otherwise.
    """
    jobs = server.app.state.jobs
    loaded = asyncio.Event()
    jobs.register(JobStage.LOADING, gate(loaded))
    jobs.register(JobStage.PRE_CACHING, derived_stage([], f"{EX}/new", title="New ontology"))
    page.goto(f"{server.url}{UPLOAD}")
    server.call(jobs.start())
    page.set_input_files("#ontology", DATA / "routing.ttl")
    navigations = record_navigations(page)
    with page.expect_response(lambda response: response.request.method == "POST") as response:
        page.click("button[type=submit]")
    assert response.value.status == 409
    return loaded, navigations


def expect_refusal(page: Page) -> None:
    """Check that the page says why the upload was refused.

    Only for tests with JavaScript: without it, the page may refresh, which drops the message, before it's checked.
    """
    expect(page.get_by_role("alert")).to_have_text(re.compile("a load job is already running"))


def test_refused_upload_page_updated(page: Page, status_server: OwnServer) -> None:
    """Check that a refused upload's page, once the running job ends, is brought up to date, not re-posted (#101).

    Reloading the page would re-send the form, which starts another upload (headless Chromium re-posts without asking).
    """
    loaded, navigations = refuse_upload(page, status_server)
    expect_refusal(page)
    status_server.call(release(loaded))
    nav = page.get_by_role("navigation", name="Site")
    expect(nav.get_by_role("link", name="New ontology")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_count(0)
    page.wait_for_timeout(POLL_S * 3 * 1000)
    assert navigations == []
    assert status_server.call(status_server.app.state.jobs.current()).generation == 1


REASON = "A load is running; you can upload once it ends. You can leave this page meanwhile."
"""Why the Upload button is blocked while a load runs."""


def chosen_files(page: Page) -> list[str]:
    """Return the names of the files chosen in the upload form."""
    names: list[str] = page.evaluate("Array.from(document.getElementById('ontology').files, (file) => file.name)")
    return names


def bubble(page: Page) -> str:
    """Return the browser's validation message on the element in focus, which its bubble shows."""
    message: str = page.evaluate("document.activeElement.validationMessage ?? ''")
    return message


def test_next_upload_prepared_during_load(page: Page, status_server: OwnServer) -> None:
    """Check that, with JS, the next upload can be prepared while a load runs, and sent once it ends.

    Only the Upload button is blocked: a click on it, or Enter, says why, in the browser's bubble, and sends nothing.
    Once the load ends, the page is updated in place, keeping what's chosen. The new name wraps the navigation bar,
    which moves the button to where the bubble was: left open, it would take the click in Firefox.
    """
    title = "New ontology, with a name that wraps the navigation bar"
    jobs = status_server.app.state.jobs
    loaded = asyncio.Event()
    jobs.register(JobStage.LOADING, gate(loaded))
    jobs.register(JobStage.PRE_CACHING, derived_stage([], f"{EX}/new", title=title))
    status_server.call(jobs.start())
    watch_policy(page)
    page.goto(f"{status_server.url}{UPLOAD}")
    mark(page)
    navigations = record_navigations(page)
    button, elk = page.get_by_role("button", name="Upload"), page.get_by_role("radio", name="ELK")
    option = page.locator("[name=stop_serving]")
    expect(button).to_have_accessible_description(REASON)
    top = box(button)["y"]
    button.click(force=True)  # Playwright waits for an aria-disabled button to be enabled
    assert bubble(page) == REASON  # not the missing file's
    elk.check()
    option.check()
    page.set_input_files("#ontology", DATA / "routing.ttl")
    elk.press("Enter")
    assert bubble(page) == REASON
    expect(button).to_be_focused()
    status_server.call(release(loaded))
    expect(button).to_be_enabled()
    expect(page.locator(".notice")).to_have_count(0)
    expect(page.get_by_role("navigation", name="Site").get_by_role("link", name=title)).to_be_visible()
    expect(page.locator(".site-main > .site-name:first-child")).to_have_text(title)  # where a new page has it
    expect(page).to_have_title(re.compile(title))
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    assert_polls_stopped(page)
    assert marked(page)
    assert navigations == []
    expect(elk).to_be_checked()
    expect(option).to_be_checked()
    assert box(button)["y"] > top
    expect(button).to_be_focused()
    with page.expect_navigation():
        button.click()
    state = status_server.call(jobs.current())
    assert (state.generation, state.reasoner, state.stop_serving) == (2, Reasoner.ELK, True)
    assert state.upload_name == "routing.ttl"


def test_upload_page_update_retried(page: Page, status_server: OwnServer) -> None:
    """Check that, if the upload page can't be updated once a load ends, it tries again at the next poll."""
    loaded = asyncio.Event()
    status_server.app.state.jobs.register(JobStage.LOADING, gate(loaded))
    status_server.call(status_server.app.state.jobs.start())
    page.goto(f"{status_server.url}{UPLOAD}")
    page.set_input_files("#ontology", DATA / "routing.ttl")
    tries: list[Route] = []

    def fail_twice(route: Route) -> None:
        tries.append(route)
        if len(tries) == 1:
            route.abort()
        elif len(tries) == 2:
            route.fulfill(status=503, body="")
        else:
            route.continue_()

    page.route(f"{status_server.url}{UPLOAD}", fail_twice)
    status_server.call(release(loaded))
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    assert len(tries) == 3
    assert chosen_files(page) == ["routing.ttl"]


def test_polls_wait_for_page_update(page: Page, status_server: OwnServer) -> None:
    """Check that no poll is sent while the upload page is updated after a load, however slowly.

    A poll would find the load ended too, and update the page again, or load it anew, which loses what's chosen.
    """
    loaded = asyncio.Event()
    status_server.app.state.jobs.register(JobStage.LOADING, gate(loaded))
    status_server.call(status_server.app.state.jobs.start())
    page.goto(f"{status_server.url}{UPLOAD}")
    page.set_input_files("#ontology", DATA / "routing.ttl")
    mark(page)
    held: list[Route] = []
    page.route(f"{status_server.url}{UPLOAD}", lambda route: held.append(route))
    with page.expect_request(f"{status_server.url}{UPLOAD}"):
        status_server.call(release(loaded))
    assert_polls_stopped(page)
    held[0].continue_()
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    assert_polls_stopped(page)
    assert len(held) == 1
    assert marked(page)
    assert chosen_files(page) == ["routing.ttl"]


def test_update_ties_filters_to_new_load(page: Page, status_server: OwnServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the upload page's update gives the search form the new load, so older saved filters don't apply."""
    load_stage(status_server, derived_stage())
    jobs = status_server.app.state.jobs
    loaded = asyncio.Event()
    jobs.register(JobStage.LOADING, gate(loaded))
    status_server.call(jobs.start())
    page.goto(f"{status_server.url}{UPLOAD}")
    search = page.locator("#site-search")
    before = search.get_attribute("data-load")
    mark(page)
    monkeypatch.setattr(tests.helpers, "LOADED_AT", tests.helpers.LOADED_AT + timedelta(days=1))
    status_server.call(release(loaded))
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    after = search.get_attribute("data-load")
    assert marked(page)
    assert None not in {before, after}
    assert after != before
    page.reload()
    expect(search).to_have_attribute("data-load", after or "")


def test_refused_upload_page_blocks_only_button(page: Page, status_server: OwnServer) -> None:
    """Check that a refused upload's page, while a load runs, blocks only the Upload button, which says why."""
    refuse_upload(page, status_server)
    expect_refusal(page)
    expect(page.get_by_role("radio", name="ELK")).to_be_enabled()
    button = page.get_by_role("button", name="Upload")
    expect(button).to_be_disabled()
    button.click(force=True)
    assert bubble(page) == REASON


def test_refusal_shown_until_uploads_can_start(page: Page, status_server: OwnServer) -> None:
    """Check that why an upload was refused still shows while the load is finishing, and goes once uploads can start."""
    load_stage(status_server, derived_stage())
    removed = hold_removal(status_server)
    loaded, _ = refuse_upload(page, status_server)
    expect_refusal(page)
    status_server.call(release(loaded))
    expect(page.locator(".notice")).to_have_text("Load finishing")
    expect(page.locator("#upload-error")).to_be_visible()
    status_server.call(release(removed))
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    expect(page.locator("#upload-error")).to_have_count(0)


def test_signed_out_during_load(page: Page, status_server: OwnServer) -> None:
    """Check that, if the upload page isn't there once a load ends, as when signed out, what's there instead shows."""
    loaded = asyncio.Event()
    status_server.app.state.jobs.register(JobStage.LOADING, gate(loaded))
    status_server.call(status_server.app.state.jobs.start())
    page.goto(f"{status_server.url}{UPLOAD}")
    sign_in_page = "<!DOCTYPE html><title>Sign in</title><h1>Sign in</h1>"
    page.route(f"{status_server.url}{UPLOAD}", lambda route: route.fulfill(content_type="text/html", body=sign_in_page))
    status_server.call(release(loaded))
    expect(page.locator("h1")).to_have_text("Sign in")
    assert page.url == f"{status_server.url}{UPLOAD}"


@NO_JS
def test_upload_form_dimmed_without_javascript(
    page: Page, status_server: OwnServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that, without JavaScript, the whole form is disabled while a load runs, all of it dimmed alike."""
    monkeypatch.setattr(browl.admin, "STATUS_POLL_S", 60)  # no refresh while it's checked
    start_endless_job(status_server)
    page.goto(f"{status_server.url}{UPLOAD}")
    for control in (
        page.get_by_role("radio", name="ELK"),
        page.locator("[name=stop_serving]"),
        page.locator("#ontology"),
        page.get_by_role("button", name="Upload"),
    ):
        expect(control).to_be_disabled()
    for dimmed in (
        "label:has([value=elk])",
        "#stop-serving-label",
        "[name=stop_serving]",
        "#ontology",
        "#upload-button",
    ):
        expect(page.locator(f".upload {dimmed}")).to_have_css("opacity", "0.5")


@NO_JS
def test_refused_upload_page_refreshes_without_javascript(
    page: Page, status_server: OwnServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that, without JavaScript, a refused upload's page refreshes by a GET, never re-posting the form."""
    monkeypatch.setattr(browl.admin, "STATUS_POLL_S", REFRESH_S)
    loaded, navigations = refuse_upload(page, status_server)
    page.wait_for_event("request", lambda request: request.is_navigation_request())
    status_server.call(release(loaded))
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    nav = page.get_by_role("navigation", name="Site")
    expect(nav.get_by_role("link", name="New ontology")).to_be_visible()
    page.wait_for_timeout(REFRESH_S * 2 * 1000)
    posted, *refreshes = navigations
    assert posted == ("POST", f"{status_server.url}{UPLOAD}")
    assert set(refreshes) == {("GET", f"{status_server.url}{UPLOAD}")}
    assert status_server.call(status_server.app.state.jobs.current()).generation == 1


def test_stop_serving_ticked_only_by_its_box(page: Page, status_server: OwnServer) -> None:
    """Check that clicking the text of the option to stop serving, or its help, doesn't tick its box."""
    page.goto(f"{status_server.url}{UPLOAD}")
    text = "Stop serving the current ontology during the load"
    box = page.get_by_role("checkbox", name=text, exact=True)
    page.get_by_text(text, exact=True).click()
    page.locator(".help summary").click()
    page.locator("#stop-serving-note").click()
    expect(box).not_to_be_checked()
    page.keyboard.press("Escape")
    box.click()
    expect(box).to_be_checked()


@pytest.mark.parametrize("width", [1280, 375])
@pytest.mark.parametrize("running", [False, True], ids=["idle", "running"])
def test_upload_help(page: Page, status_server: OwnServer, width: int, running: bool) -> None:
    """Check that the option's help is folded away, opens within the page, also during a load, and closes as menus do.

    Folded or not, it describes the checkbox to screen readers.
    """
    if running:
        start_endless_job(status_server)
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{status_server.url}{UPLOAD}")
    summary, note = page.locator(".upload .help summary"), page.locator("#stop-serving-note")
    expect(note).to_be_hidden()
    expect(page.locator("[name=stop_serving]")).to_have_accessible_description(re.compile("there isn't room for both"))
    summary.click()
    expect(note).to_be_visible()
    shown = box(note)
    assert shown["x"] >= 0
    assert shown["x"] + shown["width"] <= width
    note.click()
    expect(note).to_be_visible()
    page.locator("main h1").click()
    expect(note).to_be_hidden()
    summary.click()
    page.keyboard.press("Escape")
    expect(note).to_be_hidden()
    expect(summary).to_be_focused()


def widen_text(page: Page) -> None:
    """Space out the letters of the page's content, as a font wider than macOS's would.

    The upload page's heading is then about as wide as in CI's Linux font, a quarter wider.
    """
    page.evaluate(
        """() => {
            const sheet = new CSSStyleSheet(); // a <style> would break the Content-Security-Policy
            sheet.replaceSync("main * { letter-spacing: 0.15em; }");
            document.adoptedStyleSheets = [sheet];
        }"""
    )


def place(locator: Locator) -> FloatRect:
    """Return an element's bounding box in the page, wherever it's scrolled to."""
    shown = box(locator)
    return {**shown, "y": shown["y"] + locator.page.evaluate("scrollY")}


def upload_layout(page: Page) -> list[FloatRect]:
    """Return where the parts of the upload page around its notice are: the admin links, the heading and the form."""
    parts = ("main nav[aria-label=Admin]", "main h1", ".upload-controls > fieldset")
    return [place(page.locator(part)) for part in parts]


def assert_nothing_moved(page: Page, before: list[FloatRect]) -> None:
    """Check that `upload_layout` is as before, but for the browser's rounding."""
    for part, was in zip(upload_layout(page), before, strict=True):
        assert part == pytest.approx(was, abs=0.1)


def assert_notice_fits(page: Page, before: list[FloatRect], width: int) -> None:
    """Check that the upload page's notice has moved nothing, and covers nothing, and that its help box fits.

    Args:
        page: The upload page, with a notice.
        before: `upload_layout` without one.
        width: The window's width.
    """
    assert_nothing_moved(page, before)
    links, heading, form = before
    summary = page.locator(".heading-line .help summary")
    for part in (place(page.locator(".notice")), place(summary)):
        assert part["x"] + part["width"] <= width
        assert part["y"] >= links["y"] + links["height"]
        assert part["y"] + part["height"] <= form["y"]
        beside = part["x"] >= heading["x"] + heading["width"]
        assert beside or part["y"] >= heading["y"] + heading["height"]
        assert beside or width < 640
    summary.click()
    shown = place(page.locator("#upload-wait"))
    assert shown["x"] >= 0
    assert shown["x"] + shown["width"] <= width
    assert shown["y"] >= heading["y"] + heading["height"]
    assert_nothing_moved(page, before)


@pytest.mark.parametrize("font", PHONE_FONTS)
@pytest.mark.parametrize("width", [1280, 375, 320])
def test_load_notice_moves_nothing(font_page: Page, status_server: OwnServer, width: int, font: int) -> None:
    """Check that the notice of a running load is beside the heading, or on a phone below it, moving nothing."""
    page = font_page
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{status_server.url}{UPLOAD}")
    widen_text(page)
    before = upload_layout(page)
    start_endless_job(status_server)
    page.reload()
    widen_text(page)
    expect(page.locator(".notice")).to_have_text("Load in progress")
    assert_notice_fits(page, before, width)
    expect(page.locator("#upload-wait")).to_have_text(REASON)


@pytest.mark.parametrize("font", PHONE_FONTS)
@pytest.mark.parametrize("width", [1280, 375, 320])
def test_uploading_notice_moves_nothing(font_page: Page, status_server: OwnServer, width: int, font: int) -> None:
    """Check that the longest notice, shown while the form is sent, is where a load's is, moving nothing either."""
    page = font_page
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{status_server.url}{UPLOAD}")
    widen_text(page)
    posts: list[Route] = []
    page.route(f"{status_server.url}{UPLOAD}", lambda route: posts.append(route))
    page.set_input_files("#ontology", DATA / "routing.ttl")
    before = upload_layout(page)
    page.get_by_role("button", name="Upload").click()
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    assert_notice_fits(page, before, width)
    posts[0].abort()


def test_help_stays_with_text(page: Page, status_server: OwnServer) -> None:
    """Check that the help's "?" is right after the last word it explains, at any width, never alone on a line."""
    page.goto(f"{status_server.url}{UPLOAD}")
    for width in range(320, 440, 4):
        page.set_viewport_size({"width": width, "height": 800})
        gap, drop = page.evaluate(
            """() => {
                const word = [...document.getElementById("stop-serving-label").getClientRects()].at(-1);
                const mark = document.querySelector(".help summary").getBoundingClientRect();
                return [mark.left - word.right, mark.top - word.top];
            }"""
        )
        assert abs(gap) < 2, width
        assert abs(drop) < 10, width


@NO_JS
def test_upload_help_without_javascript(page: Page, status_server: OwnServer) -> None:
    """Check that, without JavaScript, the help's "?" opens and closes it."""
    page.goto(f"{status_server.url}{UPLOAD}")
    summary, note = page.locator(".help summary"), page.locator("#stop-serving-note")
    summary.click()
    expect(note).to_be_visible()
    summary.click()
    expect(note).to_be_hidden()


@NO_JS
@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_status_refreshes_without_javascript(
    page: Page, status_server: OwnServer, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Check that, without JavaScript, the status and upload pages refresh themselves while a job runs."""
    monkeypatch.setattr(browl.admin, "STATUS_POLL_S", REFRESH_S)
    start_endless_job(status_server)
    page.goto(f"{status_server.url}{path}")
    page.wait_for_event("request", lambda request: request.is_navigation_request())


@NO_JS
@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_no_refresh_once_finished(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that, without JavaScript, the status and upload pages don't refresh once the job has ended."""
    load_stage(status_server, derived_stage())
    page.goto(f"{status_server.url}{path}")
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    expect(page.locator('meta[http-equiv="refresh"]')).to_have_count(0)


# htmx on the "loading" page (U-16, P-55)

ONTOLOGY = "/example.org/onto"
"""The routing ontology's page, which a load job puts on "loading"."""


@pytest.fixture
def loading_server(
    live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> tuple[OwnServer, asyncio.Event]:
    """Return `serve_routing`'s server, whose "loading" page polls every `POLL_S`, with a load held at storing.

    The load has taken down the ontology served before.
    Also returns the gate that lets the load go on (`release`). Its pre-caching builds the same entities, so the
    ontology's page shows again once the load ends.
    """
    monkeypatch.setattr(browl.pages, "RETRY_AFTER_S", POLL_S)
    server = serve_routing(live_server)
    loaded = asyncio.Event()
    server.app.state.jobs.register(JobStage.LOADING, gate(loaded))
    server.call(server.app.state.jobs.start(stop_serving=True))
    until_sync(lambda: server.app.state.jobs.state.site is SiteState.LOADING, "the ontology to be taken down")
    return server, loaded


def test_loading_polls_then_reloads(page: Page, loading_server: tuple[OwnServer, asyncio.Event]) -> None:
    """Check that the "loading" page swaps in its progress without a reload, then reloads once, as the load ends."""
    server, loaded = loading_server
    watch_policy(page)
    page.goto(f"{server.url}{ONTOLOGY}")
    expect(page.locator("#load-progress .step-current .step-label")).to_have_text("Storing Triples")
    mark(page)
    wait_for_swap(page, "load-progress")
    assert marked(page)
    with page.expect_navigation():
        server.call(release(loaded))
    assert not marked(page)
    expect(page.locator("main h1")).to_have_text(TITLE)
    assert page.url == f"{server.url}{ONTOLOGY}"
    assert_polls_stopped(page)
    assert violations(page) == []  # htmx works under the Content-Security-Policy


def test_loading_slow_reload_not_aborted(page: Page, loading_server: tuple[OwnServer, asyncio.Event]) -> None:
    """Check that once a poll finds the load ended, no later poll reloads the page again, aborting a slow reload."""
    server, loaded = loading_server
    page.goto(f"{server.url}{ONTOLOGY}")
    expect(page.locator("#load-progress .step-current .step-label")).to_have_text("Storing Triples")
    assert_one_reload(page, f"{server.url}{ONTOLOGY}", lambda: server.call(release(loaded)))
    expect(page.locator("main h1")).to_have_text(TITLE)
    assert not marked(page)


POST_FORM = """href => {
    const form = document.createElement("form");
    form.method = "post";
    form.action = href;
    document.body.append(form);
    form.submit();
}"""
"""Post an empty form to a URL."""


def test_loading_after_post_reloads_by_get(page: Page, loading_server: tuple[OwnServer, asyncio.Event]) -> None:
    """Check that a "loading" page the gate gave a POST reloads by a GET as the load ends, not re-sending the form.

    The ontology's page answers a POST with 405, and headless Chromium re-posts on a reload without asking.
    """
    server, loaded = loading_server
    page.goto(f"{server.url}{ONTOLOGY}")
    with page.expect_navigation():
        page.evaluate(POST_FORM, ONTOLOGY)
    expect(page.locator("#load-progress .step-current .step-label")).to_have_text("Storing Triples")
    navigations = record_navigations(page)
    server.call(release(loaded))
    expect(page.locator("main h1")).to_have_text(TITLE)
    assert navigations == [("GET", f"{server.url}{ONTOLOGY}")]


def test_loading_hash_page_reloads(page: Page, loading_server: tuple[OwnServer, asyncio.Event]) -> None:
    """Check that a hash IRI's "loading" page reloads as the load ends, though going to its URL would only scroll."""
    server, loaded = loading_server
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("#load-progress .step-current .step-label")).to_have_text("Storing Triples")
    mark(page)
    server.call(release(loaded))
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    assert not marked(page)


@NO_JS
def test_loading_refreshes_without_javascript(
    page: Page, loading_server: tuple[OwnServer, asyncio.Event], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that, without JavaScript, the "loading" page refreshes itself, showing the ontology once the load ends."""
    server, loaded = loading_server
    monkeypatch.setattr(browl.pages, "RETRY_AFTER_S", REFRESH_S)  # not POLL_S: a meta refresh reads only whole seconds
    polls: list[str] = []
    page.on("request", lambda request: polls.append(request.url))
    page.goto(f"{server.url}{ONTOLOGY}")
    expect(page.locator("main h1")).to_have_text("Loading the ontology")
    expect(page.locator('meta[http-equiv="refresh"]')).to_have_count(1)
    page.wait_for_event("request", lambda request: request.is_navigation_request())
    server.call(release(loaded))
    expect(page.locator("main h1")).to_have_text(TITLE)
    assert not [url for url in polls if "/load-progress" in url]  # htmx doesn't run


# Upload refusal (#67; PR #65's review, C3)

UPLOAD_MB = 64
"""The upload's size: far more than the socket buffers hold, so the browser is still sending when it's refused."""


@pytest.mark.parametrize(
    ("name", "limit", "status", "reason"),
    [
        ("ontology.owl", 1000, 413, "the upload is larger than the limit of 1,000 bytes"),
        ("ontology.ttl", None, 400, "the file's name says Turtle, but its content looks like RDF/XML"),
    ],
)
def test_upload_refused_early(
    page: Page,
    live_server: Callable[[FastAPI], OwnServer],
    tmp_path: Path,
    name: str,
    limit: int | None,
    status: int,
    reason: str,
) -> None:
    """Check that a browser shows the refusal page, not a connection reset, for an upload refused while it's sending.

    The server answers once it has read the first bytes, and closes the connection without reading the rest.
    """
    server = live_server(make_app(settings={} if limit is None else {"MAX_UPLOAD_BYTES": limit}))
    upload = tmp_path / name
    with upload.open("wb") as file:
        file.write(b'<?xml version="1.0"?>\n<rdf:RDF ')
        file.truncate(UPLOAD_MB * 2**20)
    page.goto(f"{server.url}{UPLOAD}")
    page.set_input_files("#ontology", upload)
    with page.expect_response(lambda response: response.request.method == "POST") as response:
        page.click("button[type=submit]")
    assert response.value.status == status
    assert response.value.request.resource_type == "xhr"  # sent by upload.js, which gets the response, not a reset
    expect(page.get_by_role("alert")).to_have_text(re.compile(f"The upload was refused: {re.escape(reason)}"))


@pytest.mark.parametrize(
    ("origin", "site"),
    [("http://attacker.test", "cross-site"), ("http://127.0.0.1:1023", "same-site")],
    ids=["other-site", "other-port"],
)
def test_upload_from_another_site_refused(
    page: Page, live_server: Callable[[FastAPI], OwnServer], origin: str, site: str
) -> None:
    """Check that the upload refuses a form submitted from another site's page, or another port's (CSRF).

    The check reads `Sec-Fetch-Site`, which only a browser sets; the page is the test's, served by `page.route`. The
    other port, 1023, is below the ephemeral range the live server's port 0 draws from, and isn't on Chromium's blocked
    list (#205). Playwright doesn't show the browser's `Sec-Fetch-` headers, so the app records the one it gets.
    """
    app = make_app()
    sites: list[str | None] = []

    @app.middleware("http")
    async def record_site(request: HTTPRequest, call_next: Callable[[HTTPRequest], Awaitable[Response]]) -> Response:
        if request.method == "POST":
            sites.append(request.headers.get("Sec-Fetch-Site"))
        return await call_next(request)

    server = live_server(app)
    form = (
        f'<form method="post" action="{server.url}{UPLOAD}" enctype="multipart/form-data">'
        '<input name="reasoner" value="none"><button>Upload</button></form>'
    )
    page.route(f"{origin}/", lambda route: route.fulfill(body=form, content_type="text/html"))
    page.goto(f"{origin}/")
    with page.expect_response(lambda response: response.request.method == "POST") as response:
        page.click("button")
    assert response.value.status == 403
    assert sites == [site]
    assert server.call(server.app.state.jobs.current()).stage is None


# Canceling a load or a background build (P-36)

CANCEL_QUESTION = "Cancel this load? The site keeps serving the current ontology."


def answer_dialogs(page: Page, accept: bool = True) -> list[str]:
    """Answer each of the page's confirmations as `accept` says; return the questions asked."""
    questions: list[str] = []

    def reply(dialog: Dialog) -> None:
        questions.append(dialog.message)
        if accept:
            dialog.accept()
        else:
            dialog.dismiss()

    page.on("dialog", reply)
    return questions


def open_cancellable(page: Page, server: OwnServer, path: str, accept: bool = True) -> list[str]:
    """Open a page while a load that keeps the current ontology up runs; return the questions asked, all answered so."""
    questions = answer_dialogs(page, accept)
    watch_policy(page)
    open_during_replacement(page, server, path)[1].set()  # nothing holds the removals
    return questions


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_cancel_load(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that Cancel asks, then cancels the load; the upload page is updated in place, keeping the file chosen."""
    questions = open_cancellable(page, status_server, path)
    if path == UPLOAD:
        page.set_input_files("#ontology", DATA / "routing.ttl")
    page.get_by_role("button", name="Cancel load").click()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    expect(page.locator("#job-status .step-canceled .step-label")).to_have_text("Storing Canceled")
    expect(page.locator("#job-status .served-load")).to_contain_text("The site still serves load 1")
    expect(page.locator("#job-status .finishing")).to_have_count(0)
    expect(page.get_by_role("button", name="Cancel load")).to_have_count(0)
    assert questions == [CANCEL_QUESTION]
    if path == UPLOAD:
        expect(page.get_by_role("button", name="Upload")).to_be_enabled()
        assert marked(page)
        assert page.evaluate("document.getElementById('ontology').files[0].name") == "routing.ttl"
    assert violations(page) == []


def test_cancel_declined(page: Page, status_server: OwnServer) -> None:
    """Check that declining the question sends nothing: neither htmx's request nor the form's."""
    posts: list[str] = []
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)
    questions = open_cancellable(page, status_server, STATUS, accept=False)
    page.get_by_role("button", name="Cancel load").click()
    wait_for_swap(page, "job-status")
    assert questions == [CANCEL_QUESTION]
    assert posts == []
    assert marked(page)
    expect(page.locator("#job-status .pill")).to_have_text("Running")


def abort_poll(route: Route) -> None:
    """Abort a request for the status, unless it's for the page itself, so the page goes out of date."""
    if route.request.is_navigation_request():
        route.continue_()
    else:
        route.abort()


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_cancel_refusal_stays(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that a refused cancel's reason outlasts the polls, and that canceling again asks the right question."""
    jobs = status_server.app.state.jobs
    run_job(status_server)
    reasoned, loaded = asyncio.Event(), asyncio.Event()
    jobs.register(JobStage.REASONING, gate(reasoned))
    jobs.register(JobStage.LOADING, gate(loaded))
    status_server.call(jobs.start(stop_serving=True))
    page.route(f"**{STATUS}", abort_poll)
    questions = answer_dialogs(page)
    page.goto(f"{status_server.url}{path}")
    status_server.call(release(reasoned))
    until_sync(lambda: jobs.state.stage is JobStage.LOADING, "the ontology to be taken down")
    page.get_by_role("button", name="Cancel load").click()
    refusal = page.locator("#cancel-refused")
    expect(refusal).to_contain_text("the current ontology has been taken down since you were asked")
    page.unroute(f"**{STATUS}")
    wait_for_swap(page, "job-status")
    expect(refusal).to_be_visible()
    page.get_by_role("button", name="Cancel load").click()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    expect(refusal).to_be_hidden()
    no_other = "The site has no other ontology, so it will be “not available” until a new upload is loaded."
    assert questions == [CANCEL_QUESTION, f"Cancel this load? {no_other}"]


@NO_JS
def test_cancel_without_javascript(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that, without JS, the form cancels the load at once, and the status page follows.

    The page refreshes itself as often as it does in use, which leaves time to click.
    """
    server = live_server(make_app())
    server.app.state.jobs.register(JobStage.LOADING, gate(asyncio.Event()))
    server.call(server.app.state.jobs.start())
    page.goto(f"{server.url}{UPLOAD}")
    page.get_by_role("button", name="Cancel load").click()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    assert page.url == f"{server.url}{STATUS}"


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_cancel_asks_right_after_poll(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that a Cancel clicked just as a poll has brought a new form still asks, and is sent in place."""
    questions = open_cancellable(page, status_server, path)
    page.evaluate(
        """() => document.addEventListener("htmx:afterSwap", () => setTimeout(() =>
            [...document.querySelectorAll("#cancel-load, #cancel-button")].find((it) => it.checkVisibility()).click()
        ), { once: true })"""
    )
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    assert questions == [CANCEL_QUESTION]
    if path == UPLOAD:
        assert marked(page)


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
@pytest.mark.parametrize("key", [False, True], ids=["mouse", "space"])
def test_cancel_pressed_across_polls(page: Page, status_server: OwnServer, path: str, key: bool) -> None:
    """Check that a click on Cancel counts if polls are answered while the button is pressed, and that they resume."""
    questions = open_cancellable(page, status_server, path)
    button = page.get_by_role("button", name="Cancel load")
    if key:
        button.focus()
        page.keyboard.down("Space")
    else:
        button.hover()
        page.mouse.down()
    for _ in range(2):
        with page.expect_response(lambda response: response.request.method == "GET"):
            pass
    if key:
        page.keyboard.up("Space")
    else:
        page.mouse.up()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")  # shown by a poll
    assert questions == [CANCEL_QUESTION]


def test_cancel_pressed_as_status_replaced(page: Page, status_server: OwnServer) -> None:
    """Check that a click on Cancel counts if its press arrives just as the status is replaced, as by a poll (#397).

    WebKit works out anew what's hovered once a hovered element is removed. If it handles a press just before that, the
    new button stops matching `:active`, though still held. Keeping the page busy in the timer that replaces the status,
    until the press has arrived, makes that order certain.
    """
    questions = open_cancellable(page, status_server, STATUS)
    page.get_by_role("button", name="Cancel load").hover()
    page.evaluate(
        """() => {
            document.addEventListener("pointerdown", (event) => { window.held = event.target; }, { once: true });
            setTimeout(() => {
                const swap = { swapStyle: "outerHTML", swapDelay: 0, settleDelay: 0 };
                htmx.swap("#job-status", document.getElementById("job-status").outerHTML, swap);
                const end = performance.now() + 300;
                while (performance.now() < end);
            });
        }"""
    )
    page.wait_for_timeout(50)
    page.mouse.down()
    for _ in range(2):
        with page.expect_response(lambda response: response.request.method == "GET"):
            pass
    page.wait_for_timeout(50)  # for the response to be swapped in, if it were
    assert page.evaluate("held.id") == "cancel-load"
    assert page.evaluate("held.isConnected"), "a poll replaced the button while it was pressed"
    page.mouse.up()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    assert questions == [CANCEL_QUESTION]


def test_cancel_during_slow_poll(page: Page, status_server: OwnServer) -> None:
    """Check that Cancel is sent, having asked once, though a poll is under way, and others have come due since."""
    questions = open_cancellable(page, status_server, UPLOAD)
    polls: list[Route] = []
    page.route(f"**{STATUS}*", lambda route: polls.append(route))
    page_until(page, lambda: bool(polls), "a poll")
    page.wait_for_timeout(POLL_S * 3 * 1000)
    with page.expect_request("**/admin/cancel*"):
        page.get_by_role("button", name="Cancel load").click()
    page.unroute(f"**{STATUS}*")
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    assert questions == [CANCEL_QUESTION]


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_cancel_asks_once_during_poll(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that a Cancel sent just after a poll asks once, though WebKit reports the poll's abort only later."""
    questions = open_cancellable(page, status_server, path)
    page.evaluate(
        """() => document.addEventListener("htmx:beforeSend", () => setTimeout(() =>
            document.getElementById("cancel-job").requestSubmit()
        ), { once: true })"""
    )
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    assert questions == [CANCEL_QUESTION]


@pytest.mark.parametrize("next_job", ["load", "upload"])
def test_refusal_outlasts_ended_load(page: Page, status_server: OwnServer, next_job: str) -> None:
    """Check that, if the load ends during the question, the upload page goes on saying that nothing was canceled.

    It stays as the load is finished, until an upload is sent, or someone else's load starts.
    """
    jobs = status_server.app.state.jobs
    loaded, removed = open_during_replacement(page, status_server, UPLOAD)
    status_server.app.state.usage_tables = FakeTables(Progress(triples=200, scanned=50))  # so the status polls

    def reply(dialog: Dialog) -> None:
        status_server.call(release(loaded))
        until_sync(lambda: not jobs.state.running, "the load to end")
        dialog.accept()

    page.on("dialog", reply)
    page.get_by_role("button", name="Cancel load").click()
    refusal = page.locator("#cancel-refused")
    expect(page.locator(".notice")).to_have_text("Load finishing")
    expect(refusal).to_have_text("The load had already ended, so nothing was canceled.")
    status_server.call(release(removed))
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    wait_for_swap(page, "job-status")
    expect(refusal).to_be_visible()
    if next_job == "load":
        jobs.register(JobStage.LOADING, never)
        status_server.call(jobs.start())
        expect(page.locator(".notice")).to_have_text("Load in progress")
    else:
        page.route(f"{status_server.url}{UPLOAD}", lambda route: None)  # it's never answered
        page.set_input_files("#ontology", DATA / "routing.ttl")
        page.get_by_role("button", name="Upload").click()
        expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    expect(refusal).to_be_hidden()


def outdate_cancel(route: Route) -> None:
    """Send a Cancel as if the form had been shown for a load that has ended, so it's refused."""
    route.continue_(post_data=re.sub("generation=[0-9]+", "generation=99", route.request.post_data or ""))


def test_refusal_goes_with_load(page: Page, status_server: OwnServer) -> None:
    """Check that why a running load wasn't canceled goes from the upload page once that load ends."""
    loaded, removed = open_during_replacement(page, status_server, UPLOAD)
    page.route("**/admin/cancel*", outdate_cancel)
    answer_dialogs(page)
    page.get_by_role("button", name="Cancel load").click()
    expect(page.locator("#cancel-refused")).to_be_visible()
    status_server.call(release(removed))
    status_server.call(release(loaded))
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    expect(page.locator("#cancel-refused")).to_be_hidden()


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
def test_cancel_keeps_focus(page: Page, status_server: OwnServer, path: str) -> None:
    """Check that the Cancel button keeps the keyboard's focus as polls replace the status."""
    open_cancellable(page, status_server, path)
    button = page.get_by_role("button", name="Cancel load")
    button.focus()
    wait_for_swap(page, "job-status")
    expect(button).to_be_focused()


@pytest.mark.parametrize("font", PHONE_FONTS)
@pytest.mark.parametrize("width", [1100, 375, 320])
def test_cancel_beside_upload(font_page: Page, status_server: OwnServer, width: int, font: int) -> None:
    """Check that, on the upload page, Cancel comes and goes after Upload, moving nothing, and has no twin below."""
    page = font_page
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{status_server.url}{UPLOAD}")
    widen_text(page)
    upload, cancel = page.get_by_role("button", name="Upload"), page.get_by_role("button", name=re.compile("^Cancel"))
    parts = [upload, page.get_by_role("heading", name="Load status")]
    before = [place(part) for part in parts]
    expect(cancel).to_have_count(0)
    start_endless_job(status_server)
    page.reload()
    widen_text(page)
    expect(cancel).to_have_text("Cancel load")
    expect(cancel).to_have_css("opacity", "1")
    for part, was in zip(parts, before, strict=True):
        assert place(part) == pytest.approx(was, abs=0.1)
    beside, shown = place(upload), place(cancel)
    assert shown["x"] + shown["width"] <= width
    if shown["y"] == pytest.approx(beside["y"], abs=0.1):
        assert shown["x"] > beside["x"] + beside["width"]
    else:
        assert width < 640 and font == 24  # there, it may be below, in a space kept for it, as fonts' widths differ
        assert shown["y"] >= beside["y"] + beside["height"]
    page.evaluate("document.getElementById('upload-button').focus()")
    page.keyboard.press(tab_key(page))
    expect(cancel).to_be_focused()


def test_enter_in_upload_form_never_cancels(page: Page, status_server: OwnServer) -> None:
    """Check that Enter in the upload form, while a load runs, clicks Upload, which says why not, rather than Cancel."""
    questions = open_cancellable(page, status_server, UPLOAD)
    page.get_by_role("radio", name="ELK").press("Enter")
    assert bubble(page) == REASON
    assert questions == []


def test_cancel_button_follows_job(page: Page, status_server: OwnServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the button beside Upload names what it cancels, and goes with the job, moving the focus to Upload."""
    open_cancellable(page, status_server, UPLOAD)
    button = page.locator("#cancel-button")
    expect(button).to_have_text("Cancel load")
    offer = browl.admin.job_cancel_offer

    def renamed(job: JobState) -> CancelOffer | None:
        offered = offer(job)
        return None if offered is None else dataclasses.replace(offered, label="Cancel rebuild")

    monkeypatch.setattr(browl.admin, "job_cancel_offer", renamed)
    expect(button).to_have_text("Cancel rebuild")
    button.focus()
    button.press("Enter")
    expect(button).to_be_hidden()
    expect(page.locator("#upload-button")).to_be_focused()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")


@pytest.mark.parametrize("path", [STATUS, UPLOAD])
@pytest.mark.parametrize("width", [1100, 375, 320])
def test_usage_table_help(page: Page, status_server: OwnServer, width: int, path: str) -> None:
    """Check the help beside Cancel usage table: it fits, moves nothing, and stays open, and in focus, across polls."""
    jobs = status_server.app.state.jobs

    async def imports(context: JobContext) -> None:
        context.imports.append(ImportResult(f"{EX}/a", triples=5))

    jobs.register(JobStage.IMPORTS, imports)
    load_stage(status_server, derived_stage())
    status_server.app.state.usage_tables = FakeTables(Progress(triples=200, scanned=50))
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{status_server.url}{path}")
    expect(page.get_by_role("button", name="Cancel usage table")).to_be_visible()
    note, summary = page.locator("#usage-table-note"), page.locator("#usage-table-note-summary")
    expect(note).to_be_hidden()
    imported = page.locator(".imports ul")
    page.locator(".imports summary").click()
    expect(imported).to_be_visible()
    # Measured in one call, as polls replace the elements between two.
    places = """() => ["#cancel-usage-table", "#usage-table-note-summary", "#usage-table-note"].map((each) => {
        const { x, y, width, height } = document.querySelector(each).getBoundingClientRect();
        return [x, y + scrollY, width, height];
    })"""
    before = page.evaluate(places)
    assert before[1][0] >= before[0][0] + before[0][2]
    summary.focus()
    page.keyboard.press("Enter")
    expect(note).to_contain_text("Entities with over 20,000 usages show how many they have on their Usage tab")
    expect(note).to_contain_text("The property trees can't show usage counts beside the properties.")
    expect(note).to_be_visible()
    *after, (x, y, note_width, height) = page.evaluate(places)
    for part, was in zip(after, before, strict=False):
        assert part == pytest.approx(was, abs=0.1)
    assert x >= 0 and x + note_width <= width
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    assert page.evaluate("document.documentElement.scrollHeight") + 1 >= y + height
    for _ in range(2):
        wait_for_swap(page, "job-status")
        expect(note).to_be_visible()
        expect(summary).to_be_focused()
        expect(imported).to_be_visible()
    page.keyboard.press("Escape")
    expect(note).to_be_hidden()
    wait_for_swap(page, "job-status")
    expect(note).to_be_hidden()
    status_server.app.state.usage_tables = FakeTables()
    expect(summary).to_have_count(0)


def test_imports_stay_closed(page: Page, status_server: OwnServer) -> None:
    """Check that the imports, open at first as one couldn't be loaded, stay closed across polls once closed."""

    async def imports(context: JobContext) -> None:
        context.imports.append(ImportResult(f"{EX}/a", reason="not found"))

    status_server.app.state.jobs.register(JobStage.IMPORTS, imports)
    load_stage(status_server, derived_stage())
    status_server.app.state.usage_tables = FakeTables(Progress(triples=200, scanned=50))  # so the status polls
    page.goto(f"{status_server.url}{STATUS}")
    imported = page.locator(".imports ul")
    wait_for_swap(page, "job-status")
    expect(imported).to_be_visible()
    page.locator(".imports summary").click()
    expect(imported).to_be_hidden()
    for _ in range(2):
        wait_for_swap(page, "job-status")
        expect(imported).to_be_hidden()


def test_cancel_background_build(page: Page, status_server: OwnServer) -> None:
    """Check that the usage table's build is canceled in place, once asked, and that the polls then stop."""
    tables = status_server.app.state.usage_tables
    run_job(status_server)
    tables._run = never
    status_server.call(tables.start(1, ()))
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(f"{status_server.url}{STATUS}")
    mark(page)
    page.get_by_role("button", name="Cancel usage table").click()
    expect(page.locator("#job-status")).to_contain_text("The usage table's build was canceled")
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    assert_polls_stopped(page)
    assert marked(page)


class HeldUpload:
    """Holds the server's receiving of uploads, once their job has started, so the browser is still sending the file.

    Attributes:
        file: A file far larger than the socket buffers hold.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Hold uploads from now on, until `release`."""
        self.file = tmp_path / "large.ttl"
        self.file.write_bytes((DATA / "routing.ttl").read_bytes() + b"# more\n" * 1_500_000)
        self._released = threading.Event()
        self._error: Exception | None = None
        flush = browl.upload._Upload.flush

        async def held(upload: browl.upload._Upload) -> None:
            while not self._released.is_set():
                await asyncio.sleep(0.01)
            if self._error is not None:
                raise self._error
            await flush(upload)

        monkeypatch.setattr(browl.upload._Upload, "flush", held)

    def release(self, error: Exception | None = None) -> None:
        """Let uploads go on, or fail."""
        self._error = error
        self._released.set()


@pytest.fixture
def held_upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> HeldUpload:
    """Return a hold on the uploads the server receives."""
    return HeldUpload(monkeypatch, tmp_path)


def start_upload(page: Page, server: OwnServer, held: HeldUpload) -> Locator:
    """Send the upload form, with ELK chosen, from a page just opened; return the Cancel button, once it shows."""
    watch_policy(page)
    page.goto(f"{server.url}{UPLOAD}")
    mark(page)
    page.get_by_role("radio", name="ELK").check()
    page.set_input_files("#ontology", held.file)
    page.get_by_role("button", name="Upload").click()
    button = page.get_by_role("button", name="Cancel load")
    expect(button).to_be_visible()
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    expect(page.get_by_role("list", name="Load stages").locator(".step-current .step-label")).to_have_text("Uploading")
    return button


def assert_upload_cancelled(page: Page, server: OwnServer, generation: int, stage: str = "Upload Canceled") -> None:
    """Check that the page shows its own load as canceled, without an alert, with the file and options kept."""
    expect(page.locator("#job-status .step-canceled .step-label")).to_have_text(stage)
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    expect(page.locator(".notice")).to_have_count(0)
    expect(page.locator(".upload-progress")).to_be_hidden()
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(page.get_by_role("radio", name="ELK")).to_be_checked()
    assert chosen_files(page) == ["large.ttl"]
    assert marked(page)
    assert violations(page) == []
    state = server.app.state.jobs.state
    assert (state.generation, state.reason) == (generation, "canceled by an admin")


@pytest.mark.parametrize("served", [True, False], ids=["served", "none-served"])
def test_cancel_while_sending(
    page: Page, status_server: OwnServer, held_upload: HeldUpload, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Check that the sender can cancel as the file is sent, which stops the sending, and can then upload again.

    The server doesn't answer the upload, so only the page can end it.
    """
    answered = asyncio.Event()

    async def refusal(*args: object) -> Response:
        await answered.wait()
        return Response(status_code=409)

    monkeypatch.setattr(browl.admin, "refusal", refusal)
    if served:
        load_stage(status_server, derived_stage())
    questions = answer_dialogs(page)
    aborted: list[str] = []
    page.on("requestfailed", lambda request: aborted.append(request.method))
    start_upload(page, status_server, held_upload).click()
    assert_upload_cancelled(page, status_server, 2 if served else 1)
    page_until(page, lambda: "POST" in aborted, "the sending to stop")
    kept = "The site keeps serving the current ontology."
    none = "The site has no other ontology, so it will be “not available” until a new upload is loaded."
    assert questions == [f"Cancel this load? {kept if served else none}"]
    assert_polls_stopped(page)
    status_server.call(release(answered))  # replacing the served load waits for requests in progress
    held_upload.release()
    status_server.app.state.jobs.register(JobStage.PRE_CACHING, derived_stage())
    page.get_by_role("button", name="Upload").click()
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    expect(page.locator("#job-status .job-summary")).to_contain_text(f"Load {3 if served else 2} ")
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()


def test_cancel_declined_while_sending(page: Page, status_server: OwnServer, held_upload: HeldUpload) -> None:
    """Check that declining to cancel lets the upload go on, as do the polls, to a page of its own."""
    answer_dialogs(page, accept=False)
    start_upload(page, status_server, held_upload).click()
    wait_for_swap(page, "job-status")
    wait_for_swap(page, "job-status")
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    with page.expect_navigation():
        held_upload.release()
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    expect(page.locator(".notice")).to_have_count(0)
    assert_polls_stopped(page)


def test_polls_while_sending_move_nothing(page: Page, status_server: OwnServer, held_upload: HeldUpload) -> None:
    """Check that, as the file is sent, the polls leave the page's top, an open help box and the focus as they were."""
    button = start_upload(page, status_server, held_upload)
    before = upload_layout(page)
    page.locator(".heading-line .help summary").click()
    button.focus()
    wait_for_swap(page, "job-status")
    wait_for_swap(page, "job-status")
    expect(button).to_be_focused()
    expect(page.locator("#upload-wait")).to_be_visible()
    assert_nothing_moved(page, before)
    held_upload.release()


def test_refused_cancel_while_sending(page: Page, status_server: OwnServer, held_upload: HeldUpload) -> None:
    """Check that a refused Cancel says why, as the upload goes on, and its polls."""
    page.route("**/admin/cancel*", outdate_cancel)
    answer_dialogs(page)
    start_upload(page, status_server, held_upload).click()
    refusal = page.locator("#cancel-refused")
    expect(refusal).to_have_text("The load had already ended, so nothing was canceled.")
    wait_for_swap(page, "job-status")
    wait_for_swap(page, "job-status")
    expect(refusal).to_be_visible()
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    with page.expect_navigation():
        held_upload.release()
    expect(page.locator("#job-status .pill")).to_have_text("Ready")


@pytest.mark.parametrize("failure", ["500", "abort"])
def test_failed_cancel_while_sending(
    page: Page, status_server: OwnServer, held_upload: HeldUpload, failure: str
) -> None:
    """Check that the upload and its polls go on if the request to cancel it fails."""
    failed: list[Route] = []

    def fail(route: Route) -> None:
        if failure == "abort":
            route.abort()
        else:
            route.fulfill(status=500, body="Internal Server Error")
        failed.append(route)

    page.route("**/admin/cancel*", fail)
    answer_dialogs(page)
    start_upload(page, status_server, held_upload).click()
    page_until(page, lambda: bool(failed), "the Cancel to fail")
    wait_for_swap(page, "job-status")
    wait_for_swap(page, "job-status")
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    with page.expect_navigation():
        held_upload.release()
    expect(page.locator("#job-status .pill")).to_have_text("Ready")


@pytest.mark.parametrize("end", ["failed", "sent", "ready"])
def test_upload_ends_during_question(page: Page, status_server: OwnServer, held_upload: HeldUpload, end: str) -> None:
    """Check an upload that ends while the question is open, then accepted: it's canceled, unless its load has ended.

    If that has failed, the page says why; if it's ready, the upload's own response brings the page up to date.
    """
    jobs = status_server.app.state.jobs
    if end == "sent":
        jobs.register(JobStage.LOADING, never)

    def reply(dialog: Dialog) -> None:
        held_upload.release(UploadError("too odd") if end == "failed" else None)
        ended = (lambda: jobs.state.stage is JobStage.LOADING) if end == "sent" else (lambda: jobs._work is None)
        until_sync(ended, "the upload to end")
        dialog.accept()

    page.on("dialog", reply)
    start_upload(page, status_server, held_upload).click()
    if end == "failed":
        expect(page.locator("#upload-error")).to_have_text("The upload was refused: too odd")
        expect(page.locator("#job-status .pill")).to_have_text("Failed")
    elif end == "sent":
        assert_upload_cancelled(page, status_server, 1, "Storing Canceled")
    else:
        expect(page.locator(".notice")).to_have_count(0)
        expect(page.locator(".upload-progress")).to_be_hidden()
        expect(page.locator("#job-status .pill")).to_have_text("Ready")
        expect(page.get_by_role("button", name="Upload")).to_be_enabled()


def test_upload_again_during_update(page: Page, status_server: OwnServer, held_upload: HeldUpload) -> None:
    """Check an upload sent again while the page is updated after the first failed, and then canceled.

    The update, which is of before the second upload, doesn't replace its notice; and the first's error goes.
    """
    held: list[Route] = []
    posts: list[Route] = []

    def route_upload(route: Route) -> None:
        if route.request.method == "GET":
            held.append(route)
            return
        posts.append(route)
        if len(posts) == 1:
            route.abort()
        else:
            route.continue_()

    answer_dialogs(page)
    watch_policy(page)
    page.goto(f"{status_server.url}{UPLOAD}")
    mark(page)
    copy = page.request.get(f"{status_server.url}{UPLOAD}")
    page.route(f"{status_server.url}{UPLOAD}", route_upload)
    page.get_by_role("radio", name="ELK").check()
    page.set_input_files("#ontology", held_upload.file)
    button = page.get_by_role("button", name="Upload")
    button.click()
    expect(page.locator("#upload-error")).to_have_text("The upload failed: the connection to the server was lost.")
    page_until(page, lambda: bool(held), "the update")
    button.click()
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    held[0].fulfill(response=copy)
    page.unroute(f"{status_server.url}{UPLOAD}")
    cancel = page.get_by_role("button", name="Cancel load")
    expect(cancel).to_be_visible()  # shown by a poll, which waited for the update
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    cancel.click()
    assert_upload_cancelled(page, status_server, 1)


def test_own_cancel_not_shown_as_refused(page: Page, status_server: OwnServer, held_upload: HeldUpload) -> None:
    """Check that the upload's refusal, if it comes before the answer to the Cancel that caused it, isn't shown."""
    held: list[Route] = []
    page.route("**/admin/cancel*", lambda route: held.append(route))
    answer_dialogs(page)
    refused: list[int] = []
    page.on("response", lambda response: refused.append(response.status))
    start_upload(page, status_server, held_upload).click()
    page_until(page, lambda: bool(held), "the Cancel to be sent")
    answer = held[0].fetch()
    page_until(page, lambda: 409 in refused, "the upload's refusal")
    page.wait_for_timeout(POLL_S * 1000)
    expect(page.locator("#upload-error")).to_have_count(0)
    held[0].fulfill(response=answer)
    assert_upload_cancelled(page, status_server, 1)


@pytest.mark.parametrize("answered", [True, False], ids=["answered", "unanswered"])
def test_cancel_upload_from_another_tab(
    page: Page, status_server: OwnServer, held_upload: HeldUpload, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    """Check that a load canceled elsewhere while its file is sent tells the sender so, and stops the sending.

    A browser may read the refusal only once it has sent the file, so a poll says it too.
    """
    if not answered:
        monkeypatch.setattr(browl.admin, "refusal", never)
    start_upload(page, status_server, held_upload)
    other = page.context.new_page()
    other.on("dialog", lambda dialog: dialog.accept())
    other.goto(f"{status_server.url}{STATUS}")
    other.get_by_role("button", name="Cancel load").click()
    expect(other.locator("#job-status .step-canceled .step-label")).to_have_text("Upload Canceled")
    alert = page.get_by_role("alert")
    expect(alert).to_have_text("The upload was refused: canceled by an admin")
    expect(page.get_by_role("button", name="Upload")).to_be_enabled()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    expect(page.locator(".notice")).to_have_count(0)
    assert_polls_stopped(page)
    expect(alert).to_be_visible()
    if not answered:
        assert chosen_files(page) == ["large.ttl"]


def test_earlier_cancel_not_taken_for_upload(page: Page, status_server: OwnServer) -> None:
    """Check that an earlier upload's cancel, which the status shows until this one's job starts, doesn't stop it."""
    page.goto(f"{status_server.url}{UPLOAD}")

    async def cancelled_upload() -> None:
        jobs = status_server.app.state.jobs
        with contextlib.suppress(JobCancelledError):
            async with jobs.upload():
                jobs.cancel(Cancellable.LOAD, 1, stays_available=False, by=AN_ADMIN)
                await never()

    status_server.call(cancelled_upload())
    posts: list[Route] = []

    def hold(route: Route) -> None:
        if route.request.method == "POST":
            posts.append(route)
        else:
            route.continue_()

    page.route(f"{status_server.url}{UPLOAD}", hold)
    page.set_input_files("#ontology", DATA / "routing.ttl")
    page.get_by_role("button", name="Upload").click()
    expect(page.locator("#job-status .pill")).to_have_text("Canceled")
    wait_for_swap(page, "job-status")
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    expect(page.get_by_role("alert")).to_have_count(0)
    with page.expect_navigation():
        posts[0].continue_()
    expect(page.locator("#job-status .pill")).to_have_text("Ready")


# The in-page upload (P-31)


def test_upload_shows_progress(page: Page, status_server: OwnServer) -> None:
    """Check that, with JS, the button is disabled and progress shows until the response, and the page then loads.

    The form is sent from the page, and can't be sent twice; the response's redirect is followed as the plain form's.
    """
    posts: list[Route] = []

    def hold(route: Route) -> None:
        if route.request.method == "POST":
            posts.append(route)
        else:
            route.continue_()

    watch_policy(page)
    page.goto(f"{status_server.url}{UPLOAD}")
    page.route(f"{status_server.url}{UPLOAD}", hold)
    page.set_input_files("#ontology", DATA / "routing.ttl")
    button = page.get_by_role("button", name="Upload")
    button.click()
    expect(button).to_be_disabled()
    expect(page.get_by_role("progressbar")).to_be_visible()
    sending = r"Sending the file: [\d.]+ (bytes|kB) of [\d.]+ kB \(\d+%\)|Sent [\d.]+ kB; waiting for the server…"
    expect(page.locator(".upload-progress p")).to_have_text(re.compile(sending))
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    page.locator(".heading-line .help summary").click()
    expect(page.locator("#upload-wait")).to_contain_text("keep this page open until it's sent")
    page.evaluate("document.querySelector('form.upload').requestSubmit()")  # as a second click would
    page.wait_for_timeout(POLL_S * 1000)
    assert len(posts) == 1
    with page.expect_navigation():
        posts[0].continue_()
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    expect(page.get_by_role("progressbar")).to_have_count(0)
    expect(button).to_be_enabled()
    expect(page.locator(".notice")).to_have_count(0)
    assert page.url == f"{status_server.url}{UPLOAD}"
    assert len(posts) == 1
    assert status_server.call(status_server.app.state.jobs.current()).generation == 1
    assert violations(page) == []  # the script works under the Content-Security-Policy


@pytest.mark.parametrize(("size", "shown"), [(123_456_789, "123.5 MB"), (1_560_000_000, "1.6 GB")])
def test_upload_size_units(page: Page, status_server: OwnServer, size: int, shown: str) -> None:
    """Check that the in-page upload shows a large file's size in MB or GB, as the status does.

    The file is small; the page is told it's `size` bytes, which is all the script reads of its size.
    """
    posts: list[Route] = []
    page.add_init_script(f"Object.defineProperty(File.prototype, 'size', {{get: () => {size}}})")
    page.goto(f"{status_server.url}{UPLOAD}")
    page.route(f"{status_server.url}{UPLOAD}", lambda route: posts.append(route))
    page.set_input_files("#ontology", DATA / "routing.ttl")
    page.get_by_role("button", name="Upload").click()
    expect(page.locator(".upload-progress p")).to_contain_text(shown)
    posts[0].abort()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("abort", "The upload failed: the connection to the server was lost."),
        ("500", "The upload failed: HTTP 500."),
    ],
)
def test_upload_failure_shown(page: Page, status_server: OwnServer, failure: str, message: str) -> None:
    """Check that, with JS, an upload that fails without the server's refusal page says so, and can be tried again.

    The connection is lost, or the response is an error page without the refusal's message.
    """

    def fail(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
        elif failure == "abort":
            route.abort()
        else:
            route.fulfill(status=500, body="<html><main><p>Internal Server Error</p></main></html>")

    page.goto(f"{status_server.url}{UPLOAD}")
    page.route(f"{status_server.url}{UPLOAD}", fail)
    page.set_input_files("#ontology", DATA / "routing.ttl")
    button = page.get_by_role("button", name="Upload")
    button.click()
    expect(page.get_by_role("alert")).to_have_text(message)
    expect(button).to_be_enabled()
    expect(page.locator(".upload-progress")).to_be_hidden()
    expect(page.locator(".notice")).to_have_count(0)
    assert_polls_stopped(page)
    expect(page.get_by_role("alert")).to_have_text(message)
    assert page.url == f"{status_server.url}{UPLOAD}"


def test_refusal_kept_as_status_polls(page: Page, status_server: OwnServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the status's polls while the form is sent don't update the page, though no job runs.

    So a poll that finds the refused upload's job ended can't lose the refusal. Then the status polls as before.
    """
    jobs = status_server.app.state.jobs
    status_server.call(jobs.start())
    status_server.call(jobs.wait())
    status_server.app.state.usage_tables = FakeTables(Progress(triples=200, scanned=50))  # so the status polls
    received, refuse = threading.Event(), threading.Event()

    async def held(request: object, runner: object) -> None:
        received.set()
        await asyncio.to_thread(refuse.wait, WAIT_S)
        raise UploadError("held, then refused")

    monkeypatch.setattr(browl.admin, "receive_upload", held)
    polls: list[str] = []
    query = lambda request: request.url.partition(f"{STATUS}?")[2]  # noqa: E731
    page.on("request", lambda request: polls.append(query(request)) if query(request) else None)
    page.goto(f"{status_server.url}{UPLOAD}")
    page_until(page, lambda: bool(polls), "a poll before the upload")
    page.set_input_files("#ontology", DATA / "routing.ttl")
    page.get_by_role("button", name="Upload").click()
    assert received.wait(WAIT_S)
    start = len(polls)
    page_until(page, lambda: polls[start:].count("uploading") > 3, "polls while sending")
    expect(page.locator(".notice")).to_have_text("Uploading - stay on this page")
    refuse.set()
    alert = page.get_by_role("alert")
    expect(alert).to_have_text("The upload was refused: held, then refused")
    sent = len(polls)
    page_until(page, lambda: polls[sent:].count("background") > 2, "polls after the refusal")
    expect(alert).to_be_visible()


@NO_JS
def test_upload_without_javascript(page: Page, status_server: OwnServer) -> None:
    """Check that, without JS, the plain form posts the upload, and the redirect loads the upload page (U-17)."""
    page.goto(f"{status_server.url}{UPLOAD}")
    page.set_input_files("#ontology", DATA / "routing.ttl")
    with page.expect_response(lambda response: response.request.method == "POST") as response:
        page.get_by_role("button", name="Upload").click()
    assert response.value.status == 303
    expect(page.locator("#job-status .pill")).to_have_text("Ready")
    assert page.url == f"{status_server.url}{UPLOAD}"
    expect(page.locator(".upload-progress")).to_be_hidden()
    assert status_server.call(status_server.app.state.jobs.current()).generation == 1


def test_file_picker_takes_clicks_on_its_button(page: Page, status_server: OwnServer) -> None:
    """Check that only the file picker's button takes clicks, not the rest of its box, "No file chosen" (#222).

    Checked by hit testing: a chooser opened by a click beside the button couldn't be told from one the button opened.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{status_server.url}{UPLOAD}")
    field = box(page.locator("#ontology"))
    middle = field["y"] + field["height"] / 2
    hit = "([x, y]) => document.elementFromPoint(x, y)?.id ?? null"
    assert field["width"] > 200  # room to the button's right, which is under 10em
    for x in (field["x"] + field["width"] / 2, field["x"] + field["width"] - 5):
        assert page.evaluate(hit, [x, middle]) != "ontology"
    assert page.evaluate(hit, [field["x"] + 10, middle]) == "ontology"
    with page.expect_file_chooser() as chooser:
        page.mouse.click(field["x"] + 10, middle)
    assert chooser.value.element.get_attribute("id") == "ontology"


DROP = """([target, names]) => {
    const files = new DataTransfer();
    for (const name of names) files.items.add(new File(["x"], name));
    const input = document.querySelector("#ontology");
    let changed = 0;
    input.addEventListener("change", () => { changed += 1; });
    const over = new DragEvent("dragover", { bubbles: true, cancelable: true, dataTransfer: files });
    const drop = new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: files });
    document.querySelector(target).dispatchEvent(over);
    document.querySelector(target).dispatchEvent(drop);
    return [over.defaultPrevented, drop.defaultPrevented, [...input.files].map((file) => file.name), changed];
}"""
"""JS dropping files with names on an element, as dragging them from the desktop would; returns whether `dragover` and
`drop` were cancelled (so the browser doesn't open the file), the file box's files' names, and its `change` events."""


@pytest.mark.parametrize("target", ["form.upload p:has(#ontology)", "#ontology"], ids=["beside", "on-button"])
def test_file_dropped_on_upload_form(page: Page, status_server: OwnServer, target: str) -> None:
    """Check that a file dropped on the upload form goes in its file box, rather than the browser opening it (#275).

    The box takes clicks, and so drops, on its button only, so a drop beside it lands on the form. Of several files,
    the first, as the box takes one.
    """
    page.goto(f"{status_server.url}{UPLOAD}")
    assert page.evaluate(DROP, [target, ["dropped.ttl", "other.ttl"]]) == [True, True, ["dropped.ttl"], 1]


def test_file_dropped_while_sending(page: Page, status_server: OwnServer) -> None:
    """Check that a file dropped on the upload form while it's being sent is ignored; the browser doesn't open it."""
    page.goto(f"{status_server.url}{UPLOAD}")
    posts: list[Route] = []
    page.route(f"{status_server.url}{UPLOAD}", lambda route: posts.append(route))
    page.set_input_files("#ontology", DATA / "routing.ttl")
    page.get_by_role("button", name="Upload").click()
    dropped = page.evaluate(DROP, ["form.upload p:has(#ontology)", ["dropped.ttl"]])
    assert dropped == [True, True, ["routing.ttl"], 0]
    posts[0].abort()


# The page frame (P-14a, DESIGN.md §2.9)

TREES = [tree.label for tree in browl.pages.TREES]
WIDE: ViewportSize = {"width": 1280, "height": 800}
NARROW: ViewportSize = {"width": 375, "height": 700}
"""Viewports either side of the navigation bar's breakpoint (48rem)."""


def watch_policy(page: Page) -> None:
    """Make the page record its Content-Security-Policy violations, for `violations`; call before loading it."""
    page.add_init_script(
        "window.violations = []; document.addEventListener('securitypolicyviolation',"
        " (event) => window.violations.push(event.violatedDirective));"
    )


def violations(page: Page) -> list[str]:
    """Return the directives the page has violated since it loaded."""
    result: list[str] = page.evaluate("window.violations")
    return result


def test_sign_in_names_page(page: Page, server: LiveServer) -> None:
    """Check that the "Sign in" link's request names the page shown, once a tab has changed its URL too."""
    page.goto(f"{server.url}/example.org/thing")
    page.get_by_role("tab", name="Usage").click()
    expect(page).to_have_url(f"{server.url}/example.org/thing?tab=usage")
    page.route("**/admin/sign-in", lambda route: route.fulfill(body="Google"))
    with page.expect_request("**/admin/sign-in") as sent:
        page.get_by_role("link", name="Sign in").click()
    assert sent.value.all_headers()["referer"] == f"{server.url}/example.org/thing?tab=usage"


def test_navigation_bar_wide(page: Page, server: LiveServer) -> None:
    """Check that, on a wide screen, the tree links sit in the bar without a menu button, and the name links home."""
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/thing")
    nav = page.get_by_role("navigation", name="Site")
    for label in TREES:
        expect(nav.get_by_role("link", name=label)).to_be_visible()
    expect(nav.locator("summary")).to_be_hidden()
    sign_in = box(nav.get_by_role("link", name="Sign in"))
    credit = box(nav.get_by_role("link", name="hosted with browl"))
    assert credit["y"] >= sign_in["y"] + sign_in["height"]  # under it, both at the bar's end
    assert abs(credit["x"] + credit["width"] - sign_in["x"] - sign_in["width"]) < 2
    nav.get_by_role("link", name=TITLE).click()
    expect(page.locator("main h1")).to_have_text(TITLE)


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_signed_in_bar(page: Page, own_server: OwnServer, size: ViewportSize) -> None:
    """Check that, signed in, "Sign out" sits over the credit at the bar's end, and signs out (review S11)."""
    sign_in(page, own_server)
    page.set_viewport_size(size)
    page.goto(f"{own_server.url}/example.org/thing")
    nav = page.get_by_role("navigation", name="Site")
    expect(nav.get_by_role("link", name="Sign in")).to_have_count(0)
    expect(nav.locator(".own-link")).to_have_text(["API", "Admin"])  # hidden in the closed menu on a narrow screen
    sign_out = nav.get_by_role("button", name="Sign out")
    button, credit = box(sign_out), box(nav.get_by_role("link", name="hosted with browl"))
    assert credit["y"] >= button["y"] + button["height"]  # under it, both at the bar's end
    assert abs(credit["x"] + credit["width"] - button["x"] - button["width"]) < 2
    assert_fits(page)
    sign_out.click()
    expect(nav.get_by_role("link", name="Sign in")).to_be_visible()
    expect(page.locator("main h1")).to_have_text(TITLE)  # the ontology's home page, not "Not found"
    expect(nav.locator(".own-link")).to_have_text(["API"])


def set_site_name(page: Page, name: str) -> None:
    """Show another ontology name in the navigation bar."""
    page.locator(".site-name bdi").evaluate("(element, name) => { element.textContent = name; }", name)


@pytest.mark.parametrize("name", [TITLE, "The Companion Animals and Their Owners Ontology"], ids=["short", "long"])
def test_bar_two_rows(page: Page, server: LiveServer, name: str) -> None:
    """Check that, where an admin's links don't fit beside the rest, they alone move to a second row, at any width.

    The bar is as tall at each, with its parts at the same height, and the search box keeps room for its placeholder.
    """
    sign_in(page, server)
    page.goto(f"{server.url}/example.org/thing")
    set_site_name(page, name)
    heights = {}
    for width in (768, 1024, 1151, 1152):
        page.set_viewport_size({"width": width, "height": 800})
        bar, title, search, end = (
            box(page.locator(each)) for each in (".site-bar", ".site-name", ".search-box", ".site-end")
        )
        links = [box(each) for each in page.locator(".site-menu li").all()]
        assert search["width"] >= 160, width
        assert abs(title["y"] + title["height"] / 2 - search["y"] - search["height"] / 2) < 1, width
        assert end["y"] < search["y"] + search["height"], width  # beside the box
        assert len({link["y"] for link in links}) == 1, width
        assert links[0]["y"] >= search["y"] + search["height"], width
        assert links[0]["y"] + 4 >= end["y"] + end["height"], width  # 4: the link's padding, all that may run under it
        assert_fits(page)
        heights[width] = [round(each, 1) for each in (bar["height"], title["y"], search["y"], end["y"], links[0]["y"])]
    assert all(each == heights[768] for each in heights.values()), heights


def test_bar_one_row(page: Page, server: LiveServer) -> None:
    """Check that, on a wide screen, an admin's links share the row with the rest if the ontology's name is short."""
    sign_in(page, server)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/thing")
    set_site_name(page, "Pets")
    search = box(page.locator(".search-box"))
    assert search["width"] >= 160
    links = [box(each) for each in page.locator(".site-menu li").all()]
    assert all(link["y"] < search["y"] + search["height"] for link in links)
    assert_fits(page)


@NO_JS
def test_navigation_menu_narrow(page: Page, server: LiveServer) -> None:
    """Check that, on a narrow screen, the tree links are in a menu that opens without JavaScript."""
    page.set_viewport_size(NARROW)
    page.goto(f"{server.url}/example.org/thing")
    nav = page.get_by_role("navigation", name="Site")
    classes = nav.get_by_role("link", name="Classes")
    expect(classes).to_be_hidden()
    nav.get_by_text("Browse", exact=True).click()
    for label in [*TREES, "API"]:
        expect(nav.get_by_role("link", name=label)).to_be_visible()
    assert_fits(page)


def test_navigation_bar_sticky(page: Page, server: LiveServer) -> None:
    """Check that the navigation bar stays at the top when the page scrolls."""
    page.set_viewport_size(NARROW)
    page.goto(f"{server.url}/example.org/thing")
    page.evaluate("document.querySelector('main').style.minHeight = '5000px'; window.scrollTo(0, 2000)")
    assert page.evaluate("window.scrollY") > 0
    box = page.locator(".site-bar").bounding_box()
    assert box is not None
    assert (box["x"], box["y"], box["width"]) == (0, 0, NARROW["width"])


BACKGROUNDS = {"light": "rgb(246, 245, 241)", "dark": "rgb(26, 28, 30)"}
"""The page's background, `--bg`, in each theme."""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_theme_follows_browser(page: Page, server: LiveServer, scheme: ColorScheme) -> None:
    """Check that the palette follows the browser's color scheme."""
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{server.url}/example.org/thing")
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == BACKGROUNDS[scheme]


# The theme switch (#274)

THEME_KEY = "browl.theme"
"""Where `static/theme.js` keeps the chosen theme in localStorage."""

OTHER: dict[ColorScheme, ColorScheme] = {"light": "dark", "dark": "light"}


def theme_switch(page: Page) -> Locator:
    """Return the bar's theme switch, a group of radios."""
    return page.get_by_role("group", name="Theme")


def theme_radio(page: Page, theme: str) -> Locator:
    """Return one of the theme switch's radios: "auto", "light" or "dark"."""
    return theme_switch(page).get_by_role("radio", name=THEME_NAMES[theme])


def choose_theme(page: Page, theme: str) -> None:
    """Choose a theme on the switch, by clicking its icon, the radio's label."""
    radio = page.get_by_role("radio", name=THEME_NAMES[theme])  # relative to the label
    theme_switch(page).locator("label").filter(has=radio).click()


def stored_theme(page: Page) -> str | None:
    """Return the theme kept in localStorage, or None."""
    result: str | None = page.evaluate(f"localStorage.getItem('{THEME_KEY}')")
    return result


def expect_theme(page: Page, theme: str | None, background: str) -> None:
    """Check the page's `data-theme`, None for none, its background, one of `BACKGROUNDS`, and the radio checked."""
    root = page.locator("html")
    if theme is None:
        expect(root).not_to_have_attribute("data-theme", re.compile(".*"))
    else:
        expect(root).to_have_attribute("data-theme", theme)
    expect(page.locator("body")).to_have_css("background-color", BACKGROUNDS[background])
    expect(theme_radio(page, theme or "auto")).to_be_checked()


@NO_JS
def test_theme_switch_hidden_without_javascript(page: Page, server: LiveServer) -> None:
    """Check that, without JavaScript, the theme switch is hidden, and the theme follows the browser."""
    page.emulate_media(color_scheme="dark")
    page.goto(f"{server.url}/example.org/thing")
    expect(page.locator("#theme-switch")).to_be_hidden()
    expect(page.locator("body")).to_have_css("background-color", BACKGROUNDS["dark"])


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_theme_switch_shown(page: Page, server: LiveServer, size: ViewportSize) -> None:
    """Check that, with JavaScript, the theme switch is shown in the bar, on "auto", and the page fits."""
    page.set_viewport_size(size)
    page.goto(f"{server.url}/example.org/thing")
    expect(theme_switch(page)).to_be_visible()
    expect_theme(page, None, "light")
    assert_fits(page)


def test_theme_switch_in_first_paint(page: Page, server: LiveServer) -> None:
    """Check that the switch is shown before the page's last scripts run, and the bar is as tall as without it.

    Revealed once the page had loaded, it shifted the bar's links and pushed the page down as it appeared.
    """
    page.goto(f"{server.url}/example.org/thing")
    height = page.locator(".site-bar").bounding_box()
    page.add_style_tag(content=".segmented { display: none !important; }")
    without = page.locator(".site-bar").bounding_box()
    assert height is not None and without is not None
    assert height["height"] == without["height"]
    held: list[Route] = []
    page.route("**/entity-page.js*", held.append)  # the body's last script, held so the page can't finish loading
    page.goto(f"{server.url}/example.org/thing", wait_until="commit")
    page.wait_for_selector("#site-search-list", state="attached")  # the bar is parsed
    expect(theme_switch(page)).to_be_visible()
    assert page.evaluate("document.readyState") == "loading"
    while not held:
        page.wait_for_timeout(10)
    held[0].continue_()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_theme_overrides_browser(page: Page, server: LiveServer, theme: ColorScheme) -> None:
    """Check that a theme chosen applies over the browser's opposite setting, and persists across reloads, pages."""
    page.emulate_media(color_scheme=OTHER[theme])
    page.goto(f"{server.url}/example.org/thing")
    expect_theme(page, None, OTHER[theme])
    choose_theme(page, theme)
    expect_theme(page, theme, theme)
    assert stored_theme(page) == theme
    page.reload()
    expect_theme(page, theme, theme)
    page.goto(f"{server.url}/_browl/tree/classes")
    expect_theme(page, theme, theme)


def test_theme_applied_before_drawn(page: Page, server: LiveServer) -> None:
    """Check that a remembered theme is set on `<html>` before the body is parsed, so the first paint uses it."""
    page.add_init_script(f"localStorage.setItem('{THEME_KEY}', 'dark')")
    page.add_init_script(
        "new MutationObserver((changes, observer) => { if (document.body) { window.themeAtBody ="
        " document.documentElement.dataset.theme ?? null; observer.disconnect(); } })"
        ".observe(document, { childList: true, subtree: true });"
    )
    page.emulate_media(color_scheme="light")
    page.goto(f"{server.url}/example.org/thing")
    expect_theme(page, "dark", "dark")
    assert page.evaluate("window.themeAtBody") == "dark"


def test_theme_auto(page: Page, server: LiveServer) -> None:
    """Check that "auto" drops the chosen theme and forgets it, and follows the browser's setting as it changes."""
    page.emulate_media(color_scheme="light")
    page.goto(f"{server.url}/example.org/thing")
    choose_theme(page, "dark")
    expect_theme(page, "dark", "dark")
    choose_theme(page, "auto")
    expect_theme(page, None, "light")
    assert stored_theme(page) is None
    page.emulate_media(color_scheme="dark")
    expect_theme(page, None, "dark")
    page.reload()
    expect_theme(page, None, "dark")


def test_theme_follows_other_tab(page: Page, server: LiveServer) -> None:
    """Check that another open page follows a theme chosen on this one, and "auto" after it (storage events)."""
    page.emulate_media(color_scheme="light")
    other = page.context.new_page()
    other.emulate_media(color_scheme="light")
    other.goto(f"{server.url}/_browl/tree/classes")
    page.goto(f"{server.url}/example.org/thing")
    choose_theme(page, "dark")
    expect_theme(other, "dark", "dark")
    choose_theme(page, "auto")
    expect_theme(other, None, "light")


def test_theme_keyboard(page: Page, server: LiveServer) -> None:
    """Check that the arrow keys move between the switch's radios, choosing each theme, as in any radio group."""
    page.emulate_media(color_scheme="light")
    page.goto(f"{server.url}/example.org/thing")
    theme_radio(page, "auto").focus()
    for key, theme in [("ArrowRight", "light"), ("ArrowRight", "dark"), ("ArrowLeft", "light"), ("ArrowUp", "auto")]:
        page.keyboard.press(key)
        expect(theme_radio(page, theme)).to_be_focused()
        expect_theme(page, None if theme == "auto" else theme, "light" if theme == "auto" else theme)
    assert stored_theme(page) is None


def test_theme_storage_blocked(page: Page, server: LiveServer) -> None:
    """Check that with `localStorage` blocked the switch works, without script errors, its choice lasting for the page.

    The theme is automatic on the next page, as the choice can't be kept.
    """
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.add_init_script(STORAGE_BLOCKED)
    page.emulate_media(color_scheme="light")
    page.goto(f"{server.url}/example.org/thing")
    expect_theme(page, None, "light")
    choose_theme(page, "dark")
    expect_theme(page, "dark", "dark")
    page.reload()
    expect_theme(page, None, "light")
    assert errors == []


def test_theme_restored_from_cache(page: Page, server: LiveServer) -> None:
    """Check that a page restored from the back-forward cache takes the theme chosen meanwhile on another page.

    Such a page gets no storage event for a change made while it was away.
    """
    page.emulate_media(color_scheme="light")
    page.goto(f"{server.url}/example.org/thing")
    page.evaluate(f"localStorage.setItem('{THEME_KEY}', 'dark')")  # as another page would; no storage event here
    expect_theme(page, None, "light")
    page.evaluate(PERSISTED)
    expect_theme(page, "dark", "dark")
    page.evaluate(f"localStorage.removeItem('{THEME_KEY}')")
    page.evaluate(PERSISTED)
    expect_theme(page, None, "light")


TEXT_COLORS = {"light": "rgb(43, 43, 43)", "dark": "rgb(220, 220, 214)"}
"""The text's color, `--fg`, in each theme."""


@pytest.mark.parametrize(
    ("scheme", "theme"), [("dark", "auto"), ("light", "dark")], ids=["browser-dark", "chosen-dark"]
)
def test_theme_printed_light(page: Page, server: LiveServer, scheme: ColorScheme, theme: str) -> None:
    """Check that a page prints in the light theme, whatever's chosen or the browser's setting, as paper is white.

    Browsers don't print backgrounds, so the dark theme's light text would be on white.
    """
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{server.url}/example.org/thing")
    choose_theme(page, theme)
    expect(page.locator("body")).to_have_css("color", TEXT_COLORS["dark"])
    page.emulate_media(media="print")
    expect(page.locator("body")).to_have_css("color", TEXT_COLORS["light"])


@pytest.mark.not_in("webkit", reason="Playwright's WebKit doesn't emulate forced colors")
def test_theme_chosen_in_forced_colors(page: Page, server: LiveServer) -> None:
    """Check that in forced-colors mode the chosen theme's icon stands out, on the system's selection color."""
    page.emulate_media(forced_colors="active")
    page.goto(f"{server.url}/example.org/thing")
    labels = theme_switch(page).locator("label")
    highlight = page.evaluate(
        """() => { const probe = document.createElement('span'); probe.style.color = 'Highlight';
        document.body.append(probe); const value = getComputedStyle(probe).color; probe.remove(); return value; }"""
    )
    expect(labels.nth(0)).to_have_css("background-color", highlight)  # "auto", chosen
    expect(labels.nth(1)).not_to_have_css("background-color", highlight)


@pytest.mark.parametrize(
    ("scheme", "theme", "media", "shown"),
    [
        ("light", "auto", "screen", "light"),
        ("dark", "auto", "screen", "dark"),
        ("light", "dark", "screen", "dark"),
        ("dark", "light", "screen", "light"),
        ("dark", "dark", "print", "light"),
    ],
    ids=["auto-light", "auto-dark", "chosen-dark", "chosen-light", "printed"],
)
def test_wordmark_follows_theme(
    page: Page,
    server: LiveServer,
    scheme: ColorScheme,
    theme: str,
    media: Literal["screen", "print"],
    shown: ColorScheme,
) -> None:
    """Check that the bar's wordmark is drawn for the page's theme, not the browser's setting; light when printed.

    One of its two variants is shown, as WebKit draws an SVG in an `<img>` for the browser's setting (#275).
    """
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{server.url}/example.org/thing")
    choose_theme(page, theme)
    page.emulate_media(media=media)
    credit = page.get_by_role("link", name="hosted with browl")
    expect(credit.locator(f"img.wordmark-{shown}")).to_be_visible()
    expect(credit.locator(f"img.wordmark-{OTHER[shown]}")).to_be_hidden()


def test_hash_script_under_policy(page: Page, server: LiveServer) -> None:
    """Check that the hash-IRI script runs under the policy, which blocks an inline handler in the content it moves."""
    watch_policy(page)
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    assert violations(page) == []
    body = '<title>Delta</title><main><h1>Delta</h1><img src="x" onerror="window.ran = 1"></main>'
    page.route(HASH_ROUTE, lambda route: route.fulfill(status=200, content_type="text/html", body=body))
    page.evaluate("location.hash = 'Delta'")
    expect(page.locator("main h1")).to_have_text("Delta")
    page_until(page, lambda: "script-src-attr" in violations(page), "the policy to block the handler")
    assert page.evaluate("window.ran") is None


@pytest.mark.parametrize("content_type", ["text/plain", "application/xhtml+xml", None])
def test_hash_script_refuses_non_html(page: Page, server: LiveServer, content_type: str | None) -> None:
    """Check that the hash-IRI script shows an error, not the response, when the hash route's answer isn't HTML."""
    body = b"<main><h1>Injected</h1></main>"
    headers = {} if content_type is None else {"Content-Type": content_type}
    page.route(HASH_ROUTE, lambda route: route.fulfill(status=200, headers=headers, body=body))
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text("Error")


def test_narrow_bar_one_row(page: Page, server: LiveServer) -> None:
    """Check that, on a narrow screen, the name, Sign in (over the credit) and the menu button share a row.

    The menu opens below them.
    """
    page.set_viewport_size(NARROW)
    page.goto(f"{server.url}/example.org/thing")
    bar, name, button = page.locator(".site-bar"), page.locator(".site-name"), page.locator(".site-menu summary")
    sign_in = page.get_by_role("link", name="Sign in")
    expect(sign_in).to_be_visible()
    height = box(bar)["height"]
    middle = box(name)["y"] + box(name)["height"] / 2
    for each in (button, page.locator(".site-end")):
        assert abs(middle - box(each)["y"] - box(each)["height"] / 2) < 2
    main_y = box(page.locator("main"))["y"]
    button.click()
    panel = box(page.locator(".site-menu ul"))
    assert (box(bar)["height"], box(page.locator("main"))["y"]) == (height, main_y)
    assert panel["y"] >= box(button)["y"] + box(button)["height"]
    assert abs(panel["x"] + panel["width"] - box(button)["x"] - box(button)["width"]) < 2


def engine(page: Page) -> str:
    """Return the name of a page's browser: chromium, or webkit or firefox (`make test-webkit`, `make test-firefox`)."""
    assert page.context.browser is not None
    return page.context.browser.browser_type.name


def in_webkit(page: Page) -> bool:
    """Return whether a page is WebKit's (`make test-webkit`)."""
    return engine(page) == "webkit"


# Imitates how a click moves the focus in WebKit on macOS, as in Safari: not to the link or button clicked, but to the
# nearest element around it that can have the focus, or else to none.
SAFARI_CLICKS = """
document.addEventListener("mousedown", (event) => {
  const control = event.target.closest("a, button");
  if (control) {
    event.preventDefault();
    const around = control.parentElement.closest("[tabindex]");
    if (around) {
      around.focus({ preventScroll: true });
    } else {
      document.activeElement?.blur();
    }
  }
}, true);
"""


@pytest.fixture(params=["own-clicks", "safari-clicks"])
def clicks_focus(page: Page, request: pytest.FixtureRequest) -> bool:
    """Return whether a click focuses the link or button clicked: not in WebKit on macOS, as in Safari.

    A test that uses this runs twice: as the browser does it, and imitating Safari (`SAFARI_CLICKS`), so that the
    required checks, none on macOS (#347), test that too.
    """
    if request.param == "safari-clicks":
        page.add_init_script(SAFARI_CLICKS)
        return False
    return not (in_webkit(page) and page.evaluate("navigator.platform").startswith("Mac"))


def tab_key(page: Page) -> str:
    """Return the key that moves the focus to the next control of any kind: Alt+Tab in WebKit.

    On macOS, WebKit's Tab, like Safari's by default, moves only between text boxes and the like, skipping links,
    buttons and checkboxes. On Linux it skips none, and Alt+Tab does the same.
    """
    return "Alt+Tab" if in_webkit(page) else "Tab"


def link_states(page: Page, link: Locator, script: str) -> list[Any]:
    """Return a script's result for a link as shown, hovered, and focused from the keyboard."""
    page.mouse.move(0, 0)
    shown = link.evaluate(script)
    link.hover()
    hovered = link.evaluate(script)
    page.mouse.move(0, 0)
    # A key that moves the focus, so the focus that follows shows as from the keyboard. Not a modifier: WebKit counts
    # one only if no element has the focus, but it may, e.g. the narrow menu's button, clicked to open it. Nor a key
    # that doesn't move the focus, such as Escape: Firefox then still shows a focus after a click as from the mouse.
    page.keyboard.press(tab_key(page))
    link.focus()
    assert link.evaluate("(each) => each.matches(':focus-visible')")
    focused = link.evaluate(script)
    return [shown, hovered, focused]


COLOR_AND_LINE = "(each) => [getComputedStyle(each).color, getComputedStyle(each).textDecorationLine]"
"""JS returning an element's color and `text-decoration-line`."""


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_bar_links_look(page: Page, trees: LiveServer, scheme: ColorScheme, size: ViewportSize) -> None:
    """Check the bar's tree links and Admin, in the bar or the narrow menu's panel, and "Advanced search" (#181).

    The tree links and Admin are in the text's color, the accent and underlined on hover and focus; the tree page shown
    is bold, with the accent's underline. "Advanced search" is small and muted.
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(size)
    page.goto(f"{trees.url}/_browl/tree/classes")
    nav = page.get_by_role("navigation", name="Site")
    if size == NARROW:
        nav.locator(".site-menu summary").click()
    fg, accent, muted = (token_color(page, each) for each in ("fg", "accent", "muted"))
    current, other = nav.get_by_role("link", name="Classes"), nav.get_by_role("link", name="Object properties")
    hovered_or_focused = [accent, "underline"]
    for each in (other, nav.get_by_role("link", name="Admin")):
        assert link_states(page, each, COLOR_AND_LINE) == [[fg, "none"], hovered_or_focused, hovered_or_focused]
    assert link_states(page, current, COLOR_AND_LINE) == [[fg, "underline"], hovered_or_focused, hovered_or_focused]
    style = """(each) => { const style = getComputedStyle(each);
        return [style.fontWeight, style.textDecorationLine, style.textDecorationColor]; }"""
    page.mouse.move(0, 0)
    assert current.evaluate(style) == ["600", "underline", accent]
    assert other.evaluate(style)[:2] == ["400", "none"]
    advanced = nav.get_by_role("link", name="Advanced search")
    assert advanced.evaluate("(each) => getComputedStyle(each).color") == muted
    size_of = "(each) => parseFloat(getComputedStyle(each).fontSize)"
    assert advanced.evaluate(size_of) < page.locator("body").evaluate(size_of)
    assert_fits(page)


def test_fonts_and_measure(page: Page, server: LiveServer) -> None:
    """Check the system font for text, a monospace font for IRIs, and that paragraphs are capped at a readable width."""
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/thing")
    assert page.evaluate("getComputedStyle(document.body).fontFamily").startswith("system-ui")
    assert page.evaluate("getComputedStyle(document.querySelector('main code')).fontFamily").startswith("ui-monospace")
    page.evaluate(
        "document.querySelector('main').insertAdjacentHTML('beforeend', '<p>' + 'word '.repeat(500) + '</p>')"
    )
    width = page.evaluate("document.querySelector('main p:last-child').getBoundingClientRect().width")
    char = page.evaluate("parseFloat(getComputedStyle(document.body).fontSize)")
    assert 35 * char < width < 60 * char  # 75ch is about 47em in the system font; uncapped, it would be about 78em


LAYOUT_PROBLEMS = """() => {
  const width = document.documentElement.clientWidth;
  const problems = [];
  if (document.documentElement.scrollWidth > width) {
    problems.push(`the page is ${document.documentElement.scrollWidth}px wide, in a ${width}px window`);
  }
  for (const element of document.querySelectorAll("a[href], button, input, select, textarea, summary")) {
    const rect = element.getBoundingClientRect();
    if (rect.width <= 1 || rect.height <= 1 || element.closest(".visually-hidden")) {
      continue;  // not shown, or only to screen readers
    }
    if (rect.left < -0.5 || rect.right > width + 0.5) {
      const name = (element.getAttribute("aria-label") || element.textContent || element.value || "").trim();
      const span = `${Math.round(rect.left)}-${Math.round(rect.right)}px`;
      problems.push(`<${element.localName}> "${name.slice(0, 40)}" spans ${span}`);
    }
  }
  return problems;
}"""
"""JS returning why a page doesn't fit its window: it scrolls sideways, or a control shown lies outside it."""


def assert_fits(page: Page) -> None:
    """Check that the page fits its window's width: no sideways scrolling, and every control within it."""
    problems: list[str] = page.evaluate(LAYOUT_PROBLEMS)
    assert problems == [], page.url


def rem(page: Page) -> float:
    """Return a rem, the root's font size, in pixels."""
    size: float = page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)")
    return size


BASELINE = """(each) => {
  const mark = each.appendChild(document.createElement("span"));
  mark.style.display = "inline-block"; // empty, so its bottom is on the baseline
  const y = mark.getBoundingClientRect().bottom;
  mark.remove();
  return y;
}"""
"""JS returning where an element's last line's baseline is, from the window's top."""


def box(locator: Locator) -> FloatRect:
    """Return a visible element's bounding box."""
    result = locator.bounding_box()
    assert result is not None
    return result


# Page tabs (P-14b, DESIGN.md §2.9, U-28, U-17)

PANEL = re.compile(r"[?&]panel=1(&|$)")
OVERVIEW_TEXT = "Logical axioms"


def tab(page: Page, name: str) -> Locator:
    """Return the page tab with a name."""
    return page.get_by_role("tablist").get_by_role("tab", name=name)


def one_page_toggle(page: Page) -> Locator:
    """Return the entity page's "Scroll as one page" toggle."""
    return page.get_by_label("Scroll as one page")


def expect_usage_none(page: Page) -> None:
    """Check that the tab panel shows the Usage panel's "None.", as from the tests' empty Fuseki (`empty_fuseki`).

    It looks in the Usage panel's content (`section.usage`), since the Overview can say "None." too.
    """
    expect(page.get_by_role("tabpanel").locator("section.usage")).to_contain_text("None.")


def expect_selected(page: Page, name: str) -> None:
    """Check that a tab, by part of its name ("Usage"), is the selected one, and labels the tab panel."""
    selected = tab(page, name).get_attribute("id") or ""
    for other in page.get_by_role("tablist").get_by_role("tab").all():
        expect(other).to_have_attribute("aria-selected", "true" if other.get_attribute("id") == selected else "false")
    expect(page.get_by_role("tabpanel")).to_have_attribute("aria-labelledby", selected)


@NO_JS
def test_tabs_without_javascript(page: Page, server: LiveServer) -> None:
    """Check that, without JavaScript, the tabs are links to their pages, which the server renders."""
    page.goto(f"{server.url}/example.org/plain")
    expect_selected(page, "Overview")
    tab(page, "Usage").click()
    expect(page).to_have_url(f"{server.url}/example.org/plain?tab=usage")
    expect_selected(page, "Usage")
    expect_usage_none(page)
    tab(page, "Overview").click()
    expect(page).to_have_url(f"{server.url}/example.org/plain")
    expect(page.get_by_role("tabpanel")).to_contain_text(OVERVIEW_TEXT)


def test_tab_swaps_panel(page: Page, server: LiveServer) -> None:
    """Check that, with htmx, a tab fetches only its panel, swaps it in, and replaces the URL, without a navigation."""
    page.goto(f"{server.url}/example.org/plain")
    mark(page)
    length = page.evaluate("history.length")
    with page.expect_request(PANEL) as request:
        tab(page, "Usage").click()
    assert query_of(request.value.url) == {"tab": ["usage"], "panel": ["1"]}
    expect_usage_none(page)
    expect_selected(page, "Usage")
    expect(page).to_have_url(f"{server.url}/example.org/plain?tab=usage")
    assert marked(page)
    assert page.evaluate("history.length") == length
    expect(page.locator("main h1")).to_have_count(1)  # the panel alone, not a page inside the page
    tab(page, "Overview").click()
    expect(page.get_by_role("tabpanel")).to_contain_text(OVERVIEW_TEXT)
    expect(page).to_have_url(f"{server.url}/example.org/plain")


def test_tabs_from_page_cache(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that tabs, history and hash-IRI pages work on pages and panels served from the page cache (P-21)."""
    server = live_server(make_app(settings=AUTH_ON | {"BASE_URL": "http://localhost:8000/", "PAGE_CACHE_SIZE": 10}))
    run_job(server)
    url = f"{server.url}/example.org/plain"
    for _ in range(2):  # the second round's panels are served from the cache
        page.goto(url)
        expect(page.get_by_role("tabpanel")).to_contain_text(OVERVIEW_TEXT)
        tab(page, "Usage").click()
        expect_usage_none(page)
        expect_selected(page, "Usage")
        expect(page).to_have_url(f"{url}?tab=usage")
        tab(page, "Overview").click()
        expect(page.get_by_role("tabpanel")).to_contain_text(OVERVIEW_TEXT)
        expect_selected(page, "Overview")
        expect(page).to_have_url(url)
        page.goto(f"{server.url}/example.org/vocab#Gamma")
        expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
        page.go_back()
        expect(page).to_have_url(url)
        expect(page.get_by_role("tabpanel")).to_contain_text(OVERVIEW_TEXT)
        expect_selected(page, "Overview")
    assert server.app.state.page_cache.cache_info().hits >= 3


def record_panels(page: Page) -> list[str]:
    """Return a list that collects the URLs of the page's panel requests, in order."""
    requests: list[str] = []
    page.on("request", lambda request: requests.append(request.url) if PANEL.search(request.url) else None)
    return requests


def watch_aborts(page: Page) -> None:
    """Record the paths of the page's htmx requests that are aborted, for `wait_aborted`."""
    page.evaluate(
        "window.aborted = [];"
        "document.addEventListener('htmx:sendAbort', (event) => aborted.push(event.detail.pathInfo.requestPath))"
    )


def wait_aborted(page: Page, part: str) -> None:
    """Wait until htmx has aborted a request whose path contains `part`, so its response can't be handled."""
    page_until(page, lambda: any(part in path for path in page.evaluate("window.aborted")), f"htmx to abort {part}")


def let_through(route: Route) -> None:
    """Let a held request through, unless the page aborted it."""
    with contextlib.suppress(PlaywrightError):
        route.continue_()


def test_selected_tab_not_fetched(page: Page, server: LiveServer) -> None:
    """Check that the selected tab, as served or as swapped in, doesn't fetch its panel again.

    Each click on the other tab makes a request, so one from the click before it would be recorded first.
    """
    page.goto(f"{server.url}/example.org/plain")
    requests = record_panels(page)
    tab(page, "Overview").click()
    with page.expect_request(PANEL):
        tab(page, "Usage").click()
    expect_selected(page, "Usage")
    tab(page, "Usage").click()
    with page.expect_request(PANEL):
        tab(page, "Overview").click()
    expect_selected(page, "Overview")
    assert [query_of(url).get("tab") for url in requests] == [["usage"], None]


def test_first_click_focuses_tab(page: Page, server: LiveServer, clicks_focus: bool) -> None:
    """Check that a tab opened by a first click is in the Tab sequence, with the focus if a click gives it (#92, S3)."""
    page.goto(f"{server.url}/example.org/plain")
    tab(page, "Usage").click()
    expect_selected(page, "Usage")
    if clicks_focus:
        expect(tab(page, "Usage")).to_be_focused()
    else:
        expect(tab(page, "Usage")).not_to_be_focused()
    expect(tab(page, "Usage")).to_have_attribute("tabindex", "0")


def test_htmx_eval_off(page: Page, server: LiveServer) -> None:
    """Check that htmx's eval and script-tag features are off (#92, C2)."""
    page.goto(f"{server.url}/example.org/plain")
    assert page.evaluate("[htmx.config.allowEval, htmx.config.allowScriptTags]") == [False, False]


def test_tab_click_while_loading(page: Page, server: LiveServer) -> None:
    """Check that clicking back to the selected tab while another's panel loads cancels that load, and stays put."""
    held: list[Route] = []
    page.route(re.compile(r"tab=usage&panel=1"), lambda route: held.append(route))
    page.goto(f"{server.url}/example.org/plain")
    mark(page)
    watch_aborts(page)
    tab(page, "Usage").click()
    page_until(page, lambda: bool(held), "the request for Usage's panel")
    tab(page, "Overview").click()
    wait_aborted(page, "tab=usage")
    let_through(held[0])
    expect_selected(page, "Overview")
    expect(page.get_by_role("tabpanel")).to_contain_text(OVERVIEW_TEXT)
    expect(page).to_have_url(f"{server.url}/example.org/plain")
    assert marked(page)


def test_usage_label_fills_in(page: Page, server: LiveServer) -> None:
    """Check that the Usage tab's count fills in its label once the page renders, without opening the tab.

    Its panel then opens as before, and keeps the label.
    """
    page.route(
        re.compile(r"/_browl/usage-count\?"), lambda route: route.fulfill(body="Usage (7)", content_type="text/html")
    )
    page.goto(f"{server.url}/example.org/plain")
    expect(tab(page, "Usage")).to_have_text("Usage (7)")
    expect(tab(page, "Overview")).to_have_attribute("aria-selected", "true")
    expect(tab(page, "Usage")).to_have_attribute("aria-selected", "false")
    expect(page).to_have_url(f"{server.url}/example.org/plain")
    expect(page.get_by_role("tabpanel")).to_contain_text(OVERVIEW_TEXT)
    with page.expect_request(PANEL):
        tab(page, "Usage").click()
    expect_usage_none(page)
    expect(tab(page, "Usage")).to_have_attribute("aria-selected", "true")
    expect(tab(page, "Usage")).to_have_text("Usage (7)")
    expect(page).to_have_url(f"{server.url}/example.org/plain?tab=usage")


def test_usage_label_fails(page: Page, server: LiveServer) -> None:
    """Check that a failed fetch of the Usage tab's label leaves the label and the page as they are."""
    failed: list[Route] = []

    def fail(route: Route) -> None:
        failed.append(route)
        route.fulfill(status=503, body="Loading", content_type="text/html")

    page.route(re.compile(r"/_browl/usage-count\?"), fail)
    page.goto(f"{server.url}/example.org/plain")
    page_until(page, lambda: bool(failed), "the request for the Usage tab's label")
    page.wait_for_timeout(100)  # time for htmx and the tabs' script to handle the response
    expect(page).to_have_url(f"{server.url}/example.org/plain")
    expect(tab(page, "Usage")).to_have_text("Usage")
    expect_selected(page, "Overview")


def test_usage_click_while_label_fills_in(page: Page, server: LiveServer) -> None:
    """Check that a click on the Usage tab opens it, even if its count arrives between the press and the release.

    The count replaces the label's element; if the press had landed on that, the browser would drop the click.
    """
    held: list[Route] = []
    page.route(re.compile(r"/_browl/usage-count\?"), lambda route: held.append(route))
    page.goto(f"{server.url}/example.org/plain")
    page_until(page, lambda: bool(held), "the request for the Usage tab's label")
    tab(page, "Usage").hover()
    page.mouse.down()
    held[0].fulfill(body="Usage (7)", content_type="text/html")
    expect(tab(page, "Usage")).to_have_text("Usage (7)")
    page.mouse.up()
    expect(page).to_have_url(f"{server.url}/example.org/plain?tab=usage")
    expect_selected(page, "Usage")
    expect_usage_none(page)


def test_tab_keyboard(page: Page, server: LiveServer) -> None:
    """Check the WAI-ARIA keyboard support, with manual activation: arrows, Home and End move, Enter or Space opens.

    Only the selected tab is in the Tab sequence, and focus entering the list lands on it.
    """
    page.goto(f"{server.url}/example.org/plain?tab=usage")
    page.locator(".entity-iri summary").focus()
    page.keyboard.press(tab_key(page))
    expect(page.locator(".entity-rdf summary")).to_be_focused()
    page.keyboard.press(tab_key(page))
    expect(one_page_toggle(page)).to_be_focused()  # at the header's end, the last stop before the tabs
    page.keyboard.press(tab_key(page))
    expect(tab(page, "Usage")).to_be_focused()
    requests = record_panels(page)
    for key, name in [("ArrowRight", "Overview"), ("ArrowLeft", "Usage"), ("Home", "Overview"), ("End", "Usage")]:
        page.keyboard.press(key)
        expect(tab(page, name)).to_be_focused()
    expect_selected(page, "Usage")  # moving focus doesn't open a tab
    page.keyboard.press("Home")
    with page.expect_request(PANEL):
        page.keyboard.press("Enter")
    expect_selected(page, "Overview")
    assert len(requests) == 1  # Enter's; the arrow keys, Home and End fetched nothing
    expect(page).to_have_url(f"{server.url}/example.org/plain")
    page.evaluate("window.addEventListener('keydown', (event) => { window.spaceKept = !event.defaultPrevented; })")
    page.keyboard.press("End")
    page.keyboard.press(" ")
    expect_selected(page, "Usage")
    assert page.evaluate("window.spaceKept") is False  # Space doesn't also scroll the page
    expect(tab(page, "Usage")).to_have_attribute("tabindex", "0")
    expect(tab(page, "Overview")).to_have_attribute("tabindex", "-1")
    page.keyboard.press(tab_key(page))
    expect(page.get_by_role("tabpanel")).to_be_focused()


def test_tab_modifier_click_left_to_browser(page: Page, server: LiveServer) -> None:
    """Check that a tab clicked with a modifier key opens its page in a new browser tab, and leaves this one alone."""
    page.goto(f"{server.url}/example.org/plain")
    with page.context.expect_page() as opened:
        tab(page, "Usage").click(modifiers=["ControlOrMeta"])
    opened.value.wait_for_load_state()
    assert opened.value.url == f"{server.url}/example.org/plain?tab=usage"
    expect_selected(page, "Overview")
    expect(page).to_have_url(f"{server.url}/example.org/plain")


def fail_panels(page: Page, failure: str) -> None:
    """Make the page's panel requests fail: with a 503 for `status`, else with a network error."""
    if failure == "status":
        page.route(PANEL, lambda route: route.fulfill(status=503, content_type="text/html", body="<p>Loading</p>"))
    else:
        page.route(PANEL, lambda route: route.abort())


@pytest.mark.parametrize("failure", ["status", "network"])
def test_tab_panel_failure_loads_page(page: Page, server: LiveServer, failure: str) -> None:
    """Check that a tab whose panel can't be fetched loads its page instead."""
    fail_panels(page, failure)
    page.goto(f"{server.url}/example.org/plain")
    tab(page, "Usage").click()
    expect(page).to_have_url(f"{server.url}/example.org/plain?tab=usage")
    expect_selected(page, "Usage")
    expect_usage_none(page)


def test_hash_entity_tabs(page: Page, server: LiveServer) -> None:
    """Check that a hash entity's tabs fetch their panels from the hash route, and keep the query before its fragment.

    The page then reloads on the tab its URL names.
    """
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    with page.expect_request(PANEL) as request:
        tab(page, "Usage").click()
    assert "/_browl/hash?" in request.value.url
    assert query_of(request.value.url) == {
        "path": ["/example.org/vocab"],
        "fragment": ["Gamma"],
        "tab": ["usage"],
        "panel": ["1"],
    }
    expect_usage_none(page)
    expect(page).to_have_url(f"{server.url}/example.org/vocab?tab=usage#Gamma")
    page.reload()
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    expect_selected(page, "Usage")


def test_hash_entity_tab_from_url(page: Page, server: LiveServer) -> None:
    """Check that a hash URL's tab, before its fragment, is shown, and stays chosen when the fragment changes."""
    page.goto(f"{server.url}/example.org/onto?tab=usage#Alpha")
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Alpha")
    expect_selected(page, "Usage")
    page.evaluate("location.hash = 'Beta'")
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Beta")
    expect_selected(page, "Usage")


def test_served_page_after_tab_change(page: Page, server: LiveServer) -> None:
    """Check that a path's own entity, shown again when the fragment is cleared, shows the tab its URL now names.

    The tab was chosen on a hash entity's page, so the page served for the path shows another tab.
    """
    page.goto(f"{server.url}/example.org/thing#Delta")
    expect(page.locator("main h1")).to_have_text(f"{EX}/thing#Delta")
    tab(page, "Usage").click()
    expect(page).to_have_url(f"{server.url}/example.org/thing?tab=usage#Delta")
    page.evaluate("location.hash = ''")
    expect(page.locator("main h1")).to_have_text(f"{EX}/thing")
    expect_selected(page, "Usage")


def test_restored_page_tabs_work(page: Page, server: LiveServer) -> None:
    """Check that a path's own entity's tabs still fetch only their panel once the fragment is cleared."""
    page.goto(f"{server.url}/example.org/thing#Delta")
    expect(page.locator("main h1")).to_have_text(f"{EX}/thing#Delta")
    page.evaluate("location.hash = ''")
    expect(page.locator("main h1")).to_have_text(f"{EX}/thing")
    mark(page)
    with page.expect_request(PANEL):
        tab(page, "Usage").click()
    expect_selected(page, "Usage")
    expect(page).to_have_url(f"{server.url}/example.org/thing?tab=usage")
    assert marked(page)


def test_tabs_under_policy(page: Page, server: LiveServer) -> None:
    """Check that the tabs work under the Content-Security-Policy."""
    watch_policy(page)
    page.goto(f"{server.url}/example.org/plain")
    tab(page, "Usage").click()
    expect_usage_none(page)
    assert violations(page) == []


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_tabs_look(page: Page, server: LiveServer, scheme: ColorScheme) -> None:
    """Check that the tabs are underlined text on the page background, unlike the tinted navigation bar."""
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{server.url}/example.org/plain")
    style = """(element) => {
        const style = getComputedStyle(element);
        return [style.backgroundColor, style.borderBottomColor, style.borderBottomWidth, style.color];
    }"""
    tablist = page.get_by_role("tablist").evaluate(style)
    selected = tab(page, "Overview").evaluate(style)
    other = tab(page, "Usage").evaluate(style)
    bar = page.locator(".site-bar").evaluate(style)
    assert tablist[0] == "rgba(0, 0, 0, 0)" != bar[0]  # the page's background shows through
    assert selected[2] == "3px"
    assert selected[1] == page.locator(".site-menu a").first.evaluate(  # the accent
        "(link) => { link.style.color = 'var(--accent)'; return getComputedStyle(link).color; }"
    )
    assert other[1] == "rgba(0, 0, 0, 0)"
    assert selected[3] != other[3]


# The entity page header (P-14c, U-5)


def test_entity_header_iri_folded(page: Page, server: LiveServer) -> None:
    """Check that the header's IRI is folded away until its <details> is opened."""
    page.goto(f"{server.url}/example.org/plain")
    iri = page.locator(".entity-iri dd code")
    expect(page.locator(".entity-type")).to_have_text("Class")
    expect(iri).to_be_hidden()
    page.locator(".entity-iri summary").click()
    expect(iri).to_have_text(f"{EX}/plain")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_entity_header_look(page: Page, server: LiveServer, scheme: ColorScheme) -> None:
    """Check that the header's types are accent-colored badges, and the IRI's summary muted (#180)."""
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{server.url}/example.org/plain")
    color = "(element) => getComputedStyle(element).color"
    muted = token_color(page, "muted")
    heading = page.locator("main h1").evaluate(color)
    expect(page.locator(".type-badge")).to_have_text("Class")
    assert page.locator(".type-badge").evaluate(color) == token_color(page, "accent")
    assert page.locator(".entity-iri summary").evaluate(color) == muted != heading


# The Overview tab's annotations panel (P-16a, DESIGN.md §2.8, U-30, U-32)

LONG_VALUE = "word " * 60
LONG_PROPERTY = IRI(f"http://example.org/{'long' * 28}")
"""An undeclared annotation property, shown as its full IRI: a long label with no spaces."""
LONG_IRI = IRI(f"https://example.org/{'a' * 150}")
UNBROKEN = "y" * 300


@pytest.fixture
def annotated(server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> LiveServer:
    """Return the server, every entity's Overview showing the same annotations, and no axioms (no Fuseki data).

    The groups, in order: `rdfs:label` (two values), `LONG_PROPERTY` (an unbroken literal), `rdfs:comment` (a long
    value), `rdfs:seeAlso` (a short and a long web IRI).
    """
    label, comment, see_also = (IRI(f"{RDFS}{name}") for name in ("label", "comment", "seeAlso"))
    string, lang_string = IRI(f"{XSD}string"), IRI(f"{RDF_NS}langString")
    pairs: list[tuple[IRI, AnnotationValue]] = [
        (label, LiteralValue(lexical="thing", datatype=lang_string, language="en")),
        (label, LiteralValue(lexical="Ding", datatype=lang_string, language="de")),
        (comment, LiteralValue(lexical=LONG_VALUE, datatype=string)),
        (see_also, IRIValue(iri=IRI("https://example.org/elsewhere"))),
        (see_also, IRIValue(iri=LONG_IRI)),
        (LONG_PROPERTY, LiteralValue(lexical=UNBROKEN, datatype=string)),
    ]

    async def fetched(*args: object) -> list[tuple[IRI, AnnotationValue]]:
        return pairs

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "annotation_properties_kept", lambda connection, read: read)  # no rows
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    return server


def test_annotations_grid_wide(page: Page, annotated: LiveServer) -> None:
    """Check the two-column grid of annotations, wide.

    A group's first value is on its label's row, the rest below it, one per line, in one column for every group; a long
    label wraps rather than squeezing the values; a long value wraps within the readable measure; language tags are
    small and muted. The page is in the one-page view, so the panel is the page's width.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{annotated.url}/example.org/thing")
    one_page_toggle(page).check()
    terms = page.locator(".annotations dt")
    values = page.locator(".annotations dd")
    expect(terms).to_have_count(4)
    expect(values).to_have_count(6)
    expect(terms.nth(1)).to_have_text(LONG_PROPERTY)
    firsts = page.locator(".annotations dt + dd")
    for index in range(4):
        term, value = box(terms.nth(index)), box(firsts.nth(index))
        assert abs(term["y"] - value["y"]) < 2  # a group's first value is on its label's row
        assert value["x"] > term["x"] + term["width"]
    value_boxes = [box(values.nth(index)) for index in range(6)]
    # One line per value; a hair's leeway, as Firefox's sums of fractional pixels can be off in the last few digits.
    assert value_boxes[1]["y"] > value_boxes[0]["y"] + value_boxes[0]["height"] - 0.01
    assert len({round(each["x"]) for each in value_boxes}) == 1  # one value column for every group
    assert box(terms.nth(1))["width"] <= 12 * rem(page) + 1  # the long label wraps at 12rem
    comment = value_boxes[3]
    em = values.nth(3).evaluate("(each) => parseFloat(getComputedStyle(each).fontSize)")
    assert 35 * em < comment["width"] < 60 * em  # not squeezed by the long label, and capped near 75ch, about 42em
    assert comment["height"] > 2 * value_boxes[0]["height"]  # so it wraps
    tag = page.locator(".annotations .lang").first
    expect(tag).to_have_text("en")
    sizes = tag.evaluate("each => [getComputedStyle(each).fontSize, getComputedStyle(each.parentNode).fontSize]")
    assert float(sizes[0].removesuffix("px")) < float(sizes[1].removesuffix("px"))
    muted = page.evaluate("getComputedStyle(document.querySelector('.note')).color")
    assert tag.evaluate("each => getComputedStyle(each).color") == muted


def length(page: Page, name: str) -> float:
    """Return a custom property's length, such as `--hairline`'s, in pixels."""
    pixels: float = page.evaluate(
        """(name) => {
            const probe = document.createElement("div");
            probe.style.width = `var(${name})`;
            document.body.append(probe);
            const width = probe.getBoundingClientRect().width;
            probe.remove();
            return width;
        }""",
        name,
    )
    return pixels


def bullets(items: Locator) -> list[bool]:
    """Return whether each item shows its bullet (P-91): an only item of one line's is clipped by a box 0 high."""
    shown: list[bool] = items.evaluate_all(
        """(all) => all.map((each) => { const style = getComputedStyle(each, "::before");
        return style.content.includes("•") && (parseFloat(style.height) > 0 || style.overflowY !== "hidden"); })"""
    )
    return shown


def frame_step(page: Page) -> float:
    """Return a level's indent in a stacked frame (`--frame-step`), in pixels: more than nothing, less than a rem."""
    step = length(page, "--frame-step")
    assert 4 < step < rem(page)
    return step


def test_annotations_grid_narrow(page: Page, annotated: LiveServer) -> None:
    """Check that on a phone each group's values go below its label, a step in, and nothing scrolls sideways."""
    page.set_viewport_size(NARROW)
    page.goto(f"{annotated.url}/example.org/thing")
    term, value = box(page.locator(".annotations dt").first), box(page.locator(".annotations dd").first)
    assert value["y"] >= term["y"] + term["height"]
    assert value["x"] - term["x"] == pytest.approx(frame_step(page), abs=1)
    assert_fits(page)


def test_annotations_layout(page: Page, annotated: LiveServer) -> None:
    """Check the annotations panel's finer layout, wide.

    In the one-page view, it comes before the axioms panel; its labels are muted; a value's wrapped lines start under
    its first one's text; groups are a little further apart than a group's values.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{annotated.url}/example.org/thing")
    one_page_toggle(page).check()
    assert box(page.locator("section.annotations"))["y"] < box(page.locator("section.axioms"))["y"]
    muted = page.evaluate("getComputedStyle(document.querySelector('.note')).color")
    assert page.locator(".annotations dt").first.evaluate("each => getComputedStyle(each).color") == muted
    comment = page.locator(".annotations dd").nth(3)
    expect(comment).to_contain_text("word word")
    lines = comment.evaluate(
        """each => {
            const range = document.createRange();
            range.selectNodeContents(each.querySelector("bdi").firstChild);
            return [...range.getClientRects()].sort((a, b) => a.top - b.top).map(rect => rect.left);
        }"""
    )
    assert len(lines) > 2
    assert lines == pytest.approx([lines[0]] * len(lines), abs=1)
    values = [box(page.locator(".annotations dd").nth(index)) for index in range(3)]
    within = values[1]["y"] - (values[0]["y"] + values[0]["height"])
    between = values[2]["y"] - (values[1]["y"] + values[1]["height"])
    assert within == pytest.approx(length(page, "--hairline"), abs=0.1)
    assert between > within + 3


BOX_TEXT = "a box of several words"


def annotate_comment(monkeypatch: pytest.MonkeyPatch, notes: tuple[owl.Annotation, ...], lexical: str) -> None:
    """Make every entity's Overview show one `rdfs:comment`, with these axiom annotations on it, and no axioms."""
    comment = IRI(f"{RDFS}comment")
    value = LiteralValue(lexical=lexical, datatype=IRI(f"{XSD}string"))

    async def fetched(*args: object) -> list[tuple[IRI, AnnotationValue]]:
        return [(comment, value)]

    async def annotations(*args: object) -> dict[tuple[IRI, AnnotationValue], tuple[owl.Annotation, ...]]:
        return {(comment, value): notes}

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)


def test_annotation_box_whole(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an axiom annotation's box doesn't split across lines: after a value that wraps, at any phone width."""
    note = owl.Annotation(
        property=owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{EX}/note")),
        value=owl.Literal(lexical=BOX_TEXT, datatype=IRI(f"{XSD}string")),
    )
    annotate_comment(monkeypatch, (note,), LONG_VALUE)
    page.goto(f"{server.url}/example.org/thing")
    annotation = page.locator(".axiom-annotation")
    expect(annotation).to_contain_text(BOX_TEXT)
    for width in range(320, 640, 16):
        page.set_viewport_size({"width": width, "height": 700})
        assert annotation.evaluate("each => each.getClientRects().length") == 1, width


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_annotation_property_quiet(
    page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch, scheme: ColorScheme
) -> None:
    """Check that an axiom annotation's property is a semibold label, not underlined, but a value's link is.

    The label is in the text color, unlike a muted text value and an accent link value; a label that links shows as
    one, in the accent and underlined, when hovered or focused. One box's property has a page, so it's a link; the
    other's has none, so its value's link comes first in it. Each box has a thin full border.
    """
    page.emulate_media(color_scheme=scheme)
    elsewhere = owl.IRIReference(iri=IRI("https://example.org/elsewhere"))
    linked, unlinked = (
        owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(iri)) for iri in (f"{EX}/thing", "urn:example:note")
    )
    notes = (owl.Annotation(property=linked, value=elsewhere), owl.Annotation(property=unlinked, value=elsewhere))
    annotate_comment(monkeypatch, notes, "a value")
    page.goto(f"{server.url}/example.org/thing")
    boxes = page.locator(".axiom-annotation")
    expect(boxes).to_have_count(2)
    border = """(each) => ['Top', 'Right', 'Bottom', 'Left'].map((side) => { const style = getComputedStyle(each);
        return [style[`border${side}Width`], style[`border${side}Style`], style[`border${side}Color`]]; })"""
    for each in boxes.all():
        assert each.evaluate(border) == [["1px", "solid", token_color(page, "annotation-border")]] * 4
    style = "each => [getComputedStyle(each).textDecorationLine, getComputedStyle(each).color]"
    muted = page.evaluate("getComputedStyle(document.querySelector('.axiom-annotation')).color")
    values = [boxes.nth(each).locator("a", has_text="https://example.org/elsewhere") for each in range(2)]
    linked_box = page.locator(".axiom-annotation:has(.annotation-property a)")
    expect(page.locator(".axiom-annotation:has(.annotation-property code)")).to_have_count(1)
    accent = token_color(page, "accent")
    assert accent != muted
    for value_link in values:
        assert value_link.evaluate(style) == ["underline", accent]
    fg = token_color(page, "fg")
    assert fg != muted
    for label in page.locator(".annotation-property").all():
        assert label.evaluate("each => [getComputedStyle(each).fontWeight, getComputedStyle(each).color]") == [
            "600",
            fg,
        ]
    property_ = linked_box.locator(".annotation-property a")
    assert link_states(page, property_, style) == [["none", fg], ["underline", accent], ["underline", accent]]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_label_columns_alike(
    page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch, scheme: ColorScheme
) -> None:
    """Check that both Overview panels' labels look alike: muted plain text, where a link shows as one only when needed.

    The annotations panel's label links to its property's page; the axioms panel's doesn't. Both sit as far into their
    panels. Hovered or focused, the link is in the accent and underlined.
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    thing = f"{EX}/thing"

    async def fetched(*args: object) -> list[tuple[IRI, AnnotationValue]]:
        return literals(thing, ["a value"])

    async def read_axioms(*args: object) -> ReadAxioms:
        entity, other = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(iri)) for iri in (thing, f"{EX}/Type"))
        return ReadAxioms([owl.SubClassOf(sub=entity, super=other)])

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "annotation_properties_kept", lambda connection, read: read)  # a pun, no row
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", read_axioms)
    page.goto(f"{server.url}/example.org/thing")
    labels = [page.locator(f"section.{each} dt").first for each in ("annotations", "axioms")]
    link = labels[0].get_by_role("link")
    expect(link).to_have_count(1)
    expect(labels[1].get_by_role("link")).to_have_count(0)
    look = """(each) => { const style = getComputedStyle(each);
        return [style.color, style.fontSize, style.fontWeight, style.textDecorationLine]; }"""
    muted = token_color(page, "muted")
    assert labels[0].evaluate(look) == labels[1].evaluate(look)
    assert link.evaluate(look) == labels[1].evaluate(look)
    assert labels[1].evaluate(look)[0] == muted
    indents = [
        box(label)["x"] - box(page.locator(f"section.{each}"))["x"]
        for label, each in zip(labels, ("annotations", "axioms"), strict=True)
    ]
    assert indents[0] == indents[1]
    assert underlines(page, link) == ON_HOVER_AND_FOCUS
    assert link.evaluate("(each) => getComputedStyle(each).color") == token_color(page, "accent")  # focused
    link.hover()
    assert link.evaluate("(each) => getComputedStyle(each).color") == token_color(page, "accent")


@pytest.fixture
def framed(server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> LiveServer:
    """Return the server, every entity's logical axioms those of a class and an individual, and no annotations.

    Under "Class", SubClass Of has a long IRI, which wraps on a phone; under "Named individual", Types, then one
    object property's assertion.
    """
    thing, individual = IRI(f"{EX}/thing"), EntityKind.NAMED_INDIVIDUAL
    entity, its = owl.Entity(kind=EntityKind.CLASS, iri=thing), owl.Entity(kind=individual, iri=thing)
    likes = owl.Entity(kind=EntityKind.OBJECT_PROPERTY, iri=IRI(f"{EX}/likes"))
    axioms: list[owl.AnyAxiom] = [
        owl.SubClassOf(sub=entity, super=owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{EX}/{'long' * 40}"))),
        owl.ClassAssertion(individual=its, class_=owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{EX}/Type"))),
        owl.ObjectPropertyAssertion(
            subject=its, property=likes, object=owl.Entity(kind=individual, iri=IRI(f"{EX}/x"))
        ),
    ]

    async def read_axioms(*args: object) -> ReadAxioms:
        return ReadAxioms(axioms)

    async def fetched(*args: object) -> list[tuple[IRI, AnnotationValue]]:
        return []

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", read_axioms)
    return server


def assert_axioms_indented(page: Page) -> None:
    """Check that the `framed` logical axioms are stacked, each level a step under the one above.

    A punned IRI's type headings at the panel's edge; their sections' labels a step in, the property assertions'
    heading too; a section's values, and the property's name, two steps in; the property's values three. A wrapped
    line starts under the first one's text, past the bullet.
    """
    panel = page.locator("section.axioms")
    step = frame_step(page)
    left = box(panel.locator(".frame-kind h3").first)["x"]
    assert abs(box(panel.locator("h2"))["x"] - left) < 1
    label = box(panel.locator(".frame dt").first)
    value = box(panel.locator(".frame dd").first)
    assert value["y"] >= label["y"] + label["height"]  # below its label
    assert label["x"] - left == pytest.approx(step, abs=1)
    assert value["x"] - left == pytest.approx(2 * step, abs=1)
    lines = panel.locator(".frame dd").first.evaluate(
        "(each) => { const range = document.createRange(); range.selectNodeContents(each);"
        " return [...range.getClientRects()].map((rect) => rect.x); }"
    )
    assert len(lines) > 1
    assert min(lines) == pytest.approx(max(lines), abs=1)
    assert min(lines) > value["x"] + 4  # past the bullet
    assert bullets(panel.locator(".frame dd").first) == [True]  # an only value, which wraps
    types = panel.locator("dt:not(.frame-heading):not(.frame-property)").nth(1)
    expect(types).to_have_text("Types")
    assert box(types)["x"] - left == pytest.approx(step, abs=1)
    assert box(panel.locator("dt.frame-heading"))["x"] - left == pytest.approx(step, abs=1)
    assert box(panel.locator("dt.frame-property code"))["x"] - left == pytest.approx(2 * step, abs=1)
    assert box(panel.locator("dd.frame-value"))["x"] - left == pytest.approx(3 * step, abs=1)


def test_axioms_indented_narrow(page: Page, framed: LiveServer) -> None:
    """Check that on a phone the logical axioms stack, each level indented; wide, the values line up in a column."""
    page.set_viewport_size(NARROW)
    page.goto(f"{framed.url}/example.org/thing")
    assert_axioms_indented(page)
    assert_fits(page)
    page.set_viewport_size(WIDE)
    one_page_toggle(page).check()
    panel = page.locator("section.axioms")
    assert box(panel.locator(".frame dd").first)["x"] == pytest.approx(box(panel.locator("dd.frame-value"))["x"])


def test_frames_dense(page: Page, framed: LiveServer) -> None:
    """Check the denser frames: a frame's groups 6px apart, on a card with 16px sides, at the default font size."""
    page.set_viewport_size(WIDE)
    page.goto(f"{framed.url}/example.org/thing")
    panel = page.locator("section.axioms")
    assert rem(page) == 16
    assert panel.evaluate("(each) => getComputedStyle(each).paddingLeft") == "16px"
    group = panel.locator(".frame dt:not(:first-child)").first
    assert group.evaluate("(each) => getComputedStyle(each).marginTop") == "6px"


def test_frame_stacks_by_panel_width(page: Page, framed: LiveServer) -> None:
    """Check that a frame stacks when its panel is narrow, though the window is wide, and not when the panel is wide.

    The panels are side by side in a wide window; one capped under 30rem stacks, and over it, it doesn't.
    """
    page.set_viewport_size({"width": 1800, "height": 800})
    page.goto(f"{framed.url}/example.org/thing")
    panel = page.locator("section.axioms")
    char = rem(page)
    annotations, axioms = panels(page)
    assert annotations["x"] + annotations["width"] < axioms["x"]  # side by side, in a wide window
    assert panel.evaluate("(each) => each.clientWidth") >= 30 * char
    label, value = box(panel.locator(".frame dt").first), box(panel.locator(".frame dd").first)
    assert abs(label["y"] - value["y"]) < 2  # beside its label
    assert value["x"] > label["x"] + label["width"]
    panel.evaluate("(each) => { each.style.maxWidth = '28rem'; }")
    assert panel.evaluate("(each) => each.clientWidth") < 30 * char
    assert_axioms_indented(page)


def test_broken_axiom_layout(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check a broken axiom's lines: each depth a step in, its indent clamped, a wrapped line's hanging indent kept.

    Copied, the text is the axiom, with a line break at each break (DESIGN.md §2.8, Axiom layout).
    """
    thing, a = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{EX}/{name}")) for name in ("thing", "A"))
    p = owl.Entity(kind=EntityKind.OBJECT_PROPERTY, iri=IRI(f"{EX}/p"))
    long = owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{EX}/{'long' * 40}"))
    inner = owl.ObjectSomeValuesFrom(property=p, filler=long)
    super_ = owl.ObjectSomeValuesFrom(property=p, filler=owl.ObjectIntersectionOf(operands=(a, inner)))

    async def read_axioms(*args: object) -> ReadAxioms:
        return ReadAxioms([owl.SubClassOf(sub=thing, super=super_)])

    async def fetched(*args: object) -> list[tuple[IRI, AnnotationValue]]:
        return []

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", read_axioms)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/thing")
    value = page.locator("section.axioms .frame dd").first
    lines = value.locator(".axiom-line")
    expect(lines).to_have_count(2)
    step = length(page, "--sp-3")
    assert step == pytest.approx(0.75 * rem(page))
    assert box(lines.nth(1))["x"] - box(lines.nth(0))["x"] == pytest.approx(step, abs=1)
    start, *wrapped = lines.nth(1).evaluate(
        """(each) => { const range = document.createRange(); range.selectNodeContents(each);
        const [first, ...rest] = range.getClientRects();
        return [first.x, ...rest.filter((rect) => rect.top > first.bottom - 2).map((rect) => rect.x)]; }"""
    )
    assert wrapped and min(wrapped) > start + 4  # it wraps, and the rest hang
    expected = [owl.manchester_text(line.tokens) for line in owl.manchester_lines(super_.manchester_tokens())]
    assert value.inner_text().split("\n") == expected
    assert value.text_content() == "\n".join(expected)
    assert "".join(value.inner_text().split()) == "".join(owl.manchester_text(super_.manchester_tokens()).split())
    lines.nth(1).evaluate("(each) => { each.style.setProperty('--depth', '99'); }")
    offset = box(lines.nth(1))["x"] - box(lines.nth(0))["x"]
    assert offset == pytest.approx(box(lines.nth(0))["width"] / 2, abs=1)  # clamped to half the axiom's width


# The window-filling frame (P-16d, DESIGN.md §2.9, U-30, U-44)

MEDIUM: ViewportSize = {"width": 800, "height": 800}
"""Between the frame's breakpoints, 40rem and 64rem wide: the panels one above the other."""
SHORT: ViewportSize = {"width": 1280, "height": 500}
"""Shorter than 36rem: the one-page view."""
FEW, MANY = "plain", "thing"
"""Entities with one annotation, and with `MANY_VALUES`."""
MANY_VALUES = 80


def vary_overview(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each entity's Overview one annotation and no axioms, and `MANY` `MANY_VALUES` of each (no Fuseki).

    `MANY`'s comments are each of their own property, kept though undeclared, so none is folded (U-58), and its
    annotations panel is long.
    """

    async def fetched(sparql: object, dataset: object, iri: str, *args: object) -> list[tuple[IRI, AnnotationValue]]:
        pairs = literals(f"{RDFS}label", ["name"])
        if iri.endswith(f"/{MANY}"):
            pairs += [pair for i in range(MANY_VALUES) for pair in literals(f"{EX}/c{i:02}", [f"comment {i}"])]
        return pairs

    async def read_axioms(request: object, dataset: object, iri: str, *args: object) -> ReadAxioms:
        if not iri.endswith(f"/{MANY}"):
            return ReadAxioms([])
        entity = owl.Entity(kind=EntityKind.CLASS, iri=IRI(iri))
        supers = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{EX}/super{i}")) for i in range(MANY_VALUES))
        return ReadAxioms([owl.SubClassOf(sub=entity, super=each) for each in supers])

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "annotation_properties_kept", lambda connection, read: read)
    monkeypatch.setattr(browl.overview, "_read_axioms", read_axioms)


@pytest.fixture
def varied(server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> LiveServer:
    """Return the server, `FEW` with one annotation and no axioms, `MANY` with `MANY_VALUES` of each (no Fuseki)."""
    vary_overview(monkeypatch)
    return server


def panels(page: Page) -> tuple[FloatRect, FloatRect]:
    """Return the Overview's annotations and axioms panels' boxes."""
    return box(page.locator("section.annotations")), box(page.locator("section.axioms"))


def page_scrolls(page: Page) -> bool:
    """Return whether the page itself is taller than the window."""
    result: bool = page.evaluate("document.documentElement.scrollHeight > window.innerHeight")
    return result


def overflows(locator: Locator) -> bool:
    """Return whether an element's content is taller than the element, so it scrolls."""
    result: bool = locator.evaluate("(each) => each.scrollHeight > each.clientHeight")
    return result


@pytest.mark.parametrize("size", [WIDE, MEDIUM], ids=["wide", "medium"])
def test_panels_fixed(page: Page, varied: LiveServer, size: ViewportSize) -> None:
    """Check that the panels have the same boxes on every entity page, whatever its content, filling the window.

    Wide, they're side by side, annotations on the left, each full height; medium, annotations on top, 40% to 60%. The
    page itself doesn't scroll; the panel with many annotations does.
    """
    page.set_viewport_size(size)
    boxes = []
    for entity in [FEW, MANY]:
        page.goto(f"{varied.url}/example.org/{entity}")
        boxes.append(panels(page))
        assert not page_scrolls(page)
        for each in ("annotations", "axioms"):
            assert overflows(page.locator(f"section.{each}")) is (entity == MANY)
    assert boxes[0] == boxes[1]
    annotations, axioms = boxes[0]
    assert abs(axioms["y"] + axioms["height"] - (size["height"] - rem(page))) < 2  # down to the window's padding
    if size == WIDE:
        assert annotations["y"] == axioms["y"] and annotations["height"] == axioms["height"]
        assert annotations["x"] + annotations["width"] < axioms["x"]
    else:
        assert annotations["x"] == axioms["x"] and annotations["width"] == axioms["width"]
        assert annotations["y"] + annotations["height"] < axioms["y"]
        assert abs(annotations["height"] / axioms["height"] - 2 / 3) < 0.02


def test_panel_scrolls(page: Page, varied: LiveServer) -> None:
    """Check that long panels scroll within themselves, by mouse and by keyboard, their headings staying in view.

    The keyboard reaches them with Tab after the tab panel, and they show a focus ring; the page itself doesn't move.
    The panels are cards, and their headings have the card's background, so the content scrolls out of sight under
    them.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}")
    panel = page.get_by_role("region", name="Annotations")
    heading = panel.get_by_role("heading", name="Annotations")
    panel.hover()
    page.mouse.wheel(0, 300)
    page_until(page, lambda: panel.evaluate("(each) => each.scrollTop") > 0, "the panel to scroll")
    panel.evaluate("(each) => { each.scrollTop = 0; }")
    page.get_by_role("tabpanel").focus()
    page.keyboard.press("Tab")
    expect(panel).to_be_focused()
    assert panel.evaluate("(each) => getComputedStyle(each).outlineStyle") == "solid"
    page.keyboard.press("End")
    page_until(page, lambda: panel.evaluate("(each) => each.scrollTop") > 0, "the panel to scroll")
    assert abs(box(heading)["y"] - box(panel)["y"]) < 2  # the heading stays at the top
    expect(panel.get_by_text(f"comment {MANY_VALUES - 1}", exact=True)).to_be_in_viewport()
    assert page.evaluate("window.scrollY") == 0
    assert panel.evaluate("(each) => getComputedStyle(each).boxShadow") != "none"
    assert heading.evaluate("(each) => getComputedStyle(each).backgroundColor") == panel.evaluate(
        "(each) => getComputedStyle(each).backgroundColor"
    )
    axioms = page.get_by_role("region", name="Logical axioms")
    page.keyboard.press("Tab")
    expect(axioms).to_be_focused()
    page.keyboard.press("End")
    page_until(page, lambda: axioms.evaluate("(each) => each.scrollTop") > 0, "the axioms panel to scroll")
    expect(axioms.get_by_text(f"<{EX}/super{MANY_VALUES - 1}>", exact=True)).to_be_in_viewport()


def token_color(page: Page, token: str) -> str:
    """Return a color custom property's value as the browser computes a color, e.g. `rgb(…)`."""
    result: str = page.evaluate(
        """(token) => { const probe = document.createElement('span'); probe.style.color = `var(--${token})`;
        document.body.append(probe); const value = getComputedStyle(probe).color; probe.remove(); return value; }""",
        token,
    )
    return result


def token_size(page: Page, token: str) -> str:
    """Return a size custom property's value as the browser computes a font size, e.g. `13px`."""
    result: str = page.evaluate(
        """(token) => { const probe = document.createElement('span'); probe.style.fontSize = `var(--${token})`;
        document.body.append(probe); const value = getComputedStyle(probe).fontSize; probe.remove(); return value; }""",
        token,
    )
    return result


def expect_card_title(page: Page, legend: Locator) -> None:
    """Check that a fieldset card's legend is its title, styled as a panel heading (#224).

    A panel heading's size (`--text-md`) and weight (an `h2`'s), in the text's color, not transformed.
    """
    heading_weight = page.evaluate(
        """() => { const probe = document.createElement('h2'); document.body.append(probe);
        const value = getComputedStyle(probe).fontWeight; probe.remove(); return value; }"""
    )
    expect(legend).to_have_css("font-size", token_size(page, "text-md"))
    expect(legend).to_have_css("font-weight", heading_weight)
    expect(legend).to_have_css("color", token_color(page, "fg"))
    expect(legend).to_have_css("text-transform", "none")


def test_cards_printed(page: Page, varied: LiveServer) -> None:
    """Check that printed, where backgrounds and shadows aren't, a card's edge is a border's color, with no shadow."""
    page.goto(f"{varied.url}/example.org/{FEW}")
    page.emulate_media(media="print")
    panel = page.locator("section.annotations")
    style = "(each) => [getComputedStyle(each).outlineColor, getComputedStyle(each).boxShadow]"
    assert panel.evaluate(style) == [token_color(page, "border"), "none"]


def test_switch_drawn(page: Page, varied: LiveServer) -> None:
    """Check that a switch is drawn as a track, in the accent when on, and that Space toggles it (#223)."""
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{FEW}")
    toggle = one_page_toggle(page)
    expect(toggle).to_have_css("appearance", "none")
    accent = token_color(page, "accent")
    expect(toggle).not_to_have_css("background-color", accent)
    toggle.focus()
    page.keyboard.press("Space")
    expect(toggle).to_be_checked()
    expect(toggle).to_have_css("background-color", accent)
    page.keyboard.press("Space")
    expect(toggle).not_to_be_checked()


@pytest.mark.not_in("webkit", reason="Playwright's WebKit doesn't emulate forced colors")
def test_switch_native_in_forced_colors(page: Page, varied: LiveServer) -> None:
    """Check that in forced-colors mode a switch is the native checkbox again, as its drawing would be lost (#223)."""
    page.emulate_media(forced_colors="active")
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{FEW}")
    toggle = one_page_toggle(page)
    expect(toggle).to_have_css("appearance", "auto")
    size = box(toggle)
    assert abs(size["width"] - size["height"]) < 2  # a checkbox's square, not a track


@pytest.mark.parametrize(
    ("path", "selector"), [("/_browl/search", "input[name=type]"), (UPLOAD, "input[name=reasoner]")]
)
def test_checkboxes_in_accent(page: Page, searchable: LiveServer, path: str, selector: str) -> None:
    """Check that the search filters' checkboxes and the upload form's radios are in the accent color (#223)."""
    page.goto(f"{searchable.url}{path}")
    expect(page.locator(selector).first).to_have_css("accent-color", token_color(page, "accent"))


def test_copy_button_hover(page: Page, headed: LiveServer) -> None:
    """Check that a copy button, an icon control, takes the accent on a tint of it when hovered (#222)."""
    page.set_viewport_size(WIDE)
    page.goto(f"{headed.url}/example.org/{PUN}")
    button = copy_button(page, "Copy the CURIE")
    expect(button).not_to_have_css("color", token_color(page, "accent"))
    button.hover()
    expect(button).to_have_css("color", token_color(page, "accent"))
    expect(button).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")


def test_theme_focus_ring(page: Page, server: LiveServer) -> None:
    """Check that the theme switch's radio, focused from the keyboard, shows a ring on its icon (#274).

    The radio itself is hidden.
    """
    page.goto(f"{server.url}/example.org/thing")
    label = theme_switch(page).locator("label").first
    expect(label).to_have_css("outline-style", "none")
    theme_radio(page, "auto").focus()
    page.keyboard.press(f"Shift+{tab_key(page)}")
    page.keyboard.press(tab_key(page))
    expect(theme_radio(page, "auto")).to_be_focused()
    expect(label).to_have_css("outline-style", "solid")


def test_disabled_button_faded(page: Page, status_server: OwnServer) -> None:
    """Check that the Upload button is faded while disabled, as while a job runs or the form is sent (#222)."""
    page.goto(f"{status_server.url}{UPLOAD}")
    upload = page.get_by_role("button", name="Upload")
    expect(upload).to_have_css("opacity", "1")
    upload.evaluate("(button) => { button.disabled = true; }")  # as while a job runs, without JS
    expect(upload).to_have_css("opacity", "0.5")
    expect(upload).to_have_css("cursor", "not-allowed")


def assert_card(page: Page, card: Locator, scheme: ColorScheme) -> None:
    """Check that an element is a card: on the surface, not the page; its edge an inset ring; no border; rounded.

    Light, it has a faint shadow; dark, none, or a transparent one (`light-dark()` takes colors only, so the dark
    theme's shadow is drawn in `transparent`). A fieldset's legend is inside it, not on its edge.
    """
    look = """(each) => { const style = getComputedStyle(each);
        return [style.backgroundColor, style.outlineStyle, style.outlineWidth, style.outlineColor, style.outlineOffset,
            style.borderTopWidth, style.borderRightWidth, style.borderBottomWidth, style.borderLeftWidth,
            style.borderTopLeftRadius, style.borderBottomRightRadius]; }"""
    page.mouse.move(0, 0)
    surface = token_color(page, "surface")
    assert surface != page.evaluate("getComputedStyle(document.body).backgroundColor")
    ring = token_color(page, "card-ring")
    assert card.evaluate(look) == [surface, "solid", "1px", ring, "-1px", *["0px"] * 4, "8px", "8px"]
    shadow = card.evaluate("(each) => getComputedStyle(each).boxShadow")
    assert (shadow == "none" or shadow.startswith("rgba(0, 0, 0, 0) ")) is (scheme == "dark")
    legend = card.locator(":scope > legend")
    if legend.count():  # its text below the card's top padding, as a fieldset's box includes a legend on its edge
        padding = "(each) => parseFloat(getComputedStyle(each).paddingTop)"
        assert box(legend)["y"] + legend.evaluate(padding) >= box(card)["y"] + card.evaluate(padding) - 1


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize(
    ("path", "selector", "size"),
    [
        ("/Bottom", "section.annotations", WIDE),
        ("/Bottom", "section.axioms", WIDE),
        ("/Bottom", "section.axioms", NARROW),
        ("/Bottom", ".hierarchy-column", WIDE),
        ("/Bottom", ".hierarchy-column", NARROW),
        ("/_browl/tree/classes", ".tree-page .tree", WIDE),
        ("/_browl/tree/classes", ".tree-page .tree", NARROW),
        ("/_browl/admin/upload", ".upload-controls > fieldset", WIDE),
        ("/_browl/admin/upload", ".upload-controls > fieldset", NARROW),
    ],
)
def test_cards_look(
    page: Page, trees: LiveServer, scheme: ColorScheme, path: str, selector: str, size: ViewportSize
) -> None:
    """Check that the panels, the hierarchy column, a tree page's tree and the upload's Reasoner group are cards."""
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(size)
    page.goto(f"{trees.url}{path}")
    assert_card(page, page.locator(selector), scheme)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_search_cards_look(page: Page, searchable: LiveServer, scheme: ColorScheme, size: ViewportSize) -> None:
    """Check that the search filters' groups, each, and the results are cards, beside each other or stacked.

    Each group's legend is its title, at a panel heading's size and weight in the text's color, its hint small and
    muted; the properties' two groups' legends, within it, are small, muted and uppercase (#224).
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(size)
    page.goto(f"{searchable.url}/_browl/search?q=item")
    groups = page.locator(".search-filters > fieldset")
    expect(groups).to_have_count(4)
    muted = token_color(page, "muted")
    for group in groups.all():
        assert_card(page, group, scheme)
        expect_card_title(page, group.locator(":scope > legend"))
    hints = page.locator(".search-filters > fieldset > legend small")
    expect(hints).to_have_count(2)
    for hint in hints.all():
        expect(hint).to_have_css("color", muted)
        expect(hint).to_have_css("font-size", token_size(page, "text-sm"))
        expect(hint).to_have_css("font-weight", "400")
    subgroups = page.locator(".property-group > legend")
    expect(subgroups).to_have_count(2)
    for subgroup in subgroups.all():
        expect(subgroup).to_have_css("font-size", token_size(page, "text-xs"))
        expect(subgroup).to_have_css("text-transform", "uppercase")
        expect(subgroup).to_have_css("color", muted)
    assert_card(page, page.locator(".results-body"), scheme)


def test_filter_groups_named_by_legends(page: Page, searchable: LiveServer) -> None:
    """Check that screen readers name each search filter group, and each properties' group, by its legend (#224)."""
    page.goto(f"{searchable.url}/_browl/search?q=item")
    for name in (
        "Entity types (none checked: all)",
        "Properties (none checked: names, IDs, and synonyms)",
        "Names, IDs, and synonyms",
        "Other properties",
        "Sub-properties",
        "Deprecated entities",
    ):
        expect(page.get_by_role("group", name=name, exact=True)).to_have_count(1)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_upload_card_title(page: Page, trees: LiveServer, scheme: ColorScheme) -> None:
    """Check that the upload form's Reasoner group is named by its legend, its card's title (#224)."""
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{trees.url}/_browl/admin/upload")
    group = page.get_by_role("group", name="Reasoner", exact=True)
    expect(group).to_have_count(1)
    expect_card_title(page, group.locator(":scope > legend"))


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_usage_card_look(page: Page, paged: LiveServer, scheme: ColorScheme) -> None:
    """Check that the Usage tab's usages are a card, and its pager isn't: it stays on the page."""
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    page.goto(f"{paged.url}{THING}?tab=usage")
    assert_card(page, page.locator(".usage-frame"), scheme)
    pager = page.get_by_role("navigation", name="Usage pages")
    assert pager.evaluate("(each) => getComputedStyle(each).backgroundColor") == token_color(page, "bg")


STUCK_ROW = ".tree li:has(> [role='group']:not([hidden])) > .tree-row"
"""An open node's row, which sticks as its children scroll past."""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_sticky_on_card_surface(page: Page, trees: LiveServer, scheme: ColorScheme) -> None:
    """Check that what sticks within a card has its surface, so what scrolls under it isn't seen through it.

    So does the hierarchy column's headings' foot, which covers its trees' boxes' top edge (#330).
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    stuck = page.locator(".panel h2")
    expect(stuck.first).to_be_visible()
    surface = token_color(page, "surface")
    for each in stuck.all():
        assert each.evaluate("(each) => getComputedStyle(each).position") == "sticky"
        assert each.evaluate("(each) => getComputedStyle(each).backgroundColor") == surface
    column = hierarchy_column(page)
    assert column.evaluate("(each) => getComputedStyle(each).backgroundColor") == surface
    cover = (
        """(each) => [getComputedStyle(each, "::after").content, getComputedStyle(each, "::after").backgroundColor]"""
    )
    assert column.locator("h2").evaluate(cover) == ['""', surface]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_results_head_on_card_surface(page: Page, searchable: LiveServer, scheme: ColorScheme) -> None:
    """Check that the results' table head, sticking as the hits scroll beside the filters, has the card's surface."""
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    page.goto(f"{searchable.url}/_browl/search?q=item")
    head = page.locator(".search-results thead th").first
    assert head.evaluate("(each) => getComputedStyle(each).position") == "sticky"
    assert head.evaluate("(each) => getComputedStyle(each).backgroundColor") == token_color(page, "surface")


@pytest.mark.parametrize(
    ("size", "paired"),
    [(WIDE, True), ({"width": 600, "height": 700}, True), (NARROW, False), ({"width": 320, "height": 700}, False)],
    ids=["beside", "stacked", "phone", "phone-320"],
)
def test_search_filters_layout(page: Page, searchable: LiveServer, size: ViewportSize, paired: bool) -> None:
    """Check the search filters' cards: 16px apart, the types and properties a row each, the last two sharing one.

    On a phone those two have a row each too. The rows' edges line up (#224), and so do the types' two
    columns' and the properties' columns' if they have two; the second column has the properties' types.
    """
    page.set_viewport_size(size)
    page.goto(f"{searchable.url}/_browl/search?q=item")
    filters = box(page.locator(".search-filters"))
    types, properties, values, status = (box(each) for each in page.locator(".search-filters > fieldset").all())
    rows = [[types], [properties], *([[values, status]] if paired else [[values], [status]])]
    for row in rows:
        assert row[0]["x"] == pytest.approx(filters["x"], abs=1)
        assert row[-1]["x"] + row[-1]["width"] == pytest.approx(filters["x"] + filters["width"], abs=1)
    for before, after in itertools.pairwise(rows):
        assert after[0]["y"] - (before[0]["y"] + before[0]["height"]) == pytest.approx(16, abs=1)
    if paired:
        assert (values["y"], values["height"]) == (status["y"], status["height"])
        assert values["width"] == pytest.approx(status["width"], abs=1)
        assert status["x"] - (values["x"] + values["width"]) == pytest.approx(16, abs=1)
    for card in page.locator(".search-filters > fieldset").all():
        outer, title = box(card), box(card.locator("> legend"))
        for label in card.locator("label").all():  # under the title, within the card
            each = box(label)
            assert each["y"] >= title["y"] + title["height"]
            assert outer["x"] < each["x"] and each["x"] + each["width"] < outer["x"] + outer["width"]
    # Each control is on one line, the three choices of deprecation too.
    small = [page.locator(".search-filters .switch"), *page.locator(".search-filters .segmented label").all()]
    assert all(box(each)["height"] < 30 for each in small)
    assert len({box(each)["y"] for each in small[1:]}) == 1
    if paired:
        assert status["height"] < 90
    columns = page.locator(".type-choices > div")
    expect(columns.nth(0).locator("label")).to_have_text([re.compile(each) for each in ("Ontology", "Class", "Named")])
    expect(columns.nth(1).locator("label")).to_have_text([re.compile(" property$")] * 3)
    if size == WIDE:
        choices = [box(each)["x"] for each in page.locator(".property-choices").first.locator("label").all()]
        assert {round(box(each)["x"]) for each in columns.all()} == {round(x) for x in choices}


def expect_one_page(page: Page) -> None:
    """Check the one-page view: the page scrolls, the panels don't, and the axioms come after the annotations."""
    assert page_scrolls(page)
    annotations, axioms = panels(page)
    assert not overflows(page.locator("section.annotations"))
    assert not overflows(page.locator("section.axioms"))
    assert axioms["y"] > annotations["y"] + annotations["height"]


@pytest.mark.parametrize("size", [NARROW, SHORT], ids=["narrow", "short"])
def test_small_windows_one_page(page: Page, varied: LiveServer, size: ViewportSize) -> None:
    """Check that a narrow or short window gets the one-page view, without the toggle, which would change nothing."""
    page.set_viewport_size(size)
    page.goto(f"{varied.url}/example.org/{MANY}")
    expect_one_page(page)
    expect(one_page_toggle(page)).to_be_hidden()


@pytest.mark.parametrize(
    ("size", "layout"),
    [
        ({"width": 1024, "height": 800}, "side by side"),
        ({"width": 1023, "height": 800}, "stacked"),
        ({"width": 640, "height": 800}, "stacked"),
        ({"width": 639, "height": 800}, "one page"),
        ({"width": 1280, "height": 576}, "side by side"),
        ({"width": 1280, "height": 575}, "one page"),
    ],
    ids=lambda each: f"{each['width']}x{each['height']}" if isinstance(each, dict) else each,
)
def test_breakpoints(page: Page, varied: LiveServer, size: ViewportSize, layout: str) -> None:
    """Check the layout either side of each breakpoint: 64rem and 40rem wide, 36rem tall."""
    page.set_viewport_size(size)
    page.goto(f"{varied.url}/example.org/{MANY}")
    if layout == "one page":
        expect_one_page(page)
        expect(one_page_toggle(page)).to_be_hidden()
        return
    assert not page_scrolls(page)
    expect(one_page_toggle(page)).to_be_visible()
    annotations, axioms = panels(page)
    if layout == "side by side":
        assert annotations["y"] == axioms["y"]
        assert annotations["x"] + annotations["width"] < axioms["x"]
    else:
        assert annotations["x"] == axioms["x"]
        assert annotations["y"] + annotations["height"] < axioms["y"]


def test_stacked_minimum(page: Page, varied: LiveServer) -> None:
    """Check that, stacked in a window just tall enough for the frame, each panel is still at least 10rem high."""
    page.set_viewport_size({"width": 800, "height": 580})
    page.goto(f"{varied.url}/example.org/{MANY}")
    assert not page_scrolls(page)
    assert all(each["height"] >= 160 for each in panels(page))


def test_hash_entity_framed(page: Page, varied: LiveServer) -> None:
    """Check that a hash entity's page, which the hash-IRI script moves in, gets the frame: the same panel boxes."""
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{FEW}")
    shown = panels(page)
    page.goto(f"{varied.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    assert not page_scrolls(page)
    assert panels(page) == shown


def test_print_one_page(page: Page, varied: LiveServer) -> None:
    """Check that printing gets the one-page view, whatever the window size, and without the toggle.

    An IRI opened on screen, as before printing, takes its own room rather than covering what's below it.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}")
    open_iri_then_print(page)
    expect_one_page(page)
    expect(one_page_toggle(page)).to_be_hidden()
    details, tab_bar = box(page.locator(".entity-iri dl")), box(page.locator(".tab-bar"))
    assert details["y"] + details["height"] <= tab_bar["y"]


def open_iri_then_print(page: Page) -> None:
    """Open the header's IRI by a click on screen, as a visitor would before printing, then show the page for print.

    Not clicked in print media: Firefox finds no `<summary>` under the mouse there, as nothing on paper is clicked.
    """
    page.locator(".entity-iri summary").click()
    expect(page.locator(".entity-iri dl")).to_be_visible()
    page.emulate_media(media="print")


def test_toggle_remembered(page: Page, varied: LiveServer) -> None:
    """Check that the toggle gives the one-page view, and is remembered on other pages, a hash entity's too."""
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}")
    toggle = one_page_toggle(page)
    expect(toggle).not_to_be_checked()
    toggle.check()
    expect_one_page(page)
    page.reload()
    expect(toggle).to_be_checked()
    expect_one_page(page)
    page.goto(f"{varied.url}/example.org/vocab#Gamma")  # its <main> moved in by the hash-IRI script
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    expect(toggle).to_be_checked()
    toggle.uncheck()
    page.goto(f"{varied.url}/example.org/{MANY}")
    expect(toggle).not_to_be_checked()
    assert not page_scrolls(page)


@pytest.mark.parametrize("entity", [FEW, MANY])
def test_toggle_keeps_header(page: Page, varied: LiveServer, entity: str) -> None:
    """Check that the toggle, and back, doesn't move the header's name, type or IRI, scrolling or not.

    `test_toggle_stays_put` checks that the toggle itself doesn't move.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{entity}")
    parts = [page.locator(each) for each in ("main h1", ".entity-type", ".entity-iri summary")]
    before = [box(each) for each in parts]
    one_page_toggle(page).check()
    if entity == MANY:
        expect_one_page(page)
    assert [box(each) for each in parts] == before
    one_page_toggle(page).uncheck()
    assert [box(each) for each in parts] == before


def test_toggle_stays_put(page: Page, trees: LiveServer) -> None:
    """Check that the toggle stays put when the one-page view puts the hierarchy column above the tabs (#223).

    That moves the tab bar down, and the toggle with it when it was in the tab bar; it's in the header now.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    toggle, column, tab_bar = (page.locator(each) for each in (".one-page-toggle", ".hierarchy-column", ".tab-bar"))
    before, bar = box(toggle), box(tab_bar)
    assert box(column)["y"] == bar["y"]  # beside the tabs
    one_page_toggle(page).check()
    assert box(tab_bar)["y"] >= box(column)["y"] + box(column)["height"]  # under the column now
    assert box(toggle) == before
    one_page_toggle(page).uncheck()
    assert box(tab_bar) == bar
    assert box(toggle) == before


@pytest.mark.parametrize("media", ["narrow", "print"])
def test_header_no_toggle_column(page: Page, varied: LiveServer, media: str) -> None:
    """Check that where the toggle is hidden, in narrow windows and print, the header keeps no column for it (#275).

    The name then reaches the header's end, with no gap left for the toggle's column.
    """
    page.set_viewport_size(NARROW if media == "narrow" else WIDE)
    page.goto(f"{varied.url}/example.org/{FEW}")
    if media == "print":
        page.emulate_media(media="print")
    expect(page.locator(".one-page-toggle")).to_be_hidden()
    name, header = box(page.locator("main h1")), box(page.locator(".entity-header"))
    assert abs(name["x"] + name["width"] - header["x"] - header["width"]) < 1


@NO_JS
def test_toggle_without_javascript(page: Page, varied: LiveServer) -> None:
    """Check that, without JavaScript, the toggle still gives the one-page view, though it isn't remembered."""
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}")
    one_page_toggle(page).check()
    expect_one_page(page)
    page.goto(f"{varied.url}/example.org/{FEW}")
    expect(one_page_toggle(page)).not_to_be_checked()


ONE_PAGE_KEY = "browl.onePage"
"""Where `static/entity-page.js` remembers the toggle."""


STORAGE_BLOCKED = "Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('blocked'); } });"
"""JS blocking `localStorage`, as a browser may: a script to run before each page's."""

STORAGE_FAILS = pytest.mark.parametrize(
    ("storage", "script"),
    [
        ("blocked", STORAGE_BLOCKED),
        (
            "full",
            (
                f"localStorage.setItem('{ONE_PAGE_KEY}', 'true');"
                " Storage.prototype.setItem = () => { throw new DOMException('full', 'QuotaExceededError'); };"
            ),
        ),
    ],
    ids=["blocked", "full"],
)
"""`localStorage` blocked, or full with "Scroll as one page" remembered: a script run before each page's."""


@STORAGE_FAILS
def test_storage_fails(page: Page, varied: LiveServer, storage: str, script: str) -> None:
    """Check that the toggle works, without script errors, when `localStorage` is blocked, or full but remembers it."""
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.add_init_script(script)
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}")
    toggle = one_page_toggle(page)
    if storage == "blocked":
        expect(toggle).not_to_be_checked()
        toggle.check()
        expect_one_page(page)
    else:
        expect(toggle).to_be_checked()
        toggle.uncheck()  # not stored
        assert not page_scrolls(page)
    page.goto(f"{varied.url}/example.org/vocab#Gamma")  # its <main> moved in by the hash-IRI script
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    expect(toggle).to_be_checked(checked=storage == "full")
    assert errors == []


def test_toggle_restored_while_parsing(page: Page, varied: LiveServer) -> None:
    """Check that the toggle is restored before the page has been parsed, so a framed page isn't drawn first."""
    page.add_init_script(f"localStorage.setItem('{ONE_PAGE_KEY}', 'true')")
    held: list[Route] = []
    page.route("**/entity-page.js*", lambda route: held.append(route))
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}", wait_until="commit")
    page_until(page, lambda: bool(held), "the script's request")
    assert page.evaluate("document.readyState") == "loading"  # the parser waits for the script
    held[0].continue_()
    expect(one_page_toggle(page)).to_be_checked()


def test_toggle_follows_changes(page: Page, varied: LiveServer) -> None:
    """Check that the toggle follows another tab's change, and is restored on a page from the back-forward cache."""
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}")
    other = page.context.new_page()
    other.goto(f"{varied.url}/example.org/{FEW}")
    one_page_toggle(other).check()
    expect(one_page_toggle(page)).to_be_checked()
    page.evaluate(f"localStorage.setItem('{ONE_PAGE_KEY}', 'false')")  # a page gets no storage event of its own
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
    expect(one_page_toggle(page)).not_to_be_checked()


def badges_right(page: Page) -> float:
    """Return the right edge of the header's rightmost type badge."""
    return max(each["x"] + each["width"] for each in map(box, page.locator(".type-badge").all()))


def test_header_fixed_height(page: Page, varied: LiveServer) -> None:
    """Check that a long name is clamped to one line, whole in its tooltip, and the opened IRI covers what's below.

    Many types take one line, at most 40% of the header's width, before the name, each badge cut short with "…".
    None of these moves the panels.
    """
    page.set_viewport_size(MEDIUM)
    page.goto(f"{varied.url}/example.org/{FEW}")
    heading = page.locator("main h1")
    expect(heading).to_have_attribute("title", iso(f"{EX}/{FEW}"))
    line = box(heading)["height"]
    meta = box(page.locator(".entity-meta"))
    assert box(heading)["y"] + box(heading)["height"] <= meta["y"]  # the CURIE and IRI on a line below
    shown = panels(page)
    heading.evaluate("(each) => { each.textContent = 'long name '.repeat(60); }")
    assert abs(box(heading)["height"] - line) < 1
    assert panels(page) == shown
    types = page.locator(".entity-type")
    type_line = box(types)["height"]
    types.evaluate(f"(each) => {{ each.innerHTML = '{LONG_TYPES * 3}'; }}")
    assert box(types)["height"] < 1.5 * type_line  # one line
    assert box(types)["width"] <= 0.4 * box(page.locator(".entity-header"))["width"] + 1
    assert badges_right(page) <= box(heading)["x"]
    badge = page.locator(".type-badge").first
    assert badge.evaluate("(each) => each.scrollWidth > each.clientWidth")  # cut short
    assert badge.evaluate("(each) => getComputedStyle(each).textOverflow") == "ellipsis"
    types.evaluate(f"(each) => {{ each.innerHTML = '{LONG_TYPES * 30}'; }}")  # more badges than their padding fits
    assert box(types)["x"] + box(types)["width"] <= box(heading)["x"]
    assert types.evaluate("(each) => getComputedStyle(each).overflowX") == "hidden"  # the rest clipped
    assert panels(page) == shown
    page.locator(".entity-iri summary").click()
    iri = page.locator(".entity-iri dd code")
    expect(iri).to_be_visible()
    assert panels(page) == shown
    header = box(page.locator(".entity-header"))
    details = box(page.locator(".entity-iri dl"))
    assert details["y"] + details["height"] > header["y"] + header["height"]  # over what's below the header
    assert details["y"] >= box(heading)["y"] + box(heading)["height"]  # never over the name


@pytest.mark.parametrize("size", [MEDIUM, NARROW], ids=["toggled", "narrow"])
def test_header_one_page_whole(page: Page, varied: LiveServer, size: ViewportSize) -> None:
    """Check that the one-page view shows a long name whole, and many long types whole, wrapping in their column.

    The types stay clear of the name, and the CURIE's line stays under the name, however many lines the types take.
    """
    page.set_viewport_size(size)
    page.goto(f"{varied.url}/example.org/{FEW}")
    if size == MEDIUM:
        one_page_toggle(page).check()
    heading, types = page.locator("main h1"), page.locator(".entity-type")
    line, type_line = box(heading)["height"], box(types)["height"]
    heading.evaluate("(each) => { each.textContent = 'name '.repeat(12); }")
    types.evaluate(f"(each) => {{ each.innerHTML = '{LONG_TYPES * 3}'; }}")
    assert box(heading)["height"] > 1.5 * line  # wrapped, not clamped
    assert not heading.evaluate("(each) => each.scrollHeight > each.clientHeight")
    assert box(types)["height"] > 1.5 * type_line  # wrapped, not cut short
    for each in [types, *page.locator(".type-badge").all()]:
        assert not each.evaluate("(each) => each.scrollWidth > each.clientWidth")
    assert badges_right(page) <= box(heading)["x"]
    meta = box(page.locator(".entity-meta"))
    assert 0 <= meta["y"] - (box(heading)["y"] + box(heading)["height"]) < 4
    assert box(types)["y"] + box(types)["height"] > meta["y"] + meta["height"]  # the types go on below it


@pytest.mark.parametrize("size", [WIDE, MEDIUM], ids=["wide", "medium"])
def test_header_alike_across_pages(page: Page, headed: LiveServer, size: ViewportSize) -> None:
    """Check that the panels start at the same place with a CURIE and several types as with neither.

    On both, the line under the name starts where the name starts.
    """
    page.set_viewport_size(size)
    shown = []
    for entity, curies, types in [(PUN, 1, 3), (FEW, 0, 1)]:
        page.goto(f"{headed.url}/example.org/{entity}")
        expect(page.locator(".entity-id")).to_have_count(curies)
        expect(page.locator(".type-badge")).to_have_count(types)
        first = page.locator(".entity-meta > *").first
        assert abs(box(first)["x"] - box(page.locator("main h1"))["x"]) < 1
        shown.append(panels(page))
    assert shown[0] == shown[1]


def test_long_curie_cut(page: Page, headed: LiveServer) -> None:
    """Check that a long CURIE is cut short with "…", its copy button and the IRI's summary still in view."""
    page.set_viewport_size(MEDIUM)
    page.goto(f"{headed.url}/example.org/{PUN}")
    line = box(page.locator(".entity-iri summary"))["height"]
    curie = page.locator(".entity-id")
    curie.evaluate("(each) => { each.textContent = 'ex:' + 'x'.repeat(300); }")
    assert curie.evaluate("(each) => each.scrollWidth > each.clientWidth")
    assert curie.evaluate("(each) => getComputedStyle(each).textOverflow") == "ellipsis"
    header = box(page.locator(".entity-header"))
    summary = page.locator(".entity-iri summary")
    for each in (copy_button(page, "Copy the CURIE"), summary):
        assert box(each)["x"] + box(each)["width"] <= header["x"] + header["width"]
    assert box(summary)["height"] == line  # "▸ IRI" not squeezed onto two lines
    summary.click()
    assert_fits(page)


def test_header_printed(page: Page, headed: LiveServer) -> None:
    """Check that printed, the CURIE stays on the opened IRI's line, not beside its box, without copy buttons."""
    page.set_viewport_size(WIDE)
    page.goto(f"{headed.url}/example.org/{PUN}")
    open_iri_then_print(page)
    expect(page.locator(".entity-iri dd code")).to_be_visible()
    summary = box(page.locator(".entity-iri summary"))
    assert box(page.locator(".entity-id"))["y"] < summary["y"] + summary["height"]
    expect(page.locator(".copy-button").first).to_be_hidden()
    details = box(page.locator(".entity-iri dl"))
    heading = box(page.locator("main h1"))
    assert details["y"] >= heading["y"] + heading["height"]  # never over the name


def test_right_to_left_name(page: Page, varied: LiveServer) -> None:
    """Check that a right-to-left name is laid out right to left, so cut short it ends in "…" on its left.

    The types and the name share a line, the types first, on the left; the CURIE and IRI are on a line below.
    """
    page.set_viewport_size(MEDIUM)
    page.goto(f"{varied.url}/example.org/{FEW}")
    heading = page.locator("main h1")
    heading.evaluate("(each) => { each.textContent = 'שם ארוך '.repeat(60); }")
    assert heading.evaluate("(each) => getComputedStyle(each).direction") == "rtl"
    meta = box(page.locator(".entity-meta"))
    assert box(heading)["y"] + box(heading)["height"] <= meta["y"]
    assert box(page.locator(".entity-type"))["x"] <= box(heading)["x"] + 1


PUN, PUN_CURIE = "pun", "ex:pun"
"""`headed`'s entity with a CURIE and three types, and that CURIE; its `FEW` has no CURIE and one type."""


def serve_headed(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server with `PUN` and `FEW`, at /example.org/…."""
    pun = f"{EX}/{PUN}"
    entities = [(pun, kind) for kind in (EntityType.CLASS, EntityType.OBJECT_PROPERTY, EntityType.ANNOTATION_PROPERTY)]
    stage = derived_stage([*entities, (f"{EX}/{FEW}", EntityType.CLASS)], names={pun: ("A pun", PUN_CURIE)})
    return serve_stage(live_server, stage, {"BASE_URL": "http://localhost:8000/"})


@pytest.fixture(scope="session")
def headed_shared(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_headed`'s live server, shared."""
    return shared_server(serve_headed)


@pytest.fixture
def headed(headed_shared: LiveServer, monkeypatch: pytest.MonkeyPatch) -> LiveServer:
    """Return `serve_headed`'s live server, its Overviews as `varied`'s (no Fuseki)."""
    vary_overview(monkeypatch)
    return headed_shared


def pause_clock(page: Page) -> None:
    """Stop the page's clock, installed before it loaded, so that only `page.clock.run_for` moves it."""
    now: float = page.evaluate("Date.now()")
    page.clock.pause_at(datetime.fromtimestamp(now / 1000 + 1, UTC))


def copy_button(page: Page, label: str) -> Locator:
    """Return the header's copy button with a resting label, e.g. "Copy the IRI"."""
    return page.locator(f".copy-button[data-label='{label}']")


CLIPBOARD_PERMISSIONS = {
    "chromium": ["clipboard-read", "clipboard-write"],
    "webkit": ["clipboard-read"],
    "firefox": [],
}
"""The permissions each browser needs to let a page read and write the clipboard.

WebKit lets it write without a permission, which it doesn't know; Firefox knows neither, and on a local page needs
neither.
"""


def allow_clipboard(page: Page) -> None:
    """Let the page read and write the clipboard."""
    page.context.grant_permissions(CLIPBOARD_PERMISSIONS[engine(page)])


def clipboard(page: Page) -> str:
    """Return the clipboard's text."""
    result: str = page.evaluate("navigator.clipboard.readText()")
    return result


def expect_said(page: Page, button: Locator, said: str, label: str) -> None:
    """Check that a copy button says what happened in its tooltip and name and to screen readers, or that it doesn't.

    It says nothing, and has its resting label, if `said` is empty.
    """
    expect(button).to_have_accessible_name(said or label)
    expect(button).to_have_attribute("title", said or label)
    expect(page.locator(".entity-header [role='status']")).to_have_text(said)


@pytest.mark.parametrize(("label", "value"), [("Copy the CURIE", PUN_CURIE), ("Copy the IRI", f"{EX}/{PUN}")])
def test_copy_button(page: Page, headed: LiveServer, label: str, value: str) -> None:
    """Check that a copy button copies its value, and says so for a moment, also after a second click (review M3, S1).

    A second click within the moment starts it afresh; after it, the button has its label back.
    """
    allow_clipboard(page)
    page.clock.install()
    page.goto(f"{headed.url}/example.org/{PUN}")
    pause_clock(page)
    page.locator(".entity-iri summary").click()
    button = copy_button(page, label)
    expect_said(page, button, "", label)
    button.click()
    expect_said(page, button, "Copied", label)
    expect(button).to_contain_class("copied")
    assert clipboard(page) == value
    page.clock.run_for(1000)
    page.evaluate("navigator.clipboard.writeText('')")
    button.click()
    page_until(page, lambda: clipboard(page) == value, "the second copy")
    page.clock.run_for(1000)  # past the first click's moment
    expect_said(page, button, "Copied", label)
    page.clock.run_for(600)
    expect_said(page, button, "", label)
    expect(button).not_to_contain_class("copied")


def test_copy_button_fails(page: Page, headed: LiveServer) -> None:
    """Check that a copy button that can't copy says so for a moment, and isn't marked copied."""
    page.add_init_script(
        "Object.defineProperty(Clipboard.prototype, 'writeText', { value: () => Promise.reject(new Error('denied')) })"
    )
    page.clock.install()
    page.goto(f"{headed.url}/example.org/{PUN}")
    pause_clock(page)
    button = copy_button(page, "Copy the CURIE")
    button.click()
    expect_said(page, button, "Couldn't copy", "Copy the CURIE")
    expect(button).not_to_contain_class("copied")
    page.clock.run_for(1500)
    expect_said(page, button, "", "Copy the CURIE")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_copy_button_look(page: Page, headed: LiveServer, scheme: ColorScheme) -> None:
    """Check that a copy button is muted, and the success color once it has copied."""
    page.emulate_media(color_scheme=scheme)
    allow_clipboard(page)
    page.goto(f"{headed.url}/example.org/{PUN}")
    button = copy_button(page, "Copy the CURIE")
    color = "(each) => getComputedStyle(each).color"
    assert button.evaluate(color) == token_color(page, "muted")
    button.click()
    expect(button).to_contain_class("copied")
    page.mouse.move(0, 0)
    assert button.evaluate(color) == token_color(page, "done-fg")


@NO_JS
def test_copy_buttons_without_javascript(page: Page, headed: LiveServer) -> None:
    """Check that, without JavaScript, which they need, the copy buttons are hidden (review S4)."""
    page.goto(f"{headed.url}/example.org/{PUN}")
    page.locator(".entity-iri summary").click()
    expect(page.locator(".entity-iri dd code")).to_be_visible()
    expect(page.locator(".copy-button")).to_have_count(2)
    for each in page.locator(".copy-button").all():
        expect(each).to_be_hidden()


def test_copy_button_on_hash_page(page: Page, server: LiveServer) -> None:
    """Check that a hash entity's page, which the hash-IRI script moves in, gets a working copy button."""
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    page.locator(".entity-iri summary").click()
    expect(page.get_by_role("button", name="Copy the IRI")).to_be_visible()


def on_top(page: Page, x: float, y: float, selector: str) -> bool:
    """Return whether what's drawn at a point in the window is in an element matching a selector."""
    result: bool = page.evaluate(f"document.elementFromPoint({x}, {y})?.closest({selector!r}) != null")
    return result


COVERING = """(element) => {
  const rect = element.getBoundingClientRect();
  const width = document.documentElement.clientWidth;
  const height = document.documentElement.clientHeight;
  const style = getComputedStyle(element);
  // Each corner's radii, across and down, and whether a point lies outside its curve, or within 1px inside it,
  // where anti-aliasing may draw what's below.
  const corners = [["Top", "Left"], ["Top", "Right"], ["Bottom", "Left"], ["Bottom", "Right"]].map(([v, h]) => {
    const [across, down = across] = style[`border${v}${h}Radius`].split(" ").map(parseFloat);
    const cx = h === "Left" ? rect.left + across : rect.right - across;
    const cy = v === "Top" ? rect.top + down : rect.bottom - down;
    return (x, y) => {
      const dx = h === "Left" ? cx - x : x - cx;
      const dy = v === "Top" ? cy - y : y - cy;
      return across > 1 && down > 1 && dx > 0 && dy > 0 && (dx / (across - 1)) ** 2 + (dy / (down - 1)) ** 2 > 1;
    };
  });
  const found = new Set();
  // Every 16px across and 5px down, finer than a heading or a tree row; 1px in from the edges, and inside the corners.
  for (let x = rect.left + 1; x < Math.min(rect.right, width) - 1; x += 16) {
    for (let y = rect.top + 1; y < Math.min(rect.bottom, height) - 1; y += 5) {
      if (corners.some((outside) => outside(x, y))) {
        continue;
      }
      const shown = document.elementFromPoint(x, y);
      if (shown && !element.contains(shown) && !shown.closest(".site-bar")) {
        found.add(`<${shown.localName}${[...shown.classList].map((each) => "." + each).join("")}>`);
      }
    }
  }
  return [...found].sort();
}"""
"""JS returning what's drawn over an element where it's in the window, but for the navigation bar, which may be."""


def covered_by(locator: Locator) -> list[str]:
    """Return what's drawn over an element anywhere it's in the window, but for the navigation bar, as tags."""
    result: list[str] = locator.evaluate(COVERING)
    return result


def test_iri_box_stacking(page: Page, varied: LiveServer) -> None:
    """Check that the opened IRI box is drawn under the navigation bar when scrolled there, and over all else."""
    page.set_viewport_size(NARROW)  # the one-page view, so the page scrolls
    page.goto(f"{varied.url}/example.org/{MANY}")
    page.locator(".entity-iri summary").click()
    details, bar = box(page.locator(".entity-iri dl")), box(page.locator(".site-bar"))
    page.evaluate(f"window.scrollBy(0, {details['y'] - bar['height'] / 2})")
    assert on_top(page, details["x"] + 4, bar["height"] / 2, ".site-bar")
    page.set_viewport_size(MEDIUM)
    page.evaluate("window.scrollTo(0, 0)")
    page.locator(".entity-iri dd code").first.evaluate("(each) => { each.textContent = 'segment/'.repeat(200); }")
    heading = box(page.locator(".annotations h2"))
    assert box(page.locator(".entity-iri dl"))["y"] + box(page.locator(".entity-iri dl"))["height"] > heading["y"]
    assert covered_by(page.locator(".entity-iri dl")) == []


LONG_TYPES = '<span class="type-badge">Annotation property</span>' * 3
"""Several long type badges, for an `.entity-type`'s `innerHTML`."""


@pytest.mark.parametrize("width", [320, 375, 390, 800])
def test_iri_box_fits(page: Page, varied: LiveServer, width: int) -> None:
    """Check that the opened IRI box, with a long IRI, fits the window, below the CURIE's line and clear of the name.

    Phones get the one-page view, where the box takes the header's width; at 800px, the frame, with several long types
    taking the most room they may.
    """
    page.set_viewport_size({"width": width, "height": 700})
    page.goto(f"{varied.url}/example.org/{FEW}")
    page.locator(".entity-type").evaluate(f"(each) => {{ each.innerHTML = '{LONG_TYPES}'; }}")
    page.locator(".entity-iri summary").click()
    page.locator(".entity-iri dd code").evaluate(f"(each) => {{ each.textContent = '{LONG_IRI}'; }}")
    assert_fits(page)
    details, meta, heading = (box(page.locator(each)) for each in (".entity-iri dl", ".entity-meta", "main h1"))
    assert details["y"] >= meta["y"] + meta["height"]  # below the CURIE's line
    assert details["y"] >= heading["y"] + heading["height"]  # never over the name
    if width < 640:
        assert details["x"] == box(page.locator(".entity-header"))["x"]


def test_other_tab_fills_frame(page: Page, varied: LiveServer) -> None:
    """Check that the Usage tab's panel fills the same area, and scrolls within it what doesn't fit."""
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{FEW}")
    panel = page.get_by_role("tabpanel")
    overview = box(panel)
    tab(page, "Usage").click()
    expect_usage_none(page)
    assert box(panel) == overview
    panel.evaluate("(each) => each.insertAdjacentHTML('beforeend', '<p>line</p>'.repeat(200))")
    assert overflows(panel)
    assert not page_scrolls(page)


def test_sign_in_in_view(page: Page, varied: LiveServer) -> None:
    """Check that the sign-in link is in the navigation bar, in view on an entity page, which has no footer."""
    page.set_viewport_size(WIDE)
    page.goto(f"{varied.url}/example.org/{MANY}")
    expect(page.get_by_role("navigation", name="Site").get_by_role("link", name="Sign in")).to_be_in_viewport()
    expect(page.locator("footer")).to_have_count(0)


# The Usage tab's layout (P-27b, DESIGN.md §2.8)

THING = "/example.org/thing"
VOCAB = "/example.org/vocab"
USAGE_PAGES = 5
USAGE_SUBJECTS = 8
"""How many pages `paged`'s Usage tab has, and how many subjects each page, with `USAGE_LINES` lines each."""
USAGE_LINES = 10


def page_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each entity's Usage tab `USAGE_PAGES` pages of `USAGE_SUBJECTS` subjects (no Fuseki).

    Each subject has `USAGE_LINES` lines in columns, half with a short keyword and half with a long one, and names of
    different lengths, so the columns' widths are set by the longest.
    """

    async def read_usage_tab(request: object, state: object, iri: str, page: int) -> UsageTab:
        entity = owl.Entity(kind=EntityKind.CLASS, iri=IRI(iri))
        note = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{EX}/a-long-annotation-property"))
        groups: list[UsageGroup] = []
        links: dict[IRI, EntityLink] = {}
        for index in range(USAGE_SUBJECTS):
            subject = IRI(f"{EX}/subject{index}")
            links[subject] = EntityLink(subject, f"subject {'x' * 4 * index}", f"/subject{index}")
            node = owl.Entity(kind=EntityKind.CLASS, iri=subject)
            assertion = owl.AnnotationAssertion(
                subject=owl.IRIReference(iri=subject), property=note, value=owl.IRIReference(iri=IRI(iri))
            )
            half = USAGE_LINES // 2
            axioms: list[owl.AnyAxiom] = [*[owl.SubClassOf(sub=node, super=entity)] * half, *[assertion] * half]
            groups.append(UsageGroup(subject=subject, axioms=axioms))
        count = USAGE_PAGES * USAGE_SUBJECTS * USAGE_LINES
        return UsageTab(count=count, page=page, pages=USAGE_PAGES, groups=groups, links=links)

    monkeypatch.setattr(browl.lookup, "read_usage_tab", read_usage_tab)


@pytest.fixture
def paged(server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> LiveServer:
    """Return the server, with `page_usage`'s Usage tabs."""
    page_usage(monkeypatch)
    return server


def test_usage_tab_fills_frame(page: Page, paged: LiveServer) -> None:
    """Check the Usage tab in the window-filling frame: the page doesn't scroll; the tab panel does, under the paging.

    The paging reads "Previous page Page N of M Next page", the arrows' names hidden but read, and the count is in the
    tab's label only.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{paged.url}{THING}?tab=usage&page=2")
    panel = page.get_by_role("tabpanel")
    assert overflows(panel)
    assert not page_scrolls(page)  # the subjects visually hidden in each line take no room
    pager = page.get_by_role("navigation", name="Usage pages")
    expect(pager).to_have_text(re.compile(rf"^\s*Previous page\s+Page\s+of\s+{USAGE_PAGES}\s*Next page\s*$"))
    expect(pager.get_by_role("spinbutton")).to_have_value("2")
    count = USAGE_PAGES * USAGE_SUBJECTS * USAGE_LINES
    expect(tab(page, f"Usage ({count})")).to_be_visible()
    expect(panel).not_to_contain_text(str(count))
    top = box(pager)["y"]
    for scrolled in (8, 500):
        panel.evaluate(f"(each) => {{ each.scrollTop = {scrolled}; }}")
        assert box(pager)["y"] == top  # held at the panel's top
    first = box(panel.locator("dt").first)
    assert first["y"] + first["height"] < top  # scrolled out of sight, under the paging
    assert page.evaluate("window.scrollY") == 0


def test_usage_tab_columns(page: Page, paged: LiveServer) -> None:
    """Check that the keywords line up down the tab, as does the rest of each line, whatever the subject's name."""
    page.set_viewport_size(WIDE)
    page.goto(f"{paged.url}{THING}?tab=usage")
    for part in ("usage-keyword", "usage-axiom"):
        lefts = {round(box(each)["x"]) for each in page.locator(f".{part}").all()}
        assert len(lefts) == 1, part
    keyword, rest = box(page.locator(".usage-keyword").first), box(page.locator(".usage-axiom").first)
    assert keyword["x"] + keyword["width"] <= rest["x"]
    assert not any(bullets(page.locator(".usage-frame dd")))


def test_usage_tab_look(page: Page, paged: LiveServer) -> None:
    """Check that the first page's previous page arrow is faded, a disabled link, and the entity bold and highlighted.

    The disabled link has no `href` and takes no focus.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{paged.url}{THING}?tab=usage")
    pager = page.get_by_role("navigation", name="Usage pages")
    expect(pager.get_by_role("link", disabled=False)).to_have_text(["Next page"])
    off = pager.get_by_role("link", name="Previous page", disabled=True)
    expect(off).not_to_have_attribute("href", re.compile(".*"))
    assert off.evaluate("(each) => each.tabIndex") == -1
    color = "(each) => getComputedStyle(each).color"
    assert off.evaluate(color) != pager.get_by_role("link", disabled=False).evaluate(color)
    mark = page.locator(".usage-frame mark").first
    background, weight = mark.evaluate(
        "(each) => [getComputedStyle(each).backgroundColor, getComputedStyle(each).fontWeight]"
    )
    assert background != page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert background != "rgba(0, 0, 0, 0)"
    assert int(weight) >= 600


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_pager_look(page: Page, paged: LiveServer, scheme: ColorScheme) -> None:
    """Check the pager's look (#221) in each theme: bare arrow icons, tinted on hover, and no Go button.

    The page box, reached with Tab, goes to the page on Enter, keeping the focus. On the last page the next page
    arrow is faded, where and as big as it was on the page before, so nothing moves.
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    page.goto(f"{paged.url}{THING}?tab=usage&page={USAGE_PAGES - 1}")
    nav = pager(page)
    arrow = pager_link(page, "Next page")
    style = "(each) => [getComputedStyle(each).borderStyle, getComputedStyle(each).backgroundColor]"
    assert arrow.evaluate(style) == ["none", "rgba(0, 0, 0, 0)"]  # no button's border or background
    assert arrow.locator("svg").is_visible()
    arrow.hover()
    expect(arrow).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(nav.get_by_role("button")).to_have_count(0)  # Enter in the page box goes to the page
    color = "(each) => getComputedStyle(each).color"
    linked, where = arrow.evaluate(color), box(arrow)
    pager_link(page, "Previous page").focus()
    page.keyboard.press("Tab")
    number = nav.get_by_role("spinbutton")
    expect(number).to_be_focused()
    number.fill(str(USAGE_PAGES))
    page.keyboard.press("Enter")
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page={USAGE_PAGES}")
    expect_usage_page(page, USAGE_PAGES)
    expect(number).to_be_focused()
    off = nav.get_by_role("link", name="Next page", disabled=True)
    assert off.evaluate(color) not in (linked, nav.locator("label").evaluate(color))  # fainter than the label too
    assert box(off) == pytest.approx(where)
    off.hover()
    expect(off).to_have_css("background-color", "rgba(0, 0, 0, 0)")  # not a control


def test_page_box_fits_digits(page: Page, paged: LiveServer) -> None:
    """Check that the page box fits the page count's digits, `--digits`, and is at least two digits wide (#221).

    A number one digit longer doesn't fit, so the check can fail.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{paged.url}{THING}?tab=usage")
    number = pager(page).get_by_role("spinbutton")
    expect(number).to_have_attribute("style", "--digits: 1")

    def fits(digits: int, value: str) -> bool:
        set_value = f"(each) => {{ each.style.setProperty('--digits', '{digits}'); each.value = '{value}'; }}"
        number.evaluate(set_value)
        result: bool = number.evaluate("(each) => each.scrollWidth <= each.clientWidth")
        return result

    assert fits(1, "88")
    least = box(number)["width"]
    assert fits(2, "88") and box(number)["width"] == least
    assert fits(4, "8888") and not fits(4, "88888")


def test_usage_tab_narrow(page: Page, paged: LiveServer) -> None:
    """Check that on a phone the Usage tab's lines are a step under their subject, and nothing scrolls sideways."""
    page.set_viewport_size(NARROW)
    page.goto(f"{paged.url}{THING}?tab=usage&page=2")
    subject = page.locator(".usage-frame dt").first
    expect(subject).to_be_visible()
    line = box(page.locator(".usage-frame dt + dd").first)
    assert line["y"] >= box(subject)["y"] + box(subject)["height"]
    assert line["x"] - box(subject)["x"] == pytest.approx(frame_step(page), abs=1)
    assert_fits(page)


def test_usage_label_fills_in_on_usage_tab(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that the label of a Usage tab served without its count fills in, the tab staying selected.

    The tab is served without its count when the count fails, as here, where Fuseki fails every query. The label's
    fetch is its own, not the selected tab's, which isn't fetched again.
    """
    failing = httpx2.MockTransport(lambda request: httpx2.Response(503, text="Service Unavailable"))
    server = live_server(make_app(failing, settings=AUTH_ON | {"BASE_URL": "http://localhost:8000/"}))
    run_job(server)
    page.route(
        re.compile(r"/_browl/usage-count\?"), lambda route: route.fulfill(body="Usage (7)", content_type="text/html")
    )
    page.goto(f"{server.url}/example.org/plain?tab=usage")
    expect(page.get_by_role("tabpanel")).to_contain_text("The usages can't be shown just now.")
    expect(tab(page, "Usage (7)")).to_be_visible()
    expect_selected(page, "Usage (7)")
    expect(page).to_have_url(f"{server.url}/example.org/plain?tab=usage")


USAGE_POLL_S = scaled(0.2)
"""How often "Preparing…" polls in these tests, more often than the app's."""
USAGE_NO_POLL_MS = USAGE_POLL_S * 2.5 * 1000
"""How long these tests wait to see that "Preparing…" polls no more: two and a half polls' intervals."""


def test_usage_preparing_polls(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that "Preparing…" polls its page's panel, and is replaced by it once the usage table is ready.

    The poll keeps the tab selected and the page's URL, and the label keeps its count. The table is ready only once
    the test has seen "Preparing…": a slow page load could otherwise outlast a poll that already got it.
    """
    seen: list[bool] = []

    async def read_usage_tab(request: object, state: object, iri: str, number: int) -> UsageTab:
        if not seen:
            return UsageTab(count=30_000, page=number, pages=600, groups=None, preparing=True, remaining_s=90)
        subject = IRI(f"{EX}/subject")
        axiom = owl.SubClassOf(
            sub=owl.Entity(kind=EntityKind.CLASS, iri=subject),
            super=owl.Entity(kind=EntityKind.CLASS, iri=IRI(iri)),
        )
        groups = [UsageGroup(subject=subject, axioms=[axiom])]
        return UsageTab(count=30_000, page=number, pages=600, groups=groups)

    monkeypatch.setattr(browl.lookup, "read_usage_tab", read_usage_tab)
    monkeypatch.setattr(browl.lookup, "POLL_S", USAGE_POLL_S)
    polls: list[str] = []
    page.on("request", lambda request: polls.append(request.url) if "panel=1" in request.url else None)
    page.goto(f"{server.url}/example.org/plain?tab=usage&page=2")
    expect(page.locator("#usage-preparing")).to_have_text("30,000 usages. Preparing… Ready in about 2 minutes.")
    seen.append(True)
    expect(page.locator(".usage-frame dt")).to_have_count(1)
    expect(page.locator("#usage-preparing")).to_have_count(0)
    assert query_of(polls[0]) == {"tab": ["usage"], "page": ["2"], "panel": ["1"]}
    polled = len(polls)
    page.wait_for_timeout(USAGE_NO_POLL_MS)
    assert len(polls) == polled  # it stops once the table is ready
    expect(tab(page, "Usage (30,000)")).to_have_attribute("aria-selected", "true")
    expect(page).to_have_url(f"{server.url}/example.org/plain?tab=usage&page=2")


def test_usage_poll_past_listed(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a poll whose page is past those listed, once the usage table is ready, gets the first page.

    A 404 there wouldn't be swapped in, so it would poll on.
    """
    calls: list[int] = []

    async def read_usage_tab(request: object, state: object, iri: str, number: int) -> UsageTab:
        calls.append(number)
        if len(calls) == 1:  # the page
            return UsageTab(count=30_000, page=number, pages=600, groups=None, preparing=True)
        if number > 1:  # some of the usages counted aren't listed
            raise PageNotFoundError(f"page {number} of 1 listed")
        subject = IRI(f"{EX}/subject")
        axiom = owl.SubClassOf(
            sub=owl.Entity(kind=EntityKind.CLASS, iri=subject),
            super=owl.Entity(kind=EntityKind.CLASS, iri=IRI(iri)),
        )
        return UsageTab(count=30_000, page=number, pages=1, groups=[UsageGroup(subject=subject, axioms=[axiom])])

    monkeypatch.setattr(browl.lookup, "read_usage_tab", read_usage_tab)
    monkeypatch.setattr(browl.lookup, "POLL_S", USAGE_POLL_S)
    polls: list[str] = []
    page.on("request", lambda request: polls.append(request.url) if "panel=1" in request.url else None)
    page.goto(f"{server.url}/example.org/plain?tab=usage&page=600")
    expect(page.locator(".usage-frame dt")).to_have_count(1)
    expect(page.locator("#usage-preparing")).to_have_count(0)
    page.wait_for_timeout(USAGE_NO_POLL_MS)
    assert len(polls) == 1
    assert calls == [600, 600, 1]


# The Usage tab's paging with htmx (DESIGN.md §2.8)

USAGE_LABEL = f"Usage ({USAGE_PAGES * USAGE_SUBJECTS * USAGE_LINES})"


def pager(page: Page) -> Locator:
    """Return the Usage tab's paging."""
    return page.get_by_role("navigation", name="Usage pages")


def pager_link(page: Page, name: str) -> Locator:
    """Return the paging's "Previous page" or "Next page" link."""
    return pager(page).get_by_role("link", name=name, exact=True, disabled=False)


def expect_usage_page(page: Page, number: int) -> None:
    """Check that the Usage tab shows a page."""
    expect(pager(page).get_by_role("spinbutton")).to_have_value(str(number))


def settled(page: Page) -> None:
    """Wait for a panel swapped in to settle: htmx handles its pager's form only then; before, Enter loads the page."""
    expect(page.locator("#tab-panel")).not_to_have_class(re.compile(r"\bhtmx-settling\b"))


def go_to(page: Page, number: str) -> None:
    """Go to a page with the paging's form: the number, then Enter."""
    settled(page)
    pager(page).get_by_role("spinbutton").fill(number)
    pager(page).get_by_role("spinbutton").press("Enter")


def test_usage_next_swaps_panel(page: Page, paged: LiveServer, clicks_focus: bool) -> None:
    """Check that Next fetches only the next page's panel, swaps it in and pushes its URL, without a page load.

    The panel scrolls to its top, and the focus stays on Next, or goes to the panel if the last page has none. In
    Safari, where a click doesn't focus the link (`clicks_focus`), the panel has the focus throughout.
    """
    page.goto(f"{paged.url}{THING}?tab=usage&page=3")
    mark(page)
    length = page.evaluate("history.length")
    panel = page.get_by_role("tabpanel")
    panel.evaluate("(each) => { each.scrollTop = 500; }")
    assert panel.evaluate("(each) => each.scrollTop") > 0
    with page.expect_request(PANEL) as request:
        pager_link(page, "Next page").click()
    assert query_of(request.value.url) == {"tab": ["usage"], "page": ["4"], "panel": ["1"]}
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=4")
    expect_usage_page(page, 4)
    assert marked(page)
    assert page.evaluate("history.length") == length + 1
    expect(page.locator("main h1")).to_have_count(1)  # the panel alone, not a page inside the page
    assert panel.evaluate("(each) => each.scrollTop") == 0
    expect(pager_link(page, "Next page") if clicks_focus else panel).to_be_focused()
    pager_link(page, "Next page").click()
    expect_usage_page(page, 5)
    expect(panel).to_be_focused()


def test_usage_previous_swaps_panel(page: Page, paged: LiveServer) -> None:
    """Check that Previous fetches only the previous page's panel and pushes its URL, the first page's without `page`.

    The focus stays on Previous, or goes to the panel on the first page, which has none (#118, S4).
    """
    page.goto(f"{paged.url}{THING}?tab=usage&page=3")
    mark(page)
    length = page.evaluate("history.length")
    for number, query in [(2, "?tab=usage&page=2"), (1, "?tab=usage")]:
        with page.expect_request(PANEL) as request:
            pager_link(page, "Previous page").click()
        assert query_of(request.value.url) == query_of(f"{query}&panel=1")
        expect(page).to_have_url(f"{paged.url}{THING}{query}")
        expect_usage_page(page, number)
    expect(page.get_by_role("tabpanel")).to_be_focused()
    assert marked(page)
    assert page.evaluate("history.length") == length + 2


def test_usage_form_swaps_panel(page: Page, paged: LiveServer) -> None:
    """Check that the form fetches only the page's panel and pushes its URL, the first page's without `page`."""
    page.goto(f"{paged.url}{THING}?tab=usage")
    mark(page)
    number = pager(page).get_by_role("spinbutton")
    number.fill("3")
    with page.expect_request(PANEL) as request:
        number.press("Enter")
    assert query_of(request.value.url) == {"tab": ["usage"], "page": ["3"], "panel": ["1"]}
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=3")
    expect_usage_page(page, 3)
    expect(number).to_be_focused()
    go_to(page, "1")
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage")
    expect_usage_page(page, 1)
    expect(number).to_be_focused()

    assert marked(page)


def test_usage_form_caret_after_number(page: Page, paged: LiveServer) -> None:
    """Check that after Enter swaps a page in, the caret is after the number, so Backspace and a digit edit it."""
    page.goto(f"{paged.url}{THING}?tab=usage&page=2")
    number = pager(page).get_by_role("spinbutton")
    go_to(page, "3")
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=3")  # swapped in: the box shows 3 before, too
    settled(page)
    expect(number).to_be_focused()
    page.keyboard.press("Backspace")
    page.keyboard.type("2")
    expect(number).to_have_value("2")  # "23" if the caret were before the number


def test_usage_form_leading_zero_and_page_shown(page: Page, paged: LiveServer) -> None:
    """Check that the form reads `02` as page 2, and replaces the entry of the page shown (#118, C3).

    So each page keeps one URL, and no entry is repeated. The paging swapped in is a new element.
    """
    page.goto(f"{paged.url}{THING}?tab=usage")
    mark(page)
    length = page.evaluate("history.length")
    for value in ("02", "2"):
        pager(page).evaluate("(nav) => { nav.dataset.old = 'true'; }")
        with page.expect_request(PANEL) as request:
            go_to(page, value)
        assert query_of(request.value.url)["page"] == ["2"]
        expect(pager(page)).not_to_have_attribute("data-old", "true")
        expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=2")
        expect_usage_page(page, 2)
    assert page.evaluate("history.length") == length + 1
    assert marked(page)


def test_usage_form_invalid_number(page: Page, paged: LiveServer) -> None:
    """Check that the form fetches nothing for a number that isn't one of the pages.

    The valid number's request comes after any the others made, so they'd be recorded first.
    """
    page.goto(f"{paged.url}{THING}?tab=usage")
    requests = record_panels(page)
    for value in (str(USAGE_PAGES + 1), "0", ""):
        go_to(page, value)
    with page.expect_request(PANEL):
        go_to(page, "3")
    expect_usage_page(page, 3)
    assert [query_of(url).get("page") for url in requests] == [["3"]]


def test_usage_back_and_forward(page: Page, paged: LiveServer) -> None:
    """Check that Back and Forward step through the Usage pages, fetching only their panels, back to the served one."""
    page.goto(f"{paged.url}{THING}?tab=usage")
    mark(page)
    for number in (2, 3):
        pager_link(page, "Next page").click()
        expect_usage_page(page, number)
    requests = record_panels(page)
    for step, query, number in [
        (page.go_back, "?tab=usage&page=2", 2),
        (page.go_back, "?tab=usage", 1),
        (page.go_forward, "?tab=usage&page=2", 2),
    ]:
        step()
        expect(page).to_have_url(f"{paged.url}{THING}{query}")
        expect_usage_page(page, number)
    assert [query_of(url).get("page") for url in requests] == [["2"], None, ["2"]]
    assert marked(page)


def test_usage_back_after_tab_change(page: Page, paged: LiveServer) -> None:
    """Check that Back to a Usage page once another tab is chosen loads that page, and the tab's entry is its own."""
    page.goto(f"{paged.url}{THING}?tab=usage")
    mark(page)
    pager_link(page, "Next page").click()
    expect_usage_page(page, 2)
    tab(page, "Overview").click()
    expect(page).to_have_url(f"{paged.url}{THING}")
    assert page.evaluate("history.state?.browlPanel ?? null") is None
    page.go_back()
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage")
    expect_usage_page(page, 1)
    expect_selected(page, USAGE_LABEL)
    assert not marked(page)
    page.go_forward()
    expect(page).to_have_url(f"{paged.url}{THING}")
    expect_selected(page, "Overview")


def test_usage_tab_change_records_panel(page: Page, paged: LiveServer) -> None:
    """Check that the Usage tab, chosen again on a later page's entry, records the panel it now shows for Back."""
    page.goto(f"{paged.url}{THING}?tab=usage&page=2")
    mark(page)
    pager_link(page, "Next page").click()
    expect_usage_page(page, 3)
    page.go_back()
    expect_usage_page(page, 2)
    tab(page, "Overview").click()
    expect_selected(page, "Overview")
    tab(page, USAGE_LABEL).click()
    expect_usage_page(page, 1)
    page.go_forward()
    expect_usage_page(page, 3)
    with page.expect_request(PANEL) as request:
        page.go_back()
    assert query_of(request.value.url).get("page") is None  # page 1's panel, not page 2's
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage")
    expect_usage_page(page, 1)
    assert marked(page)


def test_tab_click_while_page_loads(page: Page, paged: LiveServer) -> None:
    """Check that a tab clicked while a Usage page's panel loads cancels that load, so the tab's panel stays."""
    held: list[Route] = []
    page.route(re.compile(r"page=2&panel=1"), lambda route: held.append(route))
    page.goto(f"{paged.url}{THING}?tab=usage")
    watch_aborts(page)
    pager_link(page, "Next page").click()
    page_until(page, lambda: bool(held), "the request for the next page's panel")
    with page.expect_request(PANEL):
        tab(page, "Overview").click()
    wait_aborted(page, "page=2")
    let_through(held[0])
    expect_selected(page, "Overview")
    expect(page).to_have_url(f"{paged.url}{THING}")


@pytest.mark.parametrize("step", ["Next", "Back"])
def test_selected_tab_click_while_page_loads(page: Page, paged: LiveServer, step: str) -> None:
    """Check that a click on the selected Usage tab while Next's or Back's panel loads lets it load (#118, S1).

    The panel's requests share one queue, which would abort the load for a click it then drops.
    """
    page.goto(f"{paged.url}{THING}?tab=usage")
    held: list[Route] = []
    if step == "Next":
        page.route(re.compile(r"page=2&panel=1"), lambda route: held.append(route))
        pager_link(page, "Next page").click()
        number, query = 2, "?tab=usage&page=2"
    else:
        pager_link(page, "Next page").click()
        expect_usage_page(page, 2)
        page.route(re.compile(r"\?tab=usage&panel=1"), lambda route: held.append(route))
        page.go_back()
        number, query = 1, "?tab=usage"
    page_until(page, lambda: bool(held), "the request for the page's panel")
    tab(page, USAGE_LABEL).click()
    let_through(held[0])
    expect(page).to_have_url(f"{paged.url}{THING}{query}")
    expect_usage_page(page, number)


def test_usage_next_twice_while_loading(page: Page, paged: LiveServer) -> None:
    """Check that Next clicked again while the next page's panel loads shows that page once, in one history entry."""
    page.goto(f"{paged.url}{THING}?tab=usage")
    length = page.evaluate("history.length")
    held: list[Route] = []
    page.route(re.compile(r"page=2&panel=1"), lambda route: held.append(route), times=1)
    watch_aborts(page)
    pager_link(page, "Next page").click()
    page_until(page, lambda: bool(held), "the request for the next page's panel")
    pager_link(page, "Next page").click()
    wait_aborted(page, "page=2")
    let_through(held[0])
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=2")
    expect_usage_page(page, 2)
    assert page.evaluate("history.length") == length + 1


def test_usage_next_while_back_loads(page: Page, paged: LiveServer) -> None:
    """Check that Next on the page shown while Back's panel loads keeps the panel Back's entry records (#118, C1)."""
    page.goto(f"{paged.url}{THING}?tab=usage")
    for number in (2, 3):
        pager_link(page, "Next page").click()
        expect_usage_page(page, number)
    held: list[Route] = []
    page.route(re.compile(r"page=2&panel=1"), lambda route: held.append(route), times=1)
    page.go_back()
    page_until(page, lambda: bool(held), "the request for page 2's panel")
    pager_link(page, "Next page").click()  # page 3's, still shown
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=4")
    expect_usage_page(page, 4)
    let_through(held[0])
    page.go_back()
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=2")
    expect_usage_page(page, 2)


ALT_CLICK = pytest.param(
    "Alt",
    marks=pytest.mark.chromium_only(
        reason="Playwright's WebKit and Firefox don't download on an Alt-click, though Safari does"
    ),
)


@pytest.mark.parametrize("name", ["Previous page", "Next page"])
@pytest.mark.parametrize("modifier", ["ControlOrMeta", "Shift", ALT_CLICK])
def test_usage_pager_modifier_click_left_to_browser(
    page: Page, paged: LiveServer, modifier: Literal["ControlOrMeta", "Shift", "Alt"], name: str
) -> None:
    """Check that an arrow clicked with a modifier key is left to the browser, and leaves this tab alone.

    The browser opens the page in a new browser tab or window, or, with Alt, downloads it.
    """
    page.goto(f"{paged.url}{THING}?tab=usage&page=2")
    length = page.evaluate("history.length")
    requests = record_panels(page)
    target = f"{paged.url}{THING}?tab=usage{'&page=3' if name == 'Next page' else ''}"
    if modifier == "Alt":
        with page.expect_download() as download:
            pager_link(page, name).click(modifiers=[modifier])
        assert download.value.url == target
    else:
        with page.context.expect_page() as opened:
            pager_link(page, name).click(modifiers=[modifier])
        opened.value.wait_for_load_state()
        assert opened.value.url == target
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=2")
    expect_usage_page(page, 2)
    assert page.evaluate("history.length") == length
    assert requests == []


@pytest.mark.parametrize("control", ["Next", "form"])
@pytest.mark.parametrize("failure", ["status", "network"])
def test_usage_pager_failure_loads_page(page: Page, paged: LiveServer, failure: str, control: str) -> None:
    """Check that a Usage page whose panel can't be fetched is loaded instead."""
    fail_panels(page, failure)
    page.goto(f"{paged.url}{THING}?tab=usage")
    mark(page)
    if control == "Next":
        pager_link(page, "Next page").click()
    else:
        go_to(page, "2")
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=2")
    expect_usage_page(page, 2)
    assert not marked(page)


@pytest.mark.parametrize("failure", ["status", "network"])
def test_usage_back_failure_reloads(page: Page, paged: LiveServer, failure: str) -> None:
    """Check that a Usage page whose panel can't be fetched on Back is loaded instead."""
    page.goto(f"{paged.url}{THING}?tab=usage")
    mark(page)
    pager_link(page, "Next page").click()
    expect_usage_page(page, 2)
    fail_panels(page, failure)
    with page.expect_event("load"):
        page.go_back()
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage")
    expect_usage_page(page, 1)
    assert not marked(page)


def test_usage_back_to_foreign_panel_reloads(page: Page, paged: LiveServer) -> None:
    """Check that Back to an entry whose recorded panel is on another site reloads the page rather than fetch it.

    Not left to htmx's `selfRequestsOnly` and the policy, which would refuse it, the panel unchanged (#118, C10).
    """
    page.goto(f"{paged.url}{THING}?tab=usage")
    page.evaluate("history.replaceState({ browlPanel: 'http://attacker.test/?panel=1' }, '')")
    mark(page)
    pager_link(page, "Next page").click()
    expect_usage_page(page, 2)
    requests: list[str] = []
    page.on("request", lambda request: requests.append(request.url))
    with page.expect_event("load"):
        page.go_back()
    assert not marked(page)
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage")
    expect_usage_page(page, 1)
    assert not [url for url in requests if "attacker" in url]


def test_hash_entity_usage_pages(page: Page, paged: LiveServer) -> None:
    """Check that a hash entity's Usage pages come from the hash route, their URLs keeping the fragment.

    Next, the form, Back and Forward each fetch their panel there (#118, S5).
    """
    page.goto(f"{paged.url}{VOCAB}?tab=usage#Gamma")
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    mark(page)
    hash_panel = {"path": [VOCAB], "fragment": ["Gamma"], "tab": ["usage"], "panel": ["1"]}
    steps: list[tuple[Callable[[], object], str, int]] = [
        (lambda: pager_link(page, "Next page").click(), "?tab=usage&page=2", 2),
        (lambda: go_to(page, "4"), "?tab=usage&page=4", 4),
        (page.go_back, "?tab=usage&page=2", 2),
        (page.go_back, "?tab=usage", 1),
        (page.go_forward, "?tab=usage&page=2", 2),
    ]
    for step, query, number in steps:
        with page.expect_request(PANEL) as request:
            step()
        assert HASH_ROUTE.search(request.value.url)
        assert query_of(request.value.url) == {**hash_panel, **({"page": [str(number)]} if number > 1 else {})}
        expect(page).to_have_url(f"{paged.url}{VOCAB}{query}#Gamma")
        expect_usage_page(page, number)
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")
    assert marked(page)


def test_usage_back_over_fragment_change(page: Page, paged: LiveServer) -> None:
    """Check that Back to a Usage page from another fragment's page is left to the hash-IRI script.

    The script's request comes after any the paging made, so they'd be recorded first.
    """
    page.goto(f"{paged.url}/example.org/onto?tab=usage#Alpha")
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Alpha")
    pager_link(page, "Next page").click()
    expect_usage_page(page, 2)
    page.evaluate("location.hash = 'Beta'")
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Beta")
    mark(page)
    requests = record_panels(page)
    with page.expect_request(HASH_ROUTE):
        page.go_back()
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Alpha")
    expect(page).to_have_url(f"{paged.url}/example.org/onto?tab=usage&page=2#Alpha")
    expect_usage_page(page, 2)
    assert requests == []
    assert marked(page)


def test_link_to_url_shown_keeps_page(page: Page, paged: LiveServer) -> None:
    """Check that a click on a link to the URL shown keeps the page, and the panel its entry records (#118, C2).

    Such as a hash entity's link to itself. Chromium handles it as a fragment navigation that replaces the entry,
    dropping its state, and fires popstate before the click returns.
    """
    page.goto(f"{paged.url}/example.org/onto?tab=usage#Alpha")
    expect(page.locator("main h1")).to_have_text(f"{EX}/onto#Alpha")
    pager_link(page, "Next page").click()
    expect_usage_page(page, 2)
    mark(page)
    navigations = page.evaluate("""() => {
      const types = [];
      navigation.addEventListener("navigate", (event) => types.push(event.navigationType));
      const link = Object.assign(document.createElement("a"), { href: location.href });
      document.body.append(link);
      link.click();
      return types;
    }""")
    assert "reload" not in navigations
    assert marked(page)
    page.go_back()
    expect_usage_page(page, 1)
    with page.expect_request(PANEL) as request:
        page.go_forward()
    assert query_of(request.value.url)["page"] == ["2"]
    expect_usage_page(page, 2)
    assert marked(page)


@NO_JS
def test_usage_pager_without_javascript(page: Page, paged: LiveServer) -> None:
    """Check that, without JavaScript, Previous, Next and the form load their pages, the form's without `panel`."""
    page.goto(f"{paged.url}{THING}?tab=usage")
    pager_link(page, "Next page").click()
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=2")
    go_to(page, "4")
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=4")
    expect_usage_page(page, 4)
    pager_link(page, "Previous page").click()
    expect(page).to_have_url(f"{paged.url}{THING}?tab=usage&page=3")
    expect_usage_page(page, 3)


# The tree pages (P-18, U-7, U-17, DESIGN.md §2.13)

TREE_FRAGMENT = re.compile(r"/_browl/tree/classes\?node=")


def open_query(*names: str) -> str:
    """Return the query that opens these nodes of a tree page, each named by its IRI."""
    return urllib.parse.urlencode([("open", f"{EX}/{name}") for name in names])


TOP_AND_BIG = open_query("Top", "Big")
"""The query that opens `Top` and its child `Big`, which has two and a half pages of children."""


def serve_trees(live_server: Callable[[FastAPI], OwnServer], deprecated: Sequence[str] = ()) -> OwnServer:
    """Return a live server with `tests.test_trees`' hierarchies loaded, with these IRIs deprecated."""
    return serve_stage(live_server, tree_stage(deprecated))


@pytest.fixture(scope="session")
def trees(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_trees`' live server, shared."""
    return shared_server(serve_trees)


def remember(page: Page, settings: Mapping[str, object]) -> None:
    """Have the page's next loads start with these settings in `localStorage`, as if a past visit had stored them."""
    values = {key: str(value).lower() for key, value in settings.items()}  # a bool as a script stores it
    page.add_init_script(f"Object.entries({json.dumps(values)}).forEach((each) => localStorage.setItem(...each));")


def remembered(page: Page, key: str) -> str | None:
    """Return a setting kept in `localStorage`, or None."""
    found: str | None = page.evaluate("(key) => localStorage.getItem(key)", key)
    return found


def drawn(page: Page) -> None:
    """Wait two frames, so that what a scroll or resize set off has run, and is drawn."""
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")


def tree_item(within: Page | Locator, name: str) -> Locator:
    """Return the tree item with this name, in a page or a part of one."""
    return within.get_by_role("treeitem", name=name, exact=True)


def tree_row(item: Locator) -> Locator:
    """Return the row that contains a tree item: its parent element.

    Prefer this to `locator(".tree-row", has=item)`, which is about ten times slower in a deep tree: it searches inside
    every row or `li`, including all their nested nodes.
    """
    return item.locator("xpath=..")


def tree_item_ids(within: Page | Locator, names: Sequence[str]) -> list[str]:
    """Return the element id of the tree item with each of these names, the last if several have it."""
    ids = [tree_item(within, name).last.get_attribute("id") for name in names]
    assert all(ids), names
    return [each for each in ids if each]


class TreeRow(TypedDict):
    """Where an open node's row and its parts are drawn (`TREE_ROWS`), in CSS pixels in the window.

    Attributes:
        top: The row's top.
        height: The row's height.
        item: The left of its tree item, the link with its name.
        toggle: The middle of its toggle, from left to right.
        chevron: The left of its toggle's chevron.
        last: Whether the node is its parent's last child.
    """

    top: float
    height: float
    item: float
    toggle: float
    chevron: float
    last: bool


TREE_ROWS = """(ids) => ids.map((id) => {
    const item = document.getElementById(id);
    const row = item.parentElement;
    const {top, height} = row.getBoundingClientRect();
    const toggle = row.querySelector(".tree-toggle");
    const at = toggle.getBoundingClientRect();
    return {
        top,
        height,
        item: item.getBoundingClientRect().left,
        toggle: at.left + at.width / 2,
        chevron: toggle.querySelector("path").getBoundingClientRect().left,
        last: row.parentElement.matches(":last-child"),
    };
})"""
"""Return a `TreeRow` for each of some open nodes, given their tree items' ids."""


def tree_rows(page: Page, ids: Sequence[str]) -> list[TreeRow]:
    """Return where the rows of these open nodes are drawn, given their tree items' ids.

    All are read in one call, as finding each row by its item's role is slow in a deep tree.
    """
    rows: list[TreeRow] = page.evaluate(TREE_ROWS, ids)
    return rows


def tree_toggle(page: Page, name: str) -> Locator:
    """Return the toggle of the tree item with this name, the last if several have it."""
    return tree_row(tree_item(page, name).last).locator(":scope > .tree-toggle")


def record_fragments(page: Page) -> list[str]:
    """Return a list that collects the URLs of the page's requests for nodes' children, in order."""
    requests: list[str] = []
    page.on("request", lambda request: requests.append(request.url) if TREE_FRAGMENT.search(request.url) else None)
    return requests


def test_tree_opens_in_place(page: Page, trees: LiveServer) -> None:
    """Check that a toggle fetches its node's children once, and then opens and closes them in place."""
    watch_policy(page)
    page.goto(f"{trees.url}/_browl/tree/classes")
    mark(page)
    requests = record_fragments(page)
    top = tree_item(page, "Top")
    expect(top).to_have_attribute("aria-expanded", "false")
    expect(tree_item(page, "Left")).to_have_count(0)
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    expect(top).to_have_attribute("aria-expanded", "true")
    assert query_of(requests[0]) == {"node": [f"{EX}/Top"], "at": ["t-1"]}
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_hidden()
    expect(top).to_have_attribute("aria-expanded", "false")
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    assert len(requests) == 1
    assert marked(page)
    assert violations(page) == []


@pytest.mark.parametrize(
    "path", ["/_browl/tree/classes", f"/_browl/tree/classes?open={urllib.parse.quote(EX + '/Top')}"]
)
def test_tree_toggle(page: Page, trees: LiveServer, path: str) -> None:
    """Check that a toggle's chevron and hidden name follow its node's state, and that only its box takes clicks.

    The chevron points right while the node is closed and down while it's open, and the name says what a click does
    (#160). A click a little left of the toggle's box, over the indent, doesn't toggle (#289): a root's, and a child's,
    beside its parent's line.
    """
    page.goto(f"{trees.url}{path}")
    name = "Big" if "open=" in path else "Top"
    requests = record_fragments(page)
    toggle = tree_toggle(page, name)
    chevron = toggle.locator("svg")
    expect(toggle).to_have_text(f"Open {name}")
    expect(chevron).to_have_css("rotate", "none")
    at = box(toggle)
    page.mouse.click(at["x"] - 4, at["y"] + at["height"] / 2)
    toggle.click()
    expect(tree_item(page, name)).to_have_attribute("aria-expanded", "true")
    assert len(requests) == 1  # the toggle's alone: a click beside it, before, would have sent one too
    expect(toggle).to_have_text(f"Close {name}")
    expect(chevron).to_have_css("rotate", "90deg")
    toggle.click()
    expect(tree_item(page, name)).to_have_attribute("aria-expanded", "false")
    expect(toggle).to_have_text(f"Open {name}")
    expect(chevron).to_have_css("rotate", "none")


def test_tree_toggle_hover(page: Page, trees: LiveServer) -> None:
    """Check that a toggle, an icon control, takes the accent on a tint of it when hovered (#289)."""
    page.goto(f"{trees.url}/_browl/tree/classes")
    toggle = tree_toggle(page, "Top")
    expect(toggle).not_to_have_css("color", token_color(page, "accent"))
    toggle.hover()
    expect(toggle).to_have_css("color", token_color(page, "accent"))
    expect(toggle).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")


@pytest.mark.parametrize(("motion", "duration"), [("no-preference", "0.15s"), ("reduce", "0s")])
def test_tree_toggle_motion(
    page: Page, trees: LiveServer, motion: Literal["no-preference", "reduce"], duration: str
) -> None:
    """Check that a chevron turns in a short rotation, and at once under reduced motion (#289)."""
    page.emulate_media(reduced_motion=motion)
    page.goto(f"{trees.url}/_browl/tree/classes")
    chevron = tree_toggle(page, "Top").locator("svg")
    expect(chevron).to_have_css("transition-duration", duration)


TREE_LINES = """(toggle) => {
    const li = toggle.closest("li");
    const row = li.querySelector(":scope > .tree-row").getBoundingClientRect();
    const at = toggle.getBoundingClientRect();
    const middle = at.left + at.width / 2;
    const chevron = toggle.querySelector("path").getBoundingClientRect();
    const first = getComputedStyle(li.querySelector(":scope > .tree-row"), "::after");
    const children = [...li.querySelector(':scope > [role="group"]').children].map((child) => {
        const item = child.getBoundingClientRect();
        const childRow = (child.querySelector(":scope > .tree-row") ?? child).getBoundingClientRect();
        const before = getComputedStyle(child, "::before");
        const after = getComputedStyle(child, "::after");
        const width = parseFloat(before.borderLeftWidth);
        const top = item.top + parseFloat(before.top);
        const tick = top + parseFloat(before.height) - width / 2;
        const glyph = child.querySelector(":scope > .tree-row > .tree-toggle path");
        const open = child.matches(':has(> [role="group"]:not([hidden]))');
        const meets = (glyph ?? child.querySelector('[role="treeitem"]')).getBoundingClientRect();
        return {
            x: item.left + parseFloat(before.left) + width / 2 - middle,
            top,
            tick: tick - (childRow.top + childRow.height / 2),
            gap: glyph && open ? null : meets.left - item.left - parseFloat(before.left) - parseFloat(before.width),
            centered: glyph && !open ? tick - (meets.top + meets.height / 2) : null,
            name: !glyph,
            end: after.content === "none" ? null : item.bottom - parseFloat(after.bottom),
        };
    });
    return {
        first: {
            style: first.borderLeftStyle,
            x: row.left + parseFloat(first.left) + parseFloat(first.borderLeftWidth) / 2 - middle,
            gap: row.top + parseFloat(first.top) - chevron.bottom,
            end: row.top + parseFloat(first.top) + parseFloat(first.height) - row.bottom,
        },
        bottom: row.bottom,
        rem: parseFloat(getComputedStyle(document.documentElement).fontSize),
        children,
    };
}"""
"""Return an open node's lines, measured from its toggle.

`first` is the line's first part, in the node's row: its border style, how far right of the toggle's middle its middle
is, how far below the chevron it starts, and how far below the row's foot it ends. `bottom` is the row's foot, and
`rem` the root's font size. For each
child: how far right of the toggle's middle its vertical's middle is, where the vertical starts, how far below the row's
middle its tick's middle is, how far left of what it meets (a closed chevron, or the name) the tick ends, or None into
an open chevron, how far below a closed chevron's middle the tick is, whether it meets a name, and where the vertical
goes on to past it, if it does."""


def check_lines(toggle: Locator) -> None:
    """Check that an open node's children hang from L-shaped lines (#290), down from the middle of its toggle.

    The line starts 0.1rem under the chevron, in the node's row, runs on past each child, and stops at the last's
    tick. Each tick is at its row's middle, and ends 0.1rem short of a closed chevron, at its middle, or 0.3rem short of
    a name, whose letter's side bearing adds the rest.
    """
    lines = toggle.evaluate(TREE_LINES)
    first, children, rem = lines["first"], lines["children"], lines["rem"]
    assert first["style"] == "solid"
    assert abs(first["x"]) < 0.5
    assert 0.07 * rem < first["gap"] < 0.13 * rem  # the stylesheet's 0.1rem
    assert abs(first["end"] - 1) < 0.5  # a pixel past its row, over the shadow below it
    assert children
    assert abs(children[0]["top"] - lines["bottom"]) < 0.5
    for line, after in itertools.pairwise(children):
        assert line["end"] is not None
        assert abs(line["end"] - after["top"]) < 0.5
    for line in children:
        assert abs(line["x"]) < 0.5
        assert abs(line["tick"]) < 0.5
        if line["gap"] is not None:
            assert (0.25 * rem < line["gap"] < 0.35 * rem) if line["name"] else (0.07 * rem < line["gap"] < 0.13 * rem)
        if line["centered"] is not None:
            assert abs(line["centered"]) < 0.5
    assert children[-1]["end"] is None


def row_covering(page: Page, x: float, y: float) -> str | None:
    """Return the text of the tree row drawn at a point, if any, its whitespace collapsed."""
    found: str | None = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y).closest('.tree-row')?.textContent", [x, y]
    )
    return None if found is None else " ".join(found.split())


def check_stuck_rows(page: Page, names: Sequence[str]) -> None:
    """Check that the rows of these open nodes, stuck from the top, are whole pixels high and meet exactly (#290).

    And that each covers the line of the last's children, which scrolls under it.
    """
    rows = tree_rows(page, tree_item_ids(page, names))
    assert all(row["height"] == round(row["height"]) for row in rows)
    for row, below in itertools.pairwise(rows):
        assert abs(below["top"] - (row["top"] + row["height"])) < 0.01
    for name, row in zip(names[:-1], rows, strict=False):
        covering = row_covering(page, rows[-1]["toggle"], row["top"] + row["height"] / 2)
        assert covering is not None
        assert name in covering


def test_tree_lines(page: Page, trees: LiveServer) -> None:
    """Check that an open node's children hang from L-shaped lines under the middle of its toggle (#290).

    On a tree page, as loaded, with a paging row last, after "Show the next 500", and when opened later; and in the
    hierarchy column, with a reference row. Stuck rows meet with no gap, and cover the lines of what scrolls under them.
    """
    page.emulate_media(reduced_motion="reduce")  # so a chevron opened is measured turned
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    for name in ("Top", "Big"):
        check_lines(tree_toggle(page, name))
    check_row_lines(page, ["Top", "Big"])
    page.mouse.wheel(0, 400)
    page.wait_for_function("() => window.scrollY >= 400")
    check_stuck_rows(page, ["Top", "Big"])
    check_row_lines(page, ["Top", "Big"])
    page.get_by_role("treeitem", name=re.compile(r"^Show the next 500")).click()
    expect(tree_item(page, kid(CHILD_PAGE))).to_be_focused()
    page.evaluate("window.scrollTo(0, 0)")  # so Big's row is above its first child, not stuck
    check_lines(tree_toggle(page, "Big"))
    page.goto(f"{trees.url}/_browl/tree/classes")
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    check_lines(tree_toggle(page, "Top"))
    for path in ("/Left", "/Bottom"):
        page.goto(f"{trees.url}{path}")
        toggles = hierarchy_column(page).locator('.tree-toggle:has(+ [aria-expanded="true"])').all()
        assert toggles
        for toggle in toggles:
            check_lines(toggle)
    expect(hierarchy_column(page).locator(".tree-reference")).to_have_count(1)


@pytest.mark.parametrize("root", ["12px", "20px"])
def test_tree_lines_scale(page: Page, trees: LiveServer, root: str) -> None:
    """Check that the tree lines still meet the chevrons, a gap short, with the browser's font size other than 16px.

    The chevron is sized in rem, as the offsets from it are, and centered on its row's first line, not the baseline.
    """
    page.emulate_media(reduced_motion="reduce")
    for path, scope in [(f"/_browl/tree/classes?{TOP_AND_BIG}", ".tree-page"), ("/Bottom", ".hierarchy-column")]:
        page.goto(f"{trees.url}{path}")
        page.add_style_tag(content=f":root {{ font-size: {root}; }}")
        toggles = page.locator(f'{scope} .tree-toggle:has(+ [aria-expanded="true"])').all()
        assert toggles
        for toggle in toggles:
            check_lines(toggle)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_tree_line_color(page: Page, trees: LiveServer, scheme: ColorScheme) -> None:
    """Check that the tree lines are faint on a card, 1.6 to 1.9:1, in each theme (#290)."""
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    line = tree_toggle(page, "Big").evaluate("""(toggle) => getComputedStyle(toggle.closest("li"), "::before")
        .borderLeftColor""")
    surface = token_color(page, "surface")
    assert 1.5 < contrast(painted(page, surface, line), painted(page, surface)) < 2


def painted(page: Page, *colors: str) -> str:
    """Return the color that these CSS colors, painted one over another, give, as `#rrggbb`."""
    channels = page.evaluate(
        """(colors) => { const context = document.createElement("canvas").getContext("2d");
        for (const color of colors) { context.fillStyle = color; context.fillRect(0, 0, 1, 1); }
        return [...context.getImageData(0, 0, 1, 1).data.slice(0, 3)]; }""",
        colors,
    )
    return "#" + "".join(f"{each:02x}" for each in channels)


def system_color(page: Page, name: str) -> str:
    """Return a CSS system color, such as `GrayText`, as the browser computes it."""
    result: str = page.evaluate(
        """(name) => { const probe = document.createElement('span'); probe.style.color = name;
        document.body.append(probe); const value = getComputedStyle(probe).color; probe.remove(); return value; }""",
        name,
    )
    return result


@pytest.mark.not_in("webkit", reason="Playwright's WebKit doesn't emulate forced colors")
def test_tree_lines_in_forced_colors(page: Page, trees: LiveServer) -> None:
    """Check that in forced-colors mode the tree lines are whole, in `GrayText`, and stuck rows still cover (#290).

    Forced colors give backgrounds the system's colors, so the stuck rows' surfaces are `Canvas`, and the lines they
    draw `GrayText`. The page's entity, and references to it, are marked in the system's colors.
    """
    page.emulate_media(forced_colors="active", reduced_motion="reduce")
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    gray, canvas = system_color(page, "GrayText"), system_color(page, "Canvas")
    for name in ("Top", "Big"):
        toggle = tree_toggle(page, name)
        check_lines(toggle)
        colors = toggle.evaluate("""(toggle) => {
            const li = toggle.closest("li");
            return [getComputedStyle(li.querySelector(":scope > .tree-row"), "::after").borderLeftColor,
                getComputedStyle(li.querySelector(':scope > [role="group"] > li'), "::before").borderLeftColor];
        }""")
        assert colors == [gray, gray]
    page.mouse.wheel(0, 400)
    page.wait_for_function("() => window.scrollY >= 400")
    check_stuck_rows(page, ["Top", "Big"])
    for name in ("Top", "Big"):
        row = tree_row(tree_item(page, name)).evaluate(STUCK_ROW_SURFACE)
        assert row["color"] == canvas
    lines = tree_row(tree_item(page, "Big")).evaluate("""(row) => [
        getComputedStyle(row, "::before").borderLeftColor,
        getComputedStyle(row.querySelector(".tree-toggle"), "::before").borderLeftColor]""")
    assert lines == [gray, gray]
    page.goto(f"{trees.url}/Bottom")
    mark = system_color(page, "Mark")
    for selector in (".tree-current bdi", ".tree-current-reference bdi"):
        expect(hierarchy_column(page).locator(selector)).to_have_css("background-color", mark)


STUCK_ROW_SURFACE = """(row) => {
    const style = getComputedStyle(row);
    const li = row.parentElement;
    const before = getComputedStyle(li, "::before");
    const item = li.getBoundingClientRect();
    const line = before.content === "none" ? item.left : item.left + parseFloat(before.left);
    return {
        position: style.position,
        color: style.backgroundColor,
        reach: row.getBoundingClientRect().left - line,
        padding: parseFloat(style.paddingLeft),
        content: row.firstElementChild.getBoundingClientRect().left - item.left,
        root: !row.closest('[role="group"]'),
        lines: [getComputedStyle(row, "::before").content,
            getComputedStyle(row.querySelector(".tree-toggle"), "::before").content],
    };
}"""
"""Return a stuck tree row's surface: its position and background color, how far its surface's left is from where its
parent's line starts, its left padding, how far right of its item's left its content starts, whether it's a root's,
and what its own `::before` and its toggle's, which draw its parent's line beside it, compute as content."""


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize(
    ("path", "scope"),
    [("/Bottom", ".hierarchy-column"), (f"/_browl/tree/classes?{TOP_AND_BIG}", ".tree-page")],
    ids=["column", "tree-page"],
)
def test_stuck_tree_row_surface(page: Page, trees: LiveServer, scheme: ColorScheme, path: str, scope: str) -> None:
    """Check that a stuck tree row has a card's surface, reaching left to its parent's line (#290, #331).

    It covers the lines its item draws beside it, and draws its own; its content still starts at its item's left.
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}{path}")
    stuck = page.locator(f"{scope} {STUCK_ROW}")
    expect(stuck.first).to_be_visible()
    surface = token_color(page, "surface")
    rows = [each.evaluate(STUCK_ROW_SURFACE) for each in stuck.all()]
    for row in rows:
        assert (row["position"], row["color"]) == ("sticky", surface)
        assert abs(row["reach"]) < 0.5
        assert abs(row["content"]) < 0.5
        assert (row["padding"] == 0) == row["root"]
    roots = [row["lines"] for row in rows if row["root"]]
    assert roots
    assert all(lines == ["none", "none"] for lines in roots)  # a root has no tick
    assert len(roots) < len(rows)  # a row that isn't a root's


LINES_MARKED = ".tree { --tree-line-color: red !important; }"
"""The tree lines in red, so a screenshot shows where they're drawn."""

PNG_COLORS = """async ([png, places]) => {
    const bytes = Uint8Array.from(atob(png), (each) => each.charCodeAt(0));
    const image = await createImageBitmap(new Blob([bytes], {type: "image/png"})); // no URL, which the CSP would block
    const canvas = document.createElement("canvas");
    canvas.width = image.width;
    canvas.height = image.height;
    const context = canvas.getContext("2d");
    context.drawImage(image, 0, 0);
    const colors = places.map(([left, top, right, bottom]) => {
        const data = context.getImageData(left, top, right - left, bottom - top).data;
        let red_pixels = 0;
        let darkest = null;
        let least = Infinity;
        for (let i = 0; i < data.length; i += 4) {
            const [r, g, b] = [data[i], data[i + 1], data[i + 2]];
            if (r > 150 && r - g > 60 && r - b > 60) {
                red_pixels++;
            }
            if (r + g + b < least) {
                least = r + g + b;
                darkest = [r, g, b];
            }
        }
        return {red_pixels, darkest};
    });
    return {width: image.width, height: image.height, colors};
}"""
"""JavaScript for `png_colors`: decode a PNG, given in base64, and find the colors in each rectangle (`PngColors`).

It counts the pixels in the page because sending them all to Python takes far longer than the screenshot."""


class PngColors(TypedDict):
    """What `PNG_COLORS` finds in one rectangle of a screenshot.

    Attributes:
        red_pixels: The number of pixels in the rectangle that are red, defined as having a red channel value that is
            over 150, and more than 60 above both the green and blue channel values. Channel values range from 0 to
            255.
        darkest: The color of the darkest pixel in the rectangle, as its `[red, green, blue]` channel values. The
            darkest pixel is the one whose three channel values have the lowest sum.
    """

    red_pixels: int
    darkest: list[int]


def png_colors(page: Page, png: bytes, places: Sequence[Sequence[float]]) -> tuple[list[int], list[PngColors]]:
    """Return a PNG's `[width, height]`, and what colors are in each of the given rectangles.

    Args:
        page: Any open page; the PNG is decoded in it.
        png: The PNG, such as a screenshot.
        places: The rectangles, each `[left, top, right, bottom]` in the PNG's own pixels.
    """
    found = page.evaluate(PNG_COLORS, [base64.b64encode(png).decode(), places])
    return [found["width"], found["height"]], found["colors"]


def red_in(page: Page, *places: Sequence[float]) -> list[int]:
    """Return how many red pixels a screenshot of the window has in each of these places (`png_colors`)."""
    _, colors = png_colors(page, page.screenshot(), places)
    return [each["red_pixels"] for each in colors]


def check_row_lines(page: Page, names: Sequence[str]) -> None:
    """Check that the rows of these open nodes, each its predecessor's child, draw their tick and their parent's line.

    Stuck or not, so they stick with the row (#331). In a screenshot, with the lines in red: each tick is at its row's
    middle, from just right of its parent's line to short of its chevron, and not into it; the line runs from the row's
    top to the tick, and on to its foot unless the node is its parent's last child. In the lines' own color, each pixel
    of them is drawn once: none is darker than a line's, as where two overlap.
    """
    ids = tree_item_ids(page, names)
    rem = page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)")
    places: list[dict[str, Any]] = []
    for name, (parent, row) in zip(names[1:], itertools.pairwise(tree_rows(page, ids)), strict=True):
        line = parent["toggle"]
        top = math.ceil(row["top"] + 1)
        middle = row["top"] + row["height"] / 2
        bottom = row["top"] + row["height"]
        chevron = row["chevron"]
        tick_end = chevron - 0.1 * rem
        # Each a pixel or two in from where a line ends and from either side of it, past its antialiased edges
        places.append(
            {
                "name": name,
                "last": row["last"],
                "tick": [math.ceil(line + 2), math.floor(middle - 1), math.floor(tick_end - 1), math.ceil(middle + 1)],
                "down": [math.floor(line - 1), top, math.ceil(line + 1), math.floor(middle - 2)],
                "on": [math.floor(line - 1), math.ceil(middle + 2), math.ceil(line + 1), math.floor(bottom - 1)],
                "into": [
                    math.ceil(tick_end + 1),
                    math.floor(middle - 1),
                    math.ceil(chevron + 2),
                    math.ceil(middle + 1),
                ],
                "all": [math.floor(line - 1), top, math.floor(tick_end - 1), math.floor(bottom - 1)],
            }
        )
    surface, color = tree_row(page.locator(f"[id='{ids[-1]}']")).evaluate(
        """(row) => [getComputedStyle(row).backgroundColor, getComputedStyle(row, "::before").borderLeftColor]"""
    )
    drawn = painted(page, surface, color)
    line_pixel = [int(drawn[i : i + 2], 16) for i in (1, 3, 5)]
    _, colors = png_colors(page, page.screenshot(), [place["all"] for place in places])
    for place, found in zip(places, colors, strict=True):
        assert all(abs(a - b) <= 2 for a, b in zip(found["darkest"], line_pixel, strict=True)), place["name"]
    style = page.add_style_tag(content=LINES_MARKED)
    png = page.screenshot()
    style.evaluate("(tag) => tag.remove()")
    parts = ("tick", "down", "on", "into")
    for place in places:
        for left, top, right, bottom in (place[part] for part in parts):
            assert right > left
            assert bottom > top
    _, colors = png_colors(page, png, [place[part] for place in places for part in parts])
    for place, found_parts in zip(places, itertools.batched(colors, len(parts)), strict=True):
        red = {part: found["red_pixels"] for part, found in zip(parts, found_parts, strict=True)}
        tick, down, on = place["tick"], place["down"], place["on"]
        assert red["tick"] >= tick[2] - tick[0], place["name"]  # one each column it spans
        assert red["down"] >= down[3] - down[1], place["name"]  # one each row
        assert red["on"] == 0 if place["last"] else red["on"] >= on[3] - on[1], place["name"]
        assert red["into"] == 0, place["name"]


def test_tree_keyboard(page: Page, trees: LiveServer) -> None:
    """Check the WAI-ARIA tree pattern's keys: up, down, Home and End move; right opens, then enters; left leaves.

    Only one item is in the Tab sequence, and the toggles are in none.
    """
    page.goto(f"{trees.url}/_browl/tree/classes")
    page.locator("#tree-bars-descendants").focus()  # the last stop before the tree
    page.keyboard.press("Tab")
    expect(tree_item(page, "Free")).to_be_focused()
    requests = record_fragments(page)
    steps = [
        ("ArrowDown", "Top"),
        ("ArrowRight", "Top"),  # opens it, fetching its children
        ("ArrowRight", "Big"),
        ("ArrowDown", "Left"),
        ("End", "Right"),
        ("ArrowLeft", "Top"),
        ("Home", "Free"),
        ("ArrowUp", "Free"),
        ("ArrowLeft", "Free"),  # a root: nowhere to go
        ("ArrowDown", "Top"),
        ("ArrowLeft", "Top"),  # closes it
        ("End", "Top"),
    ]
    for key, name in steps:
        page.keyboard.press(key)
        expect(tree_item(page, name)).to_be_focused()
        if (key, name) == ("ArrowRight", "Top"):
            expect(tree_item(page, "Top")).to_have_attribute("aria-expanded", "true")
    assert len(requests) == 1
    expect(tree_item(page, "Top")).to_have_attribute("aria-expanded", "false")
    expect(page.locator('[role="tree"] [tabindex="0"]')).to_have_count(1)
    expect(tree_item(page, "Top")).to_have_attribute("tabindex", "0")
    expect(page.locator(".tree-toggle").first).to_have_attribute("tabindex", "-1")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Tab")
    expect(tree_item(page, "Top")).to_be_focused()  # back on the roving item
    page.keyboard.press("Enter")
    expect(page).to_have_url(f"{trees.url}/Top")


def test_tree_keyboard_edges(page: Page, trees: LiveServer) -> None:
    """Check the keys at the tree's edges and across open nodes; with a modifier key they're left to the browser."""
    page.goto(
        f"{trees.url}/_browl/tree/classes?{open_query('Top', 'Left')}"
    )  # Free, Top, Big, Left, Alias, Bottom, Right
    tree_item(page, "Free").focus()
    steps = [
        ("ArrowRight", "Free"),  # a leaf: nothing to open
        ("End", "Right"),
        ("ArrowDown", "Right"),  # the last item
        ("ArrowUp", "Bottom"),  # the last item shown in the open node before it
        ("ArrowDown", "Right"),
        ("Shift+ArrowUp", "Right"),
        ("Control+Home", "Right"),
        ("Alt+ArrowUp", "Right"),
    ]
    for key, name in steps:
        page.keyboard.press(key)
        expect(tree_item(page, name)).to_be_focused()
    expect(tree_item(page, "Right")).to_have_attribute("aria-expanded", "false")


def test_tree_keys_after_toggle_click(page: Page, trees: LiveServer) -> None:
    """Check that the keys work after a click on a toggle: the focus goes to its item, not the toggle (S5)."""
    page.goto(f"{trees.url}/_browl/tree/classes")
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    expect(tree_item(page, "Top")).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(tree_item(page, "Big")).to_be_focused()
    expect(page.locator('[role="tree"] [tabindex="0"]')).to_have_count(1)


def test_tree_close_moves_roving_item(page: Page, trees: LiveServer) -> None:
    """Check that closing a node that holds the item in the Tab sequence moves that to the node."""
    page.goto(f"{trees.url}/_browl/tree/classes?open={urllib.parse.quote(EX + '/Top')}")
    tree_item(page, "Left").focus()
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_hidden()
    expect(tree_item(page, "Top")).to_have_attribute("tabindex", "0")
    expect(page.locator('[role="tree"] [tabindex="0"]')).to_have_count(1)
    page.locator("#tree-bars-descendants").focus()  # the last stop before the tree
    page.keyboard.press("Tab")
    expect(tree_item(page, "Top")).to_be_focused()


@NO_JS
def test_tree_without_javascript(page: Page, trees: LiveServer) -> None:
    """Check that, without JavaScript, a toggle loads the page with its node open or closed (U-17)."""
    page.goto(f"{trees.url}/_browl/tree/classes")
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    assert query_of(page.url) == {"open": [f"{EX}/Top"]}
    assert urllib.parse.urlsplit(page.url).fragment == "t-1"
    tree_toggle(page, "Right").click()
    expect(tree_item(page, "Bottom")).to_be_visible()
    assert query_of(page.url) == {"open": [f"{EX}/Top", f"{EX}/Right"]}
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_have_count(0)
    assert query_of(page.url) == {"open": [f"{EX}/Top", f"{EX}/Right"], "closed": [f"{EX}/Top"]}
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    assert query_of(page.url) == {"open": [f"{EX}/Top"]}  # Right, open only inside Top, was closed too


def test_tree_show_more_in_place(page: Page, trees: LiveServer) -> None:
    """Check that "Show more" adds the next page of children in place, the focus moving to its first."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    mark(page)
    more = page.get_by_role("treeitem", name="Show the next 500")
    with page.expect_request(TREE_FRAGMENT):
        more.click()
    expect(tree_item(page, "Kid 0500")).to_be_focused()
    expect(tree_item(page, "Kid 0500")).to_have_attribute("tabindex", "0")
    expect(page.get_by_role("treeitem", name="Show the remaining 250")).to_be_visible()
    expect(page.locator('[role="tree"] [tabindex="0"]')).to_have_count(1)
    page.keyboard.press("ArrowUp")
    expect(tree_item(page, "Kid 0499")).to_be_focused()
    assert marked(page)


def test_tree_show_more_twice_in_place(page: Page, trees: LiveServer) -> None:
    """Check that a page of children added in place has its own "Show more", which adds the page after it in place."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    mark(page)
    requests = record_fragments(page)
    page.get_by_role("treeitem", name="Show the next 500").click()
    more = page.get_by_role("treeitem", name="Show the remaining 250")
    expect(more).to_be_visible()
    more.click()
    expect(tree_item(page, "Kid 1249")).to_be_visible()
    expect(tree_item(page, "Kid 1000")).to_be_focused()
    expect(page.locator(".tree-paging")).to_have_count(0)
    assert [query_of(url)["offset"] for url in requests] == [["500"], ["1000"]]
    assert marked(page)


def test_tree_show_more_by_keyboard(page: Page, trees: LiveServer) -> None:
    """Check that the keys reach "Show more", and Enter on it adds the next page in place."""
    url = f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}"
    page.goto(url)
    tree_item(page, "Kid 0499").focus()
    page.keyboard.press("ArrowDown")
    more = page.get_by_role("treeitem", name="Show the next 500")
    expect(more).to_be_focused()
    with page.expect_request(TREE_FRAGMENT):
        page.keyboard.press("Enter")
    expect(tree_item(page, "Kid 0500")).to_be_focused()
    expect(page).to_have_url(url)


def test_tree_roots_show_more_in_place(page: Page, trees: LiveServer) -> None:
    """Check that the roots' "Show more" adds their next page in place too, the focus moving to its first."""
    path = f"{trees.url}/_browl/tree/annotation-properties"
    page.goto(path)
    mark(page)
    with page.expect_request(re.compile(r"/annotation-properties\?at=t&offset=500$")):
        page.get_by_role("treeitem", name="Show the remaining 20").click()
    expect(tree_item(page, "note 500")).to_be_focused()
    expect(tree_item(page, "note 519")).to_be_visible()
    expect(page.locator(".tree-paging")).to_have_count(0)
    page.keyboard.press("ArrowUp")
    expect(tree_item(page, "note 499")).to_be_focused()
    expect(page).to_have_url(path)
    assert marked(page)


@pytest.mark.parametrize("failure", ["status", "network"])
def test_tree_show_more_failure_loads_page(page: Page, trees: LiveServer, failure: str) -> None:
    """Check that a page of children that can't be fetched loads the tree page showing it instead."""
    if failure == "status":
        page.route(TREE_FRAGMENT, lambda route: route.fulfill(status=503, content_type="text/html", body="<p>No</p>"))
    else:
        page.route(TREE_FRAGMENT, lambda route: route.abort())
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.get_by_role("treeitem", name="Show the next 500").click()
    expect(page.get_by_role("treeitem", name="Show the first 500")).to_be_visible()
    assert query_of(page.url) == {"open": [f"{EX}/Top", f"{EX}/Big"], "place": ["t-1-0-500"]}


@NO_JS
def test_tree_show_more_without_javascript(page: Page, trees: LiveServer) -> None:
    """Check that, without JavaScript, "Show more" loads the page with the next page of children, and a link back."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.get_by_role("treeitem", name="Show the next 500").click()
    expect(tree_item(page, "Kid 0500")).to_be_visible()
    expect(tree_item(page, "Kid 0499")).to_have_count(0)
    page.get_by_role("treeitem", name="Show the first 500").click()
    expect(tree_item(page, "Kid 0499")).to_be_visible()


@pytest.mark.parametrize("failure", ["status", "network"])
def test_tree_fragment_failure_loads_page(page: Page, trees: LiveServer, failure: str) -> None:
    """Check that a node whose children can't be fetched loads the page with it open instead."""
    if failure == "status":
        page.route(TREE_FRAGMENT, lambda route: route.fulfill(status=503, content_type="text/html", body="<p>No</p>"))
    else:
        page.route(TREE_FRAGMENT, lambda route: route.abort())
    page.goto(f"{trees.url}/_browl/tree/classes")
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    assert query_of(page.url) == {"open": [f"{EX}/Top"]}


def form_inputs(page: Page) -> dict[str, list[str]]:
    """Return the parameters a tree page's form names, which its buttons send without htmx, as `query_of` does."""
    pairs = page.locator(".tree-page > form").evaluate("(form) => [...new FormData(form)]")
    return query_of(f"?{urllib.parse.urlencode([tuple(pair) for pair in pairs])}")


def test_tree_form_follows_page(page: Page, trees: LiveServer) -> None:
    """Check that a tree page's form names what the address does as nodes open and close, and toggles what they do."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    for name, sends, opens in [
        ("Right", "closed", ["Top", "Big", "Right"]),
        ("Left", "closed", ["Top", "Big", "Left", "Right"]),
        ("Big", "open", ["Top", "Left", "Right"]),
        ("Top", "open", []),
    ]:
        toggle = tree_toggle(page, name)
        toggle.click()
        expect(toggle).to_have_attribute("name", sends)
        expect(toggle).to_have_attribute("value", f"{EX}/{name}")
        expect_open_in_address(page, opens)
        assert form_inputs(page) == query_of(page.url)


PROPERTY_TREE = "/_browl/tree/object-properties"
"""The tree of object properties `p` > `q`, whose only root, `p`, is open by default (P-68)."""


def test_sole_root_toggled_in_place(page: Page, trees: LiveServer) -> None:
    """Check that the lone root, closed by the URL, opens in place, and its toggle's `closed=` isn't in the form.

    There it would win over the toggle's `open=`.
    """
    page.goto(f"{trees.url}{PROPERTY_TREE}?{urllib.parse.urlencode([('closed', f'{EX}/p')])}")
    root, toggle = tree_item(page, f"{EX}/p"), tree_toggle(page, f"{EX}/p")
    expect(root).to_have_attribute("aria-expanded", "false")
    for is_open, sends in (("true", "closed"), ("false", "open")):
        toggle.click()
        expect(root).to_have_attribute("aria-expanded", is_open)
        expect(toggle).to_have_attribute("name", sends)
        assert form_inputs(page) == {}


@NO_JS
def test_sole_root_without_javascript(page: Page, trees: LiveServer) -> None:
    """Check that, without JavaScript, the lone root's toggle closes it by `closed=`, and opens it again."""
    page.goto(f"{trees.url}{PROPERTY_TREE}")
    expect(tree_item(page, f"{EX}/q")).to_be_visible()
    tree_toggle(page, f"{EX}/p").click()
    expect(tree_item(page, f"{EX}/q")).to_be_hidden()
    assert query_of(page.url) == {"closed": [f"{EX}/p"]}
    tree_toggle(page, f"{EX}/p").click()
    expect(tree_item(page, f"{EX}/q")).to_be_visible()
    assert query_of(page.url) == {"open": [f"{EX}/p"]}


def test_tree_modifier_click(page: Page, trees: LiveServer) -> None:
    """Check that a toggle, or "Show the next 500", clicked with a modifier key still works in place, being a button."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    mark(page)
    tree_toggle(page, "Left").click(modifiers=["Shift"])
    expect(tree_item(page, "Left")).to_have_attribute("aria-expanded", "true")
    page.get_by_role("treeitem", name="Show the next 500").click(modifiers=["Shift"])
    expect(tree_item(page, "Kid 0500")).to_be_visible()
    assert marked(page)
    assert len(page.context.pages) == 1


# The hierarchy column (P-38, U-45, DESIGN.md §2.9 "Hierarchy column")

TALL_ROOTS = 30
"""How many roots `deep`'s `e` is also under, each drawing a reference to it, so its column outgrows the window."""

DEEP = 30
"""How many classes `deep` chains, so the last one's column leaves levels out (`MAX_COLUMN_DEPTH`)."""

DEEP_KIDS = 60
"""How many children the last of `deep`'s chain has, so its column scrolls."""

HIERARCHY_KEY = "browl.hierarchyShown"
"""Where `static/entity-page.js` remembers the "Hierarchy" toggle."""

WIDTH_KEY = "browl.hierarchyWidth"
"""Where `static/entity-page.js` remembers the column's width."""


def hierarchy_toggle(page: Page) -> Locator:
    """Return the entity page's "Hierarchy" toggle."""
    return page.get_by_role("checkbox", name="Hierarchy")


def fold_control(page: Page) -> Locator:
    """Return the control, on the hierarchy column's left, that folds and unfolds it: the toggle's label."""
    return page.locator(".hierarchy-fold")


def hierarchy_column(page: Page) -> Locator:
    """Return the entity page's hierarchy column."""
    return page.get_by_role("navigation", name="Hierarchy")


def column_scroller(page: Page) -> Locator:
    """Return the box that scrolls the hierarchy column's first tree."""
    return hierarchy_column(page).locator(".hierarchy-scroller").first


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_deprecated_reference_marked(
    page: Page, live_server: Callable[[FastAPI], OwnServer], scheme: ColorScheme
) -> None:
    """Check that a reference to a deprecated entity in its column has its struck-through name marked, not its note."""
    server = serve_trees(live_server, deprecated=[f"{EX}/Bottom"])
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{server.url}/Bottom")
    reference = hierarchy_column(page).locator(".tree-current-reference")
    expect(reference.locator("s bdi")).to_have_css("background-color", token_color(page, "mark-bg"))
    expect(reference.locator("small")).to_have_css("background-color", "rgba(0, 0, 0, 0)")


@pytest.mark.parametrize("size", [WIDE, MEDIUM], ids=["wide", "medium"])
def test_column_beside_panels(page: Page, trees: LiveServer, size: ViewportSize) -> None:
    """Check that the column is on the left of the tabs and the panel, and that folding it gives them its room.

    Its fold control is on its far left, and stays there once it's folded. The panels keep their layout, side by side
    or stacked, and the page itself doesn't scroll.
    """
    watch_policy(page)
    page.set_viewport_size(size)
    page.goto(f"{trees.url}/Bottom")
    column, tab_bar, tab_panel = hierarchy_column(page), page.locator(".tab-bar"), page.get_by_role("tabpanel")
    expect(column).to_be_visible()
    shown_column, shown_tabs, shown_panel = box(column), box(tab_bar), box(tab_panel)
    fold = box(fold_control(page))
    assert fold["x"] + fold["width"] <= shown_column["x"]
    assert shown_column["x"] + shown_column["width"] <= shown_panel["x"]
    assert abs(shown_column["y"] - shown_tabs["y"]) < 2  # it starts level with the tabs, below the header
    assert shown_tabs["x"] == shown_panel["x"]
    annotations, axioms = panels(page)
    if size == WIDE:
        assert annotations["y"] == axioms["y"] and annotations["x"] + annotations["width"] < axioms["x"]
    else:
        assert annotations["x"] == axioms["x"] and annotations["y"] + annotations["height"] < axioms["y"]
    assert not page_scrolls(page)
    fold_control(page).click()
    expect(column).to_be_hidden()
    expect(fold_control(page)).to_contain_text("Hierarchy")
    assert box(fold_control(page))["x"] == fold["x"]
    assert box(tab_panel)["x"] < shown_column["x"] + shown_column["width"]
    assert box(tab_panel)["width"] > shown_panel["width"]
    fold_control(page).click()
    expect(column).to_be_visible()
    assert violations(page) == []


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["beside", "above"])
def test_iri_box_over_column(page: Page, trees: LiveServer, size: ViewportSize) -> None:
    """Check that the opened IRI box is drawn over the hierarchy column, whose sticky heading it overlaps."""
    page.set_viewport_size(size)
    page.goto(f"{trees.url}/Bottom")
    page.locator(".entity-iri summary").click()
    details = page.locator(".entity-iri dl")
    details.evaluate("(each) => each.insertAdjacentHTML('beforeend', '<dt>more</dt><dd>line</dd>'.repeat(20))")
    heading = box(hierarchy_column(page).locator("h2").first)
    shown = box(details)
    assert shown["x"] < heading["x"] + heading["width"] and heading["x"] < shown["x"] + shown["width"]
    assert shown["y"] < heading["y"] and heading["y"] + heading["height"] < shown["y"] + shown["height"]
    assert covered_by(details) == []


@pytest.mark.parametrize("size", [NARROW, WIDE], ids=["narrow", "toggled"])
def test_column_above_in_one_page_view(page: Page, trees: LiveServer, size: ViewportSize) -> None:
    """Check that the one-page view puts the column above the tabs, and the "Hierarchy" toggle hides it.

    The view is a narrow window's, or a wide one's with "Scroll as one page" checked.
    """
    page.set_viewport_size(size)
    page.goto(f"{trees.url}/Bottom")
    if size == WIDE:
        one_page_toggle(page).check()
    column = hierarchy_column(page)
    shown_column, header = box(column), box(page.locator(".entity-header"))
    assert header["y"] + header["height"] <= shown_column["y"]
    assert shown_column["y"] + shown_column["height"] <= box(page.locator(".tab-bar"))["y"]
    fold_control(page).click()
    expect(column).to_be_hidden()


@NO_JS
def test_column_toggle_without_javascript(page: Page, trees: LiveServer) -> None:
    """Check that, without JavaScript, the toggle still hides the column, though it isn't remembered."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    fold_control(page).click()
    expect(hierarchy_column(page)).to_be_hidden()
    page.goto(f"{trees.url}/Top")
    expect(hierarchy_column(page)).to_be_visible()


def test_column_toggle_remembered(page: Page, trees: LiveServer) -> None:
    """Check that hiding the column is remembered on other pages, apart from the "Scroll as one page" toggle."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    fold_control(page).click()
    assert remembered(page, HIERARCHY_KEY) == "false"
    page.goto(f"{trees.url}/Top")
    expect(hierarchy_toggle(page)).not_to_be_checked()
    expect(hierarchy_column(page)).to_be_hidden()
    expect(one_page_toggle(page)).not_to_be_checked()
    fold_control(page).click()
    page.reload()
    expect(hierarchy_column(page)).to_be_visible()


def test_column_tree(page: Page, trees: LiveServer) -> None:
    """Check that the column's tree opens and closes in place, fetches a child's children, and takes the keys.

    The keys start at the page's entity.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Left")
    mark(page)
    requests = record_fragments(page)
    column = hierarchy_column(page)
    left = column.get_by_role("treeitem", name="Left", exact=True)
    expect(left).to_have_attribute("aria-current", "page")
    column.get_by_role("link", name="Full tree").focus()
    page.keyboard.press("Tab")  # into the tree
    expect(left).to_be_focused()
    page.keyboard.press("ArrowDown")  # the Alias group, then Bottom
    page.keyboard.press("ArrowDown")
    bottom = column.get_by_role("treeitem", name="Bottom", exact=True)
    expect(bottom).to_be_focused()
    page.keyboard.press("ArrowRight")  # fetches its children
    expect(column.get_by_role("treeitem", name="Deep", exact=True)).to_be_visible()
    assert query_of(requests[0])["at"] == ["hc-0-0-1"]
    page.keyboard.press("ArrowLeft")  # closes it
    page.keyboard.press("ArrowLeft")
    expect(left).to_be_focused()
    page.keyboard.press("ArrowLeft")  # closes it in place
    expect(left).to_have_attribute("aria-expanded", "false")
    expect(bottom).to_be_hidden()
    assert len(requests) == 1
    assert marked(page)


def test_column_siblings_in_place(page: Page, trees: LiveServer) -> None:
    """Check that "Show its sibling" shows the first parent's children in place, the entity open, marked and focused."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    mark(page)
    column = hierarchy_column(page)
    siblings = column.get_by_role("treeitem", name="Show its sibling (1)")
    siblings.focus()
    page.keyboard.press("Enter")
    group = column.get_by_role("treeitem", name="Alias ≡ Alias2 ≡ Alias3 ≡ … (+1)", exact=True)
    expect(group).to_be_visible()
    bottom = column.get_by_role("treeitem", name="Bottom", exact=True).first
    expect(bottom).to_have_attribute("aria-current", "page")
    expect(bottom).to_have_attribute("aria-expanded", "true")
    expect(bottom).to_be_focused()
    expect(column.get_by_role("treeitem", name="Deep", exact=True)).to_be_visible()
    expect(siblings).to_have_count(0)
    assert marked(page)


def test_column_siblings_click_focus(page: Page, trees: LiveServer) -> None:
    """Check that a click on "Show its sibling" leaves the focus, and the one roving item, on the entity."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    column = hierarchy_column(page)
    column.get_by_role("treeitem", name="Show its sibling (1)").click()
    bottom = column.get_by_role("treeitem", name="Bottom", exact=True).first
    expect(bottom).to_be_focused()
    expect(column.locator('[role="tree"] [tabindex="0"]')).to_have_count(1)
    expect(bottom).to_have_attribute("tabindex", "0")
    page.keyboard.press("ArrowUp")
    expect(column.get_by_role("treeitem", name="Alias ≡ Alias2 ≡ Alias3 ≡ … (+1)", exact=True)).to_be_focused()


def test_column_siblings_toggle_name(page: Page, trees: LiveServer) -> None:
    """Check that a sibling shown by "Show its sibling", once opened, has a toggle named "Close …" (#160)."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    column = hierarchy_column(page)
    column.get_by_role("treeitem", name="Show its sibling (1)").click()
    toggle = tree_toggle(page, "Alias ≡ Alias2 ≡ Alias3 ≡ … (+1)")
    expect(toggle).to_have_text("Open Alias")
    toggle.click()
    expect(column.get_by_role("treeitem", name="Sub", exact=True)).to_be_visible()
    expect(toggle).to_have_text("Close Alias")


SIBLINGS = re.compile(r"[?&]siblings-of=")


@pytest.mark.parametrize("failure", ["status", "network"])
def test_column_siblings_failure_loads_page(page: Page, trees: LiveServer, failure: str) -> None:
    """Check that siblings that can't be fetched load the link's page instead: the parent's, whose column shows them."""
    if failure == "status":
        page.route(SIBLINGS, lambda route: route.fulfill(status=503, content_type="text/html", body="<p>No</p>"))
    else:
        page.route(SIBLINGS, lambda route: route.abort())
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    siblings = hierarchy_column(page).get_by_role("treeitem", name="Show its sibling (1)")
    href = siblings.get_attribute("href")
    siblings.click()
    expect(page).to_have_url(f"{trees.url}{href}")
    expect(hierarchy_column(page).locator('[aria-current="page"]')).to_have_text("Left")


def column_kids(page: Page) -> list[tuple[str, str]]:
    """Return the ids and names of `Big`'s children in the column, in order."""
    found = hierarchy_column(page).evaluate(
        """(column) => [...column.querySelectorAll("[role=treeitem]")]
            .filter((item) => item.textContent.startsWith("Kid"))
            .map((item) => [item.id, item.textContent])"""
    )
    return [(each, name) for each, name in found]


def test_column_previous_siblings_in_place(page: Page, trees: LiveServer) -> None:
    """Check that, among the entity's siblings, the link to the page before adds that page in place, before it.

    The focus goes to its last item, just above where the link was; the ids carry on, and none is repeated.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/kid1249")
    mark(page)
    column = hierarchy_column(page)
    column.get_by_role("treeitem", name="Show its siblings (1,249)").click()
    previous = column.get_by_role("treeitem", name="Show the previous 500")
    expect(previous).to_be_visible()
    ids = [each for each, _ in column_kids(page)]
    assert len(ids) == KIDS - 2 * CHILD_PAGE
    stem = ids[0].rsplit("-", 1)[0]
    with page.expect_request(re.compile(r"[?&]before=1000(&|$)")):
        previous.click()
    expect(column.get_by_role("treeitem", name="Show the first 500")).to_be_visible()
    expect(tree_item(page, kid(999))).to_be_focused()
    expect(tree_item(page, kid(999))).to_have_attribute("tabindex", "0")
    expect(column.locator('[role="tree"] [tabindex="0"]')).to_have_count(1)
    assert column_kids(page) == [(f"{stem}-{n}", kid(n)) for n in range(CHILD_PAGE, KIDS)]
    expect(previous).to_have_count(0)
    page.keyboard.press("ArrowDown")
    expect(tree_item(page, kid(1000))).to_be_focused()
    assert marked(page)


def handle(page: Page) -> Locator:
    """Return the handle that drags the hierarchy column's width."""
    return page.get_by_role("separator", name="Hierarchy's width")


HANDLE_VALUES = """() => {
    const width = document.getElementById("hierarchy-column").getBoundingClientRect().width;
    const high = Math.max(160, document.querySelector(".entity-page").clientWidth / 2);
    return [Math.round(Math.min(Math.max(width, 160), high)), 160, Math.round(high)];
}"""
"""The handle's value and bounds for the column's width: 10rem (160 px) to half the page, rounded as the script does."""


def expect_handle_values(page: Page) -> None:
    """Check that the handle's value is the column's width, and its bounds 10rem to half the page (P-55)."""
    now, low, high = page.evaluate(HANDLE_VALUES)
    expect(handle(page)).to_have_attribute("aria-valuenow", str(now))
    expect(handle(page)).to_have_attribute("aria-valuemin", str(low))
    expect(handle(page)).to_have_attribute("aria-valuemax", str(high))


def test_column_resized(page: Page, trees: LiveServer) -> None:
    """Check that dragging the handle widens the column, and the keys; it's remembered, and a double click resets it.

    The handle's value follows the drag, and the remembered width.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    column = hierarchy_column(page)
    before = box(column)["width"]
    drag(page, handle(page), 120)
    wider = box(column)["width"]
    assert abs(wider - (before + 120)) < 3
    expect_handle_values(page)
    expect(handle(page)).to_have_attribute("aria-valuenow", str(round(wider)))
    page.reload()
    assert abs(box(column)["width"] - wider) < 1
    expect_handle_values(page)
    expect(handle(page)).to_have_attribute("aria-valuenow", str(round(wider)))
    handle(page).focus()
    page.keyboard.press("ArrowLeft")
    assert abs(box(column)["width"] - (wider - 16)) < 1
    expect(handle(page)).to_have_attribute("aria-valuenow", str(round(wider - 16)))
    handle(page).dblclick()
    assert abs(box(column)["width"] - before) < 1
    drag(page, handle(page), 2000)  # at most half the page
    assert box(column)["width"] <= box(page.locator(".entity-page"))["width"] / 2 + 1


HANDLE_LINE = """el => {
    const style = getComputedStyle(el);
    const probe = document.body.appendChild(document.createElement("span"));
    probe.style.color = "var(--accent)";
    const accent = getComputedStyle(probe).color;
    probe.remove();
    return {image: style.backgroundImage, size: style.backgroundSize, accent: style.backgroundImage.includes(accent)};
}"""


def test_handle_highlighted(page: Page, trees: LiveServer) -> None:
    """Check that the handle's line thickens in the accent color under the pointer and with the keyboard's focus."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    plain = handle(page).evaluate(HANDLE_LINE)
    assert (plain["size"], plain["accent"]) == ("1px 100%", False)
    handle(page).hover()
    highlighted = handle(page).evaluate(HANDLE_LINE)
    assert (highlighted["size"], highlighted["accent"]) == ("3px 100%", True)
    page.mouse.move(0, 0)
    assert handle(page).evaluate(HANDLE_LINE) == plain
    handle(page).focus()
    assert handle(page).evaluate("el => el.matches(':focus-visible')")
    assert handle(page).evaluate(HANDLE_LINE) == highlighted


def column_width(page: Page) -> float:
    """Return the hierarchy column's width."""
    return box(hierarchy_column(page))["width"]


def test_column_width_kept_for_wider_window(page: Page, trees: LiveServer) -> None:
    """Check that a remembered width, too wide for a narrow window, comes back once the window is wide enough (C2)."""
    remember(page, {WIDTH_KEY: 300})
    page.set_viewport_size(NARROW)
    page.goto(f"{trees.url}/Bottom")
    expect(page.locator(".hierarchy-resize")).to_have_attribute("tabindex", "0")  # set up, though hidden
    page.set_viewport_size(WIDE)
    assert abs(column_width(page) - 300) < 1


@pytest.mark.parametrize("stored", ["abc", "-5", "0", "Infinity", "99999"])
def test_column_width_bad_stored(page: Page, trees: LiveServer, stored: str) -> None:
    """Check that a remembered width that isn't a positive number is ignored, and a huge one is cut to half the page."""
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    default = column_width(page)
    page.evaluate(f"localStorage.setItem('{WIDTH_KEY}', '{stored}')")
    page.reload()
    expect(hierarchy_column(page)).to_be_visible()
    if stored == "99999":
        assert abs(column_width(page) - box(page.locator(".entity-page"))["width"] / 2) < 20
        expect(handle(page)).to_have_attribute("aria-valuenow", handle(page).get_attribute("aria-valuemax") or "")
    else:
        assert column_width(page) == default
        expect(handle(page)).to_have_attribute("aria-valuenow", str(round(default)))
    assert errors == []


def test_column_width_value_by_default(page: Page, trees: LiveServer) -> None:
    """Check that the handle has a value, and its bounds, at the default width: on a first visit, and after a reset.

    A focusable separator is a control, which needs `aria-valuenow` (P-55).
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    default = column_width(page)
    expect(handle(page)).to_have_attribute("aria-valuenow", str(round(default)))
    expect(handle(page)).to_have_attribute("aria-valuemin", "160")
    high = int(handle(page).get_attribute("aria-valuemax") or 0)
    assert abs(high - box(page.locator(".entity-page"))["width"] / 2) < 20
    handle(page).focus()
    page.keyboard.press("ArrowRight")
    expect(handle(page)).to_have_attribute("aria-valuenow", str(round(default + 16)))
    handle(page).dblclick()
    assert abs(column_width(page) - default) < 1
    expect(handle(page)).to_have_attribute("aria-valuenow", str(round(default)))
    expect(handle(page)).to_have_attribute("aria-valuemin", "160")
    expect(handle(page)).to_have_attribute("aria-valuemax", str(high))
    assert remembered(page, WIDTH_KEY) is None


def test_column_width_value_after_unfold(page: Page, trees: LiveServer) -> None:
    """Check that the handle's value is the column's width once it unfolds, having been folded as the page loaded."""
    remember(page, {HIERARCHY_KEY: False})
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    expect(hierarchy_column(page)).to_be_hidden()
    fold_control(page).click()
    expect(hierarchy_column(page)).to_be_visible()
    assert round(column_width(page)) > 160  # the default width, not the least
    expect_handle_values(page)


def test_column_width_value_follows_window(page: Page, trees: LiveServer) -> None:
    """Check that the handle's value and bounds follow the window's width, from narrow to wide, and wider still."""
    page.set_viewport_size(NARROW)
    page.goto(f"{trees.url}/Bottom")
    hidden = page.locator(".hierarchy-resize")
    expect(hidden).to_have_attribute("tabindex", "0")  # set up, though hidden
    narrow_high = hidden.get_attribute("aria-valuemax")
    page.set_viewport_size(WIDE)
    expect(handle(page)).to_be_visible()
    expect(handle(page)).not_to_have_attribute("aria-valuemax", narrow_high or "")
    expect_handle_values(page)
    page.set_viewport_size({"width": 1600, "height": 800})
    expect_handle_values(page)


def test_column_shown_bad_stored(page: Page, trees: LiveServer) -> None:
    """Check that a remembered "Hierarchy" state other than "false" leaves the column shown, the default."""
    page.add_init_script(f"localStorage.setItem('{HIERARCHY_KEY}', 'garbage')")
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    expect(hierarchy_toggle(page)).to_be_checked()
    expect(hierarchy_column(page)).to_be_visible()


def test_column_resize_keys_bounded(page: Page, trees: LiveServer) -> None:
    """Check that the arrow keys change the width a step at a time, from 10rem to half the page, and no further."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    before = column_width(page)
    handle(page).focus()
    page.keyboard.press("ArrowRight")
    assert abs(column_width(page) - (before + 16)) < 1
    expect(handle(page)).to_have_attribute("aria-valuenow", str(round(before + 16)))
    expect(handle(page)).to_have_attribute("aria-valuemin", "160")
    high = int(handle(page).get_attribute("aria-valuemax") or 0)
    assert abs(high - box(page.locator(".entity-page"))["width"] / 2) < 20
    for _ in range(round((high - before) / 16) + 3):
        page.keyboard.press("ArrowRight")
    expect(handle(page)).to_have_attribute("aria-valuenow", str(high))
    assert column_width(page) <= high + 1
    for _ in range(round((high - 160) / 16) + 3):
        page.keyboard.press("ArrowLeft")
    expect(handle(page)).to_have_attribute("aria-valuenow", "160")
    assert abs(column_width(page) - 160) < 1
    assert remembered(page, WIDTH_KEY) == "160"


@pytest.mark.chromium_only(reason="touch events are sent through a CDP session")
@pytest.mark.browser_context_args(has_touch=True)
def test_column_drag_cancelled(page: Page, trees: LiveServer) -> None:
    """Check that a drag the browser cancels, here a touch's, ends (C3).

    The width it reached is kept and remembered, and the handle no longer follows the pointer.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    before = column_width(page)
    at = box(handle(page))
    x, y = at["x"] + at["width"] / 2, at["y"] + 50
    touch = page.context.new_cdp_session(page)
    touch.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    touch.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x + 60, "y": y}]})
    dragged = column_width(page)
    assert abs(dragged - (before + 60)) < 3
    touch.send("Input.dispatchTouchEvent", {"type": "touchCancel", "touchPoints": []})
    assert remembered(page, WIDTH_KEY) == str(round(dragged))
    page.mouse.move(x + 60, y)  # over the handle, which no longer follows
    page.mouse.move(x + 160, y, steps=40)
    assert abs(column_width(page) - dragged) < 1


@STORAGE_FAILS
def test_column_storage_fails(page: Page, trees: LiveServer, storage: str, script: str) -> None:
    """Check that the column's fold and handle work, without script errors, when `localStorage` fails."""
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.add_init_script(script)
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    one_page_toggle(page).uncheck()  # remembered as checked where storage is full
    before = column_width(page)
    handle(page).focus()
    page.keyboard.press("ArrowRight")
    assert abs(column_width(page) - (before + 16)) < 1
    drag(page, handle(page), 40)
    assert abs(column_width(page) - (before + 56)) < 3
    handle(page).dblclick()
    assert abs(column_width(page) - before) < 1
    fold_control(page).click()
    expect(hierarchy_column(page)).to_be_hidden()
    page.reload()  # not remembered
    one_page_toggle(page).uncheck()
    expect(hierarchy_column(page)).to_be_visible()
    assert abs(column_width(page) - before) < 1
    assert errors == []


def test_column_toggle_follows_changes(page: Page, trees: LiveServer) -> None:
    """Check that the "Hierarchy" toggle follows another tab's change, and is restored from the back-forward cache."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Bottom")
    other = page.context.new_page()
    other.goto(f"{trees.url}/Top")
    fold_control(other).click()
    expect(hierarchy_toggle(page)).not_to_be_checked()
    expect(hierarchy_column(page)).to_be_hidden()
    page.evaluate(f"localStorage.setItem('{HIERARCHY_KEY}', 'true')")  # a page gets no storage event of its own
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
    expect(hierarchy_toggle(page)).to_be_checked()
    expect(hierarchy_column(page)).to_be_visible()


def test_column_rows_stick(page: Page, trees: LiveServer) -> None:
    """Check that, as the entity's children scroll past in the column, the rows of the nodes above them stay in view."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Big")
    column = hierarchy_column(page)
    column_scroller(page).evaluate("(each) => { each.scrollTop = each.scrollHeight; }")
    rows = [box(tree_row(tree_item(column, name))) for name in ("Top", "Big")]
    top = box(column_scroller(page))["y"]  # its box's top
    assert abs(rows[0]["y"] - top) < 2
    assert abs(rows[1]["y"] - (rows[0]["y"] + rows[0]["height"])) < 2


def test_column_stuck_counts_whole(page: Page, trees: LiveServer) -> None:
    """Check that the column's stuck rows show their counts whole."""
    remember(page, {WIDTH_KEY: 400})
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Big")
    column = hierarchy_column(page)
    column_scroller(page).evaluate("(each) => { each.scrollTop = each.scrollHeight; }")
    for name, short in (("Top", "3 ch · 1,257 desc"), ("Big", "1,250 ch · 1,250 desc")):
        item = tree_item(column, name)
        assert tree_row(item).evaluate(NATURAL_TOP) < box(item)["y"] - 5  # stuck
        counts = counts_of(item)
        expect(counts).to_have_text(short, use_inner_text=True)
        at, named = box(counts), box(item)
        assert at["x"] > named["x"] + named["width"]
        for x in (at["x"] + 1, at["x"] + at["width"] - 2):
            assert on_top(page, x, at["y"] + at["height"] / 2, ".tree-counts")


HEADING_PLACE = """(column) => [...column.querySelectorAll("h2")].map((heading) => {
    const scrolls = (each) => ["auto", "scroll"].includes(getComputedStyle(each).overflowY);
    const section = heading.parentElement;
    const box = heading.nextElementSibling;
    const scroller = box.firstElementChild;
    const cover = parseFloat(getComputedStyle(heading).paddingBottom); // its foot, over the box's top edge
    return {
        outside: section.parentElement === column && !scrolls(section),
        scroller: scroller.matches(".hierarchy-scroller") && scrolls(scroller) && !!scroller.querySelector(".tree"),
        atFoot: Math.abs(heading.getBoundingClientRect().bottom - cover - box.getBoundingClientRect().top) < 0.5,
        columnScrolls: column.scrollHeight > column.clientHeight + 1,
    };
})"""
"""Return, for each of a hierarchy column's headings: whether it's outside any scroll container within the column,
whether the box after it holds a scroller with its tree, whether that box starts at the heading's foot (under its
cover, the heading's bottom padding), and whether the column itself overflows."""

PLACED = {"outside": True, "scroller": True, "atFoot": True, "columnScrolls": False}
"""`HEADING_PLACE`'s result for a heading in a column that doesn't scroll."""


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["beside", "above"])
def test_column_heading_outside_scroller(page: Page, deep: LiveServer, size: ViewportSize) -> None:
    """Check that each of the column's headings is outside the box that scrolls its tree, so nothing scrolls under it.

    The column itself doesn't scroll, even with a tree taller than it. The box reaches the card's sides, so the tree
    scrolls sideways to them.
    """
    page.set_viewport_size(size)
    page.goto(f"{deep.url}/e")
    column = hierarchy_column(page)
    assert column_scroller(page).evaluate("(each) => each.scrollHeight > each.clientHeight")
    assert column.evaluate(HEADING_PLACE) == [PLACED]
    sides, scroller = box(column), box(column_scroller(page))
    assert abs(scroller["x"] - sides["x"]) < 1
    assert abs(scroller["x"] + scroller["width"] - (sides["x"] + sides["width"])) < 1


EDGE_OFFSETS = 20
"""How many sub-pixel offsets `test_column_edge_covered` tries, the column moved down by each twentieth of a pixel."""

EDGE_SCROLL_ABOVE_FOOT = 200
"""How far above its foot `test_column_edge_covered` scrolls the tree, in px: among the deepest node's children, so
the rows stuck above them stay in place as it scrolls a little more each time."""

EDGE_SCROLL_RUN = 14.8
"""How much further, in px, `test_column_edge_covered` scrolls the tree over its offsets: less than a row, and not a
whole number, so each step scrolls it by a fraction of a pixel too."""

EDGE_PLACE = """([offset, steps, aboveFoot, run]) => {
    const fraction = offset / steps;
    const column = document.getElementById("hierarchy-column");
    column.dataset.margin ??= getComputedStyle(column).marginTop;
    column.style.marginTop = `calc(${column.dataset.margin} + ${fraction}px)`;
    const scroller = column.querySelector(".hierarchy-scroller");
    scroller.scrollTop = scroller.scrollHeight - scroller.clientHeight - aboveFoot + fraction * run;
    const heading = column.querySelector("h2").getBoundingClientRect();
    const edges = scroller.getBoundingClientRect();
    return {top: heading.top, edge: edges.top, left: edges.left, right: edges.right};
}"""
"""Move the column down by a fraction of a pixel and scroll its tree near its foot, a fraction more each time
(`EDGE_SCROLL_ABOVE_FOOT`, `EDGE_SCROLL_RUN`); return its heading's top, its tree's box's top, and the box's sides."""

EDGE_MARKED = """
.hierarchy-scroller .tree-row, .hierarchy-scroller .tree-row * { color: red !important; }
.hierarchy-scroller li:has(> [role=group]:not([hidden])) > .tree-row,
.hierarchy-scroller li:has(> [role=group]:not([hidden])) > .tree-row * { color: black !important; }
"""
"""Rows that scroll red, and open ones, which stick, black: so any red seen above a stuck row has leaked."""


def at_ratios(*ratios: float) -> pytest.MarkDecorator:
    """Run a test at each of these device pixel ratios, its `ratio`."""
    marks = pytest.mark.browser_context_args
    return pytest.mark.parametrize(
        "ratio", [pytest.param(each, marks=marks(device_scale_factor=each)) for each in ratios]
    )


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["beside", "above"])
@at_ratios(1.75, 2.625)
def test_column_edge_covered(page: Page, deep: LiveServer, size: ViewportSize, ratio: float) -> None:
    """Check that nothing scrolled under a stuck row shows above it, where its tree's box meets the heading (#330).

    At a fractional device pixel ratio (2.625 is a Pixel 7's), the box's top edge can fall within a device pixel,
    whose row the browser blends, text scrolled under the top stuck row too; the heading's foot covers it. The column
    is moved by fractions of a pixel, to put the edge at each place within one, and each screenshot of the edge is
    checked for red, the color the rows that scroll are given.

    Without the heading's cover, this test fails only in Chromium. Firefox shows no text above the row even then, and
    neither has WebKit since the stuck rows' surface was changed to fill the whole row (#331).
    """
    grid = Fraction(ratio).denominator  # 8 CSS pixels are 21 device pixels at 2.625
    page.set_viewport_size(size)
    page.goto(f"{deep.url}/d{DEEP - 1}")
    page.add_style_tag(content=EDGE_MARKED)
    leaked = []
    for offset in range(EDGE_OFFSETS):
        place = page.evaluate(EDGE_PLACE, [offset, EDGE_OFFSETS, EDGE_SCROLL_ABOVE_FOOT, EDGE_SCROLL_RUN])
        # Clipped to the rows counted, a small PNG rather than the page's, its sides on the grid of CSS pixels that
        # span whole device pixels: where a side falls within one, Playwright's WebKit scales the screenshot.
        x, y = (math.floor(each / grid) * grid for each in (place["left"], place["top"] - 3))
        right, bottom = (math.ceil(each / grid) * grid for each in (place["right"], place["edge"] + 1))
        clip: FloatRect = {"x": x, "y": y, "width": right - x, "height": bottom - y}
        png = page.screenshot(clip=clip)
        # The rows counted end a pixel below the edge, past the blended row: the top stuck row's text starts about 3
        # pixels below it, and Chromium on Linux fringes that text with red (subpixel antialiasing).
        band = [
            round(place["left"] * ratio) - x * ratio,
            math.floor((place["top"] - 3) * ratio) - y * ratio,
            round(place["right"] * ratio) - x * ratio,
            math.ceil((place["edge"] + 1) * ratio) - y * ratio,
        ]
        size_drawn, [found] = png_colors(page, png, [band])
        assert size_drawn == [clip["width"] * ratio, clip["height"] * ratio]  # not scaled
        if found["red_pixels"]:
            leaked.append(offset)
    assert not leaked


STUCK_MARKED = """
.tree-page .tree-row { background: red !important; }
.tree-page li:has(> [role=group]:not([hidden])) > .tree-row { background: var(--layer) !important; }
"""
"""Rows that scroll red, but not open ones, which stick."""


@at_ratios(1.1, 1.25, 1.5)
def test_stuck_tree_rows_leave_no_gap(page: Page, deep: LiveServer, ratio: float) -> None:
    """Check that nothing scrolled under a tree page's stuck rows shows between them, or above, as zoomed to 125%.

    Each row's edges can then fall within a device pixel, and the browser may leave a gap between two.
    """
    page.set_viewport_size({"width": 1000, "height": 800})
    page.goto(f"{deep.url}/_browl/tree/classes?{open_query(*DEEP_NAMES)}")
    page.add_style_tag(content=STUCK_MARKED)
    last = tree_item(page, "k20")
    leaked = []
    for offset in range(8):
        last.evaluate("(item, by) => window.scrollTo(0, item.getBoundingClientRect().top + scrollY - 200 + by)", offset)
        drawn(page)
        bar = box(page.locator(".site-bar"))
        foot = box(tree_row(tree_item(page, DEEP_NAMES[-1])))
        clip: FloatRect = {"x": 0, "y": 40, "width": 1000, "height": 400}
        band = [0, (bar["y"] + bar["height"] - 40) * ratio, 1000 * ratio, (foot["y"] + foot["height"] - 2 - 40) * ratio]
        size_drawn, [found] = png_colors(page, page.screenshot(clip=clip), [band])
        assert size_drawn == pytest.approx([clip["width"] * ratio, clip["height"] * ratio])  # not scaled
        if found["red_pixels"]:
            leaked.append(offset)
    assert not leaked


def serve_punned(live_server: Callable[[FastAPI], OwnServer], *, thrice: bool = False, depth: int = 4) -> OwnServer:
    """Return a live server where `pun` is a class and an object property, each tree too tall for a narrow column.

    As a class it's under `c0` to `c3` with 30 subclasses, `k00` to `k29`; as a property, under `p0` to `p3` with 12
    subproperties, `q00` to `q11`: so its class tree is about twice its property tree's height. With `thrice`, it's a
    data property too, under `d0` to `d3` with 6 subproperties, `s0` to `s5`, and a named individual, typed (by the
    caller) as itself alone, so its class's tree has a note (`SELF_TYPED`). With a `depth` other than 4, each chain
    above it is that long (`c0` to `c11` for 12).
    """
    chains = {EntityType.CLASS: "c", EntityType.OBJECT_PROPERTY: "p"}
    kids = {
        EntityType.CLASS: [f"k{n:02}" for n in range(30)],
        EntityType.OBJECT_PROPERTY: [f"q{n:02}" for n in range(12)],
    }
    if thrice:
        chains[EntityType.DATA_PROPERTY] = "d"
        kids[EntityType.DATA_PROPERTY] = [f"s{n}" for n in range(6)]
    entities, edges = [], []
    for kind, first in chains.items():
        chain = [f"{first}{n}" for n in range(depth)]
        pairs = [*itertools.pairwise([*chain, "pun"]), *(("pun", each) for each in kids[kind])]
        entities += [(f"{EX}/{name}", kind) for name in [*chain, "pun", *kids[kind]]]
        relation = SUB_CLASS if kind == EntityType.CLASS else SUB_PROPERTY
        edges += [(f"{EX}/{child}", relation, f"{EX}/{parent}") for parent, child in pairs]
    if thrice:
        entities.append((f"{EX}/pun", EntityType.NAMED_INDIVIDUAL))
    labels: dict[str, tuple[str | None, str | None]] = {iri: (iri.rpartition("/")[2], None) for iri, _ in entities}
    return serve_stage(live_server, derived_stage(entities, names=labels, edges=edges))


@pytest.fixture(scope="session")
def punned(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_punned`'s live server, shared, `pun` a class and an object property."""
    return shared_server(serve_punned)


@pytest.fixture(scope="session")
def punned_thrice_shared(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_punned`'s live server, shared, with three trees for `pun`."""
    return shared_server(functools.partial(serve_punned, thrice=True))


@pytest.fixture
def punned_thrice(punned_thrice_shared: LiveServer, monkeypatch: pytest.MonkeyPatch) -> LiveServer:
    """Return `serve_punned`'s live server with three trees for `pun`, its class's with a note (`SELF_TYPED`)."""

    async def fetch_types(*args: object) -> IndividualTypes:
        return IndividualTypes((IRI(f"{EX}/pun"),), more=False)

    monkeypatch.setattr(browl.lookup, "fetch_types", fetch_types)
    return punned_thrice_shared


TALL_NARROW: ViewportSize = {"width": 375, "height": 1100}
"""A narrow window whose column, a part of its height (`40vh`), fits `punned`'s trees' boxes at their least heights,
with room to spare."""

BOX_SIZES = """(column) => [...column.querySelectorAll(".hierarchy-box")].map((box) => {
    const scroller = box.querySelector(".hierarchy-scroller");
    const edges = box.getBoundingClientRect();
    const overflows = scroller.scrollHeight > scroller.clientHeight;
    const scrolled = scroller.scrollTop;
    box.style.flex = "none"; // so it's as tall as its CSS says: its least height, but for a shorter tree
    const minimum = box.getBoundingClientRect().height;
    box.style.height = "0"; // so its tree overflows, and its scroller's scrollHeight is the tree's, margins too
    const needs = scroller.scrollHeight;
    box.style.flex = box.style.height = "";
    scroller.scrollTop = scrolled;
    return {top: edges.top, height: edges.height, minimum, needs, overflows};
})"""
"""Return each of a hierarchy column's trees' boxes' top and height, its least height unless its tree is shorter
(`browl.css`), the height its whole tree needs, and whether its tree overflows it."""


@pytest.mark.parametrize("size", [WIDE, TALL_NARROW], ids=["beside", "above"])
def test_column_punned_sections(page: Page, punned: LiveServer, size: ViewportSize) -> None:
    """Check a punned IRI's trees: a section each, stacked, each heading outside its tree's box, sized automatically.

    Too tall together for the column, the boxes shrink in proportion to their heights, but not below the rows stuck
    above the entity and a few more. With the first's root folded, its box is just as tall as its tree, not padded to
    that minimum, and the other takes the room it frees.
    """
    page.set_viewport_size(size)
    page.goto(f"{punned.url}/pun")
    column = hierarchy_column(page)
    expect(column.get_by_role("heading")).to_have_count(2)
    assert column.evaluate(HEADING_PLACE) == [PLACED, PLACED]
    first, second = column.evaluate(BOX_SIZES)
    assert second["top"] >= first["top"] + first["height"]  # stacked
    assert first["overflows"] and second["overflows"]
    assert first["needs"] > 1.5 * second["needs"]
    if size == WIDE:  # in proportion
        assert abs(first["height"] / first["needs"] - second["height"] / second["needs"]) < 0.01
    else:  # the shorter at its minimum, the taller with the rest
        assert abs(second["height"] - second["minimum"]) < 1
        assert first["height"] > second["height"]
    tree_toggle(page, "c0").click()
    expect(tree_item(page, "c1")).to_be_hidden()
    folded, grown = column.evaluate(BOX_SIZES)
    assert not folded["overflows"]
    assert abs(folded["height"] - folded["needs"]) < 1 and folded["height"] < folded["minimum"] / 2
    assert grown["height"] > second["height"] + 40
    if size == WIDE:  # now both fit, and the last takes the room left
        assert not grown["overflows"]
        assert column.evaluate(LAST_BOX_GAP) < 1


@pytest.mark.parametrize("size", [NARROW, {"width": 1280, "height": 560}], ids=["narrow", "short"])
def test_column_punned_shows_entity(page: Page, punned: LiveServer, size: ViewportSize) -> None:
    """Check that a punned IRI's trees, each squeezed to its box's least height, show the entity below its stuck rows.

    The boxes' minimums don't fit the column, which scrolls instead, its headings with their boxes: they're still
    outside the trees' scrollers, each box at its heading's foot, so nothing passes under them.
    """
    page.set_viewport_size(size)
    page.goto(f"{punned.url}/pun")
    expect_current_in_view(page)
    column = hierarchy_column(page)
    for each in column.evaluate(BOX_SIZES):
        assert each["overflows"] and abs(each["height"] - each["minimum"]) < 1
    scrolled = {**PLACED, "columnScrolls": True}
    assert column.evaluate(HEADING_PLACE) == [scrolled, scrolled]
    column.evaluate("(each) => { each.scrollTop = each.scrollHeight; }")
    assert column.evaluate("(each) => each.scrollTop") > 0
    assert column.evaluate(HEADING_PLACE) == [scrolled, scrolled]


def test_column_heading_wraps(page: Page, punned: LiveServer) -> None:
    """Check that a heading too long for the column shows its link on a line of its own, above its tree's box.

    In a narrow window, `punned`'s boxes are squeezed to their least heights; the heading keeps its room.
    """
    page.set_viewport_size(NARROW)
    page.goto(f"{punned.url}/pun")
    column = hierarchy_column(page)
    heading = column.get_by_role("heading").last
    label, link = heading.locator("span"), heading.get_by_role("link", name="Full tree")
    # Long enough for different systems' fonts: in WebKit on Linux, "at length" left the link room beside it.
    label.evaluate("(each) => { each.textContent = 'Local hierarchy: Object properties, at a greater length'; }")
    link.scroll_into_view_if_needed()  # the column scrolls
    shown_label, shown_link, sides = box(label), box(link), box(column)
    assert shown_link["y"] >= shown_label["y"] + shown_label["height"]  # on a line of its own
    assert shown_link["x"] + shown_link["width"] <= sides["x"] + sides["width"]
    tree_box = box(column.locator(".hierarchy-box").last)
    assert shown_link["y"] + shown_link["height"] <= tree_box["y"] + 1  # not under its tree's box
    assert covered_by(link) == []
    assert column.evaluate(HEADING_PLACE)[-1]["atFoot"]
    last = column.evaluate(BOX_SIZES)[-1]
    assert last["overflows"] and abs(last["height"] - last["minimum"]) < 1


def test_column_leaf_below_stuck_rows(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that a tree scrolled to show the page's entity, a leaf, puts it below the rows stuck above it.

    `x` is drawn under `as`, five levels down, between two longer branches of its ancestors, each with a reference to
    it. In a short window, its box is just its least height, eight rows: so the entity must be just below its
    ancestors' rows, not a third of the way down, where they'd cover it, nor as far as the rows stuck above the deepest
    items.
    """
    chains = {"zr": [f"r{n}" for n in range(10)], "as": [f"s{n}" for n in range(4)], "zt": [f"t{n}" for n in range(10)]}
    pairs = [pair for parent, chain in chains.items() for pair in itertools.pairwise([*chain, parent, "x"])]
    names = {each for pair in pairs for each in pair}
    entities = [(f"{EX}/{name}", EntityType.CLASS) for name in sorted(names)]
    edges = [(f"{EX}/{child}", SUB_CLASS, f"{EX}/{parent}") for parent, child in pairs]
    labels: dict[str, tuple[str | None, str | None]] = {iri: (iri.rpartition("/")[2], None) for iri, _ in entities}
    server = serve_stage(live_server, derived_stage(entities, names=labels, edges=edges))
    page.set_viewport_size(SHORT)
    page.goto(f"{server.url}/x")
    column = hierarchy_column(page)
    expect(column.locator('[aria-current="page"]')).to_have_attribute("id", "hc-1-0-0-0-0-0")
    [only] = column.evaluate(BOX_SIZES)
    assert only["overflows"] and abs(only["height"] - only["minimum"]) < 1
    expect_current_in_view(page)


def test_column_tab_order(page: Page, punned: LiveServer) -> None:
    """Check that Tab goes from each tree's heading's link to its entity, then to the next heading's link.

    The trees overflow their boxes, which Firefox would make Tab stops of their own, between the link and the tree.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{punned.url}/pun")
    column = hierarchy_column(page)
    assert all(each["overflows"] for each in column.evaluate(BOX_SIZES))
    links, current = column.get_by_role("link", name="Full tree"), column.locator('[aria-current="page"]')
    links.first.focus()
    for each in (current.first, links.last, current.last):
        page.keyboard.press(tab_key(page))
        expect(each).to_be_focused()


ROOMY_WIDE: ViewportSize = {"width": 1280, "height": 3000}
"""A wide window whose column, beside the tabs, holds `punned_thrice`'s trees whole, their boxes not shrunk."""

COLUMN_PARTS = """(column) => {
    const parts = column.querySelectorAll(".hierarchy-section > :not(.tree-usages-note)");
    return [...parts].map((part) => {
        const edges = part.getBoundingClientRect();
        return {part: part.localName === "h2" ? "heading" : part.className, top: edges.top, bottom: edges.bottom};
    });
}"""
"""Return a hierarchy column's sections' parts, in order, each with its top and foot: headings, trees' boxes and
notes, but the hidden ones on usage counts."""


def expect_parts_stacked(column: Locator) -> None:
    """Check that a hierarchy column's sections' parts don't overlap, each below the one before.

    A heading's foot, its cover, overlaps its box's top edge by its bottom padding.
    """
    parts = column.evaluate(COLUMN_PARTS)
    cover = float(column.locator("h2").first.evaluate("(each) => getComputedStyle(each).paddingBottom")[:-2])
    for above, below in itertools.pairwise(parts):
        overlap = cover if above["part"] == "heading" else 0
        assert below["top"] >= above["bottom"] - overlap - 0.5, (above, below)


def test_column_note_below_box(page: Page, punned_thrice: LiveServer) -> None:
    """Check that a tree's note is below its box, shown though the tree overflows the box, not scrolled with it."""
    page.set_viewport_size(WIDE)
    page.goto(f"{punned_thrice.url}/pun")
    column = hierarchy_column(page)
    note = column.locator(".note:not(.tree-usages-note)")
    expect(note).to_have_text(SELF_TYPED)
    first = column.evaluate(BOX_SIZES)[0]
    assert first["overflows"]
    assert box(note)["y"] >= first["top"] + first["height"]
    expect(note).to_be_in_viewport()
    assert covered_by(note) == []


def test_column_three_sections(page: Page, punned_thrice: LiveServer) -> None:
    """Check three trees' boxes: too tall together, they shrink in proportion, and the last alone takes room left.

    Once the first two trees fit, folded, the middle one's box is just as tall as its tree.
    """
    page.set_viewport_size(ROOMY_WIDE)
    page.goto(f"{punned_thrice.url}/pun")
    column = hierarchy_column(page)
    expect(column.get_by_role("heading")).to_have_count(3)
    # Shorten the window so the boxes must shrink, each to `share` of its tree, halfway between the share that brings
    # one to its least height and the whole tree. From the sizes measured, not a fixed height: the headings' and
    # trees' heights depend on the fonts, and so differ between systems (Linux's are taller than macOS's).
    sizes = column.evaluate(BOX_SIZES)
    assert not any(each["overflows"] for each in sizes)
    assert column.evaluate(LAST_BOX_GAP) < 1  # so the boxes take all the room the window gives them
    share = (1 + max(each["minimum"] / each["needs"] for each in sizes)) / 2
    shorter = sum(each["height"] for each in sizes) - share * sum(each["needs"] for each in sizes)
    page.set_viewport_size({"width": ROOMY_WIDE["width"], "height": round(ROOMY_WIDE["height"] - shorter)})
    assert column.evaluate(HEADING_PLACE) == [PLACED] * 3
    expect_parts_stacked(column)
    sizes = column.evaluate(BOX_SIZES)
    assert all(each["overflows"] and each["height"] > each["minimum"] + 5 for each in sizes)
    shares = [each["height"] / each["needs"] for each in sizes]
    assert max(shares) - min(shares) < 0.01
    for root, below in (("c0", "c1"), ("p0", "p1")):
        tree_toggle(page, root).click()
        expect(tree_item(page, below)).to_be_hidden()
    first, middle, last = column.evaluate(BOX_SIZES)
    assert not first["overflows"] and not middle["overflows"]
    assert abs(middle["height"] - middle["needs"]) < 1
    assert last["height"] > last["needs"] + 40  # room to spare, which it takes
    assert column.evaluate(LAST_BOX_GAP) < 1


def test_column_printed_whole(page: Page, punned_thrice: LiveServer) -> None:
    """Check that printed, each of the column's trees is drawn whole, its box as tall as it, none over another."""
    page.set_viewport_size(WIDE)
    page.goto(f"{punned_thrice.url}/pun")
    page.emulate_media(media="print")
    column = hierarchy_column(page)
    expect(column).to_be_visible()
    for each in column.evaluate(BOX_SIZES):
        assert not each["overflows"] and each["height"] >= each["needs"] - 0.5
    expect_parts_stacked(column)


LAST_BOX_GAP = """(column) => {
    const box = column.querySelector(".hierarchy-section:last-child .hierarchy-scroller").getBoundingClientRect();
    const foot = column.getBoundingClientRect().bottom - parseFloat(getComputedStyle(column).paddingBottom);
    return foot - box.bottom;
}"""
"""Return the gap, in px, between a hierarchy column's last tree's box and the column's foot."""


def test_column_lone_tree_fills(page: Page, trees: LiveServer) -> None:
    """Check that beside the tabs, a lone tree shorter than the column has its box reach the column's foot.

    So its sideways scrollbar is at the card's foot, not under the tree's last row. Its root is folded, to leave room.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Left")
    column = hierarchy_column(page)
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_hidden()
    tree = box(column.locator(".tree"))
    scroller = box(column_scroller(page))
    assert scroller["height"] > tree["height"] + 40  # room to spare, so the test means something
    assert column.evaluate(LAST_BOX_GAP) < 1


RING_TOP = """(item) => {
    const style = getComputedStyle(item);
    const ring = style.outlineStyle === "none" ? 0 : parseFloat(style.outlineOffset) + parseFloat(style.outlineWidth);
    return item.getBoundingClientRect().top - ring;
}"""
"""Return the top of an item's focus ring, or of the item if it has none."""


def test_column_root_ring_clears_heading(page: Page, trees: LiveServer) -> None:
    """Check that a folded root's focus ring shows whole, below the heading's foot, which covers the box's top."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Left")
    tree_item(page, "Left").focus()
    for _ in range(3):  # fold it, go up to the root, by the keys, so it has its ring, and fold that
        page.keyboard.press("ArrowLeft")
    expect(tree_item(page, "Left")).to_be_hidden()
    root = tree_item(page, "Top")
    expect(root).to_be_focused()
    expect(root).not_to_have_css("outline-style", "none")
    heading = hierarchy_column(page).get_by_role("heading")
    assert root.evaluate(RING_TOP) >= box(heading)["y"] + box(heading)["height"]


def test_column_row_leaves_under_parents(page: Page, trees: LiveServer) -> None:
    """Check that an opened sibling's stuck row, pushed out as its children end, slides under its parent's row."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/Left")
    column = hierarchy_column(page)
    column.get_by_role("treeitem", name="Show its siblings (2)").click()
    tree_toggle(page, "Big").click()
    expect(tree_item(page, kid(0))).to_be_visible()
    top = tree_row(tree_item(column, "Top"))
    big = tree_row(tree_item(column, "Big"))
    # Scroll until Big's row, pushed up by Left's, overlaps Top's; the tree's box is short, so it scrolls that far.
    column_scroller(page).evaluate(
        """(each) => {
            each.style.maxHeight = "8rem";
            const top = each.querySelector("[role=treeitem][aria-current]").closest("li").getBoundingClientRect().y;
            each.scrollTop += top - each.getBoundingClientRect().y - 22;
        }"""
    )
    at = box(top)
    assert box(big)["y"] < at["y"] + at["height"]
    hit = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y).closest('.tree-row').textContent",
        [box(big)["x"] + 30, at["y"] + at["height"] / 2],
    )
    assert "Top" in hit and "Big" not in hit


WRAPPED_BAR: ViewportSize = {"width": 780, "height": 800}
"""A window in which the navigation bar wraps, onto two lines."""


@pytest.mark.parametrize("size", [WIDE, WRAPPED_BAR], ids=["wide", "wrapped"])
def test_tree_page_rows_stick(page: Page, trees: LiveServer, size: ViewportSize) -> None:
    """Check that, on a tree page, open nodes' rows stick below the bar and the title's line as children scroll by.

    The bar's height is measured, so this holds where it wraps too.
    """
    page.set_viewport_size(size)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    bar = box(page.locator(".site-bar"))
    parts = [box(each) for each in page.locator(":is(.site-name, .site-search, .site-menu, .site-end):visible").all()]
    wrapped = any(each["y"] >= parts[0]["y"] + parts[0]["height"] for each in parts)  # a part below the first
    assert wrapped == (size == WRAPPED_BAR), "the bar should wrap at WRAPPED_BAR alone; a font change may need it moved"
    assert (bar["height"] > 60) == wrapped
    top, big = (box(tree_row(tree_item(page, name))) for name in ("Top", "Big"))
    head = box(page.locator(".tree-head"))
    assert abs(head["y"] - (bar["y"] + bar["height"])) < 2
    assert abs(top["y"] - (head["y"] + head["height"])) < 2
    assert abs(big["y"] - (top["y"] + top["height"])) < 2


def serve_deep(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server with a tall hierarchy column, and one that leaves levels out, each class named by its IRI.

    `e` is under `z` → `a1` … `a8`, `a8` its first parent by name, and under the roots `b00` to `b29` (`TALL_ROOTS`),
    which sort before `z`, each drawing a reference to it: so `e`'s column is longer than the window, and `e` at its
    bottom. The hash IRI `v#h` (named `h`) is under `e`. `d00` to `d29` (`DEEP`) are a chain, each under the one before,
    and `d29` has `DEEP_KIDS` children, `k00` to `k59`.
    """
    chain = ["z", *(f"a{n}" for n in range(1, 9)), "e", "v#h"]
    roots = [f"b{n:02}" for n in range(TALL_ROOTS)]
    deep_chain = [f"d{n:02}" for n in range(DEEP)]
    kids = [f"k{n:02}" for n in range(DEEP_KIDS)]
    pairs = [
        *itertools.pairwise(chain),
        *((root, "e") for root in roots),
        *itertools.pairwise(deep_chain),
        *((deep_chain[-1], each) for each in kids),
    ]
    names = [*chain, *roots, *deep_chain, *kids]
    entities = [(f"{EX}/{name}", EntityType.CLASS) for name in names]
    edges = [(f"{EX}/{child}", SUB_CLASS, f"{EX}/{parent}") for parent, child in pairs]
    labels: dict[str, tuple[str | None, str | None]] = {f"{EX}/{name}": (name.split("#")[-1], None) for name in names}
    return serve_stage(live_server, derived_stage(entities, names=labels, edges=edges))


@pytest.fixture(scope="session")
def deep(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_deep`'s live server, shared."""
    return shared_server(serve_deep)


CURRENT_SHOWN = """(column) => [...column.querySelectorAll(".hierarchy-scroller")].map((scroller) => {
    scroller.scrollIntoView({block: "nearest"}); // where the column scrolls
    const item = scroller.querySelector('[aria-current="page"]');
    const edges = item.getBoundingClientRect();
    const hit = (y) => item.contains(document.elementFromPoint(edges.left + 1, y));
    const shown = hit(edges.top + 1) && hit(edges.bottom - 1);
    return {shown, height: edges.height};
})"""
"""Return, for each of a hierarchy column's trees, whether the page's entity's item shows, its left end's top and
foot not under anything nor out of its box, and its height."""


def expect_current_in_view(page: Page) -> None:
    """Check that each of the column's trees has scrolled within its box to show the page's entity, on one line."""
    column = hierarchy_column(page)
    shown = "the column's trees to show the entity"
    page_until(page, lambda: all(each["shown"] for each in column.evaluate(CURRENT_SHOWN)), shown)
    assert all(each["height"] < 30 for each in column.evaluate(CURRENT_SHOWN))  # on one line


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["framed", "one-page"])
def test_column_shows_entity(page: Page, deep: LiveServer, size: ViewportSize) -> None:
    """Check that a long column scrolls within itself to show the page's entity, and that the page doesn't scroll."""
    page.set_viewport_size(size)
    page.goto(f"{deep.url}/e")
    assert column_scroller(page).evaluate("(each) => each.scrollHeight") > size["height"]
    expect_current_in_view(page)
    assert page.evaluate("window.scrollY") == 0


def test_column_unfolded_shows_entity(page: Page, deep: LiveServer) -> None:
    """Check that a column loaded folded scrolls to show the page's entity once it's unfolded (C4)."""
    remember(page, {HIERARCHY_KEY: False})
    page.set_viewport_size(WIDE)
    page.goto(f"{deep.url}/e")
    expect(hierarchy_column(page)).to_be_hidden()
    fold_control(page).click()
    expect(hierarchy_column(page)).to_be_visible()
    expect_current_in_view(page)


@pytest.mark.parametrize("shown", [True, False], ids=["shown", "folded"])
def test_hash_entity_column(page: Page, deep: LiveServer, shown: bool) -> None:
    """Check a column on a hash entity's page, which the hash-IRI script moves in.

    Its handle works, its remembered width and fold are restored, and it scrolls to show the entity, once unfolded if
    it was folded.
    """
    remember(page, {WIDTH_KEY: 300, HIERARCHY_KEY: shown})
    page.set_viewport_size(WIDE)
    page.goto(f"{deep.url}/v#h")
    column = hierarchy_column(page)
    expect(hierarchy_toggle(page)).to_be_checked(checked=shown)
    if not shown:
        expect(column).to_be_hidden()
        fold_control(page).click()
    expect(column.locator('[aria-current="page"]')).to_have_text("h")
    expect_current_in_view(page)
    assert abs(box(column)["width"] - 300) < 1
    handle(page).focus()
    page.keyboard.press("ArrowRight")
    assert abs(box(column)["width"] - 316) < 1
    assert remembered(page, WIDTH_KEY) == "316"


ELIDED = f"… {DEEP - MAX_COLUMN_DEPTH + 1} levels hidden"
"""The name of the row that stands for the levels `d29`'s column leaves out."""


def test_column_elided(page: Page, deep: LiveServer) -> None:
    """Check the row that stands for the levels a deep entity's column leaves out.

    The top three levels and the bottom ones are shown, with the entity in view; the keys reach the row; it closes and
    opens in place, with no request; and its link loads the tree page with the entity's path open.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{deep.url}/d{DEEP - 1}")
    requests = record_fragments(page)
    column = hierarchy_column(page)
    names = [f"d{n:02}" for n in range(DEEP)]
    bottom = names[-(MAX_COLUMN_DEPTH - 4) :]
    shown = [*names[:3], ELIDED, *bottom]
    items = column.get_by_role("treeitem")
    assert (
        items.evaluate_all("(each) => each.map((item) => item.textContent.replace(/\\s+/g, ' ').trim())")[: len(shown)]
        == shown
    )
    row = column.get_by_role("treeitem", name=ELIDED)
    expect(row).to_have_attribute("aria-expanded", "true")
    current = column.get_by_role("treeitem", name=names[-1], exact=True)
    expect(current).to_have_attribute("aria-current", "page")
    scroller = column_scroller(page)
    at, shown_column = box(current), box(scroller)
    assert shown_column["y"] <= at["y"] and at["y"] + at["height"] <= shown_column["y"] + shown_column["height"]
    assert at["x"] + at["width"] <= shown_column["x"] + shown_column["width"]
    assert scroller.evaluate("(each) => each.scrollLeft") == 0  # its name fits, so the levels above aren't cut
    tree_item(page, bottom[0]).focus()
    for key, name in [("ArrowUp", ELIDED), ("ArrowUp", names[2]), ("ArrowDown", ELIDED), ("ArrowDown", bottom[0])]:
        page.keyboard.press(key)
        expect(column.get_by_role("treeitem", name=name, exact=True)).to_be_focused()
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowLeft")
    expect(row).to_have_attribute("aria-expanded", "false")
    expect(current).to_be_hidden()
    page.keyboard.press("ArrowRight")
    expect(current).to_be_visible()
    toggle = tree_toggle(page, ELIDED)
    chevron = toggle.locator("svg")
    expect(toggle).to_have_text("Close the hidden levels")
    expect(chevron).to_have_css("rotate", "90deg")
    toggle.click()
    expect(row).to_have_attribute("aria-expanded", "false")
    expect(tree_item(page, bottom[0])).to_be_hidden()
    expect(toggle).to_have_text("Open the hidden levels")
    expect(chevron).to_have_css("rotate", "none")
    toggle.click()
    expect(row).to_have_attribute("aria-expanded", "true")
    expect(chevron).to_have_css("rotate", "90deg")
    expect(current).to_be_visible()
    assert requests == []
    row.click()
    expect(page).to_have_url(re.compile(r"/_browl/tree/classes\?"))
    assert query_of(page.url) == {"show": [f"{EX}/{names[-1]}"]}
    expect(tree_item(page, names[-1])).to_be_visible()


DEEP_NAMES = [f"d{n:02}" for n in range(DEEP)]
"""`deep`'s chain, from the root down."""

COLUMN_ROWS = [*DEEP_NAMES[:3], ELIDED, *DEEP_NAMES[-(MAX_COLUMN_DEPTH - 4) :]]
"""The open rows of `d29`'s column, one a level, down to the entity's."""

NATURAL_TOP = "(row) => row.parentElement.getBoundingClientRect().top"
"""Return where an open row would be in the window if it didn't stick: its li's top."""

ROLLED = "(row) => getComputedStyle(row).getPropertyValue('--tree-rolled').trim()"
"""Return how far a stuck row is rolled up (`--tree-rolled`)."""

HIT = """(item, y) => {
    const at = item.getBoundingClientRect();
    return item.contains(document.elementFromPoint(at.left + 2, y ?? at.top + at.height / 2));
}"""
"""Return whether a tree item is drawn at its left end, at a height in the window, by default its middle's."""

DRAWN_AT = """(points) => points.map(({id, part, x, y}) => {
    const item = document.getElementById(id);
    return (part === "row" ? item.parentElement : item).contains(document.elementFromPoint(x, y));
})"""
"""Return, for each `StackPoint`, whether its tree item, or that item's row, is drawn there."""


class StackPoint(TypedDict):
    """A point where `check_stack` checks what is drawn.

    Attributes:
        id: The tree item's element id.
        part: What to look for at the point: the item itself, or anything in its row.
        x: The point's distance from the window's left, in CSS pixels.
        y: The point's distance from the window's top, in CSS pixels.
    """

    id: str
    part: Literal["item", "row"]
    x: float
    y: float


OFF_INDENT = """(row) => {
    return row.firstElementChild.getBoundingClientRect().left - row.parentElement.getBoundingClientRect().left;
}"""
"""Return how far a row's first child, its toggle, is right of its li's left, where it starts: 0 at its own indent."""


class Squash(NamedTuple):
    """A tree loaded by `squash_page`, its open rows squashed.

    Attributes:
        names: The open rows' names, from the stuck root's down, one a level.
        levels: The levels each stands for: the column's "…" row's, those it leaves out.
        ids: Their tree items' element ids, which find them much faster than their names do.
        scroller: What scrolls the tree: the page's root element, or the column's tree's box.
        top: The first place's top, in the window.
        height: A row's height.
        last: The last place (`--tree-last-slot`).
    """

    names: list[str]
    levels: list[int]
    ids: list[str]
    scroller: Locator
    top: float
    height: float
    last: int

    @property
    def rows(self) -> list[Locator]:
        """Return the open rows, in the order of `names`."""
        return [tree_row(self.scroller.page.locator(f"[id='{each}']")) for each in self.ids]


def squash_page(
    page: Page,
    server: LiveServer,
    scope: str,
    names: Sequence[str] = (),
    also_open: Sequence[str] = (),
    size: ViewportSize = WIDE,
) -> Squash:
    """Load a chain of open nodes on its tree page, or in its last's column, and scroll the tree to its foot.

    By default, `deep`'s chain, which `d29`'s column shows with its "…" row (`COLUMN_ROWS`). On the tree page, the
    nodes in `also_open` are open too.
    """
    page.set_viewport_size(size)
    if scope == "tree-page":
        names = names or DEEP_NAMES
        page.goto(f"{server.url}/_browl/tree/classes?{open_query(*also_open, *names)}")
        scroller, within = page.locator("html"), page.locator(".tree-page")
    else:
        names = names or COLUMN_ROWS
        page.goto(f"{server.url}/{names[-1]}")
        scroller, within = column_scroller(page), hierarchy_column(page)
    ids = tree_item_ids(within, names)
    scroller.evaluate("(each) => { each.scrollTop = each.scrollHeight; }")
    levels = [DEEP - MAX_COLUMN_DEPTH + 1 if name == ELIDED else 1 for name in names]
    root = tree_row(page.locator(f"[id='{ids[0]}']"))
    last = int(root.evaluate("(row) => getComputedStyle(row).getPropertyValue('--tree-last-slot')"))
    at = box(root)
    return Squash(list(names), levels, ids, scroller, at["y"], at["height"], last)


def scroll_row_to(squash: Squash, row: Locator, y: float) -> None:
    """Scroll so that this open row, where it would be if it didn't stick, is at a height in the window, to a pixel."""
    by = row.evaluate(NATURAL_TOP) - y
    squash.scroller.evaluate("(each, by) => { each.scrollTop += Math.round(by); }", by)  # as WebKit would truncate it


def deepest_across(squash: Squash) -> int:
    """Return the index of the deepest open row whose node reaches across the last place."""
    band = squash.top + squash.last * squash.height
    for index in reversed(range(len(squash.rows))):
        top, bottom = squash.rows[index].evaluate(
            "(row) => { const at = row.parentElement.getBoundingClientRect(); return [at.top, at.bottom]; }"
        )
        if top < band + squash.height and bottom > band:
            return index
    raise AssertionError("no open row reaches across the last place")


def expect_marker(page: Page, levels: int | None) -> None:
    """Wait for the squashed levels' marker to read so many levels, or not to be drawn if None."""
    marker = page.locator(".tree-squash")
    if levels is None:
        expect(marker).to_have_count(0)
    else:
        expect(marker).to_have_text(f"… {levels} levels")


def check_stack(page: Page, squash: Squash, deepest: int) -> list[int]:
    """Check a tree's stuck rows, down to the deepest that reaches across the last place, and return those shown.

    The deepest comes in where it is, from below, and the rows from the third place down roll up to make room, as far
    as it's past the last place, the topmost under the second place's row. That row becomes a marker for the levels
    gone under it, once one has. Each row is drawn at its place, and shown, partly while it rolls under. Waits for the
    rows to roll first.
    """
    height, last = squash.height, squash.last
    natural = squash.rows[deepest].evaluate(NATURAL_TOP) - squash.top
    rolled = max(0, math.floor(deepest * height - max(natural, last * height) + 0.5))  # rounded half up
    gone = int(rolled // height)  # levels wholly under the second place's row
    expect_marker(page, sum(squash.levels[1 : gone + 2]) if gone else None)
    rows_rolled = f"the rows to roll {rolled}px"
    page_until(page, lambda: squash.rows[deepest].evaluate(ROLLED) == f"{rolled}px", rows_rolled)
    ys = [0.0, height, *(max(height, min(min(k, last) * height, k * height - rolled)) for k in range(2, deepest))]
    ys.append(max(natural, ys[-1] + height))  # it comes in from below, meeting the row above, to a pixel
    shown = []
    expected: list[tuple[StackPoint, bool]] = []
    ids = squash.ids[: len(ys)]
    for index, (y, id_, at) in enumerate(zip(ys, ids, tree_rows(page, ids), strict=True)):
        assert abs(at["top"] - (squash.top + y)) < 0.5, (deepest, squash.names[index])
        x = at["item"] + 2
        if y >= 2 * height or index == 0 or (index == 1 and not gone):
            expected.append(({"id": id_, "part": "item", "x": x, "y": at["top"] + height / 2}, True))
            shown.append(index)
        elif y > height:  # rolling under the second place's row
            covered = squash.top + 2 * height - at["top"]  # its top, under the second place's row
            for y_in, drawn in [(at["top"] + (covered + height) / 2, True), (at["top"] + covered / 2, False)]:
                if min(covered, height - covered) >= 2:  # clear of the edge, which hit testing may put a pixel off
                    expected.append(({"id": id_, "part": "row", "x": x, "y": y_in}, drawn))
        if gone and index == 1:  # its name, under the marker
            expected.append(({"id": id_, "part": "item", "x": x, "y": squash.top + 1.5 * height}, False))
    found = page.evaluate(DRAWN_AT, [point for point, _ in expected])
    for (point, drawn), drawn_there in zip(expected, found, strict=True):
        assert drawn_there == drawn, (deepest, squash.names[ids.index(point["id"])], point)
    return shown


@pytest.mark.parametrize(
    "scheme",
    [
        "light",
        "dark",
        pytest.param("forced", marks=pytest.mark.not_in("webkit", reason="WebKit doesn't emulate forced colors")),
    ],
)
@pytest.mark.parametrize("scope", ["tree-page", "column"])
def test_squashed_rows(page: Page, deep: LiveServer, scope: str, scheme: ColorScheme | Literal["forced"]) -> None:
    """Check that more open rows than fit the stuck places squash the levels below the root into one line (#294).

    On a tree page and in the column, in each theme and in forced colors, scrolled so that a row has just come into the
    last place, at each depth: while the rows fit, each level has its own place. Past that, the root's row, a marker
    "… N levels" for the levels squashed, its count changing as the tree scrolls, then the six closest, each drawn at
    its place, at its own indent, and not under another row. The marker is at the first hidden level's indent, from
    its tick, in the muted color on a stuck row's surface, and visual only: the hidden rows stay in the accessibility
    tree. In the column, the "…" row's levels count among those squashed.
    """
    if scheme == "forced":
        page.emulate_media(forced_colors="active", reduced_motion="reduce")
    else:
        page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    squash = squash_page(page, deep, scope)
    names, height = squash.names, squash.height
    for deepest in [len(names) - 1, 12, squash.last + 1, squash.last, squash.last + 1]:  # out, then back in
        scroll_row_to(squash, squash.rows[deepest], squash.top + squash.last * height)
        shown = check_stack(page, squash, deepest)
        for index in shown:
            assert abs(squash.rows[index].evaluate(OFF_INDENT)) < 0.5, names[index]
        squashed = deepest - squash.last + 1  # levels hidden under the marker
        if squashed < 2:
            continue
        marker = page.locator(".tree-squash")
        at = box(marker)
        assert abs(at["y"] - (squash.top + height)) < 1
        assert abs(at["height"] - height) < 1
        text = marker.evaluate(
            "(marker) => marker.getBoundingClientRect().left + parseFloat(getComputedStyle(marker).paddingLeft)"
        )
        assert abs(text - box(tree_item(page, names[1]))["x"]) < 0.5  # where the first hidden level's name starts
        assert on_top(page, text + 2, at["y"] + height / 2, ".tree-squash")
        expect(marker).to_have_attribute("aria-hidden", "true")
        colors = "(each) => [getComputedStyle(each).color, getComputedStyle(each).backgroundColor]"
        muted = squash.rows[0].locator(".tree-counts").evaluate(colors)[0]
        assert marker.evaluate(colors) == [muted, squash.rows[0].evaluate(colors)[1]]  # on a stuck row's surface
        check_stuck_rows(page, [names[index] for index in shown[1:]])
        if scheme == "light":  # where a line is darker than what it's drawn on
            check_row_lines(page, names[:2])  # the marker's tick, from the root's line
            check_row_lines(page, [names[index] for index in shown[1:]])
        snapshot = page.get_by_role("tree").first.aria_snapshot()
        assert f"… {sum(squash.levels[1 : squashed + 1])} levels" not in snapshot
        for index in range(1, squashed + 1):
            expect(tree_item(page, names[index])).to_be_visible()
            assert f'treeitem "{names[index]}"' in snapshot


@pytest.mark.parametrize("scope", ["tree-page", "column"])
def test_squashed_rows_roll(page: Page, deep: LiveServer, scope: str) -> None:
    """Check that squashed levels roll away with the scroll, and the marker's count grows once one has gone (#294).

    On a tree page and in the column, as a row comes into the last place, a pixel at a time, the rows from the third
    place down move up with it, so it never covers the row in the last place; the topmost slides under the second
    place's row, which shows its own name until the level below it has wholly gone, and then reads "… 2 levels"; the
    next level rolls under the marker, which reads "… 3 levels" once it's gone. Scrolling back rolls them out again.
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, deep, scope)
    entering = squash.last + 1  # the first row past the last place
    height = int(squash.height)
    steps = [
        (entering, height - 1),
        (entering, height // 2),
        (entering, 2),
        (entering, 0),
        (entering + 1, height // 2),
        (entering + 1, 0),
        (entering + 1, height // 2),  # back
        (entering, height // 2),
        (entering - 1, 0),
    ]
    for deepest, below in steps:
        y = squash.top + squash.last * height + below
        scroll_row_to(squash, squash.rows[deepest], y)
        assert abs(squash.rows[deepest].evaluate(NATURAL_TOP) - y) <= 1  # as far as it's scrolled, to a pixel
        check_stack(page, squash, deepest)


FORK_CHAIN = [f"f{n:02}" for n in range(15)]
"""`serve_forked`'s chain, from the root down."""


def serve_forked(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server with a chain that forks: `f00` to `f09`, then its children `f10`, on to `f14`, and `s10`.

    `f14` has 10 children, `x0` to `x9`, and `s10` 40, `y00` to `y39`, so each can be scrolled to the last place.
    `f14` is also under `z`, under the root `a`, which sorts before `f00`, so its column draws that path first.
    """
    pairs = [
        *itertools.pairwise(FORK_CHAIN),
        ("f09", "s10"),
        *(("f14", f"x{n}") for n in range(10)),
        *(("s10", f"y{n:02}") for n in range(40)),
        ("a", "z"),
        ("z", "f14"),
    ]
    names = list(dict.fromkeys(name for pair in pairs for name in pair))
    entities = [(f"{EX}/{name}", EntityType.CLASS) for name in names]
    edges = [(f"{EX}/{child}", SUB_CLASS, f"{EX}/{parent}") for parent, child in pairs]
    labels: dict[str, tuple[str | None, str | None]] = {f"{EX}/{name}": (name, None) for name in names}
    return serve_stage(live_server, derived_stage(entities, names=labels, edges=edges))


@pytest.fixture(scope="session")
def forked(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_forked`'s live server, shared."""
    return shared_server(serve_forked)


def test_squashed_rows_below_open_root(page: Page, deep: LiveServer) -> None:
    """Check that rows squash below the root that's stuck when an earlier root, scrolled away, is open too (#294).

    On a tree page with `b00` open above `deep`'s chain.
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, deep, "tree-page", also_open=["b00"])
    scroll_row_to(squash, squash.rows[20], squash.top + squash.last * squash.height)
    check_stack(page, squash, 20)
    expect_marker(page, 20 - squash.last + 1)


def test_squashed_column_below_open_root(page: Page, forked: LiveServer) -> None:
    """Check that a column's rows squash when its entity has several parents, each drawn from an open root (#294).

    `f14`'s column draws its path from `a` first, scrolled away, and then its own, which squashes.
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, forked, "column", names=FORK_CHAIN, size=NARROW)  # the box its least height
    expect(hierarchy_column(page).get_by_role("treeitem", name="a", exact=True)).to_have_attribute(
        "aria-expanded", "true"
    )
    deepest = deepest_across(squash)
    assert deepest > squash.last  # so it squashes
    check_stack(page, squash, deepest)
    expect(page.locator(".tree-squash")).to_have_count(1)


@pytest.mark.parametrize("scope", ["tree-page", "column"])
def test_squashed_row_focused(page: Page, deep: LiveServer, scope: str) -> None:
    """Check that an item moved to while hidden under the squashed levels' marker is shown (#294).

    Down from the root's item to the first hidden level's; up from the first of the closest rows to its parent, under
    the marker; the first hidden level's item focused, as the roving item is when the focus comes back to the tree;
    and a click on the marker, which moves to the first hidden level's, though it has the focus already. Each time the
    tree scrolls, fewer levels are squashed, and the item is drawn, not covered, and still focused.
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, deep, scope)
    names, height = squash.names, squash.height
    squashed = len(names) - squash.last  # hidden under the marker, with the last row a pixel short of the last place
    marker = page.locator(".tree-squash")
    cases = [
        (names[1], names[0], "ArrowDown"),
        (names[squashed], names[squashed + 1], "ArrowUp"),
        (names[1], None, "focus"),
        (names[1], None, "click"),
    ]
    for name, start, key in cases:
        scroll_row_to(squash, squash.rows[-1], squash.top + squash.last * height - 1)
        expect_marker(page, sum(squash.levels[1 : squashed + 1]))
        item = tree_item(page, name)
        assert not item.evaluate(HIT)
        if key == "click":
            marker.click()
        elif key == "focus":
            item.focus()
        else:
            assert start is not None
            tree_item(page, start).focus()
            page.keyboard.press(key)
        expect(item).to_be_focused()
        page_until(page, lambda: item.evaluate(HIT), "the focused item to be shown")  # noqa: B023
        expect(marker.filter(has_text=f"… {sum(squash.levels[1 : squashed + 1])} levels")).to_have_count(0)
        expect(item).to_be_focused()


@pytest.mark.parametrize("scope", ["tree-page", "column"])
def test_squashed_row_toggle_inert(page: Page, deep: LiveServer, scope: str) -> None:
    """Check that the strip of the marker's row's toggle left of the marker takes no clicks (#294).

    Its node, hidden under the marker, stays open and isn't moved to, so the tree doesn't scroll under the pointer.
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, deep, scope)
    expect_marker(page, sum(squash.levels[1 : len(squash.names) - squash.last + 1]))
    toggle = box(tree_toggle(page, squash.names[1]))
    assert not on_top(page, toggle["x"] + 1, squash.top + 1.5 * squash.height, ".tree-squash")
    page.mouse.click(toggle["x"] + 1, squash.top + 1.5 * squash.height)
    item = tree_item(page, squash.names[1])
    expect(item).to_have_attribute("aria-expanded", "true")
    expect(item).not_to_be_focused()
    expect_marker(page, sum(squash.levels[1 : len(squash.names) - squash.last + 1]))


@NO_JS
@pytest.mark.parametrize("scope", ["tree-page", "column"])
def test_stuck_rows_without_javascript(page: Page, deep: LiveServer, scope: str) -> None:
    """Check that, without JavaScript, open rows stack by depth, the deeper ones sharing the last place, unsquashed.

    On a tree page and in the column, scrolled to the foot: each covers its parent's in the last place, so the deepest
    is shown, and there's no marker (#294).
    """
    squash = squash_page(page, deep, scope)
    for index, row in enumerate(squash.rows):
        assert abs(box(row)["y"] - (squash.top + min(index, squash.last) * squash.height)) < 0.5, squash.names[index]
    assert tree_item(page, squash.names[-1]).evaluate(HIT)
    expect(page.locator(".tree-squash")).to_have_count(0)


def test_squashed_rows_follow_tree(page: Page, deep: LiveServer) -> None:
    """Check that the rows squash afresh as a node opens or closes, with no scroll (#294).

    On a tree page with `d29` closed, its parent's row partly pushed out by it, the last open: opened, its children
    fetched, it comes into the last place, and one more level squashes; closed, as before.
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, deep, "tree-page", names=DEEP_NAMES[:-1], size={"width": 1280, "height": 260})
    y = squash.top + (squash.last - 1) * squash.height - 2  # so `d29` comes in at the last place's top or above
    scroll_row_to(squash, squash.rows[-1], y)
    assert abs(squash.rows[-1].evaluate(NATURAL_TOP) - y) <= 1
    squashed = DEEP - 2 - squash.last + 1  # with `d28` across the last place
    expect_marker(page, squashed)
    item = tree_item(page, DEEP_NAMES[-1])
    item.evaluate("(item) => item.focus({preventScroll: true})")  # not below the rows stuck above it, its scroll margin
    page.keyboard.press("ArrowRight")
    expect(item).to_have_attribute("aria-expanded", "true")
    opened = squash._replace(
        names=DEEP_NAMES, levels=[1] * DEEP, ids=[*squash.ids, *tree_item_ids(page, DEEP_NAMES[-1:])]
    )
    check_stack(page, opened, DEEP - 1)
    expect_marker(page, squashed + 1)
    page.keyboard.press("ArrowLeft")
    expect(item).to_have_attribute("aria-expanded", "false")
    expect_marker(page, squashed)


def test_squashed_rows_subtree_end(page: Page, forked: LiveServer) -> None:
    """Check the squashed rows as an open subtree several levels deep ends, and an open sibling comes in (#294).

    With `f14` in the last place, the levels down to it are squashed. As its subtree ends, they stay so, its rows
    pushed out, and the sibling `s10` isn't covered. Once it has ended, and its rows have gone, the levels down to
    `s10`, in the last place, are squashed.
    """
    page.emulate_media(reduced_motion="reduce")
    chain = FORK_CHAIN
    squash = squash_page(page, forked, "tree-page", names=[*chain, "s10"])
    last, height = squash.top + squash.last * squash.height, squash.height
    scroll_row_to(squash, squash.rows[14], last)
    check_stack(page, squash._replace(names=chain, levels=[1] * 15, ids=squash.ids[:15]), 14)
    scroll_row_to(squash, squash.rows[15], last + height / 2)
    expect_marker(page, 14 - squash.last + 1)
    assert tree_item(page, "s10").evaluate(HIT)
    scroll_row_to(squash, squash.rows[15], last - 5 * height)
    sibling = squash._replace(names=[*chain[:10], "s10"], levels=[1] * 11, ids=[*squash.ids[:10], squash.ids[15]])
    check_stack(page, sibling, 10)


UNDER_ANCESTORS = """async (x) => {
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));  // rolled, and drawn
  const rows = [...document.querySelectorAll('.tree li:has(> [role="group"]:not([hidden])) > .tree-row')];
  const boxes = rows.map((row) => row.getBoundingClientRect());
  const name = (row) => row.querySelector('[role="treeitem"]').textContent.trim();
  const wrong = [];
  let overlaps = 0;
  for (let y = Math.min(...boxes.map((at) => at.top)); y < Math.max(...boxes.map((at) => at.bottom)); y += 2) {
    // The rows across the point, 1px clear of their edges, where hit testing may be a pixel off.
    const across = rows.filter((row, index) => {
      const at = boxes[index];
      return at.left < x && x < at.right && at.top + 1 < y && y < at.bottom - 1;
    });
    const hit = document.elementFromPoint(x, y)?.closest(".tree-row");
    for (const row of across) {
      for (const deeper of across) {
        if (deeper !== row && row.parentElement.contains(deeper)) {
          overlaps++;
          if (hit === deeper) {
            wrong.push(`${name(deeper)} over ${name(row)} at ${y}`);
          }
        }
      }
    }
  }
  return [overlaps, wrong];
}"""
"""Return, two frames after a scroll, down the open rows at a distance across the window, how often a row overlaps one
of its descendants', and where a descendant's is drawn over it."""


def test_squashed_rows_pushed_out_under_ancestors(page: Page, forked: LiveServer) -> None:
    """Check that an open subtree's rows, several levels deep, pushed out as it ends, go under their ancestors' (#294).

    As `f14`'s subtree ends, a step at a time, the rows of `f10` to `f14` are pushed out together, and pass under the
    rows of their ancestors, those seven or more levels deep included, which share a layer without JavaScript.
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, forked, "tree-page", names=[*FORK_CHAIN, "s10"])
    last, height = squash.top + squash.last * squash.height, squash.height
    x = box(squash.rows[14])["x"] + 40  # across all of the chain's rows
    overlaps = 0
    for steps in [0.75, 0.5, 0.25, 0, -0.5, -1, -1.5, -2, -3, -4, -5]:
        scroll_row_to(squash, squash.rows[15], last + steps * height)
        found, wrong = page.evaluate(UNDER_ANCESTORS, x)
        assert not wrong, steps
        overlaps += found
    assert overlaps  # so rows did pass under their ancestors'


def test_squashed_rows_resized(page: Page, deep: LiveServer) -> None:
    """Check that a tree page's squashed rows squash afresh when the navigation bar wraps, moving where they stick.

    (#294)
    """
    page.emulate_media(reduced_motion="reduce")
    squash = squash_page(page, deep, "tree-page")
    scroll_row_to(squash, squash.rows[12], squash.top + squash.last * squash.height)
    check_stack(page, squash, 12)
    page.set_viewport_size(WRAPPED_BAR)
    # Not for the bar to grow: the rows move only once a script has seen it grow.
    page_until(page, lambda: box(squash.rows[0])["y"] > squash.top, "the rows to move down as the bar wraps")
    moved = squash._replace(top=box(squash.rows[0])["y"])
    check_stack(page, moved, deepest_across(moved))


def test_squashed_rows_printed(page: Page, deep: LiveServer) -> None:
    """Check that printed, where trees are drawn whole, the squashed levels' marker is hidden (#294)."""
    squash_page(page, deep, "tree-page")
    marker = page.locator(".tree-squash")
    expect(marker).to_be_visible()
    page.emulate_media(media="print")
    expect(marker).to_be_hidden()


@pytest.fixture(scope="session")
def punned_deep(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_punned`'s live server, shared, `pun` 12 levels deep in each of its trees."""
    return shared_server(functools.partial(serve_punned, depth=12))


def test_squashed_rows_several_trees(page: Page, punned_deep: LiveServer) -> None:
    """Check that each of a punned IRI's trees in the column squashes on its own, with its own marker (#294).

    Each scrolled to its foot has one; one scrolled back to its top rolls its levels out, and leaves the other's.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{punned_deep.url}/pun")
    scrollers = hierarchy_column(page).locator(".hierarchy-scroller")
    expect(scrollers).to_have_count(2)
    for scroller in scrollers.all():
        scroller.evaluate("(each) => { each.scrollTop = each.scrollHeight; }")
    for scroller in scrollers.all():
        expect(scroller.locator(".tree-squash")).to_have_text("… 6 levels")
    scrollers.first.evaluate("(each) => { each.scrollTop = 0; }")
    expect(scrollers.first.locator(".tree-squash")).to_have_count(0)
    expect(scrollers.last.locator(".tree-squash")).to_have_text("… 6 levels")


# The trees' counts and bars (#291, DESIGN.md §2.9 "Counts" and "Bars")

BARS_KEY = "browl.treeBars"
"""Where `static/tree-bars.js` remembers the "Descendants" chip."""

BARS_START_KEY = "browl.treeBarsStart"
"""Where `static/tree-bars.js` remembers where the bars start."""

TREE_OPEN = open_query("Top", "Left", "Bottom")
"""The query that opens `Top`, its child `Left`, and its child `Bottom`."""

LONGEST_BAR = 12 * 16
"""The longest bar in a wide window (`--tree-bar-most`), in px."""

BARS_FADE = 32
"""How far before the bars text starts to fade (`--tree-bars-fade`), in px."""

BARS_FURTHEST = 25 * 16
"""The furthest the bars start by default (`static/tree-bars.js`), in px."""

PLACES = """() => {
    const root = document.documentElement;
    const items = [...document.querySelectorAll("[role=treeitem]")].map((item) => item.getBoundingClientRect());
    return [root.scrollWidth, root.scrollHeight, ...items.flatMap(({x, y, width, height}) => [x, y, width, height])];
}"""
"""Return the page's size and every tree item's place, to compare."""


def counts_of(item: Locator, form: str = "short") -> Locator:
    """Return a tree item's numbers of children and descendants, in short or in full."""
    return tree_row(item).locator(f":scope > .tree-counts:not(.tree-usages) > .tree-{form}")


def point_at(page: Page, locator: Locator) -> None:
    """Move the mouse to an element's middle, though another may take its place there."""
    at = box(locator)
    page.mouse.move(at["x"] + at["width"] / 2, at["y"] + at["height"] / 2)


def bars_chip(page: Page, name: str = "Descendants") -> Locator:
    """Return a chip of a tree page's "Bars" box."""
    return page.get_by_role("group", name="Bars", exact=True).get_by_role("checkbox", name=name, exact=True)


def bars_scale(page: Page, name: str) -> Locator:
    """Return an option of a tree page's bars' scale."""
    return page.get_by_role("group", name="Bars' scale").get_by_role("radio", name=name)


def bars_handle(page: Page) -> Locator:
    """Return the handle that moves a tree page's bars."""
    return page.get_by_role("separator", name="Bars' position")


def rows_left(page: Page) -> float:
    """Return where a tree page's rows start in the window: its tree's left, past its padding."""
    left: float = page.locator(".tree").evaluate(
        "(tree) => tree.getBoundingClientRect().left + parseFloat(getComputedStyle(tree).paddingLeft)"
    )
    return left


def rename(item: Locator, name: str) -> None:
    """Give a tree item another name, on the page alone."""
    item.locator("bdi").first.evaluate("(each, name) => { each.textContent = name; }", name)


def bar_of(item: Locator) -> dict[str, float]:
    """Return a tree item's bar's left and right, from its rows' left unscrolled, and whether it shows, as 1 or 0."""
    found: dict[str, float] = tree_row(item).evaluate("""(row) => {
        const count = row.querySelector(":scope > .tree-counts > .tree-short > .tree-descendants > span");
        const style = getComputedStyle(count, "::before");
        const tree = row.closest(".tree");
        const start = tree.getBoundingClientRect().left + parseFloat(getComputedStyle(tree).paddingLeft) + scrollX;
        const left = count.getBoundingClientRect().left + parseFloat(style.left) - start;
        return {left, right: left + parseFloat(style.width), shown: Number(style.visibility === "visible")};
    }""")
    return found


def pinned_count(item: Locator) -> Locator:
    """Return a tree item's descendant count on its bar, which stays put in the window."""
    return counts_of(item).locator(".tree-descendants > span")


def bars_start(page: Page, root: str = "Top") -> float:
    """Return where a tree page's bars start, from its rows' left, read from a root's."""
    return bar_of(tree_item(page, root))["left"]


def drag(page: Page, handle: Locator, by: float) -> None:
    """Drag a handle sideways."""
    at = box(handle)
    x, y = at["x"] + at["width"] / 2, at["y"] + 10
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + by, y, steps=4)
    page.mouse.up()


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("path", [f"/_browl/tree/classes?{TREE_OPEN}", "/Bottom"], ids=["tree-page", "column"])
def test_tree_counts(page: Page, trees: LiveServer, path: str, width: int) -> None:
    """Check that counts are beside the names, exact, abbreviated, and on a tree page, spelled out when pointed at.

    That's in place, whether their node is open or closed, and moves nothing else. The hierarchy column's stay as they
    are. Assistive technology gets the full wording alone.
    """
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{trees.url}{path}")
    within = page.locator("main") if "tree" in path else hierarchy_column(page)
    for name, short, full in (
        ("Top", "3 ch · 1,257 desc", "3 children · 1,257 descendants"),
        ("Bottom", "1 ch · 1 desc", "1 child · 1 descendant"),
    ):
        item = tree_item(within, name).first
        item.scroll_into_view_if_needed()
        expect(counts_of(item)).to_have_text(short, use_inner_text=True)
        expect(counts_of(item)).to_have_css("opacity", "1")
        expect(counts_of(item, "full")).to_have_css("opacity", "0")
        expect(item).to_have_accessible_description(full)
        snapshot = tree_row(item).aria_snapshot()
        assert " ch" not in snapshot.replace(" child", "")
        named, counted = box(item), box(counts_of(item))
        assert 4 < counted["x"] - (named["x"] + named["width"]) < 14
        before = page.evaluate(PLACES)
        point_at(page, counts_of(item))
        expect(tree_row(item).locator(".tree-counts:hover")).to_have_count(1)
        spelled_out = "tree" in path
        expect(counts_of(item, "full")).to_have_css("opacity", str(int(spelled_out)))
        expect(counts_of(item)).to_have_css("opacity", str(int(not spelled_out)))
        expect(counts_of(item, "full")).to_have_text(full, use_inner_text=True)
        assert abs(box(counts_of(item, "full"))["x"] - counted["x"]) < 1
        assert page.evaluate(PLACES) == before
        page.mouse.move(0, 0)
    expect(tree_row(tree_item(within, "Deep").first).locator(".tree-counts")).to_have_count(0)  # a leaf


USAGES_KEY = "browl.treeUsages"
"""Where `static/tree-usages.js` remembers whether usage counts show: the "Usages" chip."""


CLICK_TAKEN = """(link, modifier) => {
    let taken;
    const last = (event) => { taken = event.defaultPrevented; event.preventDefault(); }; // so nothing opens
    window.addEventListener("click", last, {once: true});
    link.dispatchEvent(new MouseEvent("click", {bubbles: true, cancelable: true, [modifier]: true}));
    return taken;
}"""
"""Click a link with a modifier key held, and return whether a script kept the browser from following it."""

PREPARING = "Usage counts are being prepared. Reload to see them."
"""The note while the usage table is built."""


USAGES = {f"{EX}/{name}": counts for name, counts in USAGE_COUNTS.items()}
"""How many usages each entity of `serve_usages` has, and how many of them are property axioms."""


def serve_usages(live_server: Callable[[FastAPI], OwnServer], ready: bool = True) -> OwnServer:
    """Return a live server with `tests.test_property_usages`' hierarchies loaded, and its usage table, unless told."""
    server = serve_stage(live_server, usages_stage())
    if ready:
        build_usages(server)
    return server


def build_usages(server: OwnServer, counts: Mapping[str, tuple[int, int]] = USAGES) -> None:
    """Give a server its usage table, with `serve_usages`' counts, unless others are given."""
    write_usage_counts(server.app, counts)
    server.call(server.app.state.usage_tables.start(server.app.state.jobs.state.ready_generation, ()))


@pytest.mark.parametrize("path", [PROPERTY_TREE, "/leaf"], ids=["tree-page", "column"])
def test_usage_counts(page: Page, live_server: Callable[[FastAPI], OwnServer], path: str) -> None:
    """Check that usage counts show only while they're turned on, to assistive technology too, from the first paint.

    They're beside the names, after the other counts, but on a tree page, on their bars. The full sentence never shows
    in the page: on a tree page alone, it's a count's tooltip, which its item's description doesn't repeat.
    """
    server = serve_usages(live_server)
    page.goto(f"{server.url}{path}")
    parent, leaf = tree_item(page, "part"), tree_item(page, "leaf")
    cells = page.locator(".tree-usages > *")
    expect(cells).not_to_have_count(0)
    assert not any(cell.is_visible() for cell in cells.all())
    expect(parent).to_have_accessible_description("6 children · 6 descendants")
    expect(leaf).to_have_accessible_description("")
    places = page.evaluate(PLACES)
    page.evaluate("document.querySelectorAll('.tree-usages').forEach((each) => each.remove())")
    assert page.evaluate(PLACES) == places  # hidden, they take no room

    remember(page, {USAGES_KEY: True})
    page.reload()
    on_bars = path == PROPERTY_TREE
    parent_full = "21,422 usages (not counting 58 property axioms)"
    expect(parent).to_have_accessible_description(f"6 children · 6 descendants{' ' if on_bars else ' · '}{parent_full}")
    expect(leaf).to_have_accessible_description("173 usages (not counting 1 property axiom)")
    short = tree_row(leaf).locator(".tree-usages > .tree-short")
    expect(short).to_have_text("173 uses", use_inner_text=True)
    count = short.locator(".tree-usages-rail > span")
    expect(count).to_be_visible()
    expect(count).to_have_css("color", token_color(page, "tree-bar-count" if on_bars else "muted"))
    expect(tree_row(parent).locator(".tree-usages > .tree-short")).to_have_text(
        "21,422 uses" if on_bars else "· 21,422 uses", use_inner_text=True
    )
    point_at(page, count)
    expect(tree_row(leaf).locator(":scope:hover")).to_have_count(1)
    expect(tree_row(leaf).locator("[title]:hover")).to_have_count(int(on_bars))
    full = tree_row(leaf).locator(".tree-usages > .tree-full")
    expect(full).to_have_css("opacity", "0")
    expect(count).to_have_attribute("title", "173 usages (not counting 1 property axiom)")
    expect(count.locator(".tree-word")).to_have_css("visibility", "hidden" if on_bars else "visible")  # spelled out

    page.evaluate(f"localStorage.setItem('{USAGES_KEY}', 'false')")  # as another page would
    page.evaluate(f"window.dispatchEvent(new StorageEvent('storage', {{key: '{USAGES_KEY}'}}))")
    expect(count).to_be_hidden()
    expect(leaf).to_have_accessible_description("")


def test_usage_counts_hash_entity(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that usage counts show in the column of a hash property's page, which the hash-IRI script moves in."""
    iri, parent = f"{EX}/v#h", f"{EX}/top"
    entities = [(each, EntityType.OBJECT_PROPERTY) for each in (iri, parent)]
    names = {iri: ("h", None), parent: ("top", None)}
    server = serve_stage(live_server, derived_stage(entities, names=names, edges=[(iri, SUB_PROPERTY, parent)]))
    build_usages(server, {iri: (5, 0)})
    remember(page, {USAGES_KEY: True})
    page.goto(f"{server.url}/v#h")
    item = tree_item(hierarchy_column(page), "h")
    expect(item).to_have_accessible_description("5 usages")
    expect(tree_row(item).locator(".tree-usages > .tree-short")).to_have_text("5 uses", use_inner_text=True)
    expect(tree_row(item).locator(".tree-usages-rail > span")).to_be_visible()


@pytest.mark.parametrize("path", [PROPERTY_TREE, "/leaf"], ids=["tree-page", "column"])
def test_usage_counts_preparing(page: Page, live_server: Callable[[FastAPI], OwnServer], path: str) -> None:
    """Check that the note that the counts aren't ready shows only while they're on, and its link reloads the page.

    With a modifier key, which may open the link elsewhere, a click on it is left to the browser.
    """
    server = serve_usages(live_server, ready=False)
    page.goto(f"{server.url}{path}")
    note = page.locator(".tree-usages-note")
    expect(note).to_have_count(1)
    expect(note).to_be_hidden()
    remember(page, {USAGES_KEY: True})
    page.reload()
    expect(note).to_be_visible()
    expect(note).to_have_text("Usage counts are being prepared. Reload to see them.", use_inner_text=True)
    tree = box(page.locator(".tree" if path == PROPERTY_TREE else ".hierarchy-box"))
    if path == PROPERTY_TREE:
        assert box(note)["y"] + box(note)["height"] <= tree["y"]
    else:
        assert box(note)["y"] >= tree["y"] + tree["height"]
    link = note.get_by_role("link", name="Reload")
    for modifier in ("ctrlKey", "metaKey", "shiftKey", "altKey"):
        assert not link.evaluate(CLICK_TAKEN, modifier), modifier
    build_usages(server)
    link.click()
    expect(tree_item(page, "leaf")).to_have_accessible_description("173 usages (not counting 1 property axiom)")
    expect(note).to_have_count(0)
    assert page.evaluate("performance.getEntriesByType('navigation')[0].type") == "reload"  # so it keeps one's place


def test_column_siblings_counts_ready_late(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that rows added to the column once the counts are ready show none while its note says they aren't."""
    server = serve_usages(live_server, ready=False)
    remember(page, {USAGES_KEY: True})
    page.goto(f"{server.url}/leaf")
    note = page.locator(".tree-usages-note")
    expect(note).to_be_visible()
    build_usages(server)
    column = hierarchy_column(page)
    column.get_by_role("treeitem", name="Show its siblings").click()
    single = tree_item(column, "single")
    cell = tree_row(single).locator(".tree-usages > .tree-short")
    expect(cell).to_have_count(1)
    expect(cell).to_be_hidden()
    expect(single).to_have_accessible_description("")
    note.get_by_role("link", name="Reload").click()
    expect(note).to_have_count(0)
    column.get_by_role("treeitem", name="Show its siblings").click()
    expect(cell).to_be_visible()


CHIP_STATES = [(True, False), (False, True), (True, True)]
"""Whether the "Descendants" and "Usages" chips are on, but for neither."""

COLUMN_GAP = 12
"""The room between a tree page's two columns' longest bars, in px."""


def usage_on_bar(item: Locator, form: str = "short") -> Locator:
    """Return a tree item's usage count on its bar, in short or in full."""
    return tree_row(item).locator(f":scope > .tree-usages > .tree-{form} .tree-usages-rail > span")


def bar_box(count: Locator) -> dict[str, float]:
    """Return the left and width of a count's bar, in the window."""
    found: dict[str, float] = count.evaluate("""(each) => {
        const style = getComputedStyle(each, "::before");
        return {left: each.getBoundingClientRect().left + parseFloat(style.left), width: parseFloat(style.width)};
    }""")
    return found


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize(("width", "alone", "both"), [(1280, 192, 144), (375, 112.5, 80)], ids=["wide", "phone"])
def test_bar_columns(
    page: Page,
    live_server: Callable[[FastAPI], OwnServer],
    scheme: ColorScheme,
    width: int,
    alone: float,
    both: float,
) -> None:
    """Check each chip's column, alone and with the other's: their bars' lengths, places, colors and exact counts.

    Each is on its own scale. Both are narrower, and fit in the window. No row's height or place changes. A statistic
    that's off is beside the name, for the descendants, or not shown, for the usages.
    """
    server = serve_usages(live_server)
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{server.url}{PROPERTY_TREE}")
    part, leaf, none = (tree_item(page, name) for name in ("part", "leaf", "none"))
    heights = "() => [...document.querySelectorAll('.tree-row')].map((row) => row.getBoundingClientRect().height)"
    plain = page.evaluate(heights)
    text = token_color(page, "tree-bar-count")
    for descendants, usages in CHIP_STATES:
        bars_chip(page).set_checked(descendants, force=True)  # visually hidden, under its label
        bars_chip(page, "Usages").set_checked(usages, force=True)
        assert page.evaluate(heights) == plain
        longest = both if descendants and usages else alone
        starts = box(bars_handle(page))["x"] + 9
        expect(counts_of(part)).to_have_text(
            re.compile(r"^6 ch\s*6 desc$" if descendants else "^6 ch · 6 desc$"), use_inner_text=True
        )
        shown = []
        if descendants:
            shown.append((pinned_count(part), "descendants", 1.0))
        else:
            expect(counts_of(part).locator(".tree-descendants")).to_have_css("color", token_color(page, "muted"))
        if usages:
            shown += [(usage_on_bar(part), "usages", 1.0), (usage_on_bar(leaf), "usages", 173 / 21_422)]
            expect(usage_on_bar(part)).to_have_text("21,422 uses", use_inner_text=True)
            expect(usage_on_bar(leaf)).to_have_text("173 uses", use_inner_text=True)
            assert tree_row(none).locator(".tree-usages").text_content() == ""
        else:
            assert not any(each.is_visible() for each in page.locator(".tree-usages > *").all())
        for count, column, share in shown:
            left = starts + (longest + COLUMN_GAP if descendants and column == "usages" else 0)
            bar = bar_box(count)
            assert abs(bar["left"] - left) < 1, column
            assert abs(bar["width"] - max(2, share * longest)) < 0.5, column
            assert bar["left"] + longest <= width - 32 + 0.5
            at = box(count)
            assert at["x"] + at["width"] <= width - 32 + 0.5
            color = count.evaluate("(each) => getComputedStyle(each, '::before').backgroundColor")
            assert color == token_color(page, f"tree-{column}-bar")
            expect(count).to_have_css("color", text)
            assert contrast(painted(page, text), painted(page, color)) >= 4.5
            assert contrast(painted(page, token_color(page, "fg")), painted(page, color)) >= 4.5  # pointed at


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_bar_columns_drawn(page: Page, live_server: Callable[[FastAPI], OwnServer], scheme: ColorScheme) -> None:
    """Check in a screenshot that both columns' bars have their colors, to their ends.

    A descendant count too long for its column, in red to tell it apart, shows over the usages' column.
    """
    server = serve_usages(live_server)
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.goto(f"{server.url}{PROPERTY_TREE}")
    part = tree_item(page, "part")
    descendants, usages = pinned_count(part), usage_on_bar(part)
    page.mouse.move(0, 0)
    places = []
    for count in (descendants, usages):  # each has the most, so its bar is the longest
        at, bar = box(count), bar_box(count)
        middle, end = round(at["y"] + at["height"] / 2), round(bar["left"] + bar["width"])
        places.append([end - 14, middle - 4, end - 4, middle + 4])
    _, colors = png_colors(page, page.screenshot(), places)
    surface = token_color(page, "surface")
    for name, found in zip(("descendants", "usages"), colors, strict=True):
        assert bytes(found["darkest"]).hex() == painted(page, surface, token_color(page, f"tree-{name}-bar"))[1:], name

    descendants.evaluate("(each) => { each.textContent = '1,234,567 desc '.repeat(3); each.style.color = '#f00'; }")
    at, start = box(descendants), bar_box(usages)["left"]
    reach = at["x"] + at["width"]
    assert reach > start + 40
    place = [math.ceil(start), math.ceil(at["y"]), math.floor(reach), math.floor(at["y"] + at["height"])]
    assert red_in(page, place)[0] > 20


@pytest.mark.parametrize("closed", [False, True])
def test_long_count_phone(page: Page, live_server: Callable[[FastAPI], OwnServer], closed: bool) -> None:
    """Check that a count of six figures, on a phone with both chips on, passes its column's end by a letter at most.

    That's all that's cut of it if no row is wider than the window, as while the tree is closed.
    """
    server = serve_stage(live_server, usages_stage())
    build_usages(server, {f"{EX}/part": (214_220, 0)})
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(f"{server.url}{PROPERTY_TREE}{f'?closed={EX}/part' if closed else ''}")
    count = usage_on_bar(tree_item(page, "part"))
    expect(count).to_have_text("214,220 uses", use_inner_text=True)
    end = box(count)["x"] + box(count)["width"]
    rail = box(tree_row(tree_item(page, "part")).locator(".tree-usages > .tree-short > .tree-usages-rail"))
    assert end <= 375 - 32 + 5
    assert end - (rail["x"] + rail["width"]) <= (5 if closed else 0)


def test_counts_row_height(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that a row's height doesn't depend on its counts, whichever chips are on, in a font whose rounding differs.

    In Arial, or on Linux, DejaVu Sans, Chromium's line for text as small as the counts reaches lower than the names'.
    """
    server = serve_usages(live_server)
    heights = "() => [...document.querySelectorAll('.tree-row')].map((row) => row.getBoundingClientRect().height)"
    found = {}
    for query in ("", f"?closed={EX}/part"):  # the leaves, below their open parent, and it closed, with counts
        page.goto(f"{server.url}{PROPERTY_TREE}{query}")
        page.add_style_tag(content=":root { --font-text: Arial }")
        for chips in [(False, False), *CHIP_STATES]:
            for name, on in zip(("Descendants", "Usages"), chips, strict=True):
                bars_chip(page, name).set_checked(on, force=True)
            rows = page.evaluate(heights)
            found[query, chips] = {round(height, 3) for height in (rows if query else rows[1:])}
    assert len(set().union(*found.values())) == 1, found


def test_bar_columns_log(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that the scale applies to both columns, and is offered while either chip is on."""
    server = serve_usages(live_server)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    scale = page.locator(".tree-bars-scale")
    expect(scale).to_be_hidden()
    for descendants, usages in CHIP_STATES:
        bars_chip(page).set_checked(descendants, force=True)
        bars_chip(page, "Usages").set_checked(usages, force=True)
        expect(scale).to_be_visible()
    bars_scale(page, "Log").check(force=True)
    share = math.log1p(173) / math.log1p(21_422)
    assert abs(bar_box(usage_on_bar(tree_item(page, "leaf")))["width"] - share * 144) < 0.5
    assert abs(bar_box(pinned_count(tree_item(page, "part")))["width"] - 144) < 0.5


def test_bar_chips_by_tree(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check each kind of tree's chips, and that the ones it lacks, though on elsewhere, give it no column."""
    server = serve_usages(live_server)
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.set_viewport_size(WIDE)
    for slug, chips in (
        ("object-properties", ["Descendants", "Usages"]),
        ("classes", ["Descendants"]),
        ("data-properties", ["Usages"]),
        ("annotation-properties", ["Usages"]),
    ):
        page.goto(f"{server.url}/_browl/tree/{slug}")
        expect(page.locator(".tree-bars-chip")).to_have_text(chips)
        expect(page.locator("html")).to_have_attribute("data-tree-columns", " ".join(chips).lower())
        expect(bars_handle(page)).to_be_visible()
    note = usage_on_bar(tree_item(page, "note1"))
    expect(note).to_have_text("40 uses", use_inner_text=True)
    assert abs(bar_box(note)["left"] - box(bars_handle(page))["x"] - 9) < 1  # in the first place
    assert abs(bar_box(note)["width"] - LONGEST_BAR) < 0.5


def test_bar_chips_keyboard(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that chips are checkboxes in a group, off at first, toggled by Space, with a ring, and drawn as such.

    One that's on is filled, and has a check mark in place of its square, and is no wider.
    """
    server = serve_usages(live_server)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    page.locator("h1").click()
    for name in ("Descendants", "Usages"):
        chip = bars_chip(page, name)
        label, key = page.locator(".tree-bars-chip", has_text=name), f"tree-{name.lower()}-bar"
        expect(chip).not_to_be_checked()
        mark = "(each) => getComputedStyle(each.querySelector('.tree-bars-key'), '::after').content"
        assert label.evaluate(mark) == "none"
        expect(label.locator(".tree-bars-key")).to_have_css("background-color", token_color(page, key))
        before = box(label)
        chip.focus()
        page.keyboard.press("Space")
        expect(chip).to_be_checked()
        expect(chip).to_be_focused()
        expect(label).to_have_css("outline-style", "solid")
        expect(label).to_have_css("background-color", token_color(page, key))
        assert label.evaluate(mark) != "none"
        assert box(label) == before
    page.keyboard.press(tab_key(page))
    expect(bars_scale(page, "Linear")).to_be_focused()
    group = page.locator(".tree-bars-box").aria_snapshot()
    assert group.startswith('- group "Bars"')
    assert 'checkbox "Usages" [checked]' in group


def test_bar_choices_remembered(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that each chip and the scale are kept across pages and visits, and followed by another tab and the column.

    The column has the usage counts as text, with no box or bars.
    """
    server = serve_usages(live_server)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    other = page.context.new_page()
    other.goto(f"{server.url}{PROPERTY_TREE}")
    expect(bars_chip(other, "Usages")).not_to_be_checked()
    bars_chip(page, "Usages").check(force=True)
    bars_scale(page, "Log").check(force=True)
    expect(bars_chip(other, "Usages")).to_be_checked()
    expect(usage_on_bar(tree_item(other, "leaf"))).to_be_visible()
    other.goto(f"{server.url}/_browl/tree/annotation-properties")
    expect(bars_chip(other, "Usages")).to_be_checked()
    expect(bars_scale(other, "Log")).to_be_checked()
    other.goto(f"{server.url}/leaf")
    leaf = tree_item(hierarchy_column(other), "leaf")
    count = tree_row(leaf).locator(".tree-usages > .tree-short")
    expect(count).to_have_text("173 uses", use_inner_text=True)
    expect(count.locator(".tree-usages-rail")).to_have_css("color", token_color(other, "muted"))
    expect(count.locator(".tree-usages-rail")).to_have_css("position", "static")
    expect(other.locator(".tree-bars-box, .tree-bars-handle")).to_have_count(0)
    page.reload()
    expect(bars_chip(page)).not_to_be_checked()
    expect(bars_chip(page, "Usages")).to_be_checked()
    bars_chip(page, "Usages").uncheck(force=True)
    expect(count).to_be_hidden()  # in the other tab
    assert remembered(page, USAGES_KEY) == "false"


def test_bar_columns_move_together(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that the one handle moves both columns, as it's dragged and once it's let go, until both just fit."""
    server = serve_usages(live_server)
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    part = tree_item(page, "part")
    counts = [pinned_count(part), usage_on_bar(part)]
    handle = bars_handle(page)
    expect(handle).to_have_count(1)
    before, at = [box(each)["x"] for each in counts], box(handle)
    page.mouse.move(at["x"] + 4, at["y"] + 10)
    page.mouse.down()
    page.mouse.move(at["x"] + 64, at["y"] + 10, steps=4)
    for _ in range(2):  # dragging, and after
        assert [box(each)["x"] - was for each, was in zip(counts, before, strict=True)] == pytest.approx(
            [60, 60], abs=1
        )
        page.mouse.up()
    drag(page, handle, 900)  # as far as it goes
    assert abs(box(counts[1])["x"] + 144 - (WIDE["width"] - 32)) <= 1


@pytest.mark.parametrize(("descendants", "usages"), CHIP_STATES)
def test_bar_columns_pointed_at(
    page: Page, live_server: Callable[[FastAPI], OwnServer], descendants: bool, usages: bool
) -> None:
    """Check that a count on its bar is spelled out in its place, moving nothing, and that covered names show whole."""
    server = serve_usages(live_server)
    remember(page, {BARS_KEY: descendants, USAGES_KEY: usages, BARS_START_KEY: 80})
    page.set_viewport_size({"width": 700, "height": 700})
    page.goto(f"{server.url}{PROPERTY_TREE}")
    part = tree_item(page, "part")
    rename(tree_item(page, "leaf"), "a name that reaches under both of the bars' columns, " * 2)
    leaf = page.locator("[role=treeitem]", has_text="a name that reaches")
    if descendants:
        places = page.evaluate(PLACES)
        short = box(pinned_count(part))
        point_at(page, pinned_count(part))
        cell = tree_row(part).locator(".tree-counts:hover > .tree-full")
        expect(cell).to_have_css("opacity", "1")
        spelled = cell.locator(".tree-rail > span")
        expect(spelled).to_have_text("6 descendants", use_inner_text=True)
        assert abs(box(spelled)["x"] - short["x"]) < 1
        assert page.evaluate(PLACES) == places
        page.mouse.move(0, 0)
    bars = [
        tree_row(leaf).locator(f".tree-{name} > span").first
        for name, on in (("descendants", descendants), ("usages-rail", usages))
        if on
    ]
    for bar in bars:
        expect(bar).to_have_css("visibility", "visible")
    page.mouse.move(box(leaf)["x"] + 3, box(leaf)["y"] + 8)
    for bar in bars:
        expect(bar).to_have_css("visibility", "hidden")
    at = box(leaf)
    assert on_top(page, 600, at["y"] + at["height"] / 2, "a")


@pytest.mark.parametrize("descendants", [False, True])
@pytest.mark.parametrize("width", [320, 375, 1280])
@pytest.mark.parametrize("tree", ["narrow", "wide"])
def test_usage_count_pointed_at_stays(
    page: Page, live_server: Callable[[FastAPI], OwnServer], descendants: bool, width: int, tree: str
) -> None:
    """Check that a usage count pointed at has its word spelled out, and stays put with its bar, as far right as can be.

    It's whole, but for its last letters in the narrowest column.
    """
    server = serve_usages(live_server)
    remember(page, {BARS_KEY: descendants, USAGES_KEY: True, BARS_START_KEY: 9999})
    page.set_viewport_size({"width": width, "height": 700})
    page.goto(f"{server.url}{PROPERTY_TREE}{f'?closed={EX}/part' if tree == 'narrow' else ''}")
    if tree == "wide":
        rename(tree_item(page, "leaf"), "a name wider than the window, " * 12)
    part = tree_item(page, "part")
    count, word = usage_on_bar(part), usage_on_bar(part).locator(".tree-word")
    number = "(each) => { const at = document.createRange(); at.selectNodeContents(each.firstChild);"
    number += " const { x, width } = at.getBoundingClientRect(); return [x, width]; }"
    before = (box(count), bar_box(count), count.evaluate(number), page.evaluate(PLACES))
    short_word = box(word)
    page.mouse.move(before[0]["x"] + 10, before[0]["y"] + before[0]["height"] / 2)
    expect(word).to_have_css("visibility", "hidden")
    spelled = word.evaluate("""(each) => {
        const { visibility, content, width } = getComputedStyle(each, "::before");
        return [visibility, content, parseFloat(width)];
    }""")
    assert spelled[:2] == ["visible", '"usages"']
    assert (box(count), bar_box(count), count.evaluate(number), page.evaluate(PLACES)) == before
    rail = box(tree_row(part).locator(".tree-usages-rail"))
    end = min(rail["x"] + rail["width"], width)
    assert short_word["x"] + short_word["width"] <= end
    # On a phone with both columns so far right, and no row wider than the window, up to two of its letters are cut
    past = 13 if (descendants, width, tree) == (True, 375, "narrow") else 0
    assert short_word["x"] + spelled[2] - end <= past


@pytest.mark.parametrize("longest", ["leaf", "counts"])
def test_usage_column_default_place(page: Page, live_server: Callable[[FastAPI], OwnServer], longest: str) -> None:
    """Check that usage bars alone start past the names and the counts beside them, descendants' included."""
    server = serve_usages(live_server)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    part, leaf = tree_item(page, "part"), tree_item(page, "leaf")
    name = "a name longer than all the others"
    rename(leaf if longest == "leaf" else part, name)
    last = tree_item(page, name) if longest == "leaf" else counts_of(tree_item(page, name))
    end = box(last)["x"] + box(last)["width"]
    bars_chip(page, "Usages").check(force=True)
    assert abs(box(bars_handle(page))["x"] + 9 - end - BARS_FADE) <= 1


def test_bars_default_place_by_chips(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that as chips change on one page, the bars start past the counts then beside the longest name."""
    server = serve_usages(live_server)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    name = "a name longer than all the others"
    rename(tree_item(page, "part"), name)
    beside = counts_of(tree_item(page, name))
    for descendants, usages in CHIP_STATES:
        bars_chip(page).set_checked(descendants, force=True)
        bars_chip(page, "Usages").set_checked(usages, force=True)
        last = box(beside.locator(".tree-children") if descendants else beside)
        start = box(bars_handle(page))["x"] + 9
        assert abs(start - last["x"] - last["width"] - BARS_FADE) <= 1, (descendants, usages)


def test_usage_column_stuck_and_fetched(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that rows fetched as a node opens have their counts on their bars, and a stuck ancestor's row keeps its."""
    server = serve_usages(live_server)
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.set_viewport_size({"width": 1000, "height": 500})
    page.goto(f"{server.url}{PROPERTY_TREE}?{urllib.parse.urlencode([('closed', f'{EX}/part')])}")
    part, leaf = tree_item(page, "part"), tree_item(page, "leaf")
    place = box(usage_on_bar(part))["x"]
    expect(leaf).to_have_count(0)
    tree_toggle(page, "part").click()
    expect(usage_on_bar(leaf)).to_have_text("173 uses", use_inner_text=True)
    assert abs(box(usage_on_bar(leaf))["x"] - place) < 1
    expect(leaf).to_have_accessible_description("173 usages (not counting 1 property axiom)")
    leaf.evaluate(TALLER)
    page.evaluate("window.scrollTo(0, 200)")
    drawn(page)
    head, count = box(page.locator(".tree-head")), box(usage_on_bar(part))
    assert abs(box(tree_row(part))["y"] - (head["y"] + head["height"])) < 1.5
    assert abs(count["x"] - place) < 1
    assert on_top(page, count["x"] + 20, count["y"] + count["height"] / 2, ".tree-usages-rail > span")


def test_usage_column_rows_without_counts(
    page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that rows fetched while the counts can't be read, on a page that has them, cause no error if pointed at."""
    server = serve_usages(live_server)
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    remember(page, {USAGES_KEY: True})
    page.goto(f"{server.url}{PROPERTY_TREE}?{urllib.parse.urlencode([('closed', f'{EX}/part')])}")
    monkeypatch.setattr(server.app.state.usage_tables, "read", AsyncMock(side_effect=sqlite3.OperationalError))
    tree_toggle(page, "part").click()
    leaf = tree_item(page, "leaf")
    expect(leaf).to_be_visible()
    expect(tree_row(leaf).locator(".tree-usages")).to_have_count(0)
    point_at(page, leaf)
    expect(tree_row(leaf).locator(":scope:hover")).to_have_count(1)
    leaf.focus()
    assert errors == []


@pytest.mark.parametrize("slug", ["object-properties", "data-properties"])
@pytest.mark.parametrize("failed", [False, True], ids=["preparing", "failed"])
def test_usages_chip_not_ready(
    page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch, slug: str, failed: bool
) -> None:
    """Check that the "Usages" chip works while there are no counts, showing why under the box, scrolled down too.

    The tree, and the descendants' bars, stay as they are, and rows fetched once the counts are ready show none.
    """
    server = serve_usages(live_server, ready=False)
    if failed:
        monkeypatch.setattr(server.app.state.usage_tables, "state", lambda generation: "failed")
    page.set_viewport_size({"width": 800, "height": 500})
    closed = urllib.parse.urlencode([("closed", f"{EX}/part")])
    page.goto(f"{server.url}/_browl/tree/{slug}?{closed}")
    page.locator("[role=treeitem]").last.evaluate(TALLER)
    page.evaluate("window.scrollTo(0, 100)")
    chip, note = bars_chip(page, "Usages"), page.locator(".tree-usages-note")
    expect(chip).to_be_enabled()
    expect(chip).to_have_accessible_description("")
    expect(note).to_be_hidden()
    chip.check(force=True)
    text = "Usage counts can't be shown just now." if failed else PREPARING
    expect(note).to_have_text(text, use_inner_text=True)
    expect(chip).to_have_accessible_description(text)
    expect(page.get_by_role("status").filter(has=note)).to_have_count(1)
    expect(note).to_be_in_viewport(ratio=1)
    control, at = box(page.locator(".tree-bars-box")), box(note)
    assert abs(at["x"] - control["x"]) < 1 and 0 <= at["y"] - (control["y"] + control["height"]) <= 8
    title = box(page.locator("h1"))
    chips = box(page.locator(".tree-bars-usages"))
    assert abs(title["y"] + title["height"] / 2 - chips["y"] - chips["height"] / 2) <= 1  # the title doesn't move
    expect(page.locator("html")).not_to_have_attribute("data-tree-columns", re.compile(""))
    if slug == "object-properties":
        bars_chip(page).check(force=True)
        assert abs(bar_box(pinned_count(tree_item(page, "part")))["width"] - LONGEST_BAR) < 0.5  # not narrower
        monkeypatch.undo()
        build_usages(server)
        page.evaluate("window.scrollTo(0, 0)")
        tree_toggle(page, "part").click()
        leaf = tree_row(tree_item(page, "leaf"))
        expect(leaf.locator(".tree-usages")).to_have_count(1)
        expect(leaf.locator(".tree-usages > .tree-short")).to_be_hidden()
    else:
        expect(bars_handle(page)).to_have_count(0)
    chip.uncheck(force=True)
    expect(note).to_be_hidden()


def test_usage_column_printed(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that, printed, the usage counts are after the others beside the names, in full, with no box or bars."""
    server = serve_usages(live_server)
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.goto(f"{server.url}{PROPERTY_TREE}")
    page.emulate_media(media="print")
    full = "21,422 usages (not counting 58 property axioms)"
    printed = tree_row(tree_item(page, "part"))
    expect(printed.locator(".tree-usages > .tree-full")).to_have_text(f"· {full}", use_inner_text=True)
    expect(printed.locator(".tree-usages > .tree-full")).to_have_css("position", "static")
    expect(page.locator(".tree-bars-box")).to_be_hidden()
    expect(bars_handle(page)).to_be_hidden()


def test_full_tree_and_back_with_usages(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that "Full tree" shows a property clear of the usage column, and going back to the tree keeps its place."""
    places = serve_places(live_server)
    build_usages(places, {f"{EX}/object-properties-k{n:03}": (n + 1, 0) for n in range(520)})
    remember(page, {USAGES_KEY: True})
    page.goto(f"{places.url}/object-properties-k300")
    hierarchy_column(page).get_by_role("link", name="Full tree").click()
    item = page.locator(".tree-current")
    expect_shown(page, item)
    expect(usage_on_bar(item)).to_have_text("301 uses", use_inner_text=True)
    assert box(item)["x"] + box(item)["width"] <= box(bars_handle(page))["x"]
    id_ = item.get_attribute("id")
    assert id_
    scroll_to(page, item, 300)
    place = tree_place(page, id_)
    item.click()
    page.wait_for_url(f"{places.url}/object-properties-k300")
    page.go_back()
    expect_tree_place(page, id_, place)


def test_tree_counts_spelled_out_at_edge(page: Page, deep: LiveServer) -> None:
    """Check that counts near the edge are spelled out whole, moved left under the pointer, which keeps them shown."""
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(f"{deep.url}/_browl/tree/classes?{open_query(*DEEP_NAMES[:9])}")
    item, edges = tree_item(page, "d08"), page.locator(".tree")
    item.scroll_into_view_if_needed()
    short, full = counts_of(item), counts_of(item, "full")
    at, limit = box(short), box(edges)["x"] + box(edges)["width"]
    for x in (at["x"] + 1, min(at["x"] + at["width"], limit) - 1):
        page.mouse.move(0, 0)
        page.mouse.move(x, at["y"] + at["height"] / 2)
        page.mouse.move(x, at["y"] + at["height"] / 2 + 1)
        expect(full).to_have_css("opacity", "1")
        shown = box(full)
        assert shown["x"] < at["x"] - 1  # it had to move
        assert shown["x"] <= x <= shown["x"] + shown["width"] <= limit + 0.5
    assert page.evaluate("document.documentElement.scrollWidth") <= page.evaluate("innerWidth")


def test_tree_counts_spelled_out_on_bar(page: Page, trees: LiveServer) -> None:
    """Check that on a phone a long count, spelled out on its bar, keeps within its row and the window."""
    remember(page, {BARS_KEY: True, BARS_START_KEY: 999})
    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(f"{trees.url}/_browl/tree/classes")
    top = tree_item(page, "Top")
    for form, text in (("short", "47,947 desc"), ("full", "1,247,947 descendants")):
        counts_of(top, form).locator(".tree-descendants > span").evaluate(
            "(each, text) => { each.textContent = text; }", text
        )
    point_at(page, pinned_count(top))
    full = counts_of(top, "full")
    expect(full).to_have_css("opacity", "1")
    row, count = box(tree_row(top)), box(full.locator(".tree-descendants > span"))
    assert count["width"] > LONGEST_BAR * 7 / 12  # than the room the bars leave it
    assert count["x"] + count["width"] <= row["x"] + row["width"] + 0.5 <= 375


def test_tree_counts_printed_after_pointing(page: Page, deep: LiveServer) -> None:
    """Check that counts moved left to fit when they were pointed at are printed in their place, past their name."""
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(f"{deep.url}/_browl/tree/classes?{open_query(*DEEP_NAMES[:9])}")
    item = tree_item(page, "d08")
    item.scroll_into_view_if_needed()
    counts, full = box(counts_of(item)), counts_of(item, "full")
    page.mouse.move(counts["x"] + 2, counts["y"] + counts["height"] / 2)
    expect(full).to_have_css("opacity", "1")
    assert box(full)["x"] < counts["x"] - 1  # moved
    page.emulate_media(media="print")
    named = box(item)
    assert box(full)["x"] > named["x"] + named["width"]


def most_changed(page: Page, places: Sequence[tuple[float, float]]) -> tuple[int, int]:
    """Move the mouse to each place in turn, and return the most elements restyled, and boxes laid out, at once."""
    drawn(page)
    browser = page.context.browser
    assert browser is not None
    browser.start_tracing(page=page, categories=["devtools.timeline"])
    for x, y in places:
        page.mouse.move(x, y)
        drawn(page)
    events = [each.get("args", {}) for each in json.loads(browser.stop_tracing())["traceEvents"]]
    restyled = [args["elementCount"] for args in events if "elementCount" in args]
    laid_out = [args["beginData"]["dirtyObjects"] for args in events if "dirtyObjects" in args.get("beginData", {})]
    assert restyled
    return max(restyled), max(laid_out, default=0)


@pytest.mark.chromium_only(reason="traces are Chromium's")
@pytest.mark.parametrize("bars", [False, True], ids=["plain", "bars"])
def test_tree_hover_restyles_row_alone(page: Page, trees: LiveServer, bars: bool) -> None:
    """Check that pointing at another row restyles a few elements, not the whole tree's."""
    page.set_viewport_size(WIDE)
    remember(page, {BARS_KEY: bars})
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    assert page.locator(".tree-row").count() > CHILD_PAGE
    rows = [box(tree_item(page, kid(n))) for n in range(4)]
    page.mouse.move(rows[0]["x"] + 3, rows[0]["y"] + 8)
    restyled, _ = most_changed(page, [(at["x"] + 3, at["y"] + 8) for at in rows[1:]])
    assert 0 < restyled < 100


@pytest.mark.chromium_only(reason="traces are Chromium's")
def test_tree_bars_drag_changes_near_rows_alone(page: Page, trees: LiveServer) -> None:
    """Check that dragging the bars restyles and lays out a few elements for each row near the window, no others."""
    page.set_viewport_size(WIDE)
    remember(page, {BARS_KEY: True})
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    assert page.locator(".tree-row").count() > CHILD_PAGE
    settle_far(page)
    before, at = bars_start(page), box(bars_handle(page))
    page.mouse.move(at["x"] + 4, 400)
    page.mouse.down()
    page.mouse.move(at["x"] + 14, 400)
    restyled, laid_out = most_changed(page, [(at["x"] + x, 400) for x in range(24, 84, 10)])
    assert abs(bars_start(page) - before - 70) <= 1  # they follow at once
    assert restyled < CHILD_PAGE / 2
    assert laid_out < CHILD_PAGE
    page.mouse.up()


BARS_NEAR = """(reach) => [...document.querySelectorAll(".tree-row")].filter((row) => {
    const { top, bottom, height } = row.getBoundingClientRect();
    return height && bottom > -reach * innerHeight && top < (1 + reach) * innerHeight;
}).map((row) => {
    const count = row.querySelector(":is(.tree-row, .tree-short) > .tree-descendants > span");
    return count.getClientRects().length ? count.getBoundingClientRect().left : null;
})"""
"""Return where the count, or a leaf's empty one, of each row in view starts in the window, or null if it isn't drawn.

Rows out of view by up to `reach` windows' heights count too.
"""


def bars_in_view(page: Page) -> list[float | None]:
    """Return where the rows in view have their counts (`BARS_NEAR`)."""
    found: list[float | None] = page.evaluate(BARS_NEAR, 0)
    return found


def bars_at(page: Page, left: float) -> bool:
    """Return whether all the rows in view have their counts at this place in the window."""
    return all(each is not None and abs(each - left) < 1 for each in bars_in_view(page))


def settle_far(page: Page) -> None:
    """Wait until the rows in view have their bars, and those far out of view don't."""
    page.wait_for_function(f"""() => {{
        const near = {BARS_NEAR};
        const drawn = (reach) => near(reach).filter((left) => left !== null).length;
        return drawn(0) === near(0).length && drawn(0.6) === drawn(1e6);
    }}""")


def test_tree_bars_follow_scrolling(page: Page, trees: LiveServer) -> None:
    """Check that only rows near the window have bars, which rows scrolled to, loaded or shown again get too.

    So do those scrolled to in a drag, where the drag has put them.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    bars_chip(page).check(force=True)
    settle_far(page)
    start = box(bars_handle(page))["x"] + 9
    foot = "window.scrollTo(0, document.documentElement.scrollHeight)"
    page.evaluate(foot)
    settle_far(page)
    assert bars_at(page, start)
    page.get_by_role("treeitem", name=re.compile("^Show the next")).click()
    expect(tree_item(page, kid(CHILD_PAGE))).to_be_visible()
    settle_far(page)
    bars_chip(page).evaluate("(each) => each.click()")
    page.evaluate("window.scrollTo(0, 0)")
    shown_again = bars_chip(page).evaluate(f"(each) => {{ each.click(); return ({BARS_NEAR})(0); }}")
    assert shown_again and None not in shown_again  # at once
    settle_far(page)
    page.mouse.move(start - 5, 400)
    page.mouse.down()
    page.mouse.move(start + 45, 400)
    page.evaluate(foot)
    settle_far(page)
    page_until(page, lambda: bars_at(page, start + 50), "the bars to follow")
    page.mouse.up()
    assert bars_at(page, start + 50)
    page.evaluate("window.scrollTo(0, 0)")
    settle_far(page)
    assert bars_at(page, start + 50)


def test_tree_bars_beside_deep_rows(page: Page, deep: LiveServer) -> None:
    """Check that rows indented past a narrow window's right edge still have their bars, which stay in view."""
    page.set_viewport_size({"width": 375, "height": 800})
    remember(page, {BARS_KEY: True})
    page.goto(f"{deep.url}/_browl/tree/classes?{open_query(*DEEP_NAMES)}")
    row = tree_row(tree_item(page, "d20"))
    row.evaluate("(each) => window.scrollTo(0, each.getBoundingClientRect().top + scrollY - 500)")
    drawn(page)
    assert box(row)["x"] > 375
    shown = bars_in_view(page)
    assert shown and None not in shown


def test_tree_width_steady(page: Page, trees: LiveServer) -> None:
    """Check that how far the page scrolls sideways doesn't change as it scrolls down, and is right after a drag."""
    page.set_viewport_size({"width": 700, "height": 600})
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    rename(tree_item(page, kid(CHILD_PAGE - 1)), "a long name " * 9)  # far below
    bars_chip(page).check(force=True)
    settle_far(page)
    most = page.evaluate(SIDEWAYS_MOST)
    assert most > 100
    height = page.evaluate("document.documentElement.scrollHeight")
    for y in (height // 3, height, 0):
        page.evaluate("(y) => window.scrollTo(0, y)", y)
        settle_far(page)
        assert page.evaluate(SIDEWAYS_MOST) == most
        assert page.evaluate("document.documentElement.scrollHeight") == height
    drag(page, bars_handle(page), -40)
    assert abs(page.evaluate(SIDEWAYS_MOST) - (most + 40)) <= 1
    page.reload()  # as the stylesheet alone has it
    rename(tree_item(page, kid(CHILD_PAGE - 1)), "a long name " * 9)
    assert abs(page.evaluate(SIDEWAYS_MOST) - (most + 40)) <= 1


def test_tree_far_row_focused_keeps_bar(page: Page, trees: LiveServer) -> None:
    """Check that a row focused from far away, whose name doesn't reach its bar, isn't taken for a covered one."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    bars_chip(page).check(force=True)
    settle_far(page)
    tree_item(page, "Top").focus()
    page.keyboard.press("End")
    row = tree_row(page.locator("[role=treeitem]:focus"))
    assert box(row)["y"] > 100 and page.evaluate("scrollY") > 1000
    settle_far(page)
    expect(row).not_to_have_attribute("data-covered", "")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_tree_bars(page: Page, trees: LiveServer, scheme: ColorScheme) -> None:
    """Check that the switch, off at first, moves each descendant count onto its bar, all from one place.

    A bar's length is its share of the most, or on the log scale, of its log, at least 2px, and neither changes as nodes
    open.
    The count stays muted, at 4.5:1 or better, on the bar.
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes")
    expect(bars_chip(page)).not_to_be_checked()
    expect(bars_handle(page)).to_be_hidden()
    expect(page.locator(".tree-bars-scale")).to_be_hidden()
    top = tree_item(page, "Top")
    expect(counts_of(top)).to_have_text("3 ch · 1,257 desc", use_inner_text=True)
    bars_chip(page).check(force=True)
    expect(bars_handle(page)).to_be_visible()
    expect(bars_scale(page, "Linear")).to_be_checked()
    head = [box(page.locator(f".tree-head {part}")) for part in ("h1", ".tree-bars-chip", ".tree-bars-scale")]
    middles = [each["y"] + each["height"] / 2 for each in head]
    assert max(middles) - min(middles) <= 1  # in line
    start = bars_start(page)
    named = box(counts_of(top).locator(".tree-children"))
    rows = rows_left(page)
    assert abs(rows + start - (named["x"] + named["width"]) - BARS_FADE) <= 1  # the longest doesn't fade
    for name in ("Top", "Left", "Bottom"):
        tree_toggle(page, name).click()
        expect(tree_item(page, name).first).to_have_attribute("aria-expanded", "true")
    for name, count in (("Top", 1257), ("Big", 1250), ("Left", 4), ("Bottom", 1)):
        item = tree_item(page, name).first
        bar = bar_of(item)
        assert abs(bar["left"] - start) < 0.5, name
        for scale, share in (("Log", math.log1p(count) / math.log1p(1257)), ("Linear", count / 1257)):
            bars_scale(page, scale).check(force=True)  # the radio is visually hidden, under its label
            bar = bar_of(item)
            assert abs(bar["right"] - bar["left"] - max(2, share * LONGEST_BAR)) < 0.5, (name, scale)
        descendants = pinned_count(item)
        at, children = box(descendants), box(counts_of(item).locator(".tree-children"))
        assert abs(at["x"] - (rows + start)) < 0.5
        assert abs(at["y"] + at["height"] / 2 - children["y"] - children["height"] / 2) < 1  # on its line
        expect(descendants).to_have_css("color", token_color(page, "tree-bar-count"))
        expect(item).to_have_accessible_description(re.compile("^[0-9,]+ child(ren)? [0-9,]+ descendants?$"))
        places = page.evaluate(PLACES)
        point_at(page, descendants)
        expect(counts_of(item, "full")).to_have_css("opacity", "1")
        for part, short in ((".tree-descendants > span", at), (".tree-children", children)):  # spelled out in place
            full = box(counts_of(item, "full").locator(part))
            assert abs(full["x"] - short["x"]) < 1, (name, part)
            assert abs(full["y"] - short["y"]) < 1, (name, part)
        assert page.evaluate(PLACES) == places
        page.mouse.move(0, 0)
    assert (
        contrast(
            painted(page, token_color(page, "tree-bar-count")), painted(page, token_color(page, "tree-descendants-bar"))
        )
        >= 4.5
    )
    page.goto(f"{trees.url}/Left")
    expect(counts_of(tree_item(hierarchy_column(page), "Top"))).to_have_text("3 ch · 1,257 desc", use_inner_text=True)
    expect(bars_chip(page)).to_have_count(0)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_tree_bars_drawn(page: Page, trees: LiveServer, scheme: ColorScheme) -> None:
    """Check in a screenshot that a bar has its color, under its count, and that a covered name fades out before it.

    The names and counts are red, to tell them apart.
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    remember(page, {BARS_KEY: True, BARS_START_KEY: 160})
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}")
    page.add_style_tag(content=".tree [role=treeitem], .tree-descendants { color: #f00 !important; }")
    start = round(rows_left(page) + bars_start(page))
    ids = tree_item_ids(page, ["Left", "Bottom", "Deep"])  # open, open, and a leaf
    covered = [page.locator(f"#{each}") for each in ids]
    for item in covered:
        rename(item, "a name that reaches far under the bars " * 2)
    page.mouse.move(0, 0)
    count = box(pinned_count(tree_item(page, "Top")))
    top, foot = math.ceil(count["y"]), math.floor(count["y"] + count["height"])
    text_end = math.ceil(count["x"] + count["width"])
    places = [[text_end + 4, top + 3, start + LONGEST_BAR - 4, foot - 3], [start + 4, top, text_end, foot]]
    for item in covered:
        at = box(item)
        high, low = math.ceil(at["y"]), math.floor(at["y"] + at["height"])
        # Before the fade, its first half, its last eighth, and past the bar, which is 2px long, up to its count
        spans = ((-BARS_FADE - 20, -BARS_FADE), (-BARS_FADE, -BARS_FADE // 2), (-BARS_FADE // 8, 0), (3, 10))
        places += [[start + left, high, start + right, low] for left, right in spans]
    _, (bar, counted, *fades) = png_colors(page, page.screenshot(), places)
    surface, color = token_color(page, "surface"), token_color(page, "tree-descendants-bar")
    assert painted(page, surface, color) != painted(page, surface)
    assert bytes(bar["darkest"]).hex() == painted(page, surface, color)[1:]
    assert counted["red_pixels"] > 20
    for before, fading, faded, past in itertools.batched(fades, 4):
        assert before["red_pixels"] > 0 and fading["red_pixels"] > 0
        assert faded["red_pixels"] == past["red_pixels"] == 0
        assert bytes(past["darkest"]).hex() == painted(page, surface)[1:]


@pytest.mark.parametrize("name", ["a second-level name", " ".join(["a very long name"] * 9)], ids=["fits", "limited"])
def test_tree_bars_default_place(page: Page, trees: LiveServer, name: str) -> None:
    """Check that by default the bars start past the longest name in the first two levels, but at most 25rem along.

    Deeper names don't count.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}")
    rename(tree_item(page, "Left").first, name)
    rename(tree_item(page, "Bottom").first, "a third-level name, longer than the short one above it")
    second = box(counts_of(tree_item(page, name)).locator(".tree-children"))
    bars_chip(page).check(force=True)
    past = second["x"] + second["width"] + BARS_FADE - rows_left(page)
    assert abs(bars_start(page) - min(past, BARS_FURTHEST)) <= 1


def test_tree_bars_default_place_kept(page: Page, trees: LiveServer) -> None:
    """Check that names shown once the bars are placed don't move them, even if they're turned off and on."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes")
    bars_chip(page).check(force=True)
    placed = bars_start(page)
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Left")).to_be_visible()
    rename(tree_item(page, "Left"), "a second-level name, longer than any above it")
    bars_chip(page).uncheck(force=True)
    bars_chip(page).check(force=True)
    assert bars_start(page) == placed


@STORAGE_FAILS
def test_tree_bars_storage_fails(page: Page, trees: LiveServer, storage: str, script: str) -> None:
    """Check that the bars' switch, scale and handle work, without script errors, when `localStorage` fails."""
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.add_init_script(script)
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes")
    expect(bars_chip(page)).not_to_be_checked()
    bars_chip(page).check(force=True)
    default = bars_start(page)
    bars_scale(page, "Log").check(force=True)
    bar = bar_of(tree_item(page, "Top"))
    assert abs(bar["right"] - bar["left"] - LONGEST_BAR) < 0.5
    drag(page, bars_handle(page), 60)
    assert abs(bars_start(page) - (default + 60)) <= 1
    bars_handle(page).dblclick()
    assert abs(bars_start(page) - default) <= 1
    page.reload()  # not remembered
    expect(bars_chip(page)).not_to_be_checked()
    assert errors == []


def test_tree_bars_remembered(page: Page, trees: LiveServer) -> None:
    """Check that the bars, scale and place are remembered, set before the body is parsed, and follow another tab's."""
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes")
    bars_chip(page).check(force=True)
    bars_scale(page, "Linear").focus()
    page.keyboard.press("ArrowRight")
    expect(bars_scale(page, "Log")).to_be_checked()
    for name, color in (("Log", "accent"), ("Linear", "muted")):  # the one chosen stands out
        expect(page.locator(".tree-bars-scale label", has_text=name)).to_have_css("color", token_color(page, color))
    drag(page, bars_handle(page), 100)
    start = bars_start(page)
    page.add_init_script(
        "new MutationObserver((changes, observer) => { if (document.body) { const root = document.documentElement;"
        " window.atBody = [root.dataset.treeColumns, root.dataset.treeBarsScale,"
        " root.style.getPropertyValue('--tree-bars-start')];"
        " observer.disconnect(); } }).observe(document, { childList: true, subtree: true });"
    )
    page.goto(f"{trees.url}{PROPERTY_TREE}")
    assert page.evaluate("window.atBody") == ["descendants", "log", f"{round(start)}px"]
    expect(bars_scale(page, "Log")).to_be_checked()
    expect(bars_chip(page)).to_be_checked()
    page.goto(f"{trees.url}/_browl/tree/classes")
    assert abs(bars_start(page) - start) <= 1
    other = page.context.new_page()
    other.goto(f"{trees.url}/_browl/tree/classes")
    other.set_viewport_size(WIDE)
    bars_handle(other).press("ArrowRight")
    expect(bars_handle(page)).to_have_attribute("aria-valuenow", str(round(start) + 16))
    bars_scale(other, "Linear").check(force=True)
    expect(bars_scale(page, "Linear")).to_be_checked()
    bars_chip(other).uncheck(force=True)
    expect(bars_chip(page)).not_to_be_checked()
    expect(bars_handle(page)).to_be_hidden()


def test_bars_updated_once(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that the bars are updated once at the start, once parsed, and once for all that changed on another page."""
    server = serve_usages(live_server)
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.add_init_script("""
        window.updates = 0;
        const { setProperty } = CSSStyleDeclaration.prototype;
        CSSStyleDeclaration.prototype.setProperty = function (name, ...rest) {
            window.updates += name === "--tree-bars-start";
            return setProperty.call(this, name, ...rest);
        };
        new MutationObserver((changes, observer) => {
            if (document.body) {
                window.atBody = window.updates;
                observer.disconnect();
            }
        }).observe(document, { childList: true, subtree: true });
    """)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    assert page.evaluate("[window.atBody, window.updates]") == [1, 2]
    columns = page.locator("html")
    expect(columns).to_have_attribute("data-tree-columns", "descendants usages")
    for key in (BARS_KEY, USAGES_KEY):
        page.evaluate("(key) => localStorage.setItem(key, 'false')", key)
    page.evaluate(PERSISTED)
    for name in ("Descendants", "Usages"):
        expect(bars_chip(page, name)).not_to_be_checked()
    expect(columns).not_to_have_attribute("data-tree-columns", re.compile(""))
    expect(columns).not_to_have_attribute("data-tree-usages", re.compile(""))
    assert page.evaluate("window.updates") == 3
    page.evaluate(f"localStorage.setItem('{USAGES_KEY}', 'true')")
    page.evaluate(f"window.dispatchEvent(new StorageEvent('storage', {{key: '{USAGES_KEY}'}}))")
    expect(columns).to_have_attribute("data-tree-columns", "usages")
    assert page.evaluate("window.updates") == 4
    bars_chip(page).check(force=True)
    expect(columns).to_have_attribute("data-tree-columns", "descendants usages")
    assert page.evaluate("window.updates") == 5


def test_tree_bars_placed_as_parsed(page: Page, trees: LiveServer) -> None:
    """Check that bars with no place remembered are placed as the tree is parsed, before scripts that wait for it."""
    page.add_init_script(
        f"localStorage.setItem('{BARS_KEY}', 'true');"
        "addEventListener('DOMContentLoaded', () => {"
        " window.placed = document.documentElement.style.getPropertyValue('--tree-bars-start'); }, { capture: true });"
    )
    page.route("**/tree.js*", lambda route: route.fulfill(body="", content_type="text/javascript"))
    page.goto(f"{trees.url}/_browl/tree/classes")
    assert page.evaluate("window.placed") == f"{round(bars_start(page))}px"
    assert bar_of(tree_item(page, "Top"))["shown"]


def test_tree_bars_handle(page: Page, trees: LiveServer) -> None:
    """Check that the handle moves the bars by mouse and keys, within bounds, until a double click puts them back.

    Its line is faint until it's pointed at or focused, but always drawn, so it can be found.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes")
    bars_chip(page).check(force=True)
    handle, default = bars_handle(page), bars_start(page)
    faint, accent = (re.compile(re.escape(token_color(page, name))) for name in ("border", "accent"))
    page.mouse.move(0, 0)
    expect(handle).to_have_css("background-image", faint)
    expect(handle).to_have_attribute("aria-valuenow", str(round(default)))
    bars_chip(page).focus()
    for _ in range(3):  # past the scale and the tree
        page.keyboard.press(tab_key(page))
    expect(handle).to_be_focused()
    expect(handle).to_have_css("background-image", accent)
    drag(page, handle, 120)
    assert abs(bars_start(page) - (default + 120)) <= 1
    expect(handle).to_have_css("background-image", accent)
    page.mouse.move(0, 0)
    handle.press("ArrowLeft")
    assert abs(bars_start(page) - (default + 104)) <= 1
    drag(page, handle, -1000)
    assert abs(bars_start(page) - 5 * 16) <= 1
    assert handle.get_attribute("aria-valuenow") == handle.get_attribute("aria-valuemin") == "80"
    drag(page, handle, 1100)  # Firefox drops moves outside the window
    assert handle.get_attribute("aria-valuenow") == handle.get_attribute("aria-valuemax")
    row = tree_row(tree_item(page, "Top"))
    assert abs(bars_start(page) + LONGEST_BAR - box(row)["width"]) <= 1  # the longest bar just fits
    page.set_viewport_size({"width": 800, "height": 800})  # still fits, the place remembered kept for a wider window
    page_until(page, lambda: abs(bars_start(page) + LONGEST_BAR - box(row)["width"]) <= 1, "the bars to fit")
    handle.dblclick()
    assert abs(bars_start(page) - default) <= 1
    assert remembered(page, BARS_START_KEY) is None


@pytest.mark.parametrize("path", ["/_browl/tree/classes", "/Bottom"], ids=["bars", "column"])
def test_divider_click_sets_nothing(page: Page, trees: LiveServer, path: str) -> None:
    """Check that pressing and releasing a divider without moving it stores nothing: its width stays the default."""
    remember(page, {BARS_KEY: True})
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}{path}")
    divider, key = (bars_handle(page), BARS_START_KEY) if "tree" in path else (handle(page), WIDTH_KEY)
    before = box(divider)
    drag(page, divider, 0)
    assert remembered(page, key) is None
    assert box(divider) == before
    drag(page, divider, 20)  # and is one that's moved
    assert remembered(page, key) is not None


def handle_over_toggle(page: Page, deep: LiveServer, past: float) -> tuple[Locator, FloatRect]:
    """Load the tree page with `deep`'s chain open, its bars starting so far past the middle of `d08`'s toggle.

    Returns:
        The item, closed, and its toggle's box.
    """
    remember(page, {BARS_KEY: True})
    page.goto(f"{deep.url}/_browl/tree/classes?{open_query(*DEEP_NAMES[:8])}")
    at = box(tree_toggle(page, "d08"))
    start = at["x"] + at["width"] / 2 - rows_left(page) + past
    page.evaluate(f"localStorage.setItem('{BARS_START_KEY}', '{start}')")
    page.reload()
    toggle = tree_toggle(page, "d08")
    toggle.scroll_into_view_if_needed()
    return tree_item(page, "d08"), box(toggle)


@pytest.mark.parametrize("touch", [False, pytest.param(True, marks=pytest.mark.browser_context_args(has_touch=True))])
def test_tree_toggle_under_handle(page: Page, deep: LiveServer, touch: bool) -> None:
    """Check that a toggle the bars' handle crosses takes clicks and taps, and that pressing it moves no bars.

    Elsewhere the handle can still be dragged, and it's drawn all along.
    """
    page.set_viewport_size({"width": 700, "height": 1000})
    item, at = handle_over_toggle(page, deep, past=5)  # the handle's middle
    x, y = at["x"] + at["width"] / 2, at["y"] + at["height"] / 2
    assert box(bars_handle(page))["x"] < x < box(bars_handle(page))["x"] + 9
    stored = remembered(page, BARS_START_KEY)
    for state in ("true", "false"):
        if touch:
            page.touchscreen.tap(x, y)
        else:
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x + 1, y)
            page.mouse.up()
        expect(item).to_have_attribute("aria-expanded", state)
    assert remembered(page, BARS_START_KEY) == stored
    # After a tap, Chromium may only then have the handle pointed at, so one move away might be too early.
    border = token_color(page, "border")

    def faint() -> bool:
        page.mouse.move(0, 0)
        return border in str(bars_handle(page).evaluate("(handle) => getComputedStyle(handle).backgroundImage"))

    page_until(page, faint, "the handle's line to be faint")
    page.evaluate("window.scrollTo(0, 0)")
    before = bars_start(page, "d00")
    drag(page, bars_handle(page), 40)
    assert abs(bars_start(page, "d00") - (before + 40)) <= 1


@pytest.mark.parametrize(("past", "opens"), [(-20, False), (-130, True)], ids=["count", "bar"])
def test_tree_toggle_under_bars(page: Page, deep: LiveServer, past: float, opens: bool) -> None:
    """Check that a toggle hidden under the bars shows when pointed at, and takes clicks, but not through a count."""
    page.set_viewport_size({"width": 700, "height": 1000})
    item, at = handle_over_toggle(page, deep, past)
    x, y = at["x"] + at["width"] / 2, at["y"] + at["height"] / 2
    count = box(pinned_count(item))
    assert count["x"] < x and (x > count["x"] + count["width"]) == opens
    expect(pinned_count(item)).to_have_css("visibility", "visible")
    requests = record_fragments(page)
    page.mouse.click(x, y)
    drawn(page)
    expect(item).to_have_attribute("aria-expanded", str(opens).lower())
    assert len(requests) == int(opens)
    expect(pinned_count(item)).to_have_css("visibility", "hidden" if opens else "visible")


@pytest.mark.parametrize("part", ["toggle", "name"])
@pytest.mark.browser_context_args(has_touch=True)
def test_tree_tap_on_hidden(page: Page, deep: LiveServer, part: str) -> None:
    """Check that a tap on a toggle or name hidden under the bars only shows it, and that the next one acts.

    Not so if there was a tap elsewhere between them, which hides it again, and for which WebKit may send no click.
    """
    page.set_viewport_size({"width": 700, "height": 1000})
    item, at = handle_over_toggle(page, deep, past=-130)  # so both are past the count's text
    y = at["y"] + at["height"] / 2
    x = at["x"] + at["width"] / 2 if part == "toggle" else box(item)["x"] + 5
    count = box(pinned_count(item))
    assert count["x"] + count["width"] < x
    tree = page.url
    page.touchscreen.tap(x, y)
    expect(pinned_count(item)).to_be_hidden()
    page.touchscreen.tap(5, 900)
    page.touchscreen.tap(x, y)
    page.wait_for_timeout(scaled(0.2) * 1000)
    assert page.url == tree
    expect(item).to_have_attribute("aria-expanded", "false")
    page.touchscreen.tap(x, y)
    if part == "toggle":
        expect(item).to_have_attribute("aria-expanded", "true")
    else:
        page.wait_for_url(f"{deep.url}/d08")


@pytest.mark.browser_context_args(has_touch=True)
def test_tree_enter_after_tap(page: Page, deep: LiveServer) -> None:
    """Check that Enter opens a name too long to clear the bars after a tap, as with a tablet's keyboard.

    WebKit places Enter's click at the middle of the name, so under the bars.
    """
    page.set_viewport_size({"width": 700, "height": 1000})
    item, _ = handle_over_toggle(page, deep, past=-130)
    item = page.locator(f"#{item.get_attribute('id')}")  # by its id, as its name changes
    rename(item, "d08, a name of a fair length " * 4)
    page.touchscreen.tap(5, 900)
    item.focus()
    page.keyboard.press("Enter")
    page.wait_for_url(f"{deep.url}/d08")


TALLER = "(item) => { item.closest('li').style.paddingBottom = '1000px'; }"
"""Makes a tree tall enough to scroll, at one of its items."""


def swipe(page: Page, x: float, y: float, by: tuple[float, float]) -> None:
    """Swipe from a point in the window, by `(right, down)`, stopping before the finger lifts, so nothing coasts.

    Sent a touch at a time: `Input.synthesizeScrollGesture` scrolls nothing in Linux's headless Chromium.
    """
    touch = page.context.new_cdp_session(page)
    touch.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    steps = 10
    for step in range(1, steps + 1):
        point = {"x": x + by[0] * step / steps, "y": y + by[1] * step / steps}
        touch.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [point]})
        page.wait_for_timeout(20)
    page.wait_for_timeout(150)
    touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    touch.detach()


@pytest.mark.chromium_only(reason="touches are sent through a CDP session")
@pytest.mark.browser_context_args(has_touch=True)
def test_swipe_from_bars_handle_scrolls(page: Page, trees: LiveServer) -> None:
    """Check that a swipe up from the bars' handle scrolls the page, and moves no bars; one sideways moves them."""
    remember(page, {BARS_KEY: True})
    page.set_viewport_size({"width": 390, "height": 700})
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    default = bars_start(page)
    at = box(bars_handle(page))
    swipe(page, at["x"] + 4, 600, (0, -300))
    page_until(page, lambda: page.evaluate("window.scrollY") > 200, "the page to scroll")
    assert remembered(page, BARS_START_KEY) is None
    assert bars_start(page) == default
    swipe(page, at["x"] + 4, 600, (-60, 0))
    page_until(page, lambda: bars_start(page) < default - 30, "the bars to move")


@pytest.mark.chromium_only(reason="touches are sent through a CDP session")
@pytest.mark.browser_context_args(has_touch=True)
def test_tree_tap_after_swipe(page: Page, deep: LiveServer) -> None:
    """Check that a swipe that starts on a toggle hidden under the bars doesn't count as the tap that shows it."""
    page.set_viewport_size({"width": 700, "height": 600})
    item, _ = handle_over_toggle(page, deep, past=-130)
    item.evaluate(TALLER)
    at = box(tree_toggle(page, "d08"))
    requests = record_fragments(page)
    before = page.evaluate("window.scrollY")
    swipe(page, at["x"] + at["width"] / 2, at["y"] + at["height"] / 2, (0, -100))
    page_until(page, lambda: page.evaluate("window.scrollY") > before + 50, "the page to scroll")
    at = box(tree_toggle(page, "d08"))
    page.touchscreen.tap(at["x"] + at["width"] / 2, at["y"] + at["height"] / 2)
    expect(pinned_count(item)).to_be_hidden()
    drawn(page)
    expect(item).to_have_attribute("aria-expanded", "false")
    assert not requests


def test_tree_text_fades_before_bars(page: Page, trees: LiveServer) -> None:
    """Check that text fades out gradually before the bars, wholly by their start, wherever the handle puts them.

    Pointed at, text that reaches only the fade shows in full, and its bar stays.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}")
    bars_chip(page).check(force=True)
    item = tree_item(page, "Top")
    children = counts_of(item).locator(".tree-children")

    def fade() -> list[object]:
        """Return the fade's left and width up to its bar, and whether it shows."""
        found: list[object] = tree_row(item).evaluate("""(row) => {
            const count = row.querySelector(":scope > .tree-counts > .tree-short > .tree-descendants > span");
            const style = getComputedStyle(count, "::after");
            const bar = parseFloat(getComputedStyle(count, "::before").left);
            return [bar - parseFloat(style.left), style.visibility, style.backgroundImage.includes("rgba(0, 0, 0, 0)")];
        }""")
        return found

    assert fade() == [BARS_FADE, "visible", True]
    rows = rows_left(page)
    drag(page, bars_handle(page), box(children)["x"] + box(children)["width"] - rows + 8 - bars_start(page))
    page.mouse.move(0, 0)
    assert fade() == [BARS_FADE, "visible", True]
    page.mouse.move(box(item)["x"] + 2, box(item)["y"] + 8)
    assert fade() == [BARS_FADE, "hidden", True]
    assert bar_of(item)["shown"]


@pytest.mark.parametrize("how", ["name", "children", "focus"])
def test_tree_covered_name(page: Page, trees: LiveServer, how: str) -> None:
    """Check that a name under its bar fades out there, and shows whole, without the bar, when pointed at or focused.

    So does a number of children, even if it only reaches under the bar once it's spelled out. A name that doesn't
    reach its bar leaves it alone.
    """
    page.set_viewport_size(WIDE)
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}")
    rows = rows_left(page)
    start = 96.0
    if how == "children":
        abbreviated = box(counts_of(tree_item(page, "Bottom").first).locator(".tree-children"))
        start = abbreviated["x"] + abbreviated["width"] - rows + 2
    remember(page, {BARS_KEY: True, BARS_START_KEY: start})
    page.reload()
    page.get_by_role("heading", level=1).click()
    for name, covered in (("Bottom", True), ("Top", False)):
        item = tree_item(page, name).first
        children = counts_of(item).locator(".tree-children")
        widest = box(counts_of(item, "full" if how == "children" else "short").locator(".tree-children"))
        assert (widest["x"] + widest["width"] - rows > start) == covered
        assert bar_of(item)["shown"]
        if covered:  # what's drawn past the fade is the row's surface and the count alone
            at = box(children)
            assert not on_top(page, box(pinned_count(item))["x"] + 15, at["y"] + 8, "a")
        if how == "focus":
            page.keyboard.press("Shift")  # so the focus shows, as from the keyboard
            item.focus()
        elif how == "name":
            page.mouse.move(box(item)["x"] + 2, box(item)["y"] + 8)
        else:
            page.mouse.move(box(children)["x"] + 1, box(children)["y"] + 8)
        expect(pinned_count(item)).to_have_css("visibility", "hidden" if covered else "visible")
        assert bar_of(item)["shown"] == (not covered)
        page.mouse.move(0, 0)
        item.blur()
        assert bar_of(item)["shown"]


@pytest.mark.parametrize("bars", [False, True], ids=["plain", "bars"])
@pytest.mark.parametrize("scope", ["tree-page", "column"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_tree_row_highlighted(page: Page, trees: LiveServer, scheme: ColorScheme, scope: str, bars: bool) -> None:
    """Check that pointing at a row tints it, whether it's open, the first included, closed or a leaf (#291).

    Its muted text and links still meet WCAG AA, and the pointer is an arrow but over links.
    """
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size(WIDE)
    remember(page, {BARS_KEY: bars, WIDTH_KEY: 400})  # wide enough for the column's rows to fit
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}" if scope == "tree-page" else f"{trees.url}/Bottom")
    within = page.locator(".tree-page") if scope == "tree-page" else hierarchy_column(page)
    surface = token_color(page, "surface")
    names = ("Top", "Left", "Deep", "Big") if scope == "tree-page" else ("Top", "Left", "Bottom", "Deep")
    for name in names:
        row = tree_row(tree_item(within, name).first)
        at = box(row)
        edge = min(at["x"] + at["width"], WIDE["width"]) if scope == "tree-page" else at["x"] + at["width"]
        x, y = edge - 6, at["y"] + at["height"] / 2  # past its text, by the row's end, or the window's
        spot = [[x, y, x + 2, y + 2]]
        for hovered in (False, True):
            page.mouse.move(*((x - 5, y) if hovered else (0, 0)))
            tint = row.evaluate(
                "(each) => { each.style.outlineColor = 'var(--row-tint)'; return getComputedStyle(each).outlineColor; }"
            )
            expected = painted(page, surface, tint)
            assert (expected != painted(page, surface)) == hovered, name
            _, (found,) = png_colors(page, page.screenshot(), spot)
            wanted = bytes.fromhex(expected[1:])
            assert all(abs(a - b) <= 2 for a, b in zip(found["darkest"], wanted, strict=True)), (name, hovered)
            for text in ("muted", "accent"):
                assert contrast(painted(page, token_color(page, text)), expected) >= 4.5
        expect(row).to_have_css("cursor", "default")


def test_tree_highlighted_stuck_row_opaque(page: Page, trees: LiveServer) -> None:
    """Check that a stuck row pointed at still has a surface of its own, over what scrolls under it."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.evaluate("window.scrollTo(0, 400)")
    row = tree_row(tree_item(page, "Big"))
    point_at(page, row)
    expect(row).to_have_css("background-color", token_color(page, "surface"))
    expect(row).to_have_css("background-image", re.compile("gradient"))


@NO_JS
def test_tree_counts_without_javascript(page: Page, trees: LiveServer) -> None:
    """Check that, without JavaScript, the counts are beside the names, and the bars' controls aren't shown.

    So the title's line isn't pinned either.
    """
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    expect(counts_of(tree_item(page, "Top"))).to_have_text("3 ch · 1,257 desc", use_inner_text=True)
    for control in ("box", "scale", "handle"):
        expect(page.locator(f".tree-bars-{control}")).to_be_hidden()
    page.evaluate("window.scrollTo(0, 400)")
    assert box(page.locator(".tree-head"))["y"] < 0


def test_tree_bars_printed(page: Page, trees: LiveServer) -> None:
    """Check that, printed, the counts are beside the names, in full, bars or not, without the switch and handle."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}")
    bars_chip(page).check(force=True)
    page.emulate_media(media="print")
    top = tree_item(page, "Top")
    expect(counts_of(top)).to_be_hidden()
    expect(counts_of(top, "full")).to_have_text("3 children · 1,257 descendants", use_inner_text=True)
    expect(counts_of(top, "full")).to_have_css("opacity", "1")
    named, counted = box(top), box(counts_of(top, "full").locator(".tree-descendants"))
    assert counted["x"] - (named["x"] + named["width"]) < 150
    for control in ("box", "scale", "handle"):
        expect(page.locator(f".tree-bars-{control}")).to_be_hidden()


@pytest.mark.not_in("webkit", reason="Playwright's WebKit doesn't emulate forced colors")
def test_tree_bars_in_forced_colors(page: Page, trees: LiveServer) -> None:
    """Check that in forced-colors mode the bars are outlined, and a row pointed at too, as their colors go.

    What's under the bars is still covered.
    """
    page.emulate_media(forced_colors="active")
    page.goto(f"{trees.url}/_browl/tree/classes")
    bars_chip(page).check(force=True)
    row = tree_row(tree_item(page, "Top"))
    count = pinned_count(tree_item(page, "Top"))
    border = count.evaluate("(each) => getComputedStyle(each, '::before').borderTopStyle")
    assert border == "solid"
    cover = count.evaluate("(each) => getComputedStyle(each, '::after').backgroundImage")
    assert "gradient" in cover
    point_at(page, row)
    expect(row).to_have_css("outline-style", "solid")


def test_tree_bars_narrow(page: Page, trees: LiveServer) -> None:
    """Check that on a phone the bars and counts fit in the window, without scrolling sideways."""
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}")
    bars_chip(page).check(force=True)
    bar = bar_of(tree_item(page, "Top"))
    rows = rows_left(page)
    assert rows + bar["right"] <= 390 - rows + 0.5
    counted = box(pinned_count(tree_item(page, "Top")))
    assert counted["x"] + counted["width"] <= 390 - rows
    assert abs(bar["right"] - bar["left"] - 0.3 * 390) < 0.5


def test_tree_bars_shrink_smoothly(page: Page, trees: LiveServer) -> None:
    """Check that the longest bar shrinks gradually with a narrow window, from 12rem to 7rem, and the handle's limit."""
    page.goto(f"{trees.url}/_browl/tree/classes")
    page.set_viewport_size({"width": 700, "height": 800})
    bars_chip(page).check(force=True)
    lengths = []
    for width in range(700, 340, -10):
        page.set_viewport_size({"width": width, "height": 800})
        bar = bar_of(tree_item(page, "Top"))
        lengths.append(bar["right"] - bar["left"])
        most = width - 2 * 32 - lengths[-1]
        expect(bars_handle(page)).to_have_attribute(
            "aria-valuemax", re.compile(f"^({math.floor(most)}|{math.ceil(most)})$")
        )
    assert abs(lengths[0] - LONGEST_BAR) < 0.5
    assert abs(lengths[-1] - 7 * 16) < 0.5
    assert all(0 <= wider - narrower <= 3.5 for wider, narrower in itertools.pairwise(lengths))


# Trees wider than the window (#291, DESIGN.md §2.9 "Wide trees")

SIDEWAYS_MOST = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
"""How far the page scrolls sideways."""

LEVELS = 13
"""How many levels of `deep`'s chain `wide_tree` opens."""


def wide_tree(page: Page, deep: LiveServer, size: ViewportSize, bars: bool) -> list[Locator]:
    """Load the tree page with `deep`'s chain open, alone, with long names, and return its items, from the root down."""
    page.set_viewport_size(size)
    remember(page, {BARS_KEY: bars})
    page.goto(f"{deep.url}/_browl/tree/classes?{open_query(*DEEP_NAMES[:LEVELS])}")
    ids = tree_item_ids(page, DEEP_NAMES[: LEVELS + 1])
    page.evaluate(
        """(ids) => {
            const root = document.getElementById(ids[0]).closest("li");
            [...root.parentElement.children].filter((li) => li !== root).forEach((li) => li.remove());
            for (const id of ids) {
                document.getElementById(id).querySelector("bdi").textContent += " with a name of a fair length";
            }
        }""",
        ids,
    )
    return [page.locator(f"#{each}") for each in ids]


def row_end(item: Locator) -> float:
    """Return where a tree item's row's text ends in the window: its counts', or with bars, its number of children's."""
    counts = counts_of(item)
    bars = item.evaluate("() => document.documentElement.hasAttribute('data-tree-columns')")
    end = box(counts.locator(".tree-children") if bars else counts)
    return end["x"] + end["width"]


@pytest.mark.parametrize(("width", "bars"), [(450, False), (390, False), (1000, True), (700, True), (390, True)])
def test_wide_tree_scrolls_sideways(page: Page, deep: LiveServer, width: int, bars: bool) -> None:
    """Check that the page scrolls sideways just far enough to show each row's text whole, clear of the bars if shown.

    The navigation bar, title, switch, bars and handle stay put in the window; the rows slide.
    """
    items = wide_tree(page, deep, {"width": width, "height": 800}, bars)
    pinned = [page.locator(each) for each in (".site-bar", ".site-end", "h1", ".tree-bars-box")]
    if bars:
        pinned += [bars_handle(page), *(pinned_count(each) for each in items)]
    before = [box(each) for each in pinned]
    limit = box(pinned_count(items[0]))["x"] - BARS_FADE if bars else width
    assert max(row_end(each) for each in items) > limit + 50  # cut off, or covered
    page.evaluate("window.scrollTo(1e6, 0)")
    assert page.evaluate("window.scrollX") > 50
    for was, each in zip(before, pinned, strict=True):
        now = box(each)
        assert abs(now["x"] - was["x"]) < 1 and abs(now["width"] - was["width"]) < 1, each
        assert now["y"] == was["y"]
    assert (before[0]["x"], before[0]["width"]) == (0, width)
    ends = [row_end(each) for each in items]
    edge = 0 if bars else 32  # the card's and page's padding
    assert abs(max(ends) - (limit - edge)) <= 1.5  # no further than needed
    for item in items:
        at = box(item)
        for x in (at["x"] + 1, at["x"] + at["width"] - 2):
            if x > 0:
                assert on_top(page, x, at["y"] + at["height"] / 2, f"#{item.get_attribute('id')}")
        # Nor is it cut short, which only an open row's, a flex item, could be
        assert item.evaluate("(each) => !each.clientWidth || each.scrollWidth <= each.clientWidth + 1")
    assert max(box(each)["height"] for each in items) < 30  # no name wraps


def test_wide_tree_slides_under_bars(page: Page, deep: LiveServer) -> None:
    """Check that names, toggles and lines slide under the bars: none is drawn from their start on, nor over a count.

    Red marks them in a screenshot.
    """
    items = wide_tree(page, deep, {"width": 700, "height": 800}, True)
    page.add_style_tag(content=".tree a, .tree-children { color: #f00 !important; } .tree { --tree-line-color: #f00; }")
    pinned_count(items[-1]).evaluate("(each) => { each.textContent = ''; }")  # as a leaf's
    start = math.ceil(box(pinned_count(items[0]))["x"])
    tree = box(page.locator(".tree"))
    foot = min(tree["y"] + tree["height"], 800)
    most = page.evaluate(SIDEWAYS_MOST)
    for x in (0, most // 2, most):
        page.evaluate("(x) => window.scrollTo(x, 0)", x)
        page.mouse.move(0, 0)
        under, beside = red_in(page, [start, tree["y"], 700, foot], [0, tree["y"], start - BARS_FADE, foot])
        assert under == 0 and beside > 0, x
        for item in items[-4:-1]:
            at = box(pinned_count(item))
            assert on_top(page, at["x"] + at["width"] - 2, at["y"] + at["height"] / 2, ".tree-descendants > span")
    page.evaluate("window.scrollTo(0, 0)")
    rename(items[3], "a long name " * 12)  # past the window's right
    handle = box(bars_handle(page))
    page.mouse.move(handle["x"] + 4, foot - 5)
    page.mouse.down()
    page.mouse.move(handle["x"] - 41, foot - 5)  # as they're dragged, too
    assert abs(box(pinned_count(items[0]))["x"] - (start - 45)) <= 1
    assert red_in(page, [start - 45, tree["y"], 700, foot]) == [0]
    page.mouse.up()


def test_tree_that_fits_does_not_scroll(page: Page, deep: LiveServer) -> None:
    """Check that the page is wider than the window only while a row needs it, as nodes and bars move."""

    def most() -> int:
        """Return how far the page scrolls sideways."""
        found: int = page.evaluate(SIDEWAYS_MOST)
        return found

    page.set_viewport_size({"width": 700, "height": 800})
    page.goto(f"{deep.url}/_browl/tree/classes")
    assert most() == 0
    bars_chip(page).check(force=True)
    assert most() == 0
    for name in DEEP_NAMES[:9]:
        tree_toggle(page, name).click()
        expect(tree_item(page, name)).to_have_attribute("aria-expanded", "true")
    reached = most()
    assert reached > 50
    page.evaluate("window.scrollTo(1e6, 0)")
    drag(page, bars_handle(page), 60)  # from where it's scrolled to
    assert abs(most() - (reached - 60)) <= 1
    page.evaluate("window.scrollTo(0, 0)")
    tree_toggle(page, "d02").click()
    assert most() == 0
    tree_toggle(page, "d02").click()
    assert most() > 0
    bars_chip(page).uncheck(force=True)
    assert most() == 0


@pytest.mark.parametrize("bars", [False, True], ids=["plain", "bars"])
def test_wide_tree_rows_stick(page: Page, deep: LiveServer, bars: bool) -> None:
    """Check that open rows still stick below the navigation bar once the page is scrolled sideways, bars too."""
    items = wide_tree(page, deep, {"width": 390, "height": 300}, bars)
    page.evaluate("window.scrollTo(150, 100)")
    foot = box(page.locator(".site-bar"))["height"]
    for depth, item in enumerate(items[:3]):
        row = box(tree_row(item))
        assert abs(row["y"] - (foot + depth * row["height"])) < 1.5
        assert tree_row(item).evaluate(NATURAL_TOP) < row["y"] - 5  # stuck
        if bars:
            at = box(pinned_count(item))
            assert on_top(page, at["x"] + at["width"] - 2, row["y"] + row["height"] / 2, ".tree-descendants > span")
    assert box(items[0])["x"] < 0  # slid with the tree


@pytest.mark.parametrize("width", [1000, 390])
def test_tree_bars_controls_stay(page: Page, deep: LiveServer, width: int) -> None:
    """Check that the bars' controls stay in view, over the tree and its handle, and work, however the page is scrolled.

    The open rows stick below them, and an item moved to by the keys is clear of both.
    """
    items = wide_tree(page, deep, {"width": width, "height": 500}, True)
    items[-1].evaluate(TALLER)
    head = page.locator(".tree-head")
    page.evaluate("window.scrollTo(1e6, 120)")
    bar, at = box(page.locator(".site-bar")), box(head)
    assert abs(at["y"] - (bar["y"] + bar["height"])) < 1
    assert (round(at["x"]), round(at["width"])) == (0, width)
    middle = at["y"] + at["height"] / 2
    handle = box(bars_handle(page))
    for x in (2, handle["x"] + handle["width"] / 2, width - 2):
        assert on_top(page, x, middle, ".tree-head")
    assert abs(box(tree_row(items[0]))["y"] - (at["y"] + at["height"])) < 1.5

    scrolled = page.evaluate("[scrollX, scrollY]")
    page.locator(".tree-bars-scale").get_by_text("Log").click()
    expect(page.locator("html")).to_have_attribute("data-tree-bars-scale", "log")
    assert page.evaluate("[scrollX, scrollY]") == scrolled

    items[-1].focus()
    page.keyboard.press("Home")
    expect(items[0]).to_be_focused()
    assert box(items[0])["y"] >= at["y"] + at["height"] - 1


def test_tree_bars_controls_in_short_window(page: Page, deep: LiveServer) -> None:
    """Check that a short window keeps its room for the tree: the title's line scrolls away.

    The rows squash afresh as the window's height changes which it is, without a scroll.
    """
    items = wide_tree(page, deep, {"width": 1000, "height": 500}, True)
    items[-1].evaluate(TALLER)
    page.evaluate("window.scrollTo(0, 120)")
    root, bar, head = tree_row(items[0]), page.locator(".site-bar"), page.locator(".tree-head")
    rolled = "(row) => row.style.getPropertyValue('--tree-rolled')"
    drawn(page)
    tall = root.evaluate(rolled)
    page.set_viewport_size({"width": 1000, "height": 400})
    foot = box(bar)["height"]
    assert box(head)["y"] < foot - 20
    assert abs(box(root)["y"] - foot) < 1.5
    drawn(page)
    short = root.evaluate(rolled)
    assert short != tall
    page.evaluate("document.dispatchEvent(new Event('scroll'))")
    drawn(page)
    assert root.evaluate(rolled) == short


def test_wide_tree_keyboard(page: Page, deep: LiveServer) -> None:
    """Check that moving by the keys brings a name into view sideways, clear of the bars, and only if it isn't."""
    items = wide_tree(page, deep, {"width": 1000, "height": 800}, True)
    drag(page, bars_handle(page), 300)
    limit = box(pinned_count(items[0]))["x"] - BARS_FADE
    items[0].focus()
    page.keyboard.press("End")
    expect(items[-1]).to_be_focused()
    at = box(items[-1])
    assert at["x"] >= 32 and at["x"] + at["width"] <= limit + 1
    before = page.evaluate("window.scrollX")
    assert before > 0
    page.keyboard.press("ArrowUp")
    assert page.evaluate("window.scrollX") == before  # already in view
    page.keyboard.press("Home")
    expect(items[0]).to_be_focused()
    assert page.evaluate("window.scrollX") == 0
    tree_row(items[2]).locator(".tree-toggle").click()  # a click doesn't scroll
    assert page.evaluate("window.scrollX") == 0


def test_tree_covered_leaf(page: Page, trees: LiveServer) -> None:
    """Check that a leaf's name slides under the bars too, and that pointing at it shows it."""
    page.set_viewport_size(WIDE)
    remember(page, {BARS_KEY: True, BARS_START_KEY: 80})
    page.goto(f"{trees.url}/_browl/tree/classes?{TREE_OPEN}")
    leaf = tree_item(page, "Deep").first
    at = box(leaf)
    place = [math.ceil(at["x"]), at["y"] + 1, math.floor(at["x"] + at["width"]), at["y"] + at["height"] - 1]
    page.add_style_tag(content=".tree [role=treeitem] { color: #f00 !important; }")
    for shown in (False, True):
        page.mouse.move(*((at["x"] + 3, at["y"] + 8) if shown else (0, 0)))
        assert (red_in(page, place) > [0]) == shown


@pytest.mark.parametrize("bars", [False, True], ids=["plain", "bars"])
@pytest.mark.not_in("firefox", reason="Playwright's Firefox hangs when an emulated phone's viewport is set")
@pytest.mark.browser_context_args(has_touch=True, is_mobile=True)
def test_wide_tree_on_phone(page: Page, deep: LiveServer, bars: bool) -> None:
    """Check that a phone doesn't zoom out to a wide tree, and the navigation bar keeps to the window, menu included."""
    wide_tree(page, deep, {"width": 390, "height": 800}, bars)
    page.evaluate("window.scrollTo(1e6, 0)")
    assert page.evaluate("[innerWidth, visualViewport.width, visualViewport.scale]") == [390, 390, 1]
    bar = box(page.locator(".site-bar"))
    assert (round(bar["x"]), round(bar["width"])) == (0, 390)
    page.locator(".site-menu summary").tap()
    links = page.locator(".site-menu ul")
    expect(links).to_be_visible()
    at = box(links)
    assert at["x"] >= 0 and at["x"] + at["width"] <= 390
    assert on_top(page, at["x"] + at["width"] / 2, at["y"] + at["height"] / 2, ".site-menu")


def test_wide_tree_printed(page: Page, deep: LiveServer) -> None:
    """Check that, printed, a tree keeps to the paper's width, its names wrapping."""
    wide_tree(page, deep, {"width": 500, "height": 800}, True)
    page.emulate_media(media="print")
    assert page.evaluate(SIDEWAYS_MOST) == 0
    assert box(page.locator(".tree"))["width"] < 500


def test_column_not_widened(page: Page, deep: LiveServer) -> None:
    """Check that a deep local hierarchy still scrolls sideways in its own box, not with the page, and has no bars."""
    remember(page, {BARS_KEY: True})
    page.set_viewport_size(NARROW)
    page.goto(f"{deep.url}/d{DEEP - 1}")
    assert page.evaluate(SIDEWAYS_MOST) == 0
    item = page.locator(f"#{tree_item_ids(hierarchy_column(page), DEEP_NAMES[-1:])[0]}")
    rename(item, "a long name " * 9)
    assert page.evaluate(SIDEWAYS_MOST) == 0
    assert column_scroller(page).evaluate("(each) => each.scrollWidth - each.clientWidth") > 100
    expect(counts_of(item).locator(".tree-dot")).to_be_visible()
    named, count = box(item), box(counts_of(item).locator(".tree-descendants"))
    assert 0 < count["x"] - (named["x"] + named["width"]) < 80


# Keeping one's place between a tree page and an entity's (P-78, DESIGN.md §2.9)

KINDS = {tree.slug: tree.hierarchy for tree in browl.pages.TREES}
"""Each tree page's kind of entity, by its slug."""

LONG_NAME = "a-long-local-name-" * 5
"""What the IRIs of `serve_places`' `n…` classes hold, so an address can't name 100 of them."""

LONG_NODES = 110
"""How many roots of `serve_places`' classes are named `n…`, each with a child."""


def serve_places(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server with a tree of each kind, whose lists are longer than a page.

    For each slug of `KINDS`, the root `{slug}-a` has the children `{slug}-k000` to `{slug}-k519`, the child
    `{slug}-m` is under `{slug}-k505`, and also under another root, `{slug}-z`, and `{slug}-m` has the children
    `{slug}-o000` to `{slug}-o519`. The classes have `LONG_NODES` more roots, `n000` and on, each with a child, `c000`
    and on, and an individual, `ind`.
    """
    entities: list[tuple[str, EntityType]] = [(f"{EX}/ind", EntityType.NAMED_INDIVIDUAL)]
    names: dict[str, tuple[str | None, str | None]] = {f"{EX}/ind": ("ind", None)}
    edges: list[tuple[str, str, str]] = []

    def add(name: str, kind: EntityType, *parents: str, iri: str | None = None) -> None:
        iri = iri or f"{EX}/{name}"
        entities.append((iri, kind))
        names[iri] = (name, None)
        relation = SUB_CLASS if kind == EntityType.CLASS else SUB_PROPERTY
        edges.extend((iri, relation, parent) for parent in parents)

    for slug, kind in KINDS.items():
        base = f"{EX}/{slug}"
        add(f"{slug}-a", kind)
        add(f"{slug}-z", kind)
        add(f"{slug}-m", kind, f"{base}-k505", f"{base}-z")
        for n in range(520):
            add(f"{slug}-k{n:03}", kind, f"{base}-a")
            add(f"{slug}-o{n:03}", kind, f"{base}-m")
    for n in range(LONG_NODES):
        long = f"{EX}/{LONG_NAME}{n:03}"
        add(f"n{n:03}", EntityType.CLASS, iri=long)
        add(f"c{n:03}", EntityType.CLASS, long)
    return serve_stage(live_server, derived_stage(entities, names=names, edges=edges))


@pytest.fixture(scope="session")
def places(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_places`' live server, shared."""
    return shared_server(serve_places)


class TreePlace(TypedDict):
    """What a tree page shows of its tree, and where.

    Attributes:
        ids: The element ids of the items shown, but for paging links, in order.
        top: The top of the item asked about, in the window, unstuck.
        left: Its left.
    """

    ids: list[str]
    top: float
    left: float


TREE_PLACE = """(id) => {
    const items = [...document.querySelectorAll('.tree-page [role="treeitem"][id]')];
    const {top, left} = document.getElementById(id).closest("li").getBoundingClientRect();
    return {ids: items.filter((item) => !item.closest("[hidden]")).map((item) => item.id), top, left};
}"""
"""Return a tree page's `TreePlace`, given an item's id."""

PLACE_KEPT = """() => {
    const kept = history.state?.treePlace;
    const li = kept && document.getElementById(kept.id)?.closest("li").getBoundingClientRect();
    return Boolean(li) && Math.abs(li.top - kept.top) < 1 && Math.abs(li.left - kept.left) < 1;
}"""
"""Return whether the page's history entry has its place as it is now."""


def tree_place(page: Page, item: str) -> TreePlace:
    """Return where a tree page is, once it's still, given an item's id."""
    page.wait_for_function(PLACE_KEPT)
    found: TreePlace = page.evaluate(TREE_PLACE, item)
    return found


def expect_tree_place(page: Page, item: str, expected: TreePlace) -> None:
    """Check that a tree page shows what it did, at the same place in the window."""
    page.wait_for_load_state()
    drawn(page)
    found: TreePlace = page.evaluate(TREE_PLACE, item)
    assert found["ids"] == expected["ids"]
    expect_item_place(page, item, expected)


def expect_item_place(page: Page, item: str, expected: TreePlace) -> None:
    """Check that an item is at the same place in the window, whatever else is shown."""
    found: TreePlace = page.evaluate(TREE_PLACE, item)
    assert (found["top"], found["left"]) == pytest.approx((expected["top"], expected["left"]), abs=1.5)


def scroll_to(page: Page, item: Locator, top: int) -> None:
    """Scroll the window so that an item is at a height in it."""
    item.evaluate(
        "(each, top) => window.scrollBy({top: each.getBoundingClientRect().top - top, behavior: 'instant'})", top
    )


def never_kept(page: Page) -> None:
    """Have the browser load each page again on going back to it, rather than keep it."""
    page.add_init_script("window.addEventListener('unload', () => {});")


def expect_shown(page: Page, item: Locator) -> None:
    """Check that an item is marked as the one shown, in the window, and not under anything."""
    expect(item).to_have_attribute("aria-current", "location")
    expect(item).to_have_class("tree-current")
    page_until(page, lambda: bool(item.evaluate(HIT)), "the entity to show")


@pytest.mark.parametrize("name", ["a", "k003", "k510", "m", "o515"])
@pytest.mark.parametrize("slug", KINDS)
def test_full_tree_shows_entity(page: Page, places: LiveServer, slug: str, name: str) -> None:
    """Check that "Full tree" shows a page's entity, marked, clear of the rows stuck above it and the bars.

    It's a root, a child, a child past the first page, a node with two parents, under its first, or one in a later page
    under a node in a later page.
    """
    remember(page, {BARS_KEY: True})
    page.goto(f"{places.url}/{slug}-{name}")
    hierarchy_column(page).get_by_role("link", name="Full tree").click()
    expect(page).to_have_url(re.compile(rf"/tree/{slug}\?show=[^&]*#shown$"))
    item = page.locator(".tree-current")
    expect(item).to_have_text(f"{slug}-{name}")
    expect_shown(page, item)
    row = box(item)
    assert row["y"] < page.evaluate("innerHeight") * 0.6


@NO_JS
@pytest.mark.parametrize("name", ["a", "k510", "o515"])
def test_full_tree_without_javascript(page: Page, places: LiveServer, name: str) -> None:
    """Check that "Full tree" shows the entity without JavaScript, and that its ancestors' toggles close them."""
    page.goto(f"{places.url}/classes-{name}")
    hierarchy_column(page).get_by_role("link", name="Full tree").click()
    item = page.locator(".tree-current")
    expect(item).to_have_text(f"classes-{name}")
    expect_shown(page, item)
    if name == "a":
        return
    if name == "o515":  # an ancestor in a later page closes, in that page
        tree_toggle(page, "classes-k505").click()
        expect(tree_item(page, "classes-k505")).to_have_attribute("aria-expanded", "false")
        expect(tree_item(page, "classes-k505")).to_be_in_viewport()
    tree_toggle(page, "classes-a").click()
    expect(tree_item(page, "classes-a")).to_have_attribute("aria-expanded", "false")
    expect(page.locator(".tree-current")).to_have_count(0)
    tree_toggle(page, "classes-a").click()
    expect(tree_item(page, "classes-a")).to_have_attribute("aria-expanded", "true")


@pytest.mark.parametrize("bars", [False, True], ids=["counts", "bars"])
def test_full_tree_deep(page: Page, deep: LiveServer, bars: bool) -> None:
    """Check that an entity 30 levels down, its levels squashed, is in view, sideways too, in a narrow window."""
    if bars:
        remember(page, {BARS_KEY: True})
    page.set_viewport_size(NARROW)
    page.goto(f"{deep.url}/{DEEP_NAMES[-1]}")
    hierarchy_column(page).get_by_role("link", name="Full tree").click()
    item = page.locator(".tree-current")
    expect_shown(page, item)
    at = box(item)
    edge = box(page.locator(".tree-bars-handle"))["x"] if bars else NARROW["width"]
    assert at["x"] >= 0 and at["x"] + at["width"] <= edge


def test_full_tree_ancestor_closed(page: Page, places: LiveServer) -> None:
    """Check that closing the shown entity's ancestors in place is kept by a reload, and the entity's mark too."""
    page.goto(f"{places.url}/_browl/tree/classes?show={urllib.parse.quote(EX + '/classes-m')}")
    tree_toggle(page, "classes-a").click()
    expect(tree_item(page, "classes-a")).to_have_attribute("aria-expanded", "false")
    page.reload()
    expect(tree_item(page, "classes-a")).to_have_attribute("aria-expanded", "false")
    expect(page.locator(".tree-current")).to_have_count(0)
    tree_toggle(page, "classes-z").click()  # its other parent
    expect(page.locator(".tree-current")).to_have_text("classes-m")


def expect_open_in_address(page: Page, names: Sequence[str]) -> None:
    """Check that a tree page's address names these nodes open, in order."""
    opens = [f"{EX}/{name}" for name in names]
    page_until(page, lambda: query_of(page.url).get("open", []) == opens, f"{names} in the address")


def test_full_tree_all_closed(page: Page, trees: LiveServer) -> None:
    """Check that once every node is closed, a reload keeps them so, though the address still has the entity."""
    page.goto(f"{trees.url}/_browl/tree/classes?show={urllib.parse.quote(EX + '/Bottom')}")
    tree_toggle(page, "Top").click()
    expect(tree_item(page, "Top")).to_have_attribute("aria-expanded", "false")
    page.reload()
    expect(tree_item(page, "Top")).to_have_attribute("aria-expanded", "false")
    assert "show" in query_of(page.url)


def test_tree_address_names_open_nodes(page: Page, trees: LiveServer) -> None:
    """Check that the address names the nodes shown open, in tree order, as they open and close, in one history entry.

    What else is in the entry's state stays.
    """
    page.goto(f"{trees.url}/Free")
    page.goto(f"{trees.url}/_browl/tree/classes")
    page.evaluate("history.replaceState({other: 1}, '')")
    entries = page.evaluate("history.length")
    for name, opens in [
        ("Top", ["Top"]),
        ("Right", ["Top", "Right"]),
        ("Left", ["Top", "Left", "Right"]),
        ("Right", ["Top", "Left"]),
        ("Top", []),
        ("Top", ["Top", "Left"]),  # Left is still open in it
    ]:
        tree_toggle(page, name).click()
        expect_open_in_address(page, opens)
    assert page.evaluate("history.length") == entries
    assert page.evaluate("history.state.other") == 1
    shown = tree_place(page, "t-1")
    page.reload()
    expect_tree_place(page, "t-1", shown)
    page.go_back()
    expect(page).to_have_url(f"{trees.url}/Free")


def test_sole_root_closed_in_address(page: Page, trees: LiveServer) -> None:
    """Check that a lone root closed in place is named in the address's `closed=`, and once open, isn't."""
    page.goto(f"{trees.url}{PROPERTY_TREE}")
    root = tree_item(page, f"{EX}/p")
    tree_toggle(page, f"{EX}/p").click()
    expect(page).to_have_url(re.compile(r"\?closed=[^&]*$"))
    page.reload()
    expect(root).to_have_attribute("aria-expanded", "false")
    tree_toggle(page, f"{EX}/p").click()
    expect(page).to_have_url(f"{trees.url}{PROPERTY_TREE}")


def test_tree_place_after_back(page: Page, trees: LiveServer) -> None:
    """Check that going back to a tree page shows the same nodes at the same place, though it's loaded again."""
    never_kept(page)
    page.goto(f"{trees.url}/_browl/tree/classes")
    for name in ("Top", "Right", "Big"):
        tree_toggle(page, name).click()
        expect(tree_item(page, name)).to_have_attribute("aria-expanded", "true")
    item = tree_item(page, "Kid 0310")
    scroll_to(page, item, 433)
    shown = tree_place(page, "t-1-0-310")
    entries = page.evaluate("history.length")
    mark(page)
    item.click()
    expect(page).to_have_url(f"{trees.url}/kid310")
    page.go_back()
    expect(item).to_be_in_viewport()
    assert not marked(page)
    expect_tree_place(page, "t-1-0-310", shown)
    assert page.evaluate("history.length") == entries + 1


def kept_id(page: Page) -> str | None:
    """Return the element id of the item whose place the page's history entry has, if any."""
    found: str | None = page.evaluate("history.state?.treePlace?.id")
    return found


def expect_place_followed(page: Page, before: str) -> None:
    """Check that after a scroll away from the item kept before it, given its id, one in the window is kept."""
    page_until(page, lambda: kept_id(page) not in (None, before), "the place scrolled to")
    page.wait_for_function(PLACE_KEPT)
    expect(page.locator(f"[id='{kept_id(page)}']")).to_be_in_viewport()


def test_tree_place_of_followed_link(page: Page, trees: LiveServer) -> None:
    """Check that the item whose link is followed is the one gone back to, not the one in the window's middle (S9).

    It's the first of a page of children added in place, near the window's foot, so the middle is in the page before.
    """
    never_kept(page)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.get_by_role("treeitem", name="Show the next 500").click()
    item = tree_item(page, "Kid 0500")
    expect(item).to_be_visible()
    scroll_to(page, item, page.evaluate("innerHeight") - 60)
    tree_place(page, "t-1-0-500")
    assert kept_id(page) != "t-1-0-500"
    assert "place" not in query_of(page.url)
    item.click()
    expect(page).to_have_url(f"{trees.url}/kid500")
    page.go_back()
    expect(item).to_be_in_viewport()
    assert query_of(page.url)["place"] == ["t-1-0-500"]


def test_tree_place_in_page_kept_in_memory(page: Page, trees: LiveServer) -> None:
    """Check that in a page the browser kept as a link was followed, the place follows scrolling again (S9).

    The tests' browsers keep none, so the link isn't followed, and the event that restores a page is dispatched.
    """
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.evaluate("window.addEventListener('click', (event) => event.preventDefault())")
    item = tree_item(page, "Kid 0010")
    item.click()
    page_until(page, lambda: kept_id(page) == "t-1-0-10", "the place of the link followed")
    page.evaluate(PERSISTED)
    scroll_to(page, tree_item(page, "Kid 0310"), 300)
    expect_place_followed(page, "t-1-0-10")


def test_tree_place_after_modified_click(page: Page, trees: LiveServer) -> None:
    """Check that once a name is opened in a new tab, the place still follows scrolling."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    item = tree_item(page, "Kid 0010")
    with page.context.expect_page() as opened:
        item.click(modifiers=["ControlOrMeta"])
    opened.value.close()
    page_until(page, lambda: kept_id(page) == "t-1-0-10", "the place of the name clicked")
    page.mouse.wheel(0, 2000)
    expect(item).not_to_be_in_viewport()
    expect_place_followed(page, "t-1-0-10")


def test_tree_place_scrolled_while_loading(page: Page, places: LiveServer) -> None:
    """Check that a reader who scrolls before a page has loaded isn't pulled back to the entity it shows."""
    held: list[Route] = []
    page.route("**/held.png", held.append)
    page.add_init_script("""document.addEventListener("DOMContentLoaded", () => {
        document.body.append(Object.assign(new Image(), {src: "/held.png"}));
    });""")
    page.goto(f"{places.url}/_browl/tree/classes?show={EX}/classes-k300#shown", wait_until="domcontentloaded")
    item = page.locator(".tree-current")
    expect(item).to_be_in_viewport()
    page_until(page, lambda: bool(held), "the image to be asked for")
    page.mouse.move(300, 300)
    # Its place may be kept partway, as WebKit slides there on Linux, so wait for where the scroll ends (#376).
    end = pytest.approx(page.evaluate("scrollY") + 2000, abs=1)
    page.mouse.wheel(0, 2000)
    page_until(page, lambda: page.evaluate("scrollY") == end, "the scroll to end")
    expect(item).not_to_be_in_viewport()
    page_until(page, lambda: page.evaluate(PLACE_KEPT), "the place to be kept")
    assert page.evaluate("document.readyState") == "interactive"
    held[0].abort()
    page.wait_for_load_state()
    for _ in range(2):
        drawn(page)
    assert page.evaluate("scrollY") == end


def test_tree_place_in_address_with_fragment(page: Page, places: LiveServer) -> None:
    """Check that an entity shown is a third of the way down, and once scrolled, keeps its place through a reload (C7).

    The address ends in its fragment, which WebKit scrolls to itself, but only after the page has loaded.
    """
    page.goto(f"{places.url}/_browl/tree/classes?show={EX}/classes-k300#shown")
    item = page.locator(".tree-current").get_attribute("id") or ""
    drawn(page)
    shown: TreePlace = page.evaluate(TREE_PLACE, item)
    assert shown["top"] == pytest.approx(page.evaluate("innerHeight / 3"), abs=1.5)
    page.evaluate("window.scrollBy({top: 100, behavior: 'instant'})")
    shown = tree_place(page, item)
    assert page.url.endswith("#shown")
    page.reload()
    expect_tree_place(page, item, shown)


def test_tab_starts_at_shown_entity(page: Page, places: LiveServer) -> None:
    """Check that Tab, from the control before a tree, goes to the entity the page shows."""
    page.goto(f"{places.url}/_browl/tree/classes?show={EX}/classes-k300")
    bars_chip(page).focus()
    page.keyboard.press(tab_key(page))
    expect(tree_item(page, "classes-k300")).to_be_focused()


@pytest.mark.parametrize("bars", [False, True], ids=["counts", "bars"])
def test_tree_place_after_reload(page: Page, deep: LiveServer, bars: bool) -> None:
    """Check that a reload keeps a deep tree's nodes open, and its place, both down and sideways."""
    if bars:
        remember(page, {BARS_KEY: True})
    page.set_viewport_size({"width": 400, "height": 700})
    page.goto(f"{deep.url}/_browl/tree/classes?{open_query(*DEEP_NAMES[:-1])}")
    tree_item(page, DEEP_NAMES[-1]).focus()
    page.keyboard.press("ArrowRight")
    kid = tree_item(page, "k40")
    expect(kid).to_be_visible()
    scroll_to(page, kid, 500)
    page.evaluate("window.scrollBy({left: 150, behavior: 'instant'})")
    item = kid.get_attribute("id") or ""
    shown = tree_place(page, item)
    assert page.evaluate("scrollX") > 0
    for _ in range(2):
        page.reload()
        expect_tree_place(page, item, shown)


@pytest.mark.parametrize(
    "leave",
    ["location.reload()", "location.assign('/Free')", f"location.assign('{PROPERTY_TREE}')"],
    ids=["reload", "back", "back-from-tree"],
)
def test_tree_place_after_quick_leave(page: Page, trees: LiveServer, leave: str) -> None:
    """Check that a reload, or leaving and going back, right after a scroll keeps the place, not one before it (S2, F7).

    The page left for may be another tree page, which has a place of its own.
    """
    never_kept(page)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    item = tree_item(page, "Kid 0310")
    scroll_to(page, item, 200)
    shown = tree_place(page, "t-1-0-310")
    for _ in range(3):  # each 100px further
        shown["top"] -= 100
        with page.expect_event("load"):
            page.evaluate(f"window.scrollBy({{top: 100, behavior: 'instant'}}); {leave}")
        if "assign" in leave:
            page.go_back()
        expect_tree_place(page, "t-1-0-310", shown)


def test_tree_place_after_fragment(page: Page, trees: LiveServer) -> None:
    """Check that going back from a fragment of the same page goes back to the place, and the nodes stay as they are."""
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    scroll_to(page, tree_item(page, "Kid 0310"), 300)
    shown = tree_place(page, "t-1-0-310")
    page.evaluate("location.hash = 't-0'")
    page_until(page, lambda: page.evaluate("scrollY") < 100, "the first root")
    page.go_back()
    expect(tree_item(page, "Kid 0310")).to_be_in_viewport()
    expect_tree_place(page, "t-1-0-310", shown)


def test_tree_address_after_fragment(page: Page, trees: LiveServer) -> None:
    """Check that back from a fragment of the page, the address names the nodes opened there, and keeps the place (C2).

    The fragment names no element, so nothing scrolls, which would set the address too.
    """
    never_kept(page)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.evaluate("location.hash = 'none'")
    tree_toggle(page, "Left").click()
    expect_open_in_address(page, ["Top", "Big", "Left"])
    page.go_back()
    page_until(page, lambda: "#" not in page.url, "the entry before the fragment's")
    expect_open_in_address(page, ["Top", "Big", "Left"])
    with page.expect_event("load"):  # before a scroll's place is kept, so it's the one stored for the entry
        shown: TreePlace = page.evaluate(f"""() => {{
            window.scrollBy({{top: 2000, behavior: "instant"}});
            location.reload();
            return ({TREE_PLACE})("t-1-0-80");
        }}""")
    expect_tree_place(page, "t-1-0-80", shown)


@pytest.mark.parametrize("how", ["back", "reload"])
def test_tree_place_in_added_page(page: Page, trees: LiveServer, how: str) -> None:
    """Check that a place in a page of children added in place is kept, though the pages before it aren't."""
    never_kept(page)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    page.get_by_role("treeitem", name="Show the next 500").click()
    item = tree_item(page, "Kid 0700")
    expect(item).to_be_visible()
    scroll_to(page, item, 300)
    shown = tree_place(page, "t-1-0-700")
    if how == "back":
        item.click()
        expect(page).to_have_url(f"{trees.url}/kid700")
        page.go_back()
    else:
        page.reload()
    expect(item).to_be_in_viewport()
    assert query_of(page.url)["place"][0].startswith("t-1-0-")
    expect(tree_item(page, "Kid 0499")).to_have_count(0)
    expect_item_place(page, "t-1-0-700", shown)


@pytest.fixture(scope="session")
def wide_roots(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return a live server with `tests.test_trees.wide_roots_stage`'s classes, shared."""
    return shared_server(functools.partial(serve_stage, stage=wide_roots_stage()))


OPEN_IDS = """[...document.querySelectorAll('.tree [aria-expanded="true"]')]
    .filter((item) => !item.closest("[hidden]")).map((item) => item.id)"""
"""Evaluates to the element ids of the nodes a tree page shows open, in order."""

ROOT_ROWS = ".tree > li > .tree-row"
"""A tree page's roots' rows."""


def open_wide_roots(page: Page, server: LiveServer, entity: str | None) -> None:
    """Open three roots of `wide_roots`, one of them, `r100`, a page further, after "Full tree" at an entity, if any."""
    page.goto(f"{server.url}/_browl/tree/classes{f'?show={EX}/{entity}#shown' if entity else ''}")
    for name in ("r010", "r290", "r100"):
        tree_toggle(page, name).click()
        expect(tree_item(page, name)).to_have_attribute("aria-expanded", "true")
    page.get_by_role("treeitem", name="Show the next 500").click()
    expect(tree_item(page, "d0600")).to_be_attached()


def expect_wide_roots(page: Page, entity: str | None) -> None:
    """Check that `open_wide_roots`' nodes are open, and the roots, and the entity among them, shown."""
    assert page.evaluate(OPEN_IDS) == ["t-10", "t-100", "t-290"]
    expect(page.locator(ROOT_ROWS)).to_have_count(len(WIDE_ROOTS))
    expect(page.locator(".tree-current")).to_have_text([entity] if entity else [])


@pytest.mark.parametrize("how", ["back", "reload"])
@pytest.mark.parametrize("entity", [None, "r005"], ids=["none", "root"])
def test_tree_added_page_keeps_open_nodes(page: Page, wide_roots: LiveServer, how: str, entity: str | None) -> None:
    """Check that a reload, or going back, to a place in a page added keeps the nodes open, and the entity (F1).

    No list is cut for a place, nor the entity's own.
    """
    never_kept(page)
    open_wide_roots(page, wide_roots, entity)
    item = tree_item(page, "d0600")
    scroll_to(page, item, 400)
    shown = tree_place(page, "t-100-600")
    with page.expect_event("load"):
        if how == "back":
            item.click()
        else:
            page.reload()
    if how == "back":
        page.go_back()
    expect(item).to_be_in_viewport()
    page.wait_for_load_state()
    drawn(page)
    expect_item_place(page, "t-100-600", shown)
    expect_wide_roots(page, entity)


@NO_JS
@pytest.mark.parametrize("entity", [None, "r005"], ids=["none", "root"])
def test_tree_added_page_keeps_open_nodes_without_javascript(
    page: Page, wide_roots: LiveServer, entity: str | None
) -> None:
    """Check that, without JavaScript, "Show the next 500" keeps the nodes open, and the entity (F1)."""
    open_wide_roots(page, wide_roots, entity)
    expect_wide_roots(page, entity)


def test_tree_place_near_most_shown(page: Page, shared_server: Callable[[Build], LiveServer]) -> None:
    """Check that a reload of a page near `MAX_SHOWN` nodes keeps the place, and as many nodes open as fit (F1)."""
    server = shared_server(functools.partial(serve_stage, stage=full_stage()))
    names = WIDE_ROOTS[: 3 * FULL_OPEN : 3]
    page.goto(f"{server.url}/_browl/tree/classes?{open_query(*names)}")
    shown_open = page.evaluate(OPEN_IDS)
    assert len(shown_open) == FULL_OPEN
    scroll_to(page, page.locator("#t-120-30"), 400)
    shown = tree_place(page, "t-120-30")
    page.reload()
    expect_tree_place(page, "t-120-30", shown)
    assert page.evaluate(OPEN_IDS) == shown_open
    tree_toggle(page, "r121").click()  # past the most
    expect(page.locator("#t-121-0")).to_be_visible()
    scroll_to(page, page.locator("#t-121-30"), 400)
    shown = tree_place(page, "t-121-30")
    page.reload()
    expect(page.locator("#t-121-30")).to_be_in_viewport()
    page.wait_for_load_state()
    drawn(page)
    expect_item_place(page, "t-121-30", shown)
    assert len(page.evaluate(OPEN_IDS)) == FULL_OPEN


def test_tree_place_in_nested_pages(page: Page, places: LiveServer) -> None:
    """Check that a place in a later page of a list in a later page of another is kept by a reload."""
    page.goto(f"{places.url}/_browl/tree/classes?{open_query('classes-a')}")
    more = page.get_by_role("treeitem", name="Show the remaining 20")
    more.click()
    for name, child in [("classes-k505", "classes-m"), ("classes-m", "classes-o000")]:
        tree_toggle(page, name).click()
        expect(tree_item(page, child)).to_be_visible()
    more.click()
    item = tree_item(page, "classes-o510")
    expect(item).to_be_visible()
    scroll_to(page, item, 400)
    at = item.get_attribute("id") or ""
    shown = tree_place(page, at)
    page.reload()
    expect(item).to_be_in_viewport()
    expect_item_place(page, at, shown)


@pytest.mark.parametrize(
    ("query", "toggled"),
    [("", ()), ("", ("classes-a",)), (open_query("classes-a"), ()), (f"show={EX}/classes-o515", ())],
    ids=["plain", "opened-in-place", "opened-by-address", "entity-shown"],
)
def test_navigation_link_shows_tree_afresh(page: Page, places: LiveServer, query: str, toggled: Sequence[str]) -> None:
    """Check that the navigation bar's link to a tree page shows it as it first opens, from any state of it (S3).

    Its roots are closed, it's at the top, and nothing is marked. Going back, if the state had an address of its own,
    restores it.
    """
    plain = f"{places.url}/_browl/tree/classes"
    page.goto(f"{plain}?{query}" if query else plain)
    for name in toggled:
        tree_toggle(page, name).click()
        expect(tree_item(page, name)).to_have_attribute("aria-expanded", "true")
    page.wait_for_load_state()
    drawn(page)
    page.evaluate("window.scrollBy({top: 700, behavior: 'instant'})")
    left = page.evaluate("scrollY")
    assert left > 500
    page_until(page, lambda: page.evaluate(PLACE_KEPT), "the place to be kept")
    own_address = page.url != plain
    opened = page.locator('.tree [aria-expanded="true"]').count()
    with page.expect_event("load"):
        page.locator(".site-nav").get_by_role("link", name="Classes", exact=True).click()
    drawn(page)
    expect(page).to_have_url(plain)
    assert page.evaluate("scrollY") == 0
    expect(page.locator('.tree [aria-expanded="true"], .tree [aria-current]')).to_have_count(0)
    if own_address:
        page.go_back()
        expect(page.locator('.tree [aria-expanded="true"]')).to_have_count(opened)
        page_until(page, lambda: abs(page.evaluate("scrollY") - left) < 2, "the place to be restored")


def test_navigation_link_opens_lone_root(page: Page, trees: LiveServer) -> None:
    """Check that the navigation bar's link opens a lone root closed in place, as by default (S3)."""
    page.goto(f"{trees.url}{PROPERTY_TREE}")
    root = tree_item(page, f"{EX}/p")
    tree_toggle(page, f"{EX}/p").click()
    expect(root).to_have_attribute("aria-expanded", "false")
    page.locator(".site-nav").get_by_role("link", name="Object properties", exact=True).click()
    expect(page).to_have_url(f"{trees.url}{PROPERTY_TREE}")
    expect(root).to_have_attribute("aria-expanded", "true")


def test_tree_address_bounded(page: Page, places: LiveServer) -> None:
    """Check that an address is no longer than proxies take, and keeps the nodes at the place first, over the others."""
    half = LONG_NODES // 2  # more in the address would pass the page's own limits
    opens = open_query(*(f"{LONG_NAME}{n:03}" for n in range(half)))
    page.goto(f"{places.url}/_browl/tree/classes?{opens}")
    for n in range(half, LONG_NODES):
        tree_toggle(page, f"n{n:03}").click()
    last = tree_item(page, f"c{LONG_NODES - 1:03}")
    expect(page.locator('.tree [aria-expanded="true"]')).to_have_count(LONG_NODES)
    scroll_to(page, last, 400)
    at = last.get_attribute("id") or ""
    shown = tree_place(page, at)
    assert 7_000 < len(page.url) <= MAX_ADDRESS_CHARS
    assert query_of(page.url)["open"][-1].endswith(f"{LONG_NODES - 1:03}")
    page.reload()
    expect(last).to_be_in_viewport()
    expect_item_place(page, at, shown)
    assert page.locator('.tree [aria-expanded="true"]').count() == len(query_of(page.url)["open"])


OBO = "http://purl.obolibrary.org/obo/EX_"
"""What the IRIs of `many_open`'s classes start with."""

MANY_KIDS = 10
"""How many children each of `many_open`'s roots has."""


@pytest.fixture(scope="session")
def many_open(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return a live server with `MAX_OPEN` + 5 root classes, `a000` on, each with `MANY_KIDS` children, `a000-0` on.

    Their IRIs are as long as OBO's.
    """
    names = {f"{OBO}{n:05}00": f"a{n:03}" for n in range(MAX_OPEN + 5)}
    kids = {f"{root[:-2]}{k + 1:02}": (root, f"{name}-{k}") for root, name in names.items() for k in range(MANY_KIDS)}
    edges = [(kid, SUB_CLASS, root) for kid, (root, _) in kids.items()]
    names |= {kid: name for kid, (_, name) in kids.items()}

    entities = [(iri, EntityType.CLASS) for iri in names]
    stage = derived_stage(entities, names={iri: (name, None) for iri, name in names.items()}, edges=edges)
    return shared_server(functools.partial(serve_stage, stage=stage))


def many_open_url(server: LiveServer, count: int) -> str:
    """Return the address of `many_open`'s tree page with this many roots open, from the first."""
    opens = urllib.parse.urlencode([("open", f"{OBO}{n:05}00") for n in range(count)])
    return f"{server.url}/_browl/tree/classes?{opens}"


def test_tree_address_most_open(page: Page, many_open: LiveServer) -> None:
    """Check that an address names at most `MAX_OPEN` nodes, which a reload all shows open again (S1)."""
    page.goto(many_open_url(many_open, MAX_OPEN - 3))
    opened = page.locator('.tree [aria-expanded="true"]')
    for n in range(MAX_OPEN - 3, MAX_OPEN + 5):
        tree_toggle(page, f"a{n:03}").click()
        expect(opened).to_have_count(n + 1)  # so the next is scrolled into view
        if n == MAX_OPEN - 1:
            shown = tree_place(page, "t-99-9")
            page.reload()
            expect_tree_place(page, "t-99-9", shown)
            expect(opened).to_have_count(MAX_OPEN)
    page_until(page, lambda: len(query_of(page.url)["open"]) == MAX_OPEN, "the address to name the most nodes")
    assert query_of(page.url)["open"][-1] == f"{OBO}{MAX_OPEN + 4:05}00"  # in the window, so kept over earlier ones


@NO_JS
@pytest.mark.parametrize("count", [60, MAX_OPEN])
def test_tree_many_open_without_javascript(page: Page, many_open: LiveServer, count: int) -> None:
    """Check that, without JavaScript, a toggle keeps the other nodes open; past `MAX_OPEN`, all but one."""
    page.goto(many_open_url(many_open, count))
    opened = page.locator('.tree [aria-expanded="true"]')
    item, toggle = tree_item(page, "a102"), tree_toggle(page, "a102")
    toggle.click()
    expect(item).to_have_attribute("aria-expanded", "true")
    expect(tree_item(page, "a102-0")).to_be_in_viewport()
    expect(opened).to_have_count(min(count + 1, MAX_OPEN))
    toggle.click()
    expect(item).to_have_attribute("aria-expanded", "false")
    expect(item).to_be_in_viewport()
    expect(opened).to_have_count(min(count, MAX_OPEN - 1))


def test_tree_fragment_failure_keeps_open_nodes(page: Page, many_open: LiveServer) -> None:
    """Check that a node whose children can't be fetched loads the page with those opened in place since open too."""
    page.goto(many_open_url(many_open, 60))
    opened = page.locator('.tree [aria-expanded="true"]')
    for name in ("a080", "a060"):
        tree_toggle(page, name).click()
        expect(tree_item(page, f"{name}-0")).to_be_visible()
    tree_toggle(page, "a001").click()
    expect(opened).to_have_count(61)
    page.route(TREE_FRAGMENT, lambda route: route.abort())
    tree_toggle(page, "a090").click()
    expect(tree_item(page, "a090-0")).to_be_in_viewport()
    expect(opened).to_have_count(62)
    for name, is_open in [("a080", "true"), ("a060", "true"), ("a001", "false")]:
        expect(tree_item(page, name)).to_have_attribute("aria-expanded", is_open)


@NO_JS
def test_tree_later_page_without_javascript(page: Page, places: LiveServer) -> None:
    """Check that, without JavaScript, toggles keep the pages shown of several lists, and the entity's mark."""
    page.goto(f"{places.url}/_browl/tree/classes?{urllib.parse.urlencode([('show', f'{EX}/classes-o515')])}")
    entity = page.locator(".tree-current")
    first = tree_item(page, "classes-k500")
    for name in ("n000", "n040"):  # near enough the path to be among its first list's nodes
        toggle, item = tree_toggle(page, name), tree_item(page, name)
        for is_open in ("true", "false", "true"):
            toggle.click()
            expect(item).to_have_attribute("aria-expanded", is_open)
            expect(item).to_be_in_viewport()
            expect(entity).to_have_text("classes-o515")
            expect(first).to_be_visible()
    page.get_by_role("treeitem", name="Show the first 500").last.click()  # the inner list's
    expect(tree_item(page, "classes-o000")).to_be_visible()
    expect(first).to_be_visible()
    expect(tree_item(page, "c040")).to_be_visible()


@pytest.fixture(scope="session")
def broad(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return a live server with `tests.test_trees.broad_stage`'s classes, shared."""
    return shared_server(functools.partial(serve_stage, stage=broad_stage()))


@pytest.mark.parametrize("toggled", [(), ("c150",), ("c150", "c150"), ("b",)], ids=["none", "close", "reopen", "b"])
def test_shown_entity_same_after_reload(page: Page, broad: LiveServer, toggled: Sequence[str]) -> None:
    """Check that a page with a list cut around the path to its entity is the same after a reload, scrolled or toggled.

    `b` has more than a page of children.
    """
    page.goto(f"{broad.url}/_browl/tree/classes?show={EX}/e1#shown")
    page.wait_for_load_state()
    drawn(page)
    first = page.evaluate(TREE_PLACE, "t-0-150")
    assert [first["ids"][1], first["ids"][-2]] == ["t-0-125", "t-0-174"]
    for name in toggled:
        tree_toggle(page, name).evaluate("(toggle) => toggle.click()")  # it may be out of view
        drawn(page)
    if "b" in toggled:
        expect(tree_item(page, "d0000")).to_be_attached()
    page.evaluate("window.scrollBy({top: 60, behavior: 'instant'})")
    shown = tree_place(page, "t-0-150")
    for _ in range(2):
        page.reload()
        expect_tree_place(page, "t-0-150", shown)


class CutList(NamedTuple):
    """A list of `broad` cut around the path to an entity, for a test to show more of, before it or after it.

    Attributes:
        entity: The entity's name.
        controls: The names of the control, each time it's used, and then of the one that takes its place.
        still: The element id of the node beside the control, which stays where it is.
        added: The name of the node beside that, which the control adds.
        to: The name of a node added last, to scroll to.
        to_id: Its element id.
        shown: The names of the first and last nodes of the list then shown, which a reload shows too.
    """

    entity: str
    controls: tuple[str, ...]
    still: str
    added: str
    to: str
    to_id: str
    shown: tuple[str, str]


FIRST_PREVIOUS = CutList(
    "e1",
    ("Show the previous 50 (76–125 of 300)", "Show the previous 50 (26–75 of 300)", "Show the first 25 (1–25)"),
    "t-0-125",
    "c124",
    "c050",
    "t-0-50",
    ("c025", "c174"),
)
LATER_PREVIOUS = CutList(
    "f",
    tuple(f"Show the previous 50 ({n - 49}–{n} of 1,250)" for n in (675, 625, 575, 525, 475)),
    "t-1-675",
    "d0674",
    "d0490",
    "t-1-490",
    ("d0475", "d0724"),
)
FIRST_NEXT = CutList(
    "e1",
    ("Show the next 50 (176–225 of 300)", "Show the next 50 (226–275 of 300)", "Show the remaining 25 (276–300)"),
    "t-0-174",
    "c175",
    "c240",
    "t-0-240",
    ("c125", "c274"),
)


@pytest.mark.parametrize("how", ["click", "Enter"])
@pytest.mark.parametrize("cut", [FIRST_PREVIOUS, LATER_PREVIOUS, FIRST_NEXT], ids=["previous", "previous-page", "next"])
def test_tree_show_more_of_cut_list(page: Page, broad: LiveServer, cut: CutList, how: str) -> None:
    """Check that a cut list's controls add 50 nodes at a time in place, and a reload keeps the place among them.

    What's on the control's other side stays put. From the keyboard, the node added beside it takes the focus. After the
    reload, the entity is still shown, and the list still cut, with the same nodes and controls.
    """
    page.goto(f"{broad.url}/_browl/tree/classes?show={EX}/{cut.entity}")
    mark(page)
    page.wait_for_load_state()
    *used, left = [page.get_by_role("treeitem", name=name, exact=True) for name in cut.controls]
    scroll_to(page, used[0], 200)
    drawn(page)
    still: TreePlace = page.evaluate(TREE_PLACE, cut.still)
    if how == "click":
        used[0].click()
    else:
        used[0].focus()
        page.keyboard.press("Enter")
    added = tree_item(page, cut.added)
    expect(added).to_be_in_viewport()
    drawn(page)
    expect_item_place(page, cut.still, still)
    if how == "Enter":
        expect(added).to_be_focused()
    for control in used[1:]:
        control.click()
    expect(left).to_be_attached()
    assert marked(page)
    scroll_to(page, tree_item(page, cut.to), 300)
    shown = tree_place(page, cut.to_id)
    assert len(query_of(page.url)["place"]) == 1  # the reader's; `show=` gives the entity's
    page.reload()
    page.wait_for_load_state()
    drawn(page)
    expect_item_place(page, cut.to_id, shown)
    expect(page.locator(".tree-current")).to_have_text(cut.entity)
    expect(left).to_be_attached()
    for name, beyond in zip(cut.shown, (-1, 1), strict=True):
        expect(tree_item(page, name)).to_be_attached()
        expect(tree_item(page, f"{name[0]}{int(name[1:]) + beyond:0{len(name) - 1}}")).to_have_count(0)


@NO_JS
def test_tree_cut_list_without_javascript(page: Page, broad: LiveServer) -> None:
    """Check that, without JavaScript, a cut list's controls add 50 nodes at a time, the entity still shown."""
    page.goto(f"{broad.url}/_browl/tree/classes?show={EX}/{FIRST_NEXT.entity}")
    for name in FIRST_NEXT.controls[:-1]:
        with page.expect_event("load"):
            page.get_by_role("treeitem", name=name, exact=True).click()
    expect(page.get_by_role("treeitem", name=FIRST_NEXT.controls[-1], exact=True)).to_be_visible()
    for name in (*FIRST_NEXT.shown, FIRST_NEXT.entity):
        expect(tree_item(page, name)).to_be_visible()


# The search box (P-20, U-10, U-17, DESIGN.md §2.9 "Search")

SUGGEST = re.compile(r"/_browl/search\?suggest=1")


def serve_search(live_server: Callable[[FastAPI], OwnServer], deprecated: Sequence[str] = ()) -> OwnServer:
    """Return a live server with `tests.test_search_page`' names loaded and indexed, with these IRIs deprecated."""
    return serve_stage(live_server, search_stage(deprecated), {"NAME_PROPERTIES": ["rdfs:label", SYNONYM]})


@pytest.fixture(scope="session")
def searchable(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_search`'s live server, shared."""
    return shared_server(serve_search)


def serve_items_deprecated(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return `serve_search`'s live server, with every item deprecated."""
    return serve_search(live_server, deprecated=[f"{EX}/item{n}" for n in range(MANY_ITEMS)])


@pytest.fixture(scope="session")
def items_deprecated(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_items_deprecated`'s live server, shared."""
    return shared_server(serve_items_deprecated)


def stub_entity_pages(page: Page, server: LiveServer) -> None:
    """Answer requests for entity pages with a stub, as they'd need Fuseki."""
    page.route(
        re.compile(rf"{re.escape(server.url)}/(myoblast|heart)$"),
        lambda route: route.fulfill(status=200, content_type="text/html", body="<title>stub</title>"),
    )


def search_box(page: Page) -> Locator:
    """Return the navigation bar's search box."""
    return page.get_by_role("combobox", name="Search the ontology")


def typed(page: Page, server: LiveServer, text: str) -> Locator:
    """Open the search page, type text in the navigation bar's box, and return the box."""
    page.goto(f"{server.url}/_browl/search?{SUB_VALUES}=true")
    box = search_box(page)
    box.fill(text)
    return box


def hint(page: Page) -> Locator:
    """Return the search box's hint of its `/` shortcut."""
    return page.locator(".site-search .search-key")


def icon(page: Page) -> Locator:
    """Return the search box's magnifier."""
    return page.locator(".site-search .search-icon")


def text_end(search: Locator) -> float:
    """Return where a box's text can run to: its content's end, inside its end padding and border (left to right)."""
    end: float = search.evaluate(
        """(each) => { const style = getComputedStyle(each);
        return each.getBoundingClientRect().right - parseFloat(style.paddingRight) - parseFloat(style.borderRightWidth);
        }"""
    )
    return end


def end_padding(search: Locator) -> str:
    """Return a box's end padding, e.g. `8px`."""
    padding: str = search.evaluate("(each) => getComputedStyle(each).paddingInlineEnd")
    return padding


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_search_box_icon_and_hint(page: Page, searchable: LiveServer, size: ViewportSize) -> None:
    """Check the box's magnifier at its start and its `/` hint at its end, hidden on focus and with text (#181).

    Both are muted, and the text runs from after the icon to before the hint; with the hint hidden, to the box's end
    padding. The suggestions still open under the box, from its start.
    """
    page.set_viewport_size(size)
    page.goto(f"{searchable.url}/_browl/search")
    search = search_box(page)
    expect(icon(page)).to_be_visible()
    expect(hint(page)).to_have_text("/")
    muted = token_color(page, "muted")
    assert [each.evaluate("(each) => getComputedStyle(each).color") for each in (icon(page), hint(page))] == [muted] * 2
    field, at_start, at_end = box(search), box(icon(page)), box(hint(page))
    assert field["x"] < at_start["x"] < at_start["x"] + at_start["width"] < field["x"] + field["width"] / 4
    assert (
        field["x"] + field["width"] * 3 / 4 < at_end["x"] < at_end["x"] + at_end["width"] < field["x"] + field["width"]
    )
    text_start = search.evaluate(
        "(each) => each.getBoundingClientRect().x + parseFloat(getComputedStyle(each).paddingLeft)"
    )
    assert text_start >= at_start["x"] + at_start["width"]  # the text starts after the icon
    assert text_end(search) <= at_end["x"]  # and ends before the hint
    hint_room = end_padding(search)
    search.focus()
    expect(hint(page)).to_be_hidden()
    assert end_padding(search) == "8px"  # --sp-2
    search.blur()
    expect(hint(page)).to_be_visible()
    assert end_padding(search) == hint_room
    search.fill("myo")
    search.blur()
    expect(hint(page)).to_be_hidden()
    assert end_padding(search) == "8px"  # no gap after the clear button
    search.focus()
    expect(page.get_by_role("option")).to_have_count(3)
    assert abs(box(page.get_by_role("listbox"))["x"] - field["x"]) < 1
    assert_fits(page)


def test_search_box_width(page: Page, searchable: LiveServer) -> None:
    """Check that on a wide screen the box fills the form, beside "Advanced search" (#181)."""
    page.set_viewport_size(WIDE)
    page.goto(f"{searchable.url}/_browl/search")
    form, field = box(page.locator(".site-search")), box(search_box(page))
    link = box(page.get_by_role("link", name="Advanced search"))
    gap = rem(page) / 2  # --sp-2
    assert abs(field["x"] - form["x"]) < 1
    assert abs(link["x"] - gap - (field["x"] + field["width"])) < 1
    assert abs(link["x"] + link["width"] - (form["x"] + form["width"])) < 1


def test_search_hint_query_shown(page: Page, searchable: LiveServer) -> None:
    """Check that on the search page, whose box holds the query, the hint is hidden."""
    page.goto(f"{searchable.url}/_browl/search?q=myo")
    expect(search_box(page)).to_have_value("myo")
    expect(hint(page)).to_be_hidden()


@pytest.mark.browser_context_args(has_touch=True, is_mobile=True)
def test_search_hint_touch(page: Page, searchable: LiveServer) -> None:
    """Check that a touch screen, which has no `/` key at hand, doesn't show the hint, nor keep its room."""
    page.goto(f"{searchable.url}/_browl/search")
    assert page.evaluate("matchMedia('(hover: none)').matches")
    expect(icon(page)).to_be_visible()
    expect(hint(page)).to_be_hidden()
    assert end_padding(search_box(page)) == "8px"  # --sp-2


def test_search_hint_printed(page: Page, searchable: LiveServer) -> None:
    """Check that printed, where a keycap means nothing, the hint is hidden, and the box keeps no room for it."""
    page.goto(f"{searchable.url}/_browl/search")
    expect(hint(page)).to_be_visible()
    page.emulate_media(media="print")
    expect(hint(page)).to_be_hidden()
    assert end_padding(search_box(page)) == "8px"  # --sp-2


def test_slash_focuses_box(page: Page, searchable: LiveServer) -> None:
    """Check that `/` focuses the box from the page, selecting its text, without typing a "/" (#181)."""
    watch_policy(page)
    page.goto(f"{searchable.url}/_browl/search?q=myo")
    box = search_box(page)
    page.locator("main h1").first.click()
    page.keyboard.press("/")
    expect(box).to_be_focused()
    expect(box).to_have_value("myo")
    assert box.evaluate("(each) => [each.selectionStart, each.selectionEnd]") == [0, 3]
    page.keyboard.type("heart")
    expect(box).to_have_value("heart")
    assert violations(page) == []


@pytest.mark.parametrize("key", ["Control+/", "Meta+/", "Alt+/"])
def test_slash_with_modifier(page: Page, searchable: LiveServer, key: str) -> None:
    """Check that `/` with a modifier is left to the browser and the system: the box isn't focused."""
    page.goto(f"{searchable.url}/_browl/search")
    page.locator("main h1").first.click()
    page.keyboard.press(key)
    expect(search_box(page)).not_to_be_focused()


SLASH = "(init) => document.body.dispatchEvent(new KeyboardEvent('keydown', {key: '/', bubbles: true, ...init}))"
"""JS dispatching a `/` keydown on the page, with a `KeyboardEventInit`'s further fields, as Playwright can't type
AltGr or compose."""


@pytest.mark.parametrize(
    "init",
    [{"modifierAltGraph": True, "altKey": True}, {"ctrlKey": True, "altKey": True}],
    ids=["AltGraph", "Ctrl+Alt"],
)
def test_slash_with_altgr(page: Page, searchable: LiveServer, init: dict[str, bool]) -> None:
    """Check that `/` typed with AltGr, as some layouts need, focuses the box.

    The browser gives AltGr's state, here with Alt's, or Windows reports it as Ctrl+Alt alone.
    """
    page.goto(f"{searchable.url}/_browl/search")
    page.evaluate(SLASH, init)
    expect(search_box(page)).to_be_focused()


def test_slash_composing(page: Page, searchable: LiveServer) -> None:
    """Check that a `/` keydown while an input method composes is left to it: the box isn't focused."""
    page.goto(f"{searchable.url}/_browl/search")
    page.evaluate(SLASH, {"isComposing": True})
    expect(search_box(page)).not_to_be_focused()


def test_slash_handled(page: Page, searchable: LiveServer) -> None:
    """Check that a `/` another script has handled (`preventDefault`) is left to it: the box isn't focused."""
    page.goto(f"{searchable.url}/_browl/search")
    page.evaluate("document.body.addEventListener('keydown', (event) => event.preventDefault())")
    page.locator("main h1").first.click()
    page.keyboard.press("/")
    expect(search_box(page)).not_to_be_focused()


def test_slash_from_tree_link(page: Page, trees: LiveServer) -> None:
    """Check that `/` focuses the box from a tree page, with the focus on one of its tree's links."""
    page.goto(f"{trees.url}/_browl/tree/classes")
    item = page.get_by_role("treeitem").first
    item.focus()
    page.keyboard.press("/")
    expect(search_box(page)).to_be_focused()


def test_slash_from_entity_link(page: Page, server: LiveServer) -> None:
    """Check that `/` focuses the box from an entity page, with the focus on a link in it."""
    page.goto(f"{server.url}/example.org/thing")
    link = page.locator("main a[href]").first
    link.focus()
    page.keyboard.press("/")
    expect(search_box(page)).to_be_focused()


@pytest.mark.parametrize("field", ["box", "checkbox", "input", "textarea", "select", "editable"])
def test_slash_while_typing(page: Page, searchable: LiveServer, field: str) -> None:
    """Check that `/` typed in a field, or pressed on a form's control, stays there: the box isn't focused.

    The fields are the box itself, a filter of the search page, and others added to the page.
    """
    page.goto(f"{searchable.url}/_browl/search")
    page.evaluate(
        """() => document.querySelector('main').insertAdjacentHTML('beforeend', '<input id="t-input">'
        + '<textarea id="t-textarea"></textarea><select id="t-select"><option>a</option></select>'
        + '<div id="t-editable" contenteditable="true"></div>')"""
    )
    target = {
        "box": search_box(page),
        "checkbox": page.locator("input[name=type]").first,
    }.get(field, page.locator(f"#t-{field}"))
    target.focus()
    page.keyboard.press("/")
    expect(target).to_be_focused()
    if field in ("box", "input", "textarea"):
        expect(target).to_have_value("/")
    elif field == "editable":
        expect(target).to_have_text("/")


# The `/` shortcut's setting (WCAG 2.1.4, DESIGN.md §2.9 "Search")

SHORTCUT_KEY = "browl.slashShortcut"
"""Where `static/search.js` keeps the `/` shortcut's setting."""


def shortcut_setting(page: Page) -> Locator:
    """Return the search page's "Press / to search" switch, a checkbox with `role="switch"`."""
    return page.get_by_role("group", name="Keyboard").get_by_role("switch", name="Press / to search")


def expect_shortcut(page: Page, on: bool) -> None:
    """Check that the `/` shortcut is on or off: the hint, the box's `aria-keyshortcuts`, and `/` from the page."""
    search = search_box(page)
    expect(hint(page)).to_be_visible(visible=on)
    if on:
        expect(search).to_have_attribute("aria-keyshortcuts", "/")
    else:
        expect(search).not_to_have_attribute("aria-keyshortcuts", re.compile(".*"))
        assert end_padding(search) == "8px"  # --sp-2: no room kept for the hint
    page.locator("main h1").first.click()
    page.keyboard.press("/")
    if on:
        expect(search).to_be_focused()
        search.blur()
    else:
        expect(search).not_to_be_focused()


def test_shortcut_setting_on(page: Page, searchable: LiveServer) -> None:
    """Check that the `/` shortcut is on by default, and its setting on the search page checked."""
    page.goto(f"{searchable.url}/_browl/search")
    expect(shortcut_setting(page)).to_be_checked()
    expect_shortcut(page, on=True)


def test_shortcut_setting_off(page: Page, searchable: LiveServer) -> None:
    """Check that turning the `/` shortcut off disables it, across a reload and on other pages, and back on restores it.

    Off, the hint is hidden, and the box doesn't announce the shortcut.
    """
    watch_policy(page)
    page.goto(f"{searchable.url}/_browl/search")
    shortcut_setting(page).uncheck()
    expect_shortcut(page, on=False)
    page.reload()
    expect(shortcut_setting(page)).not_to_be_checked()
    expect_shortcut(page, on=False)
    page.goto(f"{searchable.url}/_browl/tree/classes")
    expect_shortcut(page, on=False)
    page.goto(f"{searchable.url}/_browl/search")
    shortcut_setting(page).check()
    expect_shortcut(page, on=True)
    page.reload()
    expect_shortcut(page, on=True)
    assert violations(page) == []


def test_shortcut_setting_before_drawn(page: Page, searchable: LiveServer) -> None:
    """Check that the setting is applied before the page has been parsed, so the hint isn't drawn first."""
    page.add_init_script(f"localStorage.setItem('{SHORTCUT_KEY}', 'false')")
    held: list[Route] = []
    page.route("**/search.js*", lambda route: held.append(route))
    page.goto(f"{searchable.url}/_browl/search", wait_until="commit")
    page_until(page, lambda: bool(held), "the script's request")
    # The parser waits for the script: it hasn't gone past it, to entity-page.js's.
    assert page.evaluate("document.querySelector('script[src*=\"/entity-page.js?\"]')") is None
    held[0].continue_()
    expect(shortcut_setting(page)).not_to_be_checked()
    expect(hint(page)).to_be_hidden()


def test_shortcut_setting_follows_changes(page: Page, searchable: LiveServer) -> None:
    """Check that the setting follows another tab's change, and is applied on a page from the back-forward cache."""
    page.goto(f"{searchable.url}/_browl/tree/classes")
    other = page.context.new_page()
    other.goto(f"{searchable.url}/_browl/search")
    shortcut_setting(other).uncheck()
    expect(hint(page)).to_be_hidden()
    page.evaluate(f"localStorage.setItem('{SHORTCUT_KEY}', 'true')")  # a page gets no storage event of its own
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
    expect(hint(page)).to_be_visible()


def test_shortcut_setting_storage_blocked(page: Page, searchable: LiveServer) -> None:
    """Check that with `localStorage` blocked the shortcut is on, without script errors, and can be turned off.

    Off only on that page, as it can't be kept.
    """
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.add_init_script(STORAGE_BLOCKED)
    page.goto(f"{searchable.url}/_browl/search")
    expect(shortcut_setting(page)).to_be_checked()
    expect_shortcut(page, on=True)
    shortcut_setting(page).uncheck()
    expect_shortcut(page, on=False)
    page.reload()
    expect_shortcut(page, on=True)
    assert errors == []


@NO_JS
def test_shortcut_setting_no_js(page: Page, searchable: LiveServer) -> None:
    """Check that without JS, which the shortcut and its setting need, the setting isn't shown."""
    page.goto(f"{searchable.url}/_browl/search")
    expect(page.locator(".search-settings")).to_be_hidden()
    expect(page.locator("#slash-shortcut")).to_be_hidden()


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
def test_shortcut_setting_not_searched(page: Page, searchable: LiveServer, on: bool) -> None:
    """Check that the setting isn't one of the search's parameters: not in the suggestions' requests, nor submitted."""
    page.goto(f"{searchable.url}/_browl/search")
    shortcut_setting(page).set_checked(on)
    page.locator("input[name=type]").first.check()
    with page.expect_request(SUGGEST) as suggested:
        search_box(page).fill("myo")
    expect(page.get_by_role("option")).to_have_count(2)  # a filter's still applied: Myoblast, all results
    search_box(page).press("Escape")
    search_box(page).press("Enter")
    page.wait_for_url(re.compile(r"[?&]q=myo"))
    for url in (suggested.value.url, page.url):
        names = set(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query))
        assert names <= {"q", "type", "property", SUB_VALUES, "deprecated", "suggest"}, url
        assert "type" in names, url
    expect(shortcut_setting(page)).to_be_checked(checked=on)


# Saved filters (P-43, U-48, DESIGN.md §2.9 "Search")

FILTERS_KEY = "browl.savedSearchFilters"
"""Where `static/search.js` keeps the saved search filters."""

PERSISTED = "window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))"
"""Script that shows the page as the back-forward cache would restore it."""

SUB_VALUES = "sub_property_values"
"""The parameter of the search page's switch for sub-properties' values, which it sends, as `true`, only when on."""

DEFAULT_FILTERS = [[SUB_VALUES, "true"]]
"""The filters of a search with none chosen or saved."""

SYNONYM_FILTER = [["property", SYNONYM], *DEFAULT_FILTERS]
"""The synonym property's filter, chosen with the default ones, as `static/search.js` stores it."""

TREE = "/_browl/tree/classes"
"""A page other than the search page."""

APPLY = "Apply selected filters to all searches"
"""The search page's button that saves its filters, while none are saved."""

UPDATE = "Update"
"""The search page's button that saves its filters over others saved."""

CLEAR = "Clear"
"""The search page's button that clears the saved filters."""

NONE, SAME, DIFFER = "None", "These, applied to all searches", "Differ from these"
"""The search page's state of the saved filters: none saved, the filters checked, or others."""


def filtered(page: Page) -> Locator:
    """Return the bar's "Filtered" link, to the search page with the saved filters checked."""
    return page.get_by_role("link", name="Filtered: show the saved filters")


def saved_row(page: Page) -> Locator:
    """Return the search page's row of the saved filters' state and buttons."""
    return page.locator(".saved-filters")


def saved_note(page: Page) -> Locator:
    """Return the search page's state of the saved filters."""
    return page.locator("#saved-filters-note")


def row_button(page: Page, name: str) -> Locator:
    """Return one of the saved filters' row's buttons."""
    return saved_row(page).get_by_role("button", name=name, exact=True)


def filter_choice(page: Page, name: str, value: str) -> Locator:
    """Return one of the search page's filters, by its parameter's name and value."""
    return page.locator(f"input[name={name}][value='{value}']")


def sub_property_values(page: Page) -> Locator:
    """Return the search page's switch for whether sub-properties' values count."""
    return page.get_by_role("switch", name="Include values")


def choose_filter(page: Page, name: str, value: str) -> None:
    """Set one of the search page's filters, by its parameter's name and value."""
    if name == SUB_VALUES:
        sub_property_values(page).set_checked(value == "true")
    elif name == "deprecated":  # its radio is hidden, all but its label
        page.locator(".segmented label", has=filter_choice(page, name, value)).click()
    else:
        filter_choice(page, name, value).check()


def expect_chosen(page: Page, name: str, value: str) -> None:
    """Check that one of the search page's filters is set, by its parameter's name and value."""
    if name == SUB_VALUES:
        expect(sub_property_values(page)).to_be_checked(checked=value == "true")
    else:
        expect(filter_choice(page, name, value)).to_be_checked()


def synonym_choice(page: Page) -> Locator:
    """Return the search page's filter for the synonym property."""
    return filter_choice(page, "property", SYNONYM)


def advanced_link(page: Page) -> Locator:
    """Return the bar's "Advanced search" link."""
    return page.locator(".site-bar").get_by_role("link", name="Advanced search")


def page_load(page: Page) -> int:
    """Return the served ontology's load, as the page's bar gives it."""
    return int(page.locator("#site-search").get_attribute("data-load") or "")


def set_stored(page: Page, text: str | None) -> None:
    """Store text as the saved filters, on the page's origin; None removes them."""
    page.evaluate(
        "([key, value]) => value === null ? localStorage.removeItem(key) : localStorage.setItem(key, value)",
        [FILTERS_KEY, text],
    )


def store_text(page: Page, server: LiveServer, text: str) -> None:
    """Store text as the saved filters, from the search page, with `LOAD` in it replaced by the page's load."""
    page.goto(f"{server.url}/_browl/search")
    set_stored(page, text.replace("LOAD", str(page_load(page))))


def store_filters(page: Page, server: LiveServer, filters: list[list[str]], load_offset: int = 0) -> None:
    """Store filters as saved under the served ontology's load, or one that far from it."""
    page.goto(f"{server.url}/_browl/search")
    set_stored(page, json.dumps({"load": page_load(page) + load_offset, "filters": filters}))


def stored_filters(page: Page) -> Any:
    """Return what's stored as the saved filters, parsed; None if nothing is."""
    return page.evaluate(f"JSON.parse(localStorage.getItem('{FILTERS_KEY}'))")


def save_filters(page: Page, server: LiveServer, choices: list[tuple[str, str]]) -> None:
    """Check filters on the search page, with none saved, and save them."""
    page.goto(server.url + search_href(DEFAULT_FILTERS))
    for name, value in choices:
        choose_filter(page, name, value)
    row_button(page, APPLY).click()


def suggest_myo(page: Page) -> str:
    """Type "myo" in the box, and return the suggestions' request's URL."""
    with page.expect_request(SUGGEST) as suggested:
        search_box(page).fill("myo")
    return suggested.value.url


def search_href(filters: list[list[str]]) -> str:
    """Return the search page's link with filters, as the bar's "Advanced search" carries them."""
    return "/_browl/search" + (
        f"?{urllib.parse.urlencode([(name, value) for name, value in filters])}" if filters else ""
    )


def expect_applied(page: Page, saved: list[list[str]] | None) -> None:
    """Check that the page applies the saved filters, or with None, the default ones.

    They're in the hidden fields and the links to the search page; "Filtered" shows only for saved ones.
    """
    filters = DEFAULT_FILTERS if saved is None else saved
    expect(filtered(page)).to_be_visible(visible=saved is not None)
    expect(advanced_link(page)).to_have_attribute("href", search_href(filters))
    expect(page.locator("#site-search-filtered")).to_have_attribute("href", search_href(filters))
    fields = page.locator("#site-search .bar-filter")
    assert fields.evaluate_all("(all) => all.map((each) => [each.name, each.value])") == filters


def expect_row(page: Page, note: str, buttons: list[str], show: bool = False) -> None:
    """Check the saved filters' row: its state, the buttons shown, and whether "Show" is."""
    expect(saved_note(page)).to_have_text(note)
    shown = saved_row(page).locator("button:visible")
    expect(shown).to_have_text(buttons)
    expect(saved_row(page).get_by_role("link", name="Show")).to_be_visible(visible=show)


def test_hidden_button_stays_hidden(page: Page, searchable: LiveServer) -> None:
    """Check that a `.button` with `hidden` stays hidden, which its `display` would undo: "Clear", none saved (#222)."""
    page.goto(f"{searchable.url}/_browl/search")
    expect(row_button(page, APPLY)).to_be_visible()
    clear = page.locator("#clear-filters")
    expect(clear).to_have_attribute("hidden", "")
    expect(clear).to_have_css("display", "none")


def test_saved_filters_used_from_other_pages(page: Page, searchable: LiveServer) -> None:
    """Check that the search page's button saves its filters, and searches from other pages use them across pages.

    The suggestions, "All results…" and Enter search with them, and the bar shows "Filtered". The results page then
    uses its URL's filters, which are the saved ones, and doesn't show "Filtered".
    """
    watch_policy(page)
    page.goto(f"{searchable.url}/_browl/search")
    expect_row(page, NONE, [APPLY])
    save_filters(page, searchable, [("property", SYNONYM)])
    expect_row(page, SAME, [CLEAR])
    expect(row_button(page, CLEAR)).to_be_focused()  # the saving button is hidden by what it did
    expect(page.get_by_role("status").filter(has=saved_note(page))).to_have_text(f"Saved filters: {SAME}")
    assert stored_filters(page) == {"load": page_load(page), "filters": SYNONYM_FILTER}
    expect(filtered(page)).to_be_hidden()  # the page's own filters apply here
    page.goto(searchable.url + TREE)
    expect_applied(page, SYNONYM_FILTER)
    assert query_of(suggest_myo(page))["property"] == [SYNONYM]
    expect(page.get_by_role("option")).to_have_count(2)  # the heart, all results
    all_results = page.get_by_role("option", name="All results…")
    assert query_of(all_results.get_attribute("href") or "")["property"] == [SYNONYM]
    page.reload()  # kept
    expect(filtered(page)).to_be_visible()
    search_box(page).fill("myo")
    expect(page.get_by_role("option")).to_have_count(2)
    search_box(page).press("Escape")
    search_box(page).press("Enter")
    page.wait_for_url(re.compile(r"/_browl/search\?"))
    assert query_of(page.url) == {"q": ["myo"], "property": [SYNONYM], SUB_VALUES: ["true"]}
    expect(page.locator(".hits .hit")).to_have_count(1)
    expect(synonym_choice(page)).to_be_checked()
    expect(filtered(page)).to_be_hidden()
    expect_row(page, SAME, [CLEAR])
    assert violations(page) == []


@pytest.mark.parametrize(
    "choices",
    [
        [("type", "class")],
        [("property", SYNONYM), (SUB_VALUES, "false")],
        [(SUB_VALUES, "false")],
        [("property", LABEL), ("property", SYNONYM), ("type", "class"), ("type", "named_individual")],
        [("deprecated", "false")],
    ],
    ids=["type", "direct", "direct-alone", "several", "deprecated"],
)
def test_saved_filters_each_kind(page: Page, searchable: LiveServer, choices: list[tuple[str, str]]) -> None:
    """Check that each filter, and several of a kind, are saved as checked, and sent by the suggestions and Enter."""
    save_filters(page, searchable, choices)
    expected: dict[str, list[str]] = {}
    for name, value in [*choices, *([] if (SUB_VALUES, "false") in choices else [(SUB_VALUES, "true")])]:
        if (name, value) != (SUB_VALUES, "false"):  # off, the switch sends nothing
            expected.setdefault(name, []).append(value)
    stored: dict[str, list[str]] = {}
    for name, value in stored_filters(page)["filters"]:
        stored.setdefault(name, []).append(value)
    assert stored == expected
    page.goto(searchable.url + TREE)
    assert query_of(suggest_myo(page)) == {"q": ["myo"], "suggest": ["1"], **expected}
    expect(page.get_by_role("listbox", name="Suggestions")).to_be_visible()  # so Escape closes it, not clears the box
    search_box(page).press("Escape")
    search_box(page).press("Enter")
    page.wait_for_url(re.compile(r"/_browl/search\?"))
    assert query_of(page.url) == {"q": ["myo"], **expected}
    for name, value in choices:
        expect_chosen(page, name, value)


def test_saved_filters_row_follows_choices(page: Page, searchable: LiveServer) -> None:
    """Check that the row says what saving would do as filters are checked, and "Update" replaces those saved.

    With others checked, "Show" reloads the page, with its query, and the saved filters checked. With none checked,
    saving isn't offered.
    """
    save_filters(page, searchable, [("property", SYNONYM)])
    page.goto(f"{searchable.url}/_browl/search?q=myo&type=class&{SUB_VALUES}=true")
    expect_row(page, DIFFER, [UPDATE, CLEAR], show=True)
    page.evaluate(
        """window.writes = 0; new MutationObserver(() => window.writes++).observe(
        document.getElementById('saved-filters-note'), { childList: true, characterData: true, subtree: true })"""
    )
    filter_choice(page, "type", "class").uncheck()
    expect_row(page, DIFFER, [UPDATE, CLEAR], show=True)
    assert page.evaluate("window.writes") == 0  # a live region, so not rewritten unchanged
    expect(row_button(page, UPDATE)).to_be_disabled()
    expect(row_button(page, UPDATE)).to_have_attribute("title", "Choose a filter first")
    synonym_choice(page).check()
    expect_row(page, SAME, [CLEAR])
    choose_filter(page, SUB_VALUES, "false")
    expect_row(page, DIFFER, [UPDATE, CLEAR], show=True)
    choose_filter(page, SUB_VALUES, "true")
    expect_row(page, SAME, [CLEAR])
    filter_choice(page, "type", "class").check()
    saved_row(page).get_by_role("link", name="Show").click()
    page.wait_for_url(re.compile(r"/_browl/search\?"))
    assert query_of(page.url) == {"q": ["myo"], "property": [SYNONYM], SUB_VALUES: ["true"]}
    expect_row(page, SAME, [CLEAR])
    filter_choice(page, "type", "class").check()
    row_button(page, UPDATE).click()
    expect_row(page, SAME, [CLEAR])
    assert stored_filters(page)["filters"] == [["type", "class"], *SYNONYM_FILTER]
    expect(row_button(page, CLEAR)).to_be_focused()  # "Update" is hidden by what it did


def test_saved_filters_row_same_in_any_order(page: Page, searchable: LiveServer) -> None:
    """Check that the row finds the filters checked the same as those saved, whatever their order."""
    store_filters(page, searchable, [*SYNONYM_FILTER, ["type", "class"]])
    page.goto(searchable.url + search_href([["type", "class"], *SYNONYM_FILTER]))
    expect_row(page, SAME, [CLEAR])


def test_saved_filters_row_follows_changes(page: Page, searchable: LiveServer) -> None:
    """Check that the search page's row follows another tab's saving and clearing, and the back-forward cache.

    Without a query, "Show" carries the saved filters alone.
    """
    page.goto(f"{searchable.url}/_browl/search")
    other = page.context.new_page()
    save_filters(other, searchable, [("property", SYNONYM)])
    expect_row(page, DIFFER, [UPDATE, CLEAR], show=True)
    expect(saved_row(page).get_by_role("link", name="Show")).to_have_attribute("href", search_href(SYNONYM_FILTER))
    row_button(other, CLEAR).click()
    expect_row(page, NONE, [APPLY])
    set_stored(page, json.dumps({"load": page_load(page), "filters": SYNONYM_FILTER}))
    page.evaluate(PERSISTED)
    expect_row(page, DIFFER, [UPDATE, CLEAR], show=True)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_filtered_look(page: Page, searchable: LiveServer, scheme: ColorScheme) -> None:
    """Check that "Filtered" is an "on" chip, the sliders icon and its word in the "done" colors, without violations."""
    watch_policy(page)
    page.emulate_media(color_scheme=scheme)
    store_filters(page, searchable, SYNONYM_FILTER)
    page.goto(searchable.url + TREE)
    chip = filtered(page)
    expect(chip).to_be_visible()
    colors = "(each) => [getComputedStyle(each).backgroundColor, getComputedStyle(each).color]"
    assert chip.evaluate(colors) == [token_color(page, "done-bg"), token_color(page, "done-fg")]
    expect(chip.locator("svg")).to_have_count(1)
    assert violations(page) == []


def test_filtered_link_shows_saved_filters(page: Page, searchable: LiveServer) -> None:
    """Check that the bar's "Filtered" opens the search page with the saved filters checked, where they're cleared."""
    store_filters(page, searchable, SYNONYM_FILTER)
    page.goto(searchable.url + TREE)
    filtered(page).click()
    page.wait_for_url(re.compile(r"/_browl/search\?"))
    assert query_of(page.url) == {"property": [SYNONYM], SUB_VALUES: ["true"]}
    expect(synonym_choice(page)).to_be_checked()
    expect_row(page, SAME, [CLEAR])


def test_advanced_search_link_carries_saved_filters(page: Page, searchable: LiveServer) -> None:
    """Check that the bar's "Advanced search" opens the search page with the saved filters checked, until cleared.

    On the search page too, the link carries the saved filters, not the page's.
    """
    filters = [["property", SYNONYM]]  # with the switch for sub-properties' values off
    store_filters(page, searchable, filters)
    page.goto(searchable.url + TREE)
    advanced_link(page).click()
    page.wait_for_url(re.compile(r"/_browl/search\?"))
    assert query_of(page.url) == {"property": [SYNONYM]}
    expect(synonym_choice(page)).to_be_checked()
    expect_chosen(page, SUB_VALUES, "false")
    filter_choice(page, "type", "class").check()  # the page's, not saved
    expect(advanced_link(page)).to_have_attribute("href", search_href(filters))
    row_button(page, CLEAR).click()
    expect(advanced_link(page)).to_have_attribute("href", search_href(DEFAULT_FILTERS))


def test_filters_used_alone_not_saved(page: Page, searchable: LiveServer) -> None:
    """Check that searching with the search page's filters doesn't save them for searches from other pages."""
    page.goto(f"{searchable.url}/_browl/search")
    synonym_choice(page).check()
    search_box(page).fill("myo")
    search_box(page).press("Escape")
    search_box(page).press("Enter")
    page.wait_for_url(re.compile(r"[?&]property="))
    page.goto(searchable.url + TREE)
    expect_applied(page, None)
    assert "property" not in query_of(suggest_myo(page))
    expect(page.get_by_role("option")).to_have_count(3)  # Myoblast, the heart, all results
    assert stored_filters(page) is None


def test_saved_filters_not_on_search_page(page: Page, searchable: LiveServer) -> None:
    """Check that the search page's URL keeps its own filters: the saved ones aren't added to its box."""
    store_filters(page, searchable, SYNONYM_FILTER)
    page.goto(f"{searchable.url}/_browl/search?q=heart")
    expect(page.locator(".hits .hit")).to_have_count(1)  # by its label, not a synonym
    expect(synonym_choice(page)).not_to_be_checked()
    assert "property" not in query_of(suggest_myo(page))
    expect(page.locator("#site-search .bar-filter")).to_have_count(0)


@pytest.mark.parametrize("checked", [True, False], ids=["checked", "none-checked"])
def test_saved_filters_cleared(page: Page, searchable: LiveServer, checked: bool) -> None:
    """Check that the search page's "Clear" clears the saved filters, by the keyboard, and where the focus goes.

    "Clear" hides, so the focus moves to the saving button if it's enabled, else to the first filter.
    """
    store_filters(page, searchable, SYNONYM_FILTER)
    page.goto(f"{searchable.url}/_browl/search" + f"?{SUB_VALUES}=true" + ("&type=class" if checked else ""))
    row_button(page, CLEAR).focus()
    page.keyboard.press("Enter")
    expect_row(page, NONE, [APPLY])
    if checked:
        expect(row_button(page, APPLY)).to_be_focused()
    else:
        expect(row_button(page, APPLY)).to_be_disabled()
        expect(page.locator("input[form='site-search'][name]").first).to_be_focused()
    assert stored_filters(page) is None
    page.goto(searchable.url + TREE)
    expect_applied(page, None)


def test_saved_filters_follow_changes(page: Page, searchable: LiveServer) -> None:
    """Check that the bar follows another tab's saving and clearing of filters, and its clearing of all storage."""
    page.goto(searchable.url + TREE)
    other = page.context.new_page()
    save_filters(other, searchable, [("property", SYNONYM)])
    expect_applied(page, SYNONYM_FILTER)
    assert query_of(suggest_myo(page))["property"] == [SYNONYM]
    row_button(other, CLEAR).click()
    expect_applied(page, None)
    row_button(other, APPLY).click()
    expect_applied(page, SYNONYM_FILTER)
    other.evaluate("localStorage.clear()")  # a `storage` event with no key
    expect_applied(page, None)


def test_saved_filters_follow_back_forward_cache(page: Page, searchable: LiveServer) -> None:
    """Check that a page from the back-forward cache applies the filters saved since, and drops those cleared."""
    store_filters(page, searchable, SYNONYM_FILTER)
    page.goto(searchable.url + TREE)
    expect_applied(page, SYNONYM_FILTER)
    set_stored(page, None)  # a page gets no storage event of its own
    page.evaluate(PERSISTED)
    expect_applied(page, None)
    set_stored(page, json.dumps({"load": page_load(page), "filters": SYNONYM_FILTER}))
    page.evaluate(PERSISTED)
    expect_applied(page, SYNONYM_FILTER)


@pytest.mark.parametrize("load_offset", [-1, 1], ids=["earlier", "later"])
def test_saved_filters_from_other_load_ignored(page: Page, searchable: LiveServer, load_offset: int) -> None:
    """Check that filters saved under another load are ignored, as its properties may differ, but not removed.

    A page still open on an older load mustn't remove filters saved under a newer one, and a load's time may not grow.
    """
    store_filters(page, searchable, SYNONYM_FILTER, load_offset=load_offset)
    page.reload()
    expect_row(page, NONE, [APPLY])
    expect(advanced_link(page)).to_have_attribute("href", search_href(DEFAULT_FILTERS))
    page.goto(searchable.url + TREE)
    expect_applied(page, None)
    assert "property" not in query_of(suggest_myo(page))
    assert stored_filters(page)["filters"] == SYNONYM_FILTER


def test_saved_filters_without_load(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that a page with no ontology served, so no load, ignores saved filters, and keeps them."""
    server = live_server(make_app())
    page.goto(f"{server.url}/_browl/admin/upload")
    expect(page.locator("#site-search")).not_to_have_attribute("data-load", re.compile(".*"))
    stored = json.dumps({"load": 1, "filters": SYNONYM_FILTER})
    set_stored(page, stored)
    page.reload()
    expect_applied(page, None)
    assert stored_filters(page) == json.loads(stored)


def test_saved_filters_not_saved_without_load(page: Page, searchable: LiveServer) -> None:
    """Check that the search page doesn't save filters it can't tie to a load, and says so."""
    page.goto(f"{searchable.url}/_browl/search")
    page.evaluate("document.getElementById('site-search').removeAttribute('data-load')")
    synonym_choice(page).check()
    row_button(page, APPLY).click()
    expect(saved_note(page)).to_have_text("Not saved: reload the page and try again.")
    assert stored_filters(page) is None


@pytest.mark.parametrize(
    "stored",
    [
        "not JSON",
        json.dumps(SYNONYM_FILTER),  # without its load
        '{"load": "1", "filters": []}',
        '{"load": LOAD, "filters": {"property": "x"}}',
        '{"load": LOAD, "filters": [["q", "x"]]}',
        '{"load": LOAD, "filters": [["type"]]}',
        '{"load": LOAD, "filters": [["property", 1]]}',
    ],
)
def test_saved_filters_invalid_ignored(page: Page, searchable: LiveServer, stored: str) -> None:
    """Check that saved filters that aren't the search's filters, saved under a load, are ignored."""
    store_text(page, searchable, stored)
    page.goto(searchable.url + TREE)
    expect_applied(page, None)
    assert set(query_of(suggest_myo(page))) == {"q", "suggest", SUB_VALUES}


def test_saved_filters_storage_blocked(page: Page, searchable: LiveServer) -> None:
    """Check that with `localStorage` blocked saving says so, and the box searches without filters, without errors."""
    errors: list[PlaywrightError] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.add_init_script(STORAGE_BLOCKED)
    save_filters(page, searchable, [("property", SYNONYM)])
    refused = "Not saved: this browser doesn't let the site keep them."
    expect(saved_note(page)).to_have_text(refused)
    page.evaluate(PERSISTED)  # the row is redrawn, without the stale message
    expect_row(page, NONE, [APPLY])
    row_button(page, APPLY).click()
    expect(saved_note(page)).to_have_text(refused)
    synonym_choice(page).uncheck()  # the message lasts until the choices change
    expect_row(page, NONE, [APPLY])
    page.goto(searchable.url + TREE)
    expect_applied(page, None)
    assert "property" not in query_of(suggest_myo(page))
    expect(page.get_by_role("option")).to_have_count(3)
    assert errors == []


@NO_JS
def test_saved_filters_no_js(page: Page, searchable: LiveServer) -> None:
    """Check that without JS, which saved filters need, neither "Filtered" nor the saved filters' row is shown.

    Submitting from a filtered results page keeps its filters, as they belong to the bar's form.
    """
    page.goto(searchable.url + TREE)
    expect(page.locator("#site-search-filtered")).to_be_hidden()
    page.goto(f"{searchable.url}/_browl/search?q=heart&property={urllib.parse.quote(SYNONYM, safe='')}")
    expect(saved_row(page)).to_be_hidden()
    box = page.locator("#site-search-box")
    box.fill("myo")
    box.press("Enter")
    page.wait_for_url(re.compile(r"[?&]q=myo"))
    assert query_of(page.url)["property"] == [SYNONYM]


OPTION_LOOK = "(each) => [getComputedStyle(each).outlineStyle, getComputedStyle(each).backgroundColor]"
"""An autocomplete option's outline style and background color."""


def test_search_suggests_and_keys(page: Page, searchable: LiveServer) -> None:
    """Check the combobox pattern's keys, pointer and focus, and the status region (U-17).

    Typing lists suggestions and announces how many; Down and Up move the active option, which is highlighted, and past
    either end back to the box; hovering marks an option; Alt+Down opens the list with none active; Tab closes it and
    focus reopens it; Escape closes it, then clears the box.
    """
    page.goto(f"{searchable.url}/_browl/search")
    box = search_box(page)
    status = page.locator("#site-search-status")
    box.fill("myo")
    listbox = page.get_by_role("listbox", name="Suggestions")
    expect(listbox).to_be_visible()
    expect(box).to_have_attribute("aria-expanded", "true")
    options = listbox.get_by_role("option")
    expect(options).to_have_count(3)  # two hits and "All results…"
    expect(status).to_have_text("2 suggestions")
    no_active = re.compile(".*")
    box.press("ArrowDown")
    expect(box).to_have_attribute("aria-activedescendant", "search-option-0")
    expect(options.nth(0)).to_have_attribute("aria-selected", "true")
    active, inactive = (options.nth(index).evaluate(OPTION_LOOK) for index in (0, 1))
    assert active[0] == "solid" and inactive[0] == "none"  # the active option is outlined, and has a background
    assert active[1] != inactive[1]
    box.press("ArrowUp")  # from the first, back to the box
    expect(box).not_to_have_attribute("aria-activedescendant", no_active)
    expect(options.nth(0)).to_have_attribute("aria-selected", "false")
    box.press("ArrowDown")
    box.press("ArrowDown")
    box.press("ArrowDown")
    expect(box).to_have_attribute("aria-activedescendant", "search-option-all")
    box.press("ArrowDown")  # past the end, back to the box
    expect(box).not_to_have_attribute("aria-activedescendant", no_active)
    box.press("ArrowUp")  # from none, to the last
    expect(box).to_have_attribute("aria-activedescendant", "search-option-all")
    options.nth(1).hover()
    expect(box).to_have_attribute("aria-activedescendant", "search-option-1")
    expect(options.nth(1)).to_have_attribute("aria-selected", "true")
    expect(options.nth(2)).to_have_attribute("aria-selected", "false")
    page.mouse.move(0, 0)  # else the reopened list's option under the pointer is marked again
    expect(box).to_be_focused()
    box.press("Escape")
    expect(listbox).to_be_hidden()
    expect(box).to_have_attribute("aria-expanded", "false")
    box.press("Alt+ArrowDown")
    expect(listbox).to_be_visible()
    expect(box).not_to_have_attribute("aria-activedescendant", no_active)
    box.press("Tab")
    expect(listbox).to_be_hidden()
    expect(box).to_have_attribute("aria-expanded", "false")
    box.focus()
    expect(listbox).to_be_visible()
    expect(box).to_have_attribute("aria-expanded", "true")
    box.press("Escape")
    box.press("Escape")
    expect(box).to_have_value("")
    expect(status).to_have_text("")
    box.fill("myob")
    expect(options).to_have_count(2)
    expect(status).to_have_text("1 suggestion")


def test_search_enter_follows_option(page: Page, searchable: LiveServer) -> None:
    """Check that Enter on an active option opens its entity's page."""
    stub_entity_pages(page, searchable)
    box = typed(page, searchable, "myo")
    expect(page.get_by_role("option")).to_have_count(3)
    box.press("ArrowDown")
    box.press("ArrowDown")
    box.press("Enter")
    expect(page).to_have_url(f"{searchable.url}/heart")


def test_search_click_follows_option(page: Page, searchable: LiveServer) -> None:
    """Check that clicking an option opens its entity's page."""
    stub_entity_pages(page, searchable)
    typed(page, searchable, "myo")
    page.get_by_role("option").first.click()
    expect(page).to_have_url(f"{searchable.url}/myoblast")


def test_search_enter_without_option_opens_results(page: Page, searchable: LiveServer) -> None:
    """Check that Enter with no active option opens the full results page."""
    box = typed(page, searchable, "myo")
    expect(page.get_by_role("option")).to_have_count(3)
    box.press("Enter")
    expect(page).to_have_url(
        f"{searchable.url}/_browl/search?q=myo&{SUB_VALUES}=true&deprecated=any"
    )  # with the page's filters
    expect(page.locator(".hits .hit")).to_have_count(2)


@pytest.mark.parametrize("javascript", [True, pytest.param(False, marks=NO_JS)])
def test_search_enter_elsewhere(page: Page, searchable: LiveServer, javascript: bool) -> None:
    """Check that Enter in the box on a page other than the search page sends the query with the default filters."""
    page.goto(searchable.url + "/_browl/tree/classes")
    box = search_box(page)
    box.fill("myo")
    if javascript:
        expect(page.get_by_role("option")).to_have_count(3)
    box.press("Enter")
    expect(page).to_have_url(f"{searchable.url}/_browl/search?q=myo&{SUB_VALUES}=true")
    expect_chosen(page, SUB_VALUES, "true")


def test_search_all_results_option(page: Page, searchable: LiveServer) -> None:
    """Check that "All results…" opens the full results page for the query."""
    typed(page, searchable, "he")
    page.get_by_role("option", name="All results…").click()
    expect(page).to_have_url(f"{searchable.url}/_browl/search?q=he&{SUB_VALUES}=true")


def test_search_any_order(page: Page, searchable: LiveServer) -> None:
    """Check that the suggestions' word order, by keyboard, applies to them, Enter and the results page (U-65)."""
    path = f"{searchable.url}/_browl/search"
    hits = page.locator("table.hits a.hit")
    options = page.locator("#site-search-list [role=option]")
    box = typed(page, searchable, "muscle heart")
    expect(options).to_have_text(["No matches", "All results…", re.compile("As typed.*Any", re.DOTALL)])
    box.press("ArrowUp")
    box.press("Enter")
    expect(options.first).to_contain_text("heart muscle")
    expect(page.locator("#site-search-status")).to_have_text("1 suggestion")
    expect(box).to_have_attribute("aria-activedescendant", "search-option-word-order")  # so Enter switches it back
    box.type("x")
    expect(page.locator("#site-search-status")).to_have_text("No matches. In any order, each word must be complete.")
    box.press("Backspace")
    expect(options.first).to_contain_text("heart muscle")
    box.press("Enter")
    expect(page).to_have_url(re.compile(r"[?&]match=any-order(&|$)"))
    expect(hits).to_have_text(["heart muscle"])
    order = page.get_by_role("navigation", name="Word order")
    order.get_by_role("link", name="As typed").click()
    expect(page).to_have_url(f"{path}?q=muscle%20heart&{SUB_VALUES}=true")
    expect(hits).to_have_count(0)
    order.get_by_role("link", name="Any", exact=True).click()
    expect(hits).to_have_text(["heart muscle"])
    search_box(page).fill("heart muscle")
    search_box(page).press("Enter")
    expect(page).to_have_url(re.compile(r"q=heart\+muscle&.*match=any-order|match=any-order&.*q=heart\+muscle"))


def test_search_word_order_clicked(page: Page, searchable: LiveServer) -> None:
    """Check that a click switches the suggestions' word order, unless on the choice that's on, and Enter then searches.

    On a results page in any order, switching it back also counts for the next search.
    """
    page.goto(f"{searchable.url}/_browl/search?q=muscle+heart&match=any-order")
    box = search_box(page)
    box.fill("muscle  heart")
    options = page.locator("#site-search-list [role=option]")
    expect(options.first).to_contain_text("heart muscle")
    choices = page.locator("#search-option-word-order")
    asked: list[str] = []
    page.on("request", lambda request: asked.append(request.url))
    choices.locator(".segment", has_text="Any").click()
    choices.locator(".segment", has_text="As typed").click()
    expect(options.first).to_have_text("No matches")
    assert len(asked) == 1  # the second click's alone
    expect(box).to_be_focused()
    box.press("Enter")
    expect(page).to_have_url(re.compile(r"q=muscle\+\+heart"))
    assert "match=" not in page.url


def test_search_word_order_activated(page: Page, searchable: LiveServer) -> None:
    """Check that a click on the word order's control as a whole, as a screen reader sends, switches it."""
    typed(page, searchable, "muscle heart")
    control = page.locator("#search-option-word-order")
    control.dispatch_event("click")
    expect(control.locator(".chosen")).to_contain_text("Any")
    expect(page.locator("#search-option-0")).to_contain_text("heart muscle")


def test_search_word_order_row(page: Page, searchable: LiveServer) -> None:
    """Check that the word order shares a row with "All results…", which stays put, and that only its control acts.

    The pointer doesn't make the control active, so Enter then opens all results.
    """
    box = typed(page, searchable, "muscle")
    all_results = page.locator("#search-option-all")
    expect(page.locator("#search-option-0")).to_be_visible()
    alone = all_results.bounding_box()
    box.fill("muscle heart")
    order = page.locator("#site-search-list .word-order")
    expect(order).to_be_visible()
    area, beside = order.bounding_box(), all_results.bounding_box()
    assert alone is not None and area is not None and beside is not None
    assert area["x"] >= beside["x"] + beside["width"] - 1
    assert beside["y"] < area["y"] + area["height"] and area["y"] < beside["y"] + beside["height"]
    assert (beside["x"], beside["height"]) == pytest.approx((alone["x"], area["height"]), abs=1)
    order.hover(position={"x": 20, "y": area["height"] / 2})  # its label
    order.click(position={"x": 20, "y": area["height"] / 2})
    page.locator("#search-option-word-order").hover()
    expect(box).not_to_have_attribute("aria-activedescendant", re.compile(""))
    expect(page.get_by_role("option", name="Word order: As typed (chosen) Any")).to_be_visible()
    expect(page.locator("#search-option-none")).to_have_text("No matches")
    expect(box).to_be_focused()
    box.press("Enter")
    expect(page).to_have_url(re.compile(r"/_browl/search\?q=muscle\+heart&"))
    assert "match=" not in page.url


def test_search_word_order_with_saved_filters(page: Page, searchable: LiveServer) -> None:
    """Check that the word order is kept when the saved filters are applied again, and isn't saved with them."""
    box = typed(page, searchable, "muscle heart")
    page.locator("#search-option-word-order").locator(".segment", has_text="Any").click()
    expect(page.locator("#site-search-list [role=option]").first).to_contain_text("heart muscle")
    box.press("Escape")
    page.get_by_role("checkbox", name="Class", exact=True).check()
    page.get_by_role("button", name="Apply selected filters to all searches").click()
    saved = page.evaluate("localStorage.getItem('browl.savedSearchFilters')")
    assert "class" in saved and "match" not in saved
    expect(page.locator("input[form=site-search][name=match]")).to_have_value("any-order")


def word_choice(page: Page, name: str) -> Locator:
    """Return one of the choices of the suggestions' word order."""
    return page.locator("#search-option-word-order .segment", has_text=name)


def hold_any_order(page: Page) -> list[Route]:
    """Hold the requests for suggestions in any order, and return the list they're added to."""
    held: list[Route] = []
    page.route(
        SUGGEST, lambda route: held.append(route) if "match=any-order" in route.request.url else route.continue_()
    )
    return held


def test_search_word_order_clicked_twice(page: Page, searchable: LiveServer) -> None:
    """Check that the control shows the order clicked at once, and that a click on it again changes nothing.

    If the request then fails, the control still shows the order that Enter uses.
    """
    box = typed(page, searchable, "muscle heart")
    held = hold_any_order(page)
    word_choice(page, "Any").click()
    page_until(page, lambda: bool(held), "the request in any order")
    expect(page.get_by_role("option", name="Word order: As typed Any (chosen)")).to_be_visible()
    word_choice(page, "Any").click()
    expect(page.locator("#search-option-word-order .chosen")).to_contain_text("Any")
    expect(page.locator("input[form=site-search][name=match]")).to_have_value("any-order")
    assert len(held) == 1
    held[0].abort()
    box.press("Enter")
    page.wait_for_url(re.compile(r"[?&]match=any-order(&|$)"))


def test_search_word_order_click_clears_active(page: Page, searchable: LiveServer) -> None:
    """Check that after a click on the word order, Enter searches, even if the pointer passed over a suggestion."""
    box = typed(page, searchable, "heart mus")
    page.locator("#search-option-0").hover()
    expect(box).to_have_attribute("aria-activedescendant", "search-option-0")
    held = hold_any_order(page)
    word_choice(page, "Any").click()
    page_until(page, lambda: bool(held), "the request in any order")
    expect(box).not_to_have_attribute("aria-activedescendant", re.compile(""))
    box.press("Enter")
    page.wait_for_url(re.compile(r"/_browl/search\?.*match=any-order"))


def test_search_word_order_typed_on(page: Page, searchable: LiveServer) -> None:
    """Check that typing on after switching the word order by keyboard leaves no option active, so Enter searches."""
    box = typed(page, searchable, "muscle hear")
    expect(page.locator("#search-option-word-order")).to_be_visible()
    held: list[Route] = []
    first = re.compile(r"[?&]q=muscle(\+|%20)hear&")
    page.route(SUGGEST, lambda route: held.append(route) if first.search(route.request.url) else route.continue_())
    box.press("ArrowUp")
    box.press("Enter")
    page_until(page, lambda: bool(held), "the request in any order")
    box.press("t")
    expect(page.locator("#search-option-0")).to_contain_text("heart muscle")
    expect(box).not_to_have_attribute("aria-activedescendant", re.compile(""))
    box.press("Enter")
    page.wait_for_url(re.compile(r"/_browl/search\?"))
    assert query_of(page.url)["match"] == ["any-order"]


def test_search_word_order_elsewhere(page: Page, searchable: LiveServer) -> None:
    """Check the word order on a page other than the search page, with saved filters, which it keeps.

    It outlasts the filters' being applied again, as when the page comes from the back-forward cache.
    """
    store_filters(page, searchable, SYNONYM_FILTER)
    page.goto(searchable.url + TREE)
    box = search_box(page)
    box.fill("tissue cardiac")
    expect(page.locator("#search-option-none")).to_be_visible()
    with page.expect_request(SUGGEST) as suggested:
        word_choice(page, "Any").click()
    expected = {"q": ["tissue cardiac"], "match": ["any-order"], "property": [SYNONYM], SUB_VALUES: ["true"]}
    assert query_of(suggested.value.url) == {**expected, "suggest": ["1"]}
    expect(page.locator("#search-option-0")).to_contain_text("cardiac muscle tissue")
    page.evaluate(PERSISTED)
    expect_applied(page, SYNONYM_FILTER)
    box.press("Enter")
    page.wait_for_url(re.compile(r"/_browl/search\?"))
    assert query_of(page.url) == expected


def test_saved_filters_show_keeps_word_order(page: Page, searchable: LiveServer) -> None:
    """Check that "Show" keeps the query's word order with the saved filters."""
    store_filters(page, searchable, SYNONYM_FILTER)
    page.goto(f"{searchable.url}/_browl/search?q=muscle+heart&match=any-order&type=class")
    show = saved_row(page).get_by_role("link", name="Show")
    expect(show).to_be_visible()
    assert query_of(show.get_attribute("href") or "") == {
        "q": ["muscle heart"],
        "match": ["any-order"],
        "property": [SYNONYM],
        SUB_VALUES: ["true"],
    }


def test_saved_filters_cleared_after_word_order(page: Page, searchable: LiveServer) -> None:
    """Check that "Clear" moves the focus to the first filter, not to the word order's hidden field."""
    store_filters(page, searchable, SYNONYM_FILTER)
    box = typed(page, searchable, "muscle heart")
    word_choice(page, "Any").click()
    expect(page.locator("#search-option-0")).to_contain_text("heart muscle")
    box.press("Escape")
    row_button(page, CLEAR).click()
    expect_row(page, NONE, [APPLY])
    expect(page.locator("input[name=type]").first).to_be_focused()


@NO_JS
def test_search_any_order_no_js(page: Page, searchable: LiveServer) -> None:
    """Check that, without JS, the results page's links switch the word order, which the next search keeps."""
    page.goto(f"{searchable.url}/_browl/search?q=muscle+heart&{SUB_VALUES}=true")
    hits = page.locator("table.hits a.hit")
    expect(hits).to_have_count(0)
    order = page.get_by_role("navigation", name="Word order")
    order.get_by_role("link", name="Any", exact=True).click()
    expect(hits).to_have_text(["heart muscle"])
    box = page.locator("#site-search-box")
    box.fill("tissue cardiac")
    box.press("Enter")
    page.wait_for_url(re.compile(r"[?&]q=tissue"))
    assert query_of(page.url)["match"] == ["any-order"]
    expect(hits).to_have_count(1)
    order.get_by_role("link", name="As typed").click()
    expect(hits).to_have_count(0)
    assert "match" not in query_of(page.url)


def test_search_only_latest_shown(page: Page, searchable: LiveServer) -> None:
    """Check that a slow response for earlier text never replaces the suggestions for the text typed since."""
    held: list[Route] = []
    failed: list[str] = []
    page.on("requestfailed", lambda request: failed.append(request.url))
    page.route(SUGGEST, lambda route: held.append(route) if "q=m&" in route.request.url + "&" else route.continue_())
    box = typed(page, searchable, "m")
    page_until(page, lambda: bool(held), "the first request")
    box.fill("myo")
    expect(page.get_by_role("option")).to_have_count(3)
    page_until(page, lambda: held[0].request.url in failed, "htmx to abort the first request")
    with contextlib.suppress(PlaywrightError):
        held[0].continue_()
    expect(page.get_by_role("option")).to_have_count(3)


@NO_JS
def test_search_without_javascript(page: Page, searchable: LiveServer) -> None:
    """Check that, without JS, submitting the box opens the full results page (U-17)."""
    page.goto(f"{searchable.url}/_browl/search?{SUB_VALUES}=true")
    box = page.locator("#site-search-box")
    box.fill("myo")
    box.press("Enter")
    # with the page's filters
    expect(page).to_have_url(f"{searchable.url}/_browl/search?q=myo&{SUB_VALUES}=true&deprecated=any")
    expect(page.locator(".hits .hit")).to_have_count(2)


@pytest.mark.parametrize("javascript", [True, pytest.param(False, marks=NO_JS)])
def test_search_lists_without_text(page: Page, searchable: LiveServer, javascript: bool) -> None:
    """Check that, with or without JS, submitting filters with a blank box lists the entities they allow."""
    page.goto(f"{searchable.url}/_browl/search")
    filter_choice(page, "type", "object_property").check()
    choose_filter(page, "deprecated", "false")
    page.get_by_role("button", name="Search", exact=True).click()
    expect(page).to_have_url(f"{searchable.url}/_browl/search?q=&type=object_property&deprecated=false")
    expect(page.locator(".hits .hit")).to_have_text(["has part"])
    expect(filter_choice(page, "deprecated", "false")).to_be_checked()


@pytest.mark.parametrize("javascript", [True, pytest.param(False, marks=NO_JS)])
def test_search_pager(page: Page, searchable: LiveServer, javascript: bool) -> None:
    """Check that the results page's pager (P-45) loads whole pages, with or without JS.

    Enter in the page box submits its form, which has no button; page 1 loads the first page's URL, without `page`.
    """
    search = f"{searchable.url}/_browl/search"
    page.goto(f"{search}?q=item&type=class")
    results_pager = page.get_by_role("navigation", name="Result pages")
    expect(results_pager).to_have_text(re.compile(r"^\s*Previous page\s+Page\s+of\s+2\s*Next page\s*$"))
    expect(results_pager.get_by_role("button")).to_have_count(0)
    expect(page.locator(".results-head")).to_contain_text(f"Showing 1–{PAGE_SIZE} of {MANY_ITEMS}")
    results_pager.get_by_role("link", name="Next page").click()
    expect(page).to_have_url(f"{search}?q=item&type=class&page=2")
    expect(results_pager.get_by_role("spinbutton")).to_have_value("2")
    expect(page.locator(".hits .hit")).to_have_count(MANY_ITEMS - PAGE_SIZE)
    results_pager.get_by_role("spinbutton").fill("1")
    results_pager.get_by_role("spinbutton").press("Enter")
    expect(page).to_have_url(f"{search}?q=item&type=class")
    expect(page.locator(".hits .hit")).to_have_count(PAGE_SIZE)


@pytest.mark.parametrize(("width", "one_line"), [(1000, True), (360, False)])
def test_search_hit_one_line(page: Page, searchable: LiveServer, width: int, one_line: bool) -> None:
    """Check that a results-page hit, with its CURIE and property, takes one line on a wide screen, else wraps."""
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{searchable.url}/_browl/search?q=myo")
    hit = page.locator(".hits tbody tr").nth(1)  # myocardium → heart muscle, ex:heart
    name, curie = hit.locator(".hit-name").bounding_box(), hit.locator(".hit-id").bounding_box()
    shown = hit.locator(".hit-property").bounding_box()
    assert name is not None and curie is not None and shown is not None
    assert (abs(name["y"] - curie["y"]) < name["height"]) is one_line
    assert (abs(name["y"] - shown["y"]) < name["height"]) is one_line


def test_search_escape_outlasts_pending_answer(page: Page, searchable: LiveServer) -> None:
    """Check that the answer to a request pending when Escape closed the list doesn't reopen it."""
    held: list[Route] = []
    page.route(SUGGEST, lambda route: held.append(route) if "q=myo&" in route.request.url + "&" else route.continue_())
    box = typed(page, searchable, "he")
    listbox = page.get_by_role("listbox", name="Suggestions")
    expect(listbox.get_by_role("option")).to_have_count(2)
    box.fill("myo")
    page_until(page, lambda: bool(held), "the request for myo")
    box.press("Escape")
    expect(listbox).to_be_hidden()
    held[0].continue_()
    expect(page.locator("#site-search-list [role=option]")).to_have_count(3)  # the answer, swapped in
    expect(listbox).to_be_hidden()
    expect(box).to_have_attribute("aria-expanded", "false")


def test_search_cleared_box_ignores_pending_answer(page: Page, searchable: LiveServer) -> None:
    """Check that once Escape has cleared the box, the answer to the old text's pending request is never shown."""
    held: list[Route] = []
    failed: list[str] = []
    page.on("requestfailed", lambda request: failed.append(request.url))
    page.route(SUGGEST, lambda route: held.append(route) if "q=myo&" in route.request.url + "&" else route.continue_())
    box = typed(page, searchable, "myo")
    page_until(page, lambda: bool(held), "the request for myo")
    with page.expect_response(lambda response: "q=&" in response.url + "&"):
        box.press("Escape")  # the list isn't open, so this clears the box
    expect(box).to_have_value("")
    page_until(page, lambda: held[0].request.url in failed, "htmx to abort the request for myo")
    with contextlib.suppress(PlaywrightError):
        held[0].continue_()
    expect(page.locator("#site-search-list [role=option]")).to_have_count(0)
    expect(box).to_have_attribute("aria-expanded", "false")


def test_search_retyped_after_clearing(page: Page, searchable: LiveServer) -> None:
    """Check that after Escape clears the box, typing the same text again asks for its suggestions again."""
    page.goto(f"{searchable.url}/_browl/search")
    box = search_box(page)
    status = page.locator("#site-search-status")
    box.fill("myo")
    options = page.get_by_role("option")
    expect(options).to_have_count(3)
    box.press("Escape")
    box.press("Escape")
    expect(box).to_have_value("")
    expect(status).to_have_text("")
    box.fill("myo")
    expect(options).to_have_count(3)
    expect(status).to_have_text("2 suggestions")


def test_search_no_matches(page: Page, searchable: LiveServer) -> None:
    """Check that "No matches" is announced, and that the keys skip it, as a disabled option."""
    box = typed(page, searchable, "qqq")
    expect(page.locator("#site-search-status")).to_have_text("No matches")
    box.press("ArrowDown")
    expect(box).to_have_attribute("aria-activedescendant", "search-option-all")
    page.get_by_role("option", name="No matches").hover()
    expect(box).to_have_attribute("aria-activedescendant", "search-option-all")


def test_search_answer_after_leaving(page: Page, searchable: LiveServer) -> None:
    """Check that suggestions that come once the box has lost the focus are announced, but shown only on return."""
    held: list[Route] = []
    page.route(SUGGEST, lambda route: held.append(route))
    box = typed(page, searchable, "myo")
    listbox = page.get_by_role("listbox", name="Suggestions")
    page_until(page, lambda: bool(held), "the request for myo")
    box.press("ArrowDown")  # no options yet
    expect(box).to_have_attribute("aria-expanded", "false")
    box.blur()
    held[0].continue_()
    expect(page.locator("#site-search-status")).to_have_text("2 suggestions")
    expect(listbox).to_be_hidden()
    box.focus()
    expect(listbox).to_be_visible()


def test_search_page_side_by_side(page: Page, searchable: LiveServer) -> None:
    """Check that on a wide window the results scroll in a panel beside the filters, which stay in view."""
    page.set_viewport_size({"width": 1200, "height": 600})
    page.goto(f"{searchable.url}/_browl/search?q=item")
    form, results = page.locator(".search-form").bounding_box(), page.locator(".search-results").bounding_box()
    assert form is not None and results is not None
    assert results["x"] >= form["x"] + form["width"]  # beside it, not under it
    panel = page.locator(".results-body")
    assert panel.evaluate("e => e.scrollHeight > e.clientHeight")
    panel.evaluate("e => e.scrollTop = e.scrollHeight")
    assert page.evaluate("window.scrollY") == 0  # the page itself doesn't scroll
    heading, title = page.locator("#results-heading").bounding_box(), page.locator("h1").bounding_box()
    assert heading is not None and title is not None
    assert abs((heading["y"] + heading["height"]) - (title["y"] + title["height"])) < title["height"] / 2  # one row
    expect(page.locator("#results-heading")).to_be_in_viewport()  # it doesn't scroll with the hits
    expect(page.locator("input[name=type]").first).to_be_in_viewport()
    expect_beside(page.locator("#results-heading"), page.get_by_role("navigation", name="Result pages"))


@pytest.mark.parametrize("query", ["q=item", "type=class"])
def test_search_page_does_not_scroll(page: Page, items_deprecated: LiveServer, query: str) -> None:
    """Check that on a wide window only the results' panel scrolls, not the page, whatever text the results hide.

    A deprecated entity's name has text for screen readers alone, absolutely positioned, which made the page as long
    as the results.
    """
    page.set_viewport_size({"width": 1200, "height": 600})
    page.goto(f"{items_deprecated.url}/_browl/search?{query}")
    last = page.locator(".hits .visually-hidden").last
    assert box(last)["y"] > 600  # out of view
    assert page.evaluate("document.documentElement.scrollHeight") == 600


def expect_beside(heading: Locator, nav: Locator) -> None:
    """Check that a pager is in its heading's row, its text on the heading's baseline (#221)."""
    expect(nav).to_be_in_viewport()
    row, pager_box = box(heading), box(nav)
    assert pager_box["y"] < row["y"] + row["height"] and row["y"] < pager_box["y"] + pager_box["height"]
    assert nav.locator("label").evaluate(BASELINE) == pytest.approx(heading.evaluate(BASELINE), abs=0.5)


@pytest.mark.parametrize("query", ["?q=item", ""], ids=["results", "blank"])
def test_search_page_filters_left(page: Page, searchable: LiveServer, query: str) -> None:
    """Check that on a wide window the filters are on the left and the results' panel on the right, query or not."""
    page.set_viewport_size({"width": 1200, "height": 600})
    page.goto(f"{searchable.url}/_browl/search{query}")
    form, results = page.locator(".search-form").bounding_box(), page.locator(".search-results").bounding_box()
    heading = page.locator("h1").bounding_box()
    assert form is not None and results is not None and heading is not None
    assert form["x"] == heading["x"] and form["y"] > heading["y"]
    assert results["x"] >= form["x"] + form["width"]
    expect(page.get_by_role("heading", name="Results")).to_be_visible()


def test_search_page_stacked_when_narrow(page: Page, searchable: LiveServer) -> None:
    """Check that on a narrow window the results come under the form, and the page scrolls as one."""
    page.set_viewport_size({"width": 400, "height": 700})
    page.goto(f"{searchable.url}/_browl/search?q=item")
    form, results = page.locator(".search-form").bounding_box(), page.locator(".search-results").bounding_box()
    assert form is not None and results is not None
    assert results["y"] >= form["y"] + form["height"]
    properties = page.locator(".search-properties")
    expect(properties).to_have_css("max-height", "320px")  # a box of its own; beside the results, the filters scroll
    page.set_viewport_size({"width": 1200, "height": 700})
    expect(properties).to_have_css("max-height", "none")


def test_search_properties_legend_stays(page: Page, searchable: LiveServer) -> None:
    """Check that on a phone the properties' legend stays at the top of their box as they scroll, covering them.

    More choices are added, so the box scrolls. Above the legend, its card shows, not a choice.
    """
    page.set_viewport_size(NARROW)
    page.goto(f"{searchable.url}/_browl/search?q=item")
    properties = page.locator(".search-properties")
    properties.locator(".property-choices").first.evaluate(
        "(choices) => { for (let i = 0; i < 40; i++) choices.append(choices.querySelector('label').cloneNode(true)); }"
    )
    legend = properties.locator("> legend")
    top = box(legend)["y"]
    assert abs(top - box(properties)["y"]) < 1  # over the box's top padding
    properties.evaluate("(each) => { each.scrollTop = 200; }")
    assert properties.evaluate("(each) => each.scrollTop") == 200
    assert box(legend)["y"] == top
    covering = properties.evaluate(
        """(each) => { const rect = each.getBoundingClientRect();
        return document.elementFromPoint(rect.x + rect.width / 2, rect.y + 2).closest('legend') !== null; }"""
    )
    assert covering


def test_advanced_search_link(page: Page, searchable: LiveServer) -> None:
    """Check that the bar links to the full search page, beside the box, on wide and narrow windows."""
    for width in (1200, 400):
        page.set_viewport_size({"width": width, "height": 700})
        page.goto(searchable.url + "/_browl/tree/classes")
        link = page.locator(".site-bar").get_by_role("link", name="Advanced search")
        expect(link).to_be_visible()
        link.click()
        expect(page).to_have_url(searchable.url + search_href(DEFAULT_FILTERS))
        expect(page.get_by_role("heading", name="Search")).to_be_visible()


def test_search_page_filters_the_box(page: Page, searchable: LiveServer) -> None:
    """Check that on the search page the bar's box searches with the page's filters: its suggestions, and Enter."""
    box = typed(page, searchable, "myo")
    expect(page.get_by_role("option")).to_have_count(3)  # Myoblast, the heart (by its synonym), all results
    synonym_choice(page).check()
    box.fill("my")
    box.fill("myo")
    expect(page.get_by_role("option")).to_have_count(2)  # the heart, all results
    box.press("Escape")
    box.focus()
    box.press("Enter")
    expect(page).to_have_url(re.compile(r"[?&]property=" + re.escape(urllib.parse.quote(SYNONYM, safe=""))))
    expect(search_box(page)).to_have_value("myo")  # the page's query, in the box
    expect(synonym_choice(page)).to_be_checked()


# Link underlines (DESIGN.md §2.9, Links)

UNDERLINED = ("underline", "underline", "underline")
"""A link's underline as shown, hovered and focused, where it's always there."""
ON_HOVER_AND_FOCUS = ("none", "underline", "underline")
"""Where everything is a link: none until hover and focus."""
ON_HOVER = ("none", "underline", "none")
"""A tree's items, whose keyboard focus is an outline instead."""
NEVER = ("none", "none", "none")
"""The search box's suggestions."""


def underlines(page: Page, link: Locator) -> tuple[str, ...]:
    """Return a link's underline as shown, hovered, and focused from the keyboard: each `text-decoration-line`.

    For an underlined link, check too that its underline is faint until hovered or focused.
    """
    style = """(each) => { const style = getComputedStyle(each);
        return [style.textDecorationLine, style.textDecorationColor === style.color]; }"""
    lines, full = zip(*link_states(page, link, style), strict=True)
    if lines[0] == "underline":
        assert full == (False, True, True)  # faint, then at full strength
    return tuple(lines)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_link_underlines(page: Page, paged: LiveServer, scheme: ColorScheme) -> None:
    """Check the links' underlines on an entity's Usage tab, signed in: labels, pager and navigation bar."""
    page.emulate_media(color_scheme=scheme)
    sign_in(page, paged)
    page.set_viewport_size(WIDE)
    page.goto(f"{paged.url}{THING}?tab=usage")
    nav = page.get_by_role("navigation", name="Site")
    assert underlines(page, page.locator(".usage-frame dt a").first) == ON_HOVER_AND_FOCUS
    assert underlines(page, pager_link(page, "Next page")) == ("none", "none", "none")  # an icon, tinted on hover
    assert underlines(page, nav.get_by_role("link", name="Classes")) == ON_HOVER_AND_FOCUS
    assert underlines(page, nav.get_by_role("link", name=TITLE)) == ON_HOVER_AND_FOCUS
    assert underlines(page, nav.get_by_role("button", name="Sign out")) == ON_HOVER_AND_FOCUS


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_value_link_underlined(page: Page, annotated: LiveServer, scheme: ColorScheme) -> None:
    """Check that a link in a value, as in running text and axioms, has a faint underline, full on hover and focus."""
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{annotated.url}/example.org/thing")
    link = page.locator(".annotations dd a", has_text="https://example.org/elsewhere")
    assert underlines(page, link) == UNDERLINED


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_tree_link_underlines(page: Page, trees: LiveServer, scheme: ColorScheme) -> None:
    """Check that a tree's items and paging links are underlined on hover only, and outlined on keyboard focus."""
    page.emulate_media(color_scheme=scheme)
    page.goto(f"{trees.url}/_browl/tree/classes?{TOP_AND_BIG}")
    item, more = tree_item(page, "Top"), page.get_by_role("treeitem", name="Show the next 500")
    for each in (item, more):
        assert underlines(page, each) == ON_HOVER
        assert each.evaluate("(each) => getComputedStyle(each).outlineStyle") == "solid"


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_suggestion_not_underlined(page: Page, searchable: LiveServer, scheme: ColorScheme) -> None:
    """Check that the search box's suggestions aren't underlined, even on hover, though the bar's other links are."""
    page.emulate_media(color_scheme=scheme)
    typed(page, searchable, "myo")
    suggestion = page.get_by_role("option").first
    page.mouse.move(0, 0)
    assert suggestion.evaluate("(each) => getComputedStyle(each).textDecorationLine") == "none"
    suggestion.hover()
    assert suggestion.evaluate("(each) => getComputedStyle(each).textDecorationLine") == "none"


REMOVE_OTHER = "Remove other@example.org? They'll lose access at once, and their API tokens will be deleted."
"""What removing the user `other@example.org` asks."""


def open_users(page: Page, server: LiveServer, accept: bool) -> list[str]:
    """Open the users page, answering each confirmation as `accept` says; return the questions asked.

    The page also records, in `window.submits`, whether each form submission was cancelled.
    """
    questions = answer_dialogs(page, accept)
    watch_policy(page)
    page.add_init_script(
        "window.submits = [];"
        " window.addEventListener('submit', (event) => window.submits.push(event.defaultPrevented));"
    )
    page.goto(f"{server.url}/_browl/admin/users")
    return questions


def test_remove_admin_confirmed(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that removing an admin asks first, and removes them once confirmed, without breaking the CSP (A-7)."""
    server = live_server(make_app())
    server.app.state.accounts.add("other@example.org", Role.ADMIN, None, datetime.now(UTC))
    questions = open_users(page, server, accept=True)
    with page.expect_navigation():
        page.get_by_role("button", name="Remove other@example.org").click()
    expect(page.get_by_role("button", name="Remove other@example.org")).to_have_count(0)
    assert questions == [REMOVE_OTHER]
    assert server.app.state.accounts.listed() == []
    assert violations(page) == []


def test_remove_admin_declined(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that declining the question cancels the removal: the form isn't sent (A-7)."""
    server = live_server(make_app())
    server.app.state.accounts.add("other@example.org", Role.ADMIN, None, datetime.now(UTC))
    questions = open_users(page, server, accept=False)
    page.get_by_role("button", name="Remove other@example.org").click()
    assert questions == [REMOVE_OTHER]
    assert page.evaluate("window.submits") == [True]  # cancelled, so no request was made
    assert [admin.email for admin in server.app.state.accounts.listed()] == ["other@example.org"]


def test_remove_admin_fails(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that a removal the database refuses shows why, rather than nothing (review M2)."""
    server = live_server(make_app())
    server.app.state.accounts.add("other@example.org", Role.ADMIN, None, datetime.now(UTC))
    with contextlib.closing(sqlite3.connect(server.app.state.accounts.path)) as connection, connection:
        connection.execute("CREATE TRIGGER no_delete BEFORE DELETE ON account BEGIN SELECT RAISE(ABORT, 'no'); END")
    open_users(page, server, accept=True)
    with page.expect_navigation():
        page.get_by_role("button", name="Remove other@example.org").click()
    expect(page.locator("#users-error")).to_contain_text("other@example.org couldn't be removed")
    expect(page.get_by_role("button", name="Remove other@example.org")).to_have_count(1)


def test_make_admin_user(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that the page makes a user an admin without asking, and asks before making them a user again (A-14)."""
    server = live_server(make_app())
    server.app.state.accounts.add("other@example.org", Role.USER, None, datetime.now(UTC))
    questions = open_users(page, server, accept=True)
    page.get_by_role("button", name="Make admin: other@example.org").click()
    expect(page.get_by_role("button", name="Make user: other@example.org")).to_be_visible()
    assert questions == []
    page.get_by_role("button", name="Make user: other@example.org").click()
    expect(page.get_by_role("button", name="Make admin: other@example.org")).to_be_visible()
    assert questions == [
        "Make other@example.org a user, no longer an admin? Their read/write API tokens will become read-only."
    ]
    assert violations(page) == []


def test_remove_admin_says_tokens_issued(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that removing an admin says how many tokens they issued to others, which then stay (A-15, A-16)."""
    server = live_server(make_app())
    server.app.state.accounts.add("other@example.org", Role.ADMIN, None, datetime.now(UTC))
    for label in ("one", "two"):
        server.app.state.api_tokens.issue("other@example.org", label, datetime.now(UTC))
    questions = open_users(page, server, accept=True)
    with page.expect_navigation():
        page.get_by_role("button", name="Remove other@example.org").click()
    assert questions == [
        f"{REMOVE_OTHER} They issued 2 tokens to services or other users, which will keep working until revoked."
    ]
    assert len(service_tokens(server.app.state.api_tokens)) == 2


def create_users_token(page: Page, server: OwnServer) -> str:
    """Create a token for `user@example.org` on the tokens page, as the seed admin, returning it."""
    server.app.state.accounts.add("user@example.org", Role.USER, SEED_ADMIN, datetime.now(UTC))
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/admin/tokens")
    expect(page.get_by_label("Which user")).to_be_hidden()
    page.get_by_label("A user's, read-only").check()
    user = page.get_by_label("Which user")
    if user.evaluate("element => element.tagName") == "SELECT":  # without JS
        user.select_option("user@example.org")
    else:
        user.fill("USER@")
        page.get_by_role("option", name="user@example.org").click()
    page.get_by_label("Label").fill("laptop")
    page.get_by_role("button", name="Create", exact=True).click()
    expect(page.locator(".new-token")).to_contain_text("New token for user@example.org, “laptop” (Read-only).")
    return page.locator(".new-token code").inner_text()


def test_create_token_for_user(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that an admin creates a user's token, choosing among the users, and revokes it, asked whose it is (A-16).

    Another admin's token, listed beside it, has no Revoke.
    """
    server = serve_routing(live_server)
    server.app.state.accounts.add("other@example.org", Role.ADMIN, SEED_ADMIN, datetime.now(UTC))
    tokens = server.app.state.api_tokens
    tokens.create("other@example.org", "theirs", TokenType.READ_ONLY, datetime.now(UTC))
    questions: list[str] = []

    def accept(dialog: Dialog) -> None:
        questions.append(dialog.message)
        dialog.accept()

    page.on("dialog", accept)
    watch_policy(page)
    assert tokens.find(create_users_token(page, server)) is not None
    theirs = page.get_by_role("row", name="theirs")
    expect(theirs).to_have_count(1)
    expect(theirs.get_by_role("button")).to_have_count(0)
    page.get_by_role("button", name="Revoke user@example.org's token laptop").click()
    expect(theirs).to_have_count(1)
    expect(page.locator("tbody tr")).to_have_count(1)
    assert questions == ["Revoke user@example.org's token “laptop”? Programs using it lose access at once."]
    assert tokens_of(tokens, "user@example.org") == []
    assert violations(page) == []


@NO_JS
def test_create_token_for_user_without_js(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that an admin creates a user's token, and revokes it, without JS (U-17)."""
    server = serve_routing(live_server)
    assert server.app.state.api_tokens.find(create_users_token(page, server)) is not None
    page.get_by_role("button", name="Revoke user@example.org's token laptop").click()
    expect(page.get_by_text("There are no tokens.")).to_be_visible()


@pytest.mark.parametrize("width", [375, 1280])
def test_user_finds_tokens(page: Page, live_server: Callable[[FastAPI], OwnServer], width: int) -> None:
    """Check that a user gets from an entity's page to their connections by the bar and a tab, and stays there (U-66).

    Also on a phone, where the bar's links are in its menu.
    """
    server = serve_routing(live_server)
    server.app.state.accounts.add("user@example.org", Role.USER, SEED_ADMIN, datetime.now(UTC))
    connect_assistant(server, "user@example.org")
    page.on("dialog", lambda dialog: dialog.accept())
    page.set_viewport_size({"width": width, "height": 700})
    sign_in(page, server, "user@example.org")
    page.goto(f"{server.url}/example.org/onto")
    menu = page.locator(".site-menu summary")
    if menu.is_visible():
        menu.click()
    page.get_by_role("navigation", name="Site").get_by_role("link", name="API", exact=True).click()
    tabs = page.get_by_role("navigation", name="API", exact=True)
    expect(tabs.get_by_role("link")).to_have_text(["Overview", "Tokens & Connections"])
    tabs.get_by_role("link", name="Tokens & Connections").click()
    expect(page).to_have_url(f"{server.url}/_browl/api-access/tokens")
    expect(tabs.get_by_role("link", name="Tokens & Connections")).to_have_css("font-weight", "700")  # the current tab
    expect(tabs.get_by_role("link", name="Overview")).to_have_css("font-weight", "400")
    assert_fits(page)
    page.get_by_role("button", name=re.compile("^Disconnect")).click()
    expect(page.get_by_text("You have none.")).to_be_visible()
    expect(page).to_have_url(f"{server.url}/_browl/api-access/tokens")
    tabs.get_by_role("link", name="Overview").click()
    expect(tabs.locator("[aria-current=page]")).to_have_text("Overview")


def open_picker(page: Page, server: LiveServer) -> tuple[Locator, Locator]:
    """Open the tokens page as an admin, choose a user's token, and return the box to choose whose, and its options.

    The options are those of its list, shown or not.
    """
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/admin/tokens")
    page.get_by_label("A user's, read-only").check()
    box = page.get_by_role("combobox", name="Which user")
    expect(box).to_be_visible()
    return box, page.locator("#token-owner-list [role=option]")


def press_create(page: Page) -> None:
    """Press the tokens page's Create button."""
    page.get_by_role("button", name="Create", exact=True).click()


def serve_users(
    live_server: Callable[[FastAPI], OwnServer], names: Sequence[str] = ("ann", "bob", "bobby")
) -> OwnServer:
    """Return `serve_routing`'s live server, with users who aren't admins, by the names in their addresses."""
    server = serve_routing(live_server)
    for name in names:
        server.app.state.accounts.add(f"{name}@example.org", Role.USER, SEED_ADMIN, datetime.now(UTC))
    return server


@pytest.fixture(scope="session")
def with_users(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_users`' live server, shared."""
    return shared_server(serve_users)


def test_user_picker(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check the choice of a token's user: only while it's needed, filtered by typing, and only ever a listed user."""
    server = serve_users(live_server)
    server.app.state.accounts.add("boss@example.org", Role.ADMIN, SEED_ADMIN, datetime.now(UTC))
    watch_policy(page)
    box, options = open_picker(page, server)
    status = page.locator(".token-owner [role=status]")
    chosen, label = page.locator("select[name=owner]"), page.get_by_label("Label")
    page.get_by_label("Yours, read-only").check()
    expect(box).to_be_hidden()
    page.get_by_label("A user's, read-only").check()
    label.fill("laptop")  # so nothing but the choice of a user stops the form being sent
    box.click()
    expect(options).to_have_text(["ann@example.org", "bob@example.org", "bobby@example.org"])  # no admins
    expect(status).to_have_text("3 users")
    # Typing filters, and Enter chooses the active match without sending the form.
    box.fill("BOB")
    expect(options).to_have_text(["bob@example.org", "bobby@example.org"])
    expect(status).to_have_text("2 users")
    box.press("ArrowDown")
    box.press("Enter")
    expect(box).to_have_value("bobby@example.org")
    expect(chosen).to_have_value("bobby@example.org")
    expect(options.first).to_be_hidden()
    # Nor does Enter send it while the list is open, though a user is chosen and no option is active.
    box.click()
    box.press("Enter")
    expect(options).to_have_count(3)
    expect(options.first).to_be_visible()
    # Changing the text unchooses, and text that isn't a user's address isn't kept, nor can the note be chosen.
    box.fill("boss@example.org")
    expect(options).to_have_text(["No matching users"])
    expect(status).to_have_text("No matches")
    expect(chosen).to_have_value("")
    options.click(force=True)
    box.press("ArrowDown")
    box.press("Enter")
    expect(box).to_have_value("boss@example.org")
    label.focus()
    expect(box).to_have_value("")
    press_create(page)
    assert box.evaluate("box => box.validationMessage") == "Choose a user from the list."
    # An address typed in full is chosen on leaving the box.
    box.fill("Ann@example.org")
    label.click()
    expect(chosen).to_have_value("ann@example.org")
    # With another choice, the box is hidden and stops nothing.
    box.fill("")
    press_create(page)
    page.get_by_label("Yours, read-only").check()
    expect(box).to_be_hidden()
    assert [tokens_of(server.app.state.api_tokens, f"{name}@example.org") for name in ("ann", "bob", "bobby")] == [
        []
    ] * 3
    press_create(page)
    expect(page.locator(".new-token")).to_contain_text("Your new token, “laptop”")
    assert violations(page) == []


def test_user_picker_best_match(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that the best match is the first, which Enter chooses: the whole address, a part's start, then the rest."""
    names = ("a.colin", "a.li", "ali", "b-lin", "c_lin", "d+lin", "li", "lin.z")
    box, options = open_picker(page, serve_users(live_server, names))
    chosen = page.locator("select[name=owner]")
    for text, expected in {
        "li@example.org": ["li", "a.li", "ali"],
        "lin": ["b-lin", "c_lin", "d+lin", "lin.z", "a.colin"],
        "Example": sorted(names),
        ".li": ["a.li"],
    }.items():
        box.fill(text)
        expect(options).to_have_text([f"{name}@example.org" for name in expected])
        box.press("Enter")
        expect(chosen).to_have_value(f"{expected[0]}@example.org")
        expect(box).to_have_value(f"{expected[0]}@example.org")


def test_user_picker_typed_in_full(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that an address typed in full is chosen when Enter sends the form, its list closed; a part of one isn't."""
    box, options = open_picker(page, serve_users(live_server))
    page.get_by_label("Label").fill("laptop")
    box.fill("bob")
    box.press("Escape")
    expect(options.first).to_be_hidden()
    box.press("Enter")
    assert box.evaluate("box => box.validationMessage") == "Choose a user from the list."
    expect(box).to_have_value("bob")
    box.fill("bob@example.org")
    box.press("Escape")
    box.press("Enter")
    expect(page.locator(".new-token")).to_contain_text("New token for bob@example.org")


def test_user_picker_after_error(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that after an error the box shows the user still chosen, described by the message."""
    server = serve_users(live_server)
    server.app.state.api_tokens.create("bob@example.org", "laptop", TokenType.READ_ONLY, datetime.now(UTC))
    box, _ = open_picker(page, server)
    page.get_by_label("Label").fill("laptop")
    box.fill("bob@")
    box.press("Enter")
    press_create(page)
    expect(page.locator("#tokens-error")).to_contain_text("bob@example.org has a token labeled “laptop” already")
    expect(box).to_have_value("bob@example.org")
    expect(box).to_have_accessible_description(re.compile("^bob@example.org has a token labeled"))
    page.get_by_label("Label").fill("desk")
    press_create(page)
    expect(page.locator(".new-token")).to_contain_text("New token for bob@example.org, “desk”")


@pytest.mark.parametrize("javascript", [True, pytest.param(False, marks=NO_JS)])
def test_last_user_removed(page: Page, live_server: Callable[[FastAPI], OwnServer], javascript: bool) -> None:
    """Check that if the last user is removed as an admin creates their token, the admin must choose afresh.

    Creating again once made a token of the admin's own. The page then says there are no users, when next opened.
    """
    server = serve_users(live_server, ["ann"])
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/admin/tokens")
    page.get_by_label("A user's, read-only").check()
    if javascript:
        page.get_by_label("Which user").fill("ann@example.org")
    else:
        page.get_by_label("Which user").select_option("ann@example.org")
    page.get_by_label("Label").fill("laptop")
    server.app.state.accounts.remove("ann@example.org", SEED_ADMIN)
    press_create(page)
    expect(page.locator("#tokens-error")).to_contain_text("ann@example.org isn't a user")
    expect(page.locator("[name=choice]:checked")).to_have_count(0)
    press_create(page)
    assert page.locator("[name=choice]").first.evaluate("(choice) => choice.validity.valueMissing")
    assert tokens_of(server.app.state.api_tokens, SEED_ADMIN) == []
    page.goto(f"{server.url}/_browl/admin/tokens")
    expect(page.get_by_text("There are no users who aren't admins.")).to_be_visible()
    expect(page.get_by_label("A user's, read-only")).to_be_disabled()


# What the search box and the choice of a token's user share (`static/combobox.js`)


@dataclasses.dataclass(frozen=True)
class Combobox:
    """A combobox in an open page.

    Attributes:
        box: Its text box, empty.
        listbox: Its list, closed.
        text: A text that some options match.
        active: The number of the option active once it's typed; None if none is.
    """

    box: Locator
    listbox: Locator
    text: str
    active: int | None

    def open(self) -> Locator:
        """Type the text, and return the options, once they're listed."""
        self.box.fill(self.text)
        options = self.listbox.get_by_role("option")
        expect(options.nth(1)).to_be_visible()
        return options


@pytest.fixture(params=["search", "picker"])
def combobox(request: pytest.FixtureRequest, page: Page, searchable: LiveServer, with_users: LiveServer) -> Combobox:
    """Return each combobox in turn, in a page that has it."""
    if request.param == "search":
        return Combobox(typed(page, searchable, ""), page.locator("#site-search-list"), "myo", None)
    box, _ = open_picker(page, with_users)
    return Combobox(box, page.locator("#token-owner-list"), "bob", 0)


def expect_active(combobox: Combobox, number: int | None) -> None:
    """Expect one option to be active, by its number, or none, in the box's ARIA and in the options'."""
    options = combobox.listbox.get_by_role("option", include_hidden=True)
    if number is None:
        expect(combobox.listbox.locator("[aria-selected=true]")).to_have_count(0)
        expect(combobox.box).not_to_have_attribute("aria-activedescendant", re.compile(".*"))
    else:
        expect(combobox.listbox.locator("[aria-selected=true]")).to_have_count(1)
        expect(options.nth(number)).to_have_attribute("aria-selected", "true")
        expect(combobox.box).to_have_attribute("aria-activedescendant", options.nth(number).get_attribute("id") or "")


def test_combobox_keys(combobox: Combobox) -> None:
    """Check the keys of the combobox pattern: Down and Up, past either end to none, Escape, Alt+Down and Tab."""
    box, listbox = combobox.box, combobox.listbox
    expect(box).to_have_attribute("aria-expanded", "false")
    last = combobox.open().count() - 1
    expect(box).to_have_attribute("aria-expanded", "true")
    expect_active(combobox, combobox.active)
    if combobox.active is None:
        box.press("ArrowDown")
    expect_active(combobox, 0)
    box.press("ArrowDown")
    expect_active(combobox, 1)
    box.press("ArrowUp")
    box.press("ArrowUp")
    expect_active(combobox, None)
    box.press("ArrowUp")
    expect_active(combobox, last)
    box.press("ArrowDown")
    expect_active(combobox, None)
    box.press("ArrowDown")
    box.press("Escape")
    expect(listbox).to_be_hidden()
    expect(box).to_have_attribute("aria-expanded", "false")
    expect(box).to_have_value(combobox.text)
    expect_active(combobox, None)
    box.press("Alt+ArrowDown")
    expect(listbox).to_be_visible()
    expect(box).to_have_attribute("aria-expanded", "true")
    expect_active(combobox, None)
    box.press("Escape")
    box.press("ArrowUp")
    expect(listbox).to_be_visible()
    expect_active(combobox, last)
    box.press("Tab")
    expect(listbox).to_be_hidden()
    expect(box).to_have_attribute("aria-expanded", "false")


def test_combobox_composing(combobox: Combobox) -> None:
    """Check that the keys do nothing while an input method composes text, which they're for then."""
    combobox.open()
    if combobox.active is None:
        combobox.box.press("ArrowDown")
    for key in ("ArrowDown", "ArrowUp", "Enter", "Escape"):
        assert combobox.box.evaluate(
            """(box, key) => box.dispatchEvent(
                new KeyboardEvent("keydown", { key, isComposing: true, bubbles: true, cancelable: true }))""",
            key,
        ), f"{key} was handled"
        expect(combobox.listbox).to_be_visible()
        expect_active(combobox, 0)


def test_combobox_press_on_list(page: Page, combobox: Combobox) -> None:
    """Check that a press on the list, but on no option, leaves it open and the focus in the box."""
    combobox.open()
    combobox.listbox.click(position={"x": 20, "y": 2})  # its padding
    expect(combobox.listbox).to_be_visible()
    expect(combobox.box).to_be_focused()


def test_combobox_scrolls_to_active(combobox: Combobox) -> None:
    """Check that the keys scroll the active option into view."""
    options = combobox.open()
    combobox.listbox.evaluate("(list) => { list.style.maxHeight = '1.5rem'; }")
    expect(options.last).not_to_be_in_viewport()
    combobox.box.press("ArrowUp")
    if combobox.active is not None:  # from the first, by way of none
        combobox.box.press("ArrowUp")
    expect(options.last).to_be_in_viewport(ratio=0.5)


def test_combobox_pointer(page: Page, combobox: Combobox) -> None:
    """Check that moving the pointer over an option marks it, but one the list opens under, at rest, doesn't."""
    spot = combobox.open().nth(1).bounding_box()
    assert spot is not None
    combobox.box.fill("")
    combobox.box.press("Escape")
    expect(combobox.listbox).to_be_hidden()
    x, y = spot["x"] + 20, spot["y"] + spot["height"] / 2
    page.mouse.move(x, y)
    combobox.open()
    page.wait_for_timeout(300)  # for the browser to notice what's under the pointer now
    expect_active(combobox, combobox.active)
    page.mouse.move(x + 3, y)
    expect_active(combobox, 1)


def column(page: Page, number: int) -> list[str]:
    """Return the text of a column of the page's table, numbered from 1."""
    return page.locator(f"tbody td:nth-child({number})").all_inner_texts()


def serve_tokens(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server with three tokens for the seed admin to see: created at known times, one of them used."""
    server = serve_routing(live_server)
    tokens = server.app.state.api_tokens
    _, used = tokens.create(SEED_ADMIN, "token 10", TokenType.READ_WRITE, datetime(2026, 12, 22, 6, 13, tzinfo=UTC))
    tokens.issue(SEED_ADMIN, "Token 9", datetime(2026, 7, 1, 12, 0, tzinfo=UTC))
    tokens.create(SEED_ADMIN, "able", TokenType.READ_ONLY, datetime(2026, 12, 21, 12, 0, tzinfo=UTC))
    tokens.used(used, datetime(2026, 12, 22, 9, 0, tzinfo=UTC))
    return server


@pytest.mark.browser_context_args(timezone_id="America/Los_Angeles", locale="en-US")
def test_times_local(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that times show in the browser's zone, named, as it was on their date, with the UTC on hover."""
    server = serve_tokens(live_server)
    sign_in(page, server)
    watch_policy(page)
    page.goto(f"{server.url}/_browl/admin/tokens")
    assert column(page, 4) == ["2026-12-21 22:13 PST", "2026-12-21 04:00 PST", "2026-07-01 05:00 PDT"]
    expect(page.locator("tbody time").first).to_have_attribute("title", "2026-12-22 06:13 UTC")
    assert violations(page) == []
    added_at = datetime(2026, 7, 2, 3, 0, tzinfo=UTC)
    server.app.state.accounts.add("user@example.org", Role.USER, SEED_ADMIN, added_at)
    page.goto(f"{server.url}/_browl/admin/users")
    expect(page.locator("tbody time")).to_have_text("2026-07-01 20:00 PDT")
    page.goto(f"{server.url}/example.org/onto")
    expect(page.locator("main time")).to_have_text("2026-11-16 16:00 PST")  # `LOADED_AT`


@NO_JS
def test_times_without_js(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that without JS, times are in UTC, and say so, and the sortable headers are plain text (U-17)."""
    server = serve_tokens(live_server)
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/admin/tokens")
    assert column(page, 4) == ["2026-12-22 06:13 UTC", "2026-12-21 12:00 UTC", "2026-07-01 12:00 UTC"]
    expect(page.locator("thead button")).to_have_count(0)


@pytest.mark.browser_context_args(timezone_id="Asia/Tokyo", locale="en-US")
def test_times_local_when_polled(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that the job status's time, to the second, is right, and never in UTC once a poll has swapped it in.

    What a script leaves in the page before its mutation observers have run could be drawn, so an observer of the test's
    own, which runs after `times.js`'s, records the text at each change.
    """
    server = serve_routing(live_server)
    start_endless_job(server)
    sign_in(page, server)
    page.goto(f"{server.url}{STATUS}")
    started = server.app.state.jobs.state.started_at.astimezone(ZoneInfo("Asia/Tokyo"))
    shown = page.locator("#job-status time")
    expect(shown).to_have_text(re.compile(rf"^{started:%Y-%m-%d %H:%M:%S} (GMT\+9|JST)$"))
    text = shown.inner_text()
    page.evaluate(
        """() => {
            window.seen = [];
            const old = document.querySelector("#job-status");
            new MutationObserver(() => {
                const now = document.querySelector("#job-status");
                if (now && now !== old) {
                    window.seen.push(now.querySelector("time")?.textContent ?? "");
                }
            }).observe(document.body, { childList: true, subtree: true });
        }"""
    )
    page_until(page, lambda: page.evaluate("window.seen.length > 0"), "a poll's swap")
    expect(shown).to_have_text(text)
    assert set(page.evaluate("window.seen")) == {text}


@pytest.mark.browser_context_args(timezone_id="America/Los_Angeles", locale="en-US")
def test_sort_times(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that times sort as times, not as shown, when a clock change repeats an hour, and keep UTC on hover."""
    server = serve_routing(live_server)
    for label, hour, minute in (("before", 8, 30), ("after", 9, 10)):
        at = datetime(2026, 11, 1, hour, minute, tzinfo=UTC)
        server.app.state.api_tokens.create(SEED_ADMIN, label, TokenType.READ_ONLY, at)
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/admin/tokens")
    times = [("after", "2026-11-01 01:10 PST", "2026-11-01 09:10 UTC")]
    times.append(("before", "2026-11-01 01:30 PDT", "2026-11-01 08:30 UTC"))
    created = page.get_by_role("columnheader", name="Created")
    for order, expected in (("descending", times), ("ascending", times[::-1]), ("descending", times)):
        expect(created).to_have_attribute("aria-sort", order)
        titles = [time.get_attribute("title") for time in page.locator("tbody time").all()]
        assert list(zip(column(page, 1), column(page, 4), titles, strict=True)) == expected
        created.get_by_role("button").click()


def test_sort_tokens(page: Page, live_server: Callable[[FastAPI], OwnServer]) -> None:
    """Check that a click on a column's header sorts the tokens by it, and another reverses that."""
    server = serve_tokens(live_server)
    sign_in(page, server)
    watch_policy(page)
    page.goto(f"{server.url}/_browl/admin/tokens")
    created = page.get_by_role("columnheader", name="Created")
    expect(created).to_have_attribute("aria-sort", "descending")  # as served: newest first
    assert column(page, 1) == ["token 10", "able", "Token 9"]
    orders = {  # each on the rows as the one before leaves them, which equal ones keep
        "Label": {"ascending": ["able", "Token 9", "token 10"], "descending": ["token 10", "Token 9", "able"]},
        "Owner": {"ascending": ["Token 9", "token 10", "able"], "descending": ["token 10", "able", "Token 9"]},
        "Last used": {"descending": ["token 10", "able", "Token 9"], "ascending": ["able", "Token 9", "token 10"]},
        "Created": {"descending": ["token 10", "able", "Token 9"], "ascending": ["Token 9", "able", "token 10"]},
    }
    for name, expected_labels in orders.items():
        header = page.get_by_role("columnheader", name=name)
        for order, labels in expected_labels.items():
            header.get_by_role("button").click()
            expect(header).to_have_attribute("aria-sort", order)
            expect(page.locator("th[aria-sort]")).to_have_count(1)
            assert column(page, 1) == labels, (name, order)
    kind = page.get_by_role("columnheader", name="Type")
    types = ["Read-only", "Read-only", "Read/write"]
    for order, expected in (("ascending", types), ("descending", types[::-1])):
        kind.get_by_role("button").click()
        expect(kind).to_have_attribute("aria-sort", order)
        assert column(page, 3) == expected
    expect(page.get_by_role("columnheader", name="Revoke").get_by_role("button")).to_have_count(0)
    assert violations(page) == []


ASSISTANT = "https://a-long-subdomain-for-the.assistant.example"
"""The site of an AI assistant that asks to connect (`serve_assistant`), with a long name."""

ASSISTANT_ID = f"{ASSISTANT}/oauth/a-long-name-for-its-client-metadata-document.json"
"""The assistant's `client_id`."""


def ask_to_connect(**changes: str) -> str:
    """Return the path and query string that an AI assistant opens to connect, with parameters changed."""
    query = {
        "response_type": "code",
        "client_id": ASSISTANT_ID,
        "redirect_uri": f"{ASSISTANT}/back",
        "code_challenge": "c" * 43,
        "code_challenge_method": "S256",
    }
    return f"/_browl/oauth/authorize?{urllib.parse.urlencode(query | changes)}"


NOT_VALID = ask_to_connect(code_challenge_method="plain")
"""A request of the assistant's that's refused, with a link back to it."""


def publish_document(server: OwnServer, redirect_uri: str) -> None:
    """Have every assistant's document that a server fetches let the browser return to one address."""

    async def fetch(client_id: str) -> bytes:
        return json.dumps({"client_id": client_id, "redirect_uris": [redirect_uri]}).encode()

    server.app.state.oauth_clients = Clients(fetch)


def connect_assistant(server: OwnServer, account: str) -> None:
    """Connect the assistant to an account, as approving it does."""
    store: ConnectionStore = server.app.state.connections
    now = datetime.now(UTC)
    grant = Grant(account, ASSISTANT_ID, f"{ASSISTANT}/back", "c", mcp_url(server.app))
    store.connect(store.add_code(grant, now), Tokens.new(), now)


def serve_assistant(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return `serve_routing`'s live server, which the assistant can ask to connect to."""
    server = serve_routing(live_server)
    publish_document(server, f"{ASSISTANT}/back")
    return server


PHONE_WIDTHS = [320, 390]
"""Phone screen widths to check pages at: a small phone's, and a common one's."""

PHONE_PAGES = [
    "/example.org/onto",
    "/example.org/onto?tab=usage",
    "/_browl/tree/classes",
    "/_browl/search?q=Epsilon",
    "/_browl/api-access",
    "/_browl/api-access/tokens",
    "/_browl/mcp-tools",
    "/_browl/admin/upload",
    "/_browl/admin/status",
    "/_browl/admin/users",
    "/_browl/admin/tokens",
    pytest.param(ask_to_connect(), id="approval"),
    pytest.param(NOT_VALID, id="refused"),
]
"""Pages of each kind, which `test_fits_phone_width` checks; add new pages here.

Paged search results and the Individuals list need fixtures of their own: `test_paged_search_fits_phone_width`, and
`tests.test_individuals`' `test_list_fits_phone_width`.
"""


def serve_long_admin(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return `serve_assistant`'s live server, with an admin, a user, tokens and assistants, all with long names."""
    server = serve_assistant(live_server)
    long = "a.very.long.local.part.for.an.address"
    admin = f"{long}@a-long-subdomain.example.org"
    server.app.state.accounts.add(admin, Role.ADMIN, SEED_ADMIN, datetime.now(UTC))
    server.app.state.accounts.add(f"{long}@api.example.org", Role.USER, admin, datetime.now(UTC))
    tokens = server.app.state.api_tokens
    tokens.create(SEED_ADMIN, "a-long-label-" * 7, TokenType.READ_WRITE, datetime.now(UTC))
    tokens.issue(admin, "a-long-label-" * 7, datetime.now(UTC))
    tokens.create_for(f"{long}@api.example.org", admin, "a-long-label-" * 7, datetime.now(UTC))
    tokens.create(admin, "a-long-label-" * 7, TokenType.READ_ONLY, datetime.now(UTC))
    for account in (SEED_ADMIN, admin):
        connect_assistant(server, account)
    return server


@pytest.fixture(scope="session")
def long_admin(shared_server: Callable[[Build], LiveServer]) -> LiveServer:
    """Return `serve_long_admin`'s live server, shared."""
    return shared_server(serve_long_admin)


@pytest.mark.parametrize("font", PHONE_FONTS)
@pytest.mark.parametrize("width", PHONE_WIDTHS)
@pytest.mark.parametrize("path", PHONE_PAGES)
def test_fits_phone_width(font_page: Page, long_admin: LiveServer, path: str, width: int, font: int) -> None:
    """Check that each kind of page fits a phone's width, also with the menu open (review S4).

    It's signed in as an admin, with long addresses listed: the users table once pushed its Remove buttons off screen.
    It's checked at the browser's default font size, and at a raised one, which every size in rem follows.
    """
    sign_in(font_page, long_admin)
    assert_fits_phone(font_page, f"{long_admin.url}{path}", width, font)


def assert_fits_phone(page: Page, url: str, width: int, font: int) -> None:
    """Open a page at a phone's width, and check that it fits, also with the menu open.

    The page's browser has `font` as its default font size (`font_page`).
    """
    page.set_viewport_size({"width": width, "height": 700})
    page.goto(url)
    assert rem(page) == font
    assert_fits(page)
    page.locator(".site-menu summary").click()
    assert_fits(page)


@pytest.mark.parametrize("font", PHONE_FONTS)
@pytest.mark.parametrize("width", PHONE_WIDTHS)
def test_users_choice_fits_phone_width(font_page: Page, long_admin: LiveServer, width: int, font: int) -> None:
    """Check that the open list of the users a token can be for, one with a long address, fits a phone's width."""
    font_page.set_viewport_size({"width": width, "height": 700})
    box, options = open_picker(font_page, long_admin)
    box.click()
    expect(options).to_have_count(1)
    assert_fits(font_page)
    left, right = options.evaluate("(each) => [each.getBoundingClientRect().left, each.getBoundingClientRect().right]")
    assert left >= 0 and right <= width
    assert options.evaluate("(each) => each.parentElement.scrollWidth <= each.parentElement.clientWidth")


@pytest.mark.parametrize("font", PHONE_FONTS)
@pytest.mark.parametrize("width", PHONE_WIDTHS)
def test_paged_search_fits_phone_width(font_page: Page, searchable: LiveServer, width: int, font: int) -> None:
    """Check that a results page with a pager fits a phone's width (#221)."""
    assert_fits_phone(font_page, f"{searchable.url}/_browl/search?q=item&type=class", width, font)
    expect(font_page.get_by_role("navigation", name="Result pages")).to_be_visible()


# Long lists folded (U-58)

FOLDED_VALUES = 30
"""The ontology's comments, prefixes and imports loaded, in `fold_home_lists`: enough to fold."""


def annotate(monkeypatch: pytest.MonkeyPatch, pairs: list[tuple[IRI, AnnotationValue]]) -> None:
    """Make every annotations panel, the home page's too, show these annotations, with none of their own (no Fuseki)."""

    async def fetched(*args: object) -> list[tuple[IRI, AnnotationValue]]:
        return pairs

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)


def fold_home_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the ontology long lists, so its home page folds all three (no Fuseki).

    That's `FOLDED_VALUES` comments, prefixes and imports loaded, and an import dropped, which is never folded.
    """
    annotate(monkeypatch, literals(f"{RDFS}comment", (f"comment {i:02}" for i in range(FOLDED_VALUES))))

    def read_prefixes(connection: object) -> tuple[dict[str, str], int]:
        return {f"p{i:02}": f"{EX}/p{i:02}#" for i in range(FOLDED_VALUES)}, FOLDED_VALUES

    loaded = (ImportResult(f"{EX}/i{i:02}", triples=i) for i in range(FOLDED_VALUES))
    imports = (*loaded, ImportResult(f"{EX}/gone", reason="HTTP 404"))
    read_home = browl.lookup.read_home

    async def with_imports(request: HTTPRequest, state: JobState, meta: Meta) -> Home:
        return await read_home(request, with_served(state, imports=imports), meta)

    monkeypatch.setattr(browl.home, "_read_prefixes", read_prefixes)
    monkeypatch.setattr(browl.lookup, "read_home", with_imports)


def rendered(locator: Locator) -> bool:
    """Return whether an element is rendered: not in a closed `<details>`, which Playwright counts as visible."""
    result: bool = locator.evaluate("(each) => each.checkVisibility()")
    return result


def home_panels(page: Page) -> list[FloatRect]:
    """Return the home page's panels' boxes: Ontology, Annotations, Prefixes and Imports."""
    names = ("Ontology", "Annotations", "Prefixes", "Imports")
    return [box(page.get_by_role("region", name=name, exact=True)) for name in names]


def test_fold_by_keyboard(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a fold is reached by Tab and opens and closes by keyboard, its values in the page all along."""
    fold_home_lists(monkeypatch)
    page.goto(f"{server.url}/example.org/onto")
    last = page.get_by_text(f"comment {FOLDED_VALUES - 1}", exact=True)
    expect(last).to_be_attached()
    assert not rendered(last)
    region = page.get_by_role("region", name="Annotations")
    summary = region.locator("summary")
    expect(summary).to_have_text(f"{FOLDED_VALUES - browl.pages.VALUE_FOLD.shown} more values")
    region.focus()
    page.keyboard.press(tab_key(page))
    expect(summary).to_be_focused()
    page.keyboard.press("Space")
    page_until(page, lambda: rendered(last), "the fold to open")
    page.keyboard.press("Enter")
    page_until(page, lambda: not rendered(last), "the fold to close")


def test_fold_summary_box(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a fold's summary lines up with its frame's values, its box (the focus ring's) round its triangle.

    Its box starts where theirs do, with the triangle in line with their bullets, and its text where theirs does.
    """
    fold_home_lists(monkeypatch)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/onto")
    panel = page.get_by_role("region", name="Annotations")
    summary = panel.locator("summary")
    text = """(each) => { const range = document.createRange(); range.selectNodeContents(each);
        const rect = range.getBoundingClientRect(); return [rect.left, rect.right]; }"""
    shown, _ = panel.locator("dd").first.evaluate(text)
    start, end = summary.evaluate(text)
    outline = box(summary)
    assert outline["x"] == pytest.approx(box(panel.locator("dd").first)["x"], abs=1)
    assert start == pytest.approx(shown, abs=3)  # the triangle's width depends on the browser
    assert outline["x"] + rem(page) / 2 < start  # the triangle, between the box's edge and the text
    assert end <= outline["x"] + outline["width"]


def test_prefixes_folded_aligned(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the prefixes folded line up with those shown, though one of them has a longer name."""
    fold_home_lists(monkeypatch)
    names = [f"p{i:02}" for i in range(FOLDED_VALUES - 1)] + ["a-much-longer-prefix"]

    def read_prefixes(connection: object) -> tuple[dict[str, str], int]:
        return {name: f"{EX}/{name}#" for name in names}, len(names)

    monkeypatch.setattr(browl.home, "_read_prefixes", read_prefixes)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/onto")
    panel = page.get_by_role("region", name="Prefixes")
    panel.locator("summary").click()
    shown, folded = (box(panel.locator(f"{where} dd").first) for where in (":scope > dl", "details"))
    assert folded["x"] == shown["x"]


def test_home_panels_columns(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that wide, the annotations are on the right, the other panels stacked on the left, each its own height."""
    fold_home_lists(monkeypatch)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/onto")
    page.get_by_role("region", name="Annotations").locator("summary").click()
    ontology, annotations, prefixes, imports = home_panels(page)
    assert ontology["y"] == annotations["y"]
    assert ontology["x"] == prefixes["x"] == imports["x"] < annotations["x"]
    assert ontology["height"] < annotations["height"] / 2
    # Each panel on the left follows the one above by the grid's gap, not by the annotations' height.
    for above, below in itertools.pairwise((ontology, prefixes, imports)):
        assert 0 < below["y"] - (above["y"] + above["height"]) < 40
    assert prefixes["y"] + prefixes["height"] < annotations["y"] + annotations["height"]


def test_home_panels_narrow(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that narrow, the home page's panels are stacked: Ontology, Annotations, Prefixes, then Imports."""
    fold_home_lists(monkeypatch)
    page.set_viewport_size(NARROW)
    page.goto(f"{server.url}/example.org/onto")
    panels = home_panels(page)
    assert len({each["x"] for each in panels}) == 1
    for above, below in itertools.pairwise(panels):
        assert above["y"] + above["height"] <= below["y"]


@pytest.mark.parametrize(
    ("size", "media"),
    [
        pytest.param(WIDE, {}, id="wide"),
        pytest.param(NARROW, {}, id="narrow"),
        pytest.param(WIDE, {"media": "print"}, id="printed"),
        pytest.param(
            WIDE,
            {"forced_colors": "active"},
            id="forced colors",
            marks=pytest.mark.not_in("webkit", reason="Playwright's WebKit doesn't emulate forced colors"),
        ),
    ],
)
def test_item_bullets(
    page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch, size: ViewportSize, media: dict[str, Any]
) -> None:
    """Check that values have bullets if their property's take more than one line, one value wrapped or several (P-91).

    A name that wraps beside a value of one line gives it none, nor does a fold's summary have one, only its items.
    """
    names = ("a-one", "b-wrapped", "c-several", "d-folded", f"e-{'long' * 20}")
    one, wrapped, several, folded, long = (IRI(f"{EX}/{name}") for name in names)
    values = browl.pages.VALUE_FOLD.most + 1
    annotate(
        monkeypatch,
        [
            *literals(one, ["short"]),
            *literals(wrapped, ["many words " * 40]),
            *literals(several, ["first", "second"]),
            *literals(folded, (f"value {i}" for i in range(values))),
            *literals(long, ["short"]),
        ],
    )
    monkeypatch.setattr(browl.home, "annotation_properties_kept", lambda connection, read: read)  # no rows
    page.set_viewport_size(size)
    page.goto(f"{server.url}/example.org/onto")
    panel = page.get_by_role("region", name="Annotations")
    panel.locator("summary").click()
    page.emulate_media(**media)
    shown = browl.pages.VALUE_FOLD.shown
    if size == WIDE:
        assert box(panel.locator("dt").last)["height"] > 2 * box(panel.locator("dd").last)["height"]  # the name wraps
    assert bullets(panel.locator("dd")) == [False, True, True, True, *[True] * shown, False, False]
    items = panel.locator("dd li")
    assert bullets(items) == [True] * (values - shown)
    first, second = box(items.nth(0)), box(items.nth(1))
    assert second["y"] == pytest.approx(first["y"] + first["height"] + length(page, "--hairline"), abs=0.1)


def test_bullet_threshold(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an only value's bullet needs a second line: annotations' boxes, even nested, don't make one."""
    notes: tuple[owl.Annotation, ...] = ()
    for _ in range(3):  # each in the next one's box
        note = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI("urn:n"))
        text = owl.Literal(lexical="x", datatype=IRI(f"{XSD}string"))
        notes = (owl.Annotation(property=note, value=text, annotations=notes),)
    annotate_comment(monkeypatch, notes, "two words")
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/thing")
    value = page.locator("section.annotations dd")
    expect(value.locator(".axiom-annotation")).to_have_count(3)
    line = value.evaluate("(each) => parseFloat(getComputedStyle(each).lineHeight)")
    assert line * 1.5 < box(value)["height"] < line * 1.9  # one line, made taller
    assert bullets(value) == [False]
    value.evaluate("(each) => each.replaceChildren('two', document.createElement('br'), 'lines')")
    assert box(value)["height"] == pytest.approx(2 * line, abs=2)
    assert bullets(value) == [True]


def test_ontology_panel_names(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the home page's Ontology panel has no bullets: its items' names are links, or semibold."""
    monkeypatch.setattr(browl.home, "read_axiom_counts", lambda connection: {"logical": 1_234, "declaration": 56})
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/onto")
    panel = page.get_by_role("region", name="Ontology")
    assert not any(bullets(panel.locator("dd")))
    link, name = panel.get_by_role("link", name="Classes"), panel.get_by_text("Logical:", exact=True)
    weights = [each.evaluate("(each) => getComputedStyle(each).fontWeight") for each in (link, name)]
    assert weights == ["400", "600"]


def test_wrapped_name_no_gap(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an annotation property's name that wraps leaves no gap under its first value: it spans its values."""
    long = IRI(f"{EX}/an-annotation-property-whose-name-is-long-enough-to-wrap-over-several-lines")
    annotate(monkeypatch, literals(long, (f"value {i}" for i in range(3))))
    # It's undeclared, so kept only as the entities hook would give it a row.
    monkeypatch.setattr(browl.home, "annotation_properties_kept", lambda connection, read: read)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/onto")
    panel = page.get_by_role("region", name="Annotations")
    name = box(panel.locator("dt"))
    first, second, third = (box(panel.locator("dd").nth(i)) for i in range(3))
    assert name["height"] > 2 * first["height"]  # it wraps
    assert first["y"] == name["y"]
    # Approximately: Firefox's sums of fractional pixels can be off in the last few digits.
    gap = length(page, "--hairline")
    assert second["y"] == pytest.approx(first["y"] + first["height"] + gap)
    assert third["y"] == pytest.approx(second["y"] + second["height"] + gap)


def test_tall_name_folded(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a name taller than its folded values keeps them together, the next name right under it."""
    tall, other = IRI(f"{EX}/{'tall' * 50}"), IRI(f"{EX}/zz")
    values = browl.pages.VALUE_FOLD.most + 1
    annotate(monkeypatch, [*literals(tall, (f"value {i}" for i in range(values))), *literals(other, ["other"])])
    monkeypatch.setattr(browl.home, "annotation_properties_kept", lambda connection, read: read)  # no rows
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}/example.org/onto")
    panel = page.get_by_role("region", name="Annotations")
    name, next_name = (box(panel.locator("dt").nth(i)) for i in range(2))
    rows = [box(panel.locator("dd").nth(i)) for i in range(browl.pages.VALUE_FOLD.shown + 1)]  # the fold's last
    line = box(panel.locator("summary"))["height"]  # a row's height, as a grid doesn't stretch it
    assert name["height"] > len(rows) * line
    assert [row["height"] for row in rows] == pytest.approx([line] * len(rows), abs=1)  # not spread apart
    assert rows[0]["y"] == pytest.approx(name["y"], abs=1)
    for above, below in itertools.pairwise(rows):
        assert below["y"] == pytest.approx(above["y"] + above["height"] + length(page, "--hairline"), abs=1)
    gap = panel.locator("dt").nth(1).evaluate("(each) => parseFloat(getComputedStyle(each).marginTop)")
    assert next_name["y"] == pytest.approx(name["y"] + name["height"] + gap, abs=1)


def serve_downloads(live_server: Callable[[FastAPI], OwnServer]) -> OwnServer:
    """Return a live server like `serve_routing`'s, its load reasoned over a gzipped OFN upload, with its files kept.

    Its home page offers all three versions to download (U-37): the reasoned one, served, the upload and its Turtle,
    each with its SHA-256.
    """
    server = live_server(make_app(settings=AUTH_ON | {"BASE_URL": "http://localhost:8000/"}))
    ontology, entities = routing_entities()
    build = derived_stage(entities, ontology, title=TITLE)

    async def stage(context: JobContext) -> None:
        directory = context.settings.data_dir / "uploads" / str(context.generation)
        directory.mkdir(parents=True, exist_ok=True)
        files = {
            "ontology.ofn.gz": gzip.compress(f"Ontology(<{ontology}>)\n".encode()),
            "converted.ttl": f"<{ontology}> a <{OWL}Ontology> .\n".encode(),
            "reasoned.ttl": DOWNLOADED,
        }
        for name, content in files.items():
            (directory / name).write_bytes(content)
            context.sha256[name] = hashlib.sha256(content).hexdigest()
        await build(context)

    server.app.state.jobs.register(JobStage.PRE_CACHING, stage)
    server.call(server.app.state.jobs.start(Reasoner.HERMIT))
    server.call(server.app.state.jobs.wait())
    return server


DOWNLOADED = b"<http://example.org/onto> a <http://www.w3.org/2002/07/owl#Ontology> .\n"
"""`serve_downloads`'s reasoned ontology."""


@NO_JS
def test_download(page: Page, live_server: Callable[[FastAPI], OwnServer], tmp_path: Path) -> None:
    """Check that the home page's link downloads the ontology as served, named for it, without JavaScript (U-37)."""
    page.goto(f"{serve_downloads(live_server).url}/example.org/onto")
    panel = page.get_by_role("region", name="Ontology")
    links = panel.get_by_role("link", name=re.compile(r"^onto"))
    expect(links).to_have_text(["onto-reasoned.ttl", "onto.ofn.gz", "onto.ttl"])
    with page.expect_download() as download:
        links.first.click()
    assert download.value.suggested_filename == "onto-reasoned.ttl"
    saved = tmp_path / "saved.ttl"
    download.value.save_as(saved)
    assert saved.read_bytes() == DOWNLOADED
    digest = panel.get_by_role("group").filter(has_text="SHA-256 of onto-reasoned.ttl")
    expect(digest.locator("code")).to_be_hidden()  # folded
    digest.get_by_text("SHA-256").click()
    expect(digest.locator("code")).to_have_text(hashlib.sha256(DOWNLOADED).hexdigest())


# Links to the entities that prose mentions (P-89)

HEART, T_CELL, T_LYMPHOCYTE = (f"{EX}/{name}" for name in ("Heart", "TCell", "TLymphocyte"))
JS_AND_NOT = [pytest.param("js", id="js"), pytest.param("no-js", marks=NO_JS, id="no-js")]
"""Whether JavaScript is on, for a test to run both ways."""


def open_mentions(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> Locator:
    """Open the page of `Heart`, whose comment mentions "T cell", which two entities are called, and return that."""
    annotate(monkeypatch, literals(f"{RDFS}comment", ["Unlike the T cell, this isn't one: see ex:TCell."]))
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    names: dict[str, tuple[str | None, str | None]] = {
        HEART: ("heart", "ex:Heart"),
        T_CELL: ("T cell", "ex:TCell"),
        T_LYMPHOCYTE: ("T lymphocyte", "ex:TLymphocyte"),
    }
    values = [(T_CELL, f"{RDFS}label", "T cell", None), (T_LYMPHOCYTE, f"{RDFS}label", "T cell", None)]
    stage = derived_stage([(iri, EntityType.CLASS) for iri in names], names=names, annotation_values=values)
    page.goto(f"{serve_stage(serve, stage).url}/Heart")
    mention = page.get_by_role("button", name="T cell: choose an entity", exact=True)
    expect(mention).to_be_visible()
    expect(mention_choices(page)).to_be_hidden()
    return mention


def mention_choices(page: Page) -> Locator:
    """Return the box of the entities that a mention in prose can mean."""
    return page.locator(".mention-choices")


@pytest.mark.parametrize("js", JS_AND_NOT)
def test_mention_choice_by_keyboard(
    page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch, js: str
) -> None:
    """Check that an ambiguous mention's choices open, are gone through, closed and followed by keyboard alone."""
    mention = open_mentions(page, live_server, monkeypatch)
    first, second = (mention_choices(page).get_by_role("link", name=name) for name in ("T cell", "T lymphocyte"))
    mention.focus()
    page.keyboard.press("Enter")
    expect(mention_choices(page)).to_be_visible()
    expect(first).to_be_focused()
    page.keyboard.press(tab_key(page))
    expect(second).to_be_focused()
    page.keyboard.press("Escape")
    expect(mention_choices(page)).to_be_hidden()
    expect(mention).to_be_focused()
    page.keyboard.press("Space")
    expect(first).to_be_focused()
    page.keyboard.press(tab_key(page))
    expect(second).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("main h1")).to_have_text("T lymphocyte")


def check_choice_by_pointer(page: Page, mention: Locator) -> None:
    """Check that an ambiguous mention's choices open and close, and that one is followed, by pointer alone.

    They open under the mention, where the browser can place them so.
    """
    box = mention_choices(page)
    mention.click()
    expect(box).to_be_visible()
    if page.evaluate("CSS.supports('position-area', 'block-end span-inline-end')"):
        gap = mention.evaluate(
            """(mention) => {
                const box = document.querySelector(".mention-choices").getBoundingClientRect();
                const { bottom, left } = mention.getBoundingClientRect();
                return [box.top - bottom, box.left - left];
            }"""
        )
        assert gap == [pytest.approx(4, abs=1), pytest.approx(0, abs=1)]
    page.locator("main h1").click()
    expect(box).to_be_hidden()
    mention.click()
    expect(box).to_be_visible()
    mention.click()
    expect(box).to_be_hidden()
    mention.click()
    box.get_by_role("link", name="T lymphocyte").click()
    expect(page.locator("main h1")).to_have_text("T lymphocyte")


def test_mention_choice_by_pointer(
    page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch, clicks_focus: bool
) -> None:
    """Check an ambiguous mention's choices by pointer, whether or not a click focuses the button."""
    check_choice_by_pointer(page, open_mentions(page, live_server, monkeypatch))


@NO_JS
def test_mention_choice_by_pointer_no_js(
    page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check an ambiguous mention's choices by pointer without JavaScript."""
    check_choice_by_pointer(page, open_mentions(page, live_server, monkeypatch))


def test_mention_link_followed(
    page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that an unambiguous mention is a link to its entity, and that a closed choice takes no focus on load."""
    open_mentions(page, live_server, monkeypatch)
    assert page.evaluate("document.activeElement === document.body")
    page.get_by_role("link", name="ex:TCell", exact=True).click()
    expect(page.locator("main h1")).to_have_text("T cell")


# Accessibility: an axe-core scan of every page and state (P-55, U-17)

AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]
"""The rules every page must pass: axe-core's for WCAG 2.0 and 2.1, levels A and AA."""

AXE_EXCEPTIONS: dict[tuple[str, str], str] = {}
"""Violations the scan allows: (rule, page in `SCANS`) to the reason.

Adding one is a reviewed decision, not a way to make CI pass: fix the page where possible.
"""

QUIET_S = 3600
"""The poll and refresh intervals during a scan: long enough that no poll or refresh changes the page under it."""

Opener = Callable[[Page, Callable[[FastAPI], OwnServer], pytest.MonkeyPatch], None]
"""A function that serves an app, opens a page in it, and brings it to the state to scan."""

SCANS: dict[str, Opener] = {}
"""Each page or state the scan covers, by name. A new page, popup or panel state gets one (CODING-STANDARDS.md)."""


def scans(name: str) -> Callable[[Opener], Opener]:
    """Return a decorator that adds a page or state to `SCANS`."""

    def add(opener: Opener) -> Opener:
        SCANS[name] = opener
        return opener

    return add


def serve_individuals(live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> OwnServer:
    """Return a live server with named individuals: `Dog`'s members Fido and Rex, also an `Animal`, and the untyped Tom.

    `Dog` is a subclass of `Animal`, so its page and the individuals' have a hierarchy column.

    A page of the Individuals tab or the list holds one individual, so each has a pager.
    """
    monkeypatch.setattr(browl.individuals, "PAGE_MEMBERS", 1)
    animal, dog, fido, rex, tom = (f"{EX}/{name}" for name in ("Animal", "Dog", "fido", "rex", "tom"))
    entities = [(iri, EntityType.CLASS) for iri in (animal, dog)]
    entities += [(iri, EntityType.NAMED_INDIVIDUAL) for iri in (fido, rex, tom)]
    names: dict[str, tuple[str | None, str | None]] = {
        animal: ("Animal", None),
        dog: ("Dog", None),
        fido: ("Fido", None),
        rex: ("Rex", None),
        tom: ("Tom", None),
    }
    edges = [(dog, SUB_CLASS, animal)]
    types = [(fido, dog), (rex, dog), (rex, animal)]
    return serve_stage(live_server, derived_stage(entities, names=names, edges=edges, types=types))


@scans("home")
def open_home(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the ontology's home page."""
    page.goto(f"{serve_routing(serve).url}/example.org/onto")
    expect(page.locator("main h1")).to_have_text(TITLE)


@scans("home, lists folded")
def open_home_folded(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the ontology's home page with long lists, folded (U-58)."""
    fold_home_lists(monkeypatch)
    page.goto(f"{serve_routing(serve).url}/example.org/onto")
    expect(page.locator("main summary")).to_have_count(3)


@scans("home, lists unfolded")
def open_home_unfolded(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the ontology's home page with long lists, and unfold them (U-58)."""
    open_home_folded(page, serve, monkeypatch)
    for summary in page.locator("main summary").all():
        summary.click()
    expect(page.locator("main details:not([open])")).to_have_count(0)


@scans("home, downloads")
def open_home_downloads(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the ontology's home page, offering three versions of the ontology to download (U-37)."""
    page.goto(f"{serve_downloads(serve).url}/example.org/onto")
    panel = page.get_by_role("region", name="Ontology")
    expect(panel.get_by_role("link", name=re.compile(r"^onto"))).to_have_count(3)
    for summary in panel.locator(".digest summary").all():  # each SHA-256 shown
        summary.click()
    expect(panel.locator(".digest[open] code")).to_have_count(3)


@scans("overview, values folded")
def open_values_folded(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page whose Overview folds a property's many values (U-58)."""
    annotate(monkeypatch, literals(f"{RDFS}comment", (f"comment {i:02}" for i in range(FOLDED_VALUES))))
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    page.goto(f"{serve_routing(serve).url}{THING}")
    expect(page.locator("main .list-fold")).to_have_count(1)


@scans("overview, mention's choices")
def open_mention_choices(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page whose prose has a link and an ambiguous mention, and open its choices (P-89)."""
    open_mentions(page, serve, monkeypatch).click()
    expect(mention_choices(page)).to_be_visible()


@scans("overview, tree expanded")
def open_overview(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page's Overview, and expand a node of its hierarchy column's tree."""
    vary_overview(monkeypatch)
    page.goto(f"{serve_trees(serve).url}/Left")
    tree_toggle(page, "Bottom").click()
    expect(hierarchy_column(page).get_by_role("treeitem", name="Deep", exact=True)).to_be_visible()


@scans("overview, many values")
def open_varied(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page whose Overview has many annotations and axioms."""
    vary_overview(monkeypatch)
    page.goto(f"{serve_routing(serve).url}{THING}")
    expect(page.get_by_text(f"comment {MANY_VALUES - 1}", exact=True)).to_be_attached()


@scans("usage")
def open_usage(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page's Usage tab, with its pager, beside the hierarchy column."""
    page_usage(monkeypatch)
    page.goto(f"{serve_trees(serve).url}/Bottom?tab=usage")
    expect(pager(page)).to_be_visible()
    expect(hierarchy_column(page)).to_be_visible()


@scans("usage, preparing")
def open_usage_preparing(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page's Usage tab by its tab, while its table is still being prepared."""

    async def read_usage_tab(request: object, state: object, iri: str, number: int) -> UsageTab:
        return UsageTab(count=30_000, page=number, pages=600, groups=None, preparing=True, remaining_s=90)

    monkeypatch.setattr(browl.lookup, "read_usage_tab", read_usage_tab)
    page.goto(f"{serve_trees(serve).url}/Bottom")
    tab(page, "Usage").click()
    expect(page.locator("#usage-preparing")).to_be_visible()


@scans("hierarchy folded")
def open_folded(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page, and fold its hierarchy column."""
    page.goto(f"{serve_trees(serve).url}/Bottom")
    fold_control(page).click()
    expect(hierarchy_column(page)).to_be_hidden()


@scans("tree with bars")
def open_tree_bars(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the classes' tree page, with nodes open and the bars on, one pointed at."""
    page.goto(f"{serve_trees(serve).url}/_browl/tree/classes?{TREE_OPEN}")
    bars_chip(page).check(force=True)
    point_at(page, counts_of(tree_item(page, "Top")).locator(".tree-descendants"))


@scans("tree")
def open_tree(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the classes' tree page, with nodes open and a "show more" link, and two deprecated nodes struck through."""
    server = serve_trees(serve, deprecated=[f"{EX}/Big", f"{EX}/kid1"])
    page.goto(f"{server.url}/_browl/tree/classes?{TOP_AND_BIG}")
    expect(tree_item(page, kid(0))).to_be_visible()
    expect(page.locator(".tree-row [role=treeitem] s")).to_have_count(2)


@scans("tree, lone root")
def open_lone_root_tree(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the object properties' tree page, whose only root is open by default (P-68)."""
    server = serve_trees(serve)
    page.goto(f"{server.url}{PROPERTY_TREE}")
    expect(tree_item(page, f"{EX}/q")).to_be_visible()


@scans("tree, usage counts")
def open_usages(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the object properties' tree page with usage counts, one pointed at."""
    remember(page, {USAGES_KEY: True})
    page.goto(f"{serve_usages(serve).url}{PROPERTY_TREE}")
    point_at(page, tree_row(tree_item(page, "leaf")).locator(".tree-usages"))


@scans("tree, both bars")
def open_both_bars(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the object properties' tree page with both columns of bars, a usage count pointed at."""
    remember(page, {BARS_KEY: True, USAGES_KEY: True})
    page.goto(f"{serve_usages(serve).url}{PROPERTY_TREE}")
    point_at(page, usage_on_bar(tree_item(page, "part")))


@scans("tree, usage counts preparing")
def open_tree_preparing(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the object properties' tree page with usage counts on, but not ready."""
    remember(page, {USAGES_KEY: True})
    page.goto(f"{serve_usages(serve, ready=False).url}{PROPERTY_TREE}")
    expect(page.locator(".tree-usages-note")).to_be_visible()


@scans("column, usage counts preparing")
def open_usages_preparing(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a property's page with usage counts on, but not ready."""
    remember(page, {USAGES_KEY: True})
    page.goto(f"{serve_usages(serve, ready=False).url}/leaf")
    expect(page.locator(".tree-usages-note")).to_be_visible()


@scans("tree, entity shown")
def open_shown(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the classes' tree page as "Full tree" does, an entity marked in it."""
    page.goto(f"{serve_trees(serve).url}/Bottom")
    hierarchy_column(page).get_by_role("link", name="Full tree").click()
    expect_shown(page, page.locator(".tree-current"))


@scans("column, levels squashed")
def open_squashed(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a deep entity's page, its column scrolled so its stuck rows' middle levels are squashed (#294)."""
    page.goto(f"{serve_deep(serve).url}/{DEEP_NAMES[-1]}")
    column_scroller(page).evaluate("(each) => { each.scrollTop = each.scrollHeight; }")
    expect(page.locator(".tree-squash")).to_be_visible()


def test_rdf_menu(page: Page, server: LiveServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the RDF menu opens under its own summary, with its links, and closes the IRI's box (U-23).

    The links are a group named by its "Download" heading.
    """
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}{THING}")
    page.locator(".entity-iri summary").click()
    expect(page.locator(".entity-iri dl")).to_be_visible()
    page.locator(".entity-rdf summary").click()
    menu = page.locator(".entity-rdf-panel")
    expect(menu).to_be_visible()
    expect(page.locator(".entity-iri dl")).to_be_hidden()
    expect(menu.get_by_text("Download", exact=True)).to_be_visible()
    group = menu.get_by_role("group", name="Download")
    expect(group.get_by_role("link")).to_have_text(["Turtle", "RDF/XML", "N-Triples", "JSON-LD"])
    assert box(menu)["x"] == pytest.approx(box(page.locator(".entity-rdf summary"))["x"], abs=1)
    assert box(menu)["y"] >= box(page.locator(".entity-rdf summary"))["y"]


@pytest.mark.parametrize(
    ("panel", "content", "inside"), [("iri", "dl", "dd code"), ("rdf", ".entity-rdf-panel", "span")]
)
def test_header_panel_dismiss(
    page: Page,
    server: LiveServer,
    monkeypatch: pytest.MonkeyPatch,
    panel: str,
    content: str,
    inside: str,
) -> None:
    """Check that a header panel closes on a press outside it, not inside, and on Escape, which focuses its summary."""
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    page.set_viewport_size(WIDE)
    page.goto(f"{server.url}{THING}")
    details = page.locator(f".entity-{panel}")
    summary, shown = details.locator("summary"), details.locator(content)
    summary.click()
    expect(shown).to_be_visible()
    shown.locator(inside).first.click()  # its text
    shown.click(position={"x": 2, "y": 2})  # its padding
    expect(shown).to_be_visible()
    page.locator("main h1").click()
    expect(shown).to_be_hidden()
    summary.click()
    shown.locator("a, button").first.focus()
    page.keyboard.press("Escape")
    expect(shown).to_be_hidden()
    expect(summary).to_be_focused()


@scans("RDF menu open")
def open_rdf_menu(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page's RDF menu, its download links over the panels (U-23)."""
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    page.goto(f"{serve_routing(serve).url}{THING}")
    page.locator(".entity-rdf summary").click()
    expect(page.locator(".entity-rdf-panel").get_by_role("link", name="Turtle")).to_be_visible()


@scans("hash IRI")
def open_hash(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a hash IRI's entity page, which the hash-IRI script shows."""
    page.goto(f"{serve_routing(serve).url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text(f"{EX}/vocab#Gamma")


@scans("choose")
def open_choose(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the page that asks which of two entities a hash URL means."""
    page.goto(f"{serve_routing(serve).url}/example.org/vocab#Epsilon")
    expect(page.locator("main h1")).to_have_text("Choose an entity")


@scans("search results")
def open_search(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a search's results, with filters, a pager, and two deprecated entities struck through."""
    server = serve_search(serve, deprecated=[f"{EX}/item1", f"{EX}/item2"])
    page.goto(f"{server.url}/_browl/search?q=item&type=class")
    expect(page.get_by_role("navigation", name="Result pages")).to_be_visible()
    expect(page.locator(".hit-name s")).to_have_count(2)


@scans("search page, entities listed")
def open_listed(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the search page with filters but no text, which lists entities, with a note on the filters not applied."""
    page.goto(f"{serve_search(serve).url}/_browl/search?type=class&deprecated=false")
    expect(page.get_by_role("navigation", name="Result pages")).to_be_visible()
    expect(page.get_by_text("aren't applied")).to_be_visible()


@scans("autocomplete")
def open_suggestions(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Type in the search box, which lists suggestions, and mark one."""
    box = typed(page, serve_search(serve), "myo")
    expect(page.get_by_role("listbox", name="Suggestions")).to_be_visible()
    box.press("ArrowDown")
    expect(box).to_have_attribute("aria-activedescendant", "search-option-0")


@scans("autocomplete, no matches")
def open_no_matches(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Type in the search box what nothing matches, which lists "No matches" and "All results…"."""
    typed(page, serve_search(serve), "qqq")
    expect(page.get_by_role("option", name="No matches")).to_be_visible()


@scans("autocomplete, words in any order")
def open_suggestions_any_order(
    page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Type several words in the search box, and switch its suggestions to any order."""
    typed(page, serve_search(serve), "muscle heart")
    page.locator("#search-option-word-order").locator(".segment", has_text="Any").click()
    expect(page.locator("#site-search-list [role=option]").first).to_contain_text("heart muscle")


@scans("search results, words in any order")
def open_any_order(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the results of a search in any order, with its choice of word order."""
    page.goto(f"{serve_search(serve).url}/_browl/search?q=muscle+heart&match=any-order")
    expect(page.get_by_role("navigation", name="Word order")).to_be_visible()


@scans("narrow, menu open")
def open_narrow(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an entity page in a phone's width, its hierarchy column above the tabs, and open the bar's Browse menu."""
    page.set_viewport_size(NARROW)
    page.goto(f"{serve_trees(serve).url}/Bottom")
    nav = page.get_by_role("navigation", name="Site")
    nav.get_by_text("Browse", exact=True).click()
    expect(nav.get_by_role("link", name="Classes")).to_be_visible()
    expect(hierarchy_column(page)).to_be_visible()


@scans("status with tags to check")
def open_status_tags(page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the status of a load with unregistered language tags, in the upload and an import."""
    server = live_server(make_app())

    async def imports(context: JobContext) -> None:
        context.imports.append(ImportResult(f"{EX}/a", triples=5))
        context.unregistered_tags += [
            UnregisteredTags(None, ("en-yue", "jp"), 12),
            UnregisteredTags(f"{EX}/a", ("jp",), 1),
        ]

    server.app.state.jobs.register(JobStage.IMPORTS, imports)
    load_stage(server, derived_stage())
    page.goto(f"{server.url}{STATUS}")
    expect(page.locator(".unregistered-tags li")).to_have_count(2)


@scans("status")
def open_status(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the admin status, signed in, after a load that succeeded."""
    server = serve_routing(serve)
    sign_in(page, server)
    page.goto(f"{server.url}{STATUS}")
    expect(page.locator("#job-status .step-label").last).to_have_text("Published")


@scans("job running")
def open_running_job(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the admin status, signed in, while a load job runs."""
    server = serve_routing(serve)
    sign_in(page, server)
    start_endless_job(server)
    page.goto(f"{server.url}{STATUS}")
    expect(page.locator("#job-status .step-current")).to_have_count(1)


@scans("job failed")
def open_failed_job(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the admin status, signed in, after a load that failed."""
    server = serve_routing(serve)
    sign_in(page, server)
    fail_next_load(server)
    page.goto(f"{server.url}{STATUS}")
    expect(page.locator("#job-status .step-failed")).to_have_count(1)


def open_job_with_served(
    page: Page, serve: Callable[[FastAPI], OwnServer], ended: bool, viewport: ViewportSize
) -> None:
    """Open the admin status, signed in, with a load that runs or has failed, and the load served, whose build runs."""
    server = serve_routing(serve)
    sign_in(page, server)
    jobs = server.app.state.jobs

    async def fail(context: JobContext) -> None:
        raise StageError("boom")

    jobs.register(JobStage.LOADING, fail if ended else gate(asyncio.Event()))
    server.call(jobs.start())
    if ended:
        server.call(jobs.wait())
        server.app.state.usage_tables = FakeTables(Progress(triples=200, scanned=50))
    page.set_viewport_size(viewport)
    page.goto(f"{server.url}{STATUS}")
    expect(page.get_by_role("list", name="Load stages")).to_have_count(1)
    expect(page.get_by_role("list", name="Stages of load 1")).to_have_count(1)
    expect(page.locator(".served-load .background-title")).to_have_count(1 if ended else 0)


@scans("job failed, another load served")
def open_failed_with_served(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the status of a failed load and the load served, whose usage table is being built."""
    open_job_with_served(page, serve, True, WIDE)


@scans("job running, another load served, on a phone")
def open_running_with_served(
    page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open the status of a running load and the load served, whose stages are a plain list."""
    open_job_with_served(page, serve, False, NARROW)


@scans("job canceled")
def open_cancelled_job(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the admin status, signed in, after a load that was canceled; the page says why a second cancel wasn't."""
    server = serve_routing(serve)
    sign_in(page, server)
    start_endless_job(server)
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(f"{server.url}{STATUS}")
    jobs = server.app.state.jobs

    async def cancel() -> None:
        jobs.cancel(Cancellable.LOAD, jobs.state.generation, stays_available=False, by=SEED_ADMIN)

    server.call(cancel())
    until_sync(lambda: jobs._work is None, "the load to be canceled")
    page.get_by_role("button", name="Cancel load").click()
    expect(page.locator("#job-status .step-canceled")).to_have_count(1)
    expect(page.locator("#cancel-refused")).to_be_visible()


@scans("upload")
def open_upload(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the admin upload page, signed in."""
    server = serve_routing(serve)
    sign_in(page, server)
    page.goto(f"{server.url}{UPLOAD}")
    expect(page.locator("main h1")).to_be_visible()


@scans("upload help open")
def open_upload_help(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the help box on the admin upload page."""
    open_upload(page, serve, monkeypatch)
    page.locator(".help summary").click()
    expect(page.locator(".help-panel")).to_be_visible()


@scans("sending an upload")
def open_sending_upload(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Send the upload form, which the server never finishes reading, so the page shows its progress, and Cancel."""
    monkeypatch.setattr(browl.upload._Upload, "flush", never)
    server = serve_routing(serve)
    sign_in(page, server)
    page.goto(f"{server.url}{UPLOAD}")
    page.set_input_files("#ontology", DATA / "routing.ttl")
    page.get_by_role("button", name="Upload").click()
    expect(page.get_by_role("button", name="Cancel load")).to_be_visible()


@scans("usage table help open")
def open_usage_table_help(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the help box beside the button that cancels the usage table's build."""
    open_job_with_served(page, serve, True, WIDE)
    page.locator("#usage-table-note-summary").click()
    expect(page.locator("#usage-table-note")).to_be_visible()


@scans("users")
def open_users_page(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the users page, signed in, with another admin and a user listed."""
    server = serve_routing(serve)
    server.app.state.accounts.add("other@example.org", Role.ADMIN, SEED_ADMIN, datetime.now(UTC))
    server.app.state.accounts.add("user@example.org", Role.USER, SEED_ADMIN, datetime.now(UTC))
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/admin/users")
    expect(page.get_by_text("other@example.org")).to_be_visible()


@scans("tokens")
def open_tokens(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the tokens page, signed in as an admin, just after creating a service token, with others' listed.

    It lists an AI assistant of theirs, and one of another admin's, which they can't disconnect.
    """
    server = serve_routing(serve)
    server.app.state.accounts.add("other@example.org", Role.ADMIN, SEED_ADMIN, datetime.now(UTC))
    server.app.state.accounts.add("user@example.org", Role.USER, SEED_ADMIN, datetime.now(UTC))
    tokens = server.app.state.api_tokens
    tokens.create("other@example.org", "theirs", TokenType.READ_ONLY, datetime.now(UTC))
    tokens.create_for("user@example.org", "other@example.org", "ci", datetime.now(UTC))
    for account in (SEED_ADMIN, "other@example.org"):
        connect_assistant(server, account)
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/admin/tokens")
    page.get_by_label("Label").fill("laptop")
    page.get_by_role("button", name="Create", exact=True).click()
    page.get_by_label("Label").fill("indexer")
    page.get_by_label("A service token").check()
    page.get_by_role("button", name="Create", exact=True).click()
    expect(page.locator(".new-token")).to_be_visible()
    expect(page.locator(".service-badge")).to_have_text("Service token")
    expect(page.get_by_role("button", name=re.compile("^Disconnect"))).to_have_count(1)


@scans("tokens, choosing a user")
def open_users_choice(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the tokens page as an admin, and type a part of some users' addresses, which lists them."""
    box, options = open_picker(page, serve_users(serve))
    box.fill("bob")
    expect(options).to_have_count(2)


@scans("tokens, no user matches")
def open_no_users_choice(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the tokens page as an admin, and type what no user's address has, which lists "No matching users"."""
    box, options = open_picker(page, serve_users(serve))
    box.fill("zzz")
    expect(options).to_have_text("No matching users")


@scans("tokens, not an admin")
def open_user_tokens(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the tokens page, signed in as a user who isn't an admin."""
    server = serve_routing(serve)
    server.app.state.accounts.add("user@example.org", Role.USER, SEED_ADMIN, datetime.now(UTC))
    server.app.state.api_tokens.create_for("user@example.org", SEED_ADMIN, "ci", datetime.now(UTC))
    connect_assistant(server, "user@example.org")
    sign_in(page, server, "user@example.org")
    page.goto(f"{server.url}/_browl/api-access/tokens")
    expect(page.locator("main h1")).to_have_text("API tokens and MCP connections")
    expect(page.get_by_role("button", name=re.compile("^Disconnect"))).to_have_count(1)


@scans("AI assistant, approval")
def open_approval(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the page that asks whether to connect an AI assistant."""
    server = serve_assistant(serve)
    sign_in(page, server)
    page.goto(f"{server.url}{ask_to_connect()}")
    expect(page.locator("main h1")).to_have_text("Connect an AI assistant?")


@scans("AI assistant, refused")
def open_refused(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the page that says why an AI assistant can't be connected, with a link back to it."""
    server = serve_assistant(serve)
    sign_in(page, server)
    page.goto(f"{server.url}{NOT_VALID}")
    expect(page.get_by_role("link", name="Go back to the assistant")).to_be_visible()


@scans("AI assistant, no access")
def open_assistant_no_access(
    page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open the page that tells someone with no role that they can't connect an AI assistant, and what to do."""
    server = serve_assistant(serve)
    sign_in(page, server, "visitor@example.org")
    page.goto(f"{server.url}{ask_to_connect()}")
    expect(page.get_by_role("link", name="sign in with that one")).to_be_visible()


@scans("API access")
def open_api_access(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the API access page signed out, which has the most to say."""
    page.goto(f"{serve_routing(serve).url}/_browl/api-access")
    expect(page.locator("main h1")).to_have_text("API access")


@scans("API access, signed in")
def open_api_access_signed_in(
    page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open the API access page signed in, when it has tabs."""
    server = serve_routing(serve)
    sign_in(page, server)
    page.goto(f"{server.url}/_browl/api-access")
    expect(page.get_by_role("navigation", name="API").get_by_role("link")).to_have_count(2)


@scans("MCP tools")
def open_mcp_tools(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the page that documents the MCP endpoint's tools."""
    page.goto(f"{serve_routing(serve).url}/_browl/mcp-tools")
    expect(page.locator("main h1")).to_have_text("MCP tools")


@scans("no access")
def open_no_access(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open an admin page signed in as someone with no role, which refuses it."""
    server = serve_routing(serve)
    sign_in(page, server, "visitor@example.org")
    page.goto(f"{server.url}{STATUS}")
    expect(page.locator("main h1")).to_have_text("No access")


@scans("loading")
def open_loading(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a page while a load job runs, which shows its progress."""
    server = serve_routing(serve)
    start_endless_job(server)
    page.goto(f"{server.url}/example.org/onto")
    expect(page.locator("main h1")).to_have_text("Loading the ontology")
    expect(page.locator("#load-progress .step-current")).to_be_visible()


@scans("not available")
def open_not_available(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a page after a load has failed."""
    server = serve_routing(serve)
    fail_next_load(server)
    page.goto(f"{server.url}/example.org/onto")
    expect(page.locator("main h1")).to_have_text("Not available")


@scans("not found")
def open_not_found(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a URL that no entity has."""
    page.goto(f"{serve_routing(serve).url}/example.org/nothing-here")
    expect(page.locator("main h1")).to_have_text("Not found")


@scans("error")
def open_error(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a hash IRI's page whose content fails to load, which shows an error in its place."""
    server = serve_routing(serve)
    page.route(HASH_ROUTE, lambda route: route.abort())
    page.goto(f"{server.url}/example.org/vocab#Gamma")
    expect(page.locator("main h1")).to_have_text("Error")


@scans("individuals")
def open_individuals(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the list of every named individual, at a page with a pager."""
    page.goto(f"{serve_individuals(serve, monkeypatch).url}/_browl/individuals?page=2")
    expect(page.get_by_role("navigation", name="Individuals pages")).to_be_visible()
    expect(page.locator(".member-list li")).to_have_text(re.compile(r"^Rex"))


@scans("individuals tab")
def open_members(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a class's Individuals tab by its tab, with a pager, beside the hierarchy column."""
    page.goto(f"{serve_individuals(serve, monkeypatch).url}/Dog")
    tab(page, "Individuals (2)").click()
    expect(page.get_by_role("navigation", name="Individuals pages")).to_be_visible()
    expect(hierarchy_column(page)).to_be_visible()


@scans("individual")
def open_individual(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a named individual's page, whose hierarchy column shows its types, given without a query."""

    async def fetch_types(*args: object) -> IndividualTypes:
        return IndividualTypes((IRI(f"{EX}/Dog"), IRI(f"{EX}/Animal")), more=False)

    monkeypatch.setattr(browl.lookup, "fetch_types", fetch_types)
    page.goto(f"{serve_individuals(serve, monkeypatch).url}/rex")
    expect(hierarchy_column(page).get_by_role("treeitem", name="Dog", exact=True)).to_be_visible()


@scans("deprecated")
def open_deprecated(page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """Open a deprecated class's Individuals tab: its header's badge, and deprecated names struck through (U-46).

    `Dog` and its equivalent `Hound` are deprecated, as is its member `Rex`, so the column's node, the group's other
    member and the member's link are struck through; `Animal` and `Fido` aren't.
    """
    animal, dog, hound, fido, rex = (f"{EX}/{name}" for name in ("Animal", "Dog", "Hound", "fido", "rex"))
    entities = [(iri, EntityType.CLASS) for iri in (animal, dog, hound)]
    entities += [(iri, EntityType.NAMED_INDIVIDUAL) for iri in (fido, rex)]
    names: dict[str, tuple[str | None, str | None]] = {
        iri: (iri.rpartition("/")[2].capitalize(), None) for iri in (animal, dog, hound, fido, rex)
    }
    edges = [(dog, SUB_CLASS, animal), (hound, EQUIVALENT, dog)]
    types = [(fido, dog), (rex, dog)]
    stage = derived_stage(entities, names=names, edges=edges, types=types, deprecated=[dog, hound, rex])
    server = serve_stage(serve, stage)
    page.goto(f"{server.url}/Dog?tab=individuals")
    expect(page.locator(".deprecated-badge")).to_have_text("Deprecated")
    expect(page.get_by_role("link", name="Rex (deprecated)", exact=True)).to_be_visible()
    expect(hierarchy_column(page).locator("s")).to_have_count(2)  # Dog ≡ Hound


@scans("autocomplete, deprecated")
def open_deprecated_suggestions(
    page: Page, serve: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Type in the search box what a deprecated entity's name matches, whose suggestion strikes it through (U-46)."""
    server = serve_stage(
        serve, search_stage(deprecated=[f"{EX}/myoblast"]), {"NAME_PROPERTIES": ["rdfs:label", SYNONYM]}
    )
    typed(page, server, "myo")
    expect(page.get_by_role("option", name=re.compile(r"Myoblast \(deprecated\)"))).to_be_visible()


def watch_requests(page: Page) -> tuple[set[Request], list[str]]:
    """Return the set of the page's requests not yet finished, kept up to date, and a list of all their URLs.

    An upload isn't in the set, as a scan is made while one is sent.
    """
    pending: set[Request] = set()
    urls: list[str] = []

    def started(request: Request) -> None:
        if (request.method, urllib.parse.urlsplit(request.url).path) != ("POST", UPLOAD):
            pending.add(request)
        urls.append(request.url)

    page.on("request", started)
    page.on("requestfinished", pending.discard)
    page.on("requestfailed", pending.discard)
    return pending, urls


def axe_violations(page: Page, name: str) -> list[dict[str, Any]]:
    """Return the violations axe finds on the page as it is, of `AXE_TAGS`' rules, but those `AXE_EXCEPTIONS` allows."""
    results = Axe().run(page, options={"runOnly": {"type": "tag", "values": AXE_TAGS}, "resultTypes": ["violations"]})
    return [each for each in results.response["violations"] if (each["id"], name) not in AXE_EXCEPTIONS]


def axe_report(violation: dict[str, Any]) -> str:
    """Return a violation as a message: the rule, axe's help, and each element's selector and how to fix it.

    Not `AxeResults.generate_report`, which reports all of axe's results, so the violations `AXE_EXCEPTIONS` allows too,
    and for each element its HTML and every failed check's message. The element's selector finds it, and axe's
    `failureSummary` gives those messages grouped as axe asks for them ("Fix any of the following"), in fewer lines.
    """
    lines = [f"{violation['id']} ({violation['impact']}): {violation['help']} <{violation['helpUrl']}>"]
    for node in violation["nodes"]:
        # A selector in a shadow DOM is a list, from the host in.
        target = ", ".join(" >>> ".join(each) if isinstance(each, list) else str(each) for each in node["target"])
        fix = node["failureSummary"].replace("\n", "\n    ")
        lines.append(f"  {target}\n    {fix}")
    return "\n".join(lines)


def axe_scan(page: Page, name: str, pending: set[Request]) -> None:
    """Scan a page or state in `SCANS` in each theme, which the browser's color scheme switches, failing on violations.

    Each theme is checked to have applied, by the page's background, and the page's requests to have finished, as each
    theme has images of its own. The failure names each theme with violations, and each violation's rule and elements.

    Args:
        page: The page, in the state to scan.
        name: The state's name in `SCANS`, which `AXE_EXCEPTIONS` names.
        pending: The page's requests not yet finished (`watch_requests`).
    """
    found: dict[str, list[dict[str, Any]]] = {}
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        expect(page.locator("body")).to_have_css("background-color", BACKGROUNDS[scheme])
        page_until(page, lambda: not pending, "the page's requests to finish")
        if violations := axe_violations(page, name):
            found[scheme] = violations
    if found:  # not an assert, whose message would add the raw results
        themes = " and ".join(found) + (" themes" if len(found) > 1 else " theme")
        lines = [f"axe found violations on {name!r} in the {themes}:"]
        for scheme, violations in found.items():
            lines += [f"In the {scheme} theme:", *map(axe_report, violations)]
        pytest.fail("\n".join(lines))


@pytest.mark.parametrize("name", list(SCANS))
def test_axe(
    page: Page, live_server: Callable[[FastAPI], OwnServer], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Check that a page or state has no violation of WCAG 2.1 A and AA rules that axe-core finds, in each theme (P-55).

    Each starts with nothing in localStorage, at the default column width, in the light theme. Polls and refreshes are
    put off, and the page's requests and htmx's swaps finished, so the page doesn't change under the scan. Nothing
    leaves the machine: axe-playwright-python bundles axe-core, and the pages request only the live server.
    """
    monkeypatch.setattr(browl.admin, "STATUS_POLL_S", QUIET_S)
    monkeypatch.setattr(browl.lookup, "POLL_S", QUIET_S)
    monkeypatch.setattr(browl.pages, "RETRY_AFTER_S", QUIET_S)
    page.set_viewport_size(WIDE)
    page.emulate_media(color_scheme="light")
    pending, urls = watch_requests(page)
    SCANS[name](page, live_server, monkeypatch)
    page_until(page, lambda: not pending, "the page's requests to finish")
    expect(page.locator(".htmx-request, .htmx-swapping, .htmx-settling, .htmx-added")).to_have_count(0)
    axe_scan(page, name, pending)
    assert [url for url in urls if urllib.parse.urlsplit(url).hostname != "127.0.0.1"] == []  # needs no network


def test_axe_finds_violation(page: Page, server: LiveServer) -> None:
    """Check that a violation fails the scan, naming its rule and element, in each theme: a separator with no value.

    So the scan can't pass while checking nothing, as when axe renames a tag in `AXE_TAGS`.
    """
    pending, _ = watch_requests(page)
    page.goto(f"{server.url}/example.org/onto")
    expect(page.locator("main h1")).to_have_text(TITLE)
    page.locator("main").evaluate(
        """(main) => main.insertAdjacentHTML(
            "beforeend", '<div id="no-value" role="separator" tabindex="0" aria-label="x"></div>'
        )"""
    )
    with pytest.raises(pytest.fail.Exception) as failed:
        axe_scan(page, "home", pending)
    message = str(failed.value)
    assert message.startswith("axe found violations on 'home' in the light and dark themes:\nIn the light theme:\n")
    assert "\nIn the dark theme:\n" in message
    assert message.count("aria-required-attr (critical)") == 2
    assert message.count("  #no-value\n") == 2


def test_connect_assistant(live_server: Callable[[FastAPI], OwnServer], page: Page, site: StaticServer) -> None:
    """Check that approving an AI assistant, or cancelling, takes the browser to the assistant, wherever it goes next.

    A browser applies a page's `form-action` policy to every redirect that follows its form, here to other sites.
    """
    origin = site.url.rstrip("/")
    redirect, ready = f"{origin}/back", f"{origin.replace('127.0.0.1', 'localhost')}/ready"
    site.page("/ready", "<h1>Ready</h1>", "text/html")

    class Answers(dict[str, Any]):
        """The server's pages, with `/back` redirecting whatever its query string."""

        def get(self, path: str, default: Any = None) -> Any:
            return (302, {"Location": ready}, b"") if path.startswith("/back?") else super().get(path, default)

    site.pages = Answers(site.pages)

    server = serve_routing(live_server)
    publish_document(server, redirect)
    sign_in(page, server)
    for button in ("Approve", "Cancel"):
        page.goto(f"{server.url}{ask_to_connect(redirect_uri=redirect)}")
        expect(page.get_by_role("main")).to_contain_text("assistant.example")
        page.get_by_role("button", name=button).click()
        expect(page.get_by_role("heading", name="Ready")).to_be_visible()
    back = [path for path in site.requested if path.startswith("/back?")]
    assert [("code=" in path, "error=access_denied" in path) for path in back] == [(True, False), (False, True)]

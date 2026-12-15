"""Tests for the page frame (P-14a, DESIGN.md §2.9): the navigation bar, stylesheet and security headers."""

import asyncio
import dataclasses
import html.parser
import logging
import re
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from time import monotonic
from xml.etree import ElementTree

import pytest
import tinycss2
import tinycss2.ast
from fastapi import FastAPI

import browl.pages
from browl.auth import SESSION_COOKIE
from browl.derived import EntityType, NotCurrentError
from browl.jobs import JobContext, Stage
from browl.pages import (
    CONTENT_SECURITY_POLICY,
    MAX_NAME_CHARS,
    PROJECT_URL,
    SECURITY_HEADERS,
    STATIC_DIR,
    TREES,
)
from tests.helpers import AUTH_ON, LOADED_AT, TestClient, derived_stage, make_app, session_cookie

pytestmark = pytest.mark.usefixtures("data_dir")

ONTOLOGY = "http://example.org/onto"  # native under BASE_URL http://example.org/, so at /onto
ENTITIES = [
    ("http://example.org/x", EntityType.CLASS),
    ("http://other.org/y", EntityType.CLASS),  # with the next, at /other.org/y: the disambiguation page
    ("https://other.org/y", EntityType.CLASS),
    ("http://example.org/vocab#A", EntityType.CLASS),  # a hash entity, at /vocab#A
]
TREE_LINKS = [
    ("/_browl/tree/classes", "Classes"),
    ("/_browl/tree/object-properties", "Object properties"),
    ("/_browl/tree/data-properties", "Data properties"),
    ("/_browl/tree/annotation-properties", "Annotation properties"),
    ("/_browl/individuals", "Individuals"),  # after the tree pages, always linked (U-18)
]
ADMIN_LINK = ("/_browl/admin/upload", "Admin")
"""The menu's last link for an admin; the tests' app has authentication off, so everyone is one."""
ADVANCED = ("/_browl/search", "Advanced search")
SEARCH_LINKS = [("/_browl/search", "Filtered"), ADVANCED]
"""The links beside the search box: "Filtered", hidden until the script shows it, then "Advanced search"."""
SIGN_IN = ("/_browl/admin/sign-in", "Admin sign-in")
CREDIT = (PROJECT_URL, "hosted with")
TOKEN_FONT_SIZES = {"var(--title-size)", "inherit", "1em", "0.8em", "0.85em"}
"""Font sizes allowed besides `var(--text-*)`: an entity's title, and sizes inherited or relative to the text around,
such as an icon's or a language tag's in an axiom annotation."""
TOKEN_RADII = {"999px", "50%", "2px"}
"""Radii allowed besides the tokens: a pill's and a circle's, and a highlighted word's, under `--radius`."""
TOKEN_SPACING = {("padding", "1px")}
"""Spacing allowed besides the tokens: the theme switch's, an inset as thin as its border, around the chosen icon."""
SPACING = re.compile(r"(row-|column-)?gap|padding(-\w+)*|border(-\w+)*-radius")
"""The properties whose values must be spacing or radius tokens (DESIGN.md §2.9, Spacing)."""


class Frame(html.parser.HTMLParser):
    """A page's frame: its navigation bar's links, as (href, text), its text and search box, and if it has a footer.

    Attributes:
        nav: The navigation bar's links.
        nav_text: The navigation bar's text, with entities decoded.
        search_box: The elements in the search box's `<span class="search-box">`, in order, as (tag, attributes).
        search_box_text: That span's text.
        footer: Whether the page has a `<footer>`.
    """

    def __init__(self, page: str) -> None:
        """Parse a page."""
        super().__init__()
        self.nav: list[tuple[str, str]] = []
        self.nav_text = ""
        self.search_box: list[tuple[str, dict[str, str | None]]] = []
        self.search_box_text = ""
        self.footer = False
        self._box_depth = 0  # of `<span>`s, in the search box's
        self._part: list[tuple[str, str]] | None = None
        self._link: tuple[str, list[str]] | None = None
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Start a part, or a link in one, or the search box or an element in it."""
        if self._box_depth:
            self.search_box.append((tag, dict(attrs)))
            self._box_depth += tag == "span"
        elif tag == "span" and dict(attrs).get("class") == "search-box":
            self._box_depth = 1
        if tag == "header":
            self._part = self.nav
        elif tag == "footer":
            self.footer = True
        elif tag == "a" and self._part is not None:
            self._link = (dict(attrs).get("href") or "", [])

    def handle_endtag(self, tag: str) -> None:
        """End a part, or a link in one, or a `<span>` in the search box."""
        if self._box_depth and tag == "span":
            self._box_depth -= 1
        if tag == "header":
            self._part = None
        elif tag == "a" and self._link is not None and self._part is not None:
            self._part.append((self._link[0], "".join(self._link[1]).strip()))
            self._link = None

    def handle_data(self, data: str) -> None:
        """Collect a link's text, the bar's, and the search box's."""
        if self._box_depth:
            self.search_box_text += data
        if self._link is not None:
            self._link[1].append(data)
        if self._part is self.nav:
            self.nav_text += data


def run(
    client: TestClient,
    app: FastAPI,
    ontology: str | None = ONTOLOGY,
    title: str | None = "The <Onto>",
    entities: Sequence[tuple[str, EntityType]] = ENTITIES,
) -> None:
    """Run a load job whose derived database holds the ontology, if given, with a title, and the entities."""
    app.state.jobs.register(Stage.PRE_CACHING, derived_stage(entities, ontology, title=title))
    client.portal.call(app.state.jobs.start)
    client.portal.call(app.state.jobs.wait)


def title(client: TestClient, path: str = "/example.org/x") -> str:
    """Return the `<title>` of the page at a path, with entities decoded."""
    match = re.search(r"<title>(.*?)</title>", client.get(path).text)
    assert match is not None
    return html.unescape(match[1])


def frame(client: TestClient, path: str = "/example.org/x", **kwargs: object) -> Frame:
    """Return the frame of the page at a path."""
    return Frame(client.get(path, **kwargs).text)  # type: ignore[arg-type]


@pytest.fixture
def app() -> FastAPI:
    """Return an app with default settings."""
    return make_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, with the ontology loaded."""
    with TestClient(app) as test_client:
        run(test_client, app)
        yield test_client


@pytest.mark.parametrize(
    "path",
    [
        "/onto",
        "/example.org/x",
        "/other.org/y",
        "/vocab",
        "/_browl/hash?path=/vocab&fragment=A",
        "/no/such/page",
        "/_browl/admin/status",
        "/_browl/admin/upload",
    ],
)
def test_frame_on_every_page(client: TestClient, path: str) -> None:
    """Check that every kind of page has the navigation bar and its links, admin last, and no in-page links or footer.

    An in-page link (`#…`) would be looked up as an entity by the hash-IRI script on a path hash entities share.
    """
    page = frame(client, path)
    assert page.nav == [("/onto", "The <Onto>"), *SEARCH_LINKS, *TREE_LINKS, ADMIN_LINK, CREDIT]
    assert not page.footer
    assert not [link for link, _ in page.nav if link.startswith("#")]


def test_search_box_shortcut(client: TestClient) -> None:
    """Check that the box announces its `/` shortcut, and that its magnifier and hint are hidden from assistive tech.

    The hint follows the box, so the stylesheet can hide it once the box has the focus or text (#181).
    """
    page = frame(client, "/onto")
    parts = page.search_box
    tags = [tag for tag, _ in parts]
    assert tags.index("span") < tags.index("input") < tags.index("kbd") == len(tags) - 1
    icon, field, key = (dict(parts)[tag] for tag in ("span", "input", "kbd"))
    assert icon["class"] == "search-icon"
    assert icon["aria-hidden"] == "true"
    assert field["id"] == "site-search-box"
    assert field["aria-keyshortcuts"] == "/"
    assert "title" not in field  # no tooltip: the hint shows the shortcut until the box is in use
    assert key == {"class": "search-key", "aria-hidden": "true"}
    assert page.search_box_text.strip() == "/"


def search_form_load(page: str) -> str | None:
    """Return the search form's `data-load`, the served ontology's load; None if it has none."""
    form = re.search(r'<form id="site-search"[^>]*>', page)
    assert form is not None
    load = re.search(r'data-load="(\d+)"', form[0])
    return None if load is None else load[1]


def test_search_form_load(app: FastAPI) -> None:
    """Check that the search form gives the served ontology's load, which saved filters are tied to; none without one.

    In microseconds since the epoch, from when the load started, which a rebuild keeps (DESIGN.md §2.9, Search).
    """
    with TestClient(app) as client:
        assert search_form_load(client.get("/_browl/admin/upload").text) is None
        run(client, app)
        assert search_form_load(client.get("/onto").text) == str(round(LOADED_AT.timestamp() * 1_000_000))


@pytest.mark.parametrize("loaded", [False, True])
def test_frame_on_unavailable_pages(app: FastAPI, loaded: bool) -> None:
    """Check that "not available" has the frame and policy, without the ontology; "loading" keeps the served one's."""

    async def stall(context: JobContext) -> None:
        await asyncio.Event().wait()

    with TestClient(app) as client:
        if loaded:
            run(client, app)
            app.state.jobs.register(Stage.LOADING, stall)
            client.portal.call(app.state.jobs.start)
        response = client.get("/onto")
        assert response.status_code == 503
        assert ("Retry-After" in response.headers) is loaded
        assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
        page = Frame(response.text)
        assert page.nav[-len(TREE_LINKS) - 4 :] == [*SEARCH_LINKS, *TREE_LINKS, ADMIN_LINK, CREDIT]
        assert ("The <Onto>" in page.nav_text) is loaded


@pytest.mark.parametrize("auth_disabled", [True, False])
def test_admin_link(auth_disabled: bool) -> None:
    """Check that with `AUTH_DISABLED` the bar has the admin link and no sign-in; else, signed out, the reverse.

    `tests/test_auth.py` checks the bar of a signed-in user.
    """
    app = make_app(**({} if auth_disabled else AUTH_ON))
    with TestClient(app) as client:
        run(client, app)
        nav = frame(client).nav
        assert (ADMIN_LINK in nav) is auth_disabled
        assert (SIGN_IN in nav) is not auth_disabled


def test_no_ontology_iri(app: FastAPI) -> None:
    """Check that an ontology with neither IRI nor title gets no name in the bar."""
    with TestClient(app) as client:
        run(client, app, ontology=None, title=None)
        page = frame(client)
        assert page.nav == [*SEARCH_LINKS, *TREE_LINKS, ADMIN_LINK, CREDIT]
        labels = [*" ".join(tree.label for tree in TREES).split(), "Individuals"]
        # The "/" is the search box's shortcut hint, then "Filtered", hidden until JS shows it.
        search = ["Search", "the", "ontology", "/", "Filtered", "Advanced", "search"]
        # The theme switch's legend and its radios' names, hidden until JS shows the switch.
        themes = ["Theme", "Automatic", "theme", "(the", "browser's", "setting)", "Light", "theme", "Dark", "theme"]
        words = [*search, "Browse", *labels, "Admin", *themes, "hosted", "with"]
        assert page.nav_text.split() == words


@dataclasses.dataclass
class Element:
    """An element of a page: its tag, attributes, text, the element it's in, and whether it's in `<head>`."""

    tag: str
    attrs: dict[str, str | None]
    parent: "Element | None"
    in_head: bool
    text: str = ""

    @property
    def words(self) -> str:
        """Return the element's text, its whitespace collapsed."""
        return " ".join(self.text.split())


class Elements(html.parser.HTMLParser):
    """A page's elements, in document order (`Element`)."""

    VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"})
    """Elements that have no end tag, so contain nothing."""

    def __init__(self, page: str) -> None:
        """Parse a page."""
        super().__init__()
        self.all: list[Element] = []
        self._open: list[Element] = []
        self._in_head = False
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record an element, open unless it's void."""
        element = Element(tag, dict(attrs), self._open[-1] if self._open else None, self._in_head)
        self.all.append(element)
        self._in_head = self._in_head or tag == "head"
        if tag not in self.VOID:
            self._open.append(element)

    def handle_endtag(self, tag: str) -> None:
        """Close the innermost open element with the tag, and any open inside it."""
        self._in_head = self._in_head and tag != "head"
        for index in reversed(range(len(self._open))):
            if self._open[index].tag == tag:
                del self._open[index:]
                break

    def handle_data(self, data: str) -> None:
        """Add text to each open element."""
        for element in self._open:
            element.text += data

    def by_id(self, id_: str) -> Element:
        """Return the element with an id."""
        (element,) = [each for each in self.all if each.attrs.get("id") == id_]
        return element

    def buttons(self) -> dict[str, Element]:
        """Return the page's buttons in `<main>`, by their text."""
        return {each.words: each for each in self.all if each.tag == "button" and self.in_main(each)}

    @staticmethod
    def in_main(element: Element) -> bool:
        """Return whether an element is in `<main>`."""
        parent = element.parent
        while parent is not None and parent.tag != "main":
            parent = parent.parent
        return parent is not None


THEMES = [
    ("auto", "Automatic theme (the browser's setting)"),
    ("light", "Light theme"),
    ("dark", "Dark theme"),
]
"""The theme switch's radios' values and names (#274)."""


@pytest.mark.parametrize("path", ["/onto", "/x", "/_browl/search", "/_browl/admin/upload"])
def test_theme_switch_markup(client: TestClient, path: str) -> None:
    """Check the bar's theme switch (#274): its markup, and its script, which applies a theme before the page is drawn.

    The switch is hidden in the markup, as it needs the script: a group with a legend, of named radios, "auto" checked.
    The script is in `<head>`, not deferred.
    """
    page = Elements(client.get(path).text)
    switch = page.by_id("theme-switch")
    assert switch.tag == "fieldset"
    assert "hidden" in switch.attrs
    (legend,) = [each for each in page.all if each.tag == "legend" and each.parent is switch]
    assert legend.words == "Theme"
    radios = [each for each in page.all if each.tag == "input" and each.attrs.get("name") == "theme"]
    assert [(radio.attrs["type"], radio.attrs["value"]) for radio in radios] == [
        ("radio", value) for value, _ in THEMES
    ]
    assert all(radio.parent is not None and radio.parent.parent is switch for radio in radios)
    assert [radio.parent.words for radio in radios if radio.parent] == [name for _, name in THEMES]  # their labels
    assert ["checked" in radio.attrs for radio in radios] == [True, False, False]
    (script,) = [each for each in page.all if each.tag == "script" and each.attrs.get("src", "").endswith("/theme.js")]
    assert script.in_head
    assert "defer" not in script.attrs
    assert "async" not in script.attrs


def test_switches(client: TestClient) -> None:
    """Check that "Scroll as one page" and "Press / to search" are switches, announced as on or off (#223).

    They're checkboxes with `role="switch"`, in a `label.switch`, which draws them as a track and knob.
    """
    for path, id_, name in [
        ("/x", "one-page", "Scroll as one page"),
        ("/_browl/search", "slash-shortcut", "Press / to search"),
    ]:
        page = Elements(client.get(path).text)
        switch = page.by_id(id_)
        assert (switch.tag, switch.attrs["type"], switch.attrs["role"]) == ("input", "checkbox", "switch")
        label = switch.parent
        assert label is not None
        assert (label.tag, label.words) == ("label", name)
        assert "switch" in (label.attrs.get("class") or "").split()  # drawn as a track and knob


def test_button_classes(data_dir: Path) -> None:
    """Check the buttons' styles on the search page and the admin pages (#222).

    Primary for a form's main action, danger for one that removes something, secondary for the rest.
    """
    with TestClient(make_app(**AUTH_ON), follow_redirects=False) as client:
        run(client, client.app)  # type: ignore[arg-type]
        client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, AUTH_ON["SEED_ADMINS"][0]))
        same_site = {"Sec-Fetch-Site": "same-origin"}
        assert client.post("/_browl/admin/admins", data={"email": "x@example.org"}, headers=same_site).is_redirect
        tokens = client.post("/_browl/admin/tokens", data={"label": "laptop"}, headers=same_site)
        assert tokens.status_code == 200
        pages = {
            "/_browl/search": client.get("/_browl/search").text,
            "/_browl/admin/upload": client.get("/_browl/admin/upload").text,
            "/_browl/admin/admins": client.get("/_browl/admin/admins").text,
            "/_browl/admin/tokens": tokens.text,
        }
    expected = {
        "/_browl/search": {
            "Search": "button primary",
            "Apply selected filters to all searches": "button",
            "Clear": "button",
        },
        "/_browl/admin/upload": {"Upload": "button primary"},
        "/_browl/admin/admins": {"Add": "button primary", "Remove": "button danger"},
        "/_browl/admin/tokens": {"Create": "button primary", "Revoke": "button danger"},
    }
    for path, buttons in expected.items():
        found = Elements(pages[path]).buttons()
        assert {text: found[text].attrs.get("class") for text in buttons} == buttons, path
    assert "hidden" in Elements(pages["/_browl/search"]).buttons()["Clear"].attrs  # until filters are saved


def test_ontology_without_page(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an ontology IRI with no ontology page gets its name, linking nowhere."""
    monkeypatch.setattr(browl.pages, "entities_with_iri", lambda connection, iri: [])
    client.app.state.derived.close()  # type: ignore[attr-defined]
    run(client, client.app, title="Unlinked")  # type: ignore[arg-type]
    page = frame(client)
    assert page.nav == [*SEARCH_LINKS, *TREE_LINKS, ADMIN_LINK, CREDIT]
    assert "Unlinked" in page.nav_text
    assert title(client).endswith(" · \u2068Unlinked\u2069")


@pytest.mark.parametrize("root", ["", "/site"])
def test_hash_iri_home(app: FastAPI, root: str) -> None:
    """Check that an untitled ontology is named by its IRI, and a hash IRI's home link has its fragment and root."""
    with TestClient(app, root_path=root) as client:
        run(client, app, ontology="http://example.org/vocab#onto", title=None)
        page = frame(client, f"{root}/example.org/x")
        assert page.nav[0] == (f"{root}/vocab#onto", "http://example.org/vocab#onto")


def test_long_name_cut(app: FastAPI) -> None:
    """Check that a long ontology name is cut short."""
    with TestClient(app) as client:
        run(client, app, title="x" * (MAX_NAME_CHARS + 1))
        assert frame(client).nav[0][1] == f"{'x' * (MAX_NAME_CHARS - 1)}…"
        assert title(client).endswith(f" · \u2068{'x' * (MAX_NAME_CHARS - 1)}…\u2069")


def test_new_generation_renamed(client: TestClient, app: FastAPI) -> None:
    """Check that the navigation bar shows the newly loaded ontology's name once a new load is ready."""
    assert frame(client).nav[0][1] == "The <Onto>"
    run(client, app, title="Second")
    assert frame(client).nav[0][1] == "Second"
    assert title(client).endswith(" · \u2068Second\u2069")


def test_under_root_path(app: FastAPI) -> None:
    """Check that the frame's links are within the app's root path."""
    with TestClient(app, root_path="/site") as client:
        run(client, app)
        page = frame(client, "/site/example.org/x")
        assert page.nav == [
            ("/site/onto", "The <Onto>"),
            *[(f"/site{link}", text) for link, text in [*SEARCH_LINKS, *TREE_LINKS, ADMIN_LINK]],
            CREDIT,
        ]


@pytest.mark.parametrize(
    "error", [NotCurrentError("rebuilding"), sqlite3.DatabaseError("database disk image is malformed")]
)
def test_unreadable_name(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """Check that, while the ontology's name can't be read, pages show just browl's name, and it's tried again later.

    A failure other than the database not being current is logged, and doesn't fail the page.
    """
    client.app.state.derived.close()  # type: ignore[attr-defined]  # drop the reads cached so far
    calls = []
    reader = client.app.state.derived  # type: ignore[attr-defined]
    real_read = reader.read

    async def failing_read(generation: int, function: object) -> object:
        calls.append(generation)
        raise error

    monkeypatch.setattr(reader, "read", failing_read)
    run(client, client.app, title="Second")  # type: ignore[arg-type]  # a new generation, so the name is read again
    with caplog.at_level(logging.ERROR, logger="browl.pages"):
        for path in ["/_browl/admin/upload", "/_browl/admin/status"]:
            response = client.get(path)
            assert response.status_code == 200
            assert Frame(response.text).nav == [*SEARCH_LINKS, *TREE_LINKS, ADMIN_LINK, CREDIT]
            assert " · browl</title>" in response.text
    assert len(calls) == 1  # the failure is kept until RETRY_AFTER_S has passed
    assert bool(caplog.records) is not isinstance(error, NotCurrentError)
    monkeypatch.setattr(reader, "read", real_read)
    later = monotonic() + browl.pages.RETRY_AFTER_S + 1
    monkeypatch.setattr(browl.pages, "monotonic", lambda: later)
    assert frame(client).nav[0][1] == "Second"


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        ("GET", "/onto", {}),
        ("HEAD", "/onto", {}),
        ("GET", "/no/such/page", {}),
        ("GET", "/_browl/admin/status", {}),
        ("GET", "/_browl/admin/status", {"HX-Request": "true"}),
        ("GET", "/_browl/hash?path=/x&fragment=y", {}),
    ],
)
def test_security_headers(client: TestClient, method: str, path: str, headers: dict[str, str]) -> None:
    """Check that browl's pages and fragments get the policy and the security headers."""
    response = client.request(method, path, headers=headers)
    assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value


@pytest.mark.parametrize("path", ["/_browl/admin/docs", "/_browl/static/browl.css", "/_browl/health"])
def test_exempt_from_policy(client: TestClient, path: str) -> None:
    """Check that Swagger UI (with its inline script) and non-pages get no policy, but do get the security headers."""
    response = client.get(path)
    assert "Content-Security-Policy" not in response.headers
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value


def test_htmx_served_locally(client: TestClient) -> None:
    """Check that htmx comes from the app's static files, and that pages load no script from elsewhere."""
    assert client.get("/_browl/static/htmx.min.js").status_code == 200
    page = client.get("/onto").text
    assert '<script src="/_browl/static/htmx.min.js"' in page
    assert not re.search(r"<script[^>]*src=\"(https?:)?//", page)


def test_favicon(client: TestClient) -> None:
    """Check that pages name the logo as their icon, and that the app serves it as SVG."""
    page = client.get("/onto").text
    assert '<link rel="icon" type="image/svg+xml" href="/_browl/static/browl-logo.svg">' in page
    response = client.get("/_browl/static/browl-logo.svg")
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("image/svg+xml")


WORDMARK_THEMES = ("light", "dark")
"""The wordmark's variants, one for each theme (`static/browl-wordmark-*.svg`)."""
SVG = "{http://www.w3.org/2000/svg}"


def test_credit(client: TestClient) -> None:
    """Check that the bar credits browl with its wordmark, a variant for each theme, linking to the project.

    Both variants are named "browl"; the stylesheet shows one. The app serves them as SVG.
    """
    page = Elements(client.get("/onto").text)
    (link,) = [each for each in page.all if each.attrs.get("class") == "hosted-with"]
    assert (link.tag, link.attrs["href"], link.words) == ("a", PROJECT_URL, "hosted with")
    images = [each for each in page.all if each.parent is link]
    assert [(each.tag, each.attrs["class"], each.attrs["src"], each.attrs["alt"]) for each in images] == [
        ("img", f"wordmark-{theme}", f"/_browl/static/browl-wordmark-{theme}.svg", "browl") for theme in WORDMARK_THEMES
    ]
    assert not [each for each in images if "loading" in each.attrs]  # both fetched, so switching needs no wait
    for theme in WORDMARK_THEMES:
        response = client.get(f"/_browl/static/browl-wordmark-{theme}.svg")
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("image/svg+xml")


def wordmark(name: str) -> ElementTree.Element:
    """Return a wordmark's SVG, parsed: `static/browl-wordmark{name}.svg`."""
    return ElementTree.parse(STATIC_DIR / f"browl-wordmark{name}.svg").getroot()


def custom_properties(rules: list[tinycss2.ast.Node]) -> dict[str, str]:
    """Return the custom properties set by the `:root` rules among some rules, later ones winning, by name."""
    found: dict[str, str] = {}
    for rule in rules:
        if isinstance(rule, tinycss2.ast.QualifiedRule) and tinycss2.serialize(rule.prelude).strip() == ":root":
            found |= {
                each.name: tinycss2.serialize(each.value).strip()
                for each in tinycss2.parse_blocks_contents(rule.content, skip_comments=True, skip_whitespace=True)
                if isinstance(each, tinycss2.ast.Declaration)
            }
    return found


def wordmark_colors(svg: ElementTree.Element, dark: bool = False) -> dict[str, str]:
    """Return the custom properties a wordmark's `<style>` sets: for the browser's light setting, or its dark one."""
    (style,) = svg.iter(f"{SVG}style")
    rules = tinycss2.parse_stylesheet(style.text or "", skip_comments=True, skip_whitespace=True)
    found = custom_properties(rules)
    for rule in rules:
        if isinstance(rule, tinycss2.ast.AtRule) and rule.lower_at_keyword == "media" and rule.content is not None:
            assert tinycss2.serialize(rule.prelude).strip() == "(prefers-color-scheme: dark)"
            if dark:
                found |= custom_properties(tinycss2.parse_blocks_contents(rule.content, skip_whitespace=True))
    return found


def shapes(svg: ElementTree.Element) -> list[tuple[str, dict[str, str]]]:
    """Return a wordmark's elements other than its title, style and gradients, in order, as (tag, attributes)."""
    skipped = {id(each) for tag in ("title", "style", "defs") for top in svg.iter(f"{SVG}{tag}") for each in top.iter()}
    return [(each.tag, each.attrib) for each in svg.iter() if id(each) not in skipped]


def gradients(svg: ElementTree.Element) -> dict[str, str]:
    """Return a wordmark's gradients, by id, each as its XML."""
    (defs,) = svg.iter(f"{SVG}defs")
    return {each.attrib["id"]: ElementTree.tostring(each, encoding="unicode").strip() for each in defs}


@pytest.mark.parametrize("dark", [False, True], ids=WORDMARK_THEMES)
def test_wordmark_variants(dark: bool) -> None:
    """Check that the bar's wordmark variants are the wordmark, in its light or dark colors, fixed (#275).

    The same shapes, the colors the wordmark gives for the browser's setting, and its gradients, those they use.
    """
    full, variant = wordmark(""), wordmark(f"-{WORDMARK_THEMES[dark]}")
    assert shapes(variant) == shapes(full)
    colors = wordmark_colors(variant)
    assert colors == wordmark_colors(full, dark)
    assert wordmark_colors(variant, dark=not dark) == colors  # fixed: no media query
    values = [*colors.values(), *(value for _, attributes in shapes(variant) for value in attributes.values())]
    used = {value.removeprefix("url(#").removesuffix(")") for value in values if value.startswith("url(#")}
    assert gradients(variant) == {name: xml for name, xml in gradients(full).items() if name in used}


def stylesheet() -> list[tinycss2.ast.Node]:
    """Return the stylesheet's top-level rules, parsed, without comments and whitespace."""
    css = (STATIC_DIR / "browl.css").read_text()
    return tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True)


def rule_declarations(selector: str) -> dict[str, list[tinycss2.ast.Node]]:
    """Return the declarations of the top-level rule with a selector, as name to value tokens, without whitespace."""
    (rule,) = [
        rule
        for rule in stylesheet()
        if isinstance(rule, tinycss2.ast.QualifiedRule) and tinycss2.serialize(rule.prelude).strip() == selector
    ]
    return {
        each.name: [token for token in each.value if not isinstance(token, tinycss2.ast.WhitespaceToken)]
        for each in tinycss2.parse_blocks_contents(rule.content, skip_comments=True, skip_whitespace=True)
        if isinstance(each, tinycss2.ast.Declaration)
    }


def arguments(function: tinycss2.ast.FunctionBlock) -> list[list[tinycss2.ast.Node]]:
    """Return a CSS function's comma-separated arguments, each as its tokens without whitespace."""
    parts: list[list[tinycss2.ast.Node]] = [[]]
    for token in function.arguments:
        if isinstance(token, tinycss2.ast.LiteralToken) and token.value == ",":
            parts.append([])
        elif not isinstance(token, (tinycss2.ast.WhitespaceToken, tinycss2.ast.Comment)):
            parts[-1].append(token)
    return parts


def palettes() -> list[dict[str, str]]:
    """Return the stylesheet's light and dark palettes: the `:root` block's colors, each `light-dark(light, dark)`."""
    light: dict[str, str] = {}
    dark: dict[str, str] = {}
    for name, value in raw_declarations(stylesheet(), ":root").items():
        match value:
            case [tinycss2.ast.FunctionBlock(lower_name="light-dark") as function]:
                match arguments(function):
                    case [[tinycss2.ast.HashToken() as first], [tinycss2.ast.HashToken() as second]]:
                        light[name.removeprefix("--")] = f"#{first.value}"
                        dark[name.removeprefix("--")] = f"#{second.value}"
    return [light, dark]


def mix(first: str, percent: float, second: str) -> str:
    """Return `color-mix(in srgb, first percent%, second)` of two opaque `#rrggbb` colors, as `#rrggbb`."""
    channels = (
        round(int(first[i : i + 2], 16) * percent / 100 + int(second[i : i + 2], 16) * (1 - percent / 100))
        for i in (1, 3, 5)
    )
    return "#" + "".join(f"{channel:02x}" for channel in channels)


def background(selector: str, palette: dict[str, str]) -> str:
    """Return a rule's background color, from the palette or `color-mix(in srgb, …)` of two, as `#rrggbb`.

    The color is the background's last layer, after any images such as gradients.
    """

    def color(tokens: list[tinycss2.ast.Node]) -> str:
        match tokens:
            case [tinycss2.ast.FunctionBlock(lower_name="var") as function]:
                match arguments(function):
                    case [[tinycss2.ast.IdentToken(value=name)]]:
                        return palette[name.removeprefix("--")]
        raise AssertionError(f"not a palette color: {tinycss2.serialize(tokens)}")

    tokens = rule_declarations(selector)["background"]
    commas = [
        i for i, token in enumerate(tokens) if isinstance(token, tinycss2.ast.LiteralToken) and token.value == ","
    ]
    match tokens[commas[-1] + 1 :] if commas else tokens:
        case [tinycss2.ast.FunctionBlock(lower_name="color-mix") as function]:
            match arguments(function):
                case [
                    [tinycss2.ast.IdentToken(lower_value="in"), tinycss2.ast.IdentToken(lower_value="srgb")],
                    [*first, tinycss2.ast.PercentageToken(value=percent)],
                    second,
                ]:
                    return mix(color(first), percent, color(second))
        case tokens:
            return color(tokens)
    raise AssertionError(f"{selector}: not a color-mix in sRGB")


def contrast(foreground: str, background: str) -> float:
    """Return the WCAG contrast ratio of two `#rrggbb` colors."""

    def luminance(color: str) -> float:
        channels = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    high, low = sorted([luminance(foreground), luminance(background)], reverse=True)
    return (high + 0.05) / (low + 0.05)


def raw_declarations(rules: list[tinycss2.ast.Node], selector: str) -> dict[str, list[tinycss2.ast.Node]]:
    """Return the declarations of the rule with a selector among some rules, as name to value tokens."""
    (rule,) = [
        each
        for each in rules
        if isinstance(each, tinycss2.ast.QualifiedRule)
        and " ".join(tinycss2.serialize(each.prelude).split()) == selector
    ]
    return {
        each.name: each.value
        for each in tinycss2.parse_blocks_contents(rule.content, skip_comments=True, skip_whitespace=True)
        if isinstance(each, tinycss2.ast.Declaration)
    }


def declarations_of(rules: list[tinycss2.ast.Node], selector: str) -> dict[str, str]:
    """Return the declarations of the rule with a selector among some rules, as name to value, whitespace collapsed."""
    return {
        name: " ".join(tinycss2.serialize(value).split()) for name, value in raw_declarations(rules, selector).items()
    }


def light_side(tokens: list[tinycss2.ast.Node]) -> tuple[str, bool]:
    """Return a value with each `light-dark(light, dark)` in it replaced by its light side, and whether it had one."""
    parts, found = [], False
    for token in tokens:
        if isinstance(token, tinycss2.ast.FunctionBlock) and token.lower_name == "light-dark":
            parts.append(tinycss2.serialize(arguments(token)[0]))
            found = True
        elif isinstance(token, tinycss2.ast.FunctionBlock):
            inner, inner_found = light_side(token.arguments)
            parts.append(f"{token.name}({inner})")
            found = found or inner_found
        else:
            parts.append(tinycss2.serialize([token]))
    return " ".join("".join(parts).split()), found


def test_fallback_palette() -> None:
    """Check that without `light-dark()` the stylesheet gives the light palette, and hides the theme switch (#275).

    The fallback's colors are those of `:root`'s `light-dark()`s on their light side, so the two can't drift.
    """
    (fallback,) = [
        each
        for each in stylesheet()
        if isinstance(each, tinycss2.ast.AtRule)
        and each.lower_at_keyword == "supports"
        and " ".join(tinycss2.serialize(each.prelude).split()) == "not (color: light-dark(#000, #fff))"
    ]
    rules = tinycss2.parse_blocks_contents(fallback.content, skip_comments=True, skip_whitespace=True)
    light = {}
    for name, value in raw_declarations(stylesheet(), ":root").items():
        light_value, varies = light_side(value)
        if varies:
            light[name] = light_value
    assert declarations_of(rules, ":root") == light
    assert declarations_of(rules, ":root, :root[data-theme]") == {"color-scheme": "light"}
    assert declarations_of(rules, "#theme-switch") == {"display": "none"}


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize("text", ["fg", "muted", "accent", "danger", "axiom-keyword", "constructor"])
@pytest.mark.parametrize("background", ["bg", "surface", "bar-bg"])
def test_contrast(theme: int, text: str, background: str) -> None:
    """Check that each text color meets WCAG AA (4.5:1) on each background, in both themes (U-29).

    The backgrounds are the page, a card's surface and the navigation bar.
    """
    palette = palettes()[theme]
    assert contrast(palette[text], palette[background]) >= 4.5


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize(
    ("text", "selector"),
    [
        ("accent", ".button.primary"),
        ("accent", ".button.primary:hover"),
        ("accent", ".button.primary:active"),
        ("danger", ".button.danger:hover"),
        ("danger", ".button.danger:active"),
        ("fg", ".button:active"),
    ],
    ids=["primary", "primary-hover", "primary-active", "danger-hover", "danger-active", "active"],
)
def test_button_contrast(theme: int, text: str, selector: str) -> None:
    """Check that buttons' text meets WCAG AA (4.5:1) on their tints, at rest, hovered and pressed, both themes (#222).

    A primary button's text, the accent, is on a tint of it; a danger button's, hovered or pressed, on a tint of the
    danger color. The tints are mixed in sRGB, as the stylesheet's `color-mix`.

    A secondary or danger button's text at rest is on `--surface`, which `test_contrast` checks.
    """
    palette = palettes()[theme]
    assert contrast(palette[text], background(selector, palette)) >= 4.5


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize("against", ["bg", "surface"])
def test_switch_track_contrast(theme: int, against: str) -> None:
    """Check that a switch's track, off, is 3:1 or more against the page, a card and its knob (WCAG 1.4.11; #223).

    The knob is `--surface`. On, the track is the accent, which `test_contrast` checks on both.
    """
    palette = palettes()[theme]
    assert contrast(background(".switch input", palette), palette[against]) >= 3


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize("text", ["fg", "muted", "accent"])
def test_annotation_contrast(theme: int, text: str) -> None:
    """Check that each text color in an axiom annotation's box meets WCAG AA (4.5:1) on its tint, in both themes."""
    palette = palettes()[theme]
    assert contrast(palette[text], palette["annotation-bg"]) >= 4.5


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize("background", ["bg", "surface"])
def test_annotation_border(theme: int, background: str) -> None:
    """Check that an axiom annotation's border is 3:1 or more against the page and a card (WCAG 1.4.11), both themes."""
    palette = palettes()[theme]
    assert contrast(palette["annotation-border"], palette[background]) >= 3


def declarations() -> list[tuple[str, str]]:
    """Return the stylesheet's declarations as `(property, value)`, outside comments and the `:root` blocks."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC_DIR / "browl.css").read_text(), flags=re.DOTALL)
    css = re.sub(r":root \{[^}]*\}", "", css)
    return [(name, value.strip()) for name, value in re.findall(r"([\w-]+)\s*:\s*([^;{}]+);", css)]


def on_scale(value: str) -> bool:
    """Return whether each part of a spacing value is 0, a custom property, `calc` of them, or em beside text."""
    parts = re.findall(r"calc\((?:[^()]|\([^()]*\))*\)|\S+", value)
    for part in parts:
        if part.startswith("calc("):
            part = re.sub(r"var\(--[\w-]+\)", "", part.removeprefix("calc(").removesuffix(")"))
            if not re.fullmatch(r"[\d.\s*/+-]*", part):
                return False
        elif not re.fullmatch(r"0|var\(--[\w-]+\)|[\d.]+em", part):
            return False
    return True


def test_font_sizes_use_tokens() -> None:
    """Check that every font size is a type token, or on the short list of exceptions (DESIGN.md §2.9, Type)."""
    sizes = {value for name, value in declarations() if name == "font-size"}
    assert {each for each in sizes if not re.fullmatch(r"var\(--text-\w+\)", each)} <= TOKEN_FONT_SIZES


def test_spacing_uses_tokens() -> None:
    """Check that every gap, padding and radius is on the spacing scale, or a named exception (DESIGN.md §2.9)."""
    values = {(name, value) for name, value in declarations() if SPACING.fullmatch(name)}
    off = {(name, value) for name, value in values if not on_scale(value)}
    assert {value for name, value in off if "radius" in name} <= TOKEN_RADII
    assert {(name, value) for name, value in off if "radius" not in name} <= TOKEN_SPACING

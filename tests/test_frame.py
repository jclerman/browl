"""Tests for the page frame (P-14a, DESIGN.md §2.9): the navigation bar, stylesheet and security headers."""

import html.parser
import logging
import os
import re
import shutil
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from time import monotonic
from xml.etree import ElementTree

import pytest
import tinycss2
import tinycss2.ast
from fastapi import FastAPI

import browl.pages
import browl.static
from browl.auth import SESSION_COOKIE
from browl.derived import NotCurrentError
from browl.enums import EntityType, JobStage, Reasoner
from browl.pages import CONTENT_SECURITY_POLICY, MAX_NAME_CHARS, PROJECT_URL, SECURITY_HEADERS, TREES, templates
from browl.static import IMMUTABLE, REVALIDATE, STATIC_DIR, VERSION_CHARS, VERSION_PARAM, file_version
from tests.helpers import (
    AUTH_ON,
    LOADED_AT,
    SEED_ADMIN,
    STATIC_PREFIX,
    THEME_NAMES,
    Elements,
    TestClient,
    all_declarations,
    arguments,
    contents,
    css_text,
    derived_stage,
    endless,
    make_app,
    rule_declarations,
    session_cookie,
    significant,
    static_href,
    stylesheet,
    until_sync,
)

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
API_LINK = ("/_browl/api-access", "API")
"""The menu's link after the ontology's, for everyone."""
ADMIN_LINK = ("/_browl/admin/upload", "Admin")
"""The menu's last link for an admin; the tests' app has authentication off, so everyone is one."""
ADVANCED = ("/_browl/search?sub_property_values=true", "Advanced search")
SEARCH_LINKS = [("/_browl/search", "Filtered"), ADVANCED]
"""The links beside the search box: "Filtered", hidden until the script shows it, then "Advanced search"."""
SIGN_IN = ("/_browl/admin/sign-in", "Sign in")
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
    app.state.jobs.register(JobStage.PRE_CACHING, derived_stage(entities, ontology, title=title))
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)


def title(client: TestClient, path: str = "/example.org/x") -> str:
    """Return the `<title>` of the page at a path, with entities decoded."""
    (element,) = Elements(client.get(path).text).tagged("title")
    return element.text


def frame(client: TestClient, path: str = "/example.org/x") -> Frame:
    """Return the frame of the page at a path."""
    return Frame(client.get(path).text)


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
        "/_browl/api-access",
        "/_browl/mcp-tools",
    ],
)
def test_frame_on_every_page(client: TestClient, path: str) -> None:
    """Check that every kind of page has the navigation bar and its links, admin last, and no in-page links or footer.

    An in-page link (`#…`) would be looked up as an entity by the hash-IRI script on a path hash entities share.
    """
    page = frame(client, path)
    assert page.nav == [("/onto", "The <Onto>"), *SEARCH_LINKS, *TREE_LINKS, API_LINK, ADMIN_LINK, CREDIT]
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
    return Elements(page).by_id("site-search").attrs.get("data-load")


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
    """Check that "not available" and "loading", the current ontology taken down, have the frame and policy.

    Neither has the ontology's name.
    """
    with TestClient(app) as client:
        if loaded:
            run(client, app)
            app.state.jobs.register(JobStage.LOADING, endless())
            client.call(app.state.jobs.start, Reasoner.NONE, True)
            until_sync(lambda: app.state.jobs.state.stage is JobStage.LOADING, "the ontology to be taken down")
        response = client.get("/onto")
        assert response.status_code == 503
        assert ("Retry-After" in response.headers) is loaded
        assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
        page = Frame(response.text)
        assert page.nav[-len(TREE_LINKS) - 5 :] == [*SEARCH_LINKS, *TREE_LINKS, API_LINK, ADMIN_LINK, CREDIT]
        assert "The <Onto>" not in page.nav_text


@pytest.mark.parametrize("auth_disabled", [True, False])
def test_admin_link(auth_disabled: bool) -> None:
    """Check that with `AUTH_DISABLED` the bar has the admin link and no sign-in; else, signed out, the reverse.

    `tests/test_auth.py` checks the bar of a signed-in user.
    """
    app = make_app(settings={} if auth_disabled else AUTH_ON)
    with TestClient(app) as client:
        run(client, app)
        nav = frame(client).nav
        assert API_LINK in nav
        assert (ADMIN_LINK in nav) is auth_disabled
        assert (SIGN_IN in nav) is not auth_disabled


def test_no_ontology_iri(app: FastAPI) -> None:
    """Check that an ontology with neither IRI nor title gets no name in the bar."""
    with TestClient(app) as client:
        run(client, app, ontology=None, title=None)
        page = frame(client)
        assert page.nav == [*SEARCH_LINKS, *TREE_LINKS, API_LINK, ADMIN_LINK, CREDIT]
        labels = [*" ".join(tree.label for tree in TREES).split(), "Individuals"]
        # The "/" is the search box's shortcut hint, then "Filtered", hidden until JS shows it.
        search = ["Search", "the", "ontology", "/", "Filtered", "Advanced", "search"]
        # The theme switch's legend and its radios' names, hidden by the stylesheet until JS marks the page.
        themes = ["Theme", "Automatic", "theme", "(the", "browser's", "setting)", "Light", "theme", "Dark", "theme"]
        words = [*search, "Browse", *labels, "API", "Admin", *themes, "hosted", "with"]
        assert page.nav_text.split() == words


@pytest.mark.parametrize("path", ["/onto", "/x", "/_browl/search", "/_browl/admin/upload"])
def test_theme_switch_markup(client: TestClient, path: str) -> None:
    """Check the bar's theme switch (#274): its markup, and its script, which applies a theme before the page is drawn.

    A group with a legend, of named radios, "auto" checked; the stylesheet shows it once the script marks the page.
    The script is in `<head>`, not deferred.
    """
    page = Elements(client.get(path).text)
    switch = page.by_id("theme-switch")
    assert switch.tag == "fieldset"
    (legend,) = [each for each in page.all if each.tag == "legend" and each.parent is switch]
    assert legend.words == "Theme"
    radios = [each for each in page.all if each.tag == "input" and each.attrs.get("name") == "theme"]
    assert [(radio.attrs["type"], radio.attrs["value"]) for radio in radios] == [
        ("radio", value) for value in THEME_NAMES
    ]
    assert all(radio.parent is not None and radio.parent.parent is switch for radio in radios)
    assert [radio.parent.words for radio in radios if radio.parent] == list(THEME_NAMES.values())  # their labels
    assert ["checked" in radio.attrs for radio in radios] == [True, False, False]
    (script,) = [each for each in page.all if each.tag == "script" and each.attrs.get("src") == static_href("theme.js")]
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
    with TestClient(make_app(settings=AUTH_ON), follow_redirects=False) as client:
        run(client, client.app)
        client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, SEED_ADMIN))
        same_site = {"Sec-Fetch-Site": "same-origin"}
        assert client.post("/_browl/admin/users", data={"email": "x@example.org"}, headers=same_site).is_redirect
        tokens = client.post("/_browl/admin/tokens", data={"label": "laptop", "choice": "read-only"}, headers=same_site)
        assert tokens.status_code == 200
        pages = {
            "/_browl/search": client.get("/_browl/search").text,
            "/_browl/admin/upload": client.get("/_browl/admin/upload").text,
            "/_browl/admin/users": client.get("/_browl/admin/users").text,
            "/_browl/admin/tokens": tokens.text,
        }
    expected = {
        "/_browl/search": {
            "Search": "button primary",
            "Apply selected filters to all searches": "button",
            "Clear": "button",
        },
        "/_browl/admin/upload": {"Upload": "button primary"},
        "/_browl/admin/users": {"Add": "button primary", "Remove": "button danger"},
        "/_browl/admin/tokens": {"Create": "button primary", "Revoke": "button danger"},
    }
    for path, buttons in expected.items():
        found = Elements(pages[path]).buttons()
        assert {text: found[text].attrs.get("class") for text in buttons} == buttons, path


def test_ontology_without_page(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an ontology IRI with no ontology page gets its name, linking nowhere."""
    monkeypatch.setattr(browl.pages, "entities_with_iri", lambda connection, iri: [])
    client.app.state.derived.close()
    run(client, client.app, title="Unlinked")
    page = frame(client)
    assert page.nav == [*SEARCH_LINKS, *TREE_LINKS, API_LINK, ADMIN_LINK, CREDIT]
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
    """Check that a long ontology name is cut short, in the bar, its tooltip, which gives no more, and the title."""
    cut = f"{'x' * (MAX_NAME_CHARS - 1)}…"
    with TestClient(app) as client:
        run(client, app, title="x" * (MAX_NAME_CHARS + 1))
        assert frame(client).nav[0][1] == cut
        [name] = Elements(client.get("/example.org/x").text).tagged("span", class_="site-name")
        assert name.attrs["title"] == f"\u2068{cut}\u2069"
        assert title(client).endswith(f" · \u2068{cut}\u2069")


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
            *[(f"/site{link}", text) for link, text in [*SEARCH_LINKS, *TREE_LINKS, API_LINK, ADMIN_LINK]],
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
    client.app.state.derived.close()  # drop the reads cached so far
    calls = []
    reader = client.app.state.derived
    real_read = reader.read

    async def failing_read(generation: int, function: object) -> object:
        calls.append(generation)
        raise error

    monkeypatch.setattr(reader, "read", failing_read)
    run(client, client.app, title="Second")  # a new generation, so the name is read again
    with caplog.at_level(logging.ERROR, logger="browl.pages"):
        for path in ["/_browl/admin/upload", "/_browl/admin/status"]:
            response = client.get(path)
            assert response.status_code == 200
            assert Frame(response.text).nav == [*SEARCH_LINKS, *TREE_LINKS, API_LINK, ADMIN_LINK, CREDIT]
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
    assert f'<script src="{static_href("htmx.min.js")}"' in page
    assert not re.search(r"<script[^>]*src=\"(https?:)?//", page)


def test_favicon(client: TestClient) -> None:
    """Check that pages name the logo as their icon, and that the app serves it as SVG."""
    page = client.get("/onto").text
    assert f'<link rel="icon" type="image/svg+xml" href="{static_href("browl-logo.svg")}">' in page
    response = client.get("/_browl/static/browl-logo.svg")
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("image/svg+xml")


def static_name(link: str) -> str:
    """Return the name of the static file a versioned link names."""
    return link.removeprefix(STATIC_PREFIX).partition("?")[0]


def static_links(page: str) -> list[str]:
    """Return a page's links to static files."""
    return [
        value
        for element in Elements(page).all
        for name, value in element.attrs.items()
        if name in {"href", "src"} and value is not None and STATIC_PREFIX in value
    ]


def test_static_links_versioned(data_dir: Path) -> None:
    """Check that every static file the site's pages and the admin pages link has its versioned URL (#192).

    The "not available" and "loading" pages included.
    """
    with TestClient(make_app()) as client:
        not_available = client.get("/onto")
        loading = threading.Event()

        client.app.state.jobs.register(JobStage.LOADING, endless(loading))
        client.call(client.app.state.jobs.start)
        assert loading.wait(timeout=5)
        loading_page = client.get("/onto")
    assert [not_available.status_code, loading_page.status_code] == [503, 503]
    assert "<h1>Loading the ontology</h1>" in loading_page.text
    paths = [
        "/onto",
        "/_browl/search",
        "/_browl/api-access",
        "/_browl/mcp-tools",
        "/_browl/admin/upload",
        "/_browl/admin/status",
        "/_browl/admin/users",
        "/_browl/admin/tokens",
        "/_browl/admin/docs",
    ]
    with TestClient(make_app(settings=AUTH_ON)) as client:
        run(client, client.app)
        client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, SEED_ADMIN))
        responses = [client.get(path) for path in paths]
    assert [response.status_code for response in responses] == [200] * len(paths)
    links = [link for page in [not_available, loading_page, *responses] for link in static_links(page.text)]
    names = [static_name(link) for link in links]
    assert links == [static_href(name) for name in names]
    assert {"browl.css", "htmx.min.js", "job-status.js", "upload.js", "confirm.js", "browl-logo.svg"} <= set(names)
    assert static_href("job-status.js") in static_links(loading_page.text)


def test_static_version_follows_content(tmp_path: Path) -> None:
    """Check that a file's version changes with its content, even at the same size, and is the same for the same."""
    file = tmp_path / "browl.css"
    file.write_text("a { color: red; }")
    os.utime(file, ns=(1, 1))
    first = file_version(file)
    file.write_text("a { color: tan; }")  # the same size
    os.utime(file, ns=(2, 2))
    second = file_version(file)
    other = tmp_path / "other.css"
    other.write_text("a { color: red; }")
    assert len(first) == VERSION_CHARS and first != second
    assert file_version(other) == first


@pytest.fixture
def static_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a copy of the static files, which the app serves and pages link."""
    static = tmp_path / "static"
    shutil.copytree(STATIC_DIR, static)
    monkeypatch.setattr(browl.static, "STATIC_DIR", static)
    return static


def test_static_url_follows_deploy(static_dir: Path) -> None:
    """Check that pages link a changed static file by a new URL, which the browser may keep for good.

    The old URL still serves the file, but revalidated, as it names other content (#192).
    """
    with TestClient(make_app()) as client:
        run(client, client.app)

        def stylesheet_url() -> str:
            (link,) = [each for each in Elements(client.get("/onto").text).all if each.attrs.get("rel") == "stylesheet"]
            return link.attrs["href"] or ""

        old = stylesheet_url()
        (static_dir / "browl.css").write_text("body { color: red; }")
        new = stylesheet_url()
        assert old != new and new.startswith(f"{STATIC_PREFIX}browl.css?{VERSION_PARAM}=")
        assert client.get(new).headers["Cache-Control"] == IMMUTABLE
        response = client.get(old)
        assert (response.text, response.headers["Cache-Control"]) == ("body { color: red; }", REVALIDATE)


def test_static_etag_follows_content(static_dir: Path) -> None:
    """Check that a static file's `ETag` is its version, so a deploy that keeps its size and time revalidates it."""
    file = static_dir / "browl.css"
    file.write_text("a { color: red; }")
    os.utime(file, ns=(1, 1))
    with TestClient(make_app()) as client:
        old = client.get(f"{STATIC_PREFIX}browl.css").headers["ETag"]
    assert old == f'"{file_version(file)}"'
    file.write_text("a { color: tan; }")
    os.utime(file, ns=(1, 1))
    browl.static._digest.cache_clear()  # as in a new process
    with TestClient(make_app()) as client:
        response = client.get(f"{STATIC_PREFIX}browl.css", headers={"If-None-Match": old})
    assert (response.status_code, response.text) == (200, "a { color: tan; }")


def test_static_hashed_at_startup(static_dir: Path) -> None:
    """Check that the static files are hashed when the app is made, so pages and responses don't hash them."""
    browl.static._digest.cache_clear()
    app = make_app()
    hashed = browl.static._digest.cache_info().misses
    with TestClient(app) as client:
        run(client, app)
        links = static_links(client.get("/onto").text)
        assert all(client.get(link).status_code == 200 for link in links)
    assert links and browl.static._digest.cache_info().misses == hashed


@pytest.mark.parametrize(
    ("path", "error"), [("../pages.py", ValueError), ("/etc/hosts", ValueError), ("missing.css", FileNotFoundError)]
)
def test_static_url_refuses(path: str, error: type[Exception]) -> None:
    """Check that a template can't link a file outside the static files, nor a missing one."""
    with pytest.raises(error, match="static file"):
        templates.env.from_string("{{ static_url(path) }}").render(path=path)


@pytest.mark.parametrize(
    ("query", "current", "cache_control"),
    [
        ("", False, REVALIDATE),
        ("?v=", True, IMMUTABLE),
        ("?v=0123456789ab", False, REVALIDATE),
        ("?v=", False, REVALIDATE),
        ("?v=0123456789ab&v=", True, IMMUTABLE),  # the last wins
    ],
)
def test_static_cache_control(client: TestClient, query: str, current: bool, cache_control: str) -> None:
    """Check that a static file asked for by its current version may be kept for good, and otherwise is revalidated.

    A 304 Not Modified, matched by the version as `ETag`, and a HEAD say the same; a missing file gets no
    `Cache-Control`.
    """
    version = file_version(STATIC_DIR / "browl.css")
    url = f"{STATIC_PREFIX}browl.css{query}{version if current else ''}"
    response = client.get(url)
    assert (response.status_code, response.headers["Cache-Control"]) == (200, cache_control)
    assert response.headers["ETag"] == f'"{version}"'
    unchanged = client.get(url, headers={"If-None-Match": response.headers["ETag"]})
    assert (unchanged.status_code, unchanged.headers["Cache-Control"]) == (304, cache_control)
    head = client.head(url)
    assert (head.status_code, head.headers["Cache-Control"]) == (200, cache_control)
    missing = client.get(f"{STATIC_PREFIX}missing.css{query}")
    assert missing.status_code == 404 and "Cache-Control" not in missing.headers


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
        ("img", f"wordmark-{theme}", static_href(f"browl-wordmark-{theme}.svg"), "browl") for theme in WORDMARK_THEMES
    ]
    assert not [each for each in images if "loading" in each.attrs]  # both fetched, so switching needs no wait
    for theme in WORDMARK_THEMES:
        response = client.get(f"/_browl/static/browl-wordmark-{theme}.svg")
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("image/svg+xml")


def wordmark(name: str) -> ElementTree.Element:
    """Return a wordmark's SVG, parsed: `static/browl-wordmark{name}.svg`."""
    return ElementTree.parse(STATIC_DIR / f"browl-wordmark{name}.svg").getroot()


def custom_properties(rules: Sequence[tinycss2.ast.Node]) -> dict[str, str]:
    """Return the custom properties set by the `:root` rule among some rules, by name."""
    return {name: css_text(value) for name, value in rule_declarations(":root", rules).items()}


def wordmark_colors(svg: ElementTree.Element, dark: bool = False) -> dict[str, str]:
    """Return the custom properties a wordmark's `<style>` sets: for the browser's light setting, or its dark one."""
    (style,) = svg.iter(f"{SVG}style")
    rules = stylesheet(style.text or "")
    found = custom_properties(rules)
    for rule in rules:
        if isinstance(rule, tinycss2.ast.AtRule) and rule.lower_at_keyword == "media":
            assert css_text(rule.prelude) == "(prefers-color-scheme: dark)"
            if dark:
                found |= custom_properties(contents(rule))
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


def palettes() -> list[dict[str, str]]:
    """Return the stylesheet's light and dark palettes: the `:root` block's colors, each `light-dark(light, dark)`."""
    light: dict[str, str] = {}
    dark: dict[str, str] = {}
    for name, value in rule_declarations(":root").items():
        match significant(value):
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

    tokens = significant(rule_declarations(selector)["background"])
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
        and css_text(each.prelude) == "not (color: light-dark(#000, #fff))"
    ]
    rules = contents(fallback)
    light = {}
    for name, value in rule_declarations(":root").items():
        light_value, varies = light_side(value)
        if varies:
            light[name] = light_value
    assert custom_properties(rules) == light
    assert css_declarations(":root, :root[data-theme]", rules) == {"color-scheme": "light"}
    assert css_declarations("#theme-switch", rules) == {"display": "none"}


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize("text", ["fg", "muted", "accent", "danger", "axiom-keyword", "constructor", "help"])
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


def css_declarations(selector: str, rules: Sequence[tinycss2.ast.Node]) -> dict[str, str]:
    """Return the declarations of the rule with a selector among some rules, as name to value, whitespace collapsed."""
    return {name: css_text(value) for name, value in rule_declarations(selector, rules).items()}


def declarations() -> list[tuple[str, list[tinycss2.ast.Node]]]:
    """Return the stylesheet's declarations, in every rule, as `(property, value tokens without whitespace)`."""
    return [(each.lower_name, significant(each.value)) for each in all_declarations(stylesheet())]


def is_var(token: tinycss2.ast.Node, prefix: str = "--") -> bool:
    """Return whether a token is `var()` of a custom property whose name starts with a prefix."""
    match token:
        case tinycss2.ast.FunctionBlock(lower_name="var") as function:
            match arguments(function):
                case [[tinycss2.ast.IdentToken(value=name)]]:
                    return name.startswith(prefix)
    return False


def on_scale(value: list[tinycss2.ast.Node]) -> bool:
    """Return whether each part of a spacing value is 0, a custom property, `calc` of them, or em beside text."""

    def in_calc(tokens: list[tinycss2.ast.Node]) -> bool:
        return all(
            is_var(token)
            or (isinstance(token, tinycss2.ast.NumberToken))
            or (isinstance(token, tinycss2.ast.LiteralToken) and token.value in "*/+-")
            or (isinstance(token, tinycss2.ast.ParenthesesBlock) and in_calc(significant(token.content)))
            for token in tokens
        )

    return all(
        is_var(part)
        or (isinstance(part, tinycss2.ast.NumberToken) and part.value == 0)
        or (isinstance(part, tinycss2.ast.DimensionToken) and part.lower_unit == "em")
        or (
            isinstance(part, tinycss2.ast.FunctionBlock)
            and part.lower_name == "calc"
            and in_calc(significant(part.arguments))
        )
        for part in value
    )


def test_font_sizes_use_tokens() -> None:
    """Check that every font size is a type token, or on the short list of exceptions (DESIGN.md §2.9, Type)."""
    sizes = [value for name, value in declarations() if name == "font-size"]
    assert {css_text(each) for each in sizes if not (len(each) == 1 and is_var(each[0], "--text-"))} <= TOKEN_FONT_SIZES


def test_spacing_uses_tokens() -> None:
    """Check that every gap, padding and radius is on the spacing scale, or a named exception (DESIGN.md §2.9)."""
    off = {(name, css_text(value)) for name, value in declarations() if SPACING.fullmatch(name) and not on_scale(value)}
    assert {value for name, value in off if "radius" in name} <= TOKEN_RADII
    assert {(name, value) for name, value in off if "radius" not in name} <= TOKEN_SPACING

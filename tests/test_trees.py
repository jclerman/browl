"""Tests for the tree pages (P-18, U-7–U-9, U-17, DESIGN.md §2.13) and the hierarchy reads under them."""

import asyncio
import html
import html.parser
import itertools
import re
import sqlite3
import urllib.parse
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI

import browl.hierarchy
import browl.trees
from browl.enums import EntityType, JobStage
from browl.hierarchy import (
    CHILD_PAGE,
    ChildPage,
    child_index,
    count_roots,
    first_path,
    most_descendants,
    node_ids,
    read_children,
    read_node,
    root_statistics,
)
from browl.pages import TREES
from browl.rdf import IRI
from tests.helpers import TestClient, connect, derived_stage, make_app, make_settings

pytestmark = pytest.mark.usefixtures("data_dir")

EX = "http://example.org/"
SUB_CLASS = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
SUB_PROPERTY = "http://www.w3.org/2000/01/rdf-schema#subPropertyOf"
EQUIVALENT = "http://www.w3.org/2002/07/owl#equivalentClass"
THING = IRI("http://www.w3.org/2002/07/owl#Thing")
KIDS = CHILD_PAGE * 5 // 2
"""How many children `Big` has: two and a half pages, 1,250."""
NOTES = CHILD_PAGE + 20
"""How many annotation properties there are, all roots: more than a page, 520."""

TREE = "/_browl/tree/classes"


GROUP = "Alias ≡ Alias2 ≡ Alias3 ≡ … (+1)"
"""The text of the node of `Alias` and its equivalents."""


def ex(name: str) -> IRI:
    """Return the IRI of a name in `EX`."""
    return IRI(f"{EX}{name}")


def kid(number: int) -> str:
    """Return the name of one of `Big`'s children; they sort by number."""
    return f"Kid {number:04}"


CLASSES = ["Top", "Left", "Right", "Bottom", "Deep", "Same", "Alias", "Alias2", "Alias3", "Sub", "Free", "Big"]
CLASS_EDGES = [
    ("Left", SUB_CLASS, "Top"),
    ("Right", SUB_CLASS, "Top"),
    ("Bottom", SUB_CLASS, "Left"),
    ("Bottom", SUB_CLASS, "Right"),  # a diamond: Bottom under each parent, with its subtree
    ("Deep", SUB_CLASS, "Bottom"),
    ("Same", SUB_CLASS, "Left"),
    ("Same", EQUIVALENT, "Alias"),  # Alias, Alias2, Alias3 and Same are one node, Alias its representative
    ("Alias2", EQUIVALENT, "Same"),
    ("Alias3", EQUIVALENT, "Same"),
    ("Sub", SUB_CLASS, "Same"),  # under the group, by a member other than its representative
    ("Big", SUB_CLASS, "Top"),
    ("Top", SUB_CLASS, "Thing"),
]
NAMES = {name: name for name in CLASSES} | {"Alias": "Alias", "Same": "same"}  # sorted case-insensitively


def tree_stage(deprecated: Sequence[str] = ()) -> object:
    """Return a stage that builds the classes, object properties `p` > `q`, no data properties, and `NOTES`.

    `deprecated` gives the deprecated IRIs.
    """
    entities = [(ex(name), EntityType.CLASS) for name in CLASSES]
    entities += [(ex(f"kid{n}"), EntityType.CLASS) for n in range(KIDS)]
    entities += [(THING, EntityType.CLASS)]
    entities += [(ex("p"), EntityType.OBJECT_PROPERTY), (ex("q"), EntityType.OBJECT_PROPERTY)]
    entities += [(ex(f"note{n}"), EntityType.ANNOTATION_PROPERTY) for n in range(NOTES)]
    edges = [(ex(c), r, THING if p == "Thing" else ex(p)) for c, r, p in CLASS_EDGES]
    edges += [(ex(f"kid{n}"), SUB_CLASS, ex("Big")) for n in range(KIDS)]
    edges += [(ex("q"), SUB_PROPERTY, ex("p"))]
    names: dict[str, tuple[str | None, str | None]] = {ex(n): (name, None) for n, name in NAMES.items()}
    names |= {ex(f"kid{n}"): (kid(n), None) for n in range(KIDS)}
    names |= {ex(f"note{n}"): (f"note {n:03}", None) for n in range(NOTES)}
    return derived_stage(entities, names=names, edges=edges, deprecated=deprecated)


@dataclass
class Item:
    """A tree item as a page shows it.

    Attributes:
        id: Its element id; None for a paging item.
        text: Its text, whitespace collapsed.
        href: Its link; a paging button's, the page it loads without JS.
        depth: How deep it is: 0 for the roots.
        expanded: Its `aria-expanded`; None for a leaf.
        hidden: Whether it's in a closed group.
        toggle: Its toggle's link, if it has one; a button's, the page it loads without JS.
        load: Its toggle's htmx URL, or a paging item's.
        counts: Its counts' text, if it has children.
    """

    id: str | None
    text: str = ""
    href: str = ""
    depth: int = 0
    expanded: str | None = None
    hidden: bool = False
    toggle: str | None = None
    load: str | None = None
    counts: str | None = None


class Tree(html.parser.HTMLParser):
    """A page's tree items, in document order (`Item`).

    Attributes:
        items: The items.
        inputs: The page's form's parameters, which its buttons send before their own; none in a fragment.
    """

    def __init__(self, page: str) -> None:
        """Parse a page, or a fragment."""
        super().__init__()
        self.items: list[Item] = []
        self.inputs: list[tuple[str, str]] = []
        self._groups: list[bool] = []  # each open group: hidden?
        self._toggle: tuple[str, str | None] | None = None
        self._text: list[str] | None = None
        self._counts: Item | None = None  # while in its counts in full, its description
        self._counts_depth = 0  # the spans open in them
        self._counts_text: list[str] = []
        self.feed(page)

    def _loads(self, at: dict[str, str | None]) -> str:
        """Return the page a link or a button of the page's form loads without JS, given its attributes."""
        if at.get("form") != browl.trees.FORM_ID:
            return at.get("href") or ""
        page, _, anchor = (at["formaction"] or "").partition("#")
        sent = urllib.parse.urlencode([*self.inputs, (at["name"] or "", at["value"] or "")])
        return f"{page}?{sent}{'#' if anchor else ''}{anchor}"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Start an item, a toggle, a group or counts, or note an input of the form."""
        at = dict(attrs)
        if tag == "input" and at.get("type") == "hidden" and "form" not in at:  # not the search box's
            self.inputs.append((at["name"] or "", at["value"] or ""))
        if tag == "ul" and at.get("role") == "group":
            self._groups.append("hidden" in at)
        elif at.get("class") == "tree-toggle":
            self._toggle = (self._loads(at), at.get("hx-get"))
        elif at.get("role") == "treeitem":
            toggle, self._toggle = self._toggle, None
            item = Item(
                at.get("id"),
                href=self._loads(at),
                depth=len(self._groups),
                expanded=at.get("aria-expanded"),
                hidden=any(self._groups),
                toggle=None if toggle is None else toggle[0],
                load=at.get("hx-get") if toggle is None else toggle[1],
            )
            self.items.append(item)
            self._text = []
        elif tag == "span" and self.items and at.get("id") == f"{self.items[-1].id}-n":  # its item's description
            self._counts = self.items[-1]
            self._counts_text = []
        if tag == "span" and self._counts is not None:
            self._counts_depth += 1

    def handle_endtag(self, tag: str) -> None:
        """End an item, a group or counts."""
        if tag == "ul" and self._groups:
            self._groups.pop()
        elif tag in ("a", "button") and self._text is not None:
            self.items[-1].text = " ".join("".join(self._text).split())
            self._text = None
        elif tag == "span" and self._counts is not None:
            self._counts_depth -= 1
            if not self._counts_depth:
                self._counts.counts = " ".join("".join(self._counts_text).split())
                self._counts = None

    def handle_data(self, data: str) -> None:
        """Collect an item's text, or its counts'."""
        if self._text is not None:
            self._text.append(data)
        if self._counts is not None:
            self._counts_text.append(data)

    def shown(self) -> list[tuple[int, str]]:
        """Return the shown items' depths and texts."""
        return [(item.depth, item.text) for item in self.items if not item.hidden]

    def item(self, text: str) -> Item:
        """Return the first item with this text."""
        return next(item for item in self.items if item.text == text)


def query(url: str) -> list[tuple[str, str]]:
    """Return a URL's query parameters, in order."""
    return urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query, keep_blank_values=True)


def opened(*names: str) -> list[tuple[str, str]]:
    """Return the query parameters that open these nodes, by name."""
    return [("open", ex(name)) for name in names]


def closed(name: str) -> tuple[str, str]:
    """Return the query parameter that closes a node, by name."""
    return ("closed", ex(name))


@pytest.fixture
def app() -> FastAPI:
    """Return an app with default settings."""
    return make_app()


@contextmanager
def loaded(app: FastAPI, stage: object, root_path: str = "") -> Iterator[TestClient]:
    """Yield a test client for the app, under a root path, with a stage's hierarchies loaded."""
    with TestClient(app, root_path=root_path) as test_client:
        app.state.jobs.register(JobStage.PRE_CACHING, stage)
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        yield test_client


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, with the hierarchies loaded."""
    with loaded(app, tree_stage()) as test_client:
        yield test_client


def fetch(client: TestClient, params: Sequence[tuple[str, str]], path: str = TREE) -> httpx2.Response:
    """Get a tree page, or a fragment of one, with these query parameters, in order and repeated as given."""
    return client.get(f"{path}?{urllib.parse.urlencode(params)}")  # `params=` would group those repeated


def tree(client: TestClient, params: Sequence[tuple[str, str]] = (), path: str = TREE) -> Tree:
    """Return the tree of a tree page, checking that it's served."""
    response = fetch(client, params, path)
    assert response.status_code == 200, response.text
    return Tree(response.text)


def test_roots(client: TestClient) -> None:
    """Check that the page shows the roots, closed, by name, with their counts and links to their pages (U-7)."""
    response = client.get(TREE)
    assert "<title>Classes · browl</title>" in response.text
    found = Tree(response.text)
    assert found.shown() == [(0, "Free"), (0, "Top")]  # not owl:Thing, under which Top is
    free, top = found.items
    assert (free.id, free.href, free.expanded, free.toggle, free.counts) == ("t-0", "/Free", None, None, None)
    assert (top.id, top.href, top.expanded, top.counts) == ("t-1", "/Top", "false", "3 children · 1,257 descendants")
    assert query(top.toggle or "") == opened("Top")
    assert top.toggle is not None and top.toggle.endswith("#t-1")  # back where it was
    assert query(top.load or "") == [("node", ex("Top")), ("at", "t-1")]  # no open nodes above it


def test_bars_scaled_to_most(client: TestClient) -> None:
    """Check that the tree alone gives the most descendants, for the bars, and each node its own count."""
    page = client.get(TREE).text
    assert 'style="--most: 1257"' in page  # 1,257's
    assert 'style="--count: 1257"' in page
    fragment = fetch(client, [("node", ex("Bottom")), ("at", "t-1-1-1")]).text
    assert "--most" not in fragment
    assert tree(client, opened("Top", "Left")).item("Bottom").counts == "1 child · 1 descendant"


def test_most_descendants(client: TestClient) -> None:
    """Check that the most descendants, read from the roots alone, is the most of all nodes; 0 with none."""
    with closing(connect(make_settings(), 1)) as connection:
        for each in TREES:
            query = "SELECT coalesce(max(descendants), 0) FROM counts WHERE hierarchy = ?"
            most = connection.execute(query, (each.hierarchy,)).fetchone()[0]
            assert most_descendants(connection, each.hierarchy) == most
        assert most_descendants(connection, EntityType.CLASS) == 1257


def test_root_statistics(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a load's end works out each hierarchy's roots and most descendants, so no page queries for them.

    A new load has its own; a hierarchy with no nodes, none.
    """

    def never(*args: object) -> None:
        raise AssertionError("read")

    with monkeypatch.context() as broken:
        broken.setattr(browl.hierarchy, "_read_root_statistics", never)
        for each in TREES:
            assert client.get(f"/_browl/tree/{each.slug}").status_code == 200
        assert "--most: 1257" in client.get(TREE).text
        assert fetch(client, [("show", ex("Deep"))]).status_code == 200
        assert client.get("/Top").status_code == 200  # its column says how many siblings a root has
    classes = [(ex(name), EntityType.CLASS) for name in "abc"]
    smaller = derived_stage(classes, edges=[(ex("c"), SUB_CLASS, ex("a"))])
    client.app.state.jobs.register(JobStage.PRE_CACHING, smaller)
    client.call(client.app.state.jobs.start)
    client.call(client.app.state.jobs.wait)
    monkeypatch.setattr(browl.hierarchy, "_read_root_statistics", never)
    with closing(connect(make_settings(), 2)) as connection:
        assert (count_roots(connection, EntityType.CLASS), most_descendants(connection, EntityType.CLASS)) == (2, 1)
        assert count_roots(connection, EntityType.OBJECT_PROPERTY) == 0


def test_root_statistics_at_startup(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that startup works them out for the load it finds, and serves it if that fails, trying again per page."""
    root_statistics.cache_clear()
    with TestClient(make_app()):
        assert root_statistics.cache_info().currsize == len(TREES)
    root_statistics.cache_clear()

    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("boom")

    with monkeypatch.context() as broken:
        broken.setattr(browl.hierarchy, "_read_root_statistics", fail)
        restarted = TestClient(make_app())
        restarted.__enter__()
    try:
        assert root_statistics.cache_info().currsize == 0
        assert "--most: 1257" in restarted.get(TREE).text
    finally:
        restarted.__exit__(None, None, None)


def test_root_statistics_deleted_file(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a request that has an older load's database open still reads its own once the file is deleted.

    The file is only said to be missing, as macOS's SQLite may refuse to read one that's deleted while it's open.
    """

    def missing(path: Path) -> None:
        raise FileNotFoundError(path)

    monkeypatch.setattr(browl.hierarchy.DatabaseFile, "at", missing)
    with closing(connect(make_settings(), 1)) as connection:
        assert (count_roots(connection, EntityType.CLASS), most_descendants(connection, EntityType.CLASS)) == (2, 1257)


def test_flat_tree_no_bars(client: TestClient) -> None:
    """Check that a tree whose nodes have no children, and so no counts, has no bars' switch or handle."""
    for slug, shown in (("classes", True), ("annotation-properties", False), ("data-properties", False)):
        page = client.get(f"/_browl/tree/{slug}").text
        for part in ('id="tree-bars-descendants"', "tree-bars-handle"):
            assert (part in page) == shown, (slug, part)


@pytest.mark.parametrize("slug", ["classes", "object-properties"])
def test_navigation_marks_tree(client: TestClient, slug: str) -> None:
    """Check that the navigation bar marks the tree page shown, and names it on the narrow screens' menu button."""
    html = client.get(f"/_browl/tree/{slug}").text
    marked = re.findall(r'<a href="([^"]*)" aria-current="page">([^<]*)</a>', html)
    label = {tree.slug: tree.label for tree in TREES}[slug]
    assert marked == [(f"/_browl/tree/{slug}", label)]
    assert f'<span class="current-browse">: {label}</span>' in html
    entity_page = client.get("/Top").text
    assert not re.findall(r'<a href="[^"]*" aria-current="page">', entity_page.split("</header>")[0])


def test_crawlers_kept_out(client: TestClient) -> None:
    """Check that a tree page links no other, as its toggles are buttons, and with a query, is marked noindex (S3)."""
    plain = client.get(TREE)
    assert "X-Robots-Tag" not in plain.headers
    response = client.get(TREE, params=[*opened("Top", "Big"), ("place", "t-1-0-500")])
    assert response.headers["X-Robots-Tag"] == "noindex"
    links = re.findall(r'<a [^>]*href="[^"]*/tree/classes[^"]*"', response.text)
    assert len(links) == 1  # the navigation bar's
    assert len(re.findall(r'<button form="tree-form"', response.text)) > 4  # the toggles, "previous" and "more"


def test_open_nodes(client: TestClient) -> None:
    """Check that open nodes show their children, and a node with two parents shows under each, with its subtree."""
    found = tree(client, opened("Top", "Left", "Right"))
    assert found.shown() == [
        (0, "Free"),
        (0, "Top"),
        (1, "Big"),
        (1, "Left"),
        (2, GROUP),
        (2, "Bottom"),
        (1, "Right"),
        (2, "Bottom"),
    ]
    left = found.item("Left")
    assert (left.id, left.expanded, left.counts) == ("t-1-1", "true", "2 children · 4 descendants")
    assert query(left.toggle or "") == [*opened("Top", "Left", "Right"), closed("Left")]
    assert [item.id for item in found.items if item.text == "Bottom"] == ["t-1-1-1", "t-1-2-0"]


def test_form_names_nodes_shown_open(client: TestClient) -> None:
    """Check that the form names the nodes shown open, each once, by its representative, in tree order (M1).

    IRIs no node has, and open nodes under a closed one, are left out. A toggle names its own node alone.
    """
    response = fetch(client, opened("Same", "Nope", "Alias", "Left", "Right", "Deep", "Top"))
    for name in ("Same", "Nope", "Deep"):
        assert ex(name) not in response.text
    found = Tree(response.text)
    assert found.inputs == opened("Top", "Left", "Alias", "Right")
    assert query(found.item("Big").toggle or "") == [*found.inputs, ("open", ex("Big"))]
    assert query(found.item("Bottom").load or "") == [("node", ex("Bottom")), ("at", "t-1-1-1")]


def test_close_drops_nodes_open_inside(client: TestClient) -> None:
    """Check that closing a node closes it wherever it's shown, and the nodes shown open only inside it."""
    found = tree(client, opened("Top", "Left", "Right", "Bottom", "Alias"))
    assert [item.id for item in found.items if item.text == "Deep"] == ["t-1-1-1-0", "t-1-2-0-0"]
    for name, left in [
        ("Left", ["Top", "Right", "Bottom"]),  # Bottom's open under Right too
        ("Right", ["Top", "Left", "Alias", "Bottom"]),
        ("Bottom", ["Top", "Left", "Alias", "Right"]),
        ("Top", []),
    ]:
        assert tree(client, query(found.item(name).toggle or "")).inputs == opened(*left), name


def test_open_needs_parents_open(client: TestClient) -> None:
    """Check that an open node under a closed one isn't shown."""
    assert tree(client, opened("Left")).shown() == [(0, "Free"), (0, "Top")]


def test_equivalence_group_one_node(client: TestClient) -> None:
    """Check that an equivalence group is one node, linking to its representative, and counted once (U-9)."""
    found = tree(client, opened("Top", "Left"))
    group = found.item(GROUP)
    assert (group.href, group.expanded) == ("/Alias", "false")
    with closing(connect(make_settings(), 1)) as connection:
        [node] = node_ids(connection, EntityType.CLASS, [ex("Same")]).values()
        read = read_node(connection, EntityType.CLASS, node, "_browl", "")
    assert read is not None
    assert [link.name for link in read.equivalents] == ["Alias2", "Alias3"]
    assert read.more_equivalents == 1


def test_open_by_other_member(client: TestClient) -> None:
    """Check that naming any member of a group opens it, and a fragment for any member is the group's."""
    found = tree(client, opened("Top", "Left", "Same"))
    group = found.item(GROUP)
    assert (group.expanded, group.counts) == ("true", "1 child · 1 descendant")
    assert found.item("Sub").id == "t-1-1-0-0"
    assert found.inputs == opened("Top", "Left", "Alias")  # by its representative
    assert query(group.toggle or "")[-1] == closed("Alias")
    assert tree(client, [*found.inputs, closed("Same")]).inputs == opened("Top", "Left")  # by any
    by_member = Tree(client.get(TREE, params=[("node", ex("Same")), ("at", "t-1-1-0"), *opened("Top", "Left")]).text)
    sub = by_member.item("Sub")
    assert (sub.id, sub.expanded) == ("t-1-1-0-0", None)


def test_fragment(client: TestClient) -> None:
    """Check that `node=` serves the node's children alone, their ids following from `at=`, marked noindex."""
    response = client.get(TREE, params=[("node", ex("Top")), ("at", "t-1")])
    assert response.status_code == 200
    assert response.headers["X-Robots-Tag"] == "noindex"
    assert "<html" not in response.text and "<li" in response.text
    found = Tree(response.text)
    assert [(item.id, item.text) for item in found.items] == [
        ("t-1-0", "Big"),
        ("t-1-1", "Left"),
        ("t-1-2", "Right"),
    ]
    left = found.item("Left")
    assert query(left.toggle or "") == opened("Left")  # after what the page's form names
    assert query(left.load or "") == [("node", ex("Left")), ("at", "t-1-1")]


def test_fragment_opens_open_children(client: TestClient) -> None:
    """Check that a fragment shows its open children's children too."""
    found = Tree(client.get(TREE, params=[("node", ex("Top")), ("at", "t-1"), *opened("Top", "Right")]).text)
    assert found.shown() == [(0, "Big"), (0, "Left"), (0, "Right"), (1, "Bottom")]


@pytest.mark.parametrize(
    "params",
    [
        [("node", ex("Top"))],  # no `at`
        [("at", "t-1")],  # the roots' ids' prefix, without `node`, is a bare prefix
        [("at", "T")],
        [("at", "t"), ("offset", "2")],  # past the two roots
        [("node", ex("Top")), ("at", "x")],
        [("node", ex("Top")), ("at", "t-1"), ("at", "t-2")],
        [("node", ex("Top")), ("at", "t" + "-1" * 128)],  # one past `MAX_AT_CHARS`
        [("node", ex("Nope")), ("at", "t-1")],
        [("node", THING), ("at", "t-1")],  # in no hierarchy
        [("node", ex("p")), ("at", "t-1")],  # in another hierarchy
        [("offset", "1")],  # a fragment's alone
        [("at", "t"), ("offset", "0")],
        [("at", "t"), ("offset", "01")],
        [("at", "t"), ("offset", "-1")],
        [("at", "t"), ("offset", "1"), ("offset", "1")],
        [("at", "t"), ("offset", "1000000000")],  # over 9 digits
        [("node", ex("Top")), ("at", "t-1000000000")],  # a segment over 9 digits
        [("node", ex("Big")), ("at", "t-1-0"), ("offset", "1500")],
        [("node", ex("Top")), ("at", "zz-0")],  # neither a tree page's id nor the hierarchy column's
        [("at", "zz")],
        [("show", ex("Top")), ("show", ex("Top"))],
        [("node", ex("Top")), ("at", "hc-0"), ("show", ex("Top"))],  # the hierarchy column's
        [("place", "t")],
        [("place", "")],
        [("place", "hc-0")],
        [("place", "t-x")],
        [("place", "t-1000000000")],
        [("place", "t" + "-1" * 550)],  # one past `MAX_PLACE_CHARS`
        [("place", "t-1"), ("offset", "1")],
        [("node", ex("Top")), ("at", "t-1"), ("place", "t-1")],
    ],
)
def test_not_found(client: TestClient, params: list[tuple[str, str]]) -> None:
    """Check that a missing or unknown node, a repeated parameter, or an offset past the last, is a 404."""
    assert fetch(client, params).status_code == 404


def test_long_at(client: TestClient) -> None:
    """Check that `at=` of `MAX_AT_CHARS` is served, its children's ids following from it."""
    at = "t" + "-1" * 127 + "0"
    assert len(at) == browl.trees.MAX_AT_CHARS
    found = Tree(client.get(TREE, params=[("node", ex("Top")), ("at", at)]).text)
    assert found.items[0].id == f"{at}-0"


def test_rendered_in_thread_pool(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a tree page, and a fragment, render off the event loop, as one of `MAX_SHOWN` nodes is slow (C5)."""
    render = browl.trees.templates.TemplateResponse
    on_loop: list[bool] = []

    def recorded(*args: Any, **kwargs: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return render(*args, **kwargs)

    monkeypatch.setattr(browl.trees.templates, "TemplateResponse", recorded)
    tree(client)
    tree(client, [("at", "t")])
    assert on_loop == [False, False]


def test_unknown_hierarchy(client: TestClient) -> None:
    """Check that a tree page other than the four is a 404."""
    assert client.get("/_browl/tree/individuals").status_code == 404


def test_unknown_open_ignored(client: TestClient) -> None:
    """Check that `open=` naming no node, or `owl:Thing`, is ignored."""
    assert tree(client, [("open", ex("Nope")), ("open", THING)]).shown() == [(0, "Free"), (0, "Top")]


def test_property_and_empty_trees(client: TestClient) -> None:
    """Check a property hierarchy's tree, and a hierarchy without entities."""
    found = tree(client, [("open", ex("p"))], "/_browl/tree/object-properties")
    assert found.shown() == [(0, "http://example.org/p"), (1, "http://example.org/q")]
    response = client.get("/_browl/tree/data-properties")
    assert response.status_code == 200
    assert Tree(response.text).items == []
    assert '<p class="note">None.</p>' in response.text
    assert "tree-bars-box" not in response.text  # there's nothing for it to show


def test_data_property_tree(app: FastAPI) -> None:
    """Check a data property hierarchy's tree, and that `HEAD` is served."""
    entities = [(ex(name), EntityType.DATA_PROPERTY) for name in ("d", "e")]
    with loaded(app, derived_stage(entities, edges=[(ex("e"), SUB_PROPERTY, ex("d"))])) as client:
        path = "/_browl/tree/data-properties"
        assert tree(client, [("open", ex("d"))], path).shown() == [(0, ex("d")), (1, ex("e"))]
        head = client.head(path)
        assert (head.status_code, head.content) == (200, b"")
        assert head.headers["content-type"].startswith("text/html")


DATA_TREE = "/_browl/tree/data-properties"


@pytest.fixture
def chain(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app with data properties `d` > `e` > `f` > `g`: one root, three levels below it."""
    entities = [(ex(name), EntityType.DATA_PROPERTY) for name in ("d", "e", "f", "g")]
    edges = [(ex(child), SUB_PROPERTY, ex(parent)) for child, parent in (("e", "d"), ("f", "e"), ("g", "f"))]
    with loaded(app, derived_stage(entities, edges=edges)) as test_client:
        yield test_client


def test_sole_root_open(chain: TestClient) -> None:
    """Check that a hierarchy's only root is shown open by default, and its toggle closes it by `closed=` (P-68)."""
    response = fetch(chain, [], DATA_TREE)
    assert "X-Robots-Tag" not in response.headers
    found = Tree(response.text)
    assert found.shown() == [(0, ex("d")), (1, ex("e"))]
    root, child = found.items[:2]
    assert root.expanded == "true"
    assert query(root.toggle or "") == [("closed", ex("d"))]
    assert found.inputs == []  # the root open by default, so not named
    assert query(child.toggle or "") == [("open", ex("e"))]


def test_sole_root_form_leaves_it_out(chain: TestClient) -> None:
    """Check that a page with nodes open under the lone root doesn't name it in its form."""
    found = tree(chain, [("open", ex("e"))], DATA_TREE)
    assert found.shown() == [(0, ex("d")), (1, ex("e")), (2, ex("f"))]
    assert found.inputs == [("open", ex("e"))]
    for name in ("e", "d"):  # e is shown open only inside d
        after = tree(chain, query(found.item(ex(name)).toggle or ""), DATA_TREE)
        assert (after.item(ex(name)).expanded, after.inputs) == ("false", [])
    assert tree(chain, [("open", ex("d")), ("open", ex("e"))], DATA_TREE).shown() == found.shown()


@pytest.mark.parametrize("params", [[("closed", ex("d"))], [("open", ex("d")), ("closed", ex("d"))]])
def test_sole_root_closed(chain: TestClient, params: list[tuple[str, str]]) -> None:
    """Check that `closed=` shows the lone root closed, even if `open=` names it too, and its toggle opens it."""
    found = tree(chain, params, DATA_TREE)
    assert found.shown() == [(0, ex("d"))]
    root = found.items[0]
    assert root.expanded == "false"
    assert found.inputs == []  # nor `closed=`, which would win over the toggle's `open=`
    assert query(root.toggle or "") == [("open", ex("d"))]
    assert tree(chain, query(root.toggle or ""), DATA_TREE).shown() == [(0, ex("d")), (1, ex("e"))]
    assert query(root.load or "") == [("node", ex("d")), ("at", "t-0")]
    assert fetch(chain, params, DATA_TREE).headers["X-Robots-Tag"] == "noindex"


def test_closed_other_node(chain: TestClient) -> None:
    """Check that `closed=` closes any node, even if `open=` names it, and one naming no node is ignored."""
    opens = [("open", ex("e")), ("open", ex("f"))]
    assert tree(chain, [*opens, closed("e")], DATA_TREE).shown() == [(0, ex("d")), (1, ex("e"))]
    assert tree(chain, [*opens, closed("Nope")], DATA_TREE).inputs == opens


WIDE = CHILD_PAGE + 5
"""How many children `wide`'s root has: a page and a bit."""


@pytest.fixture
def wide(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app with one root class, `Root` ≡ `Root2`, with `WIDE` children."""
    entities = [(ex(name), EntityType.CLASS) for name in ("Root", "Root2")]
    entities += [(ex(f"kid{n}"), EntityType.CLASS) for n in range(WIDE)]
    edges = [(ex("Root2"), EQUIVALENT, ex("Root"))]
    edges += [(ex(f"kid{n}"), SUB_CLASS, ex("Root")) for n in range(WIDE)]
    names: dict[str, tuple[str | None, str | None]] = {ex(f"kid{n}"): (kid(n), None) for n in range(WIDE)}
    names |= {ex("Root"): ("Root", None), ex("Root2"): ("Root2", None)}
    with loaded(app, derived_stage(entities, names=names, edges=edges)) as test_client:
        yield test_client


def test_sole_root_paged(wide: TestClient) -> None:
    """Check that the lone root's pages of children show it open, without naming it."""
    found = tree(wide)
    assert found.shown()[:2] == [(0, "Root ≡ Root2"), (1, kid(0))]
    more = found.items[-1]
    assert (more.id, query(more.href)) == (None, [("place", f"t-0-{CHILD_PAGE}")])
    later = tree(wide, query(more.href))
    assert later.shown()[:3] == [
        (0, "Root ≡ Root2"),
        (1, f"Show the first {CHILD_PAGE:,} (1–{CHILD_PAGE:,})"),
        (1, kid(CHILD_PAGE)),
    ]
    assert later.inputs == [("place", f"t-0-{CHILD_PAGE}")]
    assert query(later.items[1].href) == [*later.inputs, ("place", "t-0-0")]  # the last counts
    first = tree(wide, query(later.items[1].href))
    assert (first.shown(), first.inputs) == (found.shown(), [])


def test_sole_root_closed_by_other_member(wide: TestClient) -> None:
    """Check that `closed=` naming a member of the lone root's group other than its representative closes it.

    A place among its children is then ignored, as it's not shown open, and dropped.
    """
    params = [("closed", ex("Root2")), ("place", f"t-0-{CHILD_PAGE}")]
    found = tree(wide, params)
    assert found.shown() == [(0, "Root ≡ Root2")]
    assert tree(wide, query(found.items[0].toggle or "")).shown() == tree(wide).shown()  # opened again
    assert query(tree(wide).items[0].toggle or "") == [closed("Root")]  # named by its representative


def test_undeclared_marked(app: FastAPI) -> None:
    """Check that an undeclared annotation property's tree row is marked so (U-55), and a declared one's isn't."""
    entities = [(ex(name), EntityType.ANNOTATION_PROPERTY) for name in ("declared", "loose")]
    with loaded(app, derived_stage(entities, edges=[], undeclared=[ex("loose")])) as client:
        text = client.get("/_browl/tree/annotation-properties").text
    assert text.count(BADGE) == 1
    assert re.search(rf'href="/loose">[^<]*<bdi>{re.escape(ex("loose"))}</bdi> {re.escape(BADGE)}</a>', text)


BADGE = '<span class="undeclared-badge" title="Used, but not declared, as OWL 2 DL requires">undeclared</span>'


@pytest.mark.parametrize("undeclared", ["a", "b"], ids=["representative", "equivalent"])
def test_undeclared_equivalent_marked(app: FastAPI, undeclared: str) -> None:
    """Check that in a sub-property cycle's node each undeclared member's name is marked, not the whole node's.

    The representative is `a`, the lowest IRI; a declared member doesn't make the other declared (U-55). The JSON API
    lists the undeclared equivalents.
    """
    entities = [(ex(name), EntityType.ANNOTATION_PROPERTY) for name in ("a", "b")]
    edges = [(ex("a"), SUB_PROPERTY, ex("b")), (ex("b"), SUB_PROPERTY, ex("a"))]
    with loaded(app, derived_stage(entities, edges=edges, undeclared=[ex(undeclared)])) as client:
        text = client.get("/_browl/tree/annotation-properties").text
        [root] = client.get("/_browl/api/v1/tree/annotation-properties/roots").json()["items"]
    a, b = (f"<bdi>{re.escape(ex(name))}</bdi>" for name in ("a", "b"))
    marked = rf"{a} {re.escape(BADGE)} ≡ {b}" if undeclared == "a" else rf"{a} ≡ {b} {re.escape(BADGE)}"
    assert text.count(BADGE) == 1
    assert re.search(marked, text)
    assert (root["iri"], root["undeclared"]) == (ex("a"), undeclared == "a")
    assert root["undeclared_equivalents"] == ([ex("b")] if undeclared == "b" else [])


STRUCK = '<s><bdi>{}</bdi></s><span class="visually-hidden"> (deprecated)</span>'
"""A deprecated entity's name, as `links.html`'s `link_name` shows it (U-46)."""


def test_deprecated_struck_through(app: FastAPI) -> None:
    """Check that a deprecated node's name is struck through, with a text equivalent, and its counts are as ever (U-46).

    In an equivalence group, only the deprecated member's name is: here `B`, while the representative, `A`, isn't. A
    node's toggle names it as its label does. The JSON API says which are deprecated.
    """
    entities = [(ex(name), EntityType.CLASS) for name in ("a", "b", "c", "d")]
    edges = [(ex("a"), EQUIVALENT, ex("b")), (ex("d"), SUB_CLASS, ex("c"))]
    names: dict[str, tuple[str | None, str | None]] = {ex(name): (name.upper(), None) for name in "abcd"}
    stage = derived_stage(entities, names=names, edges=edges, deprecated=[ex("b"), ex("c")])
    with loaded(app, stage) as client:
        text = client.get(TREE, params=[("open", ex("c"))]).text
        roots = client.get("/_browl/api/v1/tree/classes/roots").json()["items"]
    assert f"<bdi>A</bdi> ≡ {STRUCK.format('B')}</a>" in text
    assert re.search(rf'href="/c"[^>]*>{re.escape(STRUCK.format("C"))}</a>\s*<span class="tree-counts"', text)
    assert f'<span class="tree-toggle-verb">Close</span> {STRUCK.format("C")}</span>' in text  # the toggle
    assert Tree(text).item("C (deprecated)").counts == "1 child · 1 descendant"
    assert re.search(r'href="/d"[^>]*><bdi>D</bdi></a>', text)
    assert text.count("(deprecated)") == 3
    assert [(root["iri"], root["deprecated"]) for root in roots] == [(ex("a"), False), (ex("c"), True)]
    assert [(each["iri"], each["deprecated"]) for each in roots[0]["equivalents"]] == [(ex("b"), True)]


def test_under_root_path(app: FastAPI) -> None:
    """Check that a tree's links, and its fragments', are within the app's root path."""
    with loaded(app, tree_stage(), "/site") as client:
        found = tree(client, opened("Top"), f"/site{TREE}")
        top, big = found.item("Top"), found.item("Big")
        assert top.href == "/site/Top"
        for link in (top.toggle, top.load, big.toggle, big.load):
            assert (link or "").startswith(f"/site{TREE}"), link
        assert tree(client, [("node", ex("Big")), ("at", "t-1-0")], f"/site{TREE}").items[0].href == "/site/kid0"


def test_children_paged(client: TestClient) -> None:
    """Check that a node shows a page of children, and a link to the next: in place with htmx, a page without."""
    found = tree(client, opened("Top", "Big"))
    kids = [item for item in found.items if item.depth == 2]
    assert [item.text for item in kids[:-1]] == [kid(n) for n in range(CHILD_PAGE)]
    more = kids[-1]
    assert more.id is None
    assert more.text == "Show the next 500 (501–1,000 of 1,250)"
    assert query(more.href) == [*opened("Top", "Big"), ("place", "t-1-0-500")]
    assert more.href.endswith("#t-1-0-500")
    assert query(more.load or "") == [("node", ex("Big")), ("at", "t-1-0"), ("offset", "500")]


def test_children_page_without_js(client: TestClient) -> None:
    """Check that `place=` shows a later page of a node's children, with buttons either side."""
    params = [*opened("Top", "Big"), ("place", "t-1-0-1000")]
    found = tree(client, params)
    kids = [item for item in found.items if item.depth == 2]
    previous, *shown = kids
    assert previous.text == "Show the previous 500 (501–1,000 of 1,250)"
    assert found.inputs == [*opened("Top", "Big"), ("place", "t-1-0-1000")]
    assert query(previous.href) == [*found.inputs, ("place", "t-1-0-500")]
    assert [item.text for item in shown] == [kid(n) for n in range(1000, KIDS)]  # the last page: no "more"
    assert shown[0].id == "t-1-0-1000"
    # A toggle keeps the page shown, so opening another node doesn't lose it.
    after = tree(client, query(found.item("Left").toggle or ""))
    assert after.inputs == [*opened("Top", "Big", "Left"), ("place", "t-1-0-1000")]


def test_fragment_paged(client: TestClient) -> None:
    """Check that a fragment from an offset shows that page, with the link to the next if there is one."""
    response = client.get(TREE, params=[("node", ex("Big")), ("at", "t-1-0"), ("offset", "1000"), *opened("Big")])
    found = Tree(response.text)
    assert [item.text for item in found.items] == [kid(n) for n in range(1000, KIDS)]
    assert found.items[0].id == "t-1-0-1000"


def test_fragment_second_page(client: TestClient) -> None:
    """Check that a fragment from an offset links to the page after it, in place and without JS."""
    params = [("node", ex("Big")), ("at", "t-1-0"), ("offset", "500")]
    found = Tree(fetch(client, params).text)
    more = found.items[-1]
    assert more.text == "Show the remaining 250 (1,001–1,250)"
    assert query(more.load or "") == [("node", ex("Big")), ("at", "t-1-0"), ("offset", "1000")]
    assert query(more.href) == [("place", "t-1-0-1000")]  # after what the page's form names


def test_place_in_closed_node_ignored(client: TestClient) -> None:
    """Check that a place in a node that isn't shown open is ignored."""
    found = tree(client, [*opened("Top"), ("place", "t-1-0-500")])
    assert found.shown() == [(0, "Free"), (0, "Top"), (1, "Big"), (1, "Left"), (1, "Right")]
    assert found.item("Big").expanded == "false"


def test_roots_paged(client: TestClient) -> None:
    """Check that the roots come a page at a time too: in place with htmx, a page without."""
    path = "/_browl/tree/annotation-properties"
    first = tree(client, path=path).items
    assert len(first) == CHILD_PAGE + 1
    more = first[-1]
    assert more.text == "Show the remaining 20 (501–520)"
    assert query(more.load or "") == [("at", "t"), ("offset", "500")]
    assert query(more.href) == [("place", "t-500")]
    assert more.href.endswith("#t-500")
    second = tree(client, query(more.href), path).items
    assert query(second[0].href)[-1] == ("place", "t-0")
    assert [item.text for item in second[1:]] == [f"note {n:03}" for n in range(500, NOTES)]


def test_roots_fragment(client: TestClient) -> None:
    """Check that a fragment without `node=` serves a page of the roots, their ids following from `at=`."""
    path = "/_browl/tree/annotation-properties"
    response = client.get(path, params=[("at", "t"), ("offset", "500")])
    assert response.headers["X-Robots-Tag"] == "noindex"
    assert "<html" not in response.text
    found = Tree(response.text)
    assert [(item.id, item.text) for item in found.items] == [(f"t-{n}", f"note {n:03}") for n in range(500, NOTES)]
    first = Tree(client.get(path, params=[("at", "t")]).text).items
    assert [item.text for item in first[:2]] == ["note 000", "note 001"]
    assert query(first[-1].load or "") == [("at", "t"), ("offset", "500")]


@pytest.mark.parametrize("limit", ["MAX_SHOWN", "MAX_CHILDREN_READ"])
def test_most_shown(client: TestClient, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """Check that past `MAX_SHOWN` or `MAX_CHILDREN_READ`, open nodes show closed (S1, C3), but for a node opened.

    It has twice the room, so its toggle works, and the others stay as they are (F2). With no room left, the form keeps
    the page's place.
    """
    params = [*opened("Top", "Left", "Right"), ("place", "t-0")]
    monkeypatch.setattr(browl.trees, limit, 5)  # the roots and Top's children make 5, read from 5
    found = tree(client, params)
    assert found.shown() == [(0, "Free"), (0, "Top"), (1, "Big"), (1, "Left"), (1, "Right")]
    assert (found.item("Left").expanded, found.inputs) == ("false", [*opened("Top"), ("place", "t-0")])
    monkeypatch.setattr(browl.trees, limit, 6)
    found = tree(client, params)
    assert found.inputs == [*opened("Top", "Left"), ("place", "t-0")]
    after = tree(client, query(found.item("Right").toggle or ""))
    assert after.inputs == [*opened("Top", "Left", "Right"), ("place", "t-0")]
    assert open_ids(after) == ["t-1", "t-1-1", "t-1-2"]


def test_open_past_most_shown(nested: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that, without JS, opening a node with no room keeps the shown entity, its mark and its place (F2)."""
    monkeypatch.setattr(browl.trees, "MAX_SHOWN", 61)  # the lists down to the entity's: 21 roots, and 20 in each other
    found = tree(nested, show("m515"))
    page = nested.get(found.item("z").toggle or "").text
    assert MARKED.findall(page) == ["t-510-505-515", "t-520-0"]  # `z` has it too
    assert re.findall(r'id="([^"]+)"[^>]*><span id="shown">', page) == ["t-510-505-515"]
    after = Tree(page)
    assert after.item("z").expanded == "true"
    others = [(item.id, item.text) for item in after.items if not (item.id or "").startswith("t-520-")]
    assert others == [(item.id, item.text) for item in found.items]
    monkeypatch.setattr(browl.trees, "MAX_SHOWN", 30)  # twice as many are fewer than are shown
    assert tree(nested, query(found.item("z").toggle or "")).item("z").expanded == "false"


@pytest.mark.parametrize(
    "params",
    [
        [("node", ex("Big")), ("at", "t-1-0"), ("offset", "1250")],
        [("at", "t"), ("offset", "2")],
    ],
)
def test_offset_past_last_not_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, params: list[tuple[str, str]]
) -> None:
    """Check that an offset past the last child, or root, is a 404 before any page of them is read (C3)."""

    def read_children(*args: object, **kwargs: object) -> None:
        raise AssertionError("read")

    monkeypatch.setattr(browl.trees, "read_children", read_children)
    assert fetch(client, params).status_code == 404


@pytest.mark.parametrize(("most", "left", "right"), [(5, "false", "false"), (6, "true", "false"), (8, "true", "true")])
def test_most_shown_boundary(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, most: int, left: str, right: str
) -> None:
    """Check that a node opens while fewer than `MAX_SHOWN` nodes are shown before it, and not once as many are."""
    monkeypatch.setattr(browl.trees, "MAX_SHOWN", most)
    params = [*opened("Top", "Left", "Right"), ("place", "t-0")]  # so that Right isn't one a button opens
    found = tree(client, params)  # 2 roots and 3 under Top, then 2 under Left, 1 under Right
    assert (found.item("Left").expanded, found.item("Right").expanded) == (left, right)


def test_most_shown_in_fragment(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that `MAX_SHOWN` bounds a fragment too, its nodes counted from its own."""
    monkeypatch.setattr(browl.trees, "MAX_SHOWN", 4)
    params = [("node", ex("Top")), ("at", "t-1"), *opened("Top", "Left", "Right")]
    found = Tree(fetch(client, params).text)
    assert found.shown() == [
        (0, "Big"),
        (0, "Left"),
        (1, GROUP),
        (1, "Bottom"),
        (0, "Right"),
    ]
    assert found.item("Right").expanded == "false"


def test_most_open(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that only the first `MAX_OPEN` open nodes are taken, each once, but for one opened in another's place.

    That's the last that isn't above it, so that it shows.
    """
    monkeypatch.setattr(browl.trees, "MAX_OPEN", 2)
    found = tree(client, [*opened("Top", "Top", "Left", "Right"), ("place", "t-0")])
    assert found.inputs == opened("Top", "Left")
    right = tree(client, query(found.item("Right").toggle or ""))
    assert right.inputs == opened("Top", "Right")
    bottom = tree(client, query(right.item("Bottom").toggle or ""))
    assert bottom.inputs == right.inputs  # as deep as nodes can be open
    monkeypatch.setattr(browl.trees, "MAX_OPEN", 3)
    found = tree(client, opened("Left", "Top", "Right"))
    assert tree(client, query(found.item(GROUP).toggle or "")).inputs == opened("Top", "Left", "Alias")


def test_read_children_order(client: TestClient) -> None:
    """Check that children come by display name, case-insensitively, then IRI, from an offset."""
    with closing(connect(make_settings(), 1)) as connection:
        ids = node_ids(connection, EntityType.CLASS, [ex("Left"), ex("Big")])
        left = read_node(connection, EntityType.CLASS, ids[ex("Left")], "_browl", "/root")
        big = read_node(connection, EntityType.CLASS, ids[ex("Big")], "_browl", "")
        assert left is not None and big is not None
        page = read_children(connection, EntityType.CLASS, left, "_browl", "/root")
        assert [(node.link.name, node.link.href) for node in page.nodes] == [
            ("Alias", "/root/Alias"),
            ("Bottom", "/root/Bottom"),
        ]
        page = read_children(connection, EntityType.CLASS, big, "_browl", "", offset=1245, limit=3)
        assert ([node.link.name for node in page.nodes], page.offset, page.end, page.total) == (
            [kid(1245), kid(1246), kid(1247)],
            1245,
            1248,
            KIDS,
        )
        roots = read_children(connection, EntityType.CLASS, None, "_browl", "")
        assert [(node.link.name, node.children, node.descendants) for node in roots.nodes] == [
            ("Free", 0, 0),
            ("Top", 3, 1257),
        ]


def test_child_index_ties(app: FastAPI) -> None:
    """Check that a node's index among its siblings is its place on their pages, across a page, for tied names."""
    names = {f"a{index:04}": f"a{index:04}" for index in range(CHILD_PAGE - 2)}
    names |= {
        "t1": "Tie",
        "t0": "tie",
        "t2": "TIE",
        "t3": "Tie",
        "t4": "tIe",
    }  # tied, or by case, so by IRI: 499 to 503
    names |= {"t5": "Tiara", "u": "tie ", "z": "Z"}
    entities = [(ex(name), EntityType.CLASS) for name in [*names, "P"]]
    edges = [(ex(name), SUB_CLASS, ex("P")) for name in names]
    stage = derived_stage(entities, names={ex(name): (label, None) for name, label in names.items()}, edges=edges)
    with loaded(app, stage), closing(connect(make_settings(), 1)) as connection:
        ids = node_ids(connection, EntityType.CLASS, [ex("P"), *(ex(name) for name in names)])
        parent = read_node(connection, EntityType.CLASS, ids[ex("P")], "_browl", "")
        assert parent is not None
        pages = [
            read_children(connection, EntityType.CLASS, parent, "_browl", "", offset) for offset in (0, CHILD_PAGE)
        ]
        order = [node.link.iri for page in pages for node in page.nodes]
        assert order[CHILD_PAGE - 2 : CHILD_PAGE + 5] == [
            ex(name) for name in ("t5", "t0", "t1", "t2", "t3", "t4", "u")
        ]
        indices = [child_index(connection, EntityType.CLASS, ids[ex("P")], ids[iri]) for iri in order]
        assert indices == list(range(len(names)))


NESTED = CHILD_PAGE + 20
"""How many nodes each wide list of `nested_stage` has, 520: more than a page."""


def nested_stage() -> object:
    """Return a stage with three wide lists of classes, `NESTED` each, one in another, named by IRI.

    The roots `r000` to `r519`, `k000` to `k519` under `r510`, and `m000` to `m519` under `k505`. `m515` is also under
    `r001` and `z`, so its first parent, by name, is `k505`; `z` is a root after the others.
    """
    lists = {letter: [f"{letter}{n:03}" for n in range(NESTED)] for letter in "rkm"}
    names = [*itertools.chain(*lists.values()), "z"]
    edges = [(ex(name), SUB_CLASS, ex("r510")) for name in lists["k"]]
    edges += [(ex(name), SUB_CLASS, ex("k505")) for name in lists["m"]]
    edges += [(ex("m515"), SUB_CLASS, ex(parent)) for parent in ("r001", "z")]
    entities = [(ex(name), EntityType.CLASS) for name in names]
    return derived_stage(entities, names={ex(name): (name, None) for name in names}, edges=edges)


@pytest.fixture
def nested(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app with `nested_stage`'s classes."""
    with loaded(app, nested_stage()) as test_client:
        yield test_client


MARKED = re.compile(r'id="([^"]+)" href="[^"]*" class="tree-current" aria-current="location"')


def show(name: str) -> list[tuple[str, str]]:
    """Return the query parameter that shows a node, by name."""
    return [("show", ex(name))]


@pytest.mark.parametrize(
    ("name", "opens", "ids"),
    [
        ("Free", (), ["t-0"]),
        ("Top", (), ["t-1"]),
        ("Bottom", ("Top", "Left"), ["t-1-1-1"]),  # under its first parent, not Right
        ("Deep", ("Top", "Left", "Bottom"), ["t-1-1-1-0"]),
        ("Alias3", ("Top", "Left"), ["t-1-1-0"]),  # a member of a group: its node
    ],
)
def test_show(client: TestClient, name: str, opens: tuple[str, ...], ids: list[str]) -> None:
    """Check that `show=` alone opens a node's ancestors, along first parents, and marks it, where the page scrolls."""
    response = fetch(client, show(name))
    assert response.headers["X-Robots-Tag"] == "noindex"
    found = Tree(response.text)
    assert found.shown() == tree(client, opened(*opens)).shown()
    assert MARKED.findall(response.text) == ids
    assert re.search(rf'id="{ids[0]}"[^>]*><span id="shown">', response.text)
    assert response.text.count('id="shown"') == 1
    if opens:  # a toggle says what's open, so an ancestor can be closed
        assert found.inputs == [*opened(*opens), *show(name)]
        top = tree(client, query(found.item("Top").toggle or ""))
        assert (top.item("Top").expanded, top.inputs) == ("false", show(name))
        assert tree(client, query(top.item("Top").toggle or "")).inputs == [*opened("Top"), *show(name)]
        right = tree(client, query(found.item("Right").toggle or ""))
        assert (right.item("Right").expanded, right.item(found.item("Left").text).expanded) == (
            "true",
            found.item("Left").expanded,
        )


def test_show_unknown(client: TestClient) -> None:
    """Check that `show=` naming no node, e.g. after a new load, shows the tree as it opens."""
    found = tree(client, show("Nope"))
    assert found.shown() == [(0, "Free"), (0, "Top")]
    assert query(found.item("Top").toggle or "") == opened("Top")


def test_show_with_open(client: TestClient) -> None:
    """Check that with `open=`, `closed=` or `place=`, `show=` only marks the node, under each parent shown open."""
    page = fetch(client, [*opened("Top", "Left", "Right"), *show("Bottom")]).text
    assert MARKED.findall(page) == ["t-1-1-1", "t-1-2-0"]
    assert page.count('id="shown"') == 1
    for params in ([("open", "")], [("place", "t-1")], [("closed", ex("Top"))]):
        assert tree(client, [*params, *show("Bottom")]).shown() == [(0, "Free"), (0, "Top")]


def test_show_in_fragment(client: TestClient) -> None:
    """Check that a fragment of a page with `show=` marks the node too, with no second element of the page's id."""
    top = tree(client, [("open", ""), *show("Left")]).item("Top")
    page = client.get(top.load or "").text
    assert MARKED.findall(page) == ["t-1-1"]
    assert 'id="shown"' not in page
    assert ("show", ex("Left")) in query(Tree(page).item("Right").load or "")


def test_show_in_added_page(nested: TestClient) -> None:
    """Check that "Show the remaining 20" marks the node in what it adds, or without JS, in the page it loads (S9)."""
    found = tree(nested, [*opened("r510"), ("place", "t-510-0"), *show("k505")])
    more = next(item for item in found.items if item.text.startswith("Show the remaining") and item.depth == 1)
    assert MARKED.findall(nested.get(more.load or "").text) == ["t-510-505"]
    assert MARKED.findall(fetch(nested, query(more.href)).text) == ["t-510-505"]


def test_show_under_several_parents(app: FastAPI) -> None:
    """Check that of a node's copies shown, the page scrolls to the one under its first parents, not the first shown.

    `m` is under `z`, and first by name, under `p`, which is under `z` after it.
    """
    edges = [(ex(child), SUB_CLASS, ex(parent)) for child, parent in (("m", "z"), ("p", "z"), ("m", "p"))]
    stage = derived_stage(
        [(ex(name), EntityType.CLASS) for name in "mpz"], names={ex(name): (name, None) for name in "mpz"}, edges=edges
    )
    with loaded(app, stage) as client:
        page = fetch(client, show("m")).text
    assert MARKED.findall(page) == ["t-0-0", "t-0-1-0"]
    assert re.findall(r'id="([^"]+)"[^>]*><span id="shown">', page) == ["t-0-1-0"]


def test_show_past_most_ancestors(nested: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that `show=` for a node too deep for its path to reach a root (`MAX_ANCESTORS`) shows the tree's start."""
    monkeypatch.setattr(browl.hierarchy, "MAX_ANCESTORS", 1)
    found = tree(nested, show("m515"))
    assert found.items[0].text == "r000"
    assert found.inputs == show("m515")
    assert "true" not in {item.expanded for item in found.items}


def test_show_past_first_pages(nested: TestClient) -> None:
    """Check that each list down to the node shows the page that holds the node on its path, here all three's second."""
    page = fetch(nested, show("m515")).text
    found = Tree(page)
    assert MARKED.findall(page) == ["t-510-505-515"]
    assert next(item.id for item in found.items if item.id is not None) == "t-500"
    names = [item.text for item in found.items if item.id is not None]
    assert names[:12] == [*(f"r{n}" for n in range(500, 511)), "k500"]
    assert found.inputs == [*opened("r510", "k505"), *show("m515")]
    after = tree(nested, query(found.item("k505").toggle or ""))
    assert (after.item("k505").expanded, after.item("k505").id) == ("false", "t-510-505")
    # Other pages keep the pages of the lists above.
    previous = next(item for item in found.items if item.text.startswith("Show the first") and item.depth == 2)
    assert query(previous.href)[-1] == ("place", "t-510-505-0")
    assert tree(nested, query(previous.href)).item("m000").id == "t-510-505-0"


def test_roots_page_kept(nested: TestClient) -> None:
    """Check that a toggle on a later page of roots keeps that page (S4)."""
    more = tree(nested).items[-1]
    found = tree(nested, query(more.href))
    for expanded in ("true", "false"):
        found = tree(nested, query(found.item("r510").toggle or ""))
        assert found.item("r510").expanded == expanded
        assert next(item.text for item in found.items if item.id is not None) == "r500"


def test_page_size_grows_with_rows(app: FastAPI) -> None:
    """Check that a page names each open node a few times, however many rows and open nodes it has, however deep (S1).

    `d` has a chain below it, and the roots `r…` a child each.
    """
    count = 60
    edges = [(f"d{n:03}", SUB_CLASS, f"d{n - 1:03}") for n in range(1, count + 1)]
    edges += [(f"c{n:03}", SUB_CLASS, f"r{n:03}") for n in range(count)]
    names = sorted({name for child, _, parent in edges for name in (child, parent)})
    stage = derived_stage(
        [(ex(name), EntityType.CLASS) for name in names],
        names={ex(name): (f"node {name}", None) for name in names},
        edges=[(ex(child), relation, ex(parent)) for child, relation, parent in edges],
    )
    with loaded(app, stage) as client:
        for letter, others in (("d", "r"), ("r", "d")):
            params = [*opened(*(f"{letter}{n:03}" for n in range(count))), ("place", "t-0")]
            page = fetch(client, params).text
            assert page.count('aria-expanded="true"') == count, others
            for _, iri in params[:-1]:
                assert page.count(iri) + page.count(urllib.parse.quote(iri, safe="")) <= 3, letter


def test_place_no_longer_there(nested: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a place whose indices don't fit, e.g. after a new load, gives first pages from there on."""
    opens = opened("r510", "k505")
    found = tree(nested, [*opens, ("place", "t-510-9999-3")])
    assert (found.items[1].text, found.item("k000").id) == ("r500", "t-510-0")
    assert tree(nested, [*opens, ("place", "t-9999")]).items[0].text == "r000"
    assert tree(nested, [*opens, ("place", "t-510-3-3")]).item("k003").id == "t-510-3"  # a leaf
    monkeypatch.setattr(browl.trees, "MAX_SHOWN", 1)  # so that the form keeps what's there of the places
    for place in ("t-9999", "t-510-4"):
        found = tree(nested, [("place", "t-510-3"), ("place", place)])
        assert found.inputs == [("place", "t-510")]  # closed
        assert tree(nested, found.inputs).shown() == found.shown()


def test_place_has_room_first(nested: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the lists down to a place, or a shown entity, have room before others, which have what they leave."""
    opens, place = opened("z", "r510", "k505"), ("place", "t-510-505-515")
    for most, is_open in ((61, "false"), (62, "true")):  # 21 roots from r500, and 20 each from k500 and m500
        monkeypatch.setattr(browl.trees, "MAX_SHOWN", most)
        for each in ([*opens, place], [*show("m515"), *opens], [*show("m515"), *opens, place]):
            found = tree(nested, each)
            assert (found.item("m515").id, found.item("z").expanded) == ("t-510-505-515", is_open)


def classes_stage(names: Sequence[str], edges: Sequence[tuple[str, str]]) -> object:
    """Return a stage with these classes, named by IRI, and these edges, each a child and its parent."""
    return derived_stage(
        [(ex(name), EntityType.CLASS) for name in names],
        names={ex(name): (name, None) for name in names},
        edges=[(ex(child), SUB_CLASS, ex(parent)) for child, parent in edges],
    )


def broad_stage() -> object:
    """Return a stage with two wide lists of classes, named by IRI, and in the middle of each, a node with children.

    `a` has the children `c000` to `c299`, `c150` has `e0` to `e2`, `b` has `d0000` to `d1249`, and `d0700` has `f`.
    """
    edges = [(f"c{n:03}", "a") for n in range(300)] + [(f"d{n:04}", "b") for n in range(1_250)]
    edges += [*((f"e{n}", "c150") for n in range(3)), ("f", "d0700")]
    return classes_stage(["a", "b", *(child for child, _ in edges)], edges)


@pytest.fixture
def broad(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app with `broad_stage`'s classes."""
    with loaded(app, broad_stage()) as test_client:
        yield test_client


WIDE_ROOTS = [f"r{n:03}" for n in range(300)]
"""The roots of `wide_roots_stage` and `full_stage`: more than a cut list shows, and fewer than a page."""


def wide_roots_stage() -> object:
    """Return a stage with the roots `WIDE_ROOTS`, three of them with children.

    `r010` has `a0` to `a2`, `r100` has `d0000` to `d1249`, and `r290` has `z0`, `z1` and `a1`.
    """
    edges = [*((f"a{n}", "r010") for n in range(3)), *((f"d{n:04}", "r100") for n in range(1_250))]
    edges += [(child, "r290") for child in ("a1", "z0", "z1")]
    return classes_stage([*WIDE_ROOTS, *dict.fromkeys(child for child, _ in edges)], edges)


@pytest.fixture
def wide_roots(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app with `wide_roots_stage`'s classes."""
    with loaded(app, wide_roots_stage()) as test_client:
        yield test_client


FULL_KIDS = 60
"""How many children each of `full_stage`'s roots has, the same."""

FULL_OPEN = 79
"""How many of its roots open before a page shows `MAX_SHOWN` nodes: 78 make 4,980."""


def full_stage() -> object:
    """Return a stage with the roots `WIDE_ROOTS`, each with the same `FULL_KIDS` children, `k00` and on."""
    kids = [f"k{n:02}" for n in range(FULL_KIDS)]
    return classes_stage([*WIDE_ROOTS, *kids], [(each, root) for root in WIDE_ROOTS for each in kids])


def open_ids(found: Tree) -> list[str | None]:
    """Return the element ids of the nodes shown open, in order."""
    return [item.id for item in found.items if item.expanded == "true" and not item.hidden]


@pytest.mark.parametrize(
    ("extra", "names", "roots"),
    [
        ([], ("r010", "r100", "r290"), WIDE_ROOTS),
        (show("r005"), ("r010", "r100", "r290"), WIDE_ROOTS),
        ([*show("a1"), ("place", "t-100-0")], ("r010", "r100"), WIDE_ROOTS[:150]),  # 50, and 100 added
    ],
    ids=["none", "root", "child"],
)
def test_place_cuts_nothing(
    wide_roots: TestClient, extra: list[tuple[str, str]], names: Sequence[str], roots: Sequence[str]
) -> None:
    """Check that, without JS, "Show the next 500" keeps the nodes open, and the entity, whose own list isn't cut (F1).

    Only the lists of the entity's ancestors are: here, for `a1`, its first parent `r010`'s, the roots.
    """
    found = tree(wide_roots, [*opened(*names), *extra])
    more = next(item for item in level(found, 1) if item.id is None)
    assert more.text == "Show the next 500 (501–1,000 of 1,250)"
    after = tree(wide_roots, query(more.href))
    assert after.item("d0500").id == "t-100-500"
    for each in (found, after, tree(wide_roots, after.inputs)):
        assert open_ids(each) == [f"t-{int(name[1:])}" for name in names]
        assert [item.text for item in level(each, 0) if item.id] == roots


def test_place_near_most_shown(app: FastAPI) -> None:
    """Check that near `MAX_SHOWN`, a place costs no open nodes, and the form keeps it (F1)."""
    names = WIDE_ROOTS[: 3 * (FULL_OPEN + 1) : 3]  # one too many
    with loaded(app, full_stage()) as client:
        for place in ("t-0", "t-120-30", f"t-{WIDE_ROOTS.index(names[-1])}-30"):
            at = tree(client, [*opened(*names), ("place", place)])
            assert len(open_ids(at)) == FULL_OPEN
            assert len(level(at, 0)) == len(WIDE_ROOTS)
            assert place in {item.id for item in at.items}
            assert tree(client, at.inputs).shown() == at.shown()


def level(found: Tree, depth: int) -> list[Item]:
    """Return the items at a depth, in order."""
    return [item for item in found.items if item.depth == depth]


@pytest.mark.parametrize(
    ("name", "first", "last", "labels"),
    [
        ("e1", "c125", "c174", ["Show the previous 50 (76–125 of 300)", "Show the next 50 (176–225 of 300)"]),
        ("f", "d0675", "d0724", ["Show the previous 50 (626–675 of 1,250)", "Show the next 50 (726–775 of 1,250)"]),
    ],
)
def test_ancestors_siblings_cut(broad: TestClient, name: str, first: str, last: str, labels: list[str]) -> None:
    """Check that a list above a shown entity's shows 50 nodes around the path, and its controls say what's left out."""
    found = tree(broad, show(name))
    previous, *shown, more = level(found, 1)
    assert (shown[0].text, shown[-1].text, len(shown)) == (first, last, browl.trees.MAX_PATH_SIBLINGS)
    assert [previous.text, more.text] == labels
    # The page is the same loaded again by its form's address, and as another node opens.
    assert tree(broad, found.inputs).shown() == found.shown()
    [other] = [item for item in level(found, 0) if item.expanded == "false"]
    after = tree(broad, query(other.toggle or ""))
    assert after.item(other.text).expanded == "true"
    others = f"{other.id}-"
    assert [item.id for item in after.items if item.id and not item.id.startswith(others)] == [
        item.id for item in found.items if item.id
    ]


def test_own_list_not_cut(broad: TestClient) -> None:
    """Check that a shown entity's own list shows its whole page, and so do lists opened with no place."""
    names = [f"c{n:03}" for n in range(300)]
    assert [item.text for item in level(tree(broad, show("c150")), 1)] == names
    found = tree(broad, opened("a", "c150"))
    assert ([item.text for item in level(found, 1)], found.inputs) == (names, opened("a", "c150"))


def claimed(control: Item) -> list[str]:
    """Return the names, in `broad_stage`'s `b`, of the nodes a paging control's label says it shows."""
    found = re.search(r"([\d,]+) \(([\d,]+)–([\d,]+)", control.text)
    assert found is not None
    count, first, last = (int(number.replace(",", "")) for number in found.groups())
    assert count == last - first + 1
    return [f"d{n:04}" for n in range(first - 1, last)]


def controls(items: Sequence[Item]) -> tuple[Item | None, Item | None]:
    """Return the paging controls before and after a list's items; None for one it lacks."""
    return items[0] if items[0].id is None else None, items[-1] if items[-1].id is None else None


@pytest.mark.parametrize(
    ("after", "steps", "labels"),
    [
        (False, 14, ["Show the previous 50 (626–675 of 1,250)", "Show the first 25 (1–25)"]),
        (True, 11, ["Show the next 50 (726–775 of 1,250)", "Show the remaining 25 (1,226–1,250)"]),
    ],
    ids=["previous", "next"],
)
def test_cut_list_fragments(broad: TestClient, after: bool, steps: int, labels: list[str]) -> None:
    """Check that a cut list's controls, and those of the fragments they add, add 50 nodes each, up to its end."""
    control = controls(level(tree(broad, show("f")), 1))[after]
    texts = []
    while control is not None:
        texts.append(control.text)
        items = Tree(fetch(broad, query(control.load or "")).text).items
        assert [item.text for item in items if item.id] == claimed(control)
        assert controls(items)[not after] is None
        control = controls(items)[after]
    assert (len(texts), texts[0], texts[-1]) == (steps, *labels)


@pytest.mark.parametrize("width", [50, 12], ids=["wide", "narrow"])  # narrow, as on a deep path
def test_cut_list_without_js(broad: TestClient, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    """Check that, without JS, a cut list's controls show what they say, 50 nodes at a time, to each end and back.

    The path to the entity stays shown until they're over a page's nodes away, and the list stays cut.
    """
    monkeypatch.setattr(browl.trees, "MAX_PATH_SIBLINGS", width)
    found = tree(broad, show("f"))
    is_open = True  # the node above the entity, which a page that doesn't show it leaves out of its form
    for after, last in ((True, "d1249"), (False, "d0000"), (True, "d1249")):
        while (control := controls(level(found, 1))[after]) is not None:
            names = claimed(control)
            assert len(names) == browl.trees.CUT_PAGE or names[-1 if after else 0] == last
            found = tree(broad, query(control.href))
            shown = [item.text for item in level(found, 1) if item.id]
            assert set(names) <= set(shown)
            assert len(shown) <= CHILD_PAGE
            is_open = is_open and "d0700" in shown
            assert [item.text for item in level(found, 2)] == (["f"] if is_open else [])
            assert tree(broad, found.inputs).shown() == found.shown()  # loaded again
        assert [item.text for item in level(found, 1) if item.id][-1 if after else 0] == last


@pytest.mark.parametrize(
    ("place", "first", "last"),
    [
        ("t-1-760", 675, 775),
        ("t-1-590", 575, 725),
        ("t-1-1174", 675, 1175),  # as many as a page shows
        ("t-1-1175", 725, 1225),  # too far to show the entity too
    ],
)
def test_cut_list_extended_to_place(broad: TestClient, place: str, first: int, last: int) -> None:
    """Check that a list cut around the path to an entity is extended to a second place, and stays cut."""
    params = [*opened("b", "d0700"), *show("f"), ("place", place)]
    found = tree(broad, params)
    items = level(found, 1)
    assert [item.text for item in items if item.id] == [f"d{n:04}" for n in range(first, last)]
    assert [len(claimed(control)) for control in controls(items) if control] == [50, min(50, 1_250 - last)]
    assert found.inputs[-1] == params[-1]


@pytest.mark.parametrize(("place", "after"), [("t-1-200", True), ("t-1-1200", False)], ids=["next", "previous"])
def test_cut_list_without_js_across_path(
    broad: TestClient, monkeypatch: pytest.MonkeyPatch, place: str, after: bool
) -> None:
    """Check that, without JS, a control shows what it says where that's the path's part, of under 50, and beyond it."""
    monkeypatch.setattr(browl.trees, "MAX_PATH_SIBLINGS", 12)
    found = tree(broad, [*opened("b"), *show("f"), ("place", place)])
    control = controls(level(found, 1))[after]
    assert control is not None
    names = claimed(control)
    assert "d0700" in names
    assert set(names) <= {item.text for item in tree(broad, query(control.href)).items}


def test_cut_list_extended_whole(wide_roots: TestClient) -> None:
    """Check that a cut list extended to all its nodes stays so as others open, though the entity's hidden (F3)."""
    found = tree(wide_roots, show("a1"))
    found = tree(wide_roots, query(found.item("r010").toggle or ""))
    while (control := controls(level(found, 0))[1]) is not None:
        assert len(level(found, 0)) % browl.trees.CUT_PAGE == 1  # with the control
        found = tree(wide_roots, query(control.href))
    for name in ("r290", "r100"):
        found = tree(wide_roots, query(found.item(name).toggle or ""))
        assert found.item(name).expanded == "true"
        assert [item.text for item in level(found, 0)] == WIDE_ROOTS


def test_shown_list_same_in_fragment(broad: TestClient) -> None:
    """Check that opening a shown entity's ancestor in place shows the part of its list that a page would (F1)."""
    found = tree(broad, [("open", ""), *show("f")])
    items = Tree(fetch(broad, query(found.item("b").load or "")).text).items
    whole = tree(broad, query(found.item("b").toggle or ""))
    assert [(item.id, item.text) for item in items] == [(item.id, item.text) for item in level(whole, 1)]
    assert controls(items)[0] is not None and controls(items)[1] is not None


def test_uncut_list_adds_pages(broad: TestClient) -> None:
    """Check that the controls of a list that isn't cut, and its fragments', show 500 nodes, beside one that is."""
    found = tree(broad, [*opened("a", "b", "c150"), *show("e1")])
    assert controls(level(found, 1))[0] is not None  # the cut list's
    more = level(found, 1)[-1]
    assert more.text == "Show the next 500 (501–1,000 of 1,250)"
    items = Tree(fetch(broad, query(more.load or "")).text).items
    assert [item.text for item in items if item.id] == claimed(more)
    assert items[-1].text == "Show the remaining 250 (1,001–1,250)"


def test_path_rows_bounded(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a deep path's lists show at most `MAX_PATH_ROWS` in all, and that only the nodes shown are read."""
    levels, wide = 30, 60
    names = [f"n{level:02}{n:02}" for level in range(levels) for n in range(wide)]
    middle = [f"n{level:02}30" for level in range(levels)]
    edges = [(name, middle[int(name[1:3]) - 1]) for name in names if not name.startswith("n00")]
    stage = derived_stage(
        [(ex(name), EntityType.CLASS) for name in names],
        names={ex(name): (name, None) for name in names},
        edges=[(ex(child), SUB_CLASS, ex(parent)) for child, parent in edges],
    )
    read: list[str] = []

    def recorded(*args: Any) -> ChildPage:
        page = read_children(*args)
        read.extend(node.link.iri for node in page.nodes)
        return page

    monkeypatch.setattr(browl.trees, "read_children", recorded)
    with loaded(app, stage) as client:
        for rows, each in ((1_000, 17), (500, 10)):  # 500 / 29, and the fewest
            monkeypatch.setattr(browl.trees, "MAX_PATH_ROWS", rows)
            read.clear()
            found = tree(client, show(middle[-1]))
            shown = [item for item in found.items if item.id is not None]
            assert [sum(item.depth == depth for item in shown) for depth in range(levels)] == [each] * 29 + [wide]
            assert sorted(read) == sorted(ex(item.text) for item in shown)
        # With no entity, no list is cut, so `MAX_SHOWN` bounds the lists down to a place.
        monkeypatch.setattr(browl.trees, "MAX_SHOWN", 5 * wide)
        found = tree(client, [*opened(*middle[:-1]), ("place", "t" + "-30" * levels)])
        assert [len(level(found, depth)) for depth in range(6)] == [wide] * 5 + [0]


def test_place_read_bounded(nested: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the lists down to a `place=` are followed only until `MAX_CHILDREN_READ`, whatever `open=` names."""
    monkeypatch.setattr(browl.trees, "MAX_CHILDREN_READ", 2 * NESTED + 1)  # the roots and k000 on
    found = tree(nested, [*opened("r510", "k505"), ("place", "t-510-505-515")])
    assert found.inputs[:-1] == opened("r510")
    assert (found.item("k505").id, found.item("k505").expanded) == ("t-510-505", "false")


def test_show_bounded(nested: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a path past `MAX_OPEN` or `MAX_CHILDREN_READ` is shown as far as it goes."""
    for limit, value in (("MAX_OPEN", 1), ("MAX_CHILDREN_READ", 2 * NESTED + 1)):
        with monkeypatch.context() as patch:
            patch.setattr(browl.trees, limit, value)
            found = tree(nested, show("m515"))
            assert (found.item("k505").id, found.item("k505").expanded) == ("t-510-505", "false")


def test_first_path(client: TestClient) -> None:
    """Check that a node's path goes up its first parents, by name, to a root."""
    with closing(connect(make_settings(), 1)) as connection:
        names = ("Top", "Left", "Bottom", "Deep")
        ids = node_ids(connection, EntityType.CLASS, [ex(name) for name in names])
        path = first_path(connection, EntityType.CLASS, ids[ex("Deep")])
    assert path == [ids[ex(name)] for name in names]

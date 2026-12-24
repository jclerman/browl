"""Tests for the property trees' usage counts (P-74, DESIGN.md §2.9 "Usage counts"): reading them, and their HTML."""

import asyncio
import logging
import re
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI

import browl.lookup
import browl.property_usages
import browl.trees
import browl.usage_tables
from browl.enums import EntityType
from browl.property_usages import PropertyUsages
from browl.usage_tables import table_path
from tests.helpers import TestClient, derived_stage, make_app, write_usage_counts
from tests.test_hierarchy_column import Column
from tests.test_trees import SUB_CLASS, SUB_PROPERTY, ex, fetch, loaded

pytestmark = pytest.mark.usefixtures("data_dir")

OBJECTS, DATA, NOTES = (f"/_browl/tree/{slug}-properties" for slug in ("object", "data", "annotation"))
PREPARING = "Usage counts are being prepared. Reload to see them."
FAILED = "Usage counts can't be shown just now."

COUNTS = {
    "part": (21_480, 58),
    "leaf": (174, 1),
    "single": (1, 0),
    "axioms": (3, 3),  # only property axioms refer to it
    "same1": (10, 2),
    "same2": (5, 0),
    "pun": (7, 0),
    "age": (2, 0),
    "note1": (40, 0),
    "Top": (900, 0),
}
"""Usages, and how many are property axioms; `none` and `note2` have none."""
SHOWN = {
    "part": ("21,422 uses", "21,422 usages (not counting 58 property axioms)"),
    "leaf": ("173 uses", "173 usages (not counting 1 property axiom)"),
    "single": ("1 use", "1 usage"),
    "axioms": None,
    "none": None,
    "same1": ("13 uses", "13 usages across 2 equivalent properties (not counting 2 property axioms)"),
    "pun": ("7 uses", "7 usages"),
}
"""What each object property's node shows, abbreviated and in full."""


def stage() -> object:
    """Return a stage that builds `part` over the other object properties, `age`, two notes, and the class `Top`.

    `same1` and `same2` are equivalent, each the other's sub-property. `pun` is a class too, whose
    `entity.id` comes first.
    """
    entities = [(ex("Top"), EntityType.CLASS), (ex("pun"), EntityType.CLASS)]
    objects = ["part", "leaf", "single", "axioms", "none", "same1", "same2", "pun"]
    entities += [(ex(name), EntityType.OBJECT_PROPERTY) for name in objects]
    entities += [(ex("age"), EntityType.DATA_PROPERTY)]
    entities += [(ex(name), EntityType.ANNOTATION_PROPERTY) for name in ("note1", "note2")]
    edges = [(ex(name), SUB_PROPERTY, ex("part")) for name in objects[1:]]
    edges += [(ex("same1"), SUB_PROPERTY, ex("same2")), (ex("same2"), SUB_PROPERTY, ex("same1"))]
    edges += [(ex("pun"), SUB_CLASS, ex("Top"))]
    names: dict[str, tuple[str | None, str | None]] = {ex(each): (each, None) for each in (*COUNTS, "none", "note2")}
    return derived_stage(entities, ex("onto"), names=names, edges=edges)  # no page is cached without an ontology


@pytest.fixture
def app() -> FastAPI:
    """Return an app that caches pages."""
    return make_app(settings={"PAGE_CACHE_SIZE": 10})


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, its usage table not built."""
    with loaded(app, stage()) as test_client:
        yield test_client


def start(client: TestClient) -> None:
    """Have the app find its generation's usage table, or build it, and wait for that to end."""
    tables = client.app.state.usage_tables
    client.call(tables.start, client.app.state.jobs.state.ready_generation, ())
    client.call(tables.wait)


@pytest.fixture
def counted(client: TestClient) -> TestClient:
    """Return the test client, once its usage table is ready, with `COUNTS`."""
    write_usage_counts(client.app, {ex(name): counts for name, counts in COUNTS.items()})
    start(client)
    assert client.app.state.usage_tables.state(client.app.state.jobs.state.ready_generation) == "ready"
    return client


def usages(page: str) -> dict[str, tuple[str, str] | None]:
    """Return what each node's usage cell shows, abbreviated and in full, without its dot, by local name.

    A node without a cell is left out; one with an empty cell has None. It checks each item's description too.
    """
    found: dict[str, tuple[str, str] | None] = {}
    items = re.split(r'(?=<li role="none")', page)[1:]
    for item in items:
        link = re.search(r'<a role="treeitem"[^>]*?>', item, re.DOTALL)
        assert link is not None
        href, id_ = (re.search(rf'{name}="([^"]*)"', link[0]) for name in ("href", "id"))
        cell = re.search(r'<span class="tree-counts tree-usages"([^>]*)>(.*?)</span>\s*(?=<ul|</li|$)', item, re.DOTALL)
        described = re.search(r'aria-describedby="([^"]*)"', link[0])
        ids = described[1].split() if described else []
        if href is None or id_ is None or cell is None:
            assert not any(each.endswith("-u") for each in ids)
            continue
        texts = [re.sub(r"<[^>]*>", "", each).strip() for each in re.split(r'(?=<span class="tree-full")', cell[2])]
        name = href[1].rpartition("/")[2]
        text = [" ".join(each.split()).removeprefix("· ") for each in texts]
        found[name] = (text[0], text[1]) if text[0] else None
        assert (f"{id_[1]}-u" in ids) == (found[name] is not None) == (f'id="{id_[1]}-u"' in cell[1])
        assert all(f'id="{each}"' in item for each in ids)
    return found


def notes(page: str) -> list[str]:
    """Return the texts of a page's notes on its usage counts."""
    found = re.findall(r'<p class="note tree-usages-note">(.*?)</p>', page, re.DOTALL)
    return [" ".join(re.sub(r"<[^>]*>", "", each).split()) for each in found]


def without_notes(page: str) -> str:
    """Return a page without its notes on its usage counts, whitespace collapsed."""
    return " ".join(re.sub(r'<p class="note tree-usages-note">.*?</p>', "", page, flags=re.DOTALL).split())


def test_tree_page(counted: TestClient) -> None:
    """Check each property's exact count, leaves', a group's sum, and none for none, or only property axioms.

    The tree has the most of any in the hierarchy.
    """
    page = counted.get(OBJECTS).text  # its lone root is open
    assert usages(page) == SHOWN
    assert "--most-usages: 21422" in page
    assert notes(page) == []


def test_most_beyond_shown(counted: TestClient) -> None:
    """Check that the most is the whole hierarchy's, though its nodes are closed, and a group's sum counts."""
    write_usage_counts(counted.app, {ex("part"): (9, 0), ex("same1"): (10, 0), ex("same2"): (5, 1)})
    counted.app.state.usage_tables._reader = None  # which has the other file open
    page = fetch(counted, [("closed", ex("part"))], OBJECTS).text
    assert usages(page) == {"part": ("9 uses", "9 usages")}
    assert "--most-usages: 14" in page


def test_flat_lists(counted: TestClient) -> None:
    """Check that the other property trees have counts, flat lists included."""
    assert usages(counted.get(DATA).text) == {"age": ("2 uses", "2 usages")}
    page = counted.get(NOTES).text
    assert usages(page) == {"note1": ("40 uses", "40 usages"), "note2": None}
    assert "--most-usages: 40" in page


def test_fragments(counted: TestClient) -> None:
    """Check that a node's children fetched on their own have their counts."""
    page = fetch(counted, [("node", ex("part")), ("at", "t-0")], OBJECTS).text
    assert usages(page) == {name: shown for name, shown in SHOWN.items() if name != "part"}
    column = fetch(counted, [("node", ex("part")), ("at", "ho-0")], OBJECTS).text
    assert usages(column) == usages(page)


def test_column(counted: TestClient) -> None:
    """Check that a property's hierarchy column has counts, and a punned IRI's class's tree none."""
    column = Column(counted.get("/leaf").text)
    assert usages(column.html) == {name: SHOWN[name] for name in ("part", "leaf")}
    classes, objects = Column(counted.get("/pun").text).trees
    assert usages(classes) == {}
    assert usages(objects) == {name: SHOWN[name] for name in ("part", "pun")}


def test_class_trees_none(counted: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that class trees have no counts, and read none."""

    async def never(*args: object) -> None:
        raise AssertionError("read")

    monkeypatch.setattr(browl.property_usages, "read_property_usages", never)
    monkeypatch.setattr(browl.trees, "read_property_usages", never)
    monkeypatch.setattr(browl.lookup, "read_property_usages", never)
    for path in ("/_browl/tree/classes", f"/_browl/tree/classes?node={ex('Top')}&at=t-1", "/Top"):
        response = counted.get(path)
        assert response.status_code == 200
        assert "usages" not in response.text.partition("<main")[2]


def test_api_unchanged(client: TestClient) -> None:
    """Check that the JSON API gives the same nodes with the usage table as without."""
    paths = ["/_browl/api/v1/tree/object-properties/roots", f"/_browl/api/v1/entity/children?iri={ex('part')}"]
    before = [client.get(path).json() for path in paths]
    write_usage_counts(client.app, {ex("part"): (9, 0)})
    start(client)
    after = [client.get(path) for path in paths]
    assert [each.status_code for each in after] == [200, 200]
    assert [each.json() for each in after] == before
    assert "usage" not in "".join(each.text for each in after)


def corrupt(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the ready table a file that isn't a database."""
    tables = client.app.state.usage_tables
    table_path(tables.data_dir, client.app.state.jobs.state.ready_generation).write_bytes(b"garbage" * 1000)


def drop_counts(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every read of the counts fail."""
    monkeypatch.setattr(browl.property_usages, "_COUNTS", "SELECT * FROM missing WHERE entity IN (?)")


def hang(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every read of the table take forever."""

    async def forever(*args: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(client.app.state.usage_tables, "read", forever)
    monkeypatch.setattr(browl.property_usages, "READ_TIMEOUT_S", 0.01)


def crash(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every read of the table fail unforeseen."""

    async def fail(*args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(client.app.state.usage_tables, "read", fail)


PAGES = (OBJECTS, NOTES, "/leaf", f"{OBJECTS}?node={ex('part')}&at=t-0")


def expect_as_before(client: TestClient, note: str) -> None:
    """Check that property pages show all they do without counts, but for a note, which a fragment lacks."""
    for path in PAGES:
        response = client.get(path)
        assert response.status_code == 200, path
        assert notes(response.text) == ([] if "node=" in path else [note]), path
        assert usages(response.text) == {}, path
        assert "tree-usages" not in without_notes(response.text).replace("tree-usages.js", ""), path
    tree = client.get(OBJECTS).text
    assert "<span>6 descendants</span>" in tree
    assert tree.index("tree-usages-note") < tree.index('role="tree"')
    column = Column(client.get("/leaf").text)
    assert column.sections[0].parts[-2:] == ["hierarchy-box", "note tree-usages-note"]


def test_preparing(client: TestClient) -> None:
    """Check that until the table is ready, a note says so, linking to reload the page; then the counts show."""
    expect_as_before(client, PREPARING)
    assert '<a href="" data-reload>Reload</a>' in client.get(OBJECTS).text
    write_usage_counts(client.app, {ex("part"): (9, 0)})
    start(client)
    for path in (OBJECTS, "/leaf"):
        page = client.get(path).text
        assert notes(page) == []
        assert usages(page)["part"] == ("9 uses", "9 usages")


def test_build_not_awaited(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that pages are served while the table is built, without waiting for it."""

    async def endless(*args: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", endless)
    tables, generation = client.app.state.usage_tables, client.app.state.jobs.state.ready_generation
    client.call(tables.start, generation, ())
    assert tables.building(generation)
    expect_as_before(client, PREPARING)
    assert tables.building(generation)


def test_build_failed(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that if the table's build failed, a note says the counts can't be shown, with no link."""

    async def fail(*args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", fail)
    start(client)
    expect_as_before(client, FAILED)
    assert "data-reload" not in client.get(OBJECTS).text


@pytest.mark.parametrize("break_", [corrupt, drop_counts, hang, crash])
def test_unreadable(
    counted: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    break_: Callable[[TestClient, pytest.MonkeyPatch], None],
) -> None:
    """Check that pages show all but the counts if they can't be read, which is logged, and that none is cached."""
    break_(counted, monkeypatch)
    with caplog.at_level(logging.WARNING):
        expect_as_before(counted, FAILED)
    assert "usage" in caplog.text
    assert counted.app.state.page_cache.cache_info().currsize == 0


def test_cached_by_state(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a property's page is cached while the table isn't ready, and rendered afresh once it is, or failed.

    A class's page, which has no counts, stays cached.
    """
    cache = client.app.state.page_cache

    def hits(path: str) -> int:
        before = cache.cache_info().hits
        assert client.get(path).status_code == 200
        return int(cache.cache_info().hits - before)

    assert [hits(path) for path in ("/leaf", "/leaf", "/Top", "/Top")] == [0, 1, 0, 1]
    write_usage_counts(client.app, {ex("leaf"): (9, 0)})
    start(client)
    assert [hits(path) for path in ("/leaf", "/leaf", "/Top")] == [0, 1, 1]
    assert usages(Column(client.get("/leaf").text).html)["leaf"] == ("9 uses", "9 usages")
    monkeypatch.setattr(client.app.state.usage_tables, "failed", lambda generation: True)
    assert hits("/leaf") == 0


def test_not_cached_ready_meanwhile(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page isn't cached if the table's state changed as it rendered, either way."""

    async def ready(*args: object) -> PropertyUsages:
        return PropertyUsages("ready")

    monkeypatch.setattr(browl.lookup, "read_property_usages", ready)
    assert client.get("/leaf").status_code == 200
    assert client.app.state.page_cache.cache_info().currsize == 0

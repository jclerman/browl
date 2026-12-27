"""Tests for the usage table (P-27c): its build, its rows against the streamed usages, and its background lifecycle."""

import asyncio
import functools
import gc
import itertools
import os
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any

import httpx2
import pytest

import browl.precache.stage
import browl.precache.usage_table
import browl.usage_tab
import browl.usage_tables
import browl.usages
from browl.enums import UsageSource, UsageTableSource
from browl.fuseki import UNION_GRAPHS, FusekiClient, SparqlError
from browl.jobs import JobLock, JobState, NotCancelledError
from browl.pager import PageNotFoundError
from browl.precache.core import DerivedWriter
from browl.precache.keys import build_keys
from browl.precache.stage import HOOKS, on_thread
from browl.precache.usage_table import KINDS, PROPERTY_AXIOM_KINDS, Progress, UsageKind, fill_usage_table
from browl.rdf import IRI, OWL, RDF, RDFS, Literal
from browl.settings import Settings
from browl.usage_tab import UsageGroup, UsageTab, read_usage_tab, sorted_usages
from browl.usage_tables import (
    TableNotReadyError,
    TableStuckError,
    UsageTables,
    build_file,
    connect,
    derived_stamp,
    is_current,
    remove_others,
    table_path,
)
from browl.usages import (
    OneSubject,
    Usage,
    UsageCounts,
    UsageStore,
    count_usages,
    read_table_page,
    read_table_subjects,
    read_usages,
)
from tests.helpers import (
    WAIT_S,
    EndlessStatement,
    LocalRenderer,
    app_request,
    loaded,
    make_settings,
    ontology_ntriples,
    served_load,
    until,
)
from tests.helpers import connect as connect_derived

pytestmark = pytest.mark.anyio

NS = "http://example.org/axioms#"
OWL_CLASS = f"<{OWL}Class>"
RDF_TYPE = f"<{RDF}type>"


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    """Run the module's async tests and fixtures on asyncio, as the module-scoped fixtures need one backend."""
    return "asyncio"


@pytest.fixture(scope="module")
def ntriples(jvm: None) -> bytes:
    """Return the test ontology as N-Triples."""
    return ontology_ntriples()


@pytest.fixture(scope="module")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Settings]:
    """Yield settings with a data directory of the module's own, as `DATA_DIR` too."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATA_DIR", str(tmp_path_factory.mktemp("data")))
        yield make_settings()


@asynccontextmanager
async def with_table(store: UsageStore, settings: Settings) -> AsyncIterator[UsageStore]:
    """Yield a store whose usage table is built."""
    tables = UsageTables(settings.data_dir, store.sparql, build_keys(settings, HOOKS))
    try:
        await tables.start(store.generation, store.default_graphs)
        await tables.wait()
        assert not tables.failed(store.generation)
        yield UsageStore(store.sparql, store.derived, store.generation, store.default_graphs, tables)
    finally:
        await tables.close()


@pytest.fixture(scope="module")
async def plain(fuseki_url: str, ntriples: bytes, settings: Settings) -> AsyncIterator[UsageStore]:
    """Yield a store of the test ontology."""
    async with loaded(fuseki_url, settings, {None: ntriples}, ()) as found:
        yield found


@pytest.fixture
async def store(plain: UsageStore, settings: Settings) -> AsyncIterator[UsageStore]:
    """Yield the store of the test ontology with its usage table, built again if another test's build deleted it."""
    async with with_table(plain, settings) as tabled:
        yield tabled


def entity_iris(settings: Settings, store: UsageStore) -> list[str]:
    """Return the IRIs of the store's entities."""
    with closing(connect_derived(settings, store.generation)) as connection:
        return sorted({iri for (iri,) in connection.execute("SELECT iri FROM entity")})


async def streamed(store: UsageStore, iri: str) -> tuple[int, list]:
    """Return an entity's count and usages in the tab's order, as they're read before the table is ready."""
    plain = UsageStore(store.sparql, store.derived, store.generation, store.default_graphs)
    usages = await read_usages(plain, iri)
    ordered = await store.derived.read(store.generation, lambda c: sorted_usages(c, usages))
    return await count_usages(plain, iri), ordered


async def assert_table_matches(store: UsageStore, iris: list[str]) -> None:
    """Check that each entity's count, and its usages at every position, are the table's as they're streamed."""
    for iri in iris:
        count, ordered = await streamed(store, iri)
        page = await read_table_page(store, iri, 0, len(ordered) + 5)
        assert page is not None
        assert (page.count, page.listed) == (count, len(ordered)), iri
        assert page.usages == ordered, iri
        assert await count_usages(store, iri) == count, iri  # read from the table
        for start in range(1, len(ordered)):
            part = await read_table_page(store, iri, start, start + 2)
            assert part is not None
            assert (part.previous, part.usages) == (ordered[start - 1], ordered[start : start + 2]), (iri, start)
        await assert_subjects_match(store, iri, count, ordered)


async def assert_subjects_match(store: UsageStore, iri: str, count: int, ordered: list[Usage]) -> None:
    """Check that an entity's subjects, read by subject, are the runs of its streamed usages, the first few of each."""
    runs = [list(run) for _, run in itertools.groupby(ordered, key=lambda usage: usage.subject)]
    found = await read_table_subjects(store, iri, 0, len(runs) + 2, 2)
    assert found is not None
    assert (found.count, found.subjects, found.sizes) == (count, len(runs), [len(run) for run in runs]), iri
    assert found.usages == [usage for run in runs for usage in run[:2]], iri
    for start, run in enumerate(runs):
        part = await read_table_subjects(store, iri, start, start + 1, 1)
        assert part is not None
        assert (part.usages, part.sizes) == (run[:1], [len(run)]), (iri, start)
        only = OneSubject(run[0].subject)
        for first in range(len(run) + 2):  # past its last too, where another subject's may follow
            page = await read_table_page(store, iri, first, first + 2, only)
            assert page is not None
            previous = run[first - 1] if 0 < first <= len(run) else None
            assert (page.count, page.listed) == (count, len(run)), (iri, only)
            assert (page.usages, page.previous) == (run[first : first + 2], previous), (iri, only, first)
    subjects = {run[0].subject for run in runs}
    for absent in {None, IRI(iri), IRI("http://a.example/"), IRI("http://z.example/")} - subjects:
        page = await read_table_page(store, iri, 0, 2, OneSubject(absent))
        assert page is not None
        assert (page.count, page.listed, page.usages) == (count, 0, []), (iri, absent)


async def tab_page(
    store: UsageStore,
    settings: Settings,
    iri: str,
    page: int,
    page_size: int | None = None,
    per_subject: int | None = None,
    only: OneSubject | None = None,
) -> UsageTab:
    """Return a page of an entity's Usage tab, as the app reads it from the store (`read_usage_tab`)."""
    request = app_request(
        sparql=store.sparql,
        derived=store.derived,
        usage_tables=store.tables,
        usage_counts=UsageCounts(),
        settings=settings,
        renderer=LocalRenderer(),
    )
    jobs = JobState(generation=store.generation, served=served_load(store.generation))
    return await read_usage_tab(request, jobs, iri, page, page_size, per_subject, only)


async def test_matches_streamed(store: UsageStore, settings: Settings) -> None:
    """Check every entity of the test ontology, which has every kind of axiom: the table holds what's streamed."""
    iris = entity_iris(settings, store)
    assert len(iris) > 40
    await assert_table_matches(store, iris)
    assert store.tables is not None
    kinds = await store.tables.read(
        store.generation,
        lambda connection: connection.execute(
            "SELECT sum(subjects < listed), sum(subjects = listed AND listed > 1),"
            " (SELECT count(DISTINCT entity) FROM usage_subject) FROM usage_count"
        ).fetchone(),
    )
    shared, single, rows = kinds
    assert shared > 0 and single > 0 and rows == shared  # both kinds; rows only for a subject of several usages
    assert await read_table_page(store, "http://example.org/nothing", 0, 1) is None
    assert await read_table_subjects(store, "http://example.org/nothing", 0, 1, 1) is None


async def test_imports(fuseki_url: str, ntriples: bytes, settings: Settings) -> None:
    """Check that with some triples in a named graph, as an import's, the table sees them, as the stream does."""
    subjects = (f"<{NS}Dog> ", f"<{NS}Cat> ", f"<{NS}Liver> ", f"<{NS}remark> ")
    lines = ntriples.decode().splitlines(keepends=True)
    moved = [line.startswith(subjects) and " _:" not in line for line in lines]
    named = "".join(line for line, move in zip(lines, moved, strict=True) if move).encode()
    rest = "".join(line for line, move in zip(lines, moved, strict=True) if not move).encode()
    graphs = {None: rest, "http://example.org/imported": named}
    async with loaded(fuseki_url, settings, graphs, UNION_GRAPHS) as split, with_table(split, settings) as tabled:
        await assert_table_matches(tabled, [f"{NS}{name}" for name in ("Animal", "remark", "Dog", "note", "age")])


async def test_anonymous_individuals(
    jvm: None, fuseki_url: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that usages in triples with a blank subject are listed as streamed, or counted where the map lacks them.

    Anonymous individuals' assertions are listed (P-47); one's with annotation assertions alone is counted, not listed.

    The tab's pages are of those listed: a page past them is a 404, not blank.
    """
    a, remark = f"<{NS}A>", f"<{NS}remark>"
    triples = (
        f"{a} {RDF_TYPE} {OWL_CLASS} .\n{remark} {RDF_TYPE} <{OWL}AnnotationProperty> .\n"
        f"{''.join(f'_:{blank} {RDF_TYPE} {a} .\n' for blank in 'wxyz')}"
        f'_:x {remark} "hi" .\n<{NS}B> {RDF_TYPE} {OWL_CLASS} .\n<{NS}B> {remark} {a} .\n'
        f"_:v {remark} {a} .\n"  # annotations alone, which the owner map doesn't find
    )
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 1)
    async with (
        loaded(fuseki_url, settings, {None: triples.encode()}, ()) as found,
        with_table(found, settings) as tabled,
    ):
        await assert_table_matches(tabled, [f"{NS}A", f"{NS}remark"])
        page = await read_table_page(tabled, f"{NS}A", 0, 50)
        assert page is not None and (page.count, page.listed) == (6, 5)
        last = await tab_page(tabled, settings, f"{NS}A", 5)
        assert (last.count, last.pages) == (6, 5)
        with pytest.raises(PageNotFoundError):
            await tab_page(tabled, settings, f"{NS}A", 6)
        by_subject = await tab_page(tabled, settings, f"{NS}A", 1, 50, per_subject=50)
        assert (by_subject.count, by_subject.subjects, by_subject.pages) == (6, 2, 1)  # B, then those with none
        assert by_subject.groups is not None
        assert [(group.subject, group.usages) for group in by_subject.groups] == [(f"{NS}B", 1), (None, 4)]
        with pytest.raises(PageNotFoundError):
            await tab_page(tabled, settings, f"{NS}A", 2, 50, per_subject=50)
        # Streamed, by subject: page 2 of 2, one subject a page, at most 2 of its usages; then past the last.
        streamed = await tab_page(found, settings, f"{NS}A", 2, 1, per_subject=2)
        assert (streamed.count, streamed.subjects, streamed.pages) == (6, 2, 2)
        assert streamed.groups is not None
        assert [(group.subject, group.usages, len(group.axioms)) for group in streamed.groups] == [(None, 4, 2)]
        with pytest.raises(PageNotFoundError):
            await tab_page(found, settings, f"{NS}A", 3, 1, per_subject=2)
        for each in (tabled, found):  # those with no subject alone, two to a page
            pages = [await tab_page(each, settings, f"{NS}A", number, 2, only=OneSubject(None)) for number in (1, 2)]
            assert [(tab.listed, tab.pages) for tab in pages] == [(4, 2)] * 2
            groups = [group for tab in pages for group in tab.groups or []]
            assert [(group.subject, len(group.axioms)) for group in groups] == [(None, 2)] * 2
            with pytest.raises(PageNotFoundError):
                await tab_page(each, settings, f"{NS}A", 3, 2, only=OneSubject(None))


async def test_axiom_stated_twice(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check that an axiom stated twice, with blank nodes of its own each time, is two usages, but one axiom on a page.

    So a page can have fewer axioms than usages, and only `listed` tells which page is the last.
    """
    a, b, p = (f"<{NS}{name}>" for name in "ABp")
    triples = f"{a} {RDF_TYPE} {OWL_CLASS} .\n{b} {RDF_TYPE} {OWL_CLASS} .\n{p} {RDF_TYPE} <{OWL}ObjectProperty> .\n"
    for blank in ("_:x", "_:y"):
        triples += (
            f"{a} <{RDFS}subClassOf> {blank} .\n{blank} {RDF_TYPE} <{OWL}Restriction> .\n"
            f"{blank} <{OWL}onProperty> {p} .\n{blank} <{OWL}someValuesFrom> {b} .\n"
        )
    only = OneSubject(IRI(f"{NS}A"))
    async with (
        loaded(fuseki_url, settings, {None: triples.encode()}, ()) as found,
        with_table(found, settings) as tabled,
    ):
        for store in (found, tabled):
            whole = await tab_page(store, settings, f"{NS}p", 1, 50, only=only)
            halves = [await tab_page(store, settings, f"{NS}p", number, 1, only=only) for number in (1, 2)]
            assert [tab.listed for tab in (whole, *halves)] == [2, 2, 2]
            axioms = [
                [axiom.manchester for group in tab.groups or [] for axiom in group.axioms] for tab in (whole, *halves)
            ]
            assert axioms == [[f"{a} SubClassOf {p} some {b}"]] * 3


async def test_several_values(jvm: None, fuseki_url: str, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check a subject's several values of one property, IRIs, a literal and a blank node, through the table.

    Each is a usage by its place among the subject's values (`Usage.index`), so each page of one shows another axiom.
    """
    a, note = f"<{NS}A>", f"<{NS}note>"
    values = (f"<{NS}C>", f"<{NS}B>", '"lit"@en', "_:b")
    triples = (
        f"{a} {RDF_TYPE} {OWL_CLASS} .\n{note} {RDF_TYPE} <{OWL}AnnotationProperty> .\n"
        f"{''.join(f'{a} {note} {value} .\n' for value in values)}"
    )
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 1)
    async with (
        loaded(fuseki_url, settings, {None: triples.encode()}, ()) as found,
        with_table(found, settings) as tabled,
    ):
        await assert_table_matches(tabled, [f"{NS}A", f"{NS}note"])
        page = await read_table_page(tabled, f"{NS}note", 0, 50)
        assert page is not None
        assert [usage.index for usage in page.usages] == [0, 1, 2, 3]
        shown = []
        for number in range(1, 5):
            tab = await tab_page(tabled, settings, f"{NS}note", number)
            assert tab.groups is not None
            [group] = tab.groups
            [axiom] = group.axioms
            shown.append(axiom.manchester.removeprefix(f"<{NS}A> <{NS}note> "))
        by_subject = [await tab_page(each, settings, f"{NS}note", 1, 1, per_subject=2) for each in (tabled, found)]
    # In N-Triples order: a literal's quote, then an IRI's `<`, then a blank node's `_:`.
    assert shown[:3] == ['"lit"@en', f"<{NS}B>", f"<{NS}C>"]
    assert shown[3].startswith("_:")
    firsts = []
    for each in by_subject:
        assert each.groups is not None
        firsts.append(each.groups[0])
    assert [(each.subjects, each.pages, each.groups) for each in by_subject] == [
        (1, 1, [UsageGroup(subject=IRI(f"{NS}A"), axioms=first.axioms, usages=4)]) for first in firsts
    ]
    assert [len(first.axioms) for first in firsts] == [2, 2]  # the first two usages' axioms
    assert by_subject[0].groups == by_subject[1].groups  # from the table, and streamed


async def test_subject_page_reads_few(fuseki_url: str, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page of one subject's usages reads its own rows from the table, and a few to find the subject."""
    note = f"<{NS}note>"
    values = "".join(f'<{NS}Many> {note} "{number}" .\n' for number in range(100))
    others = "".join(f'<{NS}Other{number}> {note} "x" .\n' for number in range(100))
    triples = f"{note} {RDF_TYPE} <{OWL}AnnotationProperty> .\n{values}{others}"
    read: list[int] = []
    usage_rows = browl.usages._usage_rows

    def spy(connection: sqlite3.Connection, entity: int, start: int, stop: int) -> list:
        rows = usage_rows(connection, entity, start, stop)
        read.append(len(rows))
        return rows

    async with (
        loaded(fuseki_url, settings, {None: triples.encode()}, ()) as found,
        with_table(found, settings) as tabled,
    ):
        monkeypatch.setattr(browl.usages, "_usage_rows", spy)
        page = await read_table_page(tabled, f"{NS}note", 50, 60, OneSubject(IRI(f"{NS}Many")))
    assert page is not None
    assert (page.listed, [usage.index for usage in page.usages]) == (100, list(range(50, 60)))
    *search, last = read
    assert last == 11  # the page, and the usage before it
    assert sum(search) <= 7  # a binary search among 101 subjects


async def test_subjects_ordered(fuseki_url: str, settings: Settings) -> None:
    """Check the order of an entity's subjects through the table, against the stream.

    IRIs that are no entity's sort among themselves by IRI. A punned IRI sorts by its first entity's name.
    """
    a = f"<{NS}A>"
    subclass = f"<{RDFS}subClassOf>"
    triples = (
        f"{a} {RDF_TYPE} {OWL_CLASS} .\n"
        f"{''.join(f'<{NS}{name}> {subclass} {a} .\n' for name in 'zam')}"
        f"<{NS}X> {RDF_TYPE} {OWL_CLASS} .\n<{NS}X> {RDF_TYPE} <{OWL}ObjectProperty> .\n<{NS}X> {subclass} {a} .\n"
        f"<{NS}Y> {RDF_TYPE} {OWL_CLASS} .\n<{NS}Y> {subclass} {a} .\n"
    )
    async with loaded(fuseki_url, settings, {None: triples.encode()}, ()) as found:
        path = browl.usage_tables.derived.derived_path(settings.data_dir, found.generation)
        with closing(sqlite3.connect(path)) as connection, connection:  # before any read, as reads are immutable
            pun = [number for (number,) in connection.execute("SELECT id FROM entity WHERE iri = ?", (f"{NS}X",))]
            assert len(pun) == 2
            names = [("zed", min(pun)), ("alpha", max(pun))]  # its first entity's name sorts it after Y's
            connection.executemany("UPDATE entity SET display_name = ? WHERE id = ?", names)
            connection.execute("UPDATE entity SET display_name = 'mid' WHERE iri = ?", (f"{NS}Y",))
        async with with_table(found, settings) as tabled:
            await assert_table_matches(tabled, [f"{NS}A"])
            page = await read_table_page(tabled, f"{NS}A", 0, 50)
    assert page is not None
    assert [usage.subject for usage in page.usages] == [f"{NS}{name}" for name in ("Y", "X", "a", "m", "z")]


async def test_kinds(store: UsageStore) -> None:
    """Check that each usage stores its axiom's kind and predicate, for U-34's filters, a root's from what it is."""
    tables = store.tables
    assert tables is not None
    names = await store.derived.read(store.generation, lambda c: dict(c.execute("SELECT id, iri FROM entity")))

    async def rows(name: str) -> list[tuple[str | None, UsageTableSource, UsageKind, str | None]]:
        """Return an entity's usages' subjects, by local name if they're entities, sources, kinds and predicates."""
        entity = await store.derived.read(store.generation, lambda c: browl.usages._entity_id(c, f"{NS}{name}"))
        found = await tables.read(
            store.generation,
            lambda c: c.execute(
                "SELECT u.subject, s.iri, u.source, u.kind, p.iri FROM usage AS u"
                " LEFT JOIN term AS s ON s.id = u.subject_term LEFT JOIN term AS p ON p.id = u.predicate"
                " WHERE u.entity = ? ORDER BY u.position",
                (entity,),
            ).fetchall(),
        )
        return [
            (
                term if subject is None else names[subject].removeprefix(NS),
                UsageTableSource(source),
                UsageKind(kind),
                predicate,
            )
            for subject, term, source, kind, predicate in found
        ]

    subclass, general = f"{RDFS}subClassOf", (None, UsageTableSource.ROOT, UsageKind.NO_SUBJECT, None)
    assert await rows("partOf") == [
        ("Heart", UsageTableSource.ROOT, UsageKind.SUB_CLASS_OF, subclass),
        ("Fruit", UsageTableSource.ROOT, UsageKind.SUB_CLASS_OF, subclass),
        ("hasPart", UsageTableSource.OBJECT, UsageKind.INVERSE_OF, f"{OWL}inverseOf"),
        ("Kidney", UsageTableSource.ROOT, UsageKind.SUB_CLASS_OF, subclass),
        ("Kidney", UsageTableSource.ROOT, UsageKind.SUB_CLASS_OF, subclass),
        ("Liver", UsageTableSource.ROOT, UsageKind.SUB_CLASS_OF, subclass),
        ("Mineral", UsageTableSource.ROOT, UsageKind.DISJOINT_CLASS, f"{OWL}disjointWith"),
        general,
        general,
        general,
    ]
    annotation, comment = UsageKind.AXIOM_ANNOTATION, f"{NS}comment"
    assert await rows("note") == [
        ("Bladder", UsageTableSource.ROOT, annotation, comment),
        ("Bladder", UsageTableSource.ROOT, annotation, f"{OWL}disjointWith"),
        ("carol", UsageTableSource.ROOT, annotation, f"{NS}knows"),  # carol is an entity (P-47)
        ("carol", UsageTableSource.ROOT, annotation, f"{NS}weight"),
        ("Cat", UsageTableSource.ROOT, annotation, subclass),
        ("Kidney", UsageTableSource.ROOT, annotation, comment),
        ("Kidney", UsageTableSource.ROOT, annotation, comment),
        ("Kidney", UsageTableSource.ROOT, annotation, subclass),
        ("Liver", UsageTableSource.ROOT, annotation, subclass),
        general,
        general,
        (None, UsageTableSource.ROOT, UsageKind.ASSERTION, f"{NS}likes"),  # on an anonymous individual's assertion
    ]
    animal = await rows("Animal")
    assert ("Dog", UsageTableSource.OBJECT, UsageKind.TYPE, f"{RDF}type") in animal
    assert ("note", UsageTableSource.OBJECT, UsageKind.DOMAIN, f"{RDFS}domain") in animal
    assert animal[-1] == general
    assert ("Cat", UsageTableSource.PREDICATE, UsageKind.ASSERTION, f"{NS}remark") in await rows("remark")
    kinds = await tables.read(store.generation, lambda c: {kind for (kind,) in c.execute("SELECT kind FROM usage")})
    assert kinds >= {UsageKind.RANGE, UsageKind.EQUIVALENT_CLASS}


async def property_axiom_counts(store: UsageStore) -> dict[str, tuple[int, int, int]]:
    """Return each entity's listed usages, count and property axioms, by its local name, from the usage table."""
    assert store.tables is not None
    names = await store.derived.read(store.generation, lambda c: dict(c.execute("SELECT id, iri FROM entity")))
    rows = await store.tables.read(
        store.generation,
        lambda c: c.execute("SELECT entity, listed, count, property_axioms FROM usage_count").fetchall(),
    )
    return {names[entity].removeprefix(NS): (listed, count, axioms) for entity, listed, count, axioms in rows}


PROPERTY_AXIOM_PREDICATES = {
    f"{RDFS}subPropertyOf",
    f"{RDFS}domain",
    f"{RDFS}range",
    f"{OWL}equivalentProperty",
    f"{OWL}propertyDisjointWith",
    f"{OWL}inverseOf",
    f"{OWL}propertyChainAxiom",
}
"""The main predicates of property axioms, written out to check `PROPERTY_AXIOM_KINDS` against."""


@pytest.mark.parametrize("predicate", sorted(KINDS))
async def test_property_axioms_by_kind(fuseki_url: str, settings: Settings, predicate: str) -> None:
    """Check that of a property's two usages, an axiom of each kind and an annotation, only a property axiom counts.

    The entity is always a property, so the axiom's kind decides, not what it's about. A chain is a list.
    """
    p, note = f"<{NS}p>", f"<{NS}note>"
    chain = predicate == f"{OWL}propertyChainAxiom"
    triples = (
        f"{p} {RDF_TYPE} <{OWL}ObjectProperty> .\n{note} {RDF_TYPE} <{OWL}AnnotationProperty> .\n"
        f"<{NS}q> {note} {p} .\n<{NS}q> <{predicate}> {'_:l' if chain else p} .\n"
    )
    if chain:
        triples += f"_:l <{RDF}first> {p} .\n_:l <{RDF}rest> <{RDF}nil> .\n"
    async with (
        loaded(fuseki_url, settings, {None: triples.encode()}, ()) as found,
        with_table(found, settings) as tabled,
    ):
        counts = await property_axiom_counts(tabled)
    is_property_axiom = predicate in PROPERTY_AXIOM_PREDICATES
    assert (KINDS[predicate] in PROPERTY_AXIOM_KINDS) == is_property_axiom
    assert counts == {"p": (2, 2, int(is_property_axiom)), "note": (1, 1, 0)}


async def test_property_axioms(fuseki_url: str, settings: Settings) -> None:
    """Check the property axioms counted among entities' usages: all, some or none of them, and unlisted usages.

    An `AllDisjointProperties` axiom is its members' own, so it's no usage of theirs, but it is of a property that
    annotates it. An unlisted usage is counted, but isn't a property axiom.
    """
    sub_property, note = f"<{RDFS}subPropertyOf>", f"<{NS}note>"
    names = ("only", "mixed", "member1", "member2", "unlisted", "inverted", "super")
    members = "".join(
        f"_:l{i} <{RDF}first> <{NS}member{i}> .\n_:l{i} <{RDF}rest> {rest} .\n"
        for i, rest in ((1, "_:l2"), (2, f"<{RDF}nil>"))
    )
    triples = (
        f"{''.join(f'<{NS}{name}> {RDF_TYPE} <{OWL}ObjectProperty> .\n' for name in names)}"
        f"{note} {RDF_TYPE} <{OWL}AnnotationProperty> .\n<{NS}C> {RDF_TYPE} {OWL_CLASS} .\n"
        # Only property axioms.
        f"<{NS}x> {sub_property} <{NS}only> .\n<{NS}y> {sub_property} <{NS}only> .\n"
        # A property axiom, an annotation on a property, an assertion, and a class axiom's restriction.
        f"<{NS}x> {sub_property} <{NS}mixed> .\n<{NS}x> {note} <{NS}mixed> .\n<{NS}a> <{NS}mixed> <{NS}b> .\n"
        f"<{NS}C> <{RDFS}subClassOf> _:r .\n_:r {RDF_TYPE} <{OWL}Restriction> .\n"
        f"_:r <{OWL}onProperty> <{NS}mixed> .\n_:r <{OWL}someValuesFrom> <{NS}C> .\n"
        # An annotation on a property axiom: it's the annotation that uses the property, not the axiom.
        f"_:a {RDF_TYPE} <{OWL}Axiom> .\n_:a <{OWL}annotatedSource> <{NS}x> .\n"
        f"_:a <{OWL}annotatedProperty> {sub_property} .\n_:a <{OWL}annotatedTarget> <{NS}only> .\n"
        f"_:a {note} <{NS}mixed> .\n"
        # An n-ary disjointness, annotated.
        f'_:d {RDF_TYPE} <{OWL}AllDisjointProperties> .\n_:d <{OWL}members> _:l1 .\n_:d {note} "n" .\n{members}'
        # A listed property axiom, and an anonymous individual with annotations alone, which the owner map lacks.
        f"<{NS}x> {sub_property} <{NS}unlisted> .\n_:v {note} <{NS}unlisted> .\n"
        # A property axiom whose subject is an inverse property: a root with no owner, and no kind of its own.
        f"_:i <{OWL}inverseOf> <{NS}inverted> .\n_:i {sub_property} <{NS}super> .\n"
    )
    async with (
        loaded(fuseki_url, settings, {None: triples.encode()}, ()) as found,
        with_table(found, settings) as tabled,
    ):
        counts = await property_axiom_counts(tabled)
        await assert_table_matches(tabled, [f"{NS}{name}" for name in (*names, "note")])
    assert counts == {
        "only": (2, 2, 2),
        "mixed": (5, 5, 1),
        "unlisted": (1, 2, 1),
        "inverted": (1, 1, 0),
        "super": (1, 1, 0),
        "note": (3, 4, 0),  # on x, an axiom and the disjointness; and on the anonymous individual, unlisted
    }  # nor either member


# The files and the background builds, without Fuseki.


@pytest.fixture
def tables(settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[UsageTables]:
    """Yield usage tables in a data directory of their own, whose builds fill nothing but wait on `GATES`."""
    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", gated_fill)
    GATES.clear()
    REACHED.clear()
    yield UsageTables(tmp_path, FusekiClient(httpx2.AsyncClient()), {"schema": "x"})


GATES: dict[int, asyncio.Event] = {}
"""Per generation, what its stubbed build waits for; a generation without one fails."""

REACHED: defaultdict[int, asyncio.Event] = defaultdict(asyncio.Event)
"""Per generation, set once its stubbed build has reached its gate (`reached`)."""


async def gated_fill(sparql: object, dataset: str, graphs: tuple[IRI, ...], db: object, progress: Progress) -> None:
    """Stand in for `fill_usage_table`: wait for the generation's gate, or fail if it has none."""
    generation = int(dataset.removeprefix("gen-"))
    if generation not in GATES:
        raise RuntimeError("no gate")
    progress.triples, progress.scanned = 100, 50
    REACHED[generation].set()
    await GATES[generation].wait()


async def reached(generation: int) -> None:
    """Wait for a generation's stubbed build to reach its gate, holding the lock, its files open and progress set."""
    await until(REACHED[generation].is_set, f"generation {generation}'s build to reach its gate")


def record_tries(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Record each try a build makes to take the build lock, as whether it got it, in the list returned."""
    tries: list[bool] = []

    class Recorded(JobLock):
        def acquire(self) -> bool:
            tries.append(super().acquire())
            return tries[-1]

    monkeypatch.setattr(browl.usage_tables, "JobLock", Recorded)
    return tries


def derived_file(data_dir: Path, generation: int) -> None:
    """Write an empty derived database for a generation, which the build attaches."""
    path = data_dir / "derived" / f"{generation}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(path).close()


async def test_build_and_read(tables: UsageTables, tmp_path: Path) -> None:
    """Check that a build's file is read only once it's complete, and current for its generation and key only."""
    derived_file(tmp_path, 1)
    GATES[1] = asyncio.Event()
    await tables.start(1, ())
    await reached(1)
    assert tables.building(1)
    with pytest.raises(TableNotReadyError):
        await tables.read(1, lambda connection: None)
    assert not table_path(tmp_path, 1).exists()
    GATES[1].set()
    await tables.wait()
    assert not tables.building(1) and not tables.failed(1)
    assert await tables.read(1, lambda c: c.execute("SELECT generation FROM meta").fetchone()) == (1,)
    assert is_current(tmp_path, 1, tables.key)
    assert not is_current(tmp_path, 1, "other")
    assert not is_current(tmp_path, 2, tables.key)
    await tables.start(1, ())  # current: nothing to build
    assert not tables.building(1)
    await tables.close()


async def test_newer_cancels_older(tables: UsageTables, tmp_path: Path) -> None:
    """Check that a newer generation's build cancels an older one's, and deletes its files."""
    for generation in (1, 2):
        derived_file(tmp_path, generation)
        GATES[generation] = asyncio.Event()
    await tables.start(1, ())
    await reached(1)
    assert (tmp_path / "usages" / "1.sqlite3.tmp").exists()
    await tables.start(2, ())
    assert not tables.building(1)
    await reached(2)
    assert tables.building(2)
    assert not (tmp_path / "usages" / "1.sqlite3.tmp").exists()
    build = tables._build
    await tables.start(2, ())  # already building: nothing changes
    assert tables._build is build and build is not None and not build.task.done()
    GATES[2].set()
    await tables.wait()
    assert is_current(tmp_path, 2, tables.key)
    await tables.close()


async def test_restart_builds_again(tables: UsageTables, tmp_path: Path, settings: Settings) -> None:
    """Check that a build interrupted by a restart leaves files that the next start replaces, building it again."""
    derived_file(tmp_path, 3)
    (tmp_path / "usages").mkdir()
    for name in ("3.sqlite3.tmp", "3.sqlite3.scratch.tmp"):
        (tmp_path / "usages" / name).write_text("left")
    GATES[3] = asyncio.Event()
    GATES[3].set()
    await tables.start(3, ())
    await tables.wait()
    assert sorted(path.name for path in (tmp_path / "usages").iterdir()) == ["3.sqlite3", "build.lock"]
    assert is_current(tmp_path, 3, tables.key)


async def test_failure(tables: UsageTables, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a failed build is logged and recorded, leaves no files, and is tried again only on a new start."""
    derived_file(tmp_path, 4)
    await tables.start(4, ())
    await tables.wait()
    assert tables.failed(4)
    assert "The usage table build of generation 4 failed" in caplog.text
    assert sorted(path.name for path in (tmp_path / "usages").iterdir()) == ["build.lock"]
    GATES[4] = asyncio.Event()
    GATES[4].set()
    await tables.start(4, ())
    assert not tables.failed(4)
    await tables.wait()
    assert is_current(tmp_path, 4, tables.key)


async def test_close_cancels(tables: UsageTables, tmp_path: Path) -> None:
    """Check that closing the tables cancels a running build, which leaves no files."""
    derived_file(tmp_path, 5)
    GATES[5] = asyncio.Event()
    await tables.start(5, ())
    await reached(5)
    await tables.close()
    assert not tables.building(5)
    assert sorted(path.name for path in (tmp_path / "usages").iterdir()) == ["build.lock"]


async def test_lock_waits(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a build waits for the lock that another server worker's build holds."""
    monkeypatch.setattr(browl.usage_tables, "LOCK_RETRY_S", 0.01)
    derived_file(tmp_path, 6)
    (tmp_path / "usages").mkdir()
    other = JobLock(tmp_path / "usages" / "build.lock")
    assert other.acquire()
    tries = record_tries(monkeypatch)
    GATES[6] = asyncio.Event()
    GATES[6].set()
    await tables.start(6, ())
    await until(lambda: len(tries) >= 2, "the build to try the lock twice")
    assert not any(tries) and not REACHED[6].is_set()
    assert tables.building(6)
    other.release()
    await tables.wait()
    assert is_current(tmp_path, 6, tables.key)


async def test_remaining(tables: UsageTables, tmp_path: Path) -> None:
    """Check the estimate of a build's time left: from the scan's rate, then the writing's share."""
    derived_file(tmp_path, 7)
    GATES[7] = asyncio.Event()
    assert tables.remaining_s(7) is None
    await tables.start(7, ())
    await reached(7)
    build = tables._build
    assert build is not None
    build.progress.started = 0.0
    # Half the triples in 10 s: 20 s of scan, `1 - WRITE_SHARE` of the whole.
    whole = 20 / (1 - browl.usage_tables.WRITE_SHARE)
    assert tables.remaining_s(7, now=10.0) == pytest.approx(whole - 10)
    build.progress.scanned_at = 20.0
    assert tables.remaining_s(7, now=25.0) == pytest.approx(whole - 25)
    assert tables.remaining_s(7, now=1000.0) == 0
    assert tables.remaining_s(8) is None
    build.progress.scanned_at, build.progress.scanned = None, 0
    assert tables.remaining_s(7) is None
    GATES[7].set()
    await tables.close()


def test_remove_others(tmp_path: Path) -> None:
    """Check that every table but the kept generations' is deleted, with their builds' temporary files, and no other."""
    directory = tmp_path / "usages"
    directory.mkdir()
    names = ["1.sqlite3", "2.sqlite3", "3.sqlite3.tmp", "build.lock", "notes.txt", "x.sqlite3"]
    building = ["4.sqlite3.tmp", "4.sqlite3.scratch.tmp"]
    names += [*building, "3.sqlite3.scratch.tmp"]
    for name in names:
        (directory / name).write_text("")
    remove_others(tmp_path, {2, 4})
    kept = ["2.sqlite3", *building, "build.lock", "notes.txt", "x.sqlite3"]
    assert sorted(path.name for path in directory.iterdir()) == sorted(kept)
    remove_others(tmp_path / "missing", {1})


def test_build_file_failure(tmp_path: Path) -> None:
    """Check that a build that fails leaves no files, and a file already in place as it was."""
    derived_file(tmp_path, 1)
    with build_file(tmp_path, 1, "k"):
        pass
    before = table_path(tmp_path, 1).read_bytes()
    with pytest.raises(RuntimeError), build_file(tmp_path, 1, "k2"):
        raise RuntimeError
    assert table_path(tmp_path, 1).read_bytes() == before
    assert sorted(path.name for path in (tmp_path / "usages").iterdir()) == ["1.sqlite3"]
    with closing(connect(tmp_path, 1, "k")) as connection:
        assert connection.execute("SELECT count(*) FROM usage").fetchone() == (0,)
    with pytest.raises(TableNotReadyError, match="another generation or with another key"):
        connect(tmp_path, 1, "k2")
    table_path(tmp_path, 1).write_text("not a database")
    with pytest.raises(TableNotReadyError, match="can't be read"):
        connect(tmp_path, 1, "k")


def test_kinds_cover_vocabulary() -> None:
    """Check that the predicates with a kind of their own are OWL's, RDF's and RDFS's axiom predicates."""
    assert all(predicate.startswith((OWL, RDF, RDFS)) for predicate in browl.precache.usage_table.KINDS)
    assert len(set(browl.precache.usage_table.KINDS.values())) == len(browl.precache.usage_table.KINDS)


async def test_cancel_interrupts(tmp_path: Path) -> None:
    """Check that cancelling a build interrupts the statement it's running, so it ends at once, leaving no files."""
    derived_file(tmp_path, 1)

    async def build(statement: EndlessStatement) -> None:
        async with on_thread(build_file(tmp_path, 1, "k"), "test") as db:
            await db.run(statement.run)

    with EndlessStatement() as statement:
        task = asyncio.create_task(build(statement))
        await until(statement.running.is_set, "the statement to run")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert list((tmp_path / "usages").iterdir()) == []


async def test_cancel_stops_later_statements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a statement that starts after a build is cancelled, as its queued work goes on, stops at once."""
    derived_file(tmp_path, 1)
    working, interrupted = threading.Event(), threading.Event()
    interrupt = browl.precache.stage._Build.interrupt

    def signalled(self: browl.precache.stage._Build) -> None:
        interrupt(self)
        interrupted.set()

    monkeypatch.setattr(browl.precache.stage._Build, "interrupt", signalled)

    def later(connection: sqlite3.Connection) -> None:
        working.set()
        interrupted.wait(WAIT_S)  # Python work, e.g. a sort, which the interrupt doesn't stop, until it's interrupted
        statement.run(connection)

    async def build() -> None:
        async with on_thread(build_file(tmp_path, 1, "k"), "test") as db:
            await db.run(later)

    with EndlessStatement() as statement:
        task = asyncio.create_task(build())
        await until(working.is_set, "the Python work to start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert list((tmp_path / "usages").iterdir()) == []


async def test_cancel_as_build_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a cancelled build is interrupted before its end can close the connection, else the interrupt fails."""

    class AtOnce(ThreadPoolExecutor):
        """Runs what it's given at once, as a thread may before the submitter goes on."""

        def submit[**P, T](self, function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> Future[T]:
            future: Future[T] = Future()
            future.set_result(function(*args, **kwargs))
            return future

    monkeypatch.setattr(browl.precache.stage, "ThreadPoolExecutor", AtOnce)
    with pytest.raises(asyncio.CancelledError):
        async with on_thread(closing(sqlite3.connect(":memory:")), "test"):
            raise asyncio.CancelledError


def test_cancel_while_entered() -> None:
    """Check that a build interrupted while it's still being entered runs no statement to its end."""
    building = browl.precache.stage._Build(closing(sqlite3.connect(":memory:")))
    building.interrupt()
    connection = building.enter()
    with EndlessStatement() as statement, pytest.raises(sqlite3.OperationalError, match="interrupted"):
        statement.run(connection)
    building.exit(asyncio.CancelledError())


def test_scan_rows_checked() -> None:
    """Check that a scan row the query can't give, or a count that isn't one, fails the build."""
    scan = browl.precache.usage_table._Scan({}, [])
    with (
        closing(sqlite3.connect(":memory:")) as unused,
        pytest.raises(SparqlError, match="gave a predicate or object it can't"),
    ):
        scan.add([(IRI(f"{NS}a"), IRI(f"{NS}p"), Literal("x"))], unused)
    with pytest.raises(SparqlError, match="the triple count query gave"):
        browl.precache.usage_table._count([(IRI(f"{NS}a"),)])


def test_scan_leaves_out_vocabulary_types() -> None:
    """Check that the scan leaves out the OWL vocabulary's types that aren't entities, and none if rdf:type is one."""
    module = browl.precache.usage_table
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("ATTACH ':memory:' AS derived")
        connection.execute("CREATE TABLE derived.entity (id INTEGER PRIMARY KEY, iri TEXT, display_name TEXT)")
        connection.executemany("INSERT INTO derived.entity (iri) VALUES (?)", [(f"{OWL}Thing",), (f"{OWL}Class",)])
        listed = module._not_in(module._skipped_types(connection))
        assert f"<{OWL}ObjectProperty>" in listed
        assert f"<{OWL}Class>" not in listed  # an entity: its class assertions are usages
        connection.execute("INSERT INTO derived.entity (iri) VALUES (?)", (f"{RDF}type",))
        assert module._not_in(module._skipped_types(connection)) == "NOT IN (<urn:x-browl:none>)"


async def test_count_is_scanned(plain: UsageStore, settings: Settings, tmp_path: Path) -> None:
    """Check that the build's count, for its estimate, is of the triples its scan reads, not of every triple."""
    (tmp_path / "derived").mkdir()
    source = browl.usage_tables.derived.derived_path(settings.data_dir, plain.generation)
    (tmp_path / "derived" / source.name).symlink_to(source)
    progress = Progress()
    async with on_thread(build_file(tmp_path, plain.generation, "k"), "test") as db:
        await fill_usage_table(plain.sparql, plain.dataset, plain.default_graphs, db, progress)
    assert progress.scanned > 0
    assert progress.triples == progress.scanned
    assert progress.scanned_at is not None and progress.scanned_at >= progress.started


def test_sources_in_tab_order() -> None:
    """Check that the table's sources are the stream's, in the order the tab sorts them (`sorted_usages`)."""
    assert [UsageSource[source.name] for source in sorted(UsageTableSource)] == sorted(UsageSource)


async def test_derived_rebuilt(tables: UsageTables, tmp_path: Path) -> None:
    """Check that a table built from one file of a generation's derived database isn't current once it's replaced."""
    derived_file(tmp_path, 1)
    with build_file(tmp_path, 1, tables.key):
        pass
    assert is_current(tmp_path, 1, tables.key)
    path = browl.usage_tables.derived.derived_path(tmp_path, 1)
    copy = path.with_name("copy")
    copy.write_bytes(path.read_bytes())
    copy.replace(path)  # rebuilt, as a build renames its file into place
    with pytest.raises(TableNotReadyError, match="another file of the derived database"):
        connect(tmp_path, 1, tables.key)
    assert not is_current(tmp_path, 1, tables.key)
    path.unlink()
    with pytest.raises(TableNotReadyError, match="derived database of generation 1 can't be read"):
        connect(tmp_path, 1, tables.key)
    derived_file(tmp_path, 1)
    stamp = derived_stamp(tmp_path, 1)
    GATES[1] = asyncio.Event()
    GATES[1].set()
    await tables.start(1, ())
    await tables.wait()
    with closing(connect(tmp_path, 1, tables.key)) as connection:
        assert connection.execute("SELECT derived FROM meta").fetchone() == (stamp,)


async def test_reads_by_generation(tables: UsageTables, tmp_path: Path) -> None:
    """Check that reads share the newest generation's connection on its own thread; an older one's opens its own."""
    for generation in (1, 2):
        derived_file(tmp_path, generation)
        with build_file(tmp_path, generation, tables.key):
            pass

    def generation_of(connection: sqlite3.Connection) -> tuple[int, str]:
        return connection.execute("SELECT generation FROM meta").fetchone()[0], threading.current_thread().name

    first, thread = await tables.read(1, generation_of)
    assert first == 1 and thread.startswith("usage-read")
    second, thread = await tables.read(2, generation_of)
    assert second == 2 and thread.startswith("usage-read")
    assert tables._reader is not None and tables._reader.generation == 2
    older, thread = await tables.read(1, generation_of)
    assert older == 1 and not thread.startswith("usage-read")
    await tables.close()
    after, thread = await tables.read(2, generation_of)  # after closing: a connection of its own
    assert after == 2 and not thread.startswith("usage-read") and tables._reader is None


async def test_reads_queued_before_newer(tables: UsageTables, tmp_path: Path) -> None:
    """Check that reads queued on a generation's connection end before a newer generation's read closes it."""
    for generation in (1, 2):
        derived_file(tmp_path, generation)
        with build_file(tmp_path, generation, tables.key):
            pass
    gate = threading.Event()

    def held(connection: sqlite3.Connection) -> int:
        gate.wait(5)
        return connection.execute("SELECT generation FROM meta").fetchone()[0]

    # Each task queues its read before it first waits, so one pass of the event loop (`sleep(0)`) queues them all.
    queued = [asyncio.create_task(tables.read(1, held)) for _ in range(20)]
    await asyncio.sleep(0)
    newer = asyncio.create_task(tables.read(2, held))
    await asyncio.sleep(0)
    assert tables._reader is not None and tables._reader.generation == 2
    gate.set()
    assert await asyncio.gather(*queued, newer) == [1] * 20 + [2]
    await tables.close()


async def test_in_time(tables: UsageTables, caplog: pytest.LogCaptureFixture) -> None:
    """Check that reads under way when one is late may be late too, logged once, and that others wait for them all.

    Another generation's don't, and one that fails once late says nothing.
    """
    gates = [asyncio.Event(), asyncio.Event()]

    async def late(gate: asyncio.Event) -> None:
        await gate.wait()
        raise OSError("disk gone")

    async def quick() -> int:
        return 1

    reads = [tables.in_time(1, functools.partial(late, gate), 0.01) for gate in gates]
    assert [type(each) for each in await asyncio.gather(*reads, return_exceptions=True)] == [TableStuckError] * 2
    assert len(caplog.records) == 1
    for gate in gates:
        with pytest.raises(TableStuckError):
            await tables.in_time(1, quick, WAIT_S)
        assert await tables.in_time(2, quick, WAIT_S) == 1
        gate.set()
        for _ in range(5):  # passes of the event loop, for the read to end
            await asyncio.sleep(0)
    assert await tables.in_time(1, quick, WAIT_S) == 1
    gc.collect()  # which has asyncio log an exception never retrieved
    assert len(caplog.records) == 1


async def test_in_time_cancelled(tables: UsageTables) -> None:
    """Check that a read whose request is cancelled is cancelled, and holds up no other."""
    started, ended = asyncio.Event(), asyncio.Event()

    async def endless() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    reading = asyncio.create_task(tables.in_time(1, endless, WAIT_S))
    await started.wait()
    reading.cancel()
    await until(ended.is_set, "the read to be cancelled")
    assert not tables._late


async def test_built_elsewhere_meanwhile(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a build that waited for the lock builds nothing if another worker built the table meanwhile."""
    monkeypatch.setattr(browl.usage_tables, "LOCK_RETRY_S", 0.01)
    derived_file(tmp_path, 8)
    (tmp_path / "usages").mkdir()
    other = JobLock(tmp_path / "usages" / "build.lock")
    assert other.acquire()
    tries = record_tries(monkeypatch)
    await tables.start(8, ())  # no gate: it would fail if it built
    await until(lambda: tries, "the build to try the lock")
    assert tries and not any(tries)
    with build_file(tmp_path, 8, tables.key):
        pass
    other.release()
    await tables.wait()
    assert tables.state(8) == "ready"
    assert is_current(tmp_path, 8, tables.key)


async def test_older_start_ignored(tables: UsageTables, tmp_path: Path) -> None:
    """Check that starting an older generation's build changes nothing once a newer one's has started."""
    for generation in (1, 2):
        derived_file(tmp_path, generation)
        GATES[generation] = asyncio.Event()
    await tables.start(2, ())
    build = tables._build
    await tables.start(1, ())
    assert tables._build is build and build is not None and not build.task.done()
    assert not tables.building(1)
    GATES[2].set()
    await tables.wait()
    await tables.start(1, ())  # the newer one's built: still nothing
    assert tables._build is build and not tables.building(1)
    assert is_current(tmp_path, 2, tables.key)


async def test_stale_key_builds_again(tables: UsageTables, tmp_path: Path) -> None:
    """Check that a table built with another key, e.g. by older code, is built again at the next start."""
    derived_file(tmp_path, 1)
    with build_file(tmp_path, 1, "old key"):
        pass
    GATES[1] = asyncio.Event()
    GATES[1].set()
    await tables.start(1, ())
    assert tables.building(1)
    await tables.wait()
    assert is_current(tmp_path, 1, tables.key)


async def test_unopenable_builds_again(tables: UsageTables, tmp_path: Path) -> None:
    """Check that a table whose file can't be opened isn't current, and is built again at the next start."""
    derived_file(tmp_path, 1)
    with build_file(tmp_path, 1, tables.key):
        pass
    table_path(tmp_path, 1).chmod(0)
    if os.access(table_path(tmp_path, 1), os.R_OK):
        pytest.skip("root can open any file")
    with pytest.raises(TableNotReadyError, match="can't be opened"):
        connect(tmp_path, 1, tables.key)
    GATES[1] = asyncio.Event()
    GATES[1].set()
    await tables.start(1, ())
    await tables.wait()
    assert is_current(tmp_path, 1, tables.key)
    assert tables.state(1) == "ready"


async def test_unsearchable_directory(tables: UsageTables, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that if the tables' directory can't be searched, a start doesn't raise: its build fails."""
    derived_file(tmp_path, 1)
    with build_file(tmp_path, 1, tables.key):
        pass
    GATES[1] = asyncio.Event()
    GATES[1].set()
    directory = tmp_path / "usages"
    directory.chmod(0)
    try:
        if os.access(directory, os.X_OK):
            pytest.skip("root can search any directory")
        await tables.start(1, ())
        await tables.wait()
    finally:
        directory.chmod(0o755)
    assert tables.state(1) == "failed"
    assert "The usage table build of generation 1 failed" in caplog.text


async def test_lock_held_throughout(tables: UsageTables, tmp_path: Path) -> None:
    """Check that a build holds the build lock until it ends."""
    derived_file(tmp_path, 1)
    GATES[1] = asyncio.Event()
    await tables.start(1, ())
    await reached(1)
    other = browl.usage_tables.JobLock(tmp_path / "usages" / "build.lock")
    assert not other.acquire()
    GATES[1].set()
    await tables.wait()
    assert other.acquire()
    other.release()


async def test_start_after_close(tables: UsageTables, tmp_path: Path) -> None:
    """Check that once closed, as at shutdown, a start builds nothing."""
    derived_file(tmp_path, 1)
    GATES[1] = asyncio.Event()
    await tables.close()
    await tables.start(1, ())
    assert tables._build is None
    assert not (tmp_path / "usages").exists()


async def test_overlapping_starts(tables: UsageTables, tmp_path: Path) -> None:
    """Check that two starts at once leave one build running, the newer generation's, and none orphaned."""
    for generation in (1, 2):
        derived_file(tmp_path, generation)
        GATES[generation] = asyncio.Event()
    await asyncio.gather(tables.start(1, ()), tables.start(2, ()))
    await reached(2)
    running = [task.get_name() for task in asyncio.all_tasks() if task.get_name().startswith("usage table")]
    assert running == ["usage table 2"]
    assert tables.building(2)
    await tables.close()


async def test_cancel_while_taking_lock(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a build cancelled while it takes the build lock doesn't keep it."""
    derived_file(tmp_path, 1)
    GATES[1] = asyncio.Event()

    locks: list[JobLock] = []  # kept, so only a release, not garbage collection, frees the lock
    taken = threading.Event()

    class SlowLock(JobLock):
        def acquire(self) -> bool:
            locks.append(self)
            time.sleep(0.2)  # a slow file system, not a wait
            got = super().acquire()
            taken.set()
            return got

    # `_run` takes the lock on the event loop, so the take has ended before the cancel lands. This guards against
    # moving the take onto a thread, where a cancel during it would leave the lock held once the thread takes it:
    # hence the wait for the take to end, which is already over unless it's on a thread.
    monkeypatch.setattr(browl.usage_tables, "JobLock", SlowLock)
    await tables.start(1, ())
    await until(lambda: locks, "the build to start taking the lock")
    await tables.cancel()
    await until(taken.is_set, "the build's take of the lock to end")
    other = JobLock(tmp_path / "usages" / "build.lock")
    assert other.acquire()
    other.release()


async def test_cancel_cancellable(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a `cancel` that is itself cancelled, while the build ends, is cancelled, not swallowed."""
    derived_file(tmp_path, 1)
    filling, ending, end = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_end(*args: object) -> None:
        filling.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            ending.set()
            await end.wait()  # the build ends only once the test lets it
            raise

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", slow_end)
    await tables.start(1, ())
    assert tables._build is not None
    build = tables._build.task
    await until(filling.is_set, "the build to fill")
    caller = asyncio.create_task(tables.cancel())
    await until(ending.is_set, "the cancelled build to start ending")  # the caller waits for it to end
    caller.cancel()
    try:
        await asyncio.wait({caller}, timeout=WAIT_S)  # a swallowed cancellation would wait for the build
        assert caller.cancelled()
        assert not build.done()
    finally:
        end.set()
    await asyncio.wait({build})


async def test_cancel_waits_for_thread(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a build cancelled during a call in a thread, under its lock, releases the lock once that ends (#216).

    Otherwise the call runs on after the lock is released, beside the newer build that cancelled it.
    """
    for generation in (1, 2):
        derived_file(tmp_path, generation)
        GATES[generation] = asyncio.Event()
    entered, release, ended = threading.Event(), threading.Event(), threading.Event()
    function = browl.usage_tables.is_current
    calls: list[int] = []
    build_call = 2  # not `start`'s check of `is_current`, outside the lock

    def slow(data_dir: Path, generation: int, key: str) -> bool:
        calls.append(generation)
        if generation != 1 or calls.count(1) != build_call:
            return function(data_dir, generation, key)
        entered.set()
        release.wait(WAIT_S)
        result = function(data_dir, generation, key)
        ended.set()
        return result

    released_early: list[bool] = []
    unlock = browl.usage_tables.JobLock.release

    def checked_release(self: browl.usage_tables.JobLock) -> None:
        released_early.append(entered.is_set() and not ended.is_set())
        unlock(self)

    monkeypatch.setattr(browl.usage_tables, "is_current", slow)
    monkeypatch.setattr(browl.usage_tables.JobLock, "release", checked_release)
    await tables.start(1, ())
    await until(entered.is_set, "the build's call in a thread to start")  # so the build is awaiting it
    newer = asyncio.create_task(tables.start(2, ()))  # cancels generation 1's build
    done, _ = await asyncio.wait({newer}, timeout=0.2)
    assert not done  # it waits for the thread, so no newer build runs alongside it
    release.set()
    await newer
    GATES[2].set()
    await tables.wait()
    assert not tables.failed(2)
    assert is_current(tmp_path, 2, tables.key)
    assert released_early
    assert not any(released_early)  # the lock is released only once the thread has ended


def filling_with(statement: EndlessStatement) -> Callable[..., Coroutine[Any, Any, None]]:
    """Return a stand-in for `fill_usage_table` that runs a statement."""

    async def fill(sparql: object, dataset: str, graphs: object, db: DerivedWriter, progress: Progress) -> None:
        await db.run(statement.run)

    return fill


async def test_cancel_interrupts_build(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that cancelling a build interrupts its SQL statement, so the cancel returns at once."""
    derived_file(tmp_path, 1)
    with EndlessStatement() as statement:
        monkeypatch.setattr(browl.usage_tables, "fill_usage_table", filling_with(statement))
        await tables.start(1, ())
        await until(statement.running.is_set, "the statement to run")
        await tables.cancel()
    assert list((tmp_path / "usages").iterdir()) == [tmp_path / "usages" / "build.lock"]


def test_remove_others_leaves_what_it_cant_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that a directory, or a file that can't be deleted, is left, and the rest deleted."""
    directory = tmp_path / "usages"
    (directory / "x.tmp").mkdir(parents=True)
    for name in ("1.sqlite3", "2.sqlite3", "3.sqlite3"):
        (directory / name).write_text("")
    unlink = Path.unlink

    def guarded(path: Path, missing_ok: bool = False) -> None:
        if path.name == "1.sqlite3":
            raise PermissionError("not allowed")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", guarded)
    remove_others(tmp_path, {3})
    assert sorted(path.name for path in directory.iterdir()) == ["1.sqlite3", "3.sqlite3", "x.tmp"]
    assert "Couldn't delete" in caplog.text and "not allowed" in caplog.text and "x.tmp" not in caplog.text


async def test_count_table_failure(
    store: UsageStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that a count the usage table fails to give is logged, and counted by Fuseki instead."""
    _, ordered = await streamed(store, f"{NS}Animal")

    async def fail(*args: object) -> None:
        raise sqlite3.DatabaseError("disk gone")

    monkeypatch.setattr(browl.usages, "read_table_count", fail)
    assert await count_usages(store, f"{NS}Animal") == len(ordered)
    assert "Couldn't read the count of http://example.org/axioms#Animal from the usage table" in caplog.text


async def test_count_reads_no_rows(store: UsageStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a count from the table reads only its count, not the usages' rows, and is the page's."""
    page = await read_table_page(store, f"{NS}Animal", 0, 0)
    assert page is not None

    def no_rows(*args: object) -> None:
        raise AssertionError("read the usages' rows")

    async def no_fuseki(*args: object) -> None:
        raise AssertionError("counted by Fuseki")

    monkeypatch.setattr(browl.usages, "_table_rows", no_rows)
    monkeypatch.setattr(store.sparql, "select", no_fuseki)
    assert await count_usages(store, f"{NS}Animal") == page.count > 0
    assert await browl.usages.read_table_count(store, "http://example.org/nothing") is None


async def test_cancel_build(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an admin's cancel ends a build, leaving no file, and that a later start builds it.

    A second cancel changes nothing. The build hasn't failed, but to pages its table's state is the same.
    """
    derived_file(tmp_path, 1)
    with EndlessStatement() as statement:
        monkeypatch.setattr(browl.usage_tables, "fill_usage_table", filling_with(statement))
        with pytest.raises(NotCancelledError):  # none runs
            await tables.cancel_build(1)
        await tables.start(1, ())
        await until(statement.running.is_set, "the build's statement")
        with pytest.raises(NotCancelledError):
            await tables.cancel_build(2)
        assert tables.building(1)
        assert await asyncio.gather(tables.cancel_build(1), tables.cancel_build(1)) == [True, False]
    assert (tables.cancelled(1), tables.failed(1), tables.state(1), tables.progress(1)) == (True, False, "failed", None)
    assert [path.name for path in (tmp_path / "usages").iterdir()] == ["build.lock"]

    async def nothing(*args: object) -> None:
        pass

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", nothing)
    await tables.start(1, ())
    await tables.wait()
    assert (tables.cancelled(1), tables.state(1)) == (False, "ready")


async def test_cancel_build_cancelled(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a build counts as cancelled though the admin's request is itself cancelled as it waits for the end."""
    derived_file(tmp_path, 1)
    filling, ending, end = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_end(*args: object) -> None:
        filling.set()
        try:
            await asyncio.Event().wait()
        finally:
            ending.set()
            await end.wait()

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", slow_end)
    await tables.start(1, ())
    await asyncio.wait_for(filling.wait(), WAIT_S)
    request = asyncio.create_task(tables.cancel_build(1))
    await asyncio.wait_for(ending.wait(), WAIT_S)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    end.set()
    assert tables.cancelled(1)


async def test_cancel_build_in_place(tables: UsageTables, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a build cancelled once its table is in place counts as ended: the table is ready."""
    derived_file(tmp_path, 1)
    warming, release = threading.Event(), threading.Event()

    def warm_up(self: UsageTables, generation: int) -> None:
        warming.set()
        release.wait(WAIT_S)

    async def nothing(*args: object) -> None:
        pass

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", nothing)
    monkeypatch.setattr(UsageTables, "_warm_up", warm_up)
    await tables.start(1, ())
    await until(warming.is_set, "the table to be in place")
    cancelling = asyncio.create_task(tables.cancel_build(1))
    await until(lambda: tables._build is None, "the cancel")
    release.set()
    with pytest.raises(NotCancelledError):
        await cancelling
    assert (tables.cancelled(1), tables.state(1)) == (False, "ready")

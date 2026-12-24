"""Tests for links to entity pages (U-4, U-6, U-46): `browl.links` and the `entity_link` and `named_text` macros."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest
from pydantic import HttpUrl

from browl.derived import SCHEMA, TYPE_LABELS, create_indexes
from browl.enums import EntityType
from browl.links import EntityLink, read_entity_links
from browl.pages import MAX_NAME_CHARS, cut_name, templates
from browl.precache.deprecated import mark_deprecated
from browl.precache.entities import Reserved, insert_entities
from browl.rdf import IRI
from browl.urls import URLMapper
from tests.helpers import set_names

ENTITIES = [
    ("http://example.org/a", EntityType.CLASS),
    ("http://example.org/a", EntityType.OBJECT_PROPERTY),  # punned
    ("http://example.org/vocab#B", EntityType.CLASS),  # hash entities, and a slash entity at the same path
    ("http://example.org/vocab#C", EntityType.CLASS),
    ("http://example.org/vocab", EntityType.CLASS),
    ("http://other.org/v#E", EntityType.CLASS),  # with the next, at /other.org/v#E
    ("https://other.org/v#E", EntityType.CLASS),
    ("http://other.org/c", EntityType.CLASS),  # with the next, at /other.org/c
    ("https://other.org/c", EntityType.CLASS),
    ("urn:example:d", EntityType.DATA_PROPERTY),  # at a fallback URL
]
NAMES = {"http://example.org/a": "Alpha", "http://other.org/c": "Gamma"}


@pytest.fixture
def connection() -> Iterator[sqlite3.Connection]:
    """Yield a derived database holding `ENTITIES`, mapped under http://example.org/, with `NAMES`."""
    with closing(sqlite3.connect(":memory:")) as connection, connection:
        connection.executescript(SCHEMA)
        insert_entities(ENTITIES, URLMapper(HttpUrl("http://example.org/"), "_browl"), Reserved(), connection)
        create_indexes(connection, "entity")
        set_names(connection, {iri: (name, None) for iri, name in NAMES.items()})
        yield connection


def test_read_entity_links(connection: sqlite3.Connection) -> None:
    """Check each IRI's link: its own URL, or its fallback URL if shared; none for an IRI with no page."""
    iris = [
        IRI("http://example.org/a"),
        IRI("http://example.org/vocab#B"),
        IRI("http://other.org/c"),
        IRI("https://other.org/c"),
        IRI("urn:example:d"),
        IRI("http://nowhere.org/e"),
        IRI("http://example.org/a"),
    ]
    links = read_entity_links(connection, iris, "_browl", "")
    assert list(links.values()) == [
        EntityLink(IRI("http://example.org/a"), "Alpha", "/a"),
        EntityLink(IRI("http://example.org/vocab#B"), "http://example.org/vocab#B", "/vocab#B"),
        EntityLink(IRI("http://other.org/c"), "Gamma", "/_browl/iri?iri=http%3A%2F%2Fother.org%2Fc"),
        EntityLink(IRI("https://other.org/c"), "https://other.org/c", "/_browl/iri?iri=https%3A%2F%2Fother.org%2Fc"),
        EntityLink(IRI("urn:example:d"), "urn:example:d", "/_browl/iri?iri=urn%3Aexample%3Ad"),
        EntityLink(IRI("http://nowhere.org/e"), "http://nowhere.org/e", None),
    ]


def test_read_entity_links_root_and_prefix(connection: sqlite3.Connection) -> None:
    """Check that links include the app's root path and the given reserved prefix."""
    links = read_entity_links(connection, [IRI("http://example.org/a"), IRI("http://other.org/c")], "_r", "/root")
    assert [link.href for link in links.values()] == ["/root/a", "/root/_r/iri?iri=http%3A%2F%2Fother.org%2Fc"]


@pytest.mark.parametrize("character", ["a", "é", "\U0001f600", "\0"])
@pytest.mark.parametrize("length", [1, MAX_NAME_CHARS, MAX_NAME_CHARS + 1, MAX_NAME_CHARS + 2])
def test_read_entity_links_long(connection: sqlite3.Connection, character: str, length: int) -> None:
    """Check that a name, cut as it's read, is shown as the whole name would be."""
    iri = IRI("http://example.org/a")
    set_names(connection, {iri: (name := character * length, None)})
    assert read_entity_links(connection, [iri], "_browl", "")[iri].name == cut_name(name)


def test_read_entity_links_many(connection: sqlite3.Connection) -> None:
    """Check that more IRIs than one query looks up are all read, in the order given."""
    iris = [IRI(f"http://nowhere.org/{number}") for number in range(1200)] + [IRI("http://example.org/a")]
    links = read_entity_links(connection, iris, "_browl", "")
    assert list(links) == iris
    assert links[IRI("http://example.org/a")].href == "/a"


def test_read_entity_links_long_name(connection: sqlite3.Connection) -> None:
    """Check that a long display name is cut short."""
    set_names(connection, {"http://example.org/a": ("x" * 500, None)})
    name = read_entity_links(connection, [IRI("http://example.org/a")], "_browl", "")[IRI("http://example.org/a")].name
    assert name == "x" * (MAX_NAME_CHARS - 1) + "…"


def render(link: EntityLink) -> str:
    """Return the `entity_link` macro's rendering of a link."""
    macro = templates.env.from_string('{% from "links.html" import entity_link %}{{ entity_link(link) }}')
    return macro.render(link=link)


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        (EntityLink(IRI("http://x/a"), "A <b>", "/a?x=1&y=2"), '<a href="/a?x=1&amp;y=2"><bdi>A &lt;b&gt;</bdi></a>'),
        (EntityLink(IRI("http://x/a"), 'A "q"', None), "<bdi>A &#34;q&#34;</bdi>"),
        (
            EntityLink(IRI("http://x/a"), "A", "/a", deprecated=True),
            '<a href="/a"><s><bdi>A</bdi></s><span class="visually-hidden"> (deprecated)</span></a>',
        ),
        (
            EntityLink(IRI("http://x/a"), "A", None, deprecated=True),
            '<s><bdi>A</bdi></s><span class="visually-hidden"> (deprecated)</span>',
        ),
    ],
    ids=["link", "text", "deprecated link", "deprecated text"],
)
def test_entity_link_macro(link: EntityLink, expected: str) -> None:
    """Check that the macro renders a link, or text for an IRI with no page, with the name escaped and isolated.

    A deprecated entity's name is struck through, and its accessible name says so in words (U-46).
    """
    assert render(link) == expected


def test_named_text_deprecated() -> None:
    """Check that the text screen readers read for a deprecated entity's name, which pages don't show, says so."""
    macro = templates.env.from_string('{% from "links.html" import named_text %}{{ named_text(iri, links) }}')
    links = {"http://x/a": EntityLink(IRI("http://x/a"), "A", "/a", deprecated=True)}
    text = macro.render(iri="http://x/a", links=links)
    assert text == '<s><bdi>A</bdi></s><span class="visually-hidden"> (deprecated)</span>'


def test_named_text_invisible_encoded() -> None:
    """Check that the text screen readers read for an IRI with no page shows its invisible characters encoded."""
    macro = templates.env.from_string('{% from "links.html" import named_text %}{{ named_text(iri, {}) }}')
    assert macro.render(iri="http://a\u200b.example/") == '<bdi dir="ltr">http://a%E2%80%8B.example/</bdi>'


def test_read_entity_links_deprecated(connection: sqlite3.Connection) -> None:
    """Check that a deprecated IRI's link says so, for each of its types, as deprecation is per IRI; others' don't."""
    mark_deprecated(["http://example.org/a", "http://nowhere.org/e"], connection)
    iris = [IRI("http://example.org/a"), IRI("http://example.org/vocab"), IRI("http://nowhere.org/e")]
    links = read_entity_links(connection, iris, "_browl", "")
    assert [link.deprecated for link in links.values()] == [True, False, False]  # no entity: no page, no mark
    rows = connection.execute("SELECT type, deprecated FROM entity WHERE iri = 'http://example.org/a' ORDER BY type")
    assert rows.fetchall() == [("class", 1), ("object_property", 1)]


def test_type_labels() -> None:
    """Check that every entity type has a label."""
    assert set(TYPE_LABELS) == set(EntityType)


def test_read_entity_links_hash(connection: sqlite3.Connection) -> None:
    """Check that hash entities on one path, and the slash entity at it, keep their URLs; a shared hash URL doesn't."""
    iris = [
        IRI("http://example.org/vocab#B"),
        IRI("http://example.org/vocab#C"),
        IRI("http://example.org/vocab"),
        IRI("http://other.org/v#E"),
        IRI("https://other.org/v#E"),
    ]
    links = read_entity_links(connection, iris, "_browl", "/r")
    assert [link.href for link in links.values()] == [
        "/r/vocab#B",
        "/r/vocab#C",
        "/r/vocab",
        "/r/_browl/iri?iri=http%3A%2F%2Fother.org%2Fv%23E",
        "/r/_browl/iri?iri=https%3A%2F%2Fother.org%2Fv%23E",
    ]

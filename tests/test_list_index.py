"""Tests for the entity lists' index (P-60): its terms and queries, against the names they should match."""

import itertools
import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest

from browl.derived import SCHEMA
from browl.enums import EntityKind
from browl.list_index import facets, index_name, match, term_count
from browl.names import normalize, word_starts

NAMES = [
    "Heart", "heart wall", "Left heart  valve", "heart-valve", "heart", "T-cell", "t cell", "1,3-dimethylbutane", "h2o",
    "(+)-camphor", "(+", 'the "x" factor', "'quoted' name", "a AND b", "x OR y", "NEAR(a b)", "a*b", "name : x",
    "Ångström unit", "\u017fharp ß", "\ufb01ne ligature", "βeta X", "日本 語", "nul\x00byte", "nul byte",
    "\ue000 private", "naïve T", "sp. a", "a sp.", "a a a b", "a a b", "tab\tand\nline", "😀 smile", "x", "XxX",
    "facet", "ex:Age", "http://example.org/a_b#c",
]  # fmt: skip


@pytest.fixture
def index() -> Iterator[sqlite3.Connection]:
    """Yield a database whose `list_index` has `NAMES`, numbered from 0, alternately deprecated."""
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(SCHEMA)
        connection.executemany(
            "INSERT INTO list_index (rowid, facet, name) VALUES (?, ?, ?)",
            [(n, facets([EntityKind.CLASS], n % 2 == 1), index_name(name).text) for n, name in enumerate(NAMES)],
        )
        yield connection


def matches(name: str, text: str) -> bool:
    """Return whether a normalized name, or a later word in it, starts with normalized text, as search defines words."""
    return any(name.startswith(text, start) for start in [0, *word_starts(name)])


def test_match(index: sqlite3.Connection) -> None:
    """Check each piece of each name, of up to 12 characters, as a query against the definition of a match."""
    normalized = [normalize(name) for name in NAMES]
    texts = {
        name[a:b] for name in normalized for a, b in itertools.combinations(range(len(name) + 1), 2) if b - a <= 12
    }
    queried = {normalize(text) for text in texts} - {""}
    assert len(queried) > 1000
    for text in queried:
        query = match([EntityKind.CLASS], None, text)
        found = [n for (n,) in index.execute("SELECT rowid FROM list_index WHERE list_index MATCH ?", (query,))]
        assert found == [n for n, name in enumerate(normalized) if matches(name, text)], repr(text)
        assert all(term_count(text) <= index_name(NAMES[n]).terms for n in found), repr(text)


def test_match_facets(index: sqlite3.Connection) -> None:
    """Check the kind and deprecation filters, alone and with text."""

    def found(kinds: list[EntityKind], deprecated: bool | None, text: str | None = None) -> list[int]:
        query = match(kinds, deprecated, text)
        return [n for (n,) in index.execute("SELECT rowid FROM list_index WHERE list_index MATCH ?", (query,))]

    everything = list(range(len(NAMES)))
    assert found([EntityKind.CLASS], None) == found(list(EntityKind), None) == everything
    assert found([EntityKind.CLASS], True) == everything[1::2]
    assert found([EntityKind.CLASS], False) == everything[::2]
    assert found([EntityKind.DATATYPE], None) == []
    assert found([EntityKind.CLASS], True, "heart") == [n for n in found([EntityKind.CLASS], None, "heart") if n % 2]


def test_match_everything(index: sqlite3.Connection) -> None:
    """Check that text searched for in every entity's name isn't filtered too, and only then."""
    everything = list(EntityKind)
    query = match(everything, None, "heart")
    assert "facet" not in query
    found = index.execute("SELECT rowid FROM list_index WHERE list_index MATCH ?", (query,)).fetchall()
    assert [NAMES[n] for (n,) in found] == ["Heart", "heart wall", "Left heart  valve", "heart-valve", "heart"]
    for filtered in (match(everything[1:], None, "a"), match(everything, False, "a"), match(everything, None, None)):
        assert "facet" in filtered


def test_every_character_is_kept(index: sqlite3.Connection) -> None:
    """Check that FTS5 splits a name nowhere but where browl does: every character is part of a term."""
    characters = [chr(code) for code in range(1, 0x110000) if not 0xD800 <= code < 0xE000 and chr(code) != "X"]
    index.execute("CREATE VIRTUAL TABLE terms USING fts5vocab(list_index, 'instance')")
    index.executemany(
        "INSERT INTO list_index (rowid, name) VALUES (?, ?)",
        (
            (1000 + n, "".join(f"a{each}" for each in chunk))
            for n, chunk in enumerate(itertools.batched(characters, 500))
        ),
    )
    split = index.execute(
        "SELECT doc, count(*) FROM terms WHERE doc >= 1000 GROUP BY doc HAVING count(*) > 1"
    ).fetchall()
    assert split == []

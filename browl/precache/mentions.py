"""The mentions pre-caching hook (P-88): what `browl.mentions` finds entity mentions with.

`mention_trie` holds the tokens of the entities' names and identifiers, and `mention_name` leads from each name to the
annotation values it came from (DESIGN.md §3, Entity mentions in prose).
"""

import sqlite3
from collections.abc import Iterator

from browl.precache.core import PreCacheContext, hook
from browl.tokenizer import words
from browl.trie import MAX_KEY_CHARS, TokenTrie

MAX_NAME_TOKENS = 50
"""The most tokens of a name or identifier; a longer one, or one whose key is longer than `browl.trie.MAX_KEY_CHARS`, is
left out."""

DEFAULT_PROPERTIES = """SELECT id FROM search_property WHERE NOT prose AND (by_default OR id IN
 (SELECT s.sub FROM sub_property AS s JOIN search_property AS p ON p.id = s.property WHERE p.by_default))"""
"""The ids of the properties whose values a search reads by default, sub-properties' included: those indexed here."""


@hook()
async def mentions(context: PreCacheContext) -> None:
    """Fill `mention_trie` and `mention_name` (`fill_mentions`).

    The names hook must have set the CURIEs, and the annotation values hook filled its tables.
    """
    await context.db.run(fill_mentions)


def fill_mentions(connection: sqlite3.Connection) -> None:
    """Fill `mention_trie` and `mention_name` from `annotation_value`'s names and the entities' `identifiers`."""
    connection.execute(
        "CREATE TEMP TABLE name_key (key TEXT NOT NULL, property INTEGER NOT NULL, value INTEGER NOT NULL)"
    )
    try:
        values = connection.execute(
            f"SELECT property, rowid, value FROM annotation_value WHERE property IN ({DEFAULT_PROPERTIES})"
        )
        connection.executemany(
            "INSERT INTO name_key VALUES (?, ?, ?)",
            ((key, property_, value) for property_, value, text in values if (key := _key(text))),
        )
        trie = TokenTrie(_keys(connection))
        connection.execute("INSERT INTO mention_trie (id, trie) VALUES (1, ?)", (trie.to_bytes(),))
        connection.create_function("name_id", 1, trie.id, deterministic=True)
        connection.execute(
            "INSERT INTO mention_name SELECT name_id(key), property, value FROM name_key ORDER BY 1, 2, 3"
        )
        connection.create_function("name_id", 1, None)
    finally:
        connection.execute("DROP TABLE name_key")


def identifiers(curie: str, iri: str) -> Iterator[str]:
    """Yield the identifiers a text can mention an entity by, besides its IRI: its CURIE, then its ID, if it has one.

    An ID is the end of the IRI: the CURIE's local part, if that has an underscore, or the CURIE with an underscore for
    its colon.

    Examples:
        >>> iri = "http://purl.obolibrary.org/obo/HP_0001250"
        >>> list(identifiers("HP:0001250", iri)), list(identifiers("obo:HP_0001250", iri))
        (['HP:0001250', 'HP_0001250'], ['obo:HP_0001250', 'HP_0001250'])
        >>> list(identifiers("ex:heart", "http://example.org/heart"))
        ['ex:heart']
    """
    yield curie
    prefix, _, local = curie.partition(":")
    if "_" in local:
        yield local
    if iri.endswith(joined := f"{prefix}_{local}"):
        yield joined


def _keys(connection: sqlite3.Connection) -> Iterator[str]:
    """Yield the trie's keys: the names', and the entities' identifiers'."""
    yield from (key for (key,) in connection.execute("SELECT key FROM name_key"))
    for curie, iri in connection.execute("SELECT curie, iri FROM entity WHERE curie IS NOT NULL"):
        yield from (key for identifier in identifiers(curie, iri) if (key := _key(identifier)))


def _key(text: str) -> str | None:
    """Return the trie's key of a name or identifier; None if it has no tokens, or is too long."""
    tokens = words(text)
    if not 0 < len(tokens) <= MAX_NAME_TOKENS:
        return None
    key = TokenTrie.key(tokens)
    return key if len(key) <= MAX_KEY_CHARS else None

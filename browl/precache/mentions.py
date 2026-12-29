"""The mentions pre-caching hook (P-88): what `browl.mentions` finds entity mentions with.

`mention_trie` holds the tokens of the entities' names and identifiers. `mention_id` leads from each identifier to the
entities whose own it is, and `mention_name` from each name to the annotation values it came from (DESIGN.md §3, Entity
mentions in prose).
"""

import functools
import sqlite3
from collections.abc import Collection, Iterator

from browl.names import properties_by_iri
from browl.precache.core import PreCacheContext, hook
from browl.settings import Settings
from browl.tokenizer import words
from browl.trie import MAX_KEY_CHARS, TokenTrie

MAX_NAME_TOKENS = 50
"""The most tokens of a name or identifier; a longer one, or one whose key is longer than `browl.trie.MAX_KEY_CHARS`, is
left out."""

_ID_STARTS = "/#:"


@hook("id_properties", "extra_prefixes")
async def mentions(context: PreCacheContext) -> None:
    """Fill `mention_trie`, `mention_id` and `mention_name` (`fill_mentions`).

    The names hook must have set the CURIEs, and the annotation values hook filled its tables.
    """
    await context.db.run(functools.partial(fill_mentions, id_property_iris(context.job.settings)))


def id_property_iris(settings: Settings) -> list[str]:
    """Return the IRIs of the properties whose values are entities' own IDs (`ID_PROPERTIES`)."""
    return list(properties_by_iri(settings.id_properties, settings))


def fill_mentions(id_properties: Collection[str], connection: sqlite3.Connection) -> None:
    """Fill the tables from `annotation_value`'s names and IDs, and the entities' IRIs, CURIEs and `iri_id`s.

    Args:
        id_properties: The ID properties' IRIs (`id_property_iris`).
        connection: The derived database.
    """
    connection.execute("CREATE TEMP TABLE id_key (key TEXT NOT NULL, type TEXT NOT NULL, entity INTEGER NOT NULL)")
    connection.execute(
        "CREATE TEMP TABLE name_key (key TEXT NOT NULL, property INTEGER NOT NULL, value INTEGER NOT NULL)"
    )
    try:
        connection.executemany("INSERT INTO id_key VALUES (?, ?, ?)", _id_keys(connection, id_properties))
        named = default_properties(connection)
        values = connection.execute(
            f"SELECT property, rowid, value FROM annotation_value WHERE property IN ({placeholders(named)})",
            tuple(named),
        )
        connection.executemany(
            "INSERT INTO name_key VALUES (?, ?, ?)",
            ((key, property_, value) for property_, value, text in values if (key := _key(text))),
        )
        keys = connection.execute("SELECT key FROM id_key UNION ALL SELECT key FROM name_key")
        trie = TokenTrie(key for (key,) in keys)
        connection.execute("INSERT INTO mention_trie (id, trie) VALUES (1, ?)", (trie.to_bytes(),))
        connection.create_function("name_id", 1, trie.id, deterministic=True)
        connection.execute(
            "INSERT INTO mention_id SELECT DISTINCT name_id(key), type, entity FROM id_key ORDER BY 1, 2, 3"
        )
        connection.execute(
            "INSERT INTO mention_name SELECT name_id(key), property, value FROM name_key ORDER BY 1, 2, 3"
        )
        connection.create_function("name_id", 1, None)
    finally:
        connection.execute("DROP TABLE name_key")
        connection.execute("DROP TABLE id_key")


def default_properties(connection: sqlite3.Connection) -> set[int]:
    """Return the ids of the name-like properties whose values a search reads by default, sub-properties' included."""
    rows = connection.execute(
        "SELECT id FROM search_property WHERE NOT prose AND (by_default OR id IN"
        " (SELECT s.sub FROM sub_property AS s JOIN search_property AS p ON p.id = s.property WHERE p.by_default))"
    )
    return {id_ for (id_,) in rows}


def with_sub_properties(connection: sqlite3.Connection, iris: Collection[str]) -> set[int]:
    """Return the ids of the properties with these IRIs, and of their sub-properties, that `search_property` has."""
    listed = f"SELECT id FROM search_property WHERE iri IN ({placeholders(iris)})"
    rows = connection.execute(
        f"WITH listed AS ({listed}) SELECT id FROM listed"
        " UNION SELECT sub FROM sub_property WHERE property IN (SELECT id FROM listed)",
        tuple(iris),
    )
    return {id_ for (id_,) in rows}


def iri_id(iri: str) -> str | None:
    """Return the ID an IRI ends with: its last part, if its last underscore has a digit after it; None if it has none.

    So a name such as `part_of` isn't an ID.

    Examples:
        >>> iri_id("http://purl.obolibrary.org/obo/HP_0001250"), iri_id("http://example.org/onto#APOLLO_SV_00000001")
        ('HP_0001250', 'APOLLO_SV_00000001')
        >>> iri_id("http://purl.obolibrary.org/obo/part_of"), iri_id("http://example.org/RID1301")
        (None, None)
    """
    last = iri[max(map(iri.rfind, _ID_STARTS)) + 1 :]
    prefix, _, number = last.rpartition("_")
    return last if prefix and any(char.isdecimal() for char in number) else None


def placeholders(values: Collection[object]) -> str:
    """Return a placeholder for each value, for an SQL list."""
    return ", ".join("?" * len(values))


def _id_keys(connection: sqlite3.Connection, id_properties: Collection[str]) -> Iterator[tuple[str, str, int]]:
    """Yield the key of each of the entities' own IDs, with the entity's type and id; some repeatedly."""
    for entity, type_, iri, curie in connection.execute("SELECT id, type, iri, curie FROM entity"):
        for key in {key for text in (iri, curie, iri_id(iri)) if text is not None and (key := _key(text))}:
            yield key, type_, entity
    properties = with_sub_properties(connection, id_properties)
    rows = connection.execute(
        "SELECT v.value, e.type, e.id FROM annotation_value AS v JOIN entity AS e ON e.id = v.entity"
        f" WHERE v.property IN ({placeholders(properties)})",
        tuple(properties),
    )
    yield from ((key, type_, entity) for value, type_, entity in rows if (key := _key(value)))


def _key(text: str) -> str | None:
    """Return the trie's key of a name or identifier; None if it has no tokens, or is too long."""
    tokens = words(text)
    if not 0 < len(tokens) <= MAX_NAME_TOKENS:
        return None
    key = TokenTrie.key(tokens)
    return key if len(key) <= MAX_KEY_CHARS else None

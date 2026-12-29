"""The mentions pre-caching hook (P-88): what `browl.mentions` finds entity mentions with.

`mention_trie` holds the tokens of the entities' names and identifiers. `mention_id` leads from each identifier to the
entities whose own it is, and `mention_name` from each name to the annotation values it came from (DESIGN.md §3, Entity
mentions in prose).
"""

import functools
import signal
import sqlite3
import sys
from collections.abc import Collection, Iterator
from pathlib import Path

from browl import derived, trie_builder
from browl.derived import placeholders
from browl.jobtypes import StageError
from browl.names import properties_by_iri
from browl.precache.core import PreCacheContext, hook
from browl.process import run_process
from browl.settings import Settings
from browl.tokenizer import words
from browl.trie import MAX_KEY_CHARS, TokenTrie

MAX_VALUE_CHARS = 10 * MAX_KEY_CHARS
"""The longest value whose tokens are read: a longer one, which can have millions, is left out as too long. A key is
shorter than its value only by what the tokenizer leaves out, mostly repeated spaces."""

MAX_NAME_TOKENS = 50
"""The most tokens of a name or identifier; a longer one, or one whose key is longer than `browl.trie.MAX_KEY_CHARS`, is
left out."""

KEY_BUDGET_BYTES = 750_000_000
"""The most the trie's keys may cost in all: their bytes, in UTF-8, and `KEY_OVERHEAD_BYTES` more for each.

It bounds the memory that building the trie takes, to about 8 times the cost, so 6 GB at most. It also keeps the trie
under SQLite's limit for a value, a billion bytes, because a trie is at most 1.1 times the size of its keys, however
random. NCBITaxon's keys cost 421 million (research/P-88)."""

KEY_OVERHEAD_BYTES = 12
"""What a key costs beside its bytes, because the build takes memory for each key, however short: about 100 bytes, and
at most 8 for each byte of the key. With 12, random keys of 5 to 1,000 bytes all take about 6 to 8 times their cost."""

TRIE_TIMEOUT_S = 600.0
"""How long building the trie may take: NCBITaxon's takes about 6 s."""

_ID_STARTS = "/#:"

_STAGED = "SELECT key FROM id_key UNION ALL SELECT key FROM name_key"
"""The keys `_stage_keys` staged."""


@hook("id_properties", "extra_prefixes")
async def mentions(context: PreCacheContext) -> None:
    """Fill `mention_trie`, `mention_id` and `mention_name`, as `fill_mentions` does, but with the trie built apart.

    The names hook must have set the CURIEs, and the annotation values hook filled its tables. The keys go to the
    process that builds the trie, and the trie comes back, in scratch files, which the database's build deletes if this
    fails or is cancelled (`browl.derived.scratch_path`).

    Raises:
        StageError: The keys are over `KEY_BUDGET_BYTES`, or the trie couldn't be built.
    """
    keys, trie = await context.db.run(functools.partial(_write_keys, id_property_iris(context.job.settings)))
    await build_trie(keys, trie)
    await context.db.run(functools.partial(_fill_from, keys, trie))


async def build_trie(keys: Path, trie: Path) -> None:
    """Build the trie of the keys in a file, into another, in a process of its own (`browl.trie_builder`).

    Raises:
        StageError: It failed, or was stopped at its time limit or as the volume ran low on space.
    """
    activity = "building the trie of names and IDs"
    completed = await run_process(
        [sys.executable, "-m", trie_builder.__name__, str(keys), str(trie)],
        timeout_s=TRIE_TIMEOUT_S,
        watch=[trie.parent],
        name="trie builder",
    )
    if reason := completed.limit_reason(activity, f"{TRIE_TIMEOUT_S:g} s"):
        raise StageError(reason)
    if completed.status == -signal.SIGKILL or any(MemoryError.__name__ in line for line in completed.tail):
        raise StageError(f"memory limit: {activity} most likely ran out of memory: the app container's or the host's")
    if not completed.ok:
        raise StageError(f"{activity} failed (exit status {completed.status}):\n{completed.output}")


def id_property_iris(settings: Settings) -> list[str]:
    """Return the IRIs of the properties whose values are entities' own IDs (`ID_PROPERTIES`)."""
    return list(properties_by_iri(settings.id_properties, settings))


def fill_mentions(id_properties: Collection[str], connection: sqlite3.Connection) -> None:
    """Fill the tables from `annotation_value`'s names and IDs, and the entities' IRIs, CURIEs and `iri_id`s.

    It builds the trie in this process, which holds the GIL meanwhile, so the hook (`mentions`) doesn't use it.

    Args:
        id_properties: The ID properties' IRIs (`id_property_iris`).
        connection: The derived database.

    Raises:
        StageError: The keys are over `KEY_BUDGET_BYTES`.
    """
    _stage_keys(id_properties, connection)
    _fill_staged(TokenTrie(_staged_keys(connection)).to_bytes(), connection)


def _write_keys(id_properties: Collection[str], connection: sqlite3.Connection) -> tuple[Path, Path]:
    """Stage the keys and write them to a scratch file; return its path, and the one for the trie."""
    _stage_keys(id_properties, connection)
    keys, trie = (derived.scratch_path(connection, name) for name in ("mention-keys", "mention-trie"))
    trie_builder.write_keys(_staged_keys(connection), keys)
    return keys, trie


def _fill_from(keys: Path, trie: Path, connection: sqlite3.Connection) -> None:
    """Fill the tables from the staged keys and the trie in a file, deleting both scratch files."""
    keys.unlink()
    data = trie.read_bytes()
    trie.unlink()
    _fill_staged(data, connection)


def _stage_keys(id_properties: Collection[str], connection: sqlite3.Connection) -> None:
    """Stage the keys of the entities' IDs in `id_key`, and those of the names in `name_key`, for `_fill_staged`.

    Raises:
        StageError: They're over `KEY_BUDGET_BYTES`.
    """
    connection.execute("CREATE TEMP TABLE id_key (key TEXT NOT NULL, type TEXT NOT NULL, entity INTEGER NOT NULL)")
    connection.execute(
        "CREATE TEMP TABLE name_key (key TEXT NOT NULL, property INTEGER NOT NULL, value INTEGER NOT NULL)"
    )
    connection.executemany("INSERT INTO id_key VALUES (?, ?, ?)", _id_keys(connection, id_properties))
    named = default_properties(connection)
    values = connection.execute(
        f"SELECT property, rowid, value FROM annotation_value WHERE property IN ({placeholders(named)})", tuple(named)
    )
    connection.executemany(
        "INSERT INTO name_key VALUES (?, ?, ?)",
        ((key, property_, value) for property_, value, text in values if (key := _key(text))),
    )
    count, size = connection.execute(
        f"SELECT count(*), coalesce(sum(length(CAST(key AS BLOB))), 0) FROM ({_STAGED})"
    ).fetchone()
    if (cost := size + KEY_OVERHEAD_BYTES * count) > KEY_BUDGET_BYTES:
        raise StageError(
            f"the names and IDs to find in texts are too many or too long: {count:,}, of {size:,} bytes in all, cost"
            f" {cost:,} bytes, with {KEY_OVERHEAD_BYTES} more for each, over the limit of {KEY_BUDGET_BYTES:,}"
        )


def _staged_keys(connection: sqlite3.Connection) -> Iterator[str]:
    """Yield the staged keys. Some repeat, but few: on NCBITaxon, leaving them out would take longer than it saves."""
    for (key,) in connection.execute(_STAGED):
        yield key


def _fill_staged(data: bytes, connection: sqlite3.Connection) -> None:
    """Store the trie of the staged keys, as `TokenTrie.to_bytes` gives it, fill the other tables, and drop the keys."""
    trie = TokenTrie.from_bytes(data)
    connection.execute("INSERT INTO mention_trie (id, trie) VALUES (1, ?)", (data,))
    connection.create_function("name_id", 1, trie.id, deterministic=True)
    connection.execute("INSERT INTO mention_id SELECT DISTINCT name_id(key), type, entity FROM id_key ORDER BY 1, 2, 3")
    connection.execute("INSERT INTO mention_name SELECT name_id(key), property, value FROM name_key ORDER BY 1, 2, 3")
    connection.create_function("name_id", 1, None)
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
    if len(text) > MAX_VALUE_CHARS:
        return None
    tokens = words(text)
    if not 0 < len(tokens) <= MAX_NAME_TOKENS:
        return None
    key = TokenTrie.key(tokens)
    return key if len(key) <= MAX_KEY_CHARS else None

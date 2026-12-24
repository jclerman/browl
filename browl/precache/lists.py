"""The entity lists' pre-caching hook (P-60): `list_item`, `list_index` and `list_count`, every IRI in name order."""

import itertools
import logging
import sqlite3
from collections import Counter

from browl import caches
from browl.enums import EntityKind, EntityType
from browl.list_index import facets, index_name
from browl.names import sort_name
from browl.precache.core import BATCH_ROWS, PreCacheContext, hook

logger = logging.getLogger(__name__)

_LISTED = """
SELECT iri, display_name, entity, datatype, types, deprecated FROM (
    SELECT e.iri, e.display_name, e.id AS entity, d.id AS datatype, group_concat(e.type) AS types, e.deprecated,
        min(e.type)
    FROM entity AS e LEFT JOIN datatype AS d ON d.iri = e.iri
    WHERE e.type <> 'ontology' GROUP BY e.iri
    UNION ALL
    SELECT d.iri, d.display_name, NULL, d.id, NULL, d.deprecated, NULL
    FROM datatype AS d WHERE NOT EXISTS (SELECT 1 FROM entity AS e WHERE e.iri = d.iri AND e.type <> 'ontology')
)
ORDER BY sort_name(iri, display_name), iri
"""
"""Each listed IRI once, in name order: an entity's row is its first by type (`min`, whose row SQLite takes the other
columns from), with all its types. The ontology's own row isn't listed, as an ontology is no OWL entity."""


@hook()
async def lists(context: PreCacheContext) -> None:
    """Fill the entity lists' tables from `entity` and `datatype` (`fill_lists`); runs after the names hook."""
    await context.db.run(fill_lists)


def fill_lists(connection: sqlite3.Connection) -> None:
    """Fill `list_item`, `list_index` and `list_count` from `entity` and `datatype`, once they're named.

    IRIs are numbered from 1 by sort name (`browl.names.sort_name`), then IRI. The index is merged into one segment, so
    a query reads each term's rows from one place.
    """
    connection.create_function("sort_name", 2, sort_name, deterministic=True)
    counts: Counter[tuple[tuple[EntityKind, ...], bool]] = Counter()
    rows = enumerate(connection.execute(_LISTED), start=1)
    for batch in itertools.batched(rows, BATCH_ROWS):
        items, indexed = [], []
        for position, (iri, name, entity, datatype, types, deprecated) in batch:
            kinds = _kinds(types, datatype is not None)
            counts[kinds, bool(deprecated)] += 1
            items.append((position, entity, datatype))
            indexed.append((position, facets(kinds, bool(deprecated)), index_name(name or iri)))
        connection.executemany("INSERT INTO list_item VALUES (?, ?, ?)", items)
        connection.executemany("INSERT INTO list_index (rowid, facet, name) VALUES (?, ?, ?)", indexed)
    connection.execute("INSERT INTO list_index (list_index) VALUES ('optimize')")
    connection.executemany(
        "INSERT INTO list_count VALUES (?, ?, ?)",
        sorted((" ".join(kinds), deprecated, count) for (kinds, deprecated), count in counts.items()),
    )
    logger.info("Listed %d entities", counts.total())


@caches.lru_cache(maxsize=128)  # the sets of types that IRIs have: a handful
def _kinds(types: str | None, datatype: bool) -> tuple[EntityKind, ...]:
    """Return the kinds of an IRI with these entity types, comma-separated, and as a datatype, in `EntityKind` order."""
    found = {EntityKind[EntityType(type_).name] for type_ in (types.split(",") if types else ())}
    if datatype:
        found.add(EntityKind.DATATYPE)
    return tuple(kind for kind in EntityKind if kind in found)

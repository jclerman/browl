"""The members pre-caching hook (P-48): the `member` table, each class's direct members and every named individual."""

import functools
import sqlite3

from browl.derived import ALL_INDIVIDUALS
from browl.enums import EntityType
from browl.names import sort_name
from browl.precache.core import PreCacheContext, batched, hook, sparql_file
from browl.rdf import Term


@hook()
async def members(context: PreCacheContext) -> None:
    """Fill `member`: each class's members, and every named individual under `ALL_INDIVIDUALS` (DESIGN.md §2.5).

    A class's members are the named individuals with an `rdf:type` triple naming it (`member-types.rq`), kept where
    both are entities, each once. All the individuals under the stand-in are numbered from 0 by their sort names
    (`sort_name`), then IRI, and each class's members in that order. `type_index` numbers an individual's types alike,
    by the classes' sort names, then IRI. Runs after the names hook, for the display names.
    """
    await context.db.run(create_staging)
    async with context.bulk_select(sparql_file("member-types.rq")) as stream:
        columns = tuple(stream.variables.index(name) for name in ("individual", "class"))
        async for batch in batched(stream):
            await context.db.run(functools.partial(_stage, batch, columns))
    await context.db.run(fill_staged)
    await context.db.create_indexes("member")


def create_staging(connection: sqlite3.Connection) -> None:
    """Create the staging table of the types query's rows, (individual IRI, class IRI), for `fill_staged`."""
    connection.execute("CREATE TEMP TABLE member_staging (individual TEXT NOT NULL, class TEXT NOT NULL)")


def _stage(batch: list[tuple[Term | None, ...]], columns: tuple[int, ...], connection: sqlite3.Connection) -> None:
    """Stage a batch of the types query's rows, whose (individual, class) columns are at these indexes."""
    individual, class_ = columns
    connection.executemany(
        "INSERT INTO member_staging VALUES (?, ?)", [(str(row[individual]), str(row[class_])) for row in batch]
    )


def fill_staged(connection: sqlite3.Connection) -> None:
    """Fill `member` from the staged types and `entity`, in its primary key's order, and drop the temporary tables."""
    individual, class_ = EntityType.NAMED_INDIVIDUAL.value, EntityType.CLASS.value
    connection.create_function("sort_name", 2, sort_name, deterministic=True)
    connection.execute(
        "CREATE TEMP TABLE member_typed AS"
        " SELECT DISTINCT c.id AS class, i.id AS individual"
        " FROM member_staging AS s JOIN entity AS i ON i.iri = s.individual AND i.type = ?"
        " JOIN entity AS c ON c.iri = s.class AND c.type = ?",
        (individual, class_),
    )
    # Each name sorted once, not once per type or member.
    connection.execute("CREATE TEMP TABLE member_order (individual INTEGER PRIMARY KEY, position INTEGER NOT NULL)")
    connection.execute(
        "INSERT INTO member_order"
        " SELECT id, row_number() OVER (ORDER BY sort_name(iri, display_name), iri) - 1 FROM entity WHERE type = ?",
        (individual,),
    )
    connection.execute(
        "CREATE TEMP TABLE member_class AS"
        " SELECT class, row_number() OVER (ORDER BY sort_name(entity.iri, entity.display_name), entity.iri) AS rank"
        " FROM (SELECT DISTINCT class FROM member_typed) JOIN entity ON entity.id = class"
    )
    connection.execute(
        "INSERT INTO member (class, position, individual, type_index, type_count)"
        " SELECT ?, o.position, o.individual, NULL, coalesce(t.count, 0) FROM member_order AS o LEFT JOIN"
        "  (SELECT individual, count(*) AS count FROM member_typed GROUP BY individual) AS t USING (individual)"
        " ORDER BY o.position",
        (ALL_INDIVIDUALS,),
    )
    connection.execute(
        "INSERT INTO member (class, position, individual, type_index, type_count)"
        " SELECT t.class, row_number() OVER (PARTITION BY t.class ORDER BY o.position) - 1, t.individual,"
        "  row_number() OVER (PARTITION BY t.individual ORDER BY c.rank) - 1, count(*) OVER (PARTITION BY t.individual)"
        " FROM member_typed AS t JOIN member_order AS o USING (individual) JOIN member_class AS c USING (class)"
        " ORDER BY 1, 2"
    )
    for table in ("member_staging", "member_typed", "member_order", "member_class"):
        connection.execute(f"DROP TABLE {table}")

"""The members pre-caching hook (P-48): the `member` table, each class's direct members and every named individual."""

import functools
import sqlite3

from browl.derived import ALL_INDIVIDUALS, EntityType
from browl.precache.core import PreCacheContext, batched, hook, sparql_file
from browl.precache.usage_table import sort_name
from browl.rdf import Term

NO_CLASS_RANK = -1
"""The `class_rank` of the stand-in's rows, so an individual's types are its rows with a rank of 0 or more."""


@hook()
async def members(context: PreCacheContext) -> None:
    """Fill `member`: each class's members, and every named individual under `ALL_INDIVIDUALS` (DESIGN.md §2.5).

    A class's members are the named individuals with an `rdf:type` triple naming it (`member-types.rq`), kept where
    both are entities, each once. Each class's are numbered from 0 by their sort names (`sort_name`), then IRI, and so
    are all the individuals under the stand-in. `class_rank` orders an individual's types by name: each class's place
    among the classes with members, by sort name then IRI. Runs after the names hook, for the display names.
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
    connection.create_function("sort_name", 2, sort_name, deterministic=True)


def _stage(batch: list[tuple[Term | None, ...]], columns: tuple[int, ...], connection: sqlite3.Connection) -> None:
    individual, class_ = columns
    connection.executemany(
        "INSERT INTO member_staging VALUES (?, ?)", [(str(row[individual]), str(row[class_])) for row in batch]
    )


def fill_staged(connection: sqlite3.Connection) -> None:
    """Fill `member` from the staged types and `entity`, in its primary key's order, and drop the staging table."""
    individual, class_ = EntityType.NAMED_INDIVIDUAL.value, EntityType.CLASS.value
    connection.execute(
        "INSERT INTO member (class, position, individual, class_rank)"
        " SELECT ?, row_number() OVER (ORDER BY sort_name(iri, display_name), iri) - 1, id, ?"
        " FROM entity WHERE type = ? ORDER BY 2",
        (ALL_INDIVIDUALS, NO_CLASS_RANK, individual),
    )
    connection.execute(
        "CREATE TEMP TABLE member_typed AS"
        " SELECT DISTINCT c.id AS class, i.id AS individual, i.iri AS individual_iri,"
        "  sort_name(i.iri, i.display_name) AS individual_name"
        " FROM member_staging AS s JOIN entity AS i ON i.iri = s.individual AND i.type = ?"
        " JOIN entity AS c ON c.iri = s.class AND c.type = ?",
        (individual, class_),
    )
    # Each class's sort name once, not once per member.
    connection.execute(
        "CREATE TEMP TABLE member_class AS"
        " SELECT class, row_number() OVER (ORDER BY sort_name(entity.iri, entity.display_name), entity.iri) - 1"
        "  AS class_rank"
        " FROM (SELECT DISTINCT class FROM member_typed) JOIN entity ON entity.id = class"
    )
    connection.execute(
        "INSERT INTO member (class, position, individual, class_rank)"
        " SELECT t.class, row_number() OVER (PARTITION BY t.class ORDER BY t.individual_name, t.individual_iri) - 1,"
        "  t.individual, r.class_rank"
        " FROM member_typed AS t JOIN member_class AS r USING (class) ORDER BY 1, 2"
    )
    connection.execute("DROP TABLE member_staging")
    connection.execute("DROP TABLE member_typed")
    connection.execute("DROP TABLE member_class")

"""The names pre-caching hook (P-11): the `prefix` and `name_value` tables, and each entity's CURIE and display name.

Datatypes, which `entity` lacks, are named as entities are (`_NAMED`).
"""

import functools
import sqlite3
from collections.abc import Sequence

from browl.fuseki import NamedQuery
from browl.names import BLANK, LAST_CHAR, curie_prefixes, name_property_iris, normalize, rank_tables
from browl.precache.core import PREFIXES, PreCacheContext, batched, hook
from browl.rdf import Literal, Term

NAME_VALUES = """SELECT ?entity ?name ?property ?value
WHERE {{
  VALUES ?name {{ {properties} }}
  ?property rdfs:subPropertyOf* ?name .
  ?entity ?property ?value .
  FILTER (isIRI(?entity) && isLiteral(?value))
}}"""
"""Every value of each name property (`{properties}`: their IRIs, in `<>`) and of its sub-properties, transitively
(rdfs5, rdfs7), through a property path rather than an RDFS-inferring dataset (DESIGN.md §2.5). The path's zero-length
step gives the name property itself, and it reaches each property once, however the sub-properties cycle."""


_DATATYPE_VALUES = "datatype_name_value"
"""The temporary table of the datatypes' name values, which only serve to name them; its `entity` is `datatype.id`."""
_NAMED = {"entity": "name_value", "datatype": _DATATYPE_VALUES}
"""The tables whose rows get a CURIE and a display name, each with the table of its rows' name values."""


@hook("name_properties", "language_ranking", "extra_prefixes")
async def names(context: PreCacheContext) -> None:
    """Fill `prefix` and `name_value`, then set each entity's and datatype's CURIE and display name (DESIGN.md §2.7).

    The prefixes are the built-in ones, overridden by those the ontology file declares, overridden by `EXTRA_PREFIXES`
    (O-11; `browl.names.curie_prefixes`). The name values come from one bulk query (`NAME_VALUES`), over the imports
    too; an IRI that isn't a declared entity's is left out. A value under a name property both directly and through a
    sub-property is stored once, as direct.
    """
    settings = context.job.settings
    prefixes = curie_prefixes(context.job.prefixes, settings.extra_prefixes)
    await context.db.run(functools.partial(store_prefixes, prefixes))
    await context.db.run(functools.partial(set_curies, prefixes))
    await context.db.create_indexes("entity.curie")

    properties = name_property_iris(settings)
    await context.db.run(_create_staging)
    if properties:
        listed = " ".join(f"<{iri}>" for iri in properties)
        query = NamedQuery("name-values", NAME_VALUES.format(properties=listed), PREFIXES)
        async with context.bulk_select(query) as stream:
            columns = tuple(stream.variables.index(name) for name in ("entity", "name", "property", "value"))
            async for batch in batched(stream):
                await context.db.run(functools.partial(_stage, batch, columns))
    await context.db.run(_store_name_values)
    await context.db.create_indexes("name_value")
    await context.db.run(functools.partial(_set_display_names, properties, settings.language_ranking))


def store_prefixes(prefixes: Sequence[tuple[str, str]], connection: sqlite3.Connection) -> None:
    """Store the CURIE prefixes, as (name, namespace), in `prefix`."""
    connection.executemany("INSERT INTO prefix (prefix, namespace) VALUES (?, ?)", sorted(prefixes))


def set_curies(prefixes: Sequence[tuple[str, str]], connection: sqlite3.Connection) -> None:
    """Set each entity's and datatype's CURIE, by the first prefix whose namespace is a proper prefix of its IRI.

    They're taken in the order given, `browl.names.curie_prefixes`', as `browl.names.curie`, for IRIs that aren't
    entities, takes them too. Each prefix updates the rows in its namespace's range of the IRI index, so the IRIs aren't
    scanned once per prefix.
    """
    for table in _NAMED:
        for name, namespace in prefixes:
            connection.execute(
                f"UPDATE {table} SET curie = ? || substr(iri, ?) WHERE iri > ? AND iri < ? AND curie IS NULL",
                (f"{name}:", len(namespace) + 1, namespace, namespace + LAST_CHAR),
            )


def _create_staging(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TEMP TABLE name_staging (iri TEXT NOT NULL, name_property TEXT NOT NULL, value TEXT NOT NULL,"
        " normalized TEXT NOT NULL, language TEXT, direct INTEGER NOT NULL)"
    )
    connection.execute(f"CREATE TEMP TABLE {_DATATYPE_VALUES} AS SELECT * FROM name_value LIMIT 0")


def _stage(batch: list[tuple[Term | None, ...]], columns: tuple[int, ...], connection: sqlite3.Connection) -> None:
    """Stage a batch of the name values query's rows, keyed by IRI, normalizing each value on the database's thread."""
    entity, name_property, asserted, value = columns
    rows = []
    for row in batch:
        literal = row[value]
        assert isinstance(literal, Literal)  # the query's filter
        direct = row[asserted] == row[name_property]
        text = literal.value
        rows.append((str(row[entity]), str(row[name_property]), text, normalize(text), literal.language, direct))
    connection.executemany("INSERT INTO name_staging VALUES (?, ?, ?, ?, ?, ?)", rows)


def _store_name_values(connection: sqlite3.Connection) -> None:
    """Fill the tables of name values from the staged rows, by id: for an entity, once for each of its types (punning).

    The staged rows are the outer loop, each looked up in the IRI index, however few the datatypes are.
    """
    for table, values in _NAMED.items():
        connection.execute(
            f"INSERT INTO {values} (entity, property, value, normalized, language, direct)"
            " SELECT n.id, s.name_property, s.value, s.normalized, s.language, max(s.direct)"
            f" FROM name_staging AS s CROSS JOIN {table} AS n ON n.iri = s.iri"
            " GROUP BY n.id, s.name_property, s.value, s.language ORDER BY n.id"
        )
    connection.execute("DROP TABLE name_staging")


def _set_display_names(properties: Sequence[str], ranking: Sequence[str], connection: sqlite3.Connection) -> None:
    """Set each entity's and datatype's display name (§2.7): its best name value, else its CURIE, else its IRI.

    Values rank by property position, then language (`browl.names.language_rank`), then direct before entailed, then
    shorter, then lexical order (by code point); a blank value (`browl.names.BLANK`) is skipped, as it would leave
    links without text. The ontology's display name is its title (`meta.title`) if it has one.
    """
    for table, values in _NAMED.items():
        with rank_tables(connection, properties, ranking, values):
            connection.execute(
                f"UPDATE {table} SET display_name = best.value FROM ("
                " SELECT entity, value, row_number() OVER (PARTITION BY entity ORDER BY p.rank, l.rank, direct DESC,"
                "  length(value), value) AS place"
                f" FROM {values} AS v JOIN property_rank AS p USING (property)"
                " JOIN language_rank AS l ON l.language IS v.language"
                " WHERE trim(value, ?) <> ''"
                f") AS best WHERE best.place = 1 AND {table}.id = best.entity",
                (BLANK,),
            )
    connection.execute(
        "UPDATE entity SET display_name = (SELECT title FROM meta)"
        " WHERE type = 'ontology' AND (SELECT title FROM meta) IS NOT NULL"
    )
    for table in _NAMED:
        connection.execute(f"UPDATE {table} SET display_name = coalesce(curie, iri) WHERE display_name IS NULL")
    connection.execute(f"DROP TABLE {_DATATYPE_VALUES}")

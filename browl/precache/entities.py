"""The entities pre-caching hook (P-10): the `entity`, `hash_prefix` and `type_count` tables."""

import functools
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field

from browl.annotation_properties import BUILT_IN, TESTED_TYPES, is_annotation_property
from browl.derived import EntityType
from browl.precache.core import PreCacheContext, batched, has_loaded_imports, hook, logged_iri, sparql_file
from browl.rdf import OWL, Term
from browl.urls import URLMapper

logger = logging.getLogger(__name__)


ENTITY_TYPES = {
    f"{OWL}Class": EntityType.CLASS,
    f"{OWL}ObjectProperty": EntityType.OBJECT_PROPERTY,
    f"{OWL}DatatypeProperty": EntityType.DATA_PROPERTY,
    f"{OWL}AnnotationProperty": EntityType.ANNOTATION_PROPERTY,
    f"{OWL}NamedIndividual": EntityType.NAMED_INDIVIDUAL,
}
"""The entity types the entity list (`entity-list.rq`) has, by their OWL classes; the ontology itself comes from the
header (`entities`)."""

PREDICATES = """SELECT ?property
WHERE { ?s ?property ?o }
GROUP BY ?property"""
"""Every predicate of the ontology's own triples, once each: a scan grouped by predicate, which costs no more than one
that counts them, while a `FILTER` on each triple would cost five times as much (research/P-51)."""

GRAPHS_PREDICATES = """SELECT ?property
WHERE { { ?s ?property ?o } UNION { GRAPH ?g { ?s ?property ?o } } }
GROUP BY ?property"""
"""Every predicate of the ontology's and its imports' triples, once per graph: run with no default graph named, so
Fuseki needn't merge the graphs as a set, which takes 12 times as long (research/P-51)."""

PROPERTY_TYPES = f"""SELECT ?property ?type
WHERE {{
  VALUES ?type {{ {" ".join(f"<{iri}>" for iri in sorted(TESTED_TYPES))} }}
  ?property rdf:type ?type .
  FILTER isIRI(?property)
}}"""
"""The types of properties that the annotation-property test reads (`browl.annotation_properties.TESTED_TYPES`)."""

SUB_PROPERTIES = """SELECT ?sub ?super
WHERE {
  ?sub rdfs:subPropertyOf ?super .
  FILTER (isIRI(?sub) && isIRI(?super))
}"""
"""Every sub-property triple between IRIs."""

_LOGGED_IRIS = 10  # the most IRIs a warning lists


@hook("base_url", "reserved_prefix")
async def entities(context: PreCacheContext) -> None:
    """Fill `entity`, with each entity's URL path and fragment (`browl.urls.URLMapper`), `hash_prefix` and `type_count`.

    The entities are the ontology itself, whose IRI the `meta` row holds, every declared class, property and named
    individual, from one bulk query (`entity-list.rq`), and every annotation property the ontology or its imports use
    but don't declare (`used_annotation_properties`; U-55). All but the built-in ones are marked `undeclared`, a
    warning lists them, and `type_count` leaves them out. The URLs are computed on the database's thread, off the event
    loop. IRIs whose native or proxied URL would be under the reserved prefix get the fallback URL, and a warning lists
    them (O-3).
    `display_name` and `curie` are left NULL, for the names hook (`browl.precache.names`).
    """
    settings = context.job.settings
    mapper = URLMapper(settings.base_url, settings.reserved_prefix)
    reserved = Reserved()
    ontology = await context.db.run(
        lambda connection: connection.execute("SELECT ontology_iri FROM meta").fetchone()[0]
    )
    if ontology is not None:
        await context.db.run(functools.partial(insert_entities, [(ontology, EntityType.ONTOLOGY)], mapper, reserved))
    async with context.bulk_select(sparql_file("entity-list.rq")) as stream:
        columns = tuple(stream.variables.index(name) for name in ("entity", "type"))
        async for batch in batched(stream):
            await context.db.run(functools.partial(_insert_listed, batch, columns, mapper, reserved))
    await context.db.create_indexes("entity")
    used = await used_annotation_properties(context)
    added = await context.db.run(functools.partial(_insert_undeclared, used, mapper, reserved))
    undeclared = sorted(iri for iri in added if iri not in BUILT_IN)
    if undeclared:
        logger.warning(
            "%d annotation properties are used but not declared, as OWL 2 DL requires: %r%s",
            len(undeclared),
            [logged_iri(iri) for iri in undeclared[:_LOGGED_IRIS]],
            " …" if len(undeclared) > _LOGGED_IRIS else "",
        )
    await context.db.run(fill_hash_prefix)
    await context.db.create_indexes("hash_prefix")
    await context.db.run(fill_type_count)
    if reserved.count:
        logger.warning(
            "%d entity IRIs would have URLs under the reserved prefix /%s, so they get fallback URLs: %r%s",
            reserved.count,
            settings.reserved_prefix,
            reserved.iris,
            " …" if reserved.count > len(reserved.iris) else "",
        )


@dataclass
class Reserved:
    """The entity IRIs whose URLs would be under the reserved prefix: how many, and the first few, cut short."""

    count: int = 0
    iris: list[str] = field(default_factory=list)


def _insert_listed(
    batch: list[tuple[Term | None, ...]],
    columns: tuple[int, ...],
    mapper: URLMapper,
    reserved: Reserved,
    connection: sqlite3.Connection,
) -> None:
    """Insert a batch of the entity list's rows (`insert_entities`), given its entity and type columns.

    Their terms are read as each row is inserted, on the database's thread rather than the event loop.
    """
    entity, kind = columns
    insert_entities(((str(row[entity]), ENTITY_TYPES[str(row[kind])]) for row in batch), mapper, reserved, connection)


def insert_entities(
    rows: Iterable[tuple[str, EntityType]],
    mapper: URLMapper,
    reserved: Reserved,
    connection: sqlite3.Connection,
    undeclared: AbstractSet[str] = frozenset(),
) -> None:
    """Insert entities with their URLs, counting in `reserved` those whose URLs would be under the reserved prefix.

    `undeclared` holds the IRIs of those to mark as undeclared annotation properties (`entity.undeclared`).
    """
    values = []
    for iri, kind in rows:
        url = mapper(iri)
        if url.reserved:
            reserved.count += 1
            if len(reserved.iris) < _LOGGED_IRIS:
                reserved.iris.append(logged_iri(iri))
        flag = bool(undeclared) and iri in undeclared
        values.append((iri, kind, url.path, url.fragment, flag))  # an EntityType is stored as TEXT, as a str is
    connection.executemany("INSERT INTO entity (iri, type, path, fragment, undeclared) VALUES (?, ?, ?, ?, ?)", values)


async def used_annotation_properties(context: PreCacheContext) -> set[str]:
    """Return the annotation properties the ontology or its imports use, declared or not (DESIGN.md §2.8).

    A property is used if it passes the annotation-property test (`browl.annotation_properties`) and is the predicate
    of a triple, whatever its subject, or if it's either end of a sub-property triple whose ends both pass it, as the
    OWLAPI makes both annotation properties.
    """
    query = GRAPHS_PREDICATES if has_loaded_imports(context.job.imports) else PREDICATES
    predicates: set[str] = set()
    async with context.bulk_select(query, imports=False) as stream:
        column = stream.variables.index("property")
        async for row in stream:
            predicates.add(str(row[column]))
    types: defaultdict[str, set[str]] = defaultdict(set)
    async with context.bulk_select(PROPERTY_TYPES) as stream:
        property_, type_ = (stream.variables.index(name) for name in ("property", "type"))
        async for row in stream:
            types[str(row[property_])].add(str(row[type_]))
    pairs: list[tuple[str, str]] = []
    async with context.bulk_select(SUB_PROPERTIES) as stream:
        sub, super_ = (stream.variables.index(name) for name in ("sub", "super"))
        async for row in stream:
            pairs.append((str(row[sub]), str(row[super_])))

    def passes(iri: str) -> bool:
        return is_annotation_property(iri, types.get(iri, set()))

    used = {iri for iri in predicates if passes(iri)}
    used.update(iri for pair in pairs if all(map(passes, pair)) for iri in pair)
    return used


def _insert_undeclared(
    used: Collection[str], mapper: URLMapper, reserved: Reserved, connection: sqlite3.Connection
) -> list[str]:
    """Insert the used annotation properties not declared as such, each marked `undeclared` unless it's a built-in one.

    Returns:
        Their IRIs, sorted.
    """
    declared = "SELECT 1 FROM entity WHERE iri = ? AND type = ?"
    added = sorted(
        iri for iri in used if connection.execute(declared, (iri, EntityType.ANNOTATION_PROPERTY)).fetchone() is None
    )
    rows = [(iri, EntityType.ANNOTATION_PROPERTY) for iri in added]
    insert_entities(rows, mapper, reserved, connection, {iri for iri in added if iri not in BUILT_IN})
    return added


def fill_hash_prefix(connection: sqlite3.Connection) -> None:
    """Fill `hash_prefix` from `entity`: each path that hash entities' URLs have."""
    # In key order, from the entity_path index.
    connection.execute(
        "INSERT INTO hash_prefix SELECT DISTINCT path FROM entity WHERE fragment IS NOT NULL ORDER BY path"
    )


def fill_type_count(connection: sqlite3.Connection) -> None:
    """Fill `type_count` from `entity`: how many entities have each type, for the home page, the undeclared left out."""
    connection.execute(
        "INSERT INTO type_count SELECT type, count(*) FROM entity WHERE NOT undeclared GROUP BY type ORDER BY type"
    )

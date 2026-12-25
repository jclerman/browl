"""The entities pre-caching hook (P-10): the `entity`, `datatype`, `hash_prefix` and `type_count` tables."""

import functools
import heapq
import itertools
import logging
import sqlite3
from collections.abc import AsyncIterator, Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field

from browl.annotation_properties import (
    ANNOTATION_PROPERTY,
    BUILT_IN,
    DOMAIN,
    FACT_KINDS,
    RANGE,
    PropertyFacts,
    annotation_properties,
    candidates,
)
from browl.enums import EntityType
from browl.fuseki import NamedQuery
from browl.precache.core import (
    BATCH_ROWS,
    PREFIXES,
    PreCacheContext,
    batched,
    has_loaded_imports,
    hook,
    logged_iri,
    sparql_file,
)
from browl.rdf import OWL, RDFS, Term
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

DATATYPE = f"{RDFS}Datatype"
"""The class of the entity list's datatypes, which go to `datatype`, not `entity`, as they have no pages (U-52)."""

PROPERTY_FACTS = NamedQuery(
    "property-facts",
    f"""SELECT ?property ?kind
WHERE {{
  {{
    VALUES ?kind {{ {" ".join(f"<{iri}>" for iri in sorted(FACT_KINDS - {DOMAIN, RANGE}))} }}
    ?property rdf:type ?kind
  }}
  UNION
  {{
    VALUES ?kind {{ rdfs:domain rdfs:range }}
    ?property ?kind ?object
  }}
  FILTER isIRI(?property)
}}
GROUP BY ?property ?kind""",
    PREFIXES,
)
"""Each property's declared types and characteristics, and whether it has a domain or range, each once
(`browl.annotation_properties.PropertyFacts.kinds`)."""

SUB_PROPERTIES = NamedQuery(
    "sub-properties",
    """SELECT ?sub ?super
WHERE {
  ?sub rdfs:subPropertyOf ?super .
  FILTER (isIRI(?sub) && isIRI(?super))
}""",
    PREFIXES,
)
"""Every sub-property triple between IRIs."""

PREDICATES = NamedQuery(
    "predicates",
    """SELECT ?property
WHERE { ?s ?property ?o }
GROUP BY ?property""",
    PREFIXES,
)
"""Every predicate of the ontology's own triples, once each: a scan grouped by predicate, which costs no more than one
that counts them, while a `FILTER` on each triple would cost five times as much (research/P-51)."""

GRAPHS_PREDICATES = NamedQuery(
    "graphs-predicates",
    """SELECT ?property
WHERE { { ?s ?property ?o } UNION { GRAPH ?g { ?s ?property ?o } } }
GROUP BY ?property""",
    PREFIXES,
)
"""Every predicate of the ontology's and its imports' triples, once each: run with no default graph named, so Fuseki
needn't merge the graphs as a set, which takes 12 times as long (research/P-51)."""

STRUCTURAL = NamedQuery(
    "structural-evidence",
    """SELECT ?property
WHERE {
  VALUES ?property { $properties }
  {
    ?restriction owl:onProperty ?property ;
      owl:someValuesFrom|owl:allValuesFrom|owl:hasValue|owl:hasSelf ?filler .
  }
  UNION { ?property owl:inverseOf ?other }
  UNION { ?other owl:inverseOf ?property }
  UNION { ?property owl:propertyChainAxiom ?chain }
  UNION { ?owner (owl:propertyChainAxiom|owl:hasKey)/rdf:rest*/rdf:first ?property }
  UNION { ?all rdf:type owl:AllDisjointProperties ; owl:members/rdf:rest*/rdf:first ?property }
  UNION { ?assertion owl:assertionProperty ?property }
  UNION { ?atom <http://www.w3.org/2003/11/swrl#propertyPredicate> ?property }
}
GROUP BY ?property""",
    PREFIXES,
)
"""Which of some properties (`$properties`) have structural evidence of being object or data properties, as the OWLAPI
reads it (`browl.annotation_properties`): in a value restriction (not a cardinality one, which the OWLAPI can't parse on
an undeclared property), an inverse, a property chain, a key, an `owl:AllDisjointProperties`, a negative property
assertion or a SWRL atom. Each once."""

STRUCTURAL_BATCH = 500
"""How many properties one `STRUCTURAL` query asks about."""

_LOGGED_IRIS = 10  # the most IRIs a warning lists


@hook("base_url", "reserved_prefix")
async def entities(context: PreCacheContext) -> None:
    """Fill `entity`, with each entity's URL path and fragment (`browl.urls.URLMapper`), `hash_prefix` and `type_count`.

    The entities are the ontology itself, whose IRI the `meta` row holds, every declared class, property and named
    individual, from one bulk query (`entity-list.rq`), and every annotation property the ontology or its imports use
    but don't declare (`used_annotation_properties`; U-55). The annotation properties not declared in the files as
    uploaded (`browl.jobs.JobContext.declared_annotation_properties`), or else in the store, but for built-ins, are
    marked `undeclared`, a warning lists them, and `type_count` leaves them out. The query's declared datatypes have no
    pages, so they go to `datatype`. The URLs are computed on the database's thread, off the event loop. IRIs whose
    native or proxied URL would be under the reserved prefix get the fallback URL, and a warning lists them (O-3).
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
    await context.db.create_indexes("datatype")
    used, declared = await used_annotation_properties(context)
    undeclared = {iri for iri in used if iri not in BUILT_IN}
    for chunk in itertools.batched(sorted(used), BATCH_ROWS):
        await context.db.run(functools.partial(_insert_used, chunk, undeclared, mapper, reserved))
    if (uploaded := context.job.declared_annotation_properties) is not None:
        marked = sorted(iri for iri in declared - uploaded if iri not in BUILT_IN)
        await context.db.run(functools.partial(_mark_undeclared, marked))
        undeclared.update(marked)
    if undeclared:
        logger.warning(
            "%d annotation properties are used but not declared, as OWL 2 DL requires: %r%s",
            len(undeclared),
            [logged_iri(iri) for iri in heapq.nsmallest(_LOGGED_IRIS, undeclared)],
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
    """Insert a batch of the entity list's rows, given its entity and type columns, the datatypes apart.

    Their terms are read as each row is inserted, on the database's thread rather than the event loop.
    """
    entity, kind = columns
    rows = [(str(row[entity]), str(row[kind])) for row in batch]
    listed = ((iri, ENTITY_TYPES[type_]) for iri, type_ in rows if type_ != DATATYPE)
    insert_entities(listed, mapper, reserved, connection)
    insert_datatypes((iri for iri, type_ in rows if type_ == DATATYPE), connection)


def insert_datatypes(iris: Iterable[str], connection: sqlite3.Connection) -> None:
    """Insert declared datatypes, without their names, for the hooks that name entities."""
    connection.executemany("INSERT INTO datatype (iri) VALUES (?)", ((iri,) for iri in iris))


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
        values.append((iri, kind, url.path, url.fragment, iri in undeclared))  # an EntityType is stored as a str is
    connection.executemany("INSERT INTO entity (iri, type, path, fragment, undeclared) VALUES (?, ?, ?, ?, ?)", values)


async def used_annotation_properties(context: PreCacheContext) -> tuple[set[str], set[str]]:
    """Return the annotation properties the ontology or its imports use but don't declare (U-55), and those declared.

    The used ones include built-ins. The facts come from three queries, and a fourth for the undeclared properties'
    structural evidence, if there are any (`browl.annotation_properties`). The scan's predicates are kept only if they
    may be annotation properties, so an ontology that uses many declared ones holds none of them.
    """
    facts = PropertyFacts()
    async for property_, kind in _rows(context, PROPERTY_FACTS, ("property", "kind")):
        facts.kinds.setdefault(property_, set()).add(kind)
    async for sub, super_ in _rows(context, SUB_PROPERTIES, ("sub", "super")):
        facts.sub_properties.add((sub, super_))
    has_imports = has_loaded_imports(context.job.imports)
    scan = GRAPHS_PREDICATES if has_imports else PREDICATES
    async for (property_,) in _rows(context, scan, ("property",), imports=False):
        if facts.may_be_used(property_):
            facts.used.add(property_)
    for batch in itertools.batched(sorted(candidates(facts)), STRUCTURAL_BATCH):
        query = STRUCTURAL.filled({"$properties": " ".join(f"<{iri}>" for iri in batch)})
        async for (property_,) in _rows(context, query, ("property",)):
            facts.structural.add(property_)
    declared = {iri for iri, kinds in facts.kinds.items() if ANNOTATION_PROPERTY in kinds}
    return annotation_properties(facts), declared


async def _rows(
    context: PreCacheContext, query: NamedQuery, names: tuple[str, ...], imports: bool = True
) -> AsyncIterator[tuple[str, ...]]:
    """Yield a bulk query's rows, as the strings of the named variables' terms."""
    async with context.bulk_select(query, imports=imports) as stream:
        columns = [stream.variables.index(name) for name in names]
        async for row in stream:
            yield tuple(str(row[column]) for column in columns)


def _insert_used(
    batch: Iterable[str],
    undeclared: AbstractSet[str],
    mapper: URLMapper,
    reserved: Reserved,
    connection: sqlite3.Connection,
) -> None:
    """Insert used annotation properties not declared as such, those in `undeclared` marked so."""
    insert_entities(((iri, EntityType.ANNOTATION_PROPERTY) for iri in batch), mapper, reserved, connection, undeclared)


def _mark_undeclared(iris: Iterable[str], connection: sqlite3.Connection) -> None:
    """Mark annotation properties declared in the store undeclared: those the files as uploaded don't declare.

    After a reasoning run every entity is declared in the store, so the files' declarations decide.
    """
    rows = [(iri, EntityType.ANNOTATION_PROPERTY) for iri in iris]
    connection.executemany("UPDATE entity SET undeclared = 1 WHERE iri = ? AND type = ?", rows)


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

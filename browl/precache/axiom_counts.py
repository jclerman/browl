"""The axiom-counts pre-caching hook (P-17): `axiom_count`, from the triples (DESIGN.md §2.8, The axiom count)."""

import logging
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping
from collections.abc import Set as AbstractSet

from browl.annotation_properties import BUILT_IN, EXCLUDED_NAMESPACES
from browl.enums import AxiomCountKind, EntityType
from browl.fuseki import NamedQuery, SparqlError
from browl.precache.core import PreCacheContext, hook, sparql_file
from browl.rdf import OWL, RDF, RDFS, Literal, Term

logger = logging.getLogger(__name__)

DECLARATION_TYPES = frozenset(
    {f"{OWL}Class", f"{OWL}ObjectProperty", f"{OWL}DatatypeProperty", f"{OWL}AnnotationProperty"}
    | {f"{OWL}NamedIndividual", f"{RDFS}Datatype"}
)
"""The classes an `rdf:type` triple declares an entity with."""

CHARACTERISTICS = frozenset(
    f"{OWL}{name}Property"
    for name in ("Functional", "InverseFunctional", "Transitive", "Symmetric", "Asymmetric", "Reflexive", "Irreflexive")
)
"""The classes an `rdf:type` triple gives a property a characteristic with, a logical axiom."""

LOGICAL_PREDICATES = frozenset(
    {f"{RDFS}{name}" for name in ("subClassOf", "subPropertyOf", "domain", "range")}
    | {
        f"{OWL}{name}"
        for name in (
            "equivalentClass",
            "disjointWith",
            "disjointUnionOf",
            "hasKey",
            "equivalentProperty",
            "propertyDisjointWith",
            "inverseOf",
            "propertyChainAxiom",
            "sameAs",
            "differentFrom",
        )
    }
)
"""The vocabulary's predicates whose triple with an IRI subject is a logical axiom (or, for some subjects, another kind,
which the adjustments move)."""

VOCABULARIES = EXCLUDED_NAMESPACES
"""The vocabularies whose terms, as a predicate or a class, make no axiom unless listed above, or a built-in annotation
property."""

DATATYPE_DEFINITION, SYMMETRIC, NODE = "datatype_definition", "symmetric", "node"
"""The kinds of `axiom-adjustments.rq`'s counts."""

_TYPE = f"{RDF}type"

type Key = tuple[str, str | None]
"""A triple count's predicate and, for `rdf:type`, IRI class (None for a class expression)."""


@hook()
async def axiom_counts(context: PreCacheContext) -> None:
    """Fill `axiom_count`: how many of the ontology's own axioms there are of each kind (`browl.enums.AxiomCountKind`).

    The properties' kinds are those the entities hook stored (`property_kinds`), so it runs after that hook.
    """
    triples = _typed_apart(await _grouped(context, sparql_file("axiom-triples.rq")))
    not_axioms = await _grouped(context, sparql_file("axiom-not-triples.rq"))
    adjustments: Counter[str] = Counter()
    async with context.bulk_select(sparql_file("axiom-adjustments.rq"), imports=False) as stream:
        kind, count = (stream.variables.index(name) for name in ("kind", "count"))
        async for row in stream:
            match row[kind]:
                case Literal(value=value) if value in (DATATYPE_DEFINITION, SYMMETRIC, NODE):
                    adjustments[value] += _number(row[count])
                case other:
                    raise SparqlError(f"an axiom count query gave a kind of {other!r:.200}")
    property_axioms: dict[str, int] = {}
    async with context.bulk_select(sparql_file("axiom-property-axioms.rq"), imports=False) as stream:
        subject, count = (stream.variables.index(name) for name in ("s", "count"))
        async for row in stream:
            property_axioms[str(row[subject])] = _number(row[count])
    kinds = await context.db.run(property_kinds)
    counts = count_axioms(triples, not_axioms, adjustments, property_axioms, kinds)
    rows = [(kind.value, counts[kind]) for kind in AxiomCountKind]
    await context.db.insert("INSERT INTO axiom_count (kind, count) VALUES (?, ?)", rows)
    logger.info("The ontology has %d axioms: %r", sum(counts.values()), {kind.value: counts[kind] for kind in counts})


def property_kinds(connection: sqlite3.Connection) -> dict[str, set[EntityType]]:
    """Return each property's kinds as `entity` holds them: object, data and annotation property, the used ones too."""
    kinds: defaultdict[str, set[EntityType]] = defaultdict(set)
    rows = connection.execute("SELECT iri, type FROM entity WHERE type IN (?, ?, ?)", tuple(_PROPERTY_TYPES))
    for iri, type_ in rows:
        kinds[iri].add(EntityType(type_))
    return kinds


_PROPERTY_TYPES = (EntityType.OBJECT_PROPERTY, EntityType.DATA_PROPERTY, EntityType.ANNOTATION_PROPERTY)


def count_axioms(
    triples: Mapping[Key, int],
    not_axioms: Mapping[Key, int],
    adjustments: Mapping[str, int],
    property_axioms: Mapping[str, int],
    kinds: Mapping[str, AbstractSet[EntityType]],
) -> Counter[AxiomCountKind]:
    """Return the axioms of each kind, from the counts of the hook's queries.

    Args:
        triples: The ontology's triples (`axiom-triples.rq`).
        not_axioms: Those of them that aren't axioms whatever their predicate (`axiom-not-triples.rq`).
        adjustments: The corrections by kind (`axiom-adjustments.rq`).
        property_axioms: Each IRI's sub-property, domain and range triples (`axiom-property-axioms.rq`).
        kinds: Each property's kinds (`property_kinds`).
    """
    counts: Counter[AxiomCountKind] = Counter()
    for key, count in triples.items():
        kind = _kind(*key, kinds)
        if kind is not None:
            counts[kind] += count - not_axioms.get(key, 0)
    # An annotation property's sub-property, domain and range axioms are annotation axioms; a punned one's logical.
    moved = sum(count for iri, count in property_axioms.items() if kinds.get(iri) == {EntityType.ANNOTATION_PROPERTY})
    defined = adjustments.get(DATATYPE_DEFINITION, 0)
    counts[AxiomCountKind.LOGICAL] += adjustments.get(NODE, 0) - adjustments.get(SYMMETRIC, 0) - moved - defined
    counts[AxiomCountKind.ANNOTATION] += moved
    counts[AxiomCountKind.DATATYPE_DEFINITION] += defined
    for kind, count in counts.items():
        if count < 0:  # only a construct the queries misread: shown as none, not negative
            logger.warning("The axiom count of kind %s came to %d; counting none", kind.value, count)
            counts[kind] = 0
    return counts


def _kind(predicate: str, class_: str | None, kinds: Mapping[str, AbstractSet[EntityType]]) -> AxiomCountKind | None:
    """Return what kind of axiom a triple is, by its predicate and class; None if it isn't one."""
    if predicate == _TYPE:
        if class_ in DECLARATION_TYPES:
            return AxiomCountKind.DECLARATION
        if class_ is None or class_ in CHARACTERISTICS:
            return AxiomCountKind.LOGICAL
        return None if class_.startswith(VOCABULARIES) else AxiomCountKind.LOGICAL  # a class assertion
    if predicate in LOGICAL_PREDICATES:
        return AxiomCountKind.LOGICAL
    if EntityType.ANNOTATION_PROPERTY in kinds.get(predicate, ()):
        return AxiomCountKind.ANNOTATION  # a built-in too, unless it's declared an object or data property
    if predicate in BUILT_IN:
        return (
            AxiomCountKind.LOGICAL
        )  # declared an object or data property: a property assertion, as the OWLAPI reads it
    if predicate.startswith(VOCABULARIES):
        return None
    return AxiomCountKind.LOGICAL  # a property assertion, whether the property is declared or not


def _typed_apart(counts: Mapping[Key, int]) -> dict[Key, int]:
    """Return `axiom-triples.rq`'s counts with its `rdf:type` total made the count of those whose class isn't an IRI.

    The query counts every triple by predicate, and the `rdf:type` triples again by IRI class, as that's faster than
    counting them apart (see the query).

    Raises:
        SparqlError: The total is less than the counts by class.
    """
    typed = sum(count for (predicate, class_), count in counts.items() if predicate == _TYPE and class_ is not None)
    total = counts.get((_TYPE, None), 0)
    if total < typed:
        raise SparqlError(f"the axiom triples query counted {total} rdf:type triples, but {typed} by class")
    return {**counts, (_TYPE, None): total - typed}


async def _grouped(context: PreCacheContext, query: NamedQuery) -> dict[Key, int]:
    """Return a query's counts by predicate and class, on the ontology alone."""
    counts: dict[Key, int] = {}
    async with context.bulk_select(query, imports=False) as stream:
        predicate, class_, count = (stream.variables.index(name) for name in ("predicate", "class", "count"))
        async for row in stream:
            counts[str(row[predicate]), None if row[class_] is None else str(row[class_])] = _number(row[count])
    return counts


def _number(term: Term | None) -> int:
    """Return a count's value.

    Raises:
        SparqlError: It isn't a literal non-negative integer.
    """
    match term:
        case Literal(value=value) if value.isdigit():
            return int(value)
    raise SparqlError(f"an axiom count query gave a count of {term!r:.200}")

"""Which properties are annotation properties (U-55; DESIGN.md §2.8, Annotation properties' kinds).

The entities hook decides it once, from facts its queries read (`PropertyFacts`), and stores every annotation property
the ontology or its imports use as a row of `entity`; the annotations panel and the axiom count read those rows. A
declared property keeps its declared kind. An undeclared one's kind follows the OWLAPI's RDF parser (OWLAPI 4.5, as in
ROBOT), from the structural evidence it reads: a property is an object or data property if it's typed by a
characteristic only object properties have, restricted by a value restriction, an inverse, in a property chain, a key
or an `owl:AllDisjointProperties`, the property of a negative property assertion or a SWRL atom, or has a range; it's
an annotation property if it's used as a predicate, or has a domain, with no such evidence. Two refinements of the
OWLAPI's reading, which `tests/test_annotation_properties.py` lists with the OWLAPI's own:

- Logical evidence beats use as an annotation predicate, where the OWLAPI makes a property both (an illegal pun).
- Kinds spread along `rdfs:subPropertyOf`, both ways and transitively, but only from a property whose kind is known: an
  annotation property's from a built-in, a declared one or one used as an annotation predicate, so two undeclared
  properties linked only to each other are no annotation properties, though the OWLAPI makes them so.

`owl:equivalentProperty` and `owl:propertyDisjointWith` give no evidence, as the OWLAPI leaves them unparsed between
properties it can't type.
"""

from collections import deque
from collections.abc import Collection, Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field

from browl.rdf import OWL, RDF, RDFS, XSD

SWRL = "http://www.w3.org/2003/11/swrl#"
"""The SWRL vocabulary, which OWL's RDF mapping uses for rules."""

SWRLB = "http://www.w3.org/2003/11/swrlb#"
"""SWRL's built-ins."""

BUILT_IN = (
    f"{RDFS}label",
    f"{RDFS}comment",
    f"{RDFS}seeAlso",
    f"{RDFS}isDefinedBy",
    f"{OWL}deprecated",
    f"{OWL}versionInfo",
    f"{OWL}priorVersion",
    f"{OWL}backwardCompatibleWith",
    f"{OWL}incompatibleWith",
)
"""OWL 2's built-in annotation properties, which needn't be declared (OWL 2 Structural Specification §5.8.1)."""

EXCLUDED_NAMESPACES = (RDF, RDFS, OWL, XSD, SWRL, SWRLB)
"""The vocabularies whose other properties are never annotation properties."""

ANNOTATION_PROPERTY = f"{OWL}AnnotationProperty"
"""The class an annotation property is declared with."""

DECLARED_LOGICAL = frozenset({f"{OWL}ObjectProperty", f"{OWL}DatatypeProperty"})
"""The classes an object or data property is declared with."""

OBJECT_CHARACTERISTICS = frozenset(
    f"{OWL}{name}Property"
    for name in ("InverseFunctional", "Transitive", "Symmetric", "Asymmetric", "Reflexive", "Irreflexive")
)
"""The characteristics only object properties have, which make an undeclared property one, as the OWLAPI reads them.
`owl:FunctionalProperty` isn't one: the OWLAPI leaves it unparsed on an undeclared property."""

DOMAIN, RANGE = f"{RDFS}domain", f"{RDFS}range"

FACT_KINDS = DECLARED_LOGICAL | OBJECT_CHARACTERISTICS | {ANNOTATION_PROPERTY, DOMAIN, RANGE}
"""What `PropertyFacts.kinds` records of a property: its declared types and characteristics, by their classes, and
whether it has a domain or range, by those predicates."""

TOP_AND_BOTTOM = frozenset(
    f"{OWL}{name}" for name in ("topObjectProperty", "bottomObjectProperty", "topDataProperty", "bottomDataProperty")
)
"""OWL's built-in object and data properties, which need no declaration either."""


@dataclass
class PropertyFacts:
    """What the entities hook reads, from the ontology and its imports, to decide properties' kinds.

    Attributes:
        used: The predicates of triples, any subject, that may be annotation properties: built-ins, and undeclared
            properties outside `EXCLUDED_NAMESPACES` (`may_be_used`).
        kinds: Each property's `FACT_KINDS`, by IRI.
        sub_properties: The `rdfs:subPropertyOf` triples between IRIs, as (sub, super) pairs.
        structural: The `candidates` with structural evidence of being an object or data property (`browl.precache.
            entities.STRUCTURAL`).
    """

    used: set[str] = field(default_factory=set)
    kinds: dict[str, set[str]] = field(default_factory=dict)
    sub_properties: set[tuple[str, str]] = field(default_factory=set)
    structural: set[str] = field(default_factory=set)

    def declared(self, iri: str) -> bool:
        """Return whether a property is declared an object, data or annotation property, or is OWL's top or bottom."""
        return bool(self.kinds.get(iri, set()) & (DECLARED_LOGICAL | {ANNOTATION_PROPERTY})) or iri in TOP_AND_BOTTOM

    def may_be_used(self, iri: str) -> bool:
        """Return whether a predicate belongs in `used`: a built-in, or an undeclared property outside the vocabularies.

        `kinds` must be read first.
        """
        return iri in BUILT_IN or not (iri.startswith(EXCLUDED_NAMESPACES) or self.declared(iri))


def candidates(facts: PropertyFacts) -> set[str]:
    """Return the undeclared properties outside the vocabularies whose kind is to be decided, but for their evidence.

    They're those used as predicates, typed only by a characteristic, with a domain or range, or at either end of a
    sub-property triple; `PropertyFacts.structural` is to be read for them.
    """
    iris = set(facts.used).union(facts.kinds, *facts.sub_properties)
    return {iri for iri in iris if not (iri in BUILT_IN or iri.startswith(EXCLUDED_NAMESPACES) or facts.declared(iri))}


def annotation_properties(facts: PropertyFacts) -> set[str]:
    """Return the annotation properties the ontology or its imports use but don't declare: built-in and others.

    A built-in is one unless declared an object or data property, and is used if it's a predicate, has a domain or
    range, or is at either end of a sub-property triple. Another undeclared property is one by the module's rules.

    >>> annotation_properties(PropertyFacts(used={"http://example.org/a"}))
    {'http://example.org/a'}
    >>> annotation_properties(PropertyFacts(sub_properties={("http://example.org/a", "http://example.org/b")}))
    set()
    """
    undeclared = candidates(facts)
    neighbors: dict[str, set[str]] = {}
    for sub, super_ in facts.sub_properties:
        neighbors.setdefault(sub, set()).add(super_)
        neighbors.setdefault(super_, set()).add(sub)

    def kinds(iri: str) -> set[str]:
        return facts.kinds.get(iri, set())

    declared_logical = {iri for iri, found in facts.kinds.items() if found & DECLARED_LOGICAL} | TOP_AND_BOTTOM
    known = {iri for iri, found in facts.kinds.items() if ANNOTATION_PROPERTY in found}
    known.update(iri for iri in BUILT_IN if iri not in declared_logical)
    # Logical evidence, spread through sub-property links to the undeclared, from declared logical properties too.
    logical = {iri for iri in undeclared if iri in facts.structural or kinds(iri) & OBJECT_CHARACTERISTICS}
    logical = _spread(logical | declared_logical, neighbors, undeclared)
    # The annotation properties known while the OWLAPI streams the triples, which a range doesn't make logical.
    streamed = _spread(known, neighbors, undeclared - logical)
    ranged = {iri for iri in undeclared - logical - streamed if RANGE in kinds(iri)}
    logical |= _spread(ranged, neighbors, undeclared - streamed)
    seeds = streamed | {iri for iri in undeclared - logical if iri in facts.used or DOMAIN in kinds(iri)}
    found = _spread(seeds, neighbors, undeclared - logical)
    linked = set().union(*facts.sub_properties)
    found.update(
        iri
        for iri in BUILT_IN
        if not kinds(iri) & (DECLARED_LOGICAL | {ANNOTATION_PROPERTY})
        and (iri in facts.used or iri in linked or kinds(iri) & {DOMAIN, RANGE})
    )
    return found


def _spread(seeds: Iterable[str], neighbors: Mapping[str, Collection[str]], allowed: AbstractSet[str]) -> set[str]:
    """Return the properties of `allowed` among the seeds or reached from them along sub-property links within it."""
    queue = deque(seeds)
    reached = {iri for iri in queue if iri in allowed}
    while queue:
        for neighbor in neighbors.get(queue.popleft(), ()):
            if neighbor in allowed and neighbor not in reached:
                reached.add(neighbor)
                queue.append(neighbor)
    return reached

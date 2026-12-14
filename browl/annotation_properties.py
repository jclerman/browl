"""Which properties are annotation properties: the test of `entity-annotations.rq` (DESIGN.md §2.8, Which triples).

The query and its copies apply the test in SPARQL; the entities hook applies it in Python, to the predicates an
ontology uses, to find the annotation properties that get pages though undeclared (P-51, U-55).
`tests/test_annotation_properties.py` checks that the two agree.
"""

from collections.abc import Set as AbstractSet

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

LOGICAL_PROPERTY_TYPES = frozenset(
    {f"{OWL}ObjectProperty", f"{OWL}DatatypeProperty"}
    | {
        f"{OWL}{name}Property"
        for name in (
            "Functional",
            "InverseFunctional",
            "Transitive",
            "Symmetric",
            "Asymmetric",
            "Reflexive",
            "Irreflexive",
        )
    }
)
"""The classes that make a property an object or data property: their declarations, and the characteristics only they
have."""

TESTED_TYPES = LOGICAL_PROPERTY_TYPES | {ANNOTATION_PROPERTY}
"""The types the test reads."""


def is_annotation_property(iri: str, types: AbstractSet[str]) -> bool:
    """Return whether a property is an annotation property, given its types (those of `TESTED_TYPES` suffice).

    That's a built-in one, or one outside `EXCLUDED_NAMESPACES` that's declared an annotation property or isn't typed
    as an object or data property, as the OWLAPI reads an undeclared one.

    >>> is_annotation_property("http://example.org/p", set())
    True
    >>> is_annotation_property("http://example.org/p", {f"{OWL}TransitiveProperty"})
    False
    >>> is_annotation_property(f"{SWRL}body", set())
    False
    """
    if iri in BUILT_IN:
        return True
    if iri.startswith(EXCLUDED_NAMESPACES):
        return False
    return ANNOTATION_PROPERTY in types or not types & LOGICAL_PROPERTY_TYPES

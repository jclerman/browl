"""Tests for the annotation-property test in Python (`browl.annotation_properties`), against its SPARQL copies."""

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF

from browl import fuseki
from browl.annotation_properties import (
    BUILT_IN,
    EXCLUDED_NAMESPACES,
    LOGICAL_PROPERTY_TYPES,
    SWRL,
    SWRLB,
    TESTED_TYPES,
    is_annotation_property,
)
from browl.precache.core import PREFIXES, SPARQL_DIR
from browl.rdf import OWL, RDFS, XSD

EX = "http://example.org/p/"
SUBJECT = "http://example.org/s"
ANNOTATION = f"{OWL}AnnotationProperty"

CASES: dict[str, set[str]] = {
    **{iri: set() for iri in BUILT_IN},
    f"{RDFS}label#typed": set(),  # a near miss: no built-in
    f"{RDFS}comment": {f"{OWL}ObjectProperty"},  # a built-in, whatever its type
    **{f"{namespace}x": set() for namespace in EXCLUDED_NAMESPACES},
    f"{SWRL}body": set(),
    f"{SWRLB}add": set(),
    f"{XSD}minLength": set(),
    f"{EX}untyped": set(),
    f"{EX}declared": {ANNOTATION},
    f"{EX}class": {f"{OWL}Class"},  # a type the test doesn't read
    f"{EX}punned": {ANNOTATION, f"{OWL}ObjectProperty"},
    **{f"{EX}{type_.rpartition('#')[2]}": {type_} for type_ in LOGICAL_PROPERTY_TYPES},
}
"""Properties, by IRI, with their types: one of each kind the test tells apart."""


def sparql_annotation_properties(file: str) -> set[str]:
    """Return the properties of `CASES` that a query's copy of the test, run on rdflib, takes for annotation properties.

    Each property is the predicate of a triple whose subject is `SUBJECT`, the entity the query asks about, and whose
    object is a literal; each has its types as `rdf:type` triples.
    """
    graph = Graph()
    for iri, types in CASES.items():
        graph.add((URIRef(SUBJECT), URIRef(iri), Literal("v")))
        for type_ in types:
            graph.add((URIRef(iri), RDF.type, URIRef(type_)))
    query = fuseki.filled_query(PREFIXES + (SPARQL_DIR / file).read_text(), {"$entity": f"<{SUBJECT}>"})
    return {str(row[0]) for row in graph.query(query)}  # type: ignore[index]


def test_types_tested() -> None:
    """Check that the cases cover every type the test reads."""
    assert set().union(*CASES.values()) >= TESTED_TYPES


def test_agrees_with_sparql() -> None:
    """Check that the Python test takes the same properties for annotation properties as the SPARQL one.

    The query's copies of the test are the same (`tests/test_sparql.py`), so one query checks them all.
    """
    expected = {iri for iri, types in CASES.items() if is_annotation_property(iri, types)}
    assert sparql_annotation_properties("entity-annotations.rq") == expected
    assert set(BUILT_IN) < expected
    assert not {f"{SWRL}body", f"{SWRLB}add", f"{EX}TransitiveProperty", f"{EX}ObjectProperty"} & expected
    assert {f"{EX}untyped", f"{EX}declared", f"{EX}class", f"{EX}punned", f"{RDFS}comment"} <= expected

"""Tests for properties' kinds (`browl.annotation_properties`), against the OWLAPI's reading of the same RDF (U-55)."""

from contextlib import closing
from pathlib import Path

import jpype
import pytest
from rdflib import Graph, Variable

from browl.annotation_properties import (
    ANNOTATION_PROPERTY,
    BUILT_IN,
    DOMAIN,
    RANGE,
    PropertyFacts,
    annotation_properties,
    candidates,
)
from browl.precache import entities
from browl.precache.core import PREFIXES
from browl.rdf import OWL, RDFS, XSD
from browl.settings import Settings
from tests.helpers import connect, loaded, make_settings

EX = "http://example.org/kinds#"
IMPORT = "http://example.org/kinds-import"

PROLOGUE = f"""\
@prefix ex: <{EX}> .
@prefix owl: <{OWL}> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <{RDFS}> .
@prefix xsd: <{XSD}> .
@prefix swrl: <http://www.w3.org/2003/11/swrl#> .
"""

ONTOLOGY = f"""{PROLOGUE}
<http://example.org/kinds> a owl:Ontology ;
    owl:imports <{IMPORT}> ;
    ex:ontologyNote "an annotation of the ontology" .
ex:C a owl:Class . ex:D a owl:Class .
ex:x a owl:NamedIndividual . ex:y a owl:NamedIndividual .
ex:op a owl:ObjectProperty . ex:dp a owl:DatatypeProperty . ex:ap a owl:AnnotationProperty .

# Used as annotation predicates: annotation properties.
ex:x ex:usedLiteral "v" ; ex:usedIri ex:y ; rdfs:label "x" .
[] a owl:Axiom ; owl:annotatedSource ex:C ; owl:annotatedProperty rdfs:subClassOf ; owl:annotatedTarget ex:D ;
    ex:axiomNote "an axiom annotation" ; owl:deprecated true .
ex:C rdfs:subClassOf ex:D .

# A domain makes an annotation property; a range an object or data property, unless it's known to be one.
ex:domainOnly rdfs:domain ex:C .
ex:rangeClass rdfs:range ex:C .
ex:rangeData rdfs:range xsd:string .
ex:rangeLabel rdfs:range xsd:string ; rdfs:subPropertyOf rdfs:label .

# Structural evidence: object or data properties.
ex:C rdfs:subClassOf [ a owl:Restriction ; owl:onProperty ex:svf ; owl:someValuesFrom ex:D ] ,
    [ a owl:Restriction ; owl:onProperty ex:svfData ; owl:someValuesFrom xsd:string ] ,
    [ a owl:Restriction ; owl:onProperty ex:avf ; owl:allValuesFrom ex:D ] ,
    [ a owl:Restriction ; owl:onProperty ex:hasValue ; owl:hasValue "v" ] ,
    [ a owl:Restriction ; owl:onProperty ex:hasSelf ; owl:hasSelf true ] ,
    [ a owl:Restriction ; owl:onProperty [ owl:inverseOf ex:inverseExpression ] ; owl:someValuesFrom ex:D ] .
ex:inverse owl:inverseOf ex:op .
ex:chainHead owl:propertyChainAxiom ( ex:op ex:op ) .
ex:op owl:propertyChainAxiom ( ex:chainMember ex:op ) .
ex:transitive a owl:TransitiveProperty .
ex:asymmetric a owl:AsymmetricProperty .
ex:x ex:inverse ex:y ; ex:transitive ex:y ; ex:svfData "v" .  # assertions, as the OWLAPI types them while it streams
ex:C owl:hasKey ( ex:key ) .
[] a owl:AllDisjointProperties ; owl:members ( ex:disjoint ex:dp ) .
[] a owl:NegativePropertyAssertion ; owl:sourceIndividual ex:x ; owl:assertionProperty ex:negative ;
    owl:targetIndividual ex:y .
[] a swrl:Imp ;
    swrl:body ( [ a swrl:IndividualPropertyAtom ; swrl:propertyPredicate ex:atom ; swrl:argument1 ex:x ;
                  swrl:argument2 ex:y ] ) ;
    swrl:head ( [ a swrl:ClassAtom ; swrl:classPredicate ex:C ; swrl:argument1 ex:x ] ) .

# Not evidence, as the OWLAPI leaves these unparsed or can't parse them: annotation properties if used.
ex:functional a owl:FunctionalProperty . ex:x ex:functional "v" .
ex:C rdfs:subClassOf [ a owl:Restriction ; owl:onProperty ex:card ;
    owl:cardinality "1"^^xsd:nonNegativeInteger ] .
ex:x ex:card "v" .
ex:equivalent owl:equivalentProperty ex:op . ex:x ex:equivalent "v" .

# Kinds spread along sub-property links: down, up, chained.
ex:subOp rdfs:subPropertyOf ex:op . ex:x ex:subOp ex:y .
ex:dp rdfs:subPropertyOf ex:superDp .
ex:b rdfs:subPropertyOf ex:op . ex:a rdfs:subPropertyOf ex:b .
ex:subAp rdfs:subPropertyOf ex:ap . ex:ap rdfs:subPropertyOf ex:superAp .
ex:x ex:usedLow "v" . ex:usedLow rdfs:subPropertyOf ex:upMid . ex:upMid rdfs:subPropertyOf ex:upTop .
ex:x ex:usedHigh "v" . ex:downLow rdfs:subPropertyOf ex:usedHigh .
ex:subLabel rdfs:subPropertyOf rdfs:label .

# Declared types win: a built-in declared a data property, an annotation property with logical evidence.
rdfs:comment a owl:DatatypeProperty . ex:x rdfs:comment "a data property's value" .
ex:declaredAp a owl:AnnotationProperty .
ex:C rdfs:subClassOf [ a owl:Restriction ; owl:onProperty ex:declaredAp ; owl:someValuesFrom ex:D ] .

# The imports' declarations count; so do their uses.
ex:x ex:importedOp ex:y ; ex:importedAp "v" .

# Where browl deliberately differs from the OWLAPI (`DIFFERENT`).
ex:pairSub rdfs:subPropertyOf ex:pairSuper .
ex:x ex:punned "v" .
ex:C rdfs:subClassOf [ a owl:Restriction ; owl:onProperty ex:punned ; owl:someValuesFrom ex:D ] .
ex:x ex:spreadSub "v" . ex:spreadSub rdfs:subPropertyOf ex:spreadSuper .
ex:C rdfs:subClassOf [ a owl:Restriction ; owl:onProperty ex:spreadSuper ; owl:someValuesFrom ex:D ] .
ex:rangeUsed rdfs:range ex:C . ex:x ex:rangeUsed "v" .
"""
"""An ontology whose undeclared properties' kinds each come from one kind of evidence the OWLAPI reads, or none."""

IMPORTED = f"""{PROLOGUE}
<{IMPORT}> a owl:Ontology .
ex:importedOp a owl:ObjectProperty .
ex:importedAp a owl:AnnotationProperty .
ex:x ex:importedUse "used in the import only" .
"""
"""`ONTOLOGY`'s import."""

DIFFERENT = {
    f"{EX}pairSub": "linked only to another undeclared property, by a sub-property axiom: no annotation property",
    f"{EX}pairSuper": "the other end of that axiom",
    f"{EX}punned": "logical evidence beats use as an annotation predicate, where the OWLAPI makes it both",
    f"{EX}rangeUsed": "the same, with a range as the evidence",
    f"{EX}spreadSuper": "the same, with a value restriction as the evidence",
    f"{EX}spreadSub": "logical evidence spreads to it along a sub-property link, where the OWLAPI makes it neither",
    f"{OWL}cardinality": "OWL's vocabulary: the OWLAPI's failed parse of `ex:card`'s cardinality restriction leaves it",
}
"""The annotation properties of the OWLAPI's reading that browl deliberately doesn't take for ones, and why."""

EXPECTED = {
    *(f"{EX}{name}" for name in ("ontologyNote", "usedLiteral", "usedIri", "axiomNote", "domainOnly", "rangeLabel")),
    *(f"{EX}{name}" for name in ("functional", "card", "equivalent", "subAp", "superAp", "usedLow", "upMid", "upTop")),
    *(f"{EX}{name}" for name in ("usedHigh", "downLow", "subLabel", "importedUse")),
    f"{RDFS}label",
    f"{OWL}deprecated",
}
"""The annotation properties browl takes `ONTOLOGY` and `IMPORTED` to use but not declare."""

DECLARED = {f"{EX}ap", f"{EX}declaredAp", f"{EX}importedAp"}


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    """Return test settings."""
    return make_settings()


def owlapi_annotation_properties(tmp_path: Path) -> tuple[set[str], set[str]]:
    """Return the annotation properties in the OWLAPI's signature of `ONTOLOGY` with its import, and those declared."""
    imported = tmp_path / "imported.ttl"
    imported.write_text(IMPORTED, encoding="utf-8")
    owlapi_iri = jpype.JClass("org.semanticweb.owlapi.model.IRI")
    manager = jpype.JClass("org.semanticweb.owlapi.apibinding.OWLManager").createOWLOntologyManager()
    mapper = jpype.JClass("org.semanticweb.owlapi.util.SimpleIRIMapper")
    manager.getIRIMappers().add(mapper(owlapi_iri.create(IMPORT), owlapi_iri.create(imported.as_uri())))
    source = jpype.JClass("org.semanticweb.owlapi.io.StringDocumentSource")(ONTOLOGY)
    ontology = manager.loadOntologyFromOntologyDocument(source)
    included = jpype.JClass("org.semanticweb.owlapi.model.parameters.Imports").INCLUDED
    found = {str(entity.getIRI()) for entity in ontology.getAnnotationPropertiesInSignature(included)}
    declarations = jpype.JClass("org.semanticweb.owlapi.model.AxiomType").DECLARATION
    declared = {
        str(axiom.getEntity().getIRI())
        for each in ontology.getImportsClosure()
        for axiom in each.getAxioms(declarations)
        if axiom.getEntity().isOWLAnnotationProperty()
    }
    return found, declared


STRUCTURAL = {
    f"{EX}{name}"
    for name in ("svf", "svfData", "avf", "hasValue", "hasSelf", "inverseExpression", "inverse", "chainHead")
} | {
    f"{EX}{name}"
    for name in ("chainMember", "key", "disjoint", "negative", "atom", "declaredAp", "punned", "spreadSuper")
}
"""The properties of `ONTOLOGY` with structural evidence of being object or data properties."""


def test_structural() -> None:
    """Check which properties the entities hook's query finds structural evidence for, on rdflib."""
    graph = Graph().parse(data=ONTOLOGY, format="turtle")
    properties = {str(term) for triple in graph for term in triple if str(term).startswith(EX)}
    query = entities.STRUCTURAL.replace("$properties", " ".join(f"<{iri}>" for iri in sorted(properties)))
    found = {str(row[Variable("property")]) for row in graph.query(PREFIXES + query).bindings}
    assert found == STRUCTURAL | {f"{EX}op", f"{EX}dp"}  # declared, so never asked about


def ntriples(turtle: str) -> bytes:
    """Return Turtle as N-Triples."""
    return Graph().parse(data=turtle, format="turtle").serialize(format="nt", encoding="utf-8")


@pytest.mark.anyio
async def test_agrees_with_owlapi(jvm: None, fuseki_url: str, settings: Settings, tmp_path: Path) -> None:
    """Check the annotation properties the entities hook stores, and which it marks undeclared, against the OWLAPI.

    They're the OWLAPI's, but where browl deliberately differs (`DIFFERENT`).
    """
    owlapi, owlapi_declared = owlapi_annotation_properties(tmp_path)
    graphs = {None: ntriples(ONTOLOGY), IMPORT: ntriples(IMPORTED)}
    async with loaded(fuseki_url, settings, graphs, ()) as store:
        with closing(connect(settings, store.generation)) as connection:
            rows = connection.execute("SELECT iri, undeclared FROM entity WHERE type = 'annotation_property'")
            stored = dict(rows.fetchall())
    assert owlapi_declared == DECLARED
    assert set(DIFFERENT) <= owlapi
    assert set(stored) == owlapi - set(DIFFERENT) == EXPECTED | DECLARED
    undeclared = {iri for iri, flag in stored.items() if flag}
    assert undeclared == owlapi - owlapi_declared - set(BUILT_IN) - set(DIFFERENT)


def kinds_of(*pairs: tuple[str, str]) -> dict[str, set[str]]:
    """Return `PropertyFacts.kinds` from (IRI, kind) pairs."""
    kinds: dict[str, set[str]] = {}
    for iri, kind in pairs:
        kinds.setdefault(iri, set()).add(kind)
    return kinds


def test_candidates() -> None:
    """Check that only undeclared properties outside the vocabularies, built-ins left out, need their evidence read."""
    facts = PropertyFacts(
        used={f"{EX}u", f"{RDFS}label"},
        kinds=kinds_of((f"{EX}t", f"{OWL}TransitiveProperty"), (f"{EX}d", ANNOTATION_PROPERTY), (f"{EX}r", RANGE)),
        sub_properties={(f"{EX}s", f"{OWL}topObjectProperty")},
    )
    assert candidates(facts) == {f"{EX}u", f"{EX}t", f"{EX}r", f"{EX}s"}


def test_known_beats_range() -> None:
    """Check that a range makes no object property of one a known annotation property makes an annotation property.

    That's one linked to a built-in or a declared one, as the OWLAPI knows it while it streams; not one used as an
    annotation predicate, whose range makes it logical.
    """
    facts = PropertyFacts(
        used={f"{EX}used"},
        kinds=kinds_of((f"{EX}a", RANGE), (f"{EX}used", RANGE), (f"{EX}d", DOMAIN), (f"{EX}d", RANGE)),
        sub_properties={(f"{EX}a", f"{RDFS}comment")},
    )
    assert annotation_properties(facts) == {f"{EX}a", f"{RDFS}comment"}


def test_top_property() -> None:
    """Check that OWL's top object property, which needs no declaration, makes its sub-properties object properties."""
    facts = PropertyFacts(used={f"{EX}p"}, sub_properties={(f"{EX}p", f"{OWL}topObjectProperty")})
    assert annotation_properties(facts) == set()

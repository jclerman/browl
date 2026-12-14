"""How the OWLAPI reads undeclared annotation properties and sub-property axioms between them, for P-51.

Usage:
    python research/P-51/owlapi_check.py ROBOT_JAR

For each case it parses the Turtle (and the OFN, where given) with the OWLAPI in `robot.jar`, and prints the
signature's entities by type, the axioms, what the RDF parser says it guessed or couldn't parse, the OWL 2 DL profile's
violations, and the case's entities' axioms as browl renders them in Manchester syntax (`browl.axioms.entity_axioms`,
from N-Triples, as a render worker gets them).
"""

import sys

import jpype
from rdflib import Graph

from browl import owl
from browl.axioms import entity_axioms
from browl.render_worker import start_java

EX = "http://example.org/"
PROLOGUE = f"""@prefix ex: <{EX}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<{EX}o> a owl:Ontology .
"""
OFN_PROLOGUE = f"Prefix(ex:=<{EX}>)\nPrefix(rdfs:=<http://www.w3.org/2000/01/rdf-schema#>)\nOntology(<{EX}o>\n"

CASES = {
    "1: undeclared, used": (
        'ex:x ex:a "v" .',
        'AnnotationAssertion(ex:a ex:x "v")',
        ["a"],
    ),
    "2: used ⊑ unused superproperty": (
        'ex:x ex:a "v" .\nex:a rdfs:subPropertyOf ex:b .',
        'AnnotationAssertion(ex:a ex:x "v")\nSubAnnotationPropertyOf(ex:a ex:b)',
        ["a", "b"],
    ),
    "3: chain a ⊑ b ⊑ c, only a used": (
        'ex:x ex:a "v" .\nex:a rdfs:subPropertyOf ex:b .\nex:b rdfs:subPropertyOf ex:c .',
        'AnnotationAssertion(ex:a ex:x "v")\nSubAnnotationPropertyOf(ex:a ex:b)\nSubAnnotationPropertyOf(ex:b ex:c)',
        ["a", "b", "c"],
    ),
    "4: a ⊑ b, neither used": ("ex:a rdfs:subPropertyOf ex:b .", None, ["a", "b"]),
    "4': a ⊑ b, b declared an annotation property": (
        "ex:a rdfs:subPropertyOf ex:b .\nex:b a owl:AnnotationProperty .",
        None,
        ["a", "b"],
    ),
    "5: used ⊑ rdfs:label": (
        'ex:x ex:a "v" .\nex:a rdfs:subPropertyOf rdfs:label .',
        'AnnotationAssertion(ex:a ex:x "v")\nSubAnnotationPropertyOf(ex:a rdfs:label)',
        ["a", "http://www.w3.org/2000/01/rdf-schema#label"],
    ),
    "5': unused ⊑ rdfs:label": (
        "ex:a rdfs:subPropertyOf rdfs:label .",
        None,
        ["a", "http://www.w3.org/2000/01/rdf-schema#label"],
    ),
    "6: a ⊑ b, b declared an object property": (
        "ex:a rdfs:subPropertyOf ex:b .\nex:b a owl:ObjectProperty .",
        None,
        ["a", "b"],
    ),
    "7: used a ⊑ b, b declared an object property": (
        'ex:x ex:a "v" .\nex:a rdfs:subPropertyOf ex:b .\nex:b a owl:ObjectProperty .',
        None,
        ["a", "b"],
    ),
    "8: undeclared, between declared individuals": (
        "ex:x a owl:NamedIndividual .\nex:y a owl:NamedIndividual .\nex:x ex:a ex:y .",
        None,
        ["a"],
    ),
    "9: undeclared, literal on a declared individual": (
        'ex:x a owl:NamedIndividual .\nex:x ex:a "v" .',
        None,
        ["a"],
    ),
}


def short(text: object) -> str:
    return str(text).replace(EX, "ex:").replace("http://www.w3.org/2000/01/rdf-schema#", "rdfs:")


def report(ontology: object, java: dict) -> None:
    by_type: dict[str, list[str]] = {}
    for entity in ontology.getSignature():
        by_type.setdefault(str(entity.getEntityType()), []).append(short(entity.getIRI()))
    print("    signature:", {kind: sorted(iris) for kind, iris in sorted(by_type.items())})
    for axiom in ontology.getAxioms():
        print(f"    axiom: {short(axiom)}")
    meta = ontology.getOWLOntologyManager().getOntologyFormat(ontology).getOntologyLoaderMetaData()
    if meta is not None:  # OWLAPI 4: the RDF parser's metadata, or null for other formats
        data = meta
        guessed = data.getGuessedDeclarations()
        print("    guessed declarations:", sorted(short(f"{k} -> {guessed.get(k)}") for k in guessed.keySet()))
        print("    unparsed triples:", sorted(short(t) for t in data.getUnparsedTriples()))
    violations = java["OWL2DLProfile"]().checkOntology(ontology).getViolations()
    for violation in violations:
        print(f"    DL violation: {short(violation.getClass().getSimpleName())}: {short(violation)}")


def main(robot_jar: str) -> None:
    start_java(robot_jar, ["-Xmx1g", "-Xrs"])
    java = {
        name: jpype.JClass(path)
        for name, path in {
            "OWLManager": "org.semanticweb.owlapi.apibinding.OWLManager",
            "StringDocumentSource": "org.semanticweb.owlapi.io.StringDocumentSource",
            "OWL2DLProfile": "org.semanticweb.owlapi.profiles.OWL2DLProfile",
            "FunctionalSyntaxDocumentFormat": "org.semanticweb.owlapi.formats.FunctionalSyntaxDocumentFormat",
            "StringDocumentTarget": "org.semanticweb.owlapi.io.StringDocumentTarget",
        }.items()
    }
    for name, (turtle, ofn, iris) in CASES.items():
        print(f"== Case {name}")
        manager = java["OWLManager"].createOWLOntologyManager()
        document = PROLOGUE + turtle
        print("  Turtle:")
        ontology = manager.loadOntologyFromOntologyDocument(java["StringDocumentSource"](document))
        report(ontology, java)
        target = java["StringDocumentTarget"]()
        manager.saveOntology(ontology, java["FunctionalSyntaxDocumentFormat"](), target)
        body = [line for line in str(target).splitlines() if line and not line.startswith(("Prefix", "#"))]
        print("    saved as OFN:", " | ".join(short(line) for line in body))
        if ofn:
            print("  OFN:")
            other = java["OWLManager"].createOWLOntologyManager()
            report(
                other.loadOntologyFromOntologyDocument(java["StringDocumentSource"](OFN_PROLOGUE + ofn + "\n)")), java
            )
        ntriples = Graph().parse(data=document, format="turtle").serialize(format="nt", encoding="utf-8")
        for iri in iris:
            full = iri if ":" in iri else f"{EX}{iri}"
            texts = [owl.manchester_text(node.manchester_tokens()) for node in entity_axioms(ntriples, full)]
            print(f"  browl, axioms of {short(full)}: {[short(text) for text in texts]}")


if __name__ == "__main__":
    main(sys.argv[1])

"""Tests for the OWLAPI bridge: parsing fragments."""

from pathlib import Path
from typing import Any

import jpype
import pytest

from browl import owlapi
from tests.helpers import StaticServer

pytestmark = pytest.mark.usefixtures("jvm")

OWL = "http://www.w3.org/2002/07/owl#"
RDF_TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
FRAGMENT = f"""\
<http://example.org/A> {RDF_TYPE} <{OWL}Class> .
<http://example.org/B> {RDF_TYPE} <{OWL}Class> .
<http://example.org/p> {RDF_TYPE} <{OWL}ObjectProperty> .
<http://example.org/A> <http://www.w3.org/2000/01/rdf-schema#subClassOf> _:r .
_:r {RDF_TYPE} <{OWL}Restriction> .
_:r <{OWL}onProperty> <http://example.org/p> .
_:r <{OWL}someValuesFrom> <http://example.org/B> .
""".encode()


def axioms(ntriples: bytes) -> list[str]:
    """Parse a fragment and return its axioms, in functional syntax, sorted."""
    with owlapi.ntriples_ontology(ntriples) as ontology:
        return sorted(str(axiom) for axiom in ontology.getAxioms())


def test_parse_fragment() -> None:
    """Check that N-Triples parse as an ontology with the axioms they state, blank nodes included."""
    assert axioms(FRAGMENT) == [
        "Declaration(Class(<http://example.org/A>))",
        "Declaration(Class(<http://example.org/B>))",
        "Declaration(ObjectProperty(<http://example.org/p>))",
        "SubClassOf(<http://example.org/A> ObjectSomeValuesFrom(<http://example.org/p> <http://example.org/B>))",
    ]


def test_fragment_released() -> None:
    """Check that each fragment gets a fresh manager, from which it's removed after use."""

    def parse() -> tuple[Any, int]:  # the manager is a Java object, which is Any (JPype)
        with owlapi.ntriples_ontology(FRAGMENT) as ontology:
            manager = ontology.getOWLOntologyManager()
            assert manager.getOntologies().size() == 1
        return manager, manager.getOntologies().size()

    first, after = parse()
    second, _ = parse()
    assert after == 0
    assert not first.equals(second)


IMPORTS = f"<{OWL}imports>"


@pytest.mark.parametrize(
    ("triple", "imported"),
    [
        ("<http://example.org/o> {imports} <{server}/plain.owl> .", "{server}/plain.owl"),
        ("<http://example.org/o> {imports} <{server}/\\u0065scaped.owl> .", "{server}/escaped.owl"),
        (
            "<http://example.org/o> <http://www.w3.org/2002/07/owl\\u0023imports> <{server}/predicate.owl> .",
            "{server}/predicate.owl",
        ),
        ("_:o {imports} <{server}/blank.owl> .", "{server}/blank.owl"),
        ("<http://example.org/o> {imports} <{file}> .", "{file}"),
    ],
    ids=["plain", "escaped-iri", "escaped-predicate", "blank-node-subject", "file"],
)
def test_imports_not_fetched(triple: str, imported: str, site: StaticServer, tmp_path: Path) -> None:
    """Check that an import is kept as a declaration but never fetched, however its triple is written.

    The imported IRIs point at a local HTTP server, which records any request, and at a file holding an ontology, which
    would be imported if it were read.
    """
    server, requests = site.url, site.requested
    file = tmp_path / "imported.nt"
    file.write_text(f"<http://example.org/imported> {RDF_TYPE} <{OWL}Ontology> .\n")
    values = {"imports": IMPORTS, "server": server, "file": file.as_uri()}
    ntriples = f"<http://example.org/o> {RDF_TYPE} <{OWL}Ontology> .\n{triple.format(**values)}\n".encode()

    def parse() -> tuple[list[str], int]:
        with owlapi.ntriples_ontology(ntriples + FRAGMENT) as fragment:
            return [str(declaration.getIRI()) for declaration in fragment.getImportsDeclarations()], (
                fragment.getImportsClosure().size()
            )

    assert parse() == ([imported.format(**values)], 1)
    assert requests == []


def test_fragment_manager_loads_nothing_else(site: StaticServer) -> None:
    """Check that a fragment's manager refuses to load any other document, but can still create ontologies."""
    server, requests = site.url, site.requested

    def use_manager() -> tuple[str, int]:
        with owlapi.ntriples_ontology(FRAGMENT) as fragment:
            manager = fragment.getOWLOntologyManager()
            iri = jpype.JClass("org.semanticweb.owlapi.model.IRI")
            with pytest.raises(jpype.JException) as refused:
                manager.loadOntologyFromOntologyDocument(iri.create(f"{server}/other.owl"))
            created = manager.createOntology(iri.create("http://example.org/created"))
            return str(refused.value.getMessage()), created.getAxiomCount()

    assert use_manager() == (f"browl doesn't load {server}/other.owl", 0)
    assert requests == []


@pytest.mark.parametrize(
    "ntriples",
    [b"Error 500: Server Error\n", FRAGMENT + b"<http://example.org/A> <http://exa"],
    ids=["error-text", "cut"],
)
def test_parse_error(ntriples: bytes) -> None:
    """Check that the OWLAPI parses fragments strictly as N-Triples, so text that isn't raises FragmentError."""
    with pytest.raises(owlapi.FragmentError, match="couldn't parse"):
        axioms(ntriples)

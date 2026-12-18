"""Tests for the axiom counts (`browl.precache.axiom_counts`): checked against the OWLAPI's counts of the same RDF."""

import logging
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import closing

import jpype
import pytest

from browl.derived import read_axiom_counts
from browl.enums import AxiomCountKind, EntityType
from browl.fuseki import SparqlError
from browl.precache.axiom_counts import _number, _typed_apart, count_axioms
from browl.rdf import IRI, OWL, RDF, RDFS, Literal, Term
from browl.settings import Settings
from tests.helpers import connect, loaded, make_settings, ontology_ntriples

pytestmark = pytest.mark.anyio

EX = "http://example.org/x#"

OWLAPI_KINDS = {
    AxiomCountKind.DECLARATION: ("DECLARATION",),
    AxiomCountKind.ANNOTATION: (
        "ANNOTATION_ASSERTION",
        "SUB_ANNOTATION_PROPERTY_OF",
        "ANNOTATION_PROPERTY_DOMAIN",
        "ANNOTATION_PROPERTY_RANGE",
    ),
    AxiomCountKind.DATATYPE_DEFINITION: ("DATATYPE_DEFINITION",),
}
"""The OWLAPI's axiom types of each kind but logical, which is every other type (its `getLogicalAxiomCount` counts
datatype definitions too)."""


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    """Run the module's async tests and fixtures on asyncio, as the module-scoped fixtures need one backend."""
    return "asyncio"


@pytest.fixture(scope="module")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Settings]:
    """Yield settings with a data directory of the module's own, as `DATA_DIR` too."""
    data_dir = tmp_path_factory.mktemp("data")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATA_DIR", str(data_dir))
        yield make_settings()


def owlapi_counts(ntriples: bytes) -> Counter[AxiomCountKind]:
    """Return the OWLAPI's axioms of each kind in an ontology's N-Triples."""
    manager = jpype.JClass("org.semanticweb.owlapi.apibinding.OWLManager").createOWLOntologyManager()
    source = jpype.JClass("org.semanticweb.owlapi.io.StringDocumentSource")(ntriples.decode())
    ontology = manager.loadOntologyFromOntologyDocument(source)
    axiom_type = jpype.JClass("org.semanticweb.owlapi.model.AxiomType")
    kinds = {str(getattr(axiom_type, name)): kind for kind, names in OWLAPI_KINDS.items() for name in names}
    counts: Counter[AxiomCountKind] = Counter()
    for axiom in ontology.getAxioms():
        counts[kinds.get(str(axiom.getAxiomType()), AxiomCountKind.LOGICAL)] += 1
    assert sum(counts.values()) == int(ontology.getAxiomCount())
    return counts


async def stored_counts(
    fuseki_url: str, settings: Settings, ntriples: bytes, imports: Mapping[str, bytes] | None = None
) -> Counter[AxiomCountKind]:
    """Return the axiom counts the pre-caching stage stores for an ontology's N-Triples, with its imports' by graph."""
    async with loaded(fuseki_url, settings, {None: ntriples} | dict(imports or {}), ()) as store:
        with closing(connect(settings, store.generation)) as connection:
            return Counter(read_axiom_counts(connection))


async def test_axioms_ofn(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check the counts of every kind of OWL 2 axiom (`tests/data/axioms.ofn`) against the OWLAPI's."""
    ntriples = ontology_ntriples()
    expected = owlapi_counts(ntriples)
    assert await stored_counts(fuseki_url, settings, ntriples) == expected


ANONYMOUS = f"""\
<http://example.org/x> <{RDF}type> <{OWL}Ontology> .
<{EX}A> <{RDF}type> <{OWL}Class> .
<{EX}p> <{RDF}type> <{OWL}ObjectProperty> .
<{EX}a> <{RDF}type> <{OWL}NamedIndividual> .
_:i <{RDF}type> <{EX}A> .
_:i <{EX}p> <{EX}a> .
<{EX}a> <{EX}p> _:i .
_:i <{RDFS}comment> "An anonymous individual's annotation." .
""".encode()


async def test_anonymous_individuals(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check the counts of anonymous individuals' assertions, whose subject is blank, against the OWLAPI's."""
    expected = owlapi_counts(ANONYMOUS)
    assert await stored_counts(fuseki_url, settings, ANONYMOUS) == expected


SYMMETRIC_AND_HEADER = f"""\
<http://example.org/x> <{RDF}type> <{OWL}Ontology> .
<http://example.org/x> <{OWL}imports> <http://example.org/y> .
<http://example.org/x> <{RDFS}comment> "Not an axiom." .
<{EX}A> <{RDF}type> <{OWL}Class> .
<{EX}B> <{RDF}type> <{OWL}Class> .
<{EX}A> <{OWL}equivalentClass> <{EX}B> .
<{EX}B> <{OWL}equivalentClass> <{EX}A> .
<{EX}A> <{OWL}disjointWith> <{EX}A> .
<{EX}A> <{RDFS}comment> "An annotation assertion." .
<{EX}A> <{RDF}type> <{RDFS}Class> .
""".encode()


async def test_symmetric_and_header(fuseki_url: str, settings: Settings) -> None:
    """Check that a symmetric axiom stated both ways counts once, and the header and RDFS typing not at all."""
    counts = await stored_counts(fuseki_url, settings, SYMMETRIC_AND_HEADER)
    assert counts == Counter({AxiomCountKind.LOGICAL: 2, AxiomCountKind.DECLARATION: 2, AxiomCountKind.ANNOTATION: 1})


ANNOTATION, OBJECT = EntityType.ANNOTATION_PROPERTY, EntityType.OBJECT_PROPERTY


@pytest.mark.parametrize(
    ("iri", "kinds", "kind"),
    [
        (f"{EX}p", set(), AxiomCountKind.LOGICAL),  # undeclared and no annotation property: a property assertion
        (f"{EX}p", {ANNOTATION}, AxiomCountKind.ANNOTATION),
        (f"{EX}p", {ANNOTATION, OBJECT}, AxiomCountKind.ANNOTATION),
        (f"{EX}p", {OBJECT}, AxiomCountKind.LOGICAL),
        (f"{RDFS}comment", {ANNOTATION}, AxiomCountKind.ANNOTATION),
        (f"{RDFS}comment", {EntityType.DATA_PROPERTY}, AxiomCountKind.LOGICAL),  # a built-in declared a data property
        (f"{OWL}x", set(), None),
    ],
)
def test_property_assertion_kind(iri: str, kinds: set[EntityType], kind: AxiomCountKind | None) -> None:
    """Check that a triple's predicate makes it an annotation assertion or a property assertion as `entity` says."""
    counts = count_axioms({(iri, None): 3}, {}, {}, {}, {iri: kinds})
    assert counts == (Counter({kind: 3}) if kind else Counter())


def test_adjustments() -> None:
    """Check the corrections: annotation property axioms and datatype definitions move; the others add or subtract."""
    triples: dict[tuple[str, str | None], int] = {(f"{RDFS}subPropertyOf", None): 5, (f"{OWL}equivalentClass", None): 4}
    adjustments = {"datatype_definition": 1, "symmetric": 1, "node": 3}
    # An annotation property's axioms move; a punned one's, or another property's, stay logical.
    property_axioms = {f"{EX}note": 2, f"{EX}punned": 1, f"{EX}undeclared": 1}
    kinds = {f"{EX}note": {ANNOTATION}, f"{EX}punned": {ANNOTATION, OBJECT}}
    counts = count_axioms(triples, {}, adjustments, property_axioms, kinds)
    assert counts == Counter(
        {AxiomCountKind.LOGICAL: 9 - 2 - 1 - 1 + 3, AxiomCountKind.ANNOTATION: 2, AxiomCountKind.DATATYPE_DEFINITION: 1}
    )


def test_negative_kind(caplog: pytest.LogCaptureFixture) -> None:
    """Check that a kind the corrections would make negative counts as none, with a warning."""
    with caplog.at_level(logging.WARNING, logger="browl.precache.axiom_counts"):
        counts = count_axioms({}, {}, {"symmetric": 1}, {}, {})
    assert counts == Counter()
    assert [record.getMessage() for record in caplog.records] == [
        "The axiom count of kind logical came to -1; counting none"
    ]


def test_typed_apart_inconsistent() -> None:
    """Check that fewer `rdf:type` triples in all than by class is an error, not a negative count."""
    with pytest.raises(SparqlError, match="counted 1 rdf:type triples, but 2 by class"):
        _typed_apart({(f"{RDF}type", None): 1, (f"{RDF}type", f"{EX}A"): 2})


@pytest.mark.parametrize("term", [Literal("-1"), Literal("x"), IRI(f"{EX}n"), None])
def test_number_invalid(term: Term | None) -> None:
    """Check that a count that isn't a literal non-negative integer is an error."""
    with pytest.raises(SparqlError, match="gave a count of"):
        _number(term)


def test_vocabulary_not_axioms() -> None:
    """Check that the vocabularies' other predicates and classes make no axiom, nor the excluded subjects' triples."""
    triples = {
        (f"{OWL}imports", None): 1,
        (f"{RDF}type", f"{RDFS}Class"): 1,
        (f"{RDF}type", f"{OWL}Ontology"): 1,
        (f"{RDFS}comment", None): 2,
    }
    counts = count_axioms(triples, {(f"{RDFS}comment", None): 1}, {}, {}, {f"{RDFS}comment": {ANNOTATION}})
    assert counts == Counter({AxiomCountKind.ANNOTATION: 1})


async def test_imports_not_counted(fuseki_url: str, settings: Settings) -> None:
    """Check that only the ontology's own axioms are counted, not an import's, in its named graph."""
    imported = f"<{EX}C> <{RDF}type> <{OWL}Class> .\n<{EX}C> <{RDFS}subClassOf> <{EX}A> .\n".encode()
    counts = await stored_counts(fuseki_url, settings, SYMMETRIC_AND_HEADER, {"http://example.org/y": imported})
    assert counts == Counter({AxiomCountKind.LOGICAL: 2, AxiomCountKind.DECLARATION: 2, AxiomCountKind.ANNOTATION: 1})


IMPORTED_TYPES = f"""\
<{EX}note> <{RDF}type> <{OWL}AnnotationProperty> .
<{EX}p> <{RDF}type> <{OWL}ObjectProperty> .
""".encode()

USES_IMPORTED = f"""\
<http://example.org/x> <{RDF}type> <{OWL}Ontology> .
<http://example.org/x> <{OWL}imports> <http://example.org/y> .
<{EX}note> <{RDFS}subPropertyOf> <{RDFS}comment> .
<{EX}note> <{RDFS}domain> <{EX}A> .
<{EX}a> <{EX}p> <{EX}b> .
""".encode()


async def test_imported_property_types(fuseki_url: str, settings: Settings) -> None:
    """Check that a property's kind comes from its declaration in an import too, as the OWLAPI reads it."""
    counts = await stored_counts(fuseki_url, settings, USES_IMPORTED, {"http://example.org/y": IMPORTED_TYPES})
    assert counts == Counter({AxiomCountKind.ANNOTATION: 2, AxiomCountKind.LOGICAL: 1})


DATATYPES_BOTH_WAYS = f"""\
<http://example.org/x> <{RDF}type> <{OWL}Ontology> .
<{EX}D1> <{RDF}type> <{RDFS}Datatype> .
<{EX}D2> <{RDF}type> <{RDFS}Datatype> .
<{EX}D1> <{OWL}equivalentClass> <{EX}D2> .
<{EX}D2> <{OWL}equivalentClass> <{EX}D1> .
<{EX}A> <{RDF}type> <{OWL}Class> .
<{EX}B> <{RDF}type> <{OWL}Class> .
<{EX}A> <{OWL}equivalentClass> <{EX}B> .
<{EX}B> <{OWL}equivalentClass> <{EX}A> .
""".encode()


async def test_datatypes_both_ways(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check two datatypes defined as each other, and two classes stated equivalent both ways, against the OWLAPI."""
    expected = owlapi_counts(DATATYPES_BOTH_WAYS)
    assert await stored_counts(fuseki_url, settings, DATATYPES_BOTH_WAYS) == expected

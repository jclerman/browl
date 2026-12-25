"""Checks of the SPARQL files browl runs (`browl/sparql/`): each parses, and names only W3C-standard terms.

browl serves any OWL ontology, so its queries can rely only on the RDF, RDFS, OWL and XSD vocabularies. Cases ROBOT's
output can't show, such as a shared restriction node, run on rdflib; the rest are tested through ROBOT (test_robot.py).
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from rdflib import Dataset, Graph, Literal, URIRef, namespace
from rdflib.graph import DATASET_DEFAULT_GRAPH_ID
from rdflib.paths import Path as PropertyPath
from rdflib.plugins.sparql import prepareQuery, prepareUpdate
from rdflib.plugins.sparql.algebra import traverse
from rdflib.plugins.sparql.parser import parseQuery, parseUpdate
from rdflib.query import ResultRow
from rdflib.term import Variable

import browl
from browl import annotations, axioms, hierarchy_column, usage_tab, usages
from browl.fuseki import NamedQuery
from browl.precache import usage_table
from browl.precache.core import sparql_file
from tests.helpers import algebra_nodes, dataset_clause, named

SPARQL_DIR = Path(browl.__file__).parent / "sparql"
FILES = sorted(SPARQL_DIR.glob("*.rq"))
# Reached through `namespace`: imported into this module, pytest probes them and rdflib warns.
STANDARD = (namespace.RDF, namespace.RDFS, namespace.OWL, namespace.XSD)
ALLOWED = {
    URIRef("http://jena.apache.org/ARQ/function#bnode"),  # a blank node's store label, which Fuseki's Jena has
    URIRef("http://www.w3.org/2003/11/swrl#Imp"),  # a SWRL rule, in OWL's RDF mapping, for the blank-node owner map
    URIRef("http://www.w3.org/2003/11/swrl#Variable"),  # a SWRL rule's variable, declared so, for a Usage tab page
}
"""The IRIs, outside the standard vocabularies, that browl's queries may name."""


def algebra(text: str) -> object:
    """Return the algebra of a SPARQL query or update.

    Raises:
        ValueError: The text is neither, saying why each parse failed.
    """
    errors = []
    for prepare in (prepareQuery, prepareUpdate):
        try:
            return prepare(text).algebra
        except Exception as error:  # noqa: BLE001  # rdflib raises pyparsing's and its own errors
            errors.append(f"as {'a query' if prepare is prepareQuery else 'an update'}: {error}")
    raise ValueError("; ".join(errors))


def iris(node: object) -> Iterator[URIRef]:
    """Yield every IRI in a SPARQL algebra tree, including those in property paths and literals' datatypes."""
    if isinstance(node, URIRef):
        yield node
    elif isinstance(node, Literal):
        if node.datatype is not None:
            yield node.datatype
    elif isinstance(node, str):
        return
    elif isinstance(node, dict):
        for value in node.values():
            yield from iris(value)
    elif isinstance(node, list | tuple | set):
        for item in node:
            yield from iris(item)
    elif isinstance(node, PropertyPath):
        yield from iris(vars(node))


def prologue(text: str) -> list[object]:
    """Return the `PREFIX` and `BASE` declarations of a SPARQL query or update, as rdflib parses them."""
    try:
        return list(parseQuery(text)[0])
    except Exception:  # noqa: BLE001  # not a query; an update's prologue comes before each of its operations
        return [declaration for each in parseUpdate(text)["prologue"] for declaration in each]


def nonstandard(iris: set[URIRef]) -> list[str]:
    """Return the IRIs that aren't terms of the standard vocabularies, sorted."""
    return sorted(
        str(iri) for iri in iris if iri not in ALLOWED and not any(iri in vocabulary for vocabulary in STANDARD)
    )


def test_files_found() -> None:
    """Check that there are SPARQL files to check, so the tests below can't pass vacuously."""
    assert FILES


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_parses(path: Path) -> None:
    """Check that the file is a valid SPARQL 1.1 query or update."""
    algebra(path.read_text())


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_standard_terms_only(path: Path) -> None:
    """Check that every IRI the file names is a term defined in the RDF, RDFS, OWL or XSD vocabulary, or `ALLOWED`."""
    text = path.read_text()
    found = set(iris(algebra(text)))
    assert found or not prologue(text)  # a query may name no IRI, as the triple count doesn't
    assert nonstandard(found) == []


@pytest.mark.parametrize(
    ("text", "bad"),
    [
        (
            "PREFIX owl: <http://www.w3.org/2002/07/owl#>\nSELECT * { ?r owl:someValueFrom ?c }",
            f"{namespace.OWL}someValueFrom",
        ),
        ("SELECT * { ?s <http://example.org/p> ?o }", "http://example.org/p"),
        ('SELECT * { ?s ?p "x"^^<http://example.org/t> }', "http://example.org/t"),
        (
            (
                "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
                "DELETE { ?a rdfs:subClassOf ?b } WHERE { ?a rdfs:subClassOf/<http://example.org/p> ?b }"
            ),
            "http://example.org/p",
        ),
    ],
)
def test_nonstandard_terms_found(text: str, bad: str) -> None:
    """Check that the walk finds non-standard IRIs and misspelt terms, in paths, datatypes and updates too."""
    assert nonstandard(set(iris(algebra(text)))) == [bad]


def test_invalid_syntax() -> None:
    """Check that text that's neither a query nor an update is rejected, with both parsers' errors."""
    with pytest.raises(ValueError, match=r"as a query: .*; as an update: "):
        algebra("PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\nDELETE { ?a rdfs:subClassOf ?b ; ?b } WHERE {}")


@pytest.mark.parametrize(("filler", "deleted"), [("someValuesFrom", True), ("allValuesFrom", False)])
def test_shortcuts_need_some_restriction(filler: str, deleted: bool) -> None:
    """Check that `X ⊑ p some W`, `W ⊑ R` and `X ⊑ R` delete `X ⊑ R` only when R is `p some T`, not `p only T`.

    R is one node shared by X and W, which ROBOT's output never has.
    """
    graph = Graph().parse(
        format="turtle",
        data=f"""
            @prefix : <http://example.org/s/> .
            @prefix owl: <{namespace.OWL}> .
            @prefix rdfs: <{namespace.RDFS}> .
            :p a owl:TransitiveProperty .
            :X rdfs:subClassOf [ a owl:Restriction ; owl:onProperty :p ; owl:someValuesFrom :W ], _:r .
            :W rdfs:subClassOf _:r .
            _:r a owl:Restriction ; owl:onProperty :p ; owl:{filler} :T .
        """,
    )
    shared = graph.value(URIRef("http://example.org/s/W"), namespace.RDFS.subClassOf)
    graph.update((SPARQL_DIR / "remove-superclass-shortcuts.rq").read_text())
    assert ((URIRef("http://example.org/s/X"), namespace.RDFS.subClassOf, shared) in graph) is not deleted


def test_count_triples() -> None:
    """Check that the triple count gives the default graph's on a row with no graph, and each named graph's."""
    a, p, b, c, g = (URIRef(f"http://example.org/{name}") for name in "apbcg")
    dataset = Dataset()
    default = dataset.graph(DATASET_DEFAULT_GRAPH_ID)
    default.add((a, p, b))
    default.add((b, p, c))
    dataset.graph(g).add((a, p, b))
    counts = set()
    for row in dataset.query((SPARQL_DIR / "count-triples.rq").read_text()):
        assert isinstance(row, ResultRow)
        graph, count = row
        assert isinstance(count, Literal)
        counts.add((graph, count.toPython()))
    assert counts == {(None, 2), (g, 1)}


E = "<http://example.org/e>"
ENTITY = {"$entity": E}
TEMPLATES = {
    "hierarchy_column._TYPES": (hierarchy_column._TYPES, ENTITY),
    "axioms._AXIOMS": (axioms._AXIOMS, ENTITY),
    "axioms._AXIOM_ANNOTATIONS": (axioms._AXIOM_ANNOTATIONS, ENTITY),
    "axioms._SYMMETRIC": (axioms._SYMMETRIC, ENTITY),
    "axioms._TYPES": (axioms._TYPES, {axioms._NO_IRIS: f"VALUES ?iri {{ {E} }}"}),
    "annotations._ANNOTATIONS": (annotations._ANNOTATIONS, ENTITY),
    "annotations._VALUE_ANNOTATIONS": (annotations._VALUE_ANNOTATIONS, ENTITY),
    "usages._COUNT": (usages._COUNT, ENTITY),
    "usages._OBJECT": (usages._OBJECT, ENTITY),
    "usages._PREDICATE": (usages._PREDICATE, ENTITY),
    "usages._VALUES": (usages._VALUES, ENTITY | {usages._NO_SUBJECTS: f"VALUES ?subject {{ {E} }}"}),
    "usage_tab._TRIPLES": (
        usage_tab._TRIPLES,
        {usage_tab._NO_TRIPLES: f"VALUES (?subject ?predicate ?object) {{ ({E} {E} <_:b>) }}"},
    ),
    "usage_tab._CLOSURES": (usage_tab._CLOSURES, {usage_tab._NO_ROOTS: "VALUES ?root { <_:b> }"}),
    "usage_tab._REIFIED": (usage_tab._REIFIED, {usage_tab._NO_AXIOMS: "VALUES ?axiom { <_:b> }"}),
    "usage_tab._ANNOTATIONS": (
        usage_tab._ANNOTATIONS,
        {usage_tab._NO_ANNOTATED: f'VALUES (?subject ?predicate ?object ?digest) {{ ({E} {E} UNDEF "d") }}'},
    ),
    "usage_tab._ASSERTIONS": (
        usage_tab._ASSERTIONS,
        {usage_tab._NO_ANNOTATED: f"VALUES (?subject ?predicate ?object ?digest) {{ ({E} {E} {E} UNDEF) }}"},
    ),
    "usage_tab._TYPES": (usage_tab._TYPES, {usage_tab._NO_IRIS: f"VALUES ?iri {{ {E} }}"}),
    "usage_table._COUNT": (usage_table._COUNT, {usage_table._NO_TYPES: usage_table._not_in([])}),
    "usage_table._SCAN": (  # a bulk query, which is a subquery, so its prologue is sent apart (`bulk_select`)
        usage_table._SCAN,
        {usage_table._NO_TYPES: usage_table._not_in(["http://example.org/T"])},
    ),
}
"""The templates `NamedQuery.filled` fills, by where they're defined, each with what fills it."""


@pytest.mark.parametrize(("template", "parts"), TEMPLATES.values(), ids=TEMPLATES)
def test_filled_templates(template: NamedQuery, parts: dict[str, str]) -> None:
    """Check that each template, filled, is valid SPARQL with no dataset clause and no placeholder left.

    The dataset is sent as protocol parameters, so a query's text mustn't name one (DESIGN.md §2.4). A placeholder is
    a variable, which mustn't be left in the query, or an empty `VALUES` block or `NOT IN` list.
    """
    filled = template.filled(parts).sent
    algebra = prepareQuery(filled).algebra
    assert dataset_clause(filled) == []
    variables: set[Variable] = set()

    def visit(node: object) -> None:  # anywhere in the algebra: triples, FILTERs, BINDs, …
        if isinstance(node, Variable):
            variables.add(node)

    traverse(algebra, visitPre=visit)
    placeholders = {Variable(each.removeprefix("$")) for each in parts if each.startswith("$")}
    assert not variables & placeholders
    assert all(node.res for node in algebra_nodes(filled, "values"))
    assert all(node.other for node in algebra_nodes(filled, "RelationalExpression") if node.op == "NOT IN")


def test_files_named() -> None:
    """Check that a query read from a file is sent with the file's name, before its prologue."""
    for path in FILES:
        query = sparql_file(path.name)
        assert query.sent.startswith(f"# {path.name}\nPREFIX ")
        assert query.sent.endswith(path.read_text())


UNFILLED = {
    "axiom-adjustments.rq",
    "axiom-not-triples.rq",
    "axiom-property-axioms.rq",
    "axiom-triples.rq",
    "count-triples.rq",
    "deprecated.rq",
    "entity-list.rq",
    "member-types.rq",
    "owner-map.rq",
    "remove-superclass-shortcuts.rq",
}
"""The files sent as they are, with no placeholder to fill."""


def test_templates_listed() -> None:
    """Check that every file is a template of `TEMPLATES` or listed as sent unfilled, and not both."""
    filled = {template.name for template, _ in TEMPLATES.values()}
    assert filled | UNFILLED == {path.name for path in FILES}
    assert not filled & UNFILLED


def test_filled() -> None:
    """Check that `filled` replaces every copy of a placeholder, and fails on one the query hasn't."""
    filled = named("SELECT * { $entity ?p $entity }").filled(ENTITY)
    assert filled == named(f"SELECT * {{ {E} ?p {E} }}")
    with pytest.raises(ValueError, match=r"no \$entity"):
        axioms._TYPES.filled(ENTITY)


SHARED = {
    "the annotation-property pre-filter": ["entity-annotations.rq", "entity-value-annotations.rq"],
    "the root path": ["entity-axioms.rq", "entity-axiom-annotations.rq"],
}
"""The blocks of query text that more than one file holds, between `# Begin <name>` and `# End <name>.` lines."""


def shared_block(path: Path, name: str) -> list[str]:
    """Return a file's copy of a shared block, each line stripped, as the copies' indents differ."""
    lines = [line.strip() for line in path.read_text().splitlines()]
    start = next(index for index, line in enumerate(lines) if line.startswith(f"# Begin {name},"))
    return lines[start + 1 : lines.index(f"# End {name}.")]


@pytest.mark.parametrize("name", SHARED)
def test_shared_blocks(name: str) -> None:
    """Check that each copy of a block of query text shared by several files is the same, and that all are listed."""
    first, *others = (shared_block(SPARQL_DIR / file, name) for file in SHARED[name])
    assert first
    assert all(other == first for other in others)
    holding = sorted(path.name for path in FILES if f"# Begin {name}," in path.read_text())
    assert holding == sorted(SHARED[name])

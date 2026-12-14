"""Time ways to find the annotation properties an ontology uses, for P-51 (research/P-51/README.md).

Usage:
    python research/P-51/bench.py FUSEKI_URL DATASET RUNS [default|union|graphs]

Each candidate query runs RUNS times, through `browl.fuseki.FusekiClient.bulk_select` as the pre-caching hooks run
their queries: on the dataset's default graph (`default`, as for an ontology without imports); on the default graph
merged with the named graphs (`union`, `browl.fuseki.UNION_GRAPHS`, as browl queries an ontology with imports); or
(`graphs`) candidate D, which reads the default graph and each named graph separately, with the types and
sub-property queries on the merge. It prints the wall times, result sizes, and the
annotation properties the dataset uses but doesn't declare (built-in or other), which P-51 would add.

"Used" is P-51's definition: (1) the predicate of any triple that passes the annotation-property test of
`entity-annotations.rq`, whatever its subject; (2) the object of `?a rdfs:subPropertyOf ?b` where `?a` is an
annotation property (declared, or used per (1)), transitively.
"""

import asyncio
import statistics
import sys
import time
from collections import defaultdict

import httpx2

from browl.fuseki import UNION_GRAPHS, FusekiClient
from browl.precache.core import PREFIXES
from browl.rdf import IRI, OWL, RDF, RDFS, XSD, Literal

BUILT_IN = frozenset(f"{RDFS}{name}" for name in ("label", "comment", "seeAlso", "isDefinedBy")) | frozenset(
    f"{OWL}{name}"
    for name in ("deprecated", "versionInfo", "priorVersion", "backwardCompatibleWith", "incompatibleWith")
)
"""OWL 2's built-in annotation properties."""

RESERVED = (RDF, RDFS, OWL, XSD)
"""The vocabularies whose other properties are never annotation properties."""

LOGICAL = frozenset(
    f"{OWL}{name}"
    for name in (
        "ObjectProperty",
        "DatatypeProperty",
        "FunctionalProperty",
        "InverseFunctionalProperty",
        "TransitiveProperty",
        "SymmetricProperty",
        "AsymmetricProperty",
        "ReflexiveProperty",
        "IrreflexiveProperty",
    )
)
"""The types that make a property an object or data property, unless it's also declared an annotation property."""

# The annotation-property test of entity-annotations.rq, as it is there.
TEST = """
    ?property IN (rdfs:label, rdfs:comment, rdfs:seeAlso, rdfs:isDefinedBy, owl:deprecated, owl:versionInfo,
                  owl:priorVersion, owl:backwardCompatibleWith, owl:incompatibleWith)
    || (!STRSTARTS(STR(?property), "http://www.w3.org/1999/02/22-rdf-syntax-ns#")
        && !STRSTARTS(STR(?property), "http://www.w3.org/2000/01/rdf-schema#")
        && !STRSTARTS(STR(?property), "http://www.w3.org/2002/07/owl#")
        && !STRSTARTS(STR(?property), "http://www.w3.org/2001/XMLSchema#")
        && (EXISTS { ?property rdf:type owl:AnnotationProperty }
            || NOT EXISTS {
              ?property rdf:type ?logical
              FILTER (?logical IN (owl:ObjectProperty, owl:DatatypeProperty, owl:FunctionalProperty,
                                   owl:InverseFunctionalProperty, owl:TransitiveProperty, owl:SymmetricProperty,
                                   owl:AsymmetricProperty, owl:ReflexiveProperty, owl:IrreflexiveProperty))
            }))
"""

QUERIES = {
    # A: every predicate with its triple count; the test is applied in Python, with the types from TYPES.
    "A: GROUP BY, count": "SELECT ?property (COUNT(*) AS ?n) WHERE { ?s ?property ?o } GROUP BY ?property",
    "A': GROUP BY, no count": "SELECT ?property WHERE { ?s ?property ?o } GROUP BY ?property",
    # B: the test as a FILTER on each triple, before grouping.
    "B: FILTER, then GROUP BY": (
        f"SELECT ?property (COUNT(*) AS ?n) WHERE {{ ?s ?property ?o FILTER ({TEST}) }} GROUP BY ?property"
    ),
    # C: the test as a FILTER on each group, from a sub-select.
    "C: sub-select, then FILTER": (
        "SELECT ?property ?n WHERE {"
        " { SELECT ?property (COUNT(*) AS ?n) WHERE { ?s ?property ?o } GROUP BY ?property }"
        f" FILTER ({TEST}) }}"
    ),
}

GRAPHS_QUERIES = {
    # D: as A, but over the dataset's own default graph and each named graph in turn, rather than their merge, so
    # Fuseki needn't drop the triples they share; a predicate can come twice, and is deduplicated in Python.
    "D: per graph, GROUP BY, count": (
        "SELECT ?property (COUNT(*) AS ?n) WHERE"
        " { { ?s ?property ?o } UNION { GRAPH ?g { ?s ?property ?o } } } GROUP BY ?property"
    ),
    "D': per graph, GROUP BY, no count": (
        "SELECT ?property WHERE { { ?s ?property ?o } UNION { GRAPH ?g { ?s ?property ?o } } } GROUP BY ?property"
    ),
}
"""For mode `graphs`: the candidates that see the imports without merging the graphs."""

TYPES = (
    "SELECT ?property ?type WHERE {"
    " VALUES ?type { owl:AnnotationProperty owl:ObjectProperty owl:DatatypeProperty owl:FunctionalProperty"
    " owl:InverseFunctionalProperty owl:TransitiveProperty owl:SymmetricProperty owl:AsymmetricProperty"
    " owl:ReflexiveProperty owl:IrreflexiveProperty }"
    " ?property rdf:type ?type FILTER isIRI(?property) }"
)
"""The property types the test reads, for A's test in Python."""

SUB_PROPERTY = "SELECT ?a ?b WHERE { ?a rdfs:subPropertyOf ?b FILTER (isIRI(?a) && isIRI(?b)) }"
"""Every named sub-property axiom, for the closure in Python."""

PATH = "SELECT ?b WHERE { ?a rdf:type owl:AnnotationProperty . ?a rdfs:subPropertyOf+ ?b FILTER isIRI(?b) }"
"""The declared annotation properties' superproperties, transitively, by a property path, for comparison."""


async def timed(client: FusekiClient, dataset: str, query: str, graphs: tuple[IRI, ...]) -> tuple[float, list]:
    start = time.perf_counter()
    async with client.bulk_select(dataset, query, PREFIXES, default_graphs=graphs) as stream:
        rows = [(stream.variables, row) async for row in stream]
    return time.perf_counter() - start, rows


def column(rows: list, name: str) -> list[str | None]:
    return [None if row[variables.index(name)] is None else str(row[variables.index(name)]) for variables, row in rows]


def passes(prop: str, types: dict[str, set[str]]) -> bool:
    """The annotation-property test, in Python."""
    if prop in BUILT_IN:
        return True
    if prop.startswith(RESERVED):
        return False
    kinds = types.get(prop, set())
    return f"{OWL}AnnotationProperty" in kinds or not kinds & LOGICAL


def show(times: list[float]) -> str:
    rest = times[1:] or times
    median = statistics.median(rest)
    return f"first {times[0]:.2f} s, then median {median:.2f} s (min {min(rest):.2f}, max {max(rest):.2f})"


async def main(url: str, dataset: str, runs: int, mode: str) -> None:
    graphs = () if mode == "default" else UNION_GRAPHS
    queries = GRAPHS_QUERIES if mode == "graphs" else QUERIES
    async with httpx2.AsyncClient(base_url=url, timeout=None) as http:
        client = FusekiClient(http)
        print(f"== {dataset}, {mode}, {runs} runs")
        type_time, type_rows = await timed(client, dataset, TYPES, graphs)
        types: dict[str, set[str]] = defaultdict(set)
        for prop, kind in zip(column(type_rows, "property"), column(type_rows, "type"), strict=True):
            types[prop].add(kind)
        declared = {prop for prop, kinds in types.items() if f"{OWL}AnnotationProperty" in kinds}
        print(
            f"types query: {len(type_rows)} rows in {type_time:.2f} s; {len(declared)} declared annotation properties"
        )
        results: dict[str, set[str]] = {}
        counts: dict[str, int] = defaultdict(int)  # triples per predicate, summed over graphs for D
        for name, query in queries.items():
            times = []
            for _ in range(runs):
                seconds, rows = await timed(client, dataset, query, () if mode == "graphs" else graphs)
                times.append(seconds)
            props = set(column(rows, "property"))  # a set: deduplicated in Python, not with DISTINCT
            if not counts and "n" in rows[0][0]:
                for variables, row in rows:
                    n = row[variables.index("n")]
                    assert isinstance(n, Literal)
                    counts[str(row[variables.index("property")])] += int(n.value)
            if name.startswith(("A", "D")):
                used = {prop for prop in props if passes(prop, types)}
                print(f"{name}: {len(rows)} predicates, {len(used)} pass the test; {show(times)}")
                results[name] = used
            else:
                print(f"{name}: {len(rows)} rows; {show(times)}")
                results[name] = props
        assert len({frozenset(used) for used in results.values()}) == 1, "the candidates disagree"
        used = next(iter(results.values()))

        times = []
        for _ in range(runs):
            seconds, rows = await timed(client, dataset, SUB_PROPERTY, graphs)
            times.append(seconds)
        supers: dict[str, set[str]] = defaultdict(set)
        for a, b in zip(column(rows, "a"), column(rows, "b"), strict=True):
            supers[a].add(b)
        start = time.perf_counter()
        closed = set(declared | used)
        todo = list(closed)
        while todo:
            for b in supers.get(todo.pop(), ()):
                if b not in closed:
                    closed.add(b)
                    todo.append(b)
        closure = time.perf_counter() - start
        print(f"subPropertyOf triples: {len(rows)}; {show(times)}; closure in Python {closure * 1000:.2f} ms")
        times = []
        for _ in range(runs):
            seconds, rows = await timed(client, dataset, PATH, graphs)
            times.append(seconds)
        print(f"property path from declared: {len(rows)} rows, {len(set(column(rows, 'b')))} IRIs; {show(times)}")

        by_subproperty = closed - declared - used
        undeclared = (used | by_subproperty) - declared
        print(f"used per (1): {len(used)}; added by (2) only: {sorted(by_subproperty)}")
        for prop in sorted(undeclared):
            how = "built-in" if prop in BUILT_IN else "other"
            also = sorted(kind.removeprefix(OWL) for kind in types.get(prop, ()))
            via = "subPropertyOf" if prop in by_subproperty else "used"
            print(f"  gains: {how:8} {via:13} {counts.get(prop, 0):>10,} {prop} {also if also else ''}")
        unused_declared = declared - used
        print(f"declared but not used per (1): {len(unused_declared)}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] if len(sys.argv) > 4 else "default"))

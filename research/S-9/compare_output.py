"""Compare SABRINA's reasoned Turtle with ROBOT's, as files browl would load.

usage: python compare_output.py INPUT.owl SABRINA.ttl ROBOT.ttl

compare.py checks the hierarchies; this checks what else differs in the files: axiom annotations,
the ontology header, redundant subClassOf links and owl:Thing links. Blank-node IDs differ between
files, so triples with blank nodes are counted, not diffed.
"""

import sys
from collections import Counter

from rdflib import OWL, RDF, RDFS, BNode, Graph, URIRef


def load(path):
    g = Graph()
    g.parse(path, format="xml" if path.endswith(".owl") else "turtle")
    return g


def named_subclass(g):
    return {(s, o) for s, o in g.subject_objects(RDFS.subClassOf) if isinstance(s, URIRef) and isinstance(o, URIRef)}


def ancestors(edges):
    up = {}
    for s, o in edges:
        up.setdefault(s, set()).add(o)

    def anc(c):
        seen, stack = set(), [c]
        while stack:
            for y in up.get(stack.pop(), ()):
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        return seen

    return anc


def local(p):
    return p.split("#")[-1].split("/")[-1]


def main():
    graphs = dict(zip(("input", "sabrina", "robot"), map(load, sys.argv[1:4]), strict=True))
    for name, g in graphs.items():
        header = sum(len(list(g.predicate_objects(o))) for o in g.subjects(RDF.type, OWL.Ontology))
        print(
            f"{name:8} triples={len(g)} owl:Axiom={len(set(g.subjects(RDF.type, OWL.Axiom)))}"
            f" header={header} named subClassOf={len(named_subclass(g))}"
            f" subPropertyOf={len(list(g.subject_objects(RDFS.subPropertyOf)))}"
        )
    plain = {n: {t for t in g if not any(isinstance(x, BNode) for x in t)} for n, g in graphs.items()}
    for a, b in (("sabrina", "robot"), ("robot", "sabrina"), ("input", "sabrina")):
        d = plain[a] - plain[b]
        top = Counter(local(p) for _, p, _ in d).most_common(6)
        print(f"blank-node-free triples in {a}, not {b}: {len(d)} {top}")

    inp, sab, rob = (named_subclass(g) for g in graphs.values())
    rob_thing = {(s, o) for s, o in rob if o == OWL.Thing}
    print(f"subClassOf owl:Thing only in robot: {len(rob_thing - sab)}")
    only_sab = sab - rob
    rob_anc = ancestors(rob)
    print(
        f"subClassOf only in sabrina: {len(only_sab)}, asserted in input: {len(only_sab & inp)},"
        f" implied by robot's hierarchy: {sum(o in rob_anc(s) for s, o in only_sab)}"
    )
    print(f"inferred (not asserted) links, same in both: {(sab - inp) == (rob - inp - rob_thing)}")


main()

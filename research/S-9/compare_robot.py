"""Compare two ROBOT reasoned outputs (Turtle), same canonical form as compare.py.

usage: python3 -I compare_robot.py A.ttl B.ttl OUT_PREFIX
"""

import json
import sys
from collections import defaultdict

from rdflib import OWL, RDF, RDFS, Graph, URIRef

THING, NOTHING = str(OWL.Thing), str(OWL.Nothing)


def side(path):
    g = Graph()
    g.parse(path, format="turtle")
    classes = {str(s) for s in g.subjects(RDF.type, OWL.Class) if isinstance(s, URIRef)}
    edges = [
        (str(s), str(o))
        for s, o in g.subject_objects(RDFS.subClassOf)
        if isinstance(s, URIRef) and isinstance(o, URIRef)
    ]
    for s, o in g.subject_objects(OWL.equivalentClass):
        if isinstance(s, URIRef) and isinstance(o, URIRef):
            edges += [(str(s), str(o)), (str(o), str(s))]
    unsat = {a for a, b in edges if b == NOTHING}
    return classes - {THING, NOTHING}, edges, unsat, len(g)


def closure_pairs(edges, keep):
    up = defaultdict(set)
    for a, b in edges:
        up[a].add(b)
    out = set()
    for n in keep:
        seen, stack = set(), [n]
        while stack:
            for y in up.get(stack.pop(), ()):
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        out |= {(n, b) for b in seen if b in keep and b != n}
    return out


def main():
    a, b, prefix = sys.argv[1:4]
    ac, ae, au, an = side(a)
    bc, be, bu, bn = side(b)
    common = (ac & bc) - au - bu
    ap, bp = closure_pairs(ae, common), closure_pairs(be, common)
    aeq = {frozenset(p) for p in ap if p[::-1] in ap}
    beq = {frozenset(p) for p in bp if p[::-1] in bp}
    res = {
        "a_triples": an,
        "b_triples": bn,
        "a_classes": len(ac),
        "b_classes": len(bc),
        "only_a_classes": len(ac - bc),
        "only_b_classes": len(bc - ac),
        "a_unsat": sorted(au),
        "b_unsat": sorted(bu),
        "common_classes": len(common),
        "a_closure_pairs": len(ap),
        "b_closure_pairs": len(bp),
        "only_a": len(ap - bp),
        "only_b": len(bp - ap),
        "a_equiv_pairs": len(aeq),
        "b_equiv_pairs": len(beq),
        "examples_only_a": sorted(ap - bp)[:30],
        "examples_only_b": sorted(bp - ap)[:30],
    }
    with open(prefix + ".json", "w") as f:
        json.dump(res, f, indent=1)
    print(json.dumps({k: v for k, v in res.items() if not k.startswith("examples")}, indent=1))


main()

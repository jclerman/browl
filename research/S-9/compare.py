"""Compare a ROBOT reasoned output (Turtle) with a SABRINA --classify JSON.

usage: python3 -I compare.py ROBOT.ttl SABRINA.json OUT_PREFIX
Canonical form: the transitive closure of named-class subsumptions a ⊑ b (a != b, owl:Thing/Nothing
dropped), from direct edges plus equivalences, over satisfiable classes.
"""

import json
import sys
from collections import defaultdict

from rdflib import OWL, RDF, RDFS, Graph, URIRef

THING, NOTHING = str(OWL.Thing), str(OWL.Nothing)


def closure(edges, nodes):
    up = defaultdict(set)
    for a, b in edges:
        up[a].add(b)

    def anc(n):
        # iterative DFS; cycles (equivalences) handled by visiting with a stack
        seen, stack = set(), [n]
        while stack:
            x = stack.pop()
            for y in up.get(x, ()):
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        seen.discard(n)
        return seen

    return {n: anc(n) for n in nodes}


def robot_side(path):
    g = Graph()
    g.parse(path, format="turtle")
    classes = {str(s) for s in g.subjects(RDF.type, OWL.Class) if isinstance(s, URIRef)}
    edges = []
    for s, o in g.subject_objects(RDFS.subClassOf):
        if isinstance(s, URIRef) and isinstance(o, URIRef):
            edges.append((str(s), str(o)))
    for s, o in g.subject_objects(OWL.equivalentClass):
        if isinstance(s, URIRef) and isinstance(o, URIRef):
            edges += [(str(s), str(o)), (str(o), str(s))]
    unsat = {a for a, b in edges if b == NOTHING}
    return classes, edges, unsat, len(g)


def sabrina_side(path):
    with open(path) as f:
        doc = json.load(f)
    c = doc["classification"]
    classes = set(c["classes"])
    edges = [(a, p) for a, ps in c["direct_parents"].items() for p in ps]
    for grp in c["equivalences"]:
        grp = list(grp)
        for x in grp:
            for y in grp:
                if x != y:
                    edges.append((x, y))
    subs = {(a, b) for a, b in c["subsumptions"]}
    return classes, edges, set(c["unsatisfiable"]), subs, doc


def pairs(cl, keep):
    out = set()
    for a, sup in cl.items():
        if a not in keep:
            continue
        for b in sup:
            if b in keep and b != a:
                out.add((a, b))
    return out


def main():
    rpath, spath, prefix = sys.argv[1:4]
    rc, redges, runsat, ntrip = robot_side(rpath)
    sc, sedges, sunsat, ssubs, doc = sabrina_side(spath)
    rc -= {THING, NOTHING}
    sc -= {THING, NOTHING}
    common = (rc & sc) - runsat - sunsat
    rcl = closure(redges, common)
    scl = closure(sedges, common)
    rp, sp = pairs(rcl, common), pairs(scl, common)
    ssubs_c = {(a, b) for a, b in ssubs if a in common and b in common and a != b}
    req = {frozenset((a, b)) for a, b in rp if (b, a) in rp}
    seq = {frozenset((a, b)) for a, b in sp if (b, a) in sp}
    res = {
        "robot_triples": ntrip,
        "robot_classes": len(rc),
        "sabrina_classes": len(sc),
        "only_robot_classes": len(rc - sc),
        "only_sabrina_classes": len(sc - rc),
        "robot_unsat": sorted(runsat),
        "sabrina_unsat": sorted(sunsat),
        "common_classes": len(common),
        "robot_closure_pairs": len(rp),
        "sabrina_closure_pairs": len(sp),
        "sabrina_subsumptions_field_pairs": len(ssubs_c),
        "subsumptions_field_matches_direct_parent_closure": ssubs_c == sp,
        "only_robot": len(rp - sp),
        "only_sabrina": len(sp - rp),
        "robot_equiv_pairs": len(req),
        "sabrina_equiv_pairs": len(seq),
        "equiv_only_robot": [sorted(x) for x in list(req - seq)[:20]],
        "equiv_only_sabrina": [sorted(x) for x in list(seq - req)[:20]],
        "examples_only_robot": sorted(rp - sp)[:30],
        "examples_only_sabrina": sorted(sp - rp)[:30],
        "sabrina_verdict": doc.get("verdict"),
        "lean_verified": doc.get("lean_verified"),
        "only_robot_class_examples": sorted(rc - sc)[:10],
        "only_sabrina_class_examples": sorted(sc - rc)[:10],
    }
    with open(prefix + ".json", "w") as f:
        json.dump(res, f, indent=1)
    with open(prefix + ".only_robot.tsv", "w") as f:
        f.writelines(f"{a}\t{b}\n" for a, b in sorted(rp - sp))
    with open(prefix + ".only_sabrina.tsv", "w") as f:
        f.writelines(f"{a}\t{b}\n" for a, b in sorted(sp - rp))
    print(
        json.dumps(
            {
                k: v
                for k, v in res.items()
                if not k.startswith(("examples", "equiv_only", "only_robot_class_ex", "only_sabrina_class_ex"))
            },
            indent=1,
        )
    )


main()

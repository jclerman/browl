"""Count new and shortcut subClassOf and subPropertyOf links in reasoned outputs, against the input.

usage: python count_shortcuts.py INPUT.owl OUTPUT.ttl...

A shortcut is a link implied by a longer path through the input and output links together. Links to owl:Thing and
owl:topObjectProperty are ignored.
"""

import sys

from rdflib import OWL, RDFS, Graph, URIRef


def load(p, fmt):
    g = Graph()
    g.parse(p, format=fmt)
    return g


inp = load(sys.argv[1], "xml")


def links(g, pred):
    return {
        (s, o)
        for s, o in g.subject_objects(pred)
        if isinstance(s, URIRef) and isinstance(o, URIRef) and o not in (OWL.Thing, OWL.topObjectProperty)
    }


def shortcuts(edges):
    up = {}
    for s, o in edges:
        up.setdefault(s, set()).add(o)

    def reach(a, skip):
        seen, st = set(), [m for m in up.get(a, ()) if m != skip]
        while st:
            x = st.pop()
            if x in seen:
                continue
            seen.add(x)
            st.extend(up.get(x, ()))
        return seen

    return {(s, o) for s, o in edges if o in reach(s, o)}


for path in sys.argv[2:]:
    g = load(path, "turtle")
    for name, pred in (("subClassOf", RDFS.subClassOf), ("subPropertyOf", RDFS.subPropertyOf)):
        asserted, out = links(inp, pred), links(g, pred)
        new = out - asserted
        sc = shortcuts(asserted | out)
        print(
            f"{path.rsplit('/', 1)[-1]:18} {name:14} out={len(out):6} new={len(new):3} new shortcuts={len(new & sc):3} "
            f"asserted shortcuts kept={len(asserted & out & sc):3} dropped={len(asserted - out):3}"
        )

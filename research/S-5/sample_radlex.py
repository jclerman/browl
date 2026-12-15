"""Sample RadLex class IRIs for S-5b, as sample_iris.py does Uberon's: 5 hubs plus 5,000 at random, fixed seed.

The hubs are the 5 named classes that the most triples refer to (as their object). The file is parsed with rdflib.
Usage (from the repo root):
    poetry run python research/S-5/sample_radlex.py <RadLex.owl> > research/S-5/data/iris-radlex.txt
"""

import random
import sys
from collections import Counter

from rdflib import OWL, RDF, Graph, URIRef

graph = Graph()
graph.parse(sys.argv[1], format="xml")
classes = sorted(str(c) for c in graph.subjects(RDF.type, OWL.Class) if isinstance(c, URIRef))
named = set(classes)
refs = Counter(str(o) for o in graph.objects() if isinstance(o, URIRef) and str(o) in named)
hubs = [iri for iri, _ in refs.most_common(5)]
print("hubs:", [(iri, refs[iri]) for iri in hubs], f"classes: {len(classes)}", file=sys.stderr)
random.seed(5)
print("\n".join(hubs + sorted(set(random.sample(classes, 5000)) - set(hubs))))

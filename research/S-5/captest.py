"""Write S-5b's cap test ontology (Turtle, to stdout): one class, Big, past browl's per-entity caps.

Big has 1,001 `rdfs:comment` values (over `MAX_ANNOTATIONS`, 1,000), 350 named parents (over `MAX_ANCESTORS`, 300) and
1,050 `SubClassOf` axioms in all (over `MAX_AXIOMS`, 1,000), 700 of them `r some F…`. Used to grade COMPARISONS.md's D8.

Usage: python3 research/S-5/captest.py > captest.ttl
"""

BASE = "http://example.org/captest/"


def main() -> None:
    """Print the ontology."""
    print(f"""@prefix : <{BASE}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<http://example.org/captest.owl> a owl:Ontology ; rdfs:label "Cap test" .
:r a owl:ObjectProperty ; rdfs:label "r" .
:Big a owl:Class ; rdfs:label "Big" .""")
    for i in range(1001):
        print(f':Big rdfs:comment "Comment {i:04d}" .')
    for i in range(350):
        print(f':P{i:03d} a owl:Class ; rdfs:label "Parent {i:03d}" .\n:Big rdfs:subClassOf :P{i:03d} .')
    for i in range(700):
        print(f':F{i:03d} a owl:Class ; rdfs:label "Filler {i:03d}" .')
        print(f":Big rdfs:subClassOf [ a owl:Restriction ; owl:onProperty :r ; owl:someValuesFrom :F{i:03d} ] .")


if __name__ == "__main__":
    main()

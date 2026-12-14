# P-51: finding the annotation properties an ontology uses — measurements

Measurements behind P-51 ([#243](https://github.com/jclerman/browl/issues/243)): what it costs to find, at load time,
every annotation property an ontology (with its imports) uses, declared or not, on HPO, Uberon and NCBITaxon; and how
the OWLAPI, and so browl's Manchester rendering, reads undeclared annotation properties and sub-property axioms
between them.

"Used" is as decided for P-51: (1) the predicate of any triple that passes the annotation-property test of
`entity-annotations.rq`, whatever its subject (entity annotations, axiom annotations, the ontology's own); (2) the
object of `?a rdfs:subPropertyOf ?b` where `?a` is an annotation property, declared or used per (1), transitively.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), Docker Desktop's VM (12 CPUs, 8 GB).
- The dev stack's Fuseki held only a RadLex job when this ran, so the queries ran against the TDB2 stores of
  [S-4](../S-4/README.md) (HPO 0.91 M triples, Uberon 1.17 M, NCBITaxon 24.0 M), cloned (APFS `cp -c`) into a scratch
  directory and served read-only, one store per container, from the `browl-fuseki` image with the dev stack's heap
  (`-Xmx1g -XX:MaxDirectMemorySize=128m`). Each store holds its ontology in the default graph, with no named graphs.
- To see the imports' cost, a fourth store, NCBITaxon in the default graph and HPO in a named graph (as browl stores
  an import), loaded with the app image's `tdb2.tdbloader`.
- `bench.py` runs each candidate through `browl.fuseki.FusekiClient.bulk_select`, as a pre-caching hook does, with
  `PREFIXES`; on the default graph (an ontology without imports), or with `UNION_GRAPHS` as `default-graph-uri` (as
  browl queries an ontology with imports). Repeats are dropped in Python, never with `DISTINCT`; the candidates must
  agree on the set of properties. Times are wall times of the whole query, read to its end marker.
- `owlapi_check.py` parses small Turtle (and OFN) documents with the OWLAPI in `robot.jar` (via JPype, as a render
  worker does), and prints the signature, the axioms, the RDF parser's guessed declarations and unparsed triples, the
  OWL 2 DL profile's violations, and each entity's axioms as browl renders them (`browl.axioms.entity_axioms`).

```sh
poetry run python research/P-51/bench.py FUSEKI_URL DATASET RUNS [default|union|graphs]
JAVA_HOME=$(/usr/libexec/java_home -v 21) poetry run python research/P-51/owlapi_check.py .cache/robot.jar
```

## Candidates

The test is `entity-annotations.rq`'s (OWL 2's nine built-ins, or a property outside RDF, RDFS, OWL and XSD that's
declared an annotation property or isn't typed as an object or data property, nor by a characteristic only they have).

- **A:** `SELECT ?property (COUNT(*) AS ?n) WHERE { ?s ?property ?o } GROUP BY ?property`, then the test in Python,
  against the types from one small query (`?property rdf:type ?type` for the ten types the test reads). A' is A
  without the count.
- **B:** the test as a `FILTER` on each triple, inside the `GROUP BY`.
- **C:** A as a sub-select, with the test as a `FILTER` on its groups.
- **D:** A over the default graph and each named graph separately, rather than their merge, so Fuseki needn't merge
  the graphs as a set; a predicate can then come once per graph:
  `SELECT ?property (COUNT(*) AS ?n) WHERE { { ?s ?property ?o } UNION { GRAPH ?g { ?s ?property ?o } } } GROUP BY ?property`,
  with no `default-graph-uri`. The types and sub-property queries still see the merge.
- **(2):** all named `rdfs:subPropertyOf` triples (`SELECT ?a ?b WHERE { ?a rdfs:subPropertyOf ?b FILTER (isIRI(?a)
  && isIRI(?b)) }`), closed in Python; and for comparison a property path from the declared annotation properties,
  `?a rdf:type owl:AnnotationProperty . ?a rdfs:subPropertyOf+ ?b`.

## Timings

Median of the runs after the first (5 runs for HPO and Uberon, 3 for NCBITaxon); first runs were up to 2 s slower.

| Query | HPO | Uberon | NCBITaxon | NCBITaxon + HPO import |
| --- | --- | --- | --- | --- |
| Predicates (with / passing the test) | 56 / 32 | 178 / 150 | 26 / 19 | 63 / 39 |
| A, default graph | 0.16 s | 0.19 s | 3.98 s | — |
| A', default graph | 0.15 s | 0.16 s | 3.94 s | — |
| B, default graph | 0.61 s | 0.77 s | **20.6 s** | — |
| C, default graph | 0.16 s | 0.18 s | 3.95 s | — |
| A, `UNION_GRAPHS` | 0.35 s | 0.42 s | **47.8 s** | **42.9 s** |
| B, `UNION_GRAPHS` | 1.17 s | 1.43 s | **80.9 s** | **86.1 s** |
| C, `UNION_GRAPHS` | 0.37 s | 0.41 s | **45.7 s** | **44.2 s** |
| D (per graph) | — | — | — | 5.17 s |
| Types query | 0.04 s | 0.04 s | 0.03 s | 0.03 s |
| `rdfs:subPropertyOf` triples (rows) | 0.01 s (292) | 0.01 s (391) | < 0.01 s (15) | 0.01 s (307) |
| Closure in Python | 0.05 ms | 0.09 ms | 0.02 ms | 0.09 ms |
| Property path from declared (rows) | 0.01 s (89) | 0.01 s (110) | 0.01 s (15) | 0.01 s (104) |

- **The scan is the cost**, about 0.17 µs a triple; the count is free (A against A'), and so is the test on the groups
  (C against A). The test on each triple (B) costs five times as much.
- **Merging the graphs costs 12×,** even with no named graph at all (NCBITaxon alone, 4 s against 48 s): Fuseki
  dedupes the merge's quads. D avoids it, and scans the import as well for about 1 s more. A triple both graphs state
  is counted twice by D, which doesn't matter for which predicates are used. Each result is tens of rows.
- **(2) is free** either way: a few hundred triples. The Python closure also covers properties used but undeclared,
  which the property path from declared ones doesn't.

## What each would gain

| Ontology | Built-in, undeclared, used | Other undeclared, used | Gained by (2) only |
| --- | --- | --- | --- |
| HPO | `owl:incompatibleWith` (2 triples) | none | none |
| Uberon | none | `swrl:argument1`, `swrl:argument2`, `swrl:body`, `swrl:head`, `swrl:propertyPredicate` (3–9 triples each) | none |
| NCBITaxon | `rdfs:label` (3.03 M), `rdfs:comment` (4), `owl:deprecated` (50), `owl:versionInfo` (1) | none | none |
| NCBITaxon + HPO | `owl:incompatibleWith`, `owl:versionInfo` (HPO declares the others) | none | none |

- **Uberon's five are a false positive:** they're the RDF encoding of Uberon's three SWRL rules (`swrl:Imp`), all on
  blank nodes. The OWLAPI parses them as SWRL rules, not annotations. The test needs the SWRL namespace
  (`http://www.w3.org/2003/11/swrl#`, and SWRL built-ins' `swrlb:`) excluded like RDF, RDFS, OWL and XSD; the
  annotations panel never showed them, since their subjects are blank.
- **HPO's `owl:incompatibleWith` is misused** (its values are text definitions), but it's still a used built-in.
- None of the three has an undeclared superproperty: every `rdfs:subPropertyOf` object is declared.
- Many declared annotation properties are never used per (1): 94 of HPO's 125, 119 of Uberon's 264, 17 of
  NCBITaxon's 32. They keep their pages, as now.

## The OWLAPI

`ex:` is undeclared throughout, `ex:x` an IRI used nowhere else. Turtle and OFN gave the same signatures and axioms in
every case tried in both; the RDF parser reported no guessed declarations and no unparsed triples in any case.

| Case | OWLAPI signature, axioms | OWL 2 DL profile | browl renders |
| --- | --- | --- | --- |
| 1. `ex:x ex:a "v"` | `ex:a` an `AnnotationProperty`; `AnnotationAssertion(ex:a ex:x "v")`; no `Declaration` axiom | `UseOfUndeclaredAnnotationProperty` (`ex:a`) | `ex:a`: no axioms of its own (the assertion is a usage) |
| 2. + `ex:a rdfs:subPropertyOf ex:b`, `ex:b` used nowhere else | both `AnnotationProperty`; `SubAnnotationPropertyOf(ex:a ex:b)` | undeclared `ex:a`, `ex:b` | `ex:a`: `ex:a SubPropertyOf: ex:b`; `ex:b`: none |
| 3. chain `a ⊑ b ⊑ c`, only `a` used | all three `AnnotationProperty`; two `SubAnnotationPropertyOf` | undeclared, each | `a SubPropertyOf: b`, `b SubPropertyOf: c`; `c`: none |
| 4. `ex:a rdfs:subPropertyOf ex:b` alone | both `AnnotationProperty`; `SubAnnotationPropertyOf(ex:a ex:b)` | undeclared `ex:a`, `ex:b` | `ex:a SubPropertyOf: ex:b` |
| 5. `ex:a rdfs:subPropertyOf rdfs:label` (used or not) | `ex:a`, `rdfs:label` `AnnotationProperty`; `SubAnnotationPropertyOf(ex:a rdfs:label)` | undeclared `ex:a` only; never `rdfs:label` | `ex:a SubPropertyOf: rdfs:label` |

More cases:

- **4'. `ex:b` declared an annotation property:** the same as 4, with the profile flagging `ex:a` only.
- **6. `ex:b` declared an object property, `ex:a` not used:** `ex:a` becomes an object property,
  `SubObjectPropertyOf(ex:a ex:b)`: the superproperty's type decides.
- **7. As 6, but `ex:a` used in `ex:x ex:a "v"`:** `ex:a` is both an object and an annotation property, an
  `IllegalPunning` violation; `entity-annotations.rq`'s test (which reads only `rdf:type`) calls it an annotation
  property alone.
- **8, 9. On declared individuals:** `ex:x ex:a ex:y` (both `owl:NamedIndividual`) and `ex:x ex:a "v"` still give an
  annotation assertion, not a property assertion: without a declaration the OWLAPI never guesses an object or data
  property from usage.
- **Saving adds declarations:** in every case, saving the parsed ontology (here as OFN) writes
  `Declaration(AnnotationProperty(...))` for each undeclared one. So a file that went through ROBOT or the OWLAPI on
  its way to browl would have them declared already.

## Conclusions

- Discover the used annotation properties with one scan grouped by predicate, the test applied in Python against the
  types (A), never as a per-triple `FILTER` (B, 5× slower). Without imports, on the default graph: under 0.2 s for
  HPO and Uberon, 4 s for NCBITaxon, beside the entities hook's 25 s.
- With imports, don't run it on `UNION_GRAPHS`: 43–48 s on NCBITaxon. Scan the default graph and each named graph
  separately (D) and merge in Python: 5.2 s with HPO imported into NCBITaxon. The types and sub-property queries are
  small enough to keep on the merge.
- Take (2) from all named `rdfs:subPropertyOf` triples, closed in Python from the declared and used annotation
  properties: a few hundred rows, milliseconds.
- The OWLAPI agrees with (1) and (2): an untyped property in an annotation assertion, and an untyped superproperty of
  an annotation property, however deep, are annotation properties, with only an OWL 2 DL profile violation as a
  warning. A built-in superproperty raises none.
- But the OWLAPI also makes both sides of an untyped `ex:a rdfs:subPropertyOf ex:b` annotation properties when
  neither is used (case 4), which "used" leaves out; and SWRL's vocabulary passes the test though it's no annotation
  property.

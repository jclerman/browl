# P-51: finding the annotation properties an ontology uses — measurements

Measurements behind P-51 ([#243](https://github.com/jclerman/browl/issues/243)): what it costs to find, at load time,
every annotation property an ontology (with its imports) uses, declared or not, on HPO, Uberon and NCBITaxon; and how
the OWLAPI, and so browl's Manchester rendering, reads undeclared annotation properties and sub-property axioms
between them; and what the implementation costs on NCBITaxon
([Cost on NCBITaxon, before and after](#cost-on-ncbitaxon-before-and-after)).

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

## Cost on NCBITaxon, before and after

What P-51's implementation costs: the pre-caching stage, the derived database and the usage table, and the Usage tab
and API pages of `rdfs:label` (3.03 M usages, a page only after P-51) beside the largest declared property,
`oboInOwl:hasDbXref` (3.08 M). Measured 2026-12-13.

### Method

- The Mac and Docker VM above. S-4's NCBITaxon, HPO and Uberon stores, cloned (`cp -c`) into a scratch directory and
  each served as `/gen-1` by `FusekiServerPlainCmd` (read-only) from the `browl-fuseki` image, with the dev stack's
  heap (`-Xmx1g -XX:MaxDirectMemorySize=128m`), one container per store:
  `docker run -d -p 127.0.0.1:3041:3030 -v CLONE:/data -e JDK_JAVA_OPTIONS=… browl-fuseki java -cp
  /opt/fuseki/fuseki-server.jar org.apache.jena.fuseki.main.cmds.FusekiServerPlainCmd --port 3030 --loc /data /gen-1`.
- `before` is `main` at a20c361 (the branch's base), run with `PYTHONPATH` set to a worktree of it; `after` is the
  branch at 206d338. Only one bench ran at a time.
- `precache.py` builds the derived database with every hook (`pre_cache`), times each hook from the stage's progress
  reports, as research/P-47/build.py does, and on `after` the entities hook's new queries
  (`used_annotation_properties`); records `entity`'s rows, its table's and indexes' sizes and the file's; then builds
  the usage table once, as research/P-27c/bench.py does, and records its time, size and rows.
- `usage.py` runs the app in a test client, with its render workers, pre-caches through a load job, and times (10
  runs after a warm-up, 5 while the table builds) each entity's page, its Usage tab's label (`usage-count`), the tab's
  first, middle and last pages (`panel=1`), and the API's usages (`api/v1/entity/usage`, 25 subjects a page) at the
  same three places: first while the usage table builds, then once it's ready. Both properties have hash URLs, so a
  page is what the hash-IRI script fetches (`hash?path=…&fragment=…`). Then the autocomplete for six queries (N-2) and
  two class pages (N-3). App and client share one process, so the client's time is included.

```sh
poetry run python research/P-51/precache.py http://127.0.0.1:3041 ncbitaxon after --runs 2
PYTHONPATH=/path/to/main-worktree \
  poetry run python research/P-51/precache.py http://127.0.0.1:3041 ncbitaxon before --runs 2
JAVA_HOME=$(/usr/libexec/java_home -v 21) poetry run python research/P-51/usage.py http://127.0.0.1:3041 ncbitaxon after
```

### Pre-caching

Medians of 2 runs on NCBITaxon, 3 on HPO and Uberon, in seconds:

| | NCBITaxon before | NCBITaxon after | HPO before | HPO after | Uberon before | Uberon after |
| --- | --- | --- | --- | --- | --- | --- |
| Entities hook | 25.4 | 29.3 | 0.28 | 0.50 | 0.23 | 0.49 |
| of which: used annotation properties | — | 4.3 | — | 0.22 | — | 0.24 |
| Names | 68.7 | 63.7 | 0.49 | 0.47 | 0.40 | 0.39 |
| Annotation values | 143.1 | 141.1 | 1.82 | 1.77 | 2.01 | 1.99 |
| Search | 82.8 | 76.1 | 2.06 | 2.02 | 2.28 | 2.29 |
| Hierarchies | 42.4 | 41.1 | 0.46 | 0.47 | 0.48 | 0.48 |
| Owner map | 38.2 | 36.8 | 6.73 | 6.80 | 9.25 | 9.30 |
| Axiom counts (and the build's end) | 11.2 | 10.8 | 0.83 | 0.76 | 0.98 | 0.98 |
| **Whole stage** | **412.2** | **399.3** | **12.80** | **12.82** | **15.66** | **16.07** |

- **The entities hook grows by its new queries alone:** 4.3 s on NCBITaxon (the predicate scan, as measured above),
  0.2 s on HPO and Uberon.
- **The other hooks are unchanged:** NCBITaxon's runs spread by up to 12 s (393–414 s), and `after` happened to be
  the faster, so the whole stage measured 13 s less; the four rows added change no other hook's work measurably. The
  app's load job, timed by `usage.py`, pre-cached in 389.7 s before and 389.0 s after.

### Sizes

| | NCBITaxon before | NCBITaxon after | HPO before | HPO after | Uberon before | Uberon after |
| --- | --- | --- | --- | --- | --- | --- |
| `entity` rows | 3,025,063 | 3,025,067 | 33,134 | 33,135 | 27,363 | 27,363 |
| of which annotation properties | 32 | 36 | 125 | 126 | 264 | 264 |
| `entity` table | 418.0 MiB | 420.8 MiB | 4.1 MiB | 4.1 MiB | 3.5 MiB | 3.5 MiB |
| `entity` with its indexes | 680.9 MiB | 683.7 MiB | 6.5 MiB | 6.5 MiB | 5.6 MiB | 5.6 MiB |
| Derived database file | 2,645 MiB | 2,648 MiB | 75.6 MiB | 75.6 MiB | 84.1 MiB | 84.2 MiB |
| Usage table build | 243.6 s | 253.2 s | 5.4 s | 5.4 s | 7.0 s | 7.1 s |
| of which: scan / writing | 167.2 / 76.4 s | 167.2 / 86.0 s | | | | |
| Usages | 21,879,820 | 24,904,934 | 467,075 | 467,077 | 603,228 | 603,228 |
| Usage table file | 608.4 MiB | 681.1 MiB | 14.5 MiB | 14.5 MiB | 18.3 MiB | 18.3 MiB |

- **`entity` grows by 2.8 MiB on NCBITaxon,** not for its 4 rows but for the new `undeclared` column, about a byte
  on each of its 3.03 M rows; the indexes are the same size (182.5 and 80.4 MiB). No used annotation property was
  undeclared but a built-in, in any of the three: `undeclared` is empty.
- **The usage table grows by `rdfs:label`'s usages:** 3,025,114 more on NCBITaxon (`rdfs:label` 3,025,059,
  `owl:deprecated` 50, `rdfs:comment` 4, `owl:versionInfo` 1), 14% more usages, 72.6 MiB (12%) more file, and 9.6 s
  more writing, as the scan reads the same triples (a label's predicate is now an entity's usage). In the app,
  the table was ready 261.7 s after the job ended, against 241.5 s before. HPO gains `owl:incompatibleWith`'s 2
  usages; Uberon nothing.

### Usage tab and API on NCBITaxon

Milliseconds, p50 / max of 10 runs (5 while the table builds), app and client in one process:

| | `hasDbXref` before | `hasDbXref` after | `rdfs:label` after |
| --- | --- | --- | --- |
| Usages (subjects) | 3,075,835 (3,024,931) | 3,075,835 (3,024,931) | 3,025,059 (3,025,059) |
| **While the table builds** | | | |
| Page (header, Overview) | 30 / 40 | 31 / 34 | 19 / 26 |
| `usage-count` | 1.3 / 1.9 | 2 / 2 | 2 / 2 |
| Tab, page 1 ("being prepared") | 2 / 2 | 2 / 2 | 2 / 2 |
| API, page 1 (503 with `Retry-After`) | 2 / 2 | 2 / 2 | 2 / 2 |
| **Once the table is ready** | | | |
| Page (header, Overview) | 25 / 374 | 19 / 103 | 16 / 209 |
| `usage-count` | 0.8 / 1.2 | 0.8 / 0.9 | 1.6 / 2.6 |
| Tab, page 1 | 37 / 62 | 31 / 115 | 39 / 49 |
| Tab, middle page (30,759; 30,251) | 34 / 120 | 32 / 74 | 39 / 104 |
| Tab, last page (61,517; 60,502) | 28 / 111 | 26 / 28 | 19 / 103 |
| API, page 1 | 24 / 114 | 24 / 64 | 23 / 104 |
| API, middle page (60,499; 60,502) | 24 / 106 | 23 / 66 | 23 / 69 |
| API, last page (120,998; 121,003) | 19 / 111 | 18 / 104 | 19 / 92 |
| **All the ready pages above, pooled: p50 / p95 / max** | 27 / 111 / 374 (70) | 24 / 94 / 209 (140, both properties) | |
| Autocomplete, 6 queries: p50 / p95 / max | 3 / 7 / 7 | 3 / 6 / 8 | |
| Class pages (NCBITaxon_9606, NCBITaxon_2): p50 / p95 / max | 23 / 107 / 110 | 22 / 100 / 108 | |

- **`rdfs:label` pages like `hasDbXref`:** its tab and API pages, first, middle and last, take 19–39 ms at p50, as
  `hasDbXref`'s do before and after, and as P-27c measured (26 ms at p50 for `hasDbXref`'s first page). Before the
  table is ready, the label's count is read from the derived database in 2 ms, and the tab and API say the usages are
  being prepared, as for any entity too large to stream; the table took 20 s longer to be ready.
- **The maxima are one slow run in ten,** about 100 ms over the rest, spread over every kind of request before and
  after alike (the class pages, unchanged by P-51, too): a pause in the shared process, not the page. The worst,
  374 ms, was `hasDbXref`'s page on `main`; its other nine runs took 20–40 ms.
- **The autocomplete is unchanged:** NCBITaxon's built-ins have no labels, so the search index gains nothing.

### Verdict

- **N-1–N-3 still hold.** P-51 adds 4.3 s to the entities hook on NCBITaxon (1% of a 400 s stage), 2.8 MiB to
  `entity`, and 3.03 M usages, 73 MiB and about 10 s to the usage table. `rdfs:label`'s Usage tab and API pages take
  19–39 ms at p50 and at most 209 ms, inside N-3's 300 ms, as the largest declared property's do; the autocomplete,
  at 7–8 ms at most, is far inside N-2's 100 ms.
- Nothing regressed: the other hooks, the page and the autocomplete times are the same within their run-to-run
  spread.

### After the review: kinds as the OWLAPI reads them

The review of PR #272 replaced the annotation-property test with `browl.annotation_properties`, which reads each
property's declared types, characteristics, domains and ranges (`PROPERTY_FACTS`) and the sub-property triples, keeps
only the predicates that may be annotation properties as the scan streams, and asks for structural evidence
(`STRUCTURAL`) only when there are undeclared candidates. It also collects the upload's annotation-property
declarations in the imports stage's riot pass. Measured 2026-12-14, on the same Mac, the stores served as above:

- **Entities hook alone** (`pre_cache` with only it; a scratch script, not in this directory), 2 runs on NCBITaxon:
  30.4 s and 28.7 s, of which the used-annotation-property queries 4.8 s and 3.9 s, against 29.3 s and 4.3 s
  before; 3 runs on HPO: 0.5 s, the queries 0.17 s (the first run 1.3 s and 0.30 s, cold). Same rows: NCBITaxon's
  `rdfs:label`, `rdfs:comment`, `owl:deprecated` and `owl:versionInfo`, and HPO's `owl:incompatibleWith`. Neither has
  undeclared candidates, so `STRUCTURAL` doesn't run.
- **riot's import listing** of NCBITaxon's RDF/XML (24.0 M triples; `browl.imports.list_rdf_imports`), 2 runs each:
  22.4 s and 22.5 s with the declarations collected, 27.6 s and 22.1 s without (the first run cold). It finds 32.

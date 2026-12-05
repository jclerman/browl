# P-29a: gzip compression ratios — measurements

Measurements behind P-29a ([#207](https://github.com/jclerman/browl/issues/207)): how much gzip shrinks an ontology in
each syntax browl accepts, to set a gzipped upload's size limit as a fraction of `MAX_UPLOAD_BYTES`, which limits its
decompressed size. The decision is in [DESIGN.md §2.4](../../docs/DESIGN.md#24-load-pipeline) ("Gzipped files").

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), macOS's `gzip` (Apple gzip 457), single-threaded, at levels 1, 6 (gzip's
  default) and 9; ROBOT 1.9.x, Java 21.
- Ontologies:
  - Uberon 2026-11-05 and NCBITaxon 2026-11-09: P-8's RDF/XML and Turtle files (`research/P-8/data`), and OFN converted
    from the RDF/XML by ROBOT.
  - HPO 2026-09-01, downloaded from `http://purl.obolibrary.org/obo/hp.owl` on 2026-12-04.
  - RadLex, from the RadLex repository's `RadLex.owl` (commit 6c64a06, 2026-11-28).
- Each converted by ROBOT to RDF/XML (`.owl`), Turtle (`.ttl`) and OWL Functional Syntax (`.ofn`), so each syntax is
  as ROBOT and the OWLAPI write it; then gzipped at each level (`ratios.sh`). Results:
  `data/results.tsv` (gitignored, like the ontologies).

Run it from the repo root, with robot.jar at `.cache/robot.jar`:

```sh
research/P-29a/ratios.sh <name> <source ontology> [robot heap]
```

## Results

Ratio: the file's size over its gzipped size. In brackets: the gzipped size and the time to compress.

| Ontology | Syntax | File | Level 1 | Level 6 (default) | Level 9 |
| --- | --- | --- | --- | --- | --- |
| Uberon | RDF/XML | 96.4 MB | 11.0× (8.7 MB, 0.2 s) | 16.3× (5.9 MB, 0.5 s) | 17.2× (5.6 MB, 0.9 s) |
| Uberon | Turtle | 70.7 MB | 9.4× (7.5 MB, 0.2 s) | 13.0× (5.4 MB, 0.4 s) | 13.7× (5.2 MB, 0.8 s) |
| Uberon | OFN | 42.9 MB | 6.6× (6.5 MB, 0.1 s) | 8.3× (5.1 MB, 0.3 s) | 8.6× (5.0 MB, 0.6 s) |
| HPO | RDF/XML | 76.9 MB | 10.4× (7.4 MB, 0.2 s) | 14.7× (5.2 MB, 0.4 s) | 15.3× (5.0 MB, 0.7 s) |
| HPO | Turtle | 60.0 MB | 9.0× (6.6 MB, 0.2 s) | 12.1× (5.0 MB, 0.4 s) | 12.6× (4.8 MB, 0.7 s) |
| HPO | OFN | 36.9 MB | 6.2× (6.0 MB, 0.1 s) | 7.6× (4.8 MB, 0.3 s) | 7.9× (4.7 MB, 0.5 s) |
| RadLex | RDF/XML | 53.1 MB | 14.4× (3.7 MB, 0.1 s) | 19.5× (2.7 MB, 0.2 s) | 21.0× (2.5 MB, 0.4 s) |
| RadLex | Turtle | 38.4 MB | 11.6× (3.3 MB, 0.1 s) | 14.8× (2.6 MB, 0.2 s) | 16.2× (2.4 MB, 0.5 s) |
| RadLex | OFN | 31.1 MB | 7.6× (4.1 MB, 0.1 s) | 9.4× (3.3 MB, 0.2 s) | 9.8× (3.2 MB, 0.5 s) |
| NCBITaxon | RDF/XML | 2.14 GB | 21.6× (99.3 MB, 3.1 s) | 28.3× (75.7 MB, 6.7 s) | 30.4× (70.6 MB, 11.2 s) |
| NCBITaxon | Turtle | 1.56 GB | 16.3× (95.5 MB, 2.6 s) | 21.3× (72.9 MB, 5.7 s) | 23.0× (67.7 MB, 17.5 s) |
| NCBITaxon | OFN | 1.75 GB | 11.7× (149.7 MB, 3.3 s) | 13.8× (126.8 MB, 8.0 s) | 14.4× (121.2 MB, 23.0 s) |

- **The lowest ratio is 6.2×** (HPO's OFN at level 1); at gzip's default level, 7.6×. So 5× (`GZIP_LIMIT_DIVISOR`)
  stays below every file measured, with room for an ontology that compresses less: a gzipped upload within the
  decompressed limit (`MAX_UPLOAD_BYTES`) is never refused for its compressed size.
- **The gzipped size depends little on the syntax:** at the default level, within each ontology, the three syntaxes
  gzip to within 1.3× of each other (NCBITaxon's OFN, 1.7×), while the uncompressed files differ by up to 2.3×. OFN, the
  most compact syntax, compresses least, as it has the least repetition left: the verbose syntaxes' extra bytes are
  mostly what gzip removes.
- **Larger ontologies compress better:** NCBITaxon, mostly one regular kind of axiom over millions of classes, reaches
  14–30×.
- **Compressing is fast:** 190–320 MB/s at the default level, single-threaded, far above the 50–100 MB/s the plan
  assumed, so 7 s for NCBITaxon's 2 GB. Level 9 gains 3–8% for 1.5–3× the time. This bears on P-29b
  ([#208](https://github.com/jclerman/browl/issues/208)), which compresses load files as they're written.

## Checks by hand

Whether each tool reads gzip as browl stores it (`.ttl.gz`, `.rdf.gz`, `.ofn.gz`), on a small ontology importing
another:

- Jena's `riot` (with `--syntax`) and `tdb2.tdbloader` (into the default graph and a named graph) read `.ttl.gz` and
  `.rdf.gz` by their suffix.
- ROBOT reads a gzipped `--input`, RDF/XML or OFN, and a gzipped import its catalog maps (`merge` held the import's
  classes).
- The OWLAPI's `FileDocumentSource` doesn't decompress: an `.ofn.gz` failed to parse (`Encountered "\u001f�…"`).
  `browl.ofn` uses `GZipFileDocumentSource` for a `.gz` file, with the file's IRI as the document IRI, as
  `FileDocumentSource` gives it.

# Benchmarks

What browl needs to host an ontology, and how fast it serves it, for two ontologies: RadLex, of moderate size, and
NCBITaxon, among the largest in common use. For what a deployment needs, see the
[operator's guide](manual/operator.md#requirements).

## Results

| Measure | RadLex 4.5-dev | NCBITaxon |
| --- | --- | --- |
| Classes | 47,948 | 3,025,030 |
| Triples | 665,711 | 24,029,133 |
| File | 52 MB, RDF/XML | 1.6 GB, Turtle |
| Load, upload to serving | 19 s | 8 min 20 s |
| … reading (and fetching imports) | 1.5 s | 25 s |
| … building the triple store | 4.3 s | 78 s |
| … pre-caching: names, hierarchy counts, search index | 13 s | 6 min 29 s |
| Usage tabs' table, built after serving starts | 4 s | 3 min 49 s |
| Memory, idle after the load | 1.1 GiB: app 460 MiB, Fuseki 620 MiB, sandbox 6 MiB | 2.3 GiB: app 860 MiB, Fuseki 1.49 GiB, sandbox 6 MiB |
| Memory, after the queries below | 1.1 GiB: app 500 MiB, Fuseki 630 MiB, sandbox 6 MiB | 4.0 GiB: app 1.01 GiB, Fuseki 2.94 GiB, sandbox 6 MiB |
| Disk: triple store, derived data, Usage table | 103 MB, 128 MB, 11 MB | 3.7 GB, 2.8 GB, 0.6 GB |
| Autocomplete, 421 queries: p50 / p95 / max | 13 / 17 / 24 ms | 9 / 34 / 76 ms |
| Advanced search, 121 queries: p50 / p95 / max | 15 / 18 / 32 ms | 42 / 83 / 101 ms |
| Entity page, 400 classes: p50 / p95 / max | 11 / 20 / 75 ms | 17 / 41 / 554 ms |

NCBITaxon has 36 times RadLex's triples and 63 times its classes; hosting it takes 3.6 times the memory, and its
autocomplete and entity pages are about as fast at the median. These are the first queries after each load, so they
include reading the derived database from disk: NCBITaxon's 2.8 GB of it is mostly uncached at first, which slows
Advanced search most. Run again on the same queries, once cached, NCBITaxon's medians were 6 ms for autocomplete,
11 ms for Advanced search and 12 ms for entity pages. Fuseki's memory includes pages of its memory-mapped store, which
grow as queries read more of it: the slowest entity pages are those whose data it reads from disk.

## How they were measured

- **When and what:** 13 December 2026, browl with #268 (a Java runtime trimmed by `jlink`, and graph components in
  NumPy) on top of #269, default settings (three render workers, `FUSEKI_HEAP` 1g), no reasoner. RadLex is the
  RadLex repository's `RadLex.owl` at commit 6fcfc32 (2026-12-10). NCBITaxon's reading and store-building times are
  from its load of 11 December, as only its pre-caching ran again; nothing changed since affects them.
- **Host:** a MacBook Pro (Apple M3 Pro), with Docker Desktop 29.9's VM given 12 CPUs and 7.65 GiB of memory, running
  the Docker Compose stack.
- **Loads:** the stage times are the load job's own, as the admin Status page shows them. The Usage table's time runs
  from the end of pre-caching to its file's last write.
- **Memory:** `docker stats --no-stream`, once the load and the Usage table's build had finished, then again
  after the queries. The app keeps memory its last pre-caching used, so RadLex's was measured after restarting the
  app, which a previous NCBITaxon load would otherwise have inflated; NCBITaxon's includes its own pre-caching.
- **Queries:** `scripts/benchmark_queries.py`, the first run after the load: one client, in sequence, over HTTP to
  the app's port, a new connection each, timing each whole response. The queries and pages come from a fixed seed:
  - **Autocomplete:** the suggestions fragment (`/_browl/search?suggest=1&q=…`) for every two-letter string over
    `aeiorstnlcd` (121) and 300 random three-letter strings.
  - **Advanced search:** the results page (`/_browl/search?q=…`) for the 121 two-letter strings.
  - **Entity pages:** 400 class pages, chosen at random from those linked from the first three pages of Advanced search
    results for 20 single letters. browl has no page cache yet, so each view renders afresh.
  - The script's searches now have `sub_property_values=true`, without which they'd no longer include sub-properties'
    values, as these did (P-84).

## Earlier measurements

From the research behind the design ([`DESIGN.md`](DESIGN.md)), on other hosts and earlier versions:

- Uberon (1.17 million triples) loaded in 7 s ([S-4](../research/S-4/README.md)), before most of today's pre-caching.
- ELK classified Uberon in 13 s within 1 GiB of heap, and NCBITaxon in about 6.5 minutes, needing 16 GiB
  ([S-2](../research/S-2/README.md)). HermiT couldn't classify Uberon in 16 GiB.
- Fuseki serves NCBITaxon with about 500 MiB of heap ([S-6](../research/S-6/README.md)).

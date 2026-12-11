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
| Load, upload to serving | 20 s | 9 min 11 s |
| … reading (and fetching imports) | 1.6 s | 25 s |
| … building the triple store | 5.2 s | 78 s |
| … pre-caching: names, hierarchy counts, search index | 12 s | 7 min 21 s |
| Usage tabs' table, built after serving starts | Seconds | About 4 min |
| Memory, idle after the load | 1.6 GiB: app 850 MiB, Fuseki 710 MiB, sandbox 43 MiB | 2.8 GiB: app 1.45 GiB, Fuseki 1.36 GiB, sandbox 14 MiB |
| Memory, after the queries below | 1.6 GiB: app 890 MiB, Fuseki 730 MiB, sandbox 43 MiB | 4.4 GiB: app 1.6 GiB, Fuseki 2.8 GiB, sandbox 14 MiB |
| CPU, idle | Under 1% | Under 1% |
| Disk: triple store, derived data, Usage table | Not measured | 3.7 GB, 2.8 GB, 0.6 GB |
| Autocomplete, 421 queries: p50 / p95 / max | 15 / 17 / 41 ms | 7 / 17 / 45 ms |
| Advanced search, 121 queries: p50 / p95 / max | 16 / 20 / 21 ms | 16 / 28 / 42 ms |
| Entity page, 400 classes: p50 / p95 / max | 13 / 24 / 82 ms | 17 / 49 / 492 ms |

NCBITaxon has 36 times RadLex's triples and 63 times its classes; hosting it takes 2.7 times the memory, and search is
as fast. Fuseki's memory includes pages of its memory-mapped store, which grow as queries read more of it: the slowest
entity pages are those whose data it reads from disk.

## How they were measured

- **When and what:** 10–11 December 2026, browl 0.1.0 (with the render-worker pool of #233), default settings (three
  render workers, `FUSEKI_HEAP` 1g), no reasoner.
- **Host:** a MacBook Pro (Apple M3 Pro), with Docker Desktop 29.9's VM given 12 CPUs and 7.65 GiB of memory, running
  the Docker Compose stack.
- **Loads:** the stage times are the load job's own, as the admin Status page shows them.
- **Memory and CPU:** `docker stats --no-stream`, once the load and the Usage table's build had finished, then again
  after the queries.
- **Queries:** one client, in sequence, over HTTP to the app's port, timing each whole response:
  - **Autocomplete:** the suggestions fragment (`/_browl/search?suggest=1&q=…`) for every two-letter string over
    `aeiorstnlcd` (121) and 300 random three-letter strings.
  - **Advanced search:** the results page (`/_browl/search?q=…`) for the 121 two-letter strings.
  - **Entity pages:** 400 class pages, chosen at random from those linked from the first three pages of Advanced search
    results for 20 single letters. browl has no page cache yet, so each view renders afresh.

## Earlier measurements

From the research behind the design ([`DESIGN.md`](DESIGN.md)), on other hosts and earlier versions:

- Uberon (1.17 million triples) loaded in 7 s ([S-4](../research/S-4/README.md)), before most of today's pre-caching.
- ELK classified Uberon in 13 s within 1 GiB of heap, and NCBITaxon in about 6.5 minutes, needing 16 GiB
  ([S-2](../research/S-2/README.md)). HermiT couldn't classify Uberon in 16 GiB.
- Fuseki serves NCBITaxon with about 500 MiB of heap ([S-6](../research/S-6/README.md)).

# Benchmarks

What browl needs to host an ontology, and how fast it serves it, for three ontologies: RadLex and Uberon, of moderate
size, and NCBITaxon, among the largest in common use. Each container was limited to 2 CPU cores. For what a deployment
needs, see the [operator's guide](manual/operator.md#requirements).

## Results

A range covers the lowest and highest of the runs: four each for RadLex and Uberon, two for NCBITaxon.

| Measure | RadLex 4.5-dev | Uberon 2026-11-05 | NCBITaxon |
| --- | --- | --- | --- |
| Classes | 47,948 | 26,739 | 3,025,030 |
| Triples | 665,711 | 1,167,135 | 24,029,133 |
| File | 52 MB, RDF/XML | 96 MB, RDF/XML | 1.6 GB, Turtle |
| Load, upload to serving | 21–28 s | 26–29 s | 9 min 3 s – 9 min 41 s |
| … reading (and fetching imports) | 1.7–1.8 s | 2.1 s | 23–24 s |
| … building the triple store | 5.9–6.8 s | 6.7–8.0 s | 91–95 s |
| … pre-caching: names, hierarchy counts, search index | 13–19 s | 17–18 s | 7 min 1 s – 7 min 35 s |
| Usage tabs' table, built after serving starts | 5–6 s | 7 s | 4 min 16 s – 4 min 32 s |
| Memory, idle after the load | 1.4–1.7 GiB | 1.6–1.7 GiB | 1.9–3.4 GiB |
| Memory, after the queries below | 1.4–1.7 GiB | 1.6–1.8 GiB | 3.5–4.4 GiB |
| … app | 0.9–1.0 GiB | 1.0 GiB | 1.2–2.4 GiB |
| … Fuseki | 0.5–0.6 GiB | 0.6–0.7 GiB | 1.9–2.3 GiB |
| Disk: triple store, derived data, Usage table | 103, 134, 14 MiB | 178, 91, 19 MiB | 3.7, 3.1, 0.7 GiB |
| Autocomplete, 421 queries: p50 | 16–17 ms | 29–30 ms | 9–10 ms |
| … p95 / max | 17–19 / 22–39 ms | 31–32 / 36–44 ms | 25–35 / 62–92 ms |
| Advanced search, 121 queries: p50 | 19–21 ms | 34–35 ms | 24–37 ms |
| … p95 / max | 22–27 / 38–50 ms | 42 / 55–56 ms | 37–86 / 61–122 ms |
| Entity page, 400 pages: p50 | 14–16 ms | 16–17 ms | 20–21 ms |
| … p95 / max | 23–29 / 85–178 ms | 29–32 / 92–121 ms | 42–52 / 705–1,259 ms |

NCBITaxon has 36 times RadLex's triples and 63 times its classes; hosting it takes about 2.6 times the memory, and the
median entity page about 5 ms longer. These are the first queries after each load, so they include reading the derived
database from disk: NCBITaxon's 3.1 GiB of it is mostly uncached at first. Run again on the same queries, NCBITaxon's
medians were 6–7 ms for autocomplete and 11–13 ms for Advanced search; RadLex's and Uberon's hardly changed. An entity
page viewed again took 1–2 ms at the median on all three, as it comes from browl's page cache. Fuseki's memory includes
pages of its memory-mapped store, which grow as queries read more of it.

## CPU use

Average cores used, of the 2 each container may use, and in brackets the share of the scheduler's periods in which the
container reached that limit and had to wait. From one run of each ontology.

| | RadLex: app | Fuseki | Uberon: app | Fuseki | NCBITaxon: app | Fuseki |
| --- | --- | --- | --- | --- | --- | --- |
| Reading | 1.9 (65%) | 0 | 1.9 (78%) | 0 | 1.7 (5%) | 0 |
| Building the triple store | 1.7 (52%) | 0.2 (25%) | 1.7 (53%) | 0.2 (17%) | 1.8 (60%) | 0.1 (1%) |
| Pre-caching | 0.9 (0%) | 0.7 (25%) | 0.9 (0%) | 0.8 (18%) | 0.9 (3%) | 0.5 (3%) |
| Usage tabs' table | 1.0 (0%) | 0.4 (3%) | 1.0 (0%) | 0.4 (0%) | 1.1 (7%) | 0.4 (1%) |
| Autocomplete | 0.9 (0%) | 0 | 0.9 (0%) | 0 | 0.5 (0%) | 0 |
| Advanced search | 0.9 (0%) | 0 | 1.0 (0%) | 0 | 0.6 (0%) | 0 |
| Entity pages, first view | 0.8 (0%) | 1.5 (21%) | 0.8 (0%) | 1.4 (18%) | 0.5 (0%) | 0.8 (0%) |

So more cores would probably speed up building the triple store, but that's 16% of NCBITaxon's load. Pre-caching, 78%
of it, seldom reached the limit. The sandbox was idle, as no reasoner ran. The queries came one at a time; several
visitors at once would use more.

## How they were measured

[`scripts/benchmark_tools`](../scripts/benchmark_tools/run.py) does the loads, queries and measurements below, on a stack
of its own, and prints the results. To repeat them, stop any other stack, then:

```sh
poetry run python -m scripts.benchmark_tools.run RadLex.owl --runs 3
```

The figures above come from the scripts it was made from, which measured the same way.

- **When and what:** 27 December 2026, browl's code as of f20abc86, default settings (three render workers,
  `FUSEKI_HEAP` 1g, the page cache on) but for sign-in, which was off, and no reasoner. Uberon is its release of
  2026-11-05. None of the files has imports.
- **Host:** a MacBook Pro (Apple M3 Pro), with Docker Desktop 29.9's VM given 12 CPUs and 7.65 GiB of memory, running
  only this stack, with the packaged compose file and `cpus: 2` on each of the app, Fuseki and the sandbox. The limit
  caps CPU time; the cores are still an M3 Pro's, so a server with slower ones will take longer.
- **Runs:** each on new containers and empty volumes, one after another.
- **Loads:** the stage times are the load job's own, as the admin Status page shows them. The Usage table's time runs
  from the end of pre-caching to its file's last write.
- **Memory:** `docker stats --no-stream`, the three containers together, once the load and the Usage table's build had
  finished, then again after the queries, those run again included. The app wasn't restarted first, so its figure
  includes memory that it kept from pre-caching, which varies from run to run.
- **CPU:** each container's cgroup counters (`cpu.stat`), read four times a second from a container apart.
- **Queries:** `benchmark_queries.py`, the first run after the load: one client, in sequence, over HTTP to
  the app's port, a new connection each, timing each whole response. The queries and pages come from a fixed seed:
  - **Autocomplete:** the suggestions fragment (`/_browl/search?suggest=1&q=…`) for every two-letter string over
    `aeiorstnlcd` (121) and 300 random three-letter strings.
  - **Advanced search:** the results page (`/_browl/search?q=…`) for the 121 two-letter strings.
  - **Entity pages:** 400 pages, chosen at random from those linked from the first three pages of Advanced search
    results for 20 single letters. None had been viewed before, so none came from the page cache.

## Earlier measurements

From the research behind the design ([`DESIGN.md`](DESIGN.md)), on other hosts and earlier versions:

- On 13 December 2026, with no CPU limit (12 cores), NCBITaxon loaded in 8 min 20 s and RadLex in 19 s, and the median
  entity page took 17 ms and 11 ms.
- Uberon (1.17 million triples) loaded in 7 s ([S-4](../research/S-4/README.md)), before most of today's pre-caching.
- ELK classified Uberon in 13 s within 1 GiB of heap, and NCBITaxon in about 6.5 minutes, needing 16 GiB
  ([S-2](../research/S-2/README.md)). HermiT couldn't classify Uberon in 16 GiB.
- Fuseki serves NCBITaxon with about 500 MiB of heap ([S-6](../research/S-6/README.md)).

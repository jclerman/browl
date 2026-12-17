# P-21: page cache — measurements

Measurements behind P-21 ([#40](https://github.com/jclerman/browl/issues/40)), the page cache of
[DESIGN.md §2.10](../../docs/DESIGN.md#210-page-cache) (O-10, N-3): how many entity pages browl serves per second from 1
to 16 concurrent clients, and the inputs that set the LRU's size: what a miss costs, what a hit would cost, how often a
cache of a given size would hit under a baseline model of what visitors ask for, and how much memory each cached page
takes. Phase 1 measures main, which has no page cache, as the baseline; phase 2 reruns the same scripts against the
branch's images (`p-21-page-cache`) with `PAGE_CACHE_SIZE` set to 0, 100, 1,000 and 10,000, and measures what a hit
costs, the hit rate the cache sees, where the CPU goes and what the cache's entries take in memory. The
[Recommendation](#recommendation) is at the end.

## Environment

- Host: Apple M3 Pro, 12 CPUs, 36 GB, macOS 15.8.2. Docker Desktop (engine 29.9.3), its VM given 12 CPUs and 7.65 GiB.
- Stack: Compose project `browl-p21` (`browl-p21.sh`), app on port 8002, sign-in off (`browl-p21.env`), the repo's
  compose file. Phase 1's images are built from a clean export of main at 5c2905b (`git archive main`), version
  0.2.1.post12.dev0+g5c2905b (scripts/version.sh, run in a clone of main), so edits in the checkout couldn't leak in.
- browl's defaults otherwise: one uvicorn process, `RENDER_WORKERS` 3 (each a process with its own JVM, rendering one
  request at a time, so at most 3 pages render at once), Fuseki's 1 GiB heap.
- Ontology: Uberon (`research/S-1/data/downloads/uberon.owl`, 1,167,135 triples), loaded through the admin upload with
  no reasoner (`load.sh`, as S-5b's `browl-s5-load.sh`); measured after the usage table's background build had finished,
  so every Usage tab is served from it. `data/load-uberon-main.json` has the job's stage times.
- Measured 2026-12-16, 21:27–21:56 Pacific.
- Phase 2: the same project and volumes, images rebuilt from the branch's checkout at d1fb710 (`BROWL_SRC` unset),
  version 0.2.1.post14.dev0+gd1fb710. The new image's build keys rebuilt the derived database once (17 s); Uberon and its
  usage table were kept, so nothing was reloaded. The app was recreated (`--force-recreate`) for each run, so each
  starts with an empty cache and a fresh process. Measured 2026-12-16, 22:05–23:56 Pacific; the host's load average
  (`sysctl vm.loadavg`, before and after each run: `data/load-branch.hostload.tsv`) was 4.5–9.4, mostly 5–7.

## Workload: the baseline user-behavior model

What visitors ask for can't be known ahead, so the measurements assume a simple, commonly used model (`workload.py`):

- **Pages.** Every request is for one entity's page: 80% its Overview (the entity's URL), 20% its Usage tab's first page
  (`?tab=usage`). Overview is what every link, search result and tree item lands on; the Usage tab takes a click, so it
  gets a minority share (a judgment, not a measurement). Only the HTML document is fetched: not static files (which have
  content-versioned URLs and long cache lifetimes, #192), nor the follow-up request a browser makes for the Usage tab's
  count label (`_browl/usage-count`), nor, for a hash IRI, the hash page's shell, which is the same for every entity
  sharing the path; a hash entity's pages are its hash route's (`_browl/hash?path=…&fragment=…`).
- **Popularity.** Zipf: the entity of rank r is asked for with probability proportional to 1 / r^α, with α = 0.8, and
  0.6 and 1.0 as sensitivity. Studies of web proxy and server traces find Zipf-like popularity with α between 0.64 and
  0.83 (Breslau, Cao, Fan, Phillips and Shenker, "Web Caching and Zipf-like Distributions: Evidence and Implications",
  IEEE INFOCOM 1999); 1.0 is the classic Zipf law, a more concentrated audience than those traces.
- **Entities.** All 27,362 of Uberon's entities with pages: 26,739 classes (1,390 deprecated), 292 object properties,
  264 annotation properties, 67 named individuals (`entities.py`, from the derived database and the usage table:
  `data/uberon-entities.tsv`).
- **Ranks**, two variants: (a) `random`, a seeded random permutation, so popularity says nothing about cost; (b) `usage`,
  ranked by usage count, most-used first, so the popular pages are also the costly ones, which raises what each hit
  saves. Uberon's most-used entities are annotation properties (`oboInOwl:hasDbXref`, 121,833 usages; `hasExactSynonym`,
  `inSubset`), whose Usage tabs are the largest pages.
- **Clients** draw independently, each from its own seeded generator (the independent reference model): no sessions,
  no think time, each client sends its next request as soon as the last is answered.

## Method

- `loadgen.py` runs in a container of the app's image on the stack's network (`run.sh`), as S-5a's `pageload.py` did,
  so requests don't cross Docker Desktop's port forwarding. It sends the `Host` header of `BASE_URL`.
- **Miss cost** (`loadgen.py sweep`): one client, each page once, Overview and then Usage, for the 500 most-used
  entities and 1,000 others drawn uniformly at random (seeded): `data/sweep-main.jsonl`. The stack was warmed first with
  30 s of load. With no cache, each request is a miss. Then 200 requests each for a not-found page (a URL with no
  entity, which browl answers from its template with no entity data) and the health check, browl's cheapest pages.
- **Sizes**: each sweep response's bytes, and `sys.getsizeof` of it as a Python `str` and as `bytes`; the overhead of an
  LRU entry (an `OrderedDict` entry with a key like §2.10's `(generation, page, tab, panel only)`) measured with
  `tracemalloc` (`summarize.py`).
- **Throughput** (`loadgen.py load`): for 1, 2, 4, 8 and 16 clients, 30 s of warm-up and then 60 s measured, α = 0.8,
  both rank variants: `data/load-main.jsonl`. Pages per second counts the 2xx responses finished within the 60 s.
  `run.sh` samples `docker stats` every ~2 s (`data/load-main.stats.tsv`). To check the generator isn't the
  bottleneck it records its own CPU time, and the same generator is run against two cheap fixed URLs (health check,
  not-found page) at 1 and 16 clients.
- **Hit rate** (`simulate.py`): an LRU of each size over one seeded stream per (N, α) of 2 M requests after 0.5 M of
  warm-up, the cache key being the (entity, page) pair, as §2.10 keys each tab apart; for N = Uberon's 27,362 and
  N = 3 M (NCBITaxon's scale, N-1). Che's approximation is given beside each rate as a check. Hit rates are the same
  for both rank variants; the time saved per request is not: each hit saves its page's miss cost less the hit cost. Under
  `usage` ranking the miss cost of ranks 1–500 is the sweep's for that entity, below that the mean of the sampled pages
  in the band of ranks (501–1,000, 1,001–2,500, 2,501–5,000, 5,001–10,000, the rest); under `random`, the population
  mean for the page kind. The hit cost is not measured yet: it is taken as the not-found page's median, **provisional**
  until phase 2 measures hits. N = 3 M has no measured costs, so only hit rates.

Phase 2 adds, with the same workload:

- **Hit cost.** With `PAGE_CACHE_SIZE` 10,000 (more than the sweep's 3,000 pages), after 30 s of load and then
  `DELETE api/v1/caches`: the sweep twice in a row on the same stack (`data/sweep-branch.jsonl`, labels `branch-pass1`,
  all misses, and `branch-pass2`, all hits, as the cache's own counts confirm: 3,000 misses, then 3,000 hits). Then
  `load --fixed` on one entity's Overview and Usage tab (UBERON_0002107, liver) at 1 and 16 clients, cached (size
  10,000) and uncached (size 0), with the health check beside them (label `branch-fixed`).
- **Throughput with the cache** (`phase2.sh`): usage ranking at sizes 0, 100, 1,000 and 10,000, random ranking at 0 and
  1,000; α = 0.8; 1, 2, 4, 8 and 16 clients, 10 s of warm-up and 60 s measured per point; two repeats (labels
  `branch-r1`, `branch-r2`), the sizes interleaved, in a different order in each repeat (r1: usage 0, 1,000, 100,
  10,000, random 1,000, 0; r2: random 0, usage 10,000, 0, random 1,000, usage 100, 1,000). Each run recreates the app,
  then empties the caches (`--clear-cache`) and fills the page cache to steady state from 8 clients (`--prewarm-clients
  8`): until it holds `maxsize` pages, then as many requests again (Che's characteristic time: the fill took 150, 1,230
  and 19,140 requests at 100, 1,000 and 10,000 entries, against Che's 105, 1,223 and 18,875); with no cache, 30 s of
  load from 8 clients instead. As `DELETE` empties the cache as well as zeroing its counts, the hit rate is read from
  the route instead (`--cache-stats`): its hits and misses just before and just after each measured window, when no
  request is in flight; the difference is the window's (plus the last requests' drain). The repeats use the same
  seeded request streams, so their spread is the system's noise, not the workload's sampling.
- **CPU split** (`cpu.sh`, label `branch-cpu`): sizes 0, 1,000 and 10,000, usage ranking, 16 clients, warmed as above;
  `procs.py` reads each process's CPU time from `/proc` over 40 s inside the measured window
  (`data/load-branch.procs.jsonl`), and `threads.sh` each uvicorn thread's over 30 s (`data/threads.txt`; the
  threads' samples at 0 and 1,000 come from a separate run of the same kind, `data/warmup-branch.jsonl`).
- **Memory**: uvicorn's RSS (`/proc/<pid>/status`) after each run, when the cache is full (`data/load-branch.procs.jsonl`),
  against the same after runs with no cache; and `docker stats`' memory for the app container.

## Results (phase 1: main, no cache)

### Miss cost

Every one of the sweep's 3,000 pages returned 200. One client, each page once (`data/sweep-main.jsonl`):

| entities | page | n | mean ms | p50 ms | p95 ms | max ms | Spearman ρ with usage count |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1,000 sampled uniformly | Overview | 1,000 | 12.5 | 11.8 | 17.3 | 41.3 | 0.24 |
| 1,000 sampled uniformly | Usage | 1,000 | 8.2 | 7.8 | 16.9 | 45.1 | 0.90 |
| 500 most used | Overview | 500 | 17.4 | 15.3 | 30.6 | 201.9 | −0.06 |
| 500 most used | Usage | 500 | 31.1 | 29.8 | 47.3 | 77.5 | 0.11 |

- browl's cheapest pages, 200 requests each: the not-found page 1.85 ms p50 (2.02 p95), the health check 0.78 ms.
- A Usage tab's cost tracks its entity's usage count closely (ρ 0.90 over the sample); an Overview's barely. Among the
  500 most used the order no longer matters much: their Usage tabs all show the first 50 of many references.
- The slowest pages are Overviews of heavily referenced imported classes: GO_0065007 (biological regulation, 202 ms),
  NCBITaxon_9606 (110 ms).
- Under the model with no cache, the mean miss cost per request (each page's sweep cost weighted by its probability) is
  11.8 ms under `random` ranking and 14.1, 16.0 and 18.4 ms under `usage` ranking at α = 0.6, 0.8 and 1.0. Every page
  is far inside N-3's 300 ms when served alone.

### Sizes and memory per cached page

| entities | page | mean KiB | p95 KiB | max KiB | mean as `str` KiB | p95 as `str` KiB |
| --- | --- | --- | --- | --- | --- | --- |
| sampled | Overview | 27.3 | 40.2 | 65.9 | 54.5 | 80.4 |
| sampled | Usage | 24.7 | 38.6 | 60.9 | 49.4 | 77.1 |
| 500 most used | Overview | 30.6 | 61.4 | 131.9 | 61.1 | 122.9 |
| 500 most used | Usage | 55.8 | 88.9 | 150.3 | 111.6 | 177.7 |

Every page holds a character outside Latin-1: the `<title>` wraps the entity's name and the ontology's in Unicode
isolates (U+2068 FIRST STRONG ISOLATE, U+2069 POP DIRECTIONAL ISOLATE). So CPython stores each page as a `str` at 2
bytes per character, twice its UTF-8 size. An LRU entry's key and `OrderedDict` entry add about 226 bytes (tracemalloc,
10,000 entries). Memory for a full cache, mean-sized pages mixed 80% Overview and 20% Usage (each page at its kind's p95
in parentheses):

| pages like | stored as | 100 entries MiB | 1,000 entries MiB | 10,000 entries MiB |
| --- | --- | --- | --- | --- |
| sampled | `str` | 5.2 (7.8) | 52 (78) | 525 (781) |
| sampled | UTF-8 `bytes` | 2.6 (3.9) | 26 (39) | 264 (392) |
| 500 most used | `str` | 7.0 (13.1) | 70 (131) | 698 (1,309) |
| 500 most used | UTF-8 `bytes` | 3.5 (6.6) | 35 (66) | 350 (656) |

An LRU holds the popular pages, so under `usage` ranking its contents look like the "500 most used" rows. Storing the
encoded bytes halves the memory, and is what the response sends anyway.

### Throughput

α = 0.8, 30 s warm-up, 60 s measured per point (`data/load-main.jsonl`). CPU is `docker stats`'s mean over the point,
in % of one core. No errors at any point.

| ranking | clients | pages/s | p50 ms | p95 ms | p99 ms | app CPU % | Fuseki CPU % | generator CPU % |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| usage | 1 | 62.3 | 12.6 | 35.2 | 65.7 | 85 | 90 | 4 |
| usage | 2 | 66.8 | 23.9 | 65.5 | 113.2 | 130 | 120 | 6 |
| usage | 4 | 51.4 | 71.3 | 137.5 | 200.5 | 151 | 109 | 6 |
| usage | 8 | 70.3 | 100.1 | 221.3 | 318.6 | 166 | 136 | 5 |
| usage | 16 | 61.9 | 246.9 | 405.4 | 500.4 | 158 | 130 | 6 |
| usage (repeat) | 1 | 64.2 | 12.4 | 33.8 | 57.1 | 85 | 86 | 4 |
| usage (repeat) | 2 | 86.6 | 18.5 | 50.5 | 87.7 | 129 | 122 | 5 |
| usage (repeat) | 4 | 93.6 | 38.4 | 78.3 | 114.2 | 157 | 153 | 5 |
| usage (repeat) | 8 | 82.9 | 91.0 | 157.9 | 214.4 | 171 | 147 | 4 |
| usage (repeat) | 16 | 77.2 | 201.6 | 299.4 | 366.9 | 172 | 139 | 4 |
| random | 1 | 51.2 | 18.4 | 33.3 | 49.7 | 89 | 78 | 4 |
| random | 2 | 116.5 | 16.8 | 26.4 | 37.9 | 128 | 108 | 5 |
| random | 4 | 114.0 | 35.0 | 50.1 | 62.3 | 148 | 119 | 5 |
| random | 8 | 95.4 | 83.6 | 116.5 | 141.9 | 168 | 124 | 4 |
| random | 16 | 84.2 | 187.5 | 262.7 | 332.4 | 167 | 114 | 4 |

Cheap fixed URLs, same generator (10 s warm-up, 30 s measured):

| URL | clients | requests/s | p50 ms | p95 ms | app CPU % | generator CPU % |
| --- | --- | --- | --- | --- | --- | --- |
| health check | 1 | 1,478 | 0.7 | 0.8 | 72 | 39 |
| health check | 16 | 2,190 | 6.9 | 8.2 | 96 | 55 |
| not-found page | 1 | 533 | 1.8 | 2.1 | 89 | 15 |
| not-found page | 16 | 590 | 26.4 | 38.6 | 100 | 18 |

- **browl saturates at about 2 clients**: 65–115 pages/s, and more clients only queue (p50 grows about linearly with
  clients, throughput flat or falling slightly). At 16 clients p95 is 260–400 ms, over N-3's 300 ms under `usage`.
- **The bottleneck is the app's one uvicorn process**, not the render workers or Fuseki. Sampled per process during the
  8-client `usage` point: uvicorn 127% of a core (its event loop plus threads, bound by the GIL), each of the 3 render
  workers about 13%. Fuseki uses 1–1.5 cores of 12. So `RENDER_WORKERS` isn't what limits misses here; the Python work
  per page in the main process (queries' results, Jinja) is.
- **The generator isn't the bottleneck**: it uses 4–6% of a core at page load, and the same generator drives 2,190
  requests/s at the health check.
- **The not-found page tops out at about 590/s**: a page rendered from the template with no entity data, which is
  roughly what a cache hit that still adds the frame's per-user part costs. So hits can raise throughput at most about
  5–10× over misses.
- **Noise is large**: the repeat of the `usage` run differs by up to 1.8× at the same point (4 clients: 51 vs 94
  pages/s). The host was not idle (load average 8–9: Time Machine/Arq backups, the IDE, another agent working in the
  same checkout). Phase 2 should interleave cache sizes and repeat each, rather than compare single runs.
- At 1 client, `usage` ranking is faster than `random` (62 vs 51 pages/s), though its sweep cost is higher: its
  repeated popular pages find Fuseki's and the OS's caches warm. Fetched over and over, the most-used entity's Usage tab
  takes 29 ms, against 213 ms the first time in a trial sweep; so the sweep's one-off costs somewhat overstate what a
  hit on a popular page saves.

### Hit rate (simulated)

LRU over 2 M requests after 0.5 M of warm-up (`data/simulate.jsonl`); Che's approximation agrees within 0.1 point
everywhere:

| cache size | Uberon α=0.6 | Uberon α=0.8 | Uberon α=1.0 | N=3 M α=0.6 | N=3 M α=0.8 | N=3 M α=1.0 |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 0% | 0% | 0% | 0% | 0% | 0% |
| 50 | 0.8% | 5.0% | 21.8% | 0.0% | 0.8% | 12.4% |
| 100 | 1.4% | 8.2% | 28.8% | 0.0% | 1.4% | 17.0% |
| 250 | 3.2% | 13.8% | 38.4% | 0.1% | 2.8% | 23.3% |
| 500 | 5.6% | 19.2% | 45.8% | 0.2% | 4.2% | 28.2% |
| 1,000 | 9.4% | 25.8% | 53.4% | 0.3% | 5.8% | 33.1% |
| 2,500 | 17.6% | 36.9% | 63.7% | 0.7% | 8.6% | 39.6% |
| 5,000 | 27.6% | 47.4% | 71.8% | 1.3% | 11.2% | 44.6% |
| 10,000 | 42.5% | 60.6% | 80.2% | 2.1% | 14.3% | 49.6% |

(Uberon: N = 27,362 entities, so 54,724 pages.)

### Expected time saved per request (Uberon)

Hit rate × (mean miss cost of the pages hit − hit cost), in ms per request, with the hit cost **provisionally** the
not-found page's 1.85 ms (phase 2 measures it). For scale, the mean miss cost per request with no cache is 16.0 ms
(`usage`, α = 0.8) and 11.8 ms (`random`).

| cache size | usage α=0.6 | usage α=0.8 | usage α=1.0 | random α=0.6 | random α=0.8 | random α=1.0 |
| --- | --- | --- | --- | --- | --- | --- |
| 50 | 0.12 | 0.81 | 3.63 | 0.08 | 0.53 | 2.25 |
| 100 | 0.23 | 1.35 | 5.04 | 0.15 | 0.85 | 2.95 |
| 250 | 0.51 | 2.39 | 7.09 | 0.34 | 1.43 | 3.91 |
| 500 | 0.91 | 3.47 | 8.68 | 0.59 | 1.98 | 4.65 |
| 1,000 | 1.53 | 4.72 | 10.16 | 0.98 | 2.65 | 5.40 |
| 2,500 | 2.81 | 6.59 | 11.94 | 1.83 | 3.77 | 6.43 |
| 5,000 | 4.23 | 8.17 | 13.19 | 2.86 | 4.84 | 7.23 |
| 10,000 | 6.13 | 9.93 | 14.35 | 4.39 | 6.16 | 8.06 |

Under `usage` ranking the pages hit cost 18–21 ms to render on a miss, against 12 ms for the average page.

### What it means for the size (provisional, before phase 2)

- At the default 100 entries and α = 0.8, the cache hits 8% of requests on Uberon and saves about 1.4 ms of 16 (8%)
  under `usage` ranking; 1.4% at N-1's 3 M entities. It costs 3.5–7 MiB.
- 1,000 entries: 26% of requests on Uberon (6% at 3 M), saving about 4.7 ms of 16 (30%), for 35–70 MiB.
- 10,000 entries: 61% (14% at 3 M), saving about 10 ms of 16, for 0.35–0.7 GiB, which is a large share of what the app
  container uses now (about 0.85 GiB under load).
- As the app's own process is the bottleneck, the share of its work that hits save should translate roughly into
  throughput, which phase 2 measures.

## Results (phase 2: the branch's page cache)

### Hit cost

The sweep's second pass, every page a hit, against its first, every page a miss (one client, `data/sweep-branch.jsonl`;
the first pass matches phase 1's sweep of main within a few percent):

| entities | page | n | miss mean ms | miss p50 ms | hit mean ms | hit p50 ms | hit p95 ms | hit max ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1,000 sampled uniformly | Overview | 1,000 | 12.6 | 11.8 | 0.73 | 0.70 | 0.85 | 5.4 |
| 1,000 sampled uniformly | Usage | 1,000 | 8.2 | 7.7 | 0.72 | 0.70 | 0.83 | 4.9 |
| 500 most used | Overview | 500 | 17.0 | 14.7 | 1.80 | 0.89 | 5.0 | 36.6 |
| 500 most used | Usage | 500 | 30.5 | 29.6 | 1.65 | 0.91 | 4.1 | 17.0 |

- **A hit costs about 0.7 ms**, the same as the health check (0.69 ms p50 in the same pass) and less than the
  not-found page (1.83 ms) that phase 1 took as a stand-in. The mean over the 3,000 hits, **1.06 ms**, is the hit cost
  `simulate.py` now uses (`--hit-ms 1.06`).
- Hits on the most-used entities cost more: p50 2.4 ms for the 100 most used, 1.5 ms for ranks 101–250, 0.8 ms for
  251–500 (Spearman ρ −0.62 between rank and hit time), not because their pages are bigger (ρ with bytes −0.02). It's
  work done before the cache's lookup, which grows with the entity's use; not investigated here. Their slowest hits
  (17–37 ms) come in clusters of neighboring ranks, so transient pauses, not the pages.
- One page fetched over and over (`load --fixed`, label `branch-fixed`, 10 s warm-up and 30 s measured):

| URL | cache | clients | pages/s | p50 ms | p95 ms |
| --- | --- | --- | --- | --- | --- |
| liver, Overview | 10,000 (hits) | 1 | 1,651 | 0.6 | 0.7 |
| liver, Overview | 10,000 (hits) | 16 | 1,567 | 9.9 | 14.6 |
| liver, Usage | 10,000 (hits) | 1 | 1,609 | 0.6 | 0.7 |
| liver, Usage | 10,000 (hits) | 16 | 1,516 | 10.2 | 15.1 |
| liver, Overview | 0 (misses) | 1 | 38 | 24.5 | |
| liver, Overview | 0 (misses) | 16 | 40 | 395.8 | |
| liver, Usage | 0 (misses) | 1 | 26 | 34.7 | |
| liver, Usage | 0 (misses) | 16 | 37 | 413.1 | |
| health check | 10,000 | 1 | 1,503 | 0.6 | 0.8 |
| health check | 10,000 | 16 | 2,047 | 7.1 | 10.4 |

  Served from the cache, the liver's pages come about 40 times faster than rendered, at the health check's rate; the
  generator used 45–48% of a core at those rates, so they're a lower bound. Rendered, they don't go faster with more
  clients: one page at a time, the app process's work is the limit.

### Throughput with the cache

α = 0.8, two repeats per point (`data/load-branch.jsonl`, labels `branch-r1`, `branch-r2`): the median of the two (for
two, their mean), the range in brackets. Measured hit rate from the cache's own counts over the window, against
`simulate.py`'s for Uberon at α = 0.8. No errors at any point.

| ranking | cache | clients | pages/s | p50 ms | p95 ms | measured hit rate | simulated |
| --- | --- | --- | --- | --- | --- | --- | --- |
| usage | 0 | 1 | 64 [62–65] | 12.4 | 33.9 | | |
| usage | 0 | 2 | 91 [89–93] | 18.5 | 45.5 | | |
| usage | 0 | 4 | 93 [91–94] | 39.0 | 78.8 | | |
| usage | 0 | 8 | 83 [82–84] | 91.2 | 155.4 | | |
| usage | 0 | 16 | 76 [76–76] | 205.5 | 312.2 | | |
| usage | 100 | 1 | 69 [67–71] | 12.2 | 32.6 | 8.9% [8.9–8.9] | 8.2% |
| usage | 100 | 2 | 98 [94–102] | 18.2 | 44.4 | 9.3% [9.3–9.4] | 8.2% |
| usage | 100 | 4 | 98 [95–101] | 38.3 | 78.2 | 8.0% [7.9–8.0] | 8.2% |
| usage | 100 | 8 | 89 [87–91] | 89.2 | 157.0 | 8.6% [8.4–8.8] | 8.2% |
| usage | 100 | 16 | 80 [78–82] | 202.8 | 307.9 | 8.0% [7.9–8.2] | 8.2% |
| usage | 1,000 | 1 | 88 [87–90] | 11.7 | 28.3 | 27.2% [27.1–27.3] | 25.8% |
| usage | 1,000 | 2 | 122 [119–124] | 17.2 | 38.4 | 26.8% [26.8–26.8] | 25.8% |
| usage | 1,000 | 4 | 121 [117–124] | 35.5 | 70.3 | 26.0% [26.0–26.1] | 25.8% |
| usage | 1,000 | 8 | 107 [104–110] | 80.4 | 145.8 | 26.4% [26.2–26.5] | 25.8% |
| usage | 1,000 | 16 | 94 [92–96] | 189.2 | 300.9 | 25.1% [24.9–25.2] | 25.8% |
| usage | 10,000 | 1 | 169 [167–171] | 0.9 | 16.7 | 60.6% [60.6–60.6] | 60.6% |
| usage | 10,000 | 2 | 226 [226–227] | 2.5 | 24.8 | 60.7% [60.7–60.7] | 60.6% |
| usage | 10,000 | 4 | 224 [224–225] | 5.7 | 49.9 | 60.7% [60.7–60.7] | 60.6% |
| usage | 10,000 | 8 | 181 [178–184] | 18.4 | 120.8 | 59.2% [59.2–59.2] | 60.6% |
| usage | 10,000 | 16 | 169 [169–170] | 38.0 | 255.9 | 59.7% [59.6–59.7] | 60.6% |
| random | 0 | 1 | 85 [84–86] | 11.4 | 19.5 | | |
| random | 0 | 2 | 112 [111–113] | 17.3 | 28.0 | | |
| random | 0 | 4 | 107 [107–108] | 36.6 | 54.9 | | |
| random | 0 | 8 | 92 [91–92] | 86.9 | 121.8 | | |
| random | 0 | 16 | 84 [83–84] | 193.1 | 259.9 | | |
| random | 1,000 | 1 | 112 [112–113] | 10.8 | 17.2 | 27.0% [27.0–27.0] | 25.8% |
| random | 1,000 | 2 | 147 [147–148] | 15.9 | 26.1 | 26.5% [26.3–26.6] | 25.8% |
| random | 1,000 | 4 | 141 [140–143] | 33.0 | 51.9 | 26.0% [26.0–26.1] | 25.8% |
| random | 1,000 | 8 | 121 [120–122] | 72.8 | 116.4 | 26.3% [26.2–26.4] | 25.8% |
| random | 1,000 | 16 | 109 [108–109] | 165.4 | 254.7 | 24.9% [24.9–25.0] | 25.8% |

Throughput against no cache, at each client count (usage ranking unless named), and what the simulation's time saved
predicts if the app process's work per request is what limits it (no cache's mean miss cost m over m less the time
saved: 16.0 / (16.0 − saved) for `usage`, 11.8 / (11.8 − saved) for `random`):

| cache | measured, 1–16 clients | predicted |
| --- | --- | --- |
| 100 | 1.05–1.08× | 1.10× |
| 1,000 | 1.24–1.38× | 1.45× |
| 10,000 | 2.18–2.64× | 2.86× |
| 1,000, random ranking | 1.30–1.32× | 1.32× |

- **The measured hit rates match the simulation**: within 1.4 points everywhere, a little above it at 1–2 clients and a
  little below at 16 (concurrent misses of one page each render it). The independent reference model's LRU arithmetic
  holds for the real cache; what it can't tell is how real visitors behave.
- **Throughput rises with the hit rate** about as the work saved predicts: exactly under `random` ranking, somewhat
  less under `usage`, whose popular pages, repeated under load, cost less to render than the sweep's one-off misses
  (phase 1's caveat), so a hit saves less than the model credits it with.
- **At 100 entries the cache does little** (8% of requests, +5–8%), **at 1,000 it gives +25–38%**, **at 10,000
  2.2–2.6×**.
- **Queueing still sets the latency at 16 clients.** p95 is about 300 ms at sizes 0–1,000 and 256 ms at 10,000 (N-3's
  limit is 300 ms); p50 falls a great deal at 10,000 (38 ms against 206), as most requests are hits, but the misses
  still wait behind each other. Throughput peaks at 2–4 clients and falls 18–26% by 16 at every size, as phase 1 found.
- **Repeats agreed within 8%** this time (phase 1: up to 1.8×), at similar host load (4.5–9.4); as the repeats replay
  the same seeded streams, that's the timing noise only.

### Where the CPU goes, with the cache

16 clients, usage ranking, 40 s inside the measured window (`cpu.sh`; % of one core):

| cache | pages/s | hit rate | uvicorn | each render worker | Fuseki |
| --- | --- | --- | --- | --- | --- |
| 0 | 80 | | 135% | 13% | 146% |
| 1,000 | 96 | 24.9% | 143% | 11–12% | 115% |
| 10,000 | 175 | 60.0% | 141% | 9–10% | 80% |

- **Confirmed: the one uvicorn process stays the bottleneck** with the cache on. It uses the same ~140% of a core at
  every size, while the render workers and Fuseki do less as the hit rate rises; the extra pages per second come from
  the uvicorn process spending less on each.
- Per thread (`threads.sh`, `data/threads.txt`): the event loop's thread 72–75% at every size, and 28 pool threads at
  3–5% each (database calls and the like run there). The event loop isn't at 100% of a core: the threads contend for
  the GIL, which the process's ~140% includes time outside.

### Memory per cached page

The cache stores each page as UTF-8 `bytes`, so phase 1's `bytes` rows are its estimate: about 26–35 KiB per entry for
mean-sized pages (27 KiB a page, 30 KiB for the mix an LRU holds under `usage` ranking by Che's occupancy). uvicorn's RSS
after each run, with the cache full (and, with no cache, after the same load):

| cache | uvicorn RSS MiB (runs) | more than no cache, MiB | per entry KiB | app container (`docker stats`) |
| --- | --- | --- | --- | --- |
| empty, just started | 104 | | | |
| 0, usage | 188, 186, 184 | | | 581–597 MiB |
| 0, random | 179, 180 | | | 579–580 MiB |
| 100, usage | 190, 191 | 4–5 | about 45 | 592 MiB |
| 1,000, usage | 235, 238, 233 | 47–52 | 48–53 | 634–642 MiB |
| 1,000, random | 222, 223 | 43 | 44 | 623 MiB |
| 10,000, usage | 670, 672, 634 | 448–486 | 46–50 | 1.00–1.05 GiB |

- **Each entry takes about 45–50 KiB of the process's memory**, 1.5–1.7 times its page's bytes: the key, headers and
  `OrderedDict` entry are under 1 KiB, so most of the rest is the allocator's, the pages lying among the freed garbage
  of rendering them. Budget 50 KiB per entry: 5 MiB at 100, 50 MiB at 1,000, 0.5 GiB at 10,000.
- Emptying the cache (`DELETE caches`) doesn't give the memory back to the system: RSS stayed at 635 MiB after it at
  10,000 entries. The process reuses it, so the cost is the peak, held until restart.

### Expected time saved per request (Uberon), with the measured hit cost

`simulate.py --hit-ms 1.06` (`data/simulate.jsonl`, rerun; hit rates unchanged from phase 1's table), in ms per
request; with no cache the mean is 16.0 ms (`usage`, α = 0.8) and 11.8 ms (`random`):

| cache size | usage α=0.6 | usage α=0.8 | usage α=1.0 | random α=0.6 | random α=0.8 | random α=1.0 |
| --- | --- | --- | --- | --- | --- | --- |
| 50 | 0.12 | 0.85 | 3.81 | 0.09 | 0.57 | 2.42 |
| 100 | 0.24 | 1.41 | 5.27 | 0.16 | 0.92 | 3.18 |
| 250 | 0.54 | 2.50 | 7.40 | 0.36 | 1.54 | 4.21 |
| 500 | 0.95 | 3.62 | 9.04 | 0.63 | 2.13 | 5.01 |
| 1,000 | 1.60 | 4.93 | 10.59 | 1.06 | 2.85 | 5.82 |
| 2,500 | 2.95 | 6.88 | 12.44 | 1.97 | 4.06 | 6.93 |
| 5,000 | 4.45 | 8.54 | 13.76 | 3.08 | 5.21 | 7.80 |
| 10,000 | 6.47 | 10.41 | 14.98 | 4.72 | 6.64 | 8.70 |

The measured hit cost moves these up by at most 0.6 ms from phase 1's provisional table: a hit is nearly free beside a
miss, so the time saved is the hit rate times the hit pages' miss cost.

## Recommendation

**Make 1,000 the default `PAGE_CACHE_SIZE`**, in place of 100.

**Adopted: 2,000** (decided on review, 2026-12-17), one step further for about 100 MiB when full. Simulated hit rates
at 2,000 (not measured under load): 33.9% on Uberon at α = 0.8 (15.2% at α = 0.6, 61.1% at α = 1.0), against 25.8%
at 1,000; and 7.9% at 3 M entities (0.6%, 38.0%), against 5.8%.

- **Cost**: about 50 MiB of the app process's memory (the app container goes from about 585 to 635 MiB), held from
  when the cache fills until restart.
- **Gain on Uberon** (27 K entities), under the assumptions below: 26% of requests hit, saving about 4.9 ms of 16 per
  request on average (30%), and 1.24–1.38× the pages per second at 1–16 clients.
- **100 is too small to matter**: 8% of requests, +5–8% throughput, for 5 MiB. Going from 100 to 1,000 adds 18 points
  of hit rate for 45 MiB (0.4 points per MiB); from 1,000 to 10,000, 35 points for 420 MiB (0.08 per MiB).
- **10,000 suits a busy site with memory to spare**: 61% of requests hit, 2.2–2.6× the throughput, p50 at 16 clients
  from 206 to 38 ms, for about 0.46 GiB more (the app container at about 1.05 GiB). Worth naming in the deployment
  docs as the setting for a site that has the memory, not as the default, which must fit a small host.
- **At N-1's scale** (3 M entities, e.g. NCBITaxon), the same cache holds a far smaller share of the pages: at α = 0.8,
  1.4% of requests hit at 100 entries, 5.8% at 1,000 and 14.3% at 10,000. If a hit saves about what an average miss
  costs (a hit about 1 ms against misses of 16 ms or more, so the app process's work per request falls by about
  0.93 × the hit rate), throughput gains are about 1%, 6% and 15%. Entry sizes depend on the pages, not on N, so the
  memory is the same: 1,000 is still cheap at 50 MiB for 6%, but 10,000 buys 15% for 0.5 GiB. At α = 1.0 the hit rates
  are 17%, 33% and 50% (gains of about 1.2×, 1.45× and 1.9×); at α = 0.6, 0.0%, 0.3% and 2.1%. The answer at that scale
  turns on how concentrated real visits are, which isn't known.
- **Assumptions**, all from the workload above: Zipf popularity with α = 0.8 (0.6–1.0 as the range); each request
  independent of the last (the independent reference model): no sessions, so none of the locality of a visitor who
  walks the class tree or flips between an entity's tabs, which would raise the hit rate, nor crawlers' one pass over
  every page, which would lower it; 80% Overview, 20% Usage tab; one anonymous kind of visitor (the key includes
  whether the user is signed in and an admin, so each such role has its own copy of a page); the measured hit and miss
  costs of this host, Docker Desktop on a laptop doing other work.
- **The cache doesn't remove the bottleneck**: the one uvicorn process is still saturated at about 140% of a core, and
  at 16 clients p95 is still about 300 ms up to 1,000 entries. Serving more concurrent visitors within N-3 needs more
  app processes, or less Python work per miss, whatever the cache size.

## Caveats

- **Uberon is mid-size**, 27 K entities, not N-1's millions: at 3 M, hit rates for the same cache are 3–6 times lower
  at α = 0.8. Miss costs at that scale aren't measured here (S-7, P-47 and others measured NCBITaxon's pages).
- **Docker Desktop on macOS**, on a laptop that was doing other work: the VM, its file sharing and a noisy host make
  absolute throughput a rough guide (see the repeat); compare configurations measured side by side.
- **The model has no sessions.** Real visitors walk down the class tree, flip between an entity's tabs and come back to
  pages they've seen; that locality raises hit rates over the independent reference model. Equally, crawlers sweep
  every page once and get nothing from a cache. α is from general web traces, not from ontology browsers, whose
  popularity hasn't been measured. Once a site has real traffic, `GET api/v1/caches` gives its actual hit rate, and
  fitting α to its access log's paths would replace this assumption.
- **Only HTML documents** are requested: a browser's page view also fetches static files and, on Overview, the Usage
  tab's count label (`_browl/usage-count`), which the page cache doesn't serve.
- **Rank by usage count** puts annotation properties (`hasDbXref`, `hasExactSynonym`) at the top; real visitors more
  likely favor well-known anatomy classes. It's the costly end of the range, as intended.
- **Miss costs are one-off**: the sweep fetched each page once on a warmed stack, Overview before Usage; under load,
  popular pages repeat and find Fuseki's caches warm, so their misses cost less than the sweep shows.
- **Phase 1's hit cost was a stand-in** (the not-found page); phase 2 measured real hits, and its tables supersede
  phase 1's "Expected time saved" and "What it means for the size". `data/simulate.jsonl` now holds phase 2's rerun.
- **One kind of visitor in phase 2**: sign-in off, so every request shares the anonymous copy of each page. On a site
  with signed-in users, each role (anonymous, signed in, admin) has its own copy of the pages it views.
- **The repeats replay the same request streams** (seeded per client count and client), so their agreement says the
  system was steady, not that another sample of the same model would give the same numbers; with 5,000–16,000 requests
  per point, sampling moves a hit rate by well under a point.

## Running it

```sh
# Phase 1: images from a clean export of main; load Uberon (leaves the stack running).
git archive main | tar -x -C /tmp/browl-main
export BROWL_SRC=/tmp/browl-main BROWL_VERSION=0.2.1.post12.dev0+g5c2905b
research/P-21/browl-p21.sh build
research/P-21/load.sh research/S-1/data/downloads/uberon.owl uberon-main
docker exec -i browl-p21-app-1 python - < research/P-21/entities.py > research/P-21/data/uberon-entities.tsv

# Measure (paths after the mode are relative to research/P-21).
research/P-21/run.sh research/P-21/data/sweep-main.jsonl sweep data/uberon-entities.tsv --label main
for r in usage random; do
  research/P-21/run.sh research/P-21/data/load-main.jsonl load data/uberon-entities.tsv --ranking $r --label main
done
research/P-21/run.sh research/P-21/data/load-main.jsonl load data/uberon-entities.tsv --fixed /_browl/health \
  --clients 1,16 --warmup 10 --duration 30 --label main
poetry run python research/P-21/simulate.py research/P-21/data/uberon-entities.tsv \
  research/P-21/data/sweep-main.jsonl research/P-21/data/simulate.jsonl
poetry run python research/P-21/summarize.py --sweep research/P-21/data/sweep-main.jsonl \
  --load research/P-21/data/load-main.jsonl --sim research/P-21/data/simulate.jsonl
```

Phase 2 rebuilds the same project from the branch (`BROWL_SRC` unset builds from this checkout); `browl-p21.sh` passes
`PAGE_CACHE_SIZE` to the app. The volumes, so the loaded ontology, are kept. `loadgen.py`'s phase 2 options:
`--clear-cache` (`DELETE api/v1/caches` first), `--cache-stats` (the page cache's counts around each measured window),
`--prewarm-clients N` (fill the cache to steady state first).

```sh
export BROWL_VERSION=$(scripts/version.sh)
research/P-21/browl-p21.sh build
PAGE_CACHE_SIZE=10000 research/P-21/browl-p21.sh up -d --wait

# Hit cost: 30 s of load, then the sweep twice (the first after emptying the cache), then one page over and over.
research/P-21/run.sh /tmp/warm.jsonl load data/uberon-entities.tsv --clients 4 --warmup 0 --duration 30
for pass in 1 2; do
  research/P-21/run.sh research/P-21/data/sweep-branch.jsonl sweep data/uberon-entities.tsv --label branch-pass$pass \
    --cache-size 10000 --cache-stats $([ $pass = 1 ] && echo --clear-cache)
done
for u in /purl.obolibrary.org/obo/UBERON_0002107 '/purl.obolibrary.org/obo/UBERON_0002107?tab=usage' /_browl/health; do
  research/P-21/run.sh research/P-21/data/load-branch.jsonl load data/uberon-entities.tsv --fixed "$u" \
    --clients 1,16 --warmup 10 --duration 30 --cache-size 10000 --cache-stats --label branch-fixed
done
# (and the two entity URLs again after `PAGE_CACHE_SIZE=0 … up -d --wait --force-recreate --no-deps app`)

# Throughput, interleaved and repeated; then the CPU split and memory, and the threads.
research/P-21/phase2.sh 1 usage:0 usage:1000 usage:100 usage:10000 random:1000 random:0
research/P-21/phase2.sh 2 random:0 usage:10000 usage:0 random:1000 usage:100 usage:1000
research/P-21/cpu.sh 0 1000 10000
research/P-21/threads.sh 30   # during a 16-client run's measured window

poetry run python research/P-21/simulate.py research/P-21/data/uberon-entities.tsv \
  research/P-21/data/sweep-main.jsonl research/P-21/data/simulate.jsonl --hit-ms 1.06
poetry run python research/P-21/summarize.py --sweep research/P-21/data/sweep-branch.jsonl --label branch-pass2
poetry run python research/P-21/summarize.py --load research/P-21/data/load-branch.jsonl --by-config \
  --label branch-r --sim research/P-21/data/simulate.jsonl --procs research/P-21/data/load-branch.procs.jsonl
```

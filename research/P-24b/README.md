# P-24b: throughput and profile at 1, 2 and 4 clients, the app on one core

A first step for P-24b ([#278](https://github.com/jclerman/browl/issues/278)), before its own questions: with the app
held to one core, how do whole-page throughput and latency behave from 1, 2 and 4 clients, each sending requests as
fast as it can, and where does browl's time go, by a py-spy profile. Then: what `asyncio.to_thread` costs on one core,
how many queries Fuseki has in flight, and what a request to Fuseki costs apart from its query. Measured 2026-12-19 and
20 at `main`'s `0b9ccca`.

## Summary

- **Fuseki on one core is the bottleneck.** It's at its quota from 2 clients; throughput peaks at 1 client (57.6
  pages/s) and falls 27% by 4, as Fuseki's CPU per page grows 64% with concurrency. Fuseki is built to run concurrent
  queries on several cores, and even 1 client keeps 1.4 other queries in flight on average.
- **With Fuseki on 4 cores, the app is the bottleneck.** Throughput peaks at 79 pages/s at 2 clients, with the app at
  its quota, and falls 17% by 4 clients: the pattern S-5b and P-21 saw. Fuseki used up to 1.5 cores.
- **The fall past the peak is the `to_thread` pool's.** Run inline, SQLite reads cost the app 9–23% less CPU per page,
  and throughput holds at its peak: 86 pages/s at 4 clients, 31% more than with the pool. On one core, the pool's
  threads add hand-offs and GIL contention, and give nothing back. Inline isn't a fix as it stands, since one long read
  would then stall every request in flight.
- **The app's event loop:** 42% of its work is sending SPARQL requests and reading their answers (httpx's per-request
  machinery, not parsing), 17–20% is `static_url`, 12–17% Jinja, 10–12% browl's page code.
- **A request to Fuseki costs about as much as its query.** Uncontended: 0.3 ms of turnaround, 0.3 ms of app CPU and
  0.2 ms of Fuseki CPU each, plus about 0.13 ms and 0.08 ms a KB of query text; the five heaviest queries themselves add
  0–0.3 ms of turnaround and 0.2–0.5 ms of Fuseki CPU, for an ordinary entity. A page makes 8.2 requests. So fewer
  requests (combining, skipping) count for more than faster queries. That's P-24c
  ([#334](https://github.com/jclerman/browl/issues/334)).

## Setup

- Apple M4 Max (10 performance and 4 efficiency cores, 36 GiB), Docker Desktop 29.10.2's VM (14 CPUs, 15.6 GiB); the
  stack ran alone. The load generator ran on the Mac, unlimited.
- **The stack:** project `browl-p24b` on port 8001 (`p24b.sh`, `P24B_PORT`): the repo's compose file with
  `one-core.yml`, which sets `cpus: 1` on the app and `FUSEKI_CPUS` (1 or 4) on Fuseki. The sandbox, idle while pages
  are served (0.1% of a core), was held to one core in these runs too; the override no longer touches it, as only the
  packaged file may configure it (`tests/test_compose.py`). The render workers (`RENDER_WORKERS=3`, each a JVM) are the
  app's child processes, so they share its core. **The page cache is off** (`PAGE_CACHE_SIZE=0`), so every page is
  rendered. One uvicorn worker, as the image runs it, access log on.
- **The ontology:** RadLex 4.5-dev (48,031 entities; RSNA/RadLex's `RadLex.owl` at `6fcfc32`), from the developer
  stack's volumes (`clone-volumes.sh`), so the store and derived database are the ones that stack loaded.
- **The pages:** S-5b's `browl-page` (`pageload.py`, copied from the `s-5b-ols4-comparison` branch's
  `research/S-5/`): a page is its Overview HTML, its Usage tab's count, then its Usage panel, one after another, so
  three requests. Each client picks entities at random from `data/iris.txt`: the 5 classes with the most usages and
  5,000 others, fixed seed (`sample_iris.py`).
- **The sweeps** (`sweep.py`): 1, 2 and 4 clients, 60 s a level, 10 s between, each after a 30 s warm-up at 4 clients.
  CPU is read before and after each level from each container's cgroup `cpu.stat` (CPU used, and the share of 100 ms
  periods in which its quota held it back), and, in the app container, each process's and uvicorn's main thread's
  ticks from `/proc`.
- **The profiles:** py-spy 0.4.4 at 100 Hz from a sidecar in the app container's PID namespace (`pyspy/Dockerfile`),
  `--subprocesses` (uvicorn and the render workers), from 2 s after a level starts to 2 s before it ends. `flame.py`
  folds each thread into its role, drops line numbers, draws `flame/<run>-c<N>.svg` with FlameGraph's
  `flamegraph.pl`, and splits the event loop's samples into stages (its `STAGES`).
- **Inline `to_thread`** (`INLINE=1`, `inline.yml`): the app imports `inline/sitecustomize.py`, which replaces
  `asyncio.to_thread` with a coroutine that calls the function on the event loop. browl looks `asyncio.to_thread` up
  at each call, so this reaches every use without changing browl.
- **Queries in flight** (`inflight.py`): Fuseki logs each request's start and end as they happen, so counting the
  requests started and not yet ended, in log order, gives how many others each query met.
- **A request's cost** (`overhead.py`): browl's own `FusekiClient`, in the app container, one request at a time,
  nothing else running, Fuseki on 4 cores.

## Rerunning

```sh
docker build -t browl-p24b-pyspy research/P-24b/pyspy
research/P-24b/clone-volumes.sh [project]       # a stack with the ontology loaded (default browl); pauses it briefly
research/P-24b/p24b.sh up -d --build            # PAGE_CACHE_SIZE=0, FUSEKI_CPUS=1 and P24B_PORT=8001 unless set
docker exec -i browl-p24b-app-1 python - < research/P-24b/sample_iris.py > research/P-24b/data/iris.txt
research/P-24b/run-all.sh                       # Fuseki on 1 core: base-r1..3, prof, idle; about 20 min
research/P-24b/inline-ab.sh                     # inline-r1..2, then base-r4; about 15 min
research/P-24b/fuseki4.sh                       # inflight (fuseki1), Fuseki to 4 cores, fuseki4-r1..2, -prof, inflight
FUSEKI_CPUS=4 PREFIX=fuseki4- research/P-24b/inline-ab.sh
poetry run python research/P-24b/overhead.py --label fuseki4
poetry run python research/P-24b/flame.py data/prof-c1.txt data/prof-c2.txt data/prof-c4.txt ...
research/P-24b/p24b.sh down -v                  # and its volumes, the cloned ones included
```

The sweeps append to `data/sweep.jsonl`, `inflight.py` to `data/inflight.jsonl` and `overhead.py` to
`data/overhead.jsonl`; `data/` isn't committed. The flame graphs open in a browser (hover for counts, click to zoom).
The folded stacks, `data/*.folded`, also open in [speedscope](https://www.speedscope.app/).

The port is published on 127.0.0.1 only, as sign-in is off; from another machine, reach it through an SSH tunnel
(`ssh -L 8001:127.0.0.1:8001 <host>`).

## Running elsewhere

To compare another machine, such as a cloud host, with these results. The harness needs Docker Engine with Compose v2
and buildx, a checkout of this branch, and Python 3.12 with Poetry (`poetry install`), for the load generator, which
runs on the host. On a host with 2 CPUs, keep Fuseki on one core (the default): the app and Fuseki then take both,
and the load generator shares them, so throughput at 2 and 4 clients is a rough guide only. CPU per page, from the
cgroups, holds.

1. **Free the host:** stop any other browl stack, such as a demo (`docker compose -p <project> stop`), so nothing else
   competes for the CPUs. Its volumes are kept.
2. **Start P-24b's stack and load RadLex**, as these results did: [RSNA/RadLex](https://github.com/RSNA/RadLex)'s
   `RadLex.owl` at commit `6fcfc32` (the file [`BENCHMARKS.md`](../../docs/BENCHMARKS.md) uses, byte for byte the one
   loaded here), reasoner None.

   ```sh
   curl -fLO https://raw.githubusercontent.com/RSNA/RadLex/6fcfc320f247aa40ff963fb50f4fbd277a4d61a7/RadLex.owl
   echo "12b591501bd686a65880460e9f8a88dfd76f6f4e607f7e70c7ebe89d1620b7c8  RadLex.owl" | sha256sum -c -
   research/P-24b/p24b.sh up -d --build      # builds the images for the host's architecture
   curl -H 'Accept: application/json' -F reasoner=none -F ontology=@RadLex.owl \
     http://127.0.0.1:8001/_browl/admin/upload
   until curl -sf -o /dev/null http://127.0.0.1:8001/www.radlex.org/RID/RID13183; do sleep 5; done
   docker exec -i browl-p24b-app-1 python - < research/P-24b/sample_iris.py > research/P-24b/data/iris.txt
   ```

   The load's progress is on the Upload page, `/_browl/admin/upload`. The sample should be the one used here: 5,005
   IRIs, the first `http://www.radlex.org/RID/RID13183`, SHA-256 starting `d541362e6b133100`.
3. **Measure:** the request costs first, as they run with nothing else on the host, then a warm-up and two sweeps,
   and, optionally, a profile at 1 client.

   ```sh
   poetry run python research/P-24b/overhead.py --label <host>
   poetry run python research/P-24b/sweep.py warmup --levels 4 --seconds 30 > /dev/null
   poetry run python research/P-24b/sweep.py <host>-r1
   poetry run python research/P-24b/sweep.py <host>-r2
   docker build -t browl-p24b-pyspy research/P-24b/pyspy   # optional: the profile
   poetry run python research/P-24b/sweep.py <host>-prof --levels 1 --profile
   poetry run python research/P-24b/flame.py data/<host>-prof-c1.txt
   ```

   About 15 minutes. Each sweep's line has, besides the throughput and each part's CPU: the host's CPUs, their busy,
   I/O-wait and steal time in cores (`host_steal_*`: what a shared host's hypervisor gave other tenants), the host's
   lowest MemAvailable, and the load generator's own CPU (`loadgen_cpu_pct`).
4. **Record** the host's CPU model (`lscpu`), plan, memory and disk, with `data/sweep.jsonl`, `data/overhead.jsonl`
   and the flame graph. To compare, here: a trivial request's turnaround 0.32 ms, with 0.29 ms of the app's CPU and
   0.18 ms of Fuseki's; at 1 client, 57.4 pages/s, with 11.7 ms of the app's CPU and 14.2 ms of Fuseki's a page.
5. **Clean up:** `research/P-24b/p24b.sh down -v`, `docker rmi browl-p24b-pyspy`, then start the stack stopped in 1.

## Fuseki on one core

The means of four unprofiled sweeps (`base-r1` to `r4`; each level's runs agreed within 3%, `r4` run after the others
as a check for drift). CPU is as % of one core; "held back" is the share of 100 ms periods in which the container used
up its quota.

| Clients | Pages/s | p50 / p95, ms | App | uvicorn's event loop | Render workers (3) | Fuseki | Fuseki held back |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 57.4 | 17 / 25 | 67% | 45% | 15% | 82% | 15% |
| 2 | 55.2 | 26 / 71 | 69% | 45% | 15% | 98% | 99% |
| 4 | 42.3 | 92 / 187 | 64% | 39% | 13% | 98% | 99% |

The app was held back in at most 4% of periods at any level. CPU per page, the CPU used over the pages served:

| Clients | Fuseki, ms | App, ms | of which the event loop, ms | render workers, ms |
| --- | --- | --- | --- | --- |
| 1 | 14.2 | 11.7 | 7.8 | 2.7 |
| 2 | 17.8 | 12.5 | 8.2 | 2.8 |
| 4 | 23.3 | 15.1 | 9.2 | 3.1 |

- **Throughput peaks at 1 client, and falls 4% at 2 and 27% at 4.**
- **Fuseki is the bottleneck,** at its quota from 2 clients, while the app uses two thirds of its core.
- **The fall is Fuseki's CPU per page growing with concurrency,** by 64% from 1 client to 4: at its one core, 23.3 ms
  a page caps it at 43 pages/s, as measured. The queries are the same; Fuseki spends more on each when several share
  one core (thread switching, its JVM's GC with one core, contention on its locks: not profiled). With 4 cores, it
  spent 20.2 ms a page at 4 clients (below).
- **A page makes 8.2 requests to Fuseki** (Fuseki's log, at every level).
- **Fuseki logs every query at INFO**, three lines each, one with the full query text: about 1.9 KB a query, 1 MB/s at
  1 client. Not measured separately.

### Requests aren't served one at a time

The routes are `async`, so while a request awaits Fuseki or a render worker, the event loop runs others'. Pages also
send several queries at once themselves (`TaskGroup`s in `overview.py`, `axioms.py`, `usage_tab.py`). Besides the
event loop, SQLite reads (`DerivedReader._read`) and some CPU-bound steps run in the default thread pool
(`asyncio.to_thread`), and the Manchester rendering runs in the three render workers, other processes. browl's client
to Fuseki has httpx's default limits (100 connections); Fuseki's Jetty runs up to 20 requests at once.

**Queries in flight at Fuseki** (`inflight.py`, 20 s a level): the others in flight when a query arrived.

| Clients | Fuseki on 1 core: mean | none | 4 or more | Fuseki on 4 cores: mean | none | 4 or more |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1.4 | 40% | 12% | 1.4 | 40% | 12% |
| 2 | 2.4 | 26% | 29% | 2.4 | 28% | 29% |
| 4 | 3.9 | 17% | 50% | 2.8 | 24% | 35% |

So 60% of queries meet others even from 1 client, by a page's own parallel queries.

## Fuseki on 4 cores, the app on one

Three unprofiled sweeps (`fuseki4-r1`, `r2`, `fuseki4-base-r4`; within 3%).

| Clients | Pages/s | p50 / p95, ms | App | App held back | Event loop | Other threads | Fuseki | Fuseki held back |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 56.5 | 17 / 24 | 67% | 0% | 44% | 7% | 88% | 0% |
| 2 | 78.7 | 24 / 39 | 99% | 80% | 64% | 12% | 151% | 0% |
| 4 | 65.7 | 63 / 89 | 99% | 99% | 60% | 19% | 133% | 0% |

| Clients | App CPU per page, ms | of which other threads, ms | Fuseki CPU per page, ms |
| --- | --- | --- | --- |
| 1 | 11.9 | 1.3 | 15.7 |
| 2 | 12.6 | 1.6 | 19.2 |
| 4 | 15.1 | 3.0 | 20.3 |

- **Fuseki uses the extra cores,** up to 1.5, and is never held back; the app is now at its quota from 2 clients.
- **Throughput peaks at 2 clients and falls 17% by 4**, as the app's CPU per page grows 20%: half of the growth in its
  threads other than the event loop's (1.6 to 3.0 ms a page), which run `to_thread`'s calls.
- **One client gains nothing:** a page waits on its queries, and an idle Fuseki has nothing to do faster.

## `asyncio.to_thread` on one core

The same sweeps with `to_thread` inline (two sweeps each), against the stock app's means above.

| Fuseki | Clients | Stock pages/s | Inline pages/s | Stock p95, ms | Inline p95, ms | Stock app ms/page | Inline app ms/page |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 core | 1 | 57.4 | 62.0 | 25 | 23 | 11.7 | 10.6 |
| 1 core | 2 | 55.2 | 54.2 | 71 | 75 | 12.5 | 11.3 |
| 1 core | 4 | 42.3 | 38.7 | 187 | 194 | 15.1 | 12.6 |
| 4 cores | 1 | 56.5 | 60.7 | 24 | 23 | 11.9 | 10.7 |
| 4 cores | 2 | 78.7 | **87.8** | 39 | 33 | 12.6 | 11.1 |
| 4 cores | 4 | 65.7 | **86.0** | 89 | 73 | 15.1 | 11.6 |

- **Inline, the app's CPU per page is 9–23% lower,** and grows only 8% from 1 client to 4 (stock: 27%). The threads
  other than the event loop's fall from 7–19% of a core to under 1%.
- **Where the app is the bottleneck (Fuseki on 4 cores), inline holds throughput at its peak:** 86 pages/s at 4
  clients, 31% more than stock, with a lower p95. The fall past the peak is the thread pool's: on one core, its
  threads can't run beside the event loop, and each call adds a hand-off (submitting it, waking a thread, waking the
  loop: 4.5–5.4% of the loop's work) and contention for the GIL. py-spy saw the pool's threads busy for 0.4 cores at
  4 clients, of the container's 1.0: mostly waiting to run.
- **Where Fuseki is the bottleneck (1 core), inline was 8% slower at 4 clients,** though the app did less: Fuseki spent
  more per page (25.5 ms against 23.3). Not explained; perhaps queries arrive in bursts when the loop blocks on each
  read.
- **Inline isn't safe as it is:** a long call on the event loop holds every request in flight until it ends. These
  pages' reads are short; a slow page's, or a large table's, may not be. Options: inline only reads known to be
  short, a single dedicated reader thread, or more processes than one, each with one core (P-24b's question 3).

## What a Fuseki request costs

`overhead.py`, 2,000 requests for each trivial variant and one request for each of 400 ordinary entities (the hubs
left out) for each query, one at a time, Fuseki on 4 cores and otherwise idle. Turnaround is what browl sees, from
building the request to reading its last row.

| Request | Query text | Turnaround p50 / p95, ms | App CPU, ms | Fuseki CPU, ms |
| --- | --- | --- | --- | --- |
| `SELECT ?x WHERE { } LIMIT 0` | 27 chars | 0.32 / 0.38 | 0.29 | 0.18 |
| The same, after a real query's comments and PREFIXES | 970 chars | 0.45 / 0.49 | 0.32 | 0.26 |
| `entity-symmetric.rq` | 1.0 K | 0.47 / 0.54 | 0.31 | 0.31 |
| `entity-axioms.rq` | 1.7 K | 0.65 / 0.94 | 0.36 | 0.55 |
| `entity-annotations.rq` | 2.3 K | 0.73 / 0.88 | 0.36 | 0.84 |
| `entity-value-annotations.rq` | 2.5 K | 0.75 / 0.84 | 0.34 | 0.54 |
| `entity-axiom-annotations.rq` | 2.7 K | 0.93 / 1.23 | 0.37 | 0.84 |

- **A request's fixed cost:** 0.3 ms of turnaround, 0.3 ms of the app's CPU and 0.2 ms of Fuseki's.
- **Its text:** about 0.13 ms of turnaround and 0.08 ms of Fuseki's CPU a KB (encoding, sending, parsing, and
  Fuseki's log). The real queries' text is mostly comments and PREFIXES.
- **The query itself,** for an ordinary entity: the turnaround less a request of its size's, about 0–0.3 ms, and 0.2–0.5
  ms of Fuseki's CPU. The app's CPU barely depends on the query.
- **So at least half of a request's turnaround and Fuseki CPU, and nearly all its app CPU, is the request's.** At 8.2
  a page: about 2.4 ms of the app's 11–12 ms a page, and 1.5–2.5 ms of Fuseki's. Fewer requests, by combining or
  skipping queries, count for more than faster queries; stripping the comments before sending is the cheapest saving.
  The hubs, and contention (Fuseki spent 1.7–2.5 ms a query under load, not 0.5–0.8), may change the balance.

These five queries take 87% of Fuseki's logged query time under load (about 46,000 queries, 309 shapes); every other
shape is about 1% or less. P-24c ([#334](https://github.com/jclerman/browl/issues/334)) takes them up.

## Where the app's time goes

On-CPU flame graphs, by role: Fuseki on one core, [`prof-c1`](flame/prof-c1.svg), [`prof-c2`](flame/prof-c2.svg),
[`prof-c4`](flame/prof-c4.svg); Fuseki on 4 cores, [`fuseki4-prof-c1`](flame/fuseki4-prof-c1.svg),
[`c2`](flame/fuseki4-prof-c2.svg), [`c4`](flame/fuseki4-prof-c4.svg). Every thread, waiting or not:
[`idle-c1`](flame/idle-c1.svg), [`idle-c4`](flame/idle-c4.svg). `flame.py` prints each profile's inclusive and self
functions.

**The event loop by stage:** the share of its samples not waiting in `select`, so of its work.

| Stage | 1 client | 2 | 4 | 1 client, Fuseki 4 cores | 2 | 4 |
| --- | --- | --- | --- | --- | --- | --- |
| Fuseki client: building, sending and reading SPARQL requests (`browl/fuseki.py`, httpx, httpcore) | 42% | 44% | 42% | 44% | 42% | 40% |
| `static_url`: resolving and stat-ing static paths, and `url_for` | 20% | 17% | 17% | 16% | 16% | 17% |
| Jinja rendering | 17% | 12% | 12% | 14% | 15% | 13% |
| browl's page code (handlers, models) | 10% | 11% | 12% | 13% | 12% | 11% |
| HTTP server (uvicorn, h11) | 6% | 8% | 9% | 6% | 7% | 9% |
| The rest: SQLite on the loop, logging, the render workers' exchange and RSS check, Jinja's reload checks, parsing results | 6% | 8% | 8% | 8% | 8% | 10% |

- **The Fuseki client's cost is per request, not per byte.** Its samples are httpx's and httpcore's machinery
  (`AsyncClient.send` down to the socket's `write`, the connection pool's bookkeeping, and `quote_from_bytes`, which
  URL-encodes each query into the form body); parsing the results (`browl/rdf.py`) is under 1%. The axioms
  fragment's CONSTRUCTs (`fetch_fragment`, `browl/axioms.py`) are the most, then the Usage tab's (`usage_tab.py`) and
  the annotations' SELECTs (`annotations.py`).
- **`static_url` is a sixth of the event loop's work, for a value that doesn't change while the app runs.** Each call
  (`browl/static.py:46`) resolves the static directory and the file (`realpath`, with a `stat` a component),
  checks it's a file, stats it again for its version, and builds the URL with `request.url_for`, which raises and
  catches `NoMatchFound` in the routers before it finds the static mount. A whole page calls it 11 times
  (`base.html`). Caching the URL a path gives (keyed by the file's mtime and size, as `file_version` already is)
  would remove nearly all of it.
- **Jinja checks each template's mtime** (`auto_reload`, on by default: `browl/pages.py:410`), about 1% of the loop's
  work.
- **The render workers' RSS check** (`process_rss`, `browl/render.py:308`), which reads `/proc/<pid>/status` after
  every render, is 1–3%.
- **The render workers** use 13–22% of the core between them, 2.6–3.1 ms a page, mostly in the JVM.

### Reading the profiles

- **py-spy counts some waiting as running here.** Against `/proc`, it gives the event loop 0.52–0.67 cores, where
  `/proc` gives 0.37–0.45, and the thread pool 0.12–0.31, where `/proc` gives 0.07–0.12 (Fuseki on one core). The
  difference is waiting it didn't recognize: the loop in `EpollSelector.select`, idle pool threads in `_worker`, and
  threads waiting for the GIL. Hence the stage table leaves out `select`.
- **Profiling slows the app where it's the bottleneck:** at 1 client, 46 pages/s profiled against 57.4; with Fuseki on
  4 cores, 63 and 53 at 2 and 4 clients against 79 and 66. The render workers' CPU nearly doubles (py-spy stops each
  process to read it). Read the profiles for proportions, not speed.
- **The `idle` profiles** show the event loop waiting in `select` 53% of the time at 1 client and 37% at 4, with
  Fuseki on one core. Their other threads are almost all idle pool threads.

## What this suggests

1. **The thread pool, first:** it's what makes throughput fall past the peak when the app is the bottleneck. Decide
   between running short reads inline, one reader thread, and more processes. Measure each with this harness.
2. **Fewer requests to Fuseki a page:** each costs the app about 0.3 ms of CPU and Fuseki 0.2 ms before its query
   runs, at 8.2 a page. Strip the queries' comments; combine or skip queries. P-24c
   ([#334](https://github.com/jclerman/browl/issues/334)).
3. **Easy wins in the app** (each to be measured before and after): cache `static_url`'s result; turn off Jinja's
   `auto_reload` outside development; check the render workers' RSS less often than after every render.
4. **Fuseki on more than one core**, in a deployment: on one core it's the bottleneck from 2 clients, and its CPU per
   page grows with concurrency. Whether its query logging is worth its cost there is still to measure.

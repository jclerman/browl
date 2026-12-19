# Jena and Fuseki 6.2.0 → 6.4.0: performance and resources

Measures whether moving browl from Jena and Fuseki 6.2.0 (`main` at e1471b5) to 6.4.0 (branch `fuseki-6.4.0` at
c7de7b6) changes how fast browl loads ontologies and serves pages, or what Fuseki uses in memory. It also checks
whether `docker/fuseki/jetty.xml`, S-6's workaround for Jena [GH-4084](https://github.com/apache/jena/issues/4084)
(fixed in 6.3.0), can be dropped on 6.4.0. The only change between the two commits is the version pins and SHA-512s
in `Dockerfile` (`JENA_VERSION`, the app image's Jena tools: the TDB2 loader) and `docker/fuseki/Dockerfile`
(`FUSEKI_VERSION`).

## Conclusion

- **No change in what browl does with Fuseki.** Loads, page throughput and latency, and Fuseki's memory at idle and
  under page load are the same on 6.2.0 and 6.4.0 within the run-to-run spread, on Uberon and NCBITaxon, with no
  errors and no OOM, and no `System.gc()` calls under page load (each load had 0 or 1, on both versions).
  - Loads: NCBITaxon, upload to ready 606–629 s (6.2.0) against 597–623 s (6.4.0), and every step within about 10%:
    the TDB2 loader (`tdb2.tdbloader`, from the app image's Jena) 92–93 s against 91–94 s, registering the store about
    2 s, and each pre-caching hook's bulk queries. Uberon, 29–33 s against 29–31 s. The stores are the same size.
  - Pages through the app, page cache off, median pages/s at 1 / 4 / 16 clients: Uberon 54.9 / 78.9 / 67.0 against
    54.0 / 80.8 / 68.1 (3 runs each); NCBITaxon 47.6 / 69.1 / 49.0 against 50.3 / 67.8 / 47.0 (5 runs each). Every
    range overlaps.
- **One difference: on 6.4.0, Fuseki's heap grows larger during NCBITaxon's bulk queries, and Caffeine 3.3.1 is the
  cause.** With browl's 1 GiB heap, S-4's two bulk queries took Fuseki's anonymous memory to 1,202–1,308 MiB, against
  852–978 MiB on 6.2.0 (about +35%), and G1 committed most or all of the heap. The queries ran as fast.
  - It isn't more live data: a class histogram during the dictionary query shows the same live objects on both (296 and
    282 MB, nearly all TDB2's node-table cache). It's garbage in the old generation. 6.4.0 allocates as much as 6.2.0
    (about 8 GB during the dictionary query) but promotes 2.35 times as much of it to the old generation (981 against
    417 MiB), where it dies. JFR's promotion events name the same classes on both, about 2.4 times as much on 6.4.0:
    the node-table cache's entries (Caffeine's `PSMS` nodes, `ConcurrentHashMap$Node`, `NodeId`, `byte[]`, `String`,
    `LiteralLabel`, `Node_URI`).
  - Jena 6.2.0 bundles Caffeine 3.2.4 and 6.4.0 bundles 3.3.1, both unrelocated in `fuseki-server.jar`. 6.4.0 with
    Caffeine 3.2.4 in place of 3.3.1 is back to 6.2.0's figures: peak anon 835–842 MiB, largest heap after a pause
    384–406 MiB (6.2.0: 382–394; 6.4.0: 699–706), same query times, no errors.
  - It doesn't shrink the headroom that matters: both versions complete the bulk queries at every heap down to
    `-Xmx384m`, at the same speed (6.4.0 needs more full collections there: 30 against 7). With 1 GiB, G1 simply uses
    more of the room it has. But Fuseki's container peak rises by about 0.3 GiB on NCBITaxon while it runs bulk
    queries outside a load (during browl's own loads the peak was the same, 1.23–1.27 GiB on both), so the "heap plus
    0.5 GiB" budget has less slack than on 6.2.0.
- **jetty.xml can be dropped on 6.4.0.** Without it (Fuseki's own `--port` setup), with or without browl's 128 MB
  direct-memory cap, Fuseki's memory under 16-client load is the same as with it (351–373 MiB on NCBITaxon, 366–430 MiB
  on Uberon), it makes no `System.gc()` calls, its direct buffers hold 14–18 MiB, and it serves pages and bulk queries as
  fast. Jena's fix for GH-4084 (6.3.0) does what the jetty.xml did; the 2.6 GiB of churned direct buffers S-6 measured
  on 6.2.0 without it is gone. Keeping `-XX:MaxDirectMemorySize=128m` costs nothing and still bounds direct memory.
- **Java 25 for Fuseki is a candidate for later, not part of this change**: on 6.4.0 it serves Fuseki's pages and bulk
  queries the same or up to 10% faster, with the same memory, and browl's pages the same; compact object headers
  (`-XX:+UseCompactObjectHeaders`) lower the bulk queries' peak by about 6% (1,184–1,225 MiB). It doesn't undo
  Caffeine 3.3.1's larger bulk-query heap.

## Setup

- Host: Apple M3 Pro, 12 CPUs, 36 GB, macOS 15. Docker Desktop (engine 29.9.3), its VM given 12 CPUs and 7.65 GiB.
- Measured 2026-12-18, 12:55–17:12 Pacific. The host was busy throughout: its load average (`sysctl vm.loadavg`,
  recorded before and after each run) was 3.7–16.8, mostly 6–12, from backups (Arq), Spotlight and media analysis, the
  IDE and browsers. The developer's own browl stack (Compose project `browl`) ran alongside, idle (under 1% CPU in
  `docker stats`). One S-6 run recreated and measured its Fuseki by mistake (below, after the Fuseki-alone table);
  that run is dropped, and the container was restored afterwards.
- Images: built from clean exports of each commit (`git archive`), as P-21 did, so the checkout's edits couldn't leak
  in: `browl-jena62-*` (version 0.2.1.post21.dev0+ge1471b5) and `browl-jena64-*` (0.2.1.post22.dev0+gc7de7b6). Their
  Jena was checked: Fuseki reports 6.2.0 and 6.4.0, and the app images' `/opt/jena/lib` holds `jena-tdb2-6.2.0.jar` and
  `jena-tdb2-6.4.0.jar`.
- Stacks: one Compose project per version and ontology (`browl-j62-ub`, `browl-j62-nc`, `browl-j64-ub`,
  `browl-j64-nc`; [`stack.sh`](stack.sh)), the repo's compose file with browl's defaults: sign-in off, the page cache
  off (`PAGE_CACHE_SIZE=0`, so every page reaches Fuseki), one uvicorn process with 3 render workers, Fuseki with a 1 GiB
  heap, `-XX:MaxDirectMemorySize=128m` and the image's jetty.xml (S-6's recommended `pool` setting), plus a GC log so
  `System.gc()` calls can be counted. Only one stack ran at a time; the others were stopped.
- Ontologies: Uberon 2026-11-05 (`research/S-1/data/downloads/uberon.owl`, 1,167,135 triples) and NCBITaxon 2026-11-09
  (`research/S-3/data/ncbitaxon.owl`, 2.1 GB RDF/XML, 3,025,067 entity pages).

## Method

- **Loads** ([`load.sh`](load.sh), [`loads.sh`](loads.sh)): through the admin upload with no reasoner, as P-21's
  `load.sh`, then waiting for the usage table's background build. The job's stage times (P-21's `job.py`); each step
  inside a stage from the job's progress records ([`jobwatch.py`](jobwatch.py), polled every 0.25 s; browl records
  progress at most every 2 s, so steps are timed to about 2 s); the store's size; and each container's cgroup `anon`
  memory and CPU about every 3 s ([`sample.sh`](sample.sh)). Uberon: 4 loads per version, NCBITaxon 2, each
  interleaved 6.2, 6.4, 6.2, 6.4 (of the first four Uberon loads only `ub-64-2` has step records: the first version
  of `load.sh` lost them). The loader is Jena's `tdb2.tdbloader` from the app image (not `xloader`, which P-8
  found slower), inside the `loading` stage, which also registers the store with Fuseki and counts its triples through
  it. Pre-caching runs the bulk SPARQL queries, one hook at a time.
- **Pages** ([`pages.sh`](pages.sh), [`page-runs.sh`](page-runs.sh)): P-21's `loadgen.py` and workload (80% Overview,
  20% Usage tab, Zipf α = 0.8 over all entities ranked by usage count), in a container of the stack's app image on its
  network. Each run recreates the stack's containers (fresh JVMs and caches), warms up with 30 s from 8 clients, then
  measures 1, 4 and 16 clients, 15 s of warm-up and 60 s measured each. Uberon: three runs per version,
  interleaved 6.2, 6.4, 6.2, 6.4, 6.2, 6.4; NCBITaxon: five, the first three pairs in that order and two more
  pairs as 6.4, 6.2. Fuseki's `anon` memory and both containers' CPU are sampled through each
  point; its `System.gc()` count and the host load average are recorded before and after each run. NCBITaxon's entity
  list comes from P-21's `entities.py` on the loaded stack (177 MB, not committed).
- **What reaches Fuseki.** An entity's Overview queries it for the entity's triples, annotations and axioms; the Usage
  tab queries it for each listed usage's triples (`sparql/usage-*.rq`, `declaration-types.rq`), though the list and
  counts come from the usage table in SQLite. The class trees, search and autocomplete are served from SQLite tables
  built at load (pre-caching), so they reach Fuseki only through the load's bulk queries; an individual's tree
  queries its types. So P-21's two page kinds cover what browl asks of Fuseki per request, and the loads cover the bulk
  queries.
- **Fuseki's memory** ([`s6.sh`](s6.sh)): S-6's `run.sh`, run on these stacks through its new `S6_*` variables
  (which it now requires; see below) with the app stopped: the VM's page cache emptied, Fuseki recreated with the
  setting, then idle, P-3's four queries per page from 1 and 16 clients (60 s each), and S-4's two bulk queries (the
  name dictionary and
  all named subclass edges), with cgroup memory sampled every second or so, NMT summaries (idle, 45 s into the 16-client
  load, after the bulk queries) and the GC log's `System.gc()` count. Settings: `pool` (browl's: jetty.xml,
  `-XX:MaxDirectMemorySize=128m`) on both versions; on 6.4.0 only, `nojetty` (Fuseki's own server setup, `--port`
  instead of `--jetty`, with browl's 128 MB direct-memory cap) and `default` (Fuseki's own setup and no cap, S-6's
  `default` arm). Two runs per setting on NCBITaxon, interleaved (6.2 pool, 6.4 pool, 6.4 nojetty, 6.4 default, then
  6.2 pool, 6.4 pool, 6.4 nojetty), one on Uberon (two of `default`, below). Emptying the page cache affects the
  whole VM, so the developer's idle stack also lost its cached pages. One run, `ub-64-default-1`, was dropped: it
  measured the developer's own Fuseki, not a test stack, and recreated that container with its setting (below, after
  the Fuseki-alone table). `run.sh` now refuses to run unless `S6_COMPOSE` names a Compose project other than
  `browl`, and `s6.sh` checks its project too.
- **Heap pressure and what the heap holds**: the `pool` setting with a 768 MiB heap on NCBITaxon, one run per version
  (`pool768` in `s6.sh`); and, in a separate run per version, a class histogram of Fuseki's live objects 20 s into the
  dictionary query ([`hist.sh`](hist.sh); `jcmd GC.class_histogram` forces a full GC first). GC pauses are counted by
  kind from the GC log; "max heap after a pause" is the largest heap occupancy any pause left, which includes old-gen
  garbage that mixed collections haven't reclaimed yet, so it bounds the live data from above.
- **Bulk queries alone** ([`bulk.sh`](bulk.sh)): S-4's two queries on NCBITaxon with nothing before them, the VM's page
  cache emptied and Fuseki recreated with browl's setting and a given heap, its anon memory sampled every second. Used
  for: the heap floor (640, 512 and 384 MiB, both versions, stopping at 384); one run per version at 1 GiB with JFR
  (`settings=profile`, which records allocation samples and promotions) and `-Xlog:gc+age=trace,gc+heap=debug`, from
  which the bytes promoted to the old generation are the growth of its regions over each young pause; and the
  Caffeine test, two interleaved rounds of 6.2.0, 6.4.0, and 6.4.0 with Caffeine 3.2.4. That variant
  (`browl-jena64caf-fuseki`, built in a scratch directory, not committed) deletes Caffeine from a copy of 6.4.0's
  `fuseki-server.jar` (`zip -d … 'com/github/benmanes/caffeine/*'`) and puts Maven Central's `caffeine-3.2.4.jar` on
  the classpath. `-Xlog:class+load` confirmed that every Caffeine class loaded from that jar, and Fuseki logged no
  `NoSuchMethodError` or other linkage error. Which Caffeine each Jena bundles was checked class by class against Maven
  Central's jars: 6.2.0's 718 classes are 3.2.4's, byte for byte, and 6.4.0's 801 are 3.3.1's.
- **Java 25** (a candidate, not this change): the branch's Fuseki image with `openjdk-25-jre-headless` (Debian trixie's
  25.0.5.1+2-1~deb13u1) in place of `openjdk-21-jre-headless`, built from a copy of `docker/fuseki` with that one line
  changed (`browl-jena64j25-fuseki`, not committed), and S-6's jcmd image likewise (`browl-s6-jcmd25`), passed in with
  `FUSEKI_IMAGE` and `S6_JCMD_IMAGE`. The same S-6 runs on NCBITaxon, two each with and without compact object headers
  (`poolcoh`); and one app-level Uberon page run. The 6.2.0 and 6.4.0 images both have Debian's OpenJDK
  21.0.13.1+2-1~deb13u1 (`dpkg -l`, `java -version`), and on this VM both JDKs select G1.

## Results

`summary.py` prints these tables from the committed `data/`, all but the promotion table, which comes from the JFR
recordings and detailed GC logs (not committed). Memory is MiB; "anon" is the cgroup's anonymous memory, not
`docker stats`, which counts the store's mapped pages (S-6).

### Loads

Each load's stage times (s), the store's size, each container's peak anon memory while it ran, and Fuseki's
`System.gc()` count since its container started (the first loads in each stack started fresh; the others' include the
loads before them in the same container).

| load | uploading | imports | loading | pre-caching | upload → ready | → usage table | store MB | peak anon MiB: app / sandbox / Fuseki | System.gc() | host load before |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| nc-62-1 | 11.8 | 26.2 | 92.5 | 474.9 | 606.0 | 899.6 | 3738 | 2,681 / 49 / 1,227 | 0 | 8.00 |
| nc-64-1 | 12.5 | 29.7 | 94.1 | 486.5 | 623.1 | 903.6 | 3739 | 2,665 / 49 / 1,255 | 0 | 5.42 |
| nc-62-2 | 12.6 | 28.9 | 92.6 | 494.1 | 628.5 | 933.1 | 3739 | 2,686 / 49 / 1,266 | 1 | 3.74 |
| nc-64-2 | 13.2 | 28.3 | 91.2 | 463.2 | 596.7 | 883.7 | 3740 | 2,740 / 49 / 1,233 | 1 | 10.63 |
| ub-62-1 | 0.7 | 2.1 | 7.4 | 22.4 | 32.8 | 41.5 | 178 | 1,405 / 47 / 552 | 0 | 8.22 |
| ub-64-1 | 0.6 | 2.1 | 7.1 | 20.1 | 30.0 | 38.8 | 178 | 1,804 / 49 / 528 | 1 | 8.45 |
| ub-62-2 | 0.6 | 2.1 | 6.2 | 20.3 | 29.9 | 37.6 | 178 | 1,267 / 47 / 534 | 1 | 15.60 |
| ub-64-2 | 0.6 | 2.1 | 5.9 | 19.9 | 28.7 | 37.5 | 178 | 1,159 / 49 / 661 | 1 | 16.17 |
| ub-62-3 | 0.5 | 1.8 | 6.1 | 20.9 | 30.2 | 37.9 | 178 | 1,205 / 49 / 575 | 1 | 7.80 |
| ub-64-3 | 0.6 | 1.9 | 7.3 | 21.1 | 31.2 | 38.9 | 178 | 1,729 / 47 / 602 | 1 | 6.45 |
| ub-62-4 | 0.5 | 2.0 | 6.3 | 19.7 | 28.8 | 38.8 | 178 | 1,245 / 49 / 692 | 1 | 6.83 |
| ub-64-4 | 0.6 | 1.8 | 5.9 | 20.7 | 30.1 | 37.8 | 178 | 1,266 / 49 / 627 | 1 | 6.32 |

Each NCBITaxon step, the median of the two loads per version and their range, seconds (steps are timed to about 2 s):

| step | 6.2.0 | 6.4.0 |
| --- | --- | --- |
| uploading | 12.2 [11.9–12.6] | 13.0 [12.6–13.4] |
| imports | 0.9 [0.2–1.5] | 1.1 [0.8–1.5] |
| imports: Parsing the uploaded file | 26.7 [25.9–27.5] | 27.9 [27.7–28.2] |
| loading | 1.6 [1.3–2.0] | 1.3 [0.8–1.8] |
| loading: Adding triples | 2.0 [1.8–2.3] | 2.0 [2.0–2.0] |
| loading: Added N of N triples (N%) | 52.9 [49.7–56.1] | 54.1 [52.6–55.5] |
| loading: Writing the primary index | 2.0 [2.0–2.0] | 2.0 [2.0–2.0] |
| loading: Indexed N of N triples (N%) | 26.0 [23.9–28.0] | 24.9 [24.0–25.8] |
| loading: Counting the new store's triples | 4.0 [3.5–4.5] | 4.3 [3.8–4.8] |
| loading: Opening the new store in Fuseki | 2.0 [2.0–2.0] | 2.0 [2.0–2.0] |
| loading: Counting the triples Fuseki serves | 2.0 [2.0–2.0] | 2.0 [2.0–2.0] |
| pre-caching: Reading the ontology's header | 2.0 [2.0–2.0] | 2.0 [2.0–2.0] |
| pre-caching: entities | 30.2 [30.1–30.2] | 32.2 [32.2–32.2] |
| pre-caching: names | 71.3 [68.3–74.3] | 63.2 [62.2–64.3] |
| pre-caching: members | 2.0 | 1.8 |
| pre-caching: annotation_values | 150.4 [146.3–154.5] | 152.4 [146.3–158.6] |
| pre-caching: search | 109.2 [104.2–114.1] | 111.0 [108.1–113.9] |
| pre-caching: hierarchies | 53.0 [52.0–54.0] | 49.3 [46.3–52.3] |
| pre-caching: owner_map | 51.0 [48.6–53.4] | 49.7 [48.7–50.8] |
| pre-caching: axiom_counts | 16.0 [16.0–16.1] | 12.9 [11.9–14.0] |
| pre-caching: Finishing the database | 0.5 [0.5–0.5] | 1.3 [1.0–1.5] |
| usage table (background, after ready) | 298.5 [293.4–303.5] | 283.6 [280.4–286.9] |

- Every step overlaps or is within about 10% across versions; none moves the same way in both pairs by more than the
  pairs differ among themselves. The loader (`Added …` and `Indexed …` triples) takes 52–56 s and 24–28 s on both.
- Uberon's steps are mostly under the 2 s resolution; its longest, the `owner_map` hook, takes 10 s on both, and the
  usage table's background build 8–9 s.
- The app's peak (about 2.7 GiB on NCBITaxon, 1.2–1.8 GiB on Uberon) is the same on both versions; only the loader
  in it is Jena's.

### Pages through the app

Median of the runs and their range; latency in ms; CPU in % of one core, the mean over each point's 60 s; Fuseki's
peak anon memory over each point. Usage ranking, α = 0.8, page cache off. 0 errors and 0 `System.gc()` calls in every
run.

Uberon:

| ranking | clients | version | runs | pages/s | p50 ms | p95 ms | p99 ms | app CPU % | Fuseki CPU % | Fuseki peak anon MiB | errors |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| usage | 1 | 6.2.0 | 3 | 54.9 [52.3–56.1] | 14.0 [13.9–14.7] | 41.5 [38.3–42.7] | 74.0 [68.2–75.3] | 86 [83–90] | 74 [71–76] | 550 [542–572] | 0 |
| usage | 1 | 6.4.0 | 3 | 54.0 [50.1–55.7] | 14.2 [14.1–14.8] | 44.0 [38.5–46.7] | 75.3 [70.3–88.5] | 84 [83–86] | 75 [74–79] | 519 [506–637] | 0 |
| usage | 1 | 6.4.0, Fuseki on Java 25 | 1 | 54.8 | 13.6 | 45.2 | 75.6 | 85 | 67 | 588 | 0 |
| usage | 4 | 6.2.0 | 3 | 78.9 [78.0–81.0] | 44.2 [44.2–45.3] | 98.1 [90.1–99.1] | 151.2 [131.7–165.3] | 158 [156–159] | 119 [116–123] | 572 [571–579] | 0 |
| usage | 4 | 6.4.0 | 3 | 80.8 [75.5–82.4] | 43.9 [43.1–45.1] | 92.0 [88.7–107.1] | 142.6 [130.2–168.9] | 158 [158–161] | 130 [124–134] | 538 [522–638] | 0 |
| usage | 4 | 6.4.0, Fuseki on Java 25 | 1 | 82.4 | 42.6 | 90.0 | 141.6 | 160 | 117 | 588 | 0 |
| usage | 16 | 6.2.0 | 3 | 67.0 [64.4–68.3] | 225.9 [224.9–236.5] | 352.7 [337.4–376.9] | 540.2 [418.6–545.9] | 173 [171–176] | 122 [120–124] | 589 [584–593] | 0 |
| usage | 16 | 6.4.0 | 3 | 68.1 [66.8–70.0] | 227.4 [220.0–227.8] | 338.9 [331.3–364.0] | 432.2 [422.7–493.0] | 173 [173–177] | 117 [116–124] | 595 [552–649] | 0 |
| usage | 16 | 6.4.0, Fuseki on Java 25 | 1 | 71.0 | 216.9 | 331.2 | 412.0 | 168 | 122 | 624 | 0 |

NCBITaxon:

| ranking | clients | version | runs | pages/s | p50 ms | p95 ms | p99 ms | app CPU % | Fuseki CPU % | Fuseki peak anon MiB | errors |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| usage | 1 | 6.2.0 | 5 | 47.6 [44.5–50.8] | 13.7 [13.0–14.2] | 59.6 [49.4–69.1] | 112.1 [91.2–120.9] | 78 [75–87] | 64 [61–73] | 606 [558–623] | 0 |
| usage | 1 | 6.4.0 | 5 | 50.3 [44.1–53.3] | 13.4 [12.2–14.5] | 54.3 [49.7–59.2] | 105.7 [88.6–121.7] | 83 [79–88] | 68 [57–81] | 622 [618–662] | 0 |
| usage | 4 | 6.2.0 | 5 | 69.1 [63.0–72.4] | 42.1 [39.6–47.4] | 152.1 [148.0–158.6] | 233.1 [207.3–260.9] | 151 [148–156] | 102 [93–107] | 670 [629–692] | 0 |
| usage | 4 | 6.4.0 | 5 | 67.8 [62.4–77.3] | 45.8 [37.8–48.7] | 144.6 [139.0–159.7] | 205.8 [192.9–238.3] | 150 [148–153] | 95 [94–101] | 691 [675–719] | 0 |
| usage | 16 | 6.2.0 | 5 | 49.0 [45.2–50.6] | 286.7 [269.0–313.1] | 686.3 [675.2–712.7] | 1028.0 [968.1–1051.2] | 188 [180–198] | 78 [68–87] | 693 [648–714] | 0 |
| usage | 16 | 6.4.0 | 5 | 47.0 [44.2–48.9] | 306.9 [274.8–313.9] | 720.4 [660.6–745.2] | 1012.9 [973.7–1094.8] | 180 [177–185] | 82 [77–84] | 703 [690–733] | 0 |

- **No difference beyond the spread**, at any client count, on either ontology. The repeats of one version differ as
  much as the two versions do (NCBITaxon at 4 clients: 63–72 against 62–77 pages/s).
- As in P-21, the app's one uvicorn process is the bottleneck (about 150–190% CPU from 4 clients on), and Fuseki uses
  0.6–1.3 cores. NCBITaxon's pages cost more than Uberon's at 16 clients (p95 about 700 ms against 350 ms) on both
  versions.
- One run with Fuseki on Java 25 (the app on Java 21) is within or just above 6.4.0's range on Java 21.

Host load average before / after each run, and Fuseki's `System.gc()` calls during it:

| run | host load before / after | System.gc() during the run |
| --- | --- | --- |
| ub-64-quick | 16.15 / 13.50 | 0 |
| ub-62-quick | 12.66 / 12.72 | 0 |
| ub-62-r1 | 12.98 / 11.17 | 0 |
| ub-64-r1 | 11.14 / 6.26 | 0 |
| ub-62-r2 | 12.27 / 7.67 | 0 |
| ub-64-r2 | 9.69 / 6.65 | 0 |
| ub-62-r3 | 5.82 / 9.11 | 0 |
| ub-64-r3 | 9.49 / 9.46 | 0 |
| nc-62-r1 | 8.78 / 6.41 | 0 |
| nc-64-r1 | 6.51 / 8.76 | 0 |
| nc-62-r2 | 9.18 / 8.98 | 0 |
| nc-64-r2 | 9.98 / 12.89 | 0 |
| nc-62-r3 | 16.72 / 13.39 | 0 |
| nc-64-r3 | 8.65 / 7.26 | 0 |
| nc-64-r4 | 15.30 / 19.08 | 0 |
| nc-62-r4 | 19.65 / 11.08 | 0 |
| nc-64-r5 | 8.20 / 6.64 | 0 |
| nc-62-r5 | 6.57 / 11.18 | 0 |
| ub-64j25-r1 | 13.53 / 8.33 | 0 |

### Fuseki alone (S-6)

Anon memory: median (max) per phase. Pages/s are P-3's four queries per page, straight to Fuseki. GC pauses from the
GC log: young (normal, concurrent start, prepare mixed) / mixed / full / `System.gc()`. "Max heap after a pause" bounds
the live data from above (it includes old-generation garbage not yet collected).

| run | anon MiB, median (max): idle | 1 client | 16 clients | bulk | pages/s 1 / 16 | bulk s: dictionary, edges | GC pauses: young / mixed / full / System.gc() | max heap after a pause MiB | NMT heap after bulk MiB |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| nc-62-pool-1 | 187 (187) | 313 (315) | 370 (373) | 921 (962) | 534 / 847 | 42, 18 | 931 / 27 / 0 / 0 | 385 | 653 |
| nc-62-pool-2 | 174 (174) | 302 (307) | 346 (351) | 935 (978) | 477 / 781 | 44, 20 | 950 / 27 / 0 / 0 | 388 | 674 |
| nc-62-pool768-1 | 179 (179) | 348 (353) | 374 (378) | 913 (938) | 471 / 794 | 47, 20 | 589 / 27 / 0 / 0 | 382 | 652 |
| nc-64-default-1 | 183 (183) | 333 (338) | 373 (376) | 1,272 (1,359) | 451 / 757 | 41, 20 | 800 / 30 / 0 / 0 | 744 | 1,024 |
| nc-64-nojetty-1 | 175 (177) | 287 (324) | 351 (358) | 1,253 (1,319) | 482 / 764 | 40, 19 | 807 / 37 / 0 / 0 | 738 | 1,024 |
| nc-64-nojetty-2 | 175 (177) | 318 (328) | 371 (374) | 1,257 (1,332) | 484 / 812 | 38, 21 | 849 / 30 / 0 / 0 | 744 | 1,024 |
| nc-64-pool-1 | 188 (190) | 318 (321) | 371 (373) | 1,229 (1,275) | 464 / 788 | 39, 19 | 843 / 34 / 0 / 0 | 626 | 964 |
| nc-64-pool-2 | 171 (173) | 294 (300) | 357 (359) | 1,239 (1,308) | 495 / 800 | 38, 20 | 899 / 30 / 0 / 0 | 743 | 1,024 |
| nc-64-pool768-1 | 184 (184) | 319 (352) | 380 (392) | 1,067 (1,072) | 442 / 773 | 41, 19 | 616 / 54 / 0 / 0 | 584 | 768 |
| nc-64j25-pool-1 | 177 (181) | 337 (340) | 386 (392) | 1,169 (1,285) | 543 / 885 | 34, 17 | 915 / 49 / 0 / 0 | 618 | 952 |
| nc-64j25-pool-2 | 192 (192) | 324 (327) | 374 (375) | 1,214 (1,298) | 490 / 796 | 37, 18 | 828 / 47 / 0 / 0 | 626 | 965 |
| nc-64j25-poolcoh-1 | 184 (186) | 326 (329) | 375 (382) | 1,136 (1,184) | 504 / 836 | 34, 18 | 797 / 49 / 0 / 0 | 565 | 870 |
| nc-64j25-poolcoh-2 | 186 (186) | 332 (334) | 377 (378) | 1,141 (1,225) | 531 / 878 | 34, 19 | 853 / 52 / 0 / 0 | 588 | 907 |
| ub-62-pool-1 | 184 (186) | 348 (351) | 382 (406) | 436 (436) | 500 / 795 | 1, 0 | 704 / 13 / 0 / 0 | 92 | 172 |
| ub-64-default-2 | 189 (191) | 340 (343) | 418 (428) | — | 547 / 865 | 1, 0 | 685 / 21 / 0 / 0 | 97 | 162 |
| ub-64-default-3 | 180 (182) | 371 (375) | 430 (434) | — | 556 / 855 | 1, 0 | 654 / 14 / 0 / 0 | 95 | 188 |
| ub-64-nojetty-1 | 177 (177) | 317 (341) | 366 (378) | — | 506 / 831 | 1, 0 | 739 / 19 / 0 / 0 | 97 | 157 |
| ub-64-pool-1 | 181 (183) | 360 (363) | 410 (426) | — | 514 / 837 | 1, 0 | 688 / 9 / 0 / 0 | 94 | 178 |

Uberon's `default` arm has runs 2 and 3 only. Run 1's results were overwritten by a second run that a script error
started straight after it (bash re-read `s6.sh` after it had been edited while running). That second run lacked this
comparison's variables, so S-6's `run.sh` fell back to its defaults and recreated and measured the developer's own
Fuseki (Compose project `browl`) instead. Neither run is reported, and run 1's files were removed. Runs 2 and 3 are
reruns into fresh files.

- **Idle and under page load the versions are the same**: on NCBITaxon 171–188 MiB idle and 346–386 MiB at 16 clients
  in every setting and both versions, with direct buffers ("Other" in NMT) at 14–20 MiB. Direct page throughput
  overlaps (6.2.0: 477–534 / 781–847 pages/s at 1 / 16 clients; 6.4.0: 464–495 / 788–800).
- **Bulk queries**: 6.4.0's peak anon is 1,229–1,308 MiB against 6.2.0's 962–978, and its committed heap after them
  964–1,024 MiB against 653–690; the queries take 38–39 s and 19–20 s against 42–44 s and 18–20 s.
- **Without jetty.xml** (`nojetty`, with the 128 MB cap; `default`, without): NCBITaxon 351–373 MiB at 16 clients, no
  `System.gc()`, 482–484 / 764–812 pages/s; Uberon 366 MiB (`nojetty`) and 418–430 MiB (`default`), against 410 MiB with
  jetty.xml. Uberon's 16-client figure varies by 60 MiB between runs of one setting, so the arms are the same. On
  6.2.0 S-6 measured 2.6 GiB and about 1,000 `System.gc()` calls without the jetty.xml.
- **Heap at 768 MiB** (`pool768`): both pass, at the same speed. 6.4.0 does twice the mixed collections (54 against
  27) and no full GC.
- **Java 25**: about the same; compact object headers save about 6% at the bulk peak and 50–100 MiB of committed heap.

### What the extra heap is

Class histograms of live objects 20 s into the dictionary query (`data/s6/nc-6x-hist.histo-top50.txt`; the full
histogram forces a full GC first): 296 MB live on 6.2.0, 282 MB on 6.4.0, with the same top classes at the same sizes:
TDB2's node-table cache, about 1.2 M each of Caffeine `PSMS` cache nodes (38.7 MB on both), `ConcurrentHashMap$Node`
(39.4 MB), `NodeId` (37.9 / 35.2 MB), `byte[]` (71.7 / 66.5 MB), `String`, `LiteralLabel`, `Node_Literal` and
`Node_URI`. No Jetty buffers; 1–3 humongous allocations per run on both. Before the histogram's full GC, the heap held
553 MB (6.2.0) and 648 MB (6.4.0), of 626 and 890 MB committed.

Promotion during the bulk queries (1 GiB, one run each; from `-Xlog:gc+age=trace,gc+heap=debug` and JFR, files kept
outside the repo):

| | 6.2.0 | 6.4.0 |
| --- | --- | --- |
| dictionary query: allocated in eden / promoted to old, MiB | 8,239 / 417 | 7,890 / 981 |
| edges query: promoted, MiB | 173 | 321 |
| old-generation regions at most (1 MiB each) | 338 | 643 |
| survivor space at most, MiB | 32–36 | 45–52 |
| age at promotion | mostly 1, some up to 6 | almost only 0–1 |

- **Promoted, by class** (JFR `PromoteObjectInNewPLAB` / `OutsidePLAB` events, weighted by PLAB size, so coarse but
  comparable): the same classes in the same order, about 2.4 times as much on 6.4.0: `ConcurrentHashMap$Node` 255 →
  620 MiB, `byte[]` 232 → 509, Caffeine `PSMS` 175 → 488, `NodeId` 126 → 307, `String` 92 → 218, `LiteralLabel` 69 →
  168, `Node_URI` and `Node_Literal` 63 → 140. These are the node-table cache's entries: on 6.4.0 more of them survive a
  young collection before they're evicted, so they die in the old generation, where only mixed collections reclaim them.
- **Allocation sites** (`jfr view allocation-by-site`) are nearly the same: Caffeine's `evictEntry` (6%) and
  `PSMS.newNode` (5–6%), `NodeId.createRaw` (5%), Thrift decoding of the node table, `ConcurrentHashMap.putVal`. 6.4.0
  adds `ConcurrentHashMap.compute` (5%) and `ConcurrentHashMap$ReservationNode` (4%) in Caffeine 3.3.1's write path, and
  `PSMS.newNode` has another signature.

### Bulk queries alone: heap floor and Caffeine

| run | heap | complete | dictionary, edges s | GC pauses: young / mixed / full | max heap after a pause MiB | peak anon MiB | OOM, restarts |
| --- | --- | --- | --- | --- | --- | --- | --- |
| nc-62-heap640 | 640m | yes | 40.5, 19.4 | 59 / 29 / 2 | 640 | 837 | no, 0 |
| nc-64-heap640 | 640m | yes | 38.6, 19.8 | 61 / 55 / 1 | 640 | 822 | no, 0 |
| nc-62-heap512 | 512m | yes | 38.0, 19.0 | 79 / 37 / 5 | 512 | 711 | no, 0 |
| nc-64-heap512 | 512m | yes | 36.7, 19.7 | 93 / 55 / 12 | 512 | 714 | no, 0 |
| nc-62-heap384 | 384m | yes | 38.4, 19.6 | 189 / 91 / 7 | 383 | 564 | no, 0 |
| nc-64-heap384 | 384m | yes | 38.3, 20.3 | 187 / 100 / 30 | 383 | 590 | no, 0 |
| nc-62-jfr | 1g | yes | 41.6, 19.3 | 59 / 29 / 0 | 391 | 848 | no, 0 |
| nc-64-jfr | 1g | yes | 42.2, 20.0 | 52 / 31 / 0 | 706 | 1,223 | no, 0 |
| nc-62-bulk1g-1 | 1g | yes | 39.6, 20.0 | 58 / 31 / 0 | 382 | 852 | no, 0 |
| nc-64-bulk1g-1 | 1g | yes | 39.7, 19.3 | 50 / 34 / 0 | 699 | 1,202 | no, 0 |
| nc-64caf-bulk1g-1 | 1g | yes | 38.1, 18.5 | 56 / 29 / 0 | 384 | 842 | no, 0 |
| nc-62-bulk1g-2 | 1g | yes | 37.9, 18.5 | 55 / 29 / 0 | 394 | 898 | no, 0 |
| nc-64-bulk1g-2 | 1g | yes | 36.9, 18.7 | 50 / 35 / 0 | 706 | 1,231 | no, 0 |
| nc-64caf-bulk1g-2 | 1g | yes | 37.5, 18.2 | 60 / 27 / 0 | 406 | 835 | no, 0 |

- **Heap floor**: both versions complete both queries at 640, 512 and 384 MiB, at the same speed, without OOM. Below
  1 GiB 6.4.0 does more full collections (12 against 5 at 512 MiB, 30 against 7 at 384 MiB) and more mixed ones. The
  live data (about 290 MB) fits in 384 MiB on both; the floor wasn't sought below that.
- **Caffeine**: with 3.2.4, 6.4.0's bulk peak (835–842 MiB) and largest heap after a pause (384–406 MiB) are 6.2.0's
  (852–898, 382–394), against 1,202–1,231 and 699–706 MiB with its own 3.3.1; the query times and GC counts are the
  same. Which change in Caffeine 3.3 does this wasn't traced; the allocation sites above point at its write path. A
  likely candidate, untested here, is 3.3.0's new adaptive climber, which sizes the cache's admission window
  ([ben-manes/caffeine#1995](https://github.com/ben-manes/caffeine/issues/1995)): a window that keeps new entries
  longer would let more of them survive a young collection before eviction, during a scan-like query that touches
  each node about once.

## Reproducing

From the repo's root. The ontology files are S-1's and S-3's (see their READMEs). Each script stops the comparison's
other stacks before it starts one; none touches other Compose projects.

```sh
S=/some/scratch
mkdir -p $S/src62 $S/src64
git archive e1471b5 | tar -x -C $S/src62
git archive c7de7b6 | tar -x -C $S/src64
export BROWL_SRC62=$S/src62 BROWL_SRC64=$S/src64
BROWL_VERSION=0.2.1.post21.dev0+ge1471b5 research/jena-6.4.0/stack.sh 62 ub build
BROWL_VERSION=0.2.1.post22.dev0+gc7de7b6 research/jena-6.4.0/stack.sh 64 ub build
docker build -f research/S-6/Dockerfile.jcmd -t browl-s6-jcmd research/S-6

# Loads (each leaves its stack loaded), then NCBITaxon's entity list for the page runs.
J=research/jena-6.4.0
$J/loads.sh 62:ub:ub-62-1 64:ub:ub-64-1 62:ub:ub-62-2 64:ub:ub-64-2 62:ub:ub-62-3 64:ub:ub-64-3 62:ub:ub-62-4 64:ub:ub-64-4
$J/loads.sh 62:nc:nc-62-1 64:nc:nc-64-1 62:nc:nc-62-2 64:nc:nc-64-2
$J/stack.sh 64 nc up -d --wait
docker exec -i browl-j64-nc-app-1 python - < research/P-21/entities.py > $J/data/ncbitaxon-entities.tsv

# Pages through the app.
$J/page-runs.sh 62:ub:ub-62-r1 64:ub:ub-64-r1 62:ub:ub-62-r2 64:ub:ub-64-r2 62:ub:ub-62-r3 64:ub:ub-64-r3
$J/page-runs.sh 62:nc:nc-62-r1 64:nc:nc-64-r1 62:nc:nc-62-r2 64:nc:nc-64-r2 62:nc:nc-62-r3 64:nc:nc-64-r3 \
  64:nc:nc-64-r4 62:nc:nc-62-r4 64:nc:nc-64-r5 62:nc:nc-62-r5

# Fuseki alone (S-6), heap pressure and the class histograms.
$J/s6.sh 62:nc:pool:nc-62-pool-1 64:nc:pool:nc-64-pool-1 64:nc:nojetty:nc-64-nojetty-1 64:nc:default:nc-64-default-1 \
  62:nc:pool:nc-62-pool-2 64:nc:pool:nc-64-pool-2 64:nc:nojetty:nc-64-nojetty-2 \
  62:ub:pool:ub-62-pool-1 64:ub:pool:ub-64-pool-1 64:ub:nojetty:ub-64-nojetty-1 \
  62:nc:pool768:nc-62-pool768-1 64:nc:pool768:nc-64-pool768-1 64:ub:default:ub-64-default-2 64:ub:default:ub-64-default-3
$J/hist.sh 62 nc nc-62-hist
$J/hist.sh 64 nc nc-64-hist

# Bulk queries alone: the heap floor (each lower heap only while that version still passes), GC detail and JFR (the
# recordings and detailed GC logs go to JFR_DIR), and the Caffeine test.
for h in 640 512 384; do for v in 62 64; do HEAP=${h}m $J/bulk.sh $v nc nc-$v-heap$h; done; done
for v in 62 64; do
  JFR=1 JFR_DIR=$S OPTS='-Xlog:gc+age=trace,gc+heap=debug:file=/tmp/gcd.log:uptime' $J/bulk.sh $v nc nc-$v-jfr
done
docker run --rm -v $S:/s --entrypoint jfr browl-s6-jcmd view allocation-by-site /s/nc-64-jfr.jfr
docker run --rm -v $S:/s --entrypoint jfr browl-s6-jcmd print --json --events PromoteObjectInNewPLAB /s/nc-64-jfr.jfr

# The Caffeine 3.2.4 variant of 6.4.0's Fuseki: Caffeine deleted from a copy of its jar, Maven Central's 3.2.4 added.
mkdir -p $S/caf && cd $S/caf
curl -fsSLO https://repo1.maven.org/maven2/com/github/ben-manes/caffeine/caffeine/3.2.4/caffeine-3.2.4.jar
docker run --rm -v $PWD:/out --entrypoint cp browl-jena64-fuseki /opt/fuseki/fuseki-server.jar /out/fuseki-server-nocaf.jar
zip -d fuseki-server-nocaf.jar 'com/github/benmanes/caffeine/*'
cat > Dockerfile <<'EOF'
FROM browl-jena64-fuseki
COPY caffeine-3.2.4.jar fuseki-server-nocaf.jar /opt/fuseki/
CMD ["java", "-XX:+ExitOnOutOfMemoryError", \
     "-cp", "/opt/fuseki/fuseki-server-nocaf.jar:/opt/fuseki/caffeine-3.2.4.jar", \
     "org.apache.jena.fuseki.main.cmds.FusekiServerCmd", \
     "--jetty=/opt/fuseki/jetty.xml", "--base=/opt/fuseki/no-ui", "--shiro=/opt/fuseki/shiro.ini"]
EOF
docker build -t browl-jena64caf-fuseki . && cd -
for r in 1 2; do
  $J/bulk.sh 62 nc nc-62-bulk1g-$r
  $J/bulk.sh 64 nc nc-64-bulk1g-$r
  FUSEKI_IMAGE=browl-jena64caf-fuseki OPTS='-Xlog:class+load=info:file=/tmp/classload.log' $J/bulk.sh 64 nc nc-64caf-bulk1g-$r
done

# Java 25: the branch's docker/fuseki with openjdk-25-jre-headless, and S-6's jcmd image with openjdk-25-jdk-headless.
cp -R $S/src64/docker/fuseki $S/fuseki-j25 && sed -i '' 's/openjdk-21-jre-headless/openjdk-25-jre-headless/' $S/fuseki-j25/Dockerfile
mkdir -p $S/jcmd25 && sed 's/openjdk-21-jdk-headless/openjdk-25-jdk-headless/' research/S-6/Dockerfile.jcmd > $S/jcmd25/Dockerfile
docker build -t browl-jena64j25-fuseki $S/fuseki-j25
docker build -t browl-s6-jcmd25 $S/jcmd25
FUSEKI_IMAGE=browl-jena64j25-fuseki S6_JCMD_IMAGE=browl-s6-jcmd25 $J/s6.sh 64:nc:pool:nc-64j25-pool-1 \
  64:nc:poolcoh:nc-64j25-poolcoh-1 64:nc:pool:nc-64j25-pool-2 64:nc:poolcoh:nc-64j25-poolcoh-2
FUSEKI_IMAGE=browl-jena64j25-fuseki $J/page-runs.sh 64:ub:ub-64j25-r1

python3 $J/summary.py --extract   # raw files → data/derived/
python3 $J/summary.py             # the tables
```

`data/` holds what's committed: the runs' results (loads: `loads.jsonl`; page runs: `pages.jsonl`, `pages.host.tsv`,
`warmup.jsonl`; S-6: `s6/<label>.run.jsonl`; bulk runs: `bulk/runs.jsonl`), the figures `summary.py --extract` takes
from the raw files (`derived/`: each load's peak memory per container, each load step's time, each page point's CPU and
Fuseki's peak memory, and each S-6 run's memory per phase, GC pauses by kind and NMT's committed heap and direct
buffers), and the class histograms' top 50 classes and heap summaries (`s6/*-hist.*`). The raw files themselves (memory
samples every 2–3 s, the load jobs' progress records, GC logs, NMT summaries), each run's query output, Fuseki's request
logs, the full histograms, NCBITaxon's entity list and the JFR recordings aren't committed (`data/.gitignore`); they
were kept locally.

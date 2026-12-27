# P-86: replacing NCBITaxon while it's served — measurements

Measurements for P-86 ([#387](https://github.com/jclerman/browl/issues/387), item 10): what it takes to load NCBITaxon
while the site goes on serving the NCBITaxon loaded before it, with its pages requested throughout, and what the option
to stop serving it during the load saves.

## Findings

- **The default heap and memory are enough.** With `FUSEKI_HEAP` at its default, 1 GB, and no memory limit, Fuseki's
  anonymous memory peaked at 1.3 GiB when it replaced a served NCBITaxon, the same as for a first load with nothing
  served, and at most 368 MiB of its heap was live after a full collection. Nothing was killed or restarted, and no
  page request failed. With the container limited to 1.5 GiB (`FUSEKI_MEM_LIMIT=1536m`, the heap plus 0.5 GiB, as the
  manual recommends), the load also succeeded, but took 11.2 minutes rather than 9.3–9.5.
- **The option saves disk, not memory.** It saved 10.1 GB, all that the current ontology takes: the peak was 13.1 GB
  rather than 23.2 GB. The app's and Fuseki's peak memory together was within 2% either way. It made the site
  unavailable for 8.3–8.5 minutes, and the load about 4% faster.
- **Pages** stayed usable during a load: in pre-caching, the longest stage, the median was 45 ms and the 95th
  percentile 0.8 s, against 35 ms and 0.07 s with no load. The slowest part is the owner-map hook, about
  45 s, in which the median was 0.7 s, the 95th percentile 4.4 s and the most 9.3 s. Trees and autocomplete, which don't
  query Fuseki, slowed too, so the app is what's busy, probably with that hook's Python work, which holds the GIL.
- **Deleting the old ontology** is quick, and frees its disk at once: Fuseki closes and unmaps the store.
- **SQLite's temporary files** need up to 4.6 GB more disk, in the app container's `/var/tmp`, which isn't on a volume.

## Setup

- Host: MacBook Pro (Apple M3 Pro, 12 cores, 36 GB), Docker Desktop's VM with 12 CPUs, 7.65 GiB of memory and 1 GB of
  swap. 25–26 December 2026.
- browl at 5dc98f06 (0.3.0.post35.dev0), its images built from a clean export (`git archive`) and tagged
  `browl-p86-app` and `browl-p86-fuseki`, in a Compose project of its own ([`stack.sh`](stack.sh)): the packaged compose
  file with its defaults (`FUSEKI_HEAP` 1g, no memory limits, page cache on, three render workers), but for sign-in off
  and a GC log of Fuseki's.
- Ontology: NCBITaxon, 2.14 GB of RDF/XML (`research/P-8/data/ncbitaxon.owl`), 24,029,133 triples, 3,025,066 entities.
  No reasoner, no imports. Each load replaces it with itself.
- **Also running:** the developer's own browl stack, idle, serving RadLex. At the start it used about 1.2 GiB (app 648
  MiB, Fuseki 502 MiB, sandbox 47 MiB in `docker stats`), of which the first load pushed about 700 MiB into the VM's
  swap; about 830 MiB of it was there from the second run on.

## Method

- **Runs** ([`run.sh`](run.sh), [`runs.sh`](runs.sh)). Each recreates the stack's containers, so memory starts afresh;
  requests pages for 5 minutes with no load running (which gives the comparison); uploads the file; waits until the load
  is ready, the old one deleted and the Usage tabs' table built; and goes on for 3 minutes.

  | Run | Served before | Option | Requests | Fuseki's memory limit |
  | --- | --- | --- | --- | --- |
  | `load1` | nothing | off | none | none |
  | `off1`, `off2` | NCBITaxon | off | 4 a second | none |
  | `on1`, `on2` | NCBITaxon | on | 4 a second | none |
  | `limit1` | NCBITaxon | off | 4 a second | 1536m |

  In the order `load1`, `off1`, `on1`, `limit1`, `on2`, `off2`.
- **Requests** ([`urls.py`](urls.py), [`traffic.py`](traffic.py)): four a second on a fixed schedule, whether or not
  earlier ones are answered, from a container on the stack's network. Half are entity pages, 10% Usage tabs, 15% tree
  expansions, 20% autocomplete and 5% Advanced search. Half of the entities are drawn from the most used, whose pages
  are the largest, and half from all. No URL comes twice in a run, so none is served from browl's page cache. Every run
  has the same list. Times are to the last byte of the HTML.
- **Memory** ([`sample.py`](sample.py)): each container's cgroup, once a second, read from a container apart. The
  figures are **anonymous memory, plus what of it was swapped out**: what the kernel can't drop, as in S-6 and
  [jena-6.4.0](../jena-6.4.0/README.md). `memory.peak` and `docker stats` also count the store's cached pages, which it
  can, and so say more about the memory free than about the memory needed.
- **Disk:** the allocated size of everything on the volumes, once a second, and the used space of the VM's file system,
  which also counts files that are deleted but still open. [`held.sh`](held.sh) lists those, every 2 s, and the deleted
  files Fuseki has mapped.

## Loads

| | `load1`: first load | `off1` / `off2`: replaced while served | `on1` / `on2`: option on | `limit1`: Fuseki limited to 1.5 GiB |
| --- | --- | --- | --- | --- |
| Uploading | 10 s | 12 / 11 s | 12 / 11 s | 11 s |
| Imports (parsing) | 23 s | 24 / 25 s | 25 / 24 s | 25 s |
| Loading | 72 s | 75 / 73 s | 74 / 74 s | 78 s |
| Pre-caching | 397 s | 460 / 446 s | 433 / 425 s | 560 s |
| **Upload to ready** | **502 s** | **572 / 555 s** | **544 / 534 s** | **674 s** |
| Usage tabs' table, after that | 234 s | 262 / 253 s | 267 / 258 s | 274 s |
| Site unavailable | throughout | never | 507 / 499 s | never |
| Requests that failed | | 0 of 10,445 | those 503s only | 0 of 5,734 |
| OOM kills, restarts | 0 | 0 | 0 | 0 |

## Memory

Peaks of anonymous memory with swap, in MiB:

| | `load1` | `off1` / `off2` | `on1` / `on2` | `limit1` |
| --- | --- | --- | --- | --- |
| Fuseki, before the upload | 165 | 302 / 286 | 299 / 294 | 273 |
| Fuseki, during the load | 1,245 | 1,311 / 1,302 | 1,281 / 1,304 | 1,215 |
| Fuseki, after it | 1,284 | 1,310 / 1,307 | 1,326 / 1,335 | 1,213 |
| Fuseki's heap, live after a full collection, at most | 351 | 365 / 361 | 355 / 368 | 404 |
| App, before the upload | 429 | 530 / 531 | 536 / 549 | 530 |
| App, during the load (Jena's loader runs in it) | 2,282 | 2,422 / 2,404 | 2,397 / 2,427 | 2,414 |
| App, after it (building the Usage tabs' table) | 3,146 | 3,327 / 3,340 | 3,283 / 3,237 | 3,329 |
| Both at once | 4,427 | 4,621 / 4,535 | 4,609 / 4,572 | 4,538 |
| Fuseki's `memory.peak`, with cached pages | 4,296 | 5,109 / 5,213 | 3,841 / 3,974 | 1,536 |
| App's `memory.peak`, with cached pages | 5,299 | 5,171 / 5,655 | 6,169 / 6,182 | 5,560 |

- Fuseki's heap fills its 1 GB whatever else it does, mostly with garbage, so its peak hardly depends on whether the old
  store is served. The live data after a full collection shows the headroom, about 2.8×.
- The app's peak comes about 3 minutes after the load is ready, and lasts under a minute (over 2.5 GiB for 47–54 s).
- With the limit, Fuseki kept less of the store cached, so the bulk queries were slower. Its JVM also picks SerialGC
  instead of G1 below 1,792 MiB ([jena-6.4.0](../jena-6.4.0/README.md)), which wasn't told apart from that.

## Pages

Milliseconds, median / p95 / max. "No load" is the 5 minutes before each upload.

`off1` and `off2` together (no request failed):

| Phase | Pages | All | Entity | Usage tab | Tree | Autocomplete | Search |
| --- | --- | --- | --- | --- | --- | --- | --- |
| No load | 2,430 | 35 / 73 / 198 | 39 / 72 / 192 | 43 / 103 / 198 | 12 / 29 / 95 | 13 / 29 / 63 | 47 / 86 / 118 |
| Uploading, imports | 288 | 30 / 188 / 439 | 39 / 203 / 439 | 25 / 211 / 214 | 9 / 46 / 97 | 13 / 54 / 80 | 112 / 150 / 150 |
| Loading | 592 | 37 / 291 / 946 | 43 / 261 / 946 | 59 / 566 / 731 | 9 / 81 / 372 | 14 / 207 / 390 | 123 / 300 / 301 |
| Pre-caching | 3,624 | 45 / 782 / 9,251 | 54 / 879 / 7,805 | 57 / 884 / 5,418 | 12 / 459 / 5,820 | 17 / 583 / 2,720 | 132 / 3,067 / 9,251 |
| … its owner-map hook | 352 | 707 / 4,448 / 9,251 | 937 / 3,882 / 7,805 | 682 / 4,452 / 5,418 | 326 / 4,448 / 5,820 | 550 / 2,256 / 2,720 | 7,094 / 9,251 / 9,251 |
| Building the Usage table | 2,058 | 57 / 306 / 3,874 | 65 / 270 / 3,874 | 92 / 470 / 3,298 | 28 / 129 / 3,276 | 25 / 105 / 2,302 | 156 / 552 / 2,526 |
| All done | 1,453 | 31 / 91 / 972 | 36 / 91 / 972 | 34 / 118 / 185 | 14 / 44 / 114 | 16 / 47 / 101 | 67 / 90 / 98 |

`limit1`:

| Phase | Pages | All | Entity | Usage tab | Tree | Autocomplete | Search |
| --- | --- | --- | --- | --- | --- | --- | --- |
| No load | 1,214 | 35 / 76 / 255 | 39 / 80 / 255 | 44 / 115 / 172 | 12 / 32 / 76 | 14 / 28 / 57 | 50 / 70 / 80 |
| Uploading, imports | 144 | 35 / 179 / 497 | 46 / 238 / 497 | 32 / 179 / 317 | 10 / 41 / 96 | 18 / 45 / 95 | 137 / 163 / 163 |
| Loading | 312 | 42 / 282 / 1,436 | 50 / 304 / 1,436 | 91 / 451 / 1,353 | 12 / 45 / 192 | 14 / 161 / 699 | 166 / 264 / 598 |
| Pre-caching | 2,238 | 47 / 434 / 5,866 | 63 / 441 / 5,527 | 92 / 595 / 3,592 | 10 / 143 / 2,721 | 12 / 176 / 5,280 | 117 / 657 / 5,866 |
| … its owner-map hook | 292 | 95 / 2,226 / 5,866 | 129 / 2,709 / 5,527 | 204 / 652 / 3,592 | 9 / 1,355 / 2,721 | 14 / 685 / 5,280 | 403 / 5,866 / 5,866 |
| Building the Usage table | 1,101 | 74 / 556 / 4,480 | 101 / 556 / 4,480 | 157 / 919 / 3,610 | 25 / 106 / 3,270 | 24 / 164 / 747 | 259 / 656 / 929 |
| All done | 725 | 32 / 130 / 929 | 37 / 110 / 929 | 77 / 212 / 323 | 11 / 29 / 72 | 13 / 34 / 88 | 52 / 78 / 101 |

- With the option on, pages answered as in the first two phases until the loading stage started, then 503 until the new
  load was ready.
- The owner-map hook's 45 s hold nearly all the pages of pre-caching that took over 1 s: 72 of 75 in `off1`, 61 of 66
  in `off2`.
- With Fuseki limited, the owner map took longer (73 s against 44) but slowed the pages less, as its rows came slower.

## Disk

GB (10⁹ bytes), peaks:

| | Serving NCBITaxon | `load1` | Option off | Option on |
| --- | --- | --- | --- | --- |
| `fuseki` volume | 3.9 | 3.9 | 7.8 | 3.9 |
| `data` volume | 4.0 | 4.7 | 7.3 | 4.4 |
| `jobs` volume | 2.1 | 2.1 | 4.3 | 4.3 |
| App container's `/var/tmp` | 0 | not measured apart | 4.6 | 4.6 |
| **All, at one time** | **10.1** | **13.1** | **23.2** | **13.1** |

- One NCBITaxon takes 10.06 GB: the store 3.92, the derived database 3.29, the Usage tabs' table 0.70, the upload 2.14.
- **When it falls:** the old load's 10.06 GB went in one step, within 3 s of the new one being ready (4 s in `limit1`),
  or with the option on, as the loading stage started, about 40 s after the upload began. The free space of the VM's
  file system rose by as much in the same one-second sample.
- **How long deleting takes:** the 2 s that browl waits for other workers, then 0.1–0.3 s for everything, or 1.5 s with
  Fuseki limited to 1.5 GiB.
- **Fuseki frees the store's disk:** it never had a deleted file mapped or open afterwards. Its GC log has a
  `System.gc()` at the deletion, which is what unmaps the files.
- **`/var/tmp`:** SQLite sorts for the index builds in temporary files that it deletes as it opens, so `du` doesn't show
  them. They peak in the search hook, and are in the app container's writable layer.

## Limits of these measurements

- **One host, one ontology, a modest request rate** (4 a second), and an ontology replaced with itself. One run with the
  limit, two with each setting of the option.
- **The VM's 1 GB of swap was full** from the first load on, mostly with the developer's idle stack, and the VM never
  had less than 2.2 GiB of memory available. Processes waited for memory for 1–2 s a run in all (10 s in `limit1`), so
  it didn't shape the times. The memory figures include swap.
- `load1` and `off1` have no figures for the deleted files the app held open, as `held.sh` couldn't read them until it
  ran as root; the total from the VM's file system covers them.
- `load1` had no requests, so its times aren't quite comparable with the others'.
- The disk figures are the VM's. The disk image that Docker Desktop keeps on the Mac wasn't measured.

## Running it

```sh
S=$(mktemp -d); git archive HEAD | tar -x -C "$S"
docker build --build-arg BROWL_VERSION="$(scripts/version.sh)" -t browl-p86-app "$S"
docker build -t browl-p86-fuseki "$S/docker/fuseki"
F=$PWD/research/P-8/data/ncbitaxon.owl R=$PWD/research/P-86
$R/run.sh load1 "$F" false
docker exec -i browl-p86-app-1 python - < $R/urls.py > $R/data/requests.tsv
$R/run.sh off1 "$F" false $R/data/requests.tsv
$R/runs.sh "$F" $R/data/requests.tsv
poetry run python $R/summary.py load1 off1 on1 limit1 on2 off2   # the figures above
poetry run python $R/pages.py off1,off2 limit1                   # the page tables
poetry run python $R/hooks.py off1 off2 limit1                   # page times by pre-caching hook
$R/stack.sh down -v && docker rmi browl-p86-app browl-p86-fuseki
```

`data/` (samples, requests, logs) isn't committed.

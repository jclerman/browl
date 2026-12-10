# P-35: a render worker's memory — measurements

Measurements behind P-35 ([#96](https://github.com/jclerman/browl/issues/96)): how much heap a render worker's JVM
needs, and how much memory a worker takes in all, so the pool's size and heap can be chosen. A worker runs one render
at a time, so its heap is a baseline plus one render's peak, and the peak is bounded by the largest input it's given.
The decisions are in [DESIGN.md §2.1](../../docs/DESIGN.md#21-architecture-overview); this records how they were
measured.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM); Java 21.0.13. Measured 2026-12-09, on the Mac, then in the app's image
  (Debian's OpenJDK 21) with Docker's limits set as on the Linode: 2 CPUs and 4 GB (see In the app's container).
- Jena Fuseki 6.2.0 serving S-4's TDB2 stores as `/gen-1` (`research/S-7/fuseki.sh`): Uberon and HPO.
- `heap.py collect` builds the derived database and usage table with browl's own code (in `data/NAME/`), then reads
  the inputs a worker would get, through browl's code: each entity's Overview fragment (`fetch_fragment`) and its Usage
  tab's first page's fragments (`fetch_usage_fragments`), for the 30 most-used entities and 300 random others.
- `heap.py synth` makes fragments for one entity at browl's limits: an axiom whose annotations hold 1, 4, 16 or 64 MB
  of literals (within `MAX_FRAGMENT_ANNOTATIONS`); a union of 4,990 classes (`MAX_FRAGMENT_IRIS`); 1,000 axioms
  (`MAX_AXIOMS`), each `p some (A and B)`; and an expression nested 49 deep (`MAX_DEPTH`).
- `heap.py measure` renders every input in a fresh process per heap size, with `-Xmx` set and
  `-XX:+ExitOnOutOfMemoryError`, doing a worker's whole job: the OWLAPI's parse and the conversion to nodes
  (`entity_axioms`, `usage_axioms`), then the tokens, line layout, sort text and JSON. Each input runs once to warm up,
  then 3 times, timed. An input that runs the JVM out of heap is recorded, and the run goes on from the next one.
  Resident memory (RSS) is read after each input.

```sh
export JAVA_HOME=$(/usr/libexec/java_home -v 21)
research/S-7/fuseki.sh research/S-4/data/tdb-uberon 4g
poetry run python research/P-35/heap.py collect http://localhost:3031 uberon
poetry run python research/P-35/heap.py synth
poetry run python research/P-35/heap.py measure research/P-35/data/uberon.pickle --heap 256m 64m 32m --label uberon-real
poetry run python research/P-35/heap.py measure research/P-35/data/uberon.pickle research/P-35/data/synthetic.pickle \
  --heap 256m 128m 96m 64m 48m 32m --label uberon
```

In the app's image, built from the checkout, with the directory mounted two levels deep so the script's paths hold, and
`robot.jar` found from `ROBOT_JAR`, which the image sets (`JAVA_TOOL_OPTIONS=-XX:+UseSerialGC` to try the Serial
collector):

```sh
docker build -t browl-p35 .
docker run --rm --cpus=2 --memory=4g -v "$PWD/research/P-35:/work/research/P-35" browl-p35 \
  python /work/research/P-35/heap.py measure \
  /work/research/P-35/data/uberon.pickle /work/research/P-35/data/hpo.pickle --heap 256m 128m 64m 32m --label linux-real
```

## Results

### Real pages need very little heap

| Ontology | Inputs | Input size p50 / p95 / max | Smallest heap tried | Failed | Render ms p50 / p95 / max (256 MB → 32 MB heap) |
| --- | --- | --- | --- | --- | --- |
| Uberon | 531 (330 Overview, 201 Usage) | 4.9 / 25 / 113 KB | 32 MB | none | 0.8 / 6.4 / 21 → 0.8 / 6.3 / 19 |
| HPO | 509 | 2.7 / 19 / 173 KB | 32 MB | none | 0.7 / 6.2 / 20 → 0.7 / 6.3 / 35 |

- **Every real page rendered at a 32 MB heap, as fast as at 256 MB.** The heap in use after warming up and a GC is
  13 MB; the JVM committed at most 40 MB of heap at any size.
- The largest inputs are Usage pages of heavily used annotation properties (`oboInOwl:hasSynonymType`, `hp#layperson`),
  50–75 KB, and `part_of`'s (71 KB).
- The peak heap the pools report (`peak_mb` in the JSON) grows with `-Xmx`, as the collector lets garbage build up
  when it has room, so it's not what a render needs. What counts is the smallest heap at which every input renders
  without slowing down.

### Every input in Uberon and HPO

`heap.py sweep` fetched every entity's Overview fragment and every page of every Usage tab, recording sizes only
(Uberon 261 s, HPO 247 s), and kept the 20 largest of each kind; `measure` then rendered those 80 in the app's
container.

| Ontology | Kind | Inputs | p50 / p95 / p99 / max | Largest |
| --- | --- | --- | --- | --- |
| Uberon | Overview | 27,363 | 5.4 / 12 / 19 / 350 KB | NCBITaxon_9606 (human, in taxon constraints), 158 KB NCBITaxon_40674 |
| Uberon | Usage page | 26,013 | 9.5 / 66 / 85 / 240 KB | RO_0002568 page 1; RO_0002373, RO_0002372 page 5 (200 KB) |
| HPO | Overview | 33,134 | 3.2 / 7.9 / 11 / 37 KB | CL_0000831 |
| HPO | Usage page | 24,007 | 3.7 / 62 / 169 / 232 KB | BFO_0000066 page 1; RO_0000052 page 82 (224 KB) |

None was refused by the count limits, and none is over 1 MB. The 80 largest, Serial collector, 2 CPUs and 4 GB:

| JVM options | Heap | Failed | Render ms p50 / p95 / max | RSS |
| --- | --- | --- | --- | --- |
| Serial | 64 MB | none | 12 / 20 / 48 | 253 MB |
| Serial | 32 MB | none | 17 / 33 / 51 | 242 MB |
| Serial, C1 only | 64 MB | none | 17 / 37 / 39 | 222 MB |
| Serial, C1 only | 32 MB | none | 29 / 40 / 56 | 214 MB |

So the largest real input, 350 KB, is a twelfth of the 4 MB limit proposed below, and renders in under 60 ms at a
32 MB heap.

### How far below 32 MB

The same 80 largest real inputs, and the synthetic ones, with the Serial collector in the app's container:

| Heap | Largest real: failed | Render ms p50 / p95 / max | GC ms p50 / p95 | Synthetic that failed |
| --- | --- | --- | --- | --- |
| 64 MB | none | 12 / 20 / 48 | 1 / 2 | literals of 16 and 64 MB |
| 32 MB | none | 13 / 32 / 57 | 1 / 1 | also literals of 4 MB |
| 24 MB | none | 36 / 46 / 73 | 12 / 25 | as at 32 MB |
| 16 MB | none | 80 / 138 / 231 | 46 / 82 | |

- **Real inputs never ran out**, down to 16 MB; below 32 MB the collector takes over instead: three times slower at
  24 MB, six times at 16 MB. 32 MB is just above that knee.
- **The byte limit decides the heap.** With the Serial collector, a 4 MB input of literals needs more than 32 MB (it
  rendered at 64 MB); 1 MB renders at 24 MB.

### Synthetic inputs at browl's limits

Render time in ms at each heap size; ✗ ran out of heap.

| Input | Size | 256 MB | 128 MB | 96 MB | 64 MB | 48 MB | 32 MB |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1,000 axioms | 1.0 MB | 112 | 112 | 119 | 122 | 134 | 150 |
| union of 4,990 classes | 1.2 MB | 108 | 112 | 111 | 145 | 144 | 162 |
| nested 49 deep | 11 KB | 2 | 2 | 2 | 3 | 3 | 3 |
| literals, 1 MB | 1.1 MB | 24 | 22 | 21 | 21 | 21 | 32 |
| literals, 4 MB | 4.2 MB | 56 | 57 | 56 | 58 | 75 | 82 |
| literals, 16 MB | 17 MB | 168 | 200 | 188 | 187 | 228 | ✗ |
| literals, 64 MB | 67 MB | 695 | 700 | 775 | ✗ | ✗ | ✗ |

- **The count limits (`MAX_AXIOMS`, `MAX_FRAGMENT_IRIS`, `MAX_DEPTH`) fit in 32 MB**, at 30–50% more time than with
  a large heap, and in 64 MB at most 35% more.
- **Literals are the one input not bounded by a count.** A fragment's only byte limit is
  `CONSTRUCT_MAX_BYTES` (64 MB), and a fragment of 64 MB of literals needs a heap between 64 and 96 MB; 16 MB of
  literals needs between 32 and 48 MB. The heap needed is roughly the fragment's size plus 20–30 MB.

### A worker's resident memory is mostly not its heap

| | RSS |
| --- | --- |
| Python with browl's modules imported, before the JVM starts | 86 MB |
| After the JVM starts and warms up (20 small renders) | 202–207 MB |
| After every real input (500+ renders), at any heap from 32 to 256 MB | 270–287 MB |
| The same run with the synthetic inputs too (held in memory: 90 MB) | 446–480 MB before the large literals |
| … after the 16 MB literals | 640–680 MB |
| … after the 64 MB literals | 765–1,050 MB, and not given back |

- **About 280 MB per worker in steady state, whatever `-Xmx` is.** The JVM's non-heap memory (classes, compiled
  code) is 33–35 MB; the rest is the JVM's own native memory, JPype, and Python's objects.
- **Large literals cost far more in Python than in the heap.** Each literal is copied from Java to Python, into the
  nodes, tokens, sort text and JSON, and Python doesn't return that memory to the OS. One 64 MB fragment grew a worker
  by 300–600 MB, which stays.

### Where a large render's memory goes

Literals this large aren't expected in real ontologies; they show how memory scales with what a worker is given. For
one fragment holding 64 MB of literals, on the Mac (`tracemalloc` for Python's share):

| | 96 MB heap | 512 MB heap |
| --- | --- | --- |
| Python: the literal, and its quoted form in the Manchester token | +132 MB | +132 MB |
| The JVM's heap, committed and kept | 96 MB | 280 MB |
| Other native memory (JPype's string conversion, the allocator) | about 60 MB | about 60 MB |
| RSS growth | +276 MB | +445 MB |

- **Python's code holds the least it can, almost.** Each literal is in Python twice: as the node's text, and quoted and
  escaped in its token, which `entity_axioms` makes while it dedupes the axioms and the node caches. The line layout
  and the sort text add nothing more; the JSON adds one transient copy, which crossing a process boundary needs
  anyway. The quoted copy could be made only when rendering, but that's at most one more copy of the literals, never
  more than an input's size.
- **Most of the growth is the JVM's heap**, which grows as far as `-Xmx` lets it and isn't given back. So a lower
  `-Xmx` bounds a worker's memory more than any change to the Python code would.

### In the app's container

The app's image, under Docker with 2 CPUs and 4 GB (the Linode's size); the JVM picks G1 there, as on the Linode. Real
inputs are Uberon's and HPO's together (1,040).

| Collector | Heap | Failed | Render ms p50 / p95 / max | RSS after every real input |
| --- | --- | --- | --- | --- |
| G1 | 256 MB | none | 0.6 / 4.5 / 16 | 343 MB |
| G1 | 128 MB | none | 0.6 / 4.8 / 15 | 319 MB |
| G1 | 64 MB | none | 0.6 / 4.6 / 23 | 288 MB |
| G1 | 32 MB | none | 0.6 / 4.5 / 30 | 265 MB |
| Serial | 128 MB | none | 0.6 / 4.6 / 31 | 266 MB |
| Serial | 64 MB | none | 0.6 / 4.6 / 21 | 275 MB |
| Serial | 32 MB | none | 0.6 / 4.4 / 29 | 259 MB |

Synthetic inputs, G1 (render ms):

| Input | 128 MB | 96 MB | 64 MB | 48 MB |
| --- | --- | --- | --- | --- |
| 1,000 axioms | 134 | 136 | 136 | 156 |
| union of 4,990 classes | 150 | 186 | 183 | 179 |
| literals, 4 MB | 60 | 72 | 62 | 75 |
| literals, 16 MB | 225 | ✗ | ✗ | ✗ |
| literals, 64 MB | ✗ | ✗ | ✗ | ✗ |

- **Real pages render faster than on the Mac** (p95 4.5 against 6.3 ms), and need no more heap: 32 MB still serves
  all of them.
- **RSS follows `-Xmx` under G1, not under Serial.** At 128 MB of heap a worker settled at 319 MB with G1 and 266 MB
  with Serial, at the same speed. Python with browl's modules is 101 MB here (86 on the Mac); the JVM's start adds
  about 110 MB.
- **G1 needs more room for huge arrays.** A large literal is one array, which G1 must place in contiguous regions, so
  16 MB of literals failed at 96 MB here but rendered at 48 MB on the Mac. Inputs up to 4 MB rendered at every size.

### What a worker's memory is, and what lowers it

In the app's container (Serial collector, 32–64 MB heap, after every real input), a worker's 250–260 MB is about:

| Part | MB | Measured with |
| --- | --- | --- |
| Python itself | 13–24 | RSS |
| Python modules: pydantic and JPype 23, `browl.owl` 23 (its Pydantic models), the rest of what `browl.axioms` imports 40 | about 85 | RSS after each import |
| The JVM's heap | 32–64 | Native Memory Tracking (NMT) |
| Class metadata and symbols (`robot.jar`'s classes) | 40 | NMT |
| Compiled code, and the compilers' working memory | 36 | NMT |
| Native libraries (libjvm), JPype's buffers, the allocator | about 50 | the rest |

Only 33 MB of it is shared with other processes (`Shared_Clean` in `/proc/self/smaps_rollup`), so three workers cost
about three times one.

What each lever saved, real inputs at a 64 MB heap:

| Change | RSS | Render ms p50 / p95 / max | Synthetic inputs |
| --- | --- | --- | --- |
| Serial collector (from G1) | 288 → 262 | unchanged | unchanged |
| C1 compiler only, 32 MB code cache, 512 KB stacks (`-XX:TieredStopAtLevel=1 -XX:ReservedCodeCacheSize=32m -Xss512k`) | 262 → 229 | 0.6 / 4.4 / 27 → 0.9 / 5.0 / 32 | up to 60% slower (16 MB literals: 191 → 307 ms) |
| `MALLOC_ARENA_MAX=2` | 229 → 227 | unchanged | |
| Not importing what a render doesn't use (PR #231) | about −36 (Python with browl's modules: 100 → 64) | | |

- **The biggest saving isn't a JVM setting.** `browl.axioms` imports three helpers from `browl.precache.core`, and the
  `browl.precache` package's `__init__` imports the whole pre-cache pipeline: the stages, the loader, the upload
  handling, numpy and scipy. That cost each worker about 36 MB and 0.65 s, which also slows replacing one: measured in
  the app's image once PR #231 had made the package's `__init__` import nothing, RSS after the imports went from 100 to
  64 MB and their time from 1.35 to 0.7 s. A worker that imports only the conversion code (`browl.owl`, `browl.owlapi`,
  and the parse and convert halves, `browl.axioms` and `browl.usage_axioms`) avoids it; the split between what the web
  process does (fetching) and what a worker does (parsing and converting) is the boundary P-35 draws anyway.
- **C1 only** saves 34 MB, mostly the C2 compiler's working memory, for slightly slower renders: still far inside
  N-3's 300 ms.
- **Not worth it:** `MALLOC_ARENA_MAX` (a worker has few threads), and class data sharing for `robot.jar`'s classes,
  which would share at most the 40 MB of class metadata across workers, for a build step that makes an archive.

### Starting a worker

`startup.py` starts a worker's process afresh, as replacing one does, and times it until ready: its imports, its
JVM's start, and one small render to warm up. In the app's image, under Docker with 2 CPUs and 4 GB, the C1-only
options above and a 64 MB heap; 15 runs, in three containers:

| Measure | Median | Range |
| --- | --- | --- |
| Wall time to ready | 1.08 s | 1.06–1.17 s |
| CPU time to ready (all threads) | 1.38 s | 1.30–1.51 s |
| Imports | 0.65 s | 0.63–0.74 s |
| The JVM's start | 0.08 s | 0.08–0.09 s |
| The warm-up render (loads the OWLAPI's classes) | 0.24 s | 0.23–0.24 s |
| RSS when ready | 157 MB | 157–159 MB |

```sh
docker run --rm --cpus=2 --memory=4g -v "$PWD/research/P-35:/work/research/P-35" \
  -e JAVA_TOOL_OPTIONS="-XX:+UseSerialGC -XX:TieredStopAtLevel=1 -XX:ReservedCodeCacheSize=32m -Xss512k" \
  browl-p35 python /work/research/P-35/startup.py --runs 5 --heap 64m
```

- **Replacing a worker costs about 1.1 s of wall time and 1.4 s of CPU,** most of it Python's imports. A crafted
  page can make a worker be replaced at most twice per load (DESIGN.md §2.1, the failure record), so respawns need
  no cap of their own.
- **A worker is ready at about 157 MB,** and grows to its settled 210–230 MB as real renders fill the JVM's code
  cache and metadata.

### Crossing the process boundary

Measured once P-35 was built. `boundary.py` renders every input above that's within `RENDER_MAX_BYTES` (4 MB; the
4.2 MB literal is over it) three ways, each the median of 5 runs after one to warm up: the worker's work done in the
measuring process (`browl.render_worker.handle`), as the web process did it before P-35; the panel's whole call through
a `RenderPool` of one worker (the request's JSON, the pipes, the worker's work, the reply's JSON and its validation into
nodes, the worker's RSS read from `/proc`); and the web process's own CPU work, the request's JSON and the reply's
validation. In the app's image, 2 CPUs and 4 GB, the C1-only options and a 64 MB heap:

```sh
docker run --rm --cpus=2 --memory=4g -v "$PWD/research/P-35:/work/research/P-35" browl-p35 \
  python /work/research/P-35/boundary.py /work/research/P-35/data/uberon.pickle /work/research/P-35/data/hpo.pickle \
  /work/research/P-35/data/uberon-largest.pickle /work/research/P-35/data/hpo-largest.pickle \
  /work/research/P-35/data/synthetic.pickle --runs 5 --label boundary-linux
```

| Inputs | In process, ms p50 / p95 / max | Through the pool | Added by the boundary | The web process's work | Reply ÷ input, p50 / p95 / max |
| --- | --- | --- | --- | --- | --- |
| Real (Uberon, HPO and the 80 largest), 1,120 | 1.0 / 12 / 40 | 1.3 / 13 / 36 | 0.3 / 1.2 / 11 | 0.03 / 0.85 / 2.3 | 0.37 / 1.3 / 2.3 |
| Synthetic within the limit, 4 | 2 / 160 / 160 | 2.6 / 211 / 211 | 0.6 / 55 / 55 | 0.1 / 12 / 12 | 0.58 / 1.0 / 1.0 |

- **The boundary costs a real panel 0.3 ms at the median and 1.2 ms at p95,** and the web process's own share of it,
  which holds its event loop, under 1 ms at p95. A whole render through the pool is 13 ms at p95, far inside N-3's
  300 ms for a page. The synthetic inputs at browl's limits (1,000 axioms, a union of 4,990 classes) take about 200 ms,
  of which about 50 ms is the boundary: their replies' JSON and its validation.
- **A reply is at most 2.3 times its input,** so one for an input at the 4 MB limit is under 10 MB: `MAX_REPLY_BYTES`,
  32 MiB, leaves room for inputs whose JSON is larger still.
- **Replacing a worker,** from killing it until its replacement has sent its ready frame, took 1.10–1.21 s (5 runs), as
  `startup.py` found; a worker was ready at 155 MB.

On the Mac (M3 Pro) the boundary added 5.9 / 8.5 / 9.7 ms for the 40 largest Uberon inputs, most of it reading the
worker's RSS with `ps`, as macOS has no `/proc`; that's development only.

### Under less CPU, and under contention

Do the 1 s wait and 3 s deadline hold on a slower or busier box? `throttle.sh` reruns `boundary.py` (3 runs per input)
and `startup.py` in the app's image, at fewer CPUs and with busy loops (`python -c 'while 1: pass'`) in the same
container, standing in for a reasoner or a load running alongside. Docker Desktop on the M3 Pro; the 2-CPU row is the
run above. Renders are through the pool, in ms; replacing a worker, kill to ready, in s:

| Container | Real, p50 / p95 / p99 / max | Synthetic at the limits, max | Replacing a worker | A start's CPU |
| --- | --- | --- | --- | --- |
| 2 CPUs | 1.3 / 13 / 30 / 36 | 211 | 1.1–1.2 | 1.4 s |
| 2 CPUs, 2 busy loops | 1.3 / 17 / 64 / 77 | 386 | 1.7–1.8 | 1.3 s |
| 1 CPU | 1.9 / 88 / 184 / 193 | 1,183 | 5.0–5.3 | 1.8 s |
| 1 CPU, 2 busy loops | 1.3 / 82 / 101 / 170 | 781 | 3.4–3.6 | 1.3 s |
| 0.5 CPU | 14 / 403 / 988 / 1,101 | 6,195 | 23–27 | 3.8 s |

- **The 3 s deadline holds for every real input at every setting,** with 15 times room at 1 CPU and nearly 3 times at
  half a CPU. Only the synthetic inputs at browl's limits pass it, at half a CPU; there they'd fail and be recorded,
  as the failure record intends.
- **Contention on the Linode's 2 CPUs costs little:** two busy loops alongside slow the slowest real render to 77 ms
  and a replacement to 1.8 s.
- **A smaller CPU share slows a worker far more than in proportion,** and its start most of all: from 1.1 s to about
  5 s at 1 CPU and 25 s at half a CPU, though a start's CPU barely grows. Docker's CPU quota throttles the container
  in 100 ms periods, and the JVM's threads and Python wait out each one together. While a worker is replaced the pool
  is one short, so a box with under a CPU for browl would see "no worker free" more often under load before a
  render missed its deadline.
- **So the defaults suit the Linode,** and `RENDER_DEADLINE_S` and `RENDER_WAIT_S` are the settings to raise on a box
  with under a CPU to spare. 1 CPU with busy loops ran faster than 1 CPU alone; the runs are single samples on a
  laptop VM, so read their order of magnitude, not small differences.

```sh
research/P-35/throttle.sh  # about 20 minutes; writes data/throttle-*.json and data/throttle-*-startup.txt
```

## What it suggests for P-35

- **A byte limit for a render's input, below `CONSTRUCT_MAX_BYTES`.** The largest real input was 350 KB; a limit of
  about 4 MB is over 10 times that, renders in under 100 ms at every heap tried, and bounds a worker's heap. Over the
  limit, the panel gets the "too many axioms" note, as for the count limits, without using a worker.
- **The Serial collector, with a 64 MB heap.** One render at a time gains nothing from G1's concurrency, and Serial
  keeps a worker 50 MB smaller at 128 MB. 64 MB holds an input at the 4 MB limit and leaves real inputs well clear of
  the knee, for about 10 MB more RSS per worker than 32 MB. 32 MB would do with a 1 MB limit (How far below 32 MB).
- **A worker that imports only what it renders with**, and the C1-only JVM settings: about 190 MB of RSS per
  worker (estimated from the two measured savings).
- **Budget about 300 MB of RSS per worker**, or about 200 MB with the two points above: three workers 0.6–0.9 GB.
  The web process drops by the JVM it no longer starts (about 110 MB of its RSS, plus whatever its heap had grown to).
- **Recycle a worker past a set RSS**, as a backstop: what a large render took isn't given back.

## Not measured

- **NCBITaxon**, on purpose. A worker's memory follows one page's input, which the page size and the count limits
  bound, not the ontology's size. NCBITaxon's axioms are simple (labels, synonyms, a named parent), P-15 found its
  fragments render as fast as Uberon's, and its extreme, an entity with 47,783 direct subclasses, reaches workers only
  as Usage pages of 50 usages. P-24's check at scale renders its pages anyway.
- **Several workers at once.** Each renders one input at a time, apart; the tests check that a render past its deadline
  doesn't slow the others (`tests/test_render.py`).

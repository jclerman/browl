# P-35: a render worker's memory — measurements

Measurements behind P-35 ([#96](https://github.com/jclerman/browl/issues/96)): how much heap a render worker's JVM
needs, and how much memory a worker takes in all, so the pool's size and heap can be chosen. A worker runs one render
at a time, so its heap is a baseline plus one render's peak, and the peak is bounded by the largest input it's given.
The decisions will be in [DESIGN.md §2.1](../../docs/DESIGN.md#21-architecture-overview); this records how they were
measured.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), on the Mac, not in containers; Java 21.0.13. Measured 2026-12-09.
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

## What it suggests for P-35

- **A byte limit for a render's input, below `CONSTRUCT_MAX_BYTES`.** The largest real input was 173 KB; a limit of
  about 4 MB is over 20 times that, renders in under 100 ms, and bounds a worker's heap and its growth in Python. Over
  the limit, the panel gets the "too many axioms" note, as for the count limits, without using a worker.
- **A heap of 64–128 MB per worker.** With a 4 MB limit, 64 MB holds every input here with little slowdown; 128 MB
  leaves room for inputs we haven't found. It's not where the memory goes, so being generous costs little.
- **Budget about 300 MB of RSS per worker**: three workers about 0.9 GB. The web process drops by the JVM it no longer
  starts (about 120 MB of its RSS, plus whatever its heap had grown to).
- **Recycle a worker that grows**, such as past a set RSS, since Python keeps what a large render took.

## Not measured yet

- **NCBITaxon**, whose store is larger (24 M triples) but whose fragments S-4 and P-15 found to be as small. Its
  derived database and usage table take about 5 minutes to build.
- **Linux, in the app's container.** RSS depends on the allocator (glibc's arenas against macOS's), and with 2 CPUs
  or less than 1,792 MB of memory the JVM picks the Serial collector instead of G1, which has less overhead. To repeat
  in the image before the numbers go into §2.1.

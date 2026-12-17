# S-5: browl and OLS4 compared

Two spikes compare browl with EBI's [OLS4](https://github.com/EBISPOT/ols4): S-5a before browl rendered pages,
and S-5b, [below](#s-5b-like-for-like), once it did. S-5a's numbers are kept as they were.

## S-5a: a best-effort comparison — findings

Spike for [#55](https://github.com/jclerman/browl/issues/55), part of S-5 ([#54](https://github.com/jclerman/browl/issues/54)).
It compares browl with EBI's [OLS4](https://github.com/EBISPOT/ols4) on Uberon and NCBITaxon before browl renders
pages, so **browl's figures are lower bounds**: they leave out what isn't built yet (below). S-5b
([#56](https://github.com/jclerman/browl/issues/56)) repeats the comparison once browl serves real pages.

### Conclusion

- **browl loads faster and needs less to do it.** Uberon is servable in about 14 s in browl, against 65–78 s in OLS4.
  NCBITaxon takes browl about 4 min, while OLS4 can't load it in this Docker VM at all: its `rdf2json` step runs out
  of Java heap at the default 5 GB cap, and again at 7 GB, the most the 7.65 GiB VM allows.
- **browl's page queries are faster.** At 16 clients, browl's Fuseki serves 499 pages a second (Uberon) and 645
  (NCBITaxon), against OLS4's 243 for Uberon. At 1 client, browl's median page takes 2.1–2.4 ms, or about 4.4 ms with
  S-4's rendering estimate added; OLS4's takes 16.6 ms. browl doesn't render pages yet, so these are lower bounds.
- **browl's store is smaller, but Fuseki uses more memory under load.** Uberon's TDB2 store is 137 MB against OLS4's
  299 MB of PostgreSQL. Idle, the two stacks use about the same memory (626 and 677 MiB). Under 16-client load,
  Fuseki's container grows to 2.6 GiB, while OLS4's three containers total 1.7 GiB. Fuseki's growth is anonymous
  memory (heap plus direct buffers), not page cache.
- **OLS4's "Related from" is a strict subset of browl's planned Usage tab (U-26).** On 55 Uberon classes it lists
  335 of the 555 entities U-26 would show, and none that U-26 wouldn't. It drops entities that refer to a class
  only through an equivalence definition (genus or union operand), a GCI, `DisjointClasses`, a property domain or
  range, or an annotation value. Direct subclasses are missing from it too, but OLS4 shows them in its tree.
- **Equivalence-only references never show up in OLS4.** None of 22 such referrers in Uberon, or 39 in the pizza
  ontology, appear in "Related from". In pizza, whose release isn't relaxed, OLS4's `hasTopping` tree also misses the
  children that come from equivalence definitions (`CheeseyPizza` under `CheeseTopping`), which U-38 includes. On
  Uberon the two part-of trees match exactly, because Uberon's release adds relaxed `SubClassOf` copies of those
  definitions.

### Setup

- Docker Desktop 4.99.0 (Docker Engine 29.9.3) on an Apple M3 Pro (12 cores, 36 GB RAM); the Docker VM had 12 CPUs
  and 7.65 GiB. Each stack ran on its own, with nothing else running in the VM.
- **OLS4**, commit `94cf11a` (2026-11). The `:dev` images of the backend, dataload and frontend, and `pgvector`, are
  published for arm64 and ran natively:

  | Image | Digest |
  | --- | --- |
  | `ghcr.io/ebispot/ols4-backend:dev` | `sha256:55be32d2…` |
  | `ghcr.io/ebispot/ols4-dataload:dev` | `sha256:56f66323…` |
  | `ghcr.io/ebispot/ols4-frontend:dev` | `sha256:7a375975…` |
  | `pgvector/pgvector:0.8.0-pg17` | `sha256:40b40496…` |

  Only the Nextflow image is amd64-only. It's built here from [`Dockerfile.nextflow`](Dockerfile.nextflow), OLS4's
  own Dockerfile moved from Debian bullseye (whose apt archive is gone, so it no longer builds) to bookworm.
  Under emulation (the informal run in #54), Uberon's dataload took 87 s; natively it took 65–78 s.
- **browl**: `main` at P-3 (the Compose stack, Fuseki 6.2.0, 1 GB Fuseki heap). Each ontology is loaded with P-3's
  `load.sh` (RDF/XML to N-Triples with `riot`, then `tdb2.xloader` with a 2 GB heap) into the default graph. Then S-4's
  bulk pre-caching queries run: the name dictionary and all named subclass edges.
- **Ontologies:** Uberon 2026-11-05 (S-1's file, 96 MB RDF/XML), NCBITaxon 2026-11-09 (S-3's file, 2.1 GB RDF/XML,
  24 M triples), and the [pizza ontology](https://github.com/owlcs/pizza-ontology) for content (97 classes).
- **One load generator for both**, [`pageload.py`](pageload.py), run in a container on each stack's network. Each
  client sends a page's requests one after another, for 60 s:
  - a **browl page** is P-3's four queries: `DESCRIBE`, children, reference count, first 50 references;
  - an **OLS4 page** is the seven API calls its class page makes (`frontend/src/pages/ontologies/ontologiesSlice.ts`):
    the ontology, the entity, its individuals, every page of "Related from", and for the tree, the hierarchical
    ancestors, hierarchical children and direct children.

  The browser makes OLS4's calls partly in parallel, so a user sees less than the sum. Neither figure includes
  rendering: OLS4 renders in the browser, browl will render on the server (S-4: p50 2.0 ms, p95 3.5 ms a page).
  Pages sample 5 hub classes and 5,000 at random: [`sample_iris.py`](sample_iris.py) for Uberon, P-3's sample for
  NCBITaxon.
- **Memory** is `docker stats` for each container, sampled every second: idle (30 s after start, then 20 s of
  samples) and during each load run.

What browl's figures leave out, which S-5b will include:

- **Load:** reasoning (S-2), the derived SQLite database (entity list, counts, search index), and the job around the
  load. S-4 measured Uberon end to end, upload to ready, at 7.0 s.
- **Store:** the derived SQLite database; S-4's Uberon aggregates were 23 MB.
- **Memory:** the app's rendering JVM working; the app container here is idle (413–435 MiB).
- **Page speed:** rendering, the app's HTTP layer, and the Usage tab's and relation trees' queries.

### Results

#### 1. Load

| | Uberon | NCBITaxon |
| --- | --- | --- |
| **OLS4** dataload | **78 s** (reruns: 65 s, 70 s) | **fails**: out of heap after 79 s (5 GB cap) and 115 s (7 GB) |
| **browl** TDB2 load (convert, xloader, register) | 12 s (1 s, 10 s) | 178 s (24 s, 140 s) |
| **browl** bulk queries (dictionary, edges) | 2 s (0.9 s, 0.3 s) | 54 s (37 s, 16 s) |
| **browl** total, lower bound | **14 s** | **232 s** |

OLS4's Uberon steps (Nextflow trace, first run):

| Step | Time | Peak RSS |
| --- | --- | --- |
| `rdf2json` | 11.6 s | 3.5 GB |
| `linker__link_ontologies` | 15.7 s | 356 MB |
| `json2postgres` | 11.4 s | 16 MB |
| `create_postgres` | 13.4 s | 28 MB |
| `extract_sssom`, `linker__create_manifest`, others | about 15 s together | up to 2.8 GB |

Nextflow's own start-up and scheduling make up the rest. Steps run one at a time here.

**NCBITaxon in OLS4.** `rdf2json` parses the whole RDF/XML file into memory with Jena before converting it. With the
local config's 5 GB per step, it gets a 4.6 GB heap (90%) and fails with `Java heap space` after 79 s. At 7 GB (6.3 GB
heap; `NF_MEM=7.GB`, below) it fails after 115 s, at a 6.7 GB peak RSS. Neither failure stops the pipeline:
`dataload.sh` exits 0, the later steps run on empty input, and only `out/loading_report.txt` says
`FAILED_NO_FALLBACK`. Loading NCBITaxon would need a Docker VM larger than 7.65 GiB: at least 8 GB for `rdf2json`
alone, probably more. browl loads it with a 2 GB xloader heap and serves it from a 1 GB Fuseki heap.

#### 2. Store

| | Uberon | NCBITaxon |
| --- | --- | --- |
| **OLS4** PostgreSQL (`out/postgres`) | 299 MB | — |
| OLS4 text-tagger database (gzipped) | 4 MB | — |
| **browl** TDB2 store | **137 MB** | **2.4 GB** |
| browl derived SQLite (not built; S-4's figure) | about 23 MB | — |

OLS4's dataload also leaves 2.1 GB of Nextflow work files for Uberon (`tmp/work`), which can be deleted afterwards,
and `out/postgres.tgz`, a copy of the database for shipping.

#### 3. Memory

MiB, median over each phase (Uberon, and NCBITaxon for browl):

| | Idle | 1 client | 16 clients |
| --- | --- | --- | --- |
| OLS4 PostgreSQL | 99 | 167 | 208 |
| OLS4 backend | 516 | 829 | 1,425 |
| OLS4 frontend (nginx) | 62 | 61 | 61 |
| **OLS4 total, Uberon** | **677** | **1,057** | **1,694** |
| browl Fuseki, Uberon | 191 | 1,755 | 2,627 |
| browl app (idle throughout) | 435 | 435 | 435 |
| **browl total, Uberon** | **626** | **2,190** | **3,062** |
| browl Fuseki, NCBITaxon | 194 | 1,727 | 2,637 |
| browl total, NCBITaxon | 607 | 2,140 | 3,051 |

- **Fuseki's memory under load is the same for both ontologies**, so it's set by the JVM, not by the store. After the
  NCBITaxon run, the container's cgroup counted 2,509 MiB anonymous memory and 59 MiB file cache. That fits a 1 GB
  heap, about as much again in direct (I/O) buffers, whose default limit is the heap size (P-3), and the JVM's own
  overhead. P-3 measured at most 430–490 MiB of heap in use after GC, so the heap itself isn't the limit.
- OLS4's backend grows with load in the same way (516 to 1,425 MiB).

#### 4. Page speed

| | Pages/s, 1 client | p50 / p95, 1 client | Pages/s, 16 clients | p50 / p95, 16 clients |
| --- | --- | --- | --- | --- |
| **OLS4**, Uberon | 57 | 16.6 / 31.7 ms | 243 | 61 / 109 ms |
| **browl** queries, Uberon | 293 | 2.4 / 5.3 ms | 499 | 22 / 55 ms |
| **browl** queries, NCBITaxon | 374 | 2.1 / 3.7 ms | 645 | 21 / 35 ms |

- With S-4's rendering time (p50 2.0 ms, p95 3.5 ms) added, a browl page at 1 client would take about 4.4 ms at the
  median and 9 ms at p95, still about 4× faster than OLS4's API calls.
- OLS4's slowest call is `hierarchicalAncestors` (p50 9.1 ms alone, 28 ms at 16 clients); each of the others has a
  median of about 1 ms alone. browl's four queries take about 0.5–0.6 ms each.
- OLS4's backend answered in 9 s after `docker compose up`; S-4 measured Fuseki at 0.6–0.9 s.
- No errors in any run.

#### 5. Content: "Related from" and Usage, part-of trees

[`content.py`](content.py) loads the ontology in the OWLAPI (via JPype, from S-1's `robot.jar`) and, for each sampled
class, compares what U-26 would list with OLS4's "Related from" (every page), and U-38's children for one property
with OLS4's hierarchical children minus its subclass children. Samples: Uberon's 5 hubs plus 50 random classes, with
`part_of` (`BFO_0000050`) as OLS4's hierarchical property; all 97 pizza classes, with `hasTopping`. U-26's referring
entities are as the design says: the axiom's subject (the named subclass, the subject of an annotation assertion,
the named operands of `EquivalentClasses` and `DisjointClasses`, the property of a property axiom), otherwise every
named entity the axiom mentions.

| | Uberon (55 classes) | Pizza (97 classes) |
| --- | --- | --- |
| U-26 axioms / referring entities | 761 / 555 | 1,197 / 1,082 |
| OLS4 "Related from" entities | 335 | 147 |
| In both / browl only / OLS4 only | 335 / 220 / **0** | 147 / 935 / **0** |
| Referrers through equivalence definitions only | 22, **none in OLS4** | 39, **none in OLS4** |
| Relation-tree children, U-38 / OLS4 | 147 / 147 | 116 / 113 |

Entities only browl lists, by how they refer to the class:

| How the entity refers to the class | Uberon | Pizza |
| --- | --- | --- |
| Direct subclass, `SubClassOf(C, X)` (in OLS4's tree instead) | 118 | 84 |
| Direct subclass, also through an equivalence definition | 26 | — |
| Equivalence definition only: genus, `X and (P some D)`, or union operand | 22 | 39 |
| `SubClassOf` with `X` in a GCI, e.g. `(A and part_of some NCBITaxon_40674) SubClassOf …` | 32 | 1 |
| `DisjointClasses` | 3 | 794 (and 1 also through an equivalence definition) |
| Property domain or range | 16 | 11 |
| Annotation assertion with `X` as its value | 2 | — |
| Class assertion (an individual) | — | 5 |

- **OLS4's "Related from" is what the design says** (§Later, "Novel features"): only entities with
  `SubClassOf(P some X)` restrictions on `X`. It's never larger than U-26 and adds nothing U-26 lacks.
- **Heart (`UBERON_0000948`)**: U-26 gives 107 axioms from 69 entities, OLS4 68 entities. The one entity OLS4
  misses refers to heart in an annotation value (`RO_0002171`, "mutually spatially disjoint with"). (#54's informal
  count of 110 axioms from 71 entities used a different rule for referrers.)
- **Relation trees:** on Uberon, U-38's part-of children and OLS4's match exactly (147). That's because Uberon's
  release is relaxed: every `C ≡ A and (part_of some D)` also has `C SubClassOf part_of some D`. On pizza, which isn't
  relaxed, OLS4's `hasTopping` tree misses the 3 children that come only from equivalence definitions: `CheeseyPizza`
  under `CheeseTopping`, `MeatyPizza` under `MeatTopping`, `SpicyPizza` under `SpicyTopping`. U-38 includes them.
- **Pizza's `DisjointClasses` dominate its Usage tab:** 794 of the 935 browl-only referrers. Its toppings are declared
  pairwise disjoint, so each topping lists every sibling. U-34's filter by axiom type addresses this.

### Raised for browl's plan

1. **Fuseki's container memory isn't its heap.** `docker-compose.yml` says a 1 GB heap "serves NCBITaxon with about
   2x headroom", which is true of the heap, but under load Fuseki's container reaches about 2.6 GiB (§3). Filed as
   S-6 ([#59](https://github.com/jclerman/browl/issues/59)).
2. **`DisjointClasses` in the Usage tab (U-26).** U-26 lists a `DisjointClasses` axiom under every named class it
   mentions, so each class's Usage tab repeats the disjointness its Details tab already shows under Disjoint With.
   In pizza, whose 23 named pizzas are pairwise disjoint, each named pizza's Usage tab holds 22 entries, all of
   them `DisjointClasses`. That fits on one page (U-26 pages 50 at a time), so it isn't a navigation problem, but
   the tab and its count show nothing the Details tab doesn't. Decided: U-26 stays as it is, a complete list of
   the axioms that refer to the entity, and U-34's filter by axiom type handles the repetition.
3. **For S-5's conclusions (#54):** browl loads ontologies that OLS4 can't load in a small VM
   (NCBITaxon), and serves pages faster. Its Usage tab shows what OLS4's "Related from" leaves out. Its relation
   trees follow equivalence definitions in releases that aren't relaxed.

### Reproducing

From the repo root. Fetch S-1's and S-3's data first (`research/S-1/fetch.sh`, `research/S-3/fetch.sh`), create
S-1's venv (`research/S-1/.venv`, from its `requirements.txt`), and build browl's images (`docker compose build`).
Content needs a Java 21 JDK for JPype.

```sh
research/S-5/fetch.sh                                   # pizza ontology and its class list
python3 research/S-5/sample_iris.py > research/S-5/data/iris-uberon.txt

# OLS4: a checkout at 94cf11a, with the arm64 Nextflow image
export OLS=$PWD/../ols4       # anywhere Docker Desktop can mount
git clone https://github.com/EBISPOT/ols4 "$OLS" && git -C "$OLS" checkout 94cf11a
docker build -f research/S-5/Dockerfile.nextflow -t ols4-nextflow:arm64 research/S-5

# 1–4 on Uberon. Stop browl's stack (docker compose stop) before OLS4's runs, and OLS4's before browl's.
research/S-5/ols4-load.sh uberon UBERON research/S-1/data/downloads/uberon.owl http://purl.obolibrary.org/obo/BFO_0000050
research/S-5/ols4-serve.sh uberon research/S-5/data/iris-uberon.txt
(cd "$OLS" && HOST_UID=$(id -u) HOST_GID=$(id -g) docker compose -p ols4 down)
research/S-5/browl-run.sh uberon research/S-1/data/downloads/uberon.owl research/S-5/data/iris-uberon.txt

# NCBITaxon: OLS4 at its default 5 GB per step, then at 7 GB; browl
docker compose stop
research/S-5/ols4-load.sh ncbitaxon NCBITaxon research/S-3/data/ncbitaxon.owl
NF_MEM=7.GB research/S-5/ols4-load.sh ncbitaxon NCBITaxon research/S-3/data/ncbitaxon.owl
research/S-5/browl-run.sh ncbitaxon research/S-3/data/ncbitaxon.owl research/P-3/data/iris.txt

# 5. Content (browl's stack stopped)
docker compose stop
research/S-5/content.sh uberon UBERON research/S-1/data/downloads/uberon.owl \
  http://purl.obolibrary.org/obo/BFO_0000050 research/S-5/data/iris-uberon.txt 50
B=https://raw.githubusercontent.com/owlcs/pizza-ontology/refs/heads/master/pizza.owl
ONTO_URI=$B BASE_URI="$B#" research/S-5/content.sh pizza pizza research/S-5/data/pizza.owl "$B#hasTopping" \
  research/S-5/data/iris-pizza-all.txt 200
```

Outputs go to `research/S-5/data/`, which isn't committed:

- `ols4-<id>-load.json`, `-trace.tsv` and `-dataload.log` for each OLS4 load;
- `ols4-<id>-serve.jsonl`, `browl-<dataset>-run.jsonl`, and the matching `-mem.tsv` samples;
- `content-<id>.jsonl`, one line per class and a summary.

The NCBITaxon outputs above were renamed `-5g-` and `-7g-` by hand, since the scripts name them by ontology only.

[`ols4-load.sh`](ols4-load.sh) writes OLS4's ontology config, the only OLS4 configuration changed. It runs OLS4's
`dataload.sh` unchanged, except for the Nextflow image and a trace file. Running OLS4 locally, mind these (from #54):
the ontology file must be under the OLS4 checkout and given by absolute path; a failed ontology still exits 0;
and Compose mounts `out/text_tagger_db.bin`, which the scripts unzip from the `.gz` the pipeline writes. Also, stop
OLS4's stack before reloading: the load deletes `out/` from under a running PostgreSQL.

## S-5b: like for like

Spike for [#56](https://github.com/jclerman/browl/issues/56), part of S-5. It repeats S-5a now that browl renders
entity pages, timing both tools the same way: in a browser, over HTTP, and in search, as
[`docs/COMPARISONS.md`](../../docs/COMPARISONS.md#speed) defines. Its results go in that document; this part has the
details. NCBITaxon is still to come, at the end of S-5b.

### S-5b setup

- **Host:** as S-5a: an Apple M3 Pro, Docker Desktop with Docker Engine 29.9.3, the VM given 12 CPUs and 7.65 GiB.
  Each stack ran on its own, with nothing else running in the VM, and the browser and load generators ran on the Mac.
- **browl:** `main` at `b702d22` (2026-12-17), its images built by Compose from a checkout whose code matches it. The
  first runs, on 2026-12-14, were at `a777f5a` (`main`'s `4255fad` plus documentation), before P-21's page cache;
  their figures are in git history. The stack:
  Fuseki 6.2.0 with a 1 GB heap and 128 MB of direct memory (the defaults), the app with one server worker and three
  render workers (the defaults), and no reasoner. Settings are [`browl-s5.env`](browl-s5.env): sign-in off, as in
  development. [`browl-s5.sh`](browl-s5.sh) runs the repo's `docker-compose.yml` as Compose project
  `browl-s5-<ontology>`, one per ontology, since browl serves one ontology per site, so each keeps its own volumes and
  stays loaded for the feature grading. The developer's own stack (project `browl`) isn't touched. Images:

  | Image | ID |
  | --- | --- |
  | `browl-s5-*-app`, `-sandbox` | `sha256:055468bd…` (app, built 2026-12-17) |
  | `browl-s5-*-fuseki` | `sha256:37ee36d2…` |

- **OLS4:** commit `972777b` (2026-12-14), cloned to `../ols4`. Its `:dev` images were pulled again and are built from
  that commit (their `org.opencontainers.image.revision` label), all native arm64:

  | Image | Digest |
  | --- | --- |
  | `ghcr.io/ebispot/ols4-backend:dev` | `sha256:2bbc1dd3…` |
  | `ghcr.io/ebispot/ols4-dataload:dev` | `sha256:2624f949…` |
  | `ghcr.io/ebispot/ols4-frontend:dev` | `sha256:a8c02fdd…` |
  | `pgvector/pgvector:0.8.0-pg17` | `sha256:40b40496…` (as S-5a) |
  | `ols4-nextflow:arm64` | S-5a's build of [`Dockerfile.nextflow`](Dockerfile.nextflow), unchanged |

  Since S-5a's `94cf11a`, OLS4 changed neither `dataload.sh`, its Nextflow configuration, `Dockerfile.nextflow` nor
  `docker-compose.yml`, so S-5a's Nextflow image and [`ols4-load.sh`](ols4-load.sh) still apply; the dataload's own
  changes come with its new image. Its frontend changed a lot: the class page's API calls are new (below). OLS4's
  settings are its defaults: the local Nextflow configuration's 5 GB per step, and the backend's and PostgreSQL's
  own defaults.
- **Ontologies:** Uberon, S-5a's file (2026-11-05, 96 MB RDF/XML, 1,167,135 triples); RadLex, `RadLex.owl` at the
  RadLex repository's commit `6fcfc32` (2026-12-10), the file [`BENCHMARKS.md`](../../docs/BENCHMARKS.md) uses
  (52 MB RDF/XML, 665,711 triples). RadLex's ontology IRI is `http://radlex.org/RID/RadLex.owl`, but its entities'
  IRIs are `http://www.radlex.org/RID/RID…`, so OLS4's config gets that as its base URI, with the preferred prefix
  `RID`. It uses OBO's definition and synonym properties, as OLS4's config assumes, and has no OBO `part_of`, so no
  hierarchical property is set for it. The pizza ontology is loaded into both too, for the feature grading, but not
  measured.

Changes to S-5a's scripts:

- [`ols4-load.sh`](ols4-load.sh) takes `OUT_PREFIX`, so S-5b's outputs are named `s5b-ols4-<id>-…` and don't replace
  S-5a's.
- [`memsummary.py`](memsummary.py) also summarizes the cgroup's anonymous memory, the fourth column that
  [`memsample.sh`](memsample.sh) adds.
- [`pageload.py`](pageload.py) keeps S-5a's targets and adds whole pages: `browl-page`, from the app over HTTP, and
  `ols4-page`, the API calls current OLS4's class page makes; and a `serial` mode for server times (below).

New scripts: [`browl-s5-load.sh`](browl-s5-load.sh) loads an ontology into browl through the admin upload, as an admin
would, and records the job's stage times (from its state, which the admin Status page shows), the Usage table's
background build, disk use and memory; [`ols4-s5b.sh`](ols4-s5b.sh) loads and serves OLS4, keeping each ontology's
database in its own `out-<id>` directory so all stay loaded.

### S-5b method

[`docs/COMPARISONS.md`](../../docs/COMPARISONS.md#speed) defines the metrics; this is how they're taken.

**Order.** Each (tool, ontology) pair is measured completely while it's loaded: OLS4's Uberon load, then its
measurements; then RadLex's. browl's first loads (Uberon, RadLex, pizza) came before the change to this order, so for
its measurements each ontology is uploaded again into its stack, which replaces it, and the measurements follow at
once; that upload's job times are a second load sample (`load2`).

**Entities.** Uberon's are S-5a's sample ([`sample_iris.py`](sample_iris.py): 5 hubs and 5,000 at random); RadLex's
come from [`sample_radlex.py`](sample_radlex.py) the same way, its hubs the 5 classes most triples refer to. The
browser and server-time sample is the 5 hubs and 195 others chosen with a fixed seed (`pagetimes.sample`): 200 pages
per metric and pass, which keeps a tool's passes on one ontology to under an hour. The background load uses the other
4,800, so it doesn't warm the measured pages.

**Browser timings**, [`pagetimes.py`](pagetimes.py): headless Chromium (Playwright, as browl's tests), a
1366 × 900 window, one browser context per pass, so static files are cached after the first page, as for a visitor;
every page is a full navigation, OLS4's included (a visitor following a link inside OLS4's app wouldn't reload it).
Requests to hosts other than localhost are aborted for both: OLS4's page loads Google Fonts, EBI's icon font and a
chat widget from the internet. A script injected before the page's own checks, once a frame, for each marker; a mark is
the first frame it's visible (it has a box; it may be below the window's fold), as `performance.now()`, whose origin is
the navigation's start. The markers:

| Metric | browl | OLS4 |
| --- | --- | --- |
| Overview ready | `#tab-panel .overview` (`entity_panel.html`), in the page's HTML | `span.link-entity` (the breadcrumb's CURIE, rendered once the ontology and entity have arrived), with the "Loading entity..." overlay gone |
| Usage ready, direct | `#tab-panel section.usage` (`usage.html`) on `?tab=usage`, not "Preparing…" | "Related from"'s heading (`div.font-bold`), once every page of `relatedFrom` has arrived; for a class with none, which renders nothing, the frame after the last page arrived |
| Usage swap | the same panel, after a click on `#tab-usage`, from the click | — |
| Tree ready | `#hierarchy-column .tree [role=treeitem]` (`hierarchy_column.html`), in the page's HTML | `.ols-tree-item[aria-current=true]`, the entity's node, with "Loading tree…", the tree's spinner and its descendant-count placeholders gone |
| Usage count shown | `#tab-usage`'s label once htmx has swapped its count in (`tabs.html`) | — |

- **How much usage is shown when it's ready:** browl, the Usage tab's first page, up to 50 axioms; OLS4, every entity
  in "Related from" (the frontend fetches all its pages, 20 entities each, in parallel, then renders). The results
  give both counts.
- **The swap** is clicked once the Overview, tree and count are all shown, rather than as soon as the Overview is, so
  it doesn't race the count's request; "Overview + swap" adds the two.
- **Slow pages.** A mark not shown within 10 s is recorded as missing and the tab is closed, so a page that keeps the
  browser busy doesn't hold up the next; the marks reach the script as they happen, so a busy page's earlier marks
  are kept. Each metric's figures are over the pages that showed it within 10 s; the others are counted apart, by IRI.
  OLS4 Uberon's four passes ran with an earlier harness, which waited 30 s and then read the marks from the page, so a
  page whose browser stayed busy held up the pass for minutes (up to 4.5 min, and over 20 min under load, when the
  last pass was stopped after 196 of its 200 pages). Their marks are valid; only how long the passes took differs.
- OLS4's "Similar classes" section isn't timed: it needs an embedding model, which the local stack lacks
  (`/api/v2/llm_models` returns `[]`), so it shows "Loading..." for good. Its graph view loads only on a click.

**Cold and warm.** Cold: the stack is stopped, the Docker VM's page cache dropped (`echo 3 > /proc/sys/vm/drop_caches`
in a privileged container), and the stack started again, before each pass; for browl, before each of its two page
kinds (the Overview page with its swap, and the Usage tab's URL), so neither warms the other. Warm: the same pages again,
straight after.

**Under load.** While the browser measures, [`pageload.py`](pageload.py) runs 16 clients on the host, each fetching
whole pages one after another for other entities: for browl, a page's HTML, its count and its Usage panel; for OLS4, the
API calls its class page makes, in the browser's order and parallelism. The browser passes are then repeated, warm, over
the sample's first 100 pages, and the server times taken once more. Uberon's runs, for both tools, also had cold passes
under load, and 200 pages a pass: with 16 clients on the stack, caches warm within seconds, so cold under load says
little, and later runs drop it. Comparisons use the warm passes under load, which both tools have for every ontology.

**Budget.** About 5 minutes of measuring per tool and ontology, besides the load: browser passes of about a minute,
server times and search, and the sweep.

**Server times**, `pageload.py <tool>-page <onto> serial`: one client, keeping its connections, each sampled page once,
cold (after a cold start) and warm. A page's time is all its requests' wall time: browl's HTML, count and Usage panel in
sequence (and its Usage tab's own URL, timed separately); OLS4's API calls, in waves as its frontend makes them (the
ontology and entity; then individuals and `relatedFrom`; its other pages; `treeAncestors`; then the subset property's
children and the tree's counts; and the subset counts if there are subsets). Static files aren't included for either.

**Client-count sweep**, [`s5b-sweep.sh`](s5b-sweep.sh): the background load's page mix and entities, from 1, 2, 4, 8,
16 and 32 clients, 30 s each, with nothing else running: pages/s, page times, errors and requests by HTTP status, memory,
and for OLS4 the "too many clients" lines PostgreSQL logs at each level.

**Search**, [`searchtimes.py`](searchtimes.py): BENCHMARKS.md's queries, one client, a new connection each, after a cold
start and then again. browl: its suggestions fragment and results page. OLS4: the API calls its ontology-scoped search
box and results page make (`entities?search=…&ontologyId=…`, 5 and 10 results). OLS4's search box asks for suggestions
only from 3 characters, after a 300 ms pause, so its two-letter times are API times its UI wouldn't use; the
three-letter queries are given apart.

**Memory**, [`memsample.sh`](memsample.sh): `docker stats` and the cgroup's anonymous memory for each container, about
every 2 s, during the load, idle after it, and through the measurements in use (`browse-alone`, `browse-load`).
`memsummary.py` gives medians, maxima and each phase's peak total. OLS4's dataload runs each step in a container of its
own; their peak resident memory is also in Nextflow's trace (`s5b-ols4-<id>-trace.tsv`).

The driver for a pair is [`s5b-run.sh`](s5b-run.sh); [`s5b_summary.py`](s5b_summary.py) turns the raw data into the
tables below.

### Reproducing S-5b

From the repo root, with Poetry's environment (Playwright's Chromium, as `make browser` installs it) and OLS4's
checkout and images (S-5b setup). Run one stack at a time; each pair's run takes about 10 minutes.

```sh
export OLS=$PWD/../ols4
poetry run python research/S-5/sample_radlex.py ../RadLex/RadLex.owl > research/S-5/data/iris-radlex.txt

# OLS4: load, serve and measure each ontology
research/S-5/ols4-s5b.sh load uberon UBERON research/S-1/data/downloads/uberon.owl http://purl.obolibrary.org/obo/BFO_0000050
research/S-5/ols4-s5b.sh serve uberon
research/S-5/s5b-run.sh ols4 uberon research/S-5/data/iris-uberon.txt
ONTO_URI=http://radlex.org/RID/RadLex.owl BASE_URI=http://www.radlex.org/RID/ \
  research/S-5/ols4-s5b.sh load radlex RID ../RadLex/RadLex.owl
research/S-5/ols4-s5b.sh serve radlex
research/S-5/s5b-run.sh ols4 radlex research/S-5/data/iris-radlex.txt
(cd "$OLS" && HOST_UID=$(id -u) HOST_GID=$(id -g) docker compose -p ols4 stop)

# browl: load and measure each ontology in its own stack
research/S-5/browl-s5-load.sh uberon research/S-1/data/downloads/uberon.owl
research/S-5/s5b-run.sh browl uberon research/S-5/data/iris-uberon.txt
research/S-5/browl-s5.sh uberon stop
research/S-5/browl-s5-load.sh radlex ../RadLex/RadLex.owl
research/S-5/s5b-run.sh browl radlex research/S-5/data/iris-radlex.txt
research/S-5/browl-s5.sh radlex stop

python3 research/S-5/s5b_summary.py uberon radlex
poetry run python research/S-5/ols4-tree-repro.py uberon http://purl.obolibrary.org/obo/UBERON_0004390
```

### S-5b results

Generated by `python3 research/S-5/s5b_summary.py <onto>` from the raw data (`data/s5b-*`; the memory tables keep only
the sweep's totals). Times are p50 / p95 / max in ms.

#### Findings so far (Uberon and RadLex)

- **Pages, one visitor:** browl shows the Overview and tree at 44–45 ms (p50) and its Usage tab's own URL at 28–33 ms;
  OLS4 shows its entity section at 93–99 ms, "Related from" at 115–127 ms and its tree at 181–197 ms. At p95 OLS4 is
  about 4.5× slower (345 against 74–79 ms for the Overview).
- **RadLex** shows the same pattern with smaller gaps: browl's Overview at 34–40 ms (p50) against OLS4's 73 ms,
  browl's Usage tab at 28–33 ms against OLS4's "Related from" at 94–95 ms, and OLS4's tree at 115 ms; no RadLex class
  had a slow tree in OLS4. OLS4's p95s on RadLex are close to its medians (83 ms for its entity section), unlike
  Uberon's.
- **Pages under load:** browl slows much more. browl hasn't been tuned for concurrency yet; its throughput falling
  as clients are added is tracked as P-24b ([#278](https://github.com/jclerman/browl/issues/278)). With 16 clients
  loading other pages, its Overview takes 200–239 ms, against OLS4's 124–136 ms, as browl's server, which renders each
  page, saturates at 82–88 pages/s from 2 clients, while OLS4's API scales to about 95 pages/s at 16 on Uberon, and
  182 on RadLex (sweep). The page cache (P-21) raised browl's peak from 61 pages/s on Uberon, and cut its Overview
  under load from 273 ms; the sweep revisits pages, so some of its requests are cache hits.
- **OLS4's tree, for some classes, never finishes.** 6 of the 200 classes (`UBERON_0004317`, `_0004337`, `_0004390`,
  `_1200281`, `_3000896`, `_4200158`) took over 10 s or never showed the class's tree node, in every pass.
  [`ols4-tree-repro.py`](ols4-tree-repro.py), without the measuring script, reproduces it: UBERON_0004390's tree
  renders 54,866 nodes, its node showing after 18.9 s; UBERON_1200281's node hadn't shown after 60 s, and the
  browser's main thread stayed busy (over 20 min, in one pass under load). Heart's tree has 347 nodes and shows in
  0.3 s. These classes' Overview and "Related from" times are normal.
- **OLS4's PostgreSQL connection limit.** OLS4's dataload writes `max_connections = 10` into PostgreSQL's
  configuration (`dataload/load_into_postgres.py`, line 424), and the backend's connection pool (HikariCP) is allowed
  up to 30. At 16 clients and more the pool tries to grow, PostgreSQL refuses ("FATAL: sorry, too many clients
  already", about 8,800 times through the passes under load, and 67–75 times in each 30 s sweep level from 16
  clients), and requests wait for one of the 10 connections. None failed: every request in the background load and the
  sweep got a 2xx, and no browser page under load showed an error. So OLS4's figures under load are those of its
  default setup, whose throughput the 10 connections may cap; the setup wasn't changed.
- **Search:** OLS4's API answers autocomplete in 2 ms and full search in 9 ms (p50), browl in 27 and 32 ms.
- **Server times** (one client, the whole page): browl 24 ms cold and 3 ms warm, from its page cache; OLS4 50–53 ms.
  In the browser, browl's Overview takes about 40 ms beyond its server time, almost all of it the browser's own work;
  OLS4's page adds about 50 ms to its API calls before its entity section shows.
- **Load:** browl is serving 24.5–26.2 s after the upload starts (BENCHMARKS.md's stages; S-5a's lower bound was
  14 s), and has its Usage table 7 s later; OLS4's dataload takes 79–83 s, plus 9 s to start serving (S-5a: 65–78 s).
- **Memory:** idle after a restart, browl's stack uses 0.97 GiB and OLS4's 0.66 GiB. Browsing under load, both reach
  about 1.5 GiB. Straight after a load browl's stack holds 1.4–1.6 GiB, which a restart gives back. OLS4's dataload peaks
  near 4 GiB (`rdf2json` 3.5 GB).

#### Uberon, every figure

##### Loads, uberon (s)

| File | Job or dataload | Stages | Serving after | Usage table after serving | Disk (MB) |
| --- | --- | --- | --- | --- | --- |
| `s5b-browl-uberon-load.json` | 25.8 | uploading 0.5, imports 1.8, reasoning 0.0, loading 6.1, pre-caching 17.3 | 26.2 | 7.2 | store 178, derived 88, usages 19, uploads 92 |
| `s5b-browl-uberon-load2.json` | 24.3 | uploading 0.5, imports 1.6, reasoning 0.0, loading 5.4, pre-caching 16.8 | 24.5 | 7.0 | store 178, derived 88, usages 19, uploads 92 |
| `run1-s5b-ols4-uberon-load.json` | 83 | see `-trace.tsv` | `compose up` + 8.8 | — | PostgreSQL 305, text tagger 4, work 2117 |
| `run2-s5b-ols4-uberon-load.json` | 79 | see `-trace.tsv` | `compose up` + 8.8 | — | PostgreSQL 305, text tagger 4, work 2116 |
| `s5b-ols4-uberon-load.json` | 83 | see `-trace.tsv` | `compose up` + 8.8 | — | PostgreSQL 306, text tagger 4, work 2117 |

##### Browser page timings, uberon

| Tool | Pass | Overview ready | Usage ready, direct | Usage swap | Overview + swap | Tree ready | Usage count shown | Pages | Slow |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| browl | cold | 45 / 79 / 280 | 33 / 83 / 209 | 14 / 65 / 137 | 59 / 138 / 322 | 45 / 79 / 280 | 62 / 104 / 314 | 400 | 0 |
| browl | warm | 44 / 74 / 129 | 28 / 45 / 87 | 14 / 51 / 177 | 59 / 106 / 306 | 44 / 74 / 130 | 62 / 92 / 179 | 400 | 0 |
| browl | warm-load | 239 / 323 / 360 | 243 / 377 / 658 | 103 / 246 / 444 | 358 / 539 / 714 | 239 / 323 / 360 | 331 / 413 / 473 | 200 | 0 |
| ols4 | cold | 99 / 345 / 1344 | 127 / 367 / 1406 | — | — | 197 / 828 / 3902 | — | 200 | 6 |
| ols4 | warm | 93 / 346 / 766 | 115 / 370 / 878 | — | — | 181 / 617 / 3551 | — | 200 | 6 |
| ols4 | cold-load | 124 / 434 / 1143 | 153 / 486 / 1171 | — | — | 249 / 732 / 3836 | — | 200 | 6 |
| ols4 | warm-load | 136 / 436 / 1418 | 166 / 485 / 1429 | — | — | 274 / 815 / 3802 | — | 196 | 5 |

Slow: pages with a mark later than 10 s or never shown, left out of that mark's figures. They were:

- ols4: `UBERON_0004317 (tree)`; `UBERON_0004337 (tree)`; `UBERON_0004390 (tree)`; `UBERON_1200281 (tree)`;
  `UBERON_3000896 (tree)`; `UBERON_4200158 (tree)`

Usage content shown when ready, uberon: browl, axioms on the Usage tab's first page: median 0, max 50; OLS4, Related
from entities: median 0, max 104, over up to 6 API pages

##### Server times, uberon (one client; page = all its requests)

| Tool | Pass | Page | Calls (p50 / p95 / max) |
| --- | --- | --- | --- |
| browl | cold | 24 / 52 / 236 | overview 16 / 30 / 169; usage-count 2 / 3 / 5; usage-panel 4 / 24 / 96; usage-page 6 / 28 / 118 |
| browl | warm | 3 / 4 / 6 | overview 1 / 1 / 2; usage-count 1 / 2 / 2; usage-panel 1 / 1 / 2; usage-page 1 / 2 / 2 |
| browl | warm-load | 268 / 417 / 539 | overview 149 / 213 / 254; usage-count 30 / 54 / 77; usage-panel 88 / 202 / 283; usage-page 144 / 238 / 345 |
| ols4 | cold | 53 / 71 / 128 | ontology 3 / 4 / 6; entity 3 / 4 / 6; individuals 2 / 4 / 5; related-from 2 / 10 / 22; tree-ancestors 11 / 20 / 27; subsets 4 / 8 / 13; tree-counts 15 / 18 / 26; subset-facets 20 / 23 / 27; related-from-more 28 / 42 / 42 |
| ols4 | warm | 50 / 62 / 73 | ontology 2 / 3 / 4; entity 2 / 3 / 4; individuals 2 / 2 / 4; related-from 2 / 7 / 12; tree-ancestors 9 / 16 / 20; subsets 4 / 7 / 8; tree-counts 15 / 16 / 17; subset-facets 20 / 21 / 23; related-from-more 11 / 14 / 14 |
| ols4 | warm-load | 88 / 127 / 158 | ontology 6 / 13 / 26; entity 5 / 12 / 24; individuals 4 / 10 / 21; related-from 5 / 16 / 32; tree-ancestors 15 / 31 / 50; subsets 8 / 17 / 33; tree-counts 26 / 40 / 79; subset-facets 28 / 52 / 70; related-from-more 22 / 29 / 29 |

##### Search, uberon (first run after a cold start, then again)

| Tool | Run | Autocomplete, 421 | Autocomplete, 300 three-letter | Full search, 121 |
| --- | --- | --- | --- | --- |
| browl | cold | 27 / 31 / 94 | 27 / 30 / 46 | 32 / 44 / 69 |
| browl | warm | 27 / 29 / 44 | 27 / 31 / 44 | 32 / 43 / 63 |
| ols4 | cold | 2 / 19 / 112 | 2 / 6 / 8 | 9 / 34 / 51 |
| ols4 | warm | 2 / 12 / 34 | 1 / 4 / 6 | 8 / 34 / 61 |

##### Background load, uberon (16 clients, during each pass under load)

| Tool | Pages/s | Page p50 / p95 / max |
| --- | --- | --- |
| browl | 62.1 | 273 / 417 / 1036 |
| ols4 | 88.7 | 176 / 222 / 950 |
| ols4 | 80.8 | 191 / 260 / 1840 |
| ols4 | 94.7 | 166 / 209 / 296 |

##### Client-count sweep, uberon (whole pages, 30 s a level, nothing else running)

| Tool | Clients | Pages/s | Page p50 / p95 / max | Errors | Requests by status | PostgreSQL refusals |
| --- | --- | --- | --- | --- | --- | --- |
| browl | 1 | 48.3 | 19 / 38 / 1177 | 0 | {'2xx': 4482} | — |
| browl | 2 | 81.9 | 24 / 45 / 116 | 0 | {'2xx': 7377} | — |
| browl | 4 | 83.4 | 48 / 85 / 394 | 0 | {'2xx': 7512} | — |
| browl | 8 | 72.2 | 115 / 185 / 526 | 0 | {'2xx': 6510} | — |
| browl | 16 | 70.8 | 241 / 365 / 537 | 0 | {'2xx': 6384} | — |
| browl | 32 | 67.3 | 517 / 730 / 1159 | 0 | {'2xx': 6093} | — |
| ols4 | 1 | 16.5 | 60 / 71 / 144 | 0 | {'2xx': 3980} | 6 |
| ols4 | 2 | 32.0 | 60 / 82 / 184 | 0 | {'2xx': 7712} | 6 |
| ols4 | 4 | 62.3 | 62 / 83 / 186 | 0 | {'2xx': 15021} | 6 |
| ols4 | 8 | 82.4 | 91 / 135 / 428 | 0 | {'2xx': 19893} | 6 |
| ols4 | 16 | 95.5 | 162 / 213 / 362 | 0 | {'2xx': 23036} | 75 |
| ols4 | 32 | 91.2 | 339 / 454 / 825 | 0 | {'2xx': 22079} | 67 |

##### Memory, uberon (MiB: docker stats median / max; anonymous median / max)

| Tool | File | Phase | Container | docker stats | Anonymous |
| --- | --- | --- | --- | --- | --- |
| browl | mem | load | browl-s5-uberon-app-1 | 942 / 1462 | 611 / 1229 |
| browl | mem | load | browl-s5-uberon-fuseki-1 | 441 / 549 | 434 / 543 |
| browl | mem | load | browl-s5-uberon-sandbox-1 | 44 / 44 | 47 / 49 |
| browl | mem | idle-after-load | browl-s5-uberon-app-1 | 966 / 966 | 629 / 630 |
| browl | mem | idle-after-load | browl-s5-uberon-fuseki-1 | 547 / 547 | 543 / 545 |
| browl | mem | idle-after-load | browl-s5-uberon-sandbox-1 | 44 / 44 | 46 / 47 |
| browl | mem | load | total | 1534 / 1706 | — |
| browl | mem | idle-after-load | total | 1556 / 1556 | — |
| browl | mem2 | load | browl-s5-uberon-app-1 | 1001 / 1563 | 649 / 1319 |
| browl | mem2 | load | browl-s5-uberon-fuseki-1 | 546 / 659 | 543 / 649 |
| browl | mem2 | load | browl-s5-uberon-sandbox-1 | 44 / 44 | 46 / 49 |
| browl | mem2 | idle-after-load | browl-s5-uberon-app-1 | 983 / 983 | 646 / 648 |
| browl | mem2 | idle-after-load | browl-s5-uberon-fuseki-1 | 652 / 652 | 649 / 649 |
| browl | mem2 | idle-after-load | browl-s5-uberon-sandbox-1 | 44 / 44 | 46 / 47 |
| browl | mem2 | load | total | 1675 / 2153 | — |
| browl | mem2 | idle-after-load | total | 1679 / 1679 | — |
| browl | use-mem | idle | browl-s5-uberon-app-1 | 560 / 560 | 429 / 430 |
| browl | use-mem | idle | browl-s5-uberon-fuseki-1 | 363 / 363 | 197 / 199 |
| browl | use-mem | idle | browl-s5-uberon-sandbox-1 | 70 / 70 | 47 / 47 |
| browl | use-mem | browse-alone | browl-s5-uberon-app-1 | 557 / 621 | 430 / 498 |
| browl | use-mem | browse-alone | browl-s5-uberon-fuseki-1 | 361 / 676 | 195 / 322 |
| browl | use-mem | browse-alone | browl-s5-uberon-sandbox-1 | 70 / 71 | 46 / 53 |
| browl | use-mem | browse-load | browl-s5-uberon-app-1 | 747 / 752 | 613 / 621 |
| browl | use-mem | browse-load | browl-s5-uberon-fuseki-1 | 735 / 739 | 376 / 382 |
| browl | use-mem | browse-load | browl-s5-uberon-sandbox-1 | 70 / 76 | 46 / 53 |
| browl | use-mem | idle | total | 992 / 993 | — |
| browl | use-mem | browse-alone | total | 984 / 1355 | — |
| browl | use-mem | browse-load | total | 1553 / 1561 | — |
| browl | sweep-mem | sweep-1 | total | 1561 / 1564 | — |
| browl | sweep-mem | sweep-2 | total | 1564 / 1565 | — |
| browl | sweep-mem | sweep-4 | total | 1563 / 1565 | — |
| browl | sweep-mem | sweep-8 | total | 1565 / 1566 | — |
| browl | sweep-mem | sweep-16 | total | 1564 / 1566 | — |
| browl | sweep-mem | sweep-32 | total | 1578 / 1579 | — |
| ols4 | load-mem | load | total | 681 / 3980 | — |
| ols4 | idle-mem | idle | ols4-ols4-postgres-1 | 101 / 105 | 23 / 26 |
| ols4 | idle-mem | idle | ols4-ols4-backend-1 | 510 / 511 | 428 / 428 |
| ols4 | idle-mem | idle | ols4-ols4-frontend-1 | 64 / 64 | 21 / 21 |
| ols4 | idle-mem | idle | total | 676 / 679 | — |
| ols4 | use-mem | idle | ols4-ols4-postgres-1 | 97 / 98 | 21 / 21 |
| ols4 | use-mem | idle | ols4-ols4-backend-1 | 502 / 502 | 417 / 417 |
| ols4 | use-mem | idle | ols4-ols4-frontend-1 | 62 / 63 | 19 / 19 |
| ols4 | use-mem | browse-alone | ols4-ols4-postgres-1 | 207 / 213 | 58 / 69 |
| ols4 | use-mem | browse-alone | ols4-ols4-backend-1 | 607 / 651 | 524 / 571 |
| ols4 | use-mem | browse-alone | ols4-ols4-frontend-1 | 73 / 79 | 26 / 30 |
| ols4 | use-mem | browse-load | ols4-ols4-postgres-1 | 278 / 293 | 89 / 102 |
| ols4 | use-mem | browse-load | ols4-ols4-backend-1 | 1193 / 1469 | 1104 / 1384 |
| ols4 | use-mem | browse-load | ols4-ols4-frontend-1 | 75 / 82 | 25 / 30 |
| ols4 | use-mem | idle | total | 661 / 662 | — |
| ols4 | use-mem | browse-alone | total | 892 / 942 | — |
| ols4 | use-mem | browse-load | total | 1550 / 1833 | — |
| ols4 | sweep-mem | sweep-1 | total | 1827 / 1830 | — |
| ols4 | sweep-mem | sweep-2 | total | 1825 / 1830 | — |
| ols4 | sweep-mem | sweep-4 | total | 1827 / 1831 | — |
| ols4 | sweep-mem | sweep-8 | total | 1827 / 1833 | — |
| ols4 | sweep-mem | sweep-16 | total | 1831 / 1835 | — |
| ols4 | sweep-mem | sweep-32 | total | 1842 / 1852 | — |

#### RadLex, every figure

##### Loads, radlex (s)

| File | Job or dataload | Stages | Serving after | Usage table after serving | Disk (MB) |
| --- | --- | --- | --- | --- | --- |
| `s5b-browl-radlex-load.json` | 20.9 | uploading 0.3, imports 1.3, reasoning 0.0, loading 4.7, pre-caching 14.5 | 21.4 | 4.6 | store 103, derived 131, usages 14, uploads 51 |
| `s5b-browl-radlex-load2.json` | 19.2 | uploading 0.3, imports 1.3, reasoning 0.0, loading 4.8, pre-caching 12.7 | 19.5 | 4.4 | store 103, derived 131, usages 14, uploads 51 |
| `s5b-ols4-radlex-load.json` | 79 | see `-trace.tsv` | `compose up` + 8.8 | — | PostgreSQL 361, text tagger 13, work 2180 |

##### Browser page timings, radlex

| Tool | Pass | Overview ready | Usage ready, direct | Usage swap | Overview + swap | Tree ready | Usage count shown | Pages | Slow |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| browl | cold | 40 / 58 / 325 | 33 / 62 / 427 | 16 / 31 / 112 | 58 / 84 / 437 | 40 / 58 / 325 | 49 / 77 / 420 | 400 | 0 |
| browl | warm | 34 / 47 / 278 | 28 / 38 / 101 | 15 / 32 / 65 | 54 / 77 / 344 | 34 / 48 / 278 | 47 / 65 / 416 | 400 | 0 |
| browl | warm-load | 200 / 268 / 574 | 229 / 321 / 604 | 100 / 180 / 329 | 304 / 395 / 806 | 201 / 268 / 576 | 294 / 359 / 871 | 200 | 0 |
| ols4 | cold | 73 / 83 / 184 | 95 / 100 / 497 | — | — | 116 / 131 / 362 | — | 200 | 0 |
| ols4 | warm | 73 / 83 / 138 | 94 / 100 / 192 | — | — | 115 / 131 / 215 | — | 200 | 0 |
| ols4 | warm-load | 101 / 138 / 166 | 126 / 180 / 354 | — | — | 175 / 227 / 264 | — | 100 | 0 |

Slow: no page had a mark later than 10 s or never shown.

Usage content shown when ready, radlex: browl, axioms on the Usage tab's first page: median 1, max 50; OLS4, Related
from entities: median 0, max 403, over up to 21 API pages

##### Server times, radlex (one client; page = all its requests)

| Tool | Pass | Page | Calls (p50 / p95 / max) |
| --- | --- | --- | --- |
| browl | cold | 24 / 72 / 302 | overview 15 / 46 / 232; usage-count 2 / 3 / 33; usage-panel 8 / 21 / 91; usage-page 11 / 30 / 67 |
| browl | warm | 3 / 6 / 9 | overview 1 / 2 / 2; usage-count 1 / 2 / 4; usage-panel 1 / 2 / 4; usage-page 1 / 2 / 3 |
| browl | warm-load | 243 / 335 / 599 | overview 124 / 175 / 294; usage-count 27 / 45 / 85; usage-panel 89 / 148 / 285; usage-page 129 / 206 / 447 |
| ols4 | cold | 30 / 42 / 330 | ontology 2 / 4 / 6; entity 2 / 4 / 22; individuals 2 / 4 / 5; related-from 2 / 6 / 110; tree-ancestors 5 / 9 / 28; subsets 2 / 5 / 10; tree-counts 18 / 23 / 33; related-from-more 92 / 148 / 152 |
| ols4 | warm | 27 / 31 / 107 | ontology 2 / 3 / 5; entity 2 / 2 / 7; individuals 2 / 2 / 3; related-from 2 / 4 / 28; tree-ancestors 3 / 4 / 6; subsets 2 / 2 / 8; tree-counts 17 / 19 / 25; related-from-more 31 / 39 / 51 |
| ols4 | warm-load | 42 / 63 / 157 | ontology 4 / 8 / 14; entity 4 / 9 / 13; individuals 4 / 9 / 16; related-from 4 / 10 / 41; tree-ancestors 5 / 11 / 16; subsets 3 / 8 / 15; tree-counts 25 / 42 / 62; related-from-more 39 / 62 / 63 |

##### Search, radlex (first run after a cold start, then again)

| Tool | Run | Autocomplete, 421 | Autocomplete, 300 three-letter | Full search, 121 |
| --- | --- | --- | --- | --- |
| browl | cold | 14 / 19 / 70 | 15 / 18 / 26 | 17 / 20 / 43 |
| browl | warm | 14 / 16 / 19 | 14 / 16 / 19 | 17 / 23 / 58 |
| ols4 | cold | 3 / 15 / 157 | 3 / 5 / 10 | 6 / 51 / 215 |
| ols4 | warm | 2 / 9 / 145 | 2 / 4 / 8 | 4 / 56 / 205 |

##### Background load, radlex (16 clients, during each pass under load)

| Tool | Pages/s | Page p50 / p95 / max |
| --- | --- | --- |
| browl | 69.7 | 248 / 347 / 738 |
| ols4 | 147.7 | 102 / 156 / 565 |

##### Client-count sweep, radlex (whole pages, 30 s a level, nothing else running)

| Tool | Clients | Pages/s | Page p50 / p95 / max | Errors | Requests by status | PostgreSQL refusals |
| --- | --- | --- | --- | --- | --- | --- |
| browl | 1 | 59.4 | 18 / 28 / 76 | 0 | {'2xx': 5355} | — |
| browl | 2 | 88.4 | 24 / 38 / 123 | 0 | {'2xx': 7962} | — |
| browl | 4 | 85.6 | 49 / 79 / 317 | 0 | {'2xx': 7719} | — |
| browl | 8 | 81.7 | 106 / 150 / 302 | 0 | {'2xx': 7368} | — |
| browl | 16 | 77.9 | 226 / 315 / 560 | 0 | {'2xx': 7035} | — |
| browl | 32 | 75.5 | 466 / 634 / 1195 | 0 | {'2xx': 6840} | — |
| ols4 | 1 | 35.7 | 28 / 33 / 56 | 0 | {'2xx': 7495} | 6 |
| ols4 | 2 | 70.6 | 28 / 34 / 67 | 0 | {'2xx': 14854} | 6 |
| ols4 | 4 | 125.6 | 31 / 39 / 68 | 0 | {'2xx': 26401} | 6 |
| ols4 | 8 | 166.5 | 46 / 62 / 135 | 0 | {'2xx': 35034} | 13 |
| ols4 | 16 | 181.7 | 86 / 110 / 233 | 0 | {'2xx': 38235} | 155 |
| ols4 | 32 | 168.7 | 182 / 235 / 409 | 0 | {'2xx': 35578} | 143 |

##### Memory, radlex (MiB: docker stats median / max; anonymous median / max)

| Tool | File | Phase | Container | docker stats | Anonymous |
| --- | --- | --- | --- | --- | --- |
| browl | mem | load | browl-s5-radlex-app-1 | 928 / 1615 | 640 / 1341 |
| browl | mem | load | browl-s5-radlex-fuseki-1 | 370 / 492 | 369 / 486 |
| browl | mem | load | browl-s5-radlex-sandbox-1 | 43 / 43 | 45 / 49 |
| browl | mem | idle-after-load | browl-s5-radlex-app-1 | 928 / 928 | 642 / 643 |
| browl | mem | idle-after-load | browl-s5-radlex-fuseki-1 | 490 / 492 | 488 / 488 |
| browl | mem | idle-after-load | browl-s5-radlex-sandbox-1 | 43 / 43 | 46 / 49 |
| browl | mem | load | total | 1362 / 1824 | — |
| browl | mem | idle-after-load | total | 1462 / 1464 | — |
| browl | mem2 | load | browl-s5-radlex-app-1 | 936 / 1370 | 650 / 1273 |
| browl | mem2 | load | browl-s5-radlex-fuseki-1 | 490 / 491 | 488 / 489 |
| browl | mem2 | load | browl-s5-radlex-sandbox-1 | 43 / 44 | 47 / 49 |
| browl | mem2 | idle-after-load | browl-s5-radlex-app-1 | 936 / 936 | 650 / 650 |
| browl | mem2 | idle-after-load | browl-s5-radlex-fuseki-1 | 492 / 492 | 489 / 489 |
| browl | mem2 | idle-after-load | browl-s5-radlex-sandbox-1 | 43 / 44 | 46 / 48 |
| browl | mem2 | load | total | 1470 / 1904 | — |
| browl | mem2 | idle-after-load | total | 1470 / 1471 | — |
| browl | use-mem | idle | browl-s5-radlex-app-1 | 559 / 560 | 429 / 431 |
| browl | use-mem | idle | browl-s5-radlex-fuseki-1 | 363 / 364 | 193 / 195 |
| browl | use-mem | idle | browl-s5-radlex-sandbox-1 | 70 / 71 | 46 / 47 |
| browl | use-mem | browse-alone | browl-s5-radlex-app-1 | 561 / 611 | 434 / 488 |
| browl | use-mem | browse-alone | browl-s5-radlex-fuseki-1 | 367 / 572 | 198 / 276 |
| browl | use-mem | browse-alone | browl-s5-radlex-sandbox-1 | 70 / 71 | 46 / 49 |
| browl | use-mem | browse-load | browl-s5-radlex-app-1 | 743 / 752 | 610 / 624 |
| browl | use-mem | browse-load | browl-s5-radlex-fuseki-1 | 687 / 689 | 385 / 397 |
| browl | use-mem | browse-load | browl-s5-radlex-sandbox-1 | 70 / 71 | 46 / 53 |
| browl | use-mem | idle | total | 993 / 994 | — |
| browl | use-mem | browse-alone | total | 989 / 1250 | — |
| browl | use-mem | browse-load | total | 1500 / 1510 | — |
| browl | sweep-mem | sweep-1 | total | 1511 / 1513 | — |
| browl | sweep-mem | sweep-2 | total | 1517 / 1528 | — |
| browl | sweep-mem | sweep-4 | total | 1530 / 1531 | — |
| browl | sweep-mem | sweep-8 | total | 1532 / 1532 | — |
| browl | sweep-mem | sweep-16 | total | 1533 / 1534 | — |
| browl | sweep-mem | sweep-32 | total | 1536 / 1541 | — |
| ols4 | load-mem | load | total | 815 / 4013 | — |
| ols4 | idle-mem | idle | ols4-ols4-postgres-1 | 126 / 129 | 35 / 38 |
| ols4 | idle-mem | idle | ols4-ols4-backend-1 | 551 / 551 | 466 / 466 |
| ols4 | idle-mem | idle | ols4-ols4-frontend-1 | 62 / 63 | 19 / 19 |
| ols4 | idle-mem | idle | total | 738 / 742 | — |
| ols4 | use-mem | idle | ols4-ols4-postgres-1 | 122 / 122 | 34 / 34 |
| ols4 | use-mem | idle | ols4-ols4-backend-1 | 560 / 560 | 475 / 476 |
| ols4 | use-mem | idle | ols4-ols4-frontend-1 | 62 / 63 | 19 / 21 |
| ols4 | use-mem | browse-alone | ols4-ols4-postgres-1 | 192 / 266 | 38 / 94 |
| ols4 | use-mem | browse-alone | ols4-ols4-backend-1 | 628 / 854 | 556 / 769 |
| ols4 | use-mem | browse-alone | ols4-ols4-frontend-1 | 65 / 75 | 21 / 28 |
| ols4 | use-mem | browse-load | ols4-ols4-postgres-1 | 324 / 332 | 99 / 106 |
| ols4 | use-mem | browse-load | ols4-ols4-backend-1 | 1314 / 1332 | 1220 / 1241 |
| ols4 | use-mem | browse-load | ols4-ols4-frontend-1 | 72 / 74 | 21 / 25 |
| ols4 | use-mem | idle | total | 743 / 744 | — |
| ols4 | use-mem | browse-alone | total | 842 / 1184 | — |
| ols4 | use-mem | browse-load | total | 1709 / 1737 | — |
| ols4 | sweep-mem | sweep-1 | total | 1728 / 1733 | — |
| ols4 | sweep-mem | sweep-2 | total | 1727 / 1730 | — |
| ols4 | sweep-mem | sweep-4 | total | 1727 / 1732 | — |
| ols4 | sweep-mem | sweep-8 | total | 1731 / 1737 | — |
| ols4 | sweep-mem | sweep-16 | total | 1733 / 1740 | — |
| ols4 | sweep-mem | sweep-32 | total | 1742 / 1744 | — |

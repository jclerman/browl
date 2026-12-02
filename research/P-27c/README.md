# P-27c: the usage table — measurements

Measurements behind P-27c ([#110](https://github.com/jclerman/browl/issues/110)): the usage table's bulk build, and the
Usage tab's pages read from it. The decisions are in [DESIGN.md §2.5](../../docs/DESIGN.md#25-derived-data-pre-caching)
(the table) and [§2.8](../../docs/DESIGN.md#28-entity-pages) (the tab); this records how they were measured, and the
build's history.

## Setup

- S-7's setup ([`research/S-7/README.md`](../S-7/README.md)): the Mac, Fuseki 6.2.0 serving S-4's TDB2 stores as
  `/gen-1` (`research/S-7/fuseki.sh`), and the derived databases P-27b's bench built (`research/P-27b/data/NAME/derived`,
  linked as `data/NAME/derived`).
- `bench.py` builds the table for generation 1 and times its phases (preparing the ranks and counting, the scan, the
  writing), samples the process's memory, and records the file's size: `data/NAME-build.json`.
- `pages.py` times the tab's pages once the table is ready (N-3): `data/NAME-pages.json`.
- `streamed.py` times the streamed pages again, with a property's values read per page: `data/NAME-streamed.json`.
- `scan.py` times browl's bulk SELECT client reading every triple alone.

```sh
poetry run python research/P-27c/bench.py http://localhost:3031 ncbitaxon --runs 1
poetry run python research/P-27c/pages.py http://localhost:3031 ncbitaxon
```

## The build

| | total | of which: scan | writing share | triples in all | usages | file |
| --- | --- | --- | --- | --- | --- | --- |
| NCBITaxon | 253 s | 186 s | 0.27 | 24.0 M | 21.9 M | 528 MiB |
| Uberon | 6.9–7.7 s | 5.1–5.8 s | 0.24–0.26 | 1.17 M | 601 K | 14 MiB |
| HPO | 5.3–6.0 s | 3.9–4.7 s | 0.23–0.26 | 0.91 M | 467 K | 11 MiB |

NCBITaxon's steps:

- **Ranking** every entity IRI in name order: 6 s. The count of the triples the scan reads runs meanwhile: 3 s for
  every triple, 4.3 s with the scan's filter (as now), and 2.3 s for every triple less the left-out ones counted from
  the `rdf:type` index; the filtered count is the simplest, and hidden behind the ranking.
- **The scan:** 186 s, Python-bound at 9 µs per triple; parsing the TSV takes half, and Fuseki sends it in 86 s. It
  leaves out the `rdf:type` triples whose object is OWL's vocabulary and no entity: 3.56 M of 24.03 M (15%), so it
  reads 20.47 M.
- **The positions:** 68 s, the window function sorting 21.9 M rows.
- **Memory:** the process peaked at 1.4 GB, growing by about 1.3 GB: mostly the ranks (an IRI → rank dict of 3 M
  entries) and SQLite's caches (256 MiB for the table, whose sort spills to temporary files beyond it, and 64 MiB for
  the scratch file). Building the ranks and ids from one sorted list of tuples, rather than sorting the IRIs by key,
  measured the same peak on 3 M synthetic IRIs (656 vs 667 MiB), so it wasn't changed.

## The subjects' step (P-33)

P-33 added a step to the writing: `usage_subject`, each entity's runs of usages by subject, so the JSON API can page
them by subject. `bench.py` times the positions' statement (`positions_s`), the counts' (`counts_s`), the subjects'
(`subjects_s`) and the whole writing step (`finish_s`); the file's tables' sizes include `usage_subject`.

It first filled `usage_subject` for every entity, by one `INSERT … SELECT … GROUP BY entity, subject, subject_term`
over `usage`, and counted `usage_count` from it:

| | total | scan | positions | subjects | file | of which `usage_subject` | subject runs |
| --- | --- | --- | --- | --- | --- | --- | --- |
| NCBITaxon | 304 s (was 253 s) | 197 s | 57 s | 40 s | 915 MiB (was 528) | 387 MiB | 21.4 M |
| Uberon | 7.5–8.4 s | 5.2–6.1 s | 1.1 s | 0.4 s | 19.5 MiB (was 14) | 5.4 MiB | 362 K |
| HPO | 6.0–7.0 s | 4.2–5.1 s | 0.9 s | 0.4 s | 16.3 MiB (was 11) | 5.1 MiB | 329 K |

Nearly every NCBITaxon usage is its subject's only one for that entity (21.4 M runs of 21.9 M usages): only 11 of its
267,509 used entities have a subject of several usages. For any other entity the n-th subject is the n-th usage, so
the table's rows say nothing the reads can't work out. So now only those entities get rows, and the reads take any
other's subject n as its usage at position n, one usage each (`usage_count.subjects` equal to its `listed`):

- **The counts** (`_COUNTS`) come first, from `usage`: each entity's usages, less those whose subject is the previous
  usage's (a join of each `usage` row with the next by key), since a subject's usages are one run in the tab's order.
  Both read `usage` in key order with no sort: 6 s on NCBITaxon.
- **The subjects** (`_SUBJECTS`): the same `GROUP BY`, over only the entities whose subjects are fewer than their
  usages: 7.9 s on NCBITaxon, whose 11 such entities hold 4.76 M of its usages and 4.33 M runs.

| | total | scan | positions | counts | subjects | file | of which `usage_subject` | subject runs | entities with runs |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| NCBITaxon | 270 s | 189 s | 59 s | 6.0 s | 7.9 s | 608 MiB | 80 MiB | 4.33 M | 11 |
| Uberon | 7.6–8.7 s | 5.3–6.2 s | 1.1 s | 0.2 s | 0.4 s | 18.3 MiB | 4.3 MiB | 281 K | 6,181 |
| HPO | 5.9–6.7 s | 4.2–4.9 s | 0.8–0.9 s | 0.1 s | 0.3 s | 14.5 MiB | 3.3 MiB | 206 K | 3,366 |

- NCBITaxon's counts and subjects took 14 s, against the full table's 40 s, and its file 608 MiB, against 915 (528
  without `usage_subject`). Its build, 270 s, is 17 s over the 253 s before P-33: the counts' and subjects' 14 s, and
  the scan's run-to-run spread (186–197 s). Its process peaked at 1.9 GB (1.4 GB before P-33, 1.7–2.7 GB with the full table).
- Many more of Uberon's and HPO's entities have a subject of several usages (6,181 of 15,713, and 3,366 of 16,275), so
  their files shrink less: by 1.2 and 1.8 MiB. Their counts and subjects take 0.4–0.6 s, as the full
  table did. 3 runs each; NCBITaxon one.
- Measured on a copy of NCBITaxon's full table, ways to tell which entities have a subject of several usages: the
  self-join (as built) 5.3 s; the same in Python, reading `usage` in order, 8.0 s; `count(DISTINCT subject)` per
  entity 9.3 s; `lag()` over each entity's usages 18 s; the full `GROUP BY` 39 s. Each entity's runs, found as the
  usages whose subject isn't the previous one's and numbered with `row_number()` and `lead()`, took 5.2 s against
  the restricted `GROUP BY`'s 7.4 s; not worth a second way of finding the runs.

## History

- A first version took 302 s, with the scan's rows handled in plain Python and the ranks sorted in SQL. The scan's own
  code (`_Scan.add`), leaving out the declarations, and sorting the ranks in Python brought it to 253 s.
- The scan's estimate first counted every triple, so it overstated the scan's length by 15% on NCBITaxon and dropped
  when the scan ended; the count now applies the scan's filter. Run again with it, NCBITaxon's build counted
  20,465,221 triples, as many as the scan read, and took 259 s (preparing and counting 9.6 s, the scan 191 s), the
  same usages and file.
- The positions' step once ended by deleting the staged rows, which only moved the scratch file's pages to its
  freelist; the file is deleted after the build, so that was dropped.

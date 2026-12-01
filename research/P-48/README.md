# P-48: the Individuals tab and list — measurements

Measurements behind P-48 ([#164](https://github.com/jclerman/browl/issues/164)): the members hook's build time and
size, and N-3 for the Individuals tab and the list of every named individual. The decisions are in
[DESIGN.md §2.5](../../docs/DESIGN.md#25-derived-data-pre-caching) (`member`),
[§2.8](../../docs/DESIGN.md#28-entity-pages) (the tab) and [§2.9](../../docs/DESIGN.md#29-page-layout) (the list);
this records how they were measured.

## Setup

- S-7's setup ([`research/S-7/README.md`](../S-7/README.md)): the Mac, Fuseki 6.2.0 serving S-4's TDB2 stores as
  `/gen-1` (`research/S-7/fuseki.sh`, with `JAVA_HOME` set to Java 21), one at a time. Measured 2026-11-30.
- `build.py` builds a derived database with the entities, names and members hooks, times each hook from the stage's
  progress reports (the members hook's time includes the build's end), and its query alone, and records `member`'s
  rows and sizes: `data/NAME.json`.
- `pages.py` runs the app in a test client on a full pre-cache, and times every page of every class's Individuals tab
  and of the list, whole and as a panel alone: `data/NAME-pages.json`.

```sh
poetry run python research/P-48/build.py http://localhost:3031 uberon --runs 3
poetry run python research/P-48/pages.py http://localhost:3031 uberon
```

## The hook

Medians of 2–3 runs, in seconds:

| | members hook | its query | named individuals | memberships | classes with members |
| --- | --- | --- | --- | --- | --- |
| NCBITaxon | 0.54 | under 0.01 | 0 | 0 | 0 |
| Uberon | 0.02 | under 0.01 | 67 | 49 | 1 |
| HPO | 0.03 | under 0.01 | 0 | 0 | 0 |

- **The query** starts from `owl:NamedIndividual`, so it costs nothing where there are none, whatever the ontology's
  size. NCBITaxon's 0.54 s is the build's end (its last indexes, `ANALYZE` and the swap of a 1.04 GiB file), which the
  hook's time includes as the last hook's; the hook itself adds nothing measurable. A test suite ran beside the
  NCBITaxon runs, which slowed the names hook (79 and 115 s), not the members hook.
- **Size:** `member` and its index are a page each (4 KiB) on all three. Uberon's 49 members are all of one class,
  `NCBITaxon_9606`: ORCID IRIs declared as named individuals and typed as humans (see P-47). No targeted ontology has
  many individuals, so the scale case wasn't measured; a row is four integers, about 20 bytes, and as much again in
  the index.

## N-3

Uberon, 5 runs of each page after a warm-up, in ms:

| | p50 | p95 | max | largest |
| --- | --- | --- | --- | --- |
| The tab, whole page (1 page) | 3.6 | 4.0 | 4.0 | 30 KiB |
| The tab's panel alone | 1.7 | 1.7 | 1.7 | 4.4 KiB |
| The list, whole page (2 pages) | 1.9 | 2.6 | 2.6 | 12 KiB |
| The list's panel alone | 1.5 | 2.8 | 2.8 | 8.3 KiB |

Each page is two range reads of `member` per line at most (its types, capped at `MAX_MEMBER_TYPES`, and their count),
so its time doesn't grow with the class's or the ontology's size. NCBITaxon and HPO have no individuals: their list is
"None.", and their class pages gain one primary-key read of `member` for the count.

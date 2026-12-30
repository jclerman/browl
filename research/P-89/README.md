# P-89: links in prose — measurements

What the links to entities that prose mentions (P-89, [#402](https://github.com/jclerman/browl/issues/402)) cost on real
ontologies, whether `browl.prose`'s two limits are right, and how much of real prose becomes links. How mentions are
found was measured in [P-88](../P-88/README.md). Measured 2026-12-29, on the branch at ed448292.

The limits recommended here were then adopted, but with 20,000 characters of prose, so these are the measurements from
before that. They have changed again since: a cache of what terms name, a limit on the terms looked up for a page, and one
on the characters that its links add, in place of the one on its choices. DESIGN.md §3 has the current ones.

## Findings

- **N-3 holds** (p95 under 300 ms, uncached): 26 to 30 ms at p95 for random pages, with links or without. They add about
  1 ms to a mean page, and 3 to 4.5 ms to the pages with the most prose.
- **`MAX_PROSE_CHARS` = 100,000 is too high.** No page in the three ontologies shows more than 2,848 characters of prose,
  and 100,000 hostile ones take 1.1 to 1.4 s. Recommended: 10,000.
- **`LOOKUP_THREADS` = 2 doesn't protect other pages**, nor does 1 or 4: ordinary pages wait in the same queue as hostile
  ones. Recommended: keep 2, but don't have pages with little prose wait. Their p95 is then under 60 ms beside 8 hostile
  clients.
- **Nothing limits the choices.** Prose of 14 KB can make a page of 32 MB, whose template blocks the event loop for 2 s.
  Recommended: a limit on the entities offered on a page.
- **On Uberon, 1,123 pages link "GO", "VHOG" and the like to Uberon itself**, because the ontology's
  `oboInOwl:treat-xrefs-as-…` values count as its names.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), macOS, Python 3.12.8.
- `stack.sh` runs the app of this checkout on the Mac itself, not in Docker, with a Fuseki of its own (the jar and
  settings of `docker/fuseki`'s image, 1 GB heap), and loads the file with the admin upload, without a reasoner. So
  names, deprecation and prose properties are the real pipeline's. `PAGE_CACHE_SIZE` is 0; other settings are defaults.
- HPO is [P-29a](../P-29a/README.md)'s, Uberon [P-8](../P-8/README.md)'s, and RadLex a local copy of 4.5-dev.
- `serve.py` is the app with timers. With the header `x-p89-links: off`, it skips `read_prose`: **"without links" is the
  same process and the same code, but for that call**. `LINK_ENTITY_TYPES=[]` wouldn't do, as it still looks for
  mentions.
- **Other load.** The Mac was in use (a browser, an IDE, a backup agent and the developer's own browl), with a load
  average of 4 to 10, some of it these runs. That mostly lengthens the slowest requests: maxima vary a lot between runs
  and say little. Pages with links and without were interleaved, so it affects both alike.

```sh
make jena robot-jar
export JAVA_HOME=$(/usr/libexec/java_home -v 21) PYTHONPATH=$PWD P89_DIR=/some/scratch/directory
docker create --name p89-jar browl-fuseki && docker cp p89-jar:/opt/fuseki $P89_DIR/fuseki-app && docker rm p89-jar
research/P-89/stack.sh load hpo 8811 research/P-29a/data/hpo.owl          # and uberon 8812, radlex 8813
poetry run python research/P-89/sweep.py run hpo 8811 3                   # then: show hpo; sizes hpo 8811
poetry run python research/P-89/offline.py all hpo                        # and: limits hpo
poetry run python research/P-89/hostile.py research/P-29a/data/hpo.owl $P89_DIR/hostile.owl
research/P-89/stack.sh load hostile 8814 $P89_DIR/hostile.owl
poetry run python research/P-89/single.py 8814
poetry run python research/P-89/mixed.py 8814 defaults                    # P89_THREADS etc.: serve.py
poetry run python research/P-89/shots.py $P89_DIR/shots 8811 8812 8813
research/P-89/stack.sh stop hpo                                           # and the others
```

## Whole pages

`sweep.py`: one client, 500 random entities (fixed seed) and the 100 with the most prose, each requested three times with
links and three times without. Median / p95 / max, in ms:

| Pages | With links | Without | Mean difference |
| --- | --- | --- | --- |
| HPO, random | 18.5 / 26.4 / 132 | 17.7 / 24.9 / 81 | 1.1 |
| HPO, most prose | 20.5 / 28.0 / 61 | 17.6 / 24.3 / 33 | 3.2 |
| Uberon, random | 20.2 / 29.8 / 85 | 19.2 / 28.3 / 96 | 0.9 |
| Uberon, most prose | 29.2 / 45.0 / 90 | 24.3 / 39.8 / 84 | 4.5 |
| RadLex, random | 18.2 / 27.1 / 68 | 17.9 / 27.4 / 96 | 0.1 |
| RadLex, most prose | 20.9 / 30.6 / 62 | 17.9 / 27.8 / 59 | 2.8 |

The first request of each page alone has p95s of 27 to 33 ms for random pages, and at most 44 ms for those with the most
prose.

## The added part

`link_prose` over every entity with prose, from the derived database (`offline.py all`). The maxima are other load, as
those entities have ordinary prose. In the app, `read_prose` takes about 0.15 ms more, for the thread.

| | HPO | Uberon | RadLex |
| --- | --- | --- | --- |
| Entities with prose | 29,043 | 23,957 | 4,628 |
| `link_prose`, median / p95 / max, ms | 0.41 / 1.23 / 55 | 0.48 / 1.75 / 38 | 0.47 / 1.53 / 13 |
| Template, more with links, mean, ms | 0.1 | under 0.1 | under 0.1 |

## `MAX_PROSE_CHARS`

Characters of prose a page shows, each value cut at 1,000:

| | HPO | Uberon | RadLex |
| --- | --- | --- | --- |
| Median / p95 / p99 | 118 / 551 / 903 | 153 / 653 / 1,176 | 124 / 482 / 750 |
| Most | 1,998 | 2,848 | 1,202 |

`offline.py limits`: `link_prose` alone on 100,000 shown characters, in values of 2,000, because the lookup reads up to
1,000 characters past a value's cut, so a hostile page has twice what it shows looked up. The fastest of three, and
Python's peak memory:

| Text | HPO | RadLex | Memory, at most | Links and choices, at most |
| --- | --- | --- | --- | --- |
| Different names | 1,188 ms | 1,189 ms | 8 MB | 4,035 |
| Different names, the shortest first | 1,111 ms | 1,386 ms | 22 MB | 10,751 |
| Different IRIs, in any case | 332 ms | 561 ms | 5 MB | 2,857 |
| Different CURIEs, or ends of IRIs | 539 ms | 572 ms | 15 MB | 8,164 |
| One-letter tokens, punctuation, combining marks | 329 ms | 243 ms | under 1 MB | 0 |

| Different names, characters shown | HPO | RadLex | Whole page, HPO |
| --- | --- | --- | --- |
| 10,000 | 106 ms | 113 ms | 141 ms |
| 20,000 | 222 ms | 229 ms | 217 ms |
| 50,000 | 568 ms | 602 ms | |
| 100,000 | 1,188 ms | 1,189 ms | 976 ms |

The time grows with the text, about 11 ms for each 1,000 characters shown. **Recommended: 10,000**: 3.5 times the most
any page has, and the worst page is still at half of N-3. 20,000 is the most that keeps the worst page under 300 ms, with
little room on a slower server. Memory doesn't matter at either.

## `LOOKUP_THREADS`

`mixed.py`: one client requests random ordinary pages, while others request, without a pause, pages with 100,000
characters of different names (HPO with a few classes added, `hostile.py`). p95 of the ordinary pages, in ms, of two
runs of 10 s each:

| `MAX_PROSE_CHARS` | `LOOKUP_THREADS` | No others | 1 hostile client | 4 | 8 |
| --- | --- | --- | --- | --- | --- |
| 100,000 | 1 | 29, 30 | 1,117, 1,044 | 3,427, 3,330 | 9,100, 7,172 |
| 100,000 | 2 | 27 | 34 | 4,686 | 7,849 |
| 100,000 | 4 | 31 | 35 | 5,173 | 9,721 |
| 20,000 | 2 | 29, 28 | 38, 44 | 648, 909 | 1,566, 1,853 |
| 10,000 | 1 | 28, 26 | 144, 145 | 519, 543 | 1,084, 1,019 |
| 10,000 | 2 | 30, 29 | 44, 39 | 540, 426 | 1,061, 964 |
| 10,000 | 4 | 33, 29 | 41, 40 | 468, 596 | 1,175, 1,101 |
| any, 4 clients whose pages have no links | | | | 127 to 189 | |

At 100,000, few ordinary pages finish in 10 s beside 4 or 8 hostile clients (2 to 5), so those p95s are rough. The rows
with one number had one run that finished.

- **The number of threads hardly matters.** Once as many hostile pages are looked up as there are threads, each ordinary
  page waits in line behind them, though its own lookup takes 0.4 ms. More threads don't help much, as they share the
  GIL: a hostile page that takes 1 s alone takes 3.3 s beside even one client of ordinary pages.
- **If pages with little prose don't wait**, the limit works. Tried in `serve.py` (`P89_FREE_CHARS`), for pages with
  under 5,000 characters of literals; p95 of the ordinary pages:

| `MAX_PROSE_CHARS` | `LOOKUP_THREADS` | No others | 1 hostile client | 4 | 8 |
| --- | --- | --- | --- | --- | --- |
| 10,000 | 1 | 30 | 38 | 44 | 45 |
| 10,000 | 2 | 30 | 38 | 54 | 59 |
| 100,000 | 2 | 28 | 33 | 40 | 48 |

**Recommended**: keep 2, and have only pages with more than about 5,000 characters of prose wait. No page of the three
ontologies would. Without that change, 2 is no worse than 1 or 4, and better than 1 beside a single hostile client.

These clients are much worse than real ones: with the page cache on, as by default, a page is rendered once, unless
it's larger than 512 KB.

## Choices have no limit

A mention can offer up to 100 entities, and each different list is written to the page once. `hostile.py` adds 300 classes
that share 2,000 synonyms, 100 classes to each, and pages that name some of the synonyms (`single.py`):

| Synonyms in the prose | Prose | `link_prose` | Template | Page | Bytes |
| --- | --- | --- | --- | --- | --- |
| 10 | 69 characters | 8 ms | 14 ms | 41 ms | 173 KB |
| 100 | 0.7 KB | 103 ms | 107 ms | 229 ms | 1.6 MB |
| 500 | 3.5 KB | 497 ms | 561 ms | 1,081 ms | 8.0 MB |
| 2,000 | 14 KB | 2,059 ms | 2,117 ms | 4,201 ms | 32 MB |

The template runs on the event loop, so all other requests wait for it. `MAX_PROSE_CHARS` doesn't prevent that, even at
10,000. Real pages offer at most 17 entities, in at most 6 lists. **Recommended**: a limit on the entities offered on a
page, such as 500, past which mentions are left as text. Pages past it are also over `MAX_CACHED_PAGE_BYTES`, so they're
rendered each time.

## Page size

Bytes, median / p95 / max, over the pages of [Whole pages](#whole-pages):

| Pages | With links | Without | Difference |
| --- | --- | --- | --- |
| HPO, random | 29,055 / 53,034 / 135,178 | 28,759 / 52,577 / 135,076 | 190 / 949 / 2,648 |
| HPO, most prose | 31,579 / 41,964 / 52,709 | 30,036 / 39,463 / 51,451 | 1,588 / 3,346 / 4,076 |
| Uberon, random | 35,321 / 51,835 / 98,642 | 35,097 / 51,359 / 98,467 | 189 / 1,490 / 5,774 |
| Uberon, most prose | 51,585 / 64,284 / 72,414 | 47,498 / 60,912 / 66,679 | 3,252 / 5,415 / 7,729 |
| RadLex, random | 29,429 / 35,596 / 70,799 | 29,429 / 35,596 / 70,799 | 0 / 247 / 1,674 |
| RadLex, most prose | 27,224 / 34,301 / 51,748 | 25,451 / 32,334 / 51,184 | 1,592 / 3,661 / 5,895 |

Of all the entity pages of HPO (33,134) and Uberon (27,362), requested once each (`sweep.py sizes`), the largest have
162,609 bytes (161,126 without links) and 178,992 (178,790). So none is near `MAX_CACHED_PAGE_BYTES`, 512 KB. RadLex's
weren't all requested; its largest above has 70,799 bytes.

## Density

Over every entity with prose (`offline.py all`), median / p95 / max:

| | HPO | Uberon | RadLex |
| --- | --- | --- | --- |
| Links and choices a page | 3 / 12 / 43 | 3 / 16 / 68 | 4 / 15 / 51 |
| Of them, choices | 0 / 1 / 9 | 0 / 1 / 9 | 0 / 1 / 12 |
| Links and choices a value | 3 / 9 / 37 | 3 / 11 / 43 | 3 / 14 / 51 |
| Share of a page's prose that's linked, % | 24.7 / 65.3 / 97.6 | 26.4 / 69.4 / 100 | 27.4 / 64.9 / 100 |
| Share of a value that's linked, % | 23.8 / 64.5 / 97.6 | 26.2 / 68.8 / 100 | 26.2 / 64.3 / 100 |
| Share of all prose | 22.6 | 24.1 | 27.7 |
| Entities with prose but no links | 3.6% | 5.6% | 7.4% |

## Links that look wrong

- **The ontology itself, on Uberon.** 1,123 pages (4.7% of those with prose) link to `uberon.owl`, the home page: "VHOG"
  866 times, "GO" 347, "VSAO" 106, "ncit" 53, "CARO" 25, "BFO" 23. Its header has values such as
  `oboInOwl:treat-xrefs-as-equivalent "GO"`, whose properties count as name-like (`search_property.by_default`). On HPO,
  its header's `dc:creator` makes "Peter Robinson" a link to HPO too.
- **General words**, as P-88 found: Uberon's "process" (5,427), "structure" (1,598) and "definition" (1,161), HPO's
  "rate" (1,308), and RadLex's "with" (1,097), a class of its own, which `LINK_STOP_WORDS=false` leaves out.
- **Short names that mean something else**: in RadLex, "U-shape" links "U" to uranium, "In" is indium (75), and "V"
  vanadium (12). In HPO, "HP" is haptoglobin (7).

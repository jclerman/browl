# P-88: finding the entities mentioned in a text — measurements

Measurements behind P-88 ([#401](https://github.com/jclerman/browl/issues/401)): what the trie and the mapping cost to
build and keep, how long matching takes, and how often a match by name is false, or a plural is missed. The decisions
are in [DESIGN.md §3](../../docs/DESIGN.md#later) (Entity mentions in prose); this records how they were measured.
Measured 2026-12-29.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), Python 3.12.8, marisa-trie 1.4.2, on the Mac, with other work running, so times
  are on the high side.
- `build.py` reads an ontology file without Fuseki: Jena's `riot` turns it into N-Triples, whose entities and string
  values go through the pre-caching hooks' own functions (`insert_entities`, `set_curies`, `fill_staged`,
  `fill_mentions`) into a derived database. Two shortcuts: a predicate with string values that isn't declared as another
  kind of property is taken to be an annotation property, and display names aren't set. The hook itself, on a real or
  stubbed Fuseki's results, is covered by the tests, not measured here.
- Uberon and NCBITaxon are [P-8](../P-8/README.md)'s files, HPO [P-29a](../P-29a/README.md)'s, and RadLex a local copy
  of 4.5-dev. Prefixes are the built-in ones and the file's own, so an OBO CURIE is mostly `obo:HP_0001250`, and
  `HP:0001250` is the end of an IRI, written with `:`.
- `bench.py` matches each ontology's own prose, all of its prose properties' values, with the default settings. For
  false links and counts by text, mentions of the prose's own entity are left out, as they will be on its page.

```sh
make jena
export JAVA_HOME=$(/usr/libexec/java_home -v 21) PYTHONPATH=$PWD
poetry run python research/P-88/build.py NAME ONTOLOGY_FILE
poetry run python research/P-88/bench.py {time|memory|common|ids|short|sample|guards|properties|plurals|hostile} NAME
```

## Which properties are prose

A property that no list or super-property classifies is prose if its values' median is at least 8 words, or their 90th
percentile over 12. `build.py` prints both for each property. The 90th percentile alone makes these prose:

| | Property | Values | Median | 90th percentile |
| --- | --- | --- | --- | --- |
| RadLex | `Comment` | 1,349 | 5 | 20 |
| Uberon | `UBPROP_0000014` | 14 | 6 | 42 |
| HPO, NCBITaxon | none | | | |

Labels' and synonyms' 90th percentiles are 4 to 9. The nearest below the limit is Uberon's `UBPROP_0000002`, with 11
(median 7); then RadLex's `Source`, with 8. Uberon's relational adjectives (`UBPROP_0000007`, "cardiac" for the heart)
have 1, and stay names.

## Build, size and memory

| | RadLex | HPO | Uberon | NCBITaxon |
| --- | --- | --- | --- | --- |
| Entities | 48,030 | 33,134 | 27,362 | 3,025,065 |
| Rows of `mention_name` | 205,714 | 152,532 | 175,699 | 3,666,477 |
| Rows of `mention_id` | 96,062 | 99,291 | 81,957 | 6,050,132 |
| `fill_mentions` | 1.3 s | 1.2 s | 1.2 s | 56 s |
| Trie | 1.06 MiB | 0.92 MiB | 0.85 MiB | 36.3 MiB |
| `mention_name` | 3.1 MiB | 2.3 MiB | 2.6 MiB | 58.0 MiB |
| `mention_id` | 1.8 MiB | 1.9 MiB | 1.6 MiB | 118.8 MiB |
| Names left out, over 50 tokens | 0 | 23 | 13 | 4 |
| Load the trie | 1.8 ms | 1.3 ms | 1.7 ms | 33 ms |

- `fill_mentions` is the fastest of three runs, but for NCBITaxon's one. Without `mention_id`, when an ID's entity was
  looked up in `entity` by its spelling, it took 1.1, 0.9, 0.9 and 41 s.
- No two entities have the same ID, in any case or with `_` for `:`, in any of the four.
- No IRI is left out as too long. The IRIs take little room, as they share their starts, and as a CURIE or ID with `_`
  has the same key as with `:`.
- On NCBITaxon, `fill_mentions` didn't raise `build.py`'s peak memory, 1.7 GB. Its trie, of 9.7 M keys, leaves 37 MB in
  the process, after a peak about 160 MB higher. So the trie is a row of the derived database, not a file to map.

## Time

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| Prose values | 5,285 | 34,854 | 32,939 |
| Tokens | 145,436 | 964,128 | 989,784 |
| All of them | 1.6 s | 9.9 s | 10.6 s |
| A token | 11.2 µs | 10.3 µs | 10.7 µs |
| An entity's values, median | 0.27 ms | 0.27 ms | 0.31 ms |
| p95 | 0.92 ms | 0.85 ms | 1.2 ms |
| Largest | 9.2 ms | 18.7 ms | 14.3 ms |
| Mentions by name | 24,531 | 128,315 | 127,767 |
| By IRI, CURIE or ID | 1 | 393 | 2,697 |
| Of more than one IRI | 1,167 | 6,334 | 4,883 |

The times are the lowest of three runs, and the largest varied most between them (up to 56 ms). That's well within N-3
(p95 under 300 ms for a page), of which this is only the lookup, not the links' rendering. Without `mention_id`, all of
the prose took 1.2, 8.7 and 9.4 s: looking each match up by its number and the entities' types costs a little more. IDs
cost less: see below.

**Hostile text** (`bench.py hostile`), a million characters each:

- One token, one-letter tokens, punctuation, underscores, colons, slashes, `://` repeated, an IRI ending in a million
  brackets, short IRIs, the start of entities' IRIs repeated, accents, and the name on the most values repeated: 2.4 s
  at most.
- Different names, or entities' IRIs, their IRIs in another case, their CURIEs with `_`, or the ends of their IRIs, all
  different: 1.1 to 4.6 s, for 22,000 to 48,000 mentions, each of which is looked up in SQLite. Without `mention_id`,
  2.3 to 5.3 s.
- The peak was about 370 MB.

## By ID

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| IRIs, CURIEs and IDs with a digit | 1 | 169 | 328 |
| Other IDs with `_` or `:`, such as `part_of` | 0 | 56 | 413 |
| Ordinary words | 0 | 168 | 1,956 |

IDs match in any case. That adds 61 mentions on Uberon, which were by name: "EDITOR_NOTE" (26), and words that start a
sentence, such as "Contains" (20).

The ordinary words are IDs because the ontology says so: OBO's relations have `oboInOwl:id`s such as "contains",
"connects", "supplies" and "towards". They name the same relations by label, so the link is the same as by name, but
they count as IDs, which are always on.

RadLex's prose has one ID, of another ontology's. With `ID_PROPERTIES` set to `RadLexID`, 24 more, such as
"RID9802", are by ID; without, they're by name, as search reads that property by default.

## False links

100 mentions by name from each ontology's prose, drawn at random (`bench.py sample`, seed 401), were read with about 100
characters of context by the agent (Claude) that wrote this, not by a domain expert, and each judged right, right but a
general word, or false. **Every verdict is in [`false-links.tsv`](false-links.tsv)**, with the reason for each false one.

| | RadLex | HPO | Uberon | All |
| --- | --- | --- | --- | --- |
| Right | 69 | 65 | 75 | 209 (70%) |
| Right, but a general word | 26 | 26 | 21 | 73 (24%) |
| False | 5 | 9 | 4 | 18 (6%) |

Samples of this size can't show small differences: 5 false of 100 is consistent with a true rate of about 2 to 11%, and
18 of 300 with 4 to 9%. An earlier sample, with other guards and other prose for RadLex, gave 72, 21 and 7 on RadLex, 68,
23 and 9 on HPO, and 76, 19 and 5 on Uberon: no real difference. Where "right" ends and "general" starts is a matter
of judgment, too.

- **False:**
  - Part of a longer term that names something else: "[functional] group", "2-hydroxyglutaric [aciduria]" (urine with an
    acid pH), "tiger [tail]", "[body] part", "[projection] neurons" (a bony projection).
  - Another sense: "[head] of the stapes" (the body's), "as [long] as 30-40 minutes" (increased length), "[affected]
    hepatocytes" (a relative with the disease), "[certain] diseases" (definite), "[nucleus] in the caudal medulla" (a
    cell's), "inferior [cornua]" of a ventricle (a fish's bone).
- **General words:** "process", "part of", "frequency", "absence", "structure", "present", "left", "new": the entity is
  defined as that, but a link says little. The commonest texts are of this kind: on Uberon "process" (5,434), "part of"
  (5,076), "cell" (2,442), "structure" (1,610); on HPO "part of" (2,944), "normal" (2,310), "blood" (1,522). The IAO
  annotation property "definition" has 925 on HPO and 1,163 on Uberon.
- **Capitals:** of RadLex's 23,571 mentions by name, 57 are "rare" for the MRI sequence RARE; other names all in capitals
  match text that isn't about 70 times on HPO and on Uberon, most of them right ("Kit", "Pax5", for genes). A guard on
  the case of longer names would gain little.

### Names under 3 characters

These match only in the same case: 494 mentions on RadLex, 188 on HPO and 150 on Uberon. The commonest, judged from up
to 4 mentions each (`bench.py short`):

| | Right | Mixed | False |
| --- | --- | --- | --- |
| RadLex | "CT" (188), "MR" (69), "IR" (14, interventional radiology), "C5" (7), "TP" (6), "DP" and "L4" (5) | "T2" (23) and "T1" (19): both the weighting and the vertebral level are offered; "PA" (5) | "RF" (18, radiofluoroscopy, for radiofrequency), "IV" (13, intravenous, for grade IV); single letters (80 in all), mostly the elements' symbols: "V" (12), "N" (8), "x" (7), "B" (6), "I" and "X" (5) |
| HPO | "pH" (151), "NC" and "LC" (4) | "MI" (6) | "HP" (8, haptoglobin), "RA" (7, rheumatoid arthritis, for the right atrium or CD45RA) |
| Uberon | "pH" (38), "NC" (21, neural crest) | "S3" (15), "AV" (14) | "IL" (18, a fish's plate, for "IL-10"), "NA" (7), "t1" and "t2" (6 each, an insect's segments, for points in time), "id" (5, in web addresses), "PV" (4), "T9" (3) |

So roughly four in five are right on RadLex and HPO, thanks to "CT", "MR" and "pH", and about half on Uberon.

### What the guards stop

Mentions found only without each guard:

| Guard | RadLex | HPO | Uberon | Commonest |
| --- | --- | --- | --- | --- |
| Under 3 letters and digits, in another case | 750 | 10 | 615 | "bi" (of "BI-RADS"), "al" (of "et al."), "s" (of "'s"), "li" (of "LI-RADS"), "cm" |
| Only function words | 2,109 | 534 | 691 | "with", "may be", "can" (RadLex's own terms); "all" (the leukemia ALL) |
| Directly before `-` or `+` | 14 | 205 | 38 | "CD4", "CD27", "Ca2" |
| Another language | 0 | 0 | 0 | |

The language guard stopped nothing, as these ontologies don't tag their prose, or hardly do.

## Plurals missed

Words that end in "s", are in no mention that covers them, and without the "s" would end a name that matches (`bench.py
plurals`). So irregular plurals aren't counted, and a few verbs are ("presents"):

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| Missed | 2,445 | 14,845 | 18,041 |
| Beside mentions found | 24,532 | 128,708 | 130,464 |

The commonest: "cells" (273, 1,429 and 1,666), "tissues", "structures", "organs", "blood vessels", "neurons"; on Uberon
also "definitions" (2,540). Plurals that are synonyms ("nerves", "lungs") are found already.

## Not measured

- Mentions that should be found but aren't, other than plurals.
- False links in text from elsewhere, such as an API client's, in a language other than English, or on NCBITaxon,
  which has little prose.
- Pages with links (P-89), and many requests at once.

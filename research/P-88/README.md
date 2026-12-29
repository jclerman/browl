# P-88: finding the entities mentioned in a text — measurements

Measurements behind P-88 ([#401](https://github.com/jclerman/browl/issues/401)): what the trie and the mapping cost to
build and keep, how long matching takes, and how often a match by name is false, or a plural is missed. The decisions
are in [DESIGN.md §3](../../docs/DESIGN.md#later) (Entity mentions in prose); this records how they were measured.
Measured 2026-12-29.

Names of only stop words, such as RadLex's "with", matched only from later on ([below](#names-of-only-stop-words)). The
other sections' counts, samples and times are from before that, but for the guards' row on stop words.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), Python 3.12.8, marisa-trie 1.4.2, on the Mac, with other work running, so times
  are on the high side.
- `build.py` reads an ontology file without Fuseki: Jena's `riot` turns it into N-Triples, whose entities and string
  values go through the pre-caching hooks' own functions (`insert_entities`, `set_curies`, `fill_staged`,
  `fill_mentions`) into a derived database. Two shortcuts: a predicate with string values that isn't declared as another
  kind of property is taken to be an annotation property, and display names aren't set. The hook itself, on a real or
  stubbed Fuseki's results, is covered by the tests, and measured here only for its stalls (below).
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
| Rows of `mention_name` | 205,714 | 152,535 | 175,702 | 3,666,480 |
| Rows of `mention_id` | 96,062 | 99,291 | 81,957 | 6,050,132 |
| `fill_mentions` | 1.3 s | 1.1 s | 1.1 s | 53 s |
| Trie | 1.06 MiB | 0.92 MiB | 0.85 MiB | 36.3 MiB |
| `mention_name` | 3.1 MiB | 2.3 MiB | 2.6 MiB | 58.0 MiB |
| `mention_id` | 1.8 MiB | 1.9 MiB | 1.6 MiB | 118.8 MiB |
| Names left out, over 50 tokens | 0 | 20 | 10 | 1 |
| Load the trie | 1.8 ms | 1.3 ms | 1.7 ms | 33 ms |

- `fill_mentions` is the fastest of three runs, but for NCBITaxon's, the mean of two. Before a token could have several
  words (below), it took the same (53 s on NCBITaxon). With the `regex` package's pattern for ASCII text too, it takes
  96 s there. A cache of normalized tokens saved nothing. Without `mention_id`, when an ID's entity was
  looked up in `entity` by its spelling, it took 1.1, 0.9, 0.9 and 41 s.
- No two entities have the same ID, in any case or with `_` for `:`, in any of the four.
- No IRI is left out as too long. The IRIs take little room, as they share their starts, and as a CURIE or ID with `_`
  has the same key as with `:`.
- On NCBITaxon, `fill_mentions` didn't raise `build.py`'s peak memory, 1.7 GB. Its trie, of 9.7 M keys, leaves 37 MB in
  the process, after a peak about 160 MB higher. So the trie is a row of the derived database, not a file to map.

### Stalls while it builds

marisa-trie holds the GIL while it builds, so the hook has a child process build the trie, from a file of its keys
(DESIGN.md §2.5). The hook was run as the stage runs it, on a copy of each database, beside a task on the event loop that
sleeps 2 ms at a time:

| | HPO, before | HPO, after | NCBITaxon, before | NCBITaxon, after |
| --- | --- | --- | --- | --- |
| Longest stall | 0.08 s | 0.004–0.011 s | 4.4 s | 0.03 s |
| The hook | 1.17 s | 1.30 s | 57.7 s | 61.0 s |
| Peak memory, app | 151 MiB | 116 MiB | 1,488 MiB | 940 MiB |
| Peak memory, child | | 58 MiB | | 1,356 MiB |

- HPO's times are the median of three runs; NCBITaxon's are single runs. The tables were the same, before and after.
- On NCBITaxon, the child takes 7 s. Filling the tables afterwards, with a Python function that SQLite calls for each row,
  and loading and storing the trie stall nothing for longer than 0.03 s.
- **The keys** have 304 MB on NCBITaxon (9,716,612, of which 5,629 repeat) and 6 MB on HPO. Leaving out the repeats
  would take 6 s more on NCBITaxon, so they stay.
- A trie of 192 MiB loads in 0.07 s.

### Memory to build it

The builder's peak memory (`python -m browl.trie_builder`), for distinct random keys, each with its trailing space. The
cost is the keys' bytes and 12 for each key, which `KEY_BUDGET_BYTES` limits:

| Bytes a key | Keys | Trie, by the keys' bytes | Peak, a key | By the keys' bytes | By their cost |
| --- | --- | --- | --- | --- | --- |
| 5 | 1, 2, 4 and 8 M | 0.3–0.5 | 97–105 B | 19–21 | 5.7–6.2 |
| 7 | 1, 2, 3, 4 and 8 M | 0.5 | 129–151 B | 18–22 | 6.8–7.9 |
| 9 | 2, 4 and 8 M | 0.6–0.7 | 137–160 B | 15–18 | 6.5–7.6 |
| 13 | 2 and 4 M | 0.8 | 183–188 B | 14 | 7.3–7.5 |
| 21 | 1, 2, 3, 4 and 8 M | 1.1 | 181–233 B | 9–11 | 5.5–7.1 |
| 51 | 1, 2 and 4 M | 1.0 | 457–481 B | 9 | 7.3–7.6 |
| 201 | 0.5 and 1 M | 1.0 | 1.5 KB | 7–8 | 6.9–7.2 |
| 1,000 | 0.2 M | 1.0 | 5.8 KB | 6 | 5.7 |

- **The worst case** is so about 8 times the cost, 6 GB at the limit of 750 MB: 39 million keys of 7 bytes, 12 million
  of 51, or 0.74 million of 1,000 (4.3 GB). That's extrapolated from at most 2 GB. Without the 12 bytes a key, 750 MB
  could be 107 million keys of 7 bytes, whose build would take 14 to 16 GB.
- Keys of Chinese characters, of 7 to 1,000 bytes, take 5.7 to 7.1 times their cost, and make a trie of 0.4 to 1.0 times
  their bytes. One key, repeated 2 to 8 million times, takes 2.1 to 3.6 times its cost.
- NCBITaxon's keys, which share their starts, take 1,356 MiB, 3.3 times their cost of 421 MB.
- The figures leave out 40 MB, about twice what the process takes with a single key.

## Time

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| Prose values | 5,285 | 34,854 | 32,939 |
| Tokens | 143,937 | 957,388 | 974,380 |
| All of them | 1.5 s | 9.4 s | 10.0 s |
| A token | 10.7 µs | 9.8 µs | 10.3 µs |
| An entity's values, median | 0.27 ms | 0.25 ms | 0.30 ms |
| p95 | 0.86 ms | 0.79 ms | 1.2 ms |
| Largest | 5.3 ms | 18.5 ms | 4.8 ms |
| Mentions by name | 24,523 | 128,229 | 127,449 |
| By IRI, CURIE or ID | 1 | 382 | 2,678 |
| Of more than one IRI | 1,166 | 6,329 | 4,788 |

The times are the lowest of three runs, and the largest varied most between them (up to 65 ms). That's well within N-3
(p95 under 300 ms for a page), of which this is only the lookup, not the links' rendering. Run beside
these, the tokenizer before a token could have several words took 1.5, 9.2 and 10.0 s. Without `mention_id`, all of
the prose took 1.2, 8.7 and 9.4 s: looking each match up by its number and the entities' types costs a little more. IDs
cost less: see below.

**Hostile text** (`bench.py hostile`), a million characters each:

- One token, one-letter tokens, punctuation, underscores, colons, slashes, periods, `://` repeated, an IRI ending
  in a million brackets, short IRIs, the start of entities' IRIs repeated, accents, combining marks, and the name on the
  most values repeated: 1.9 s at most.
- Different names, or entities' IRIs, their IRIs in another case, their CURIEs with `_`, or the ends of their IRIs, all
  different: 0.8 to 3.8 s, for 22,000 to 48,000 mentions, each of which is looked up in SQLite. Without `mention_id`,
  2.3 to 5.3 s.
- The peak was about 450 MB: a list of a million tokens takes most of it.

## By ID

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| IRIs, CURIEs and IDs with a digit | 1 | 163 | 322 |
| Other IDs with `_` or `:`, such as `part_of` | 0 | 51 | 402 |
| Ordinary words | 0 | 168 | 1,954 |

IDs match in any case. That adds 61 mentions on Uberon, which were by name: "EDITOR_NOTE" (26), and words that start a
sentence, such as "Contains" (20).

The ordinary words are IDs because the ontology says so: OBO's relations have `oboInOwl:id`s such as "contains",
"connects", "supplies" and "towards". They name the same relations by label, so the link is the same as by name, but
they count as IDs, which are always on.

RadLex's prose has one ID, of another ontology's. With `ID_PROPERTIES` set to `RadLexID`, 24 more, such as
"RID9802", are by ID; without, they're by name, as search reads that property by default.

## Words joined into one token

Words linked by `:` or `_`, or by a period between digits or, mostly, letters, are one token, so that nothing matches
within them (DESIGN.md §3). Against one token for each word (commit `737b4068`):

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| Mentions lost by `:` and `_` | 7 | 92 | 316 |
| Lost by periods | 3 | 6 | 22 |
| Gained, within a longer one lost | 2 | 1 | 1 |

- **Rightly lost,** nearly all: parts of identifiers ("left" in `in_the_left_side_of`, `part_of` in
  `proper_continuant_part_of`, "eye" in `MA:eye`), of titles with underscores (83 of Uberon's are "skeletal" in
  "vertebrate_skeletal_anatomy"), and of web addresses.
- **Wrongly lost,** by colons: 2 on RadLex (`MRI:confluent`), about 25 on HPO (ratios such as "lactate:pyruvate" and
  "nucleus:cytoplasm", and 5 like `DC_CL:0000021`) and 5 on Uberon (the same IDs).
- **By periods:** 1, 2 and 10, of which 7 lack a space after a sentence ("gyrus.the") and 3 are muscles, such as
  "m.cucullaris".
- Every entity's own IRI, CURIE and ID is still found, alone in a text, on all three.

## False links

The samples and the examples here were judged before words were joined into one token, which stops a few of the false ones.
The counts of texts, guards and plurals below are also from before; they changed by at most 3%, except where a few
mentions are counted.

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

### Names of only stop words

At first, a name made only of words from a short list (`STOP_WORDS`) never matched, so RadLex's "US" (ultrasound) wasn't
found. Now it matches in the same case, and is tagged as a stop word unless it's in capitals (DESIGN.md §3). Against
commit `3ab92007`:

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| Mentions before | 24,524 | 128,611 | 130,127 |
| Gained | 1,934 | 32 | 2 |
| Of these, tagged | 1,865 | 25 | 1 |
| Lost, or with other names | 0 | 0 | 0 |
| All the prose, before | 2.08 s | 13.2 s | 13.2 s |
| After | 2.09 s | 13.0 s | 13.6 s |

- **Gained on RadLex:** "with" (1,098), "all" (200), "may be" (194), "In" (77, indium), "after" and "no" (74 each), "US"
  (68), "both" and "without" (55 each), "As" (13, arsenic), "before" (13), "At" and "Am" (5 each), "He", "Be" and "CAN"
  (1 each). Of the 102 that are elements' symbols, 85 are words that start a sentence. One more "US" is in
  "US:Macrocalcifcations", which is one token.
- **On HPO:** "All" (25, the root's label) and "IF" (7). **On Uberon:** "am" and "ALL".
- These counts include mentions of the prose's own entity. The times are the lowest of six runs, with other work
  running, so they compare only with each other.

### What the guards stop

Mentions found only without each guard:

| Guard | RadLex | HPO | Uberon | Commonest |
| --- | --- | --- | --- | --- |
| Under 3 letters and digits, in another case | 750 | 10 | 615 | "bi" (of "BI-RADS"), "al" (of "et al."), "s" (of "'s"), "li" (of "LI-RADS"), "cm" |
| Only stop words, in another case | 180 | 501 | 689 | "can" (RadLex's "CAN"); "all" (HPO's root, "All"; the leukemia ALL) |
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

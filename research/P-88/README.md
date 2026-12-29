# P-88: finding the entities mentioned in a text — measurements

Measurements behind P-88 ([#401](https://github.com/jclerman/browl/issues/401)): what the trie and the mapping cost to
build and keep, how long matching takes, and how often a match by name is false, or a plural is missed. The decisions
are in [DESIGN.md §3](../../docs/DESIGN.md#later) (Entity mentions in prose); this records how they were measured.
Measured 2026-12-28.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), Python 3.12.8, marisa-trie 1.4.2, on the Mac.
- `build.py` reads an ontology file without Fuseki: Jena's `riot` turns it into N-Triples, whose entities and string
  values go through the pre-caching hooks' own functions (`insert_entities`, `set_curies`, `fill_staged`,
  `fill_mentions`) into a derived database. Two shortcuts: a predicate with string values that isn't declared as another
  kind of property is taken to be an annotation property, and display names aren't set. The hook itself, on a real or
  stubbed Fuseki's results, is covered by the tests, not measured here.
- Uberon and NCBITaxon are [P-8](../P-8/README.md)'s files, HPO [P-29a](../P-29a/README.md)'s, and RadLex a local copy
  of 4.5-dev. Prefixes are the built-in ones and the file's own, so an OBO CURIE is `obo:HP_0001250`.
- `bench.py` matches each ontology's own prose, all of its prose properties' values, with the default properties. For
  false matches and counts by text, mentions of the prose's own entity are left out, as they will be on its page.

```sh
make jena
export JAVA_HOME=$(/usr/libexec/java_home -v 21) PYTHONPATH=$PWD
poetry run python research/P-88/build.py NAME ONTOLOGY_FILE
poetry run python research/P-88/bench.py {time|memory|common|sample|guards|properties|plurals|hostile} NAME
```

## Build, size and memory

| | RadLex | HPO | Uberon | NCBITaxon |
| --- | --- | --- | --- | --- |
| Entities | 48,030 | 33,134 | 27,362 | 3,025,065 |
| Rows of `mention_name` | 207,017 | 152,532 | 175,712 | 3,666,477 |
| `fill_mentions` | 0.9 s | 0.7 s | 0.7 s | 26.8 s |
| Trie | 0.96 MiB | 0.89 MiB | 0.84 MiB | 36.3 MiB |
| `mention_name` | 3.1 MiB | 2.3 MiB | 2.6 MiB | 58.0 MiB |
| Names left out, over 50 tokens | 46 | 23 | 14 | 4 |

- On NCBITaxon, `fill_mentions` raised the build's peak memory by 0.45 GB, to 2.2 GB in `build.py`, which holds more
  than the app's build does. The first three were built at the same time.
- Loading NCBITaxon's trie, 9.7 M names and identifiers, takes 28 ms and leaves 37 MB in the process, after a peak about
  155 MB higher; RadLex's takes 2 ms and 3 MB. So the trie is a row of the derived database, not a file to map.

## Time

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| Prose values | 3,936 | 34,854 | 32,925 |
| Tokens | 124,709 | 964,128 | 989,597 |
| All of them | 0.96 s | 6.2 s | 6.7 s |
| A token | 7.7 µs | 6.5 µs | 6.8 µs |
| An entity's values, median | 0.20 ms | 0.17 ms | 0.20 ms |
| p95 | 0.59 ms | 0.54 ms | 0.80 ms |
| Largest | 2.2 ms | 3.6 ms | 4.5 ms |
| Mentions by name | 22,109 | 128,418 | 130,053 |
| By IRI, CURIE or ID | 0 | 26 | 54 |
| Of more than one IRI | 1,390 | 6,343 | 4,869 |

The largest varied between runs, up to 9 ms. That's well within N-3 (p95 under 300 ms for a page), of which this is only
the lookup, not the links' rendering.

**Hostile text** (`bench.py hostile`), a million characters each: one token, one-letter tokens, punctuation,
underscores, `://` repeated, an IRI ending in a million brackets, short IRIs, accents, the name on the most values
repeated, and 40,000 different names. Each took 2.0 s at most, with a peak of about 330 MB. An early version took 50 s
for the different names, as SQLite scanned `entity` for each CURIE or ID; it's now looked up by index.

## False matches

100 mentions by name from each ontology's prose, drawn at random (`bench.py sample`, seed 88), were read with about 100
characters of context by the agent (Claude) that wrote this, not by a domain expert, and each put in one of three
groups. At 300 mentions, the shares are good to a few points, not more.

| | RadLex | HPO | Uberon | All |
| --- | --- | --- | --- | --- |
| Right | 72 | 68 | 76 | 216 (72%) |
| Right, but a general word | 21 | 23 | 19 | 63 (21%) |
| False | 7 | 9 | 5 | 21 (7%) |

- **False:**
  - Part of a longer term that names something else: "[light] chain" (brightness), "red [blood] cells",
    "[galactose]-1-phosphate", "[periodic] table", "[mucous] membranes" (mucus), "[side] lobes", "serratus [anterior]",
    "non-[routine]".
  - Another sense: "[rare] before the age of 10" (the MRI sequence RARE), "the [base] of a eukaryotic cilium" (the
    chemical), "a key [role] in audition" (also a zebrafish nucleus, synonym ROLE), "tumor [extension]" (a position),
    "[replacement] of the acetate groups" (of a device), "neck or [neck] of the femur" (the body's neck).
  - RadLex's `Comment`, which search reads by default as its values are short: "[frontal] chest radiograph" gives
    forceps minor.
- **General words:** "process", "part of", "frequency", "absence", "size", "function", "present", "previous", "first":
  the entity is defined as that, but a link says little. The commonest texts are of this kind: on Uberon "process"
  (5,434), "part of" (5,076), "cell" (2,441), "structure" (1,603); on HPO "part of" (2,944), "normal" (2,310), "blood"
  (1,522). The IAO annotation property "definition" has 925 on HPO and 1,163 on Uberon.
- Properties' names make 5.8% of HPO's mentions by name and 10.4% of Uberon's, nearly all general; RadLex has 18.
- **Capitals:** 57 of RadLex's 21,400 are "rare" for RARE; other names all in capitals match text that isn't about 70
  times on HPO and on Uberon, most of them right ("Kit", "Pax5", for genes). A guard on case would gain little.

### What the guards stop

Mentions found only without each guard:

| Guard | RadLex | HPO | Uberon | Commonest |
| --- | --- | --- | --- | --- |
| Under 3 letters and digits | 781 | 218 | 750 | "al" (of "et al."), "ct", "ph", "s", "li" |
| Only function words | 1,548 | 527 | 690 | "with", "may be", "can" (RadLex's own terms); "all" (the leukemia ALL) |
| Directly before `-` or `+` | 10 | 204 | 32 | "CD4", "CD27", "Ca2" |
| Another language | 0 | 0 | 0 | |

- Of what the length guard stops, "CT" (176), "MR" and "T1" on RadLex are right, and "pH" on HPO; "al", "s", "li", "i"
  and "cm" aren't. A lower limit would need a list of exceptions, so it stays at 3.
- The language guard stopped nothing, as these ontologies don't tag their prose, or hardly do. RadLex's has 101 mentions
  only by a German or Latin name, which it would stop if the prose were tagged as English: "basal", "ADC", "gross" and
  "aspiration", but also "ductus deferens" and "truncus arteriosus", which English uses too.

## Plurals missed

Words that end in "s", are in no mention that covers them, and without the "s" would end a name that matches (`bench.py
plurals`). So irregular plurals aren't counted, and a few verbs are ("presents"):

| | RadLex | HPO | Uberon |
| --- | --- | --- | --- |
| Missed | 2,244 | 14,839 | 18,033 |
| Beside mentions found | 22,109 | 128,444 | 130,107 |

The commonest: "cells" (272, 1,429 and 1,666), "tissues", "structures", "organs", "blood vessels", "neurons"; on Uberon
also "definitions" (2,540). Plurals that are synonyms ("nerves", "lungs") are found already.

## Not measured

- Mentions that should be found but aren't, other than plurals.
- False matches in text from elsewhere, such as an API client's, in a language other than English, or on NCBITaxon,
  which has little prose.
- Pages with links (P-89), and many requests at once.

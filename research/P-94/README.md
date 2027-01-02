# P-94: search in any order — measurements

How long searches in any order (P-94, [#419](https://github.com/jclerman/browl/issues/419)) take without an index of
their own, and how many words they can have. The decisions are in [DESIGN.md §2.6](../../docs/DESIGN.md#26-search).
Measured 2027-01-01.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), on the Mac, with the four databases measured at the same time.
- Derived databases of NCBITaxon (3.0 M entities), RadLex, Uberon and HPO, with every name-like property. RadLex's is a
  running site's. The others' search indexes were built with `browl.search.fill_index`.
- `bench.py` runs each query three times as the JSON API does, counting up to 1,101 results: fixed queries, and the most
  common words of a sample of the names, which should be the slowest.

```sh
PYTHONPATH=$PWD poetry run python research/P-94/bench.py DERIVED_DB
```

## Times

Medians of three runs, in ms. The common words are each ontology's own:

| Query | NCBITaxon | RadLex | Uberon | HPO |
| --- | --- | --- | --- | --- |
| `lung lobe` | 43 | 101 | 177 | 129 |
| `zzz yyy` (no match) | 37 | 59 | 135 | 80 |
| The most common word | 14 | 47 | 111 | 62 |
| Two common words, the slowest of three pairs | 355 | 323 | 247 | 97 |
| Three common words | 314 | 143 | 168 | 126 |
| Five common words | 342 | 233 | 179 | 153 |
| Ten common words | 222 | 184 | 303 | 286 |

- **The slowest** was `virus influenza a` on NCBITaxon, which 112,729 entities match: 839 ms, and 1,310 ms on its first
  run. All the matches are read and ranked, as they aren't the phrase. `influenza a` takes 7 ms, as the phrase alone
  fills the count.
- **The number of words** matters little: only the rarest word's values are read, and each other word adds a bounded
  count, and a look at those values. So the limit is 10.
- **With many properties** (Uberon, HPO) the time is mostly the seeks for the phrase, one for each property and length,
  as for other searches with few matches.

## The index

Nothing is added to it, so its size and build time are as before.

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

## The workers

Searches of several words in any order in threads, as they ran at first, and in the pool of search workers (DESIGN.md
§2.6, Any order), on NCBITaxon. `pool.py` has 1 to 12 clients search one after another for 4 s, for `virus influenza a`,
`sp. virus` and `lung lobe` in turn, beside an as-typed search every 20 ms. Measured 2027-01-02, on the Mac above, and in
the app's image with `--cpuset-cpus 0,1 --memory 4g` and the database on the container's own disk.

```sh
PYTHONPATH=$PWD poetry run python research/P-94/pool.py DERIVED_DB
```

| | Clients | Mac: searches/s | Mac: median, max | 2 CPUs: searches/s | 2 CPUs: median, max |
| --- | --- | --- | --- | --- | --- |
| Threads | 1 | 1.5 | 0.6, 1.2 s | 1.4 | 0.6, 1.5 s |
| | 2 | 1.4 | 1.5, 2.1 s | 1.1 | 2.2, 2.5 s |
| | 4 | 0.5 | 9.6, 9.8 s | 0.6 | 7.5, 7.8 s |
| Pool | 1 | 1.6 | 0.5, 1.2 s | 1.2 | 0.6, 2.0 s |
| | 2 | 3.4 | 0.5, 1.1 s | 1.8 | 1.0, 2.0 s |
| | 4 | 5.0 | 0.5, 1.6 s | 1.9 | 1.8, 2.3 s |
| | 12 | 5.5 | 2.0, 3.0 s | 1.8 | 4.6, 6.0 s |

- **Workers:** 3 on the Mac and 1 on 2 CPUs, the default. With 11 on the Mac, 4 clients had 7.6 searches/s and 12 had
  12.5, at 0.5 and 0.8 s: more workers help, if `SEARCH_WORKERS` allows them. With 12 clients on 2 CPUs, 2 searches were
  refused after 5 s; none was otherwise. With 6 clients, a search in threads took 27 s on the Mac.
- **Beside them,** an as-typed search took 6 to 12 ms at the median in threads on the Mac (at most 235), and 1 to 3 ms
  with the pool (at most 49). On 2 CPUs it took 3 to 7 ms (at most 96), and 1 to 2 ms (at most 24). It had a free thread
  each time; once searches in any order took all 6 threads that 2 CPUs give, it would wait for one of them.
- **Overhead:** none to measure on Linux: `zzz yyy` took 28 ms either way, alone. On the Mac, 14 ms, partly for `ps`,
  which reads the worker's memory there. With the database on a folder shared with the Mac it was 40 ms, as the worker
  opens it for each search.
- **Memory:** 40 MB for a new worker, and 70 to 97 MB after these searches.
- **Replacing a worker** took 0.18 s on the Mac (at most 0.29), and 0.43 s on 2 CPUs (at most 0.46).
- **A CPU quota isn't seen:** `--cpus 2` on 12 CPUs gives as many workers as 12 CPUs do.

# P-90: the API's route for mentions — measurements

How long `POST api/v1/mentions` (P-90, [#403](https://github.com/jclerman/browl/issues/403)) takes, how large its
responses are, and whether a long text holds up other requests: the grounds for its limits. How mentions are found was
measured in [P-88](../P-88/README.md). Measured 2026-12-29.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), Python 3.12.8, on the Mac, with other work running.
- `bench.py` calls `browl.api_mentions.find`, all of the route but HTTP and its queue, on the databases that P-88's
  `build.py` made of RadLex, HPO and Uberon. They have no display names, so real responses are a little larger.
- **Not measured: NCBITaxon.** Its database from P-88 is of an older schema, and wasn't rebuilt.

```sh
PYTHONPATH=$PWD poetry run python research/P-90/bench.py times radlex   # and hpo, uberon
PYTHONPATH=$PWD poetry run python research/P-90/bench.py beside radlex
```

## Time and size

The fastest of three runs with an empty cache of terms, in ms, and the whole response in MB, without its limit. Each cell
is for RadLex / HPO / Uberon:

| Text | 100,000 characters, ms | MB | 1,000,000 characters, ms | MB |
| --- | --- | --- | --- | --- |
| The ontology's own prose | 284 / 296 / 372 | 0.8 / 0.8 / 0.8 | – / 1,540 / 1,828 | – / 3.7 / 4.1 |
| Different names | 912 / 959 / 1,043 | 2.1 / 2.2 / 2.3 | 7,922 / 7,357 / 7,972 | 19 / 18 / 19 |
| Different names, the shortest first | 1,937 / 1,610 / 1,572 | 5.8 / 4.3 / 4.5 | 14,773 / 11,275 / 10,429 | 41 / 27 / 29 |
| Different IRIs | 693 / 457 / 433 | 0.9 / 0.8 / 0.8 | 7,242 / 4,764 / 4,503 | 9.4 / 8.5 / 8.3 |
| One short name, repeated | 197 / 82 / 182 | 1.0 / 0 / 1.0 | 2,226 / 921 / 1,938 | 9.7 / 0 / 9.7 |
| Punctuation | 124 / 124 / 143 | 0 | 1,718 / 1,494 / 1,484 | 0 |

RadLex has less than 1,000,000 characters of prose. With the terms cached, 100,000 characters of prose take 100 to
150 ms.

- **`MENTIONS_MAX_CHARS` = 100,000** stays the default: at most 2 s. Ten times as much would take up to 15 s.
- **`MAX_RESPONSE_BYTES` = 8 MB** cuts none of these at 100,000 characters.
- Giving each match once matters for repeated names: in 100,000 characters of prose, 2,500 to 3,400 mentions have 1,200
  to 1,300 matches.

## Other requests beside it

A small read of 50 entities in the thread pool, and how much longer than 2 ms a 2 ms sleep on the event loop takes, for
8 s, beside 100,000 characters of different names looked up again and again (RadLex):

| Long texts at once | Small read, ms: median / p95 / max | Event loop's stall, ms: p95 / max |
| --- | --- | --- |
| 0 | 0.9 / 1.5 / 7.7 | 0.4 / 14 |
| 1 | 0.4 / 0.9 / 128 | 0.3 / 43 |
| 2 | 0.8 / 1.7 / 144 | 0.4 / 64 |
| 4 | 2.5 / 4.1 / 212 | 0.5 / 89 |

So one at a time (`LOOKUP_THREADS`) disturbs others least, and as the lookups share the GIL, more at once wouldn't finish
sooner.

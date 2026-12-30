# P-90: the API's route for mentions — measurements

How long `POST api/v1/mentions` (P-90, [#403](https://github.com/jclerman/browl/issues/403)) takes, how large its
responses are, and whether a long text holds up other requests: the grounds for its limits. How mentions are found was
measured in [P-88](../P-88/README.md). Measured 2026-12-30.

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

The fastest run with an empty cache of terms, of 18 at 100,000 characters and 3 at 1,000,000, in ms, and the whole
response in MB, without its limit. Each cell is for RadLex / HPO / Uberon:

| Text | 100,000 characters, ms | MB | 1,000,000 characters, ms | MB |
| --- | --- | --- | --- | --- |
| The ontology's own prose | 243 / 241 / 280 | 0.8 / 0.8 / 0.8 | – / 1,545 / 1,792 | – / 3.7 / 4.1 |
| Different names | 828 / 837 / 918 | 2.1 / 2.2 / 2.3 | 7,154 / 7,458 / 7,413 | 19 / 18 / 19 |
| Different names, the shortest first | 1,657 / 1,331 / 1,399 | 5.8 / 4.3 / 4.5 | 14,209 / 9,693 / 10,002 | 41 / 27 / 29 |
| Different IRIs | 578 / 368 / 345 | 0.9 / 0.8 / 0.8 | 6,542 / 4,131 / 3,977 | 9.4 / 8.5 / 8.3 |
| One short name, repeated | 182 / 83 / 180 | 1.0 / 0 / 1.0 | 2,216 / 871 / 1,964 | 9.7 / 0 / 9.7 |
| Punctuation | 141 / 135 / 137 | 0 | 1,695 / 1,473 / 1,476 | 0 |
| Combining marks, all on one letter | 22 / 11 / 22 | 0 | 217 / 107 / 215 | 0 |
| Combining marks, 30 to a letter | 102 / 51 / 87 | 0.1 / 0 / 0 | 1,127 / 521 / 913 | 1.3 / 0 / 0 |

RadLex has less than 1,000,000 characters of prose. With the terms cached, 100,000 characters of prose take 80 to
100 ms.

- **`MENTIONS_MAX_CHARS` = 100,000** stays the default: at most 2 s. Ten times as much would take up to 14 s.
- **`MAX_RESPONSE_BYTES` = 8 MB** cuts none of these at 100,000 characters.
- **Combining marks** took 10 s, all on one letter, before runs of them were cut to 30 (`browl.names.MAX_MARKS`), and
  other threads stalled for up to 5.7 s at a time, as normalizing sorts a run in quadratic time and holds the GIL. Now
  it's 22 ms, and 7 ms. A pattern of the `regex` package cuts them faster, in 4 ms, but would add about 2 MB to each
  render worker, which imports the module and never uses it.
- **Reading entities 100 at a time**, not each match's alone, takes 26 queries instead of 2,416 for RadLex's prose, and
  202 instead of 19,938 for the shortest names. With the terms cached, the times fell from 113 to 86 ms, and from 693 to
  410 ms.
- Giving each match once matters for repeated names: in 100,000 characters of prose, 2,500 to 3,400 mentions have 1,200
  to 1,300 matches.

## Other requests beside it

A small read of 50 entities in the thread pool, and how much longer than 2 ms a 2 ms sleep on the event loop takes, for
8 s, beside 100,000 characters of different names looked up again and again (RadLex):

| Long texts at once | Small read, ms: median / p95 / max | Event loop's stall, ms: p95 / max |
| --- | --- | --- |
| 0 | 1.1 / 2.1 / 5.4 | 0.8 / 17 |
| 1 | 0.4 / 0.7 / 87 | 0.6 / 55 |
| 2 | 0.7 / 2.7 / 112 | 1.5 / 81 |
| 4 | 2.4 / 4.7 / 121 | 1.0 / 146 |

So one at a time (`LOOKUP_THREADS`) disturbs others least, and as the lookups share the GIL, more at once wouldn't finish
sooner.

# P-52: search by CURIE or IRI — measurements

What finding entities by CURIE or IRI costs on a large ontology, for P-52
([#244](https://github.com/jclerman/browl/issues/244)): the `entity_type_curie` index's build and size, and the
autocomplete's and results page's times against N-2 (p95 under 100 ms server-side). The decisions are in
[DESIGN.md §2.6](../../docs/DESIGN.md#26-search) (CURIEs and IRIs); this records how they were measured. Measured
2026-12-14.

## Setup

- Apple M3 Pro (12 cores, 36 GB RAM), on the Mac.
- NCBITaxon's 3,025,063 entities and 3.03 M `rdfs:label` values, from [P-48](../P-48/README.md)'s derived database,
  copied into today's schema, with the four built-ins P-51 gives entity rows on NCBITaxon (`rdfs:label`,
  `rdfs:comment`, `owl:deprecated`, `owl:versionInfo`), which that database predates. The labels are indexed with
  `browl.search.fill_index` (label only, as in [P-45](../P-45/README.md)).
- The CURIEs are set with the names hook's own `set_curies`: first with the built-in prefixes alone, as NCBITaxon
  loads (its file declares no prefixes of its own, so its CURIEs are `obo:NCBITaxon_9606`), then with
  `EXTRA_PREFIXES` giving `NCBITaxon` (`NCBITaxon:9606`).
- `bench.py` times `browl.search.search` 20 times per query: as the autocomplete runs it (10 results, no count) and as
  the results page does (50 results, counted to `COUNT_TO`). The first run of each is cold.

```sh
poetry run python research/P-52/bench.py research/P-48/data/ncbitaxon/derived/1.sqlite3 SCRATCH_DB
```

## The index

| Step | Time |
| --- | --- |
| Setting the CURIEs (`set_curies`), without `entity_type_curie` | 7.9 s |
| Building `entity_type_curie` afterwards, as the names hook now does | 2.6 s |
| Setting the CURIEs with the index in place, as it would be were it built with `entity`'s others | 23.7 s |

`entity_type_curie` (type, CURIE) takes 103.9 MiB. Building it after the CURIEs are set saves 13 s, so it's an index
group of its own (`entity.curie`), which the names hook creates, rather than one of `entity`'s, which the entities hook
creates before any CURIE is set.

## Queries

Milliseconds, p50 / p95 / max of 20 runs. "First hits" are the autocomplete's first two, with what they matched by.

### Built-in prefixes only, as NCBITaxon loads

| Query | First hits | Count | Autocomplete p50 / p95 / max | Results page p50 / p95 / max |
| --- | --- | --- | --- | --- |
| `obo:NCBITaxon_9606` | obo:NCBITaxon_9606 (curie); obo:NCBITaxon_96060 (curie) | 110 | 0.14 / 1.09 / 1.14 ms | 1.92 / 15.48 / 16.19 ms |
| `OBO:NCBITaxon_9606` | obo:NCBITaxon_9606 (curie); obo:NCBITaxon_96060 (curie) | 110 | 0.14 / 0.19 / 0.19 ms | 1.90 / 2.43 / 2.45 ms |
| `http://purl.obolibrary.org/obo/NCBITaxon_9606` | `http://purl.obolibrary.org/obo/NCBITaxon_9606` (iri) | 1 | 1.27 / 1.47 / 1.47 ms | 1.26 / 1.59 / 1.61 ms |
| `obo:NCBITaxon_96` | obo:NCBITaxon_96 (curie); obo:NCBITaxon_960 (curie) | more than 1,050 | 0.13 / 1.27 / 1.32 ms | 1.30 / 6.67 / 6.90 ms |
| `obo:` | obo:IAO_0000115 (curie); obo:IAO_0100001 (curie) | more than 1,050 | 0.15 / 0.20 / 0.21 ms | 1.49 / 5.41 / 5.60 ms |
| `obo:NCBITaxon_1` (annotation properties) | — | 0 | 0.12 / 0.15 / 0.15 ms | 0.12 / 0.14 / 0.15 ms |
| `rdfs:label` | rdfs:label (curie) | 1 | 1.93 / 2.45 / 2.47 ms | 1.93 / 2.06 / 2.06 ms |
| `rdfs:` | rdfs:comment (curie); rdfs:label (curie) | 2 | 2.04 / 4.10 / 4.20 ms | 2.12 / 2.50 / 2.51 ms |
| `zz:9606` | — | 0 | 1.98 / 3.23 / 3.30 ms | 1.96 / 2.05 / 2.06 ms |
| `a` | Aa (value); Age (value) | more than 1,050 | 0.13 / 0.98 / 1.03 ms | 2.11 / 6.58 / 6.80 ms |
| `homo sapiens` | Homo sapiens (value); Homo sapiens neanderthalensis (value) | 12 | 1.10 / 1.43 / 1.45 ms | 1.92 / 2.12 / 2.12 ms |
| 40 × `x` | — | 0 | 1.40 / 1.50 / 1.50 ms | 1.40 / 1.58 / 1.58 ms |

### With `EXTRA_PREFIXES` giving `NCBITaxon`

| Query | First hits | Count | Autocomplete p50 / p95 / max | Results page p50 / p95 / max |
| --- | --- | --- | --- | --- |
| `NCBITaxon:9606` | NCBITaxon:9606 (curie); NCBITaxon:96060 (curie) | 110 | 0.12 / 1.07 / 1.12 ms | 2.01 / 15.67 / 16.38 ms |
| `ncbitaxon:9606` | NCBITaxon:9606 (curie); NCBITaxon:96060 (curie) | 110 | 0.15 / 0.18 / 0.18 ms | 1.99 / 2.09 / 2.09 ms |
| `obo:NCBITaxon_9606` | obo:NCBITaxon_9606 (curie) | 1 | 1.71 / 7.59 / 7.90 ms | 1.66 / 1.72 / 1.72 ms |
| `NCBITaxon:96` | NCBITaxon:96 (curie); NCBITaxon:960 (curie) | more than 1,050 | 0.14 / 0.91 / 0.95 ms | 1.37 / 14.57 / 15.19 ms |
| `NCBITaxon:` | NCBITaxon:1 (curie); NCBITaxon:10 (curie) | more than 1,050 | 0.15 / 0.34 / 0.34 ms | 1.30 / 2.93 / 3.00 ms |

- **N-2 holds:** every query, CURIE, IRI or not, takes at most 2.1 ms at p50 and 16.4 ms at most (a cold first run).
  The autocomplete's worst p95 is 7.6 ms.
- **An exact CURIE or IRI** is one seek of `entity_iri_type`; completing a CURIE is one seek of `entity_type_curie`
  per type allowed, merged, and reads only the CURIEs it returns or counts, so `obo:` (3.03 M CURIEs) costs what
  `obo:NCBITaxon_96` does. A type filter that leaves few matches (annotation properties, `obo:NCBITaxon_1`) reads
  none of the classes'.
- **Text that isn't a CURIE** (`a`, `homo sapiens`, 40 `x`s) costs what P-45 measured: the IRI lookup each query now
  makes is one seek. Text with an unknown prefix (`zz:9606`) does only that and the value lanes.
- **Queries that match few CURIEs** (`obo:NCBITaxon_9606`, 110 CURIEs start with it) still walk the value lanes, as
  any query that finds fewer results than it wants does: about 2 ms on the results page, as P-45 found.
- **The order of completions** is the CURIE's, by code point, as the index holds them: `NCBITaxon:96`, then
  `NCBITaxon:960`, `NCBITaxon:9600`, and so on, rather than shortest first, which would sort every match. Most
  ontologies' IDs are of one length (`GO:0008150`), where the two orders agree.

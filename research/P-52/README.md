# P-52: search by CURIE or IRI — measurements

What finding entities by CURIE or IRI costs on a large ontology, for P-52
([#244](https://github.com/jclerman/browl/issues/244)): the `entity_type_curie` index's build and size, and the
autocomplete's and results page's times against N-2 (p95 under 100 ms server-side); and, for a CURIE's prefix and local
part as words, the `search_local_part` table's. The decisions are in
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
- `search_local_part` is filled with `browl.search.fill_local_parts`, as the search hook fills it, after each
  setting of the CURIEs.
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

`search_local_part` (type, normalized local part, entity), `WITHOUT ROWID`:

| CURIEs | Build | Size |
| --- | --- | --- |
| `obo:NCBITaxon_9606` (built-in prefixes) | 4.5 s | 104.3 MiB |
| `NCBITaxon:9606` (`EXTRA_PREFIXES`) | 4.5 s | 71.7 MiB |

Its build first took 7.2 s, 2.4 s of it normalizing the 3.03 M local parts; `browl.names.normalize` now returns
ASCII text lowercased, which is the same and 20 times faster (2.5 s against 0.14 s for 3 M local parts in a
microbenchmark), and also took the label index from 55 s to 49 s. A column on `entity` with its own index would store
each key twice, in the table and the index; the table stores it once, in its key, and a hit reads the CURIE and IRI
from `entity` by id.

## Queries

Milliseconds, p50 / p95 / max of 20 runs. "First hits" are the autocomplete's first two, with what they matched by.

### Built-in prefixes only, as NCBITaxon loads

| Query | First hits | Count | Autocomplete p50 / p95 / max | Results page p50 / p95 / max |
| --- | --- | --- | --- | --- |
| `obo:NCBITaxon_9606` | obo:NCBITaxon_9606 (curie); obo:NCBITaxon_96060 (curie) | 110 | 0.13 / 4.05 / 4.25 ms | 2.03 / 10.89 / 11.35 ms |
| `OBO:NCBITaxon_9606` | obo:NCBITaxon_9606 (curie); obo:NCBITaxon_96060 (curie) | 110 | 0.14 / 0.17 / 0.17 ms | 2.01 / 2.08 / 2.08 ms |
| `http://purl.obolibrary.org/obo/NCBITaxon_9606` | `http://purl.obolibrary.org/obo/NCBITaxon_9606` (iri) | 1 | 1.35 / 1.54 / 1.55 ms | 1.35 / 1.48 / 1.48 ms |
| `obo:NCBITaxon_96` | obo:NCBITaxon_96 (curie); obo:NCBITaxon_960 (curie) | more than 1,050 | 0.14 / 0.27 / 0.27 ms | 1.32 / 6.85 / 7.07 ms |
| `obo:` | obo:IAO_0000115 (curie); obo:IAO_0100001 (curie) | more than 1,050 | 0.16 / 0.40 / 0.41 ms | 1.48 / 4.66 / 4.82 ms |
| `obo:NCBITaxon_1` (annotation properties) | — | 0 | 0.13 / 0.16 / 0.16 ms | 0.13 / 0.14 / 0.14 ms |
| `rdfs:label` | rdfs:label (curie) | 1 | 2.13 / 3.25 / 3.26 ms | 2.09 / 2.21 / 2.21 ms |
| `rdfs:` | rdfs:comment (curie); rdfs:label (curie) | 2 | 2.22 / 3.45 / 3.50 ms | 2.24 / 2.47 / 2.47 ms |
| `zz:9606` | — | 0 | 2.12 / 4.33 / 4.44 ms | 2.11 / 2.20 / 2.20 ms |
| `a` | Aa (value); Age (value) | more than 1,050 | 0.14 / 1.22 / 1.28 ms | 2.10 / 8.49 / 8.81 ms |
| `o` | Oar (value); Oco (value) | more than 1,050 | 0.16 / 0.57 / 0.59 ms | 2.07 / 13.10 / 13.38 ms |
| `n` | Nu (value); Nes (value) | more than 1,050 | 0.16 / 3.08 / 3.23 ms | 2.09 / 6.71 / 6.94 ms |
| `9` | 2,4-D degrading bacterium B6-9 (value); Ablabesmyia sp. ES2.9 (value) | more than 1,050 | 1.21 / 1.99 / 2.03 ms | 3.00 / 6.18 / 6.33 ms |
| `rdf` | rdfs:comment (curie); rdfs:label (curie) | 2 | 2.50 / 6.44 / 6.63 ms | 2.43 / 3.16 / 3.18 ms |
| `rdfs` | rdfs:comment (curie); rdfs:label (curie) | 2 | 2.28 / 2.34 / 2.34 ms | 2.28 / 2.34 / 2.34 ms |
| `comm` | Commonia (value); Commelina (value) | more than 1,050 | 0.22 / 2.05 / 2.14 ms | 3.38 / 8.26 / 8.51 ms |
| `ncbitaxon_` | obo:NCBITaxon_1 (curie); obo:NCBITaxon_10 (curie) | more than 1,050 | 2.21 / 3.27 / 3.30 ms | 3.49 / 5.02 / 5.08 ms |
| `NCBITaxon_9606` | obo:NCBITaxon_9606 (curie); obo:NCBITaxon_96060 (curie) | 110 | 2.04 / 2.16 / 2.17 ms | 2.28 / 2.43 / 2.43 ms |
| `homo sapiens` | Homo sapiens (value); Homo sapiens neanderthalensis (value) | 12 | 1.11 / 2.02 / 2.06 ms | 2.10 / 2.33 / 2.33 ms |
| 40 × `x` | — | 0 | 1.56 / 1.77 / 1.78 ms | 1.56 / 1.73 / 1.73 ms |

### With `EXTRA_PREFIXES` giving `NCBITaxon`

| Query | First hits | Count | Autocomplete p50 / p95 / max | Results page p50 / p95 / max |
| --- | --- | --- | --- | --- |
| `NCBITaxon:9606` | NCBITaxon:9606 (curie); NCBITaxon:96060 (curie) | 110 | 0.14 / 0.51 / 0.53 ms | 2.10 / 13.78 / 14.39 ms |
| `ncbitaxon:9606` | NCBITaxon:9606 (curie); NCBITaxon:96060 (curie) | 110 | 0.14 / 0.18 / 0.19 ms | 2.05 / 2.21 / 2.21 ms |
| `obo:NCBITaxon_9606` | obo:NCBITaxon_9606 (curie) | 1 | 1.78 / 9.60 / 10.01 ms | 1.83 / 1.98 / 1.98 ms |
| `NCBITaxon:96` | NCBITaxon:96 (curie); NCBITaxon:960 (curie) | more than 1,050 | 0.15 / 0.51 / 0.52 ms | 1.33 / 4.78 / 4.95 ms |
| `NCBITaxon:` | NCBITaxon:1 (curie); NCBITaxon:10 (curie) | more than 1,050 | 0.15 / 0.21 / 0.21 ms | 1.32 / 3.57 / 3.67 ms |
| `NCBITaxon:1` (annotation properties) | — | 0 | 0.18 / 0.22 / 0.22 ms | 0.18 / 0.19 / 0.19 ms |
| `ncbi` | environmental samples &lt;…NCBI:txid50742&gt; (value); clinical samples &lt;…NCBI:txid191496&gt; (value) | more than 1,050 | 1.32 / 3.17 / 3.26 ms | 3.56 / 10.76 / 11.12 ms |
| `n` | Nu (value); Nes (value) | more than 1,050 | 0.16 / 1.86 / 1.95 ms | 2.06 / 6.83 / 7.06 ms |
| `9` | 2,4-D degrading bacterium B6-9 (value); Ablabesmyia sp. ES2.9 (value) | more than 1,050 | 1.25 / 2.48 / 2.54 ms | 3.02 / 6.67 / 6.84 ms |
| `9606` | Aquabacterium sp. CECT 9606 (value); Neisseria meningitidis 96060 (value) | 112 | 2.40 / 11.19 / 11.64 ms | 2.57 / 2.76 / 2.76 ms |
| `o` | Oar (value); Oco (value) | more than 1,050 | 0.16 / 1.15 / 1.21 ms | 2.06 / 7.18 / 7.43 ms |

- **N-2 holds:** every query, CURIE, IRI or not, takes at most 3.6 ms at p50 and 14.4 ms at most (a cold first run).
  The autocomplete's worst p95 is 11.2 ms (`9606`, warm runs vary by a few ms between runs: the first run measured
  12.8 ms for it, and 44 ms for a cold first run of the results page's `obo:NCBITaxon_9606`).
- **The worst cases for words** cost little. `n` and `o` find enough labels before the CURIEs: the local parts
  (3.03 M start with `ncbitaxon_`) and prefixes (`obo`, `owl`, `oboInOwl`) are read only once every value lane is.
  `ncbitaxon_` and `NCBITaxon_9606`, which match no label, walk every value lane (about 2 ms, as any query that
  matches few values does) and then seek `search_local_part` once per type. `rdf` and `rdfs` find no values, so they
  walk the value lanes, then complete `rdf:` and `rdfs:` (two seeks per type). With `NCBITaxon` local parts are
  digits: `9` and `9606` find labels first (`CECT 9606`), then the CURIEs.
- **An exact CURIE or IRI** is one seek of `entity_iri_type`; completing a CURIE is one seek of `entity_type_curie`
  per type allowed, merged, and reads only the CURIEs it returns or counts, so `obo:` (3.03 M CURIEs) costs what
  `obo:NCBITaxon_96` does. A type filter that leaves few matches (annotation properties, `obo:NCBITaxon_1`) reads
  none of the classes'.
- **Text that isn't a CURIE** (`a`, `homo sapiens`, 40 `x`s) costs what P-45 measured: the IRI lookup each query now
  makes is one seek, and the local parts one more per type, if it's read at all. Text that starts no prefix's name
  seeks no CURIEs, as the prefixes are checked in memory. Text with an unknown prefix (`zz:9606`) does only that and
  the value lanes.
- **Queries that match few CURIEs** (`obo:NCBITaxon_9606`, 110 CURIEs start with it) still walk the value lanes, as
  any query that finds fewer results than it wants does: about 2 ms on the results page, as P-45 found.
- **The order of completions** is the CURIE's, by code point, as the index holds them: `NCBITaxon:96`, then
  `NCBITaxon:960`, `NCBITaxon:9600`, and so on, rather than shortest first, which would sort every match. Most
  ontologies' IDs are of one length (`GO:0008150`), where the two orders agree.

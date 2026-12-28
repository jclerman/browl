# Load flow: imports, reasoning, conversion, loading

How a load job takes an upload to a served dataset, for each input syntax, with and without a reasoner. This is the
flow agreed in PR #70's review (P-8). It replaces the regex scan for OWL Functional Syntax (OFN) imports with the
OWLAPI, which converts the file to Turtle in the same parse, and adds a sandbox for ROBOT (P-30). The reasons are in
[DESIGN.md §2.4](DESIGN.md#24-load-pipeline) and §2.14.

Steps marked **[sandbox]** run in the Compose deployment's `sandbox` container, which has no network and of the app's
files only the current job's, read-only ([DESIGN.md §2.4](DESIGN.md#24-load-pipeline), "The sandbox"). Each writes its
output to the jobs volume's `outbox/`, the only place the sandbox can write; the app then moves it into the job's
directory with `rename()` and checks that it's a regular file with one link, or fails the job, naming it (P-64).

## Flow

```text
UPLOAD   streamed to disk; syntax sniffed: RDF/XML, Turtle, or OFN, each optionally gzipped (kept gzipped,
         read as it is); anything else is rejected
  │
  ▼
IMPORTS STAGE: a breadth-first walk over the import closure, starting from the upload
  │
  │   for each document in the queue:
  │     LIST its imports
  │        RDF  →  riot, streaming (app container)
  │        OFN  →  OWLAPI with every load refused; the same parse writes Turtle,  [sandbox]
  │                which stands in for the OFN file from then on (the upload's: converted.ttl;
  │                written to outbox/, then moved and checked)
  │        can't be parsed ──► DROPPED  (the upload: the job FAILS)
  │     CHECK every IRI against RFC 3987, in riot's N-Triples (for OFN: riot over its Turtle)
  │        an invalid IRI ──► DROPPED  (the upload: the job FAILS, quoting the first ten)
  │     CHECK every language tag's form, in the same N-Triples
  │        an unsupported tag ──► DROPPED  (the upload: the job FAILS, quoting the first ten)
  │        a language not registered with IANA ──► loaded, with a warning on the status page
  │     for each new import IRI but the upload's own   (≤ 100 attempts; deadline for the whole stage)
  │        POLICY   http/https only; public address; no port browsers block;
  │                 checked again on each redirect ────────────────────── no ──► DROPPED
  │        FETCH    size and time limits ───────────────────────────── fails ──► DROPPED
  │        SNIFF    RDF or OFN, optionally gzipped? ───────────────── neither ──► DROPPED
  │        add to the queue
  │
  │   WRITE CATALOG    fetched IRI → its file;  dropped IRI → an empty ontology
  ▼
Reasoner chosen? ── yes ──►  REASON   ROBOT reason over the upload or converted.ttl,  ──► reasoned.ttl
  │ no                                with the catalog  [sandbox]; a gzipped RDF upload is     (written to outbox/,
  │                                   decompressed beside it first, and that copy deleted after  then moved and checked)
  ▼
the upload as it is, or converted.ttl for an OFN upload
  │
  ▼
LOAD STAGE
  │   if the admin let the site stop serving the current ontology: take it down, and delete its store, derived data
  │   and files first (P-86)
  │   tdbloader → a new store gen-N:  that file → default graph;  each fetched import → named graph <IRI>
  │   COUNT the triples per graph (tdbquery)
  │   OPEN: register gen-N in Fuseki, beside the served one; count again through Fuseki; must match ── no ──► FAILED
  ▼
PRE-CACHE   bulk queries, each checked complete → derived/N.sqlite3, swapped in once whole  (P-9)
  │           (later items' hooks fill it: entities, names, hierarchies, search index)
  ▼
READY    SWITCH: the site serves gen-N in place of the previous load, whose store, derived data and files are deleted
         once requests in progress have ended;
         homepage lists every import: loaded (triple count) or dropped (reason, in red)

Until READY, the site serves the previous load, unless it was taken down at the start of the LOAD STAGE. A job that
fails in any stage has all it made deleted, and the previous load, if it's still there, stays served (P-86).

In any ROBOT step: an import missing from the catalog fails the job, naming that import.
In the sandbox it can't reach the network or anything secret.
```

## The four paths

| | RDF, no reasoner | RDF, reasoner | OFN, no reasoner | OFN, reasoner |
| --- | --- | --- | --- | --- |
| Lists the upload's imports | riot | riot | OWLAPI [sandbox] | OWLAPI [sandbox] |
| Lists fetched imports | riot for RDF, OWLAPI for OFN | same | same | same |
| Checks IRIs (RFC 3987, `browl.iris`) | riot | riot | riot, over `converted.ttl` | riot, over `converted.ttl` |
| Checks language tags (`browl.language_tags`) | riot | riot | riot, over `converted.ttl` | riot, over `converted.ttl` |
| ROBOT run on the upload | none | reason | none | reason, over `converted.ttl` |
| Loaded into the default graph | the upload | `reasoned.ttl` | `converted.ttl` | `reasoned.ttl` |
| What follows `owl:imports` | nothing; only browl's fetcher fetches | ROBOT, through the catalog | nothing | ROBOT |
| A crafted listing mismatch | can't arise: riot and tdbloader are the same Jena parser | job fails, naming the import | can't arise: nothing follows imports | can't arise: ROBOT reads the Turtle the OWLAPI wrote |
| Whole ontology in memory | no¹ | ROBOT only | the lister only | lister, then ROBOT² |

1. Except a fetched OFN import, which the lister parses whole, one at a time.
2. One after the other, not together, so the peak is the same as ROBOT's alone; the parse time doubles.

## Why it's safe

- **Nothing but ROBOT follows imports.** Jena's `riot` and `tdbloader` read only the file they're given. They don't
  expand external XML entities, and don't fetch an external DTD or a parameter entity (checked in P-8 with a logging
  HTTP server). The app's own per-page OWLAPI parse refuses every document load but the fragment's
  (`browl.owlapi._OnlyDocumentFactory`).
- **Without a reasoner, an RDF upload is never read by the OWLAPI.** browl's fetcher, with its policy, is the only
  thing that fetches, so it's what blocks an import. `riot` lists with the same parser `tdbloader` loads with, so the
  homepage's import list matches the triples served.
- **The OFN lister is exact.** It's the OWLAPI from the same `robot.jar` that ROBOT runs, with every document load
  refused before anything is opened and before any parser runs. In P-8's review it listed every crafted case that got
  past the regex scan, and made no request and read no file; the OWLAPI's default, as ROBOT runs it, made seven
  requests and read a local file. ROBOT then reads the Turtle the lister wrote, not the OFN file. A relative import,
  which can't be fetched, is left out of that Turtle, whose base would resolve it differently.
- **A listing gap fails the job, naming the import, rather than leaking.** `riot` can't promise to list exactly what the
  OWLAPI will try for an RDF file crafted to differ. ROBOT is left on its default, which fails on an import it can't
  load. It reports only the first such import, and skipping silently would report none. In the sandbox, that attempt
  reaches no network and nothing secret.

## Steps beyond list, reason, convert and load

- **Syntax sniffing**, at upload and for each fetched import.
- **The fetch policy:** `http` and `https` only, public addresses, size and time limits. It's what blocks imports in the
  path with no reasoner.
- **The IRI check:** every IRI the upload and each import hold must be valid by RFC 3987 (`browl.iris.is_iri`), so none
  that isn't reaches the store, ROBOT or the derived database ([DESIGN.md §2.4](DESIGN.md#24-load-pipeline), "IRIs").
  It reads `riot`'s output for RDF, and for OFN, a second `riot` pass over the Turtle the OWLAPI wrote.
- **The language tag check:** every language tag must have a form browl supports (`browl.language_tags.is_language_tag`):
  a language, which an extended language, a script and a region may follow. One whose language isn't registered is
  loaded, with a warning ([DESIGN.md §2.4](DESIGN.md#24-load-pipeline), "Language tags").
- **The recursion:** each fetched import is listed in turn, so the whole closure is followed.
- **The catalog**, which gives ROBOT the fetched files and maps dropped imports to an empty ontology.
- **Converting OFN to Turtle**, even without a reasoner, since `tdbloader` reads only RDF. The lister does it in the
  same parse, for the upload and each fetched import.
- **Count, open and verify:** the triple counts are checked through Fuseki before the site switches to the new store.
- **Pre-caching** (P-9).

There's no separate conversion step: the OFN lister writes Turtle in the same parse, and ROBOT's reasoning output is
Turtle.

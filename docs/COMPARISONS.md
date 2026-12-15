# Comparisons

How browl compares with other tools for hosting an ontology: EBI's [OLS4](https://github.com/EBISPOT/ols4)
([S-5b](https://github.com/jclerman/browl/issues/56)) and, later, BioPortal on
[OntoPortal](https://ontoportal.org/) ([S-5c](https://github.com/jclerman/browl/issues/277)). It covers features,
speed (loading and in use) and resource requirements. The measurements, and how to rerun them, are in
[`research/S-5/`](../research/S-5/README.md).

> **Draft.** The feature matrix has its rows and grading rules but no grades yet. The speed and resource sections have
> S-5b's results for **Uberon** and **RadLex**, both tools; NCBITaxon is still to come, and so is the summary.

## Summary

To come with S-5b.

## Feature matrix

### Scope

The matrix compares what each tool offers for **hosting and browsing one ontology**. browl serves one ontology per
site; OLS4 and BioPortal serve many. Features that exist only because a site holds many ontologies are listed under
[Out of scope](#out-of-scope) and not graded, so they don't count as gaps in browl, and their absence from the matrix
doesn't count against the others.

Rows come from both directions: browl's requirements, and features OLS4 has that browl doesn't. The **Source** column
says which, so the list's bias can be checked. Rows from OLS4 are still to be confirmed against a running instance;
S-5c adds rows from BioPortal the same way.

### Grading

Each cell gets a grade and a short description: what the tool does, in a few words.

| Grade | Meaning |
| --- | --- |
| ● | **Full:** meets the row's "Full means" column. |
| ◐ | **Partial:** does some of it, or does it with a limit the description names. |
| ○ | **None:** not offered. |
| n/a | Doesn't apply to the tool's design; the description says why. |

Rules:

- **Built only.** A grade reflects the released version measured, not plans. Where browl plans a feature, the cell says
  "Planned" with its requirement ID (from [`DESIGN.md`](DESIGN.md)), after the grade.
- **Actually tested.** Each grade is checked on the S-5b instances (a page, an API call, a screenshot), not taken from
  documentation alone. Each cell links its evidence in a footnote.
- **Judgment calls are footnoted.** Where a grade could reasonably be one step higher or lower, the footnote says why
  it's the one given.
- **Same ontologies.** Grades come from the S-5b ontologies (Uberon, RadLex, pizza). Where a feature depends on the
  ontology (for example relation trees, which only matter if it has `part_of`), the footnote names the one used.

### Search

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| S1 | Autocomplete | Suggestions as you type, from names and synonyms, ranked with best matches first. | U-10–U-12 | | | |
| S2 | Word-start matching | A query matches the start of any word, not only the start of the whole term. | U-19 | | | |
| S3 | Search by ID | An exact CURIE or IRI finds its entity first; a partial CURIE is covered by autocomplete. | U-21 | | | |
| S4 | Results page with filters | A full search-results page, filtered by entity type and by the property matched. | U-10, U-47 | | | |
| S5 | Search any annotation property | Users can search over arbitrary annotation properties, not just names and synonyms. | U-47 | | | |
| S6 | Full-text search of definitions | Prose annotations are also searchable. | U-50 | | | |
| S7 | Typo tolerance | A misspelled query still finds the entity. | U-20 (Later) | | | |
| S8 | Semantic search | Finds entities by meaning, e.g. from text embeddings, not only by matching text. | OLS4 | | | |

### Entity pages

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| E1 | Entity at its own IRI | An entity's page is at the URL its IRI implies, so the IRI resolves to its page. | U-2, U-13 | | | |
| E2 | Every entity kind has pages | Classes, all properties, and named individuals each have pages. | U-2, U-18 | | | |
| E3 | Annotations | Every annotation value is shown, with language tags, grouped by annotation property. | U-30, U-32 | | | |
| E4 | Axiom annotations | Annotations on an annotation or axiom (e.g. a synonym's source) are shown with it. | U-35 | | | |
| E5 | Logical axioms | Every logical axiom whose subject is the entity, including equivalence definitions and disjointness, is shown in a standard syntax, with every entity in it linked. | U-3, U-4 | | | |
| E6 | Axioms without a single subject | General class axioms, and disjointness among three or more classes, are shown on the page of every class they mention. | U-26 | | | |
| E7 | Usage | Every axiom in which another entity refers to this one, grouped by that entity. | U-26 | | | |
| E8 | Class members | A class page lists the named individuals asserted (or inferred) to be its members. | U-18 | | | |
| E9 | Deprecation | Deprecated entities are marked on their pages and in trees and search, with their replacement linked. | U-46 | | | |
| E10 | Linked mentions in text | Entity IDs mentioned in definitions and comments link to those entities. | U-53 (Later) | | | |
| E11 | Similar entities | A class page lists similar classes. | U-41 (Later) | | | |
| E12 | RDF per entity | An entity's URL returns RDF (e.g. Turtle) when asked for it. | U-23 (Later) | | | |
| E13 | Ontology home page | The ontology's metadata, imports, counts, and how it was reasoned over. | U-1 | | | |

### Hierarchies and navigation

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| H1 | Class tree | A browsable subclass tree: expanding a node shows its children, loaded on demand, and they can be folded away again. | U-7 | | | |
| H2 | Tree counts | Each node shows its number of direct children and of all descendants, each descendant counted once. | U-7, U-8 | | | |
| H3 | Property trees | Browsable trees for object, data and annotation properties. | U-7 | | | |
| H4 | Position on the entity page | An entity's page shows its ancestors and children, for every parent it has. | U-45 | | | |
| H5 | Equivalent classes | Equivalent classes appear once in the tree, and each one's page links the others. | U-9 | | | |
| H6 | Relation trees | A tree along an object property such as `part_of`, including parents from equivalence definitions. | U-38 (Later) | | | |
| H7 | Graph view | A visual graph of an entity's neighborhood. | OLS4 | | | |
| H8 | Individuals list | A list of every named individual, by name. | U-18 | | | |

### Reasoning

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| R1 | Reasoning on load | The hosted ontology can be classified by a reasoner (e.g. ELK, HermiT) when it's loaded. | A-3 | | | |
| R2 | Inferred marked | Inferred parents and axioms are marked as inferred. | U-39 (Later) | | | |
| R3 | Explanations | An inferred axiom links to the asserted axioms that entail it. | U-40 (Later) | | | |

### Data access

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| D1 | JSON API | Entities, search and metadata as JSON, matching what the pages show. | U-42 | | | |
| D2 | API documentation | An interactive, machine-readable description of the API (e.g. OpenAPI). | browl | | | |
| D3 | SPARQL endpoint | Read-only SPARQL over the hosted ontology. | U-36 (Later) | | | |
| D4 | Ontology download | The hosted ontology (after reasoning, if any) can be downloaded. | U-37 (Later) | | | |
| D5 | Mentions in text | The API finds entity mentions in submitted text, with their positions. | U-54 (Later), OLS4 | | | |
| D6 | MCP server | A Model Context Protocol server, shipped with the tool, that gives AI agents search and entity lookup as tools. | — | | | |

### Presentation and accessibility

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| P1 | Works without JavaScript | Pages, search and trees work with JavaScript off. | U-17 | | | |
| P2 | Keyboard and screen readers | No serious or critical issues in an automated audit (axe) of an entity page, search and a tree. | U-17 | | | |
| P3 | Light and dark themes | Both, following the system setting, with a switch. | browl | | | |
| P4 | Small screens and print | Entity pages are usable on a phone and print legibly. | U-44 | | | |
| P5 | Language preference | Names are chosen by a configurable language ranking. | O-5 | | | |

### Hosting and operations

These rows are about running the tool, so they also cover what the speed and resource tables measure.

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| O1 | Deployment | Published container images for amd64 and arm64, started with one command. | O-1 | | | |
| O2 | Loading an ontology | An admin loads or replaces the ontology from a web page, without a command line. | A-2, A-4 | | | |
| O3 | Input formats | RDF/XML, Turtle and OWL Functional Syntax, optionally compressed. | A-2 | | | |
| O4 | Imports | `owl:imports` are fetched and served with the ontology. | U-1 | | | |
| O5 | Load progress and failures | The current stage while loading, and which stage failed and why. | A-5, A-6 | | | |
| O6 | Canceling a load | An admin can cancel a running load, leaving the served ontology as it was. | A-10 | | | |
| O7 | Serving during a reload | The site keeps serving while a new version loads. | U-16 | | | |
| O8 | Admin sign-in | Admin pages require sign-in; browsing doesn't. | A-1, A-7 | | | |
| O9 | Hosted at its own IRIs | The site can be served at the ontology's own base URL. | O-2 | | | |
| O10 | Several ontologies per site | One deployment serves several ontologies. | A-9 (Later), OLS4 | | | |
| O11 | License | The tool's license. Descriptive, not graded. | — | | | |

### Out of scope

Features of OLS4 and BioPortal that serve many ontologies at once, listed so the matrix's scope is clear. They aren't
graded.

- Mappings between ontologies (e.g. OxO, SSSOM).
- Searching across ontologies, and listing or filtering a catalog of them.
- Recommending ontologies for a text (BioPortal's Recommender).
- Visitor accounts, notes and change requests on terms.

## Speed

What's timed is defined first, so both tools are measured the same way; the results follow, for each ontology. How
each marker is found, and every figure, are in [`research/S-5/`](../research/S-5/README.md#s-5b-like-for-like).

### Entity page loads

Each tool's entity page is timed in a browser (headless Chromium, driven by Playwright), from the start of navigation
until a marker element is visible: a measure of when a visitor sees the content, whatever renders it. browl renders on
the server, and OLS4 in the browser from API calls, so timing only the server would favor browl.

browl puts an entity's own content and its usage on separate tabs, and OLS4 puts both on one page. So the two are
timed separately, to show where each approach is faster:

| Metric | browl | OLS4 |
| --- | --- | --- |
| **Overview ready** | The page's Overview panel is shown. | The entity's own section (its annotations and axioms) is shown. |
| **Usage ready, direct** | The Usage tab's own URL is shown, with its first page of axioms. | The "Related from" section is shown, on the same page load. |
| **Usage ready, from the Overview** | The Usage tab is clicked once the Overview is ready, and its panel replaces the Overview's. Reported as the swap alone, and as Overview ready plus the swap. | Not applicable: the usage is already on the page. |
| **Tree ready** | The hierarchy column is shown. | The class tree is shown. |
| **Usage count shown** | The Usage tab's label shows its count, which loads after the page. | Not applicable. |

- **What counts as shown.** A section is ready when its first screen of content is visible, not when every part of it
  has loaded. browl shows the first 50 axioms of an entity's usage, and OLS4 fetches every page of "Related from"
  before showing it; the results record how much each one shows by then.
- **Deferred work is timed, not hidden.** Content either tool loads after the page, such as browl's Usage count and
  OLS4's tree, is timed as its own metric, so deferring work doesn't make a page look faster than it is.
- **Cold and warm.** Cold is the first view of each page after the stacks start; warm repeats the same pages. browl
  has no page cache yet (P-21), so its warm figures reflect only the store's and the operating system's caches, and
  are the baseline for measuring the cache's effect.
- **One visitor and many.** Each page is timed with one browser alone, then with others loading pages at the same
  time.
- **Same entities.** Both tools load the same classes: S-5a's hub classes and a random sample from a fixed seed.

### Server times

The same entities' HTTP responses are also timed without a browser: browl's whole page as `scripts/benchmark_queries.py`
times it, and the API calls OLS4's page makes, as S-5a's `pageload.py` does. Together with the browser times, these
split each page's time between the server and the browser.

### Search times

Autocomplete and the full search results page, timed over HTTP for the same queries in both tools, as
[`BENCHMARKS.md`](BENCHMARKS.md) times browl's: every two-letter query from a fixed set of letters, and random
three-letter queries.

### Results

So far: **Uberon** (1.17 million triples) and **RadLex** (0.67 million), on an Apple M3 Pro with Docker Desktop's VM
at 12 CPUs and 7.65 GiB, each stack alone; browl at `a777f5a` with its default settings, OLS4 at `972777b` with its
own. Times are p50 / p95 in milliseconds over 200 classes per ontology (5 hubs and 195 at random).

#### One visitor

**Entity pages in a browser:**

| Metric | Tool | Uberon, cold | Uberon, warm | RadLex, cold | RadLex, warm |
| --- | --- | --- | --- | --- | --- |
| Overview ready | browl | 42 / 66 | 42 / 53 | 30 / 52 | 30 / 47 |
| | OLS4 | 99 / 345 | 93 / 346 | 73 / 83 | 73 / 83 |
| Usage ready, direct | browl | 31 / 74 | 31 / 65 | 31 / 55 | 30 / 49 |
| | OLS4 | 127 / 367 | 115 / 370 | 95 / 100 | 94 / 100 |
| Usage ready, from the Overview: swap | browl | 14 / 49 | 14 / 48 | 15 / 32 | 14 / 34 |
| … Overview + swap | browl | 57 / 107 | 56 / 102 | 49 / 85 | 45 / 76 |
| Tree ready | browl | 42 / 66 | 42 / 53 | 30 / 52 | 30 / 47 |
| | OLS4 | 197 / 828 | 181 / 617 | 116 / 131 | 115 / 131 |
| Usage count shown | browl | 61 / 86 | 60 / 77 | 48 / 76 | 47 / 65 |

- **How much usage is shown:** browl's Usage tab shows its first page, up to 50 axioms; OLS4's "Related from" shows
  all its entities, up to 104 among the Uberon classes (6 API pages) and 403 among RadLex's (21).
- **OLS4's tree is slow or never finishes for some classes:** 6 of the 200 Uberon classes (3%) took over 10 s or
  never showed the class's node, in every pass, and are left out of its tree figures. UBERON_0004390's tree renders
  54,866 nodes in 18.9 s; for UBERON_1200281 the browser was still busy after several minutes. Reproduced without the
  measuring script. None of RadLex's did.
- browl's tree is in the page's HTML, so it's ready with the Overview.

**Server times** (one client; a page is all its requests: browl's HTML, Usage count and Usage panel; OLS4's API calls,
with its browser's parallelism), cold / warm p50: Uberon, browl 23 / 20, OLS4 53 / 50; RadLex, browl 23 / 20, OLS4
30 / 27.

**Search** (BENCHMARKS.md's queries, one client, first run after a cold start):

| | Autocomplete, 421 queries | Three-letter queries only, 300 | Full search, 121 |
| --- | --- | --- | --- |
| browl, Uberon | 27 / 30 | 27 / 30 | 31 / 38 |
| OLS4, Uberon | 2 / 19 | 2 / 6 | 9 / 34 |
| browl, RadLex | 15 / 19 | 15 / 17 | 16 / 20 |
| OLS4, RadLex | 3 / 15 | 3 / 5 | 6 / 51 |

OLS4's search box asks for suggestions only from three characters, after a 300 ms pause; its times are its API's, as it
renders results in the browser.

#### Under load

browl hasn't been tuned for many visitors yet ([#278](https://github.com/jclerman/browl/issues/278)); these are the
baseline. With 16 other clients loading whole pages at the same time, warm (p50 / p95):

| | Overview ready, Uberon | Usage ready, direct, Uberon | Overview ready, RadLex | Usage ready, direct, RadLex |
| --- | --- | --- | --- | --- |
| browl | 273 / 383 | 271 / 461 | 207 / 281 | 232 / 347 |
| OLS4 | 136 / 436 | 166 / 485 | 101 / 138 | 126 / 180 |

**Throughput by number of clients** (pages/s; 30 s at each level, nothing else running, no errors in either):

| Clients | 1 | 2 | 4 | 8 | 16 | 32 |
| --- | --- | --- | --- | --- | --- | --- |
| browl, Uberon | 42 | 61 | 61 | 56 | 52 | 50 |
| OLS4, Uberon | 17 | 32 | 62 | 82 | 96 | 91 |
| browl, RadLex | 52 | 81 | 82 | 74 | 67 | 66 |
| OLS4, RadLex | 36 | 71 | 126 | 167 | 182 | 169 |

A browl page is three requests rendered on the server; an OLS4 page is eight or more API calls, rendered in the
browser. OLS4's default setup caps PostgreSQL at 10 connections (its dataload's `max_connections`) while its backend's
pool asks for up to 30, so from 16 clients PostgreSQL refuses connections; requests wait for one of the 10 rather than
fail.

## Resource requirements

So far, **Uberon** and **RadLex**, measured as above.

| | browl | OLS4 |
| --- | --- | --- |
| Load, file to serving, Uberon | 25.7 s and 25.9 s: upload 0.5, imports 1.8–2.0, store 5.5–5.7, pre-caching 17.5 s | 79–83 s dataload (three runs), then 8.8 s from `compose up` to serving |
| … RadLex | 19.5 s and 20.2 s: upload 0.3, imports 1.2–1.3, store 4.4–5.1, pre-caching 13.3 s | 79 s dataload, then 8.8 s |
| … after serving starts | Usage table built in 7.2 s (Uberon), 4.7 s (RadLex) | — |
| Disk, as served, Uberon | 285 MB: store 178, derived data 88, Usage table 19 | 290 MB of PostgreSQL |
| … RadLex | 247 MB: store 103, derived data 130, Usage table 14 | 358 MB of PostgreSQL |
| Disk, besides | the upload's copy (92 MB Uberon, 51 MB RadLex) | PostgreSQL's archive and the text-tagger database (108 MB Uberon, 131 MB RadLex); 2.1–2.2 GB of Nextflow work files during the load |
| Memory, idle after a restart | 0.97 GiB Uberon, 0.95 GiB RadLex: app 555, Fuseki 343–363, sandbox 73 MiB | 0.66 GiB Uberon, 0.73 GiB RadLex: backend 510–560, PostgreSQL 100–122, frontend 63 MiB |
| … idle straight after the load | 1.8–1.9 GiB (the app and Fuseki keep what the load used) | — |
| Memory during the load, peak | 1.8–1.9 GiB in all | 3.9 GiB sampled; `rdf2json` peaked at 3.4–3.5 GB |
| Memory, one visitor browsing | 1.0 GiB median, 1.2–1.3 GiB peak | 0.82–0.87 GiB median, 0.92–1.16 GiB peak |
| Memory, 16 clients browsing | 1.4–1.5 GiB (Fuseki 0.64–0.71 GiB, 0.34–0.37 GiB of it anonymous) | 1.5–1.7 GiB median, up to 1.8 GiB (backend up to 1.4 GiB) |

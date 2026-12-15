# Comparisons

How browl compares with other tools for hosting an ontology: EBI's [OLS4](https://github.com/EBISPOT/ols4)
([S-5b](https://github.com/jclerman/browl/issues/56)) and, later, BioPortal on
[OntoPortal](https://ontoportal.org/) ([S-5c](https://github.com/jclerman/browl/issues/277)). It covers features,
speed (loading and in use) and resource requirements. The measurements, and how to rerun them, are in
[`research/S-5/`](../research/S-5/README.md).

> **Draft.** The feature matrix has its rows and grading rules but no grades yet. The summary and the speed and
> resource tables come with S-5b's measurements.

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
- **Checked, not read.** Each grade is checked on the S-5b instances (a page, an API call, a screenshot), not taken from
  documentation alone. Each cell links its evidence in a footnote.
- **Judgment calls are footnoted.** Where a grade could reasonably be one step higher or lower, the footnote says why
  it's the one given.
- **Same ontologies.** Grades come from the S-5b ontologies (Uberon, RadLex, pizza). Where a feature depends on the
  ontology (for example relation trees, which only matter if it has `part_of`), the footnote names the one used.

### Search

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| S1 | Autocomplete | Suggestions as you type, from names and synonyms, ranked with exact matches first. | U-10–U-12 | | | |
| S2 | Word-start matching | A query matches the start of any word in a name, not only the start of the whole name. | U-19 | | | |
| S3 | Search by ID | An exact CURIE or IRI finds its entity first; a partial CURIE completes. | U-21 | | | |
| S4 | Results page with filters | A full results page, filtered by entity type and by the property matched. | U-10, U-47 | | | |
| S5 | Search any annotation property | A visitor can search properties other than names and synonyms, e.g. a cross-reference. | U-47 | | | |
| S6 | Full-text search of definitions | Words in any order and quoted phrases, ranked by relevance, shown apart from name matches. | U-50 | | | |
| S7 | Typo tolerance | A misspelled query still finds the entity. | U-20 (Later) | | | |
| S8 | Semantic search | Finds entities by meaning, e.g. from text embeddings, not only by matching text. | OLS4 | | | |

### Entity pages

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| E1 | Entity at its own IRI | An entity's page is at the URL its IRI implies, so the IRI resolves to its page. | U-2, U-13 | | | |
| E2 | Every entity kind has pages | Classes, object, data and annotation properties, and named individuals each have pages. | U-2, U-18 | | | |
| E3 | Annotations | Every annotation value is shown, with language tags, and each property named once. | U-30, U-32 | | | |
| E4 | Axiom annotations | Annotations on an annotation or axiom (e.g. a synonym's source) are shown with it. | U-35 | | | |
| E5 | Logical axioms | Every logical axiom on the entity is shown, in a standard syntax, with every entity in it linked. | U-3, U-4 | | | |
| E6 | Class definitions | Equivalence definitions, general class axioms and disjointness are shown, not only `SubClassOf`. | U-3, U-26 | | | |
| E7 | Usage | Every axiom in which another entity refers to this one, grouped by that entity, with paging. | U-26 | | | |
| E8 | Class members | A class page lists the named individuals asserted (or inferred) to be its members. | U-18 | | | |
| E9 | Deprecation | Deprecated entities are marked on their pages and in trees and search, with their replacement linked. | U-46 | | | |
| E10 | Linked mentions in text | Entity IDs mentioned in definitions and comments link to those entities. | U-53 (Later) | | | |
| E11 | Similar entities | A class page lists similar classes. | U-41 (Later) | | | |
| E12 | RDF per entity | An entity's URL returns RDF (e.g. Turtle) when asked for it. | U-23 (Later) | | | |
| E13 | Ontology home page | The ontology's metadata, imports, counts, and how it was reasoned over. | U-1 | | | |

### Hierarchies and navigation

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| H1 | Class tree | A browsable subclass tree that loads children on demand, with child and descendant counts. | U-7, U-8 | | | |
| H2 | Property trees | Browsable trees for object, data and annotation properties. | U-7 | | | |
| H3 | Position on the entity page | An entity's page shows its ancestors and children, for every parent it has. | U-45 | | | |
| H4 | Equivalent classes | Equivalent classes appear once in the tree, and each one's page links the others. | U-9 | | | |
| H5 | Relation trees | A tree along an object property such as `part_of`, including parents from equivalence definitions. | U-38 (Later) | | | |
| H6 | Graph view | A visual graph of an entity's neighborhood. | OLS4 | | | |
| H7 | Individuals list | A list of every named individual, by name. | U-18 | | | |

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
| O6 | Serving during a reload | The site keeps serving while a new version loads. | U-16 | | | |
| O7 | Admin sign-in | Admin pages require sign-in; browsing doesn't. | A-1, A-7 | | | |
| O8 | Hosted at its own IRIs | The site can be served at the ontology's own base URL. | O-2 | | | |
| O9 | Several ontologies per site | One deployment serves several ontologies. | A-9 (Later), OLS4 | | | |
| O10 | License | The tool's license. Descriptive, not graded. | — | | | |

### Out of scope

Features of OLS4 and BioPortal that serve many ontologies at once, listed so the matrix's scope is clear. They aren't
graded.

- Mappings between ontologies (e.g. OxO, SSSOM).
- Searching across ontologies, and listing or filtering a catalog of them.
- Recommending ontologies for a text (BioPortal's Recommender).
- Visitor accounts, notes and change requests on terms.

## Speed

To come with S-5b: page loads in a browser (cold and warm, single-user and under load), the same pages' server
times, search and autocomplete. browl has no page cache yet (P-21), so its warm figures are the baseline for measuring
the cache's effect.

## Resource requirements

To come with S-5b: load time from file to serving, disk, and memory idle, during the load and under load.

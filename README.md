# OWL-Browse

![browl](browl/static/browl-wordmark.svg)

OWL-Browse (`browl`) hosts an OWL ontology as a browsable website. Every declared entity gets its own page, at a URL
implied by its IRI.

**Status:** usable, but short of v1. What's left is tracked in the implementation plan in
[`docs/DESIGN.md`](docs/DESIGN.md#3-implementation-plan).

## Features

For people browsing the ontology (no account needed):

- **A page for every entity**: every declared class, property and named individual, at a URL implied by its IRI, so
  an ontology can use the site as its IRIs' home. Each page shows the entity's annotations, grouped by property, with
  annotations on annotations; and its logical axioms in Manchester syntax, color-coded and broken across lines by
  their structure. Every entity mentioned is a link to its page.
- **Usage**: a tab listing the axioms in which other entities refer to this one, grouped by the entity that states
  them, with a count, in pages.
- **Hierarchies**: collapsible, keyboard-navigable trees for classes and for each kind of property, with counts of each
  node's children and of all its descendants. Each entity page has a local tree of its ancestors and children.
- **Individuals**: a list of every named individual, with its types, and on each class a tab of its direct
  individuals.
- **Autocomplete search**, fast even on large ontologies: suggestions as you type, from labels, IDs and synonyms,
  matching the start of any word and ignoring case and accents. A suggestion found through a synonym shows the
  synonym and the entity's name. An Advanced search page lists every result, with filters by entity type and
  annotation property, optionally including values entailed through sub-properties.
- **The home page**: the ontology's IRI, version, annotations, imports, prefixes, entity and axiom counts, and the
  reasoner applied.

For admins and programs:

- **Loading an ontology**: upload RDF/XML, Turtle or OWL Functional Syntax, optionally gzipped, optionally classified
  first with the [ELK](https://github.com/liveontologies/elk-reasoner) or
  [HermiT](https://github.com/owlcs/hermit-reasoner) reasoner. The ontology's imports are fetched and served beside
  it. A status page follows each load stage by stage; small ontologies load in seconds, and NCBITaxon (2.6 million
  classes) in minutes.
- **Sign-in with Google** for admins, who manage the list of admins in the UI.
- **A JSON API** serving what the pages show, with interactive docs, and API tokens that admins create and revoke.

For operators:

- **Docker Compose or Kubernetes**: three containers, with the reasoner in a sandbox that has no network.

## Screenshots

Autocomplete on [RadLex](https://www.rsna.org/practice-tools/data-tools-and-standards/radlex-radiology-lexicon) (48,000
classes): "kid" matches labels (kidney, kidney mass, …) and synonyms (*kidney stone* → renal calculus).

![Suggestions for "kid" on RadLex: seven classes whose labels start with kidney, then three found by a synonym, each shown as the synonym, in italics, then an arrow and the class's name: kidney lobes → set of kidney lobes, kidney stone → renal calculus, kidney cortex → cortex of kidney](docs/screenshots/autocomplete-radlex.png)

*RadLex® is © the Radiological Society of North America (RSNA), and is shown under the
[RadLex License 2.1](https://www.rsna.org/uploadedFiles/RSNA/Content/Informatics/RadLex_License_Agreement_and_Terms_of_Use_V2_Final.pdf).
browl isn't affiliated with or endorsed by RSNA.*

The rest are from a small demo ontology. The [user's guide](docs/manual/user.md) and
[admin's guide](docs/manual/admin.md) have more.

An entity page: its local hierarchy, annotations and logical axioms.

![The page of the class "dog": its hierarchy column on the left, then its annotations (labels in three languages, a cross-reference, a definition with its source, synonyms) and its logical axioms](docs/manual/screenshots/entity-overview.png)

The class tree, with counts of children and descendants.

![The class tree, with living thing, animal, pet, vertebrate and mammal open, each node with its counts of children and descendants](docs/manual/screenshots/tree.png)

Advanced search, with its filters.

![The Advanced search page for "dog": filters by entity type, property and values on the left, results on the right](docs/manual/screenshots/search-results.png)

## Performance and footprint

browl is light enough for a small VM: one site serves RadLex from a 2-core, 4 GB Linode it shares with other
services, peaking near 3 GB during a load.

Measured on RadLex 4.5-dev (48,000 classes, 666,000 triples, a 52 MB RDF/XML file), without a reasoner, on a Mac
laptop's Docker VM, end to end over HTTP:

| | |
| --- | --- |
| Memory, idle, with RadLex loaded | About 1.6 GiB in all: the app 850 MiB (with its three render workers), Fuseki 700 MiB, the sandbox 40 MiB |
| CPU, idle | Under 1% |
| Loading, upload to serving | 20 s: 5 s building the triple store, 12 s computing names, hierarchy counts and the search index |
| Autocomplete, 421 queries of 2–3 letters | 15 ms at the median, 17 ms at p95 |
| Advanced search results, 121 queries | 16 ms at the median, 20 ms at p95 |
| Entity page, first view (uncached), 400 classes | 13 ms at the median, 24 ms at p95, 82 ms at most |

At larger scale ([design doc](docs/DESIGN.md)): Uberon loads in 7 s and NCBITaxon (2.6 million classes) in about 4–5
minutes; Fuseki needs only about 500 MiB of heap for NCBITaxon. ELK classifies Uberon in 13 s within 1 GB, and
NCBITaxon in about 6.5 minutes with a 16 GB heap. The [operator's guide](docs/manual/operator.md#requirements) has
the requirements in full.

## Architecture

- A Python web app ([FastAPI](https://github.com/fastapi/fastapi), Jinja2 templates, htmx), with no front-end build
  step.
- The ontology is stored in [Apache Jena Fuseki](https://jena.apache.org/documentation/fuseki2/) (TDB2) and queried
  with SPARQL when a page is requested.
- Manchester syntax is rendered by the [OWLAPI](https://github.com/owlcs/owlapi), through
  [JPype](https://github.com/jpype-project/jpype), in a pool of render worker processes, so one slow page can't stall
  the site.
- Reasoning runs [ROBOT](https://github.com/ontodev/robot) as a separate process, with time and memory limits, in a
  sandbox container with no network and none of the app's other files.
- Data that needs the whole ontology (names, hierarchy counts, the search index) is computed once per load and stored in
  SQLite.
- Deployed with Docker Compose, as three containers: the app, Fuseki and the sandbox.

## Documentation

The [manual](docs/manual/MANUAL.md) has a part for each kind of reader: [operators](docs/manual/operator.md), who
deploy browl (with Docker Compose or [Kubernetes](docs/manual/kubernetes.md)); [admins](docs/manual/admin.md), who
load the ontology; and [users](docs/manual/user.md), who browse it.

## Development

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the tools you need and how to set up, and
[`AGENTS.md`](AGENTS.md) for coding agents.

## License

browl is licensed under the [Apache License 2.0](LICENSE). Redistributions and derivative works must carry the
attribution in [`NOTICE`](NOTICE) (section 4(d) of the license).

## Citing browl

If you use browl in your work, please cite it: [`CITATION.cff`](CITATION.cff) has the details, and GitHub's "Cite this
repository" button formats them.

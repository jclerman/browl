# OWL-Browse (browl)

![browl][browl/static/browl-wordmark.svg]

[![PyPI][pypi-badge]][pypi] [![Python versions][python-badge]][pypi] [![CI][ci-badge]][ci]
[![Coverage][coverage-badge]][coverage] [![License][license-badge]][LICENSE]

OWL-Browse (`browl`) gives an OWL ontology a home on the web, for people, programs and AI assistants. Every entity gets
a page for people and RDF for programs, at its own IRI if browl is hosted at the ontology's domain, or otherwise at a URL
implied by its IRI. AI assistants, such as chat apps and coding agents, can search and read the ontology through a
built-in MCP server. browl loads ontologies of millions of entities in minutes, and serves their pages in milliseconds.

## Key features

- **IRIs that resolve**: If you host browl at your ontology's own domain, its IRIs lead to its pages, so the site can be
  the primary way you share the ontology. Programs that ask the same URLs for RDF get Turtle, RDF/XML, N-Triples or
  JSON-LD, and the ontology's IRI gives them the whole ontology, as `owl:imports` expects.
- **Your ontology in AI assistants, through MCP**: Connect a chat app or coding agent that supports
  [MCP](https://modelcontextprotocol.io/) (Model Context Protocol), and ask in your own words, such as "what are the
  parts of the heart?" or "which terms does this report mention?" The assistant looks up the answer in the ontology
  itself, and can link each entity to its page ([Using an AI assistant][docs/manual/user.md#using-an-ai-assistant]).
- **Very large ontologies, loaded fast**: Without a reasoner, small ontologies load in seconds, and NCBITaxon (3 million
  classes, 24 million triples) in about 10 minutes. Its entity pages then take about 20 ms at the median, and serving
  it takes about 4 GiB of memory ([Performance and footprint](#performance-and-footprint)).
- **The logic, not just the labels**: Each entity's logical axioms are shown in Manchester syntax, laid out by their
  structure, with every entity in them linked. Other entities' axioms that refer to it are listed on a Usage tab.
- **Autocomplete search**: By name, synonym, CURIE or IRI, or in any other annotation property, with configurable
  filters.
- **One ontology, several ways in**: Web pages, RDF, downloads of the whole ontology, a documented JSON API, and an MCP
  server.
- **Easy to run yourself**: Try it on your own ontology with one command; deploy it via Docker Compose or Kubernetes.
- **Optional reasoning**: An ontology can be served exactly as is, or browl can run the ELK or HermiT reasoner while
  loading it, and serve the inferred axioms and hierarchy too.

## Try it

With [Docker](https://docs.docker.com/get-started/get-docker/) and [pipx](https://pipx.pypa.io/) installed:

```sh
pipx install browl
browl demo
```

`browl demo` runs browl on your computer only, with a small demo ontology, and opens it in your browser; `browl demo
FILE` loads your own ontology instead, and `browl demo --down` removes the demo. [Trying
browl][docs/manual/operator.md#trying-browl] has more, and the rest of the operator's guide covers deploying browl with
`browl up`.

The demo includes the MCP server, at `http://127.0.0.1:8765/_browl/mcp`, and needs no API token. To try it, add that
address as an HTTP MCP server in a coding agent or another AI assistant that runs on your computer.

## Standing on the shoulders of giants

browl relies on the work of others in the semantic web community. Key functionality (storing and querying RDF, parsing
OWL, and reasoning over it) is delivered by these open-source projects, and we're deeply grateful to the people who
created and maintain them:

- **[Apache Jena](https://jena.apache.org/)**, with its **Fuseki** server and TDB2 store, holds the ontology and answers
  the SPARQL queries behind browl's pages. It's much of why browl can load and serve millions of entities so quickly.
- **[The OWL API](https://github.com/owlcs/owlapi)** turns RDF into the OWL axioms that browl shows, and reads OWL
  Functional Syntax ([paper](https://doi.org/10.3233/SW-2011-0025)).
- **[ROBOT](https://robot.obolibrary.org/)** runs the reasoners and writes the classified ontology
  ([paper](https://doi.org/10.1186/s12859-019-3002-3)).
- **[ELK](https://github.com/liveontologies/elk-reasoner)** classifies even very large ontologies in the OWL 2 EL
  profile in minutes ([paper](https://doi.org/10.1007/s10817-013-9296-3)).
- **[HermiT](https://github.com/owlcs/hermit-reasoner)** brings complete reasoning over OWL 2 DL
  ([paper](https://doi.org/10.1007/s10817-014-9305-1)).

If browl is useful in your research, please consider citing the tools it relies on, too.

## Features in detail

For people browsing the ontology (no account needed):

- **A page for every entity**: every declared class, property and named individual, and every annotation property the
  ontology uses, declared or not. Each page shows the entity's annotations, grouped by property, and its
  logical axioms, color-coded and broken across lines by their structure. Annotations on an annotation or axiom, such as
  a definition's source, are shown with it. Deprecated entities are struck through wherever they're named.
- **Usage**: a tab listing the axioms in which other entities refer to this one, grouped by the entity that states
  them, with a count, paginated.
- **Hierarchies**: collapsible, keyboard-navigable trees for classes and for each kind of property, with counts of each
  node's children and of all its descendants, and of each property's usages, with optional bars to compare them. A
  tree's address keeps the nodes you opened, to bookmark or share. Each entity page has a local tree of its ancestors
  and children.
- **Individuals**: a list of every named individual, with its types, and on each class a tab of its direct
  individuals.
- **Autocomplete search**: suggestions as you type, from names, IDs and synonyms, matching the start of any word and
  ignoring case and accents. A suggestion found through a synonym shows the synonym and the entity's name. An Advanced
  search page lists every result, with filters by entity type, annotation property and deprecation, optionally including
  the values of sub-properties.
- **The home page**: the ontology's IRI, version, annotations, imports, prefixes, entity and axiom counts, and the
  reasoner applied.
- **Downloads**: the ontology as served and as uploaded, with SHA-256 checksums, in four RDF formats, and each entity's
  own RDF.

For admins and programs:

- **Loading an ontology**: upload RDF/XML, Turtle or OWL Functional Syntax, optionally gzipped, optionally classified
  first with the [ELK](https://github.com/liveontologies/elk-reasoner) or
  [HermiT](https://github.com/owlcs/hermit-reasoner) reasoner. The ontology's imports are fetched and served beside it.
  By default, the site keeps serving the current ontology until the new one is ready. A status page follows each load
  stage by stage, and can cancel it.
- **A JSON API** serving what the pages show, with interactive docs. It also lists all entities, or those of one type,
  to the end. API tokens are read-only or, for admins, read/write. Users create and revoke their own, and admins also
  create them for users and services.
- **An MCP server** for AI assistants, with read-only tools to search the ontology, read an entity's annotations and
  axioms, browse the hierarchies, find where an entity is used, list individuals, and find the entities that a text
  mentions. Users connect an assistant by signing in, or with an API token, and every site has a page that documents its
  tools.
- **Sign-in with Google** for admins, who manage the users and their roles in the UI, and for users of the API and the
  MCP server.
- **Backup and restore** of a whole deployment, with `browl backup` and `browl restore`.

## Screenshots

Autocomplete on [RadLex](https://www.rsna.org/practice-tools/data-tools-and-standards/radlex-radiology-lexicon) (48,000
classes): "kid" matches labels (kidney, kidney mass, …) and synonyms (*kidney stone* → renal calculus).

![Suggestions for "kid" on RadLex: seven classes whose labels start with kidney, then three found by a synonym, each shown as the synonym, in italics, then an arrow and the class's name: kidney lobes → set of kidney lobes, kidney stone → renal calculus, kidney cortex → cortex of kidney][docs/screenshots/autocomplete-radlex.png]

*RadLex® is © the Radiological Society of North America (RSNA), all rights reserved, and is shown under the
[RadLex License 2.1](https://www.rsna.org/uploadedFiles/RSNA/Content/Informatics/RadLex_License_Agreement_and_Terms_of_Use_V2_Final.pdf),
on an "as is" basis, without warranties of any kind. browl isn't affiliated with or endorsed by RSNA.*

The rest are from a small demo ontology. The [user's guide][docs/manual/user.md] and
[admin's guide][docs/manual/admin.md] have more.

An entity page: its local hierarchy, annotations and logical axioms.

![The page of the class "dog": its hierarchy column on the left, then its annotations (labels in three languages, a cross-reference, a definition with its source, synonyms) and its logical axioms][docs/manual/screenshots/entity-overview.png]

The class tree, with counts of children and descendants.

![The class tree, with living thing, animal, pet, vertebrate and mammal open, each node with its counts of children and descendants][docs/manual/screenshots/tree.png]

Advanced search, with its filters.

![The Advanced search page for "dog": filters by entity type, property and values on the left, results on the right][docs/manual/screenshots/search-results.png]

## Performance and footprint

browl scales well. NCBITaxon has 36× RadLex's triples (24 million against 0.67 million) and 63× its classes, yet
hosting it takes about 2.6× the memory: about 4 GiB in all, against 1.5 GiB. Its autocomplete answers in about 10 ms at
the median, against 16 ms on RadLex, and an entity page in about 20 ms, against 15 ms. That's with each container
limited to 2 cores of an Apple M3 Pro, measured end to end over HTTP on the first queries after a load.

A smaller ontology fits a small VM: one site serves RadLex from a 2-core, 4 GB Linode shared with other services, with
smaller heaps than the defaults, swap, and no reasoner.

[Benchmarks][docs/BENCHMARKS.md] has the full figures, including load times and disk use, and how they were measured.
The [operator's guide][docs/manual/operator.md#requirements] has the requirements.

## Architecture

- A Python web app ([FastAPI](https://github.com/fastapi/fastapi), Jinja2 templates, htmx), with no front-end build
  step.
- The ontology is stored in [Apache Jena Fuseki](https://jena.apache.org/documentation/fuseki2/) (TDB2) and queried
  with SPARQL when a page is requested.
- Each page's axioms are parsed by the [OWL API](https://github.com/owlcs/owlapi), through
  [JPype](https://github.com/jpype-project/jpype), and written in Manchester syntax by browl, in a pool of render worker
  processes, so one slow page can't stall the site.
- Reasoning runs [ROBOT](https://github.com/ontodev/robot) as a separate process, with time and memory limits, in a
  sandbox container with no network (on Kubernetes, if the cluster enforces NetworkPolicy) and none of the app's other
  files.
- Data that needs the whole ontology (names, hierarchy counts, the search index) is computed once per load and stored in
  SQLite.
- Deployed as three containers, the app, Fuseki and the sandbox: with Docker Compose, or on Kubernetes from the
  [Kubernetes guide][docs/manual/kubernetes.md]'s example manifests. Each release's images are published to GitHub's
  container registry for amd64 and arm64, with build attestations
  ([Using the published images][docs/manual/operator.md#using-the-published-images]), or Compose builds them from
  source.

## Documentation

The [manual][docs/manual/MANUAL.md] has a part for each kind of reader: [operators][docs/manual/operator.md], who
deploy browl (with Docker Compose or [Kubernetes][docs/manual/kubernetes.md]); [admins][docs/manual/admin.md], who
load the ontology; and [users][docs/manual/user.md], who browse it.

## Development

See [`CONTRIBUTING.md`][CONTRIBUTING.md] for the tools you need and how to set up, and
[`AGENTS.md`][AGENTS.md] for coding agents. [`docs/DESIGN.md`][docs/DESIGN.md] has the design and its reasons.

## License

browl is licensed under the [Apache License 2.0][LICENSE]. Redistributions and derivative works must carry the
attribution in [`NOTICE`][NOTICE] (section 4(d) of the license).

## Citing browl

If you use browl in your work, please cite it: [`CITATION.cff`][CITATION.cff] has the details, and GitHub's "Cite this
repository" button formats them.

<!-- Absolute, so they work on PyPI; a release's build points them at its tag (pyproject.toml). -->

[browl/static/browl-wordmark.svg]: https://raw.githubusercontent.com/jclerman/browl/main/browl/static/browl-wordmark.svg
[docs/DESIGN.md]: https://github.com/jclerman/browl/blob/main/docs/DESIGN.md
[docs/screenshots/autocomplete-radlex.png]: https://raw.githubusercontent.com/jclerman/browl/main/docs/screenshots/autocomplete-radlex.png
[docs/manual/user.md]: https://github.com/jclerman/browl/blob/main/docs/manual/user.md
[docs/manual/user.md#using-an-ai-assistant]: https://github.com/jclerman/browl/blob/main/docs/manual/user.md#using-an-ai-assistant
[docs/manual/admin.md]: https://github.com/jclerman/browl/blob/main/docs/manual/admin.md
[docs/manual/screenshots/entity-overview.png]: https://raw.githubusercontent.com/jclerman/browl/main/docs/manual/screenshots/entity-overview.png
[docs/manual/screenshots/tree.png]: https://raw.githubusercontent.com/jclerman/browl/main/docs/manual/screenshots/tree.png
[docs/manual/screenshots/search-results.png]: https://raw.githubusercontent.com/jclerman/browl/main/docs/manual/screenshots/search-results.png
[docs/BENCHMARKS.md]: https://github.com/jclerman/browl/blob/main/docs/BENCHMARKS.md
[docs/manual/operator.md#requirements]: https://github.com/jclerman/browl/blob/main/docs/manual/operator.md#requirements
[docs/manual/kubernetes.md]: https://github.com/jclerman/browl/blob/main/docs/manual/kubernetes.md
[docs/manual/operator.md#using-the-published-images]: https://github.com/jclerman/browl/blob/main/docs/manual/operator.md#using-the-published-images
[docs/manual/MANUAL.md]: https://github.com/jclerman/browl/blob/main/docs/manual/MANUAL.md
[docs/manual/operator.md]: https://github.com/jclerman/browl/blob/main/docs/manual/operator.md
[docs/manual/operator.md#trying-browl]: https://github.com/jclerman/browl/blob/main/docs/manual/operator.md#trying-browl
[CONTRIBUTING.md]: https://github.com/jclerman/browl/blob/main/CONTRIBUTING.md
[AGENTS.md]: https://github.com/jclerman/browl/blob/main/AGENTS.md
[LICENSE]: https://github.com/jclerman/browl/blob/main/LICENSE
[NOTICE]: https://github.com/jclerman/browl/blob/main/NOTICE
[CITATION.cff]: https://github.com/jclerman/browl/blob/main/CITATION.cff

<!-- The badges: images served live, so they show the current state even on an older release's PyPI page. -->

[pypi-badge]: https://img.shields.io/pypi/v/browl
[python-badge]: https://img.shields.io/pypi/pyversions/browl
[license-badge]: https://img.shields.io/pypi/l/browl
[pypi]: https://pypi.org/project/browl/
[ci-badge]: https://github.com/jclerman/browl/actions/workflows/ci.yml/badge.svg?branch=main
[ci]: https://github.com/jclerman/browl/actions/workflows/ci.yml?query=branch%3Amain
[coverage-badge]: https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/jclerman/browl/python-coverage-comment-action-data/endpoint.json
[coverage]: https://htmlpreview.github.io/?https://github.com/jclerman/browl/blob/python-coverage-comment-action-data/htmlcov/index.html

# browl Design

browl (OWL-Browse) hosts an OWL ontology as a browsable website. Every declared entity gets its own page at a URL
implied by its IRI.

> **Status:** draft. References like _(Q1d)_ point to the question log in `claude/DESIGN-SESSION-STATUS.md`. They are
> temporary, so decisions can be traced and the two documents audited against each other. They will be removed once this
> document is the sole source of truth.
>
> Decisions made after the question log supersede parts of it. They are marked _(post-log)_ or with the spike that
> settled them:
>
> - **The OWLAPI renders Manchester syntax** (supersedes Q6's tentative decision to write our own renderer).
> - **Fuseki/TDB2 holds the ontology and is queried on demand** ([S-4](../research/S-4/README.md)). This supersedes an
>   interim decision to drop Fuseki and hold the whole ontology in an in-process OWLAPI, which S-3 showed takes about
>   70 s to become ready after every restart at NCBITaxon scale. Fuseki also provides the RDFS entailment of Q7.

**Contents:**

1. [Requirements](#1-requirements)
2. [Technical Spec](#2-technical-spec)
3. [Implementation Plan](#3-implementation-plan)

---

## 1. Requirements

Requirements have stable IDs so plan items and tests can refer to them. The prefix gives the persona: **U** (User),
**A** (Admin), **O** (Operator), **N** (non-functional). An API user's requirements are among the
User's. Each one is marked **v1** or **Later**.

### 1.1 Personas

| Persona | Who they are |
| --- | --- |
| **User** | Anyone browsing the ontology. Anonymous; no sign-in. |
| **API user** | A technical consumer: a person or a program that reads the ontology through the JSON API. Given access by an admin; can't change anything on the site but their own API tokens. In browl's pages and code, this is the role **User** (`browl.enums.Role.USER`), the one everyone an admin adds has unless they're made an admin. _(P-72)_ |
| **Admin** | Signs in to load or replace the ontology, choose reasoning, and manage who else has access, and as what. |
| **Operator** | Deploys and configures the service: base URL, limits, authentication, storage. |

### 1.2 User requirements

| Requirement | Priority |
| --- | --- |
| **U-1** · The ontology home page shows the ontology's metadata: title, ontology IRI, version (IRI, else `owl:versionInfo`), annotations, imports, entity and triple counts, and whether a reasoner was applied and which one. Imports that couldn't be loaded are listed in a prominent warning (in red), with why. Its key information is in view when it opens, long lists folded (U-58). _(Q7c; P-8)_ | v1 |
| **U-2** · Every declared entity except a datatype (U-52), and every annotation property the ontology uses, declared or not (U-55), has a page at a URL implied by its IRI (see [2.3](#23-iri--url-mapping)). The ontology itself counts as a declared entity, and its page is the home page. No other entity-specific pages exist. _(Q1, Q2a; U-55 added used annotation properties)_ | v1 |
| **U-3** · An entity page shows its immediate parents, its annotation values, and its logical axioms in Manchester syntax. | v1 |
| **U-4** · Every entity mentioned on any page is a link to that entity's page. | v1 |
| **U-5** · Each entity page shows its full IRI near the top, in a collapsed (fold-away) section, plus its CURIE when one exists. _(Q18b)_ | v1 |
| **U-6** · Entity names in links and page titles use the same display name, chosen by the ranking in [2.7](#27-display-names). _(Q18)_ | v1 |
| **U-7** · Collapsible hierarchy trees, one each for classes, object properties, data properties and annotation properties. Each node shows its number of immediate children and of all descendants. Children load when a node is expanded. _(Q20)_ | v1 |
| **U-8** · Descendant counts count each distinct descendant once per ancestor. A class with two parents counts under both; in a "diamond" it counts once under the shared ancestor. _(Q19, Q19a)_ | v1 |
| **U-9** · Equivalent classes appear as one node in the trees and are counted once. Each equivalent IRI keeps its own page, which links to the others. _(Q19, Q19b)_ | v1 |
| **U-10** · Autocomplete search over all entities. Results can be filtered by entity type and by which name annotation properties to search, using either direct values only or also values entailed under RDFS (sub-properties). | v1 |
| **U-11** · Autocomplete matches from the start of the whole value, ignoring case and accents. _(Q8)_ | v1 |
| **U-12** · Autocomplete ranks exact matches first, then values of earlier properties in the configured name list, then more-preferred languages, then shorter values. _(Q9, Q10)_ | v1 |
| **U-13** · Hash IRIs (`…/onto#Foo`) are supported: visiting the hash IRI's URL shows that entity. _(Q2)_ | v1 |
| **U-14** · A URL that isn't a declared entity shows "not found". That includes the bare part of a hash IRI before the `#`, unless it is the ontology IRI. _(Q2a)_ | v1 |
| **U-15** · If `http://` and `https://` forms of the same IRI are both declared, their shared URL shows a page for choosing between them. _(Q1a)_ | v1 |
| **U-16** · While a new ontology is being loaded, the site keeps serving the current one, and it still does if the load fails. An admin can let it stop serving the current one during a load, for when there isn't room for both. With no ontology to serve, the site shows a "loading" page while one is being loaded, and a "not available" page otherwise. _(Q14a, amended by P-86)_ | v1 |
| **U-17** · Pages work without JavaScript, except for hash IRIs, which need it. Trees and autocomplete are keyboard-accessible. _(Q20)_ | v1 |
| **U-26** · Each entity page has a **Usage** tab (inspired by Protégé's), not shown by default: the axioms in which other entities refer to this entity (logical axioms, annotation assertions whose value is this entity, and, for a property, the assertions that use it), rendered in Manchester syntax, grouped by referring entity and sorted by its display name, with a total count of axioms and paging (next, previous, go to page). Axioms with no single subject (general class axioms, `DisjointClasses(A, B, C)`) are on the Overview tab of every class they mention, not in its Usage tab; a property's Usage tab lists those that mention it, in a group of their own. | v1 |
| **U-27** · A persistent navigation bar on every page links to the ontology home page, the search, the tree page for each entity type with a hierarchy, and the list of individuals (U-18). | v1 |
| **U-28** · Page-specific content is organized in tabs within the page (e.g. an entity's Overview and Usage; for classes, Individuals). The tabs are visually distinct from the navigation bar. | v1 |
| **U-29** · The layout makes good use of space and is as readable as possible without looking harsh. | v1 |
| **U-30** · An entity's Overview tab shows annotations in one panel and logical axioms in another. For a given window size, each panel has the same position and size on every entity page, whatever the entity's content, and scrolls within itself, independently of the other. | v1 |
| **U-31** · Property pages show the property's domains and ranges, if any, in the logical-axioms panel. | v1 |
| **U-32** · The panels are compact: each annotation value or axiom takes one line, wrapping only when it doesn't fit; an axiom with more than one set of parentheses is instead broken across lines by its structure (P-37). A property with several values (e.g. 10 synonyms) is named once, with one line per value, each with a bullet (P-91). | v1 |
| **U-44** · A one-page view of an entity page, labeled "Scroll as one page": all of its content in one page scroll, with no panel scrolling on its own. Used for printing and on small screens (phones, short windows), and on demand with a toggle. | v1 |
| **U-45** · An entity page shows where the entity sits in its hierarchy, in a column beside its tabs, which folds away and can be widened: its ancestors as one merged tree, each drawn once, with its direct children below it, and its siblings on request. A punned IRI gets a tree for each hierarchy it's in. | v1 |
| **U-46** · Deprecated entities (`owl:deprecated true`) are struck through wherever pages name them: in the hierarchy trees and the hierarchy column, in links (U-4) and in search results, with a text equivalent for screen readers. An entity page's header marks a deprecated entity with a badge, and search ranks deprecated entities after the others that match as well (2.6). _(P-39 settled the wider use)_ | v1 |
| **U-62** · The property trees and the hierarchy column can show how many usages each property has: those its Usage tab (U-26) counts, except property axioms (sub-property, equivalent, disjoint and inverse properties, domains and ranges), and its own only, not its sub-properties'. A property with none has no count, and isn't flagged as unused. Off by default, at a visitor's choice, remembered in their browser. _(P-74)_ | v1 |
| **U-19** · Autocomplete also matches from the start of any word, ranked after matches from the start of the whole value. _(Q8; was Later; P-41)_ | v1 |
| **U-47** · Search can cover every annotation property with literal values in the served ontology, not only the name properties. By default it searches the name properties and synonyms, and others when chosen. The full results page lists the properties the ontology has, with their value counts, to filter by. _(P-42)_ | v1 |
| **U-48** · A visitor's search filters can be kept in their browser, when they ask, and the navigation bar's search box then uses them, showing that it's filtered and offering to clear the filters. _(P-43)_ | v1 |
| **U-50** · Prose properties (definitions, comments, notes) can be searched by full text: a value matches if it has every query word, in any order, and every quoted phrase, its words adjacent and in order; matches rank by relevance. They're searched when chosen on the full results page, which shows their hits apart from name matches. _(P-46)_ | v1 |
| **U-18** · Named individuals have pages, found by search (with a "Named individual" type filter) and from a list of all individuals by name, which the navigation bar links. Each class page with members lists them, the named individuals with a type assertion naming it (asserted, or inferred where a reasoner ran), in an Individuals tab, with paging; its subclasses' members aren't listed. _(Q17; was Later; P-47, P-48)_ | v1 |
| **U-35** · Axiom annotations (e.g. cross-references on a synonym or definition) are shown with the annotation value or axiom they annotate, on its line: on the Overview's panels and on every line of the Usage tab. _(was Later; P-49)_ | v1 |
| **U-55** · Every annotation property the ontology or its imports use (in an annotation assertion, an axiom annotation or an annotation of the ontology itself, or at either end of a sub-property axiom) is an entity, with a page, its Usage tab, and a place in the annotation-property list, whether or not it's declared. An undeclared property's kind is the one the OWLAPI would give it: logical evidence elsewhere, such as a restriction on it, makes it an object or data property, with no page as an annotation property. OWL 2's built-in annotation properties (`rdfs:label`, `rdfs:comment`, `owl:versionInfo`, …) need no declaration, so they're never flagged. Any other undeclared one, which OWL 2 DL requires to be declared, is marked undeclared on its page and in the list, and loading warns about it, after a reasoning run too. Unused built-ins get no page. The home page's annotation-property count includes the used built-ins and leaves out the undeclared others. _(P-51)_ | v1 |
| **U-21** · Search matches entities by their CURIE or IRI, always, in the autocomplete and on the results page: an exact CURIE (expanded with the site's prefixes, [2.7](#27-display-names); a prefix in the wrong case is taken if only one prefix matches it) or IRI finds its entity first, and a partial CURIE (`GO:0008`, `rdfs:com`) completes. Submitting one that names exactly one entity opens its page. _(Q12 had it optional and off by default; replaced, P-52)_ | v1 |
| **U-58** · Long lists are folded, on the home page and entity pages: an annotation property with many values, the home page's prefixes and its imports show their first few, then a disclosure that names how many more there are and opens the rest. A short list isn't folded, nor is a list that would hide only one or two; imports that couldn't be loaded never are. Folded values stay in the page, so the JSON API, and find-in-page in browsers that search closed disclosures, see them all, and the disclosure works without JavaScript. _(Found on Uberon, with dozens of contributors and hundreds of prefixes; P-57)_ | v1 |
| **U-37** · The served ontology (after reasoning, if a reasoner ran) can be downloaded from the home page and from a stable URL, as can each other version of it its load kept: the file as uploaded, an OWL Functional Syntax upload converted to Turtle, and the reasoned ontology. Each version can be downloaded gzipped too, and a client that accepts gzip gets it gzipped. Imports aren't bundled. _(was Later; found by S-5b; P-61)_ | v1 |
| **U-23** · Content negotiation: an entity URL returns the entity's RDF (Turtle, RDF/XML, N-Triples or JSON-LD) when asked for it with the HTTP `Accept` header, and its page links its RDF in each format, to download; the ontology's IRI returns the whole ontology. _(Q4; was Later; found by S-5b; P-65)_ | v1 |
| **U-49** · A visitor can choose the order in which properties rank search results, in place of the name properties' order. _(P-42 makes it possible)_ | Later |
| **U-51** · A view of the individuals organized by their direct types, beside U-18's flat list. | Later |
| **U-52** · Declared datatypes have pages, with their annotations and definitions (`DatatypeDefinition`), and are listed from the navigation bar, so no declared entity lacks a page. _(Q17 skipped them for v1)_ | Later |
| **U-53** · Prose annotation values (definitions, comments, notes: U-50's prose properties) link the entities they mention: by ID, CURIE or IRI (e.g. `HP:0001250`, `UBERON_0000948`), and, unless a setting turns it off, by name: a label, a synonym or another name-like value, but by default not a broad, narrow or related synonym. They're found when the page is requested. A mention that names several entities offers a choice among them, and an entity's own names aren't linked on its page. Deprecated entities aren't linked, unless a setting turns that on. | v1 |
| **U-54** · The API (U-42) finds the entity mentions in text a client sends, with the same matching as U-53's links, and by other name-like properties' values too (e.g. broad synonyms) if the client asks: each mention's span as an offset and length in the text as sent, so a client can mark it up without searching the text again, how it matched (ID, CURIE, IRI or name) and the entities it names, with their IRIs, CURIEs, display names and page URLs, and for a match by name, each entity's names that matched, as the ontology has them, with their properties (e.g. label or synonym), languages and confidence, and whether they're only stop words. | v1 |
| **U-20** · Autocomplete tolerates typos. _(Q8)_ | Later |
| **U-22** · Imported entities can link out to their real IRI where it is hosted. _(Q3)_ | Later |
| **U-24** · Optionally hide results in less-preferred languages entirely. _(Q10)_ | Later |
| **U-25** · Optional ranking by entity importance, only if it adds little complexity. _(Q9)_ | Later |
| **U-33** · An annotation property with many values shows them in multiple columns where the page width allows. | Later |
| **U-34** · The Usage tab (U-26) can be filtered by axiom type (SubClass Of, Equivalent To, domain or range, annotation value, …) and by property. | Later |
| **U-36** · A read-only SPARQL endpoint over the served ontology, with a query time limit. | Later |
| **U-38** · Relation trees: besides the subclass tree, a tree for each configured object property (O-12), e.g. `part_of`. A class's parents in it are the classes `D` in its `SubClassOf(P some D)` axioms, including those implied by its equivalence definitions. Counts follow U-8. | Later |
| **U-39** · Where a reasoner ran, inferred parents and axioms are marked as inferred, on entity pages, in the Usage tab and in the trees. | Later |
| **U-40** · An inferred parent or axiom has a "Why?" link that shows its explanation: the asserted axioms that entail it, in Manchester syntax. | Later |
| **U-41** · Each class page can list similar classes, ranked by similarity computed from the ontology's structure (graph embeddings of its axioms and hierarchies), at least as an option alongside any similarity from label text. | Later |
| **U-42** · The main content of the pages is also available as JSON from a read-only API: an entity's header, annotations, logical axioms, direct parents and children, and Usage, plus search and the ontology's metadata. It returns the same data the pages show, from the same functions (see [2.13](#213-url-space-for-the-services-own-pages)). It also lists every entity, or those of one or more types, by name, to the end, optionally only those whose name has a word that starts with some text, or by deprecation, with the exact number in the list; the Advanced search page shows these lists too, without datatypes. _(P-60)_ It lists the properties search covers too. _(P-82)_ Where Usage gives only some of a subject's usages, it says so, and one subject's can be paged through to the end. _(P-79)_ | v1 |
| **U-59** · An API user can call every read-only route of the API (U-42), but no admin route. They sign in with Google, and create and revoke their own API tokens, which are read-only. _(P-72)_ | v1 |
| **U-60** · Anyone, or any program, refused by the API can find out how to get access: a public page gives the API's address and docs, how to send a token, and the viewer's own next step. Every page's navigation bar, the API's docs and its refusals lead there. _(P-75)_ | v1 |
| **U-61** · AI assistants can search and read the ontology through MCP, the Model Context Protocol, with read-only tools and the same access as the API (U-42, U-59). Without a token, an assistant can connect and learn how to get one. A public page documents the tools. _(P-76)_ | v1 |
| **U-63** · A user can connect an AI assistant to the MCP endpoint (U-61) by signing in to browl and approving it, without handling a token: before using a tool, or when a tool first needs it. Users see their connected assistants, and can disconnect them. _(P-92)_ | v1 |
| **U-65** · A search, on the site, by the API (U-42) or by an AI assistant (U-61), can find the names that have all its words in any order, so that "lung lobe" finds "lobe of lung". _(P-94)_ | v1 |
| **U-66** · Everyone with access finds their API tokens and connected AI assistants (U-59, U-63) the same way, whether or not they're an admin: by the navigation bar's "API" link, then a tab. Admins also have the same page as a tab of the admin pages. _(P-95)_ | v1 |
| **U-56** · The hierarchy trees and the hierarchy column can hide deprecated entities (U-46), at a visitor's choice. _(P-39 left it Later)_ | Later |
| **U-57** · Search can be filtered by deprecation (U-46): only current entities, or only deprecated ones, on the Advanced search page, in the search box's suggestions and in the API. With a filter by type or deprecation, the page also lists entities without a search term. _(P-39's review, P-84)_ | v1 |
| **U-43** · Ontology diff: show how two versions of an ontology differ, with each change in its local graph context. A new area of work, with its own requirements and open questions in [ONTOLOGY-DIFF.md](ONTOLOGY-DIFF.md). | Later |

### 1.3 Admin requirements

| Requirement | Priority |
| --- | --- |
| **A-1** · Admins sign in with a Google account. Only admin pages, and the tokens page (U-59, U-66), need sign-in. _(Q16)_ | v1 |
| **A-2** · An admin can upload an ontology in RDF/XML, Turtle or OWL Functional Syntax (`.ofn`), each optionally gzipped (`.ttl.gz`; P-29a). OWL/XML is not required. _(Q15)_ | v1 |
| **A-3** · When uploading, an admin chooses no reasoner, ELK, or HermiT. _(Q7c)_ | v1 |
| **A-4** · Uploading replaces the current ontology. One ontology is served at a time. _(Q14)_ | v1 |
| **A-5** · The upload page shows the current stage: uploading, reasoning, loading, pre-caching, ready. _(Q7b)_ | v1 |
| **A-6** · If a stage fails, the upload page says which stage failed and why. For a reasoner failure caused by a limit, it says which limit (time or memory) was hit, where possible. _(Q7)_ | v1 |
| **A-7** · Admins can add and remove admins by email address, and make a user an admin, or an admin a user, in place. The seed admins (O-6) can't be changed or removed through the UI. _(Q16a; P-72)_ | v1 |
| **A-8** · Detailed logs for each stage, inline or on a linked page. _(Q7b)_ | Later |
| **A-10** · An admin can cancel a running load, rebuild or background build (such as P-27c's usage table), e.g. if it's taking too long. A canceled load leaves the ontology being served as it was, unless it was told to stop serving that one and has begun to store its triples, when it's already deleted. After a canceled rebuild, the site serves nothing until a restart or a new upload. | v1 |
| **A-11** · An admin can change, for the served ontology, the name properties and their order, the language ranking, which annotation properties search indexes, which of them are prose (U-50) and which it searches by default (U-47), choosing from the properties and languages the ontology has. The change applies without reloading the ontology, while the site keeps serving the current pages until it's ready. _(P-44)_ | v1 |
| **A-14** · Admins can add and remove users who aren't admins (§1.1's API users) by email address, in the same list. Removing one ends their access, and their tokens', at once. _(P-72)_ | v1 |
| **A-15** · Admins can issue read-only service tokens, for services, which have no account to sign in with, and any admin can see and revoke them. An admin's own tokens are read-only too, unless they choose read/write, which only an admin can have. Wherever a token is listed, its type is shown. _(P-72)_ | v1 |
| **A-16** · An admin, or a script with an admin's read/write API token, can add an API user and create a read-only token for them, so they needn't sign in to get one. The token is the user's: they can see and revoke it, and it ends with their access. An admin sees everyone's tokens, and can revoke any user's, but not another admin's. _(P-73)_ | v1 |
| **A-9** · Several ontologies loaded and ready to serve. Whether one or many are served at a time is to be decided. _(Q14)_ | Later |

### 1.4 Operator requirements

| Requirement | Priority |
| --- | --- |
| **O-1** · The service starts with one command (`make up`). It runs as three containers: the app, Fuseki, and the sandbox that runs ROBOT (P-30). Each release's images are published (GHCR), so it can also run without building them (#239), from the compose file packaged with browl, which runs the images of its own version (#240), with the `browl` command (`browl up`, `browl demo`; #241). _(S-4; was a single container)_ | v1 |
| **O-2** · `BASE_URL` (where the service is served) is set per deployment. IRIs under it get their native paths. _(Q1c)_ | v1 |
| **O-3** · The reserved prefix for the service's own pages is configurable, defaults to `_browl`, and must start with `_`. _(Q1d)_ | v1 |
| **O-4** · The ordered list of name annotation properties (default: `rdfs:label` first) is configurable and is used for both display names and search. _(Q18a)_ | v1 |
| **O-5** · The language ranking is configurable. Untagged values rank last by default; their position can be set explicitly in the ranking. _(Q10, Q10a)_ | v1 |
| **O-6** · Google OAuth client settings and a seed list of admin email addresses are configurable. _(Q16, Q16a)_ | v1 |
| **O-7** · A development mode turns authentication off. It must be enabled explicitly and is never the default. _(Q16)_ | v1 |
| **O-8** · Reasoner time and memory limits are configurable. _(Q7)_ | v1 |
| **O-9** · Data that must survive restarts (the loaded ontology, derived data, the users and their roles, the API tokens) lives on mounted volumes. _(Q16a)_ | v1 |
| **O-10** · The page cache size is configurable, in pages (default 2,000) and in MiB (default 64). _(Q13)_ | v1 |
| **O-11** · Extra CURIE prefix mappings are configurable and override the ontology's own and the built-in ones. _(Q18b)_ | v1 |
| **O-13** · The name properties, the language ranking (O-4, O-5) and the properties search leaves out (U-47) set in the environment are defaults. An admin's changes (A-11) override them for the ontology they were made for, by its IRI, and survive restarts. Ideally they're also kept for later uploads of the same ontology IRI; P-44 may leave that for later. _(P-44)_ | v1 |
| **O-14** · Whom to ask for API access, an email address or a URL, is configurable, and shown publicly. Without it, no contact is shown, and admins' addresses never are. _(P-75)_ | v1 |
| **O-12** · The object properties that get relation trees (U-38) are configurable. | Later |

### 1.5 Non-functional requirements

| Requirement | Priority |
| --- | --- |
| **N-1** · Scale: millions of entities with several annotations each, and also about 10K entities with 10–20 annotations each. _(Q5)_ | v1 |
| **N-2** · Autocomplete responds fast enough for type-ahead. Proposed target: p95 under 100 ms server-side at N-1 scale. | v1 |
| **N-3** · An uncached entity page renders fast. Proposed target: p95 under 300 ms at N-1 scale, so a small cache is enough. _(Q13)_ | v1 |
| **N-4** · Nothing that needs the whole ontology (closures, counts, the search index) is computed per request. _(Q5)_ | v1 |
| **N-5** · The search engine sits behind an interface, so replacing it changes only that module. _(Q11)_ | v1 |
| **N-6** · One page can't make the site unresponsive: work on a page's ontology content has a deadline, and past it only that page's panel fails. | Later |

---

## 2. Technical Spec

Tooling and code conventions are in [`CODING-STANDARDS.md`](CODING-STANDARDS.md).

### 2.1 Architecture overview

```text
                             browser
                                │  HTML (Jinja) + htmx
                                ▼
   ┌─ app container ────────────────────────────────────┐
   │  browl app (FastAPI, one worker process)           │
   │  - routing / IRI map     - load pipeline job       │
   │  - page rendering        - search shim             │
   │  - SPARQL client                                   │
   │                                                    │
   │  ┌──────────────────────────────────────────────┐  │
   │  │ render workers (RENDER_WORKERS processes),   │  │
   │  │ each with its own JVM (JPype, robot.jar):    │  │
   │  │ the OWLAPI parses the triples fetched for    │  │
   │  │ one panel; the worker converts them to nodes │  │
   │  └──────────────────────────────────────────────┘  │
   │  ┌──────────────────────────────────────────────┐  │
   │  │ search workers (SEARCH_WORKERS processes):   │  │
   │  │ searches of several words in any order       │  │
   │  └──────────────────────────────────────────────┘  │
   │  subprocesses: Jena's TDB2 loader, riot            │
   └──────┬───────────────────────┬─────────────────────┘
          │ SPARQL and admin      │ tool runs over a Unix
          │ protocol (HTTP)       │ socket (sandbox volume)
          ▼                       ▼
   ┌─ fuseki container ───┐  ┌─ sandbox container ──────┐
   │ Fuseki, TDB2 store:  │  │ app's image, no network, │
   │ the loaded ontology  │  │ read-only file system:   │
   │                      │  │ ROBOT (reasoning),       │
   │                      │  │ OFN lister               │
   └──────────────────────┘  └──────────────────────────┘

   named volume   holds                                            mounted by
   data           DATA_DIR: job state, users, derived SQLite       app
                  (aggregates, search index)
   jobs           DATA_DIR/uploads: the current job's files        app; sandbox (read-only
                  and the tools' outbox/                           but for outbox/)
   fuseki         FUSEKI_BASE: registered datasets, TDB2 stores    fuseki, app (the loader)
   sandbox        the runner's socket                              app, sandbox
```

- **Fuseki with a TDB2 store** holds the loaded ontology, in its own container. The store persists on disk, so after a
  restart Fuseki is ready in under a second, whatever the ontology's size. Entity pages query it when requested: an
  entity's own triples, its children, its references; 2–4 ms per query on NCBITaxon
  ([S-4 findings](../research/S-4/README.md)).
- **Derived SQLite database** holds whatever needs the whole ontology, computed once per load from a few bulk SPARQL
  queries: entity list, display names, hierarchy edges and counts, RDFS-entailed name values, hash prefixes, equivalence
  groups, prefixes and the search index. _(Q5, N-4)_
- **The OWLAPI in render workers' JVMs** (Isolating page work, below), reached through JPype from the classes in
  `robot.jar`, parses the triples fetched for a page's panel, which browl converts to nodes and renders in Manchester
  syntax. For each panel it parses only the triples fetched for that entity, so it needs a small heap and no
  whole-ontology load ([2.8](#28-entity-pages)). _(post-log)_ Each worker starts its JVM on its main thread: started
  from another thread, JPype's shutdown hangs at exit. It starts with `-Xrs`, which leaves signals to Python (P-4). The
  web process starts no JVM (P-35). A fragment's imports are kept as declarations but never loaded: each fragment's
  OWLAPI manager has one ontology factory, which refuses to load any document but the fragment, so no import's IRI is
  ever opened, however the triple is written (P-4).
- **ROBOT as a subprocess** runs the optional reasoning, in its own JVM so time and memory limits can be enforced and a
  runaway run killed; in the Compose deployment, in the sandbox container (2.4, P-30). Jena's TDB2 loader also runs as
  a subprocess, building the store for each load. _(Q7c)_ So does a Python process that builds the trie of names
  (2.5, The mentions' trie).
- **One server worker process.** Concurrency comes from async request handling: SPARQL calls use an async HTTP client,
  OWLAPI calls run in render workers (Isolating page work, below), and the searches that are mostly Python in search
  workers ([2.6](#26-search), Any order). Before P-35 they ran on one thread of the web
  process: parallel threads gave no extra throughput, because each render alternates Java and Python work, and
  Python's GIL serializes the Python part ([S-1 findings](../research/S-1/README.md)).
- **Isolating page work** (N-6, P-35): a page's ontology content can be crafted, and in one worker process a slow
  render would stall every request, since Python can't stop a running thread. So rendering (the Overview's axioms, the
  Usage tab's, and the API routes that return them) runs in a pool of render workers, killable subprocesses with a
  deadline (`browl.render`, `browl.render_worker`), and the web process starts no JVM. Decided from measurements on
  Uberon and HPO, in the app's image with the Linode's 2 CPUs and 4 GB ([P-35 findings](../research/P-35/README.md)):
  - **The pool:** three worker processes (`RENDER_WORKERS`), each with its own JVM, started on its main thread, each
    running one render at a time. A worker gets a panel's fetched triples, parses them, converts them to nodes and sorts
    them by their Manchester text, and returns the nodes. The web process validates them, and renders their tokens and
    lines (linear in the reply, which is capped) and the frame's sections, whose order needs the derived database's
    names. That rendering stays in the web process by choice: it grows only with the reply, which the cap bounds, and
    moving it into the worker would mean reworking frames and templates to carry those names. The pool is browl's own
    (`RenderPool`, on `browl.worker_pool.WorkerPool`, which the search workers' pool shares): `ProcessPoolExecutor`
    breaks the whole pool when one of its processes is killed. The app starts it
    at startup, and waits until its workers are ready. A worker runs Python isolated (`python -I`), so neither the
    working directory nor `PYTHONPATH` is on its path, and on Linux the kernel kills it if the web process ends
    (`PR_SET_PDEATHSIG`), so one stuck in Java doesn't outlive it; the pool waits for every worker it killed when it
    closes.
  - **Replies** cross as JSON in length-prefixed frames over the worker's pipes, validated into the Pydantic models in
    the web process, never pickled, at most three times the input limit (`REPLY_SIZE_FACTOR`, 12 MB at the default):
    a reply measured at most 2.3 times its input's size. A worker parses crafted content, and a compromised one must
    not run code in the web process, which holds the session and OIDC secrets. A reply that isn't valid, isn't the kind
    asked for (or a Usage page's reply not for its subjects), or is too large fails the panel and counts as a failure
    (below); an invalid or oversized one also replaces the worker. The models stop at the first error in each list
    (`browl.owl.FirstErrorOnly`), as Pydantic's error for each item cost 1.9 GB for an invalid 10 MB reply, and the
    error logged gives only the count and the first; a reply over 1 MB is validated in a thread, which holds the event
    loop for a fraction of the time (Pydantic holds the GIL in stretches). A worker's text, such as a failed render's
    message, is logged quoted and cut short, so it can't forge log lines.
  - **Environment:** a worker starts with a scrubbed environment, only what Python and Java need (`PATH`,
    `JAVA_HOME`, the locale, `TMPDIR`), so no app secret is in its environment; its JVM's options and heap come as
    arguments. It never loads the app's settings (it imports `browl.settings`, through `browl.names`, but builds no
    `Settings`). That keeps secrets out of its environment only: a worker runs as the web process's user, in its
    container, so a compromised one could read `DATA_DIR` (the session key, `state.sqlite3`'s tables), write there, and
    open sockets. On Linux the web process makes itself undumpable at startup (`PR_SET_DUMPABLE`), so a worker can't
    read its memory or its `/proc/<pid>/environ` (the OIDC secret), nor trace it; that also turns off its core dumps
    and debuggers' attaching. Running workers as another user without `/data`, or in the sandbox container's posture,
    is #232. Still, this is narrower than before P-35, when the web process parsed the content itself.
  - **Deadlines,** per panel: a panel waits at most 1 s for a free worker (`RENDER_WAIT_S`), then at most 3 s for its
    render (`RENDER_DEADLINE_S`), so at most 4 s; a page with two rendered panels can wait longer. Past the render's
    deadline the worker is killed and replaced; so is a worker whose render is cancelled, as it may be mid-render.
    Either way only that panel fails, with its short generic message (an API route, its error response), logged with
    the entity's IRI. Requests for one key (below) at once share one render, which a request cancelled, as by a client
    gone, leaves to the others; a render all its requests left runs on, to its reply or its deadline, its reply unused.
    The waits are asyncio's, so they never block the event loop. The slowest real render measured took under 60 ms.
  - **Failure record** (`FailureRecord`): the web process counts failures by `(generation, IRI, panel)`, a Usage
    panel's key including its page (its number, size, and usages per subject or one subject). A worker out of heap on
    the input (exit code 3) marks the key failed at once; a render past its deadline, or a worker dying any other way
    while rendering it (the kernel's OOM killer, a JVM crash), or a bad reply, marks it failed the second time, so one
    deadline missed under CPU contention isn't enough. A failed key gets its panel's message without using a worker.
    Waiting past 1 s for a free worker is never recorded, as it says nothing about the page, nor is a free worker found
    ended, which is replaced. Requests for a key at once share its render, so they cost one worker and one strike, and a
    crafted panel two replacements per load however many request it together. The Overview's fragment without its
    annotations, read again when the one with them fails, by the OWLAPI or by losing its worker, has a key of its own,
    so a crafted annotation hides only the annotations. The record holds one generation's keys, so it's bounded by the
    ontology's entities and panels; the page cache's eviction and `PAGE_CACHE_SIZE` don't affect it. A load clears it
    (the first key of the newer generation does; a late strike of an older one, from a render begun before the load, is
    ignored), and so does the admin route that clears the page cache (2.13).
  - **Input limit:** a render's input, its fragments' N-Triples, is at most 4 MB (`RENDER_MAX_BYTES`), over ten times
    the largest in Uberon or HPO (350 KB). The CONSTRUCTs whose results go to a worker are capped at it, so the web
    process never holds up to `CONSTRUCT_MAX_BYTES`; annotations that take it past are left out first ("annotations
    left out"), even when it's their IRIs' types that do; the Overview's queries count together, as do a Usage page's
    fragments. A larger input gets the "too many axioms" note without using a worker, so needs no failure record.
  - **A worker's JVM:** a 64 MB heap (`RENDER_WORKER_HEAP`), the Serial collector, the C1 compiler only
    (`-XX:TieredStopAtLevel=1 -XX:ReservedCodeCacheSize=32m -Xss512k`) and `-XX:+ExitOnOutOfMemoryError`, so running
    out of heap fails that panel and replaces the worker; also `-Xrs` and the proxy options that keep ROBOT off the
    network (2.4). Every real input renders even at 16 MB, but garbage collection slows it below 32 MB; 64 MB runs at
    full speed and holds an input at the limit. Workers settle at about 210–230 MB of RSS; one past
    `RENDER_WORKER_MAX_RSS` (300 MB) after its render is replaced, since what a large render took isn't given back.
    The settings require it to be at least 192 MB above `RENDER_WORKER_HEAP` (`MIN_RSS_OVER_HEAP`), a worker's memory
    besides its heap with some room, so a worker isn't replaced after every render. The web process reads a worker's
    RSS from `/proc` (`ps` elsewhere, in development, within 5 s).
  - **Crossing the process boundary** adds 0.3 ms to a real panel's render at the median, 1.2 ms at p95 and 11 ms at
    most, over every real input above; of that, the web process's own work (the request's JSON and the reply's
    validation) is under 1 ms at p95. A whole render through the pool takes 13 ms at p95 and 37 ms at most, and
    synthetic inputs at browl's limits about 200 ms (55 ms of it the boundary), so pages still meet N-3.
  - **Replacing a worker** takes about 1.1 s from killing it until its replacement is ready, using 1.4 s of CPU; it's
    ready at 157 MB. Replacements have no cap: the failure record limits each crafted panel to two replacements per
    load. An ontology with many slow entities could still keep the pool replacing workers, and other panels would get
    "no worker free"; a site-wide replacement budget would fail healthy pages too, so there's none on purpose, as
    ontologies come from admins (or the imports they fetch). A worker that fails to start is retried every second.
  - **Light imports:** a worker imports only its entry module and the modules that parse and convert
    (`browl.render_worker`, `browl.axioms`, `browl.usage_axioms`, `browl.owl`, `browl.owlapi`), held to an allowlist
    by `tests/test_worker_imports.py`; the `browl.precache` package's `__init__` imports none of its modules, which
    saves each worker about 36 MB and 0.65 s. `browl.axioms` still holds the Overview's fetching (`browl.fuseki`,
    `httpx2`, about 2 MB), which a worker imports but doesn't use.

  Code that handles ontology content per page follows the same lines:
  - Write it as a function from plain data (fetched triples, IRIs) to Pydantic models, with no request, database
    handle or global state, so it runs in a worker, as `entity_axioms` and `usage_axioms` do; give its request and
    reply models to `browl.render_worker`.
  - Keep work that grows with ontology content in those functions, not in templates or route code, and keep it
    linear-time. Templates only render the models' tokens, and no regex parses ontology text (2.8): one only finds
    characters to encode (`visible_iri`, 2.9).
  - Reach Java only in a worker, through a `browl.render.Renderer`.
- **Owlready2 is not used.** _(Q6)_

#### Data and persistence

In the Compose deployment everything browl keeps is on four named volumes (O-9), `browl_data`, `browl_jobs`,
`browl_fuseki` and `browl_sandbox` for the Compose project `browl`. Named volumes survive `docker compose restart`,
`down` and image rebuilds; `down -v` (or `docker volume rm`) deletes them. Nothing is kept in an image, and the
containers' own file systems hold only what's lost harmlessly (last row).

| Data | Path in the container | Held by | Mounted by | Authoritative? Losing it costs |
| --- | --- | --- | --- | --- |
| Job state: generation numbers, the latest job's stage, reason, imports, triple counts, the ontology file's prefixes, and the SHA-256 of each file kept to download | `DATA_DIR/state.sqlite3` (`/data`) | `data` volume | app | Authoritative. Lost, the site shows no ontology until an admin uploads again; Fuseki's store is then orphaned, and replaced by the next load (2.4) |
| Job lock (`flock`) | `DATA_DIR/job.lock` | `data` volume | app | No; recreated |
| Users added in the UI, and their roles (`account` table, [2.11](#211-authentication-and-admins)) | `DATA_DIR/state.sqlite3` | `data` volume | app | Authoritative. Lost, only the seed admins remain, and must add the others again (P-23, P-72) |
| When each account last signed out (`sign_out` table, [2.11](#211-authentication-and-admins)) | `DATA_DIR/state.sqlite3` | `data` volume | app | Authoritative. Lost, sessions signed out in the last 12 hours, on other devices or copied, work again until they expire |
| The key that signs session cookies ([2.11](#211-authentication-and-admins)) | `DATA_DIR/session.key` | `data` volume | app | No: made again at the next start. Lost, everyone signed in is signed out; emptied or cut short, startup fails until it's deleted |
| Derived database: whole-ontology data and the ontology's `meta` row ([2.5](#25-derived-data-pre-caching)) | `DATA_DIR/derived/{generation}.sqlite3` | `data` volume | app | No: rebuilt from Fuseki's store. Lost, the next start rebuilds it, with the site on "loading" meanwhile (2.4) |
| Usage tables: every usage of every entity, in the Usage tab's order ([2.5](#25-derived-data-pre-caching)) | `DATA_DIR/usages/{generation}.sqlite3` | `data` volume | app | No: rebuilt from Fuseki's store and the derived database. Lost, the next start builds it again in the background, with the largest entities' Usage tabs on "Preparing…" meanwhile |
| The served load's files, and a running job's: the upload, fetched imports, `catalog.xml`, converted and reasoned ontology, and the gzipped copies of the plain ones that downloads write (`downloads/`, 2.4) | `DATA_DIR/uploads/{generation}/` | `jobs` volume | app (read-write: writes them all, moving the tools' outputs in from `outbox/`); sandbox (read-only) | No, but the ready generation's upload, converted and reasoned ontology are served as downloads (U-37); nothing else reads them once the job ends, and they're deleted once the load isn't served (2.4, Replacing the served load). Lost, downloads are 404 until the next load; the gzipped copies are written again when next asked for |
| The tools' outputs as they're written: ROBOT's reasoned ontology, the OFN conversion's Turtle and imports listing (P-64) | `DATA_DIR/uploads/outbox/` | `jobs` volume | sandbox (read-write, a subpath mount: the only place it writes); app (empties it, never removes it); `jobs-init` (creates it) | No: empty between runs; each tool stage and each upload empties it. Lost, `jobs-init` makes it again at the next `up` |
| Registered datasets and their TDB2 stores | `FUSEKI_BASE` (`/fuseki`): `configuration/`, `databases/gen-N` | `fuseki` volume | fuseki; app, whose loader builds each store there | The served ontology; rebuilt only by uploading the ontology again. Lost, pages fail until an admin does |
| The sandbox runner's socket | `/sandbox/runner.sock` | `sandbox` volume | sandbox (creates it), app (connects) | No; recreated when the runner starts |
| JVM perf data and crash logs, logs | sandbox: `/tmp`; app, fuseki: their writable layer; logs to stdout | sandbox: a 256 MB tmpfs; else the container | | No. The tmpfs is emptied on every restart; the rest, and Docker's logs, go when the container is removed (`down`, or recreated after a rebuild) |

Nothing is written to the host's file system directly: the services have no bind mounts and the app never gets the
Docker socket. The volumes live in Docker's data root (on Docker Desktop, inside its VM), so host backups don't cover
them, but `browl backup` does (2.12); Compose reads only `.env` from the host. Development and tests differ: `make test`
downloads `robot.jar` and Jena's tools to `.cache/` in the checkout, and Playwright's headless Chromium to Playwright's
own cache; tests point `DATA_DIR` at pytest's temporary directories, and the Fuseki the tests start bind-mounts one as
its base, running as the tests' user. Run outside Compose, the app writes to `/data` and `/fuseki` unless `DATA_DIR` and
`FUSEKI_BASE` are set, and without `SANDBOX_SOCKET`, ROBOT and the OFN lister run beside it, unsandboxed.

### 2.2 Libraries and components

| Concern | Choice | Notes |
| --- | --- | --- |
| Web framework | FastAPI, Uvicorn | |
| Templates | Jinja2 | |
| Front-end behavior | htmx, served from the app's static files (no CDN) | No SPA framework and no front-end build step. _(Q20)_ |
| API docs | Swagger UI (`swagger-ui-dist`), from a CDN at an exact pinned version, checked by Subresource Integrity | The one exception to the no-CDN rule, for `admin/docs` and `api/v1/docs` only ([2.13](#213-url-space-for-the-services-own-pages)). browl's own template (`browl.swagger_ui`) loads the two files with `integrity` hashes kept by version, so a changed CDN file doesn't run on a page an admin may be signed in to. The pages stay exempt from the pages' Content-Security-Policy, for their inline init script: the hashes cover the CDN, `X-Frame-Options` covers framing, and the pages render only browl's own schema. Revisit if they ever render user or ontology data, or if Swagger UI is vendored into `static/`. _(P-5, P-33; #147)_ |
| MCP endpoint | The official `mcp` SDK, 2.x; MIT | Speaks the protocol, its current version and the older ones, and makes the tools' schemas from their Python signatures (2.13, MCP endpoint). Its own auth isn't used, as it covers the whole endpoint, and browl leaves connecting and one tool open. _(P-76)_ |
| Data models | Pydantic | Entities, settings, job state. |
| Configuration | pydantic-settings | Defaults in code; environment variables override. _(Q13)_ |
| Ontology store | Apache Jena Fuseki with TDB2, in its own container | Queried with SPARQL over HTTP. Jena 6 needs Java 21. _(S-4)_ |
| SPARQL client | HTTPX2 (async) | Pydantic's maintained continuation of HTTPX, which Starlette's test client also prefers. Plain SPARQL protocol; results read as TSV, fragments as N-Triples. |
| Parsing results and RDF text | browl's own strict parsers (`browl.rdf`); rdflib in tests only | SPARQL TSV results and N-Triples are parsed as they stream, every cell and line checked, so error text Fuseki appends can't pass (2.14); fragments are pruned with the same N-Triples parser (2.8). rdflib's TSV parser doesn't stream and is slow, and its N-Triples parser accepts comments. pyoxigraph was tried for TSV and not adopted (#265; below the table). Three regex scans stay: `browl.imports`'s `_NT_IMPORT` matches only the lines a byte search finds in ROBOT's multi-GB output, cheaper than any full parse; `browl.prefixes`'s `_TURTLE_DIRECTIVE` reads directives from a file's truncated head, which a full parser rejects; and the load-time check's (2.4, "IRIs" and "Language tags") `_NT_TERMS` finds the IRIs and language tags in all of `riot`'s N-Triples, which a parse of each line would slow. That check, and `browl.rdf.IRI`, validate IRIs with browl's own pattern of RFC 3987's grammar (`browl.iris`), as no package would do: `rfc3987-syntax` took 7.5 ms an IRI, against about 1 µs, and refused valid ones (IPv6 hosts, an emoji in the path); `rfc3987` is GPL; and Pydantic's `AnyUrl` follows the WHATWG URL standard, not RFC 3987, and accepts most invalid IRIs. Queries are filled from templates (`browl.fuseki.NamedQuery.filled`), most of them `.rq` files, and sent after a comment with their name and the prologue, their dataset as protocol parameters (2.4). Otherwise browl only adds a `LIMIT` or wraps a bulk query whole (2.14), so it never edits query text; rdflib can't reliably turn algebra back into query text, and checks the templates in tests. |
| Content negotiation | python-mimeparse (`best_match`), the Falcon project's; MIT | Chooses an entity URL's RDF format or page from `Accept` (2.3), rather than a parser of browl's own. It compares media types as given ([python-mimeparse#55](https://github.com/falconry/python-mimeparse/issues/55)), so browl lowercases the header, and raises on a comma in a quoted parameter (#58), which gets the page. _(P-65)_ |
| Language registry | iana-bcp47; MIT | A copy of IANA's Language Subtag Registry, to look up language tags' languages (2.4, "Language tags"). It has one maintainer, but is small, and only `browl.language_tags` uses it, so it's easy to replace. browl checks the tags' form itself. |
| Manchester rendering | browl's own, in Python, from a typed tree of the axioms the OWLAPI parses (`browl.owl`) | The OWLAPI, from the classes bundled in `robot.jar`, parses per-page fragments; see [2.8](#28-entity-pages). _(post-log; P-15b)_ |
| Python ↔ Java bridge | JPype | One JVM per process, started at app startup. _(post-log)_ |
| Derived store and search (v1) | SQLite (Python standard library), queried in a thread pool | FTS5 later for any-word search. _(Q8, Q11)_ |
| Finding entity names in text | marisa-trie, behind a wrapper (`browl.trie.TokenTrie`); MIT, its C++ library BSD or LGPL | A compact trie, for the names in prose ([3](#later), Entity mentions in prose, which compares it with others). _(P-88)_ |
| Reasoning | ROBOT (Java), as a subprocess | ELK and HermiT. |
| Authentication | Authlib (OpenID Connect with Google), Starlette signed-cookie sessions | |
| Deployment | Docker Compose: `app`, `fuseki` and `sandbox` services, named volumes (2.12) | The app image includes Java 21 (Debian's, cut down by `jlink` to the modules ROBOT, the OWLAPI and Jena use, #266), `robot.jar` and Jena's command-line tools (for the TDB2 loader). _(S-4)_ The cut-down runtime belongs to no Debian package; Docker Scout identifies it as upstream OpenJDK, with its version, from its `release` file, and the image records the Debian package it came from, for reference, in `/opt/java/DEBIAN-PACKAGE`. Each release's images, the app's (also the sandbox's) and Fuseki's, are published to GHCR for amd64 and arm64 (`.github/workflows/release.yml`, #239). The packaged compose file runs them; the repo's builds them (2.12, #240). |
| Browser tests (development only) | Playwright for Python (pytest-playwright), headless Chromium, and WebKit and Firefox (`make test-webkit`, `make test-firefox`, and in CI); axe-core, through axe-playwright-python, which bundles it | Runs the pages' scripts (`static/hash.js`, htmx) and no-JS fallbacks, from pytest; Playwright brings its own driver, so no Node or JS test runner. axe-core checks every page and state against WCAG 2.1 A and AA, offline. _(P-34, P-55)_ |

pyoxigraph 0.5.14 parsed TSV faster than browl's parser but couldn't replace it (#265). Its TSV parser trims whitespace
around cells and accepts doubles with no digits before the exponent (`E1`,
[oxigraph#2109](https://github.com/oxigraph/oxigraph/issues/2109)); its IRI (RFC 3987) and language tag (BCP 47) checks
are stricter than Jena's, which returned IRIs such as `<http://e.org/a#b#c>` (a load refuses those now, 2.4), so browl's
parser had to stay as a fallback anyway; it raised `MemoryError` on long non-ASCII lines, allocating a 16 MiB byte
buffer per line; and its N-Triples parser accepts comments. Instead, `parse_tsv_term` stopped checking each IRI twice:
without escapes, only the scheme is checked beyond the term's pattern (2.4, "IRIs", says why that's enough). On 500,000
rows, browl's parser went from 2.13 s to 1.74 s, against pyoxigraph's 1.28–1.45 s (2.83 s, 2.48 s and 1.89 s with every
row kept in memory), about half the gap. Against `main`, which lacks other changes of #265 too, pre-caching Uberon took
4% less time (medians of three, 16.7 s against 17.4 s) and building its usage table 11% less (7.5 s against 8.4 s). The
pyoxigraph version, with its fallback, took 16.6 s and 7.6 s in an earlier run of the same benchmark, no clear
difference.

### 2.3 IRI → URL mapping

Settings: `BASE_URL` and `RESERVED_PREFIX` (default `_browl`). _(Q1, Q1c, Q1d)_

For an entity's IRI (a declared one's, or a used annotation property's, U-55), in order (`browl.urls.URLMapper`, P-10):

1. **Native:** an `http` or `https` IRI with `BASE_URL`'s host and port, ignoring `http` vs `https`, whose path is under
   `BASE_URL`'s. URL = the IRI's path less `BASE_URL`'s, e.g. `http://example.com/onto/Foo` → `/onto/Foo`.
2. **Proxied:** any other plain `http(s)` IRI (no query string, no port but the scheme's default, no user info, not an
   IP literal host). URL = `/{host}{path}`, e.g. `http://example.org/ONTO/x` → `/example.org/ONTO/x`. The scheme is
   dropped, and the host normalized as `BASE_URL`'s is (below). _(Q1a)_
3. **Fallback:** anything else: `urn:`, `tag:`, query strings (even an empty one), ports, user info, an empty fragment
   (`…/x#`, which a URL can't tell apart from none), a `.` or `..` segment in the URL path, from the IRI's path or from
   a host such as `..` (a browser would resolve it away before sending the request), a native URL path that starts with
   `//` (a browser would read `//evil.com/x` as another host), a host that isn't valid, and IRIs whose native or proxied
   URL would hit the reserved prefix (below). URL = `/{RESERVED_PREFIX}/iri?iri={percent-encoded IRI}`. _(Q1b)_

An empty path counts as `/`, so `http://example.org` and `http://example.org/` share `/example.org/`.

**Comparing IRIs with `BASE_URL`:** `BASE_URL` is stored as a normalized URL (scheme and host lowercased, default port
dropped, a non-ASCII host in its ASCII "punycode" form, non-ASCII path characters percent-encoded). IRIs, which RDF
compares as plain strings, can contain Unicode. So each IRI is mapped to its URL form first (RFC 3987 §3.1), then
compared with `BASE_URL`: scheme and host case-insensitively, the path exactly. The IRI's host is normalized by the same
WHATWG host parsing Pydantic gave `BASE_URL`'s; its path and fragment are percent-encoded as UTF-8 where they have
non-ASCII characters, or ASCII ones any browser escapes, keeping existing percent-escapes with their hex digits
uppercased (RFC 3986 §6.2.2.1, so `%7c` is `%7C`). Those ASCII characters are space, `"`, `<`, `>`, `` ` ``, `\`, `^`,
`{`, `|` and `}` in both, which is more than the WHATWG URL standard's sets: Chromium also escapes `^` and `|` in a
path; WebKit escapes `^` in a path, `|` in one after a redirect, and `\ ^ { | }` in a redirect's fragment; and a browser
reads `\` in a path as `/` ([#229](https://github.com/jclerman/browl/issues/229)). `BASE_URL`'s path is put in that
form too. Paths and fragments are stored in that URI form, which browsers send unchanged, as a link's `href` has it.
The IRIs themselves are kept as they are, so IRIs with `%7C` and `%7c` share a URL (below). Neither RFC 3987 nor
Turtle allows these characters raw in an IRI, and a load refuses an IRI with one (2.4, "IRIs").

For a hash IRI, the rules apply to the part before `#`, and the fragment is kept on the URL:
`http://example.org/onto#Foo` → `/example.org/onto#Foo`. A fallback URL carries the whole IRI, fragment included, in its
query, so it has no fragment of its own.

**Why this can't clash with the service's own pages:** all of them live under `/{RESERVED_PREFIX}/`. Proxied URLs start
with a hostname, and DNS hostnames can't contain `_`, hence the leading-`_` rule on the prefix (checked at startup). An
IRI's host can, though (`http://_browl/x`), so any native or proxied URL whose first path segment, percent-decoded as the
router decodes it, is `RESERVED_PREFIX` gets the fallback instead, and the pre-caching stage logs a warning with how many
there are and the first 10 (O-3).

**Lookup:** pre-caching stores, for every entity, its URL path and fragment (`entity`, indexed by path and
fragment). A request is resolved by looking up the path (`browl.derived.entities_at`):

| The path matches… | Response |
| --- | --- |
| the ontology IRI | Home page. If hash entities share this path, the page also includes the hash script below. |
| one entity (non-hash) | That entity's page. An IRI declared with several types (punning) has a row for each, but is one entity here. |
| several IRIs | Disambiguation page. _(Q1a)_ Mostly the `http` and `https` forms of an IRI (U-15); also IRIs whose hosts differ only in case, or that differ only in a default port or an empty path, a native IRI whose URL is a proxied one's (`BASE_URL`/`example.org/x` and `http://example.org/x`), and IRIs that differ only in a character's being percent-escaped, or in an escape's case (`…/a%7Cb` and `…/a%7cb`, [#229](https://github.com/jclerman/browl/issues/229)). It links each IRI by its `iri?iri=…` URL. |
| a hash prefix only | A small page with a script that reads the fragment and loads that entity, or shows "not found" when there is no fragment or no such entity. HTTP status 200, since the server can't see the fragment. _(Q2a)_ The script (`static/hash.js`) fetches the page from `hash?path=…&fragment=…` ([2.13](#213-url-space-for-the-services-own-pages)), passing on the URL's query (e.g. the tab), and shows its main content and title in place of its own page's. It runs again on `hashchange`, since a link between two hash entities under one path changes only the fragment. _(P-13)_ |
| nothing | HTTP 404; but the site's root, `/`, redirects to the home page (below). |

**Content negotiation** _(P-65, U-23)_: an entity URL, path or fallback, returns the entity's RDF (2.8, An entity's
RDF) when `Accept` prefers Turtle, RDF/XML, N-Triples or JSON-LD to HTML, and its page otherwise
(`browl.rdf_formats.negotiate`, with python-mimeparse's `best_match`; every `Accept` field is read): by quality, then by
the most specific range that matches, then HTML, then Turtle, so no `Accept`, `*/*` and browsers' usual headers get the
page, and `text/turtle, */*` gets Turtle. A header mimeparse can't parse (such as a comma in a quoted parameter) gets
the page. `application/json` isn't one: JSON stays at the API's URLs. Every response of an entity URL has
`Vary: Accept`, a 404 or "loading" too (`browl.pages.is_entity_url`); a page names its RDF's download links in `Link`
headers (`rel="alternate"; type="…"`), `HEAD` too, as in its `<link rel="alternate">` elements. A URL several IRIs share
is always the disambiguation page. The ontology's IRI redirects (303 See Other, not stored) to the whole ontology as
served, in the format (2.4, Downloads, Formats): OWL 2 has an ontology be accessible from its IRI, and `owl:imports` and
FAIR checkers such as FOOPS! dereference it. That covers hash IRIs too: a client asking for `…/onto#Foo` sends
`…/onto`, so it gets the whole document, which describes `#Foo`, as linked data has it; `#Foo`'s own triples are at its
download link. It covers an ontology IRI also declared as another entity (punned) too, as the whole ontology holds that
entity's triples; its `rdf?iri=` link serves them alone. Whether an IRI is the ontology's is told by its own entities'
types, so another IRI sharing its URL, such as its `https` form, has its own RDF at its fallback URL. A hash prefix that
isn't an entity's URL serves its page alone.

**The site's root** _(#259)_: `/` is an entity URL like any other, so an entity whose URL it is (such as an ontology
IRI equal to `BASE_URL`) is served there. Otherwise it redirects to the home page (the navigation bar's ontology link,
`browl.pages.home_href`), as the root is the first URL anyone tries. The redirect is a 302 with `Cache-Control:
no-store`, as the next load can move the home page. If only hash entities share `/`, the hash page is served, and its
script goes to the home page when the URL has no fragment (`data-home`). `/` is gated like other paths
([2.13](#213-url-space-for-the-services-own-pages)); an ontology without an IRI has no home page, so `/` is a 404 (P-54,
[#260](https://github.com/jclerman/browl/issues/260)).

The catch-all route (`browl.lookup`) comes after every other route, and doesn't match paths under the reserved prefix
(percent-decoded, as the router decodes them). It looks the path up as the request sent it (the raw path, less any
root path), in URI form as the table stores it, not as the router percent-decodes it. Browsers differ in which
characters they escape, so the path is first put in the stored form (`browl.urls.uri_path`): the characters above are
escaped where raw, and existing percent-escapes uppercased, not escaped again. The hash route does the same with the
path and fragment the script sends (`uri_fragment`). _(#229)_ `iri?iri=…`
serves an entity whose URL is a fallback URL or shared by several IRIs; any other entity it redirects (302) to its own
URL, so each page has one URL. _(P-13)_

A path can be both an ordinary entity and a hash prefix; then the entity page is served with the hash script included.
Hash entities that share a path and fragment are found the same way, with the fragment.

**Reserved paths:** the lookup route (P-13) answers 404 for any path under `/{RESERVED_PREFIX}/`, and a test checks it.
The site gate ([2.13](#213-url-space-for-the-services-own-pages)) exempts paths by prefix without normalizing them, so
`/_browl/admin/../../x` (sent as `/_browl/admin%2F..%2F..%2Fx`) passes it while the site has no ontology to serve, and
must not reach a lookup (P-5).

### 2.4 Load pipeline

One background job at a time, run in the app process. Its state (stage, start time, error) is stored in SQLite, so every
server worker reports it consistently. _(Q7b, Q14a)_ It's kept in `DATA_DIR/state.sqlite3`, a persistent database
separate from the derived one, which records its schema version and migrates forward from it (its tables are in
[`SCHEMA.md`](SCHEMA.md)); the `account` table ([2.11](#211-authentication-and-admins)) goes there too. Each job gets
the next generation number, and the database keeps the served load's record apart from the latest job's (the `served`
table beside `job`, P-86), so a new job, or its failure, changes nothing of what's served. No job survives a restart: at
startup, a job recorded as running is marked failed ("interrupted by restart"). Startup also records the download hashes
of a load stored before they were (Downloads, Hashes). The upload handler starts the job and streams the file within the
uploading stage; the remaining stages then run in the background (P-5).

The database is the job state's source of truth, so nothing here ties browl to one worker (P-5):

- **Reading:** the site gate and the status route read the state at most once per second per worker (a read costs about
  0.1 ms in the thread pool, on every request otherwise); a worker's own changes show in its responses at once.
- **Claiming:** a job starts by taking an exclusive `flock` on `DATA_DIR/job.lock`, without waiting, then recording the
  next generation in one SQLite transaction. The worker running the job holds the lock until the job's end is stored,
  and the OS frees it if the worker dies. So a second job is refused in any worker, and a job recorded as running while
  nobody holds the lock was interrupted: startup marks it failed only then, never a job another live worker runs.
- **Still needed for several workers:** the workers must share one host (`flock` on a local volume). A job whose worker
  dies, or whose end the database couldn't store, stays recorded as running: the other workers show it so, and "loading"
  if no load is served, until a worker starts (and marks it failed) or the next upload replaces it; in the second case
  its own worker shows its end. A worker takes up to a second to see that another has switched the site to a new load,
  so the old one's files are kept a little longer (Replacing the served load, below).

| Stage | What happens |
| --- | --- |
| **uploading** | The file is streamed to the jobs volume, at `DATA_DIR/uploads/{generation}/ontology.{ttl,rdf,ofn}`, the suffix naming its format (an `.owl` file is taken to be RDF/XML), with `.gz` after it for a gzipped file (see Gzipped files, below); the tools' `outbox/` is emptied (2.4, "The sandbox"). A failed upload (e.g. the disk is full, or the client disconnects) deletes its partial file. An upload larger than `MAX_UPLOAD_BYTES` (a gzipped one, than a fifth of it), or than the free space less a margin (from `Content-Length`), is refused before the job starts; one that receives nothing for a minute fails. The form's reasoner choice is stored with the job, as are the file's name, syntax and size, recorded as it grows so the status shows progress, and whether the site may stop serving the current ontology (Replacing the served load, below). |
| **imports** | Imported ontologies are fetched, and a catalog written for ROBOT (see Imports, below). An `.ofn` upload, which the TDB2 loader can't read (it reads only RDF formats), is converted to Turtle here, as `converted.ttl`, by the same OWLAPI parse that lists its imports; the Turtle stands in for it from then on. |
| **reasoning** (optional) | One ROBOT run (see Reasoning, below) classifies the upload with ELK or HermiT. Its output, `reasoned.ttl` beside the upload (written to `outbox/` and moved in, 2.4 "The sandbox"), replaces the uploaded file as the ontology that gets served; the upload is kept (P-7). (Later requirements U-39 and U-40 need the asserted axioms kept too; see [Later](#later).) It reasons over the upload, or over `converted.ttl` for an `.ofn` upload. Without reasoning, the upload, or `converted.ttl`, is loaded as it is. Of the RDF syntaxes ROBOT writes, Turtle and RDF/XML load equally fast, and Turtle is the smaller file, a quarter smaller on NCBITaxon (P-8, [findings](../research/P-8/README.md)). _(Q7a)_ |
| **loading** | If the admin let the site stop serving the current ontology, that's taken down and deleted first (Replacing the served load, below). Jena's `tdb2.tdbloader` builds a new store from the built ontology, in the default graph, and loads each fetched import into a named graph, in a new directory on the Fuseki volume. The store's triples are counted with `tdb2.tdbquery`; Fuseki then opens it beside the served one, and the triples are counted again through Fuseki, which must match. The counts are kept with the job, for the status and the home page. Uberon loads in about 5 s, NCBITaxon in about 65 s ([P-8 findings](../research/P-8/README.md)). _(Q15)_ |
| **pre-caching** | A few bulk SPARQL queries fetch the whole-ontology data, and the derived SQLite database is built from them ([2.5](#25-derived-data-pre-caching)). Each generation has its own file, `DATA_DIR/derived/{generation}.sqlite3`, written as a temporary file beside it and renamed into place once complete (after an `fsync`), so a file at its final name is always whole and never written again, and readers never see one change. If pre-caching fails, the temporary file is deleted (P-9), and any scratch files beside it (`{generation}.sqlite3.{name}.tmp`, 2.5) however it ends; a crash's leftovers go with the next cleanup. |
| **ready** | The job's record becomes the served load's, in the write that records it ready, so the site switches to it at once, and the page cache is cleared. Then, still under the job lock, the load served until now is deleted (Replacing the served load, below). |

Uberon went from upload file to ready in 7 s without reasoning, measured end to end in S-4
([findings](../research/S-4/README.md)), which estimated NCBITaxon at about 5 minutes. With today's pre-caching,
NCBITaxon takes 9–10 minutes, and RadLex 21–28 s, with 2 CPU cores per container
([BENCHMARKS.md](BENCHMARKS.md)).

**Replacing the served load** (P-86, U-16). A load, or generation, has its files on the jobs volume, its store in
Fuseki, its derived database and its usage table. Pages, search, downloads and the API read the served one's, whatever
the latest job does, so while a load runs they answer as before it started, but for new conversions (Downloads,
Formats). They're slower, as they compete with the load.

- **Deleting:** the generations needed are the served one and a running job's (`JobState.kept_generations`), so one
  function deletes everything of any other (`browl.generations`): a load that was replaced, or taken down, and what a
  failed or interrupted job made. It runs under the job lock, once the job state that says so is stored: as a job
  starts, once it's ready, when it fails, and at startup, so what one run couldn't delete, or a stop interrupted, the
  next deletes. If Fuseki can't say which datasets it has open, the stores are left until then.
- **A job cancelled as the database stores** that it's ready, or that it takes the served load down, still fails, and
  what was served stays so: that write is left to end, then the failure is stored over it, and only then is anything
  deleted. If the failure can't be stored after "ready" was, nothing is deleted, and the site goes by the database,
  serving the new load.
- **Requests in progress** may still read a load that's no longer served, so its deletion waits 2 s, for other server
  workers to see the new job state, then for this one's requests that haven't started their response's body, for at most
  30 s; one that takes longer, such as a long conversion, may fail. The slowest page measured during a load took 9 s, and
  a longer limit would let a client that doesn't read its response hold things up for longer: the job lock is held
  meanwhile, so no upload can start, though the load is already ready.
- **Uploads wait** from a job's end until its lock is released: while a replaced load, or what a failed one left, is
  deleted, or for a moment after a first load. The status and upload pages say which, and keep polling, the Upload
  button stays blocked, and an upload sent anyway gets a 409 that says why. The runner keeps what it holds the lock for
  in memory (`browl.enums.Work`, `JobRunner.finishing`), not in the job state, so a restart can't leave uploads waiting:
  startup finishes the deletion before the app serves requests. Another server worker, if there were any (the image runs
  one), would show the load as ended and the button unblocked, but its 409 would say that browl is still finishing the
  last load.
- **Stopping the serving:** two stores and two derived databases exist at once during a load, and Fuseki has both stores
  open. For when there isn't room, the upload form has an option, off by default and recorded with the job
  (`job.stop_serving`), to let the site stop serving the current ontology during that load. It's then taken down as the
  loading stage starts, and deleted before the new store is built. So a load that fails before then (uploading, imports
  or reasoning) leaves it served, and one that fails later leaves the site "not available" until another load succeeds.
  The jobs volume holds both loads' files until then either way. Taking it down at the upload would save that too, but
  lose the ontology to a mistake such as a file that can't be parsed.
- **Measured** on NCBITaxon, replaced by itself while its pages were requested ([findings](../research/P-86/README.md)):
  no request failed, though pages were slower during pre-caching (45 ms at the median and 0.8 s at the 95th percentile,
  against 35 ms and 0.07 s with no load), and the load took about a minute longer than a first one. The default Fuseki
  heap is enough for both stores. Disk is what a second load needs: 23.2 GB at the peak, 10.1 GB of it the old load's,
  all freed within 3 s of the new one being ready. Stopping the serving saves those 10.1 GB, but no memory to speak of,
  and made the site unavailable for over 8 minutes.

**Gzipped files** (P-29a). An upload or import may be gzipped, named for its syntax and then `.gz` (`ontology.ttl.gz`;
`.owl.gz` is RDF/XML). Uploading a compressed file saves a slow connection most of the transfer: gzip shrinks an
ontology 6–30×. It's stored as it arrives, and every stage reads it as it is: Jena's `riot` and `tdb2.tdbloader`, and
ROBOT (the catalog's imports), decompress a `.gz` file by its suffix, and `browl.ofn` reads an `.ofn.gz` file through
the OWLAPI's gzip source (`GZipFileDocumentSource`), as the OWLAPI decompresses nothing by its name. The exception is a
gzipped RDF upload reasoned over: ROBOT reads a `.gz` input with no document IRI, so a relative IRI resolves to
`urn:absolute:…`, and a relative import, missing from the catalog, fails the run. The reasoning stage decompresses it
beside the upload (`ontology.ttl`), checking the free space, so relative IRIs resolve as in an uncompressed upload,
and deletes that copy once ROBOT ends. Only gzip is read, since ROBOT reads no other compression; a zip, bzip2 or xz
file is refused, saying to use gzip, and so is a gzipped file whose name doesn't end in `.gz`, a `.gz` file whose name
doesn't give its syntax, and a file compressed twice.

- **Checked as it streams in:** the upload's syntax is checked from the decompressed start of its first 8 KiB, before
  the job is claimed; then each write is decompressed, in the writing thread, only to count it, never holding more
  than 1 MiB of output (`browl.compressed.Gunzip`). Several gzip members in a row (as `bgzip` and `cat a.gz b.gz`
  write) are one stream, and zeros after the last member are padding, as Python's `gzip` reads them. A file that
  isn't valid gzip past its start, is cut short, or runs more than 1 MiB ahead of its decompressed content (huge
  header fields, empty members or padding, which would cost storage and time the decompressed size doesn't count)
  fails the job in the uploading stage.
- **Size limits:** decompressed, an upload may be at most `MAX_UPLOAD_BYTES`, the limit for an uncompressed one, so a
  decompression bomb fails the job as soon as it decompresses past that, before it's stored whole. As sent, a gzipped
  upload may be at most `MAX_UPLOAD_BYTES` / 5 (`GZIP_LIMIT_DIVISOR`), refused from `Content-Length` before the job
  starts. 5 is below what gzip achieves on real ontologies: measured on Uberon, HPO, RadLex and NCBITaxon in each
  syntax, the lowest ratio was 6.2× (HPO's OFN at level 1), 7.6× at gzip's default level, and the highest 28×
  (NCBITaxon's RDF/XML) ([P-29a findings](../research/P-29a/README.md)). So an upload within the decompressed limit is
  never refused for its compressed size. The free-space check before the job starts uses the size as sent, which is
  what's stored; what the stages write decompressed (`converted.ttl`, ROBOT's output, the store) is watched by the
  free-space checks that stop ROBOT and the loader.
- **Imports:** a fetched import that starts with gzip's magic bytes (served as `.owl.gz`, not just sent with
  `Content-Encoding: gzip`, which the client undoes) is stored gzipped (`imports/1.ttl.gz`) and checked as above,
  its syntax sniffed from its decompressed start. If that isn't distinctive, it's Turtle if served as `text/turtle`
  or `application/n-triples`, or, served as a type that doesn't give its syntax (e.g. `application/gzip`), if its
  URL's path ends in `.ttl.gz` or `.nt.gz`. The larger of its sizes as stored and decompressed counts against
  `MAX_UPLOAD_BYTES`. An OFN import is converted to plain Turtle.
- **Not yet:** storing the other load files (an uncompressed upload, imports fetched uncompressed, `converted.ttl`,
  ROBOT's output) compressed is P-29b ([#208](https://github.com/jclerman/browl/issues/208)).

**Downloads** (P-61, U-37). The ready generation's files are served from the jobs volume, for anyone to download, as
the home page is public: under `/{RESERVED_PREFIX}/download/`, a route per version (2.13). Nothing is copied for it:
the files are the ones the load kept.

- **Versions:** each is a version of the ontology, named for what it is: `uploaded`, the file as uploaded, in its
  syntax; `uploaded-turtle`, an OFN upload converted to Turtle, as loaded (only for an OFN upload); and `reasoned`,
  ROBOT's output, in Turtle (only if a reasoner ran). `served` is the ontology as served: the reasoned one if a reasoner
  ran, else the file as uploaded. For an OFN upload that's the OFN, not `converted.ttl`: it's the same ontology, the one
  the admin chose, and `converted.ttl` is a file the OWLAPI wrote, offered as its own version. Its URL stays the same
  from load to load, so it's the one to link to. A version the load doesn't have (`reasoned` without a reasoner,
  `uploaded-turtle` for an RDF upload), or whose file is gone, is 404, with a JSON `{"detail": …}` saying which. As
  defense in depth, since only the app writes the jobs' directories (2.4, "The sandbox"), a file that's a symlink or
  off the jobs volume isn't served (`check_job_file`), a `downloads/` directory that's a symlink is neither read nor
  written, and a file compressed or decompressed as it's sent is opened with `O_NOFOLLOW`. A gzipped upload is looked
  for first: a plain file beside it is the reasoning stage's decompressed copy, left if the app stopped before
  deleting it.
- **Imports** aren't bundled: a version keeps its `owl:imports`, which the home page lists. Merging them in is out of
  scope; so are earlier generations' files, which are deleted once a new load is served.
- **Formats** _(P-65, U-23)_: `?format=` (`ttl`, `rdfxml`, `nt` or `jsonld`; `browl.rdf_formats`) asks for a version in
  Turtle, RDF/XML, N-Triples or JSON-LD, on either route, plain or `.gz`; the ontology's IRI redirects there by content
  negotiation ([2.3](#23-iri--url-mapping)). A version in that syntax already is sent as it is; an OFN upload is its
  Turtle (`converted.ttl`), converted if need be. Any other is a conversion, one more kind of file in `downloads/`,
  named for its source and format (`downloads/reasoned.ttl.nt.gz`), kept as a gzipped copy is, and served as a gzipped
  upload is. The first request for it, `HEAD` too, so its headers are `GET`'s, writes it and waits (once per load and
  format, which no load pays up front), with Jena's `riot --compress`, already in the app's image, not ROBOT: ROBOT
  1.9.11 writes neither JSON-LD nor N-Triples, and its OWLAPI round trip changes triples, where `riot` writes the same
  graph in each format. It runs in the app's container, like the imports' `riot` scan, with limits of its own,
  `CONVERSION_TIMEOUT_S` (600 s) and `CONVERSION_MAX_HEAP` (6g), and stops if the jobs volume runs short. One runs at a
  time in a process (`browl.download.Conversions`): a request for the one running waits for it; one for another gets 503
  with `Retry-After`, rather than queuing. A failure is logged with the limits' values, and remembered for the
  generation (keyed by the conversion's path, which is in its directory), so later requests get the client's 500 at
  once, rather than running `riot` again; its `{"detail": …}` says why, naming a limit's setting but not its value. No
  room (503), a failed write (500) and any failure while a load runs, which may be the cause, aren't remembered, and a
  generation's files deleted meanwhile give 404. The `ETag` is weak, `W/"<sha256>+<format>"` (and `+gzip`), from the
  source's SHA-256: a new conversion writes the same triples, but not the same bytes (`riot`'s blank-node labels).
  Conversions live in the generation's directory, so a new load can't serve an earlier one's, and they're deleted with
  it.

  While a load runs, a conversion not yet written is refused, 503 with `Retry-After` (P-86), as its heap may not fit
  beside the reasoner's; those written already are served. The reverse isn't prevented: a conversion running when a load
  starts goes on beside it, for at most `CONVERSION_TIMEOUT_S`, so for that long the host may need room for both heaps.
  If it's short, the conversion or the reasoner may be killed: the conversion then fails, to be tried again after the
  load, or the load does, which leaves the current ontology served unless it had been taken down. That's accepted, as
  conversions are rare (once per load and format), and the alternatives, to stop the conversion or have the load wait
  for it, fail a download or delay an upload every time, to avoid what a host with enough memory never sees.

  Measured with `riot` 6.4 on an M3 Mac (12 cores), at `-Xmx4g` (wall time, peak RSS): Uberon (71 MB of Turtle)
  takes 3–4 s to N-Triples, Turtle and RDF/XML (1.2 GB), 8 s to JSON-LD (2.7 GB); NCBITaxon (1.6 GB of Turtle) 38 s to
  N-Triples and 44 s to Turtle (500 MB: they stream), but 828 s to RDF/XML (4.1 GB, near the heap), and JSON-LD runs out
  of heap after 35 s. At `-Xmx6g`, NCBITaxon takes 36 s to N-Triples, 45 s to Turtle and 77 s to RDF/XML (5.6 GB); at
  `-Xmx8g`, 72 s to RDF/XML (6.1 GB). So the defaults (600 s, 6g) serve NCBITaxon's size with room to spare, but for
  JSON-LD: `riot` couldn't write NCBITaxon's even at `-Xmx16g`, exiting out of memory after 318 s at about 9.8 GB, so
  JSON-LD of ontologies that size may be unavailable (a remembered 500). The reasoner's limits (3600 s, 8g) were too
  loose for a request anyone can make.
- **Names:** `Content-Disposition` names the file from the last path segment of the ontology's IRI
  (`browl.download.download_name`), so Uberon's upload is `uberon.owl` and pizza's reasoned ontology
  `pizza-reasoned.ttl`; marking the reasoned one keeps it from being saved over the upload. The upload keeps the
  segment's suffix if that names its syntax (`.owl` for RDF/XML), else each version gets its syntax's (`.ttl`, `.rdf`,
  `.ofn`). A segment that isn't a plain file name (letters, digits, `.`, `_` and `-`, at most 100) gives `ontology`, so
  the header needs no escaping. `Content-Type` is the syntax's: `text/turtle`, `application/rdf+xml`, or
  `text/owl-functional`, as OWL 2 names it.
- **Gzip:** each version has a gzipped form, its path ending in `.gz` (`download/uploaded.gz`): `application/gzip`, its
  name ending in `.gz`. A gzipped upload's is the file as uploaded, byte for byte, so the home page links it there. The
  plain form is sent gzipped, with `Content-Encoding: gzip`, to a client whose `Accept-Encoding` names gzip with a
  quality above 0 (browsers, and HTTP libraries, which undo it); its `Vary: Accept-Encoding` says so. A client that
  doesn't accept gzip gets a gzipped upload decompressed as it's sent. The explicit `.gz` form exists because
  `Content-Encoding` is undone by the client: a program that wants the gzipped file itself, to store or pass on, can't
  get it that way, and one that doesn't decompress (curl without `--compressed`) would save gzip under the plain name
  if it were sent unasked.
- **Single members:** a gzipped upload is sent as stored with `Content-Encoding` only if it's one gzip member with no
  padding after it, as the job state records (`Gunzip.single_member`, `job.single_gzip_member`). Many HTTP clients
  (browsers among them) decode only a first member and drop the rest without an error, so an upload of several
  (`bgzip`, `cat a.gz b.gz`), which browl accepts, would arrive cut short. Any other gzipped upload is compressed
  afresh, as a plain file is (below). Its `.gz` form is still the file as uploaded: nothing decodes `application/gzip`.
- **Compressing once:** a version's gzipped bytes, when they aren't the upload's, are written once per generation, to
  `downloads/{file}.gz` in the generation's directory, by the first `GET` for them, before it's answered, so a client
  that reads slowly can't hold up the copy: compressed in 1 MiB chunks at gzip's default level, 6, with a header with no
  name or time, so every run gives the same bytes, to a temporary file renamed into place, synced. Requests for it that
  come meanwhile to the same process wait for that write; each then gets the file, with its length and ranges. The wait
  is once per generation, a few seconds for a large ontology (about 6 s of a core for NCBITaxon's 1.56 GB of Turtle,
  [P-29a findings](../research/P-29a/README.md)), which compressing at load time would charge every load. Without room
  for a file as large as the source, besides the upload's margin (`FREE_SPACE_MARGIN_BYTES`), or if the write fails, the
  version is compressed as it's sent, and a later request tries again. A writer holds its temporary file locked
  (`flock`), so each write's start removes those a process killed mid-write left unlocked. `HEAD` writes nothing.
  Compressing and decompressing run in threads of their own (4, `STREAM_THREADS`), not those pages use. The copies are
  deleted with the generation's other files. A gzipped upload's plain form isn't kept: decompressing is cheap.
- **Streaming and headers:** files are streamed, never read into memory whole: Starlette's `FileResponse` for a file on
  disk, in 64 KiB chunks, with `Content-Length`, `Accept-Ranges` and range requests (`If-Range` included). A version
  compressed or decompressed as it's sent (a gzipped upload's plain form, to a client that doesn't take gzip, or a
  gzipped form without room for its copy) has neither, and its `HEAD` sends the headers without compressing anything.
  It's read in 64 KiB chunks too, so it holds up to about 0.5 MB, with zlib's state, while its client reads; at most
  `MAX_DOWNLOAD_STREAMS` (32) are sent at once, so stalled clients can't pin memory without bound, and more get 503
  with `Retry-After`. `Last-Modified` is the load's start. `Cache-Control: no-cache` has a client check the validators
  before reusing a copy, as a new load can come at any time.
- **Hashes:** the SHA-256 of each file kept to download is computed once per load, never per request, and stored with
  the job state (`job.sha256`, then `served.sha256`, a JSON object keyed by the file's name in the generation's
  directory; `JobContext.sha256`). The upload is hashed as it streams to disk, and a gzipped one's decompressed content
  too, from the decompression that already counts its size (`Gunzip`), keyed by the name without `.gz`. `converted.ttl`
  and `reasoned.ttl` are hashed at the end of their stages, read once more (`file_sha256`, about 1–2 GB/s). A rebuild
  keeps them; a gzipped copy browl writes isn't hashed, as its bytes follow from the file's. At startup, before the app
  serves anything, the worker that takes the job lock hashes each kept file of the served load whose hash the job state
  lacks, as for a load stored before schema version 12 (by 0.2.1), and records it (`download.kept_hashes`), with whether
  a gzipped upload is one gzip member, from the same pass. A file it can't read is tried again at the next start; a
  failure is logged, and the app starts all the same. With several server workers, an upload is refused meanwhile, as
  the job lock is held. A download whose hash the state lacks serves "loading" (`NotCurrentError`), so every download
  sent has its hash `ETag`. It lacks one in a worker that read the state before the hashes were recorded (up to
  `STATE_TTL_S`), or until a start can read the file. The home page then offers it without a hash. They're recorded
  whatever became of the latest job, as the served load's record is its own.
- **`ETag`s:** each is a strong tag naming the exact bytes sent, so a load that keeps a file with the same bytes keeps
  its tag, and a client's copy stays current across loads: a file sent as stored has its SHA-256 (`"<sha256>"`); bytes
  browl compresses, in a `.gz` form or with `Content-Encoding`, have the SHA-256 of what it compresses and `+gzip`
  (`"<sha256>+gzip"`); a gzipped upload sent decompressed has its decompressed content's (so a plain upload of the
  same content has the same tag). Every representation of a URL so has its own tag, and the same bytes at two URLs (a
  `.gz` form, and its plain form with `Content-Encoding`) have the same one. `+gzip` needs compressing to be
  deterministic, so it is: a fixed level and header, from zlib, whatever the chunks. When the sent bytes are a file's
  own, `Repr-Digest` (RFC 9530) gives their SHA-256 too, for a client to check.
- **304 Not Modified:** for every version and form, `GET` and `HEAD`, a request whose `If-None-Match` matches the `ETag`
  gets 304, with no body and the 200's `ETag`, `Last-Modified`, `Cache-Control` and `Vary`. The check is Starlette's
  (`StaticFiles.is_not_modified`), so browl parses no header itself: `If-None-Match` takes precedence over
  `If-Modified-Since`, as RFC 9110 says; `*` matches; a list matches if any tag does, compared weakly (`W/` ignored);
  several `If-None-Match` lines are joined into one list. `If-Modified-Since` matches if it's no earlier than the
  load's start. The check comes after the file is found (an `lstat`), before it's opened or any compression starts.
  `If-Range` is `FileResponse`'s, so it compares the new tags.
- **Published hashes:** the API's `ontology` route gives each version's `sha256`, of its plain form, and a gzipped
  upload's `gzip_sha256`, of its `.gz` form, the file as uploaded: only for bytes a client receives exactly (a plain
  file's `.gz` form is the server's compression, so it isn't published). The home page shows the hash of the file each
  link gets, folded under a "SHA-256" summary under the link, the hash selected whole by a click, to copy.
- **Access:** public, as the home page is, with no token; gated as pages are, so with no ontology to serve, a download
  gets the "loading" or "not available" page (U-16). The API's `ontology` route lists the versions that exist, as the
  home page does, with their links, syntax, media type, size and hashes, and the routes are in the API's docs, though
  not under `api/v1/`: they serve files, not JSON, and their URLs needn't change with the API's version.

**Progress** (P-31). The job state records when the current stage started, how long each stage that ended took, and what
the running stage is doing: a short `detail`, and how far it has got (`fraction`, 0 to 1) when it can tell. Ready has no
work to time, so its time isn't recorded, and Publish shows none. Nor is the time of a stage a restart interrupted,
which would count the app's downtime; the job's time is then its other stages'. Stage code reports progress through
`JobContext.report` as often as is handy, e.g. per line of a tool's output; the runner keeps the latest, and records and
shows it at most every `PROGRESS_S` (2 s, the status's poll), a report that comes sooner being recorded once that time
has passed, so the last isn't lost. While a progress write runs, only the latest progress waits for it, so slow writes
can't queue up. Progress not yet recorded when its stage ends is dropped. A change of stage, or the job's end, waits for
a progress write still running, so none overwrites it. A failed progress write is logged and skipped. What each stage
reports:

- **imports:** the document being read or fetched ("Parsing the uploaded file", "Fetching import 3", "Reading import 2
  of 3 fetched so far"), with the triples read so far. The document's IRI is recorded apart from the detail
  (`detail_iri`), and only the admin status shows it, as the "loading" page is public and an IRI may name an intranet
  host or carry a token. `riot` streams each RDF document as N-Triples, one triple a line, so counting its lines gives
  each file's triples at no extra cost (`JobContext.triple_counts`); an OFN document isn't counted.
- **reasoning:** ROBOT's current step, from its `-vv` log ("Checking for unsatisfiable classes", "Precomputing the
  class hierarchy", …), named for `materialize` or the shortcut query where they run; `query` logs no step, so it
  shows once `materialize`, or `reason`, logs its time. ROBOT gives no percentage (P-32 will), except while
  materializing each class's parents ("class 120 of 15,000").
- **loading:** `tdb2.tdbloader`'s running count of triples added, as a percentage of the file's triples if the imports
  stage counted them (the upload when no reasoner ran, and each RDF import; not a reasoned file, which would need a
  second parse), then its index phases by name, the second with its own count against the total the loader reports;
  then counting the store, opening it in Fuseki, and counting again.
- **pre-caching:** reading the ontology header, then every `PROGRESS_S` each hook's number and name, its time so far and
  its phase: while a bulk query streams, the rows received so far ("receiving query results: 1,234,567 rows"); else
  "indexing" or "writing tables" while it waits for the database, as a hook's last write, e.g. filling its tables from
  staging or building the search index, can be one long statement. Then the database changes the hook has made
  ("5,165,079 database changes", SQLite's `total_changes`), when they've moved or there's no phase: every row inserted,
  updated or deleted, staging rows too, so they can exceed the rows received. The stage counts the rows and phases with
  its own Fuseki client and writer, which wrap the usual ones, so the hooks' code and build keys needn't change. Hooks
  run open-ended bulk queries, so no total is known without extra queries, and none is shown. Once the hooks have run,
  "Finishing the database" while the build ends: its last indexes, `ANALYZE`, and the swap.

The usage table's build after a load (P-27c) isn't part of the job: the status shows it, from the build's own progress
in the server worker that runs it, once the job has ended: its step of three (counting the triples, scanning them,
writing the table), and while scanning, the triples scanned of the total ("Step 2 of 3: Scanned 3,100,000 of 5,200,000
triples (60%)").

**Reasoning** (P-7) chains three ROBOT commands in one run, so the ontology is parsed once (a gzipped RDF upload is
decompressed for it first; see Gzipped files, above):

1. `reason --axiom-generators "SubClass EquivalentClass ClassAssertion"`, with ROBOT's default
   `--equivalent-classes-allowed all`, since browl shows equivalence groups (U-9). ClassAssertion gives individuals
   their inferred types. Without EquivalentClass, `reason` drops a subclass cycle's axioms as redundant, losing the
   classes' equivalence.
2. `materialize --term P` for each property in `MATERIALIZE_PROPERTIES` (none by default, which skips it): asserts the
   inferred `SubClassOf(C, P some D)`, e.g. from equivalence definitions.
3. `query --update remove-superclass-shortcuts.rq` (`browl/sparql/`) deletes shortcut `rdfs:subClassOf` links: `X ⊑ Z`
   where another parent `Y` of `X` already gives `Z` (`Y ⊑ Z`, `Y ⊑` the same `P some T` restriction, or for a
   transitive `P`, `Y = P some W` with `W ⊑ P some T`). It relies on `reason` having removed subclass cycles first,
   and skips a `W` from which `X` can be reached back, where shortcuts in a `P some` cycle would justify each other.

On Uberon with ELK and an 8 GB heap, `reason` alone took 17 s; with `materialize` of `part_of`, 24 s (it added nothing:
Uberon's release is already materialized); with the shortcut query too, 43–45 s, removing 6,175 of 80,598
`SubClassOf` axioms (without the cycle check, it wrongly removed 21 more). The query itself takes about 5 s of that (8 s
before its restriction cases became joins); converting the ontology to Jena's in-memory model and back takes about
20 s, and needs heap of its own.

**Reasoner limits** _(Q7)_, which cover the whole ROBOT run:

- ROBOT runs as `java -Xmx{REASONER_MAX_HEAP} -XX:+ExitOnOutOfMemoryError -jar robot.jar -vv reason …`, in its own
  process group. It is a single JVM, so there is no wrapper process to outlive it. The group is also stopped if the job
  is cancelled.
- Time: when `REASONER_TIMEOUT_S` is reached, the process group gets SIGTERM, then SIGKILL once ROBOT exits or after a
  few seconds, for anything left; the JVM exits on SIGTERM and leaves nothing behind. The job records "time limit".
- Disk: the output can be far larger than the upload (e.g. EquivalentClass and ClassAssertion axioms among many
  equivalent classes), so while ROBOT runs, browl checks the jobs volume's free space every second, and stops ROBOT
  once it's below the upload's margin (1 GB). The job records "disk space".
- Memory: `-XX:+ExitOnOutOfMemoryError` makes any thread's `OutOfMemoryError` end the JVM with status 3 and the line
  `Terminating due to java.lang.OutOfMemoryError`; the job records "memory limit". Without the flag, an ELK worker's
  breach shows only as a generic failure. A SIGKILL at no limit of browl's, as from the sandbox's container memory
  limit (`SANDBOX_MEM_LIMIT`), gives no such line; the job records "killed", most likely out of memory.
- Other failures are told apart by ROBOT's log lines, checked in this order: `StackOverflowError` ("stack overflow"),
  `The ontology is inconsistent` ("inconsistent ontology"), `There are N unsatisfiable classes` ("unsatisfiable
  classes", with the classes it lists), `INVALID ONTOLOGY FILE ERROR` ("parse error"); anything else is "reasoner
  failed" with ROBOT's last lines.
- ROBOT writes its output only after reasoning succeeds; browl still writes it to a temporary path and renames it.

Measured in S-2 ([findings](../research/S-2/README.md)): ELK classifies Uberon in 13 s within 1 GB, and NCBITaxon in
about 6.5 min, needing a 16 GB heap. HermiT can't classify Uberon: it ran out of 16 GB after 8 minutes (and HermiT
with individual reuse, the change in a pending ROBOT PR, hit a 1-hour limit), so the limits are what stop it.

SABRINA, a proof-checked OWL 2 DL reasoner, isn't offered (S-9, [findings](../research/S-9/README.md)). On cl-basic and
DOID it matched HermiT's class hierarchy in about a quarter of the time and memory, but it couldn't classify Uberon in
6 GB (v1.4.9 ran out of memory), and its output drops axiom annotations. In the same study HermiT, with either
existential strategy, also ran out of memory on Uberon with a 5 GB heap.

**Time limit on pre-caching** (P-36): the stage fails once it has taken `PRE_CACHING_TIMEOUT_S`, by default an hour
(NCBITaxon takes 6.5 min), with the reason "time limit: pre-caching took longer than PRE_CACHING_TIMEOUT_S (3600 s)". A
rebuild after a restart has the same limit, from when Fuseki has answered. The limit, like a cancel or a shutdown,
interrupts the SQL statement running, and the last indexes are built where it can; it waits only for the build's end:
`ANALYZE`, the sync to disk and the rename. The usage table's build has no limit: it holds nothing up, and an admin can
cancel it.

On failure the job records the stage and reason (A-6), everything it made is deleted, and the site goes on serving the
ontology it served. It's "not available", until an upload succeeds, only if there was none, or the load had taken it
down (Replacing the served load, above). Q14a had accepted downtime during every replace, and after a failed one; P-86
replaced that. A timeout's reason names what timed out and the limit (e.g. "HTTP request POST …
timed out after 60 s (ReadTimeout)"); a job canceled at shutdown records "interrupted by shutdown", one an admin
canceled "canceled by" their email address (below), and any other cancellation "canceled". A job that stops without
recording why is still marked failed, so the status never shows it running for good, nor the site "loading" (P-5).

**Canceling** (P-36, A-10). While a load or rebuild runs, there's a Cancel button: in the status, or on the upload
page, beside Upload. Once a load is over with, there's one for a background build, in its panel. It asks first, saying
what the site will serve then.

- **A load:** the job's task is canceled, as at a shutdown, so the stage stops its tool's process group or its request,
  interrupts its SQL, and deletes its partial output; then all the load made is deleted, as when one fails. While the
  file arrives, the job runs in the upload's request, whose handler is stopped by a timeout set to now
  (`JobRunner._cancellable`): the sender gets a refused upload with the reason. A browser may read that only once it has
  sent the whole file, so the upload page also learns it from the status's polls, and stops sending (2.13). The served
  ontology stays served, unless the load had taken it down.
- **A rebuild:** its partial file is deleted, and the store stays. The site is "not available" until a restart, which
  tries again, unlike after a rebuild that a restart interrupted; or until a new upload is loaded.
- **The usage table's build** ("Cancel usage table"; `UsageTables.cancel_build`): its partial files are deleted, and
  pages act as after a build that failed: the property trees say that usage counts can't be shown just now, as do the
  Usage tabs of entities with over 20,000 usages (`MAX_STREAMED_USAGES`), without polling, and the API answers 500 for
  them. The admin status says it was canceled. A help control beside the button says what it costs. Only a restart, or
  a newly loaded ontology, builds it again; that it was canceled is kept in memory.
- **The reason** is "canceled by" and the admin's email address ("an admin" with `AUTH_DISABLED`). Of the pages, only
  the admin ones show it. By how the reason starts, the status shows the job as canceled rather than failed
  (`JobState.cancelled`), so the job's table needs no column for it.
- **The log** names the admin once their cancel, of any kind, is accepted (`browl.admin.cancel`), as it does whoever
  changes a user or an API token: the job's state keeps the reason only until the next job.
- **An outdated page:** the form says what it was shown for: a load, rebuild or build, its generation, and whether the
  site would go on serving an ontology. If that has ended, or the ontology has been taken down since, nothing is
  canceled, and the page says why.
- **Races:** once accepted, a cancel wins until "ready" is shown (Replacing the served load, above), and over a shutdown
  that follows; a second one changes nothing. A task canceled before its first step runs none of its own error
  handling, so a callback on the task records its end. Until the job has stopped, the status says "Canceling…".
- **Other server workers:** only the one that runs the job can cancel it; another says so. There's one (2.1).

**App restart:** the store stays on the Fuseki volume and the derived database on the data volume. Fuseki reopens the
store in under a second, and the app reuses the derived database when it's current, built for the served generation with
the build keys this browl computes (its `meta` and `build_key` tables, [2.5](#25-derived-data-pre-caching)), skipping
pre-caching. Restarting either container doesn't reload the ontology. Otherwise, e.g. when the file was lost, an upgrade
changed the code that builds it or a setting it depends on changed, the app rebuilds it in the background from the same
store (`gen-N`) by re-running the served load's pre-caching stage (P-9):

- Whatever became of the latest job (P-86): a load that failed, or that the restart interrupted, is deleted, and the
  served one is checked, and rebuilt if need be. The rebuild's record then replaces the failed job's, so the status no
  longer shows why that failed; the app's log does.
- A rebuild that failed but whose file is current anyway, as when it failed after the swap (e.g. a shutdown or crash
  during the build's end), is recorded ready instead. A load that failed so isn't: its data was deleted as it failed. A
  cancellation during the build's end waits for it, so the job lock is never released while the build still writes.
- The worker that takes the job lock, without waiting, checks the file again under it, records the job as running in the
  pre-caching stage, with the served load's generation and start time, and holds the lock until the end is stored, as
  for any job. The served load's record is marked unusable until the rebuild succeeds (`served.usable`), as this code
  can't read the old database. So every worker serves "loading" meanwhile, no upload can start, and no new generation or
  store is made. A worker that can't take the lock does nothing: another worker is rebuilding, or a job runs.
- The rebuild first waits up to 2 minutes for Fuseki to answer its ping (`/$/ping`), pausing 0.5 s, doubling to 5 s,
  between tries, since Fuseki may be starting too; Compose also starts the app only once Fuseki is healthy. If it
  doesn't answer, the rebuild fails in the usual way, and the next start tries again.
- A worker that read the state just before another worker's rebuild started may let a page through for up to a second
  (the state's TTL); a page that finds the derived database not current serves "loading" (`NotCurrentError`).
- The job ends ready again, or failed in pre-caching with a reason that starts "rebuilding after a restart", however it
  failed; the site is then "not available", as the served load can't be, and admins see why. A shutdown cancels it as it
  would a job. The next start tries again, unless a restart found the rebuild running ("rebuilding after a restart:
  interrupted by restart"): the app died during it, perhaps out of memory, and retrying would crash-loop under the
  container's restart policy, with uploads refused meanwhile. The site then stays "not available" until an upload
  replaces the ontology.
- The `meta` row's load time is the job's start, for a load and a rebuild alike, so a rebuild doesn't change the load
  time the home page shows; the job's finish time becomes the rebuild's.

**Choosing the loader** (P-8): `tdb2.tdbloader` loaded NCBITaxon in 66 s in the app container (an 8 GB Docker VM, 2 GB
heap), against 150 s for `tdb2.xloader`, and Uberon in 5 against 11 s, so browl uses it for every load. Its store is
larger: 3.7 against 2.4 GB for NCBITaxon. P-24 checks that pages are as fast on it. It also loads into a named graph
(`--graph`), which `xloader` can't.

**Switching Fuseki to a new store** happens at the end of every loading stage, including the first. The TDB2 loader can
only write a new store, not one Fuseki has open, so Fuseki keeps serving the current store while the new one is built.
The app then has Fuseki open the new one too, with **Fuseki's admin protocol** (`/$/datasets`); pages query the served
load's dataset by name, so they go on using the current one until the new load is ready (P-86). The app and Fuseki are
separate containers, so this avoids the app restarting Fuseki. Tried in P-3 with Fuseki 6.2.0:

- Fuseki 6 refuses a dataset description sent to the admin protocol, so a dataset is registered by name only
  (`dbName=gen-N`, `dbType=tdb2`), and Fuseki's template puts its store at `{FUSEKI_BASE}/databases/gen-N`. The loader
  therefore builds each new store at that path, on the Fuseki volume that the app also mounts; registering the name
  opens it.
- Removing the old dataset (`DELETE /$/datasets/gen-N`) also deletes its store. The old one is removed once the new load
  is served, with any other `gen-N` that no load needs; a store directory that no registered dataset uses (left by a
  load that stopped) is deleted directly (Replacing the served load, above). Before a load, a dataset already registered
  by the new name is removed, as one would be if the job state started again while Fuseki's volume was kept (P-8).
- Fuseki records registered datasets in its base directory, on the same volume, so the current one survives restarts.
- The admin endpoints are open to any client that reaches Fuseki (its default allows only localhost, and the app is
  another container), so Fuseki's port is not published outside the Compose network.
- Fuseki runs with SPARQL `SERVICE` turned off (`--set=arq:httpServiceAllowed=false`, Jena 6.3.0 and later), so no
  query can make it send requests to other hosts; browl's queries don't use `SERVICE`.
- Fuseki needs no outbound network either, so in the Compose deployment it is only on an internal network it shares
  with the app: nothing it sends can leave that network (checked by the stack checks in CI).

Fuseki didn't leak across 60 switches of a small store, each followed by queries: its container's memory levelled off
at 220–236 MiB after the first 10, with 55 open files and 38 threads at the end. Had it leaked, the fallback was a fixed
store path and a Fuseki restart, which takes under a second.

**Imports:** browl follows `owl:imports` where it can, and warns where it can't. The TDB2 loader doesn't follow
imports, and ROBOT would follow them itself, reading local files (`file:`) or sending requests from the app container,
so the pipeline resolves them itself (P-8). [LOAD-FLOW.md](LOAD-FLOW.md) charts the flow for each syntax, with and
without a reasoner, as revised in P-8's review (the OWLAPI lists OFN imports; ROBOT runs in a sandbox, P-30):

1. List every import with the parser that reads the document next, so the list holds what that parser will try to
   load. RDF goes through Jena's `riot`, which streams it as N-Triples (about 25 s for NCBITaxon's 2 GB, against 65 s
   to load it), from the whole file, keeping the objects of `owl:imports` triples; the loader is Jena too. OWL
   Functional Syntax is read only by the OWLAPI, so it lists the imports, in a separate process (`browl.ofn`) that
   refuses every document load but the file's own and, in the same parse, converts the file to Turtle, which stands in
   for it from then on. A relative import, which can't be fetched, is left out of that Turtle, whose base would
   resolve it to another IRI. The same pass records the annotation properties each document declares, as written
   (`owl:AnnotationProperty` typing; up to 10,000), kept in the job state (`declared_annotation_properties`) for the
   entities hook, since a reasoning run declares every entity ([2.8](#28-entity-pages), Annotation properties' pages,
   P-51). A regex scan of OFN was replaced after P-8's review, which found crafted files that the
   OWLAPI read differently. RDF is still listed by `riot` when ROBOT will read it: a crafted RDF file can still differ,
   so ROBOT runs in a sandbox (P-30), and on its default, which fails the job on an import missing from the catalog,
   naming it. [LOAD-FLOW.md](LOAD-FLOW.md) charts this. The `riot` pass also checks every IRI and language tag, an
   OFN document's Turtle getting one only for that and the triple count (IRIs, and Language tags, below).
2. Fetch each import, recursively, into `imports/` beside the upload. Only `http` and `https` IRIs are fetched, never
   from loopback, private, link-local or other non-global addresses, nor from a port browsers block (the Fetch
   Standard's bad ports, such as mail's): the address is checked on each connection, so on each redirect too, and the
   connection made to the very address checked. Each fetch is limited to an hour; all of them together to
   `MAX_UPLOAD_BYTES` and two hours, and to 100 attempts, failed ones included. An import must be RDF/XML, Turtle or OWL
   Functional Syntax, optionally gzipped (see Gzipped files, above; an OFN import is converted to Turtle as it's
   listed). An import that can't be fetched or read, or isn't allowed, or holds an invalid IRI or an unsupported
   language tag (IRIs, and Language tags, below), or is past a limit, is dropped, and its file deleted: its
   `owl:imports` declaration stays in the ontology as written, but nothing is loaded for it. A load whose documents list
   more than 1000 distinct imports fails, since each needs a catalog entry and no real ontology has that many. An import
   of the ontology's own IRI (or version IRI, for OFN), by a cycle back to it, isn't fetched: its published version may
   differ from the upload, which ROBOT already holds. For RDF, the ontology's IRIs are taken to be those of the subjects
   of its `owl:imports` triples, as only an ontology that imports something can be in a cycle. A relative import in RDF
   resolves against the file it's in, to a `file:` IRI, so it's dropped; in a fetched import too, not resolved against
   the URL fetched, since ROBOT reads the import from the file the catalog names and resolves it the same way.
3. Write a catalog file mapping every import listed: to its fetched file, or to an empty ontology if it was dropped.
   An IRI with a character XML can't hold, such as a control character, is left out (it can't be fetched either), so
   it fails only a reasoning run that reaches it, not every load. ROBOT's catalog accepts only exact names, so for a
   file IRI it lists every spelling the OWLAPI may request: `file:/…`, `file:///…` and `file://localhost/…` (the
   OWLAPI and Jena resolve a relative RDF import against the document differently). ROBOT's JVM also sends every
   HTTP(S) request to a closed port, defense in depth behind the sandbox, and every tool gets only a few of the
   environment variables of the app or the sandbox (`browl.process.ENVIRONMENT`).
4. The loading stage loads the ontology into the store's default graph, and each fetched import into its own named
   graph, named by the IRI it's imported by. Each triple's source stays known, e.g. to mark imported entities; merging
   into one file first (ROBOT `merge`) would lose that.
5. When the ontology has imports, queries that should see them name a dataset that merges every graph
   (`browl.fuseki.UNION_GRAPHS`): the default graphs `urn:x-arq:DefaultGraph` and `urn:x-arq:UnionGraph`, sent as the
   SPARQL Protocol's `default-graph-uri` parameters rather than `FROM` clauses, so the query's text isn't edited (#265).
   The merge is a set, so a triple that the ontology and an import both state counts once. Without imports, queries name
   no default graph, so they see the store's own. Fuseki 6.2.0 and 6.4.0 give the same results either way, on TDB2 and
   in memory, for SELECT, CONSTRUCT, DESCRIBE and a bulk query's wrapper (2.14); `tests/test_loading.py` and
   `tests/test_precache.py` check it against a real Fuseki.

The job state keeps every import, whether it was loaded (with its triple count) or dropped (with why), and who imports
it. The status page lists them, and says in red how many were dropped; the ontology's home page warns the same way
(P-17). Neither Jena nor the OWLAPI expands an RDF/XML upload's external XML entities (each reads one as empty), so a
`DOCTYPE` can't read local files either.

**IRIs** ([#267](https://github.com/jclerman/browl/issues/267)): browl accepts exactly RFC 3987's absolute IRIs, with or
without a fragment, except its form for future IP versions (`http://[v1.a]/`). `browl.iris.is_iri` is the one rule,
which `browl.rdf.IRI` checks too. Every IRI is checked once, at load time, in the imports stage, on every path, so none
that breaks this reaches Fuseki, ROBOT and the reasoners, or the derived database.

- **Why:** a load should fail early, with a message an admin can act on, not late or in part. Turtle and N-Triples can
  write more (their `IRIREF` only leaves out some characters), and Jena loads that with at most a warning. But the
  OWLAPI's N-Triples parser refuses a whole fragment that holds an IRI such as `http://e.org/x#b#c`, `…/%zz` or
  `http://[bad/x`, so a page lost its axioms, even a valid entity's that only mentions the IRI, and Fuseki couldn't
  write it as RDF/XML. browl accepted all of `IRIREF` at first, on the assumption that ontologies use such IRIs. None
  of 25 published ones did (Uberon, EFO, schema.org, QUDT, DBpedia and others; about 275,000 distinct IRIs).
- **How:** the `riot` pass that lists an RDF document's imports (Imports, step 1) checks its N-Triples as they stream. A
  regex finds each IRI, a datatype too, and each distinct one is unescaped and checked once; browl remembers up to
  100,000 at a time. For Uberon (1.17 million triples, 28,413 distinct IRIs), that takes about 1 s. The regex passes
  over literals' strings, and takes the rest of a triple with its language tag, because Jena writes RDF/XML's `xml:lang`
  as it is, whatever characters it holds; without that, a crafted tag would take quadratic time on the event loop. It
  relies on what Jena escapes, which `tests/test_imports.py` pins. A line longer than 1 MiB, which the listing doesn't
  hold, keeps its first and last 64 KiB, where its subject and predicate, and its object, datatype or language tag, are;
  an IRI longer than that fails the check, as it can't be checked. An OFN document's Turtle, which the OWLAPI writes and
  which stands in for it, gets the same `riot` pass, only to be checked: one checker for every path, for one more parse
  of the Turtle.
- **The upload:** a bad IRI in it, or in the Turtle an OFN upload is converted to, fails the job in the imports stage,
  saying how many IRIs and quoting the first ten; the app's log lists up to 1,000.
- **An import:** a fetched import with a bad IRI is dropped, a warning like any other dropped import (A-4), its
  reason quoting the first; the app's log lists only the first ten, as imports are third parties' content. Its own
  imports aren't read, and the catalog maps it to an empty ontology.
- **Results aren't checked again:** an IRI in Fuseki's results, a literal's datatype too, is checked only for `IRIREF`'s
  characters and a scheme, for speed, as it passed the full check at load time; only one written with an escape is
  checked in full again. So a store loaded under the earlier, looser rule is still served until it's loaded again, with
  the gaps above for its invalid IRIs, whose own pages may fail.
- **RDF/XML:** `riot` refuses invalid IRIs itself there, as parse errors (`<http://e.org/a|b>`: "Bad character in IRI
  path"), so such an upload fails, and such an import is dropped, with Jena's message, not the check's. Jena resolves
  dot segments (`a/../b` to `b`) in Turtle and RDF/XML; the check sees IRIs as resolved, as the loader loads them.

**Language tags** ([#393](https://github.com/jclerman/browl/issues/393)): browl accepts the parts of BCP 47 (RFC 5646)
that ontologies use: a language of 2 or 3 letters, then optionally one extended language (`zh-yue`), a script
(`zh-Hant`) and a region (`en-US`, `es-419`), in any case. `browl.language_tags.is_language_tag` is the one rule, for
loaded documents and `LANGUAGE_RANKING`. Every tag is checked in the imports stage, by the same `riot` pass as the IRIs.

- **Why narrower than BCP 47:** it allows any number of variants (`de-1996`), extensions and private-use parts
  (`en-x-mine`), so a tag has no longest length; without them, it has 16 characters at most. None of the 46 distinct
  tags in 25 published ontologies (55,005 tagged literals) has any. Without a check, a malformed tag such as RDF/XML's
  `xml:lang="en_US"`, which Jena loads with only a warning, made browl fail later, when it read the literal back.
- **An unsupported tag** fails the upload, or drops the import, as an invalid IRI does, with the same limits on how many
  are quoted and logged.
- **Tags Turtle's grammar forbids**, such as `en_US`, stop `riot` reading Turtle, and so an OFN document too, whose
  Turtle the OWLAPI writes with them. Its error doesn't mention the tag, so when it fails, browl looks for such tags in
  the first 64 MiB of the Turtle, and if there are any, reports the unsupported tags instead of the parse error.
  The OWLAPI lowercases tags, so an OFN document's are quoted in lowercase.
- **A language that isn't registered** with IANA (`jp`, for `ja`), or an extended language after a language it isn't
  registered for (`en-yue`), is loaded, with a warning on the status page that lists the first ten in each document. It
  isn't refused, because browl's copy of the registry may be out of date, and because W3C's Time ontology, which others
  import, uses `jp`. The script and region aren't looked up.
- **In `LANGUAGE_RANKING`**, both stop browl starting, as the admin can correct a setting at once.
- **The registry** is the one in the `iana-bcp47` package, so upgrading the package updates it. browl uses a private
  module of the package, which is new, so its version is pinned exactly, and tests check what browl gets from it against
  the registry's text.
- **Line breaks:** Jena writes RDF/XML's `xml:lang` as it is, so a line break in one splits its triple's line, and what
  follows can look like triples. A tag is therefore taken to run to the first line that ends as a triple does; and if
  the N-Triples show no unsupported tag, those Jena itself warned of ("Language not valid") are reported.
- **Results aren't checked again**, as for IRIs: a tag in Fuseki's results, and in the API's responses, is checked only
  for letters, digits and hyphens. So a store loaded before this check is still served.

**The sandbox** (P-30): ROBOT and the OFN lister (`browl.ofn`) run in the `sandbox` container, so an import that gets
past the listing reaches no network and nothing secret; the job fails, naming it.

- The app connects to `browl.sandbox` on a Unix socket in a shared volume (mode 0600; both run as the image's user, uid
  10001), sends the command, and reads its output lines and exit status. The time limit, the free-space watch and
  cancellation stay in the app: it closes the connection, and the runner stops the process group. That stop is best
  effort: if the runner's status doesn't come within 10 s, the app logs a warning and the stage goes on. The app never
  gets the Docker socket. Without `SANDBOX_SOCKET` (tests, development), the tools run in the app's container.
- The container is the app's image with no network (`network_mode: none`, so no DNS either), a read-only file system
  with a 256 MB tmpfs `/tmp`, no capabilities, `no-new-privileges`, caps on processes and open files, the image's user
  set explicitly, and only the image's environment (no `.env`). Of the app's volumes it mounts only the socket's and the
  jobs volume, the latter at `DATA_DIR/uploads` as in the app, so the paths the app sends hold there too. Each upload
  removes the earlier jobs' files, so it holds only the current job's: the upload, fetched imports, catalog and outputs.
  Not the data volume (job database, users, derived database) nor Fuseki's.
- **The outbox** (P-64): the sandbox mounts the jobs volume read-only, and only its `outbox/` directory read-write, a
  second mount of the volume's subpath (`volume.subpath`, Docker Engine 26 and Compose 2.26 or later). So a tool that ran
  code there can't create, replace or symlink anything the app wrote: the upload, the fetched imports, the catalog. The
  app keeps one read-write mount of the whole volume, so `outbox/` and the job's directory are on one mount:
  - ROBOT (`--output`) and the OFN conversion (its Turtle and imports listing) write to `outbox/`, each output under a
    name of its own (`browl.outbox.outbox_path`).
  - Once a tool has succeeded, the app checks each output with `lstat`: a regular file, not a symlink or directory,
    with one link. It moves it into the job's directory with `rename()`: atomic, no copy, so peak disk use doesn't
    grow, and nothing followed. Then, where only the app writes, it checks it again, as the sandbox could have swapped
    it in between. Anything else fails the stage, naming the file, and is removed, so nothing is loaded or served from
    it. Python opens of a job's files (the imports listing, the prefixes read from a converted upload, downloads
    compressed or decompressed as they're sent) add `O_NOFOLLOW`, as defense in depth.
  - The app empties `outbox/` (storage table) but never removes it: the sandbox's mount would then hold a directory no
    longer on the volume. It also empties it at startup after an interrupted job. As the sandbox runs as the app's
    user, it can set modes that stop the removal; the app restores them, removing relative to directory descriptors
    so no symlink is followed, and only logs a failure, so it doesn't fail an upload or hide a stage's own error.
    The free-space watch while a tool runs is on the job's directory, on the same volume.
  - Docker mounts only a subpath that exists, and the sandbox starts before the app, so a one-shot `jobs-init`
    service (the app's image, the image's user, no network, read-only file system) creates `outbox/` first; the sandbox
    `depends_on` its completing. A fresh volume and one from before P-64 both get it at `up`, with no manual step; once
    there it stays, so a reboot, which restarts the sandbox without `jobs-init`, finds it.
  - An engine older than 26 doesn't know subpaths, and could mount the whole volume read-write in the outbox's place.
    The runner (`python -m browl.sandbox SOCKET /data/uploads`) refuses to start unless the volume is read-only, the
    outbox writable, and the two different directories (`check_jobs_volume`); `browl` refuses Docker Engine before 26
    and Compose before 2.26.
  - The runner also checks that the outbox is the volume's own `outbox/`, not another volume or a tmpfs an override
    mounts there, where every tool stage would fail with "wasn't written": the inode the read-only root's listing gives
    for `outbox` is the directory under any mount, and must match the mounted outbox's device and inode. It needs no
    write. Its limit: it trusts the listing's inodes. Where the listing gives none for `outbox`, it can't tell, and
    only logs a warning. A file system whose listing gives other inodes than `stat`, as overlayfs can, would be
    refused; Docker's volumes aren't on one, as `overlay2` can't run on overlayfs.
  - Without `SANDBOX_SOCKET` (tests, development), the tools write to the same outbox and the same moves and checks run.
- Checked in CI's Compose job (`docker/sandbox-check.py`): an import missing from the catalog, by `http:` from the
  app's container and by `file:` of the job database, fails the run naming it, with no request received and the file
  not found, with or without the JVM's no-network options. Run in the app's container instead, ROBOT read the file,
  and without those options fetched the URL. The same check shows that the sandbox can't create, replace, remove or
  symlink anything on the jobs volume outside `outbox/`, nor move or link a job's file into it, and that a symlink,
  directory or file with two links left in `outbox/` as an output fails the move, naming it (P-64).
- A container rather than Landlock in the app's container, which would be lighter: Landlock is unverified on Docker
  Desktop's kernel and under Docker's default seccomp profile, and Linux-only, while a container gives the same
  isolation wherever Compose runs.

**Why the ontology goes in the default graph** (measured in P-3, NCBITaxon loaded with `tdb2.xloader` in the app
container, Fuseki with a 2 GB heap): TDB2 indexes named graphs separately, so a named graph costs about 2.2× in store
size and load time (5.2 GB and 358 s, against 2.4 GB and 165 s in the default graph); page queries ran at the same speed
on both. Keeping only the imports in named graphs means an ontology without imports pays nothing. Adding Uberon as an
import (11 s; the store grew to 3.2 GB), the merge cost about 1 ms per page at one client (median 4.0 against
2.8 ms) and nothing measurable at 16 (682 against 641 pages per second). An explicit `{ … } UNION { GRAPH ?g { … } }`
was no faster, and returns a triple once per graph that states it. Fuseki's alternative, `tdb2:unionDefaultGraph`,
would put every triple in a named graph and hide the default graph.

**Heap sizes:** the app starts no JVM: render workers parse each page's fragments, each with its own small heap
(`RENDER_WORKER_HEAP`, 64 MB; 2.1, Isolating page work). A worker's JVM runs with `-XX:+ExitOnOutOfMemoryError`, so a
heap failure ends that worker (exit code 3) instead of carrying on, as the error can also kill JPype's internal
reference-cleanup thread ([S-1 findings](../research/S-1/README.md)); the pool replaces it, and fails only that panel,
for good, as it would fail again on every retry. A render's input is at most `RENDER_MAX_BYTES` (4 MB), which caps the
CONSTRUCTs that fetch it; other CONSTRUCTs are capped at 64 MiB (`CONSTRUCT_MAX_BYTES`), and any result's line at 16 Mi
characters.

Fuseki's heap defaults to 1 GB (`FUSEKI_HEAP` in `.env`, read by the compose file). Measured in P-3 on NCBITaxon, with
the bulk pre-caching queries ([2.5](#25-derived-data-pre-caching)) and then page queries from 1 and 16 clients: the heap
held 430–490 MiB after garbage collection at its peak, during the bulk name-dictionary query, so 1 GB leaves about 2×
headroom. 512 MB was too tight (constant collection; median page time at 16 clients rose from about 22 to 92 ms), and at
256 MB the dictionary query ran out of memory. Page throughput didn't differ measurably between 1, 2 and 4 GB; runs
varied more with how much of the store the OS had cached. TDB2's store is memory-mapped, so memory not given to the heap
caches the store. Raise the heap for ontologies larger than NCBITaxon or with large imports, whose bulk queries go
through the imports' merge (not measured). On `OutOfMemoryError` Fuseki exits and Compose restarts it; without that, it
hung after one and answered nothing. Remeasured for the move to Jena 6.4.0
([findings](../research/jena-6.4.0/README.md)): with no page load, the dictionary query holds about 290 MB of live
objects (after a full collection) on 6.2.0 and 6.4.0 alike, and both bulk queries complete at the same speed with a heap
as small as 384 MB. P-3's 430–490 MiB is the heap after ordinary collections, which still holds garbage, and the 512 MB
it found too tight slowed its page queries, not the bulk queries.

**Fuseki's container memory** is the heap plus about 0.5 GiB: plan 1.5 GiB for it at the default heap
([S-6 findings](../research/S-6/README.md)). Fuseki 6.2.0 set Jetty's HTTP output buffer to 5 MB, which Jetty's buffer
pool doesn't keep, so every response allocated a new 5 MB direct buffer that only garbage collection freed (Jena's
[GH-4084](https://github.com/apache/jena/issues/4084), fixed in 6.3.0). Under page load the JDK called `System.gc()`
about once per 1 GB of buffers, glibc kept much of the freed memory, and the container grew to 2.6 GiB of anonymous
memory (3.9 GiB in `docker stats`, with the store's cached pages). Capping the direct buffers alone cost up to three
quarters of the page throughput. So the Fuseki image starts it with a `jetty.xml` (`docker/fuseki/jetty.xml`) that does
what Jena's fix does: a 2 MB output buffer, from a buffer pool on the connector that keeps buffers that large (at most
64 MB of them). Otherwise it sets up the server as Fuseki does (header sizes, error handler, and a thread pool of 4–20,
which was 2–20 before 6.4.0), and takes the address and port from `FUSEKI_HOST` and `FUSEKI_PORT`. Jetty's default 32 KB
buffer, unpooled, measured about the same, but a larger buffer keeps a real error status for more of the responses that
fail partway ([2.14](#214-risks)). Direct buffers are capped at 128 MB (`-XX:MaxDirectMemorySize=128m`), above the
pool's 64 MB plus 20 requests' buffers in use; NMT measured 14–21 MiB. Should the cap be reached, the request fails with
`OutOfMemoryError: Cannot reserve … direct buffer memory`, which `-XX:+ExitOnOutOfMemoryError` doesn't catch (Java code
throws it, not the JVM), so Fuseki keeps running: S-6 saw this with a 64 MB cap and Fuseki's own buffers. On NCBITaxon,
Fuseki's anonymous memory then stays under 450 MiB under 16-client load and peaks at about 1 GiB during the bulk queries
(the heap at 650–790 MiB committed, plus about 140 MiB of JVM overhead and pooled buffers). Pages are faster than with
Fuseki's own setup: 528 and 769 per second at 1 and 16 clients, against 302 and 573. S-6 measured all of this on Fuseki
6.2.0.

browl runs Jena and Fuseki 6.4.0 ([findings](../research/jena-6.4.0/README.md)), which loads and serves pages as fast as
6.2.0, with the same memory idle and under page load. Its own server setup pools 2 MB output buffers too, though without
the `jetty.xml`'s 64 MB cap on the pool, and measured the same memory and speed without the file (direct buffers 14–18
MiB); the `jetty.xml` stays only because it also sets Fuseki's address and port from the environment (`FUSEKI_HOST`,
`FUSEKI_PORT`), until those are set another way (#319). One thing changed: during NCBITaxon's bulk queries Fuseki's
anonymous memory peaks at 1.2–1.3 GiB rather than about 1 GiB, as the heap fills its 1 GB. That's garbage, not live
data: Caffeine 3.3.1, which Jena 6.4.0 bundles in place of 3.2.4, lets more of TDB2's node-cache entries reach the old
generation before they're evicted (6.4.0 with Caffeine 3.2.4 swapped in measured as 6.2.0). The heap needed is the same,
and the peak stays within the 1.5 GiB planned.

`docker stats` counts the store's pages the kernel has cached for Fuseki, which it gives back when anything else needs
the memory. Without a limit that cache fills spare memory (about 1.6 GiB in `docker stats` under 16-client load on
NCBITaxon), so judge Fuseki's needs by the cgroup's anonymous memory, not by `docker stats`. A memory limit doesn't
lower what Fuseki needs; it contains a runaway Fuseki (a heap set too large, a leak), which is then killed and restarted
instead of squeezing the app or the host. So the limit is optional: `FUSEKI_MEM_LIMIT` in `.env`, read by the compose
file, with none by default, since a fixed one wouldn't follow `FUSEKI_HEAP`. Set it to the heap plus 0.5 GiB, and raise
it with the heap. On Fuseki 6.2.0, at 1.5 GiB, and even at 1 GiB, nothing was killed under 16-client load and the bulk
queries; the kernel evicted the store's cached pages instead, and the bulk queries slowed from 40 s to 45–50 s. On 6.4.0
the bulk queries alone take Fuseki's anonymous memory, which the kernel can't evict, to 1.2–1.3 GiB at the default heap,
so don't set the limit below the heap plus 0.5 GiB. Below 1,792 MiB the JVM picks SerialGC instead of G1, which made no
difference here. A 768 MB heap passed the bulk queries but saved nothing.

**Logs** ([#384](https://github.com/jclerman/browl/issues/384)). Docker doesn't limit a container's log by default, and
Fuseki logs every query's full text: a small server serving RadLex to crawlers got 2.2 GB of it a day, until its disk
was full. So:

- **Every Compose service's log is capped**, from one YAML anchor, by default at 5 files of 50 MB
  (`BROWL_LOG_MAX_FILES`, `BROWL_LOG_MAX_FILE_SIZE`; 2.12). The `json-file` driver is named, since Docker refuses these
  options with some others, such as `journald`, which a host may have as its default. On Kubernetes the kubelet rotates
  the logs.
- **Every query has a name.** `FusekiClient` sends only a `NamedQuery`, never a plain string, and starts each with a
  comment before the prologue: `# entity-axioms.rq <IRI>`, the IRI only if the query is about one entity. A query in a
  file has the file's name (`sparql_file`). The name and IRI are checked, so neither can end the comment and add to the
  query.
- **Fuseki logs the name, not the text** (`docker/fuseki/log4j2.properties`): the comment, then the result's line, with
  its duration. `FUSEKI_LOG_QUERIES=full` logs everything, as Jena does by default. Warnings, errors, the startup and
  other requests, such as an update, which browl never sends, are logged whole either way, and an unknown value means
  `names`, so a typo doesn't lose the log.

### 2.5 Derived data (pre-caching)

Built once per load from bulk SPARQL queries, one per kind of data, and stored in the derived SQLite database. Bulk
results stream from Fuseki at about 100 K rows per second whatever the query looks like, so pre-caching NCBITaxon takes
about a minute ([S-4 findings](../research/S-4/README.md)). The tables (`browl.derived.SCHEMA`, P-9), whose columns
are documented in [`SCHEMA.md`](SCHEMA.md):

| Table | Holds | Filled from |
| --- | --- | --- |
| `entity` | The ontology and every declared class and property, (P-47) every declared named individual, and (P-51) every annotation property the ontology uses, declared or not ([2.8](#28-entity-pages)): its IRI, type, URL path and fragment (2.3), display name and CURIE, and whether it's an undeclared annotation property that OWL 2 DL requires to be declared (`undeclared`; never a built-in; by the files' declarations as uploaded, [2.8](#28-entity-pages)), and _(P-39)_ whether its IRI is deprecated (`deprecated`, U-46). Its types are the properties' kinds every other reader uses (the annotations panel, the axiom counts): an undeclared property's is decided here, as the OWLAPI reads it | The entity-list query (every declared class and property with its type, and from P-47 `owl:NamedIndividual`; the ontology's IRI comes from the header query): 22–29 s on NCBITaxon, 3.03 M rows. The whole hook, which computes each batch's URLs and inserts it before reading the next, takes 25–26 s, and the table and its indexes 530–650 MiB (P-10). Individuals cost what classes do; Uberon's 67 add 4 KiB, and the hook's time is unchanged (P-47). The used annotation properties come from further queries (Annotation properties' pages, [2.8](#28-entity-pages)): on NCBITaxon they add 4–5 s, bringing the hook to 29–30 s, and 4 rows; the `undeclared` column adds 2.8 MiB, to 684 MiB with the indexes ([`research/P-51`](../research/P-51/README.md#cost-on-ncbitaxon-before-and-after)) _(P-51)_. `deprecated` comes from the deprecation hook's one bulk query (below) _(P-39)_ |
| `member` _(P-48)_ | Each class's members, numbered from 0 in the Individuals tab's order, so a class's count is its last position plus one; and every named individual, under the stand-in class id 0 (`ALL_INDIVIDUALS`), for the list page (U-18, [2.8](#28-entity-pages)). Each row has the individual's type count (`type_count`) and the class's place among its types by name (`type_index`; NULL for the stand-in's), and an index by individual and `type_index` lists its types in name order | One bulk query (`member-types.rq`) of the `rdf:type` triples whose subject is a named individual and object a declared class (asserted, or inferred where a reasoner ran), from the individuals, so it's quick whatever the ontology's size; kept where both are entities, each once, and the stand-in's rows from `entity`. The members hook runs after the names hook and numbers them in SQLite by casefolded display name (the Usage tab's `sort_name`, registered as a function), then IRI. The hook takes 0.02–0.03 s on Uberon (67 individuals, 49 typed) and HPO, and adds nothing measurable on NCBITaxon, which has none; `member` and its index are a page each ([`research/P-48`](../research/P-48/README.md)) |
| `name_value` | Name-property values, for display names, one row per direct and per RDFS-entailed property | The name values query, through a property path (below): 41–48 s on NCBITaxon, 3.56 M rows. The whole hook, which also sets each entity's CURIE and display name, takes about 85 s ([P-11 findings](../research/P-11/README.md)) |
| `edge` | Parent → child per hierarchy (classes; each property type), between equivalence-group representatives | The edges query (subclass, sub-property and equivalent-class triples): 20–21 s on NCBITaxon, 3.02 M rows. The whole hook, which also groups, counts and inserts `equiv_group` and `counts`, takes about 42 s and 0.9 GB, and `edge`, `counts` and their index 164 MiB; on Uberon and HPO, 0.5 s ([P-12 findings](../research/P-12/README.md)) |
| `annotation_value`, `search_property`, `sub_property` | Every string value of each annotation property, under the property it's asserted with; each property, name-like or prose, searched by default or not, with its value count; and each property's sub-properties, transitively ([2.6](#26-search), P-42) | The annotation values query and a sub-property path query: on NCBITaxon, 9.77 M values, about 2 minutes for the query ([P-42 findings](../research/P-42/README.md)), and 295 MiB, with a 114 MiB index by entity |
| `search_value`, `search_lane`, `common_value` | The search index (P-19): each name-like value that isn't empty once normalized, keyed in the order search ranks values within a _lane_ (the values of one entity type, property, language, and whole value or word), and each lane with its longest value; and the values too common to list, counted by type ([2.6](#26-search)) | `annotation_value` and `entity`, in SQLite: on NCBITaxon, 107 s and 957 MiB for its 3.7 M values that aren't common (P-42), where its 3.03 M labels took 46 s and 828 MiB ([P-41 findings](../research/P-41/README.md)) |
| `search_local_part` | The local parts of the entities' CURIEs, normalized, by type, so a query matches a CURIE's local part as a word ([2.6](#26-search), CURIEs and IRIs) | `entity.curie`, in SQLite, by the search hook: on NCBITaxon, 4.5 s and 104 MiB for 3.03 M CURIEs, 72 MiB as `NCBITaxon:…` ([P-52 findings](../research/P-52/README.md)) |
| `mention_trie`, `mention_id`, `mention_name` _(P-88)_ | What finds the entities mentioned in a text ([3](#later), Entity mentions in prose): a marisa-trie, in one row, of the tokens of every name a search reads by default, of the ID properties' values (`ID_PROPERTIES`) and of the entities' IRIs, CURIEs and IDs; from each ID in it, by type, to the entities whose own it is; and from each name, by property, to its `annotation_value` rows | `annotation_value` and `entity`, in SQLite, by the mentions hook, after the search hook: on NCBITaxon, about 55 s for 3.67 M names and 3.03 M entities' identifiers, 36 MiB for the trie, 119 MiB for `mention_id` and 58 MiB for `mention_name`; about 1 s and 5–6 MiB in all on HPO, Uberon and RadLex ([P-88 findings](../research/P-88/README.md)) |
| `equiv_group` | Entity → group representative, for groups of more than one | Union-find over `owl:equivalentClass` between named classes, and over cycles of edges (below) |
| `counts` | Per node: immediate children, distinct descendants | `edge`, in Python (below) |
| `root` | Each hierarchy's roots, which the tree pages start from (P-18) | `edge`, in Python: found on demand, they'd take a scan of `counts` and a lookup in `edge` per node, 1–2 s on NCBITaxon |
| `usage_root`, `usage_ref`, `usage_blank` | The blank-node owner map (P-27): each blank-node root that's a usage, with its kind, owner, predicate and store label; the entities each is a usage of; per entity, its triples with a blank subject | One bulk query over the blank nodes, found by their types and predicates (`owner-map.rq`, `browl.precache.owner_map`): 5–7 s on Uberon and HPO; on NCBITaxon 26 s, 2.69 M rows ([S-7 findings](../research/S-7/README.md)). The whole hook takes 9 s on Uberon, and 34–49 s on NCBITaxon, where it grows the process by 0.33 GB; NCBITaxon's tables are 78 MiB (P-27a) |
| `hash_prefix` | Distinct URL paths that have hash entities under them | `entity` |
| `datatype` _(P-60)_ | Every declared datatype: its IRI, display name, CURIE and deprecation, as `entity` holds them. Apart from `entity`, which holds what has a page, until datatypes do (U-52) | The entity-list query, then the hooks that name and mark `entity` |
| `list_item`, `list_index`, `list_count`, `list_field` _(P-60)_ | The entity lists of the JSON API ([2.13](#213-url-space-for-the-services-own-pages)) and the Advanced search page: `list_item` numbers every IRI of an entity or datatype once, however many types it has, by case-folded display name, then IRI; `list_index` is an FTS5 index over them, below; `list_count` counts them by their set of types and deprecation, for exact totals; `list_field` has the most terms in any name, which limits a search | `entity` and `datatype`, once named: 29 s on NCBITaxon and 168 MiB (39 for `list_item`, 130 for `list_index`), on a derived database of 1,037 MiB (P-48's); see Entity lists, below |
| `type_count` | How many entities have each type, for the home page (U-1); a punned IRI counts once per type. Undeclared annotation properties other than built-ins aren't counted; used built-ins are (U-55) | `entity`, by one `GROUP BY` at the end of the entities hook (P-17): counted per view, it'd scan NCBITaxon's 3 M rows |
| `axiom_count` | How many of the ontology's own axioms there are of each kind: logical, declaration, annotation, datatype definition, for the home page (U-1) | Four aggregate queries on the default graph, and the properties' kinds from `entity` (`browl.precache.axiom_counts`, P-17; [2.8](#28-entity-pages), The axiom count): 15 s on NCBITaxon |
| `prefix` | CURIE prefix → namespace | The built-in ones, overridden by the ontology file's own, overridden by `EXTRA_PREFIXES` ([2.7](#27-display-names)) |
| `meta` | Ontology IRI, version IRI, title, `owl:versionInfo`, reasoner used, load time (the job's start), generation number | The ontology header query (below) and the job |
| `build_key` | Component → build key (below) | `browl.precache.keys` |

Entities are referred to by `entity.id`, a dense integer (e.g. for descendant bitmaps); an IRI declared with several
types (punning) has a row for each. Each table's secondary indexes are created once it's filled (below). The database is
rebuilt on every load, so it has no migrations: a file built for another generation, or with other build keys (below),
isn't current, and is rebuilt ([2.4](#24-load-pipeline), App restart). Pages read it, never Fuseki, for whole-ontology
data (N-4), through `browl.pages.read_derived`: the file is opened read-only and immutable, so reads take no locks, in
the thread pool, from a pool of connections. Once a newer generation is read, the older one's connections are closed, so
none keeps a deleted file's space in use; the app closes them all at shutdown.

**Whole-ontology statistics.** A statistic of the whole ontology, such as the most descendants any class has, is best
worked out in a module-level function cached with `browl.caches.lru_cache` (2.10, Cache report) and keyed to the load, so
that no page's work grows with the ontology for it. On a miss, the function runs one query. It's called once as a load
ends, and at startup, off the event loop, so that the value is there before a page needs it; if that fails, the first
page that needs it works it out. This is a recommendation, and for statistics of the whole ontology alone: a value stored
for each entity or property is as quick to read where it's needed.

- The key is the file the value comes from (`browl.database_file`): its path, which has the data directory and the
  generation, with its inode and modification time, as each build writes a new file. So a new load, or a file built
  again, never gets an old value.
- `browl.hierarchy.root_statistics` has a hierarchy's number of roots and most descendants, and
  `browl.usage_tables.most_usages` the largest usage count in a property hierarchy, worked out just before the usage
  table is marked ready: 3 ms for 5,000 properties.

**Build keys.** A file is current exactly when the code and settings that would build it now are the ones that built it.
It stores a key per component (`build_key`): `schema`, a hash of the SQL (`SCHEMA`, `INDEXES`); `meta`, for the ontology
header (`browl.precache.header`); and one per hook, by name. Their code's hashes are computed once per process, and a
file whose components or keys differ, or that has none (built before them), isn't current. The key of `meta` or a hook
hashes its code: its module and every browl module it imports, directly or not, found by parsing their imports
(except under `if TYPE_CHECKING:`, as those don't run), each as its syntax tree without docstrings; the files it
loads, which pre-caching code reads only through `browl.precache.core.sparql_file`, with a string literal, so the parse
finds them; the versions of the third-party distributions those modules import; and Python's major and minor version.
It also hashes the values of the `Settings` fields the hook declares (`@hook("base_url", "reserved_prefix")`;
`header.SETTINGS`), and only those.

- **Why computed keys:** a hand-raised schema version can be forgotten, leaving a stale file taken as current; a key
  can't. A component's key covers only its own closure, so a hook's module imports only what it uses (one module per
  hook, in the `browl.precache` package), and an edit elsewhere, e.g. to `browl.loading`, rebuilds nothing.
- **Why no docstrings or comments:** on a large ontology a rebuild takes minutes, so changes that can't alter what's
  stored don't cause one.
- **Why settings:** a changed `BASE_URL` changes every entity's URL, so a restart with it rebuilds the file. Only the
  declared fields count, so e.g. rotating a secret doesn't.
- **The guarantee** is a test (`tests/test_precache_keys.py`): it runs the header and each hook against a stubbed
  Fuseki, tracing the browl code that runs (`sys.monitoring`), the files under `browl/` it opens (audit events) and the
  settings it reads, and fails, saying what to do, if the component's key doesn't cover one. A hook's own code paths
  that the stub doesn't reach, and files read when its module is imported, are left to review.
- **Outside the keys:** the stage itself (`browl.precache.stage`): which hooks run and in what order, the dataset they
  query, and the build's thread and swap. It imports the loader and the job runner, so keying it would rebuild every
  file on edits that can't change what's stored. Code that decides what's stored belongs in a keyed module instead,
  e.g. the choice of default graphs (`PreCacheContext.default_graphs`, in `browl.precache.core`). Adding or removing a
  hook changes the components, so it rebuilds; reordering hooks, and edits to `browl.precache.keys`, are left to review.

**Pre-caching hooks** (P-9). The stage reads the ontology's header (below), starts the file with its `meta` row, then
runs the hooks in `browl.precache.stage.HOOKS` in order (each in a module of its own), so a hook may read tables an
earlier one filled: P-10 (entities), P-39 (deprecation), P-11 (names), P-12 (hierarchies), P-19 (search), P-88
(mentions), and P-27 (the blank-node owner map). Each gets the Fuseki client, the generation's dataset, the default
graphs that merge in the imports if any were loaded, and a writer. A SQLite connection must stay on one thread while the
queries stream on the event loop, so the build runs on a single-thread executor that owns the connection, and hooks hand
it rows in batches (`browl.precache.core.batched`). So a hook's work never blocks the event loop, but its Python work
holds the GIL, slowing requests served meanwhile: e.g. on NCBITaxon, the names hook's normalizing and the hierarchies
hook's turning rows into arrays and counting descendants. That's accepted, as loads are rare and pages are still served.
(The `sqlite3` module releases the GIL while SQLite runs a statement.) Python code gives it up every few milliseconds;
a C call that holds it for seconds would stall every request, so the mentions' trie is built in a process of its own
(below).
Every bulk query goes through `PreCacheContext.bulk_select`, which checks that it's complete ([2.14](#214-risks)); hooks
get the plain client too, for small queries, but nothing stops one using it for a bulk query, so review checks they
don't. Any hook's failure fails the stage. A hook creates the indexes of each table it fills when it's done
(`DerivedWriter.create_indexes`), which is faster than keeping them up to date while filling, so later hooks can use
them (e.g. P-11 maps IRIs to `entity.id`); an index on a column a later hook fills is a group of its own, which that
hook creates (`entity.curie`'s, by the names hook: on NCBITaxon, setting the CURIEs with it in place took 13 s longer
than building it after, P-52); the build creates any left, then runs `ANALYZE`. Where it can, a hook inserts
into a `WITHOUT ROWID` table in its key's order. The build runs with no journal or syncing until the end, a 256 MiB page
cache (SQLite's default 2 MB thrashes on these inserts and spills the index sorts early), and up to 4 helper threads to
sort.

**The mentions' trie** _(P-88)_. marisa-trie holds the GIL for its whole build, 4.4 s on NCBITaxon, and takes several
times its keys' size in memory. So the mentions hook writes the keys to a scratch file, on the database's thread; a child
process (`python -m browl.trie_builder`) reads them and writes the trie to another; and the hook stores that in
`mention_trie` and fills the other two tables with its numbers. The longest stall of the event loop during the hook is
then 0.03 s, for 3 s more in all ([P-88 findings](../research/P-88/README.md#stalls-while-it-builds)).

- **It's run by `run_process`**, as the load's other tools are, so a cancel stops it, and so do low disk space and a time
  limit (`TRIE_TIMEOUT_S`, 10 min); but not in the sandbox, as it's browl's own code and reads only text. Any failure
  fails the load, and says why.
- **Scratch files** (`browl.derived.scratch_path`) are beside the database being built, whose build deletes them at its
  end, once the child has stopped and the database's thread is done. On NCBITaxon, the keys take 299 MiB.
- **The keys are limited** to a cost of 750 MB in all (`KEY_BUDGET_BYTES`); over that, the load fails. A key costs its
  bytes and 12 more (`KEY_OVERHEAD_BYTES`), because the build takes about 100 bytes of memory for each key, however
  short, and up to 8 for each of its bytes. Building then takes at most about 8 times the cost, 6 GB, whether the keys
  are many or long ([P-88 findings](../research/P-88/README.md#memory-to-build-it)). NCBITaxon's 9.7 million keys have
  304 MB, and cost 421 MB.
- Every ontology takes this path: for a small one, the child costs about 0.15 s.

**Deprecation** _(P-39, U-46)_. The deprecation hook (`browl.precache.deprecated`), right after the entities hook,
sets `entity.deprecated` from one bulk query of every `owl:deprecated` annotation assertion on an IRI, in the ontology
or its imports (`deprecated.rq`); an axiom's annotation, with a blank subject, isn't read. A value is true if it's
`"true"` or `"1"` as an `xsd:boolean`, surrounding whitespace ignored, or a plain `"true"` (`xsd:string`, or
`rdf:PlainLiteral` with `"true@"` too), case ignored; anything else, a language-tagged string included, isn't.
Deprecation is per IRI, so every pun of an IRI shares it, and one true value makes it deprecated. Measured on S-4's
stores (`browl-fuseki`, the dev stack's heap), the query and the test took 16 ms on Uberon, for 1,392 assertions, and
7 ms on NCBITaxon, for 50, warm (152 ms and 90 ms cold); marking them in `entity` took 21 ms and 1.4 ms.

**The ontology's IRI** comes from the default graph only, the ontology without its imports: an `owl:Ontology` IRI that
nothing there imports, since an OFN upload's converted Turtle may declare the ontologies it imports. If several remain,
the alphabetically first is taken, so the choice is stable, and a warning logged; likewise for several version IRIs.
The result is read as it streams, keeping only that ontology's values, and one of more than `HEADER_MAX_ROWS` rows
fails pre-caching, so an upload that declares millions of ontologies can't hold the job lock while they're all read.
The same query reads that ontology's title and `owl:versionInfo`, literals only. The title is the first property's
value among `dcterms:title`, `dc:title`, then `NAME_PROPERTIES`, chosen by language ranking ([2.7](#27-display-names))
then lexical order, with a warning if several tie; a blank value (only spaces, tabs and line breaks) isn't one; without
one, pages show the IRI. Several `owl:versionInfo` values are chosen the same way, with a warning. The version shown is
the version IRI, else the version info. The rest of the ontology's annotations aren't stored: the home
page (P-17) queries Fuseki for them.

An earlier design had a `usage` table in the derived database, because the OWLAPI can't find annotation assertions
by value. Fuseki can (`?s ?p <entity>`), so P-27 keeps two things instead ([S-7 findings](../research/S-7/README.md)):

- **The blank-node owner map** (`usage_root`, `usage_ref`, `usage_blank`), built by a pre-caching hook
  (`browl.precache.owner_map`), so the Usage tab can find references that reach an entity through blank nodes
  ([2.8](#28-entity-pages)). It holds:
  - one root per top-level triple with a blank object: its owner, predicate and blank-node label (stable for a
    TDB2 store). A store can share one blank node between several subjects' axioms, as Uberon's does, so a root is
    the triple, not the blank node;
  - one root per blank node nothing links to (general class axioms, n-ary axioms, negative property assertions, SWRL
    rules), with no owner;
  - one root per reified `owl:Axiom` with IRIs in its annotations, owned by its `owl:annotatedSource` if that's an
    IRI. Only its annotations' IRIs count as references: its source, property and target repeat an axiom counted
    already, as do the IRIs within a blank source or target, a copy of the main triple's node, so an axiom annotated
    with an entity it also names is one usage of it, not two _(P-27b)_. An annotation on a blank node's axiom (a
    general class axiom's, or an axiom annotation's, which is an
    `owl:Annotation`) is part of that node's root, as it's the same axiom. A blank `owl:annotatedTarget`, or a blank
    `owl:annotatedSource` that doesn't hold the main triple, is a copy of the main triple's node, and no root;
  - each root's IRIs: the objects reached through blank nodes (but OWL and RDF types, and `rdf:nil`), and the
    properties of annotations on any blank node. Only entities are kept, by their IRI's first `entity.id`, as only
    entities have a Usage tab: `usage_ref` records which roots are which entities' usages. A root isn't a usage of its
    owner, nor of a class named where a class goes in the logical part of a root with no owner that's a general class
    axiom or n-ary `DisjointClasses`, nor of a property among an n-ary property axiom's members: those are their own
    axioms, which their Overview lists. (A class punned as a property, named only as a restriction's property, is
    such an axiom's usage.) Deciding that at load keeps the Usage tab's reads to one range of `usage_ref`; a root
    that's no one's usage isn't stored;
  - one root per assertion of an anonymous individual _(P-47)_: each of its triples is a root of its own, kind
    `assertion`, with no owner, so a usage is one axiom, as the OWLAPI's are. `usage_root.object` holds the triple's
    object as the Usage tab's query names it (`<iri>`, `<_:label>`, or for a literal `"…"`, the first 16 hex digits
    of `browl.rdf.literal_digest`), since the subject and predicate alone don't pick the triple. A reified axiom on
    such an assertion is part of its root when its `owl:annotatedTarget` is the same term as the object; one on a
    class assertion to a class expression's copy is left out. A node is an anonymous individual if none of its types
    or predicates is from OWL's RDF mapping (`browl.precache.owner_map.is_mapped`); one with only annotation
    assertions isn't found by the query, so its usages are counted but not listed;
  - per entity, how many triples with a blank subject have it as object or predicate (`usage_blank`), which the count
    subtracts.

  A named individual's own axioms aren't its usages, as the OWLAPI's `getAxioms` gives them: its assertions, an n-ary
  `DifferentIndividuals`' members, a negative assertion's source, and the other individual of an anonymous one's
  `owl:sameAs` or `owl:differentFrom` (`_Root.individuals`, `_is_own`).

  The walks from the roots may visit at most a million blank nodes more than the store holds
  (`owner_map.WALK_BUDGET`), so a store whose roots share blank nodes widely fails the stage rather than run for
  hours; Uberon's and NCBITaxon's visit each about once. OWL's class expressions and lists are trees, but anonymous
  individuals can link each other freely, so a walk stops at one: a triple whose object is an anonymous individual
  names nothing within it, and each of its assertions is walked once, as its own root. A test checks that 10 K
  referrers of a 1 K-node cycle of anonymous individuals stay within the budget.

  The blank nodes are found by their types (`owl:Axiom`, `owl:Restriction`, the n-ary and SWRL types) and by the
  predicates of anonymous classes, lists, datatypes and inverse properties. Anonymous individuals are found as the
  blank subjects of `rdf:type` with a blank class or a class outside OWL's, RDF's, RDFS's and SWRL's vocabularies
  (`owl:Thing` allowed), of `owl:sameAs` and `owl:differentFrom`, and of declared object and data properties. The
  type is tested before the subject, in one `IF`: as separate filters, Jena tests `isBlank` first, decoding every
  `rdf:type` subject (18 s on NCBITaxon, against 1 s). The query takes 21–23 s on NCBITaxon, and the hook 35–37 s,
  before and after P-47 ([`research/P-47`](../research/P-47/README.md)); 9 s on Uberon and 6.5 s on HPO. Filtering
  on node kind instead gives the same map in 70 s, since it makes TDB2 decode every triple's nodes.
- **The usage table** _(P-27c)_, built in the background once a generation is live, not by pre-caching: every usage,
  keyed by the entity it refers to and its position in the Usage tab's order, so any page of any entity's Usage tab, and
  its count, is one range read ([2.8](#28-entity-pages)). It's in its own SQLite file per generation
  (`DATA_DIR/usages/{generation}.sqlite3`, `browl.precache.usage_table.SCHEMA`, [`SCHEMA.md`](SCHEMA.md)), keyed by code
  like the derived database, and used only once complete. Measured on S-7's setup
  ([`research/P-27c`](../research/P-27c/README.md)): NCBITaxon 253 s (21.9 M usages, from 24.0 M triples in all; a 528
  MiB file, 25 bytes per usage; the process peaked at 1.4 GB), Uberon 6.9–7.7 s (601 K usages, 14 MiB) and HPO 5.3–6.0 s
  (467 K, 11 MiB), before P-33 added `usage_subject` (step 5). As NCBITaxon's took about 5 minutes, the table holds
  every entity, and streaming is only for the minutes before it's ready.
  - **The build** (`browl.precache.usage_table.fill_usage_table`), on a thread of its own that owns the file's
    connection, as the derived database's is (`browl.precache.stage.on_thread`), with the generation's derived
    database attached read-only:
    1. Every entity IRI is ranked in name order, its first entity's casefolded display name then its IRI, as the tab
       sorts subjects; ids aren't numbered in name order, and no sort key is stored in `entity`. Meanwhile the
       triples the scan will read are counted, for the estimate.
    2. One bulk query reads every triple (`usage-scan.rq`), its object only if that's an IRI: a literal object is
       never read, since a property's usages are known by their place among their subject's values (`Usage.index`,
       [2.8](#28-entity-pages)). It leaves out the `rdf:type` triples whose object is OWL's vocabulary
       (`owl:Class`, `owl:Axiom`, the characteristics…) unless that IRI is an entity: 15% of NCBITaxon's triples
       (3.6 M of 24.0 M), none of them a usage. Each triple with an entity as object or as predicate, and an IRI
       subject that isn't that entity, is staged, with its subject's rank; one with a blank subject is only counted,
       for the count's correction (below). The scan is three quarters of the build, and Python-bound.
    3. The owner map's roots that are usages are staged too, under their owners.
    4. One `INSERT … SELECT` numbers each entity's usages in the tab's order with a window function, the subject's
       rank, then source, predicate, value and root, as `sorted_usages` orders a stream, into a `WITHOUT ROWID`
       table keyed by (entity, position), in key order. A subject's usages of a property as predicate are alike, so
       their place among the subject's values is the row's number less its peers' first.
    5. Each entity's usages are counted from `usage`, and its subjects as its usages less those whose subject is the
       previous usage's (a join of each row with the next by key), since a subject's usages are one run in the tab's
       order; both read it in key order, with no sort. Then another `INSERT … SELECT` groups by subject the usages of
       only the entities with fewer subjects than usages into `usage_subject`: each subject's run of positions (its
       first and how many), numbered in the tab's order, the usages with no subject as one. Any other entity's
       subjects are its usages, one each, so its n-th subject is its usage at position n, and it has no rows. So the
       JSON API's page of subjects (2.13) is a range of `usage_subject` and one range of `usage` per subject, capped,
       or for an entity with no rows one range of `usage`. _(P-33)_ On NCBITaxon only 11 of 267,509 used entities
       have a subject of several usages, with 4.3 M runs; the step took 14 s of its build, which took 270 s in all,
       and its file grew from 528 to 608 MiB (Uberon and HPO 0.4–0.6 s of 6–9 s, and 6,181 and 3,366 entities with
       runs). Filling `usage_subject` for every entity had taken 40 s and grown the file to 915 MiB, with 21.4 M runs
       of NCBITaxon's 21.9 M usages.
    6. Each entity's count is the listed usages plus the triples with a blank subject the owner map lacks, as Fuseki's
       count has them (`browl.usages.count_usages`), so the label doesn't change when the table is ready; its row also
       holds how many subjects it has, and how many of its usages are property axioms, by their kind
       (`PROPERTY_AXIOM_KINDS`): sub-property (chains included), equivalent, disjoint and inverse property axioms,
       domains and ranges _(P-74)_. The triples the owner map lacks add none, as a property axiom's subject is an IRI
       or an inverse property, which the owner map holds. An axiom whose subject is an inverse property, such as
       `SubObjectPropertyOf(ObjectInverseOf(:p) :q)`, is a root with no owner, so its kind is "no subject", and it
       isn't counted as a property axiom.
  - **Each row** stores the usage's source, subject (`entity.id`, else a term), the axiom's kind
    (`UsageKind`: from its main predicate, an assertion for any predicate not among OWL's, RDF's and RDFS's axioms',
    an axiom annotation, or no subject) and main predicate (for an assertion, its property), for U-34's filters, and
    the value's place or the root's number.
  - **The key** (`browl.precache.keys.usage_table_key`) hashes the code of `browl.precache.usage_table`, by the same
    rules as a hook's (its import closure, the files it loads, the distributions, Python's version; it reads no
    settings), and the derived database's build keys, as it refers to `entity.id` and `usage_root.id`. A file built
    by other code, or from another derived database, isn't current, and is built again; so is one built from another
    file of the same derived database (`meta.derived`, its inode and modification time), e.g. one deleted by hand and
    rebuilt, whose ids may differ. `tests/test_precache_keys.py` traces the build as it does each hook.
    `browl.usage_tables`, which runs it, isn't keyed, like the stage.
  - **When it's built** (`browl.usage_tables.UsageTables`): after each job that reaches ready, before the previous
    generation's derived database is deleted, and at startup if the ready generation's derived database is current and
    its table isn't; after a rebuild, once that's ready. The job lock isn't held, so an upload can start meanwhile, and
    the build goes on beside the load. A newer generation going live cancels an older one's build, interrupting its SQL
    statements, so it ends at once, and an older one's isn't started after it. A table is deleted with the rest of its
    generation (2.4, Replacing the served load). A build writes a temporary file, and a scratch file for the staged
    rows, and renames the table into place only once complete, so a restart during the build leaves only temporary
    files, which the next start's build replaces. A build that fails is logged, and tried again only at the next start
    or load; meanwhile the largest entities' tabs say their usages can't be shown. A shutdown cancels it, once the load
    job is, so none starts after.
  - **Workers:** a build takes a lock (`usages/build.lock`, an `flock` like the job lock), waiting for one another
    server worker holds, so two never write the same files; there's one worker (2.1).
  - **Reads** of the newest generation read share one connection, on a thread of its own, so queued reads don't hold
    the thread pool's threads; an older generation's read opens its own.
  - **While it's built** the build's Python work holds the GIL, as pre-caching's does, so pages served meanwhile are
    slower; that's accepted, as loads are rare and pages are still served. The process grows by about 1.3 GB on
    NCBITaxon, mostly the ranks and SQLite's caches (`BUILD_CACHE_KIB`, `SCRATCH_CACHE_KIB`).
  - **A-10 and P-31:** an admin can cancel the build (`UsageTables.cancel_build`; 2.4, Canceling), and its progress
    (`browl.precache.usage_table.Progress`, `UsageTables.progress`) shows, on the admin status page.

**Hierarchies** (P-12, `browl.precache.hierarchies`). Named direct parents: `rdfs:subClassOf` and `rdfs:subPropertyOf`
triples with an IRI on both sides (asserted, or inferred if a reasoner ran), from one bulk query with the
`owl:equivalentClass` triples, over the imports too. An edge counts only between two entities declared with the
hierarchy's type, so a punned IRI is in each of its types' hierarchies, and a sub-property edge between an object and a
data property is dropped. Roots are nodes with no named parent, stored in `root`. `owl:Thing`, `owl:Nothing` and the top
and bottom properties are in no hierarchy, even if declared, so the children of `owl:Thing` are roots. Without a
reasoner, only asserted edges count: a class whose only named parent is inside a logical definition, as in
`A ≡ B and (r some C)`, is a root, though a reasoner would put it under B. Unreasoned OBO editors' files often look like
this; choosing a reasoner at upload (A-3) avoids it.

- **Nodes:** classes linked by `owl:equivalentClass` form one group (a weakly connected component of the equivalences),
  shown as one node (U-9); so do the members of a cycle of edges, which OWL makes equivalent, with a warning that names
  a few of them. The cycles are found once the equivalences are merged, as strongly connected components, and merging
  them leaves none. Both run in NumPy (`browl.precache.components`), not SciPy, which would add about 120 MB to the
  app's image for this one use (#266): the groups by union-find, the cycles by Tarjan's algorithm once the nodes on no
  cycle, nearly all of a hierarchy's, are pruned. A group's representative is its first IRI, and stands
  for it in `edge` and `counts`; `equiv_group` holds only groups of more than one entity, since most have one.
  `owl:equivalentProperty` isn't grouped yet.

**Distinct descendant counts.** These need a transitive closure, not a sum over edges. _(Q19a)_ They are computed
(`count_descendants`) in a bottom-up pass in topological order, merging descendant sets. Each set is a
[roaring bitmap](https://roaringbitmap.org/) (a compressed integer set with fast unions, via `pyroaring`). Once a
node's set is complete, it's merged, with the node, into each of its parents' sets, and freed; so only the sets of
nodes still waiting for some of their children are held. Merging the other way, each node pulling its children's sets
once it has them all, would hold every set until its last parent is done: quadratic memory for, say, a chain whose
members all have one more parent. Some shapes still hold many sets at once, e.g. many parents each waiting for one
late child, so counting fails the stage once the sets hold more than `DESCENDANT_BUDGET` members (300 M, a few hundred
MB at most; NCBITaxon needs 3 M). Only the counts are stored, not the full closure. On NCBITaxon (3.0 M classes) this
took 4.2 s in S-3 and 1.7–1.8 s in the hook ([S-3 findings](../research/S-3/README.md),
[P-12 findings](../research/P-12/README.md)). Python `int` bitsets are unsuitable: their size grows with the highest
index.

**RDFS entailment** _(Q7)_. browl needs only a few RDFS entailment rules:

| Rule | What browl does with it |
| --- | --- |
| `rdfs:subPropertyOf` is transitive (rdfs5), and a value of a sub-property is also a value of its super-properties (rdfs7) | **Entailed name values:** for each property in the configured name list, values of its sub-properties are also stored under it, with `direct = false`. Jena computes them (below). _(Q8)_ |
| `rdfs:subClassOf` is transitive (rdfs11) | Covered by the descendant counts, computed in Python (above). |
| An instance of a class is an instance of its super-classes (rdfs9) | Not used: the Individuals tab (U-18, P-48) lists only direct members. Where a reasoner ran, ROBOT's ClassAssertion generator has asserted the inferred types ([2.4](#24-load-pipeline)). |

Jena computes the sub-property closure with a property path in the name values query
(`?property rdfs:subPropertyOf* ?name`, `browl.precache.names`). Its zero-length step gives the name property itself,
and it reaches each sub-property once, through cycles too. _(P-11)_

- **Why a property path:** S-4 measured it at little extra cost, and it needs nothing from Fuseki's configuration.
- **Not an RDFS endpoint** (`ja:DatasetRDFS`) over the same store: each generation's dataset would need a second,
  RDFS-inferring endpoint, configured when it's registered, beside the plain one (under RDFS inference, direct subclass
  edges can't be told apart from entailed ones), and its other entailments (e.g. types from domains and ranges) would
  have to be kept out of every query that uses it.
- **Duplicates:** a value under a name property both directly and through a sub-property, or through several, is
  stored once per name property, as direct if it's direct at all.
- **Batches:** each bulk query's batches are read and inserted in turn. Reading the next batch while the last is
  inserted saved nothing on NCBITaxon, as both threads need the GIL ([P-11 findings](../research/P-11/README.md)).

**Subclass closure, not stored.** Queries over `rdfs:subClassOf+` take up to 0.9 s on NCBITaxon, so pages never use them:
descendant counts are precomputed (above). If a later feature needs to list or count descendants on demand, the fallback
is to load the subclass closure as plain triples: 7–21 ms per query, but for NCBITaxon 59 M extra triples and about 12
more minutes of loading ([S-4 findings](../research/S-4/README.md)).

**Entity lists** _(P-60)_. A list is of every entity, or those of some types, deprecated or not, and optionally those
whose name, or a later word in it, starts with some text (`q`); always in name order. A B-tree index gives either the
matches of a prefix or name order, not both: in name order a rare prefix's matches are far apart, and a common prefix's
must all be sorted. `list_index` gives both, as FTS5 keeps each term's rows by rowid, and a row's rowid is its IRI's
place in name order (`list_item.position`). The query for any list is built by `browl.list_index.match`:

- **Types and deprecation** are terms too, one per type and deprecation in the `facet` column, so a filter is an
  intersection of sorted rows, not a check of each match.
- **A name's terms** aren't FTS5's words but browl's (2.6): the normalized name is cut before each word, so a term is a
  word and whatever follows it up to the next, and nothing is dropped. Text that starts where a word does is then cut
  where the name is, so it matches if its terms are a phrase of the name's, the last as a prefix. That's exactly what
  "starts with" means, so matches needn't be checked. The names are cut with a separator that no normalized name
  has (`LIST_SEPARATOR`), and the tokenizer takes every other character as part of a term.
- **The index holds no text** (`content=''`), as the names are in `entity`. It also indexes one-letter prefixes
  (`prefix='1'`, 56 MiB of it on NCBITaxon), as `s` would otherwise merge the rows of every word that starts with it: a
  first page went from 106 ms to 0.1. The slowest are then two or three letters, whose words are merged: 57 ms for `sp`,
  which 1.4 of 3.0 M names have. Indexing two-letter prefixes too would add 50 MiB for no better a worst case (`sp.`).
- **Text with more terms than any name has** (`list_field.max_terms`) can't match, so it isn't searched for: the list is
  empty. That limits the cost of a search, which reads each term's rows. On NCBITaxon, whose longest name has 25, 25
  words `sp.` take 0.75 s, and 50, which fit in `q`'s 200 characters (`MAX_LIST_QUERY_CHARS`), took 2.8 s without the
  limit.
- **An IRI is one item**, with all its types, wherever it's listed, so a punned IRI never repeats in a list.
- **A page is an offset into the matches**, which FTS5 skips one by one, from whichever end is nearer, and the total is
  `list_count`'s, or with `q`, a count of the matches. Both read only the index, but the count reads all of it that
  matches, and the middle page's offset half, so that page costs the most. On NCBITaxon's 3,025,030 classes, 100 to a
  page, with its total (on an M3 Mac; the best of 3 calls of `read_list_page`, counting the matches each time):

  | `q` | Matches | First page | Middle page | Last page |
  | --- | --- | --- | --- | --- |
  | none | 3,025,030 | 1 ms | 34 ms | 0.4 ms |
  | `s` | 1,702,149 | 95 ms | 148 ms | 100 ms |
  | `sp` | 1,418,312 | 187 ms | 221 ms | 193 ms |
  | `homo` | 1,187 | 3 ms | 3 ms | 3 ms |

  With no filter by type or deprecation, `sp` takes 129, 139 and 132 ms, as its query leaves the types out. The count of
  a search's matches is cached (`browl.entity_lists.match_count`), keyed to the load
  as whole-ontology statistics are (above), so a search's other pages don't count them again.

  Paging from where the last page ended (a cursor) would make every page cost what the first does, but a client
  couldn't go to any page or ask for several at once, and counting `sp`'s matches takes 128 ms of its 193 anyway.

### 2.6 Search

A `SearchBackend` interface with methods for indexing during pre-caching and for queries. Only its module knows the
engine. _(Q11, N-5)_

**v1 implementation** (`browl.search.SqliteSearch`, P-19, P-41, P-42): a table in the derived database, `search_value`,
filled by the search pre-caching hook (`browl.precache.search`) from the name-like values in `annotation_value`, which
the annotation values hook fills (`browl.precache.values`; Every annotation property, below). The design's first plan, a
range scan (`normalized >= q AND normalized < q + '\U0010FFFF'`) over an index on `name_value.normalized`, then ranking
and grouping the matches in SQL, took about 1 s on NCBITaxon for a one-letter query: "a" matches 252 K of its 3.0 M
values, and ranking shorter values first means sorting them all, as no index is in that order. N-2's target is 100 ms.
_(Q8)_

- **The table's key is the ranking's order within a lane:** (type, property, language rank, word, length, normalized
  value, value, deprecated (rule 8), entity, word start). Each (type, property, language rank, word) group is a _lane_,
  listed with its longest value in `search_lane`. The property is its id in `search_property`, and a query orders the
  lanes (below). Language ranks are by `LANGUAGE_RANKING` as built, which the hook's build key covers; languages that
  rank alike (e.g. unlisted ones) share a rank, so of an entity's value in two such languages one row is kept. A value
  that normalizes to nothing (only whitespace or combining marks) isn't indexed, as no query matches it. Lengths and
  cuts are computed in Python, as SQLite's `length()` stops at a NUL.
- **Any word** (U-19, P-41). Besides its row for the whole value, each value gets a _word row_ for each later word
  start: its key is the normalized value from that word on, and it stores the word's offset in the normalized value
  (`word_start`), so a hit can mark the word in the whole value, which it shows. A word starts where a non-alphanumeric
  character is followed by an alphanumeric one, in the normalized value (`browl.search.word_starts`); alphanumeric is
  Unicode's letters and numbers (`str.isalnum`), so accented and non-Latin letters count, and accents, removed by
  normalizing, never split a word. So "cell" finds "T-cell" and "dimethyl" finds "1,3-dimethylbutane", but a change
  between letters and digits isn't a word start: "2" doesn't find "H2O". Word rows are lanes of their own, walked after
  every whole-value lane (rule 2, below); within them the later rules apply, with the key's length (from the word on).
  - **Bounded per value:** only words within the first 1,000 normalized characters (`MAX_QUERY_CHARS`) get rows, each
    keyed by at most 1,000 characters, as no query compares more, and holding the value's first 256 (`KEY_CHARS`); a hit
    reads the rest from `annotation_value`. Otherwise a value's word rows would grow with the square of its length: a
    40,000-character label of one-letter words took 1.2 GB and 10 s (P-41's review). Now a value's rows hold at most
    about 630,000 characters, however long it is.
- **The key holds at most 256 characters** (`KEY_CHARS`) of the normalized value and of the value, with the rest
  beside it. Otherwise a query that matches fewer IRIs than it wants, as most specific ones do, would seek every lane at
  every length up to its longest value: one class with a 100,000-character label made every such query take 1.7 s
  (P-19's review). Capped, a query seeks each lane at most 256 times, and huge values don't bloat the key. Values
  longer than 256 characters share the last length, and rank among themselves by their first 256; a query longer than
  that is matched against their whole normalized value in Python.
- **A query** takes the exact matches first, then walks the lanes allowed by its filters in rank order, the word lanes
  last, and, within each, the lengths upward from the query's (from the query's own, for a word lane, as a word row
  whose key is the query isn't an exact match): one index seek per lane and length, the lanes of one rank merged by value.
  It stops once it has enough IRIs, so it never sorts the matches. Each row's IRI comes from `entity`, so results are
  grouped per IRI as they're read. Filters choose lanes: entity type, property, and whether entailed values count.
  A type filter is part of the key, not a residual filter: as one, annotation properties' matches of "a" took 1.8 s
  on NCBITaxon, scanning the classes'.
- **Lane order is the query's** (P-42). A query gives the order to walk properties in (`SearchQuery.order`); the search
  page gives the name properties, in `NAME_PROPERTIES` order; then come the others searched by default, then the rest,
  each group by label (display name, else CURIE, else IRI), case ignored, then IRI. A chosen property's lanes take its
  place; with entailed values, so do its sub-properties' lanes, transitively (`sub_property`), each after the property's
  own at the same language (rule 5). A lane reached through two chosen properties takes the better place. So reordering
  the name properties needs no new index, only new display names, and a query may give its own order (U-49).
- **Bounds:** a query takes at most 100 results (`MAX_LIMIT`) and skips at most 1,000 (`MAX_OFFSET`), as deeper pages
  read more of the index, and its text is at most 1,000 characters (`MAX_QUERY_CHARS`). `SearchQuery` checks them,
  and that the text is valid Unicode (a JSON string can carry a lone surrogate), so every caller gets them; a page's
  request handling still checks its own input (P-20).
- **Counting** _(P-45)_: a query may count its results up to `count_to` (at most `MAX_COUNT`), reading that many IRIs
  rather than stopping once it has its page; an exact total would read every match (770 K values for `a` on NCBITaxon).
  The results page counts to its deepest page and one more (1,051), to tell whether there are more than it shows; the
  autocomplete counts none. Measured on NCBITaxon's labels ([P-45 findings](../research/P-45/README.md)): about 2 ms a
  query warm, 36 ms at most cold, many matches or none, and the last page costs what the first does, so N-2 holds.
- **Measured** on NCBITaxon ([P-19 findings](../research/P-19/README.md)): every query measured took 0.1–0.9 ms
  median, 9 ms at most, whether it matches 252 K values, one, or none. A query that matches few seeks every lane at
  every length up to its longest, at most `KEY_CHARS`, about 5 µs a seek: 50 lanes of 150 lengths is about 40 ms, and
  the worst, 50 lanes of 256, about 65 ms. Word rows double the lanes, and so the worst case: 50 whole-value lanes now
  take about 130 ms, over N-2, which holds up to about 39 (each with its word lane). NCBITaxon has 2: a query with no
  match takes 1.4 ms rather than 0.65 ms, and the rest about 1 ms at most
  ([P-41 findings](../research/P-41/README.md)).
- **Word rows cost** on NCBITaxon: 7.46 M of them beside 3.03 M whole values, so `search_value` grows from 247 MiB
  to 828 MiB and its build from 12 s to 46 s. SQLite's FTS5 builds an index of the same values in a fifth of that,
  but returns matches unranked, so a query sorts them all: 1.0 s for "a", and 1.7 s for "sp." even when asked only
  for word matches. A dedicated engine would rank by relevance, not by these rules, or index each word's suffix much
  as word rows do.
- **Why at pre-caching:** the table added 46 s to NCBITaxon's pre-caching of about 3¾ minutes with labels alone, and
  about 2 minutes with every name-like property (P-42), besides the values query's 2; a few seconds on smaller
  ontologies. Running pre-caching's hooks in parallel could hide most of the index's build, as the search hook needs
  only the annotation values hook and works without Fuseki while the hierarchies and usage hooks wait on it; SQLite's
  one writer means it would build its table in a file of its own, attached once done. Building it in the background once
  the generation is ready, as the usage table is (2.5), would save those seconds but need its own file and that build's
  machinery, and the range scan as a slower path meanwhile.

**Every annotation property** (U-47, P-42). Search covers every annotation property's string values, not only the
name properties' ([P-42 findings](../research/P-42/README.md)).

- **Values:** the annotation values hook (`browl.precache.values`) reads every literal value, on the ontology's entities,
  of each annotation property, declared or not (U-55, P-83; NCBITaxon doesn't declare `rdfs:label`). It reads those of
  the name properties and their sub-properties too, whatever their kind, as display names come from them all: FOAF's
  `foaf:name`, a data property, is a sub-property of `rdfs:label`. The values go into `annotation_value`, under the
  property they're asserted with: every value, prose included, as P-46's full-text index reads it there. Only strings
  and language-tagged strings are kept, filtered in the query, not dates, booleans or URIs; a value on an IRI that isn't
  a declared entity's is left out. Name values stay in `name_value`, for display names.
- **Names and prose.** Each property is either _name-like_ (labels, synonyms, IDs, cross-references) or _prose_
  (definitions, comments, notes), in `search_property`, and each kind has its own index: name-like values the lane
  index, prose a full-text index (P-46, below). In the lane index, prose made it 36–54× larger on HPO and Uberon, as a
  long value gets a word row per word, and its ranking, shortest value first, says little about prose.
- **Which is which** (`browl.precache.values.classify`): a name property is name-like; else a property in a built-in
  prose list (`IAO_0000115`, `rdfs:comment`, `skos:definition`, `dc:description`, …) is prose; else one in the built-in
  label and synonym list (`rdfs:label`, `skos:prefLabel`, `skos:altLabel`, `oboInOwl`'s synonyms, `IAO_0000118`, …)
  or a sub-property of one of these is name-like; any other is prose if its median value has at least 8 words
  (`PROSE_WORDS`), or the 90th percentile of its values is over 12 (`LONG_WORDS`), so that a property of many short
  notes and some long ones is prose. On HPO, Uberon, NCBITaxon and RadLex, name-like properties have medians of at most
  7 words and 90th percentiles of at most 11 (labels and synonyms, 4 to 9). The 90th percentile makes two properties
  prose that their medians don't: RadLex's `Comment` (median 5, 90th percentile 20) and Uberon's `UBPROP_0000014` (6
  and 42) ([P-88 findings](../research/P-88/README.md#which-properties-are-prose)). Until
  P-46, search doesn't cover them. A property of fewer than ten values is prose if any is over 12 words. P-44 lets an
  admin override it (A-11).
- **Searched by default: names, IDs and synonyms.** The name properties and the label and synonym list, and any other
  name-like property whose values are on fewer than 2 entities each, on average (`NAME_REUSE`): a value that names or
  identifies one entity, whatever the ontology calls the property. Here, as for common values, a value is its lexical
  form, whatever its language, and an entity an `entity` row: a punned IRI counts once per type. So RadLex's `Acronym`,
  `Misspelling`, `Unsanctioned_Term` and `RadLexID`, which no list names, are searched by default, as are OBO
  ontologies' `id`, `hasAlternativeId` and (on HPO and Uberon) `hasDbXref`; properties whose values repeat aren't:
  sources, creators, versions of change, OBO namespaces (RadLex's `Source` 11 entities a value, `created_by` 47–72), nor
  NCBITaxon's `hasDbXref` (165, as its genetic codes are on 3.0 M classes). The others are searched when chosen. Default
  properties are kept in `search_property` even without values of their own, so an ontology whose labels are all under a
  sub-property of `rdfs:label` is still searched. Measured cost (below): default search's worst median is 16 ms on HPO
  (17 properties) and 21 ms on Uberon (21); N-2 holds.
- **Super-properties are listed too.** A property with no values of its own, but with sub-properties that have some
  (RadLex's `mapping_term`), is kept in `search_property`, name-like unless all of those are prose, and searched by
  default if all of those are (RadLex's `mapping_term`, over its synonyms, acronyms and misspellings), so choosing it
  never adds one that isn't; choosing it searches them, with entailed values. The results page counts its
  sub-properties' values beside its own.
- **Common values are counted, not listed.** A name-like value on more than 10% of the ontology's entities
  (`COMMON_SHARE`), and on at least 1,000 (`COMMON_MIN`), in any language, tells no entities apart, so it gets no rows
  in the lane index. `common_value` holds it once, with how many entities of each type have it and how many that type
  has. A query matches it as it matches indexed values, by the start of the value or of a later word, with the same
  property and type filters, and the results page says so above the hits, on the first page: "`GC_ID:1` (database
  cross-reference) is on 2,291,619 classes (76%): too common to list". So the visitor learns the value is there without
  paging through millions of entities. The rule is by value, not property: of NCBITaxon's `hasDbXref` values, `GC_ID:1`
  and `GC_ID:11` (genetic codes, 98% of its 3.1 M values) are common, while its 18.6 K cross-references, such as
  `PMID:7857801` on 4,521 taxa, are indexed. On NCBITaxon the common values are those two and `ncbi_taxonomy`
  (`hasOBONamespace`, on every class): 6.0 M of its 9.7 M values. HPO and Uberon have none; their most frequent
  name-like value is on 641 entities. A share rather than a count scales with the ontology; the minimum keeps a small
  ontology's values all listed. Each count is stored with how many of its entities are deprecated, so that a filter by
  deprecation counts, and takes the share of, only the entities it allows _(P-84)_. A common value is so by all its
  entities, so even one on few deprecated entities is counted, not listed.
- **Entailment at query time:** each value is stored once, under the property it's asserted with, and "direct and
  entailed" for a chosen property adds its sub-properties' lanes (Lane order, above). The sub-properties come from a
  property path query (`rdfs:subPropertyOf+`, from each annotation property), stored as their closure in `sub_property`,
  rather than from the annotation-property hierarchy (`edge`): the path reaches each once however the properties cycle,
  where `edge` joins a cycle into one node, and the search hook runs before the hierarchies hook.
- **Measured** on an Apple M3 Pro (P-42), from the values the research fetched: 17 queries (`a` to 40 `x`s), each run
  20 times, the default properties or every name-like one; the worst median is the slowest query's median, and the
  max its slowest run. The properties, lanes and common values are read once, as `SqliteSearch` keeps them.

  | | HPO | Uberon | NCBITaxon |
  | --- | --- | --- | --- |
  | Lanes (whole + word) | 59 | 75 | 24 |
  | `search_value`; with `rdfs:label` alone | 38 MiB; 11 | 40 MiB; 8 | 957 MiB; 828 MiB |
  | Storing the values; the index | 0.4 s; 2.0 s | 0.4 s; 2.2 s | 36 s; 80 s |
  | Default search, worst median (max) | 16 ms (51) | 21 ms (28) | 6 ms (64) |
  | Every name-like property, worst median (max) | 17 ms (41) | 21 ms (25) | 6 ms (9) |

  So N-2 holds. The lanes are fewer than in the research, as non-string values are left out. On NCBITaxon, indexing
  the common values too took 180 s and 1.6 GiB, about P-41's cost per row; counting them instead saves 6.0 M values'
  rows (each has 2–3: `ncbi_taxonomy` and `taxonomy`, `GC_ID:1`, `ID:1` and `1`). Its values query takes about
  2 minutes, against 50 s for the name values.
- **The results page** offers the name-like properties as filters (2.9, Search).

**CURIEs and IRIs** (U-21, P-52). Search finds an entity by its CURIE or IRI too, always, whatever properties a
query searches (they aren't values), but only of the types it allows; the JSON API's search does too
([P-52 findings](../research/P-52/README.md)).

- **Exact:** the text, without surrounding whitespace, is looked up as an IRI in `entity` if it has a colon, and, if
  it's a CURIE with one of the site's prefixes (`prefix`: the built-in ones, overridden by the ontology's, overridden
  by `EXTRA_PREFIXES`; [2.7](#27-display-names)), as the IRI it expands to. So any prefix for a namespace works
  (`obo:GO_0008150` finds `GO:0008150`), as do built-ins such as `rdfs:comment` (P-51). A CURIE's prefix is
  case-sensitive, but one typed in another case is taken if only one prefix matches it, case ignored (`go:` for `GO:`;
  not `EX:` if the site has both `ex` and `Ex`); the rest must match as it is. Prefix names are compared in NFKC
  (full-width `ｒｄｆ` is `rdf`). As for `NAME_PROPERTIES`, text whose rest starts with `//` is an IRI, not a CURIE. A
  CURIE with no local part (`ex:`) names nothing, even if its namespace is an entity's IRI, such as the ontology's (2.7
  needs a proper prefix), but it completes. The entity found comes before every value match, with "CURIE" or "IRI" in
  place of a property.
- **Partial:** a CURIE with a known prefix also completes: after the exact value matches come the entities whose CURIE
  (`entity.curie`, the one their pages show) starts with it, by CURIE, then the value prefix matches. Each type allowed
  is one seek of `entity_type_curie` (type, CURIE), merged, so `obo:`, which 3.03 M of NCBITaxon's CURIEs start with,
  reads only those it returns or counts. A CURIE by another prefix for the same namespace completes none (`obo:GO_0008`
  finds no `GO:` CURIEs). Ordered by CURIE, not shortest first, which would sort every match: `NCBITaxon:96` then
  `NCBITaxon:960`; most ontologies' IDs are of one length. Text that ends in whitespace completes no CURIE, as none
  has whitespace.
- **Prefix and local part as words** (P-52). A CURIE's local part (after the colon) is a word, which the text can
  start; for text without a colon, so is its prefix. Both kinds of match rank after every value match (Ranking,
  rule 0), and neither is exact, so neither opens a page.
  - **The prefix:** text that starts the names of some of the site's prefixes (`r`, `rdf`) completes their CURIEs,
    each prefix's as a partial CURIE does (`rdf` completes `rdf:` and `rdfs:`), merged by CURIE. The prefixes are
    matched in memory, from `prefix` as `SqliteSearch` keeps it, so text that starts none seeks nothing. The case rule
    is the colon's, per prefix: case counts, but a prefix the text starts only with case ignored is taken if no other
    prefix differs from it only in case (`RDF` completes `rdf:` and `rdfs:`; `EX` completes neither `ex:` nor `Ex:`).
  - **The local part** matches as a value's later word does: normalized the same way (`browl.names.normalize`, so case
    and accents are ignored, `comm` finding `rdfs:comment` and `ncbitaxon_96` `obo:NCBITaxon_9606`), from its start. It
    isn't split into further words: `9606` doesn't find `obo:NCBITaxon_9606`, though it finds `NCBITaxon:9606` with
    `EXTRA_PREFIXES` giving `NCBITaxon`. `search_local_part` (type, normalized local part, deprecated, entity), filled
    by the search hook from `entity.curie`, holds them in key order, so each type allowed is one seek, merged, ordered
    by local part as completions are by CURIE.
  - **Why after the values:** a few letters start a prefix whose CURIEs are most of the ontology, so ranked with
    whole values (rule 2), `o` would list `obo:NCBITaxon_…` above every label starting with "O". A local part is a
    later word, but of no property, so it ranks after every property's word lanes (rule 3); the prefix completions,
    least likely meant, come last.
- **Going to the page:** the results page opens the entity's page instead when the text names exactly one entity
  (2.9, Search); a punned IRI, with several, is listed.
- **Measured** on NCBITaxon: at most 3.6 ms at p50, and 14 ms for a cold first run, whether by CURIE, prefix, local
  part, IRI or none; the autocomplete's worst p95 is 11 ms (`9606`). `entity_type_curie` takes 104 MiB, built in
  2.6 s once the CURIEs are set.

**Ranking** _(Q9, Q10)_, in order:

0. The entity whose IRI or CURIE the query is, before any value match; entities whose CURIEs start with the query
   after the exact value matches and before the value prefix matches; after every value match, entities whose CURIE's
   local part starts with the query, then, for a query without a colon, those whose CURIE's prefix does (CURIEs and
   IRIs, above).
1. Exact match before prefix match.
2. A match from the start of the whole value before one from the start of a later word. _(U-19, P-41)_
3. Position of the property in the query's walk: the name properties in their configured order, then the others
   searched by default, then the rest (Lane order, above).
4. Position of the language in the language ranking. Untagged values come last by default (O-5).
5. A chosen property's own value before one entailed through its sub-property, as for display names (2.7).
   _(P-19, P-42)_
6. Shorter value, by the normalized value's length, from the word on for a word match.
7. Alphabetical: by normalized value, so case and accents don't split the order, then by value (code point).
8. A deprecated entity (U-46) after the others whose best matches tie with its: matched the same way (rule 0), in the
   same tier (rules 1–5), by the same value, or CURIE, or CURIE's local part. Only among those, so it never drops
   below a worse match. _(P-39)_

IRIs whose best matches still tie keep an order that's arbitrary, but the same for every query.

**Rule 8 is in the keys** _(P-39)_: `search_value` and `search_local_part` hold `entity.deprecated` after the value
or local part, so each lane and length, and each local part, is read already ranked, and a query still stops once it
has enough, whatever its page size or offset. A CURIE is one IRI's, so completions by CURIE never tie. A first version
kept the index's order and read on through the matches tied with a page's last, to sort them: on NCBITaxon,
`PMID:7857801` (`hasDbXref`, 4,521 taxa) read all of them for 10 suggestions. Measured on NCBITaxon, built from S-4's
store with every hook, `hasDbXref` chosen; p50 / p95 of 20 runs, read-on → keys:

| Query | Autocomplete (10) | Results page (50, counted to 1,051) |
| --- | --- | --- |
| `PMID:7857801` (exact) | 15.9 / 25.7 → 0.09 / 0.15 ms | 16.0 / 25.9 → 1.7 / 2.0 ms |
| `PMID:785780` (prefix) | 16.5 / 26.6 → 0.11 / 0.13 ms | 16.3 / 24.8 → 1.9 / 2.3 ms |

The first, cold, suggestion took 363 ms with the read-on and 3 ms now; the hits are the same. The column adds 13 MiB to
`search_value` (957 → 970 MiB) and 3 MiB to `search_local_part` (104 → 108 MiB), and the search hook took 80 s
against 90 s before, within run-to-run noise.

**Filter by deprecation** _(P-84, U-57)_: only current entities, only deprecated ones, or either. It applies however an
entity matches, by its exact CURIE or IRI too, as the filter by type does. The flag is in the keys, so it's read from
the rows a query reads anyway. "Only current" skips the few deprecated rows it meets, but "only deprecated" would read
past every current match, so `search_value`, `search_local_part` and `entity`'s CURIEs each have a partial index of the
deprecated rows alone (`WHERE deprecated = 1`), in the same order. The queries name them (`INDEXED BY`), as SQLite's
planner may choose the whole table's instead, and did on a small one. Measured before the change, with and without the
indexes: 50 results for `s`, counted to 1,051, median of 5 runs on an M3 Mac:

| Ontology | No filter | Only current | Only deprecated, no index | Only deprecated, indexed | Size of the indexes |
| --- | --- | --- | --- | --- | --- |
| NCBITaxon, labels only, 50 classes marked deprecated | 2.3 ms | 2.7 ms | 119 ms | 3.3 ms | 16 KiB |
| RadLex, 940 deprecated entities | 4.0 ms | 4.5 ms | 37 ms | 29 ms | 1.4 MiB |

RadLex's searches gain less, as they walk many properties' lanes at every length, whatever they hold.

Measured again with the change, on a full load of NCBITaxon (3.03 M entities, 50 of them deprecated; 12.3 M rows in
`search_value`, 107 of them deprecated), in the app's container, the usage table built; 9 runs each of `a`, `s`, `sp`,
`homo`, `uncultured bacterium`, `9606` and `NCBITaxon:`. The first run of each reads from disk what the ones before it
didn't, and no filter came first, so its first runs aren't comparable with the others':

| 50 results, counted to 1,051 | No filter | Only current | Only deprecated |
| --- | --- | --- | --- |
| Medians | 0.9–7.8 ms | 1.0–8.1 ms | 5.4–7.1 ms |
| Slowest first run | 36 ms | 8.6 ms | 9.7 ms |

The slowest of all was 35 ms, a first run of 10 suggestions, so N-2 holds. Lists without a search term (2.9), 50 to a
page: 0.6 ms for the first page and the last, and 38–43 ms for the middle one, 1.5 M entities in; at most 92 ms for a
first run.

Results are grouped per IRI: an IRI appears once, with its best-matching value shown, and a punned IRI is one result
listing its types, as it has one page. A query matches the start of the whole value or of a later word; leading
whitespace is ignored, in the query and in values, and a blank query finds nothing. A query also takes a limit and an
offset, for paging, and says whether more results follow.

**Any order** (U-65, P-94; `SearchQuery.match`). A query can ask for the values that have all its words, in any order.
It's an option of the search box and the results page (2.9), of the JSON API's search and of the MCP tool, off by
default.

- **Chunks:** the text is split at whitespace alone, into at most 10 different _chunks_ (`MAX_CHUNKS`). Each matches as
  a query's text does, its punctuation too: `CT-chest with-contrast` is the phrase `CT-chest` and the phrase
  `with-contrast`, wherever each is. So "adult melanoma" finds "melanoma (adult)".
- **Complete words:** unlike a query's text, no chunk matches only the start of a word, the last one neither: someone who
  gives words in any order means whole words. So it completes no CURIE, either.
- **One value** must have them all: words spread over an entity's label and synonyms don't count. A common value is
  counted if it has them.
- **Ranking:** exact matches first, and then the values with the text as a phrase, ranked as below. The rest follow, by
  rules 3 to 8, with the whole value's length. Rule 2 doesn't apply, as the words are in several places.
- **No index of its own.** The query counts each chunk's rows in `search_value`, up to a limit that grows until one has
  fewer, then reads the rarest chunk's, looks for the others in each value, and sorts those that have them all. If the
  exact matches and phrases fill the page and the count, it does none of this. A single chunk is only a phrase.
- **Measured** ([P-94 findings](../research/P-94/README.md)): most queries take 0.05 to 0.35 s, and ten common words no
  longer than two, as only the rarest's values are read. The slowest, 0.8 s, and 1.3 s on a first run, was "virus
  influenza a" on NCBITaxon, which 112,729 of its entities match. That's over N-2's 100 ms, which is for the
  autocomplete as typed; there, any order is the visitor's choice. A full-text index would be faster for common words,
  but it would have to be built and kept for this option alone.
- **Searched once** for the suggestions and the results page: suggestions in any order search for the page's first 50
  results and their count, and the web process keeps the results (`SqliteSearch`, up to 200 searches and 8 MiB), so
  "All results…" and Enter don't search again. They're keyed by the query and the generation, whose database never
  changes. The suggestions take about 10 ms longer for it. Searches as typed aren't kept: their suggestions must be
  fast for each key typed (N-2), so they search for 10 results, without a count.
- **In worker processes** (`browl.search_pool`, `browl.search_worker`): such a search is mostly Python, which holds the
  GIL, so in threads a few at once slowed each other far more than in proportion (4 took 7 to 10 s each), and filled the
  thread pool that every other read uses. So those of several chunks run in _search workers_. Every other search stays
  in the thread pool, as it's mostly SQLite, which releases the GIL.
  - **How many:** one fewer than the CPUs that the process may use, from 1 to 3 (`SEARCH_WORKERS`), as each keeps a CPU
    busy while it searches. The stack's other services need CPUs and memory too, so only the setting gives more. 3 are
    enough for 12 clients searching without a pause on NCBITaxon, at 2 s each. The default sees a cpuset, but not a CPU
    quota (`docker run --cpus`, Kubernetes' CPU limit). A worker takes about 40 MB, and about 100 MB after large
    searches; one past 300 MB is replaced.
  - **Waiting:** a search waits only if every worker is busy, and is refused only if that lasts `SEARCH_WAIT_S`. How many
    wait isn't limited, as one that waits costs little.
  - **Stopping:** `SEARCH_DEADLINE_S` ends a search that runs away; the slowest real one took 2.3 s on 2 CPUs. A search
    whose client has gone, as when the next keystroke's replaces it, is dropped if it's waiting. If it's running, it's
    stopped once it has run for 0.5 s (`FINISH_S`): stopping it means killing its worker, and starting another takes 0.2
    to 0.5 s. Starlette doesn't cancel a request whose client has gone, so `while_connected` watches for that, for the
    page, the suggestions, the API and the MCP endpoint.
  - **The process** is as a render worker's (2.1, Isolating page work): JSON in frames, isolated Python, a scrubbed
    environment and light imports. It opens the derived database for each search, with the checks the web process
    makes, and closes it after, so it never keeps a deleted generation's file, and its disk space.

**Normalization:** Unicode NFKD, accents removed, case folded, leading whitespace removed. The same function is used
at index and query time. Runs of combining marks are cut to 30 first (`browl.names.MAX_MARKS`, as Unicode's Stream-Safe
Text Format does), because normalizing takes quadratic time in a run's length and holds the GIL.

**Proposed: wider search** (U-49, U-50, A-11, O-13; P-44, P-46). Not yet built; the rest of this section
describes search as built (P-19, P-20, P-41, P-42).

- **Prose** (U-50, P-46). An FTS5 table over the prose values, with external content, so it holds only its index:
  the `unicode61` tokenizer, accents removed, and prefix indexes of 1–3 characters. A query requires each of its
  words, as a prefix, in any order, and ranks values by BM25; each IRI is listed once, by its best value, with its
  matched words marked (`highlight()`). The results page lists the prose properties after the name-like ones, with
  their value counts (`search_property`), and shows prose hits apart from name matches, after them.
  - **Phrases:** a quoted part of the query (`"bone marrow" lung`) is a phrase: its words whole, adjacent and in
    order. A quote left open runs to the end. browl builds the FTS5 query from the words it splits, as `unicode61`
    does, each quoted, so the visitor's text never reaches FTS5's syntax (`OR`, `NEAR`, column filters). Phrases need
    the word positions FTS5 keeps by default, and take no longer than words: `"part of the"` 3.2 ms, against 5.8 ms
    for its words. Name search ignores quotes, as it already matches contiguous text.
  - **Measured:** about 8 MiB for HPO's and Uberon's 5 MiB of prose, 2% of the lane index's size for the same
    values, built in 0.3 s. A query takes 0.3–3 ms for topic words, and 40 ms for `a` (29 K matches), as BM25 scores
    every match: about 1.3 µs each. For ontologies with more prose, a word of one or two letters can be required to
    match a whole word rather than a prefix.
  - **Why not the lanes:** besides their size, prose wants words in any order, ranked by relevance, as full-text
    engines do; FTS5 was too slow for names only because §2.6's ranking made each query sort every match (P-41).
- **Admin search settings** (A-11, O-13, P-44).
  - **Stored** in the persistent database, by ontology IRI: the name properties in order, the language ranking, and
    the properties search leaves out. Keeping them for later uploads of the same IRI is wanted but optional. Where
    there's no row, the environment's settings apply (2.12). The values in effect are what the build keys hash, so a
    change makes the derived database out of date, as a changed setting does now (2.5, Build keys).
  - **A settings page** (`admin/search`) lists the served ontology's annotation properties and the languages of their
    values, with counts, from the derived database: the name properties to order and the properties to leave out. It
    works without JS (moves by buttons, as forms).
  - **Applying** a change runs pre-caching again, from the same store, into a new file beside the current one, which
    pages keep reading until the swap; the new settings take effect for pages only then. So, unlike the rebuild after
    a restart (2.4), the site doesn't show "loading". It runs as a job, holding the job lock, so uploads wait, and the
    status page shows it; if it fails, the current file stays and the admin sees why. On NCBITaxon it takes about
    3¾ minutes, as a load's pre-caching does, unless only the hooks whose keys changed are run again, on a copy of the
    current file.

**Later:** an external engine such as Typesense for typo tolerance (U-20), swapped in behind the same interface.
Building the index in the background after the generation is ready, if a framework for such
builds is extracted from the usage table's, or P-24 finds load time matters.

### 2.7 Display names

One ordered list of name annotation properties (default `rdfs:label` first) drives both display names and search
ranking. _(Q18, Q18a)_ For each entity, the display name is the first value found by:

1. property position in the list,
2. then language ranking,
3. then a direct value before one entailed through a sub-property (2.5), _(P-11)_
4. then shortest value,
5. then alphabetical (by code point),
6. with the CURIE as the fallback, then the full IRI.

A blank value (only spaces, tabs and line breaks) is skipped, as its links would have no text.

The ontology's display name is its title (2.5, The ontology's IRI) if it has one. It is computed during pre-caching,
so link text costs nothing at render time.

**Name properties** are given as IRIs or CURIEs, as in the other settings that list properties. A CURIE is expanded with
the built-in prefixes and `EXTRA_PREFIXES`, not the ontology's own, so a setting means the same whatever is loaded; one
whose prefix is unknown, so that it's still not an IRI, is left out, with a warning.

**Settings that hold IRIs** are checked at startup, so a malformed one stops browl starting rather than going wrong
later: `EXTRA_PREFIXES`' names must be prefix names, and its namespaces IRIs by the same rule as a load's (2.4, "IRIs";
`browl.rdf.PrefixName`, `IRI`), and the settings that list properties must be IRIs or CURIEs
(`browl.rdf.CurieOrIRI`). Syntax doesn't tell those two apart, so they're checked by the same rule except for what's
before the colon, which may be a scheme or a prefix name. So every namespace in the `prefix` table, the ontology's own
included, is an IRI.

**Language matching** (wherever tags are compared, including search ranking, [2.6](#26-search)):

- **Case:** RDF compares language tags case-insensitively, and `LANGUAGE_RANKING` is stored lowercased (P-2). So a
  literal's tag is lowercased before it's looked up (`@en-GB` matches `en-gb`).
- **Fallback** (RFC 4647 "lookup"): a tag with no entry of its own drops subtags from the end until one matches, so
  `@en-GB` ranks with `en` unless `en-gb` is listed; `@zh-Hant-TW` tries `zh-hant`, then `zh`.
- **Unmatched tags** rank after every listed language: just before `none` when it's last (the default), last when
  `none` is placed earlier.
- **Untagged** literals match the `none` entry.

**CURIE prefixes:** the prefixes declared in the ontology file, plus a built-in set (`rdf`, `rdfs`, `owl`, `xsd`,
`skos`, `obo`, `dc`, `dcterms`, `oboInOwl`), with configured mappings overriding both (O-11). An IRI with no
matching prefix has no CURIE. _(Q18b; `oboInOwl` since P-88, for the settings' defaults)_

- **Precedence:** the ontology's prefixes override the built-in ones of the same name, and `EXTRA_PREFIXES` overrides
  both. An entity's CURIE comes from the longest namespace that's a proper prefix of its IRI (an IRI that is a namespace
  gets none). Of several prefixes for that namespace, a configured one is taken first, then one the ontology declares,
  then a named one rather than the default (empty) prefix, then the first alphabetically. _(P-11)_
- **The ontology's prefixes** are read from the start of the uploaded file (`converted.ttl` for an OFN upload), not a
  reasoned one, whose writer may not keep them: Turtle's prefix directives before its first statement, or the
  namespaces on RDF/XML's root element (`browl.prefixes`). That's where tools write them; a declaration further on is
  missed. A declared name that isn't a prefix name (as `EXTRA_PREFIXES` names must be: ASCII letters, digits, `_`,
  `-` and `.`, not starting with a digit, `-` or `.`), or that is a URL scheme such as `http`, is left out with a
  warning, as is a namespace that isn't an absolute IRI once resolved against a Turtle base.
- **Stored with the job:** the loading stage reads them at its end, so the job state stores them as pre-caching starts,
  before the new derived file can be swapped in: a rebuild after a restart can't count on the file. A rebuild of a job
  stored with none, as after the upgrade that started storing them, reads them again from its upload
  (`DATA_DIR/uploads/{generation}/`) if that's still there; the job state then stores them. _(P-11)_

### 2.8 Entity pages

Header, above the tabs (U-5):

- Two lines, for an audience of domain experts first and ontologists second. The first: the entity's types,
  then its display name as the title. _(P-14c, P-47)_
- The types are badges, small, uppercase, in the accent on a tint of it, one per type for an IRI with several
  (punning). They're in the navigation bar's order, as the hierarchy column and the logical-axioms panel order them,
  separated by a visually hidden " · " for screen readers and copied text, and take at most 40% of the width.
- The second line, starting where the name starts: the CURIE, if there is one, muted and monospace, then "▸ IRI", a
  `<details>` element, closed at first, whose box shows the full IRI. The CURIE is shown, as it says at once where the
  entity is defined; the full IRI, inline, was too noisy, and it's also in the address bar. The IRI is text, not a
  link: on a browl site it often resolves to the page it's on. Both are shown with invisible characters encoded
  ([2.9](#29-page-layout)). _(P-14c)_
- Beside "▸ IRI", "▸ RDF", a `<details>` styled like it, whose box, under its own summary, lists the entity's RDF to
  download, one link per format, Turtle first (U-23, P-65), under a "Download" heading that names their group
  (`role="group"`), so other groups can join it. One control, not four links, and no JavaScript: each format is a real
  link, to copy, bookmark, fetch with `curl` or crawl. (Rejected: a split button, which still needs the menu and makes
  one format the default; a format `<select>` with a submit button, which gives no link.) Printed, it's left out.
- The two boxes share a `name`, so opening one closes the other. With the script (`static/entity-page.js`), they close
  as menus do, too: on a press outside the open one (a press, so selecting its text by dragging out of it keeps it),
  or on Escape, which focuses its summary. Without it, their summaries close them. (Not the Popover API: placing the
  box by its summary needs CSS anchor positioning, which Firefox lacked then.)
- Viewing an entity's RDF in the browser (not yet filed) is undecided among three designs. (a) A "View" group in the
  RDF menu, leading to an HTML page of the RDF in the same tab: highlighted, its IRIs linked to their browl pages, with
  a format switch. (b) An "RDF" page tab beside the entity's others; the menu could then be "RDF Download". (c) A "View"
  item in the menu that opens an RDF tab, in the tab bar only once opened, keeping RDF out of the way of users who
  don't need it.
- A button beside the CURIE copies it, and one in the IRI's box copies the IRI, as they are (`static/entity-page.js`).
  For a moment a button then says "Copied", or "Couldn't copy" if the browser refuses, in its tooltip and name, and
  the header's status region (`role="status"`) says it to screen readers. The buttons need the script, so the markup
  hides them, and the script shows them; without it there are none. They aren't printed.
- A fixed height, so the panels below start at the same place on every entity page (U-30): `--header-height`, one
  title line (`--title-lines`, `--title-height`) and the second line (`--meta-row`). In the window-filling frame the
  title is clamped to one line, with the full name in its tooltip, and the types to one line, each badge cut short
  with "…" if need be, with all of them in its tooltip. A long CURIE is cut short too. _(P-16d)_
- The opened IRI box opens below the second line, over the tabs, panels and hierarchy column rather than pushing them
  down, and never over the name; it's no wider than the second line, or, on a phone, than the header, below which it
  opens. In print it takes its own room, the CURIE on the IRI's line.
- The one-page view (U-44, 2.9) shows the title whole and the types whole, wrapping in their column, a long badge
  within itself, without pushing the second line from the name. The header is still at least `--header-height` high,
  so switching views doesn't move a short name.

Tabs (U-28; see [2.9](#29-page-layout)):

- **Overview** (default; U-3, U-9, U-30–U-32): two panels, side by side or one above the other by window size
  ([2.9](#29-page-layout)), inspired by Protégé's description views but more compact. Details below.
- **Usage** (U-26), labeled with its count, e.g. "Usage (128)", filled in after the page renders, so the Overview
  never waits for it. The tab isn't the default. _(P-27; [S-7 findings](../research/S-7/README.md).)_
  - **The label** _(P-27b)_: fetched from `usage-count?iri=…` ([2.13](#213-url-space-for-the-services-own-pages))
    once the page renders, by an element of its own within the tab, whose request `tabs.js` doesn't take as the tab's:
    the fetch neither opens the tab nor, if it fails, loads the tab's page. The element takes no pointer events, so a
    click under way when the count replaces it still reaches the tab (#352). A failed count leaves the label "Usage".
    A served Usage tab knows its count already, so its label comes with it, and nothing is fetched.
  - **Usages** are axioms, from three sources: triples with the entity as object (`?s ?p <entity>`); for a property,
    triples that use it as predicate (`?s <entity> ?o`, looked for whatever the entity's type, so an IRI also used as
    an undeclared property gets them too); and references through blank nodes (class expressions,
    lists such as property chains, annotations on reified axioms), whose owners come from the blank-node owner map
    ([2.5](#25-derived-data-pre-caching)). They match the OWLAPI's referencing axioms and annotation assertions by
    value, less the entity's own axioms, for every entity S-7 checked: 325 in Uberon, 324 in HPO and 325 in
    NCBITaxon (hubs over 200 K usages there by count only). The only differences are the ontology's own
    annotations, which the OWLAPI holds as ontology annotations, and annotation properties' domains and ranges, which
    it holds as IRIs, not as references to the entity (P-27a's test checks every entity of `tests/data/axioms.ofn`,
    which has every kind of OWL 2 axiom). A symmetric axiom stated on another entity, such as
    `B DisjointWith A`, is on both of A's tabs: the Overview (P-15), as `B` under Disjoint With, and, under B, the
    Usage tab, as `B DisjointWith A` (Layout, below). An annotated declaration whose annotations name the entity is
    its usage too (a reified axiom's root), listed under the entity it declares, in functional syntax with its
    annotations beneath, as an `OtherAxiom` _(P-27b)_.
  - **Axioms with no single subject** (general class axioms, n-ary axioms such as `DisjointClasses(A, B, C)`,
    negative property assertions) aren't in a class's Usage tab: the Overview tab already lists them for every class
    they mention (P-15). So each usage has exactly one subject, and nothing is counted twice. A property's Overview
    doesn't list the general class axioms that mention it, since P-15's walk never steps back over
    `owl:onProperty`; its Usage tab lists them, and the negative property assertions that mention it, from the owner
    map's roots with no owner, in a group of their own after the others. A SWRL rule is on no Overview, so it's in
    that group for every entity it names. Showing them on the property's Overview instead, from the owner map, can be
    revisited; the ontologies browl targets have few general class axioms.
  - **The count** is of axioms, as Protégé counts "uses", not of referring entities: Fuseki's counts of the first
    two sources, without a filter on `?s`, less the entity's triples about itself and the owner map's blank-subject
    counts, plus the owner map's roots that are usages. Blank nodes the owner map misses, now only anonymous
    individuals with annotation assertions alone (P-47 lists the others' assertions), are counted but not listed.
    _(P-27b)_ So once a page's usages are read, its pages come from those listed, not from the count: a page past
    them is a 404, not blank. An entity none of whose usages can be listed says so, and its label still shows the
    count, which says what the ontology holds; counting only the listed ones would need a filter on `?s`, which costs
    seconds for the largest (below). That's 2 ms for most entities, and 0.21–0.26 s for NCBITaxon's
    largest (2.5–3.1 M), 0.47 s just after a restart; filtering `?s` to IRIs makes TDB2 decode every subject,
    12–19 s. An entity's counts over 100 ms (13 entities in NCBITaxon) are kept in memory per generation, at most
    1,000. Once the usage table is ready, counts come from it, as do the label's (`usage-count`): the same counts, as
    its build counts the blank subjects' triples too ([2.5](#25-derived-data-pre-caching)) _(P-27c)_.
  - **Order and pages:** axioms sorted by their subject's casefolded display name, then IRI; then, for a property,
    the general class axioms that mention it; then subjects not in `entity`: undeclared IRIs, since P-47 made
    declared individuals entities. Uberon's 261 such usages, from 70 subjects, are now 3, from SWRL variables; HPO and
    NCBITaxon have none. Pages of 50 axioms: next,
    previous and go to page. An entity split across pages is marked "(continued)". A property's usage is known by its
    subject and its place among that subject's values of the property, in N-Triples order, a blank one's by its store
    label, which a page reads for its own usages (`browl.usages.read_values`), so each page holds exactly 50 _(P-27c)_.
    - _(P-27c)_ So reading a property's usages holds only their subjects, not their values: with the values, 20,000
      literals of 100 KB each would have held 2 GB for one request (C2 of PR #113's review). A page reads its
      subjects' values of the property with a cap on the result (`CONSTRUCT_MAX_BYTES`), above which it says it's too
      large to show; a subject with very many values of one property is rare. The usage table stores no values
      either.
    - _(P-27b)_ The group with no single subject comes after the named subjects for any entity, not only a property:
      a class's SWRL rules are in it. A subject's name is its first entity's display name, else its IRI; its usages
      keep one order, so each page holds the same ones every time. A page past the first is `page=N`, and each page
      has one URL: a `page` that isn't a positive integer without leading zeros, is repeated, or is past the last is
      a 404, and `page=1` redirects to the URL without it. A page with the hash-IRI script shows its own entity's
      first page rather than 404 a page it lacks, as its fragment's entity may have it; the script's lookup 404s a
      page that entity lacks. The paging, at the top of the tab, is the results pager the search results page
      shares (P-45, `templates/pager.html`; its look in [2.9](#29-page-layout), Pager): ‹ and ›, and a small GET
      form, "Page N of M", in which Enter goes to the page. Without JS they load the page; with htmx they swap in its
      tab panel alone (`panel=1`, from the hash route on a hash entity's page), scrolled to its top, the focus kept on
      the control used, else on the panel, and push the page's URL, so Back and Forward step through pages
      ([2.9](#29-page-layout)); the form reads `02` as 2, and replaces the entry if it's the page shown. A
      modifier-click on ‹ or › is left to the browser, and a panel that can't be fetched loads the page instead. In the
      window-filling frame it stays in view as the tab panel scrolls, within the panel rather than in the tab bar,
      which holds only the tabs; in the one-page view it scrolls with the page. The count is in the
      tab's label only.
  - **Layout** _(P-27b)_: a frame-like `<dl>`, as on the Overview: each subject once, in the label column, linked to
    its page (`named_iri`), "No single subject" for the group with none; its axioms beneath, one per line, in
    Manchester syntax with the Overview's tokens (`manchester`), sorted by kind and text.
    - **Three columns:** the subject; the axiom's keyword (`SubClassOf`, `EquivalentTo`, `DisjointWith`, `Domain`,
      `Type`, an assertion's property, such as an annotation assertion's); and the rest of the axiom. Each line is a
      CSS subgrid of the last two, so the keywords line up down the tab. The split comes from the node, not its text
      (`browl.owl.Axiom.subject_split`): the layout's first item is the subject, the second a keyword or an entity.
      The subject's repeat at the start of the line isn't shown, but is in visually hidden text, as text, not a
      link, so a screen reader reads the line as the whole axiom. A line that doesn't start with its subject and a
      keyword spans both columns: a property chain, which the property it implies owns
      (`p o q SubPropertyOf: r`); a characteristic (`Functional: p`); an n-ary axiom written as a list
      (`DisjointClasses: A, B, C`); a negative assertion (`not (…)`); an `OtherAxiom`; and every line with no
      subject. An axiom's annotations follow it on its line, in the rest's column (P-49). The rest, or a whole
      axiom, with more than one set of parentheses is broken across lines within its column (P-37; Axiom layout,
      below). In a narrow tab (under 30rem, as the frames below) the subject goes above its lines, which keep the
      two columns, a step in.
    - **Symmetric axioms subject first:** `EquivalentTo`, `DisjointWith`, `SameAs`, `DifferentFrom`, equivalent and
      disjoint properties and `InverseOf`, in their two-member form, are written with their members sorted, so the
      subject could be on the right. A line has its subject first (`browl.owl.Axiom.with_first`): on Y's tab,
      `X DisjointWith Y`, stated on X, is under X as `X DisjointWith Y`, though Y sorts first. Only the order it's
      written in changes, not the axiom; the page data holds it so.
    - **The entity highlighted:** wherever the page's entity is in a line, its keyword column and its annotations
      included, it's in a `<mark>`, with a background and bold, so not by color alone (WCAG AA in light
      and dark: `--mark-bg`); a link stays a link. The macros compare IRIs, not names. Not in the subject column,
      nor an `xsd:anyURI` value of its IRI, which is a literal, not a reference to it (P-58).
  - **Annotation assertions** _(P-27b)_: most usages are annotation assertions (`S P <entity>`, or `S <entity> V` for
    an annotation property), so they have a node of their own (`browl.owl.AnnotationAssertion`), shown
    `subject property value`, as a property assertion is, and as the OWLAPI's renderer writes it. The Overview's
    axioms still leave them out.
  - **Axiom annotations** _(P-27b, P-49)_: every line shows its axiom's annotations after it, as on the Overview
    (Axiom annotations, below). A usage can be found through them alone: the entity is in them and not in the rest
    of the axiom. That's a reified axiom's root (a synonym annotated with a synonym type, a definition with a
    `hasDbXref`), and a root with no subject whose only mention is in its annotations (an annotated general class
    axiom, an n-ary `DisjointClasses`); such a line keeps the entity marked in them. The nodes (`browl.owl.Annotation`,
    `Axiom.annotations`, which `convert_axioms` fills from an annotated OWLAPI axiom) are the Overview's too.
    - **Fetched for the page** _(P-49)_: a usage whose terms are known is written, not fetched (A page fetches,
      below), so a page also fetches the reified `owl:Axiom`s, with their nested annotations, that may annotate its
      usages with a subject (`usage-annotations.rq`): by the triple's subject and predicate, and its object, an IRI;
      a literal, by a SHA-256 digest of its lexical form, language tag and datatype, so a long value isn't written
      into the query; or any blank node, as a reified axiom's blank target can be a copy of the triple's node. The
      OWLAPI makes an axiom of a reified one even without its triple, and the query can find a subject's others with
      a blank object and the same predicate, so these are parsed apart, and each adds its annotations only to the
      page's axiom that is the same without them (`browl.usage_axioms.usage_axioms`). Every fragment is pruned, and its
      annotations counted, as the Overview's is (Axiom annotations, below). If these would take the page past
      `CONSTRUCT_MAX_BYTES`, `MAX_FRAGMENT_IRIS` or `MAX_FRAGMENT_ANNOTATIONS`, or their query fails, the lines are
      shown without them, with a note; past the caps without them, the page is too large to show.
  - **Anonymous individuals' assertions** _(P-47)_: each is an `assertion` root (the owner map, above), listed in the
    group with no subject. A page fetches them exactly (`usage-assertions.rq`): by subject label, predicate and object
    (`usage_root.object`), with their reified axioms and no blank-node closure; a class-expression object is
    `DESCRIBE`d into a fragment of its own (`UsageFragments.assertions`), parsed with them. A `DESCRIBE` closure can
    still reach an anonymous individual (through `hasValue`, `oneOf`, an annotation's value), so every closure drops
    the triples of each blank subject that `is_mapped` (2.5) finds is one (`_without_individuals`).
  - **Before the usage table is ready** (about 4 minutes after a NCBITaxon load; seconds for Uberon and HPO): an
    entity with up to T = 20,000 usages streams them all, sorts and slices, per request: at most 0.21 s on NCBITaxon
    (8–11 µs per usage) and 0.1 s on Uberon and HPO (2–4 µs). That's every entity but 28 in NCBITaxon, 7 in Uberon and
    5 in HPO. Above T, the tab shows its count and "Preparing…", with an estimate, and htmx polls until the table is
    ready. **Once it is,** every page and count is a range read on it.
    - _(P-27b)_ The count is read first (2 ms for most), and above T no usage is streamed.
    - _(P-27c)_ "Preparing…" is in an element of its own (`#usage-preparing`), which polls its own page's tab panel
      (`?tab=usage&page=N&panel=1`, or the hash route's) every 5 s (`POLL_S`) into the tab panel, so the panel
      replaces it once the table is ready, and the next poll is the last; the tab stays selected and the URL
      unchanged. A poll (`HX-Trigger: usage-preparing`) for a page past those listed gets the first page, as htmx
      doesn't swap a 404 and would poll on. Without JavaScript, reloading the page shows it. The estimate, "Ready in
      about 3 minutes" or "less than a minute", is from the build's progress (`UsageTables.remaining_s`): the scan's
      rate so far gives its time left, and the writing after it takes about a quarter of the whole (`WRITE_SHARE`;
      0.23–0.27 measured). The count is of the triples the scan reads, with the same filter (`usage-scan-count.rq`; 4 s
      on NCBITaxon, alongside the ranking), so the rate isn't biased. A build in another worker, or none, gives no
      estimate. If the build failed or was canceled, the tab says its usages can't be shown, and doesn't poll.
  - **Not built:** walking `entity` in name order to fill a hub's first pages before the table is ready, and caching
    each hub's sorted list on first view. S-7 found the walk fast for the hubs too large to stream (7–75 ms for
    page 1 of the ranks and annotation properties), but slow for clustered ones: NCBITaxon's subclasses share name
    prefixes, so 248 of its 278 entities over 1,000 usages need over 20 K candidates for page 1. Both would serve
    only the minutes before the table is ready. If waiting for hubs then proves a nuisance, the walk for page 1 can
    be added alone, without the cache.
  - **A page fetches** only the declaration types (`owl:Class`, the property types, `owl:NamedIndividual`,
    `rdfs:Datatype`, `swrl:Variable`) of the IRIs it mentions, not every type as `entity-types.rq` does, or other
    entities' class assertions and property characteristics join the page. Fetching, parsing and rendering a page
    takes 7–9 ms at p50 and 78 ms at most.
    - _(P-27b, `browl.usage_tab.fetch_usage_fragments`)_ Two fragments, each parsed by the OWLAPI once: the usages
      with a subject, and those with none. A triple usage whose terms are known (an IRI object; a property's IRI or
      literal value, read first, _P-27c_) is written, not fetched; the others are fetched by their blank nodes'
      store labels, with their closures and the annotations on them, and a reified axiom with the triple it
      annotates. Then the declaration types of every IRI
      either mentions. If the fragments mention more than `MAX_FRAGMENT_IRIS` IRIs, or are larger together than one
      query's result may be (`CONSTRUCT_MAX_BYTES`, which keeps the OWLAPI's input within its heap; the literals
      written in pass no query's cap), the page says it's too large to show instead.
    - **Matching axioms to subjects:** an axiom of the first fragment goes to the page subject it's about, as the OWLAPI
      lists an entity's axioms (`browl.axioms.axioms_about`: `getAxioms(entity)` for each of the IRI's entities, a
      class's `HasKey`, the chains that imply a property, the annotation assertions on the IRI, and its annotated
      declarations), which follows OWL's RDF mapping, where an axiom's main triple has its subject as subject. A
      two-member axiom about two page subjects, `DisjointClasses(A, B)`, goes to the first that has fewer axioms than
      usages. None can be about no page subject: each axiom the fragment holds comes from a usage's own triple, the
      closure of a blank node a triple of the subject's leads to, or a reified axiom whose `owl:annotatedSource` is the
      subject (the owner map's roots, 2.5), so its main triple's subject is the page subject, and the declaration types
      fetched with them are only declarations; an IRI-named `owl:Axiom`, restriction, `owl:AllDisjointClasses` or SWRL
      rule, whose type isn't fetched, parses as no axiom at all. One that were about none would be logged and left out;
      sweeps of the API's pages found none ([`research/P-33`](../research/P-33/README.md)). The second fragment is
      parsed apart, since a negative property assertion or an n-ary axiom there would be about each subject it names.
    - **Timings** _(P-27b, `research/P-27b/bench.py`)_: the first page with its count, as the tab reads it (count,
      stream, sort, fragments, parse, links and HTML), for the 30 largest entities up to T and 150 at random, 3 runs
      each after a warm-up, on S-7's setup: HPO 9 ms at p50, 88 ms at p95, 175 ms at most (`hasRelatedSynonym`,
      15,659 usages: 99 ms streaming, 52 ms sorting); Uberon 11 ms, 55 ms, 323 ms (`oboInOwl:source`, 19,155 usages,
      whose other runs took 235 and 197 ms: 208 ms streaming its literals); NCBITaxon 9 ms, 162 ms, 289 ms
      (NCBITaxon_156408, 17,119 usages: 100 ms streaming, 169 ms sorting, its names read from 3 M entities). So N-3
      holds on all three. The count alone: 2 ms at p50 and 4–6 ms at p95. Building the derived database took 9 s,
      12 s and 207 s.
    - **Timings once the table is ready** _(P-27c, `research/P-27c/pages.py`)_: the first page with its count, as the
      tab reads it from the table (count and rows, the values, fragments, parse, links and HTML), for the 30
      most-used entities and 150 at random, and their middle and last pages, 5 runs each after a warm-up on
      NCBITaxon, 3 on Uberon and HPO: NCBITaxon's most-used, `hasDbXref` (3,075,835 usages), 26 ms at p50 and 32 ms
      at p95; all its first pages 3 ms at p50, 15 ms at p95, 33 ms at most; deep pages 24 ms at p95. Uberon and HPO:
      most-used (`hasDbXref`, 121,833 and 84,247 usages) 31 ms at p50, 35 and 40 ms at p95; every page 51 ms at most.
      The table's read takes under 1 ms at p95. So N-3 holds for every entity once the table is ready. Every page
      held one axiom per usage.
    - **Streamed again** _(P-27c, `research/P-27c/streamed.py`, P-27b's bench with a property's values read per
      page)_: NCBITaxon 7 ms at p50, 154 ms at p95, 207 ms at most; HPO 8 ms, 89 ms, 189 ms (`dc:date`, 13,571
      usages); `hasRelatedSynonym` 137 ms, of which 88 ms streaming its subjects and 17 ms sorting, against 175 ms.
  - **Failures** _(P-27b)_: a count, stream, fetch or parse that fails fails only the tab's content, with "The usages
    can't be shown just now.", the full error logged, as the Overview's panels do.
  - **Data** _(P-27b)_: a page is a `UsageTab`, built apart from its HTML for the JSON API (P-33).
  - **Filters** (U-34, Later) can read the usage table, which stores each axiom's kind and main predicate
    ([2.5](#25-derived-data-pre-caching)). Before it's ready, the filters would wait for it, as the largest entities
    do.
- **Individuals** _(P-48; U-18)_, classes only, and only for a class with members, the last tab: the class's
  members, the named individuals with a `rdf:type` triple naming it (asserted, or inferred where a reasoner ran), not
  its subclasses' members. ROBOT adds only direct types, but an asserted indirect type stays, so such an individual is
  listed under both classes. Labeled with its count, "Individuals (12)", from `member` (its last position plus one,
  [2.5](#25-derived-data-pre-caching)), read with the page's entities, so nothing is fetched for the label. One line
  per member: its name linked to its page, then at most 5 of its other types (`MAX_MEMBER_TYPES`), by name, muted,
  and "+N more" past them (`type_count`), read in name order (`type_index`) for the whole page at once, at most one
  more per individual, so an individual with very many types can't make a page large. Sorted by casefolded display
  name, then IRI, and paged as the Usage tab is (50 to a page, P-45's pager, `page=` and `panel=1` alike); each page
  is a range read of `member` and one capped read of its members' types. Anonymous individuals have no page and aren't
  listed; their class assertions stay on the class's Usage tab. A page is a `MemberPage` (`browl.individuals`), built
  apart from its HTML for the JSON API (P-33). Uberon's tab takes 4 ms at p95, the list 3 ms
  ([`research/P-48`](../research/P-48/README.md)), within N-3.

**Individuals' pages** _(P-47; U-18)_: a named individual (`owl:NamedIndividual`) is an entity, with a page
at its IRI's URL like any other ([2.3](#23-iri--url-mapping)), its type "Named individual" in the header and among the
search's type filters ([2.6](#26-search)), and its names searchable. Its Overview has the annotations panel, and its
own sections in the logical-axioms panel (Individuals, below). Its Usage tab lists the axioms that name it, such as
other individuals' assertions with it as value, and class expressions with it in `ObjectOneOf` or `ObjectHasValue`.
Its hierarchy column is in [2.9](#29-page-layout). An individual typed or used but not declared gets no page, as an
undeclared class gets none, and its usages stay under subjects not in `entity`. Anonymous individuals get no page
either: they're shown where they're used, and the owner map finds their assertions, so the Usage tabs list them,
not only count them ([2.5](#25-derived-data-pre-caching)). The page's data is typed models, as every entity page's
is (below). Uberon's 67 individuals' pages take 14 ms at p50 and 58 ms at p95, their Usage tabs 16 and 84 ms
([`research/P-47`](../research/P-47/README.md)), within N-3.

**Annotation properties' pages** _(P-51; U-55)_: every annotation property the ontology or its imports use is an
entity, declared or not, with a page at its IRI's URL ([2.3](#23-iri--url-mapping)), Overview and Usage tabs, and a
place in the annotation-property tree. Each property's kind is decided once, by the entities hook, and stored in
`entity`; the annotations panel, the axiom counts and the Usage tab read it there. A declared one keeps its row from
the entity list; the others are added by the entities hook (`browl.annotation_properties`;
[`research/P-51`](../research/P-51/README.md)):

- **Kinds, as the OWLAPI reads them:** a declared type wins: a property declared an object or data property is one,
  even a built-in (`rdfs:comment` declared a data property gets no annotation-property row). An undeclared one's kind
  follows the OWLAPI's RDF parser (OWLAPI 4.5's `OWLRDFConsumer`, as in `robot.jar`):
  - **Logical evidence** makes it an object or data property: a value restriction on it (`owl:someValuesFrom`,
    `owl:allValuesFrom`, `owl:hasValue`, `owl:hasSelf`), `owl:inverseOf`, a property chain, a key, an
    `owl:AllDisjointProperties` list, a negative property assertion, a SWRL atom, a characteristic only object
    properties have (`owl:TransitiveProperty`, `owl:SymmetricProperty`, …; not `owl:FunctionalProperty`, which the
    OWLAPI leaves unparsed on an undeclared property), or an `rdfs:range`, unless use or a link below makes it an
    annotation property first. It beats use as an annotation predicate, unless the property is declared an annotation
    property.
  - **Annotation-property evidence:** use as the predicate of a triple, whatever its subject (an entity's annotation
    assertion, an annotation on a reified axiom, or one on the ontology itself), or an `rdfs:domain`.
  - **Spread along `rdfs:subPropertyOf`**, both ways and transitively, through undeclared properties only, from a
    property whose kind is known: logical evidence from a declared object or data property or one with evidence, and
    annotation-property-ness from a built-in, a declared annotation property or one used as an annotation predicate.
    Two undeclared properties linked only to each other are no annotation properties, and their axiom is a logical
    one. A sub-property axiom is an annotation axiom only when its subject is an annotation property.
  - **Left out:** the RDF, RDFS, OWL, XSD and SWRL (`swrl:`, `swrlb:`) vocabularies' other properties, and
    `owl:equivalentProperty`, `owl:propertyDisjointWith` and cardinality restrictions, which the OWLAPI doesn't parse
    on an undeclared property.
  - **Checked against the OWLAPI:** `tests/test_annotation_properties.py` compares the stored kinds and flags with the
    OWLAPI's signature of a fixture with every kind of evidence, listing the deliberate differences: where the OWLAPI
    puns a property (logical evidence and use as an annotation predicate), browl keeps only the logical kind, and an
    isolated pair, which the OWLAPI makes annotation properties, is left out.
- **Finding them:** four queries over the store (`browl.precache.entities`): `PROPERTY_FACTS`, each property's declared
  types, characteristics, domains and ranges; `SUB_PROPERTIES`, the `rdfs:subPropertyOf` triples between IRIs;
  `PREDICATES`, one scan, `SELECT ?property { ?s ?property ?o } GROUP BY ?property`, which gives each predicate once;
  and, only if there are undeclared candidates, `STRUCTURAL`, their logical evidence, in batches of 500. The scan
  keeps only the predicates that may be annotation properties as it streams, and the rows go in in batches. 4 s on
  NCBITaxon. With imports, the scan reads the default graph and the named graphs (`GRAPHS_PREDICATES`,
  `{ ?s ?p ?o } UNION { GRAPH ?g { ?s ?p ?o } }`, no default graph given), as over `UNION_GRAPHS` it takes 48 s, and
  5 s this way.
- **Built-ins** (`rdfs:label`, `rdfs:comment`, `owl:versionInfo`, …) need no declaration (OWL 2 Structural
  Specification §5.8.1), so a used one is shown and counted like a declared one, and an unused one gets no page. A
  built-in is used if it's a predicate, at either end of an `rdfs:subPropertyOf` triple, or has a domain or range.
  Most ontologies give them no label, so their display name is their CURIE (`rdfs:comment`). One the ontology labels
  is shown in the annotation-property tree and hierarchy column with its CURIE after the label, "Definition
  (rdfs:label)", added as they're rendered (`TreeNode.curies`), so the label can't pass for another property's in a
  list of properties. Elsewhere (page header and title, annotations panel, Usage tab, search page, JSON API) the
  label is shown alone; the page header gives the CURIE on its own line.
- **Undeclared others**, which OWL 2 DL requires to be declared, are marked `undeclared` in `entity`: their page header
  and their name in the tree say "undeclared", the JSON API has `"undeclared": true`, the home page's counts leave
  them out, and loading logs a warning naming them (the first 10, as the reserved-prefix warning does). In the tree, a
  sub-property cycle is one node, and each undeclared member's name is marked, the representative's and each
  equivalent's (the API's `undeclared_equivalents`): declarations are syntax, so a declared member doesn't make the
  others declared.
- **Declared as uploaded:** after a reasoning run the store holds ROBOT's output, where every entity is declared
  ([2.4](#24-load-pipeline)). So the imports stage records the annotation properties the upload and its imports
  declare, as written (`job.declared_annotation_properties`), and the hook marks undeclared every other annotation
  property but the built-ins. Without the record (more than 10,000 declarations), the store's declarations decide.
- **An undeclared logical property's assertions:** the OWLAPI renders an entity's axioms from its fragment alone, so
  an undeclared property the hook found to be an object or data property from evidence elsewhere would be read as an
  annotation, and shown nowhere. A page declares, in the fragment, each predicate of the entity's own triples that
  has no row in `entity`: an object property if any of its objects isn't a literal, else a data property.
- **Links:** the annotations panel's property names and the Usage tab link to their pages, as they do to any
  entity's, and the JSON API lists them. The search page's property list is a set of checkboxes, not links; its labels
  are the properties' display names, so a built-in shows as its CURIE.
- **Search** finds a built-in by a label the ontology gives it, and by its CURIE or IRI (`rdfs:comment`; P-52,
  [2.6](#26-search)).
- **Usage tab:** a heavily used built-in's is large (NCBITaxon's `rdfs:label` is on 3.03 M classes), and it's shown
  in full, like a declared property's.
- **Cost on NCBITaxon** ([`research/P-51`](../research/P-51/README.md#cost-on-ncbitaxon-before-and-after)): the
  entities hook takes 4.3 s more (29 s; 0.2 s more on HPO and Uberon), and the whole pre-caching stage is unchanged
  within its run-to-run spread (393–414 s). The new rows' usages, 3.03 M of them `rdfs:label`'s, grow the usage table
  from 21.9 M usages and 608 MiB to 24.9 M and 681 MiB, and its build from 244 s to 253 s. `rdfs:label`'s Usage tab
  pages (first, middle and last of 60,502) and the API's take 19–39 ms at p50 and 209 ms at most once the table is
  ready, as `hasDbXref`'s (3.08 M usages) do; before it is, its count takes 2 ms and the tab says its usages are being
  prepared. So N-3 holds; the autocomplete (N-2) is unchanged, as NCBITaxon gives its built-ins no labels. Collecting
  the declarations in the imports stage's riot pass costs nothing measurable (22.4 s against 22.1 s on NCBITaxon's
  RDF/XML).

**Overview tab:**

```text
 Annotations
   label            Heart
   exact synonym    cardiac muscle organ                  @en
                    heart organ                           @en
   definition       A hollow, muscular organ which, by contracting
                    rhythmically, keeps up the circulation of the blood.

 Logical axioms
   SubClass Of      Organ
                    part_of some 'circulatory system'
   Equivalent To    …
   Disjoint With    Lung
```

- **Annotations panel:** from the entity's own triples, grouped by annotation property, with the property's display
  name shown once and one line per value. Language tags are shown small and muted. IRI values are links, and so are
  `xsd:anyURI` literals (below). Long values, such as definitions, wrap within the readable text width
  ([2.9](#29-page-layout)). Property order: the configured name properties first, in their configured order, then the
  others alphabetically.
  - **Many values** _(P-57, U-58)_: a property with more than 7 values shows its first 5, then a disclosure, a native
    `<details>` in a last `<dd>`, whose summary says how many more ("25 more values") and which opens the rest (one per
    line, as above). The home page folds its prefixes and imports the same way, past 15 after the first 12. The
    thresholds are `browl.pages.VALUE_FOLD` and `LIST_FOLD`; each folds only past at least two more than it shows, so
    a disclosure never hides just one or two. The rest stay in the page, for copying, and for find-in-page in browsers
    that search closed disclosures; no JavaScript, and no request on opening. A scroll box of fixed height was
    considered and set aside: it hides content at an arbitrary point without saying how much, nests scrolling, and is
    cut off in print.
  - **Which triples** _(P-16a; P-51)_: one SPARQL query (`browl/sparql/entity-annotations.rq`), run alongside the
    axioms' fetch, reads the entity's triples whose predicate may be an annotation property: one of OWL 2's built-in
    annotation properties (`rdfs:label`, `rdfs:comment`, `rdfs:seeAlso`, `rdfs:isDefinedBy`, `owl:deprecated`,
    `owl:versionInfo`, …), or any property outside the RDF, RDFS, OWL, XSD and SWRL (`swrl:`, `swrlb:`) vocabularies
    that isn't declared an object or data property, unless it's declared an annotation property too. This cheap
    pre-filter, which `entity-value-annotations.rq` shares, keeps declared properties' assertions from counting against
    the query's `LIMIT`; then the values whose property has an annotation-property row in `entity`, or is a built-in
    with no row of another kind, are kept in Python, so the panel follows the entities hook's kinds (Annotation
    properties' pages, above). No `DISTINCT`, which can slow Fuseki: repeats, which only the imports' merge could give,
    are dropped in Python. Like the axioms' queries, it sees the imports when the ontology has any. A blank value (an
    anonymous individual) is left out. Axiom annotations on the assertions (such as a definition's references) are
    read by a second query (Axiom annotations, below).
  - **Why not from the axioms' fragment:** the OWLAPI could list the annotation assertions of the fragment it parses,
    but then the annotations would fail with the axioms, and an entity with too many axioms (below) would lose its
    label and definition too. A separate query costs one more round trip, run at the same time.
  - **Order:** properties other than the name properties go by the name the page shows for them, case-insensitively:
    their display name if they have a page, else a standard vocabulary's prefixed name (`rdfs:comment`), else the IRI.
    A property's literals come first, by their language's place in the language ranking ([2.7](#27-display-names)),
    then by text, then by language tag, datatype and direction, so ties don't follow Fuseki's order; then its IRIs, by
    the name the page shows for them, as properties are, then by IRI. An `xsd:anyURI` literal of an absolute IRI sorts
    with the IRIs, as its IRI would, after an IRI value of that IRI (below).
  - **Values:** a literal is isolated in `<bdi>`, with its language as `lang` and its base direction, if any, as
    `dir`, cut to `MAX_LITERAL_CHARS`. A language tag longer than 35 characters (`MAX_LANGUAGE_CHARS`, BCP 47's
    practical limit) isn't given as `lang`, and is shown cut short. An IRI with a page links to it; another `http` or
    `https` IRI links to itself (`rel="nofollow noreferrer"`, so a private deployment's host isn't sent to it) if it's
    short enough to show whole (`MAX_IRI_CHARS`), as a cut one could hide where it goes; any other is text. A prose
    property's literal links the entities it mentions ([3](#later), Entity mentions in prose, Links on pages). _(P-89)_
  - **`xsd:anyURI` literals** _(P-58)_: one whose lexical form, leading and trailing whitespace ignored, as XSD's
    collapse facet for `anyURI` implies, is an absolute IRI (whitespace within makes it not one) is shown as that IRI
    value would be, if it would be a link: to an entity's page, by its name, or to itself. Any other, relative,
    `mailto:` or too long, stays text, as a literal. So does a plain string that only looks like a URL: only the
    datatype says a value is one, and linking by guess would turn text in definitions and comments into links
    unpredictably. Everywhere values are shown: the annotations panels, on entity pages and the home page, and axiom
    annotations. It's a data value, not a reference to an entity: it isn't highlighted as the page's entity (Usage
    tab, above), and the JSON API gives the literal as stored, with its datatype, and adds nothing to `entities`; the
    page looks its IRI up apart (`browl.links.read_page_links`), in the same derived-database read. Values of a
    property shown as the same IRI, an IRI value and `xsd:anyURI` literals of it, are shown once, the first in order,
    with all their axiom annotations (`browl.overview.distinct_values`); the API gives each.
  - **Limits:** an entity with more than 1,000 values (`MAX_ANNOTATIONS`), or whose values come to more than 4 Mi
    characters as Fuseki sends them (`MAX_ANNOTATIONS_CHARS`, so huge values can't exhaust the app's memory), gets a
    note instead, as for too many axioms. A failed query fails only this panel, as the axioms' does (below).
- **Logical-axioms panel:** grouped by axiom kind under familiar section names (Equivalent To, SubClass Of, …), in
  frame style (below). Empty sections are omitted, but an individual's Types (below). _(P-16b, P-16c)_
  - **Classes:** Equivalent To, SubClass Of, Disjoint With, Disjoint Union Of, Keys, and General class axioms that
    mention the class.
  - **Properties** (U-31): Equivalent To, SubProperty Of, Domains, Ranges, Characteristics (functional, transitive,
    …), Inverse Of, Disjoint With, and SuperProperty Of (Chain), the chains that imply the property. An annotation
    property has only SubProperty Of, Domains and Ranges.
  - **Individuals** _(P-47)_: Types, Same As, Different From, Object property assertions, Data property assertions, and
    Negative property assertions. Each property under Object and Data property assertions is a group of its own
    (`AxiomGroup.property`): the section's label spans both columns, then the property's name, indented, with its
    values, as an annotation's are; in a narrow panel, where the values go under the labels, they're a step further
    in than the property (Compact layout, below). Same As has a line per other member, Different From one per axiom,
    its others separated by commas, and a negative assertion is `property value`. A punned individual's assertions go
    under these sections, after its other kinds', not Other axioms; an assertion of an inverse property is shown whole
    there.
    Its Types section is shown even if it has no types, with the note "None asserted.": it's where a reader looks
    first, and the only place that says so when the hierarchy column ("No named type") is folded away. A type that's
    a class expression is a type, so its Types aren't empty.
  - **Frame-style lines** (`browl.frames`): a line shows an axiom by its operands that aren't the entity, from its
    named roles: on Heart's page, `Heart SubClassOf Organ` is `Organ` under SubClass Of.
    - An n-ary disjointness is one line, its other members separated by commas, as are a disjoint union's members and
      a key's properties.
    - A chain's properties are separated by `o`, and a characteristic is its keyword (`Functional`).
    - Under Equivalent To each equivalent is a line of its own, shown once, though axioms may state it more than once.
    - An axiom with the entity on both sides shows the entity: `C owl:equivalentClass C` and `p owl:inverseOf p`
      under Equivalent To and Inverse Of, and `C owl:disjointWith C` (C is empty) under Disjoint With.
    - An axiom whose entity isn't where its section expects it, or an empty key or disjoint union, is shown whole:
      under General class axioms if it's a class axiom, such as `hasPart some Heart SubClassOf Vertebrate`, else
      under Other axioms, last, such as `inverse (p) Domain C` on p's page.
  - **Implied equivalents:** a member of the class's equivalence group (`equiv_group`, 2.5) that no axiom of the
    class states is a line under Equivalent To marked "(implied)". It's equivalent through a chain of equivalences or a
    cycle of subclass axioms. That includes a three-way `EquivalentClasses`, which the store holds as pairwise
    triples. The group has no bound, unlike the class's axioms, since a cycle of n subclass axioms makes a group of n.
    So a page reads at most 1,000 of its members (`MAX_EQUIVALENTS`), with the links, in the thread pool. If there are
    more, a note says not all are shown.
  - **Order:** a class's sections in the order above, then each property type's, then Other axioms. Within a section,
    lines that show one named entity come first, stated and implied alike, by the name the page shows for it,
    case-insensitively. Then come the others, by their text with the names the page shows, then by IRI.
  - **Punning:** an IRI with sections for several types has each type's under a heading naming the type, as the
    header and the hierarchy column name it ("Class", "Named individual"; `browl.frames.by_kind`), in the order above,
    which is the column's; so "SubClass Of Animal" and "Types Animal" on `Dog`'s page are told apart. The headings are
    `<h3>`s, each type's sections a `role="group"` labelled by its heading, so screen readers see the grouping too. A
    section keeps its own label, which the heading makes unambiguous where two types share it (Equivalent To). Other
    axioms, which are no one type's, come after the groups, under no heading. An IRI with one type's sections, Other
    axioms besides or not, has no headings. _(P-47)_
  - **Symmetric axioms:** one stated on another entity shows the page's entity first. A section shows only the
    other members (`B` under Disjoint With on A's page); an axiom shown whole, such as an inverse property's assertion
    under Other axioms, is written with the entity first (`browl.owl.Axiom.with_first`), as on the Usage tab. _(P-27b)_
  - **The entity highlighted** where a line shows it, such as in a general class axiom, as on the Usage tab
    (`<mark>`); not in the annotations panel. The frame keeps its two columns. _(P-27b)_
  - **Line breaks and keyword styles** _(P-37)_: a line with more than one set of parentheses is broken across lines
    by its structure, and axiom keywords and constructors are styled apart, here and on the Usage tab
    (Axiom layout, below).
  - **Data:** each section (`AxiomGroup`) holds its label and lines; a line (`FrameLine`) its axiom, None for an
    implied equivalent, and the operands it shows, so the JSON API (U-42) returns the frame as the page shows it.
- **Axiom annotations** _(P-49; U-35)_: an annotation value or a logical axiom shows its axiom's annotations after it,
  on its line: a box per property, `property: value, value`, small and muted, tinted teal with a thin teal border
  (`--annotation-bg`, `--annotation-border`): `A hollow, muscular organ … ⟨database cross reference: PMID:1234,
  ZFA:0000114⟩ ⟨has synonym type: plural form⟩`. The property is a label, set apart from its values in a way a literal
  can't fake: semibold in the text color, not underlined, in the accent and underlined on hover. A text value stays
  muted, and an entity value is a link, in the accent with its underline; the template marks the property
  (`annotation-property`), so it's styled apart from a value that's a link. Properties and values are sorted as the
  annotations panel's are, with no language ranking (`browl.annotations.shown_annotations`). A box doesn't split across
  lines: it moves to the next if it doesn't fit, and one wider than its line wraps within it, its first line on the
  text's; its padding keeps the border off the text, and its margin off the lines above and below. An annotation's own
  annotations are boxes within its value's box. Values and links render as an annotation's do, and a blank value (an
  anonymous individual) is left out, as in the panel. The boxes are the template's markup (`annotations.html`'s
  `axiom_annotations`), outside each value's `<bdi>`, so a value's own text can't pass for an annotation; visually
  hidden brackets around each keep where it starts and ends in what screen readers read and in copied text. `--muted`
  and `--accent` are AA on the tint in both themes, and the border is 3:1 or more against the page and the cards; the
  page's entity, marked where it's in them, is `--fg` on `--mark-bg`, where `--muted` isn't AA in the dark theme.
  - **Annotations panel:** a second query (`entity-value-annotations.rq`), run alongside the panel's, reads the
    annotations of the reified `owl:Axiom`s whose source is the entity, whose property is an annotation property
    (`entity-annotations.rq`'s test) and whose target isn't blank, and of the `owl:Annotation`s nested on them, one
    row per annotation with the node it's on and what that node annotates. Python matches them to the entity's
    annotation values, and drops repeats, not `DISTINCT`. Its rows have a cap of their own (`MAX_AXIOM_ANNOTATIONS`,
    2,000), and so do its characters (`MAX_ANNOTATIONS_CHARS`), so an entity whose values carry many annotations doesn't
    lose a panel that renders without them: past either cap, or if the query fails, the values are shown without them,
    with a note, and the error's logged only if the panel's own query succeeded. Each node is placed once, on one source
    and what it annotates (`browl.nesting.annotation_sources`): on the shallowest path to it, so a cycle of
    `owl:Annotation`s ends, and no deeper than `MAX_ANNOTATION_DEPTH` (49, `MAX_DEPTH` - 1, so an annotation's nodes
    stay within `MAX_DEPTH`).
    A literal's base direction is lost in a nested annotation's value, as the nodes don't hold it.
  - **Logical-axioms panel:** a reified `owl:Axiom` points at the entity or a root (`owl:annotatedSource`), not from
    them, so `entity-axioms.rq` holds none. A third fragment query (`entity-axiom-annotations.rq`), run alongside the
    other two, describes the reified axioms whose source is the entity, but for its annotation assertions (by
    `entity-annotations.rq`'s test), or one of its roots, or that annotate a symmetric axiom another entity states
    with it, and the `owl:Annotation`s nested on them. So neither panel's caps count the other's annotations; the
    test and the root path are copied from the other queries, and a test keeps the copies the same. If they'd take
    the fragment past `CONSTRUCT_MAX_BYTES`, `MAX_FRAGMENT_IRIS` or `MAX_FRAGMENT_ANNOTATIONS` (2,000, as the OWLAPI's
    parse time grows with the square of one node's annotations), or the query fails, or the OWLAPI fails on the
    fragment with them but not without, the axioms are shown without annotations, with a note, rather than not at all
    (`browl.axioms.Fragment`). `entity_closure` keeps the annotations; the fragment-to-whole comparison test checks
    them too.
  - **Pruned before parsing:** the OWLAPI's parser overflows its stack on a cycle of `owl:Annotation`s, and follows
    nesting as deep as it goes. So every fragment, the Overview's and the Usage tab's, keeps each annotation node's one
    source, as above, and drops the nodes left out (`browl.axioms.pruned_annotations`, which counts the annotations
    kept, off the event loop). Converting an annotation leaves out its own annotations past `MAX_ANNOTATION_DEPTH`, so
    deep annotations never fail the panel.
  - **Merged lines:** two axioms that differ only in their annotations are distinct OWLAPI axioms, so frame lines are
    deduplicated by the axiom without its annotations, as are equivalents stated by several axioms, and a line shows
    the union of their annotations, each once.
  - **Cost** ([P-49 findings](../research/P-49/README.md)): on Uberon and HPO, the Overview's p95 went from 7 to
    10 ms for random classes; the most annotated entity took 41 ms, far inside N-3, with 147 annotations on its values
    and a 139 KB fragment.
  - **Data:** each value (`IRIValue`, `LiteralValue`) and `FrameLine` holds its `Annotation`s (a line's axiom without
    them), and each panel why they're left out, if they are (`annotations_left_out`), so the JSON API returns them too.
- **Compact layout** (U-32): label column and value column in a two-column grid; tight line spacing within a group and a
  little more between groups. Multi-column values for long lists are Later (U-33). Each panel is a `<dl class="frame">`,
  one `<dt>` per group and one `<dd>` per value; in a narrow panel the values go below their label. The label
  column fits its labels up to 12rem, so a long one, such as an IRI, wraps rather than squeezing the values. Labels
  look the same in every panel: muted plain text, a link showing as one only on hover or focus. _(P-16a)_
  A panel (and the Usage tab) stacks its frame below 30rem of its own width, by a CSS container query, so a panel
  narrowed by the hierarchy column or the panel beside it stacks even in a wide window. Stacked, each level is
  indented `--frame-step` (0.75rem) under the one above: a value under its label, an individual's property under its
  section label and its values under the property, a punned IRI's sections under their type's heading, a usage under
  its subject. _(P-47)_
  An axiom with more than one set of parentheses takes several lines, by its structure (P-37; Axiom layout, below).
- **Items** (P-91): a value's wrapped lines start under its first one's text, and a small muted bullet marks where each
  value starts, so a new value can't be taken for a wrapped line. Values are 2px apart. A label's only value has a bullet
  just when it takes more than one line; so with no bullet, a label has one value, on one line. That's CSS alone: the
  bullet's box is given a height from its item's. The same goes for a fold's values and the lists of individuals. The
  bullets are text, not backgrounds, which printing and forced colors drop, and aren't copied. The Usage tab's lines are
  2px apart too, but have no bullets, as nearly all start with a keyword, in a column of its own; they keep a hanging
  indent. The home page's Ontology panel has none either, as a name and a colon start each item: a link
  ("Classes: 47,948"), or in semibold with its colon ("**Logical:** 131,302").

**Panel data apart from its HTML** (for U-42): each panel and tab is built in two steps. First a function returns its
content as typed data (Pydantic models), with no HTML in it: annotations grouped by property, axioms grouped by kind,
direct parents and children, a page of the Usage tab. Then a Jinja template renders that data. The HTML pages are built
this way from v1, so the JSON API (U-42) can return the same models without rework ([2.13](#213-url-space-for-the-services-own-pages)).
A JSON axiom is its tree of nodes (`browl.owl`, below), which carries its Manchester text with full IRIs; P-33 adds
the display names of the entities it mentions. Making HTML belongs to the template layer. P-16 uses an axiom's named
roles (`SubClassOf.sub`, `SubClassOf.super`, …) for frame-style display ("SubClass Of  Organ").

**Manchester rendering** _(post-log; supersedes Q6's hand-written renderer; P-15b reverses P-15's choice of the
OWLAPI's renderer for display)_: the OWLAPI parses a fragment of the ontology fetched for each page
([S-4 findings](../research/S-4/README.md), [P-15 findings](../research/P-15/README.md)); browl converts the entity's
axioms into a typed tree and renders that in Python ([P-15b findings](../research/P-15b/README.md)).

An entity's axioms are those the OWLAPI lists for it (`getAxioms(entity)`, which includes the n-ary disjointness,
equivalence and difference axioms that list it), and for a class its `HasKey` axioms and the general class axioms
that mention it, for an object property the property chains that imply it, each without its annotations
(`browl.axioms.entity_closure`). That's every logical axiom about the entity, plus an annotation property's domain,
range and super-properties, which P-16 shows with a property's; not its annotation assertions (the annotations panel),
nor its usage in other entities' axioms, such as a property's in restrictions (P-27). An IRI with several types has the
axioms of each.

1. Fetch, with three queries (`browl/sparql/entity-*.rq`), two at once and then the third:
   - the entity's triples with their blank-node closure (`DESCRIBE`), together with each axiom rooted at a blank node
     that reaches the entity (with its closure): n-ary disjointness and difference (`owl:members`,
     `owl:distinctMembers`), negative property assertions (`owl:sourceIndividual`), and class axioms between class
     expressions or with the entity on the right. The query walks back from the entity, up through class expressions
     and lists, to a blank node nothing links to but an axiom annotation;
   - the triples where another named entity states a symmetric axiom with it as the object: `owl:disjointWith`,
     `owl:equivalentClass`, `owl:equivalentProperty`, `owl:propertyDisjointWith`, `owl:inverseOf`, `owl:sameAs`,
     `owl:differentFrom`; and an anonymous individual's `owl:sameAs` or `owl:differentFrom` with it, as a bare triple,
     since the first query drops a blank node linked from elsewhere _(P-47)_;
   - the named types of every IRI they mention, so the OWLAPI parses each as the kind of entity it is.

   Each query sees the imports when the ontology has any (`browl.fuseki.UNION_GRAPHS`, 2.4).
2. The OWLAPI parses that fragment as a small ontology. The axioms rendered from it are identical to those rendered
   from the whole ontology for every entity of a test ontology holding every kind of OWL 2 axiom, and for 598 of 598
   Uberon entities (300 random classes, its 292 object and data properties, and six heavily used entities) and 305 of
   305 NCBITaxon ones.
3. Per page (P-15, Fuseki and the app's JVM on a laptop, warm), fetching, then parsing and rendering:

   | | Fetch, p50 / p95 | Parse and render, p50 / p95 | Slowest |
   | --- | --- | --- | --- |
   | Uberon (454 entities) | 3.1 / 4.0 ms | 1.0 / 1.7 ms | 91–117 ms: GO_0065007, in 2.6 K class expressions |
   | NCBITaxon (333 entities) | 3.2 / 4.0 ms | 1.1 / 1.5 ms | 44–57 ms: NCBITaxon_500585, 47.8 K subclasses |

   Against the N-3 target of 300 ms. A sweep of every Uberon and HPO (2026-09-01) entity, and 4.3 K NCBITaxon ones,
   found one page over the target: HPO's PATO_0000460 ("abnormal"), in 6.3 K class expressions, takes 611 ms, almost
   all of it fetching. The next slowest are those in the table. The largest page had 169 IRIs and 93 axioms
   (Uberon's NCBITaxon_9606), far under the caps below. Walking back from the entity costs in proportion to the class
   expressions it's in and its subclasses, so heavily used classes take tens of milliseconds, or more. The walk never
   steps back over `owl:onProperty`, since general class axioms that mention a property are its usage (P-27), not its
   own axioms. For heavily used classes, the roots that reach each IRI can be listed at load time instead
   ([P-15 findings](../research/P-15/README.md)).

   P-15b's tree (below) costs 1.7–1.8 / 2.5–3.1 ms to parse and convert at p50 / p95 on the same stores, about 0.3–0.7
   ms more than P-15's renderer; the largest page (93 axioms) 21 ms. In that session NCBITaxon_500585 fetched in
   264–318 ms, on `main` too, not 44–57: a fetch to look at again with the lookup of blank-node roots
   ([P-15b findings](../research/P-15b/README.md)).

**Axioms as a typed tree** (P-15b): an axiom is a tree of frozen Pydantic models (`browl.owl`), not text.

- **Node types** follow the OWL 2 structural specification's names (`SubClassOf`, `ObjectSomeValuesFrom`, …), one
  class for each kind of axiom, class expression and data range, plus leaves: `Entity` (kind and IRI), `Literal`
  (lexical form, datatype, language tag), `AnonymousIndividual`, and `IRIReference` (an annotation property's domain
  or range). OWLAPI's `SubPropertyChainOf` is a kind of its own, as P-16 shows chains apart. An axiom of any other
  kind, such as a SWRL rule, is an `OtherAxiom` holding its functional syntax as plain text, without links; its
  annotations, if a page shows them, are nodes, as any axiom's are _(P-27b)_. The Overview doesn't fetch rules.
- **Named roles:** axioms' fields say what each operand is (`ClassAssertion.individual`, `ClassAssertion.class_`,
  a property assertion's `subject`, `property` and `object`), so no operand order needs documenting.
- **JSON:** each node has a `type` field (`NodeType`) that discriminates the unions of nodes (`ClassExpression`,
  `DataRange`, `AnyAxiom`, …), so nodes round-trip through JSON (U-42). An axiom's JSON also holds its Manchester text,
  `manchester`. A field holding axioms is typed `AnyAxiom`, not `Axiom`: Pydantic serializes by the declared type, so
  `Axiom` would drop the subclass's fields.
- **A class hierarchy, with rendering high in it:** a concrete class declares its fields and its keyword or Manchester
  layout. `Node` walks the fields (the IRIs an axiom mentions, `Node.iris`), adds parentheses, and renders tokens from
  the layout. Intermediate bases capture the shared shapes: intersections and unions, complements, enumerations,
  restrictions, cardinalities, n-ary axioms (a pair `a DisjointWith b`, else a list `DisjointClasses: a, b, c`),
  sub-property axioms, domains and ranges, property characteristics, and property assertions.
- **Building the tree:** `browl.axioms` converts the OWLAPI's objects in a render worker, choosing a Python function
  by each object's Java class, cached per class. Sets are sorted in Java, as the OWLAPI's renderer sorts them. The
  OWLAPI labels anonymous individuals afresh on every parse (`_:genid…`), so a page's are labelled again, `_:b1`,
  `_:b2`, …, in order of appearance once its axioms are sorted without labels, and its text and order stay the same
  from one view to the next (but for axioms that differ only in their labels, whose order can still swap). A Java
  visitor through `jpype.JProxy` was rejected: a proxy's overloads of `visit` all reach one Python method, which would
  still dispatch on the class, and each call back from Java costs more.

**Rendering:** a node renders as a stream of typed tokens (`browl.owl.Token`): keyword, constructor, IRI, literal,
blank node, punctuation, other text (a cardinality, a facet such as `>=`), or an `OtherAxiom`'s functional syntax
(isolated like a literal in HTML, as it holds the ontology's text), each knowing whether a space comes before it.

1. An axiom's Manchester text (`Axiom.manchester`) is its tokens (`Node.manchester_tokens`) joined: one line, every
   entity as its full IRI, `<…>`. It matches the OWLAPI's Manchester renderer, the one Protégé uses, for every logical
   axiom of Uberon and NCBITaxon and of a test ontology holding every kind of OWL 2 axiom and expression
   (`tests/test_axioms.py`), with these differences by design:
   - spacing: single spaces, and none before a comma or closing parenthesis (the OWLAPI writes `{a , b}`);
   - a `HasKey` axiom's properties separated by commas (`<Person> HasKey <hasSSN>, <ssn>`), where OWLAPI 4 writes
     nothing between the object and the data properties;
   - a `DatatypeDefinition` written `<Adulthood> EquivalentTo <xsd:integer>[>= 18]`, which OWLAPI 4 renders as
     nothing;
   - a literal whose lexical form isn't valid for its datatype is quoted, with its datatype, though the OWLAPI writes
     those of `xsd:integer`, `xsd:decimal`, `xsd:float` and `xsd:boolean` unquoted whatever their text;
   - an `OtherAxiom` in functional syntax.

   Parentheses follow the OWLAPI's: a class expression nested in another gets them unless it's a class (`<A> and
   (<p> some <B>)`, `not (<A>)`), and a data range in a complement unless it's a datatype; an axiom's operands never
   do, so `<A> or <B> SubClassOf <C>` reads as the axiom keywords binding loosest.
2. The template (`templates/axioms.html`) renders the same tokens as HTML, so spacing and parentheses are decided in
   one place, and links, literals and keywords come from the tree: no regex parses ontology text. An IRI token
   with a page becomes its link (`entity_link`, 2.9), labeled with its display name
   ([2.7](#27-display-names)); any other is text, in `<code dir="ltr">`: one in a standard vocabulary (`xsd:`,
   `rdf:`, `rdfs:`, `owl:`), such as a built-in datatype, by its prefixed name (`xsd:integer`), the rest in full. A
   literal is one token, isolated in `<bdi>`; a typed one's datatype is a separate IRI token, so a custom datatype
   links to its page. Axiom keywords are wrapped in `<span class="keyword">`, and constructors in
   `<span class="constructor">`, each styled apart (Keyword styles, below); a test checks each against the OWLAPI's
   own list (`ManchesterOWLSyntax`). An axiom with more than one set of parentheses is broken across lines (Axiom
   layout, below). Autoescaping does all the escaping: nothing is marked safe. Literals can be huge, as labels can
   (2.9), so a literal, or other text, is cut to 1,000 characters (`MAX_LITERAL_CHARS`), and an IRI shown as text to
   200 (`MAX_IRI_CHARS`), with the rest elided.
3. The models hold no HTML.

**Axiom layout** _(P-37; U-32)_: an axiom is one line if it holds at most one set of parentheses; else it's broken
across lines by its structure (`browl.owl.manchester_lines`), so its nesting shows in its indentation. "An axiom"
here is what a line shows: on the Overview, the operands after a section's label (`super` under SubClass Of); on the
Usage tab, the rest of the axiom in its column, or the whole axiom where a line spans both.

- **Counting:** only round parentheses count, and not those around a single token, which the OWLAPI writes in
  `not (A)` and `inverse (p)`. Braces (`{a, b}`) and brackets (`xsd:integer[>= 0]`) don't count, and never break.
  `A and (p some B)` is one line; `A and (p some (B or C))` and `(p some B) or (q some C)` hold two sets, so break.
- **Where it breaks:** the rules apply at each level of parentheses, the first that applies winning:
  1. **Axiom keywords** (`SubClassOf`, `EquivalentTo`, `DisjointClasses:`, …): an operand that needs breaking goes
     on lines one step in, after its keyword. The keyword ends the line before, if the operand before it is on one
     line; else the keyword is a line of its own. An operand on one line stays on its keyword's line.
  2. **Commas:** a list breaks after each comma, each item starting a line.
  3. **`and`, `or`, a chain's `o`:** break before each, the operator leading its line. The operands are at the same
     depth.
  4. **Anything else**, such as a restriction (`p some (…)`) or a complement: stays on one line, but for
     parentheses that need breaking.
- **Parentheses that need breaking**, because they hold more than one set: the `(` ends the line it opens on, after
  its operator, keyword or `p some`. The contents go on lines one step in, and the `)` ends the last line, after any
  other closing parentheses. A group that's first in a run of operands has its `(` on a line of its own.
- **Indentation:** a step (`--sp-3`, 0.75rem) per depth, small to keep the panels dense, and at most half the
  axiom's width, so deep nesting can't push a line out of its column. Steps only: no alignment to a character, as
  names are in a proportional font. A line too long for its column wraps, with a hanging indent, so its rest
  isn't taken for the axiom's next line.
- **Markup:** a broken axiom is a `<span class="axiom-lines">`, a block, with each line a block of its own,
  `<span class="axiom-line" style="--depth: n">`. An axiom's annotations, and the "(implied)" marker, follow its
  last line, on it. Copied text has line breaks where the lines break; Manchester syntax treats them as spaces.
- **Data:** a `Line` holds its depth and tokens. The lines come from the tokens, so the JSON API, which serves an
  axiom's tree and its `manchester` text, doesn't return them.
- **Precedent:** the OWLAPI's Manchester writer, which Protégé uses, also puts `and` first and a restriction's filler
  on the next line, one step in. browl differs: it breaks by counting parentheses, where the OWLAPI breaks every
  intersection and never a union; it breaks at `or` too; and it ends the line with the `(`, where the OWLAPI starts
  the next with it and aligns what follows to the character, in a monospace font.

Examples, each as it's shown, names for IRIs:

```text
consumption behavior
and (
  (has participant some food)
  or (has participant some quality of a liquid))

has part some (
  quality
  and (characteristic of part of some biliary system)
  and (has modifier some abnormal))

Drinking EquivalentTo
  consumption behavior
  and (
    (has participant some food)
    or (has participant some quality of a liquid))

A
and (
  p some (
    B and (q some C)))
SubClassOf D

DisjointClasses:
  A,
  B and (p some C),
  C or (p some A)
```

The first two are an Overview line under Equivalent To or SubClass Of; the last three are whole axioms, as a general
class axiom, or a line spanning both of the Usage tab's columns, is.

**Keyword styles** _(P-37; 2.9)_: an axiom's keywords (`SubClassOf`, `EquivalentTo`, `Type`, `Functional`, …;
`AxiomTokenKind.KEYWORD`) and an expression's constructors (`some`, `only`, `value`, `min`, `max`, `exactly`, `Self`,
`and`, `or`, `not`, `inverse`, a chain's `o`; `AxiomTokenKind.CONSTRUCTOR`) are each semibold, in a color of its own:
`--axiom-keyword` (brown) and `--constructor` (purple). So they stand apart from entity names, which are links in
`--accent` (blue), and from each other. Each color is AA on the page and the cards, in both themes (6.3:1 or more). The
Overview's section labels ("SubClass Of") stay muted plain text, as every panel's labels are (P-16a).

**Why not the OWLAPI's renderer** (P-15, reversed by P-15b): P-15 rendered each axiom with the OWLAPI's Manchester
renderer and parsed the text back for IRIs, literals and keywords. PR #95's review traced problems to that
re-parsing: ill-typed literals printed bare, which could forge links; quadratic regexes; `HasKey` properties run
together; and an operand order to document for each kind of axiom. Each was fixed or worked around, but the approach
stayed fragile. Carrying the OWLAPI's Java objects past the render function wasn't an option: they're tied to the
JVM's thread and the page's ontology manager, and can't go into JSON (U-42), the page cache (2.10), or another
process (P-35). A Java subclass of the renderer that recorded spans was rejected too: it needs compiled Java, couples
browl to OWLAPI 4's internals, and gives no control over the renderer's quirks. The OWLAPI still parses the fetched
triples, and is the reference the tests compare text with.

**Too many axioms** (from P-15's review): as a page's work is repeated on every page cache miss (2.10), an entity whose
fragment mentions more than 5,000 IRIs (`MAX_FRAGMENT_IRIS`), such as a member of a huge `AllDisjointClasses` axiom, or
that has more than 1,000 axioms (`MAX_AXIOMS`), gets a note that it has too many axioms to show, not its axioms. The
first is checked before the types query, the second before rendering, so neither the fetch nor the renderer does that
work. Both are far above what the entities P-15 measured need.

**Too deep** (from P-15b's review): converting, rendering and JSON all recurse through an axiom's nodes, and
pydantic-core's JSON parser stops at about 200 levels (two per node in a list). An axiom whose nodes nest more than
50 deep (`MAX_DEPTH`, the axiom being depth 1) fails conversion with a `FragmentError`, so only the panel fails, as
below, and every tree browl makes round-trips through JSON. Ontologies seldom nest more than a few levels.
Annotations nested past `MAX_ANNOTATION_DEPTH` are left out instead, so the axiom still shows (Axiom annotations).

**When the axioms can't be read** (from P-4's review): a fragment the OWLAPI can't parse, or any other Java exception
while reading or rendering it (both `FragmentError`), or a query that fails, fails only the axioms panel. The full
error is logged, with the OWLAPI's parser log and stack trace, and the panel says only that the axioms can't be shown.
An axiom holding a value its node refuses (an IRI the OWLAPI accepts but browl doesn't, such as a relative one) is
logged and shown in functional syntax as an `OtherAxiom`, without links, so the entity's other axioms still show.
A stored IRI with an escaped illegal character, which Jena accepts and writes back escaped, fails the fetch already:
browl's Fuseki client checks in full an IRI written with an escape, and others only for their characters and scheme
(2.4, "IRIs").

**Base directions** (RDF 1.2's `"…"@ar--rtl`): Fuseki stores and returns them, and browl's Fuseki client reads them as
`rdf:dirLangString` literals. The OWLAPI 4.5 predates RDF 1.2: its N-Triples parser accepts them but reads `ar--rtl`
as the whole language tag, so the Manchester rendering shows such a literal as written (P-4).

**An entity's RDF** _(P-65; U-23; `browl.entity_rdf`)_: the triples the page's axioms and annotations come from,
fetched as the Overview's fragment is (`browl.axioms.fetch_fragment`): the entity's own triples with their blank-node
closure, the axioms that list or mention it, symmetric axioms stated on other entities, their axiom annotations
(pruned as the page's are, Axiom annotations), the types of the IRIs they mention, and the declarations the page adds
for undeclared logical properties (`browl.overview.declared`). So what's shown and what's downloaded keep in step, and
the result parses as OWL, to the axioms the page shows. They're served at the entity's URL by content negotiation
(2.3), and at `rdf?iri=…&format=…` (2.13), the header's links, which name hash IRIs too, with
`Content-Disposition: attachment`, so every format downloads in every browser, named from the IRI's fragment, else
its last path segment (letters, digits, `.`, `_` and `-`, else `entity`), and the format's suffix. Each page names
them in `<link rel="alternate">` elements and `Link` headers; the home page names the whole ontology's downloads
instead.

- **Written by Fuseki:** `browl.rdf_formats.FORMAT_SPECS` is the one table of each format's media type (`text/turtle`,
  `application/rdf+xml`, `application/n-triples`, `application/ld+json`), suffix and `riot` name, which negotiation, the
  links and the downloads share. Fuseki writes the format, with the dataset's prefixes (the upload's), from
  `CONSTRUCT { <the fragment's N-Triples> } WHERE {}` on the generation's dataset (`FusekiClient.construct_as`), sent
  as the request's raw body (`application/sparql-query`, SPARQL 1.1 Protocol §2.1.3), as every CONSTRUCT is, not a
  form: checked N-Triples are valid template syntax, blank nodes included, so nothing is parsed or edited, and RDF 1.2
  literals such as `"…"@ar--rtl` come through, which rdflib 7.6 can't read. The fragment comes from several queries, so
  it can't be one CONSTRUCT of the data; the empty `WHERE` needs no default graphs. A few milliseconds for a typical
  entity.
- **A cap of its own,** for Fuseki's heap: the render worker's caps (`RENDER_MAX_BYTES`, `MAX_FRAGMENT_IRIS`,
  `MAX_FRAGMENT_ANNOTATIONS`) bound the OWLAPI's work, so they don't apply; the fragment is fetched whole, annotations
  included, or not at all, up to `RDF_MAX_BYTES` (8 MB) of N-Triples. Fuseki builds JSON-LD and RDF/XML in its heap.
  Measured on Fuseki 6.4 with a synthetic 8 MB fragment (about 79,000 triples): JSON-LD, the most, needs a heap of about
  192 MB, takes about 3 s, and leaves up to 250 MB in use (about 32 times the cap); RDF/XML needs 128 MB. With the
  default 1 GB `FUSEKI_HEAP`, eight concurrent 8 MB JSON-LD requests killed Fuseki. So one request at a time in a
  process fetches and serializes (`app.state.rdf_serializations`, taken before the fragment is fetched), reading the
  result whole before it's sent, so a slow client holds neither; another waits up to 5 s
  (`SERIALIZATION_WAIT_S`), then gets 503 with `Retry-After`, so a burst can't queue unbounded work. Raising the cap
  needs a larger `FUSEKI_HEAP`. The query is sent raw because, as a form, Fuseki refuses one over 25 MiB
  (`jettyMaxFormContentSize`), and percent-encoding makes N-Triples 1.33 to 3 times as large; a 38 MB raw query was
  accepted. Past the cap, 500 with `{"detail": …}` naming `RDF_MAX_BYTES` but not its value, and a `Link` header
  (`rel="alternate"`) to the whole ontology's download in the format, which holds the entity's triples; not 413, which
  is about the request, nor 206, which needs a range asked for. A query that fails is 500 too.
- **States:** "loading" or "not available" (503) with no ontology to serve, as pages; a 404, with `{"detail": …}` at
  `rdf?iri=…`, for an IRI that's no entity's; for the ontology's IRI, the redirect of 2.3, unless the IRI is punned. A
  weak `ETag`, `W/"<generation>-<format>"`, with `+gzip` sent gzipped, lets a client revalidate (304 before anything is
  fetched), with `Cache-Control: no-cache`.
- **Gzipped** for a client that accepts gzip (`Accept-Encoding`), at the entity's URL and its link, with
  `Content-Encoding: gzip` and `Vary: Accept-Encoding`, as the downloads are: compressed in memory (`gzip_bytes`, in
  a thread; tens of milliseconds at the cap). Whatever its size, with no threshold, so a client that asks for gzip
  always gets it, and a file saved as `.gz` always is one.
- **The API's docs** list no media types for the 200 of `rdf?iri=…` or the downloads, which Swagger UI would offer
  as a choice of `Accept` that the routes ignore; each format's media type is in the `format` parameter's
  description. A browser always asks for gzip, so a download tried from the docs is gzipped on the wire, and the
  browser decompresses it. Responses have `Content-Security-Policy: default-src 'none'; sandbox`, as downloads do (2.13).

**The home page** _(P-17, `browl.home`)_: the page at the ontology IRI's URL (U-2), without tabs. Under its title:

- **A warning, in red and boxed, if any import couldn't be loaded:** how many of how many, that the site leaves out what
  they declare though the ontology still lists them, and each one's IRI, what imports it if it's indirect, and why
  (the first line of the job state's `ImportResult.reason`, P-8, cut short; the rest, such as a parser's output, is
  for the status page). It comes first, so it's seen before anything it affects.
- **An Ontology panel:** the ontology IRI; the version IRI, else `owl:versionInfo`; the reasoner applied ("None" if
  none); the load time; the entities of each type, each linked to its tree page, from `type_count`
  ([2.5](#25-derived-data-pre-caching)), which counts used built-in annotation properties but not undeclared others
  (U-55); the ontology's own axioms, in all and as logical axioms, declarations, annotation axioms and any datatype
  definitions, from `axiom_count` (below); and the triples loaded, the ontology's own (the default graph) and its loaded
  imports' together, from the job state; and the versions of the ontology to download (U-37, [2.4](#24-load-pipeline)'s
  Downloads): the one served first, linking to the `served` route, whose URL stays the same from load to load, then the
  others the load kept, each with its file name, syntax, what it is ("reasoned with HermiT", "as uploaded", "as
  uploaded, converted from OWL Functional Syntax"), size and SHA-256, folded. A gzipped upload links to its gzipped
  form, the file as uploaded; the others to their plain form, which a browser gets gzipped and undoes. A note after them
  says the imports aren't included, when there are any. _(P-61)_ An IRI is a link only if it's `http` or `https` and
  short enough to show whole, as an annotation's IRI or `xsd:anyURI` value is (`links.html`'s `web_iri`): the upload's
  IRIs are unchecked, and autoescaping doesn't stop a `javascript:` IRI in an `href`.
- **The Annotations panel**, as an entity's (above): the ontology IRI's annotation triples, by the same query, so
  `owl:imports` and `owl:versionIRI`, which aren't annotations, aren't in it. Its failure fails only the panel. A
  property's many values are folded, as on an entity page (U-58). Its properties come in the entity page's order but
  for the well-known ones, which follow the name properties, in this order (`browl.home.WELL_KNOWN_FIRST`): title
  (`dcterms:`, `dc:`), description (`dcterms:`, `dc:`), `rdfs:comment`, `owl:versionInfo`, license (`dcterms:license`,
  `dc:rights`, `dcterms:rights`), `foaf:homepage`, creator and contributor (`dcterms:`, `dc:`). What the ontology is,
  its terms of use and who made it are then on the first screen, ahead of, say, Uberon's OBO settings
  (`oboInOwl:treat-xrefs-as-*`), which the alphabetical order put first.
- **A Prefixes panel:** the `prefix` table, which the site's CURIEs use (built in, the ontology file's own, then
  `EXTRA_PREFIXES`; [2.7](#27-display-names)), by name, case-insensitively, the namespaces as text. At most 1,000
  (`MAX_PREFIXES`), then how many more, as a file may declare many; an index in that order (`prefix_name`) lets a
  view read just those. Many are folded (U-58, §2.8's Many values: "230 more prefixes"), in a second list inside a
  `<details>`, before the note on those past `MAX_PREFIXES`; both lists' label columns have one width, so their
  namespaces line up. _(P-57)_
- **An Imports panel:** every import, direct and indirect, with what imports it, and its triple count, or "not loaded"
  in red. Many loaded ones are folded, as the prefixes are; the dropped ones are shown above the fold, never folded
  (`Home.folded_imports`). _(P-57)_

**The axiom count** _(P-17, `browl.precache.axiom_counts`)_: the triples give a sense of size, but of the RDF, not of
the OWL, so the page counts axioms too. They're counted from the ontology's own triples by OWL 2's mapping to RDF, not
by the OWLAPI: the count is of what the ontology says, defined by the spec rather than by one parser, and no step loads
the whole ontology into the OWLAPI for it (only a reasoning run does). Each triple is one axiom or none, by its
predicate and, for `rdf:type`, its class: a declaration, a characteristic, a class assertion, a logical predicate
(`rdfs:subClassOf`, `owl:equivalentClass`, …), an annotation assertion, told from a property assertion as the
annotations panel tells them, or a property assertion. Not axioms: the vocabulary's other triples (lists,
restrictions' parts, `rdfs:Class` typing), and every triple of the ontology's header, a SWRL variable, a reified axiom
or annotation, and a node that is an axiom of its own (`owl:AllDisjointClasses`, a negative property assertion, a
SWRL rule), which counts once instead; nor a class expression's `rdf:type`, nor an inverse property expression. A
symmetric axiom stated both ways (`A owl:equivalentClass B` and `B owl:equivalentClass A`) counts once, as the OWLAPI
counts it. A sub-property, domain or range axiom is an annotation axiom when its subject is an annotation property
and nothing else, and a datatype's `owl:equivalentClass` a datatype definition (each way, as the OWLAPI counts it),
neither logical. A property's kind is the one the entities hook stored in `entity` (Annotation properties' pages,
above): a triple whose predicate has an annotation-property row is an annotation assertion, any other a property
assertion; so an undeclared property's kind follows the OWLAPI's reading of its evidence, and two undeclared
properties linked only to each other give a logical axiom. The counts match the OWLAPI's, kind by kind, on
`tests/data/axioms.ofn`, which has every kind of OWL 2 axiom, and on anonymous individuals' assertions. Where they'd
differ is where the OWLAPI's parser guesses or recovers: a malformed construct, or a property it puns; a kind that
would come out negative is logged and shown as none. Four aggregate queries on the default graph, and the properties'
kinds from `entity`, so the hook runs after the entities hook; none tests every subject for `isIRI` or `isBlank`, which
decodes it: 30 s more on NCBITaxon's 24 M triples. They take 15 s on NCBITaxon (11.5 s
counting every triple by predicate), under 2 s on Uberon and 1 s on RadLex. The imports' axioms aren't counted. The
count is of the ontology as served: after a reasoning run, the inferred axioms it materialized are counted, and
the superclass shortcuts it removed aren't.

**Layout** _(P-57)_: in windows at least 64rem wide, the panels go in two columns: Annotations on the right, alone,
and Ontology, Prefixes and Imports stacked on the left. The left column's panels have a fixed set of rows or a folded
list (`LIST_FOLD`), so its height has a cap; the annotations have none. Each panel is as tall as its own content, so a
long list of annotations doesn't space out the panels beside it, and a short panel isn't a tall empty card. With the
long lists folded (U-58), an ontology such as Uberon has all four panels' first rows on its first screen in a laptop's
window. Narrower windows stack the panels: Ontology first, since it always has something to show, then Annotations,
Prefixes and Imports. As each panel is then at most about half the window, its values wrap at its edge rather than at
the measure.

The triple counts and imports come from the served load's record, not the latest job's (2.4), so they're the served
ontology's while another loads. The page's data is a `Home`, built apart from its HTML for the JSON API (P-33).

### 2.9 Page layout

Every page has the same frame (U-27, U-28, U-29):

```text
┌──────────────────────────────────────────────────────────────────────┐
│ <ontology name> [ Search… ]  Classes  Object props       ◐☼☾ Sign in │  navigation bar
│                  Data props  Annotation props      hosted with browl │
├──────────────────────────────────────────────────────────────────────┤
│  CLASS  Heart                                                        │  page header
│         UBERON:0000948 ⧉  ▸ IRI                 ◯ Scroll as one page │
│  Overview   Usage (128)                                              │  page tabs
│  ═════════────────────────────────────────────────────────────────── │
│  ┌ Annotations ───────────────┐  ┌ Logical axioms ────────────────┐  │  tab panel: the rest
│  │ …                         ▲│  │ …                             ▲│  │  of the window, each
│  │                           ▼│  │                               ▼│  │  panel scrolling
│  └────────────────────────────┘  └────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────────┘
```

**Navigation bar** (U-27): full width, on every page, stays at the top when scrolling.

- Contents: the ontology name (a link to the home page), the autocomplete search box, and links to the four tree pages.
  An ontology with neither title nor IRI has no name in the bar.
- _(P-48; U-18)_ After the tree links, Individuals: `individuals` (2.13), a flat list of every named
  individual (they have no hierarchy), with lines, order and paging as on a class's Individuals tab
  ([2.8](#28-entity-pages)), from `member`'s stand-in rows. Like a tree page, it's linked whether or not the ontology
  has any, and with none shows "None."; the JSON API, an empty list. Its pager's links are `rel="nofollow"`, as the
  tree pages' are. Its heading shows the count, "Individuals (37)", when they fit on one page; past that, the heading
  row holds "Showing 51–100 of 700" and the pager instead, as the search page's Results heading does, so they take no
  line of their own. The row changes with the page and stays in view as the lines scroll, as the search page's
  Results heading does. A view grouped by direct type is Later (U-51).
  - _Sketch for U-51:_ the list could be sorted by type (`individuals?by=type`) instead of by name, an individual
    listed once per direct type and the untyped ones last, under "No named type". The type goes in a column of its
    own, beside the individual's line, shown on a group's first line and on each page's first line, so a type with
    one member takes no more room than in the flat list, where a heading over each group could double it. The order is
    each class's `member` rows in turn, classes by name, so it needs no copy of them: a table of the
    classes with members, in that order, each with its count and its first position in the list (the counts before
    it summed), finds a page's classes by a range read, then their `member` rows by range reads. Its type column also
    shows which classes have direct members. The table, and a stand-in for the untyped individuals, change only the
    schema's and the hook's build keys, so the derived database is rebuilt once, with no migration.
- The full search page with type and property filters (U-10) is reached from the search box, by "All results…" or
  Enter (below, Search).
- After a line, the bar has browl's own links (`browl.pages.frame_context`): "API" for everyone, to the API access page
  (2.11), so it's easy to find, and "Admin" for a signed-in admin, to the upload page. Each is marked as the current
  page on its pages, as the tree links are on theirs: "Admin" on every admin page, "API" on the API section's pages
  (2.11, Sections) and the MCP tools page. For a user who isn't an admin, "API" is also marked at `admin/tokens`, which
  shows them the API section's tokens page. The role is `request.state.role`, which `browl.auth.RoleMark` sets (2.11).
  At the bar's end is a small "Sign in" link; once signed in, "Sign out" is in its place. With `AUTH_DISABLED`, everyone
  is an admin, and the bar has neither. _(P-75)_
  Pages have no footer: an entity page, filling the window, has no room for one.
- _(#274)_ Before the sign-in or sign-out link, a small **theme switch**: automatic (the browser's setting), light or
  dark, a segmented control (`.segmented`, unrelated to the switches below): three icons in a pill (a half-filled
  circle, a sun, a moon), the chosen one raised on the card's surface. A fieldset of three radios, named by a hidden
  legend, "Theme", each by hidden text ("Light theme") and a tooltip, so the arrow keys move between them.
  `static/theme.js` keeps the choice in `localStorage` (`browl.theme`; automatic removes it), and sets `data-theme` on
  `<html>`, which sets `color-scheme` (Visual design, below). It's loaded in `<head>` and not deferred, so a remembered
  theme is applied before the page is first drawn; it follows another tab's change, and re-applies the theme on a page
  restored from the back-forward cache. Without JS the switch is hidden, as it would do nothing, and the theme follows
  the browser. In forced-colors mode the chosen icon takes the system's selection colors, as the raised look is lost.
  Chosen over a single button cycling through the three, which hides the choice until pressed.
- **Times** are served in UTC, to the minute, or for the load job to the second, and say so; `static/times.js` changes
  them to the browser's time zone, named after each ("2026-12-21 22:13 PST"), with the UTC on hover. The HTML stays the
  same for everyone, as the page cache needs. Every page's times come from one macro (`templates/times.html`). _(P-72)_
- Under the sign-in or sign-out link, browl credits itself: "hosted with" and the wordmark, linking to the project's
  repository (`PROJECT_URL`) until browl has a documentation site. It is smaller and muted, so the ontology's name
  leads the bar. The wordmark comes in two variants, `static/browl-wordmark-light.svg` and `-dark.svg`, each with its
  colors fixed, and the stylesheet shows the one for the page's theme (light in print): in an `<img>`, WebKit draws an
  SVG for the browser's setting, not the page's `color-scheme`, so `static/browl-wordmark.svg`, which follows
  `prefers-color-scheme` for the README, ignored the theme switch there. Chosen over the SVG inlined in every page. A
  test keeps the variants in step with it. The logo (`static/browl-logo.svg`) is every page's favicon.
- On narrow screens (under 48rem), the tree links and browl's own collapse into a menu: a `<details>` element, so it
  opens without JS. On wider ones they share the first row if there's room; if not, as with a long name or an admin's
  extra link, they move to a second row, rather than shrink the search box under 10rem or push the bar's end down. Under
  72rem they'd seldom fit, so they always have the second row, in a grid whose links run under the bar's end, and the
  name is cut to leave the rest its room. The two rows are as tall at any width. One layout from 48rem up would be
  simpler, but the bar's end would leave an admin's links too little width in windows under about 52rem, and they'd take
  a third row.
- **Look**: a quiet bar on its own tint (`--bar-bg`), chosen over the page's background, white and cooler neutrals.
  The tree links, API and Admin are in the text's color (`--fg`), not underlined, and turn the accent color, underlined,
  on hover and focus, in the bar and in the narrow screens' menu panel alike. "Advanced search" sits beside the box as
  words, small (`--text-sm`) and muted (4.8:1 on the bar, dark 5.2:1): an unlabeled filter icon in the box was less
  discoverable for domain experts. The search box has a magnifier at its start and, at its end, a hint of its `/`
  shortcut (below, Search); both are decorative (`aria-hidden`), muted on the box's surface. The hint hides once the
  box has the focus or text, on touch screens (`hover: none`), which have no `/` key at hand, in print, and with
  the shortcut turned off (below, Search); the box's text then has its room too.
- On a tree page, that tree's link is marked (`aria-current="page"`, bold, with an underline in the accent color),
  and the narrow screens' menu button names it ("Browse: Classes"), so the page is clear when scrolled.
- The ontology name is its title, else its IRI, capped in length, with a tooltip for where it's cut to fit; it's read
  once per generation (`PageFrame`). The bar
  has no in-page (`#…`) links, such as a skip link, since on a path hash entities share the hash-IRI script would look
  up their fragments as entities.

**Security headers** (from P-13's and P-14a's reviews): browl's pages get a `Content-Security-Policy`
(`browl.pages.CONTENT_SECURITY_POLICY`) that allows scripts, and everything else but inline styles, only from browl
itself, and no framing. The hash-IRI script moves a fetched page's `<main>` into the live page, where inline event
handlers would run, so the policy backs up autoescaping there; the script also moves only `text/html` responses. Inline
styles are allowed because htmx adds a `<style>` element; a broken axiom's lines rely on it too, for their `--depth`
(Axiom layout), as do the pager's page box, for its `--digits` (Pager), an annotations panel's property name, for the
`--rows` it spans when it wraps (`.frame dt` in `browl.css`), a tree's rows, for the `--tree-depth` they stick by
(Sticky rows), its list and its nodes' counts, for the `--most` and `--count` that size the bars (Bars), and the
hierarchy column's sections, for the `--entity-depth` their boxes are sized by, so tightening `style-src` would need
another way to set them. Swagger UI (`admin/docs`), which has an inline script, is exempt; every response, it included,
gets `X-Frame-Options: DENY` and `X-Content-Type-Options: nosniff`.

**Static files** (#192): pages link each static file by a URL versioned by its content,
`static/browl.css?v=<version>`, through one template helper (`browl.static.static_url`); the version is the start of
the file's SHA-256, so a deploy's changed file gets a new URL with no build step. Every file is hashed when the app
starts, and again only if its size or modification time changes, as in development. A request with the file's current
version gets `Cache-Control: public, max-age=31536000, immutable`, so the browser never asks again; one without, or
with another version, as from a page rendered before the deploy, gets the current file with `no-cache`, revalidated by
its `ETag`, which is its version. Marking that one immutable would keep the new content under a URL naming other
content, and a rollback would link that URL again. A CDN or proxy in front must key `static/` on the full query
string. The page cache (2.10) is in memory, so a deploy's restart empties it, and no cached page links an old version.

**Page tabs** (U-28): inside the content area, below the page header.

- Styled as underlined text tabs, not as a second bar, so they don't look like part of the navigation. The navigation
  bar has its own tinted background; the tabs sit on the page background.
- Each tab has its own URL (`?tab=usage`); the first tab's is the page's own, without `tab`. Without JS the tabs are
  ordinary links and the server renders the chosen tab. With htmx, only the tab panel is fetched and swapped, and the
  URL updated. Only the visible tab's content is fetched. _(P-14b)_
- A tab fetches its panel from its own URL plus `panel=1`, which serves the panel's content alone, marked `noindex`.
  A parameter rather than the `HX-Request` header, so each response has its own URL: caches need no `Vary`, and
  other htmx requests, such as boosted links, can't get a panel by accident. _(P-14b)_
- The URL is replaced, not pushed: switching tabs isn't a navigation, and htmx's own history restore would fight the
  hash-IRI script over `<main>`. Without JS, each tab is a link, so it does add a history entry. _(P-14b)_
- The Usage tab's pages (2.8) are pushed, each entry's state recording the panel it shows (`browlPanel`; htmx's
  history uses only `htmx`); a tab chosen records its own panel, if it's paged, or drops the record. Back or Forward
  fetches the recorded panel while the paging is shown; otherwise the page shows another tab than the entry's URL
  names, and is reloaded. Pushed entries outlive a reload, so this holds after one too. A fragment change is the
  hash-IRI script's, and a popstate that keeps the URL (a click on a link to it) changes nothing. An entry's record
  is set only if it has none, as the panel shown may be another entry's, still loading. Tab and page requests share
  one queue, on the panel, so the latest wins; a click on the selected tab cancels another tab's pending request,
  but not a Usage page's, which is the selected tab's too.
- They follow the WAI-ARIA tabs pattern, with manual activation, since opening a tab fetches its panel: the arrow
  keys, Home and End move focus between tabs, and Enter or Space opens one. Only the selected tab is in the Tab
  sequence. A click with a modifier key is left to the browser, and a panel that can't be fetched loads the tab's
  page instead. _(P-14b)_
- A `tab` the page lacks, a repeated `tab` or `panel`, or a `panel` other than `1` is a 404, as is `panel=1` on a page
  without tabs. But a page without tabs (the home and choose pages) ignores `tab`, and so does a hash entity's page,
  or a page with the hash-IRI script, showing its first tab: there the query may belong to another fragment's
  entity, with other tabs. _(P-14b)_
- For hash IRIs, the query string comes before the fragment (`/example.org/onto?tab=usage#Foo`). The hash-IRI script
  keeps it when loading the entity, and a hash entity's tabs fetch their panels from the hash route
  (`hash?path=…&fragment=…&tab=…&panel=1`). The script doesn't pass `panel` on. When the fragment is cleared, it
  shows the page served for the path again, or reloads it if a tab was chosen since, so the page matches its URL.
  _(P-14b)_
- The page cache key includes the tab shown and whether the response is a panel alone (2.10).

**Window-filling frame** (U-30, U-44): an entity page fills the window, and the page itself doesn't scroll. The
navigation bar, the page header (2.8) and the tabs keep their heights, and the tab panel takes the rest of the window
(`100dvh`, a grid, `min-height: 0`); what doesn't fit scrolls within it. So every tab, the Usage tab and P-48's
Individuals tab included, fills the same area. Plain CSS, keyed on the page's content (`:has(.entity-page)`), so a
page the hash-IRI script moves into `<main>` gets it too. It's wrapped in `@supports`, so a browser without `:has` or
CSS nesting gets the one-page view, without the toggle. _(P-16d)_

- **Wide** (64rem and up): the Overview's panels side by side, Annotations on the left and Logical axioms on the
  right, each the tab panel's full height.
- **Medium** (40rem to 64rem): one above the other, at a fixed split, 40% Annotations and 60% Logical axioms, each at
  least 10rem high.
- **One-page view** (U-44): a window narrower than 40rem, or shorter than 36rem at any width, shows the page as
  before: all of it in one page scroll, with no height limits, the panels one above the other. Printing always gets
  it, as the frame applies only to `@media screen`.
- **The toggle:** a "Scroll as one page" switch (Visual design, Switches), at the end of the header's CURIE line, gives
  that view on screen too, e.g. to read a long entity in one go. It's in the header, not the tab bar, as the header
  stays put when the view changes, where the one-page view moves the tab bar below the hierarchy column (#223). It's
  shown only where the frame applies. It works without JS, through `:has(:checked)`, and
  a small script (`static/entity-page.js`) remembers it in `localStorage` for every page, also those the hash-IRI script
  moves in; storage that fails is ignored. The script isn't deferred, so the page isn't first drawn in the frame, and
  it also restores the state on a page from the back-forward cache and on another tab's change. No cookie, so the
  server's pages don't vary with it, and no URL parameter.
- **The panels** are cards (below, Visual design), and their headings stay in view while they scroll, on the card's
  surface. Each panel is a `<section>`, named by its heading (`aria-labelledby`), with `tabindex="0"` and a visible
  focus ring, so the keyboard can scroll it.
- **Hierarchy column** (U-45, P-38): a narrow column, which folds away, shows the entity's place in its hierarchy, on
  every tab. The frame's grid has named areas (`header`, `fold`, `tree`, `resize`, `tabs`, `panel`), so the column
  takes the `tree` area without changing the panels' layout. A tab's panel served alone has no column, as the page
  keeps its own.
  - **Layout:** on medium and wide windows, on the left, beside the tabs and the panel. The one-page view puts it above
    the tabs, at most `40vh` high on screen, so the page's content stays near. The column itself doesn't scroll: each
    tree has a section of its own, its heading, then a box that scrolls the tree, then its note, if any; so nothing
    scrolls under a heading (#330), and the tree's open rows stick at the box's top. A punned IRI's sections are
    stacked, in every layout. Each box is as tall as its tree needs; when together they need more than the column has,
    the boxes shrink in proportion to their heights, the headings and notes keeping theirs, but not below a least
    height: the rows that stick above the entity, one a level up to eight, its own and one more, for a sideways
    scrollbar; the server gives each box its entity's depth. So a squeezed tree still shows the entity. A tree shorter
    than that isn't padded, so folding one tree's root gives its room to the others. When they need less, the last box
    takes the room left, so it reaches the column's foot, with its sideways scrollbar there, as a lone tree's does.
    Where even the least heights don't fit, as with several trees in a short window, the column scrolls rather than cut
    them, the headings scrolling with their trees, so still nothing passes under them. Given the depth, this is CSS
    alone (a flex item's automatic minimum); the sections can't be resized or collapsed. Its lines don't wrap and indent
    `0.75rem` a level, as even its 15 levels (Depth, below) would leave a narrow column little room; a tree's box
    scrolls sideways instead. Each tree opens scrolled, within its box, to show the entity (`static/tree.js`), and so
    does a column unfolded: down, a third of the way, or just below the rows stuck above it if that's lower, and
    sideways only as far as the entity's name needs, so the levels above keep as much of theirs as they can. An item
    moved to by the keys stays below its stuck rows too.
  - **Edge cover:** a heading's foot covers its tree's box's top edge with a strip of the card's surface, reaching as
    far either side of the edge as the root's blank top margin. Where the edge falls within a device pixel, at a
    fractional device pixel ratio (a Pixel 7's is 2.625), the browser blends the row of device pixels it's in, text
    scrolled under the top stuck row too, which would otherwise show as a thin line above that row. The heading isn't in
    the box, so isn't clipped at its edge, and covers the whole blended row; a strip a pixel below the edge alone wasn't
    always enough, at 1.75 device pixels to one. It reaches below the heading without moving anything, and what it hides
    is blank: the root's margin at rest, and scrolled, the top stuck row's surface or a row leaving view. The tree
    starts a little below that margin, so a focused root's ring clears the strip. The strip stops short of the card's
    ring, and is a solid color, not a gradient, so forced colors keep it.
  - **Folding:** a control on the column's far left, a strip with "«", folds it; folded, the strip reads "» Hierarchy"
    down the page's left edge. In the one-page view it's a line above the column, "▾ Hierarchy". It's a checkbox in
    its label, so it works without JS, through `:has`, and `static/entity-page.js` remembers it in `localStorage`
    (`browl.hierarchyShown`) for every page, as it does "Scroll as one page"; only a stored "false" folds it, so any
    other value leaves the default. A browser without `:has` always shows the column, without the control.
  - **Width:** `clamp(12rem, 22%, 20rem)` by default. With JS, the handle on the column's right (a `separator`) drags
    it, or the left and right arrow keys change it, from `10rem` to half the page (`static/divider.js`, which the tree
    pages' bars share); it's remembered (`browl.hierarchyWidth`), and a double click goes back to the default. A
    remembered width is applied as it is, which the stylesheet bounds to the window, so a narrow window doesn't cut it
    for a wider one later; one that isn't a positive number is ignored. Without JS, the handle is only a line.
  - **Shape:** the entity's ancestors as one merged tree, each drawn once. A node with several parents goes under its
    first parent, by display name. Under each other parent it's a one-line reference to it, which links to its page:
    "organ (also above)", or "(also below)" where it's drawn further down. The entity is highlighted, in bold, with its
    direct children closed below it, paged as on the tree pages (`CHILD_PAGE`). So the column's size grows with the
    number of ancestors, not with the number of paths, which multiplies at every join. Each reference to the entity is
    highlighted too, its name only and not bold, so each path down to it stands out; in forced colors, the highlights
    take the system's mark colors. Each tree is headed "Local hierarchy", as it shows the ancestors but not their
    siblings, then a "Full tree" link to its tree page, on a line of its own if the heading doesn't fit the column, as a
    punned IRI's longer headings may not. The link shows the entity there (`show=`, Showing an entity, below), or for an
    individual, which isn't in the class tree, its first type by display name; with no named type in the hierarchy, it
    opens the tree page as it is. As there's one or more for each entity, the column's links to tree
    pages are `rel="nofollow"`. _(P-78)_
  - **Siblings:** after the entity's first parent's children shown (for a root, after the roots shown), "Show its
    siblings (12)" fetches that parent's children, or the roots, in their place: the page of them that holds the
    entity, which is shown open and marked, after a link to those before it (`siblings-of=` on the tree route's
    fragment). With htmx, that link adds the page before in place, before it (`before=`, which gives the offset of the
    page after the one shown, and leaves out the link to it). Without JS, "Show its siblings" loads the parent's page,
    whose column shows its children, or for a root, the tree page, showing it (`show=`).
  - **Depth:** the column draws at most 15 levels down to the entity's, its own counted (`MAX_COLUMN_DEPTH`), so a
    deep chain stays readable and the template's nesting is bounded. When the entity is drawn deeper, the column keeps
    the top three levels and the eleven down to the entity's; between them, one row, itself a level, "… 26 levels
    hidden", stands for the levels left out. It's an open tree item, whose group holds the nodes below those levels,
    and it links to the tree page as "Full tree" does. Levels count by where the merged
    tree draws each node: under each node of the third level, the row holds the nodes and references drawn at the
    first level after those left out; anything else drawn at the levels left out, from another branch, is dropped.
    Another branch stops at the entity's level, or at the 15th if that's deeper: its nodes there are drawn closed,
    opening as any node does. A reference to a node left out still links to its page.
  - **Many ancestors:** the column reads at most 300 ancestors (`MAX_ANCESTORS`), nearest first, level by level, so a
    dense multiple-inheritance graph can't make every page in it large. Past that, those whose parents are all left
    out are drawn at the top, as roots are.
  - **An individual's column** _(P-47)_: its named types' ancestors in the class hierarchy as one merged tree, each
    drawn once, with the individual beneath its types, and no children or siblings; a type with no subclasses is open
    above it. The individual's label leads with a diamond (◆), with "(named individual)" for screen readers, so it isn't
    taken for a class. Its types are read from Fuseki (`individual-types.rq`, `hierarchy_column.fetch_types`: at most
    one past `MAX_ANCESTORS`, with no ORDER BY, which would sort them all; the first `MAX_ANCESTORS` by IRI kept), while
    the tab is read, as the derived database held no types before P-48's `member`, which has only declared classes.
    They're the first level read, so they
    count toward `MAX_ANCESTORS`; past it, the column says types are left out ("More types aren't shown."), not how
    many, and which are kept is the store's choice.
    An individual with no named type in the hierarchy (none, or only class expressions) has a column with the individual
    alone, noted "No named type" unless types are left out. A punned IRI gets this tree after its other hierarchies'
    trees, as U-45 gives each hierarchy its own, headed "Local hierarchy: Named individual"; its element ids start `hi`
    (`trees.INDIVIDUAL_COLUMN_ID`). The most common punning (e.g. RadLex up to 4.3) declares a class as an individual
    whose only type is that class itself; its tree would repeat the class's, so when the IRI is a class in the class
    hierarchy and its individual's only named type is the IRI, with none left out, the column leaves the individual's
    tree out and notes under the class's "Also a punned individual of this class." With any other type, both trees are
    shown; the IRI's other hierarchies' trees are unaffected. If the types can't be read, that's logged (a timeout
    without a traceback) and the column has no tree for them.
  - **Only the column merges:** the tree pages (P-18) show a node under each of its parents.
  - **Nodes** are the tree pages': counts, a property's usage count among them (Tree pages, below), expansion through
    `?node=`, keyboard use, rows that stick while their children scroll past, and deprecated entities struck through
    (U-46, P-39). The entity's node is marked as in its axioms (`aria-current="page"`), and the keys start there.
    Equivalence groups are one node (U-9); a member's page marks its group's node.
  - **Links name no open nodes,** unlike the tree pages', as each of a node's children's would repeat the path above
    it: on NCBITaxon_82596 (821 children, most with children of their own, about 40 levels deep) that made 2.7 MB of
    HTML, and 200 ms to build; without, 0.5 MB and 23 ms. Without JS, a toggle loads its node's page, whose column
    shows its children. A fragment's URL names no open nodes either: the tree route serves the column's element ids
    (`at=` with the prefixes `hc`, `ho`, `hd` and `ha`, not `t`) with these links. Without JS, the links before and
    after a page of the column's children load the tree page with the nodes above them open, along their first
    parents, showing that page; a fragment reads that path when it has such a link.
  - **Which hierarchy:** a class's column uses the class hierarchy, a property's its own property hierarchy. A punned
    IRI gets a tree for each hierarchy it's in, in the navigation bar's order, each heading followed by its
    hierarchy's name ("Local hierarchy: Classes"). Every node of a hierarchy gets a tree, one with neither parents
    nor children too: itself, and its siblings' link. Only an entity in no hierarchy, such as `owl:Thing`, has none.
  - **Data:** from SQLite alone, with no Fuseki query: the ancestors in one recursive query up `edge` via
    `edge_child` (on NCBITaxon, 0.06 ms for Homo sapiens' 31, against 0.35 ms a level at a time), their nodes in one
    query. Measured (`read_column`, then rendering the column): a few ms on Uberon,
    e.g. 1 ms and 2 ms for GO_0045829, which has 63 ancestors; on NCBITaxon, 1 ms and 1 ms for Homo sapiens. The
    slowest is sorting the children of NCBITaxon's widest node (47,783), 87 ms, as on its tree page.

**Tree pages** (U-7–U-9, U-17, P-18): `tree/{hierarchy}` (2.13), one per hierarchy, as nested lists that may use the
full width. The node component and the reads under it (`browl.hierarchy`, SQLite alone) are the hierarchy column's
too (P-38), and the JSON API's (P-33).

- **A node** is its name, linking to its page, then its counts (Counts, below); a leaf has none. An equivalence group
  is one node (U-9), named after its representative, then up to two other members, by name, and how many more: "Heart ≡
  cor ≡ … (+3)". The link goes to the representative's page, which links to the others. A node with several parents
  shows under each, with its subtree. A deprecated entity's name is struck through, in a group each deprecated member's
  alone, and its counts are as ever (Deprecated entities, below).
- **Counts** (#291): beside the name, small and muted, the words abbreviated: "5 ch · 47,947 desc". The numbers are
  exact, never abbreviated, as they show where an ontology's weight is. Pointed at on a tree page, the counts are
  spelled out in place, "5 children · 47,947 descendants", over what's beside them, so nothing else moves; near the
  row's end, `static/tree.js` moves them left to fit. Not in the hierarchy column, where it would distract, for wording
  the tree pages explain. The spelled-out form is the node's description for screen readers, from which the
  abbreviations are hidden. Printed, it's shown instead of them. First built as columns at the row's right edge, headed
  and always with bars, the counts drew the eye away from the names, which matter far more; beside the names, they can
  be ignored.
- **Usage counts** (P-74, #356), on the object, data and annotation property trees, leaves and flat lists included, in
  the hierarchy column too: how many usages a property has, but for the property axioms among them (2.5), after its
  other counts, abbreviated, "173 uses", and for screen readers, "21,422 usages (not counting 58 property axioms)", as
  the number can be lower than its Usage tab's. A class tree, or an individual's, has none.
  - **Pointed at,** a count on its bar is only spelled out as "21,422 usages", in its place, so neither it nor its bar
    ever moves. The full sentence is the browser's own tooltip (`title`) on the abbreviated count, if it says more than
    the number. That's hidden from screen readers, which have the sentence in the item's description, so they don't read
    it twice. On a phone, with both columns dragged as far right as they go, up to two letters of a five-figure count's
    "usages" are cut off if no row is wider than the window. In the hierarchy column, as with the other counts, pointing
    at one does nothing.
  - **None:** a property with no usages, or only property axioms, has an empty cell, with no 0, and its description
    says nothing of usages: it may exist only to group its sub-properties. A reference in the hierarchy column to a node
    drawn elsewhere has none, as it has no other counts.
  - **Groups:** a node of equivalent properties, which today only a cycle of sub-properties makes (2.5), shows its
    members' sum, spelled out as "13 usages across 2 equivalent properties". A punned IRI's count is the IRI's, as its
    Usage tab's is.
  - **Off by default:** a tree page's "Usages" chip turns them on, there on their bars (Bars, below), and in the
    hierarchy column, which has no control of its own, as text. The stylesheet hides them, unless `browl.treeUsages` is
    "true", which `static/tree-usages.js` sets on `<html>` (`data-tree-usages`) before the page is first drawn, on every
    page, as the hash-IRI script moves entity pages into others. A node's item is described by its usage cell, which
    isn't itself hidden, only what's in it: an element that's hidden itself is still read where another names it as its
    description. The server can't know the setting, so a page has the counts even while they're off, which is accepted:
    at 4,810 rows, each with a count, they take it from 1.4 MB to 3.2 MB (56 to 191 KB gzipped).
  - **Data** (`browl.property_usages`): one read of the usage table for all of a page's or fragment's nodes, once
    they're chosen, by their members' first `entity.id`s, read from the derived database. On a stand-in with 500,000
    entities, the two reads took 0.5 ms for 300 properties (Uberon has 292 object properties), and 6 ms for 3,000. A
    tree page also needs the most of any node in the hierarchy (`--most-usages`), for the bars, which is cached
    ([2.5](#25-derived-data-pre-caching), Whole-ontology statistics). The JSON API doesn't have the counts.
  - **Not ready:** nothing else waits for them, or fails with them. Without the usage table, or if it can't be read for
    any reason, or within a second, the page is as it would be without them, and they're never counted in Fuseki
    instead. While they're turned on, a note says "Usage counts are being prepared. Reload to see them.", directly under
    the "Bars" box, in the title's line, so it's in view wherever the page is scrolled when the chip is turned on, or
    below the tree's box in the hierarchy column; or if the build or the read failed, or an admin canceled the build,
    "Usage counts can't be shown just now." It's the chip's description too. The link is a reload, which keeps one's
    place, unlike a link to the same address; nothing polls. Nodes added to such a tree once the counts are ready have
    theirs, but the stylesheet hides them until the page is reloaded, so that rows with and without counts don't mix.
  - **Failed reads:** a ready table that can't be read is recorded as failed (`UsageTables.set_unreadable`), and logged
    once. Pages still try to read it, and the first that can marks it ready again, so it needs no restart, e.g. after a
    passing disk error. A damaged file stays failed until the next load; a restart builds it again only if it can't be
    opened, or its `meta` read. A read that takes over a second isn't recorded, as it passes, but until it ends no page
    starts another (`UsageTables.in_time`), so only the pages already waiting wait, and it's logged once, in a line.
    Usage tabs' reads run on the same thread, so a slow one holds up the counts the same way, until it ends.
- **Bars** (#291, P-74), on tree pages only, as the hierarchy column is too narrow: a box beside the title, "Bars" set
  into its border, has a chip for each statistic, **Descendants** and **Usages**, off by default, each of which moves
  its counts onto bars, so it's plain what the bars show; the children's stays by the name. With Descendants off, its
  counts are beside the names too; with Usages off, its counts aren't shown.
  - **Chips:** checkboxes. One that's on is filled with its bars' color, and has a check mark; off, it has a small
    square of the color instead, as wide, so nothing moves, and the state doesn't depend on color. A class tree has only
    Descendants, a flat list of properties only Usages, and a tree with neither, such as a flat list of classes, no box.
    While the counts aren't ready (Usage counts, above), Usages is there, and works, but the tree has no column for it.
  - **Columns:** each statistic has its own, the descendants' first, each on its own scale. Both on, they're narrower,
    at most `9rem` each (20% of a narrow window, but at least `5rem`), `0.75rem` apart. In a window under `30rem` wide,
    counts are nearer their bars' starts, so that five figures fit the narrowest column. Six may run up to 5px past it,
    into the tree's margin, which cuts their word's last letter short if no row is wider than the window. The page's
    script element names the statistics it has columns for (`browl.trees`), of which `static/tree-bars.js` sets those
    that are on on `<html>` (`data-tree-columns`). The columns share their rules and script; only their color, place and
    scale differ.
  - **Length:** the count's share of the most in the whole hierarchy, of `12rem` (in a narrow window, 30% of its width,
    but at least `7rem`), and at least 2px. A choice in the box, shown while a chip is on, sets both columns' scale:
    linear, the default, shows true proportions, so where most of the ontology is; log, `log(count + 1)`'s share of the
    most's, compares counts across a wide range, as nearly all but the largest are slivers on the linear one. A square
    root, between them, was dropped: with both, there's no need for a compromise that's harder to read. The most is
    always a root's, as a node's parent has more descendants than it does, so it's read from the roots alone; usage
    counts have no such order, so all are read. Each is read once per load
    ([2.5](#25-derived-data-pre-caching), Whole-ontology statistics). The tree's list gives them to the stylesheet
    (`--most`, `--most-usages`), and each node its own counts (`--count`, on each), so the nodes that fragments add are
    on the same scale with no script.
  - **Place:** all start at the same place, whatever their depth: just far enough past the longest name, with the counts
    beside it, in the first two levels, for neither to fade (below), but at most `25rem`. `static/tree-bars.js` measures
    it as the tree is parsed, or when the bars are first shown, reading those rows once; opening nodes doesn't move it.
    A handle just left of the bars, a `separator`, moves both columns together, by dragging or the arrow keys, from
    `5rem` to where the longest bars just fit in the window, which the stylesheet keeps to as the window narrows. A
    double click puts them back. Its line is always drawn, so it can be found, but faint until it's pointed at, dragged
    or focused. It gives way to a toggle it crosses, which takes its own clicks and taps, and a swipe up or down that
    starts on it scrolls the page. The bars, their counts and the handle stay put as the page scrolls sideways (Wide
    trees, below).
  - **Overlap:** a name, or a count beside it, that reaches near its row's first bar fades out gradually over the `2rem`
    before it, and wholly by its start. So neither blurs the count, and a number that's cut short looks cut, rather than
    smaller. The row's own surface fades in over them, which shows nothing where no text reaches, and moves with the
    bars. While a name or number is pointed at, or the name focused, the fade gives way, and if it reaches the bar, so
    do the row's bars and their counts, and it shows whole. A deep node's toggle and lines go under the bars too, never
    over the counts, and a leaf's row, though it has no bar, fades at the same place, so the bars have a clear column of
    their own. A tap on a name or toggle hidden under the bars only shows it; the next one acts.
  - **Color:** blue for descendants and amber for usages, pale in the light theme and deep in the dark one, so that the
    counts on them, a gray a little stronger than the muted one beside names (`--tree-bar-count`), meet WCAG AA.
  - The chips, the scale and the place are remembered (`browl.treeBars`, `browl.treeUsages`, `browl.treeBarsScale`,
    `browl.treeBarsStart`), and set on `<html>` before the page is first drawn. Printed, and without JS, there are no
    bars, and the counts are beside the names. Forced colors outline the bars.
- **Wide trees** (#291): on a tree page, names never wrap or get cut short: the tree, and its card, are as wide as the
  longest row shown, and the page itself scrolls sideways, not a box around the tree, so the scrollbar is at the
  window's foot, however long the tree. The navigation bar stays put both ways, and so does the title's line below it,
  for its bars' controls, at the cost of little over a row's height; in a window under 30rem high, which needs that
  room, or with no controls, it stays put only sideways. With the bars, the page is wider by the room from where text
  starts to fade before them to the window's right edge, so it scrolls just until the end of the longest row, with its
  number of children, is clear of them. If no row reaches that far, it doesn't scroll. The page's width follows from the
  rows shown and the bars' place, so it follows nodes opening and closing, rows loaded, and the handle.
  - It's CSS alone, `position: sticky`: the body is as wide as the tree, what's pinned is as wide as the root element
    (a size container, so `100cqw`, which leaves out the scrollbar), and each row's count on a bar sticks along a rail as
    wide as the tree.
  - Each count that sticks slows scrolling, WebKit's most, so `static/tree-bars.js` marks the rows more than half a
    window out of view (`data-far`, from an `IntersectionObserver`), whose bars the stylesheet leaves out. Their rows'
    sizes don't depend on them, so the page's don't change. After a jump further than that, the bars come a frame late.
    At 1,600 rows, a frame of WebKit's went from about 60 ms to 17, or 32 when scrolled fast. `content-visibility: auto`
    on the rails helped it far less, and on the rows, the page's width changes as they come into view.
  - A drag of the handle moves the bars of the other rows alone. Set on `<html>`, as it is once they're let go, their
    place restyles the whole tree. So the page's width, which follows from it, changes only then.
  - Moved to by the keys, an item is scrolled sideways only as far as its name and toggle need to be in view, clear of
    the bars, or if they don't fit, from its toggle (`static/tree.js`).
  - A phone would zoom out to fit a wide page, so tree pages set `minimum-scale=1`; one can still zoom in.
  - Printed, names wrap within the paper. The hierarchy column scrolls in its own boxes, as it did.
- **Row highlight:** a row pointed at is faintly tinted, in both places, which ties its name to its bar. The pointer
  stays an arrow except over links, as the row itself takes no clicks.
- **Order:** children and roots by display name, case-insensitively (ASCII), then IRI, so the order is total.
- **Paging:** 500 children, or roots, at a time (`CHILD_PAGE`), as a node can have tens of thousands. Each read sorts
  all of a node's children (NCBITaxon's widest, 47,783: 80 ms for its first page, 230 ms for its last), inside N-3; if
  that changes, the known upgrade is a sort rank among its siblings for each child, stored at pre-caching, so a page
  reads a range of ranks. The link after a page says what it shows, "Show the next 500 (501–1,000 of 4,210)", or
  "Show the remaining 150 (501–650)"; the one before a later page, "Show the previous 500 (501–1,000 of 4,210)", or
  "Show the first 500 (1–500)". With htmx either adds its page in place (the roots' too): `offset=` gives where the next
  one starts, and `before=` where the one before ends. As the one before goes above what's in view, the script keeps the
  rest where it is in the window, as Safari doesn't, and the last node added takes the focus if the control had it.
  Without htmx, they load the tree page showing that page (`place=`, Showing an entity, below), with a way back.
  - Pages start at multiples of 500. **A cut list** (Room, below) instead adds 50 at a time (`CUT_PAGE`), up to its
    ends, so the reader isn't pushed far from its entity: around 676–725 of 1,250, "Show the previous 50 (626–675 of
    1,250)" and "Show the next 50 (726–775 of 1,250)".
  - A page or fragment works out from `show=` which lists are cut, so it holds however the page was reached, whatever is
    open, and wherever the entity's node shows. A node opened in place shows the part of its list that a page would.
  - Without htmx, or loaded again, a cut list is extended from around the path, 50 at a time, to hold a `place=` in it,
    so it shows what the control says. Past 500 nodes, it drops the path's part, then those nearest it, but stays cut.
    It's extended one way, so without htmx, "previous" drops what "next" added.
- **Open nodes in the URL:** `open=` names the nodes shown open, each once, by its representative's IRI, in tree order,
  so a URL keeps its tree through reloads and new loads. An IRI no node has, or a node under a closed one, drops out. A
  node opens wherever it appears, under each parent. As the combinations are endless, a tree page with a query is
  marked `noindex`.
- **Without JS**, a toggle (a chevron) and a paging item are submit buttons of the page's one GET form
  (`browl.trees.TreeForm`), whose hidden inputs name the nodes shown open, and `show=` and `place=` as needed. So a page
  names each open node once, not in every row, and its size follows from its rows and open nodes, not their product.
  - A button names only its own node, `open=` to open it and `closed=` to close it, or its page, `place=`, and belongs
    to the form by its `form` attribute, so rows that fragments add work too. Its `formaction` ends in an element's id,
    so the page scrolls back to it. The form comes before the tree, so a button's parameter is the URL's last.
  - `closed=` wins over `open=`, and the last `place=` over the one before; any others are ignored. Closing a node drops
    those open only inside it.
  - A node that an `open=` at the URL's end names is taken as the one just opened, so it shows whatever the limits
    (below): past `MAX_OPEN`, it takes the place of the last open node that isn't above it, and it and the nodes above
    it have twice the room of others.
  - With JS, htmx takes the click, a modifier-click too, and nothing is sent. The hierarchy column's toggles and paging
    items are links, as its page isn't the tree's.
- **Showing an entity** (P-78): `show=<IRI>` alone opens the ancestors of the entity's node, along first parents by
  display name, as the hierarchy column draws it, and at each level shows nodes around the path's (Room, below). A
  link to it stays short, and an entity page needn't work out the path. The node is marked as in the column, but with
  `aria-current="location"`, as it isn't the page's own; under several parents, wherever it's shown. The first on its
  path holds an element with the id `shown`, which the links end in, so the page scrolls to it without JS. With JS, it's
  put a third of the way down the window, or below the rows stuck above it, and sideways clear of the bars.
  - With `open=`, `closed=` or `place=` too, those say what's open, and `show=` only marks its node. So the form
    names the nodes shown open, and a toggle can close the entity's ancestors. With none open, an address has an empty
    `open=`. An IRI no node has is ignored, as in `open=`, so a bookmark outlives the entity.
  - **`place=<element id>`**, e.g. `t-0-750-3`, shows, in each list down to that element, the page of 500 that holds the
    index the id gives, so finding them takes no query. Only a list of the shown entity's ancestors stays cut, and is
    extended (Paging, above). A page's form and address have a place only when they need it: when a list down to it
    shows other than it would without, or the page has no room left. It ends at the first node on the way that's closed.
    From the first index past its list's end, e.g. after a new load, lists show what they would without it.
  - With **two places**, the last is shown first, and then the one before it, where the lists they share show it. So a
    paging control's place, after the form's, keeps another list's page. The entity shown comes after both: its own list
    shows its page, unless a place is in another, and a cut list shows its path, unless a place is over 500 nodes away.
  - The hierarchy column's paging links have a place too, with the nodes above along first parents open, or if they're
    too deep for that, `show=` alone.
  - **Room:** the lists down to the places and the entity are read first, so the limits (below) can't leave them out.
    The entity's own list shows its page, up to 500 nodes. Each list above it, of its ancestors' siblings, shows at most
    50 (`MAX_PATH_SIBLINGS`), as more say little at first glance, with the path's in the middle if the page allows. On a
    path of more than 11 levels, they're fewer, so that all come to about 1,000 (`MAX_PATH_ROWS`): 12 each at 40 levels.
    They're at least 10 each (`MIN_PATH_ROWS`), so past 51 levels the total is more, up to about 1,500 at the most open
    nodes. Only the nodes shown are read. No other list is cut, so a place is followed only until about 5,000 nodes are
    shown (`MAX_SHOWN`), some ten levels of 500. A path is followed for at most `MAX_OPEN` levels, and lists of
    `MAX_CHILDREN_READ` nodes in all. Measured, every sibling having children: 40 levels of 500 siblings, 0.15 s and 2.2
    MB of HTML, for 970 nodes; 100 levels of 500, 0.44 s and 5.1 MB, for 1,490, as each row repeats its element id,
    which grows with its depth; 10 levels, one of 300 siblings and the others of 15, 0.02 s and 0.3 MB, for 185.
- **Keeping one's place** (P-78): going back to a tree page, or reloading it, shows the same nodes open, at the same
  place in the window, even if the browser loads it again (`static/tree.js`).
  - **The address** follows the page: as a node opens or closes in place, it's replaced, adding no history entry, with
    one that names the nodes shown open, in tree order, so a reload, a bookmark or a shared link shows them. It names at
    most `MAX_OPEN` nodes, in 7,500 characters in all (`MAX_ADDRESS_CHARS`), as proxies such as nginx refuse a request
    line or header over 8 KB by default. The nodes left out show closed: those above the reader's place are named first,
    then those in the window, then the rest. The form's inputs follow the page with it. Going back
    from a fragment of the same page sets the address again, as nodes may have opened since. If a node's children, or a
    page of them, can't be fetched, the form is submitted with that button, so the other nodes stay open.
  - **The place** is an item's position in the window, not the scroll offset, as rows above it may be missing. It's kept
    in `history.state`: the item whose link was followed, else the one in the middle of the window. Nodes added in place
    aren't kept unless that item is one: then a `place=` gives it, and its list shows its page, or if it's cut, is
    extended to it. Browsers limit how often an entry changes, so it's kept 0.2 s after the last scroll; as the page
    is left, it goes to `sessionStorage` instead, by its entry, as the entry's state may no longer change then, or be
    another entry's. The browser's own scroll restoration is off. A new visit starts at the top, or at the entity shown,
    so the navigation bar's links show a tree afresh. Either is set again two frames after the page loads, as WebKit
    scrolls to the address's fragment only then, unless the reader has acted meanwhile.
- **A lone root opens by default** (P-68): a hierarchy with only one root, such as RadLex's classes, shows it open,
  with its children, even at the plain URL, so a bookmark or a link shows them too. As the plain URL is taken, `closed=`
  closes it; a page's form and address leave it out of `open=`. Closed, it's all the page shows, so the form needs no
  `closed=`, which would win over its toggle's `open=`. The hierarchy column has no such default.
- **Limits**, so one request stays cheap: a URL's first 100 open nodes (`MAX_OPEN`); about 5,000 nodes shown
  (`MAX_SHOWN`), as a node under several open parents opens under each; and reads sorting about 100,000 children in all
  (`MAX_CHILDREN_READ`), or twice either for a node just opened without JS (above), and as many again read to find the
  path to the entity shown. Past these, the open nodes left are shown closed. A URL's first 10 `closed=` count
  (`MAX_CLOSED`). A page renders in the thread pool: one of 5,000 nodes takes about 100 ms.
- **Errors:** an unknown node, a repeated parameter (but for `open=`, `closed=` and `place=`), or an offset past the
  last (checked before anything is read) is a 404, so each page has one URL. So is `offset=` on a page, an `at=` whose
  prefix is neither `t` nor the hierarchy column's, a `place=` that isn't a tree page's element id, or is with `at=`,
  and, for `siblings-of=` and `before=`: either without `at=`, with `offset=` or with each other, a `siblings-of=` with
  a tree page's `at=`, or whose node isn't one of `node`'s children (or a root), and a `before=` that isn't positive or
  is past the last.
- **With htmx** the toggle fetches the node's children once (`?node=…&at=…`), and `static/tree.js` then opens and
  closes it in place. If a fragment can't be fetched, a tree page submits its form, and the hierarchy column follows the
  toggle's link; there, a click with a modifier key is left to the browser.
- **Element ids** follow each node's place: the roots `t-0`, `t-1`, …, a node's children its id and their index
  (`t-1-0`). A fragment's request names its node's id, or for the roots their prefix (`at=`), so its ids are unique
  on the page; the hierarchy column uses others (P-38). `at=` is at most 256 characters (`MAX_AT_CHARS`), as each child
  repeats it; a deeper node's fragment is a 404, so its toggle loads the page.
- **Sticky rows:** an open node's row (its toggle, name and counts) sticks to the top while its children scroll past,
  below its parent's, so the path to what's in view stays in view, as in some JSON viewers. Rows stack by depth, in
  eight places. A shallower row is drawn over a deeper one, so an open node's row, pushed out as its children end (say
  an opened sibling's, above the page's entity), slides under its parents' rows. A stuck row is one line.
  On a tree page they stick below the navigation bar, and the title's line if that stays put too (Wide trees, above),
  whose heights `static/tree.js` measures; in the hierarchy column, at the top of the box that scrolls the tree, below
  its heading. Plain CSS (`position: sticky` and `z-index`, by a row's `--tree-depth`, which the server sets), so it
  works without JS, under a bar of about one line.
- **Squashed levels** (#294): when more rows would stick than there are places, the levels between the root's row and
  the six closest are squashed into one line, "… 4 levels", in the muted color: the root's row keeps the first place,
  the marker takes the second, and the six closest the rest. They roll away with the scroll rather than jump: as a
  deeper row comes into the last place, the rows from the third place down move up with it, so it never covers the
  row there, and the topmost slides under the second place's row. That row shows its own name until the level below
  it has wholly gone under it, and then becomes the marker, "… 2 levels", whose count grows as each later level goes
  under it. Scrolling back rolls them out the same way. Every row keeps its indent, and the marker is at the first
  hidden level's, with its tick from the root's line, so nothing moves sideways. In the hierarchy column, the "… N
  levels hidden" row counts as its levels.
  - The marker is visual only (`aria-hidden`): the hidden rows stay in the accessibility tree and focusable. One moved
    to, by the keys or as the roving item, scrolls the tree so it's just below the marker, and shown; a click on the
    marker does that for the first hidden level, which shows them all, as the tree scrolls back to where that level's
    subtree starts. The strip of that level's toggle left of the marker takes no clicks.
  - `static/tree.js` works out how far the rows roll, in whole pixels (`--tree-rolled`), from the boxes of the open
    nodes' items across the last place, which sticking doesn't move, so it can't feed back. It measures a tree when
    its scroller scrolls, once a frame at most, and when it resizes, as a node opens or closes, reading every tree
    before writing to any, and sets the offset only on the rows that may stick, so the others aren't restyled. The
    CSS places each row from its depth and that; the marker's place, `--tree-marker-slot`, is read by both.
  - Without JS, deeper rows share the last place, each covering its parent's, as before; printed, trees are drawn
    whole, with no marker.
  - Keeping the root's row was chosen over the first two, which would leave five closest in eight places, or need a
    ninth.
  - Where an open subtree several levels deep ends, the stack moves down at once, by the levels that end there, and
    its rows, pushed out, pass under the rows left. With JS, each open node's item is a layer of its own (`isolation`,
    under `data-rolling`), which its row is drawn over, so a row covers its descendants' at any depth; without it,
    by `z-index`, the rows past the last place share its layer, so that the deepest covers the others there.
- **Keyboard** (U-17): the WAI-ARIA tree pattern, with roving `tabindex`; a node's link is the `treeitem`, its
  children's list its `group` (by `aria-owns`), and its counts its description. Departures from it: the toggles are
  the mouse's alone (`tabindex="-1"`, `aria-hidden`; a click on one leaves the focus on its item), though its hidden
  name, "Open" or "Close" and the node's name, still follows its node's state (#160), and the "previous"
  and "Show more" links are tree items, so the keys reach them; after "Show more" the focus goes to the first node
  added, and after the hierarchy column's "previous", to the last, just above where the link was. Enter follows an
  item's link. After a tree page's tree, Tab stops at the bars' handle, if they're shown. Left to P-25: type-ahead, `*`,
  and the pattern without JS, where the roles are there but the arrow keys aren't, and Tab reaches each toggle and link.

**Search** (U-10, U-17, P-20): the navigation bar's search box and the full results page, `search` (2.13).

- **The box** is a form that opens the full results page, so it works without JS. With it, it's a WAI-ARIA combobox
  (`static/combobox.js`, below, and `static/search.js`): typing fetches up to 10 suggestions as an htmx fragment, after
  a 150 ms pause, each request replacing any still pending (`hx-sync="this:replace"`), so a superseded one is aborted
  and its answer never shown. Down and Up move the active option (`aria-activedescendant`; past either end, back to the
  box), Enter opens it, or with none active submits the form, and Escape closes the list until the text changes, then
  clears the box. "No matches" is a disabled option; the last row has "All results…", the full results page for the
  text. After it, if the text has several words, an option switches their order (Word order, below). Every other option
  but "No matches" is itself a link (`<a role="option">`), so a click or a modifier click follows it as any link does,
  and it holds no control, which an option mustn't (P-55). A status region announces how many suggestions there are. The
  fragment is asked for by a parameter, not by `HX-Request`, so each URL has one response, for the page cache (2.10).
- **Comboboxes share** `static/combobox.js`: opening and closing the list, the active option with its ARIA, the arrow
  keys, Enter and Escape, the pointer, and the status text. The other is the tokens page's choice of a user
  ([2.11](#211-authentication-and-admins)). Each script fills its own list, and adds what only it does. Moving the
  pointer over an option makes it active; a list that opens under a pointer at rest doesn't, or Enter would choose an
  option that no one pointed at. It's loaded just before `search.js`, neither deferred, so that the settings below
  apply before the page is first drawn. The scripts share one global, `browl`, as modules are always deferred:
  `static/preferences.js`, loaded first, makes it, with what the scripts that remember a choice in `localStorage` share
  (blocked storage leaves the default), and `combobox.js` and `divider.js` add to it.
- **The `/` shortcut**: pressing `/` anywhere on the page focuses the box and selects its text, without typing
  the `/`; not while typing in an input, textarea, select or editable element (the box, or the search page's filters,
  included), and not with Ctrl, Meta or Alt, so the browser's and the system's shortcuts are left alone (Shift and
  AltGr, which Windows reports as Ctrl+Alt, are allowed, as some keyboard layouts need them for `/`). It's announced
  by the box's `aria-keyshortcuts="/"`, and shown by the box's hint. Handled in `static/search.js`, so the
  Content-Security-Policy's `script-src 'self'` still holds. It can be turned off, as WCAG 2.1.4 (Character Key
  Shortcuts, Level A) asks of a one-key shortcut, so a speech-input user's words, or a stray key, don't move the
  focus: the search page's "Press / to search" switch, on by default, in a card of its own under the filters,
  named "Keyboard" for screen readers. `static/search.js` keeps it in `localStorage`
  (`browl.slashShortcut`, as JSON), each access in try/catch, so blocked storage leaves it on (and turning it off lasts
  for that page); its checkbox has no `name` or `form=`, so it isn't searched with. Off, `<html>`'s
  `data-slash-shortcut="off"` hides the hint and the box drops `aria-keyshortcuts`. The script isn't deferred, so this
  happens before the page is first drawn; the group is `hidden` in the markup until it runs, as it needs JS.
- **A hit** shows the value that matched in italics, then "→" and the entity's display name, in the accent color and
  bold, if that's a different string; else the name alone, still styled as a name, so the reader can tell which they're
  looking at. The query's match is marked (`<mark>`) in whichever is shown: the shortest part of the value that
  normalizes to the query, from its start, or for a word match from the word's (§2.6). A word matched past the text
  shown (100 characters) is shown from that word on, after "…". Its types are in a column on the right; a punned IRI
  lists each. A deprecated entity's name is struck through (Deprecated entities, below); it ranks by 2.6's rule 8. The
  results page shows hits as a table (P-42): the value and name as above, then the
  CURIE, else IRI, muted, then the label of the property the value is from ("CURIE" or "IRI" for a match by either,
  P-52), then the types, on one line where the screen is wide enough, rather than in a tooltip, which the keyboard and
  touch screens can't reach; on a narrow one, each hit's cells wrap as one block, the names on a line of their own. The
  autocomplete doesn't show the property.
- **The results page** has filters for the bar's box (U-10), and lists 50 hits a page.
  - **Filters:** entity types as checkboxes, none checked meaning all, the properties' in a second column; the name-like
    properties with values, or with sub-properties that have some, as checkboxes (P-42), in walk order, each with its
    value count and its sub-properties', in two groups, "Names, IDs, and synonyms" (those searched by default) and
    "Other properties", whose names are muted so the first stand out, none checked meaning the first; a switch for
    whether the values of sub-properties are included; and whether to include deprecated entities, exclude them or find
    only them, a segmented control of radios, as the tree pages' bars' scale is, but shown without JS too
    (`deprecated=`; U-57, P-84). A property is labelled by display name, else as `NAME_PROPERTIES` names it, else by
    CURIE, else by IRI; a `property=` naming one the page doesn't offer gets "not found".
  - **Sub-properties' values:** the switch sends `sub_property_values=true` when it's on, and nothing when it's off, as
    a checkbox does, so a URL says what the page shows, and one without it searches direct values only. It's on by
    default (`browl.pages.SEARCH_DEFAULTS`): the bar's "Advanced search" link has the parameter, and so has its form, as
    a hidden field, on every other page.
  - **Word order** (U-65, P-94): a segmented control, "Word order: As typed | Any" (`match=any-order`; 2.6, Any order),
    in the Results heading's row and among the suggestions, if the text has several words or any order is on. A hit's
    mark is then the text as a phrase, if the value has it, else each word. One word matches as typed, even partly
    typed. If any order finds nothing, a note says that each word must be complete, or that there are too many.
    - **If it can't be answered now** (2.6, Any order), a message says that search is busy, or that it took too long: in
      place of the results, on a page with status 503 that keeps the text and filters, or as the suggestions' disabled
      option, with status 200, as htmx shows no other.
    - **On the results page** its choices are links, so they work without JS, and keep the filters searched with. If
      the text as typed finds nothing, the note that says so links to any order too.
    - **Among the suggestions** it's an option, as a listbox can hold no other control, at the end of the row of "All
      results…", so that a second word, which brings it, doesn't move that link. A click sets the choice clicked; only
      the keyboard toggles. The pointer doesn't make it active, and a click leaves no option active, so Enter then
      searches.
    - **It lasts** as a hidden field of the bar's form: until the visitor leaves the page, but a results page in any
      order keeps it for the next search. It isn't a filter, so it's never saved for other pages.
  - **Common values:** above the hits, the first page lists those that match (§2.6), each with its property and its
    count and share of each type, "too common to list"; the autocomplete doesn't.
  - **Paging:** `page=`, as the Usage tab is paged, as deep as search's `MAX_OFFSET` allows: 21 pages. Its pager is the
    Usage tab's (P-45, `templates/pager.html`; [2.9](#29-page-layout), Pager), in the Results heading's row, so it stays
    in view as the hits scroll. It loads whole pages (no htmx), and its links are `rel="nofollow"`. The heading's note
    gives the number of results, "Showing 51–100 of 734", counted up to the deepest page and one more (`COUNT_TO`, 1,051
    IRIs), as an exact total would read every match: past that, "of more than 1,050" and "Page n of 21+". The
    autocomplete counts none. A page past the last, within the 21, says "No more results." without a pager; past the 21,
    "not found"; `page=1` redirects to the URL without it.
  - **An exact CURIE or IRI:** text that is that of exactly one entity (2.6, CURIEs and IRIs), counting only the types
    the filter allows, opens that entity's page instead, by a 303 redirect (P-52); so a punned IRI is listed, first,
    unless the filter leaves it one type. The autocomplete lists the entity first.
  - **One box** (P-42): the page has no box of its own. Its filters belong to the navigation bar's form (`form=`), so
    the bar's box searches with them, submitted with or without JS and in its suggestions (`hx-include`), and on the
    page it holds the page's query; a Search button by the filters submits the form too. So the visitor gets the
    autocomplete with the filters, and never two boxes. The bar links to the page, "Advanced search", beside the box, so
    its filters can be set before searching; the autocomplete's "All results…" opens it too.
  - **Layout:** on a large enough window, the headings share a row, "Search" over the filters and "Results" over a panel
    of the hits, and the filters and the panel each scroll within the window, as an entity page fills it (U-30), so the
    filters stay in view while the results scroll; otherwise they stack, the filter cards' rows sharing one width
    (#224), and the page scrolls as one. The last two filters are cards of one line that share a row, but on a phone, to
    save height: on RadLex, everything fits in a window 900px high.
- **Entities without a search term** (P-84). With a blank box and a filter by type or deprecation, the results page lists
  the entities the filters allow, by name, from the JSON API's entity lists ([2.5](#25-derived-data-pre-caching), Entity
  lists; `browl.search_page.read_listing`): so the total is exact, and it pages to the end. A row has the name, ID and
  types, and no property. The filters by property and sub-property have no text to apply to, so if any is set, a note says
  they aren't applied. Unlike the API's lists, it leaves out datatypes, which search doesn't find and have no page, and
  it can have the ontology, which comes first if its type is checked, on the first page beside the 50 others. The box's
  suggestions stay empty until there's text. Filters saved for all searches (below) are in the "Advanced search" link,
  so if they include a type or deprecation, it opens such a list.
- **Saved filters** (U-48, P-43). There's one box, but a search from the results page uses the page's filters, and one
  from any other page uses the defaults. The results page saves the filters as checked for searches from other pages, on
  request; using filters there saves nothing, so a one-off search never narrows the others unnoticed.
  - **The results page's row** "Saved filters:", under the filters' cards and apart from the `/` shortcut's card, says
    what's saved compared with what's checked, and offers what would change it, following the checkboxes as they change:
    with none saved, "None" and a button to apply the checked filters to all searches; with those checked saved,
    "These…" and "Clear"; with others saved, "Differ…", "Show" (the page with its query and the saved filters checked),
    "Update" and "Clear". With the defaults chosen, the saving button ("Update" too) is disabled, its title saying to
    check a filter first. A save or clear that hides or disables the button pressed moves the focus to the row's first
    button shown and enabled, else the first filter. The label and the note are one live region, written only when the
    note changes; it says too if saving failed, until the row's buttons are used again, a filter changes, or another
    tab's change or the back-forward cache redraws the row. Separate buttons, not a toggle or checkbox, so each says
    which filters it acts on.
  - **Stored** by `static/search.js` in `localStorage` (`browl.savedSearchFilters`) as `{load, filters}`: the `[name,
    value]` pairs the form submits, `deprecated=any` left out. There may be none, with only the switch for
    sub-properties' values turned off. Anything else stored is ignored. Filters saved before P-84
    (`browl.searchFilters`) aren't read, as without the switch's parameter they'd now mean it's off.
  - **Tied to the load:** `load` is when the served ontology's load started (`Meta.loaded_at`, in microseconds), the
    bar's form's `data-load`. A rebuild keeps it; each upload changes it, even of the same ontology, whose properties
    may differ, and a saved property it lacks would make every search "not found". So filters saved under another load
    are ignored. They aren't removed, since a page still open on an older load mustn't delete filters saved under a
    newer one, and a load's time needn't grow (the clock may be set back); saving again replaces them. Without
    `data-load` nothing is saved.
  - **Applied** on every page but the results page, as the bar's form's hidden fields, so the suggestions
    (`hx-include`), the suggestions' "All results…" and submitting use them. The bar shows "Filtered", a chip with a
    sliders icon in the "done" colors (an "on" state), linking to the results page with them checked, where they're
    shown and cleared; it doesn't clear them itself, so a click can't lose them. On every page the bar's "Advanced
    search" link carries them too. The results page's URL keeps its own filters, which belong to the bar's form there,
    JS or not.
  - **Fallbacks:** blocked storage and no JS leave searches with the defaults. Another tab's change, and a page from the
    back-forward cache, are followed, as the `/` shortcut's setting is. URLs stay the same for every visitor, so the
    page cache (2.10) is unaffected.
- **Input**: invalid parameters, and repeats of those 2.13 doesn't list as repeated, get the "not found" page, as tree
  pages do. A blank query finds nothing: an empty fragment, which closes the list, or the form alone, unless a filter by
  type or deprecation asks for a list (above).
- **No server-side deadline** (from P-19's review): each query's cost is already bounded (§2.6, Bounds), and the
  box's pause and replacing of requests keep typing from piling them up.

**Visual design** (U-29):

- Readable text measure: prose such as annotation values is capped at roughly 70–80 characters per line. Trees, tables
  and Manchester axioms may use the full width.
- Soft contrast: dark gray text on an off-white background rather than pure black on pure white, while meeting WCAG AA
  contrast. Muted accent colors.
- A system font stack for text and a monospace font for IRIs and CURIEs. Manchester axiom keywords (`SubClassOf`)
  and constructors (`some`, `and`) are semibold, each in a color of its own, to set them apart from entity names and
  from each other ([2.8](#28-entity-pages), Keyword styles).
- A dark theme, which follows the browser setting unless the bar's theme switch picks light or dark (#274). The palette
  is written once, each color as `light-dark(light, dark)`, and `:root`'s `color-scheme` picks the side: `light dark` by
  default, so the browser's setting decides, or `light` or `dark` with `data-theme`. Chosen over a second copy of the
  dark palette, for `data-theme="dark"` beside the `prefers-color-scheme` query; `light-dark()` needs browsers from 2024
  on; older ones get the light palette, from an `@supports not` block that a test keeps in step with it, and no theme
  switch. Printed, it's always the light theme: paper is white, and backgrounds aren't printed.
- **Type**: dense, as data-dense UIs are, on a scale of tokens, `--text-xs` to `--text-xl`, in rem, so the browser's
  font size scales them all. Every font size uses one, except icons and sizes relative to the text around them. The
  body is `--text-base` at a leading of 1.45; secondary text, such as counts, notes and language tags, `--text-xs`;
  small UI chrome `--text-sm`. Headings are semibold. Later: prose values, such as definitions, at about 15px, which
  needs a template marker to tell them apart; `tabular-nums` for counts (the pager already uses it).
- **Spacing**: small gaps within a list, larger ones between sections, on a scale of tokens, `--sp-1` to `--sp-6`, and
  radii `--radius-sm`, `--radius` and `--radius-lg`. Gaps, paddings and radii use them, or a named step off the scale
  (a hairline, a frame's group gap, a tree's indent, which is its toggle's width); em gaps beside text, and pill and
  circle radii, are the exceptions. Works from phone width up.
- **Links**: in running text and axioms, a quiet underline, 1px, offset 0.2em, in the link's color at 45%,
  full strength on hover and focus; it stays because the accent is only about 2.5:1 against `--fg`, below the 3:1
  WCAG 1.4.1 needs to tell links by color alone. Where everything is a link (the navigation bar, tree items and
  paging links, a frame's label column), none, but on hover and focus; tree items and their paging links are
  underlined on hover only, since keyboard focus there shows an outline instead. The search box's suggestions get none
  even on hover: the selected one is highlighted already, and its type isn't a link of its own.
- **Pager** (#221): ‹ Page [n] of N ›, at `--text-sm`. The arrows are bare icons, without a button's border or
  background, in the accent color; on hover their square, a touch target of 1.75rem, is tinted with the accent, so they
  read as controls. Their names, "Previous page" and "Next page", are hidden text. At the ends the arrow is faint, a
  disabled link without an `href`, so nothing moves from page to page. The page box is sized to the page count's
  digits (`--digits`), without spin buttons, since the arrows page. Enter in the box goes to the page, as in PDF
  viewers' page boxes; there's no Go button: one hidden until focused failed to take a mouse click in Safari, and
  shifted › as it appeared. Chosen over a segmented control, ‹ | n / N | ›, which read less clearly. The admin pages'
  text boxes take the page box's look (#222).
- **Buttons** (#222): one style, `.button`, on native `<button>`s, at the text's size, `--radius-sm`, at least
  `--control-height` (1.75rem) high, as are the text boxes and the pager's touch targets. A secondary button, for most,
  is the card's surface with a `--border` edge and the text's color; hovered, a faint accent tint and edge. A primary
  button, for a form's main action (Search, Upload, Add, Create), has the accent's edge and text, on an 8% tint of it;
  hovered or pressed, a 14% tint, the most where the text is still AA in the dark theme, and an edge thickened to 2px
  inside it, as the deeper tint alone was too subtle a change; chosen over a solid accent
  fill, which was too loud beside the soft palette, and over the tint alone, whose edge, mixed with the fill, read as
  more muted than a secondary button. A button that removes something (Remove, Revoke) is secondary, with its text in
  `--danger`, and its own danger tints when hovered or pressed. The file picker's button (`::file-selector-button`)
  takes the secondary style, and only the button takes clicks (`pointer-events`), as browsers give the whole box a fixed
  width. A file dropped anywhere on the upload form goes in the picker (`static/upload.js`), rather than the browser
  opening it. Icon controls, the copy buttons, the pager's arrows and the trees' toggles, share one hover: the accent,
  on a 12% tint of it. The sign-out button keeps its link look.
- **Checkboxes and radios** (#223): native, in the accent color (`accent-color`), so they match the theme in both.
- **Switches** (#223): a setting that's on or off, "Scroll as one page" and "Press / to search", is a switch: a native
  checkbox with `role="switch"`, so screen readers say "on" and "off", drawn (`appearance: none`) as a pill track whose
  knob slides to the end, the track taking the accent when on. Off, the track is 3:1 or more against the page, the cards
  and its knob (WCAG 1.4.11). In forced-colors mode it's the native checkbox again. The filters stay checkboxes: they
  choose, rather than turn something on.
- **Tree toggles** (#289): a chevron icon, a solid triangle with rounded corners, inline SVG as the pager's arrows
  are, in `--muted`, pointing right while its node is closed and turned down while it's open (a short rotation, none
  under reduced motion), on the tree pages and in the hierarchy column, sticky rows and the "… N levels hidden" row
  included. Its box, an indent wide and a row high, is what takes clicks, and the hover tint fills it; a wider target
  reaching over the indent was tried and dropped, as a click beside a toggle shouldn't toggle. Chosen over the text
  glyphs ▸ and ▾, which were small and looked unlike a control, and over an open chevron as tall as the text, which was
  too like a letter.
- **Tree lines** (#290): an open node's children hang from faint L-shaped lines, as in Protégé's class tree, so a deep
  row's ancestors can be followed up, on the tree pages and in the hierarchy column: a 1px line down from just under
  its toggle's chevron, with a tick into each child's row at its first line's middle, ending at the last child's (├
  and └). A tick ends just short of a chevron, or in a row without one, of the name. In `--muted` at 35%, 1.6 / 1.9:1
  on a card (light / dark), and `GrayText` in forced colors; decorative only. Each item draws its own part, as
  borders, so nothing moves, children loaded later get theirs, and print and forced colors keep them. A stuck row
  covers the lines of what scrolls under it; an open row, which sticks, draws its own part instead of its item, so its
  tick and its parent's line stick with it (#331). Stuck rows stack a row's height apart, closing up the gap between
  rows, so nothing shows through between them. Zoomed to a fraction, browsers may still leave a gap, which each covers
  with a shadow a pixel deep. Straight guides, the group's left border, were tried first; the ticks tie each row to its
  line.
- **Cards**: structure comes from surfaces, type and spacing rather than nested borders. What's read sits on a card, a
  surface a little lighter than the page, with a faint edge drawn inside it (`--card-ring`, an inset outline that
  scrolling parents can't clip and that takes no room) and shadow (`--card-shadow`) but no border, radius `--radius-lg`;
  printed, where backgrounds and shadows aren't, the edge is in `--border`'s color, so the cards stay apart: the
  Overview's panels, the hierarchy column, a tree page's tree, the Usage tab's usages (its pager stays above, on the
  page), the search filters' groups and the results, and the upload form's Reasoner group. The page is `--bg`, a card's
  `--surface`; `--muted` and `--accent` stay AA on both, in both themes (the palette's comments give the ratios). A
  darker page, #f1f0eb, cut the hierarchy's contrast too much. The IRI box and the search box have the card's surface;
  the search suggestions keep the page's. A card sets `--layer` to its surface, and what sticks within it (panel
  headings, stuck tree rows, the results' table head) takes it, so nothing scrolls
  through in the page's color. The hierarchy column's drag handle keeps its 1px line beside the card, marking the one
  border that can be dragged, unlike the gap between the Overview's two cards. Chosen over borderless panels (a heading
  over a hairline), compared side by side in #175's prototype.
- **Card titles** (#224): a fieldset card, the search filters' groups and the upload form's Reasoner group, keeps its
  fieldset and legend, so screen readers name each group by it; the legend sits inside the card as its title, at a
  panel heading's size and weight (1rem, semibold), any hint ("(none checked: all)") small and muted. Within the
  Properties card, the two groups' legends ("Names, IDs, and synonyms", "Other properties") are small, muted and
  uppercase, a level below. Chosen over small uppercase for the cards' legends too, which would have needed the
  groups' legends demoted to tell them apart, and over the earlier body-size legends, compared side by side in #224's
  prototype.
- Plain CSS with custom properties for the colors, type sizes, spacing and radii, so each can be tuned in one place.
  No CSS framework.

**Rendering names and IRIs** (from P-11's review, for P-14 and every page after it): display names, CURIEs and IRIs
come from the uploaded ontology, so they're untrusted text. Autoescaping covers HTML text and quoted attributes, not
JSON, scripts or unquoted attributes.

- A CURIE or display name never goes in an `href`, or anywhere a URL is expected: `EXTRA_PREFIXES` may name a prefix
  `http`, making CURIEs that look like URLs (the ontology's own such names are left out, 2.7).
- Namespaces and IRIs can have any scheme, `javascript:` included, so only `http` and `https` IRIs are rendered as
  links to themselves; others are shown as text.
- Labels can be huge, so rendered names are capped in length, with the rest elided.
- Labels can hold bidirectional-text overrides, so each name is isolated (`<bdi>`, or `dir="auto"`) from the text
  around it. _(P-16a)_
- An IRI shown as text, or a CURIE or namespace, has its invisible characters percent-encoded
  (`browl.pages.visible_iri`), so a link's text can't read as one host while it leads to another. _(P-16a, P-66)_
  - **Which:** Unicode's default-ignorable code points, which render as nothing, and controls, format characters,
    separators (spaces included), private-use, unassigned and surrogate code points: Unicode properties and general
    categories in the `regex` package, not a hand-kept list, which would go stale with new Unicode versions. They
    include zero-width characters, with which `http://a` then U+200B and `.example/` would read as
    `http://a.example/`; line separators and runs of wide spaces, which could push part of an IRI out of view; and
    bidirectional-text controls, which `<code dir="ltr">` doesn't isolate an IRI from: `https://evil.example/` then
    U+202E and `moc.elgoog` would read like another host.
  - **Joiners:** a zero-width non-joiner or joiner (U+200C, U+200D) is shown as it is where IDNA2008's CONTEXTJ rule
    (RFC 5892, the `idna` package) allows it, as browsers do in host names: after a virama, as in Indic conjuncts, or
    a non-joiner between joining letters, as in Persian. Elsewhere, such as between Latin letters, it's encoded.
  - **Trade-off:** other default-ignorables some scripts use, such as variation selectors (emoji, CJK variants) and
    Mongolian free variation selectors, are encoded: no standard says when they're legitimate, and they're rare in
    IRIs. Only the shown text changes; the `href` and copy buttons keep the IRI as it is.
  - **Order:** an IRI is cut to `MAX_IRI_CHARS` before it's encoded, so the limit counts its own characters and no
    escape is split. A link is shown whole, so its text can be several times longer than the limit.
  - **Not covered:** visible look-alikes (a Cyrillic "а" in `аpple.com`) are shown as they are. So are names, even one
    that falls back to a CURIE or IRI ([2.7](#27-display-names)): a name links to browl's own page, is isolated, and
    a label could say anything anyway. An IRI holding the text `%E2%80%8B` reads the same as one holding U+200B; as
    `href`s they lead to the same place.
- A page reads the links of the entities it mentions in one query (`browl.links.read_entity_links`), and templates
  render each with one macro (`entity_link` in `templates/links.html`), so every mention looks and behaves the same
  (U-4, U-6). An entity whose URL other IRIs share links to its fallback URL, not to the disambiguation page; an IRI
  with no page is shown as text. _(P-14c)_
- Names in links, headings, page titles and the navigation bar are cut to 300 characters (`MAX_NAME_CHARS`), about
  twice the longest seen in a real ontology (153, in NCBITaxon), and so are the JSON API's names; an entity list's item
  says if its own was (`name_truncated`). Links and the lists cut names as they read them (`browl.pages.name_sql`), as
  1,000 names of 200,000 characters read whole took over 300 MiB; the index and the order of names are of whole names.
  _(P-14c, P-60)_
- Page titles are the page's name, then the ontology's title: `Heart · Foo Ontology`. Without a title, they end with
  `browl` rather than the ontology's IRI, which a tab would mostly cut off; the home page's ends with `browl` too, as
  its name is already the ontology's. A title can't hold `<bdi>`, so its names are isolated with U+2068 … U+2069
  instead. IRIs and CURIEs are shown in `<code dir="ltr">`, which isolates them too. _(P-14c)_

**Deprecated entities** (U-46, P-39). Wherever a page names a deprecated entity, its name is struck through: every
entity link (U-4), so axioms, annotations, the Usage tab, Individuals, the choose page and the home page's
annotations; tree nodes and the hierarchy column, an equivalence group's members each on its own; and search results
and suggestions. Each name goes through one macro, `link_name` in `templates/links.html`, used by `entity_link`,
`named_text` and the trees' `node_name`; the flag comes with the link (`browl.links.EntityLink.deprecated`, read by
`read_entity_links` from `entity.deprecated`, 2.5), so no page queries Fuseki for it.

- **Look:** a strikethrough alone (`<s>`), in the link's own color, which keeps its contrast (the accent, AA in both
  themes); no muted color, which would make the name harder to read where it's still needed.
- **Text equivalent:** screen readers don't announce a strikethrough, so a visually hidden " (deprecated)" follows the
  name, inside the link, in its accessible name; not a `title` or CSS alone. A tree toggle's hidden "Open …" names
  the node as its label does.
- **Header:** the entity page's header has a "Deprecated" badge after its types, in the amber of a warning
  (`--active-bg`, `--active-fg`, 6.9:1 and 8.6:1), and the types' tooltip ends "· Deprecated". `owl:deprecated` stays
  listed in the Annotations panel.
- **JSON API:** every entity it names with a link (`LinkedEntity`: the header, nodes, individuals, search results;
  `EntityLink`; the `entities` maps) has `deprecated`.
- **Counts** are unchanged: a deprecated entity stays in its hierarchy, and is counted (U-7, U-8). Hiding deprecated
  entities in the trees is Later (U-56).

### 2.10 Page cache

An in-memory LRU of rendered HTML, keyed chiefly by `(generation, page, tab, panel only)` (the full key is under As
built, below), with a configurable size, in pages and in bytes (default 2,000 pages and 64 MiB, from P-21's
measurements: [`research/P-21`](../research/P-21/README.md)). The page is the URL path plus the query parameters that
name the entity, `iri` on the fallback route and `path` and `fragment` on the hash route, but no others, so junk queries
can't fill the cache. The tab is the one the page shows, not the query's `tab`, which some pages ignore (2.9), with the
Usage tab's `page` (2.8); `panel only` is whether the response is a tab panel alone (`panel=1`, 2.9). A Usage tab
showing "Preparing…" (its count over T before the usage table is ready, P-27c) isn't cached, as it changes once the
table is ready. _(Q13)_ Including the generation number in the key means a reload invalidates entries in every worker
without coordination. Pages differ by user: the navigation bar's link depends on their role, and a signed-in user has
"Sign out" in place of "Sign in" (2.9). So the cache must hold pages without the frame's per-user part and add it
after the lookup, or else key on whether the user is signed in and their role (from P-14a's and P-22's
reviews). If search pages and fragments (2.9, Search) are cached, key them on the query as `search_page._params` gives
it, plus `suggest`, not on the raw URL: their `type` and `property` filters are repeated parameters, which it gives each
once, in a fixed order, so reordered URLs share an entry (from P-20's review). The cache stores rendered pages, not
handlers' results: `functools.lru_cache` is not applied to `async` handlers, because it would store unrun coroutine
objects rather than pages.

**As built** (P-21). `browl.lookup._page`, which serves every entity page, tab panel, disambiguation page and the home
page, works out the key once the tab is chosen and a paged tab's `page=1` redirected, and `browl.page_cache` serves the
page from the cache or renders and keeps it:

- **Key.** The served generation, not the latest job's, so a load that's running, or failed, leaves the cache as it was
  (P-86); where the page is served (`_TabUrls`: the path, or the fallback route's IRI, or the hash route's path and
  fragment) and whether it has the hash-IRI script and `noindex`; the tab shown, the page of a paged tab shown, and
  whether it's a panel alone; for a property's whole page, the usage table's state (`UsageTables.state`), which its
  usage counts depend on (2.9), so it's cached during a long build, and rendered afresh after it; the frame's ontology
  link (`request.state.ontology_link`), as `PageFrame` reads it before the route reads the job state, so a load can
  become ready between the two; whether the user is signed in and their role, if any, the frame's only per-user parts
  (`pages.frame_role`, which `frame_context` uses too), which is simpler than adding the frame after the lookup; and the
  root path. Hash-IRI pages are cached like the rest, as their script's attributes come from the key's path.
- **What's kept:** a 200's body and its headers (`Content-Type`, and a panel's `X-Robots-Tag`). The headers
  `PageFrame` adds, such as the Content-Security-Policy, are added to a cached page as to any.
- **Not kept:** any other status, redirects included; a page over 512 KiB, or a quarter of the byte limit if less
  (`max_page_bytes`), so one page can't evict many: the cache rejects it, and counts it (`LRUCache.maxentrybytes`); a
  page whose frame lacks the ontology's link, as `PageFrame` couldn't read it (`NO_LINK`), which is rare and passing;
  and a page a part of which failed or will change: the code that shows a part as failed calls
  `page_cache.not_cached`, which marks the page being rendered, through a context variable that its tasks and threads
  share. That's a panel whose query or render failed, timed out or found no worker
  free, axioms or usages shown without their annotations because those failed, a failed usage count, a Usage tab
  preparing or whose table's build failed or was canceled, a property's page whose usage counts took too long to read,
  or whose table's state is no longer the key's, an individual whose types couldn't be read for its column, and a poll's
  page past the last, or a hash-IRI page's Individuals page past the last, which show the first, as the key has the page
  asked for. A page that's too large to show (`MAX_AXIOMS` and the like) is kept: it stays so until the next load.
- **Search pages** aren't cached yet, only the searches in any order that they show (2.6, Any order).
- **Where it lives:** each app's own `LRUCache` (`browl.caches`), in `app.state.page_cache`: an `OrderedDict`, as no
  maintained package browl uses has an LRU with statistics, and `functools.lru_cache` can't serve here. uvicorn runs
  one process, and requests for one page at once each render it, as the render pool already shares their renders.
  `PAGE_CACHE_SIZE=0` turns it off: no lookups, no statistics. It's bounded by entries and by bytes, whichever binds
  first: `PAGE_CACHE_MAX_MB` counts pages' bodies and headers (`page_size`), and memory is about 1.6 times that
  (P-21: about 50 KiB of RSS for a 30 KiB page), so 64 MiB is about 100 MiB of memory. At the defaults the count
  usually binds (2,000 of Uberon's 30 KiB pages are about 60 MiB); the bytes bind for large pages, which without them
  could take GBs. `PAGE_CACHE_MAX_MB=0` sets no byte limit. cachetools' `LRUCache(getsizeof=…)` bounds by size alone,
  keeps no statistics and isn't a dependency, so `LRUCache` keeps a running total of its own.
- **Clearing:** each worker empties it as it first sees that another load is served, or none, or that the served one was
  rebuilt (`ServedLoad.version`), not as a load starts (P-86); so does `DELETE api/v1/caches`. Either way its statistics
  are reset too, as `cache_clear()` does `functools`' own, so a benchmark can start from zero. The route doesn't clear
  the cached functions below: they're pure, so never stale.

**Cache report.** `GET api/v1/caches`, admin-only, lists the statistics of each of the app process's in-process caches:
the page cache, then every module-level function cached with `browl.caches.lru_cache`, which wraps `functools`' own and
registers the function under its module and qualified name, so a cache added that way is reported with no more code. The
registry holds each wrapped function itself, so its statistics can be read, and tests can clear it. The page cache isn't
in it, as it's each app's (`app.state.page_cache`): the route adds it. Functions cached only in child processes with a
JVM (render workers, the OFN conversion: `browl.owlapi._java`, `browl.axioms._java` and `_converter`) keep plain
`functools.cache`, as the app's copy would always be empty; instance caches (`cached_property`, a method's `cache`)
aren't registered. Each kind of cache has its own model, discriminated by `kind`, so a statistic a kind lacks is left
out rather than null, and null means a limit isn't set. A function's (`FunctionCacheStats`) has what `functools`'
`cache_info()` gives: hits, misses, maxsize (null for no limit) and size. The page cache's (`PageCacheStats`) adds its
byte limit and bytes, its per-page cap (`maxentrybytes`), how many times it rejected a page as larger (`rejected`, each
request counting), and its largest page's bytes (`largest`, a scan of the stored sizes when asked). A function with a
fixed, small domain has a `maxsize` a few times what it's expected to hold, not none, so a report of `size` at `maxsize`
shows the assumption broke. Benchmarks read hits and misses from the route; the page cache also logs each at DEBUG.

Rendering runs in render workers (P-35), and the cache doesn't hold panels that failed, nor those whose render timed
out or found no worker free: P-35's failure record serves failed panels, so a page reload doesn't use a worker again
(2.1, Isolating page work). An admin-only route of the JSON API, `DELETE api/v1/caches`, clears the cache and that
record, in case a page is ever cached in a bad state (2.13).

### 2.11 Authentication and admins

- Google sign-in via OpenID Connect (Authlib); the session is a signed cookie. Only routes under
  `/{RESERVED_PREFIX}/admin` require it, and the JSON API's non-public routes, which also take an API token. _(Q16;
  P-33)_
- A signed-in account's role is found by its verified email: an admin's if it's in the seed list (from configuration),
  else the one in the `account` table in a persistent SQLite file, if any. Seed admins can't be changed or removed in
  the UI. Whole-domain rules are not supported. _(Q16a; P-72)_
- Email addresses are shown lowercased, as configured, added or signed in with, but compared in one canonical form
  (`browl.emails.canonical_email`): lowercased, and for `gmail.com` without the dots in the local part, which Gmail
  ignores, so `J.Doe@gmail.com` and `jdoe@gmail.com` are one account. The `account` and `sign_out` tables are keyed
  by it; `account` also keeps the address as added, to show. Gmail's other equivalences (`+` tags, `googlemail.com`)
  aren't applied. _(P-23)_
- `AUTH_DISABLED=true` turns authentication off for development. It logs a prominent warning at startup and is never the
  default. _(Q16)_ `browl demo` (#241) sets it too, which O-7 allows: the demo enables it explicitly, in a Compose
  project of its own with none of a deployment's settings, and listens on `127.0.0.1` only (2.12). Anyone who can reach
  that port, other users of the computer included, is an admin; the demo is for trying browl, not serving an ontology.
  With authentication off, the API, which then needs no token, sends no CORS headers, so another site's page can't
  read it, and the app answers only to `BASE_URL`'s host, `localhost`, `127.0.0.1` and `[::1]`
  (`TrustedHostMiddleware`, outermost), so a site whose domain re-resolves to this machine (DNS rebinding) can't
  reach it as same-origin.

**Roles** (`browl.enums.Role`; U-59, A-7, A-14; P-72), each with all the access of the one before:

| Role | Who | Access |
| --- | --- | --- |
| Anonymous | Anyone, and an account with no role | Pages, downloads, entities' RDF, and the API's public routes |
| User | An account an admin added: the API user of [1.1](#11-personas). A service's token has this access too | Also the routes marked API in [2.13](#213-url-space-for-the-services-own-pages), and, signed in, the tokens page for their own tokens and connected AI assistants |
| Admin | A seed admin, or an account added as an admin, or made one | Everything, including the routes marked Admin and every other admin page |

An account has one role by construction: the `account` table has a row for each, with a role column. One method,
`browl.accounts.AccountStore.role_in`, decides an account's role, seed admins' included, on the connection it's given,
so a write that depends on a role checks it in its own transaction: adding, changing or removing a user, and creating or
revoking a token. Whoever stopped being an admin after their request arrived is refused, so can't undo that with a
request they opened before; with `AUTH_DISABLED`, which the store is told of, anyone may write. Admin routes keep their
guards (`require_admin`, `require_admin_access`); only the API routes and the tokens page admit users who aren't admins.
A test goes through every route of the app, and fails for one that a user can reach and that isn't on its list of those
they may.

How sign-in works (P-22, `browl.auth`):

- **Sign-in** (`admin/sign-in?next=…`) redirects to Google with the scope `openid email` and `prompt=select_account`, so
  someone signed in to Google with the wrong account can pick another. Google returns to `admin/oidc-callback`, whose
  URL is `BASE_URL` joined to the route's path, not built from the request, since a proxy may change the request's
  scheme or host; it's the redirect URI each operator registers with their OAuth client
  ([`AUTHENTICATION.md`](AUTHENTICATION.md)). Authlib checks the state and the ID token's signature, issuer, audience
  and nonce. The token's email must be verified; it's lowercased, and the browser returns to `next`, which must be a
  path of this app (no open redirect). Without one, an admin goes to the upload page, which shows the site's status
  too, and a user who isn't an admin stays on the page they signed in from. That's the sign-in request's `Referer`, as a
  link in the page would be stale once a tab changed the URL; it counts only if it's one of this site's, by `BASE_URL`,
  outside `admin/`, else they go to the home page. An account with no role goes to the API access page (below), which
  says it has none, and how to get one. Someone already signed in whose account has a role goes straight there,
  or to `next`, from the sign-in route, and from the callback too if they reach it again (a second sign-in tab, or
  Back), as Authlib keeps only the latest sign-in's state. The refusal pages' link to sign in with another account
  asks Google all the same (`?switch=1`). The routes are in `browl.auth`, beside the admin routes' guard.
- **Token exchanges are capped**: anyone can send the browser's half of a sign-in, and each callback with a code makes
  browl call Google's token endpoint. So the callback makes at most `TOKEN_EXCHANGES_PER_MINUTE` (30) in any minute,
  across the app, counted in memory (one worker); past that it answers 429 with `Retry-After`, without calling Google.
  There's no per-client count, so a flood also holds back real sign-ins, for a minute at most.
- **The session** is Starlette's signed cookie, `browl_session`: HttpOnly, `SameSite=Lax` (so it comes back with
  Google's redirect), `Secure` when `BASE_URL` is `https`, for 12 hours. It holds the email address and when the user
  signed in, and while signing in, the return path and Authlib's state. Its key is made on first start, synced to disk,
  and kept in `DATA_DIR/session.key` (mode 600), so sign-ins survive restarts; deleting it signs everyone out at the
  next start. A stored key shorter than the 43 characters browl makes (e.g. a file emptied by `touch`, or a truncated
  restore) fails startup with an error saying to delete it: anyone can sign a session with an empty key, and failing,
  rather than making a new key, brings the damaged file to the operator's notice, when other files may be damaged too.
- **Each request** is marked by `RoleMark`: `request.state.user` is the signed-in email, and `request.state.role` its
  role, None if it has none. Every request with a session reads the database once (`browl.accounts.AccountStore`), seed
  admins' too, for the role and the account's sign-out time (below), so changing a role, removing an account or signing
  out elsewhere takes effect at once. Requests with no session cost no read. The database is opened read-only, so a
  missing file isn't created; if it can't be read, the error is logged and the user counts as signed in with no role,
  so pages are still served.
- **Admin routes** depend on `require_admin`, and the tokens page on `require_role`. Someone not signed in is
  redirected (303) to sign in and back, on a GET; an htmx request, such as the status poll after the session expired,
  gets 401 with `HX-Refresh`, so the page reloads and its GET is redirected; any other request gets 401. A signed-in
  account without the role gets 403, and an htmx request 403 with `HX-Refresh`, so the status poll of an admin removed
  meanwhile reloads to the refusal rather than polling on. The refusal of an account with no role links the API access
  page. The pages take no API token: a request with one gets JSON
  instead of the redirect, 403 if the token is valid, else 401. The admin routes' pages and API docs are all covered;
  sign-in, the callback and sign-out are not.
- **Sign-out** (`admin/sign-out`) is a POST, refused from another site's page like the upload (`Sec-Fetch-Site`), so
  another site can't sign you out; it clears the session and goes to the ontology's home page, or the search page if
  the ontology has none (the site's root has a page only if an entity's IRI maps there). It also stores the time for
  the account in the `sign_out` table, beside `account`, so it covers every account, with a role or not. `RoleMark` then
  clears any session for that account that started at or before it: signing out ends the account's sessions on every
  device, and a copied cookie stops working. If the time can't be stored, the error is logged, and only this browser
  is signed out. The table holds a row for each account that has ever signed out.

The **users page** (P-23, P-72; `browl.users_page`, `admin/users`) delivers A-7 and A-14:

- **It lists** everyone with a role, and their role, User or Admin: the seed admins first, as configured, then the
  accounts in the `account` table, as added, with when and by whom. An address in both, e.g. added here and later
  seeded, is listed once, as a seed admin; its row stays, so dropping it from `SEED_ADMINS` leaves it the role the row
  gives. With `AUTH_DISABLED`, the page works and says the list takes effect once sign-in is on.
- **Adding** gives the role User unless "Make them an admin" is ticked. It checks an address only loosely (no spaces or
  control characters, one `@`, a dot in the domain); Google checks the rest at sign-in. A seed admin's address, or one
  already listed, in any form and with either role, is refused, with a message that points to changing the role. Any
  tokens left from when the address had a role are deleted in the same transaction, so adding it revives none.
- **Changing a role** is done in place, by a button on the row. Making a user an admin doesn't ask first; making an admin
  a user does. Their tokens stay, but read-only (below, Only an admin has a read/write token).
- **Removing** asks first (`static/confirm.js`). An account's own tokens are deleted in the same transaction, so adding
  it back doesn't revive one.
- Giving up your own role, or removing yourself, asks more starkly, as only another admin can undo it: it refuses you
  the admin pages from your next request. An admin may have kept a copy of the tokens they issued to others, services'
  and users' alike, which go on working, so the question that comes before making an admin a user, or removing anyone,
  says how many they issued, if any.
- Seed admins can't be changed or removed. Without JS, the buttons post at once. The page is a plain form post and a
  redirect, not htmx, so a refusal or error shows as a page like any other.
- All are POSTs refused from another site's page (`Sec-Fetch-Site`), like the upload. FastAPI parses a form's body
  before the routes' dependencies run, so before the admin and cross-site checks; so the router caps it (FastAPI's
  `max_body_size` and `form_limits`), whoever sends it, as the tokens page and Cancel do
  (`browl.pages.FORM_LIMITS`).
- The admin pages link to each other by the admin section's tabs (below); the navigation bar's Admin link goes to the
  upload page.

**Sections** _(P-95; U-66; `browl.pages.SiteSection`, `_section_tabs.html`)_. The navigation bar links two sections of
browl's own pages, API and Admin. Each section's pages have its tabs above their titles:

| Who | API section | Admin section |
| --- | --- | --- |
| Visitor, or an account with no role | Overview only, shown without tabs | – |
| User | Overview · Tokens & Connections | – |
| Admin | Overview · Tokens & Connections | Upload · Status · Users · Tokens & Connections |

- **Overview** is the API access page (below). The API's docs and the MCP tools page have no tabs.
- **Tokens & Connections** is one page, "API tokens and MCP connections", at an address in each section,
  `api-access/tokens` and `admin/tokens`, so that an admin stays in the section they're in. Both show the same: a user's
  own tokens (API tokens, below) and connected assistants (Connecting an AI assistant by signing in, below), or for an
  admin, everyone's.
- **The address says the section,** for the page and for its forms, which post under it.
  `browl.api_tokens.section_router` makes each section's routes from one set of handlers and checks, so they can't
  differ. A change, a refusal and an error all stay in the section, and signing in returns to it, from a form's address
  too, which may have no page.
- **A user who isn't an admin** has no admin section. `admin/tokens` works for them, but shows the API section's tabs,
  and its forms and redirects lead to `api-access/tokens`.
- Links meant for every user, such as the approval page's, go to the API section.

**API tokens** (P-33, P-72, P-73; `browl.api_tokens`, `api-access/tokens` and `admin/tokens`; U-59, A-15, A-16) let
programs use the API:

- **A token** is `browl_` + `str(uuid.uuid4())`, whose 122 random bits come from `os.urandom`; the prefix makes a leaked
  one recognizable, and a bearer value not of that form is refused (401) without a lookup. It's shown once, when created;
  the persistent SQLite file keeps only its SHA-256 digest, with its owner's and its issuer's canonical emails, its type,
  a label, and when it was created and last used. Its last use is recorded to within a minute (`LAST_USED_STEP`), so a
  busy client writes the database at most once a minute. Revoking deletes its row. An account holds at most `MAX_TOKENS`
  (100).
- **A token's number** identifies it inside browl: in the Revoke form and, with its label and owner, in the logs. The
  page doesn't show it. It's never used again (SQLite's `AUTOINCREMENT`), so a page from before a token was revoked can't
  revoke another by its number; a label can be used again, so doesn't identify one.
- **Who controls a token**, so may create and revoke it _(P-73)_:

  | Token | Who sees it | Who controls it |
  | --- | --- | --- |
  | A user's, who isn't an admin | Its owner, and every admin | Its owner, and any admin |
  | An admin's | Its owner, and every admin | Only its owner |
  | A service's | Every admin | Any admin |

  - One function decides it, `browl.owned_access.controls`, from the roles the account asking and the owner have now. The
    store calls it in the transaction of every write, for the page and the API, and for each row the page lists, to
    offer Revoke or not. So a user made an admin meanwhile alone controls their tokens, and an admin made a user no
    longer does.
  - Seeing a token means its label, owner, issuer, type, and when it was created and last used, never the token.
- **Refusing to revoke.** A token you can't see gets one answer, 404 and "You have no such token. It may have been
  revoked already.": for a user, anyone else's or a service token, and for everyone, one already revoked and a number
  never used. So a user learns nothing of others' tokens, and an admin with a stale page is told. It's the answer to
  every number with `AUTH_DISABLED` too. Another admin's token, which an admin does see, gets 403 and the reason.
- **Each token has a type** (`browl.enums.TokenType`), shown wherever tokens are listed, and with its label when
  one is created.
  **Read-only** tokens can use the API's read-only routes. **Read/write** ones can also use its admin routes, which
  manage users and their tokens, and report and clear the caches
  ([2.13](#213-url-space-for-the-services-own-pages), JSON API). A new one is read-only
  unless an admin chooses read/write. The migration (version 13) made the tokens there were read/write, the access they
  had, so scripts that use them keep working.
- **Only an admin has a read/write token.** This is an invariant of the stored data:
  - `TokenStore.create` checks the owner's role in the transaction that inserts the token, and raises an error unless
    it's an admin's. So a token can't slip in while its owner loses the role.
  - Every change to an account's role, or its removal, brings its tokens in line in the same transaction
    (`AccountStore._settle`): with no role left they're deleted, and a user's become read-only. Making them an
    admin again doesn't make them read/write again.
  - Startup does the same for every owner, before requests are served (`AccountStore.settle`). That covers a seed
    admin dropped from `SEED_ADMINS`, and tokens the migration made read/write whose owner is no longer an admin. A
    failure is logged, and doesn't stop the app. With `AUTH_DISABLED` it's left to the next start with sign-in on:
    `SEED_ADMINS` may be unset then, which would delete the seed admins' tokens.
  - The table refuses a read/write token with no owner. It can't check an owner's role itself, as seed admins are in the
    settings, not the database.
  - As a second layer, a request has the lesser of what its token's type allows and its owner's current role
    (`browl.api_tokens.token_role`), read on each request, so a stored type that's wrong gives no access.
- **Service tokens** are for services, which have no account.
  - Only admins issue them, and they're always read-only.
  - They belong to the site, not to the admin who issued them, so removing that admin doesn't stop a service.
  - Every admin sees them all, and can revoke any. `MAX_TOKENS` caps them together, as it does one owner's.
  - A token's owner and its issuer are separate columns: a service token has an issuer and no owner.
- **Tokens for users** _(P-73)_. An admin can create a token for a user who isn't an admin, who needn't ever sign in.
  - It's the user's, as one they create is: always read-only, counted in their `MAX_TOKENS`, its label unique among
    theirs, and deleted when they're removed. Its issuer is the admin. Removing the admin doesn't end it.
  - The address must be a user's already: a script adds the user first, with a call of its own. An admin's address is
    refused (403 on the page), the admin's own included, for which there are other choices.
  - The page shows the token once, to the admin, saying whose it is. browl sends no email, so the admin passes it on.
- **One page serves everyone.** A user sees only their own tokens, with who issued each if someone else did. An admin
  sees everyone's in one table, whose Owner column says "You", the owner's address, or "Service token", and who issued
  it if that's not the owner. They choose whose a new one is to be, and for a user's, which user, in a field under that
  choice that shows only while it's chosen. It offers the users who aren't admins and takes nothing else: a drop-down,
  which with JS is a combobox that typing filters (`static/user-picker.js`; [2.9](#29-page-layout), Search). The best
  match comes first, and Enter chooses it: the whole address, then the start of it or of a part of it (after `.`, `-`,
  `_`, `+` or `@`), then anywhere in it. So a last name and Enter is enough, and a full address always means that user.
  A user sent with another choice is ignored. An admin must make a choice: with no users left, "A user's" is disabled
  and never checked, and an admin's form sent without a choice is refused (422), not taken as a token of their own.
  The page's guard admits every user, so what only an admin may do there is checked in `TokenStore`, in the write's
  transaction; creating is refused with 403, revoking as above. What the page lists goes by the role read with the
  tokens, not the one the request arrived with. The table is served newest first; a click on a column's header sorts it
  by that column, and another reverses it (`static/sort.js`), but not on a phone, where the table has no headers.
- **Labels.** Every token has a label, and no two tokens of one owner have the same one, nor do two service tokens,
  whoever issued them. Creating a duplicate is refused with a message (409); a revoked token's label can be used again.
  The table enforces it, with two unique indexes: on owner and label, and on label alone where there's no owner, as
  SQLite counts NULL owners as different. Labels weren't always unique, so the migration added a number to an owner's
  repeated ones ("ci", "ci (2)").
- **Refusals.** On an admin route, a valid token or session without enough access gets 403, and a missing or invalid one
  401 (or, for a page, the redirect to sign in). A token is invalid if it's unknown or revoked, or its owner has no role.
  On the API's other routes, a signed-in account with no role gets 403 too. Every 401, and every 403 for want of any
  role, ends with the API access page's absolute URL, from `BASE_URL` (`browl.pages.absolute_url`), as the sign-in
  callback's is: they're made in one place (`browl.api_tokens.refused` and `forbidden`, which takes the role).
- **Logging.** Each creation and revocation is logged with who did it (an account, or the API token used), and the
  token's number, label, owner and issuer, never the token. The label is quoted with any quotes in it escaped, so it
  can't pass for another owner. `browl.logs` sets up logging for the app, whose own lines uvicorn wouldn't show from
  INFO, and for the render and search workers and the sandbox.
- **With `AUTH_DISABLED`**, everyone is an admin, and no tokens are made or revoked, whoever they're for. The API's
  token routes answer 409; its users routes work, as the users page does.
- **Not included:** self-service sign-up, tokens that expire, permissions by route, a setting that seeds users who aren't
  admins, and rate limits (2.13, JSON API, Not done).

**The API access page** _(P-75; `browl.api_access`, `api-access`; U-60, O-14)_ says how to use the API, and how to get
access:

- **It gives** the API's address, a link to its docs, how to send a token, and what the viewer does next. Someone not
  signed in asks an admin, who can add their Google account or send them a token; an account with no role, which the page
  names, asks an admin to add it, or signs in with another; a user or an admin goes to the tokens page. With
  `AUTH_DISABLED`, it says instead that the API needs no token.
- **For AI assistants** _(P-76)_, it gives the MCP endpoint's address, a command that adds it to Claude Code, a link to
  its tools' page, and, as a separate step, the two ways to give it access, signing in _(P-92)_ or a token, with which
  suits each assistant. Someone with access also gets a link to the list of their connected assistants _(P-95)_.
- **Whom to ask** is "the site's administrator", with `ACCESS_CONTACT` if it's set (2.12): an email address, as a
  `mailto:` link, or a URL. Admins' addresses are never shown. If it isn't set, the page reminds admins, and only them,
  to set it, and startup logs a warning.
- **It's public,** served even while no ontology is ready, as the API's docs are, and sent with `Cache-Control: no-store`
  and kept out of the page cache, as it depends on the viewer.
- **What leads there:** the navigation bar's "API" link, the same for everyone; the API docs' description, and the API's
  refusals (above, Refusals), by its absolute URL; the pages' refusal of an account with no role; and signing in with
  such an account.
- Asking for access through browl itself isn't included.

**Connecting an AI assistant by signing in** (U-63, P-92; `browl.oauth`, `browl.oauth_clients`, `browl.connections`).
browl is an OAuth authorization server for its own MCP endpoint, by
[MCP's authorization standard](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization). That's
apart from signing in to browl with Google: the assistant learns nothing of it.

- **Flow.** The assistant reads browl's metadata (2.13), opens `oauth/authorize` in the user's browser, gets a code back
  once the user approves, and exchanges it at `oauth/token`. Nothing needs a tool call first, so a user can sign in
  from the assistant's settings; a tool called without a token starts the same flow, by a 401.
- **Independent of the identity provider.** The code knows only who is signed in and their role (`request.state`), and
  browl's sign-in route. It treats the account as an opaque key (`AccountStore.key`), not as an email address. A test
  fails if it uses anything of a provider's.
- **Library.** Authlib applies OAuth's rules: requests, codes, PKCE, refresh tokens, `iss`. It isn't async, so it runs in
  a thread, and the assistant's document is fetched before it's called. Its hooks for saving, and for using up, a code
  or a refresh token are separate; browl does both in one transaction, in the first.
- **The approval page** always asks. It names the assistant by the host of its `client_id`, not by the name it gives
  itself, and shows where it returns to, the account, and that access is read-only. Its form is protected as the admin
  pages' are, and names the account, so switching accounts in another tab has it ask again. Only a `POST` from that form
  decides; a `GET` only asks. It's the one page without `form-action` in its policy, which browsers would apply to the
  redirect to the assistant, and to any after it.
  - Cancel returns `access_denied`. An invalid request gets a page with a link back to the assistant, not a redirect, as
    anyone can publish a document and so make browl redirect to their site.
  - An account with no role is told how to get access, before anything is fetched.
  - If the session ended before the user decided, browl has them sign in, then asks again.
- **Who an assistant is:** only [Client ID Metadata
  Documents](https://datatracker.ietf.org/doc/draft-ietf-oauth-client-id-metadata-document/); no registration. The
  `client_id` is the URL of a document that lists where the browser may return to: an `https` address, matched exactly,
  or one on the user's computer, on any port, `localhost` included, which Claude Code needs. URLs must be in the
  normalized form, so that browl and browsers agree on the host.
  - **Fetching it** could be abused to reach private servers, so browl connects only to public addresses, by the guard
    that imports use (`browl.public_network`, [2.4](#24-load-pipeline)): it looks the name up once, and connects to an
    address that it checked, so a name that changes meanwhile gains nothing. It takes only `https` on port 443, follows
    no redirects, uses no outgoing proxy, and limits the size (10 KB) and the time (5 seconds, and 1 for each address,
    so one that never answers, as where IPv6 doesn't work, leaves time for others). Only a signed-in account with a role
    gets as far. An account may cause 5 fetches a minute, and all together 30. Names are looked up in a few threads of
    their own: a lookup can't be stopped, so slow name servers could otherwise use up the threads that the whole site
    shares. A document is kept for 5 minutes.
- **Codes and tokens** are opaque random values of 256 bits each, from Python's `secrets`; OAuth asks that guessing one
  succeed with a probability of at most 2^-128 (RFC 6749 §10.10), and a random UUID, as in API tokens, has 122 random
  bits. The prefixes `browl_mcp_code_`, `browl_mcp_access_` and `browl_mcp_refresh_` make a leaked one recognizable, and
  have the JSON API refuse it without a lookup.
  - Only their SHA-256 digests are stored. For values this random, a plain, fast hash is enough: no salt or password
    hash is needed.
  - There are no JWTs, and no signing or encryption keys, so there's nothing to rotate, and ending a connection takes
    effect at once.
  - PKCE is required, with S256 only: `plain`, or no challenge, is refused.
- **Lifetimes.** A code lasts a minute and works once. An access token lasts an hour. A connection ends after 30 days
  without use, and an account's least recently used one when it has more than 100.
- **Refresh tokens are replaced at each use,** and the access token with them. Using a replaced one, or a code, again
  ends the connection, as it may have been stolen. The exception is an assistant that never got browl's answer: until a
  request uses the new access token, the refresh token before it still works, and gets another new pair in place of the
  lost one. So there's never more than one working pair, and if a thief and the assistant both use theirs, the
  connection ends. No time limit is needed. All of a connection's refresh tokens share a random part, by which an old
  one is recognized without keeping them all.
  - If browl can't record the use of an access token, e.g. as the database is locked, the request goes on. The refresh
    token before it then works until a later request's use is recorded.
  - If an assistant refreshes twice at once with one refresh token, the second answer's pair replaces the first's. If
    the assistant kept the first, its next refresh counts as reuse, so the connection ends, and the user signs in again.
    That's the price of never having two working pairs.
- **What a token gives:** reading through the MCP endpoint at the URL it was given for (RFC 8707), whatever the
  account's role. The JSON API and the admin pages refuse it. The role is read on each request, and losing it deletes
  the account's connections in the same transaction as its API tokens. There's one scope, `ontology:read`, which a
  connection gets whatever scopes the assistant names.
- **Disconnecting.** The tokens page lists connected assistants. `browl.owned_access.controls` decides who may
  disconnect one, as for tokens.
- **Where it's offered** (`browl.oauth.offers_sign_in`): not where no token is needed, nor on a site without `https`,
  unless it's on `localhost`.

### 2.12 Configuration

Defaults are set in code, and each can be overridden by an environment variable named as below (uppercase only),
validated at startup (`browl/settings.py`). Lists and mappings are given as JSON, e.g.
`LANGUAGE_RANKING='["en", "fr", "none"]'`. _(Q13)_

| Setting | Default | Notes |
| --- | --- | --- |
| `BASE_URL` | none (required) | O-2 |
| `RESERVED_PREFIX` | `_browl` | must start with `_`; O-3 |
| `NAME_PROPERTIES` | `[rdfs:label]` | ordered; O-4; proposed: a default an admin can override per ontology (O-13, P-44) |
| `ID_PROPERTIES` | `[oboInOwl:id]` (P-88) | annotation properties, sub-properties included, whose values are an entity's own IDs, by which text can mention it ([3](#later), Entity mentions in prose), e.g. RadLex's `RadLexID`; a change rebuilds the derived data. P-44 can let an admin override it per ontology |
| `LOW_CONFIDENCE_NAME_PROPERTIES` | `[oboInOwl:hasBroadSynonym, oboInOwl:hasNarrowSynonym, oboInOwl:hasRelatedSynonym]` (P-88) | annotation properties, sub-properties included, whose values often name something else than their entity: names found in text by them have a low confidence, and by default aren't looked for ([3](#later), Entity mentions in prose); applied at lookup, so a change needs no rebuild. P-44 can let an admin override it per ontology |
| `LINK_NAMES` | `true` (P-89) | whether prose on pages links the entities it mentions by name ([3](#later), Entity mentions in prose); off, only those by IRI, CURIE and ID. This and the next five are applied at lookup, so a change needs no rebuild; P-44 can let an admin override them |
| `LINK_NAME_PROPERTIES` | `[]` (P-89) | annotation properties, sub-properties included, by whose values those links by name are found; if empty, browl guesses: every property that a search reads by default (2.6), but for `LOW_CONFIDENCE_NAME_PROPERTIES`. One that a search doesn't read by default has no names to find, so it's logged, and kept for P-44 to show |
| `BLOCKED_LINK_NAME_PROPERTIES` | `[]` (P-89) | annotation properties, sub-properties included, by whose values they aren't found, whether guessed or listed; one that has no names to find is logged and kept too. Links by ID depend on `ID_PROPERTIES`, not on this |
| `LINK_STOP_WORDS` | `true` (P-89) | whether those links include names made only of stop words, such as RadLex's "with" |
| `LINK_ENTITY_TYPES` | every type but `ontology` (P-89) | the types of entity that prose links to, of `ontology`, `class`, `object_property`, `data_property`, `annotation_property` and `named_individual`; the others are as if the ontology didn't have them |
| `LINK_DEPRECATED` | `false` (P-89) | whether prose links to a deprecated entity, if a mention names no current one |
| `MENTIONS_MAX_CHARS` | `100000` (P-90) | the longest text, in characters, whose mentions the JSON API's `mentions` route ([3](#later), Entity mentions in prose, The route) and the MCP tool `find_mentions` (2.13) find; a longer one gets 413 from the route, and an error from the tool. The largest body of a request to either follows from it |
| `LANGUAGE_RANKING` | `[en]` | Untagged is the reserved entry `none`, added at the end if not listed; O-5; proposed: a default an admin can override per ontology (O-13, P-44) |
| `EXTRA_PREFIXES` | `{}` | O-11 |
| `PAGE_CACHE_SIZE` | `2000` | `0` turns the cache off; about 50 KiB of memory a page; O-10 |
| `PAGE_CACHE_MAX_MB` | `64` | The pages' bytes, bodies and headers, in MiB; about 100 MiB of memory; `0` for no byte limit; O-10 |
| `REASONER_TIMEOUT_S`, `REASONER_MAX_HEAP` | `3600`, `8g` (S-2) | O-8; ELK needs 1 GB for Uberon and 16 GB for NCBITaxon, so set `16g` for ontologies of that size |
| `CONVERSION_TIMEOUT_S`, `CONVERSION_MAX_HEAP` | `600`, `6g` (P-65) | `riot`'s limits when it converts a download to another RDF format, in the app's container (2.4, Downloads, Formats); enough for NCBITaxon but for JSON-LD |
| `PRE_CACHING_TIMEOUT_S` | `3600` (P-36) | the pre-caching stage's time limit, a load's or a rebuild's (2.4, Time limit on pre-caching) |
| `MATERIALIZE_PROPERTIES` | `[]` | object property IRIs, or CURIEs with ROBOT's default prefixes (e.g. `obo:BFO_0000050`), for which reasoning materializes `SubClassOf(C, P some D)` (2.4) |
| `RENDER_WORKERS` | `3` (P-35) | how many render workers (2.1, Isolating page work) |
| `RENDER_WAIT_S`, `RENDER_DEADLINE_S` | `1`, `3` (P-35) | the longest a panel waits for a free render worker, and then for its render |
| `RENDER_MAX_BYTES` | `4000000` (P-35) | the largest render input; a larger one gets the "too many axioms" note |
| `RDF_MAX_BYTES` | `8000000` (P-65) | the most N-Triples an entity's RDF may come to; a larger one gets 500, naming the whole ontology's download. Raise `FUSEKI_HEAP` with it (2.8, An entity's RDF) |
| `RENDER_WORKER_HEAP` | `64m` (P-35) | each render worker's JVM heap |
| `RENDER_WORKER_MAX_RSS` | `300m` (P-35) | a render worker whose RSS passes it is replaced after its render; workers settle at about 210–230 MB |
| `SEARCH_WORKERS` | one fewer than the CPUs the process may use, from `1` to `3` (P-94) | how many search workers (2.6, Any order); a CPU quota isn't seen |
| `SEARCH_WAIT_S`, `SEARCH_DEADLINE_S` | `5`, `15` (P-94) | the longest a search of several words in any order waits for a free search worker, and then may take |
| `FUSEKI_URL` | `http://fuseki:3030` | Fuseki's address on the Compose network |
| `ROBOT_JAR` | `/opt/robot/robot.jar`, where the app image installs it | used both on the app's classpath and for reasoning subprocesses. With `SANDBOX_SOCKET`, the sandbox runs the command the app builds, so this path, and `JAVA_HOME`'s Java, must exist in the sandbox's image too; the app's image has both |
| `JENA_HOME` | `/opt/jena`, where the app image installs it | Jena's command-line tools: the TDB2 loader, and `riot` to list imports and convert downloads (P-65) |
| `FUSEKI_BASE` | `/fuseki`, where the compose file mounts Fuseki's volume in the app | the loader builds each store under its `databases/`, where Fuseki opens it (2.4) |
| `DATA_DIR` | `/data` | mounted volume; O-9, [Data and persistence](#data-and-persistence) |
| `MAX_UPLOAD_BYTES` | `20000000000` (20 GB) | the largest upload accepted, decompressed; a gzipped one may be a fifth of it as sent (P-29a); A-2 |
| `SANDBOX_SOCKET` | none; the Compose deployment sets it | the tool sandbox's Unix socket (`browl.sandbox`), where ROBOT and the OFN lister run (P-30); unset, they run in the app container, and startup logs a warning |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `SEED_ADMINS` | none | required unless `AUTH_DISABLED`; O-6 |
| `ACCESS_CONTACT` | none | whom to ask for API access, on the public API access page ([2.11](#211-authentication-and-admins)): an email address, or an `http` or `https` URL without a username or password; empty is unset, and startup then logs a warning, unless `AUTH_DISABLED`; O-14 (P-75) |
| `AUTH_DISABLED` | `false` | O-7 |

**The Compose deployment**: three services, `app`, `fuseki` and `sandbox` (2.4), and a one-shot `jobs-init`, which
creates the sandbox's `outbox/` (P-64), in a project named `browl`, and four named volumes: `data` (`DATA_DIR`: job
state, admins, derived database), `jobs` (`DATA_DIR/uploads`: the current job's files, shared with the sandbox, which
writes only to its `outbox/`), `fuseki` (Fuseki's base, shared with the app's loader) and `sandbox` (the runner's
socket); what each holds and survives is in [Data and persistence](#data-and-persistence).

They're defined once, in the compose file packaged with browl (`browl/deploy/docker-compose.yml`, in the wheel and the
sdist; #240), which runs the published images (#239) tagged `BROWL_IMAGE_TAG`, else the package's version: building the
package writes it over the file's placeholder, `0.0.0` (poetry-dynamic-versioning's substitution). Only releases have
published images. The repo's `docker-compose.yml`, for development, includes that file with `docker/build.yml`, which
builds each service from source instead, under Compose's own image names (`browl-app`, …), as CI's and the release
workflow's Bake builds do. Either way the app's `.env` is the project directory's, or the file `BROWL_ENV_FILE` names.
In a clone, `--env-file` doesn't stop Compose reading that `.env` to interpolate the included file: the named file's
values win, and `.env` fills in the rest. Compose reads a few variables of its own from `.env`, not browl settings:
`BROWL_PORT`, the app's host port; `FUSEKI_HEAP` and `FUSEKI_MEM_LIMIT` (2.4); `BROWL_LOG_MAX_FILE_SIZE`,
`BROWL_LOG_MAX_FILES` and `FUSEKI_LOG_QUERIES` (2.4, Logs); and `SANDBOX_MEM_LIMIT`, the sandbox's memory limit, none
by default, which must hold `REASONER_MAX_HEAP` plus about 0.5 GiB. Upgrading a stack from before
P-30 leaves its earlier uploads on the `data` volume, hidden under the `jobs` mount; with the stack stopped (`docker
compose stop`, as removing the mount point breaks a running app's mount), remove them with `docker run --rm -v
browl_data:/old browl-app rm -rf /old/uploads` (for the Compose project `browl`).

The `browl` command (`browl/cli.py`, #241; `[project.scripts]`) runs the packaged file, so a pip or pipx install of
browl needs nothing but Docker. It imports none of the app, only click, Pydantic, the standard library, `browl.enums`,
`browl.compose_models` (what it reads of Compose's and Docker's JSON, checked by Pydantic) and `browl.routes` (the paths
it uses, from which the app's routes take theirs), so it needs none of the app's other dependencies
(#257). Before
starting anything it checks for Docker, a recent enough Compose and a running daemon, and that the images are a
release's, so they're published. A deployment is the current directory, with its `.env` (or `--env-file`'s, which the
app reads through `BROWL_ENV_FILE`) and `docker-compose.override.yml`, if any. `browl demo` is a separate stack
(`browl/deploy/demo.yml`), in a Compose project of its own, so its volumes are apart from a deployment's: on localhost
only, with authentication off (2.11) and none of a deployment's settings, and nothing restarts with Docker, so the
auth-off demo doesn't outlive a reboot. The commands and their options are in `browl/cli.py` and the operator manual
(`docs/manual/operator.md`).

**Backups** _(P-80)_. `browl backup` archives the `data`, `fuseki` and `jobs` volumes with tar, in a container, and
`browl restore` replaces their content from the archives. `jobs` holds the ready load's files, offered for download,
which the app finds by generation number alone: restored together, they're always the load's own. A backup made with the
operator manual's script up to 0.3.0 has no `jobs`, and a restore then leaves that volume as it is, and says so. Both
find the project and its volumes with `docker compose config`, and only stop and start its containers, never recreate
them, so they also work on a deployment that `make up` started with other images. As `start` creates no containers, both
first check that each service it needs has one: `docker container prune` removes `jobs-init`'s, which has always exited.
The archives are streamed to files the user owns, in a folder renamed from `….partial` once they've been read back, and
not to the container's log (`--log-driver none`). A backup fails if a service runs once the archives are written, as
when another backup has ended. SIGTERM and SIGHUP end either command as an error does: the archiver is removed, and
unless a restore has begun to delete, the services start again. Both then wait until the services they started are
healthy, as `browl up` does, and exit with an error if they aren't (#385); they poll `docker inspect`, as `start` has
`--wait` only from Compose 5.0.0. A rebuild of the derived data passes the health check, so it's no failure. A restore
reads the archives as root in the container, as those the operator manual's script makes are root's on Linux. It needs
the volumes to exist, so a mistyped project name is an error, not a new deployment.

### 2.13 URL space for the service's own pages

Everything under `/{RESERVED_PREFIX}/` (e.g. `/_browl/`):

| Path | Purpose |
| --- | --- |
| `search` | The full results page, `q=`, `match=any-order`, `type=` and `property=` (repeated), `sub_property_values=true`, `deprecated=true` or `false`, `page=`; with `suggest=1` (no `page=`), the autocomplete's fragment; both `noindex`. See [2.9](#29-page-layout), Search (P-20) |
| `tree/{hierarchy}` | Tree page, `hierarchy` one of `classes`, `object-properties`, `data-properties` and `annotation-properties` (the navigation bar links them). `open=` and `closed=` (repeated), `show=` (an entity to show and mark) and `place=` (P-78); a fragment: `node=`, `at=`, `offset=`, `show=` (marked `noindex`), also for the hierarchy column, whose `at=` gets its links, `siblings-of=` its entity's siblings, and `before=` the page before a page of them. See [2.9](#29-page-layout), Tree pages (P-18) and Hierarchy column (P-38) |
| `individuals` | _(P-48)_ The list of named individuals (U-18), `page=` and `panel=1` as on the Usage tab; "None." if the ontology has none, as a tree page has. See [2.9](#29-page-layout), Navigation bar |
| `iri?iri=…` | Fallback entity URLs (Q1b) |
| `hash?path=…&fragment=…` | The page for a hash URL's path and fragment, for the hash-IRI script ([2.3](#23-iri--url-mapping), Lookup); marked `noindex`, as its pages are at their hash URLs |
| `api-access` | _(P-75)_ How to use the JSON API and get access to it, by who's viewing ([2.11](#211-authentication-and-admins)); public |
| `api-access/tokens` | _(P-95)_ The same page as `admin/tokens` (below), with the same forms, in the API section ([2.11](#211-authentication-and-admins), Sections) |
| `mcp` | _(P-76)_ The MCP endpoint, for AI assistants (below); an API token for all but one of its tools; not in the API's docs |
| `oauth/authorize`, `oauth/token` | _(P-92)_ Connecting an AI assistant by signing in (2.11): the page where a user approves it, for accounts with a role, and the route that gives it tokens |
| `mcp-tools` | _(P-76)_ The MCP endpoint's tools, each with its description, arguments, result and an example (below); public |
| `load-progress` | The "loading" page's progress, an HTML fragment its htmx polls (below); marked `noindex`. Public, so it shows only what the page shows; a poll that finds the site would no longer serve "loading" gets `HX-Refresh`, which reloads the page (P-55) |
| `download/{version}`, `download/{version}.gz` | _(P-61)_ A version of the ontology to download (U-37): `served`, `uploaded`, `uploaded-turtle` (an OFN upload in Turtle) or `reasoned`; plain, or gzipped; with `format=`, in an RDF format, converted on request (P-65). Sent with `Content-Security-Policy: default-src 'none'; sandbox`, so a browser that shows one, such as RDF/XML, runs nothing in it (P-65). Public, with no token, like the home page, and in the API's docs; 404 with JSON `{"detail": …}` for a version the load doesn't have, or whose file is gone. Streamed from the jobs volume, with an `ETag` from the file's SHA-256, `Last-Modified` from the load time, 304 Not Modified for a matching `If-None-Match` or `If-Modified-Since`, `HEAD`, and ranges where the file is on disk. See [2.4](#24-load-pipeline), Downloads |
| `rdf?iri=…&format=…` | _(P-65)_ An entity's RDF to download (U-23), `format` one of `ttl` (the default), `rdfxml`, `nt` and `jsonld`, which alone chooses it (`Accept` is ignored); gzipped for a client that accepts gzip; public, and in the API's docs, like the downloads, with their `Content-Security-Policy`. See [2.8](#28-entity-pages), An entity's RDF |
| `usage-count?iri=…` | An entity's Usage tab label with its count, "Usage (128)", which its page fetches once it renders ([2.8](#28-entity-pages)); marked `noindex`; a 404 for an IRI with no entity (P-27b) |
| `static/…` | CSS, htmx, hash-IRI script, page-tabs, tree and search-box scripts; pages link them versioned by content, `?v=…`, kept for good, and revalidated without it ([2.9](#29-page-layout), Static files) |
| `admin/…` | Upload, status, users, tokens and connections, sign-in and sign-out |
| `admin/sign-in?next=…`, `admin/oidc-callback`, `admin/sign-out` | Sign-in with Google, Google's redirect back, and sign-out (a POST): the admin routes anyone may use ([2.11](#211-authentication-and-admins), P-22) |
| `admin/upload` | The upload form (A-2, A-3) and the load job's status. The form is parsed as it streams in, the file written straight to the jobs volume, never held whole in memory or spooled to a temporary file; its reasoner field must come before its file. The job is claimed only once the file's name has been checked and its first 8 KiB found to look like the syntax the name says, so a malformed request or a mislabelled, OWL/XML or non-gzip compressed file leaves the served ontology alone; a gzipped file's start is decompressed for the check (P-29a). A post a browser sent from another site's page (by `Sec-Fetch-Site`) is refused, against CSRF (P-6). While uploads have to wait, a post (e.g. from a page loaded earlier) is refused with a 409 that says why. A client that accepts JSON and not HTML, such as the `browl` command (#241), gets a refused upload's reason as JSON, `{"detail": …}`, with the same status, and an accepted one's redirect with its load's number, `{"generation": …}`. The page's controls and updates are described below |
| `admin/status` | The load job's outcome (running, ready, failed or canceled), start time and elapsed time. A stepper: a box per stage, each the same width, colored by its state (done, running, not started, failed, or skipped, as reasoning is without a reasoner), with an icon, the state's label, a tooltip saying what the stage does (`browl.job_view.STAGE_LABELS`), the reasoner's name under reasoning's, and how long the stage took, or the current one's time so far (P-31). Below it, a details panel for the running stage: its label and time so far, what it's doing (`detail`, and the IRI it's on, `detail_iri`), and a progress bar when it can tell how far it has got (P-31). Then the failure's reason, the uploaded file (name, syntax, size), the triple count and the imports, collapsed unless one was dropped (A-5, A-6); and once the job has ended, "After publishing": a panel for each background build still running, such as the usage table's (P-27c), with its time so far and progress, or a line saying it failed (P-31) or was canceled. A Cancel button for the running load or rebuild (beside Upload on the upload page), or else a background build, which asks first (P-36; 2.4, Canceling); none while an ended job is only being finished. A canceled job has a pill and a stage box of its own, in neutral colors. An HTML fragment for htmx requests (`HX-Request`), which polls itself while a job runs, and then until uploads can start again, with a line saying what's being deleted (2.4, Replacing the served load) (a poll that finds that over gets `HX-Redirect` to a fresh GET of the page it's on, the upload page if `HX-Current-URL` has its path, else the status page; `static/job-status.js` then stops the polls, as a later poll's redirect would abort the fresh page's navigation, #203; the upload page is updated in place instead, below), and while a background build runs, with `?background`, or while the upload page sends its form, with `?uploading`, neither of which gets a redirect; else a page, which polls the same way, or refreshes itself as long if JS is off (P-5). When the site serves another load than the latest, as while one runs, or once one failed or was canceled, that load is shown below it, under a heading that says until when it's served: its start, times, stepper, file, triples and imports, and "After publishing", which is about it. On a phone, its stepper is a plain list. What's open or closed in the status, such as its imports or a help box, stays so as polls replace it. If the site serves none, a line says so (P-86, P-36). A client that accepts JSON and not HTML gets the latest job's `generation`, `stage`, `running`, `failed_stage` and `reason`, and the `served_generation` (null if none can be served), with which `browl demo` waits for the load it started (P-86) |
| `admin/cancel` | _(P-36)_ A POST from the status's Cancel button, with what it was shown for (`kind`, `generation`, `stays_available`; 2.4, Canceling). With JS, htmx sends it, and swaps in the status, so the upload page keeps the file chosen; a refusal's reason goes outside the status, whose polls would remove it. Without JS, it's sent without asking, as Remove is, and redirects to the status page, or gets it as a 409 with the reason |
| `admin/users` | _(P-23, P-72)_ Everyone with a role ([2.11](#211-authentication-and-admins)): a form to add a user, as an admin or not, and a list of them, each but a seed admin with buttons to change their role (a POST to `admin/users/role`) and to remove them (a POST to `admin/users/remove`) |
| `admin/tokens` | _(P-33, P-72, P-73)_ For every user, not only admins: their own API tokens, or for an admin, everyone's ([2.11](#211-authentication-and-admins)). It has a form to create one, for an admin also for a user or a service, which the response shows once, and a list of them, with each one's type and when it was created and last used, and Revoke on those the viewer controls (a POST to `admin/tokens/revoke`, which asks first, as Remove on the users page does). Below it are the connected AI assistants, each with Disconnect likewise (a POST to `admin/tokens/disconnect`) _(P-92)_. With `AUTH_DISABLED`, a token could have no owner or issuer, so none is made |
| `admin/docs`, `admin/openapi.json` | FastAPI's API docs (Swagger UI only, no ReDoc), as admin routes, so admin sign-in covers them; moved from FastAPI's default root paths, where they would shadow ontology entities. Swagger UI loads its assets from a CDN at an exact pinned version: an accepted exception to the no-CDN rule ([2.2](#22-libraries-and-components)), for admin pages and the public API docs, `api/v1/docs`, only, checked by Subresource Integrity (P-5, P-33) |
| `api/v1/…` | JSON API (U-42, P-33), below |
| `health` | Liveness check for the container; also reports whether Fuseki answers |

**The upload page** (P-31, P-86) follows the [coding standard](CODING-STANDARDS.md#front-end) for controls that can't act:

- **When uploads wait:** while a job runs, or what it no longer needs is being deleted (2.4, Replacing the served load).
  With JS, only the Upload button is blocked, so the next upload can be prepared meanwhile. Without JS, the whole form
  is disabled.
- **The notice:** yellow, saying "Load in progress" or "Load finishing", or with JS, while the form is being sent,
  "Uploading - stay on this page", with the reason in its help box. It's beside the heading, or on a phone, where there
  may not be room, below it, in a space always kept for the longest notice, so it moves nothing whatever the fonts.
- **Updates in place:** with JS, the page isn't loaded anew when what uploads wait for changes, or once they can start,
  as that would lose the file chosen. `static/upload.js` fetches a fresh copy, and takes from it the notice, the status,
  and the ontology's name in the header and title.
- **Sending the form:** with JS, `static/upload.js` sends it from the page (an `XMLHttpRequest`, for its upload
  progress; htmx's swaps don't fit a response that's a redirect or a whole refusal page). Under the form are a progress
  bar and the bytes sent of the file's size. The Upload button is blocked from the click until the response, so a large
  upload can't be sent twice: a second post would be refused, and the browser would abandon the first. The response's
  redirect is then followed, as by the plain form; a refused upload's page takes the place of the page's content,
  polling while a job runs. Without JS (U-17), the plain form posts.
- **Cancel** (P-36) is beside Upload while the status has a form to cancel a load or rebuild, whoever started it: that
  form is hidden on this page, and the button is its submit button (`form="cancel-job"`), so the form's fields and
  question are always the server's latest. `static/upload.js` shows or hides the button as each poll replaces the form.
  Its place is kept, so it moves nothing; on a narrow phone with a large font, that's a line of its own. It's no submit
  button of the upload form, so Enter there never cancels. Why nothing was canceled shows beside it, until the next
  Cancel is answered or upload is sent. If a load was still running, it goes once that load ends; if not, once a poll
  shows another load running.
- **Pressing Cancel as a poll comes** (P-36): a click counts only if the button pressed is still there on release. So
  while a control in the status is pressed, a poll's response isn't swapped in (`static/job-status.js`). The script
  follows the press by its events, as in Safari a button pressed just as it replaces another can stop matching `:active`
  while still held (#397). In Safari, its text has to be the same node too, so the button beside Upload is changed only
  if its label is.
- **The status while sending** (P-36): it shows the upload's job, so Cancel is offered as for the rest of the load. The
  script has it poll `admin/status` with `?uploading`, whose responses go on polling so and never redirect, so a poll
  that finds the job ended can't update the page and lose why the upload was refused. Until the job starts, once the
  server has read the form's first part, the status shows the latest load.
  - **Canceled on the page:** once the server accepts, the script stops sending. The file and options stay in the form,
    and the status says it was canceled. The upload's own response waits for the Cancel's, so it's not also shown as
    refused.
  - **Canceled from elsewhere,** or refused for another reason: a poll gives the reason (`data-refused`), if the
    response hasn't yet, and the script stops sending. It counts only for a load that a poll has shown running, as the
    status may still show an earlier upload's cancel.
- **The option to stop serving** the current ontology during the load (`stop_serving`, before the file too; 2.4,
  Replacing the served load): a checkbox, off by default. A help control beside it says what that costs, as always
  showing it was too noisy: a small raised "?" (`help.html`) in a purple of its own (`--help`), a `<details>` whose box
  closes as the entity header's do (2.8). Only the checkbox itself ticks it, not its text, so the text can be copied.

While there's no ontology the site can serve (2.4, Replacing the served load), every other URL (the ontology's pages,
the other routes above, and paths nothing serves) gets the "loading" page if a load job runs, else the "not available"
page (U-16). With one, every URL is served as usual, whatever the latest job does. `health`, `static/…`, `admin/…`,
`load-progress`, `api-access/…`, and the API's `info`, docs and `users` routes are exempt. Both pages are 503 Service
Unavailable with `Cache-Control: no-store`, so crawlers and caches treat the outage as temporary and keep the URLs. The
loading page adds `Retry-After`, and at the same interval htmx polls `load-progress` for its progress, swapping it in
place. Once a poll finds the site would no longer serve "loading" (no job runs, or the served load's derived database is
current), the page reloads, as the admin status does, and `static/job-status.js` stops the polls (#203); while the site
still would, as when another worker's rebuild hasn't started yet, or the job state can't be read, the polls go on
without reloading. The reload is a GET of the page's URL (`location.replace`), so a POST the gate answered with the page
isn't sent again; a URL with a fragment, which that would only scroll, reloads instead: browl's forms post to no
fragment, so its page came by a GET. Without JS (U-17), a meta refresh in `<noscript>` reloads the page at that interval
instead: a timed refresh for everyone would fail WCAG 2.2.1, Timing Adjustable (P-55). While a job runs, the page also
shows the load's progress, as the admin status does (the stepper, and the running stage's details), without the uploaded
file, the imports, the IRI a stage is on or a failure's reason, or none if it can't read the job state (P-31). Neither
page says why the site is unavailable; the failure reason is shown only on the admin status (P-5).

Pages link to the service's own routes by root-relative paths, never by URLs built from the request's scheme and
`Host`, which a proxy may change and a client may forge (P-5). Its redirects are root-relative too, but for sign-in's to
Google, and FastAPI's own of a path with a slash too many or too few at its end, whose URL FastAPI builds from the
request. The app gets plain HTTP from its proxy, so a middleware (`browl.pages.SiteScheme`) gives each request to
`BASE_URL`'s host its scheme; else that redirect would have a client send its API token unencrypted. Its host is still
the request's, so the proxy should pass on `Host` _(P-76)_.

**JSON API** (U-42, P-33). Read-only routes under `api/v1/` that return, as JSON, the same data the HTML pages show,
from the same functions ([2.8](#28-entity-pages), "Panel data apart from its HTML"), and the entity lists (P-60, below),
which the Advanced search page shows without datatypes (2.9); and admin-only routes: `api/v1/users` and
`api/v1/users/tokens` manage users and their tokens (P-73, below), `GET api/v1/caches` reports the in-process caches'
statistics, and `DELETE api/v1/caches` clears the page cache and P-35's failure record (2.10). Each takes an admin's
session, refused from another site's page (`Sec-Fetch-Site`) like the other admin POSTs (2.11), or a read/write API
token, which only an admin can have (`browl.api_tokens.require_admin_access`). An entity is named by its IRI in the
query string, as in `iri?iri=…`, so hash IRIs and IRIs that share a URL need no special handling. The version in the
path leaves room for incompatible changes, such as relation trees (U-38) changing what parents and children mean.

| Path | Returns | Access |
| --- | --- | --- |
| `api/v1/info` | browl's name and version (`browl.__version__`) | Public |
| `api/v1/ontology` | The home page's metadata (U-1), with the versions to download and their links (U-37); its `entity_counts` count the datatypes too (P-60) | Public |
| `api/v1/docs`, `api/v1/openapi.json` | Swagger UI and the OpenAPI schema of the `api/v1/` routes only | Public |
| `api/v1/entity?iri=…` | The page header: IRI, CURIE, display name, entity types, equivalent entities | API |
| `api/v1/entity/annotations?iri=…` | The annotations panel, grouped by property, with axiom annotations (P-49) | API |
| `api/v1/entity/axioms?iri=…` | The logical-axioms panel, grouped by kind (SubClass Of, Equivalent To, …), and an individual's property assertions (P-47) | API |
| `api/v1/entity/parents?iri=…&hierarchy=…` | Direct parents in a hierarchy, with child and descendant counts (U-7); capped at `MAX_ANCESTORS`, unpaged | API |
| `api/v1/entity/children?iri=…&hierarchy=…` | One page of direct children in a hierarchy, with their counts | API |
| `api/v1/tree/{hierarchy}/roots` | One page of a hierarchy's roots, with their counts | API |
| `api/v1/entity/usage?iri=…` | One page of the Usage tab (U-26), by subject, each with the axioms of its first `PAGE_USAGES` usages | API |
| `api/v1/entity/usage/subject?iri=…&subject=…` | One page of one subject's usages of the entity, or without `subject`, of those with no single subject (P-79) | API |
| `api/v1/class/individuals?iri=…` | One page of a class's Individuals tab (U-18) | API |
| `api/v1/individual/types?iri=…` | An individual's direct named types, as its hierarchy column reads them (P-47) | API |
| `api/v1/entities` | One page of the list of every entity, or with `type=`, `q=` and `deprecated=`, of some of them (P-60), below | API |
| `api/v1/classes`, `api/v1/object-properties`, `api/v1/data-properties`, `api/v1/annotation-properties`, `api/v1/datatypes`, `api/v1/individuals` | The same as `api/v1/entities`, with the type fixed (P-60) | API |
| `api/v1/search?q=…` | One page of search results (U-10), below | API |
| `api/v1/search/properties` | The properties `property=` accepts in the served ontology (P-82), below | API |
| `POST api/v1/mentions` | The entities that a text mentions, given in the body (P-90; [3](#later), Entity mentions in prose, The route) | API |
| `GET api/v1/users` | The users who aren't admins, by email address (P-73) | Admin |
| `POST api/v1/users` | The user added (201), from the body's `email` | Admin |
| `DELETE api/v1/users?email=…` | Nothing (204): removes the user, and deletes their tokens | Admin |
| `GET api/v1/users/tokens?email=…` | The user's tokens, newest first, without the tokens themselves | Admin |
| `POST api/v1/users/tokens` | The read-only token created (201), this once, from the body's `email` and `label` | Admin |
| `DELETE api/v1/users/tokens?id=…` | Nothing (204): revokes a user's token, by its number | Admin |
| `GET api/v1/caches` | The in-process caches' statistics, by kind (`kind`): hits, misses, maxsize and size of the page cache and each cached function, and the page cache's byte limits, bytes, rejected pages and largest page (2.10) | Admin |
| `DELETE api/v1/caches` | Nothing (204): clears the page cache and the render failure record (P-35) | Admin |

Settled in P-33:

- **Hierarchies.** `hierarchy=` takes a tree page's slug (`classes`, `object-properties`, `data-properties`,
  `annotation-properties`), as the schema's `Hierarchy` enum lists them; relation trees (U-38) will add slugs from
  O-12's configuration, so `Hierarchy` must then be built from it, or become a pattern, and a response then also
  names the tree's property by IRI. Left out, it's the hierarchy of the entity's type; an IRI with types in more than
  one hierarchy (punning) gets 400, listing them. A node of an equivalence group lists more of its members than a tree's
  label (`MAX_GROUP_NAMES`): up to `MAX_NODE_EQUIVALENTS` (100), with their count (`equivalent_count`) and whether some
  are left out (`more_equivalents`), as a group has no bound and a page holds up to 1,000 nodes. A class's children are
  its subclasses; its members, and an individual's types, have their own routes. Later: several hierarchies in one
  request, and, for relation trees, where an edge came from (`SubClassOf(P some D)` or an equivalence definition), an
  optional field the models can gain without breaking.
- **Paging.** Paged routes take a 1-based `page=` and `page_size=`, which defaults to the HTML page's size (but Usage's
  and the entity lists') and may not exceed a per-route maximum (400 if it does, not a smaller page): children and roots
  500 (`CHILD_PAGE`), up to 1,000; Usage 25 subjects (`USAGE_PAGE`), up to 100; a class's individuals 50
  (`PAGE_MEMBERS`), up to 500; the entity lists 100 (`LIST_PAGE`), up to 1,000; search 50, up to 100 (search's
  `MAX_LIMIT`). Every page has one envelope: `page`, `page_size`, `total`, `total_exact` and `items`. `total_exact` is
  false where the count stops early: search counts at most `MAX_COUNT` results and pages no deeper than `MAX_OFFSET`.
  Responses aren't cached: each page is a few indexed SQLite reads; an entity list's skips the matches before it (2.5,
  Entity lists). The exception is Usage of a heavily used entity while the usage table is built, which is brief (measure
  later if it matters).
- **Entity lists** _(P-60)_, from `list_index` ([2.5](#25-derived-data-pre-caching), Entity lists). A list isn't a
  search: it's in name order, then by IRI, not ranked, and pages to the end.
  - **Parameters.** `type=` (repeated; all types if none), which a type's own route fixes and so doesn't take; `q=`,
    which keeps the entities whose name, or a later word in it, starts with the text, normalized as search normalizes it
    (2.6); `deprecated=true|false`, either if left out; `page=` and `page_size=`. Any other parameter is refused (400),
    not ignored, as a misspelled filter would list everything. So is a `q` that's blank once normalized.
  - **The total is always exact,** whatever the filters, and is read with the page.
  - **An item** has the entity's IRI, name, `href`, CURIE, types, and whether it's deprecated or undeclared (U-55). An
    IRI of several types is one item, with all of them, in the list of each. Only a named individual, on whichever route
    lists it, also has `class_types`, its first `MAX_MEMBER_TYPES` (5) named classes, and `more_class_types`, how many
    more it has: other entities' items don't have the fields, rather than nulls (`ListedIndividual`, `ListedEntity`).
  - **Listed** are the declared entities, datatypes too, and the annotation properties used without a declaration. A
    datatype has no page (U-52), so its `href` is null unless its IRI has one as another type.
  - **Datatypes are those declared in the ontology as served,** here and in `entity_counts`. ROBOT's output declares
    every datatype used, such as `xsd:date`, so after a reasoning run, or an OFN upload, those are listed and counted
    too.
  - **`entity_counts`** of the `ontology` route gives each type's total without listing anything. The datatypes' count,
    which the home page leaves out, is `list_total`'s, as `datatypes`' total is; the others are the home page's, from
    `type_count`. They equal their routes' totals but for annotation properties: `annotation-properties` lists and
    counts the undeclared ones too, which `entity_counts` leaves out, but for the used built-ins (U-55). A type with none
    has no key.
  - `individuals` was a list of its own until P-60, with the class types in `types` and `more_types`, as
    `class/individuals` still has them.
- **Axioms.** An axiom is `browl.owl`'s own node for its kind (`SubClassOf`, `DisjointClasses`, …), served as
  `browl.owl.AnyAxiom`, a union discriminated by `type`, so the OpenAPI schema documents each kind and every
  expression within it. Each carries its structure (its roles, such as `sub` and `super`, as nested expression trees),
  its annotations (P-49) and its whole Manchester syntax, with full IRIs (`manchester`). A response that holds axioms
  has one map from each IRI they mention to its display name and page (`entities`, below). Other representations
  (e.g. OBOGraphs JSON) can be added later as further fields, without changing these.
- **Search.** `match=exact|phrase|any-order`, default `exact`: a result's value is the whole query (after normalization,
  so case-insensitively), on any searched property, so "chest" matches an entity whose synonym is "Chest", not one
  labeled "chest wall", or the query is the entity's CURIE or IRI (2.6, CURIEs and IRIs), which comes first; `phrase`
  adds prefix matches, whose last word may be partly typed, CURIEs that start with the query, and CURIEs whose local
  part or prefix does, as the web search shows; `any-order` finds the query's words in any order, each complete (2.6,
  Any order), and more than 10 are refused (400) _(P-94)_; if the search workers are busy for too long, or the search
  takes too long, the answer is 503, with `Retry-After`. `all`, `phrase`'s name up to 0.4.0, is still accepted, as
  deprecated. `type=` and `property=` (repeated, at most `MAX_SEARCH_PROPERTIES`, 100, else 400) filter as in U-10, and
  with no `property=` the same properties are searched as by the web search. `deprecated=true|false` filters as on the
  entity lists (U-57). `q=` is required: `entities` lists entities without text. Any other parameter is refused (400),
  as on the entity lists _(P-84)_. Each result gives the entity, with its CURIE and whether it's undeclared (U-55), the
  value matched, the property it matched through (IRI and display name, e.g. `rdfs:label`, exact synonym; none for a
  CURIE or IRI), what it matched by (`matched_by`: `value`, `curie` or `iri`) and whether the match is exact. No
  autocomplete route.
- **Searchable properties** _(P-82)_. `search/properties` lists the properties `property=` accepts, each with its IRI,
  its name as in search's results, whether it's searched by default, and its own and its sub-properties' value counts.
  The ones with values are those the Advanced search page offers, in its order, from the same function
  (`browl.search_page.property_choices`). `by_default=` lists only those that are, or aren't, searched by default. It's
  a plain list, as an ontology has few. An unknown parameter is a 400, as on the entity lists.
  - **Without values:** `include_empty=true` adds the ontology's annotation properties that have no text on an entity,
    nor do their sub-properties (`empty_choices`). They're unused, or their values are IRIs or dates, or on axioms.
    `search` accepts these too, though the web search doesn't. It finds no values of them, but an entity's CURIE or IRI
    still matches (2.6).
  - **Neither listed nor accepted:** a prose property, until P-46, and a built-in label or synonym property that isn't
    in the ontology.
  - **Not in `openapi.json`:** the properties depend on the ontology, so they're data, and the schema is the same for
    every ontology.
- **Access.** The routes marked API require an API token (`Authorization: Bearer …`) or the session cookie of
  a user, admin or not (for Swagger UI's "Try it out" on the same site); a token is valid while it's unrevoked and its
  owner, unless it's a service token, has a role ([2.11](#211-authentication-and-admins)). Without either, 401 with a
  JSON body; with the session of an account with no role, or on an admin route with a read-only token or the session of
  a user who isn't an admin, 403. What they say: [2.11](#211-authentication-and-admins), Refusals.
- **Managing users and their tokens** _(P-73)_, for scripts.
  - **Only users who aren't admins.** A leaked read/write token mustn't give anyone admin access, or lock admins out. So
    the routes call the store's methods that can't do so, rather than checking first: `AccountStore.add_user` takes no
    role, `remove_user`, `TokenStore.users_tokens` and `revoke_users_token` refuse an address or owner that isn't a
    user's, and `create_for` takes no type. A write's check is in its transaction. A body with any other field, such as
    `role` or `type`, is refused (400), not ignored.
  - **Refusals.** An admin's address is answered as one with no access is: 404, "isn't a user's address". So are an
    admin's and a service's token numbers, as one never used is. Adding an address that has access already, as a user or
    an admin, gets 409, as do a repeated label and a user's token over `MAX_TOKENS`.
  - A user's token lists its issuer, so an admin's address can show there. The list of users leaves out who added each.
  - **Addresses are in the query string**, as IRIs are, or in a POST's JSON body, never in the path: an address may hold
    a `/`, which even escaped would split a path. A `+` in a query string must be written `%2B`. Left as it is, it's a
    space, which no address has, so the request gets 400, with that advice, rather than acting on another user.
    Addresses match in any form (`canonical_email`).
  - Access is checked before the address or number is looked at, so the 401 or 403 doesn't tell whether it's a user's.
  - Successful answers are sent with `Cache-Control: no-store`, as every admin route's are, from the router. A body
    over 4 KiB gets 413, whoever sends it.
  - The site gate lets these routes through, as it does the admin pages: users can be managed with no ontology loaded.
- **CORS.** `api/v1/` responses send `Access-Control-Allow-Origin: *` without credentials, so a page on another site
  can call the public routes, and the others with a token; a session cookie is never sent cross-origin. With
  `AUTH_DISABLED`, when no route needs a token, they send no CORS headers, and preflights aren't approved (2.11).
  Preflights approve only `GET`, and only `POST` for `mentions`, which just reads, so another site's page can't change
  users, tokens or the caches, even with a token. `Access-Control-Expose-Headers` lets its script read `Retry-After`.
- **Errors and availability.** Errors are JSON (FastAPI's `{"detail": …}`): an unknown IRI is 404, a bad parameter 400,
  with the first 20 errors at most (`MAX_BAD_PARAMETERS`; one body could otherwise get a response of 100 MB), each one's
  type, place and message but not the input, which JSON can't always carry back, and an unexpected error 500, without
  its details, with the CORS header too (`browl.api.server_error`, which Starlette calls outside the
  middleware). Failing to record a token's last use is logged, not an error. While no ontology is ready, the site gate
  (above) answers `api/v1/` routes, but `info`, the docs and `users`, with 503 and a JSON body, with `Retry-After` while
  a load runs, rather than the "loading" page.
- **Docs.** `api/v1/docs` is public. Swagger UI loads its assets from a CDN at an exact pinned version, as
  `admin/docs` does; the CDN exception ([2.2](#22-libraries-and-components)) widens to this page. Both pages are
  browl's own template (`browl.swagger_ui`; FastAPI's `get_swagger_ui_html` can't add attributes), which loads the
  two files with Subresource Integrity (`integrity="sha384-…"`, `crossorigin="anonymous"`), so a file changed on the
  CDN doesn't run, same-origin, on a page an admin may be signed in to. The hashes are kept by version
  (`SWAGGER_UI_INTEGRITY`), and a test fails if the pinned version has none. The pages stay exempt from the pages'
  policy, for their inline init script. `admin/docs` keeps documenting every route. Both schemas name the unions
  `AnyAxiom`, `ClassExpression` and `DataRange` as schemas of their own (`browl.api_models.named_unions`): written out
  in full at each use, as Pydantic writes them, class expressions refer to each other directly, and Swagger UI, which
  inlines an operation's schemas when it's opened, froze on `entity/axioms` and `entity/usage` (a test bounds how many
  schemas each operation inlines to). A small Swagger UI plugin in the template names a union's members by their
  titles in a field's one-line type, `array<(SubClassOf | EquivalentClasses | …)>` rather than
  `array<(object | object | …)>`, by wrapping the hook that hands the JSON Schema views their `getType`; Swagger UI
  comes from the CDN, so the plugin was checked by hand in a browser, not by the offline browser tests. The schemas
  are described from the docstrings (`browl.documented`, with `docstring-parser`): a schema's description is its
  class's docstring but its sections, and each property's is its `Attributes:` entry, looked up along the class's
  bases, nearest first, unless the field has one of its own. They're set as the schema is generated, by a
  `__get_pydantic_json_schema__` hook that the models (`browl.owl.Node` among them), enums and dataclasses mix in, or,
  for a class in a module the build keys cover, an annotation (`Described`); `__doc__` is unchanged. References meant
  for developers (a Python name in backticks, a DESIGN.md section, an issue) are taken out, and a test checks that
  every property is described and none of them are left.
- **Built** _(P-33)_. The routes are `browl.api`, their models `browl.api_models`, but for the axioms', which are
  `browl.owl`'s (a snapshot test, `tests/data/api-openapi.json`, makes a change to the schema deliberate); they call the
  pages' own reads (`read_annotations_panel` and `read_axioms_panel` read the Overview's panels apart, `read_children`
  and `read_nodes` take a larger `group_names`, `read_usage_tab` and `read_member_page` a page size, `read_usage_tab`
  also `per_subject` to page by subject, or `only` for one subject's usages, `SearchQuery.match` can stop before the
  prefix matches). Details settled while building:
  - A `curie` field's schema has a pattern and examples (`browl.rdf.Curie`), as JSON Schema has no format for CURIEs.
    The pattern can't tell one from an IRI, and checks what follows the colon only for the characters Turtle allows, as
    results' IRIs are checked (2.4, "IRIs"). Parameters named `iri` take only full IRIs; search's `q` takes CURIEs too.
  - A page past the last is 404 (page 1 always exists, empty if there's nothing); for search, while its total is
    exact. `page` is at most 10⁹.
  - The Usage page is paged by subject: its `items` are the usages by subject, as the tab groups them, the usages with
    no single subject as one, and `page_size` and `total` count them; `usages` gives the entity's count, as the tab's
    label. A group lists the axioms of its subject's first `PAGE_USAGES` (50) usages, and says how many it has in all
    (`usages`), and whether that's more than it lists (`more`), so a page holds at most 100 × 50; a page of such
    subjects can be too large to give (500), when a smaller `page_size` helps. That's the Usage tab's caps on a page's
    fragments (2.8: 64 MiB, 5,000 IRIs, 2,000 axiom annotations); the annotations bind first, on `hasDbXref`'s pages,
    whose usages are axiom annotations. No page of Uberon, HPO or NCBITaxon comes near: at 100 subjects, the most were
    1,389 annotations (Uberon's `hasDbXref`, 1,537 usages), 322 IRIs and 1.1 MB, every page of Uberon and HPO measured
    and NCBITaxon's largest; at 25, 443 annotations. From the usage table, a page is one range of `usage_subject` and a
    capped range of `usage` per subject, or one range of `usage` where each subject has one usage (2.5); before it's
    built, the stream is grouped as the tab's is. The HTML tab still pages by usage. A heavily used entity's usages
    waiting for the usage table get 503 with `Retry-After` (the tab's poll interval); usages or an individual's types
    that can't be read get 500, as do an entity's usages too many to stream when the usage table's build failed or was
    canceled, saying that the table isn't available. The annotations and axioms panels report theirs as the page does:
    no groups, with `too_many` or a reason annotations were left out.
  - One subject's usages have a route of their own, `entity/usage/subject` _(P-79)_, not a `subject` parameter on
    `entity/usage`, so what a page counts doesn't depend on a parameter: here `page_size` (`PAGE_USAGES` by default, at
    most 500) and `total` count the subject's usages, as the RDF states them. An axiom stated twice with blank nodes,
    such as a subclass axiom with a restriction, is two usages but one OWL axiom, so a page that has both gives it once,
    as the tab and `entity/usage` do, and a client goes by `total` to find the last page. They're in the tab's order, so
    by default page 1 has the axioms `entity/usage` gives, and the next pages the rest. Without `subject`, they're the
    usages with no single subject, so an unknown parameter is refused (400), lest a misspelled `subject` get those. A
    subject that doesn't use the entity, whether or not it's an entity itself, has an empty page 1, not a 404. The usage
    table has no index by subject, which would grow its file for this route alone. A subject's run is found by a binary
    search instead, since an entity's subjects are numbered in the tab's order: each step reads one subject's first
    usage, and its name from the derived database, to compare by the key the stream is sorted by
    (`browl.usages.subject_orders`). That's about 22 steps for 3 M subjects; the page is then one range of `usage`.
    Before the table is built, the entity's stream is filtered by subject, and the 503 and 500 are as for
    `entity/usage`, by the entity's count.
  - Every enumerated value the API's own fields give or take is in lower case, its words joined by dashes
    (`object-property`, `sub-class-of`), from the API's own enums (`browl.api_models`), which spell the pages' member
    for member, so `EntityType`'s stored values (`object_property`), and with them the derived database and the pages'
    URLs and parameters, don't change.
  - Inside an axiom, or an axiom annotation (`browl.owl.Annotation`, in the annotations panel too), values keep OWL's
    spelling: its `type` is its OWL 2 functional-syntax name (`SubClassOf`), as are the `type`s of the nodes within it
    (`Annotation`, `Literal`), and an entity's `kind` is OWL's (`Class`, `AnnotationProperty`). An `OtherAxiom` has
    `axiom_type`, the OWLAPI's name, and `functional`, its functional syntax. The frame's text for a line (what follows
    the section's keyword) isn't served: a client has the whole `manchester` and the structure. A section has each
    stated axiom once, with exactly its own annotations, in the frame's order: an n-ary one, which the frame shows on a
    line per other member, once; and each of the axioms the frame merges into one line, those that differ only in
    annotations, or under Equivalent To and Same As state the same equivalent, whose line shows the annotations of all
    (`FrameLine.stated`). An equivalent class only the equivalence group implies, which no axiom states, is an IRI in
    the Equivalent To section's `implied_equivalents`.
  - Whatever mentions IRIs names them in one map per response, `entities`: the axioms panel (its axioms, their
    annotations and implied equivalents), a Usage page's axioms, and the annotations panel (`AnnotationsPanel`, one
    model and shape for `entity/annotations` and the `ontology` route's `annotations`), each from IRI to `{name, href}`
    (`EntityRef`): the name the pages show (a display name; for an IRI with no page, a standard vocabulary's prefixed
    name, `rdfs:label`, else the IRI) and the page's root-relative link, null if it has none here. Objects that are
    themselves an entity (the header, tree nodes, individuals, search results) keep their own `href`.
  - The header's equivalents are the class's equivalence group's other members, up to `MAX_EQUIVALENTS`, as the
    Overview shows them.
  - `hierarchy=` naming a hierarchy the IRI isn't in, or none for an IRI in no hierarchy (an individual), is 400; an
    unknown slug, for `hierarchy=` or in `tree/{hierarchy}/roots`, is a bad parameter (400), as the schema's enum
    says.
  - Search takes `values=direct`, for what the web search does without `sub_property_values=true`; a result's property
    is named as the web search's filter labels it; the first page lists the matching common values (§2.6) in `common`,
    each with how many entities of each type have it, `type_counts` (not `entities`, the IRI map above).
  - A bad parameter is 400 on the API only, as the API's other refusals are; elsewhere FastAPI's 422 stands. The
    schemas say so: the API's routes document 400, in either shape (FastAPI's list of validation errors, or the
    route's message), not FastAPI's 422 (`browl.api_models.bad_parameters_as_400`). 401 sends
    `WWW-Authenticate: Bearer`.
    CORS preflights allow `GET` (and `POST` for `mentions`, P-90) and the `Authorization` header.
- **Not done.** Entity URLs don't answer `Accept: application/json`: their content negotiation offers only RDF formats
  (U-23, P-65), and JSON stays at the API's own URLs, which name entities by IRI, hash IRIs too. browl
  has no rate limits of its own, and none are planned _(P-72)_: an operator who needs them sets them upstream, in the
  reverse proxy or ingress. The page cache (P-21) doesn't keep JSON responses.
- **Version.** `api/v1/info` reports `browl.__version__`, which poetry-dynamic-versioning sets from git: a release's
  tag, or between releases a development version that sorts after it, so a build between releases is told apart from
  the release. `make up` gives the app's image the same version; a plain `docker compose up` reports `0.0.0+unknown`
  (#238; [`CODING-STANDARDS.md`](CODING-STANDARDS.md#versions), which also covers releasing, #239).

### 2.14 Risks

| Risk | Mitigation |
| --- | --- |
| Fuseki needs too much memory while serving the largest ontologies | Measured by P-3 and S-6: NCBITaxon needs about 500 MiB of heap; the default is 1 GB, and the container needs the heap plus about 0.5 GiB once Fuseki's output buffers are pooled through a `jetty.xml`. On Jena 6.4.0 the bulk queries peak about 0.3 GiB higher, all garbage (Caffeine 3.3.1), still within the heap plus 0.5 GiB (2.4). |
| A Fuseki response that fails partway returns a truncated result with HTTP 200 | Seen in P-3 and S-6: once Fuseki has sent the status, it appends the error as plain text and ends the response normally. It sends it as soon as a SPARQL JSON or TSV result is cut short (the writer flushes what it has), and once any other response outgrows the 2 MB output buffer (2.4). So browl treats any status other than 2xx as a failed query, and never discards the HTTP client's error for a body that ends early (Fuseki exiting or restarting mid-response drops the connection before the last chunk). It parses every Fuseki response strictly, as SPARQL TSV results or N-Triples (`browl.rdf`; why its own parsers: 2.2), and parses each TSV cell as an RDF term, so the appended error text can't pass as a one-column row. N-Triples results may hold only triples, since Jena writes no comments or blank lines and the appended text can start with `#`, which N-Triples reads as a comment (P-4); a parse error is a failed query, never a short result. Every bulk query (P-9) goes through `FusekiClient.bulk_select`, which also catches a result that breaks off cleanly at a row boundary, or an error with no text appended: it runs the query as `{ { query } } UNION { BIND(true AS ?browl_end) }`, and fails a result whose last row isn't that end marker, or that binds `browl_end` on any other row; bulk queries mustn't use the variable. ARQ evaluates a `UNION`'s branches in order, streaming the first's rows before the second's, so the marker comes last: on Fuseki 6.2.0, in memory and on TDB2, after a result of over 20,000 rows, and after ordered, distinct and grouped ones; on 6.4.0 the tests check the same in memory (`test_stage_on_real_fuseki`), and on TDB2 for the pre-caching hooks' stores. It costs nothing, unlike a second query that counts the rows, which would double each bulk query's time. The loading stage already checks that Fuseki serves as many triples as the store holds (P-8). |
| Fuseki pauses for full garbage collections under page load | Resolved by S-6: the `System.gc()` calls P-3 saw came from Fuseki 6.2.0 allocating an unpooled 5 MB direct output buffer per response (Jena GH-4084). Fuseki's `jetty.xml` pools a 2 MB buffer instead, which removed them; pages went from 302 to 528 per second at 1 client, and from 573 to 769 at 16 (2.4). Jena fixed it in 6.3.0; on 6.4.0 Fuseki measured the same without the `jetty.xml` (2.4). |
| JPype quirks: thread safety of concurrent OWLAPI calls; Python–Java call overhead | Resolved by S-1: concurrent calls were safe but gave no extra throughput, so OWLAPI calls run on one thread (2.1). Call overhead is small ([S-1 findings](../research/S-1/README.md)). P-4 found three more, each handled: the JVM must start on the main thread, its signal handlers bypassed Uvicorn's graceful shutdown (`-Xrs`), and the OWLAPI fetched a fragment's `owl:imports` from their IRIs, web or `file:`, so the bridge refuses every document load but the fragment's own (2.1). |
| An upload's `owl:imports` make ROBOT read local files (`file:`) or send requests from the app container (`http:`), and its errors can quote what it read | Found in P-7's review; narrowed by P-8: browl lists every import, fetches only `http` and `https` from public addresses, and gives ROBOT a catalog covering every import (2.4). Tested with a `file:` import and one at a local address. P-8's review showed that a crafted file can get an import past the listing; P-30 runs ROBOT and the OFN lister in a sandbox with no network and nothing secret, so such an import fails the job (2.4, [load flow](LOAD-FLOW.md)), checked in CI. P-22 protects the upload. |
| Code run by a tool in the sandbox (through a JVM or OWLAPI flaw) acts as the runner's user | Accepted residual risk of P-30, beyond its threat (an import browl didn't list): the tools run as the runner's uid, so such code could replace the socket, kill the runner, or leave its process group, and forge later runs' output and status. It still has no network and none of the app's settings or volumes but the jobs volume, which it mounts read-only but for `outbox/` (P-64): it can't create, replace or symlink anything the app wrote, and the app moves each output out of `outbox/` with `rename()` and checks it, where only the app writes, before anything reads it (2.4, "The sandbox"). Still open, as the tools keep the app's uid: an output's content and size stay the sandbox's after the check, as code that keeps it open can change it, or grow it without limit while the loader reads it (but not what it is: a moved file stays a regular file in the job's directory, so it can't make the app read a file of its own); one link holds only at the check, as it can link the open file into `outbox/` again (`linkat` from `/proc/self/fd`), which the loader's own check then refuses (modes it sets to stop `outbox/`'s clearing aren't a risk: the app, owning the files, restores them). Downloads read such outputs (the reasoned ontology, an OFN upload's Turtle) long after the load, and conversions (P-65) parse them with `riot` in the app's container, which has the network and the app's secrets: so such code could change what's downloaded, or what a conversion writes, or make `riot` fail or run long, which `CONVERSION_TIMEOUT_S`, `CONVERSION_MAX_HEAP`, one conversion at a time and the remembered failure bound; files are sent with `Content-Security-Policy: default-src 'none'; sandbox`, so one a browser shows runs nothing. Predating P-64: it can fill the disk between jobs, which exhausts the `data` and `fuseki` volumes too where they share its file system, and millions of files in `outbox/` slow each upload's start, which clears it. Running the tools under a second uid would close the first two. |
| Memory limit can't be reported reliably | Resolved by S-2: with `-XX:+ExitOnOutOfMemoryError`, a heap breach in any thread exits with status 3 and a fixed message; each other failure kind has its own ROBOT log line (2.4). |
| Descendant counts too slow or memory-hungry at millions of classes | Resolved by S-3 for trees: roaring bitmaps, 4.2 s for NCBITaxon ([S-3 findings](../research/S-3/README.md)). |
| A dense or adversarial hierarchy makes descendant counting hold too much memory | Found in P-12's review: merging a node's children only once it had them all held memory quadratic in a chain whose members all share one more parent, which a few MB of upload (or a host serving an import) can supply; the build runs in the app process, with no memory limit. P-12 merges each set into its parents as soon as it's complete, which makes that shape linear, and fails the stage once the sets hold more than `DESCENDANT_BUDGET` members (2.5, Distinct descendant counts). |
| Building the trie of names and IDs freezes the site, or takes too much memory | Found in P-88's review: marisa-trie holds the GIL as it builds, and takes 5 to 20 times the keys' size in memory, the most for short keys (on NCBITaxon, 1.4 GB). It's built in a child process, stopped by a cancel or a limit, and the keys may cost at most `KEY_BUDGET_BYTES` in all, by their number and their bytes (2.5, The mentions' trie). Within that, a crafted ontology's build could still take up to about 6 GB: the child has no memory limit of its own, so the container's or the host's stops it, and the load fails. |
| An ontology's anonymous individuals form a graph the owner map walks many times | Resolved by P-47: OWL's blank class expressions and lists are trees, but anonymous individuals can link each other freely, and each root's walk keeps its own visited set under one `WALK_BUDGET`, so 10 K referrers of a shared 1 K-node component would have failed the load. A walk stops at an anonymous individual, whose assertions are roots of their own, so each is walked once; a test with that shape passes with no budget to spare (2.5). |
| Deep or cyclic nested axiom annotations | Resolved by P-49: each annotation node keeps one source, on the shallowest path to it, at most `MAX_ANNOTATION_DEPTH` deep, in the Overview's query and in every fragment before the OWLAPI parses it, whose parser overflows its stack on a cycle (2.8, Axiom annotations). |
| An individual with very many types | An individual's hierarchy column reads at most one type past `MAX_ANCESTORS`, unsorted, as they count toward it, and says if it leaves any out (P-47). A member line shows at most `MAX_MEMBER_TYPES` other types, read from `member`'s index by individual and type index with a limit, and counts the rest from its stored count (P-48; 2.8, 2.9). |
| A subject with very many literal values of one property makes its Usage tab pages slow | Accepted (P-47): `usage-assertions.rq` and `usage-annotations.rq` find a literal by its digest, hashing each of the (subject, predicate)'s literals for each of a page's rows that names them, so at most `PAGE_USAGES` (50) times. Grouping the rows by (subject, predicate) would hash each once, at the cost of a more complex query; a query that takes too long fails at `browl.fuseki.QUERY_TIMEOUT_S`, and the page says its usages can't be shown, or shows them without their annotations (2.8). |
| Loading a very large ontology takes minutes | Accepted for uploads, shown on the status page: the site serves the current ontology meanwhile, unless the admin lets it stop to make room (P-86, 2.4). Restarts don't reload (2.4). NCBITaxon: 8 min 20 s ([BENCHMARKS.md](BENCHMARKS.md)); Uberon: 7 s, before most of today's pre-caching ([S-4 findings](../research/S-4/README.md)). P-24 checks whether extracting the dictionary and edges by streaming the upload file, in parallel with the TDB2 load, is worth it; P-24a whether running pre-caching's bulk queries in parallel is ([#127](https://github.com/jclerman/browl/issues/127)). |
| Fragment rendering misses axioms a full-ontology render would show | Resolved by P-15: a fragment adds the axioms rooted at blank nodes that reach the entity (n-ary disjointness and difference, negative property assertions, general class axioms), and the symmetric axioms other entities state. A test compares fragment with full-ontology rendering for every entity of a test ontology holding every kind of OWL 2 axiom; 598 of 598 Uberon entities and 305 of 305 NCBITaxon ones matched too (2.8). |
| Heavily used classes make their pages slow | Finding a class's general class axioms walks back through every class expression it's in, and its subclasses; P-15 measured the cost, and the fallback if an ontology's hubs are much worse (2.8). |
| A crafted ontology makes one page's rendering slow enough to stall the site | Known cases fixed: since P-15b no regex runs over ontology text, and `MAX_FRAGMENT_IRIS`, `MAX_AXIOMS` and `MAX_DEPTH` bound a page's work (2.8). For cases not yet found, P-35 renders in killable subprocesses with a deadline (N-6): only that panel fails, and the failure record keeps it from costing more than two workers per load (2.1). |
| Usage misses references inside class expressions | Resolved by S-7: the blank-node owner map (2.5) finds them; the Usage tab's usages matched the OWLAPI's for every entity checked in Uberon, HPO and NCBITaxon (2.8). |
| Sorted Usage pages are slow for heavily used entities | Resolved by P-27c: sorting needs every usage, 21–28 s for NCBITaxon's largest (2.5–3.1 M) in S-7, so the usage table, built in the background after a load (253 s on NCBITaxon), serves every page as a range read: 32 ms at p95 for its most-used entity. Until it's ready, entities up to 20 K usages are streamed per request, and the rest show "Preparing…" (2.8). |

---

**MCP endpoint** (U-61, P-76; `browl.mcp_endpoint`, `browl.mcp_tools`, `browl.mcp_page`). `mcp` serves AI assistants
over MCP's Streamable HTTP transport, with JSON responses and no sessions, to clients of the 2026-07-28 protocol and of
the older ones that open with a handshake.

- **Tools.** `ontology_info`, `search`, `get_entity`, `browse_hierarchy`, `find_usages`, `list_individuals` and
  `find_mentions`, all read-only, and marked so. They and the API's routes call the same functions
  (`browl.api_reads`, `browl.api_mentions`), and neither calls the other.
  - A result is made for a model to read: small pages, axioms in Manchester syntax alone, every entity it mentions with
    its name and its page's absolute URL, and `omissions_and_tips` that say what was left out or cut short, and
    how to get it.
  - `get_entity` reads the header, annotations and axioms from one generation, and pages the last two together. If one of
    those couldn't be read, it gives the other, and says that the page is incomplete and to ask for it again.
  - Links are absolute because the request says so (`browl.pages.make_links_absolute`), where every link is made.
  - `search` matches words in any order with `any_order` _(P-94)_, and a search of several words that finds nothing
    without it says to try it, so that an assistant doesn't take "lung lobe" to be missing. One that the API would
    answer with 503 is an error that says to try again.
  - An error says what to try next, and nothing of the server's internals: an unexpected one is only logged. An argument
    that a tool doesn't have is refused, as the API refuses an unknown parameter.
- **Access.** It takes API tokens of any type, by the API's own check (`browl.api_tokens.token_access`), and the access
  tokens of assistants connected by signing in (2.11) _(P-92)_. `browl.api_tokens.tokens_needed` decides whether any is
  needed.
  - Without one, an assistant can connect, list the tools and call `ontology_info`. A call of another tool gets 401 from
    `Endpoint`, before the SDK, which would answer 200. The header points to the metadata below, which has Claude start
    sign-in. The body is also a tool's error, with the same header in `_meta["mcp/www_authenticate"]`, and each tool has
    `_meta.securitySchemes`: [OpenAI's docs](https://developers.openai.com/apps-sdk/build/auth) ask for those, for
    ChatGPT, which hasn't been tried.
  - The error, like the server's instructions, gives both ways to get access and the API access page's URL, and says to
    put a token in the assistant's settings, not the chat. browl never asks for a token through MCP, which forbids it.
  - A token that isn't valid, or an `Authorization` header without one, gets 401 on every request, before the SDK sees
    it, so a mistake is noticed.
  - Session cookies are ignored, so another site's page can't use a signed-in browser. With `AUTH_DISABLED` no token is
    needed.
- **OAuth metadata** _(P-92)_ is outside the reserved prefix, where OAuth fixes it, at the root of the host, before
  `BASE_URL`'s path: `/.well-known/oauth-protected-resource`, alone and followed by the endpoint's path, and
  `/.well-known/oauth-authorization-server`, followed by `BASE_URL`'s path if it has one. An entity whose URL would be
  under `/.well-known/` gets the fallback URL (2.3).
- **A route, not a mounted app** (`Endpoint`). A mounted app would have an `app` and a root path of its own, on which
  the shared functions and the links depend. The app's lifespan makes the server and runs its session manager.
- **While no ontology is served,** the site gate lets the endpoint through, so that assistants can connect, and each
  tool says why it can't answer, before anything else but access is checked (`ToolServer.call_tool`).
- **Limits.** `find_mentions` has the length limit and the queue of the API's route. A request's body is limited to what
  the longest such text needs, escaped, before it's parsed.
- **Hosts and origins.** It answers only to `BASE_URL`'s host and the local ones (`browl.app.allowed_hosts`), else 421;
  so a proxy on another machine must pass on the `Host` header. A browser's request from another site's page gets 403,
  as MCP requires, and there are no CORS headers, unlike the API's. Assistants outside a browser send no `Origin`.
- **The tools' page** is made from the server's own `tools/list`, so the two can't disagree. The examples are kept with
  the tools (`TOOLS`), and a test checks them against the schemas.
- **Not done.** Making tokens optional (#360).

## 3. Implementation Plan

Work items are sized to be one issue or PR each, roughly. **Delivers** lists the requirement IDs. **Status** is To do,
In progress or Done. **Tracking** links each item's GitHub issue, or the PRs that did it. Each issue states its goal,
entry criteria and acceptance criteria; GitHub's "blocked by" links and sub-issues mirror **Depends on**, and
milestones mirror the phases.

### Remaining work

The graph shows the work items not yet done and their **Depends on** links among themselves; links to done items are
left out. P-24 depends on everything above it, so it has no edges. Update the graph whenever an item's status or
dependencies change.

```mermaid
flowchart LR
    subgraph P4["Phase 4: Browsing"]
        P40["P-40 Shorter tree URLs"]
        P65["P-65 Entity RDF"]
    end
    subgraph P5["Phase 5: Search, caching, auth"]
        P44["P-44 Admin search settings"]
        P46["P-46 Prose search"]
        P87["P-87 Smaller search index"]
        P90["P-90 Mentions API route"]
        P21["P-21 Page cache"]
    end
    subgraph P6["Phase 6: Hardening"]
        P24["P-24 Performance check"]
        P25["P-25 Accessibility pass"]
        P29["P-29 Compressed uploads and load files"]
        P32["P-32 Reasoner progress"]
        P50["P-50 Load step history"]
    end
    S5b["S-5b OLS4 comparison"]
```

### Phase 0: Spikes

Spikes are time-boxed investigations. Their code lives in `research/S-n/`, outside the `browl` package; their findings
go into this document.

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| S-1 | OWLAPI via JPype: start the JVM with `robot.jar`, load an ontology, render axioms in Manchester syntax with link tokens, list referencing axioms; measure per-entity render time, including concurrent requests. Briefly compare py-horned-owl's load time, memory and Manchester output. | de-risks U-3, U-26, N-3 | | Done | [#8](https://github.com/jclerman/browl/issues/8) |
| S-2 | ROBOT reasoning with time and heap limits: confirm a memory breach can be detected and told apart from other failures | de-risks A-6, O-8 | | Done | [#12](https://github.com/jclerman/browl/issues/12) |
| S-3 | Scale test with a large ontology (e.g. NCBITaxon or ChEBI): OWLAPI load time and heap; descendant-count computation time and memory; `usage` table build time and size; derived database size | de-risks N-1–N-4 | S-1 | Done | [#13](https://github.com/jclerman/browl/issues/13) |
| S-4 | Serving without an in-process OWLAPI: Fuseki/TDB2 queried on demand (aggregates fetched up front with single SPARQL queries), or pre-rendered SQLite. Measure bulk load, restart readiness, page-query latency, Manchester rendering. | de-risks N-1–N-4, U-16 | S-3 | Done | [#47](https://github.com/jclerman/browl/issues/47) |
| S-5 | Compare browl with OLS4 on Uberon and NCBITaxon: load time, store size, memory, page speed, and how each shows an entity's usage and relation trees. S-5a: best effort now, browl's figures as lower bounds; S-5b: like for like once browl renders pages. | informs positioning and the Later requirements U-34–U-40 | P-3 | In progress (S-5a done) | [#54](https://github.com/jclerman/browl/issues/54) (S-5a [#55](https://github.com/jclerman/browl/issues/55), S-5b [#56](https://github.com/jclerman/browl/issues/56)) |
| S-6 | Keep Fuseki's container memory limited: measure container memory and page throughput against the direct-buffer limit, other JVM settings, heap size and a Compose memory limit; recommend Fuseki's JVM options and a container memory figure | de-risks O-1, N-1–N-4 | P-3 | Done | [#59](https://github.com/jclerman/browl/issues/59) |
| S-7 | Usage tab timings: the blank-node owner map's build and correctness against the OWLAPI; counts, stream-and-sort and the walk in name order against usage size; the threshold between them; the usage cache's build time and size; on NCBITaxon, Uberon and HPO | de-risks U-26, N-3 | S-4 | Done | [#106](https://github.com/jclerman/browl/issues/106) |
| S-9 | SABRINA as an additional reasoner: its correctness, speed and memory against ELK and HermiT (both existential strategies) on cl-basic, DOID and Uberon, and whether its output can replace ROBOT's | informs A-3 | S-2 | Done | [#299](https://github.com/jclerman/browl/issues/299) |

### Phase 1: Foundation

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| P-1 | Project scaffold: `browl` package, tooling per the coding-standards doc, CI | | | Done | [#2](https://github.com/jclerman/browl/pull/2), [#4](https://github.com/jclerman/browl/pull/4), [#5](https://github.com/jclerman/browl/pull/5), [#6](https://github.com/jclerman/browl/pull/6) |
| P-28 | Coding-standards doc; settle the choices marked provisional | | | Done | [#10](https://github.com/jclerman/browl/issues/10) |
| P-2 | Settings module with validation (reserved-prefix rule, `AUTH_DISABLED` warning) | O-2–O-8, O-10, O-11 | P-1 | Done | [#51](https://github.com/jclerman/browl/pull/51) |
| P-3 | Docker Compose: `app` (Java 21, `robot.jar`, Jena's TDB2 loader) and `fuseki` services, volumes, health checks; switching Fuseki to a new store through its admin protocol; Fuseki's memory while serving | O-1, O-9 | P-1, S-4 | Done | [#11](https://github.com/jclerman/browl/issues/11) |
| P-4 | Fuseki client (async SPARQL over HTTP) and OWLAPI bridge: start the JVM via JPype, parse fetched triples as a small ontology, run Java calls on one dedicated thread | | P-2, P-3, S-1, S-4 | Done | [#15](https://github.com/jclerman/browl/issues/15) |

### Phase 2: Loading

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| P-5 | Job runner and job state in SQLite; "loading" / "not available" site pages | U-16, A-5 | P-2 | Done | [#14](https://github.com/jclerman/browl/issues/14) |
| P-6 | Upload page and streaming upload (auth not yet enforced) | A-2, A-4 | P-5 | Done | [#16](https://github.com/jclerman/browl/issues/16) |
| P-7 | Reasoning stage: ROBOT with optional ELK/HermiT reasoning, with limits | A-3, A-6, O-8 | P-6, S-2 | Done | [#18](https://github.com/jclerman/browl/issues/18) |
| P-8 | Fetch imports (warn on failures); bulk-load the ontology and imports into a new TDB2 store and switch Fuseki to it; no reload on restart | A-4 | P-4, P-7, S-4 | Done | [#20](https://github.com/jclerman/browl/issues/20) |
| P-30 | Run ROBOT and the OWLAPI import lister in a sandbox: no network, only the job's files, a minimal environment ([load flow](LOAD-FLOW.md)); before any deployment | A-3, A-4 | P-8 | Done | [#72](https://github.com/jclerman/browl/issues/72) |

### Phase 3: Derived data

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| P-9 | Derived database schema; atomic swap; generation number; reuse on restart when current; completeness check for bulk query results (2.14) | N-4 | P-8 | Done | [#21](https://github.com/jclerman/browl/issues/21) |
| P-10 | Entities (entity-list query), IRI → URL mapping, hash prefixes, collision warnings | U-2, U-13, U-15, O-3 | P-9 | Done | [#22](https://github.com/jclerman/browl/issues/22) |
| P-11 | Name values, direct and entailed through sub-properties (first decide: property path or Fuseki-configured RDFS), display names, CURIE prefixes; measure whether reading the next batch while the last is inserted pays | U-6, O-4, O-5, O-11 | P-10 | Done | [#23](https://github.com/jclerman/browl/issues/23) |
| P-12 | Hierarchies (edges query), equivalence groups, distinct descendant counts | U-7, U-8, U-9 | P-10, S-3 | Done | [#24](https://github.com/jclerman/browl/issues/24) |

### Phase 4: Browsing

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| P-13 | Routing: path lookup, 404, disambiguation page, hash-prefix page and script | U-2, U-13, U-14, U-15 | P-10 | Done | [#25](https://github.com/jclerman/browl/issues/25) |
| P-34 | Browser tests with Playwright: a live-server fixture; the hash-IRI script, htmx status polling, no-JS fallbacks, and what a browser shows for an upload refused early | | P-13 | Done | [#88](https://github.com/jclerman/browl/issues/88) |
| P-14 | Base templates and page frame: navigation bar, page header, tab component, stylesheet and themes; links rendered from display names; IRI `<details>` | U-4, U-5, U-6, U-17, U-27, U-28, U-29 | P-11, P-13 | Done | [#27](https://github.com/jclerman/browl/issues/27) (sub-issues [#28](https://github.com/jclerman/browl/issues/28), [#33](https://github.com/jclerman/browl/issues/33), [#34](https://github.com/jclerman/browl/issues/34)) |
| P-15 | Manchester rendering via the OWLAPI from fetched fragments, including n-ary disjointness and general class axioms; link substitution and keyword styling, in the template layer, not the renderer (2.8) | U-3 | S-1, S-4, P-14 | Done | [#36](https://github.com/jclerman/browl/issues/36) |
| P-15b | Axioms as a typed tree of Pydantic nodes, rendered to Manchester syntax in Python; tokens for templates, so no regex runs over ontology text (2.8) | U-3 | P-15 | Done | [#98](https://github.com/jclerman/browl/issues/98) |
| P-16 | Entity page Overview tab: annotations panel and logical-axioms panel (parents, equivalents, property domains and ranges), compact layout; panel data built apart from its HTML (2.8); entity pages fill the window, the panels at fixed positions and scrolling within themselves, with a one-page view for printing, small screens and on demand (2.9) | U-3, U-9, U-30, U-31, U-32, U-44 | P-12, P-15b | Done | [#37](https://github.com/jclerman/browl/issues/37) (sub-issues [#29](https://github.com/jclerman/browl/issues/29), [#38](https://github.com/jclerman/browl/issues/38), [#39](https://github.com/jclerman/browl/issues/39), [#103](https://github.com/jclerman/browl/issues/103)) |
| P-17 | Ontology home page, with the dropped-imports warning and the triple counts the job state keeps (P-8); link the ontology and version IRIs only if `http` or `https` (`browl.derived.Meta`) | U-1 | P-14 | Done | [#30](https://github.com/jclerman/browl/issues/30) |
| P-18 | Hierarchy trees with lazy loading (htmx) and keyboard support | U-7, U-17 | P-12, P-14 | Done | [#31](https://github.com/jclerman/browl/issues/31) |
| P-38 | Hierarchy column on entity pages: the entity's ancestors as one merged tree, each drawn once, and its direct children, from P-18's nodes (2.9) | U-45 | P-16, P-18 | Done | [#120](https://github.com/jclerman/browl/issues/120) |
| P-39 | Deprecated entities struck through wherever pages name them, with a badge on their pages, and ranked after equal search matches (2.5, 2.6, 2.9) | U-46 | P-18 | Done | [#123](https://github.com/jclerman/browl/issues/123) |
| P-78 | Keep one's place between an entity and the full tree: "Full tree" shows the entity, marked, its ancestors open; the tree page's address follows the nodes opened in place, and going back to it, or reloading, shows the same nodes at the same scroll position (2.9, 2.13) | U-7, U-17, U-45 | P-18, P-38 | Done | [#361](https://github.com/jclerman/browl/issues/361) |
| P-74 | Usage counts in the property trees and the hierarchy column: each property's usages but for property axioms, a column of the usage table; the tree pages' "Bars" switch becomes a box with a chip for descendants and one for usages, each with its own column of bars (2.5, 2.9) | U-62 | P-18, P-27, P-38 | Done | [#356](https://github.com/jclerman/browl/issues/356) |
| P-40 | Tree URLs name open nodes by CURIE, else IRI, about 4× shorter; an index on `entity.curie` (2.9, 2.13) | U-17 | P-18 | To do | [#125](https://github.com/jclerman/browl/issues/125) |
| P-27 | Usage tab on entity pages: the blank-node owner map, streaming up to 20 K usages per request, and the usage table built in the background after a load (2.5, 2.8) | U-26 | P-9, P-16, S-4, S-7 | Done | [#41](https://github.com/jclerman/browl/issues/41) (sub-issues [#108](https://github.com/jclerman/browl/issues/108), [#109](https://github.com/jclerman/browl/issues/109), [#110](https://github.com/jclerman/browl/issues/110)) |
| P-45 | Shared results pager: one pager model and macro for the Usage tab and the search results page, htmx optional; on the results page at the top, with "Page n of N", a form to go to any page, and the number of results counted up to `MAX_OFFSET + PAGE_SIZE + 1` IRIs, not by the autocomplete; measure the count's cost on NCBITaxon (2.6, 2.9) | U-10, U-17, U-26 | P-20, P-27, P-41 | Done | [#139](https://github.com/jclerman/browl/issues/139) |
| P-47 | Individuals' pages: named individuals as entities, searchable, with their Overview sections, Usage tab and hierarchy column; anonymous individuals' assertions listed (2.5, 2.8, 2.9) | U-10, U-18 | P-16, P-27, P-38, P-42 | Done | [#162](https://github.com/jclerman/browl/issues/162) |
| P-48 | Individuals tab on class pages and the navigation bar's list of all individuals, by name with P-45's pager, from one `member` table filled at pre-caching (2.5, 2.8, 2.9, Proposed) | U-18, U-27, U-28 | P-47, P-45 | Done | [#164](https://github.com/jclerman/browl/issues/164) |
| P-49 | Axiom annotations inline, in muted bordered boxes, after the annotation value or axiom they annotate: on the Overview's panels and every Usage tab line (2.8) | U-35 | P-16, P-27 | Done | [#163](https://github.com/jclerman/browl/issues/163) |
| P-51 | Pages for every annotation property the ontology uses, declared or not: built-ins without a flag, other undeclared ones marked and warned about at load; links to them from the annotations panel, the Usage tab, search and the API; measure pre-caching and the Usage tab on NCBITaxon, where `rdfs:label` is on about 3 M classes (2.3, 2.5, 2.8) | U-2, U-55 | P-10, P-16, P-27 | Done | [#243](https://github.com/jclerman/browl/issues/243) |
| P-83 | Search the text of annotation properties that are used but not declared, by the same rules as declared ones', and that of the name properties' sub-properties of any kind (2.6) | U-47 | P-42, P-51 | Done | [#374](https://github.com/jclerman/browl/issues/374) |
| P-57 | Fold long lists: an annotation property's many values, on the home page and entity pages, and the home page's prefixes and imports, the dropped imports never; native `<details>`, the rest in the page; home panels in two columns, the annotations alone on the right, the well-known ones first, each panel as tall as its content (2.8) | U-1, U-58 | P-16, P-17 | Done | [#283](https://github.com/jclerman/browl/issues/283) |
| P-58 | Link `xsd:anyURI` annotation values, whitespace trimmed, as IRI values are: to an entity's page, or an `http` or `https` URL to itself; other values, and strings that only look like URLs, stay text (2.8) | U-1 | P-16, P-17 | Done | [#285](https://github.com/jclerman/browl/issues/285) |
| P-61 | Download the served ontology from the home page, and each version its load kept (upload, an OFN upload's Turtle, the reasoned ontology), from stable URLs under the reserved prefix: streamed from disk, each also gzipped on request, a plain file's gzipped form written once per generation by its first download; listed by the API's `ontology` route (2.4, 2.8, 2.13) | U-37 | P-17, P-33 | Done | [#288](https://github.com/jclerman/browl/issues/288) |
| P-65 | An entity's RDF by content negotiation at its URL (Turtle, RDF/XML, N-Triples, JSON-LD; HTML the default), and from an "RDF" menu of download links on its page, with `<link rel="alternate">` and `Link` headers; the page's fragment, under a cap of its own, written by Fuseki; the ontology's IRI redirects to the whole ontology, converted on request by `riot` and kept gzipped per generation (2.3, 2.4, 2.8, 2.13) | U-23 | P-61, P-15 | Done | [#301](https://github.com/jclerman/browl/issues/301) |

### Phase 5: Search, caching, auth

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| P-19 | `SearchBackend` interface and SQLite implementation; ranking | U-10, U-11, U-12, N-5 | P-11 | Done | [#26](https://github.com/jclerman/browl/issues/26) |
| P-20 | Autocomplete UI (accessible combobox) with type and property filters | U-10, U-17 | P-19, P-14 | Done | [#32](https://github.com/jclerman/browl/issues/32) |
| P-41 | Any-word matching: a row per later word start in `search_value`, in lanes walked after the whole-value ones, with the word's offset for marking; measure size and build time on NCBITaxon first (2.6) | U-19 | P-19, P-20 | Done | [#131](https://github.com/jclerman/browl/issues/131) |
| P-42 | Every annotation property searchable: a bulk query of their literal values; each property name-like or prose, by built-in lists, the property hierarchy and value lengths; name-like values in lanes keyed by property, walked in an order chosen per query, the name properties and synonyms by default; entailment through the sub-property closure at query time; the results page lists the ontology's properties with counts, and its hits as a table (2.6; measured first, [P-42 findings](../research/P-42/README.md)) | U-47 | P-19, P-20 | Done | [#132](https://github.com/jclerman/browl/issues/132) |
| P-43 | Sticky search filters: kept in the browser on request, used by the navigation bar's box, with a "Filtered" link to the search page, where they're shown and cleared (2.9) | U-48 | P-20 | Done | [#133](https://github.com/jclerman/browl/issues/133) |
| P-44 | Admin search settings: name properties and their order, language ranking, properties left out, which are prose and which are searched by default, stored per ontology IRI over the environment's defaults; the ID properties and those whose names have a low confidence (`ID_PROPERTIES`, `LOW_CONFIDENCE_NAME_PROPERTIES`, 2.12), and which mentions prose links (`LINK_NAMES` and the settings after it); a settings page from the ontology's properties and languages, with a caveat beside each entry of `LINK_NAME_PROPERTIES` and `BLOCKED_LINK_NAME_PROPERTIES` that matches nothing in the ontology (`browl.mentions.MentionIndex.unmatched`); applied by pre-caching into a new file beside the served one (2.6, Proposed) | A-11, O-13 | P-22, P-42 | To do | [#134](https://github.com/jclerman/browl/issues/134) |
| P-46 | Prose search: an FTS5 index of the prose properties' values, ranked by BM25, searched when chosen; the results page shows its hits apart from name matches, with the matched words marked (2.6, Proposed) | U-50 | P-42 | To do | [#140](https://github.com/jclerman/browl/issues/140) |
| P-52 | Search by CURIE or IRI: an exact one finds its entity first, a partial CURIE completes; submitting one that names one entity opens its page; an index on `entity.curie` (shared with P-40), measured on NCBITaxon against N-2 (2.6; [P-52 findings](../research/P-52/README.md)) | U-21 | P-11, P-19, P-20 | Done | [#244](https://github.com/jclerman/browl/issues/244) |
| P-33 | JSON API over the pages' data: routes under `api/v1/` returning the models the pages render, and API tokens (2.8, 2.11, 2.13) | U-42 | P-16, P-17, P-18, P-19, P-27, P-38, P-47, P-48, P-49 | Done | [#76](https://github.com/jclerman/browl/issues/76) |
| P-60 | List entities through the JSON API, all or by type, by name to the end, with an optional text that a word of the name starts with, a deprecation filter and exact totals; a route for each OWL entity type, declared datatypes among them; an FTS5 index of the entities in name order (2.5, 2.13) | U-42 | P-33, P-39, P-41, P-48, P-51 | Done | [#287](https://github.com/jclerman/browl/issues/287) |
| P-79 | In the JSON API, flag a subject whose usages are cut off (`more`), and a route that pages through one subject's usages, or those with no single subject (2.13) | U-42 | P-27, P-33 | Done | [#368](https://github.com/jclerman/browl/issues/368) |
| P-82 | An API route that lists the properties search covers in the served ontology, with their value counts and which are searched by default (2.13) | U-42 | P-33, P-42 | Done | [#372](https://github.com/jclerman/browl/issues/372) |
| P-84 | Filter search by deprecation, on the Advanced search page, in its suggestions and in the JSON API; list entities on that page without a search term, by type or deprecation; the CURIE and whether it's undeclared on each of the API's search results, whose unknown parameters are refused (2.5, 2.6, 2.9, 2.13) | U-57, U-10, U-42 | P-39, P-60, P-82 | Done | [#378](https://github.com/jclerman/browl/issues/378) |
| P-85 | Every route in `admin/docs`, the website's in sections of their own, but for a short list of exceptions that a test checks; each Swagger page says what it covers (2.13) | U-42 | P-33 | To do | [#379](https://github.com/jclerman/browl/issues/379) |
| P-87 | Make the search index smaller: store each distinct value once, numbered in the values' sort order, and the entity types as numbers, with the same results and about the same speed; first measure size, build time and query time on RadLex and NCBITaxon, and change nothing if it isn't worth it (2.5, 2.6) | | P-41, P-42 | To do | [#388](https://github.com/jclerman/browl/issues/388) |
| P-88 | An internal function that finds the entities mentioned in a text, by name, CURIE, ID or IRI: one tokenizer for names and text, a marisa-trie of the names, IDs, CURIEs and IRIs, and a table from each name to the annotation values it came from, both built at pre-caching; an entity's own ID before another's value; the longest of overlapping matches; guards against false ones, chosen by measuring; settings for the ID properties and for those whose names have a low confidence; a tag for names of only stop words; prose by a property's longer values too (2.6; 3, Entity mentions in prose) | U-53, U-54 | P-42, P-52 | Done | [#401](https://github.com/jclerman/browl/issues/401) |
| P-89 | Links to the entities mentioned in prose values, on entity pages and the home page: a native popover offers a choice where a mention names several; settings turn off links by name or by names of only stop words, choose the types of entity to link, and turn on links to deprecated entities; low-confidence names aren't linked; what each term names is cached; limits on the prose and the terms looked up for a page, on what its links add to it, and on how many lookups run at once (3, Entity mentions in prose) | U-53 | P-88 | Done | [#402](https://github.com/jclerman/browl/issues/402) |
| P-90 | An API route that finds the entity mentions in a text a client sends, of the types of entity it chooses, by low-confidence names too if asked, with each name's confidence and whether it's only stop words (3, Entity mentions in prose) | U-54 | P-88, P-33 | Done | [#403](https://github.com/jclerman/browl/issues/403) |
| P-91 | A bullet before each item in a list, its wrapped lines under its text: a frame's values, a fold's and the lists of individuals; none for a label's only value on one line; not on the Usage tab, nor in the home page's Ontology panel, whose items' names are links or semibold instead (2.8) | U-32 | P-16, P-37, P-47, P-57 | Done | [#413](https://github.com/jclerman/browl/issues/413) |
| P-21 | Page cache keyed by generation | O-10, N-3 | P-16 | Done | [#40](https://github.com/jclerman/browl/issues/40) |
| P-22 | Google sign-in, admin-route protection, dev no-auth mode (cancelling a job: P-36) | A-1, O-6, O-7 | P-6 | Done | [#17](https://github.com/jclerman/browl/issues/17) |
| P-23 | Admin list management page and persistence | A-7 | P-22 | Done | [#19](https://github.com/jclerman/browl/issues/19) |
| P-72 | API users: a role with read-only access to the JSON API, and one page where admins manage every user and their role; users' own tokens; service tokens; each token read-only or read/write, which only an admin's can be (2.11) | U-59, A-14, A-15 | P-22, P-23, P-33 | Done | [#346](https://github.com/jclerman/browl/issues/346) |
| P-73 | Tokens that admins create for API users, on the admin pages and by script: admins see everyone's tokens and can revoke any user's, and admin-only API routes manage API users and their tokens (2.11, 2.13) | A-16 | P-72 | Done | [#349](https://github.com/jclerman/browl/issues/349) |
| P-75 | A public page that says how to get API access, by who's viewing, with a contact the operator can set; linked from every page's navigation bar, the API's docs and its refusals; where an account with no role lands on signing in (2.9, 2.11, 2.12, 2.13) | U-60, O-14 | P-72, P-73 | Done | [#358](https://github.com/jclerman/browl/issues/358) |
| P-76 | An MCP endpoint for the read-only API: seven tools for AI assistants, with access by API token, and a public page that documents them (2.2, 2.11, 2.13) | U-61 | P-75, P-90 | Done | [#359](https://github.com/jclerman/browl/issues/359) |
| P-92 | Connecting AI assistants to the MCP endpoint by signing in, with OAuth; the connected assistants on the API tokens page (2.11, 2.13) | U-63 | P-76 | Done | [#416](https://github.com/jclerman/browl/issues/416) |
| P-95 | Tabs for the API section, so that every user finds their API tokens and connected AI assistants by the navigation bar; the tokens page at an address in the API section and one in the admin section, each keeping its own tabs (2.11, 2.13) | U-66 | P-92 | Done | [#421](https://github.com/jclerman/browl/issues/421) |
| P-94 | Search can match words in any order, as an option of the search box, the results page, the JSON API's `search` and the MCP `search` tool, from the search index as it is (2.6, 2.9, 2.13) | U-65 | P-41, P-76 | Done | [#419](https://github.com/jclerman/browl/issues/419) |

### Phase 6: Hardening

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| P-24 | Performance check against N-1–N-3 targets at scale; whether streaming extraction alongside the TDB2 load is worth it | N-1–N-3 | all above | To do | [#42](https://github.com/jclerman/browl/issues/42) |
| P-25 | Accessibility pass (trees, combobox, no-JS pages) | U-17 | P-18, P-20, P-38, P-39, P-48, P-49, P-55 | To do | [#35](https://github.com/jclerman/browl/issues/35) |
| P-29 | Accept gzip-compressed uploads and imports, decompressed up to `MAX_UPLOAD_BYTES` and compressed up to a fifth of it (P-29a); then store the upload, fetched imports and ROBOT's output compressed at rest (gzip shrank Uberon 13–16×, P-8), measuring the cost first (P-29b) | A-2 | P-8 | To do | [#71](https://github.com/jclerman/browl/issues/71) (sub-issues [#207](https://github.com/jclerman/browl/issues/207), [#208](https://github.com/jclerman/browl/issues/208)) |
| P-31 | Show load progress: each stage's elapsed time, ROBOT's current step, triples loaded of the total, the import being handled; for pre-caching, each hook's name, elapsed time and phase, with the rows received while a query streams and the database changes made; and background builds after a load (P-27c's usage table), with their progress | A-5 | P-8 | Done | [#73](https://github.com/jclerman/browl/issues/73) |
| P-32 | Show the reasoner's own progress (per task, as Protégé does), running ROBOT's reasoning through its Java API with a progress monitor | A-5 | P-31, P-30 | To do | [#74](https://github.com/jclerman/browl/issues/74) |
| P-36 | Cancel from the admin status page: a running load (the job stops, what it made is removed, and the served ontology stays so, unless the load had taken it down), a rebuild (its store stays, and the site serves nothing until a restart or a new upload) or a background build after a load; and a time limit on pre-caching (2.4) | A-10 | P-22, P-31, P-86 | Done | [#111](https://github.com/jclerman/browl/issues/111) |
| P-50 | Load step history on the admin status page: each stage's sub-steps kept with their times, in expandable stage boxes, and a box for the background builds after a load, with how long they took (2.13) | A-5 | P-31 | To do | [#155](https://github.com/jclerman/browl/issues/155) |
| P-37 | Axioms broken across lines by their structure, where they have more than one set of parentheses: `and` and `or` leading their lines, opening parentheses ending theirs, indented by depth; axiom keywords and constructors each semibold in a color of its own; on the Overview's Logical axioms panel and the Usage tab (2.8, 2.9); amends U-32 | U-32 | P-15, P-16, P-27 | Done | [#114](https://github.com/jclerman/browl/issues/114) |
| P-55 | Automated accessibility scan: axe-core's WCAG 2.1 A and AA rules on every page and interactive state, in both themes, in the browser tests and so in CI, with a reviewed list of exceptions (empty); fixes what it found: the hierarchy column's resize handle without `aria-valuenow` at the default width, autocomplete options that held links, and the "loading" page's timed refresh, now only without JS (it polls its progress instead) | U-17 | P-34 | Done | [#279](https://github.com/jclerman/browl/issues/279) |
| P-64 | The sandbox writes only to an outbox: the jobs volume read-only in the sandbox but for `outbox/`, a subpath mount a one-shot `jobs-init` service creates; the app moves each output into the job's directory with `rename()` and checks it there (a regular file with one link), opening job files with `O_NOFOLLOW`; Docker Engine 26 and Compose 2.26 or later (2.4, "The sandbox"; found by P-61's review) | A-3, A-4 | P-30 | Done | [#296](https://github.com/jclerman/browl/issues/296) |
| P-80 | `browl backup` and `browl restore`: archive a deployment's `data`, `fuseki` and `jobs` volumes to a folder, with the services stopped meanwhile, and replace the volumes from one, after checking it and asking; `make backup` and `make restore` (2.12) | O-9 | P-3 | Done | [#370](https://github.com/jclerman/browl/issues/370) |
| P-86 | Keep serving the current ontology while a new one loads, and after a load that fails: the served load's record apart from the latest job's; a load's store, files and derived data deleted once it isn't served and requests in progress have ended; an option on the upload form to stop serving the current one during the load, when there isn't room for both; new conversions refused during a load (2.4, 2.10, 2.13) | U-16 | P-5, P-9, P-61 | Done | [#387](https://github.com/jclerman/browl/issues/387) |
| P-26 | Update README: remove Owlready2 and Fuseki (now the OWLAPI via JPype); replace "cached once built" with the bounded cache | | | Done | [#7](https://github.com/jclerman/browl/pull/7) |

### Later

Requirements marked **Later** (U-20, U-22, U-24, U-25, U-33, U-34, U-36, U-38–U-41, U-43, U-49, U-51, U-52, A-8,
A-9, O-12) are not yet broken into work items.
The exception is N-6, whose work item is written down so per-page code keeps it in mind (2.1):

| ID | Work item | Delivers | Depends on | Status | Tracking |
| --- | --- | --- | --- | --- | --- |
| P-35 | Render pages' ontology content in a pool of killable subprocesses, each with its own JVM, with a deadline per render; past it, only that panel fails | N-6 | P-15b, P-27 | Done | [#96](https://github.com/jclerman/browl/issues/96) |

**Novel features** _(post-log)_. EBI's [OLS4](https://github.com/EBISPOT/ols4) already offers much of v1 for many
ontologies at once. It shows hierarchies along configured properties, but it does no reasoning, and its "Related from"
section lists only the entities whose `SubClassOf(P some C)` restrictions mention an entity, not the axioms. These
Later requirements add features not yet offered by existing ontology browsers, building on the OWLAPI, a reasoner in
the load pipeline, and serving one ontology at a time. In rough priority order:

1. Usage tab filters (U-34).
2. SPARQL endpoint (U-36). Download (U-37) is done (P-61).
3. Relation trees (U-38, O-12). Unlike OLS4's, their edges also come from equivalence definitions (below).
4. Inferred axioms and their explanations (U-39, U-40).
5. Similar classes by ontology structure (U-41). OLS4 offers similarity from text embeddings of labels and synonyms
   (S-5); U-41 uses the ontology's graph instead.
6. Ontology diff (U-43), shown in graph context: a new area of work, in [ONTOLOGY-DIFF.md](ONTOLOGY-DIFF.md).
7. Entity links in prose by label and synonym (U-53), and an API route that finds entity mentions in any text (U-54):
   now work items P-88 to P-90 (below).

**Relation-tree edges from equivalence definitions** (for U-38). `EquivalentClasses(C, A and (P some D))` gives `C` the
parent `D` in the tree for `P`. Tentatively, the edges query (P-12) finds these itself: it walks the `owl:intersectionOf`
list of each `owl:equivalentClass` on a named class (in either direction) and keeps the conjuncts that are
`owl:someValuesFrom` restrictions on a configured property with a named filler. That works; a faster or simpler way can
replace it later. It also adds no axioms to the store, keeping the asserted/inferred split (below) clean. Where reasoning
ran with `P` in `MATERIALIZE_PROPERTIES` ([2.4](#24-load-pipeline)), `materialize` has already asserted these edges, so
O-12's properties might default to that list.

browl avoids ROBOT `relax`, the usual tool for this. `relax` does add `SubClassOf(C, P some D)` for each such conjunct,
but it also turns every object cardinality restriction with a count above 0 into `some`, and no option turns that off.
That goes beyond what U-38 needs, and for `max` it is wrong: `P max 2 D` allows zero, so it doesn't imply `P some D`.
The code ([`RelaxOperation.java`](https://github.com/ontodev/robot/blob/master/robot-core/src/main/java/org/obolibrary/robot/RelaxOperation.java),
checked 2026-11-16) tests for `OWLObjectCardinalityRestriction`, which covers `min`, `exact` and `max`.

**Asserted and inferred kept apart** (for U-39, U-40). Today the reasoned output replaces the uploaded ontology
([2.4](#24-load-pipeline)), so what was asserted is lost to the store; P-7 keeps the upload on disk beside it, so the
split needs no change to reasoning. The reasoned output isn't a superset of the upload: reasoning removes redundant
and shortcut subclass axioms, so the asserted axioms come from the upload. Following §2.4's store layout (ontology in
the default graph, imports in named graphs, queries merging every graph), the asserted ontology would stay
in the default graph and only the inferred axioms would go in a named graph of their own. Queries already merge every
graph, so they see both unchanged. An axiom is inferred if its triples are in that graph and not in the default graph.
Inferences are usually far fewer than asserted axioms, so the extra load time and store size that a named graph costs
(about 2.2× on NCBITaxon, P-3) fall only on them. Explanations are computed on demand (ROBOT `explain` or the OWLAPI
explanation API) and cached.

Deferred with U-39 and U-40 (decided after P-8): until then, a load with reasoning serves the reasoned ontology alone,
and nothing is marked inferred. The split should cost little rework. The loading stage already loads files into graphs
by name and checks every graph's count, so it gains one more file and graph, plus computing the inferred triples (the
reasoned output's triples that aren't the upload's). Two things would change elsewhere: the merge would apply
whenever the store has any named graph, not only imports (`browl.fuseki.dataset_graphs`), and whatever marks imported
entities by graph must skip the inferred graph. One behavior to settle then: the merged view would bring back the
shortcut `rdfs:subClassOf` links that reasoning removes, since they're asserted, so trees (P-12) would need to drop
them again.

**Entity mentions in prose** (for U-53, U-54; [#234](https://github.com/jclerman/browl/issues/234)). In three steps:
P-88 finds the mentions in a text, P-89 links them on pages, and P-90 serves them in the API. One function finds them:
the page's annotations panel uses it on prose values, and the API route uses it on the text a client sends, as U-42 has
the API reuse the pages' functions. It returns mentions, not HTML: each one's span, how it matched, and the entities it
names. The panel then renders each span as a link, or as a choice where the span names several entities (Links on pages,
below). Matching runs when a page or the route is requested, never at load: a load builds only what the lookup reads,
beside the search index, so an admin's change to the settings (A-11) reaches it as it reaches search (P-44). Prose
mentions aren't usages: the Usage tab (U-26) lists only axioms.

- **One lookup.** Entities' IRIs, CURIEs, IDs and names are all in one trie of tokens (below), and all found through it,
  so no pattern has to say what a CURIE or an ID looks like, or where an IRI ends.
- **IDs.** An entity's own IDs are:
  - its IRI;
  - its CURIE, by the site's prefixes (2.7);
  - the end of its IRI, after the last `/`, `#` or `:`, if its last underscore has a digit after it: `HP_0001250`, or
    `APOLLO_SV_00000001`, but not `part_of`. It needs no prefix;
  - its values of the ID properties, `oboInOwl:id` by default (`ID_PROPERTIES`), for ontologies whose IRIs don't hold
    them, or not as they're written, e.g. RadLex's `RadLexID`. Any value is an ID, digits or not: OBO's relations have
    IDs such as `part_of`, but also `contains`, so that word in a text is an ID (1,954 of the 2,678 mentions by ID in
    Uberon's prose are such words).
- **Matching an ID.** As for a name, its tokens are what match, so `HP_0001250`, `HP:0001250` and `hp:0001250` are the
  same ID, whichever the ontology has: in HPO, Uberon and RadLex, no two IDs differ only in such ways. Where several
  entities have the ID, and the text is exactly the IRI or CURIE of some, it mentions only those, as an ontology can
  have a class `ex:Disease` and a property `ex:disease`. IDs are nearly always unambiguous, so they're always on.
- **An entity's own ID wins** over a value that another entity has, such as a "replaced by" pointer (`IAO_0100001`),
  `consider` or a cross-reference: the mention is of the entities whose own ID it is, all of them, and no others. What's
  nobody's own ID is looked up as a name, so a former ID (`hasAlternativeId`) still leads to the entity that has it.
  - **Possible refinement:** a property could be recognized as a pointer to other entities if more than half of its
    values are other entities' IDs. On HPO, that's all of `IAO_0100001`'s 507 and `consider`'s 85, against 9–20% for
    `hasAlternativeId` and at most 0.1% for `hasDbXref`. It isn't needed now, as an entity's own ID wins.
- **Web addresses get no rule of their own.** An entity's whole IRI wins over what's within it, as the longest match. In
  any other address, names and IDs match as elsewhere: "heart" is linked in `http://example.org/heart`, and `http://x/A`
  in `http://x/A/b`. A rule that only the whole address counts would add complexity for little: such a link does no harm.
- **Names.** Runs of whole tokens in the text that equal the tokens of an entity's name-like value.
  - **Which names:** the trie holds the values of every name-like property that search uses by default (2.6). A caller
    says which of those properties count: by default, all but the low-confidence ones (below), which an option adds. If
    it lists properties, those count, whatever their confidence, and the option changes nothing. So the set can change
    without a rebuild, and pages and the API can differ: pages link exact names only, unless `LINK_NAME_PROPERTIES`
    says otherwise (P-89), and an API client can ask for the others (P-90). A choice of part of the ontology, or a mark
    by superclass, could be added the same way later.
  - **Confidence:** each name that matched has one, `exact` or `low`. It's low if its property is one of a setting,
    `LOW_CONFIDENCE_NAME_PROPERTIES`, or under one: by default broad, narrow and related synonyms, which often name
    something else. An admin decides by property, so that a term is as certain as the ontology's way of giving it.
  - **Stop words:** browl follows the ontology as it's written. If RadLex labels an entity "with", then "with" in a text
    mentions it, though RadLex may have meant "with contrast". So a name of only stop words, from a short English list
    (`STOP_WORDS`), isn't blocked: it matches in the same case (below), and is tagged as a stop word, unless it's all in
    capitals with at least 2 letters. RadLex's "with" and "In" (indium) are tagged; "US" (ultrasound) and "CAN" aren't.
    The tag doesn't lower the confidence. With both, a caller can decide whether to use a match, or look at the text
    around it: pages link such names by default, and a setting leaves them out (P-89), and the API gives both (P-90). An
    option of the lookup leaves them out before overlaps are resolved, so that "with the" doesn't hide "the lung". A
    mention by ID has neither, as it's always certain.
  - **Which types of entity:** a caller says that too, by default all. Relations' names are often plain verbs
    ("contains", "connects"), so links to them may be clutter in one ontology and wanted in another: P-89 makes that a
    setting, and P-90 a parameter. Entities of other types are as if the ontology didn't have them, so they can't hide
    others. Such a verb can be an ID, as a value of `oboInOwl:id`; it's still treated as one, as no rule on how an ID
    looks fits every ontology.
  - **Guards:** common words that are also names (e.g. "left", "part", or NCBITaxon's genus _Cancer_) would make false
    links. These don't match, whatever their properties:
    - a name without a letter;
    - a name of fewer than 3 letters and digits (`ANY_CASE_CHARS`), or of only stop words, in another case than the
      text's: "CT", "MR" and "pH" are found, but the "al" of "et al." isn't aluminum ("Al"), nor is "can" RadLex's
      "CAN". So a stop word that starts a sentence isn't found ("With" for "with"). For other names case doesn't help,
      as a sentence's first word is capitalized. Case is compared by value, so a mention lists only the names that pass;
    - a name in a language other than the text's, where both are known ("main", French for hand).

    They apply at lookup, not in the hook or the tokenizer, so changing them needs no rebuild.
  - **What the guards let through** ([P-88 findings](../research/P-88/README.md#false-links)): of 300 mentions by name,
    sampled from RadLex's, HPO's and Uberon's prose and read, 18 were false (6%): part of a longer term ("functional
    group"), or a word in another sense. In 73 more (24%), the match is right but the word is a general one that the
    ontology defines, such as "process", "part of" or "present". No list of such words was added, as which are worth a
    link depends on the ontology. That was before names of only stop words matched: they add 1,934 mentions on RadLex
    (8%), over half of them "with", but 32 on HPO and 2 on Uberon, and weren't judged. Of names under 3 characters,
    about four in five are right on RadLex and HPO, and half on Uberon. The false ones, such as single letters for
    RadLex's symbols of the elements, or "IL" (in "IL-10") for a fish's plate, are taken as a consequence of the
    ontology's choice of names. Some false matches are to be expected of a lookup of words alone. Doing much better
    takes the context into account (word-sense disambiguation), which would be a project of its own.
  - **One tokenizer** (`browl.tokenizer`) splits names and text alike, so they can't disagree, in three steps:
    1. **Split** the text as written into tokens, each with its span there. All the rules for that are in one pattern
       (`_RULES`), so that they're easy to refine.
    2. **Normalize** each token by itself, which never changes where one starts or ends: as search does (2.6: accents
       removed, case folded), and with one character for those that are used alike. Typographic apostrophes become
       `'`, so "Crohn’s disease" in a text finds a label written "Crohn's disease"; hyphens (U+2010, U+2011), the en
       dash (U+2013) and the minus sign (U+2212) become `-`; and `_` becomes `:`, as IDs are written with either. The
       em dash stays, as it separates clauses: "the cell—death follows" isn't "cell death". A token that this leaves
       empty, such as a lone accent, is dropped.
    3. **Match** the normalized tokens. A match's span runs from its first token's start to its last token's end, so it
       covers what lies between them as written, such as extra spaces, a line break or a hyphen.
  - **What's one token:** a match can't start or end within one, so whatever should only be found whole is one token.
    Otherwise the CURIE `:0001250`, whose prefix is empty, would be found in `MP:0001250`, and `part_of` in
    `proper_part_of`.
    - A word: a run of letters and digits, with any combining marks after them, such as the vowel signs of Hindi.
    - Words linked directly by one or more `:` or `_`: `MP:0001250`, `MP::1`, `in_the_left_side_of`. At the edge of
      such a run they're tokens of their own: "Note: heart", `_heart_`, `http://`.
    - Words linked by a period between two digits (`EC:1.1.1.2`, `0.5`), or between two letters unless an uppercase and
      then a lowercase one follow it: `google.com` and `kegg.compound:C01780` are one token, but "cervicitis.Then" is
      three. Between a letter and a digit, a period splits.
    - Any other character but whitespace, so "of the cell. Death occurs" is `of`, `the`, `cell`, `.`, `Death`, `occurs`,
      and doesn't match "cell death".
  - **Characters treated as whitespace:** at first `-` and `/`, so "T cell" finds "T-cell". They're listed in one
    constant (`browl.tokenizer.SPACE_LIKE`), the only place to change them; it's part of the pre-caching hook's build
    key, as names are tokenized at pre-caching. Such a character separates words only directly between a non-space and a
    letter or digit; elsewhere it's a token, so the names "CD4-" and "CD4" stay distinct, and "the cell - death" isn't
    "cell death".
  - **Known limits** of these rules:
    - Without a space after a colon, or after a period before a lowercase word, what's on either side isn't found:
      `MRI:confluent`, "gyrus.the". Nor is a whole IRI right after a word and a colon: `url:http://x/A`.
    - A sentence that starts with a single capital, without a space before it, is joined: "nerve.A small".
    - "E.coli" isn't "E. coli", nor `HP: 0001250` `HP:0001250`.
    - "½" is one token, `1⁄2` with the fraction slash (U+2044), so it matches neither "1/2" nor "1⁄2" written out.
    - `EC:1.1.1` is still found in `EC:1.1.1.n1`, as a period between a digit and a letter splits.
  - **Finding matches: a word trie** of the names' tokens. From each token of the text, the walk extends the run one
    token at a time while some name starts with it, and records _each_ run that is a whole name. A run directly followed
    by a `-` or `+` token, with no space between, isn't a match, as that sign can change the meaning: "CD4- cells"
    doesn't link to "CD4", but does to "CD4-" if that's a name.
  - **Order of steps:** find every candidate, overlapping ones included; look them up, and drop those that name nothing
    that counts; only then choose among overlapping ones, so that a long name through a property that doesn't count
    can't hide a shorter one that does. An entity's own names are left out of its page after that choice, so that "lung"
    isn't linked in "left lung" on that entity's page.
  - **Choosing among overlapping matches:** the longest wins, in tokens; then the leftmost. The matches are sorted by
    length, longest first, then by start, and each is kept unless it overlaps one already kept. With the names "a",
    "a b c" and "b c d e", the text "a b c d e" gives "a" and "b c d e"; a single pass from the left, taking the longest
    match at each token, would give only "a b c".
  - **Current entities first:** the lookup reads the current entities that a term names, and the deprecated ones only if
    there are none, so that however many deprecated ones share a name, they can't crowd out a current one. That's so for
    names and IDs, and within each, exact names still come before low-confidence ones. A caller can say that it doesn't
    want deprecated ones. The lookup then only checks whether there is one, because its name still hides shorter ones
    within it: "lung" isn't found in "old lung". A text that's exactly the IRI or CURIE of a deprecated entity mentions
    that one, not a current one whose ID is the same but for case.
  - **To entities:** the trie holds only tokens, and numbers each name or ID it has, so "T-cell" and "T cell" share a
    number. Two mappings ([2.5](#25-derived-data-pre-caching)) lead on from the number: a match is looked up in the
    first and, only if that has nothing, in the second.
    - `mention_id` gives the entities whose own ID it is, of the types that count. A tie is settled by looking the text
      up in `entity`, by its indexes on IRI and CURIE, not by comparing the entities that tie one by one.
    - `mention_name` is for names. Its key has the property after the number, so that names that don't count aren't
      read. It gives the row id in `annotation_value` (2.5) of every value with that key. A row holds the value as
      written, its property, its language and its entity, so a match leads to the exact annotations behind it, as well
      as to the entities. An entity can have several, e.g. a label "T-cell" and a synonym "T cell".
  - **Bounds:** a name of more than 50 tokens (`MAX_NAME_TOKENS`), or 1,000 characters (`browl.trie.MAX_KEY_CHARS`), is
    left out, so a freak label can't break or bloat the build. A value of over 10,000 characters (`MAX_VALUE_CHARS`)
    isn't even split into tokens. So a walk reads at most that much from each token of the text, however long the text
    or its tokens, and the work grows with the text's length, not its square. All the names and IDs together may cost
    750 MB (`KEY_BUDGET_BYTES`, 1.8 times NCBITaxon's; 2.5, The mentions' trie), or the load fails. So the trie, at most
    1.1 times as large as they are, fits in a SQLite value, of at most 1 GB. A name or ID of very many entities gives at
    most 50 (`MAX_ENTITIES`), those with an exact name before those with a low-confidence one, and the mention says
    there are more. An entity can have any number of names that match ("T cell", "T-cell"), so past 50 names
    (`MAX_NAMES`), only the first of each entity's is given. No more than that are read for an ID, however many
    spellings of it the text has. The guards on case and language apply before that limit, so a name on more entities is
    still found in the text's language. For that, all of a name's values may be read, but once per text, in however many
    cases the text has it. The caller limits the text's length.
  - **Cache:** what each term names, "nothing" included, is kept in an LRU cache with the index of its generation
    (`MentionIndex.terms`), so a new load starts with an empty one. All requests share it. It takes at most about 32 MiB
    (`TERM_CACHE_BYTES`): about 22,000 terms that name one entity each, or 600 that name 50. An entry's key is the
    term's number in the trie, the text's primary language, the options that count, and how the text has the term, only
    where that matters: its case, for a short name or one of stop words, and the exact text, for an ID of several
    entities. So the keys are small, whatever the text. It isn't in the cache report (2.10), as it isn't a
    module-level function's.
  - **Limit on terms:** a caller can limit how many terms are looked up that aren't cached, over several texts together
    (`MentionLookup`). A match past the limit isn't given, but still hides those it overlaps, so running out never
    makes a wrong mention: if "left lung" isn't looked up, its "lung" isn't found either.
  - **Plurals** ("T cells" for "T cell") aren't matched at first. That misses about one mention in ten (9–12% on
    RadLex, HPO and Uberon), "cells" above all; plurals that are synonyms are found.
  - **The lookup: marisa-trie,** a compact trie that can't be changed once built, as the derived data isn't either. It
    holds strings, so its keys are the tokens joined by spaces, with one at the end so that only whole tokens match. A
    wrapper in `browl/trie.py`, `TokenTrie`, hides that; `Trie` there is the reference implementation it's tested
    against.
  - **Stored in the derived database,** as the one row of `mention_trie`, and loaded once per generation. There it's
    swapped in, checked by the build keys and deleted with everything else. Processes could share a memory-mapped file,
    but that would be a second file to keep in step, and the trie is small enough for each process to have a copy: 36
    MiB on NCBITaxon, loaded in 33 ms, and about 1 MiB on HPO, Uberon and RadLex. If browl runs many processes on an
    ontology of NCBITaxon's size, reconsider the file.
  - **Why marisa-trie:** three tries were compared (2026-12-28, Apple M3 Pro), without the mapping to values. They found
    the same matches:

    | Trie | RadLex, 91 K names | NCBITaxon, 3.6 M names |
    | --- | --- | --- |
    | `browl.trie.Trie` | 58 MB, 0.31 µs a token | 1,331 MB, 0.42 µs a token |
    | pygtrie 2.6.2 | 33 MB, 0.85 µs | 744 MB, 0.96 µs |
    | marisa-trie 1.4.2 | 0.6 MB, 0.44 µs | 18 MB, 0.50 µs |

  - **Not spaCy** (3.8.21, tried 2026-12-28): its tokenizer would still need browl's rules to agree with search, its
    `PhraseMatcher` does what a trie does, and it adds about 130 MB of installed packages. Reconsider it if matching
    needs more of what it offers, such as lemmas for plurals.
  - **Measured** ([P-88 findings](../research/P-88/README.md)): all of an entity's prose takes 0.3 ms at the median and
    1.2 ms at p95 on HPO and Uberon (under 20 ms at most), against N-3's 300 ms; a million characters of hostile text
    take 4 s at most, when it's all different names.
- **Links on pages** _(P-89; `browl.prose`)_: the annotations panel's literals of prose properties, on the Overview tab
  and the home page, are split into segments, each plain text, a link or a choice, which the templates render and
  escape. They're kept apart from the panel's model, so the JSON API is unchanged and looks nothing up.
  - **Where:** the properties that pre-caching classified as prose, and the built-in ones it had no string value of
    (`PROSE_PROPERTIES`). Folded values count. A value shown as an IRI is left as it is. Values in axiom annotations
    and on the Usage tab aren't linked.
  - **A link** has the text as written, and the entity's display name as its tooltip if that differs. A deprecated
    entity's isn't struck through, because the text isn't its name.
  - **A choice** is a button that looks like a link with a dotted underline. It opens a list of the entities, each with
    its name as a link, its CURIE, else IRI, and its types. The list is a native popover (`popovertarget`), so it opens
    and closes, on Escape or a press outside too, without JavaScript. Its first link takes the focus (`autofocus`), so
    the keyboard goes straight into it, though it's at the panel's end: a block can't be in a value's `<bdi>`, and
    mentions of the same entities by the same name share one list. CSS anchor positioning puts it by the mention;
    browsers without that show it in the window's middle. A punned IRI is one entity, with several types. If a mention
    names more entities than the lookup gives (50, `MAX_ENTITIES`), a note at the list's end says so.
  - **Which entities:** current ones; deprecated ones only if there's no current one and `LINK_DEPRECATED` is on. If
    only the page's own entity is left, the mention isn't linked; among others, it's listed as "this page", not as a
    link. A choice lists first those whose display name is the text, so "mass" before "breast mass", then the others by
    display name.
  - **Settings** (2.12), applied at lookup, so a change needs no rebuild: `LINK_NAMES`, `LINK_NAME_PROPERTIES`,
    `BLOCKED_LINK_NAME_PROPERTIES`, `LINK_STOP_WORDS`, `LINK_ENTITY_TYPES` and `LINK_DEPRECATED`.
  - **Entries that match nothing:** an entry of `LINK_NAME_PROPERTIES` or `BLOCKED_LINK_NAME_PROPERTIES` by which the
    ontology has no names that can be linked, e.g. a mistyped one, is logged as a warning when the index is first read.
    It's also kept, by setting (`MentionIndex.unmatched`), so that the admin page of settings (P-44) can show the caveat
    beside it. The blocked list doesn't affect links by ID, which depend on `ID_PROPERTIES` alone.
  - **Which properties' names:** by default those that search takes for names, by their values (2.6), but for the
    low-confidence ones. That guess finds names no standard list has: the only source of 446 links on RadLex, mostly its
    `Acronym`, and of 8,211 on Uberon, nearly all relational adjectives (`UBPROP_0000007`). But it also takes some
    properties for names that aren't, such as `hasDbXref` (84 links on HPO and Uberon). So an admin can list the
    properties to use instead, or those to leave out.
  - **Blocked isn't low-confidence:** a low-confidence property has real names, but loose ones, such as broad synonyms.
    They're still found and rated `low`, for callers to weigh, and pages link them only if `LINK_NAME_PROPERTIES` lists
    their property. A blocked property's values aren't names of the entity at all, such as a cross-reference.
  - **The ontology itself** isn't linked by default, because its short annotations count as its names (2.6): Uberon's header
    has `oboInOwl:treat-xrefs-as-equivalent "GO"`, a setting for OBO tools, which linked "GO" to Uberon's home page.
  - **Long values:** only what's shown of a value (`MAX_LITERAL_CHARS`) is looked up, with `MAX_KEY_CHARS` more, so
    that a longer name that the cut splits still wins over a shorter one within it. A mention that isn't wholly shown
    isn't linked.
  - **Style:** a link looks like the page's other entity links, in the accent color. A quieter style, in the text's
    color, was tried on dense pages and rejected (2026-12-29): it takes effort to notice which words are links.
  - **Limits.** None is reached on a page of HPO, Uberon or RadLex ([P-89 findings](../research/P-89/README.md), which
    measured the limits that came before these):
    - At most 20,000 characters of prose, as shown, are looked up for a page (`MAX_PROSE_CHARS`), in its order; the
      values past that are shown without links. The most on a real page is 2,848.
    - At most 250 terms that aren't cached are looked up for a page (`MAX_LOOKUPS`). What it mentions by others is shown
      as text, so a page can have more links once more terms are cached. That's on purpose: links that cost nothing
      aren't left out for the sake of consistency. The page cache (2.10) keeps a page as it was first rendered, though.
      The most on a real page is 72.
    - Links and choices add at most about 200,000 characters to a page (`MAX_LINK_CHARS`): their URLs and names, and 150
      characters of markup for each link, button and entity in a list. A list counts once, and a repeated mention only
      as its button. From the first mention that doesn't fit, in the page's order, all are shown as text; a list is
      never cut. Otherwise a one-letter name of an entity with an IRI of 8,000 characters could make a page of 83 MB of
      20,000 characters of prose. The most on a real page is about 17,000. What a mention becomes is decided once for a
      page. The links' data is read in one batch, only for as many entities as the markup alone leaves room for, about
      1,300, which takes about 4 ms.
    - Two lookups run at once (`LOOKUP_THREADS`) for pages with more than 5,000 characters of literals
      (`UNQUEUED_CHARS`), and others wait without a thread. Smaller pages don't wait: if they did, they'd queue behind
      the long ones.
  - **The worst pages** take a hostile ontology, which an admin must load. No limit is on time, so some are still slow.
    Measured on an Apple M3 Pro (2026-12-29), `link_prose` alone:

    | Page | Before the cache and its limit | With them |
    | --- | --- | --- |
    | 900 values "AL", where 20,000 entities have the label "al" | 17.6 s | 0.03 s |
    | 20,000 characters of 1,000 names, each of 100 entities | 3.4 s | 0.2 s |
    | 900 values "mass", each in another language, where 20,000 entities have it in French | 2.3 s | 0.7 s |
    | 20,000 characters of nested names, of 1 to 50 tokens, each of 100 entities | 5.5 s | 1.9 s |
    | 900 values "with the other", each in another case, where 20,000 entities have it in one | 28 s | 8 s |

    A lookup reads all of a name's values to find those in the text's case or language, for each case or language that
    isn't cached yet, 250 at most; hence the last row, and the third. Such a page is as slow each time until all are
    cached. Nested names give about 470,000 matches to go through, cached or not. The pages of the second and the last
    two rows wait for their turn (`LOOKUP_THREADS`); the others are too short to.
  - **Measured:** the links add 1 ms on average to a random page, and 3 to 5 ms to those with the most prose. With
    them, random pages take 26 to 30 ms at p95, and those with the most prose up to 45 ms, against N-3's 300 ms.
    That was before the cache of terms. With it, `link_prose` alone takes 0.2 ms at the median instead of 0.5 ms once
    the terms are cached, and 0.8 to 0.9 ms if none are. All the terms of HPO's, Uberon's or RadLex's prose fit in it.
- **The route** _(P-90; `browl.api_mentions`)_: `POST api/v1/mentions`, access as for the other entity routes (2.13). It
  only reads, but takes the text in the body, as text to annotate can be long.
  - **The request** (`MentionsRequest`) has the text, and which mentions to find. An unknown field is refused, so that a
    misspelled option isn't ignored.
  - **Entities:** by default, all types but the ontology itself, for the same reason as on pages (`MENTIONED_TYPES` is
    the default of both), whatever `LINK_ENTITY_TYPES` is. Deprecated entities are found, unlike on pages by default,
    and marked. Left out (`deprecated=false`), they still hide shorter names within theirs.
  - **Whose names:** by default, those by which pages link names, and with `low_confidence=true`, the low-confidence
    ones too, but for the blocked. No other setting for the pages' links applies, `LINK_NAMES` included. The names of
    the properties a client lists count whatever their confidence; one that has no names to find is a 400, not ignored.
    `stop_words=false` leaves names out before overlaps are resolved, which a client can't do from the response.
  - **The response** (`Mentions`) gives what's repeated once: `mentions` have only their place and the number of their
    match, `matches` the names and the entities' IRIs, and `entities` what's said of each. Equal matches, such as those
    of an ID's spellings, are one.
  - **Spans** are into the text as sent, not its normalized form (which can differ in length), so a client can wrap each
    in a link without searching the text again. Mentions don't overlap (the longest match wins), so a client can apply
    them in order.
  - **Units:** Unicode code points by default, as Python counts them, or UTF-16 code units, as JavaScript strings count
    them, since the two differ for characters outside the Basic Multilingual Plane. The response repeats which, so that
    a saved one is clear on its own.
  - **The text's limit** is a setting, `MENTIONS_MAX_CHARS`, as how long is reasonable depends on the server. The body's
    limit follows from it, so that a text within it is accepted however its JSON is escaped. A body over that gets the
    framework's 413, in plain text, as on the admin routes.
  - **The response's limit** is 8 MB (`MAX_RESPONSE_BYTES`), of the JSON as sent. The mentions from the first that
    doesn't fit are left out, and `next_offset` says where that is, so a client can send the text from there. Long names
    are cut, and say so. IRIs aren't, so a mention of entities with enormous ones could be too large alone;
    `next_offset` is then 0. Entities are read about 100 at a time, so few more than fit are read.
  - **Load:** the lookup and the JSON are made in the thread pool. Long texts (`UNQUEUED_CHARS`, as on pages) are looked
    up one at a time, apart from the pages' own, as more at once disturb other requests more and don't finish sooner.
    One that waits over 10 s gets 503, with `Retry-After`, and so at once does one that finds 10 waiting
    (`MAX_WAITING`), since each holds its text and options in memory. The terms' cache is shared with the pages.
  - **Measured** ([P-90 findings](../research/P-90/README.md)): 100,000 characters of an ontology's own prose take 0.2 to
    0.3 s and give 0.8 MB; hostile ones, at worst 1.7 s and 5.8 MB. Beside one such text after another, a small read's
    p95 stays under 1 ms, though a few wait up to 0.1 s. A million hostile characters would take up to 14 s, which is
    why the default isn't higher.

**Editing, and keeping the derived data current** _(post-log)_. If browl later allows editing, an edit written to
Fuseki shows at once on every page that queries the store, but not in the derived database or the usage table
([2.5](#25-derived-data-pre-caching)), which are built once per load. A first look (2026-11-22) at whether they could
be updated in place, so that an edit doesn't need a full reload:

- **Reasoning comes first.** With a reasoner, the store holds the reasoned output ([2.4](#24-load-pipeline)), so an
  edit leaves its inferences stale: a removed axiom's inferences stay, and an added one infers nothing. Each edit would
  need reasoning again (ELK reasons incrementally in-process, through the OWLAPI that JPype already loads, but needs
  about 16 GB for NCBITaxon), or the asserted change shown at once with the inferences marked stale and reasoned again
  in the background. Editing also needs asserted and inferred kept apart (above), so only asserted axioms are edited.
- **Most tables update locally.** `meta`, `prefix` and `hash_prefix` are small. `entity` gains or loses rows as
  declarations change: a new entity takes the next id, and a deleted one leaves a gap. `name_value`, display names and
  CURIEs are recomputed for the edited entity alone, except after an edit to the name properties' sub-property tree,
  which changes every entity's entailed values (rare enough to rebuild for). The owner map's roots are recomputed for
  each subject the edit touches; new blank nodes get new labels. `edge` gains or loses the edited triple's edge.
  `usage_count` changes by one per usage.
- **Some are harder.** `equiv_group` merges cheaply with union-find, but a split recomputes the group's component,
  cycles included. `counts.descendants` counts distinct descendants in a graph with multiple parents: an edge added or
  moved changes the count of every ancestor on the old and new paths, and whether a node was already a descendant by
  another path is a set computation, over millions of nodes near the root; only where the hierarchy is a tree does
  arithmetic suffice. The usage table is keyed by dense positions, so one new usage shifts every later row of its
  entity (a million rows for an entity with a million usages), and its subjects are ordered by name rank, so renaming
  an entity moves its rows in the tab of every entity it refers to.
- **The files are written once.** Each generation's files are renamed into place whole and opened read-only and
  `immutable`, so reads take no locks, and the page cache is keyed by generation. Writing them in place gives that up,
  and copying them per edit is too slow (NCBITaxon's are over 1 GB together). Fuseki and SQLite also can't commit
  together, so edits would need a log with sequence numbers, applied in order, so that a crash between the two can be
  replayed or rebuilt.

A possible design keeps the generation model:

1. An edit commits to Fuseki and appends to an edit log, and its effect on the derived data goes into a small writable
   SQLite overlay (WAL): replacement rows for the locally updated tables, per entity, and each entity's added and
   removed usages. The usage table still answers a page with one range read, adjusted by the overlay as it's read,
   which is cheap while the overlay is small.
2. Pages read the generation's files and the overlay, and the page cache is keyed by generation and edit sequence.
3. Whatever is costly to keep exact (descendant counts, renamed subjects' order, split equivalence groups) is shown as
   it was, or as updating, until the next rebuild.
4. A background rebuild, once edits pause for a while, builds the next generation as a load does, then drops the
   overlay's edits it includes. As the build reads the store in many queries, not one snapshot, either the edits are
   held back from the store during its queries, or the overlay's entries are idempotent and every edit from the
   sequence number at the build's start is replayed.

That is worth its complexity only for large ontologies. Uberon goes from upload to ready in 7 s without a reasoner,
and its usage table builds in about as long, so for ontologies of that size a full rebuild a short while after edits
stop, with the page saying it's saving, is far simpler. On NCBITaxon a full rebuild takes minutes (the usage table
about 4), and there only the locally updated tables would be kept exact, leaving the descendant counts and usage
positions to the background rebuild.

A middle path makes the hard items exact as well, without moving the whole ontology into memory (as WebProtégé holds
it in the OWLAPI, which would replace Fuseki and most of SQLite). Fuseki stays the store of record, and pages still
render from the triples fetched for each:

1. The locally updated tables are made writable (WAL rather than `immutable`) and updated as each edit is applied.
2. Only the global structures are held in memory and updated per edit: the hierarchies with their counts, as arrays
   and descendant bitsets (one is about 375 KB on NCBITaxon's 3 M nodes, so recomputing a few hundred ancestors takes
   milliseconds), and each entity's usage order, in an order-statistic tree, so a page is found and a usage inserted
   in O(log n). There's one worker (2.1), so nothing in memory is shared between processes.
3. They're built from SQLite at each start, in tens of seconds on NCBITaxon, with pages falling back meanwhile as the
   Usage tab does before its table is ready, and held throughout: tens of MB for the hierarchies, a few hundred MB for
   NCBITaxon's 22 M usages.
4. The usage table on disk falls behind, as rewriting its rows per edit is too slow, so a restart replays the edit log
   on top of it, and a periodic rebuild saves the current state and shortens the log.

Against the overlay, it shows the same edits as quickly; what it adds is that the descendant counts, renamed subjects'
order and split equivalence groups are exact at once. Both need a periodic rebuild, but here it only saves the state, so
it can wait for a quiet time (nightly, say); with the overlay it's what corrects those items, so it's wanted soon after
each burst of edits. That matters on NCBITaxon, where a rebuild holds the GIL for minutes, and hardly at all for
ontologies of Uberon's size. Its costs are the startup time (growing with the edits since the last rebuild), the memory
held, the order-statistic tree, and keeping Fuseki, SQLite and memory consistent through a crash.

Neither design keeps inferences current. Showing an edit's inferences at once needs an incremental reasoner held in
memory (ELK through the OWLAPI, about 16 GB for NCBITaxon), and that is close to the fully in-memory model: a redesign.

Out of scope for now: a quality report on upload (ROBOT `report`, which assumes OBO conventions that not every
ontology follows) and version history beyond the diff between two loads that [ONTOLOGY-DIFF.md](ONTOLOGY-DIFF.md)
considers.

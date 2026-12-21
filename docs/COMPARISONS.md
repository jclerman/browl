# Comparisons

How browl compares with other tools for hosting an ontology: EBI's [OLS4](https://github.com/EBISPOT/ols4)
([S-5b](https://github.com/jclerman/browl/issues/56)) and, later, BioPortal on
[OntoPortal](https://ontoportal.org/) ([S-5c](https://github.com/jclerman/browl/issues/277)). It covers features,
speed (loading and in use) and resource requirements. The measurements, and how to rerun them, are in
[`research/S-5/`](../research/S-5/README.md).

> **Draft.** The feature matrix is graded for browl and OLS4; BioPortal's column comes with S-5c.
> The speed and resource sections have S-5b's results for **Uberon** and **RadLex**, both tools; NCBITaxon is still to
> come, and so is the summary.

Versions compared:

| Tool | Version | What was graded or measured there |
| --- | --- | --- |
| browl | `4255fad`, `main` on 2026-12-14 (0.2.1 plus 2 commits) | Every row, except those below |
| | `05ef040`, `main` on 2026-12-15 (0.2.1 plus 3 commits) | P2, regraded after P-55; D9, E14 and P6, graded on 2026-12-15 |
| | `b62f2f8`, `main` on 2026-12-16 (0.2.1 plus 8 commits) | D4 and E9, regraded on 2026-12-16 after P-61 and P-39 |
| | `b702d22`, `main` on 2026-12-17 (0.2.1 plus 13 commits) | Every speed and resource measurement, on 2026-12-17; E3, E13, E14, H1, H4, P1, P2, P4 and P6, rechecked the same day after P-57, P-58, the tree restyle and P-21, grades unchanged |
| | `dee3d78`, `main` on 2026-12-21 (0.3.0 plus 7 commits) | E12, regraded on 2026-12-21 after P-65; D4 and D9, rechecked the same day, grades unchanged |
| OLS4 | `972777b`, `main` on 2026-12-14 (its `:dev` images) | Everything |
| BioPortal | — | To come with S-5c |

## Summary

To come with S-5b.

## Feature matrix

### Scope

The matrix compares what each tool offers for **hosting and browsing one ontology**. browl serves one ontology per
site; OLS4 and BioPortal serve many. Features that exist only because a site holds many ontologies are listed under
[Out of scope](#out-of-scope) and not graded, so they don't count as gaps in browl, and their absence from the matrix
doesn't count against the others.

Rows come from both directions: browl's requirements, and features OLS4 has that browl doesn't. A few come from the
FAIR principles (see [FAIR support](#fair-support)). The **Source** column says which, so the list's bias can be
checked. Rows from OLS4 were confirmed on S-5b's OLS4 instance; S-5c adds rows
from BioPortal the same way.

### Grading

Each cell gets a grade and a short description: what the tool does, in a few words.

| Grade | Meaning |
| --- | --- |
| ● | **Full:** meets the row's "Full means" column. |
| ◐ | **Partial:** does some of it, or does it with a limit the description names. |
| ○ | **None:** not offered. |
| n/a | Doesn't apply to the tool's design; the description says why. |

Rules:

- **Built only.** A grade reflects the version measured (listed at the top), not plans. Where browl plans a feature,
  the cell says "Planned" with its requirement or plan item's ID (from [`DESIGN.md`](DESIGN.md) or its issue), after
  the grade.
- **Actually tested.** Each grade is checked on the S-5b instances (a page, an API call, a screenshot), not taken from
  documentation alone. Each row links its evidence in one footnote, after the feature's name.
- **Judgment calls are footnoted.** Where a grade could reasonably be one step higher or lower, the footnote says why
  it's the one given.
- **Same ontologies.** Grades come from the S-5b ontologies (Uberon, RadLex, pizza). Where a feature depends on the
  ontology (for example relation trees, which only matter if it has `part_of`), the footnote names the one used.

Grades were checked on S-5b's stacks ([setup](../research/S-5/README.md#s-5b-setup)), at the versions listed at the
top, in Chromium driven by Playwright, with curl, and for OLS4's dataload by running its steps from its own image.
Screenshots and the accessibility audit's results are in `research/S-5/grading/`.

### Search

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="s1"></a>S1 | Autocomplete[^1] | Suggestions as you type, from names and synonyms, ranked with best matches first. | U-10–U-12 | ● Names, IDs and synonyms as you type; exact matches, then whole-value starts, first | ◐ Names and synonyms from 3 characters; exact matches first, but not whole-value starts | |
| <a id="s2"></a>S2 | Word-start matching[^2] | A query matches the start of any word, not only the start of the whole term. | U-19 | ● The start of any word, after whole-value matches | ● Any word in a name | |
| <a id="s3"></a>S3 | Search by ID[^3] | An exact CURIE or IRI finds its entity first; a partial CURIE is covered by autocomplete. | U-21 | ● An exact CURIE or IRI first; a partial CURIE completes | ● An exact CURIE or IRI first; a partial CURIE completes | |
| <a id="s4"></a>S4 | Results page with filters[^4] | A full search-results page, filtered by entity type and by the property matched. | U-10, U-47 | ● Results page filtered by entity type and by property, each result's matched value shown | ◐ Results page with type and ontology facets; no filter by property, matched value not shown | |
| <a id="s5"></a>S5 | Search any annotation property[^5] | Users can search over arbitrary annotation properties, not just names and synonyms. | U-47 | ● Any annotation property with literal values, chosen on the results page | ○ A fixed set: names, synonyms, IDs and definitions | |
| <a id="s6"></a>S6 | Full-text search of definitions[^6] | Prose annotations are also searchable. | U-50 | ○ Prose properties aren't searchable. Planned (U-50) | ● Definitions searched with names, by default | |
| <a id="s7"></a>S7 | Typo tolerance[^7] | A misspelled query still finds the entity. | U-20 (Later) | ○ A misspelling finds nothing. Planned (U-20) | ○ A misspelling finds nothing | |
| <a id="s8"></a>S8 | Semantic search[^8] | Finds entities by meaning, e.g. from text embeddings, not only by matching text. | OLS4 | ○ Not offered | ◐ Built, from text embeddings, but needs an embedding service the S-5b stack lacks | |

[^1]: Uberon, in each tool's search box (typed in Playwright) and its search API. Both suggest heart for `cardium`, a
    related synonym. For `pericard`, browl lists pericardium, then pericardial fat, sac and fluid; OLS4's five
    suggestions start with mesothelium of pericardial cavity and leave pericardium out
    ([browl](../research/S-5/grading/browl-s1-autocomplete.png),
    [OLS4](../research/S-5/grading/ols4-s1-autocomplete.png)). OLS4 gets ◐ for that ranking: an exact match does come
    first (`heart`), but a name that starts with the query doesn't beat one with it in a later word.

[^2]: Uberon: `plus peri` finds heart plus pericardium in both.

[^3]: Uberon: `UBERON:0000948` and its full IRI each find heart alone in both; `UBERON:000094` completes to
    UBERON_0000941 and on, in both.

[^4]: Uberon, `heart`: browl's `_browl/search` filters by the six entity types and by 28 properties, with their value
    counts, and says which property each result matched. OLS4's `/search?q=heart&ontology=uberon` has Type and Ontology
    facets only, and its results show the definition, not why they matched.

[^5]: Uberon: browl's results page offers 28 annotation properties (e.g. has_relational_adjective, through which
    `cardiac` finds heart). OLS4's interface has no such choice, and its API's `searchFields` takes its own field names
    (`label`, `synonym`, `definition`) but found nothing for an annotation property's IRI (`IAO_0000115`,
    `oboInOwl#hasDbXref`;
    [`SearchFieldsParser.java`](https://github.com/EBISPOT/ols4/blob/972777b/backend/src/main/java/uk/ac/ebi/spot/ols/repository/helpers/SearchFieldsParser.java)).

[^6]: Uberon: `myogenic`, a word in heart's definition but not its names, finds heart first in OLS4. browl finds only a
    synonym match (myogenic precursor cell), and its API refuses the definition property as a filter ("Search has no
    such property").

[^7]: Uberon: `haert` finds nothing in either.

[^8]: OLS4's search box has a Search Model menu, set to Lexical; on the S-5b stack `/api/v2/llm_models` returns `[]`.
    Its Compose file has no embedding service
    ([`docker-compose.yml`](https://github.com/EBISPOT/ols4/blob/972777b/docker-compose.yml)), and the dataload computes
    embeddings only when configured (`OLS_EMBEDDINGS_CONFIG`,
    [`dataload.sh`](https://github.com/EBISPOT/ols4/blob/972777b/dataload.sh)). ◐ rather than ○, as it's built and
    shipped; rather than ●, as the default deployment can't use it.

### Entity pages

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="e1"></a>E1 | Entity at its own IRI[^9] | An entity's page is at the URL its IRI implies, so the IRI resolves to its page. | U-2, U-13 | ● At its IRI's path under `BASE_URL` | ○ At `/ontologies/<id>/classes/<IRI encoded twice>` | |
| <a id="e2"></a>E2 | Every entity kind has pages[^10] | Classes, all properties, and named individuals each have pages. | U-2, U-18 | ● Classes, object, data and annotation properties, named individuals | ● Classes, properties and individuals | |
| <a id="e3"></a>E3 | Annotations[^11] | Every annotation value is shown, with language tags, grouped by annotation property. | U-30, U-32 | ● Every value with its language tag, grouped by property | ◐ One language at a time, chosen per page; tags not shown | |
| <a id="e4"></a>E4 | Axiom annotations[^12] | Annotations on an annotation or axiom (e.g. a synonym's source) are shown with it. | U-35 | ● Inline, after the value or axiom they annotate | ● In a tooltip on an icon after the value or axiom | |
| <a id="e5"></a>E5 | Logical axioms[^13] | Every logical axiom whose subject is the entity, including equivalence definitions and disjointness, is shown in a standard syntax, with every entity in it linked. | U-3, U-4 | ● Manchester syntax, every entity linked | ● Manchester syntax with labels, every entity linked | |
| <a id="e6"></a>E6 | Axioms without a single subject[^14] | General class axioms, and disjointness among three or more classes, are shown on the page of every class they mention. | U-26 | ● Under "General class axioms" on each class they mention | ○ Not shown | |
| <a id="e7"></a>E7 | Usage[^15] | Every axiom in which another entity refers to this one, grouped by that entity. | U-26 | ● Usage tab: every referring axiom, grouped by entity | ◐ "Related from": only entities with `SubClassOf(P some X)`, not the axioms | |
| <a id="e8"></a>E8 | Class members[^16] | A class page lists the named individuals asserted (or inferred) to be its members. | U-18 | ● Individuals tab, paged | ● Instances section, paged | |
| <a id="e9"></a>E9 | Deprecation[^17] | Deprecated entities are marked on their pages and in trees and search, with their replacement linked. | U-46 | ● A badge on its page, struck through in trees, search and links, replacement linked; ranked after current entities in search, not hidden | ● A banner with the replacement linked; hidden from trees and search unless chosen | |
| <a id="e10"></a>E10 | Linked mentions in text[^18] | Entity IDs mentioned in definitions and comments link to those entities. | U-53 (Later) | ○ Text shown as is. Planned (U-53) | ● CURIEs and IRIs in text linked | |
| <a id="e11"></a>E11 | Similar entities[^19] | A class page lists similar classes. | U-41 (Later) | ○ Not offered. Planned (U-41) | ◐ Built, from text embeddings, but needs an embedding service the S-5b stack lacks | |
| <a id="e12"></a>E12 | RDF per entity[^20] | An entity's RDF (e.g. Turtle or RDF/XML) is available both by content negotiation at its URL and by a download link on its page; either alone is partial. | U-23, P-65 | ● Turtle, RDF/XML, N-Triples or JSON-LD, by `Accept` at its URL and from its page's RDF menu; the ontology's IRI gives the whole ontology | ○ JSON only; no link | |
| <a id="e13"></a>E13 | Ontology home page[^21] | The ontology's metadata, imports, counts, and how it was reasoned over. | U-1 | ● Metadata, annotations, imports, entity, axiom and triple counts, reasoner | ◐ Metadata, annotations and counts; no reasoning to report, and pizza's class count is wrong | |
| <a id="e14"></a>E14 | License shown[^22] | The ontology's license (e.g. `dcterms:license`) is shown as its license on the home page, and returned by the API. | P-62, FAIR R1.1 | ◐ One annotation among the others, labeled "license" by its property; in the API by property IRI. Planned (P-62) | ◐ One annotation among the others, labeled "license" by its property; in API v2 by property IRI, not in v1 | |

[^9]: Uberon heart: browl at `/purl.obolibrary.org/obo/UBERON_0000948` under its `BASE_URL` (at the IRI itself when
    `BASE_URL` is the IRIs' base: O9); OLS4 at
    `/ontologies/uberon/classes/http%253A%252F%252Fpurl.obolibrary.org%252Fobo%252FUBERON_0000948`.

[^10]: Uberon: both have pages for classes, object properties, annotation properties and individuals; OLS4 lists
    annotation properties among its properties. Neither ontology has data properties. Pizza's five countries are typed
    `owl:Thing` and `Country` but not declared, so neither tool gives them pages (browl: "Nothing in this ontology has
    this URL"; OLS4: Individuals (0)).

[^11]: Pizza: browl shows CheeseTopping's label CoberturaDeQueijo tagged pt, and Country's comment tagged en. OLS4 shows
    only the values in the language chosen in its menu (en or pt), without tags: in en, CheeseyPizza, whose only label
    is in pt, shows its local name, pizza_CheeseyPizza. Unlabeled annotation properties show as IRIs
    (`http://www.w3.org/2000/01/rdf-schema#comment`). Rechecked at `b702d22` on Uberon heart: since P-57, a property's
    values past the fifth fold into a native `<details>` ("19 more values") when there are more than seven, still in the
    page, without JavaScript, and in the API, so every value is still shown.

[^12]: Uberon heart: browl shows the definition's cross-references and each synonym's source in boxes on the value's
    line. OLS4 shows them on hovering over an icon after the value
    ([screenshot](../research/S-5/grading/ols4-axiom-annotation-tooltip.png)), on definitions, synonyms, other
    annotations and parents
    ([`MetadataTooltip.tsx`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/src/pages/ontologies/entities/entityPageSections/MetadataTooltip.tsx)).
    The icon comes from EBI's web font, so it's invisible when the page can't reach the internet.

[^13]: Uberon heart and pizza's hasTopping: both show subclass, equivalence and disjointness axioms, and a property's
    domain, range, characteristics, inverse and parent, with every entity linked.

[^14]: Uberon: browl shows `DisjointClasses: part of some sebaceous gland, part of some arrector muscle of hair, part of
    some hair follicle` on UBERON_0002033's page, and the general class axiom `pharyngeal epithelium and (part of some
    Danio rerio) SubClassOf unilaminar epithelium` on UBERON_0000490's; OLS4's pages for both show neither, nor does its
    page for pharyngeal epithelium ([browl](../research/S-5/grading/browl-e6-gci-disjoint.png),
    [OLS4](../research/S-5/grading/ols4-e6-no-gci.png)). Pizza has neither kind: its disjointness is pairwise.

[^15]: From S-5a ([content](../research/S-5/README.md#5-content-related-from-and-usage-part-of-trees)): on 55 Uberon
    classes, OLS4's "Related from" lists 335 of the 555 entities browl's Usage tab does, and none it doesn't. It leaves
    out references through equivalence definitions, general class axioms, `DisjointClasses`, domains and ranges, and
    annotation values
    ([`EntityRelatedFromSection.tsx`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/src/pages/ontologies/entities/entityPageSections/EntityRelatedFromSection.tsx)).
    S-5b's instances show the same sections.

[^16]: Uberon's Homo sapiens (NCBITaxon_9606): 49 members in both. OLS4 names them by their ORCID IDs
    (0000-0001-5208-3432), not their labels. No reasoner ran, so inferred members weren't checked.

[^17]: Uberon UBERON_0000027: OLS4 shows "This class is deprecated. Replaced by" with the replacement's IRI (linked)
    and a DEPRECATED badge, and its trees and search have switches for obsolete terms
    ([OLS4](../research/S-5/grading/ols4-e9-deprecated.png)). browl, before P-39, listed `owl:deprecated true` and
    `term replaced by` pedal digit (linked) among the annotations, with no mark in trees or search
    ([browl at `4255fad`](../research/S-5/grading/browl-e9-deprecated.png)). browl (P-39, regraded on 2026-12-16 on the
    local Uberon stack at `b62f2f8`): a DEPRECATED badge by the page's type, and the name struck through, with a
    visually hidden "(deprecated)", in the local hierarchy, the class tree, search results and links; the replacement
    is linked from `term replaced by`, not a banner
    ([page](../research/S-5/grading/browl-e9-deprecated-page-b62f2f8.png),
    [tree](../research/S-5/grading/browl-e9-deprecated-tree-b62f2f8.png),
    [search](../research/S-5/grading/browl-e9-deprecated-search-b62f2f8.png)). Search ranks deprecated entities after
    current ones that match as well; hiding them from trees and search is planned (U-56, U-57).

[^18]: Uberon heart: OLS4 shows `UBERON:0003081`, in axiom_lost_from_external_ontology, as a link labeled lateral plate
    mesoderm, and links other CURIEs out ([screenshot](../research/S-5/grading/ols4-e10-linked-mention.png),
    [`addLinksToText.tsx`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/src/pages/ontologies/entities/entityPageSections/addLinksToText.tsx)).
    In its comment, only `DOI:10` of `DOI:10.1101/gad.1485706` is linked.

[^19]: OLS4's Similar Classes section has an empty Embedding Model menu and stays at "Loading...": as S8.

[^20]: Uberon heart, asked for with `Accept: text/turtle` and `application/rdf+xml`: OLS4's v1 and v2 entity APIs
    return 406, and its only download links are for whole ontologies (D4) and its site-wide dumps
    ([`Downloads.tsx`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/src/pages/Downloads.tsx)). browl (P-65,
    regraded on 2026-12-21 on the Uberon stack at `dee3d78`; at `4255fad` it returned the HTML page, with no link):
    heart's URL, asked for `text/turtle`, `application/rdf+xml`, `application/n-triples` or `application/ld+json`,
    returned that type (11–26 KB), each parsing (rdflib) to the same 173 triples, with `Vary: Accept`; with no
    `Accept`, the page, which links the four formats in an RDF menu and in `<link rel="alternate">` elements. The
    menu's Turtle link (`/_browl/rdf?iri=…&format=ttl`) downloaded `UBERON_0000948.ttl`, the same bytes; with
    `Accept-Encoding: gzip`, 2,423 bytes gzipped. The ontology's IRI, asked for each format, redirected (303) to the
    whole ontology's download in it: RDF/XML as uploaded, the others converted on the first request (4–15 s; then
    0.06 s), the N-Triples 1,167,135 triples, the count the home page gives.

[^21]: Uberon and pizza home pages. OLS4 shows the IRI, version IRI, time loaded, annotations and counts, and lists
    imports only from other ontologies it serves
    ([`OntologyPage.tsx`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/src/pages/ontologies/OntologyPage.tsx));
    for pizza it counts 1,930 classes while listing 99. browl shows counts of entities, axioms and triples, "Reasoner:
    None", and imports (O4). Rechecked at `b702d22` ([home page](../research/S-5/grading/browl-e13-home-b702d22.png)): P-57 sets the
    panels in two columns and folds long lists, P-58 links Uberon's `xsd:anyURI` values (its homepage and bug
    database), and P-61 adds the Download line (D4).

[^22]: Uberon declares `dcterms:license <http://creativecommons.org/licenses/by/3.0/>`. browl's home page lists it in
    its Annotations panel, labeled "license" (the property's label), in alphabetical order with the others; the API
    returns it as the group whose `property` is `http://purl.org/dc/terms/license`. OLS4's ontology page lists it the
    same way, among the annotations under "Ontology Information"; API v2 returns it under the key
    `http://purl.org/dc/terms/license`, and v1 not at all. An OLS4 dataload config can hold a `license` object (label,
    logo and URL), as OBO Foundry's do (e.g.
    [`ado.json`](https://github.com/EBISPOT/ols4/blob/972777b/dataload/configs/ado.json#L32-L36)), which v2 would return
    as a plain field; S-5b's config has none, and OLS4's frontend has no code that shows one (`frontend/src` mentions a
    license only in the footer's link to EBI's licensing). ◐ for both: the license is shown and returned, but labeled as
    such only because the property's label says "license"; neither tool recognizes it as the license (singling it out,
    or finding it under `dc:rights` or `cc:license` too), which ● needs. Rechecked at `b702d22`: P-57 lists
    `dcterms:license` among the annotations shown first, and P-58's links don't change it; it's still one annotation
    among the others, so the grade stands.

### Hierarchies and navigation

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="h1"></a>H1 | Class tree[^23] | A browsable subclass tree: expanding a node shows its children, loaded on demand, and they can be folded away again. | U-7 | ● Children loaded on demand, foldable, also without JavaScript | ● Children loaded on demand, foldable | |
| <a id="h2"></a>H2 | Tree counts[^24] | Each node shows its number of direct children and of all descendants, each descendant counted once. | U-7, U-8 | ● Direct children and distinct descendants | ◐ Descendants only, each counted once | |
| <a id="h3"></a>H3 | Property trees[^25] | Browsable trees for object, data and annotation properties. | U-7 | ● A tree for each kind | ◐ One tree, all kinds mixed | |
| <a id="h4"></a>H4 | Position on the entity page[^26] | An entity's page shows its ancestors and children, for every parent it has. | U-45 | ● Ancestors as one merged tree, each drawn once, with its children | ◐ Every path to a root drawn in full; its children folded | |
| <a id="h5"></a>H5 | Equivalent classes[^27] | Equivalent classes appear once in the tree, and each one's page links the others. | U-9 | ● One node, "A ≡ B", counted once; each page links the other | ◐ Separate nodes; only the class that asserts it links the other | |
| <a id="h6"></a>H6 | Relation trees[^28] | A tree along an object property such as `part_of`, including parents from equivalence definitions. | U-38 (Later) | ○ Not yet. Planned (U-38) | ◐ One configured property, merged into the class tree; misses equivalence definitions | |
| <a id="h7"></a>H7 | Graph view[^29] | A visual graph of an entity's neighborhood. | OLS4 | ○ Not offered | ● A graph of an entity's relations, by relation type | |
| <a id="h8"></a>H8 | Individuals list[^30] | A list of every named individual, by name. | U-18 | ● Paged list by name | ● Individuals tab, as a tree by type or a list | |

[^23]: Uberon: browl's `_browl/tree/classes` and OLS4's Classes tab. browl's nodes also open without JavaScript, through
    links (P1). Rechecked at `b702d22`, with its chevron toggles and tree lines
    ([tree](../research/S-5/grading/browl-h1-tree-b702d22.png)): a node still opens, with JavaScript or without.

[^24]: Uberon: browl shows, e.g., "organ 60 children · 3,418 descendants"; OLS4 shows one number. OLS4's subclass
    descendant counts equal browl's distinct counts (organ 3,418, anatomical structure 15,056, from `numDescendants`),
    so a class under several parents counts once. Its tree shows the count over subclass and part_of edges together,
    organ (11,678), as its tree merges them (H6).

[^25]: browl's navigation bar links trees for object, data and annotation properties. OLS4's Properties tab (Uberon,
    556) is one tree that interleaves object and annotation properties (aboral to, actions_notes, ambiguous for taxon,
    …): all are browsable, but not by kind.

[^26]: browl draws each ancestor once, marking repeats "(also above)" (Uberon heart, [print
    view](../research/S-5/grading/browl-p4-print.png)), and lists the entity's children below it (pizza CheeseTopping:
    its 6). OLS4 draws heart's node 95 times, once for each path through its subclass and part_of parents, each folded,
    so its children take a click ([screenshot](../research/S-5/grading/ols4-h4-heart-tree.jpg)). Rechecked at
    `b702d22` ([heart](../research/S-5/grading/browl-h4-heart-b702d22.png)): the same tree, with each "(also above)" reference highlighted.

[^27]: None of the S-5b ontologies has equivalent named classes, so a test ontology (A ≡ B under Top, C ⊑ A, D ⊑ B) was
    loaded into browl's pizza stack, then pizza again, and run through OLS4's `rdf2json` step (its `ols4-dataload:dev`
    image). browl shows one node "A ≡ B" with C and D below it, and Top's 3 descendants
    ([screenshot](../research/S-5/grading/browl-h5-equivalents.png)). In OLS4's output, B is a root and A is under Top,
    each with its own child, and only A records the equivalence.

[^28]: Uberon: OLS4's class tree takes part_of, its configured hierarchical property, as parent edges marked "P" (heart
    under heart plus pericardium). Pizza, with hasTopping: `api/v2/…/CheeseTopping/hierarchicalChildren` lists its six
    subclasses but not CheeseyPizza, whose `hasTopping some CheeseTopping` is only in its equivalence definition, while
    MozzarellaTopping's lists 21 pizzas from `SubClassOf` axioms. As S-5a found.

[^29]: Uberon heart, OLS4's Graph tab: heart and its neighbors along 18 relation types, each type switchable
    ([screenshot](../research/S-5/grading/ols4-h7-graph.png)).

[^30]: Uberon: browl's `_browl/individuals` lists all 67, 50 a page; OLS4's Individuals (67) tab shows them under their
    types (Homo sapiens (49), …), with a List view.

### Reasoning

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="r1"></a>R1 | Reasoning on load[^31] | The hosted ontology can be classified by a reasoner (e.g. ELK, HermiT) when it's loaded. | A-3 | ● None, ELK or HermiT, chosen at upload | ○ No reasoning | |
| <a id="r2"></a>R2 | Inferred marked[^32] | Inferred parents and axioms are marked as inferred. | U-39 (Later) | ○ Not yet. Planned (U-39) | ○ No reasoning | |
| <a id="r3"></a>R3 | Explanations[^33] | An inferred axiom links to the asserted axioms that entail it. | U-40 (Later) | ○ Not yet. Planned (U-40) | ○ No reasoning | |

[^31]: browl's upload page offers None, ELK and HermiT. Uploading pizza with HermiT ran it, and the load stopped at
    pizza's two unsatisfiable classes, CheeseyVegetableTopping and IceCream
    ([screenshot](../research/S-5/grading/browl-o5-failed-load.png)). OLS4's dataload runs no reasoner.

[^32]: Neither marks inferred parents or axioms, or explains them; OLS4 infers nothing (R1).

[^33]: Neither marks inferred parents or axioms, or explains them; OLS4 infers nothing (R1).

### Data access

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="d1"></a>D1 | JSON API[^34] | Entities, search and metadata as JSON, matching what the pages show. | U-42 | ● Entities, usage, trees, search and metadata, from the pages' own functions | ● Entities, trees, search and metadata; the pages are built from it | |
| <a id="d2"></a>D2 | API documentation[^35] | An interactive, machine-readable description of the API (e.g. OpenAPI). | browl | ● OpenAPI, with Swagger UI | ● OpenAPI, with Swagger UI | |
| <a id="d3"></a>D3 | SPARQL endpoint[^36] | Read-only SPARQL over the hosted ontology. | U-36 (Later) | ○ Not yet. Planned (U-36) | ○ Not offered | |
| <a id="d4"></a>D4 | Ontology download[^37] | The hosted ontology (after reasoning, if any) can be downloaded. | U-37 | ● The served ontology (reasoned, if a reasoner ran) and the upload, plain or gzipped, from the home page and stable URLs, with SHA-256 checksums; in Turtle, RDF/XML, N-Triples or JSON-LD on request | ◐ A link to the source file, where configured; no copy of its own | |
| <a id="d5"></a>D5 | Mentions in text[^38] | The API finds entity mentions in submitted text, with their positions. | U-54 (Later), OLS4 | ○ Not yet. Planned (U-54) | ● Names and synonyms found in text, with offsets | |
| <a id="d6"></a>D6 | MCP server[^39] | A Model Context Protocol server, shipped with the tool, that gives AI agents search and entity lookup as tools. | — | ○ Not offered | ● In the backend, with 12 tools | |
| <a id="d7"></a>D7 | List all entities[^40] | Every entity, or every entity of a type, can be listed through the API, paged to the end, without a search query. | P-60 | ◐ Named individuals only; classes and properties only by walking the trees. Planned (P-60) | ● Classes, properties, individuals or all entities, paged, filterable by any field | |
| <a id="d8"></a>D8 | No size caps[^41] | However many values, axioms or parents an entity has, the API returns them all, paged if need be. | P-59 | ◐ Over 1,000 annotations or axioms, none returned; parents stop at 300. Planned (P-59) | ● All returned; ancestors paged | |
| <a id="d9"></a>D9 | Standard metadata[^42] | The ontology's metadata is available in a standard vocabulary (e.g. DCAT, schema.org or MOD), machine-readable, from the home page or the API. | FAIR F2, R1.3 | ◐ The ontology's own annotations, by property IRI, in browl's JSON; no DCAT, schema.org or MOD | ◐ The ontology's own annotations, by property IRI, beside OLS4's own fields; no DCAT, schema.org or MOD | |

[^34]: Uberon: browl's `_browl/api/v1/entity`, `…/entity/usage`, `…/search` and `…/ontology`; OLS4's
    `api/v2/ontologies/uberon/classes/…`, `api/v2/entities?search=…` and its older `api/` (v1). Fetched for heart
    from both, they differ in kind more than in grade:

    - **Access:** browl's API needs an API token, except `info` and `ontology` (open with `AUTH_DISABLED`, as on the
      S-5b stack); a role with API access is planned (DESIGN.md §2.11). OLS4's needs none.
    - **Axioms:** browl gives each as a typed tree following OWL 2's structure (`SubClassOf`, `ObjectSomeValuesFrom`,
      …), described in its OpenAPI schema, with its Manchester text. OLS4 gives OWL's RDF mapping as JSON (nested
      `owl:Restriction` objects), without Manchester text or general class axioms (E6).
    - **Values:** browl gives each literal's datatype, language and direction, every language at once; OLS4 mostly
      plain strings, in one language a request (E3).
    - **Usage:** browl's `entity/usage` gives every axiom that mentions the entity (107 for heart); OLS4's
      `relatedFrom` only `SubClassOf(P some X)` (E7).
    - **Shape:** OLS4 returns an entity as one document (about 50 KB for heart), with all its ancestors' IRIs, its
      `part_of` parents and descendant count, and cross-reference CURIEs resolved to URLs. browl splits an entity
      into its page's panels (entity, annotations, axioms, usage, parents, children), and gives direct parents and
      children only.
    - **Listing and size:** D7 and D8.

[^35]: browl: `_browl/api/v1/docs` and `…/openapi.json`; OLS4: `/swagger-ui/index.html` and `/v3/api-docs`, embedded in
    its API Docs page.

[^36]: OLS4's backend has no SPARQL route: `sparql` appears nowhere in `backend/src/main`.

[^37]: OLS4's ontology page has a Download button that links to the config's `ontology_purl` when `allow_download` is
    set
    ([`OntologyPage.tsx`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/src/pages/ontologies/OntologyPage.tsx#L187)).
    It serves no copy itself; the S-5b configs don't set it, so the button wasn't shown. browl (P-61, regraded on
    2026-12-16 on the local Uberon stack at `b62f2f8`): the home page's Download
    item and the API's `ontology` route list each version with its format, size and SHA-256.
    `/_browl/download/served` returned `uberon.ttl` (70,737,517 bytes) whose SHA-256 matched its `ETag`, and
    `served.gz` a 5,433,936-byte gzip that decompressed to the same bytes, with `ETag` `"<sha256>+gzip"`; `reasoned`
    was 404, as no reasoner ran. A reasoned load serving `reasoned.ttl` is covered by P-61's tests
    (`test_reasoned_served`, `test_app_reasons_gzipped_upload`). Since P-65 (rechecked at `dee3d78`), `?format=` gives
    any version in Turtle, RDF/XML, N-Triples or JSON-LD, converted on the first request and kept (E12); the home page
    doesn't list these yet (P-71).

[^38]: Uberon: `POST api/v2/tag_text` with "The patient had an enlarged heart and a damaged pericardium
    (UBERON:0002407)." returns heart at 28–33 and pericardium at 48–59, by label
    ([`V2TextTaggerController.java`](https://github.com/EBISPOT/ols4/blob/972777b/backend/src/main/java/uk/ac/ebi/spot/ols/controller/api/v2/V2TextTaggerController.java));
    the Tag Text page uses it. It also tags `ama` inside "damaged" as anterior mesenteric artery, and doesn't match the
    CURIE.

[^39]: OLS4's backend serves MCP over HTTP at `/api/mcp`
    ([`application.properties`](https://github.com/EBISPOT/ols4/blob/972777b/backend/src/main/resources/application.properties#L19-L25)).
    On the S-5b stack, `tools/list` returned 12 tools (search, fetch, getAncestors, getChildren, …), and `search` found
    pizza's Margherita.

[^40]: browl: `_browl/api/v1/individuals` pages through every named individual; `…/search` needs a query (`q`), and
    pages only 1,000 results deep; classes and properties are reached through `…/tree/{hierarchy}/roots` and
    `…/entity/children`, one call per node, an entity with several parents once under each. OLS4 (Uberon):
    `api/v2/ontologies/uberon/classes`, `…/properties`, `…/individuals` and `…/entities`, paged, with no query needed.

[^41]: A test ontology ([generator](../research/S-5/captest.py)) with one class, Big: 1,001 comments, 350 named
    parents, and 1,050 `SubClassOf` axioms in all. browl (at `05ef040`): `entity/annotations` and `entity/axioms` return
    `too_many: true` and no values (`groups` and `sections` are `null`), and the page says "too many … to show here";
    `entity/parents` returns 300, with `more: true`. OLS4: Big's document has all 1,001 comments, 1,050 `subClassOf`
    values and 350 `directParent`s, and `hierarchicalAncestors` pages through all 350.

[^42]: Uberon. browl's `_browl/api/v1/ontology` gives the ontology's annotations as `annotations.groups`, each named by
    its property's IRI (`http://purl.org/dc/terms/license`, `…/dc/elements/1.1/title`, DOAP's, FOAF's) with typed
    values: Uberon's metadata in the vocabularies Uberon uses, in browl's own JSON, not RDF. Its home page has no
    JSON-LD, microdata or RDFa; since P-65 its URL, asked for RDF (`text/turtle`, `application/ld+json`, …), returns the
    whole ontology, its annotations among the triples (E12; rechecked at `dee3d78`). OLS4's `api/v2/ontologies/uberon` gives the same annotations as keys named by property
    IRI, beside OLS4's own plain fields (`title`, `numberOfClasses`, `preferredPrefix`, and whatever the dataload config
    holds:
    [`OntologyGraph.java`](https://github.com/EBISPOT/ols4/blob/972777b/dataload/rdf2json/src/main/java/uk/ac/ebi/rdf2json/OntologyGraph.java#L437));
    its older `api/ontologies/uberon` (v1) only plain fields (`title`, `description`, `versionIri`, …). Both return 406
    for `Accept: application/ld+json` or `text/turtle`, and neither home page has markup (P6). ◐, not ○: the metadata
    is machine-readable and keyed by standard property IRIs wherever the ontology uses them, as Uberon does (Dublin
    Core, DOAP, FOAF). Not ●: neither maps it to a vocabulary such as DCAT, schema.org or MOD, so what a client gets depends
    on the ontology's choices: in OLS4, in a format of its own; in browl, in its own JSON or, as RDF, the whole
    ontology's.

### Presentation and accessibility

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="p1"></a>P1 | Works without JavaScript[^43] | Pages, search and trees work with JavaScript off. | U-17 | ● Pages, search and trees; hash IRIs need it | ○ A JavaScript app: blank without it | |
| <a id="p2"></a>P2 | Keyboard and screen readers[^44] | No serious or critical issues in an automated audit (axe) of an entity page, search and a tree. | U-17 | ● No issues on the three pages, light or dark; CI scans every page and state | ◐ Four or five serious or critical rules failed on each page | |
| <a id="p3"></a>P3 | Light and dark themes[^45] | Both, following the system setting, with a switch. | browl | ● Light, dark or the system's, with a switch | ○ Light only | |
| <a id="p4"></a>P4 | Small screens and print[^46] | Entity pages are usable on a phone and print legibly. | U-44 | ● A phone layout; prints in about 3 pages | ◐ Usable on a phone; prints the whole interface, about 14 pages | |
| <a id="p5"></a>P5 | Language preference[^47] | Names are chosen by a configurable language ranking. | O-5 | ● `LANGUAGE_RANKING`, set by the operator | ◐ A visitor picks one language; no ranking or fallback | |
| <a id="p6"></a>P6 | Indexable by search engines[^48] | Entity pages carry machine-readable markup (e.g. schema.org `DefinedTerm` as JSON-LD), and the site has a sitemap, so web search can find entities. | P-63, FAIR F4 | ○ No markup or sitemap; pages are server-rendered HTML, with titles. Planned (P-63) | ○ No markup or sitemap; pages are built by JavaScript, then get titles and descriptions | |

[^43]: Chromium with JavaScript off: browl's Uberon heart page, search results (193 for `heart`) and class tree all
    work, a node opening through its link; pizza's hash IRIs (`…/pizza.owl#Margherita`) need JavaScript, as U-17 allows.
    OLS4 shows only "You need to enable JavaScript to run this app."
    ([screenshot](../research/S-5/grading/ols4-p1-no-js.png)). Rechecked at `b702d22`: the heart and home pages, with
    their folded lists (native `<details>`), and a tree node opening through its link.

[^44]: axe-core 4.10.2 in Chromium, on Uberon's heart page, the results for `heart` and the class tree
    ([results](../research/S-5/grading/axe-uberon.json)). browl at `4255fad` had one critical issue: the hierarchy
    column's resize handle, a focusable `separator`, lacked `aria-valuenow`. P-55 (#279) fixed it, and browl's tests
    now scan every page and state with axe in CI, in both themes. At `05ef040`, the same scan with axe's default rules
    finds nothing on the three pages, light or dark
    ([results](../research/S-5/grading/axe-uberon-browl-05ef040.json), [script](../research/S-5/axe_browl.py)). OLS4:
    on all three, `aria-required-children`, `aria-required-parent` (7 elements), `select-name` and `color-contrast` (10
    to 455 elements), plus `link-name` on the entity page and `scrollable-region-focusable` on the tree. OLS4 ◐, not ○:
    it supports keyboards and screen readers, with gaps. At `b702d22`, the same scan again finds nothing
    ([results](../research/S-5/grading/axe-uberon-browl-b702d22.json)). An automated audit doesn't cover everything: the rest of
    browl's accessibility pass is P-25.

[^45]: browl's navigation bar switches between automatic, light and dark
    ([dark](../research/S-5/grading/browl-p3-dark.jpg)). OLS4's pages look the same with the browser set to dark, and
    its stylesheet has no dark colors.

[^46]: Uberon heart at 390 × 844 ([browl](../research/S-5/grading/browl-p4-phone.png),
    [OLS4](../research/S-5/grading/ols4-p4-phone.jpg)), and with print styles at A4 width: browl's page is 2,989 px tall
    ([first page](../research/S-5/grading/browl-p4-print.png)), OLS4's 15,390 px, with its header, search box, 3-D
    models and all 95 tree paths ([first page](../research/S-5/grading/ols4-p4-print.jpg)). At `b702d22`, browl's
    page is 2,562 px tall in print (3 A4 pages; [first page](../research/S-5/grading/browl-p4-print-b702d22.png)), and needs no sideways
    scrolling at 390 px ([phone](../research/S-5/grading/browl-p4-phone-b702d22.png)).

[^47]: Pizza: with browl's default ranking (en, then untagged), CheeseyPizza shows its pt label, PizzaComQueijo, as
    nothing ranks higher. OLS4's menu offers en and pt, and in en shows local names where labels are only in pt (E3).

[^48]: Uberon's heart (`/purl.obolibrary.org/obo/UBERON_0000948` on browl) and home page, on both. browl's pages have a
    title, but no JSON-LD, microdata, RDFa or meta description; `/robots.txt` and `/sitemap.xml` return 404, and its
    source (`git grep` at `05ef040`, and again at `b702d22`, where `/robots.txt` and `/sitemap.xml` still return 404)
    has no sitemap or schema.org markup, only `noindex` on search results, admin pages, panels htmx loads, and pages
    also at another URL. Its pages are rendered on the server, so a crawler that follows links reads them without
    running JavaScript. OLS4 serves every URL the same HTML shell (title "Ontology Lookup Service (OLS)", an empty
    `#root`), `/sitemap.xml` included, with status 200; its
    [`robots.txt`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/public/robots.txt) allows everything. Rendered
    in Chromium (Playwright), heart's page gets the title `UBERON:0000948` and its definition as the meta description,
    from react-helmet
    ([`EntityPage.tsx`](https://github.com/EBISPOT/ols4/blob/972777b/frontend/src/pages/ontologies/entities/EntityPage.tsx#L189-L193)),
    but neither page has JSON-LD, microdata or RDFa. Graded on both the HTML served and the rendered page: the grade is
    the same, as neither has markup or a sitemap. They differ in what a crawler that doesn't run JavaScript sees:
    browl's whole page, OLS4's empty shell.

### Hosting and operations

These rows are about running the tool, so they also cover what the speed and resource tables measure.

| # | Feature | Full means | Source | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="o1"></a>O1 | Deployment[^49] | Published container images for amd64 and arm64, started with one command. | O-1 | ● Images for amd64 and arm64; `browl up` | ◐ Images for both, except Nextflow's (amd64); a load, then `docker compose up` | |
| <a id="o2"></a>O2 | Loading an ontology[^50] | An admin loads or replaces the ontology from a web page, without a command line. | A-2, A-4 | ● Upload page | ○ Command line: `dataload.sh` with a config file | |
| <a id="o3"></a>O3 | Input formats[^51] | RDF/XML, Turtle and OWL Functional Syntax, optionally compressed. | A-2 | ● All three, optionally gzipped | ◐ RDF/XML and Turtle, optionally gzipped; not OWL Functional Syntax | |
| <a id="o4"></a>O4 | Imports[^52] | `owl:imports` are fetched and served with the ontology. | U-1 | ● Fetched and loaded; listed on the home page | ● Fetched and loaded; imported entities marked | |
| <a id="o5"></a>O5 | Load progress and failures[^53] | The current stage while loading, and which stage failed and why. | A-5, A-6 | ● Stage boxes; the failed stage and why | ◐ Nextflow's steps in the terminal; a failed ontology isn't reported as a failure | |
| <a id="o6"></a>O6 | Canceling a load[^54] | An admin can cancel a running load, leaving the served ontology as it was. | A-10 | ○ Not yet. Planned (A-10) | ◐ The dataload can be stopped in the terminal | |
| <a id="o7"></a>O7 | Serving during a reload[^55] | The site keeps serving while a new version loads. | U-16 | ○ A "loading" page until the new version is ready | ◐ The dataload runs apart from the site; switching takes a restart | |
| <a id="o8"></a>O8 | Admin sign-in[^56] | Admin pages require sign-in; browsing doesn't. | A-1, A-7 | ● Google sign-in, for admin pages only | n/a No admin pages: loading is done from the command line | |
| <a id="o9"></a>O9 | Hosted at its own IRIs[^57] | The site can be served at the ontology's own base URL. | O-2 | ● IRIs under `BASE_URL` get their own paths | ○ Its own URL scheme | |
| <a id="o10"></a>O10 | Several ontologies per site[^58] | One deployment serves several ontologies. | A-9 (Later), OLS4 | ○ One per site. Planned (A-9) | ● Many per site | |
| <a id="o11"></a>O11 | License | The tool's license. Descriptive, not graded. | — | Apache 2.0 ([LICENSE](../LICENSE)) | Apache 2.0 ([LICENSE](https://github.com/EBISPOT/ols4/blob/972777b/LICENSE)) | |

[^49]: `docker manifest inspect`: `ghcr.io/jclerman/browl:0.2.1` and `browl-fuseki:0.2.1` are built for amd64 and arm64,
    as are OLS4's backend, frontend and dataload `:dev` images, but `ghcr.io/ebispot/ols4-nextflow:dev`, which runs
    OLS4's dataload, is amd64 only; S-5a built an arm64 one. OLS4 is deployed by running `dataload.sh`, then `docker
    compose up` ([README](https://github.com/EBISPOT/ols4/blob/972777b/README.md#deploying-ols4)).

[^50]: browl's `_browl/admin/upload` replaced pizza several times while grading. OLS4 has no admin pages.

[^51]: Pizza, converted with ROBOT: browl loaded `pizza.ofn.gz` (OWL Functional Syntax, gzipped) and a Turtle file (O4).
    OLS4's `rdf2json` step read `pizza.ttl.gz` (99 classes) but failed on `pizza.ofn` with "Content is not allowed in
    prolog": it parses with Jena, and reads anything it doesn't recognize as RDF/XML
    ([`OntologyGraph.java`](https://github.com/EBISPOT/ols4/blob/972777b/dataload/rdf2json/src/main/java/uk/ac/ebi/rdf2json/OntologyGraph.java#L74-L119)).

[^52]: A one-class Turtle ontology that imports pizza from GitHub: browl's home page lists the import, with its 2,332
    triples, and the class's parent Pizza is linked; OLS4's `rdf2json` step fetched it too, giving 100 classes, 99 of
    them marked imported.

[^53]: browl, HermiT on pizza: "Inference Failed: 2 unsatisfiable classes: …"
    ([screenshot](../research/S-5/grading/browl-o5-failed-load.png)). OLS4 runs `rdf2json` with errors ignored
    ([`ols_dataload.nf`](https://github.com/EBISPOT/ols4/blob/972777b/dataload/nextflow/ols_dataload.nf#L221)), so in
    S-5a NCBITaxon's out-of-memory failure ended with every step "Succeeded" and exit status 0; only
    `out/loading_report.txt` said `FAILED_NO_FALLBACK` ([S-5a](../research/S-5/README.md#1-load)).

[^54]: browl's status page has no cancel control. OLS4 has no admin page, but its dataload can be stopped in the
    terminal (Ctrl-C, or `docker stop`). The database reaches `out` only at its last steps (`create_postgres` in
    [`ols_dataload.nf`](https://github.com/EBISPOT/ols4/blob/972777b/dataload/nextflow/ols_dataload.nf#L362)), so a run
    stopped earlier leaves it as it was; not tried on the instance. ◐ because stopping it is a command-line step,
    without clean-up.

[^55]: browl, pizza uploaded again while its home page and API were fetched every 0.3 s: both returned 503 "Loading"
    until the load finished, as U-16 says; after the HermiT failure (R1), 503 "Not available" until the next upload.
    OLS4's dataload builds a new database apart from the running site, but writes it to the `out` directory that its
    PostgreSQL serves from ([`docker-compose.yml`](https://github.com/EBISPOT/ols4/blob/972777b/docker-compose.yml)), so
    switching takes a restart: 8.8 s from `docker compose up` to serving, for Uberon (Resource requirements). S-5b's
    script stops OLS4 before each load.

[^56]: The S-5b stacks run with sign-in off ([`browl-s5.env`](../research/S-5/browl-s5.env)), so this was checked with
    browl's tests: `test_admin_get_needs_sign_in`, `test_admin_post_and_poll_need_sign_in` and
    `test_public_pages_need_no_sign_in` in `tests/test_auth.py` pass. OLS4 is run from the command line (O2).

[^57]: browl gives IRIs under `BASE_URL` their own paths (`test_native_base` in `tests/test_urls.py`); the S-5b stacks
    are at `http://localhost:8001/`, so IRIs map to `/<host>/<path>` (E1). OLS4's URLs don't follow IRIs (E1).

[^58]: OLS4's dataload config lists ontologies; EBI's
    [`ebi_ontologies.json`](https://github.com/EBISPOT/ols4/blob/972777b/ebi_ontologies.json) has 129. S-5b loaded one
    per database. browl serves one at a time (A-4).

### FAIR support

The [FAIR principles](https://www.go-fair.org/fair-principles/) (Findable, Accessible, Interoperable, Reusable) are
mostly about an ontology and its publisher: whether it has persistent IRIs, a license, provenance. A host can't supply
those, but it can expose them or hide them. This table maps each principle to the rows above that grade what a host
contributes to it. A tool's grade for a principle comes from those rows: ● if all are ●, ○ if all are ○, and ◐
otherwise, followed in parentheses by the rows that fall short, each grade before its rows. Rows that don't apply to a
tool are left out. The grades are computed by [`fair_rollup.py`](../research/S-5/fair_rollup.py); run it after
regrading a row.

| Principle | What the host contributes | Rows | browl | OLS4 | BioPortal |
| --- | --- | --- | --- | --- | --- |
| F1 · Globally unique, persistent identifiers | Entities resolve at their IRIs. | [E1](#e1), [O9](#o9) | ● | ○ | |
| F2 · Rich metadata | The ontology's and each entity's annotations, shown in full and in standard form. | [E3](#e3), [E4](#e4), [E13](#e13), [D9](#d9) | ◐ (◐ [D9](#d9)) | ◐ (◐ [E3](#e3), [E13](#e13), [D9](#d9)) | |
| F3 · Metadata names the identifier | Home page and API give the ontology and version IRIs. | [E13](#e13), [D1](#d1) | ● | ◐ (◐ [E13](#e13)) | |
| F4 · Indexed in a searchable resource | Search within the site, and pages that web search engines can index. | [S1](#s1)–[S5](#s5), [P6](#p6) | ◐ (○ [P6](#p6)) | ◐ (◐ [S1](#s1), [S4](#s4); ○ [S5](#s5), [P6](#p6)) | |
| A1 · Retrievable by identifier, over a standard protocol | IRIs resolve over HTTP, to pages, RDF, JSON or the whole file. | [E1](#e1), [E12](#e12), [D1](#d1), [D4](#d4), [O9](#o9) | ● | ◐ (◐ [D4](#d4); ○ [E1](#e1), [E12](#e12), [O9](#o9)) | |
| A1.2 · Authentication where needed | Pages need no sign-in. browl's API needs a token, except its `info` and `ontology` routes; OLS4's needs none. | [O8](#o8), [D1](#d1) | ● | ● | |
| A2 · Metadata outlives the data | Not graded: it's the publisher's archive, not a host of the current version. | — | — | — | — |
| I1 · A formal, shared language | Axioms in a standard syntax; the ontology as RDF or by SPARQL. | [E5](#e5), [E12](#e12), [D3](#d3), [D4](#d4) | ◐ (○ [D3](#d3)) | ◐ (◐ [D4](#d4); ○ [E12](#e12), [D3](#d3)) | |
| I2 · Vocabularies that are FAIR | Not graded: it's about the ontology itself. | — | — | — | — |
| I3 · Qualified references to other (meta)data | Imports loaded and listed; entity mentions linked. | [O4](#o4), [E5](#e5), [E10](#e10) | ◐ (○ [E10](#e10)) | ● | |
| R1 · Many accurate, relevant attributes | Every annotation and axiom annotation shown. | [E3](#e3), [E4](#e4), [E13](#e13) | ● | ◐ (◐ [E3](#e3), [E13](#e13)) | |
| R1.1 · A clear usage license | The ontology's license shown as such. | [E14](#e14) | ◐ | ◐ | |
| R1.2 · Detailed provenance | Which version is served, how it was reasoned over, and when it was loaded. | [E13](#e13) | ● | ◐ | |
| R1.3 · Community standards | Standard input formats, API description and metadata vocabularies. | [O3](#o3), [D2](#d2), [D9](#d9) | ◐ (◐ [D9](#d9)) | ◐ (◐ [O3](#o3), [D9](#d9)) | |

Principles at each grade (A2 and I2 aren't graded): browl 6 ●, 6 ◐, 0 ○; OLS4 2 ●, 9 ◐, 1 ○.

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
  keeps recently rendered pages in memory (P-21), so its warm figures are mostly its page cache's; OLS4's reflect its
  own caches, PostgreSQL's and the operating system's.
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
at 12 CPUs and 7.65 GiB, each stack alone; browl at `b702d22` with its default settings, OLS4 at `972777b` with its
own. Times are p50 / p95 in milliseconds over 200 classes per ontology (5 hubs and 195 at random).

#### One visitor

**Entity pages in a browser:**

| Metric | Tool | Uberon, cold | Uberon, warm | RadLex, cold | RadLex, warm |
| --- | --- | --- | --- | --- | --- |
| Overview ready | browl | 45 / 79 | 44 / 74 | 40 / 58 | 34 / 47 |
| | OLS4 | 99 / 345 | 93 / 346 | 73 / 83 | 73 / 83 |
| Usage ready, direct | browl | 33 / 83 | 28 / 45 | 33 / 62 | 28 / 38 |
| | OLS4 | 127 / 367 | 115 / 370 | 95 / 100 | 94 / 100 |
| Usage ready, from the Overview: swap | browl | 14 / 65 | 14 / 51 | 16 / 31 | 15 / 32 |
| … Overview + swap | browl | 59 / 138 | 59 / 106 | 58 / 84 | 54 / 77 |
| Tree ready | browl | 45 / 79 | 44 / 74 | 40 / 58 | 34 / 48 |
| | OLS4 | 197 / 828 | 181 / 617 | 116 / 131 | 115 / 131 |
| Usage count shown | browl | 62 / 104 | 62 / 92 | 49 / 77 | 47 / 65 |

- **How much usage is shown:** browl's Usage tab shows its first page, up to 50 axioms; OLS4's "Related from" shows
  all its entities, up to 104 among the Uberon classes (6 API pages) and 403 among RadLex's (21).
- **OLS4's tree is slow or never finishes for some classes:** 6 of the 200 Uberon classes (3%) took over 10 s or
  never showed the class's node, in every pass, and are left out of its tree figures. UBERON_0004390's tree renders
  54,866 nodes in 18.9 s; for UBERON_1200281 the browser was still busy after several minutes. Reproduced without the
  measuring script. None of RadLex's did.
- browl's tree is in the page's HTML, so it's ready with the Overview.

**Server times** (one client; a page is all its requests: browl's HTML, Usage count and Usage panel; OLS4's API calls,
with its browser's parallelism), cold / warm p50: Uberon, browl 24 / 3, OLS4 53 / 50; RadLex, browl 24 / 3, OLS4
30 / 27. browl's warm pages come from its page cache, so its browser times above are almost all the browser's own
work.

**Search** (BENCHMARKS.md's queries, one client, first run after a cold start):

| | Autocomplete, 421 queries | Three-letter queries only, 300 | Full search, 121 |
| --- | --- | --- | --- |
| browl, Uberon | 27 / 31 | 27 / 30 | 32 / 44 |
| OLS4, Uberon | 2 / 19 | 2 / 6 | 9 / 34 |
| browl, RadLex | 14 / 19 | 15 / 18 | 17 / 20 |
| OLS4, RadLex | 3 / 15 | 3 / 5 | 6 / 51 |

OLS4's search box asks for suggestions only from three characters, after a 300 ms pause; its times are its API's, as it
renders results in the browser.

#### Under load

browl hasn't been tuned for many visitors yet ([#278](https://github.com/jclerman/browl/issues/278)), besides its
page cache. The other clients load other entities' pages, so they rarely hit it; the sweep below revisits pages, so
some of its requests do. With 16 other clients loading whole pages at the same time, warm (p50 / p95):

| | Overview ready, Uberon | Usage ready, direct, Uberon | Overview ready, RadLex | Usage ready, direct, RadLex |
| --- | --- | --- | --- | --- |
| browl | 239 / 323 | 243 / 377 | 200 / 268 | 229 / 321 |
| OLS4 | 136 / 436 | 166 / 485 | 101 / 138 | 126 / 180 |

**Throughput by number of clients** (pages/s; 30 s at each level, nothing else running, no errors in either):

| Clients | 1 | 2 | 4 | 8 | 16 | 32 |
| --- | --- | --- | --- | --- | --- | --- |
| browl, Uberon | 48 | 82 | 83 | 72 | 71 | 67 |
| OLS4, Uberon | 17 | 32 | 62 | 82 | 96 | 91 |
| browl, RadLex | 59 | 88 | 86 | 82 | 78 | 76 |
| OLS4, RadLex | 36 | 71 | 126 | 167 | 182 | 169 |

A browl page is three requests rendered on the server; an OLS4 page is eight or more API calls, rendered in the
browser. OLS4's default setup caps PostgreSQL at 10 connections (its dataload's `max_connections`) while its backend's
pool asks for up to 30, so from 16 clients PostgreSQL refuses connections; requests wait for one of the 10 rather than
fail.

## Resource requirements

So far, **Uberon** and **RadLex**, measured as above.

| | browl | OLS4 |
| --- | --- | --- |
| Load, file to serving, Uberon | 26.2 s and 24.5 s: upload 0.5, imports 1.6–1.8, store 5.4–6.1, pre-caching 16.8–17.3 s | 79–83 s dataload (three runs), then 8.8 s from `compose up` to serving |
| … RadLex | 21.4 s and 19.5 s: upload 0.3, imports 1.3, store 4.7–4.8, pre-caching 12.7–14.5 s | 79 s dataload, then 8.8 s |
| … after serving starts | Usage table built in 7.0–7.2 s (Uberon), 4.4–4.6 s (RadLex) | — |
| Disk, as served, Uberon | 285 MB: store 178, derived data 88, Usage table 19 | 290 MB of PostgreSQL |
| … RadLex | 248 MB: store 103, derived data 131, Usage table 14 | 358 MB of PostgreSQL |
| Disk, besides | the upload's copy (92 MB Uberon, 51 MB RadLex) | PostgreSQL's archive and the text-tagger database (108 MB Uberon, 131 MB RadLex); 2.1–2.2 GB of Nextflow work files during the load |
| Memory, idle after a restart | 0.97 GiB Uberon and RadLex: app 559–560, Fuseki 363, sandbox 70 MiB | 0.66 GiB Uberon, 0.73 GiB RadLex: backend 510–560, PostgreSQL 100–122, frontend 63 MiB |
| … idle straight after the load | 1.4–1.6 GiB (the app and Fuseki keep what the load used) | — |
| Memory during the load, peak | 1.7–2.1 GiB in all | 3.9 GiB sampled; `rdf2json` peaked at 3.4–3.5 GB |
| Memory, one visitor browsing | 1.0 GiB median, 1.2–1.3 GiB peak | 0.82–0.87 GiB median, 0.92–1.16 GiB peak |
| Memory, 16 clients browsing | 1.5 GiB (Fuseki 0.67–0.72 GiB, 0.37–0.38 GiB of it anonymous) | 1.5–1.7 GiB median, up to 1.8 GiB (backend up to 1.4 GiB) |

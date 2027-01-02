# Using browl

For anyone browsing an ontology on a browl site. No account or sign-in is needed, except to use most of the
[JSON API](#using-the-json-api), or to use the ontology from [an AI assistant](#using-an-ai-assistant).

**Contents:**

- [The home page](#the-home-page)
- [Downloading the ontology](#downloading-the-ontology)
- [The navigation bar](#the-navigation-bar)
- [Entity pages](#entity-pages)
- [Hierarchy trees](#hierarchy-trees)
- [Individuals](#individuals)
- [Search](#search)
- [URLs](#urls)
- [Using the JSON API](#using-the-json-api)
- [Using an AI assistant](#using-an-ai-assistant)
- [When the site is loading or unavailable](#when-the-site-is-loading-or-unavailable)

## The home page

The ontology's own page: its title, IRI and version, whether a reasoner was applied, and which, when it was loaded, how
many classes and properties of each kind it has, how many axioms and triples, links to download it
([Downloading the ontology](#downloading-the-ontology)), its annotations, the CURIE prefixes the site uses, and its
imports. An import that couldn't be loaded is listed in
red, with the reason, as its entities are missing from the site.

In a wide window, the annotations take the right-hand column, with the well-known ones first: title, description,
version, license, homepage, then the people who made it. The other panels are stacked on the left.

Long lists show their first few items, then a line such as "25 more values" or "230 more prefixes": click it to show
the rest. The rest are already in the page, so find-in-page searches them too, in browsers that search folded text.
An import that couldn't be loaded is never folded away.

The annotation-property count includes every declared annotation property, and each of OWL 2's built-in ones
(`rdfs:label`, `rdfs:comment`, `owl:versionInfo`, …) that the ontology or its imports use, declared or not, since OWL 2
doesn't require them to be declared. It leaves out other annotation properties that are used without being declared.
They still have pages, marked "undeclared", as OWL 2 DL requires them to be declared.

The site's root, `/`, goes to the home page, unless one of the ontology's entities has that URL.

![The home page of a small demo ontology, the Companion Animals Ontology: its IRI, version, reasoner, entity and axiom counts, links to download the reasoned ontology and the upload, each with its folded SHA-256, annotations, prefixes and imports](screenshots/home.png)

## Downloading the ontology

The home page's **Download** links get the ontology as the site serves it, and any other version kept from its load,
each with its file name, format and size:

- **The served ontology**, first: after reasoning, if a reasoner was applied (Turtle, its name ending in
  `-reasoned.ttl`); otherwise the file the admin uploaded.
- **As uploaded**, if a reasoner changed it: the admin's file, in its own format, gzipped (`.gz`) if it was uploaded
  that way.
- **As uploaded, converted from OWL Functional Syntax**, for an `.ofn` upload: the same file in Turtle, as the site
  loaded it.

The files don't include the ontology's imports: they list them, as the home page's Imports panel does.

Programs can download from fixed addresses, under `/_browl/download/`:

| Address | What it gets |
| --- | --- |
| `/_browl/download/served` | The served ontology: the same address whatever is loaded |
| `/_browl/download/uploaded` | The file as uploaded |
| `/_browl/download/uploaded-turtle` | An `.ofn` upload in Turtle; "not found" for any other upload |
| `/_browl/download/reasoned` | The reasoned ontology; "not found" if no reasoner was applied |

Add `.gz` to any of them (`/_browl/download/served.gz`) for the file gzipped; an upload that was gzipped is then
exactly the file uploaded. Without `.gz`, a client that accepts gzip, such as a browser, gets the file compressed on the
way and saves it plain. The API's `ontology` route (`/_browl/api/v1/ontology`) lists the versions there are, with
their addresses, formats and sizes. For example:

```sh
curl -OJ https://your.site/_browl/download/served.gz
```

Add `?format=` to any of them for another RDF format: `ttl` (Turtle), `rdfxml` (RDF/XML), `nt` (N-Triples) or `jsonld`
(JSON-LD), as in `/_browl/download/served?format=jsonld`. The first request for a format converts the version, which can
take a while for a large ontology; the result is kept until the next load. While another format is being converted, or a
new ontology is loading, a format not converted yet gets 503 with `Retry-After`; try again later. The ontology's own
address answers the same way to programs that ask for RDF ([Getting RDF](#getting-rdf)).

The addresses answer `HEAD`, and range requests, so an interrupted download can resume (`curl -C -`). The first request
for a file's gzipped form may take a few seconds to start, as the server compresses it first. While a new ontology is
loading, the addresses still get the current one. With no ontology to serve, they get the site's "loading" or "not
available" page instead, with status 503.

### Checking a download

Each Download link has a **SHA-256** under it: open it to see the file's checksum, and click it to select it for
copying. The API's `ontology` route gives the same, as each version's `sha256` (and, for an upload that was gzipped,
`gzip_sha256`, of the `.gz` file). To check a file you downloaded, compute its checksum and compare:

```sh
shasum -a 256 uberon.owl      # macOS
sha256sum uberon.owl          # Linux
```

A plain file's `.gz` form is compressed by the site, so it has no published checksum: check the file after
decompressing it (`gunzip`).

### Downloading again only when it changed

Each download has an `ETag` that names its exact bytes, and stays the same from load to load while the file does. So
fetching again is cheap: send the `ETag` you got, or the date of your copy, and an unchanged file gets the answer "Not
Modified" (304), with nothing to download. With `curl`:

```sh
curl -o uberon.owl -z uberon.owl https://your.site/_browl/download/served   # by your copy's date
curl -o uberon.owl --etag-save etag.txt --etag-compare etag.txt https://your.site/_browl/download/served
```

The date only says whether the site has loaded an ontology since; the `ETag` says whether the file itself changed.

## The navigation bar

On every page:

- The ontology's name, linking to its home page.
- The **search box**, with suggestions as you type ([Search](#search)). Press `/` anywhere to jump to it; the
  Advanced search page's "Press / to search" switch turns that shortcut off.
  **Advanced search** opens the full search page, with filters.
- Links to the tree pages, one for each kind of entity that has a hierarchy: **Classes**, **Object properties**,
  **Data properties** and **Annotation properties**; then **Individuals**, the list of every named individual
  ([Individuals](#individuals)). On a narrow screen they're under a **Browse** menu.
- The **theme switch**: automatic (follow your browser or system setting), light or dark. Your choice is remembered
  in your browser. Pages always print in the light theme.
- **API**: how programs can use the site's API, and how to get access to it ([Using the JSON API](#using-the-json-api)).
  Once you have access, your API tokens and connected AI assistants are there too. Admins also have an **Admin** link.
- **Sign in**, for admins ([Administering browl](admin.md)) and [users of the JSON API](#using-the-json-api). Once you're
  signed in, it's **Sign out**.

## Entity pages

Every declared class, property and named individual has a page, and so does every annotation property the ontology or
its imports use, declared or not. An undeclared property gets the kind OWL tools such as Protégé would give it: one
used in a restriction or with a range, for example, is an object or data property, not an annotation property. At the
top:

- Its **name**, chosen from its labels by the site's ranking of name properties and languages, and its kind (class,
  object property, …). The same name is used wherever the entity is linked. An entity without a label, such as a
  built-in annotation property like `rdfs:comment`, is named by its CURIE, else its IRI. A built-in one the ontology
  labels shows its CURIE after the label in the annotation-property tree and hierarchy column, as in "Definition
  (rdfs:label)". An annotation property that's used but not declared in the files you uploaded, as OWL 2 DL requires,
  is marked "undeclared" beside its kind, and beside its name in the annotation-property tree, even after a reasoner
  ran; OWL 2's built-in ones never are.
- A **Deprecated** badge after its kind, if the ontology or its imports mark it deprecated (`owl:deprecated true`).
  Wherever the site names a deprecated entity, in trees, links, axioms and search results, its name is struck
  through, and screen readers hear "(deprecated)" after it. In search results it comes after the entities whose
  values match the search as well as its do.
- Its **IRI**, in a section that unfolds, and its **CURIE** (a short form such as `UBERON:0000955`) when it has one.
- Its **RDF**, in a section beside the IRI that unfolds to a link for each format, under **Download**: Turtle,
  RDF/XML, N-Triples and JSON-LD. Each link downloads the triples the page's annotations and axioms come from (see
  [Getting RDF](#getting-rdf)).

Below, in tabs:

- **Overview**: two panels, side by side.
  - **Annotations**: labels, synonyms, definitions, comments, cross-references and the like, grouped by property.
  - **Logical axioms**, in [Manchester syntax](https://www.w3.org/TR/owl2-manchester-syntax/): the entity's parents
    (SubClass Of), equivalent classes, and for a property its domains, ranges and characteristics; for an individual,
    its types and property assertions. Axiom keywords (`SubClassOf`) and constructors (`some`, `and`) each have a
    color of their own, apart from the names. An axiom with more than one set of parentheses, here or on the Usage
    tab, is broken across lines by its structure, each level of nesting a step in; copied, it's still Manchester
    syntax.

  Annotations on an annotation or axiom (such as the source of a definition) are shown with it, in a muted box. A
  property with many values, such as dozens of synonyms, shows its first five, then a line that opens the rest, as on
  the home page. Each panel scrolls on its own.
- **Usage**: the axioms of *other* entities that mention this one, grouped by the entity that states them, with a total
  count and pages of results. Heavily used entities may say "Preparing…" for a while after a new ontology is loaded.
- **Individuals**, on a class that has any: the named individuals whose type is the class itself, not one of its
  subclasses, with their count, by name, in pages of 50 ([Individuals](#individuals)).

Every entity mentioned in an axiom or as a value is a link to its page. So are the entities that definitions, comments
and other prose mention, here and on the home page, by name (a label or an exact synonym), by CURIE or ID, or by IRI.
Point at such a link to see the entity's name, if the text puts it differently.

- A mention with a dotted underline can mean several entities, for example two with the same synonym. Click it, or press
  Enter on it, to choose one from a list; press Escape or click elsewhere to close the list. A list has at most 50, and
  says if there are more.
- The page's own entity isn't linked. In such a list, it's marked "this page".
- Deprecated entities aren't linked, unless the site's operator turned that on.
- The match is by words alone, so a link can be wrong: a word in a definition may be another entity's name by
  coincidence. The operator can turn off links by name.
- Annotations on an annotation, and very long text past the part that's shown, have no such links. If a page has a great
  deal of prose, or mentions a great many entities, only the first part of it may have them.

![The page of the class "dog": its hierarchy column on the left, then its annotations (labels in three languages, a cross-reference, a definition with its source, synonyms) and its logical axioms](screenshots/entity-overview.png)

![The Usage tab of the class "person": six axioms of other entities that mention it](screenshots/entity-usage.png)

Beside the tabs, the **hierarchy column** shows where the entity sits: its ancestors, merged into one tree, and its
direct children, with each node's number of children and of all descendants. It can show the entity's siblings, be
widened by dragging its edge, or folded away. An IRI that's in more than one hierarchy (say, both a class and an
individual) gets a tree for each. **Full tree**, beside its heading, opens the [tree page](#hierarchy-trees) at the
entity, highlighted among its neighbors, with its ancestors open; for an individual, at its first type, by name. Beside
each ancestor, it shows at most 50 of its siblings; "Show the previous …" and "Show the next …" add 50 more at a time.

**Scroll as one page**, a switch at the end of the line with the CURIE, puts the whole page in one scroll, with no
panel scrolling on its own. It's used automatically on small screens and for printing, and your choice is remembered
in your browser.

Equivalent classes each keep their own page, and each page lists the others under **Equivalent To**.

Some IRIs share a page address, typically the `http` and `https` forms of one IRI. Their address then shows a page for
choosing between them.

Named individuals' pages show their types and property assertions, and where they sit in the class hierarchy:

![The page of the named individual "Rex": its types (pet, inferred by the reasoner, and retriever), and its object and data property assertions](screenshots/individual.png)

## Hierarchy trees

The tree pages show each hierarchy from its roots. Beside each node's name are the number of its children and of all its
descendants, such as "5 ch · 47,947 desc"; point at them to see the words in full. A class with two parents counts under
both, but only once under an ancestor they share. Equivalent classes appear as one node. Expand a node to load its
children. The trees work from the keyboard: arrow keys move through them and open and close nodes. If deep nodes don't
fit in the window, scroll the page sideways; the navigation bar stays in place.

The page's address names the nodes you have open, so you can bookmark or share the tree as you see it. If you follow a
link and go back, or reload the page, the same nodes are open and you're at the same place. An address holds at most 100
open nodes, fewer if their IRIs are long, and a page shows about 5,000 nodes; any others show closed. Each list shows up
to 500 nodes again, those around your place if "Show the next …" or "Show the previous …" added it.

To see at a glance where the ontology's weight is, use the **Bars** box beside the page's title. It has a chip for each
kind of count, to turn on or off:

- **Descendants** moves each descendant count onto a bar.
- **Usages**, on the property trees, shows how many times each property is used, such as "173 uses", also on a bar.

Each kind of bar has its own column and color, and is drawn against the largest count of its kind in the whole
hierarchy. With a chip on, choose the bars' scale: **Linear** shows true proportions, so where most of the ontology is,
and **Log** makes smaller counts easier to compare. Try **Log** if a few properties have most of the uses. To move the
bars closer to the names or further away, drag the faint line just left of them, or focus it and press the left and
right arrow keys; double-click it to put them back.

The box stays in view as you scroll, except in a very short window. The bars stay in place as you scroll sideways, and
the names slide under them. A long name fades out as it nears its bar: point at it, or scroll, to see it whole. Your
browser remembers the chips, the scale and the bars' place.

![The class tree, with living thing, animal, pet, vertebrate and mammal open, each node with its counts of children and descendants](screenshots/tree.png)

### Usage counts

A property's usage count is the number of axioms and annotations that use it, leaving out those that only describe
properties: sub-property, equivalent, disjoint and inverse properties, domains and ranges. So it can be lower than the
count on the property's **Usage** tab; on a tree page, point at it, and a tooltip says how many were left out, if any.
It doesn't include the uses of its sub-properties. A property with no count has no such usages, though it may still
group sub-properties that do.

While **Usages** is on, the hierarchy column on properties' pages shows the counts too, beside the names.

For a while after a new ontology is loaded, a note may say "Usage counts are being prepared" instead. Choose its
**Reload** link to look again; you keep your place.

![The object property tree with the Descendants and Usages chips both on: has part, made for, and related to, open to show eats, has owner and owns, with a column of blue bars for descendants and one of amber bars for usages; related to has 3 descendants and no usages of its own](screenshots/tree-properties.png)

## Individuals

Named individuals have no hierarchy, so instead of a tree, **Individuals** in the navigation bar lists them all, by
name, in pages of 50, each with its types. An individual with no named type is listed too.

A class's **Individuals** tab lists the individuals typed with that class directly (asserted, or inferred when the
site's reasoner ran), each with its other types. An individual typed with both a class and one of its ancestors is
listed under both. Each line shows at most five other types, then how many more there are.

![The list of every named individual in the demo ontology, with their types: Alice, a person; bag of kibble, a kibble; Rex, a pet (inferred by the reasoner) and a retriever; Tom, a cat and a pet](screenshots/individuals.png)

## Search

Type in the search box for suggestions; choose one to go to its page, or press Enter for the full results.

![Suggestions for "do": dog, cat (by its synonym "domestic cat") and house dog](screenshots/search-suggestions.png)

- A value matches when it starts with what you typed, or one of its words does. Case and accents are ignored.
- Exact matches come first, then matches of the whole value, then matches of a later word; within each, the site's
  preferred name properties and languages rank first, then shorter values.
- By default, search covers the entities' names, IDs and synonyms.
- An entity's CURIE (`GO:0008150`, `rdfs:comment`) or full IRI finds it first, and the start of a CURIE (`GO:0008`,
  `rdfs:com`) suggests the entities whose CURIEs start with it. A CURIE can use any prefix the site knows (the
  ontology's, the built-in ones such as `rdfs` and `obo`, and any the site adds); its prefix may be typed in another
  case (`go:0008150`) if that matches only one prefix, but the rest must be exact. Pressing Enter on an entity's
  CURIE or IRI opens its page; if the IRI names several entities (e.g. a class that is also an individual), the full
  results list it first.
- A CURIE's prefix and the part after its colon also count as words: `GO` or `rdf` suggests the CURIEs with prefixes
  starting with it (`GO:…`; `rdf:…` and `rdfs:…`), and `0008` or `comm` the CURIEs whose second part starts with it
  (`GO:0008150`, `rdfs:comment`), case ignored (for a prefix, as above). These come after every name and value
  match, so typing a few letters never crowds names out, and pressing Enter on them shows the results rather than
  opening a page.

Words match in the order you type them, and the last may be partly typed: "heart mus" finds "heart muscle". To find them
in any order, set **Word order** to **Any**, which appears in the suggestions, and above the results, once you type two
words: "lung lobe" then finds "lobe of lung". Each word must then be complete, so suggestions may disappear until you
finish the last one. Only spaces separate words, so "T-cell" is one, and a search takes at most 10 different ones. The
choice stays on while you search from the results page, and is off again on other pages.

The **Advanced search** page lists every result, with filters:

- **Entity types**: classes, the kinds of property, named individuals. None checked means all.
- **Properties**: which annotation properties to search, listing every property the ontology has values of, with how
  many. None checked means names, IDs and synonyms.
- **Sub-properties**: whether to include their values (e.g. a value of a sub-property of `rdfs:label` then counts as a
  label).
- **Deprecated entities**: include them, exclude them, or find only them.

![The Advanced search page for "dog": filters by entity type, property, values and deprecation on the left, results on the right](screenshots/search-results.png)

You can also leave the search box empty: choose entity types, or leave out deprecated entities or ask for only those,
and press **Search** to list every such entity by name. The filters by property and sub-property then have no text to
apply to, and the page says so if you set any.

A search from the Advanced search page uses its filters; a search from any other page doesn't. To filter those
too, set the filters and press **Apply selected filters to all searches**, in the **Saved filters** row under them. The
search box then shows **Filtered**; it opens the Advanced search page with the saved filters checked, as **Advanced
search** does. There the row says whether the filters checked are the saved ones, and lets you **Show** the saved
ones, **Update** them to those checked, or **Clear** them. The filters are kept in this browser only, until the site
loads a new ontology or a new version of it.

Search finds named individuals too.

## URLs

Each entity's page address follows from its IRI:

- An IRI under the site's own address is served at its own path: on a site at `https://example.org/`, the entity
  `https://example.org/onto/Foo` is at `https://example.org/onto/Foo`. So an ontology can use the site as its IRIs'
  home, and its IRIs resolve.
- Any other `http` or `https` IRI is served under its host name: `http://purl.obolibrary.org/obo/UBERON_0000955` is at
  `/purl.obolibrary.org/obo/UBERON_0000955`.
- Anything else (a `urn:` IRI, one with a query string or a port) is at `/_browl/iri?iri=…`, with the IRI encoded.

Hash IRIs such as `http://example.org/onto#Foo` work as they are, but need JavaScript, since browsers don't send the
part after `#` to the server. Everything else works without JavaScript.

An address that isn't an entity's shows "not found". browl's own pages (search, trees, admin) are all under
`/_browl/`, so they never clash with an entity's address.

### Getting RDF

Programs can ask any entity's address for its RDF rather than its page, with the HTTP `Accept` header: `text/turtle`
(Turtle), `application/rdf+xml` (RDF/XML), `application/n-triples` (N-Triples) or `application/ld+json` (JSON-LD), with
quality values to rank them. A browser, or a request that ranks HTML as high, gets the page. For example:

```sh
curl -H 'Accept: text/turtle' https://your.site/purl.obolibrary.org/obo/UBERON_0000948
```

An entity's RDF is the triples its page shows: its own, with the blank nodes in its class expressions, the axioms that
mention it, the annotations on these axioms, and the types of the entities they name, with the ontology's prefixes. The
same triples download from the page's **RDF** links, at `/_browl/rdf?iri=…&format=…` (`ttl`, `rdfxml`, `nt` or
`jsonld`), which work for hash IRIs too. Either way, a program that accepts gzip gets the RDF gzipped, as the downloads
are: `curl --compressed` decompresses it, and `-H 'Accept-Encoding: gzip'` keeps it compressed. A very large entity's
RDF (over 8 MB of N-Triples, by default) gets an error that points to the whole ontology's download instead.

The ontology's own address answers with the whole ontology, as served, by redirecting to its download in the format
asked for ([Downloading the ontology](#downloading-the-ontology)). So does a hash IRI's under it: a program asking for
`http://example.org/onto#Foo` sends only `http://example.org/onto`, and gets the whole document, which describes
`#Foo`; for `#Foo`'s own triples, use its RDF link. Each page also names its RDF links in its `<link rel="alternate">`
elements and in `Link` headers, so a program needn't parse it to find them. JSON is at the
[JSON API](admin.md#the-json-api-and-its-tokens)'s own addresses, not by `Accept`.

## Using the JSON API

Programs can read what the pages show as JSON. The API's docs, at `/_browl/api/v1/docs`, are open to anyone, and
[Administering browl](admin.md#the-json-api-and-its-tokens) describes its routes, such as `classes`, which lists every
class, and `mentions`, which finds the entities that a text of yours mentions. Most of them need an API token.

**API** in the navigation bar opens the **API access** page, at `/_browl/api-access`, which says what to do next to get
one, and whom to ask if the site's operator has given a contact. It's open to anyone. The API's own refusals give its
address too, and signing in with an account that hasn't been added opens it. To get a token:

1. Ask an admin of the site to add your Google account's email address.
2. Choose **Sign in** in the navigation bar, and sign in with that account. You return to the page you were on.
   Then choose **API** in the navigation bar, and the **Tokens & Connections** tab on that page.
3. Give the token a label, such as the name of the program that will use it, and choose **Create**. Each of your tokens
   needs a label of its own.
4. Copy the token at once, as it isn't shown again, and send it with each request:

   ```sh
   curl -H "Authorization: Bearer browl_…" "https://your.site/_browl/api/v1/entity?iri=http://purl.obolibrary.org/obo/UBERON_0000948"
   ```

An admin can also create a token for you, and send it to you. You then needn't sign in at all: use it as in step 4. It's
yours like the others: it's on your **Tokens & Connections** page, with who issued it, and you can revoke it there. If
it reached you in a way others could have read, such as an email, create a token of your own and revoke that one. Admins
can see that you have a token, its label and when it was last used, but not the token itself, and can revoke it.

Your tokens are read-only: they can use every route but those for admins. The page lists your tokens, with each one's
type and when it was created and last used, in your browser's time zone. **Revoke** one you no longer need, or that may
have leaked; it stops working at once. Your tokens also stop working if an admin removes you.

While you're signed in, the docs' **Try it out** works without a token.

To search, use the `search` route. By default it finds only names that are the whole text. With `match=phrase` it also
finds those that have the text as a phrase, from the start of a word, as the web search does. The last word may be
partly typed: `q=heart mus` finds "heart muscle". (`match=all` is the old name for this, and still works.) With
`match=any-order` it finds the names that have all the words, in any order: `q=lung lobe` finds "lobe of lung". Each
must then be complete, the last one too. Only spaces separate words, so `T-cell` is one, and a search takes at most 10
different ones.

## Using an AI assistant

AI assistants, such as chat apps and coding agents, can search and read the ontology for you through MCP, the Model
Context Protocol. You can then ask questions in your own words, such as "what are the parts of the heart?" or "which
terms does this report mention?" The assistant can only read, and links the entities it names to their pages.

The assistant reads the ontology's text as it is, whoever wrote it, so if it has other tools too, have it ask you before
it acts with them.

### Add the site to your assistant

The **API access** page gives the address of the site's MCP server, `https://your.site/_browl/mcp`. Add it in the
assistant's settings, as a remote or custom MCP server (in Claude's apps, a custom connector). In Claude Code, run the
command below. Without `--scope user`, it would work only in the folder where you ran it:

```sh
claude mcp add --scope user --transport http ontology "https://your.site/_browl/mcp"
```

The assistant can now connect, list its tools, and describe the ontology. For the rest, it needs access.

### Give it access by signing in

This is the simplest way, with no token to copy. Your account needs access to the site, as for
[the JSON API](#using-the-json-api). Do either of these:

- **Sign in right away,** if the assistant's settings offer it. In Claude Code, enter `/mcp` and choose the server. In
  Claude's apps, choose **OAuth** as the sign-in method when you add the connector.
- **Ask a question.** When the assistant first needs access, it asks you to sign in. Claude Code may tell you to use
  `/mcp`. Claude's apps show a **Connect** button, even if the connector's sign-in method is **No sign-in**, which
  Claude may choose itself.

Your browser opens browl, which has you sign in, if you haven't, then shows which assistant is asking and where it
returns to. Approve it only if you just asked for this. The assistant can then read the ontology, and nothing else, even
if you're an admin.

To see your connected assistants, choose **API** in the navigation bar, then the **Tokens & Connections** tab. Each has
a **Disconnect** button, which stops its access at once. One that goes unused for 30 days is disconnected automatically.
If an assistant asks you to sign in again, just do so.

ChatGPT should work this way too: browl does what OpenAI's docs describe, but we haven't tried it. An assistant that
identifies itself in another way than by a web address (a Client ID Metadata Document) can't sign in; give it a token.

### Give it access with an API token

This suits scripts and services, and assistants that can't sign in. Get a read-only token, as for
[the JSON API](#using-the-json-api), and put it in the assistant's settings, never in a chat.

- **Claude Code:** run this, with your site's address and your token:

  ```sh
  claude mcp add --scope user --transport http ontology "https://your.site/_browl/mcp" --header "Authorization: Bearer browl_…"
  ```

- **Claude's web, desktop and mobile apps:** add a custom connector with the address, and set its `Authorization` header
  to `Bearer browl_…`. On Team and Enterprise plans, an owner does this for everyone, with one token, for which a
  [service token](admin.md#the-json-api-and-its-tokens) suits.
- **Codex, Gemini CLI and VS Code** can send a token too, by their own docs: see what those say about remote MCP
  servers. We've tried only Claude Code. Any other assistant needs a setting for the server's headers, or for a bearer
  token.
- **Grok Build** (formerly Cursor): sign in instead, if it offers to. It's reported to ignore a token where a site
  offers sign-in, as browl does over HTTPS. We haven't tried it.
- **ChatGPT on the web** can't send a token, so sign in instead.

If the assistant says that it needs access, sign in, or check that its settings have the token. If it can't connect at
all, check the token: a wrong or revoked one is refused. The page `/_browl/mcp-tools` describes what the assistant can
do, tool by tool, and is open to anyone.

## When the site is loading or unavailable

While an admin loads a new ontology, the site goes on serving the current one, perhaps more slowly, then switches to the
new one. It may have none to serve, though: before the first load, if the admin had to take the current ontology down to
make room, or while browl rebuilds its data after an upgrade. Then every page shows a "loading" page, with the load's
progress kept up to date, and reloads itself once the site is back. If no load is running either, or it failed, pages
say the site isn't available; try again later.

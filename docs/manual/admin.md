# Administering browl

For admins: loading the ontology browl serves, and managing who else is an admin. Everything here is under the admin
pages, `/_browl/admin/` on your site, linked as **Admin** in the navigation bar (on a narrow screen, under its Browse
menu).

**Contents:**

- [Signing in](#signing-in)
- [Uploading an ontology](#uploading-an-ontology)
- [Following a load](#following-a-load)
- [Imports](#imports)
- [When a load fails](#when-a-load-fails)
- [Managing admins](#managing-admins)
- [The JSON API and its tokens](#the-json-api-and-its-tokens)
- [The API docs](#the-api-docs)

## Signing in

Choose **Admin sign-in** in the navigation bar and sign in with Google. If your browser is signed in to several Google
accounts, Google asks which; choose the one your operator or another admin listed. A signed-in account that isn't an
admin's is refused the admin pages.

A sign-in lasts 12 hours. **Sign out** in the navigation bar ends your sign-ins on every device.

If the operator has turned sign-in off for development (`AUTH_DISABLED`), there's no sign-in, and everyone is an admin.

## Uploading an ontology

browl serves one ontology at a time. Uploading replaces the current one once the new one is ready.

On the **Upload** page:

1. **Choose a reasoner:**
   - **None** serves the ontology as uploaded: its asserted axioms and hierarchy.
   - **ELK** classifies the ontology first, adding the inferred subclass relations to the hierarchy. It's fast, and
     handles very large ontologies, but supports only the OWL 2 EL profile; axioms outside it are ignored when
     reasoning, though they're still served.
   - **HermiT** classifies with all of OWL 2 DL. It's complete but can be much slower; on a large or expressive
     ontology it may reach the operator's time or memory limit.

   Inferred axioms are served as if asserted; browl doesn't yet mark which are inferred.
2. **Choose the file**, or drop it on the form, in one of:

   | Syntax | File name ends in |
   | --- | --- |
   | Turtle | `.ttl` |
   | RDF/XML | `.rdf` or `.owl` |
   | OWL Functional Syntax | `.ofn` |

   Any of these may be gzipped, with `.gz` after the suffix (`uberon.owl.gz`), which makes the upload much faster on
   a slow connection: gzip shrinks an ontology 6–30×. Other compression (zip, bzip2, xz) isn't accepted; decompress the
   file, then gzip it (`gzip uberon.owl`). OWL/XML, OBO and N-Triples aren't accepted yet; convert them first, e.g.
   with [ROBOT](https://robot.obolibrary.org/convert) (`robot convert -i in.obo -o out.owl`). browl checks that the
   file's start looks like the syntax its name says before it starts the load, so a mislabelled file is refused at
   once, with the current ontology left alone. The largest upload accepted is set by the operator (20 GB by default);
   a gzipped file may decompress to that size, and be at most a fifth of it as uploaded.
3. **Upload.** A progress bar shows the upload. Once the file has arrived, the load starts, and the page shows its
   progress.

While a load runs, a second upload is refused. There's no way yet to cancel a load once it has started.

![The Upload page: a reasoner chosen (ELK), a file chosen, the Upload button, and the last load's status below](screenshots/admin-upload.png)

## Following a load

A load goes through these stages, which the **Status** page (and the upload page under its form) shows as a row of
boxes, with each stage's time and, for the running one, what it's doing:

| Stage | What happens |
| --- | --- |
| **Upload** | The file arrives |
| **Read Ontology** | The ontology is parsed and its `owl:imports` fetched ([Imports](#imports)); an OWL Functional Syntax file is converted to Turtle |
| **Infer Axioms** | The chosen reasoner runs; shown as **No Reasoner** if none was chosen |
| **Store Triples** | The ontology is loaded into a new triple store and checked |
| **Pre-Cache** | Display names, the hierarchies and their counts, and the search index are computed |
| **Publish** | The site switches over to the new ontology |

Each box's label says whether its stage is to come, running (e.g. "Storing Triples"), done ("Triples Stored") or
failed ("Storing Failed").

![The Status page of a finished load: six stages, each done, with ELK as the reasoner](screenshots/admin-status.png)

Meanwhile, every page of the site shows a "loading" page with the load's progress, for visitors and search engines
alike; the admin pages stay available. Small ontologies load in seconds, Uberon included, and NCBITaxon
(2.6 million classes) several minutes. Reasoning can take much longer.

After a load, browl keeps working in the background on the table behind each entity's **Usage** tab; the status
page's **After publishing** panel shows its progress. Until it's done, the Usage tabs of the most heavily used entities
say "Preparing…"; everything else works.

The site also shows "loading" when the operator has upgraded browl or changed a setting that changes how pages are
built: browl then rebuilds its derived data from the ontology already loaded, which the status page shows as a
**Pre-Cache** stage. No upload is needed.

## Imports

browl follows the ontology's `owl:imports`, and their imports in turn, and serves the imported ontologies beside it:
their entities get pages and appear in the trees and search.

- Only `http` and `https` IRIs at public addresses are fetched, with limits on size, time and the number of imports.
- An import that can't be fetched or parsed is **dropped**: the load goes on without it, and the ontology's home page
  lists it in red, with the reason. Upload it merged into your ontology (e.g. with `robot merge`) if you need it.
- With a reasoner, dropped imports are left out of reasoning too. Rarely, the reasoner finds an import that browl's
  own reading of the file didn't (in a file written oddly, or crafted to hide one); the load then fails, naming the
  import, rather than letting the reasoner fetch it. Merge that import into the upload, or remove its `owl:imports`
  statement.

The home page lists every import with its triple count, or why it was dropped.

## When a load fails

The status page says which stage failed and why, and the site shows "not available" until a load succeeds: browl
doesn't go back to serving the previous ontology. Fix the problem and upload again (perhaps with another reasoner), or
upload the previous ontology to restore it. The common reasons:

| Reason | What to do |
| --- | --- |
| Parse error | The file isn't valid in its syntax; the message quotes the parser. Check it with ROBOT or Protégé |
| Inconsistent ontology | The reasoner found the ontology inconsistent. Fix it, or upload without a reasoner |
| Unsatisfiable classes | The reasoner found classes that can have no members; the message lists them. Fix them, or upload without a reasoner |
| Time limit | The reasoner ran past the operator's time limit. Try ELK, or ask the operator to raise `REASONER_TIMEOUT_S` |
| Memory limit, or killed | The reasoner ran out of memory. Try ELK, or ask the operator to raise `REASONER_MAX_HEAP` |
| Stack overflow | The reasoner hit very deeply nested expressions. Try the other reasoner |
| Disk space | The server's disk filled; ask the operator |
| An import the reasoner found but browl didn't | See [Imports](#imports) |
| Interrupted by restart, or by shutdown | The server restarted during the load. Upload again |

## Managing admins

The **Admins** page lists the admins:

- **Seed admins**, set by the operator (`SEED_ADMINS`). They can't be removed here.
- **Admins added here**, with who added them and when.

To add one, enter their Google account's email address. Addresses match whatever their case, and Gmail addresses
whatever dots they have before the `@`. To remove one, choose **Remove**. Removing yourself takes effect at once: the
admin pages refuse you from your next request.

## The JSON API and its tokens

browl serves what its pages show as JSON too, for programs: routes under `/_browl/api/v1/`, documented, with
every model, at `/_browl/api/v1/docs`, which anyone may open. An entity is named by its IRI, as in
`/_browl/api/v1/entity?iri=…`, and a paged route takes `page` and `page_size` and answers with `page`, `page_size`,
`total`, `total_exact` and `items`. Usage (`/_browl/api/v1/entity/usage?iri=…`) is paged by subject: each item is one
subject's axioms that use the entity, with how many usages it has. Search (`/_browl/api/v1/search?q=…`) finds only exact
matches unless asked for `match=all`, and says which property each result matched through, or that it matched by its
CURIE or IRI (`matched_by`).

![The JSON API's docs: its title and description, the Authorize button, the download routes for a version of the ontology, plain or gzipped, and for an entity's RDF, the public routes info and ontology, then the Ontology routes, with the entity route open to show its iri parameter and a Try it out button](screenshots/api-docs.png)

`info` (browl's version), `ontology` (the home page's data, with the ontology's downloads) and the docs are public, as
are the downloads themselves, under `/_browl/download/` ([Downloading the ontology](user.md#downloading-the-ontology)),
which the docs list too. The other routes need an API token, sent as `Authorization: Bearer` and the token, or an admin
signed in (so the docs' **Try it out** works for you):

```sh
curl -H "Authorization: Bearer browl_…" "https://your.site/_browl/api/v1/entity?iri=http://purl.obolibrary.org/obo/UBERON_0000948"
```

Two routes are for admins only. `DELETE /_browl/api/v1/caches` changes state: a page's axioms that failed to render
twice, or ran out of memory once, aren't rendered again until the next load, and say they can't be shown; this route
forgets those failures, and clears the page cache, so they're tried afresh:

```sh
curl -X DELETE -H "Authorization: Bearer browl_…" "https://your.site/_browl/api/v1/caches"
```

`GET /_browl/api/v1/caches` reports browl's in-memory caches, the page cache first. Each has a `kind`, `page` or
`function`, which says which fields it has; a field its kind lacks is left out. Each has its name (`page` for the page
cache, else a cached function's module and name), how many lookups found an entry (`hits`) and how many didn't
(`misses`), its most entries (`maxsize`: `PAGE_CACHE_SIZE` for the page cache; for a function, null if it has no limit)
and how many it has (`size`). The page cache also has the most bytes its pages take (`maxbytes`, `PAGE_CACHE_MAX_MB` in
bytes, or null if `0`) and how many they take (`bytes`), the most one page takes (`maxentrybytes`), how many times a
page wasn't kept as larger than that (`rejected`; each request counts), and its largest page's bytes (`largest`, null if
it's empty). A load, or the `DELETE` above, empties the page cache and sets its counts to 0.

On the **API tokens** page, give a token a label and choose **Create**. A token is `browl_` and a random UUID, such as
`browl_0b6c8f3e-6f1a-4c5d-9e2b-7a4d1c3e5f60`. It's shown once, then: copy it at once.
browl keeps only a digest of it, so can't show it again; create another if you lose it. The page lists your tokens,
with when each was created and last used; **Revoke** one to stop it working at once. A token works only while its
owner is an admin: removing an admin deletes their tokens, so adding them back doesn't bring the tokens back, and so
does dropping a seed admin from `SEED_ADMINS`, at the next start. Each admin sees and revokes only their own.

![The API tokens page just after creating a token labelled notebook: the new token, browl_ and a UUID, in a box saying to copy it now as it isn't shown again, above the list of tokens and the form to create another](screenshots/admin-tokens-created.png)

![The API tokens page listing two tokens, ci and notebook, each created today, never used, with a Revoke button](screenshots/admin-tokens.png)

While a load runs, or no ontology is loaded, the API answers 503, with `Retry-After` while a load runs.

## The API docs

The admin pages include the interactive documentation of all browl's HTTP routes, the admin routes and the JSON API's,
at `/_browl/admin/docs`. It's for developers and integrators; the JSON API's own docs are public, as above.

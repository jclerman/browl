# Administering browl

For admins: loading the ontology browl serves, and managing who else has access. Everything here is under the admin
pages, `/_browl/admin/` on your site, linked as **Admin** in the navigation bar (on a narrow screen, under its Browse
menu).

**Contents:**

- [Signing in](#signing-in)
- [Uploading an ontology](#uploading-an-ontology)
- [Following a load](#following-a-load)
- [Canceling a load](#canceling-a-load)
- [Imports](#imports)
- [Language tags](#language-tags)
- [When a load fails](#when-a-load-fails)
- [Managing users](#managing-users)
- [The JSON API and its tokens](#the-json-api-and-its-tokens)
- [Connected AI assistants](#connected-ai-assistants)
- [Creating a token for a user](#creating-a-token-for-a-user)
- [Managing users with a script](#managing-users-with-a-script)
- [The API docs](#the-api-docs)

## Signing in

Choose **Sign in** in the navigation bar and sign in with Google. If your browser is signed in to several Google
accounts, Google asks which; choose the one your operator or another admin listed. A signed-in account that isn't an
admin's is refused the admin pages. Signing in opens the Upload page for an admin. A user who isn't an admin returns to
the page they were on; their tokens and connected AI assistants are under **API** in the navigation bar, on the
[**Tokens & Connections**](#the-json-api-and-its-tokens) tab. An account that no one has added goes to the API access
page, which says how to get access.

A sign-in lasts 12 hours. **Sign out** in the navigation bar ends your sign-ins on every device.

If the operator has turned sign-in off for development (`AUTH_DISABLED`), there's no sign-in, and everyone is an admin.

## Uploading an ontology

browl serves one ontology at a time. Uploading replaces the current one once the new one is ready. Until then, and if
the load fails, the site keeps serving the current one, unless you choose otherwise
([below](#stopping-the-current-ontology-during-a-load)). Load only ontologies you trust: AI assistants that use the site
([Using an AI assistant](user.md#using-an-ai-assistant)) read their text as it is, and it could hold instructions meant
to mislead them.

On the **Upload** page:

1. **Choose a reasoner:**
   - **None** serves the ontology as uploaded: its asserted axioms and hierarchy.
   - **ELK** classifies the ontology first, adding the inferred subclass relations to the hierarchy. It's fast, and
     handles very large ontologies, but supports only the OWL 2 EL profile; axioms outside it are ignored when
     reasoning, though they're still served.
   - **HermiT** classifies with all of OWL 2 DL. It's complete but can be much slower; on a large or expressive
     ontology it may reach the operator's time or memory limit.

   Inferred axioms are served as if asserted; browl doesn't yet mark which are inferred.
2. **Leave "Stop serving the current ontology during the load" unticked**, unless there isn't room for both
   ([below](#stopping-the-current-ontology-during-a-load)).
3. **Choose the file**, or drop it on the form, in one of:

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
4. **Upload.** A progress bar shows the upload. Once the file has arrived, the load starts, and the page shows its
   progress.

While a load runs, the page says "Load in progress" by its heading. You can choose the next upload's file and options
meanwhile, but not start it: the Upload button is dimmed, and says why if you click it. (With JavaScript turned off, the
whole form is disabled.) That goes on for a little after the load ends, usually a few seconds and at most about half
a minute, while browl deletes what's no longer needed: the page says "Removing the previous ontology…", and the button
works once that's done. The new ontology is already served meanwhile.

![The Upload page: a reasoner chosen (ELK), the option to stop serving the current ontology left unticked, a file chosen, the Upload button, and the last load's status below](screenshots/admin-upload.png)

### Stopping the current ontology during a load

Keeping the current ontology up means that the server's disk holds both for a while: two triple stores and two sets of
derived data. If two large ontologies don't fit, tick **Stop serving the current ontology during the load**. It's off by
default, and applies only to the load you tick it for. The **?** beside it sums up what it does.

It saves disk space, as much as the current ontology takes, but hardly any memory or time. For NCBITaxon, one of the
largest ontologies (3 million classes, a 2.1 GB file), replacing it took up to 23 GB of disk with the current one kept
up, and 13 GB with it stopped. The load took about 9 minutes either way; with the current one stopped, visitors saw
the "loading" page for more than 8 of them.

- The current ontology is still served through the first stages, up to **Infer Axioms**. If the load fails by then, such
  as for a parse error or an inconsistent ontology, nothing has changed.
- As **Store Triples** starts, the current ontology is taken down and deleted, with its files for download. Only then is
  its disk space free for the new one, so the uploaded files and the reasoner's output need room beside it either way.
- From then on, visitors see a "loading" page until the new ontology is ready.
- **If the load fails after that, the site is "not available" until another upload succeeds.** Keep a copy of the
  current ontology's file, to upload again if you need it.

Use it when a load that kept the current ontology up failed in **Store Triples** or **Pre-Cache** for lack of disk
space, or when your operator says that the server's disk hasn't room for both. Otherwise leave it off: visitors can go
on using the current ontology, though some pages are slower.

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

Meanwhile, the site goes on serving the current ontology, perhaps more slowly; the status page shows that load too,
below the new one, with the time each of its stages took. Only a download in [another
format](user.md#downloading-the-ontology) that hasn't been converted yet has to wait until the load ends. If there's no
ontology to serve, as during the first load, or once the load has [taken it
down](#stopping-the-current-ontology-during-a-load), every page shows a "loading" page with the load's progress, for
visitors and search engines alike; the admin pages stay available. Small ontologies load in seconds, Uberon included,
and NCBITaxon (3 million classes) several minutes. Reasoning can take much longer.

After a load, browl keeps working in the background on the usage table, which counts and lists what uses each entity;
the status page's **After publishing** panel shows its progress. Until it's done, the property trees show no usage
counts, and the **Usage** tabs of the most used entities say "Preparing…"; everything else works.

The site shows "loading" too when the operator has upgraded browl or changed a setting that changes how pages are built:
browl then rebuilds its derived data from the ontology already loaded, which the status page shows as a **Pre-Cache**
stage. No upload is needed.

## Canceling a load

While a load runs, there's a **Cancel load** button beside **Upload** on the Upload page, and on the Status page. It
asks first, saying what the site will serve then. The load stops, usually at once, and what it made is deleted. The
status then shows who canceled it and, below, the load that's still served.

- **The current ontology stays served**, unless you chose to [stop serving
  it](#stopping-the-current-ontology-during-a-load) and the load has reached **Store Triples**. It's deleted by then, so
  the site is "not available" until a new upload is loaded.
- **A rebuild** after an upgrade or a changed setting has **Cancel rebuild**. The site is then "not available" until the
  operator restarts browl, which tries again, or until a new upload is loaded.
- **After a load**, **Cancel usage table** stops the work on the usage table; the **?** beside it says what that costs.
  The site stays up, but until browl restarts or a new ontology is loaded, the property trees have no usage counts, and
  the most used entities' **Usage** tabs say that the usages can't be shown just now.

You can cancel while the file is still being sent, too: the browser stops sending it, and the file stays chosen in the
form. If someone else cancels it, your page says who.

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

## Language tags

browl supports a language's code of 2 or 3 letters, which an extended language, a script and a region may follow, in
that order: `en`, `en-US`, `zh-yue`, `zh-Hant-TW`.

- **A tag of any other form**, such as `en_US` or `de-1996`, fails the load. The status page quotes the first ten such
  tags, and the app's log lists up to 1,000 (in lowercase, for OWL Functional Syntax). An import with one is
  dropped.
- **A language that isn't registered** with IANA, such as `jp` (Japanese is `ja`), is loaded as it is, but the status
  page warns of it, as it may be a mistake.

## When a load fails

The status page says which stage failed and why. The site goes on serving the ontology it served before, whose load the
status page shows below the failed one, and browl deletes what the failed load made. Fix the problem and upload again,
perhaps with another reasoner.

The site shows "not available" only if there was no ontology before, or if the load had [taken it
down](#stopping-the-current-ontology-during-a-load). It does until an upload succeeds: upload the new ontology again, or
the previous one to restore it.

The common reasons:

| Reason | What to do |
| --- | --- |
| Parse error | The file isn't valid in its syntax; the message quotes the parser. Check it with ROBOT or Protégé |
| Unsupported language tags | The message lists tags such as `en_US`. Correct them; see [Language tags](#language-tags) |
| Inconsistent ontology | The reasoner found the ontology inconsistent. Fix it, or upload without a reasoner |
| Unsatisfiable classes | The reasoner found classes that can have no members; the message lists them. Fix them, or upload without a reasoner |
| Time limit | The stage ran past the operator's time limit. For reasoning, try ELK, or ask the operator to raise `REASONER_TIMEOUT_S`; for Pre-Cache, `PRE_CACHING_TIMEOUT_S` |
| Memory limit, or killed | The reasoner ran out of memory. Try ELK, or ask the operator to raise `REASONER_MAX_HEAP` |
| Stack overflow | The reasoner hit very deeply nested expressions. Try the other reasoner |
| Disk space | The server's disk filled; ask the operator. If it failed in Store Triples or Pre-Cache, [stopping the current ontology](#stopping-the-current-ontology-during-a-load) during the load may make enough room |
| An import the reasoner found but browl didn't | See [Imports](#imports) |
| Canceled by an admin | See [Canceling a load](#canceling-a-load). Upload again when ready |
| Interrupted by restart, or by shutdown | The server restarted during the load. Upload again |

## Managing users

Anyone can browse the site without an account. The **Users** page lists the people who can do more, each with a role:

- A **User** can read the JSON API, and create read-only tokens for it ([below](#the-json-api-and-its-tokens)). They see
  no admin pages.
- An **Admin** can do everything: load ontologies, manage users, and create tokens of every kind.

People who need access are sent to the public **API access** page (**API** in the navigation bar), which tells them to ask
the site's administrator. It gives a contact only if the operator has set one (`ACCESS_CONTACT`,
[Settings](operator.md#settings)), and never shows an admin's address.

**Seed admins**, set by the operator (`SEED_ADMINS`), come first; they can't be changed here. The others are listed with
who added them and when.

- **To add someone**, enter their Google account's email address, and tick **Make them an admin** if they should be one.
  They can sign in at once, or you can [create a token for them](#creating-a-token-for-a-user). Addresses match whatever
  their case, and Gmail addresses whatever dots they have before the `@`. Someone already listed can't be added again;
  change their role instead.
- **To change someone's role**, choose **Make admin** or **Make user** on their row. It takes effect at once. Someone who
  is no longer an admin keeps their API tokens, but their read/write ones become read-only, and stay so even if you make
  them an admin again.
- **To remove someone**, choose **Remove**. Their access ends at once, and their API tokens are deleted: adding them back
  doesn't bring the tokens back.

The tokens an admin issued to services and other users keep working when they stop being an admin or are removed. The
page tells you how many there are before you confirm. If they may have kept a copy of one, revoke it on the **Tokens &
Connections** page, and issue another.

If you give up your own admin role, or remove yourself, the admin pages refuse you from your next request, and only
another admin can undo it.

## The JSON API and its tokens

browl serves what its pages show as JSON too, for programs: routes under `/_browl/api/v1/`, documented, with
every model, at `/_browl/api/v1/docs`, which anyone may open. An entity is named by its IRI, as in
`/_browl/api/v1/entity?iri=…`, and a paged route takes `page` and `page_size` and answers with `page`, `page_size`,
`total`, `total_exact` and `items`. Usage (`/_browl/api/v1/entity/usage?iri=…`) is paged by subject: each item is one
subject's axioms that use the entity, with how many usages it has (`usages`). If it has more than are given, `more` is
true, and `/_browl/api/v1/entity/usage/subject?iri=…&subject=…` gives them all, up to 500 to a page. Leave out `subject`
there for the usages with no single subject, whose `subject` is null. Search (`/_browl/api/v1/search?q=…`) finds only
exact matches unless asked for `match=phrase`, which also finds the names that have the text as a phrase (its last word
may be partly typed), or `match=any-order`, those that have its words in any order (each must be complete). `match=all`
is a deprecated name for `match=phrase`. Search says which property each result matched through, or that it matched by
its CURIE or IRI (`matched_by`). `deprecated=false` leaves out the deprecated entities, and `deprecated=true` finds only
those. A parameter that search doesn't have, such as a misspelled one, is refused with a 400.

To search only some properties, give each one's IRI as `property=`. `/_browl/api/v1/search/properties` lists those you
can use with the ontology being served: the same ones as the Advanced search page offers, with how many values each has
(`values`), and how many its sub-properties have (`sub_values`). Those marked `by_default` are the ones searched if you
don't give any; `by_default=true` lists only those, and `by_default=false` only the others. Add `include_empty=true` to
also list the ontology's annotation properties that have no text on any entity. You can give those as `property=` too,
but search finds no values of them, only an entity whose CURIE or IRI you search for. They may still be used: their
values may be IRIs or dates, or be on axioms.

To list entities rather than search for the best matches, or without any text to search for, use
`/_browl/api/v1/entities`, or the route for one type:
`classes`, `object-properties`, `data-properties`, `annotation-properties`, `datatypes` or `individuals`. They're in
name order, up to 1,000 to a page (`page_size`, 100 if left out), and `total` is always the exact number in the whole
list. All of these are optional:

- `type` lists only that type, as in `type=class`; repeat it for several. Only `entities` takes it.
- `q` lists only entities whose name, or a word in it, starts with the text, ignoring case and accents.
- `deprecated=false` leaves out the deprecated entities, and `deprecated=true` lists only those.

So `/_browl/api/v1/classes?q=heart&deprecated=false&page=2` is the second page of the classes that aren't deprecated
and have a word that starts with "heart". An entity with several types is listed once, with all of them. A named
individual also has the first few classes it's an instance of (`class_types`), and how many more there are
(`more_class_types`). A datatype has no page, so its `href` is null unless its IRI has one as another type.

The datatypes listed, and counted in `entity_counts` (below), are those declared in the ontology as browl serves it. A
reasoning run, or an upload in functional syntax (OFN), also declares those the ontology only uses, such as `xsd:date`.

To learn only how many there are of each type, read `entity_counts` in `/_browl/api/v1/ontology`, which needs no token.
It has no entry for a type with none. It leaves out annotation properties that the ontology uses but doesn't declare,
other than OWL's built-in ones, such as `rdfs:label`; `annotation-properties` lists and counts them all.

![The JSON API's docs: its title and description, the Authorize button, the download routes for a version of the ontology, plain or gzipped, and for an entity's RDF, the public routes info and ontology, then the Ontology routes, with the entity route open to show its iri parameter and a Try it out button](screenshots/api-docs.png)

`info` (browl's version), `ontology` (the home page's data, with the ontology's downloads) and the docs are public, as
are the downloads themselves, under `/_browl/download/` ([Downloading the ontology](user.md#downloading-the-ontology)),
which the docs list too. The other routes need an API token, sent as `Authorization: Bearer` and the token, or a user
or admin signed in (so the docs' **Try it out** works for you):

```sh
curl -H "Authorization: Bearer browl_…" "https://your.site/_browl/api/v1/entity?iri=http://purl.obolibrary.org/obo/UBERON_0000948"
```

Some routes are for admins only, and need a read/write token. Those under `/_browl/api/v1/users` manage users and their
tokens ([below](#managing-users-with-a-script)). `DELETE /_browl/api/v1/caches` clears browl's caches: a page's axioms
that failed to render twice, or ran out of memory once, aren't rendered again until the next load, and say they can't be
shown; this route forgets those failures, and clears the page cache, so they're tried afresh:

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

Tokens are created on the **Tokens & Connections** page, by every user for themselves, and by admins for others too. Its
tab is under **API** in the navigation bar, for everyone with access, and under **Admin** too, for admins. It's the same
page in both places. Each token has a type, which the page shows:

- **Read-only** tokens can use all the routes but those for admins.
- **Read/write** tokens can use those as well: they manage users, and report and clear browl's caches. Only an admin can
  have one. Keep it as safe as a password.

An admin chooses what a new token is:

- **Yours, read-only**, the default.
- **Yours, read/write**, for a script of your own that uses the admin routes.
- **A user's**, for someone who isn't an admin ([below](#creating-a-token-for-a-user)). It's always read-only.
- **A service token**, for a program that belongs to no one, such as an indexer. It's always read-only. It belongs to the
  site, not to you, so it keeps working if you leave.

Give the token a label and choose **Create**. You can't have two tokens with the same label, nor can there be two service
tokens with one; once you revoke a token, its label is free again. A token is `browl_` and a random UUID, such as
`browl_0b6c8f3e-6f1a-4c5d-9e2b-7a4d1c3e5f60`. It's shown once, then: copy it at once. browl keeps only a digest of it,
so can't show it again; create another if you lose it.

The page lists everyone's tokens, with whose each is, who issued it if that's someone else, and when it was created and
last used, in your browser's time zone. No one can see a token itself again. Choose a column's header to sort by it, and
again to reverse the order.

**Revoke** a token to stop it working at once. You can revoke your own tokens, service tokens, and those of any user who
isn't an admin. Another admin's have no **Revoke** button: only that admin can revoke them. If you must end them, make
that admin a user first, or remove them ([above](#managing-users)). When the operator drops a seed admin from
`SEED_ADMINS`, the next start with sign-in on treats their tokens in the same way: they're deleted, or if the Users page
lists them as a user, made read-only.

After upgrading from a version without types, the tokens there were are read/write, so scripts that use them keep
working. If a script only reads, replace its token with a read-only one. Where you had given several tokens one label, all
but one now have a number after it.

![The page titled API tokens and MCP connections, under the admin pages' tabs Upload, Status, Users and Tokens & Connections, listing four tokens, each with its owner and type, created today, never used, with a Revoke button: indexer, a service token issued by admin@example.org, read-only; laptop, user@example.org's, issued by admin@example.org, read-only; ci, yours, read/write; and notebook, yours, read-only. Below, the form to create a token, with its four choices and the label, and the list of connected AI assistants, of which there are none](screenshots/admin-tokens.png)

While there's no ontology to serve, the API answers 503, but for `info`, the docs and the routes that manage users. If a
load is running then, as during the first one, the response has `Retry-After`. A load that keeps the current ontology up
leaves the API working.

## Finding the entities a text mentions

`POST /_browl/api/v1/mentions` finds the entities that any text mentions, by IRI, CURIE, ID or name, as browl does for
the links in definitions. Unlike the other routes, it takes its options as JSON in the request's body. It changes
nothing, so a read-only token is enough:

```sh
curl -H "Authorization: Bearer browl_…" -H "Content-Type: application/json" \
  -d '{"text": "The left lung and the heart.", "type": ["class"]}' "https://your.site/_browl/api/v1/mentions"
```

The answer has three main parts:

- `mentions`: each place in the text, in order, without overlaps. `offset` and `length` say where it is in the text you
  sent, and `match` is the number of its match, from 0.
- `matches`: what the mentions match, each once however often the text has it: how it matched (`matched_by`: `name`,
  `curie`, `id` or `iri`), the IRIs of the entities it can mean, and the names that matched.
- `entities`: each of those entities by IRI, with its name, page (`href`), CURIE and types, and whether it's deprecated.

It also repeats the `units` that `offset` and `length` are in, so that a saved answer is clear on its own.

Only `text` is required. The other options are:

| Option | Default | What it does |
| --- | --- | --- |
| `language` | none | The text's language, such as `en`: names tagged with another language aren't found |
| `names` | `true` | `false` finds entities only by IRI, CURIE and ID |
| `type` | all but `ontology` | The types of entity to find, as a list. The ontology itself is left out because its own annotations, such as credits, are easily mistaken for names. To leave out relations such as "contains", leave out the property types |
| `property` | those by which pages link names | The properties whose values are names to find, as a list of up to 100 IRIs, sub-properties included. One with no names to find is refused |
| `low_confidence` | `false` | `true` also finds low-confidence names, such as broad, narrow and related synonyms (`LOW_CONFIDENCE_NAME_PROPERTIES` in the [settings](operator.md#settings)) |
| `stop_words` | `true` | `false` leaves out names made only of common words, such as "with" |
| `deprecated` | `true` | `false` leaves out mentions that name only deprecated entities |
| `units` | `code-points` | What `offset` and `length` count. Use `utf-16` in JavaScript or Java, whose strings count some characters, such as emoji, as two |

Names match by their words alone, so some matches are wrong. To help you choose, each name has its `confidence`, `exact`
or `low`, and `stop_word`, which is true for a name made only of common words, such as "with".

A text can have up to 100,000 characters, unless the site's operator changed that (`MENTIONS_MAX_CHARS`); a longer one is
refused with a 413. If there's too much to give for a text, `next_offset` isn't null: send the text again from that
offset on for the rest, and add it to the offsets you get. If the site is busy with other long texts, you get a 503,
at once if many are waiting already; try again after the seconds in its `Retry-After`.

## Connected AI assistants

Users can [connect an AI assistant by signing in](user.md#give-it-access-by-signing-in), instead of using a token. The
**Tokens & Connections** page lists the connected assistants below the tokens: you see everyone's, and can disconnect
your own and those of users who aren't admins. Each is named by the site it's from, such as `claude.ai`.

An assistant can only read the ontology, through the MCP server, whatever its user's role. Removing a user disconnects
their assistants at once.

## Creating a token for a user

You can give someone a working token, without their having to sign in first:

1. Add them on the **Users** page ([above](#managing-users)), if they aren't there yet.
2. On the **Tokens & Connections** page, choose **A user's, read-only**. Under it, choose the user: type part of their
   address to narrow the list, whose best match is first, and press Enter to choose it. The list has only users who
   aren't admins.
3. Give the token a label, which none of their other tokens has, and choose **Create**.
4. Copy the token and send it to them. It isn't shown again, to you or to them.

![The Tokens & Connections page just after creating a token labeled laptop for user@example.org: the new token, browl_ and a UUID, in a box that says whose it is, that it's read-only, to copy it now as it isn't shown again, and to send it privately, above the list of tokens](screenshots/admin-tokens-created.png)

**Send it safely.** Anyone who has the token can use it. Send it in a way that only they can read and that keeps no
copy, such as a password manager's share or a one-time secret link, rather than in an email, a ticket or a shared
channel. Don't keep a copy yourself. If it may have been seen, revoke it and create another.

The token is theirs. They see it on their own **Tokens & Connections** page, with your address as who issued it, and can
revoke it. It counts among the 100 tokens they can have, and it's deleted when they're removed. It isn't affected if you
leave. If they're made an admin, only they can revoke it from then on.

## Managing users with a script

With a read/write token of yours, a script can manage users and their tokens:

| Request | Does |
| --- | --- |
| `GET /_browl/api/v1/users` | Lists the users, with when each was added |
| `POST /_browl/api/v1/users` | Adds a user, given `{"email": "…"}` |
| `DELETE /_browl/api/v1/users?email=…` | Removes a user, and their tokens |
| `GET /_browl/api/v1/users/tokens?email=…` | Lists a user's tokens, with each one's number (`id`) |
| `POST /_browl/api/v1/users/tokens` | Creates a read-only token for a user, given `{"email": "…", "label": "…"}`, and returns it, once, as `token` |
| `DELETE /_browl/api/v1/users/tokens?id=…` | Revokes a user's token, by its number |

These routes cover only users who aren't admins, so that a leaked token can't be used to become an admin or to shut
admins out. An admin's address is answered as an unknown one is, with 404, and service tokens aren't covered either. Use
the admin pages for those. Creating a token for someone who isn't a user is refused: add them first. In a URL, write the
`+` of an address as `%2B`.

**If a read/write token leaks**, revoking it isn't enough: the users and tokens created with it go on working. Look on
the **Users** and **Tokens & Connections** pages for any that you don't recognize, and remove or revoke them. Those
created with your token are listed as added or issued by you.

For example, this Python script adds a user, unless they have access already, creates a token for them, and prints it:

```python
"""Add a user to browl and create an API token for them: python give_token.py EMAIL LABEL"""

import json
import os
import sys
import urllib.error
import urllib.request

API = "https://your.site/_browl/api/v1"


def post(route, body, allowed=None):
    headers = {"Authorization": f"Bearer {os.environ['BROWL_TOKEN']}", "Content-Type": "application/json"}
    request = urllib.request.Request(f"{API}/{route}", json.dumps(body).encode(), headers)
    try:
        with urllib.request.urlopen(request) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == allowed:
            return None
        sys.exit(f"{route}: {error.code} {error.read().decode()}")


email, label = sys.argv[1:]
post("users", {"email": email}, allowed=409)  # 409: they have access already
print(post("users/tokens", {"email": email, "label": label})["token"])
```

Give it your own token in the environment, not on the command line, where other users of the computer could see it. Run
this, paste your read/write token, which isn't shown, and press Enter:

```sh
read -rs BROWL_TOKEN && export BROWL_TOKEN
```

Then run the script:

```sh
python3 give_token.py user@example.org laptop
```

And this lists that user's tokens; `-H @-` has curl read the header from its input, to keep the token off its command
line:

```sh
curl -H @- <<< "Authorization: Bearer $BROWL_TOKEN" "https://your.site/_browl/api/v1/users/tokens?email=user@example.org"
```

If the operator has turned sign-in off (`AUTH_DISABLED`), there are no tokens, so the token routes answer 409.

## The API docs

The admin pages include the interactive documentation of all browl's HTTP routes, the admin routes and the JSON API's,
at `/_browl/admin/docs`. It's for developers and integrators; the JSON API's own docs are public, as above.

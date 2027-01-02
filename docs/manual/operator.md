# Operating browl

For operators: deploying browl, configuring it, and keeping it running. [Docker Compose](#deploying-with-docker-compose)
is the supported deployment. For Kubernetes, or any other platform, read this page first, then
[Deploying on Kubernetes](kubernetes.md), which says what a platform must provide, with example manifests.

**Contents:**

- [What you're deploying](#what-youre-deploying)
- [Requirements](#requirements)
- [Deploying with Docker Compose](#deploying-with-docker-compose)
- [Settings](#settings)
- [Requests for API access](#requests-for-api-access)
- [HTTPS and reverse proxies](#https-and-reverse-proxies)
- [Upgrading](#upgrading)
- [Backups](#backups)
- [Logs and health](#logs-and-health)
- [Troubleshooting](#troubleshooting)

## What you're deploying

browl runs as three containers, all running as uid 10001, and a one-shot `jobs-init`, which creates the jobs volume's
`outbox/` at each start and exits:

| Container | Image | Does | Needs network |
| --- | --- | --- | --- |
| **app** | `Dockerfile` | The website (FastAPI, port 8000), and the load pipeline: fetching imports, building the triple store, computing the search index and hierarchy counts | Inbound from users; outbound to fetch an ontology's imports and for Google sign-in |
| **fuseki** | `docker/fuseki/Dockerfile` | [Apache Jena Fuseki](https://jena.apache.org/documentation/fuseki2/), holding the ontology in a TDB2 store, queried by the app | From the app only. Its admin protocol is open to anything that reaches it, so never expose it |
| **sandbox** | `Dockerfile` (the app's image) | Runs [ROBOT](https://github.com/ontodev/robot) (reasoning) and the OWL Functional Syntax parser for the app, over a Unix socket | **None.** It's a security boundary: an import that gets past browl's checks fails the load instead of reaching the network or the app's files |

And four volumes:

| Volume | Mounted at | By | Holds | If lost |
| --- | --- | --- | --- | --- |
| `data` | `/data` | app | Job state, the users added in the UI and their roles, the API tokens' digests, the session key, derived databases (search index, hierarchy counts) | **Back it up.** Users added in the UI, and all API tokens, are gone, and the site shows no ontology until an admin uploads again |
| `fuseki` | `/fuseki` | fuseki, app | The served ontology's TDB2 store | **Back it up**, or keep the ontology file: pages fail until an admin uploads again |
| `jobs` | `/data/uploads` | app; sandbox, read-only but for `outbox/`; jobs-init | The latest load's files: the upload, fetched imports, reasoner output, which the site offers for download, and gzipped copies of them written when first downloaded; and `outbox/`, where the sandbox's tools write their outputs for the app to move in | **Back it up**, or keep the ontology file: the site offers no ontology file for download until the next upload; each upload replaces them, and `jobs-init` makes `outbox/` again at the next start |
| `sandbox` | `/sandbox` | app, sandbox | The sandbox's socket | Nothing; recreated at start |

The app's loader writes each new TDB2 store onto Fuseki's volume, and the app and sandbox share the jobs volume at the
same path, so these volumes must be shared between the containers that mount them.

Restarting a container doesn't reload the ontology: Fuseki reopens its store in under a second, and the app reuses its
derived database. [DESIGN.md](../DESIGN.md#data-and-persistence) has the details.

## Requirements

- **Docker Engine 26 or later, with Compose v2.26 or later**, on Linux, macOS or Windows: the sandbox mounts a
  subpath of the jobs volume, which older versions can't. `browl` refuses older ones. browl's images are built for the
  host's architecture, and published for amd64 and arm64.
- **Git, make and a POSIX shell**, with which `make up` builds the images and starts them, giving the app its version
  from the git checkout. On Windows, WSL has them. The [published images](#using-the-published-images) need **Python
  3.12 or later** (Debian 12's `python3` is 3.11), git and a shell instead.
- **A domain name and HTTPS** for anything but a local trial: Google sign-in accepts `http` only for `localhost`.
- **A Google OAuth client**, which you register yourself ([`AUTHENTICATION.md`](../AUTHENTICATION.md)). It's free and
  needs no billing.
- **Memory**, which depends on the ontology. Figures are in GiB and MiB (a heap setting's `g` and `m` mean the same);
  disk sizes below are in GB.

  | Container | Needs | Default settings |
  | --- | --- | --- |
  | fuseki | Its heap (`FUSEKI_HEAP`) plus about 0.5 GiB. NCBITaxon (3.0 M classes) needs about 500 MiB of heap, also while a new version of it replaces the one being served | 1.5 GiB |
  | sandbox | `REASONER_MAX_HEAP` plus about 0.5 GiB, only while a reasoner runs. ELK needs about 1 GiB for Uberon and 16 GiB for NCBITaxon | 8.5 GiB while reasoning |
  | app | Its render workers, each about 210–230 MB (`RENDER_WORKERS` of them, each with a `RENDER_WORKER_HEAP` heap), and its search workers, each about 40 MB, and about 100 MB after large searches (`SEARCH_WORKERS` of them), plus the Python process, which builds the derived data after each load, plus up to `CONVERSION_MAX_HEAP` and about 0.5 GiB while a download is converted to another format | About 0.75 GiB for the render workers, plus the Python process: 0.9–1.0 GiB in all serving RadLex (48 K classes), 1.2–2.4 GiB serving NCBITaxon ([benchmarks](../BENCHMARKS.md)), and up to 0.1 GiB more for each CPU but one, for the search workers. A load needs more: for NCBITaxon, up to 2.4 GiB while it runs, and 3.3 GiB for about a minute as the Usage tabs' table is built after it |

  Fuseki's store is memory-mapped, so spare memory makes pages faster. Keeping the current ontology served while a new
  one loads takes hardly any more memory than loading alone: replacing NCBITaxon with itself, both containers together
  peaked at 4.6 GiB, against 4.4 GiB for its first load ([measurements](../../research/P-86/README.md)).
- **Disk**, roughly: on the jobs volume, the upload (up to 20 GB by default), its fetched imports, and the reasoner's
  output, which can be much larger, with 1 GB to spare, and a gzipped copy of each file downloaded gzipped, 6–30×
  smaller than it; on the fuseki volume, the TDB2 store, a few times the ontology's Turtle size; on the data volume, the
  derived databases and the Usage tabs' table; and in the app container's own file system, not on a volume, temporary
  files in `/var/tmp` while a load builds its derived database. While a new upload replaces the current ontology, the
  volumes hold both. Measured for NCBITaxon, uploaded as 2.1 GB of RDF/XML without a reasoner:

  | Where | Serving it | Peak while replacing it | Peak if it [stops being served](admin.md#stopping-the-current-ontology-during-a-load) |
  | --- | --- | --- | --- |
  | `jobs` volume | 2.1 GB | 4.3 GB | 4.3 GB |
  | `fuseki` volume | 3.9 GB | 7.8 GB | 3.9 GB |
  | `data` volume | 4.0 GB | 7.3 GB | 4.4 GB |
  | The app container's `/var/tmp` | none | 4.6 GB | 4.6 GB |
  | All, at one time | 10.1 GB | 23.2 GB | 13.1 GB |

  The replaced ontology's space, on all three volumes, is freed within seconds of the new one being ready, or up to about
  half a minute if slow requests are still reading it; the admin pages say so, and no upload can start, until then. If an
  admin chooses to stop serving it, that's as the new one's store is built, not as the upload starts, so the `jobs`
  volume holds both loads' files either way.

## Deploying with Docker Compose

`make up` builds the images from the source, with Compose. To run the published images instead, see
[Using the published images](#using-the-published-images).

1. **Get the source** at the release you want, here 0.4.0, or the latest release:

   ```sh
   git clone https://github.com/jclerman/browl.git
   cd browl
   git checkout 0.4.0
   ```

2. **Register Google sign-in** as [`AUTHENTICATION.md`](../AUTHENTICATION.md) says. The redirect URI to register is
   your `BASE_URL` without its trailing `/`, then `/_browl/admin/oidc-callback` (with your `RESERVED_PREFIX` in place
   of `_browl`, if you change it), e.g. `https://ontology.example.org/_browl/admin/oidc-callback`. It must match
   exactly.

3. **Write `.env`** from the example, which Compose passes to the app:

   ```sh
   cp .env.example .env
   ```

   Then edit it. For production, at least:

   ```sh
   BASE_URL=https://ontology.example.org/
   OIDC_CLIENT_ID=1234567890-abc.apps.googleusercontent.com
   OIDC_CLIENT_SECRET=GOCSPX-…
   SEED_ADMINS='["you@example.org"]'
   ```

   **Delete the line `AUTH_DISABLED=true`**, which the example has, or set it to `false`: with it, sign-in is off and
   everyone who reaches the site is an admin. `.env` holds a secret; keep it readable only by you (`chmod 600 .env`).

   For a local trial, the example as it is works without Google, with sign-in off. Then also set
   `BROWL_PORT=127.0.0.1:8000`, so only your own computer can reach the site: Docker publishes ports on every network
   interface by default, past firewalls such as ufw.

4. **Start it:**

   ```sh
   make up
   ```

   This builds the images and runs `docker compose up -d` with them, giving the app the checkout's version, which it
   reports at `/_browl/api/v1/info` (a plain `docker compose up --build` reports `0.0.0+unknown`). The first build
   downloads Java, ROBOT, Jena and Fuseki, and takes a few minutes. `docker compose ps` shows the three services as
   `healthy` once they're up.

5. **Check it** at `BASE_URL`: with no ontology loaded, the site says it's not available. Opening
   `/_browl/admin/upload` should send you to Google to sign in; if it shows the upload form instead, sign-in is off.
   Sign in and upload an ontology ([Administering browl](admin.md)).

`docker compose stop` and `start` stop and restart the containers; `down` also removes them, but keeps the volumes.
`docker compose down -v` **deletes the volumes**, and with them the ontology, the users added in the UI and all API
tokens.

The Compose project's name, `browl` (set in the compose files), prefixes the volumes: `browl_data`, …. A second
deployment on the same host needs a name of its own, even from another directory, or it takes over the first one's
volumes: set `COMPOSE_PROJECT_NAME=<name>` in its `.env`, which `make up` reads too (or run its every `docker compose`
command as `docker compose -p <name> …`), with another `BROWL_PORT`. Its volumes are then `<name>_data`, ….

### Using the published images

Each release after 0.1.0 publishes its images to GitHub's container registry, for amd64 and arm64:
`ghcr.io/jclerman/browl` (the app and the sandbox) and `ghcr.io/jclerman/browl-fuseki`, tagged with the release's
version, and `latest` for the newest release that isn't a pre-release. The compose file packaged with browl,
`browl/deploy/docker-compose.yml`, runs the images of the installed browl's version, and needs no checkout.

To use them instead of building, follow the steps above, with these in place of steps 1, 3 and 4. To try browl
first, see [Trying browl](#trying-browl) below.

- **Step 1: install browl**, which needs Python 3.12 or later (check `python3 --version`). These commands install the
  latest release; for another, add its version, as in `browl==0.4.0`. [pipx](https://pipx.pypa.io/) installs the `browl`
  command in a virtual environment of its own:

  ```sh
  pipx install browl
  ```

  Or, without pipx, install it in a virtual environment in a directory for the deployment, and run it as
  `.venv/bin/browl` (on Windows, `.venv\Scripts\browl`):

  ```sh
  python3.12 -m venv .venv
  .venv/bin/pip install browl
  ```

  Releases up to 0.2.0a2 have no `browl` command: run the packaged file with `docker compose`, as that release's
  manual says.

- **Step 3: write `.env`** in a directory for the deployment (`mkdir browl && cd browl`), as in step 3 above, from the
  release's example, which the package doesn't include: e.g. <https://github.com/jclerman/browl/blob/0.4.0/.env.example>,
  with the version you installed in place of 0.4.0.
  As there, for a real deployment delete `AUTH_DISABLED=true` and run `chmod 600 .env`.

- **Step 4: start it**, in that directory:

  ```sh
  browl up
  ```

  It pulls the images, if they're not there yet, starts the services, and waits until they're healthy.

Run `browl` in the deployment's directory. `browl up`, `browl down`, `browl status` (the containers) and `browl logs`
(which passes options such as `-f` and `--tail 100` on to `docker compose logs`) run Docker Compose on the packaged
file, with that directory as the project's (`docker compose --project-directory . -f <packaged file>`). `browl up`
refuses to start without a `.env` there; `--env-file FILE` names another settings file instead. Where this manual says
`docker compose`, use `browl compose`, which runs any Compose command that way: `browl compose exec app sh`. Running
`browl` in another directory with a `.env`, such as a clone's, would recreate this deployment's containers, under the
same project name, with that directory's settings; to run more than one deployment, give each its own project name, as
above.

`browl backup` and `browl restore` are under [Backups](#backups).

The images' tag is the installed browl's version; `BROWL_IMAGE_TAG` in `.env` runs another release's instead. Set it to
a release's version, such as `0.4.0`, not `latest`, which moves to each new release; to pin the images, use their
digests (below). If you installed browl from source between releases, set `BROWL_IMAGE_TAG` to a release. A clone's
`docker-compose.yml` ignores it, as it builds the images.

For production, pin each image by its digest as well, so the registry can't serve you different images under the tag.
Write a second Compose file in the deployment's directory, `docker-compose.override.yml`, that names the images with
their digests. The version here, 0.4.0, stands for the one you installed:

```yaml
services:
  app:
    image: ghcr.io/jclerman/browl:0.4.0@sha256:…
  sandbox:
    image: ghcr.io/jclerman/browl:0.4.0@sha256:…
  jobs-init:
    image: ghcr.io/jclerman/browl:0.4.0@sha256:…
  fuseki:
    image: ghcr.io/jclerman/browl-fuseki:0.4.0@sha256:…
```

`browl` adds it after the packaged file, and Compose then pulls the digests and ignores the tag. This prints an image's
digest (for all architectures):

```sh
docker buildx imagetools inspect --format '{{.Manifest.Digest}}' ghcr.io/jclerman/browl:0.4.0
```

Each image has signed build provenance, which names the commit and the workflow run that built it. To check that the
digests you pin were built by browl's release workflow, with [GitHub's CLI](https://cli.github.com/), for each of the
two images (`browl` and `browl-fuseki`):

```sh
gh attestation verify oci://ghcr.io/jclerman/browl@sha256:… --repo jclerman/browl \
  --signer-workflow jclerman/browl/.github/workflows/release.yml
```

### Trying browl

To try browl on your own computer, with only Docker installed:

```sh
pipx install browl
browl demo
```

`browl demo` starts browl with a small demo ontology, loaded with ELK, and opens it in the browser, at
<http://127.0.0.1:8765/>. `browl demo FILE` loads your own ontology instead, in any of the formats the upload form takes
(`--reasoner none`, `elk` or `hermit`); it may take a while for a large one. Its admin pages are under
<http://127.0.0.1:8765/_browl/admin/>. `browl demo --down` removes it, with its data.

The demo is apart from any deployment: its Compose project is `browl-demo`, with its own volumes, and it reads no
`.env`. Authentication is off, so anyone who can reach it is an admin; it listens only on `127.0.0.1`, so that's only
people and programs on your computer. `--port` picks another port if 8765 is taken; to move a running demo to another
port, remove it first. The demo doesn't restart with Docker: after a reboot, run `browl demo` again.

## Settings

Settings are environment variables, which Compose takes from `.env`. Lists and mappings are JSON. The app checks them
at startup and refuses to start, naming the variable, if one is missing or invalid.

| Setting | Default | What it does |
| --- | --- | --- |
| `BASE_URL` | none; required | Where the site is served, e.g. `https://ontology.example.org/`. Entities whose IRIs are under it get pages at their own paths ([URLs](user.md#urls)). Serve browl at the root of its host; serving it under a sub-path isn't supported yet |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | none | Your Google OAuth client ([`AUTHENTICATION.md`](../AUTHENTICATION.md)). Required unless `AUTH_DISABLED` |
| `SEED_ADMINS` | none | Admins' Google account email addresses, e.g. `'["you@example.org"]'`. They can't be changed or removed in the UI. At the next start after you drop one, unless it's with `AUTH_DISABLED`, their API tokens are deleted, or made read-only if the Users page lists them as a user. Required unless `AUTH_DISABLED` |
| `ACCESS_CONTACT` | none | Whom to ask for access to the JSON API: an email address, or an `http` or `https` URL, such as a form's, without a username or password ([Requests for API access](#requests-for-api-access)). **Everyone can see it**, on the API access page. Unset, the page says to ask the site's administrator, without saying who that is |
| `AUTH_DISABLED` | `false` | `true` turns sign-in off and makes everyone an admin. For local development only; **never in production**. The JSON API and the MCP endpoint then need no token, so the API allows no other origin (no CORS), and browl answers only to requests for `BASE_URL`'s host, `localhost`, `127.0.0.1` or `[::1]` |
| `RESERVED_PREFIX` | `_browl` | The first path segment of browl's own pages (search, trees, admin). Must start with `_`. Change it only if your ontology's IRIs use `_browl` |
| `NAME_PROPERTIES` | `["rdfs:label"]` | The annotation properties that name entities, best first, as CURIEs or IRIs, e.g. `'["rdfs:label", "skos:prefLabel"]'`. Used for display names and search |
| `ID_PROPERTIES` | `["oboInOwl:id"]` | The annotation properties, with their sub-properties, whose values are entities' IDs, as CURIEs or IRIs. They're for finding the entities that definitions and other prose mention, to link them, besides by IRI, by CURIE and by IDs at the end of IRIs such as `HP_0001250`, so set it if your ontology keeps its IDs elsewhere, e.g. `'["http://www.radlex.org/RID/RadLexID"]'` |
| `LOW_CONFIDENCE_NAME_PROPERTIES` | `["oboInOwl:hasBroadSynonym", "oboInOwl:hasNarrowSynonym", "oboInOwl:hasRelatedSynonym"]` | The annotation properties, with their sub-properties, whose values often name something else than their entity, as CURIEs or IRIs; `[]` for none. Definitions and other prose don't link to an entity by such a name, unless `LINK_NAME_PROPERTIES` lists its property. Search still covers them |
| `LINK_NAMES` | `true` | Whether definitions and other prose link the entities they mention by name. `false` leaves only links by IRI, CURIE and ID. Matching is by words alone, so some links by name are wrong |
| `LINK_NAME_PROPERTIES` | `[]` | The annotation properties, with their sub-properties, whose values are names to link by, as CURIEs or IRIs, e.g. `'["rdfs:label", "oboInOwl:hasExactSynonym"]'`. If it's empty, browl guesses them from their values: every property that a search covers by default, but for `LOW_CONFIDENCE_NAME_PROPERTIES`. Once you list any, only those count. browl logs a warning for a listed one that it can't use, because it's mistyped, the ontology has no such names, or a search doesn't cover it by default |
| `BLOCKED_LINK_NAME_PROPERTIES` | `[]` | The annotation properties, with their sub-properties, whose values prose never takes for names to link by, as CURIEs or IRIs. Use it for values that aren't names of the entity at all, but that browl takes for names, e.g. `'["oboInOwl:hasDbXref"]'`; for real names that are only loose, use `LOW_CONFIDENCE_NAME_PROPERTIES`. A property in both lists is blocked. Links by ID don't depend on this list: a property in `ID_PROPERTIES` still gives them. browl logs a warning for a blocked one that has no names to link by anyway, e.g. a mistyped one |
| `LINK_STOP_WORDS` | `true` | Whether those links include names made only of common English words such as "with" or "in", if the ontology has them as names. Set `false` if they're clutter |
| `LINK_ENTITY_TYPES` | every type but `ontology` | The types of entity that prose links to, from `ontology`, `class`, `object_property`, `data_property`, `annotation_property` and `named_individual`. Properties' names are often plain verbs ("contains"); to leave them out: `'["class", "named_individual"]'`. This applies to links by IRI, CURIE and ID too |
| `LINK_DEPRECATED` | `false` | `true` lets prose link to deprecated entities, where a mention names no current one |
| `MENTIONS_MAX_CHARS` | `100000` | The longest text, in characters, that the JSON API's `mentions` route and the MCP tool `find_mentions` accept ([Finding the entities a text mentions](admin.md#finding-the-entities-a-text-mentions)). 100,000 characters take about 0.3 s, and at worst about 2 s; ten times as many take about ten times as long. Long texts are looked up one at a time |
| `LANGUAGE_RANKING` | `["en"]` | Preferred languages for names, best first, as language tags such as `en`, `en-GB` or `zh-Hant`, whose languages must be registered with IANA (for the forms supported, see [Language tags](admin.md#language-tags)). `none` stands for values with no language tag, last unless listed |
| `EXTRA_PREFIXES` | `{}` | CURIE prefixes to show, overriding the ontology's own and browl's built-in ones, e.g. `'{"ex": "http://example.org/"}'` |
| `REASONER_TIMEOUT_S` | `3600` | Time limit for a reasoner run, in seconds |
| `REASONER_MAX_HEAP` | `8g` | Heap limit for a reasoner run. Set `16g` for ontologies of NCBITaxon's size |
| `CONVERSION_TIMEOUT_S` | `600` | Time limit, in seconds, for converting a download to another RDF format (`?format=`), with Jena's `riot` in the app's container, one at a time. None starts while a load runs, but one that's running when a load starts goes on beside it. Uberon takes seconds |
| `CONVERSION_MAX_HEAP` | `6g` | Heap limit for such a conversion; the app's container needs room for it. Enough for NCBITaxon (1.6 GB of Turtle) but for JSON-LD, which `riot` couldn't write for it even at 16g |
| `PRE_CACHING_TIMEOUT_S` | `3600` | Time limit, in seconds, for the Pre-Cache stage of a load, or of a rebuild after an upgrade or a changed setting. NCBITaxon takes about 6.5 minutes |
| `MATERIALIZE_PROPERTIES` | `[]` | Object properties for which reasoning also adds inferred `SubClassOf(C, P some D)` axioms, as IRIs or CURIEs such as `obo:BFO_0000050` |
| `RENDER_WORKERS` | `3` | How many render workers the app runs: processes, each with its own JVM, that render pages' axioms, one panel at a time each. An idle worker costs memory (about 220 MB), not CPU, so there can be more workers than CPUs: renders take milliseconds, and the workers are there so that one slow page doesn't hold up the rest |
| `RENDER_WAIT_S`, `RENDER_DEADLINE_S` | `1`, `3` | The longest a panel waits for a free render worker, and then for its render, in seconds. Past either, only that panel fails, saying its axioms can't be shown; a render past its deadline has its worker replaced. On a box with under one CPU to spare, raise these rather than lowering `RENDER_WORKERS`: renders, and replacing a worker most of all, slow down far more than in proportion there, so a panel needs longer either way, and fewer workers would only make the wait for a free one longer too |
| `RENDER_MAX_BYTES` | `4000000` | The largest input a render worker is given, in bytes. A page whose axioms are larger says they're too many to show |
| `RDF_MAX_BYTES` | `8000000` | The most an entity's RDF may come to, in bytes of N-Triples, for its download links and content negotiation; a larger one gets an error that points to the whole ontology. Fuseki writes it in its heap, one entity at a time. Raise `FUSEKI_HEAP` with it |
| `RENDER_WORKER_HEAP` | `64m` | Each render worker's JVM heap |
| `RENDER_WORKER_MAX_RSS` | `300m` | A render worker whose memory is past this after a render is replaced. It must be at least `RENDER_WORKER_HEAP` plus `192m` |
| `SEARCH_WORKERS` | one fewer than the CPUs, from `1` to `3` | How many processes answer searches of several words in any order, one search at a time each. Other searches don't use them. A busy one uses a whole CPU, so more than the CPUs don't help. The default counts the CPUs that the app's container may use (Docker's `--cpuset-cpus`), but not a limit on its CPU time (`--cpus`, or a CPU limit in Kubernetes): with one, set this. Set it too if a busy site with more CPUs needs more than 3 |
| `SEARCH_WAIT_S`, `SEARCH_DEADLINE_S` | `5`, `15` | The longest such a search waits for a free search worker, and then may take, in seconds. Past the first, it's refused, and the visitor is told that search is busy. Past the second, it's stopped, and they're told that it took too long. Both are logged. If searches are often refused, add CPUs, and workers if you've set `SEARCH_WORKERS` |
| `MAX_UPLOAD_BYTES` | `20000000000` | The largest upload accepted (20 GB), decompressed; a gzipped upload may be a fifth of it as sent |
| `MAX_DOWNLOAD_STREAMS` | `32` | The most downloads sent at once that browl compresses or decompresses as it sends them (a gzipped upload to a client that doesn't take gzip, or any version gzipped when the jobs volume has no room for its copy), each holding up to about 0.5 MB while its client reads it. More get 503 with `Retry-After`. Files sent as stored aren't limited |
| `PAGE_CACHE_SIZE` | `2000` | How many rendered pages and tab panels browl keeps in memory, so a page viewed again isn't built again until the next load. Each takes about 50 KiB, so the default takes about 100 MiB when full, unless `PAGE_CACHE_MAX_MB` binds first. `0` turns the cache off. The [JSON API's `caches` route](admin.md#the-json-api-and-its-tokens) reports how often pages are found in it |
| `PAGE_CACHE_MAX_MB` | `64` | The most MiB the cached pages take in all, counting their bytes; browl's memory for them is about 1.6 times that, so the default takes about 100 MiB. Whichever of this and `PAGE_CACHE_SIZE` binds first limits the cache; with typical pages, the page count does. A page over 512 KiB, or a quarter of this if less, isn't kept. `0` sets no byte limit |

Compose itself reads a few more from `.env`, which aren't browl settings:

| Variable | Default | What it does |
| --- | --- | --- |
| `BROWL_PORT` | `8000` | The host port the app is published on. `127.0.0.1:8000` publishes it on the loopback interface only, for a reverse proxy on the same host |
| `FUSEKI_HEAP` | `1g` | Fuseki's heap. Raise it for ontologies larger than NCBITaxon or with large imports |
| `FUSEKI_MEM_LIMIT` | none | A memory limit for Fuseki's container: the heap plus about 0.5 GiB, e.g. `1536m`. Optional; it contains a runaway Fuseki, but leaves less memory for the store's pages: replacing NCBITaxon took 11 minutes with `1536m`, against about 9.5 without |
| `SANDBOX_MEM_LIMIT` | none | A memory limit for the sandbox's container: `REASONER_MAX_HEAP` plus about 0.5 GiB, e.g. `8704m` |
| `BROWL_LOG_MAX_FILE_SIZE`, `BROWL_LOG_MAX_FILES` | `50m`, `5` | The largest a container's log file may get, and how many of them Docker keeps, for each container ([Logs and health](#logs-and-health)) |
| `FUSEKI_LOG_QUERIES` | `names` | How Fuseki logs queries: `names` logs each one's name and result, `full` its whole text too ([Logs and health](#logs-and-health)). Any other value means `names` |
| `BROWL_IMAGE_TAG` | the installed browl's version | The release whose [published images](#using-the-published-images) the packaged compose file runs, e.g. `0.4.0`: a release's version, not `latest`. A clone's `docker-compose.yml`, which builds the images, ignores it |

The rest (`FUSEKI_URL`, `SANDBOX_SOCKET`, `DATA_DIR`, `FUSEKI_BASE`, `ROBOT_JAR`, `JENA_HOME`) have defaults that suit
the images, or are set by the compose file; change them only when deploying another way.
[DESIGN.md §2.12](../DESIGN.md#212-configuration) lists them all.

After changing `.env`, run `docker compose up -d` to recreate the containers with the new settings. **Don't do it while
a load runs**: recreating the app fails the load ("interrupted by restart"). A change to `BASE_URL`, `RESERVED_PREFIX`,
`NAME_PROPERTIES`, `ID_PROPERTIES`, `LANGUAGE_RANKING` or `EXTRA_PREFIXES` makes the app rebuild its derived data from
the served ontology at startup, with the site on its "loading" page meanwhile; no upload is needed. Don't restart the
app during that rebuild either: an interrupted rebuild isn't retried, and the site stays unavailable until an admin
uploads the ontology again. The reasoner settings and `MATERIALIZE_PROPERTIES` take effect from the next upload.

## Requests for API access

Most of the JSON API's routes, and of the MCP endpoint's tools for AI assistants, need an API token, or an assistant
that someone connected by signing in. Only people an admin has added can create a token or connect an assistant. Anyone
else is sent to the public page `/_browl/api-access`: the navigation bar links it, the API's refusals give its address,
and an account with no access lands on it after signing in. It says to ask the site's administrator, and gives
`ACCESS_CONTACT`, if you set it, either to an email address or to the URL of a form of your own:

```sh
ACCESS_CONTACT=ontology-help@example.org
ACCESS_CONTACT=https://example.org/request-api-access
```

Until you set it, visitors aren't told how to contact you. The page reminds admins of that, and the app logs a warning
when it starts.

browl doesn't take requests itself. An admin can answer one by hand, on the [Users](admin.md#managing-users) page. To
handle them with a form or a script of your own, have it call the API's admin routes with an admin's read/write token.

To try it from a shell, first put the token in a variable. Run this, paste the token, which isn't shown, and press Enter;
typed in a command, it would stay in the shell's history:

```sh
read -rs BROWL_TOKEN
```

For each person you approve, make two requests: one adds them as a user, the other creates a token for them. `-H @-` has
curl read the header from its input, to keep the token off its command line, where other users of the computer could see
it:

```sh
curl -H @- --json '{"email": "user@example.org"}' https://your.site/_browl/api/v1/users \
  <<< "Authorization: Bearer $BROWL_TOKEN"
curl -H @- --json '{"email": "user@example.org", "label": "laptop"}' https://your.site/_browl/api/v1/users/tokens \
  <<< "Authorization: Bearer $BROWL_TOKEN"
```

The first answers 409 if they have access already. The second returns the token, as `token`, this once: send it to them
privately. They can also sign in, and create their own. [Managing users with a script](admin.md#managing-users-with-a-script)
has a complete script that does both, the other routes, and what to do if the read/write token leaks.

## HTTPS and reverse proxies

browl serves plain HTTP on port 8000; put a reverse proxy in front of it for HTTPS (Caddy, nginx, Traefik, or a cloud
load balancer). Set `BASE_URL` to the public `https` address. browl builds its sign-in callback and every link from
`BASE_URL`, not from the request, so the proxy needs to pass on only the `Host` header, not forwarding headers such as
`X-Forwarded-Proto`. Session cookies are marked `Secure` when `BASE_URL` is `https`.

Uploads can be many gigabytes, so the proxy must let them through to the upload page, `/_browl/admin/upload`:

- no limit on the request body below `MAX_UPLOAD_BYTES` (browl enforces that limit itself, as the file streams in);
- stream the body to browl rather than buffering it first, so the upload's progress shows and the proxy needs no disk
  for it;
- long enough timeouts for the upload to arrive.

Lift the limits for that path only, so the rest of the site keeps the proxy's defaults. Also redirect `http` to
`https`, and send HSTS, so browsers use `https` from then on. With nginx, for example:

```nginx
server {
    listen 80;
    server_name ontology.example.org;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name ontology.example.org;
    # ssl_certificate …
    add_header Strict-Transport-Security "max-age=31536000" always;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
    }

    location = /_browl/admin/upload {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        client_max_body_size 0;
        proxy_request_buffering off;
        proxy_send_timeout 1h;
        proxy_read_timeout 1h;
    }
}
```

Caddy redirects to `https` itself and has no body limit by default:
`ontology.example.org { reverse_proxy 127.0.0.1:8000 }`. Add a `header Strict-Transport-Security max-age=31536000`
line for HSTS.

With the proxy on the same host, set `BROWL_PORT=127.0.0.1:8000`, so browl's plain-HTTP port isn't reachable from
other machines: Docker publishes ports on every interface by default, past host firewalls such as ufw and firewalld.

Caddy passes on the `Host` header itself; nginx needs the `proxy_set_header Host $host;` above. Without it:

- An address with a slash too many at its end, such as `/_browl/search/`, may be redirected to the proxy's own name for
  browl, such as `127.0.0.1:8000`, which visitors can't reach. nginx corrects that itself, unless `proxy_redirect` is
  off.
- If the proxy is on another machine, or in a container of its own, AI assistants can't connect ([Using an AI
  assistant](user.md#using-an-ai-assistant)). The MCP endpoint, `/_browl/mcp`, answers only to `BASE_URL`'s host,
  `localhost` and `127.0.0.1`. An assistant gets `421 Invalid Host header` for any other, and browl's log has a warning
  that names it.

For AI assistants to [connect by signing in](user.md#give-it-access-by-signing-in):

- The site needs HTTPS, and a `BASE_URL` that starts with `https`.
- The proxy must pass on requests under `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-authorization-server`, with their paths unchanged. With browl at the root of its host, as above, it
  does already, unless it handles `/.well-known/` itself, e.g. for certificates. If `BASE_URL` has a path, such as
  `https://example.org/onto/`, add a rule for them, as they're at the root of the host all the same:
  `https://example.org/.well-known/oauth-protected-resource/onto/_browl/mcp`.
- browl must be able to reach the assistants' sites, such as `claude.ai`, directly by HTTPS, to read which assistant is
  asking. It doesn't use an outgoing proxy for that.
- A firewall in front of the site must let the assistants' servers through, to those addresses and to `/_browl/mcp` and
  `/_browl/oauth/token`.

To check, open `https://ontology.example.org/.well-known/oauth-authorization-server`, which should show a line of JSON.

browl doesn't limit how many requests someone may send. If you need such limits, e.g. for the JSON API (`/_browl/api/`)
and the MCP endpoint (`/_browl/mcp`), whose tokens you may give to people outside your team, set them in the reverse
proxy.

## Upgrading

1. **[Back up](#backups) first**, with `browl backup`, or `make backup` in a clone. Up to 0.3.0, browl has no such
   commands: use the [script](#without-the-browl-command). A new release can upgrade the database that holds the users,
   API tokens, sign-outs and job state (`state.sqlite3`, on the `data` volume) as it starts, and an older browl then
   refuses to open it. So [going back](#going-back-to-the-old-release) to the old release needs a backup made before
   the upgrade.
2. **Read the release notes** on the [Releases page](https://github.com/jclerman/browl/releases).
3. **Upgrade**, when no load is running: [from a clone](#from-a-clone) or
   [with the published images](#with-the-published-images).

The volumes are kept. If the new release computes its derived data differently, the app rebuilds it from the served
ontology at startup, with the site on its "loading" page meanwhile; that takes about as long as a load's Pre-Cache
stage. Don't restart the app during the rebuild ([Settings](#settings) says why).

**Up to 0.3.0**, the database had an earlier form. A later release upgrades it, and 0.3.0 can't open it afterwards.

**Up to 0.3.0**, a load that failed took the site down, even with an ontology served before it, and browl kept no record
of that ontology. So if the latest load had failed, or was running, when you upgrade from such a release, the site is
"not available" afterwards, and the first start **deletes the earlier ontology's store, derived data and files**: upload
the ontology again. To avoid it, check before you upgrade that the admin status page shows the latest load as "Ready".
From then on, the site keeps serving the current ontology while a new one loads, and if that fails ([Administering
browl](admin.md#uploading-an-ontology)).

**Up to 0.3.0**, browl set no size limit on the containers' logs, and used Docker's default log driver. The first
`browl up` or `make up` after upgrading from such a release recreates the containers. That:

- gives their logs the [limits](#logs-and-health);
- **deletes their old logs**, so save any you need first, e.g. with `docker compose logs --no-color app > app.log`;
- **switches them to the `json-file` driver for good**, not just during the upgrade, whatever the host's default is. If
  that's another driver, such as `journald`, browl's logs stop going there. To keep it, set each service's `logging` in
  `docker-compose.override.yml` before you upgrade, as [Logs and health](#logs-and-health) shows.

That upgrade also rebuilds the derived data, as above.

### From a clone

Check out the new release, here 0.4.0, or the latest release, and rebuild:

```sh
git fetch --tags
git checkout 0.4.0
make up
```

### With the published images

With the [published images](#using-the-published-images), install the latest release in the deployment's directory,
`pipx install --force browl` (or `.venv/bin/pip install --upgrade browl`), update `BROWL_IMAGE_TAG` in `.env` if you set
it, and the digests in `docker-compose.override.yml` if you pin them, then run `browl up` in the deployment's directory.

A clone that ran the published images with a `docker-compose.images.yml` override, named by `COMPOSE_FILE` in `.env`
(as this manual said before 0.2.0), must drop both on upgrading: delete that line and the file. With them, `make up`
builds the images under the registry's names. Then build with `make up`, or switch to the packaged file.

**Up to 0.2.1**, the sandbox mounted the jobs volume read-write. Upgrading from such a release needs Docker Engine 26
and Compose v2.26 or later ([Requirements](#requirements)); check `docker version` and `docker compose version`, and
upgrade Docker first if they're older. Nothing else: at `up`, `jobs-init` creates `outbox/` on the existing jobs
volume, and the sandbox then mounts it. A Docker Engine too old for the sandbox's mounts makes the sandbox exit at
start, saying so (see [Troubleshooting](#troubleshooting)).

### Going back to the old release

Put the old release back **before** you restore: otherwise the new one starts on the restored database, and upgrades it
again.

1. Put the old release back, but don't start it: in a clone, check it out; with the published images, install it, and
   put back `BROWL_IMAGE_TAG` and the digests if you set them.
2. Recreate the containers, without starting them: `browl compose up --no-start`, or in a clone, `make images` and
   `docker compose up --no-start`.
3. [Restore](#backups) the backup you made before the upgrade. Up to 0.3.0, use the
   [script](#without-the-browl-command).

## Backups

The volumes live in Docker's data root (on Docker Desktop, inside its VM), so host backups don't cover them. Back up
`data`, `fuseki` and `jobs`; `sandbox` needs none.

**A backup of `data` is a secret.** It holds the key that signs sign-in cookies (`session.key`), with which anyone can
sign in as an admin, and the users' email addresses. Keep backups outside the git checkout, readable only by you, and
store them as you would a password. Nothing deletes old backups, so delete those you no longer need.

**Restore only backups you trust.** A backup sets who the admins are, the API tokens and the session key. `browl restore`
checks that the archives can be read, not what's in them.

Back up when no load is running, as the services are stopped meanwhile, so the files are consistent. In the
deployment's directory:

```sh
browl backup
```

It makes a folder that only you can read, named with the Compose project and the time, such as
`~/browl-backups/browl-2026-01-31-093000`, and starts the services again if they were running. `--output-dir DIR` puts
the folder in another directory. If a step fails, or the backup is interrupted, as by a dropped SSH session, it says so,
removes the unfinished backup, starts the services again and exits with an error. It can't if it's killed outright
(`kill -9`, or the host goes down): then run `browl up`, or `make up` in a clone, and delete the folder, whose name ends
in `.partial`.

Once the backup is complete, it waits until the services it started are healthy, for at most 5 minutes. If one fails or
isn't healthy in time, it keeps the backup, but exits with an error that names the service: `browl status` and
`browl logs` show more.

Run one backup at a time: one that ends starts the services, and another under way then fails.

To restore, which **replaces everything on the three volumes**, name the folder of the backup you choose:

```sh
browl restore ~/browl-backups/browl-2026-01-31-093000
```

It checks the backup, says which deployment and volumes it will replace, and asks before it stops or deletes anything
(`--yes` skips the question, for scripts). It then starts the services, even if they weren't running before. If a step
fails after the deletion starts, the services stay stopped: fix the cause, and run it again.

Like a backup, it then waits until the services are healthy, for at most 5 minutes, and otherwise exits with an error.
The data is restored by then, so fix what keeps the site down, such as a setting missing from `.env`, or a browl older
than the backup's, and run `browl up`, or `make up` in a clone. Healthy doesn't mean ready: the site may still be
rebuilding its derived data, and show its "Loading" page meanwhile.

To restore to a new host, first create the deployment there without starting it: `browl compose up --no-start`, or in a
clone, `make images` and `docker compose up --no-start`.

Both commands refuse to stop the services if `jobs-init`'s container is gone, as after `docker container prune`, since
the services couldn't start again. `browl up`, or `make up` in a clone, creates it.

Both commands take `--env-file`, as `browl up` does. In a clone, they work on the deployment that `make up` started, and
`make backup` and `make restore BACKUP=~/browl-backups/browl-2026-01-31-093000` run them, from the venv that
`make install` makes. If you installed `browl` with pipx instead, run it in the clone, or add `BROWL=browl` to the
`make` command.

A backup made as this manual said up to 0.3.0 is two files, `browl_data.tar.gz` and `browl_fuseki.tar.gz`. To restore
it, put them in a folder as `data.tar.gz` and `fuseki.tar.gz`. It has no `jobs.tar.gz`, so a restore leaves `jobs` as it
is: until the next upload, the site may offer no ontology file for download, or another load's.

The archives belong together: the job state on `data` names the store on `fuseki` and the files on `jobs`. `jobs` holds
the uploaded ontology, its imports and any reasoner output, so with a large ontology, its archive can be large.

### Without the browl command

These scripts need only Docker, and they and the commands can use each other's backups. They check less: the backup
script keeps a failed backup, under its usual name, and always starts the services, and the restore script doesn't ask
before it deletes. Set `project` to the Compose project's name. To back up:

```sh
project=browl
backup="$HOME/browl-backups/$project-$(date +%Y-%m-%d-%H%M%S)"
mkdir -p "$backup" && chmod 700 "$backup"
docker compose -p "$project" stop
for v in data fuseki jobs; do
  docker run --rm --network none -v "${project}_$v":/volume:ro -v "$backup":/backup debian:trixie-slim \
    sh -c "umask 077 && tar -czf /backup/$v.tar.gz -C /volume ." || echo "FAILED: the backup of $v"
done
docker compose -p "$project" start
ls -l "$backup"
```

If it prints `FAILED`, delete the folder. To leave `session.key` out, add `--exclude=./session.key` after `tar`: browl
makes a new one after a restore, and everyone signs in again.

On Linux, the archives this makes are root's, so reading or copying them needs `sudo`. To restore, set `backup` to the
folder of the backup you choose:

```sh
project=browl
backup="$HOME/browl-backups/browl-2026-01-31-093000"
docker run --rm --network none --mount type=bind,src="$backup",dst=/backup,readonly debian:trixie-slim \
  sh -ec 'cd /backup; gzip -t data.tar.gz fuseki.tar.gz; [ ! -e jobs.tar.gz ] || gzip -t jobs.tar.gz' &&
docker compose -p "$project" stop &&
docker run --rm --network none --mount type=bind,src="$backup",dst=/backup,readonly \
  -v "${project}_data":/volumes/data -v "${project}_fuseki":/volumes/fuseki -v "${project}_jobs":/volumes/jobs \
  debian:trixie-slim sh -ec 'for v in data fuseki jobs; do
    [ -e "/backup/$v.tar.gz" ] || continue
    find "/volumes/$v" -mindepth 1 -delete
    tar -xzpf "/backup/$v.tar.gz" -C "/volumes/$v"
  done' &&
docker compose -p "$project" start
```

It checks the archives first: if `backup` isn't set, or one is damaged, or `data`'s or `fuseki`'s is missing, it stops
there with an error, and the site goes on as it was. Without `jobs.tar.gz`, as in older backups, it leaves `jobs` as it
is. If a later step fails, the stack stays stopped: fix the cause, and restore again.

## Logs and health

`docker compose logs -f app` follows the app's log, which records each load's stages, changes to users and API
tokens, and any errors; `fuseki` and `sandbox` log too. Docker keeps the logs until a container is removed or
recreated.

**Size limits.** Each container keeps at most 5 log files of 50 MB, so 250 MB, and Docker then deletes the oldest. To
change that, set `BROWL_LOG_MAX_FILE_SIZE` (e.g. `10m`) and `BROWL_LOG_MAX_FILES` in `.env`, then run `browl up`, or
`make up` in a clone. That recreates the containers, as the limits apply only to new ones, and so deletes their logs so
far; don't do it while a load runs.

The limits are [options](https://docs.docker.com/engine/logging/drivers/json-file/#options) of Docker's `json-file` log
driver, which the compose file names whatever the host's default is, as Docker refuses them with some other drivers. To
use another driver, such as `journald`, replace each service's `logging` in `docker-compose.override.yml`, in the
deployment's directory; the limits then don't apply:

```yaml
services:
  app:
    logging: {driver: journald}
  fuseki:
    logging: {driver: journald}
  sandbox:
    logging: {driver: journald}
  jobs-init:
    logging: {driver: journald}
```

**Keeping the logs for longer.** Treat the containers' logs as short-term: the limits delete the oldest lines, and
upgrading deletes them all. If you need the history, such as the app's record of changes to users and API tokens, keep
the logs outside the containers. browl logs only to stdout and stderr, so any of
[Docker's log drivers](https://docs.docker.com/engine/logging/configure/#supported-logging-drivers) can take its logs:

- **On a single server that runs systemd,** the simplest is
  [`journald`](https://docs.docker.com/engine/logging/drivers/journald/), as above, which sends them to the host's
  journal. To read them there, see Docker's
  [`journalctl` examples](https://docs.docker.com/engine/logging/drivers/journald/#retrieve-log-messages-with-journalctl);
  the app's container is `browl-app-1`. The journal's size limits, and whether it's kept over a reboot (`Storage=`), are
  set in [`journald.conf`](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html).
- **If you already collect logs centrally,** use the driver for your log service, or `journald` with a log agent that
  reads the journal, as [Fluent Bit](https://docs.fluentbit.io/manual/data-pipeline/inputs/systemd) can. Don't point an
  agent at the `json-file` driver's files, which
  [Docker says](https://docs.docker.com/engine/logging/drivers/json-file/) only its daemon should access.

With a driver that sends the logs elsewhere, `docker compose logs`
[still shows the latest](https://docs.docker.com/engine/logging/dual-logging/).

**Fuseki's queries.** Fuseki logs each query's name, the IRI of the entity it's about, if it's about one, and then its
result and how long it took, which has the same number in brackets:

```text
[2026-01-31 09:30:00] Fuseki     INFO  [2] Query = # entity-axioms.rq <http://example.org/A>
[2026-01-31 09:30:00] Fuseki     INFO  [2] 200 OK (8 ms)
```

A name that ends in `.rq` is a file in [`browl/sparql/`](../../browl/sparql). A failed query's error is logged whole. To
log the queries' text too, for debugging, set `FUSEKI_LOG_QUERIES=full` in `.env` and run `browl up` or `make up`: the
log then grows many times faster, so its limits hold less history.

**Docker's build cache.** Building from source also leaves a build cache, which can reach several gigabytes, and which
these limits don't cover. [`docker builder prune`](https://docs.docker.com/reference/cli/docker/builder/prune/) clears
it, for every project on the host; the next build is then slower.

`/_browl/health` answers `{"status":"ok","fuseki":"up"}` while the app is up, with `"down"` if Fuseki doesn't answer.
It answers even while the site is loading or unavailable, so use it for uptime checks. Each container has its own
health check, which `docker compose ps` shows.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| The app exits at startup with a validation error | A setting is missing or invalid; the error names it. Without sign-in configured, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` and `SEED_ADMINS` are required |
| The app exits at startup, saying `session.key` is damaged | The session key file was emptied or cut short, perhaps by a bad restore; check the volume's other files too. Delete it (`docker compose run --rm --no-deps app rm /data/session.key`) and start again; everyone must sign in again |
| The sandbox won't start: Docker says `cannot access path …/outbox`, or the sandbox's log says the jobs volume "must be mounted read-only" or "is the jobs volume itself" | `jobs-init` didn't run, or the Docker Engine is older than 26, which can't mount the volume's `outbox/` subpath. Upgrade Docker, and start with `browl up` or `docker compose up -d`, which run `jobs-init` first |
| The log warns that `SANDBOX_SOCKET` is unset | The app runs ROBOT itself, unsandboxed. Expected only outside Compose and the manifests above; don't run like this in production |
| Google says `redirect_uri_mismatch` | The OAuth client doesn't list this deployment's redirect URI exactly, as [Deploying with Docker Compose](#deploying-with-docker-compose), step 2, gives it |
| A load fails, "interrupted by restart" or "interrupted by shutdown" | The app was restarted or recreated during the load. Upload again, and don't restart the app while a load runs |
| The site stays "not available" after a restart, and the status page says the rebuild was interrupted | An interrupted rebuild isn't retried. Upload the ontology again |
| Fuseki restarts during a load or under load, logging `OutOfMemoryError` | Raise `FUSEKI_HEAP`, and `FUSEKI_MEM_LIMIT` with it if set. Stopping the current ontology during the load hardly lowers the memory needed |
| A load fails at reasoning with "memory limit" | Raise `REASONER_MAX_HEAP`, and `SANDBOX_MEM_LIMIT` (or the sandbox's memory limit) with it |
| A load fails at reasoning with "killed" | The sandbox's container limit is below `REASONER_MAX_HEAP` plus about 0.5 GiB; raise it |
| A download in another format (`?format=`) fails with "memory limit", "time limit" or "killed" | Raise `CONVERSION_MAX_HEAP` or `CONVERSION_TIMEOUT_S`, and the app's container memory with the heap; the failure is kept until the next load, so restart the app or load again to retry |
| A load, or a rebuild after an upgrade, fails with "time limit: pre-caching took longer than PRE_CACHING_TIMEOUT_S" | Raise it, unless the ontology is small, when Fuseki or the disk may be stuck: see their logs. The next start tries a rebuild again; for a load, upload again |
| The site is "not available" after an admin canceled a rebuild | Restart the app, which tries it again, or upload an ontology |
| A load fails with "disk space" | The jobs volume filled up: the reasoner's output can be much larger than the upload. Give it more space. If it failed in Store Triples or Pre-Cache, the `fuseki` or `data` volume, or in Pre-Cache the disk that holds the app container's `/var/tmp`, may be the full one: give that more space, or have the admin [stop serving the current ontology](admin.md#stopping-the-current-ontology-during-a-load) during the load |
| The site stays on "loading" after an upgrade or a settings change | The app is rebuilding its derived data; the admin status page shows its progress |

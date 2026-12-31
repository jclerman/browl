# Coding standards

How code is written and changed in `browl`. This document governs code style and project policy; `AGENTS.md` adds
instructions specific to coding agents. Requirements and architecture are in [`DESIGN.md`](DESIGN.md).

## Python and tooling

- **Python ≥ 3.12.** CI tests 3.12 and 3.14. Move the newer version up once the dependencies support it.
- **Poetry ≥ 2.5.1.** Dependencies go under `[tool.poetry.dependencies]` (`[project]` declares
  `dynamic = ["dependencies"]`), with caret ranges (`^1.2`). Commit `poetry.lock`; after changing `pyproject.toml`, run
  `poetry lock` and `poetry check`.
- **Layout:** the package is `browl/` at the repo root, not a `src/` layout. Tests are in `tests/`.
- **Spike code** lives in `research/S-n/`. It is linted and formatted, but needs no docstrings, type checking or
  tests, and may `print`.
- **Make targets:** `make install`, `make doctor` (checks the tools development needs), `make lint`, `make test`,
  `make schema-docs` (regenerates the SQLite schema docs, [`SCHEMA.md`](SCHEMA.md)), `make check-schema-docs` (fails if
  they're out of date), `make ci` (lint, the schema docs check, then test, as CI runs them), and `make up` (builds
  the images with browl's version and starts them; [Versions](#versions)).
  [`CONTRIBUTING.md`](../CONTRIBUTING.md) lists the tools.
- **Reuse before writing.** Use the standard library or a well-maintained package where one does the job. Write your
  own only for a good reason (e.g. performance, quality, trustworthiness), and say why in the PR.
  - **No hand-written parsers** for SPARQL or other structured languages, in code or tests, and never regexes: use
    rdflib (`prepareQuery`/`parseQuery`, whose algebra gives a query's structure) or another dedicated parser.
    Building queries from `.rq` templates is fine, and so is a test fake comparing a query with the exact one it
    expects. The regex parsers of Fuseki's results in `browl/rdf.py` predate this rule; [`DESIGN.md`](DESIGN.md) §2.2
    says why they, and three regex scans of RDF text, stay.
- **True by construction.** In new code, make an invariant hold by the code's structure rather than by care: values
  that must agree come from one source (a constant, a CSS custom property, a shared template), so they can't drift.
  Where existing code would need an invasive refactor for that, a test that guarantees the invariant is an acceptable
  fallback.
- **Module constants** go together at the top of the module, after the imports and the logger: public ones first,
  then private ones, each with a docstring or a short comment. Bring an existing module into line when you next change
  its constants.

## Linting and formatting

`pre-commit` runs all of these; CI runs `pre-commit` on every file.

- **ruff** for linting and formatting, line length 120. Beyond ruff's defaults it enables pycodestyle (`E`, `W`), import
  sorting (`I`), pyupgrade (`UP`), bugbear (`B`), comprehensions (`C4`), no `print` (`T20`), docstrings (`D`),
  ruff's own rules (`RUF`), simplifications (`SIM`, except `SIM108`), and PEP 8 naming (`N`).
  - Python methods that implement a Java interface through JPype must use the Java method names. Mark each with
    `# noqa: N802`.
- **mypy** for type checking (see [Typing](#typing)).
- **yamllint** (strict, line length 120) and **actionlint** for YAML and GitHub Actions workflows.
- **markdownlint-cli2** for Markdown, line length 120 (tables exempt).
- **lychee** for Markdown's links within the repo and their `#` anchors (`--offline`: web links aren't checked).
- HTML templates, CSS and JavaScript aren't linted yet. Add linters for them once there's more than a little of each.

## Typing

- Checked with mypy (`disallow_untyped_defs`, `warn_unused_ignores`, `warn_redundant_casts`), with Pydantic's plugin,
  tests included.
- A `cast` or `# type: ignore` is a last resort: say why in a comment beside it or directly above (the pre-commit hook
  `type-ignore-reasons` checks there is one), and give an ignore its error code. Prefer narrowing with an assert, a
  precise annotation, or for input that's invalid on purpose, validating it (`model_validate`, `TypeAdapter`).
- Fully type every function and method signature. Elsewhere, annotate where it isn't redundant or unidiomatic (e.g. not
  `x = 0`).
- Java objects reached through JPype are `Any` to mypy. Keep them inside the bridge modules, and give the functions that
  wrap them Python types.
- **Data classes:** Pydantic checks types where data comes in from outside the code.
  - A record built by position from a database row or from a caller's input (e.g. `browl.derived.Entity`,
    `browl.search.SearchQuery`) is a frozen Pydantic dataclass (`pydantic.dataclasses.dataclass`). Its annotations,
    with bounds such as `Field(ge=0)`, then state and check what the code handles, instead of checks by hand.
  - A page's model is a frozen `BaseModel`.
  - A value built only from data already typed is a plain frozen `dataclass`.

## Tests

- pytest, in `tests/`. Use plain `assert`s and fixtures, not `unittest`-style classes.
- Test data, such as small ontologies, goes in `tests/data/`. Keep it small; large-scale checks belong to the spikes and
  P-24, not the test suite.
- Tests that need Java and `robot.jar` use the `java` fixture, e.g. to run ROBOT or the OFN conversion in a child
  process; tests that call the OWLAPI in the test process use `jvm`, which also starts the JVM. Tests that need Fuseki
  use the `fuseki_url` fixture: a Fuseki at `BROWL_TEST_FUSEKI_URL`, or one the tests start from `docker/fuseki` with
  Docker (built by the tests, unless `BROWL_TEST_FUSEKI_IMAGE` names an image already built, as CI does). Other apps
  from `make_app` get `empty_fuseki`, a healthy Fuseki with no data. It runs queries on rdflib. A test fails if it sends
  `empty_fuseki` a request it can't answer, or looks up the host `fuseki` (`tests/fuseki_guard.py`, #255). `make test`
  downloads the pinned `robot.jar` once (`make robot-jar`), and on macOS the tests find Java 21 when `JAVA_HOME` is
  unset. Locally, these tests are skipped when their needs are missing; in CI they fail instead, so CI runs every test.
- **HTTP mocking:** to fake an HTTP service, give its client an `httpx2.MockTransport`, as `make_app`'s
  `fuseki_transport` and `oidc_transport` take one. Use pytest-httpx2 (respx for `httpx2`) only for a client that can
  neither take a transport nor be tested against a local server; browl has none yet. Don't mock `fetch_client`
  (`browl/imports.py`): its address checks sit below the layer pytest-httpx2 patches, so test it against local servers,
  as `tests/test_imports.py` does. Why: [#255's review](https://github.com/jclerman/browl/issues/255#issuecomment-7665289559).
- Test what only a browser shows (scripts such as `static/hash.js`, htmx, `<noscript>` fallbacks) with Playwright
  (pytest-playwright): have such tests use the `page` fixture, and an app served on a free local port, since a browser
  can't reach the `TestClient`. Tests that only read pages share a server, from a session-scoped fixture that calls
  `shared_server`; it answers only GET and HEAD. A test that changes the app's state, e.g. runs a job or adds an admin,
  needs its own (`live_server`, or `own_server` in `tests/test_browser.py`). Hold or stub responses with `page.route`,
  so tests of ordering or failures don't depend on timing. `make test` installs the headless Chromium (`make browser`);
  these tests are skipped or fail without it, like those above.
- **Accessibility:** `test_axe` (`tests/test_browser.py`) scans each page and state in `SCANS` with axe-core, against
  WCAG 2.1 A and AA, in both themes (P-55). A new page, popup or panel state gets a scan added there in the same PR. Fix
  what it finds; an entry in `AXE_EXCEPTIONS`, naming the rule, the page and the reason, is a decision for review, not
  a way to make CI pass.
- **WebKit and Firefox:** CI runs the browser tests in WebKit, Safari's engine, and in Firefox too, on Linux, as part
  of the required check (#263); `make test-webkit` and `make test-firefox` run them locally. A separate workflow, "WebKit
  on macOS", runs them on the port Safari's users get. It isn't required, as GitHub sometimes has no macOS runner (#347):
  check its result by hand before merging, and re-run it if it never got a runner. The engines differ in ways that
  matter here: in WebKit on macOS, as in Safari, a click doesn't focus a link or button (the `clicks_focus` fixture in
  `tests/test_browser.py` imitates this elsewhere), and Tab skips them (`tab_key`); in both its ports, some characters
  in URLs are escaped differently; in Firefox, a
  script's `focus()` after a click doesn't show as from the keyboard, and print media can't be clicked. Make a test that
  fails in one pass in all, unless the engine can't do what it needs (CDP sessions) or differs on purpose, as Safari
  does; then mark it `chromium_only(reason=...)`, or `not_in("webkit", reason=...)` to skip it only in the engines
  named, or, for a bug in browl, `xfail` it there with the bug's issue.
- Request a fixture as a parameter (`java: None`), even one used only for its side effect, so it's a reference that
  rename and navigation follow. Use `pytest.mark.usefixtures("…")` only for a whole module (`pytestmark`).
- **Marks:** a test that uses a fixture of `FIXTURE_MARKS` (`tests/conftest.py`), directly or through another, gets
  its mark for `-m` to select by, e.g. `-m "not java and not fuseki"`. Request the fixture as a parameter:
  one fetched with `request.getfixturevalue` gives no mark, and a mark written by hand is no substitute, since a test
  with the mark but not the fixture fails.
- **Parallel runs:** `make test` runs the tests in several processes (pytest-xdist), each in any order, so a test
  mustn't depend on another having run, or share state outside its process: use free ports (`port=0`), temporary
  directories and unique names (below). Session fixtures run once per process.
- **Unique names:** give resources tests share, such as Fuseki datasets, generations and files outside `tmp_path`,
  names unique by construction: from `serial` or `fresh_generation` (`tests/helpers.py`), never a random draw or a
  number kept distinct by convention. Bind servers to port 0, and give a port that must stay unused one outside the
  ephemeral range.
- **Waits:** never sleep a fixed time to wait for something to happen, such as a build to start, a poll to be sent or a
  thread to reach a point, since a loaded machine can take longer. Wait for the thing itself: an event that the code or
  a stub sets, `until` or `until_sync` (`tests/helpers.py`), or in browser tests `expect(...)`, `page.wait_for_*` or
  `test_browser.py`'s `page_until`. A fixed wait is fine for checking that something *doesn't* happen (see **Stress
  runs**), or as slow work in a stub. A short timeout used as an assertion, such as `process.wait(timeout=...)` to show
  a process didn't wait out a grace period, is a fixed wait too: check the thing itself, such as a log line, and give
  the wait a timeout only so it fails rather than hangs (#227). `asyncio.sleep(0)`, which only yields to tasks already
  scheduled, isn't a timed wait.
- **Stress runs:** before merging a change to browser tests, polling, the job status pages, or code that starts, signals
  or stops processes (`browl/process.py`, the sandbox, ROBOT), run the tests it touches under `make stress` as
  [`STRESS-TESTING.md`](STRESS-TESTING.md#workflow)'s Workflow says. Give a test's poll intervals through `scaled`
  (`tests/stress.py`), and its waits for something not to happen in multiples of them, so `TIME_SCALE` scales them.
- **Doctests:** examples in the package's docstrings run as tests (`--doctest-modules`; `testpaths` is `tests` and
  `browl`, so `research/`, whose scripts run when imported, isn't collected). Keep them short and working.
- **Coverage:** CI fails below 90% line coverage of the `browl` package.

## Documentation

- **Docstrings:** PEP 257-compliant, Google style (`Args:`, `Returns:`, `Raises:`). A function's summary line is
  imperative ("Return…", "Check that…"); ruff's D401 catches some violations.
  Document a class's attributes in an `Attributes:` section of its docstring, not in docstrings after each attribute.
- **Keep internal documentation terse.** Don't document what the code makes obvious, or could with better naming or
  structure; improve the code instead. Comments explain why, not what.
- When a change alters a design decision, update `docs/DESIGN.md` in the same PR.
- When a change alters a setting, a deployment step or what a page shows, update the manual (`docs/manual/`) in the
  same PR, and retake its screenshots if the pages they show changed (`scripts/manual_screenshots.py`, and by hand for
  the README's, in `docs/screenshots/`, as its README says). Remove a manual's "not yet" note when the feature lands.
- **Don't name a release of browl where the docs work without one:** write `pipx install browl`. Where an example needs
  a version, say with it "or the latest release", so it stays right after the next one. For a shell command, say so in
  the text before it: zsh doesn't take a pasted `# …` as a comment. If commands repeat the version, set it once, in a
  variable. A version that says when browl's behavior changed ("Up to 0.3.0") stays.

## Runtime conventions

- **Logging:** the standard library's `logging`, configured in one place, with plain-text output. Modules get their
  logger with `logging.getLogger(__name__)`. Don't use `print`.
- **Async:** request handlers never block the event loop. SQLite calls run in the thread pool; Java (OWLAPI) calls run
  only in render workers, reached through `browl.render` (DESIGN.md §2.1); Fuseki is called with an async HTTP client.
- **SQL:** the standard library's `sqlite3` with hand-written SQL; no ORM. The derived database is rebuilt on every
  load, and when its build keys change, so it needs no migrations ([`DESIGN.md`](DESIGN.md) §2.5, Build keys);
  pre-caching hooks follow [`SCHEMA.md`](SCHEMA.md)'s rules for the keys. The persistent database (job state, users, API
  tokens) records a schema version and migrates forward from it. Every table and column is described in `.tbls/`, from
  which `make schema-docs` generates `docs/schema/` ([`SCHEMA.md`](SCHEMA.md)).

## Front end

- Jinja2 autoescaping stays on. Use `|safe` only on HTML that `browl` itself built and escaped.
- Plain CSS with custom properties; no CSS framework or build step.
- JavaScript is limited to htmx and small scripts (such as the hash-IRI script), served from static files, not inline.
- **A control either works, or says why it doesn't when it's used.** The upload page is the example
  (`static/upload.js`):
  - **The user can fix it** (e.g. no file is chosen): the control looks normal, and using it says what's missing, as the
    browser's own validation does.
  - **The user has to wait, or it doesn't apply** (e.g. a load is running): the control is dimmed but still clickable,
    `aria-disabled` rather than `disabled`, and a click gives the reason in the same browser bubble
    (`setCustomValidity`, `reportValidity`). `aria-describedby` gives screen readers the reason without a click.
  - **Block only the control that would act,** not the fields that prepare the action, and don't lose what's been entered
    when the block ends.
  - **Without JavaScript,** a click can't give the reason, so disable the controls, dim them all alike, and show the
    reason on the page.
  - Text that comes and goes, such as a notice, mustn't move the rest of the page.
  - A control whose reason is plain from what's around it, such as a pager's arrow on the last page, needs none of this.
- **Text cut to fit its space** (`text-overflow` or a line clamp) has a `title` with the text as served. Text cut at a
  character limit (`cut_name`, `cut_text`) doesn't get its full value in one, as the limits keep huge values out of
  pages. Don't rely on a tooltip alone for text that matters: touch screens and keyboards don't reach it.

## Versions

- **A release's version is set by tagging** its commit `X.Y.Z`, without a `v` (`0.2.0`). A pre-release's tag adds PEP
  440's `aN`, `bN` or `rcN` (`0.2.0a1`, `0.2.0b1`, `0.2.0rc1`), so the tag is the version the wheel, the images and
  `api/v1/info` report. browl's version comes from git: poetry-dynamic-versioning sets it when Poetry installs or builds
  browl (`pyproject.toml`'s `version` is a placeholder), and its build backend does the same for builds without Poetry
  (`pip install .`). A build from the tag gets the tag's version.
- Between releases, a build gets a PEP 440 development version that sorts after the last release:
  `0.1.0.post25.dev0+g2b1c719` is 25 commits after `0.1.0`, at commit `2b1c719`. Uncommitted changes to tracked files
  add `.dirty`; untracked files don't. The last release is the highest release tag merged into the commit, in PEP
  440's order (`0.2.0a1` < `0.2.0b1` < `0.2.0rc1` < `0.2.0rc10` < `0.2.0`), so a hotfix's lower tag merged in later
  doesn't count. After a pre-release the count starts from it: `0.2.0rc1.post3.dev0+g2b1c719`, which sorts between
  `0.2.0rc1` and `0.2.0`. With no release tag (e.g. in a shallow clone), the version counts every commit from `0.0.0`.
- `make install` runs `poetry install --no-root`, which installs the plugin (Poetry installs a project's plugins at
  install) and the dependencies, then `poetry sync`, which installs browl with its version: a plugin loads only from
  the Poetry command after the one that installed it. The venv's editable install records the version, so
  `browl.__version__` there is the one from the last `make install`; run it again to update it. Built packages and
  images get the version at build time.
- The plugin rewrites `pyproject.toml`, the README and the packaged compose file while a Poetry command runs, then
  restores them, so an edit saved meanwhile is lost. The Makefile and the release workflow limit that to `poetry
  build`: `POETRY_DYNAMIC_VERSIONING_COMMANDS=build,install,sync` and `…_COMMANDS_NO_IO=install,sync`, with which
  install and sync set the version without rewriting files and other commands skip the plugin (so `poetry version`
  prints the placeholder; use `make version`). `.claude/settings.json` sets both for coding agents' commands; set them
  in your shell and IDE too (`CONTRIBUTING.md`).
- poetry.lock doesn't cover the plugin or the build backend's requirements, so `pyproject.toml` pins the plugin
  exactly, in both `[tool.poetry.requires-plugins]` and `[build-system]`; `tests/test_version.py` checks that the two
  pins agree. Bump them together, then run `make install`. Keep `version` last in `[tool.poetry]`: the plugin rewrites
  the file during each Poetry command, and moves the key to the table's end when it restores it.
- **Not pinned or hashed:** the plugin's own dependencies (dunamai, Jinja2, MarkupSafe; and tomlkit in builds without
  Poetry), which Poetry can't lock, as with Poetry itself in CI and the Dockerfile. So build release artifacts for
  PyPI with `poetry build` in CI, with the plugin Poetry installs from `[tool.poetry.requires-plugins]`, not with an
  isolated pip build (`python -m build`, `pip wheel`), which resolves the backend's requirements afresh.
- The images are built without `.git`: `make up` and `make images` compute the version on the host, as `make version`
  prints it, with `scripts/version.sh`, which needs no Poetry, and pass it to the build as `BROWL_VERSION`. A plain
  `docker compose build` gets the Dockerfile's default, `0.0.0+unknown`. So does `make up` outside a usable git
  checkout (no git, a source tarball, or a checkout git refuses because another user owns it), where the script warns
  but succeeds. `tests/test_version.py` checks that the script and the plugin agree; change them together. The shell
  scripts take the tag grammar from `scripts/tag-grammar.sh`, which matches `pyproject.toml`'s pattern
  (`tests/test_release.py` checks that they agree).
- Builds need the tags, so CI checks out the whole history. It checks that the installed version, a wheel built with
  pip and the app's image all have the script's version, and fails if that's `0.0.0+unknown`.
- **Releasing** (the steps are below): the tag's commit must be on `main`, or for a hotfix to an older line on a
  `hotfix/X.Y` branch (an exception to the branch names below). `.github/workflows/release.yml` then builds the images
  from that commit on amd64 and arm64 runners, pushes them untagged, runs CI's checks on them
  (`scripts/run-stack-checks.sh`), requiring the tag as the app's version, and tags `ghcr.io/jclerman/browl` and
  `ghcr.io/jclerman/browl-fuseki` with the version, and `latest` if it's the highest release and not a pre-release, with
  signed build provenance. It never overwrites a version's images: to redo a release, delete them in GHCR first. If
  tagging fails partway, re-run the failed jobs, not all of them. To promote a pre-release, tag the final on the same
  commit; the pre-release's release then can't be re-run, as the commit's version is now the final's. A package the
  workflow creates takes the repo's visibility, so both are public (as for `0.2.0a1`); if one ever isn't, make it public
  in its settings on GitHub, as there's no API for that.
- The same workflow builds the sdist and wheel with `poetry build`, checks them (`scripts/check-wheel.sh`, which CI
  also runs, with `twine check`, on its own wheel), and uploads them to TestPyPI, then, after the images are tagged and
  a reviewer approves, to PyPI. Both by trusted publishing: each index has a publisher for this repo, `release.yml`
  and an environment, `testpypi` or `pypi`. Both environments accept only release tags (`[0-9]*.[0-9]*.[0-9]*`), and
  `pypi` requires a reviewer. The README's links to the repo's files are absolute, for PyPI, and a build pins them to
  its tag.
- **The steps:**
  1. Draft a GitHub release with the new tag's name, marked pre-release just when the tag is a pre-release's. Its target
     is the branch or commit to release: `main`, or for a hotfix its `hotfix/X.Y` branch.
  2. Check that the target is at the intended commit, and that CI passed there, then publish the release. GitHub then
     creates the tag at the target, so there's no need to push one first. If the tag already exists, GitHub uses it as
     it is, and ignores the target.
  3. When the TestPyPI job is done, check its upload in a fresh venv, taking only browl from TestPyPI, as anyone
     can put other packages' names there: `pip download --no-deps --index-url https://test.pypi.org/simple/
     browl==X.Y.Z --dest DIR`, then `pip install DIR/browl-*.whl`. Once the images are tagged, run `browl demo` from
     that venv, which runs the release's images, and `browl demo --down`.
  4. Check that the run's commit and tag are the release's, then approve the PyPI job under the run's "Review
     deployments"; or reject it to leave the release off PyPI.
- **Recovery:** a rejected or failed PyPI job can be run again with "Re-run failed jobs" on the same run, within 30
  days (the artifact's retention and GitHub's limit): it uploads the same files, without a new TestPyPI upload. A
  full re-run, or publishing the release again, fails, because the images exist.
- The release workflow's actions are pinned by commit, as are those of any job given a token that can write, and the
  Dockerfiles' base images by digest; Dependabot updates them, and CI's other actions, weekly
  (`.github/dependabot.yml`). The coverage job runs the coverage action's image by digest, which Dependabot can't
  update: it updates the action's pin in `coverage-action-version.yml`, and `make coverage-action-image` then updates
  the image to match (`tests/test_workflows.py` fails until it does).
- Playwright's browsers, for the browser tests, locally and in CI, are trusted by version only: the locked Playwright
  picks their builds, which come over TLS from Playwright's CDN, without checksums (the Makefile's `browser`).

## Git and pull requests

- Never commit to `main`; make each change on its own branch and merge it via PR.
- **Branch names:** short and descriptive, with dashes and no slashes (e.g. `coding-standards`, `p-4-owlapi-bridge`).
- **Commit messages:** an imperative subject of about 72 characters at most, without Conventional Commits prefixes; a
  body, when needed, says what changed and why.
- Before merging, rebase onto `main` (don't merge `main` in) and push with `git push --force-with-lease`.
- PRs are squash-merged, so the PR title becomes the commit subject on `main`; write it as one.
- Cite design-doc IDs in PRs and commits where relevant: requirements (`U-3`, `A-6`), work items (`P-15`), spikes
  (`S-1`).

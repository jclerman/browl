# Contributing to browl

## What you need

Required:

| Tool | Version | For |
| --- | --- | --- |
| Git | | |
| Python | 3.12+ | CI tests 3.12 and 3.14 |
| [Poetry](https://python-poetry.org/docs/#installation) | 2.5.1+ | The venv and its dependencies, from `poetry.lock` |
| curl, shasum, tar | | `make test` downloads the pinned `robot.jar` and Jena tools with them, and `make ci` the pinned [tbls](https://github.com/k1LoW/tbls) |

Optional locally. CI has them all, and there the tests that need them fail instead of being skipped:

| Tool | Version | For |
| --- | --- | --- |
| Java | 21 | Tests marked `java`: those that run ROBOT, the OFN conversion or the OWLAPI (through JPype). On macOS the tests find an installed Java 21 when `JAVA_HOME` is unset; elsewhere, set `JAVA_HOME`. |
| Docker, with Compose | | Tests marked `fuseki`, which start Fuseki in Docker unless `BROWL_TEST_FUSEKI_URL` points at one, saving its logs in `test-logs/`; running the app |
| [ShellCheck](https://www.shellcheck.net/) | | actionlint checks the workflows' `run:` steps with it |

pre-commit fetches the linters it runs, with their own runtimes, the first time it runs them.

## Setting up

```sh
make install   # create the venv from poetry.lock, with browl's version from git, and install the pre-commit git hook
make doctor    # check the tools above, and say what's missing
make ci        # lint and test, as CI does
make help      # list all targets
```

When you run Poetry yourself, or your IDE does, set these in your shell's profile and the IDE's environment, as the
`Makefile` does. Otherwise the versioning plugin rewrites `README.md`, `pyproject.toml` and the packaged compose file
during every Poetry command, and an edit you save meanwhile is lost ([`docs/CODING-STANDARDS.md`](docs/CODING-STANDARDS.md#versions)):

```sh
export POETRY_DYNAMIC_VERSIONING_COMMANDS=build,install,sync
export POETRY_DYNAMIC_VERSIONING_COMMANDS_NO_IO=install,sync
```

The first `make test` downloads `robot.jar` and Jena's tools into `.cache/`, at the versions the `Dockerfile` pins, and
Playwright's headless Chromium (`make browser`, about 100 MB) into Playwright's own cache, for the tests marked
`browser`; if that download fails, `make test` warns and runs without them. The first `make ci` (or `make tbls`)
downloads tbls, at the version the `Makefile` pins, for the SQLite schema docs ([`docs/SCHEMA.md`](docs/SCHEMA.md)). The
git hook runs the linters on each commit; `make lint` runs them on every file.

`make test` runs the tests in 4 processes ([pytest-xdist](https://pytest-xdist.readthedocs.io/)); `TEST_WORKERS` sets
how many (`make test TEST_WORKERS=0` runs them in one), and `TEST_DIST` how xdist hands them out (`--dist`). A plain
`poetry run pytest`, as for a single test or a debugger, runs in one process. `make test-contexts` runs them as `make
test` does, but also records which test covered each line, for `poetry run coverage html` to show; it's slower.

On Linux, Chromium also needs system libraries: `poetry run playwright install-deps chromium-headless-shell` (it asks
for sudo). `make doctor` says whether the browser tests can run.

### Browser tests

The tests marked `browser` (`tests/test_browser.py`) drive headless Chromium through
[Playwright](https://playwright.dev/python/) against the app served on a local port. To run only them, or to watch them
in a visible browser, which needs the full Chromium (`poetry run playwright install chromium`):

```sh
poetry run pytest -m browser
poetry run pytest -m browser --headed --slowmo 500
```

`make test-webkit` runs them in WebKit, Safari's engine, instead, installing it first (`make webkit`, about 70 MB), and
`make test-firefox` in Firefox (`make firefox`, about 110 MB). CI runs them in both, besides Chromium
([`docs/CODING-STANDARDS.md`](docs/CODING-STANDARDS.md)). On Linux, each needs its own system libraries: `poetry run
playwright install-deps webkit` or `firefox`.

One test is opt-in, as it pulls images: `test_demo_in_docker` runs `browl demo` in real Docker, with the published
images of the release `BROWL_TEST_DEMO_IMAGE_TAG` names, such as 0.4.0 or the latest release
(`BROWL_TEST_DEMO_IMAGE_TAG=0.4.0 poetry run pytest -m demo`); CI runs the same check, `scripts/check-demo.sh`, on the
images it builds. A source checkout's `browl` command refuses to start anything unless `BROWL_IMAGE_TAG` names a release.

After a merge to `main`, CI also checks an upgrade from the latest release to the images it built, keeping the
volumes: `scripts/check-upgrade.sh TAG PORT` runs it locally, on images tagged `ghcr.io/jclerman/browl:TAG` and
`ghcr.io/jclerman/browl-fuseki:TAG`.

## Running the app

```sh
cp .env.example .env    # development settings: sign-in off
make up                 # build the images, with browl's version from git, and start them
docker compose logs -f  # follow the logs
```

The site is then at <http://localhost:8000/>; [`docs/CODING-STANDARDS.md`](docs/CODING-STANDARDS.md#versions) says
how its version is set. The settings are described in the operator manual
([`docs/manual/operator.md`](docs/manual/operator.md#settings)), and all of them in [`docs/DESIGN.md`](docs/DESIGN.md)
§2.12. To try sign-in itself, register a Google OAuth client as
[`docs/AUTHENTICATION.md`](docs/AUTHENTICATION.md) says.

## Making changes

- [`docs/CODING-STANDARDS.md`](docs/CODING-STANDARDS.md): code style, tests, and the git and pull-request workflow.
- [`docs/DESIGN.md`](docs/DESIGN.md): requirements, decisions and the plan. Each work item there has a GitHub issue;
  read the design sections it cites before starting.
- [`AGENTS.md`](AGENTS.md): instructions for coding agents.

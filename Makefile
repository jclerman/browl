# Running `make` with no target shows the help.
.DEFAULT_GOAL := help

# The versioning plugin rewrites files (pyproject.toml, the README, the packaged compose file) only for `poetry build`,
# whose packages need them; install and sync set browl's version without rewriting, and other commands skip it
# (docs/CODING-STANDARDS.md, Versions).
export POETRY_DYNAMIC_VERSIONING_COMMANDS ?= build,install,sync
export POETRY_DYNAMIC_VERSIONING_COMMANDS_NO_IO ?= install,sync

################################################################################
# DEVELOPMENT
################################################################################

# The first command also installs the versioning plugin (pyproject.toml), which loads only from the next one, so the
# sync installs browl with its version from git (docs/CODING-STANDARDS.md, Versions).
.PHONY: install
# No cooldown (poetry.toml) here: a fresh checkout's Poetry resolves the versioning plugin against its own packages, and
# fails if any of those is newer. The dependencies come from poetry.lock, which the cooldown already applied to.
install: export POETRY_SOLVER_MIN_RELEASE_AGE := 0
install:  ## Install dependencies into the Poetry venv, matching poetry.lock, and the pre-commit git hook
	poetry install --no-root
	poetry sync
	poetry run pre-commit install

.PHONY: doctor
doctor:  ## Check the tools development needs, and say what's missing (CONTRIBUTING.md)
	@scripts/doctor.sh

.PHONY: lint
lint:  ## Run all pre-commit hooks on all files
	poetry run pre-commit run --all-files

# robot.jar for the tests marked java, which tests/conftest.py uses unless ROBOT_JAR is set (`make test` then doesn't
# download it): the release and checksum the app image pins, read from the Dockerfile. A file target that depends on
# the Dockerfile, so it's downloaded when it's missing or older than the Dockerfile: bumping ROBOT_VERSION gets the new
# release. Any other Dockerfile edit downloads it again too, which is rare enough not to need a recorded version. The
# download goes to a .part file first, so a failed one leaves nothing behind that looks complete.
ROBOT_JAR_CACHE := .cache/robot.jar

# Jena's command-line tools for the tests that load stores (tests/conftest.py uses them unless JENA_HOME is set): the
# release and checksum the app image pins, read from the Dockerfile, downloaded again when it changes, like robot.jar.
# The tools are unpacked into a .part directory first, renamed once complete.
JENA_STAMP := .cache/jena/bin/tdb2.tdbloader

# The tests run in parallel, in TEST_WORKERS processes (pytest-xdist), each with its own JVM, Fuseki container and
# Chromium. More than about 4 don't finish sooner: the JVM and Docker work they start competes for the same cores. Set
# TEST_WORKERS=0 to run them in this one process. TEST_DIST is xdist's --dist, how it hands the workers tests: with
# worksteal, a worker that runs out takes half of another's remaining tests, about 13% faster here than load's batches.
TEST_WORKERS ?= 4
TEST_DIST ?= worksteal

.PHONY: test
test: $(if $(ROBOT_JAR),,$(ROBOT_JAR_CACHE)) $(if $(JENA_HOME),,$(JENA_STAMP)) browser  ## Run tests with coverage, in parallel (TEST_WORKERS)
	poetry run pytest --cov --numprocesses $(TEST_WORKERS) --dist $(TEST_DIST)

# The coverage core that `make test` uses (pyproject.toml) can't record which test covered each line, so this target
# uses the C tracer, which can, though it's slower. `poetry run coverage html` then shows them in htmlcov/.
.PHONY: test-contexts
test-contexts: $(if $(ROBOT_JAR),,$(ROBOT_JAR_CACHE)) $(if $(JENA_HOME),,$(JENA_STAMP)) browser  ## Run tests, also recording which test covered each line (slower)
	COVERAGE_CORE=ctrace poetry run pytest --cov --cov-context=test --numprocesses $(TEST_WORKERS) --dist $(TEST_DIST)

# Without --cov: the browser tests cover only part of the package. Chromium too: some tests run it in an inner pytest.
# Without robot.jar or Jena: no browser test needs Java or Fuseki.
.PHONY: test-webkit
test-webkit: browser webkit  ## Run the browser tests in WebKit, Safari's engine, in parallel (TEST_WORKERS)
	poetry run pytest -m browser --browser webkit --numprocesses $(TEST_WORKERS) --dist $(TEST_DIST)

# As test-webkit, in Firefox.
.PHONY: test-firefox
test-firefox: browser firefox  ## Run the browser tests in Firefox, in parallel (TEST_WORKERS)
	poetry run pytest -m browser --browser firefox --numprocesses $(TEST_WORKERS) --dist $(TEST_DIST)

# Runs tests repeatedly under harsher conditions, to find flaky ones (docs/STRESS-TESTING.md): TESTS selects them, as
# pytest's arguments (all by default), each run COUNT times (tests/stress.py's default unless set). The switches are
# off unless set: LATENCY, NAV_DELAY, CPU_THROTTLE, TIME_SCALE and SHUFFLE.
# poetry's own -- keeps it from reading the -- before TESTS as its own.
.PHONY: stress
stress: $(if $(ROBOT_JAR),,$(ROBOT_JAR_CACHE)) $(if $(JENA_HOME),,$(JENA_STAMP)) browser  ## Run tests COUNT times under harsher conditions, and summarize the failures
	poetry run -- python -m tests.stress $(if $(COUNT),--count $(COUNT)) --workers $(TEST_WORKERS) --dist $(TEST_DIST) \
		$(if $(LATENCY),--latency $(LATENCY)) $(if $(NAV_DELAY),--nav-delay $(NAV_DELAY)) \
		$(if $(CPU_THROTTLE),--cpu-throttle $(CPU_THROTTLE)) \
		$(if $(TIME_SCALE),--time-scale $(TIME_SCALE)) $(if $(SHUFFLE),--shuffle $(SHUFFLE)) -- $(TESTS)

# Playwright's headless Chromium for the tests marked browser, at the version the locked Playwright pins, in
# Playwright's own cache; a no-op once it's there. Unlike the downloads below, it has no checksum here: Playwright picks
# the build, and it comes over TLS from Playwright's CDN, named by the hash-pinned wheel. A failed download only warns,
# except in CI, so `make test` still runs offline, the browser tests skipped. Linux setup: CONTRIBUTING.md.
.PHONY: browser
browser:  ## Install the headless Chromium the browser tests use, unless already present
	poetry run playwright install --only-shell chromium || { \
		test -z "$$CI" && echo "warning: Chromium not installed; the browser tests will be skipped" >&2; }

# Playwright's WebKit and Firefox, as for Chromium above, for `make test-webkit` and `make test-firefox` only, so
# `make test` doesn't download them.
.PHONY: webkit
webkit:  ## Install the WebKit that make test-webkit uses, unless already present
	poetry run playwright install webkit

.PHONY: firefox
firefox:  ## Install the Firefox that make test-firefox uses, unless already present
	poetry run playwright install firefox

.PHONY: robot-jar
robot-jar: $(ROBOT_JAR_CACHE)  ## Download the pinned robot.jar for the tests, unless already present

$(ROBOT_JAR_CACHE): Dockerfile
	mkdir -p $(@D)
	curl -fsSL -o $@.part \
		"https://github.com/ontodev/robot/releases/download/$$(sed -n 's/^ARG ROBOT_VERSION=//p' Dockerfile)/robot.jar"
	echo "$$(sed -n 's/^ARG ROBOT_SHA256=//p' Dockerfile)  $@.part" | shasum -a 256 -c -
	mv $@.part $@

.PHONY: jena
jena: $(JENA_STAMP)  ## Download the pinned Jena tools for the tests, unless already present

$(JENA_STAMP): Dockerfile
	rm -rf .cache/jena .cache/jena.part .cache/jena.tar.gz
	mkdir -p .cache/jena.part
	version=$$(sed -n 's/^ARG JENA_VERSION=//p' Dockerfile); \
	curl -fsSL -o .cache/jena.tar.gz \
		"https://repo1.maven.org/maven2/org/apache/jena/apache-jena/$$version/apache-jena-$$version.tar.gz"
	echo "$$(sed -n 's/^ARG JENA_SHA512=//p' Dockerfile)  .cache/jena.tar.gz" | shasum -a 512 -c -
	tar -xzf .cache/jena.tar.gz -C .cache/jena.part --strip-components=1
	rm .cache/jena.tar.gz
	mv .cache/jena.part .cache/jena
	touch $@

.PHONY: ci
ci: lint check-schema-docs test  ## Run the CI checks locally (lint, the schema docs, then test)

################################################################################
# SCHEMA DOCS
################################################################################

# tbls (https://github.com/k1LoW/tbls) documents the SQLite databases in docs/schema/ (docs/SCHEMA.md). The checksums
# come from the release's checksums-darwin.txt and checksums-linux.txt. The install directory is named for the version,
# so a bump needs no file-time check, and is renamed into place once complete, so a failed download isn't taken as
# installed. tar is bsdtar on macOS, which reads the .zip too.
TBLS_VERSION := 1.96.1
TBLS_SHA256_darwin_amd64 := c744731de4f96517acac234d65175eb9084968abd1a77268d75007b0443a4241
TBLS_SHA256_darwin_arm64 := 99d1d53b02e06635d4d94e2823fecc78b3249e996b1785a199ba1868f9f28a8f
TBLS_SHA256_linux_amd64 := 18285eef0ba7d917214e8bd7dd6a22afe5fea021eed52e7149100a3d10a2af95
TBLS_SHA256_linux_arm64 := f5da6e28b787ca934326870f7b69812c76e097d35a8ae612533108060f76850a
TBLS_OS := $(shell uname -s | tr '[:upper:]' '[:lower:]')
TBLS_ARCH := $(shell uname -m | sed -e 's/^x86_64$$/amd64/' -e 's/^aarch64$$/arm64/')
TBLS_SHA256 := $(TBLS_SHA256_$(TBLS_OS)_$(TBLS_ARCH))
TBLS_ARCHIVE := tbls_v$(TBLS_VERSION)_$(TBLS_OS)_$(TBLS_ARCH).$(if $(filter darwin,$(TBLS_OS)),zip,tar.gz)
TBLS := .cache/tbls/$(TBLS_VERSION)/tbls

# The databases tbls reads; .tbls/*.yml name them.
SCHEMA_DBS := .cache/schema-dbs
SCHEMA_DOCS := derived usages state

.PHONY: tbls
tbls: $(TBLS)  ## Download the pinned tbls for the schema docs, unless already present

.PHONY: tbls-version
tbls-version:  ## Print the pinned tbls version, for CI's cache key and make doctor
	@echo $(TBLS_VERSION)

$(TBLS):
	@test -n "$(TBLS_SHA256)" || { echo "tbls: no pinned build for $(TBLS_OS) $(TBLS_ARCH)" >&2; exit 1; }
	rm -rf .cache/tbls .cache/tbls.part
	mkdir -p .cache/tbls.part
	curl -fsSL -o .cache/tbls.part/$(TBLS_ARCHIVE) \
		"https://github.com/k1LoW/tbls/releases/download/v$(TBLS_VERSION)/$(TBLS_ARCHIVE)"
	echo "$(TBLS_SHA256)  .cache/tbls.part/$(TBLS_ARCHIVE)" | shasum -a 256 -c -
	tar -xf .cache/tbls.part/$(TBLS_ARCHIVE) -C .cache/tbls.part tbls
	rm .cache/tbls.part/$(TBLS_ARCHIVE)
	mkdir -p .cache/tbls
	mv .cache/tbls.part $(@D)

.PHONY: schema-dbs
schema-dbs:
	poetry run python scripts/schema_dbs.py $(SCHEMA_DBS)

.PHONY: schema-docs
schema-docs: $(TBLS) schema-dbs  ## Regenerate docs/schema/ from the SQLite schemas in code
	for db in $(SCHEMA_DOCS); do $(TBLS) doc --rm-dist --config .tbls/$$db.yml || exit 1; done

.PHONY: check-schema-docs
check-schema-docs: $(TBLS) schema-dbs  ## Check that docs/schema/ matches the code, and describes every table and column
	for db in $(SCHEMA_DOCS); do \
		$(TBLS) lint --config .tbls/$$db.yml && $(TBLS) diff --config .tbls/$$db.yml || exit 1; \
	done

################################################################################
# DEPLOYMENT
################################################################################

# Sets BROWL_VERSION, browl's version from git, for the command after it: the app's image gets it as a build argument
# (docs/CODING-STANDARDS.md, Versions). Shared by the targets below, so `make version` shows what the images get.
WITH_VERSION = version=$$(scripts/version.sh) && export BROWL_VERSION=$$version &&

.PHONY: up
up:  ## Build the images, with browl's version from git, and start the services (docs/manual/operator.md)
	$(WITH_VERSION) docker compose up -d --build

# The browl command that the backup targets run: the venv's (`make install`), or for a host without Poetry, another, as
# `make backup BROWL=browl`.
BROWL ?= poetry run browl

.PHONY: backup
backup:  ## Back up the deployment's data to a new folder in ~/browl-backups (docs/manual/operator.md)
	$(BROWL) backup

.PHONY: restore
restore:  ## Replace the deployment's data with the backup in the folder BACKUP, after asking
	@test -n "$(BACKUP)" || { echo "usage: make restore BACKUP=~/browl-backups/FOLDER" >&2; exit 2; }
	$(BROWL) restore "$(BACKUP:~/%=$(HOME)/%)"

.PHONY: images
images:  ## Build the images, with browl's version from git, without starting them
	$(WITH_VERSION) docker compose build

.PHONY: version
version:  ## Print browl's version from git, as the images get it
	@$(WITH_VERSION) echo "$$BROWL_VERSION"

################################################################################
# CI
################################################################################

.PHONY: coverage-action-image
coverage-action-image:  ## Point ci.yml's coverage job at the image of the action commit Dependabot last pinned
	poetry run python scripts/coverage_action_image.py

################################################################################
# UTILS
################################################################################

# See https://marmelab.com/blog/2016/02/29/auto-documented-makefile.html
.PHONY: help
help:  ## Show help documentation
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

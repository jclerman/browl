"""Shared fixtures, the skip rules for tests that need Java, Fuseki or a browser, and the marks for them.

- `java`: Java and `robot.jar` (`ROBOT_JAR`, else `make robot-jar`'s, else the settings' default), e.g. to run ROBOT in
  a child process. On macOS, when `JAVA_HOME` is unset, it's set to Java 21 if that's installed. `jvm` also starts the
  JVM in the test process, for the OWLAPI.
- `fuseki_url`: the Fuseki at `BROWL_TEST_FUSEKI_URL`, or one started from `docker/fuseki` with Docker, built unless
  `BROWL_TEST_FUSEKI_IMAGE` names an image (as CI does): one per worker, on the host's own network on Linux, its logs
  saved in `test-logs/`. `fuseki_base` also needs Jena's tools (`JENA_HOME`, else
  `make jena`'s) and the Fuseki's base directory: a temporary one for a Fuseki the tests start, else
  `BROWL_TEST_FUSEKI_BASE`.
- `browser`, which pytest-playwright's `page` uses: Playwright's headless Chromium (`make browser`), or WebKit or
  Firefox under `--browser webkit` or `--browser firefox` (`make test-webkit`, `make test-firefox`). A test marked
  `chromium_only` is skipped in the others, and one marked `not_in(browser, …, reason=…)` in the browsers named.

`tests/stress.py`'s switches, off by default, shuffle the tests' order and slow `page`'s browser down here.

Tests whose needs are missing are skipped locally, and fail in CI (`CI` set). These fixtures give the tests that use
them a mark (`FIXTURE_MARKS`; see docs/CODING-STANDARDS.md).
"""

import contextlib
import json
import logging
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx2
import jpype
import pytest
from fastapi import FastAPI
from playwright.sync_api import Browser, BrowserType, CDPSession, Page, Playwright, sync_playwright
from playwright.sync_api import Error as PlaywrightError

import browl.generations
from browl import render_worker
from browl.settings import Settings
from tests import stress
from tests.helpers import STAND_IN_FAILURES, LiveServer, OwnServer, ReadOnly, StaticServer, new_test_dataset

ROOT = Path(__file__).parent.parent
DATA = Path(__file__).parent / "data"
FUSEKI_IMAGE = "browl-fuseki-test"
FUSEKI_START_TIMEOUT_S = 60
MAX_FUSEKI_PORT_ATTEMPTS = 3
FUSEKI_LOGS = ROOT / "test-logs"  # the logs of the Fuseki containers the tests ran; CI keeps them if a test fails
ROBOT_JAR_CACHE = ROOT / ".cache" / "robot.jar"  # where `make robot-jar` puts it
JENA_CACHE = ROOT / ".cache" / "jena"  # where `make jena` puts it
PLUGINS = ROOT / ".poetry"
"""The project's Poetry plugins, which `make install` installs."""
MACOS_JAVA_HOME = "/usr/libexec/java_home"
FIXTURE_MARKS = {"java": "java", "fuseki_url": "fuseki", "browser": "browser"}
"""The mark each of these fixtures gives the tests that use it."""

# `pytester` for the tests that run pytest on tests of their own; `tests.fuseki_guard` refuses lookups of `fuseki`.
pytest_plugins = ["pytester", "tests.leaks", "tests.fuseki_guard"]


STRAY_MARKS = pytest.StashKey[str]()
"""Why a test fails: it has a mark of `FIXTURE_MARKS` without the fixture that gives it, or misuses `chromium_only` or
`not_in`."""

BROWSERS = ("chromium", "webkit", "firefox")
"""The browsers pytest-playwright's `--browser` takes, which `not_in` can name."""
CALL_REPORT = pytest.StashKey[pytest.TestReport]()
"""The report of a test's call (`pytest_runtest_makereport`)."""


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> Generator[None]:
    """Mark tests by the fixtures they use, and, if asked, shuffle their order.

    Marks: a test that uses a fixture of `FIXTURE_MARKS`, directly or through another fixture, gets that fixture's
    mark, so `pytest -m "not fuseki"` and the like can select or skip it. A test given one of these marks by hand,
    without the fixture, is an error, as is a `chromium_only` or `not_in` mark without a reason or the `browser`
    fixture, or a `not_in` mark naming no browser, or one `BROWSERS` lacks. It's
    recorded here, and the test fails when it runs (`pytest_runtest_setup`), reported under its own name. Failing
    here, during collection, would crash an xdist worker with an internal error that names some other test.

    Order: this hook wraps the other `pytest_collection_modifyitems` hooks. The marking runs before them, because
    one of them applies `-m`, which selects tests by their marks and deselects the rest, so the marks must be there
    first. The shuffle runs after them, when `BROWL_TEST_SHUFFLE` gives a seed (`tests/stress.py`). Running last
    matters because pytest also reorders tests here, grouping those that share a parametrized fixture of wider scope.
    Every browser test shares pytest-playwright's session-scoped `browser_name`, so a shuffle done before that
    grouping would be partly undone. Each module's tests are kept together (`stress.shuffle`). Every xdist worker
    shuffles from the same seed, and so gets the same order, which xdist requires.
    """
    for item in items:
        fixtures = getattr(item, "fixturenames", ())
        stray = []
        for fixture, mark in FIXTURE_MARKS.items():
            if fixture in fixtures:
                item.add_marker(mark)
            elif item.get_closest_marker(mark):
                stray.append(f"`{mark}` without the `{fixture}` fixture")
        problems = [f"marked {', '.join(stray)}; use the fixture, which gives the mark"] if stray else []
        if chromium_only := item.get_closest_marker("chromium_only"):
            if "browser" not in fixtures:
                problems.append("marked `chromium_only` without the `browser` fixture")
            if not chromium_only_reason(chromium_only):
                problems.append("marked `chromium_only` without a reason")
        for not_in in item.iter_markers("not_in"):
            if "browser" not in fixtures:
                problems.append("marked `not_in` without the `browser` fixture")
            if not not_in.kwargs.get("reason"):
                problems.append("marked `not_in` without a reason")
            if not not_in.args or not set(not_in.args) <= set(BROWSERS):
                problems.append(f"marked `not_in` without browsers of {', '.join(BROWSERS)}: {not_in.args}")
        if problems:
            item.stash[STRAY_MARKS] = "; ".join(problems)
    yield
    if stress.SHUFFLE_SEED is not None:
        items[:] = stress.shuffle(items, lambda item: item.nodeid.split("::")[0], stress.SHUFFLE_SEED)


@pytest.fixture(scope="session")
def shared_servers() -> list[OwnServer]:
    """Return the list of the servers running that tests share, which `shared_server` fills."""
    return []


@pytest.fixture(autouse=True)
def no_wait_for_other_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have a load that replaces another not wait for other server workers' requests, as tests run just one."""
    monkeypatch.setattr(browl.generations, "OTHER_WORKERS_S", 0)


@pytest.fixture(autouse=True)
def log_level_restored() -> Iterator[None]:
    """Put back browl's log level after a test, as `browl.logs.configure` sets it for the whole process (#365).

    Else later tests' `caplog` would have browl's INFO lines too. The rest of what it does, `basicConfig`, does nothing
    under pytest, whose own handlers are on the root logger.
    """
    logger = logging.getLogger("browl")
    level = logger.level
    yield
    logger.setLevel(level)


@pytest.fixture(autouse=True)
def stand_in_answered(shared_servers: list[OwnServer], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail a test whose stand-in Fuseki (`helpers.empty_fuseki`) couldn't answer a request, even if the app went on.

    First wait for the test's requests to shared servers to finish, as its page can close before they do: else their
    failures could count against the next test. It uses `monkeypatch` so that the test's patches last until then.
    """
    STAND_IN_FAILURES.clear()
    yield
    for server in shared_servers:
        server.wait_idle()
    fail_if_unanswered()


def fail_if_unanswered() -> None:
    """Fail if the stand-in Fuseki couldn't answer a request (`STAND_IN_FAILURES`)."""
    if STAND_IN_FAILURES:
        pytest.fail(f"{STAND_IN_FAILURES[0]} ({len(STAND_IN_FAILURES)} unanswered requests in all)", pytrace=False)


def pytest_report_header() -> list[str]:
    """Report the stress switches on (`tests/stress.py`), such as the shuffle's seed, to run the same way again."""
    return stress.active(os.environ)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Keep the report of a test's call, for its fixtures' teardown (`page`)."""
    report = yield
    if report.when == "call":
        item.stash[CALL_REPORT] = report
    return report


@pytest.hookimpl(tryfirst=True)  # before its fixtures are set up
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Fail a test whose marks are misused (`STRAY_MARKS`); skip one marked `chromium_only` or `not_in` as marked."""
    if reason := item.stash.get(STRAY_MARKS, None):
        pytest.fail(reason, pytrace=False)
    callspec = getattr(item, "callspec", None)
    browser = callspec.params.get("browser_name") if callspec else None  # pytest-playwright's
    if (mark := item.get_closest_marker("chromium_only")) and browser not in (None, "chromium"):
        pytest.skip(f"Chromium only: {chromium_only_reason(mark)}")
    for mark in item.iter_markers("not_in"):
        if browser in mark.args:
            pytest.skip(f"Not in {browser}: {mark.kwargs['reason']}")


def chromium_only_reason(mark: pytest.Mark) -> str | None:
    """Return a `chromium_only` mark's reason, given by keyword or position."""
    reason: str | None = mark.kwargs.get("reason", mark.args[0] if mark.args else None)
    return reason


@pytest.fixture
def anyio_backend() -> str:
    """Run the async tests on asyncio, as the app does."""
    return "asyncio"


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """Return a new directory with a path short enough for a Unix socket (macOS allows about 104 bytes)."""
    directory = Path(tempfile.mkdtemp(prefix="browl-", dir="/tmp"))
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return an empty directory, set as `DATA_DIR` in the environment."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def site() -> Iterator[StaticServer]:
    """Yield a local HTTP server with fixed responses (`StaticServer`), recording the paths requested."""
    server = StaticServer()
    try:
        yield server
    finally:
        server.close()


@contextlib.contextmanager
def serving() -> Iterator[Callable[[FastAPI], OwnServer]]:
    """Yield a function that serves an app on a free local port (`OwnServer`); each server stops at the end."""
    servers: list[OwnServer] = []

    def serve(app: FastAPI) -> OwnServer:
        servers.append(OwnServer(app))
        return servers[-1]

    yield serve
    errors = []
    for server in servers:
        try:
            server.close()
        except RuntimeError as error:
            errors.append(error)
    if errors:
        raise errors[0]


@pytest.fixture
def live_server() -> Iterator[Callable[[FastAPI], OwnServer]]:
    """Yield a function that serves an app on a free local port, for this test alone; each server stops after it."""
    with serving() as serve:
        yield serve


Build = Callable[[Callable[[FastAPI], OwnServer]], OwnServer]
"""A function that serves an app with the function given, and loads what it's to serve."""


@pytest.fixture(scope="session")
def shared_server(
    tmp_path_factory: pytest.TempPathFactory, shared_servers: list[OwnServer]
) -> Iterator[Callable[[Build], LiveServer]]:
    """Yield a function that starts a server for many tests to share, for session-scoped fixtures to call (#333).

    It builds the server with the function given, in a `DATA_DIR` of its own. No test can change what the others see:
    they get only its URL and `DATA_DIR` (`LiveServer`), and it refuses requests but GET and HEAD (`ReadOnly`). Tests
    may patch the functions it runs (`monkeypatch`), so its page cache must be off. A test that needs more, such as to
    run a job or add an admin, uses `live_server`.
    """
    with serving() as serve:

        def serve_read_only(app: FastAPI) -> OwnServer:
            app.add_middleware(ReadOnly)
            return serve(app)

        def share(build: Build) -> LiveServer:
            STAND_IN_FAILURES.clear()
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("DATA_DIR", str(tmp_path_factory.mktemp("shared")))
                server = build(serve_read_only)
            fail_if_unanswered()  # here, as `stand_in_answered` starts after session-scoped fixtures
            assert server.app.state.settings.page_cache_size == 0, "a shared server's page cache must be off"
            shared_servers.append(server)
            return LiveServer(server.url, server.data_dir)

        yield share
        shared_servers.clear()


# pytest-playwright (0.10) keeps one Playwright for the whole session, but its sync API marks its event loop as running
# on the main thread until it stops, and async tests can't run meanwhile. These overrides scope it, and the fixtures
# that depend on it, to the test module, otherwise as the plugin's own: keep them in step with the plugin's.

BROWSER_MISSING = ("Executable doesn't exist", "Host system is missing dependencies")
"""What Playwright's launch errors say when the browser, or on Linux its system libraries, aren't installed."""


@pytest.fixture(scope="module")
def playwright(_pw_api_request_contexts: Any) -> Iterator[Playwright]:
    """Start Playwright for one test module."""
    started = sync_playwright().start()
    if _pw_api_request_contexts:
        _pw_api_request_contexts.instrument(started)
    try:
        yield started
    finally:
        started.stop()


@pytest.fixture(scope="module")
def browser_type(playwright: Playwright, browser_name: str) -> BrowserType:
    """Return the browser type to test with, Chromium by default (pytest-playwright's `--browser`)."""
    browser_type: BrowserType = getattr(playwright, browser_name)
    return browser_type


@pytest.fixture(scope="module")
def launch_browser(
    browser_type_launch_args: dict[str, Any], browser_type: BrowserType, connect_options: dict[str, Any] | None
) -> Callable[..., Browser]:
    """Return a function that launches the browser, or connects to one if `connect_options` says where."""

    def launch(**kwargs: Any) -> Browser:
        options = {**browser_type_launch_args, **kwargs}
        if not connect_options:
            return browser_type.launch(**options)
        headers = {"x-playwright-launch-options": json.dumps(options), **(connect_options.get("headers") or {})}
        return browser_type.connect(**{**connect_options, "headers": headers})

    return launch


@pytest.fixture(scope="module")
def browser_context_args(
    pytestconfig: pytest.Config,
    playwright: Playwright,
    device: str | None,
    base_url: str | None,
    _pw_artifacts_folder: tempfile.TemporaryDirectory[str],
) -> dict[str, Any]:
    """Return new browser contexts' options: the device's, the base URL, and where to record video."""
    args: dict[str, Any] = dict(playwright.devices[device]) if device else {}
    if base_url:
        args["base_url"] = base_url
    if pytestconfig.getoption("--video") in ("on", "retain-on-failure"):
        args["record_video_dir"] = _pw_artifacts_folder.name
    return args


@pytest.fixture(scope="module")
def browser(launch_browser: Callable[[], Browser], browser_name: str) -> Iterator[Browser]:
    """Launch the browser, or skip the test if it, or its system libraries, aren't installed."""
    try:
        launched = launch_browser()
    except PlaywrightError as error:
        if not any(text in error.message for text in BROWSER_MISSING):
            raise
        run = "make browser" if browser_name == "chromium" else f"make {browser_name}"
        skip_or_fail(f"no {browser_name} for Playwright (run `{run}`; see CONTRIBUTING.md): {error.message[:200]}")
    try:
        yield launched
    finally:
        launched.close()


@pytest.fixture
def page(page: Page, browser_name: str, request: pytest.FixtureRequest) -> Iterator[Page]:
    """Yield pytest-playwright's page, under `tests/stress.py`'s switches, if they're set.

    Under `BROWL_TEST_LATENCY` or `BROWL_TEST_NAV_DELAY`, fail a test that passed if one of the page's navigations was
    aborted (`stress.watch_aborts`). Under `BROWL_TEST_NAV_DELAY`, turn the page's HTTP cache off, and under
    `BROWL_TEST_CPU_THROTTLE`, slow its CPU down, through a CDP session; `keep_media` keeps `page.emulate_media`
    working with the session attached. These switches need Chromium; in another browser, the test fails.
    """
    if browser_name != "chromium" and (switches := chromium_switches()):
        message = f"{', '.join(switches)}: only in Chromium, not {browser_name} (docs/STRESS-TESTING.md)"
        pytest.fail(message, pytrace=False)
    aborted = stress.watch_aborts(page) if stress.LATENCY or stress.NAV_DELAY else None
    if stress.NAV_DELAY or stress.CPU_THROTTLE != 1:
        session = page.context.new_cdp_session(page)
        if stress.NAV_DELAY:
            session.send("Network.enable")
            session.send("Network.setCacheDisabled", {"cacheDisabled": True})
        if stress.CPU_THROTTLE != 1:
            session.send("Emulation.setCPUThrottlingRate", {"rate": stress.CPU_THROTTLE})
        keep_media(page, session)
    yield page
    if aborted is None:
        return
    if not page.is_closed():
        with contextlib.suppress(PlaywrightError):  # e.g. a navigation under way
            page.evaluate("0")  # the sync API takes in events, such as a late abort's, only during a call
    call = request.node.stash.get(CALL_REPORT, None)
    if aborted and not (call and call.failed):
        pytest.fail(f"navigations aborted, likely by another started while they were under way (#203): {aborted}")


DEFAULT_FONT = 16
"""Browsers' default font size, in pixels, which `font_page` keeps."""


@pytest.fixture
def font_page(page: Page, font: int, launch_browser: Callable[..., Browser]) -> Iterator[Page]:
    """Yield a page whose browser's default font size, which every size in rem follows, media queries' too, is `font`.

    `font` is the test's parameter. Chromium sets it on `page`, through a CDP session; Firefox only at launch, so
    another Firefox is launched with it. WebKit can't set it, so there `font` must be the default.
    """
    assert page.context.browser is not None
    name = page.context.browser.browser_type.name
    if font == DEFAULT_FONT:
        yield page
    elif name == "chromium":
        page.context.new_cdp_session(page).send("Page.setFontSizes", {"fontSizes": {"standard": font}})
        yield page
    elif name == "firefox":
        other = launch_browser(firefox_user_prefs={"font.size.variable.x-western": font})
        try:
            yield other.new_page()
        finally:
            other.close()
    else:
        pytest.fail(f"{name} can't set its default font size to {font}", pytrace=False)


def chromium_switches() -> list[str]:
    """Return the stress switches set that need Chromium: its CDP sessions, or its `net::ERR_ABORTED`."""
    switches = {
        stress.LATENCY_ENV: stress.LATENCY is not None,
        stress.NAV_DELAY_ENV: stress.NAV_DELAY is not None,
        stress.CPU_THROTTLE_ENV: stress.CPU_THROTTLE != 1,
    }
    return [name for name, on in switches.items() if on]


def keep_media(page: Page, session: CDPSession) -> None:
    """Have `page.emulate_media` emulate the same media and color scheme in a CDP session too.

    With the `page` fixture's CDP sessions attached, the page's own emulation was lost at the next navigation (the
    print tests failed under `BROWL_TEST_CPU_THROTTLE`); emulating the same in the session keeps it.
    """
    emulate_media = page.emulate_media
    emulated: dict[str, Any] = {}

    def emulate(**options: Any) -> None:
        emulate_media(**options)
        emulated.update(options)
        features = [{"name": "prefers-color-scheme", "value": emulated.get("color_scheme") or ""}]
        session.send("Emulation.setEmulatedMedia", {"media": emulated.get("media") or "", "features": features})

    page.emulate_media = emulate  # type: ignore[method-assign]  # wraps this page's method, for the page's lifetime


def find_robot_jar() -> Path:
    """Return the `robot.jar` the tests use: `ROBOT_JAR`, else `make robot-jar`'s, else the settings' default."""
    if path := os.environ.get("ROBOT_JAR"):
        return Path(path)
    if ROBOT_JAR_CACHE.is_file():
        return ROBOT_JAR_CACHE
    return Path(Settings.model_fields["robot_jar"].default)


def find_jena_home() -> Path:
    """Return the Jena tools the tests use: `JENA_HOME`, else `make jena`'s, else the settings' default."""
    if path := os.environ.get("JENA_HOME"):
        return Path(path)
    if (JENA_CACHE / "bin").is_dir():
        return JENA_CACHE
    return Path(Settings.model_fields["jena_home"].default)


@pytest.fixture(scope="session")
def jena_home() -> Path:
    """Return Jena's tools, or skip the test if they're missing (run `make jena`)."""
    home = find_jena_home()
    if not (home / "bin" / "tdb2.tdbloader").is_file():
        skip_or_fail(f"no Jena tools at {home} (run `make jena`, or set JENA_HOME)")
    return home


def default_java_home() -> None:
    """On macOS, set `JAVA_HOME` to Java 21 when it's unset and Java 21 is installed; JPype reads it at JVM start.

    Without it, JPype can pick an older Java on a Mac with several.
    """
    if os.environ.get("JAVA_HOME") or not Path(MACOS_JAVA_HOME).is_file():
        return
    found = subprocess.run([MACOS_JAVA_HOME, "-v", "21"], check=False, capture_output=True, text=True)
    if found.returncode == 0 and found.stdout.strip():
        os.environ["JAVA_HOME"] = found.stdout.strip()


def missing_jvm() -> str | None:
    """Set `JAVA_HOME` (`default_java_home`), then return why the JVM can't start, or None if it can."""
    default_java_home()
    if jpype.isJVMStarted():
        return None
    if not find_robot_jar().is_file():
        return f"no robot.jar at {find_robot_jar()} (run `make robot-jar`, or set ROBOT_JAR)"
    try:
        jvm_path = jpype.getDefaultJVMPath()
    except jpype.JVMNotFoundException as error:
        return f"no Java found (set JAVA_HOME): {error}"
    return None if Path(jvm_path).exists() else f"no JVM library at {jvm_path} (set JAVA_HOME)"


def skip_or_fail(reason: str) -> None:
    """Skip the test locally, but fail it in CI, which must run every test."""
    if os.environ.get("CI"):
        pytest.fail(f"CI must run every test: {reason}")
    pytest.skip(reason)


@pytest.fixture(scope="session")
def plugin() -> None:
    """Skip the test (fail it in CI) if Poetry or the versioning plugin, which `make install` installs, is missing."""
    if not shutil.which("poetry"):
        skip_or_fail("no Poetry on PATH")
    if not (PLUGINS / "plugins" / "poetry_dynamic_versioning").is_dir():
        skip_or_fail("no poetry-dynamic-versioning in .poetry/plugins (run `make install`)")


@pytest.fixture(scope="session")
def make() -> None:
    """Skip the test (fail it in CI) if `make` is missing."""
    if not shutil.which("make"):
        skip_or_fail("no `make`")


@pytest.fixture(scope="session")
def compose() -> None:
    """Skip the test (fail it in CI) if `docker compose`, which `config` needs without a daemon, is missing."""
    if shutil.which("docker") is None or subprocess.run(["docker", "compose", "version"], check=False).returncode:
        skip_or_fail("no `docker compose`")


@pytest.fixture(scope="session")
def robot_jar() -> Path:
    """Return the `robot.jar` the tests use (see `find_robot_jar`)."""
    return find_robot_jar()


@pytest.fixture(scope="session")
def java() -> None:
    """Skip the test if Java or `robot.jar` is missing; on macOS, set `JAVA_HOME`, which child processes inherit."""
    reason = missing_jvm()
    if reason:
        skip_or_fail(reason)


@pytest.fixture(scope="session")
def jvm(java: None) -> None:
    """Start the JVM in the test process, on the main thread as it must be, as a render worker starts its own."""
    if not jpype.isJVMStarted():
        render_worker.start_java(str(find_robot_jar()), ["-Xmx1g", "-Xrs"])


def _docker(*args: str) -> str:
    """Run a Docker command and return its output; raise with its stderr if it fails."""
    command = ["docker", *args]
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"`{shlex.join(command)}` failed with exit status {result.returncode}:\n{result.stderr}")
    return result.stdout.strip()


class FusekiExitedError(RuntimeError):
    """A Fuseki container the tests started stopped before it answered."""

    def __init__(self, container: str) -> None:
        """Record the container's logs, which say why."""
        self.logs = _container_logs(container)
        super().__init__(f"the Fuseki container stopped before it answered; its logs:\n{self.logs}")


def _wait_for_fuseki(url: str, container: str | None = None) -> None:
    """Wait until the Fuseki at a URL answers; raise `FusekiExitedError` if its container, if given, stops first."""
    deadline = time.monotonic() + FUSEKI_START_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            if httpx2.get(f"{url}/$/ping", timeout=2).is_success:
                return
        except httpx2.HTTPError:
            pass
        if container is not None and _docker("inspect", "--format", "{{.State.Running}}", container) != "true":
            raise FusekiExitedError(container)
        time.sleep(0.5)
    raise TimeoutError(f"Fuseki at {url} didn't answer within {FUSEKI_START_TIMEOUT_S} s")


def _container_logs(container: str) -> str:
    """Return a container's output, stdout and stderr together, or why it couldn't be read."""
    result = subprocess.run(
        ["docker", "logs", container], check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    return result.stdout if result.returncode == 0 else f"(`docker logs` failed: {result.stdout.strip()})"


def free_port() -> int:
    """Return a local port that's free now; something else may take it before it's used."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def _start_fuseki(image: str, base: Path, host_network: bool, env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Start a Fuseki container from an image, with `base` as its base directory; return the container and its URL.

    `env` adds to its environment.

    On the host's own network (`host_network`), the container adds no network interface, which would make Chromium
    fail the requests under way in other workers' browser tests (`net::ERR_NETWORK_CHANGED`). Its port is one that was
    free a moment ago; if something takes it first, Fuseki exits, and another port is tried, for at most
    `MAX_FUSEKI_PORT_ATTEMPTS` attempts in all. Otherwise Docker publishes the container's port 3030 on a free local
    port.
    """
    run = [
        "run",
        "--detach",
        "--pull",
        "never",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--volume",
        f"{base}:/fuseki",
    ]
    for name, value in (env or {}).items():
        run += ["--env", f"{name}={value}"]
    attempt = 1
    while True:
        port = free_port() if host_network else None
        if port is None:
            network = ["--publish", "127.0.0.1::3030"]
        else:
            network = ["--network", "host", "--env", f"FUSEKI_PORT={port}", "--env", "FUSEKI_HOST=127.0.0.1"]
        container = _docker(*run, *network, image)
        try:
            address = (
                f"127.0.0.1:{port}" if port is not None else _docker("port", container, "3030/tcp").splitlines()[0]
            )
            url = f"http://{address}"
            _wait_for_fuseki(url, container)
        except FusekiExitedError as error:
            _remove_container(container)
            port_taken = "Address already in use" in error.logs
            if not (host_network and port_taken and attempt < MAX_FUSEKI_PORT_ATTEMPTS):
                raise
            attempt += 1
            continue
        except BaseException:
            _remove_container(container)
            raise
        return container, url


def _remove_container(container: str) -> None:
    subprocess.run(["docker", "rm", "--force", container], check=False, capture_output=True)


def fuseki_docker() -> tuple[str, bool]:
    """Return the Fuseki image for the tests, and whether its containers can run on the host's own network.

    The image is `BROWL_TEST_FUSEKI_IMAGE`, else one built from `docker/fuseki`. The host's network is the tests' own
    where Docker runs containers on this machine: on Linux, but not in Docker Desktop's VM.
    """
    info = None
    if shutil.which("docker") is not None:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.OperatingSystem}}"], check=False, capture_output=True, text=True
        )
    if info is None or info.returncode:
        skip_or_fail("no Fuseki: set BROWL_TEST_FUSEKI_URL, or make Docker available")
    assert info is not None
    image = os.environ.get("BROWL_TEST_FUSEKI_IMAGE")
    if not image:
        image = FUSEKI_IMAGE
        _docker("build", "--quiet", "--tag", image, str(ROOT / "docker" / "fuseki"))
    return image, sys.platform == "linux" and "Docker Desktop" not in info.stdout


@pytest.fixture(scope="session")
def fuseki_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, Path | None]]:
    """Yield a Fuseki's URL and its base directory as the tests see it, None if unknown.

    That's `BROWL_TEST_FUSEKI_URL` and `BROWL_TEST_FUSEKI_BASE`, or a Fuseki started in Docker (`fuseki_docker`,
    `_start_fuseki`), whose base is a temporary directory, and which runs as the tests' user, so it can open and delete
    the stores the tests build there. Its logs are saved in `FUSEKI_LOGS` when it's removed, one file per worker.
    """
    if url := os.environ.get("BROWL_TEST_FUSEKI_URL", "").rstrip("/"):
        _wait_for_fuseki(url)
        base = os.environ.get("BROWL_TEST_FUSEKI_BASE")
        yield url, Path(base) if base else None
        return
    image, host_network = fuseki_docker()
    base_dir = tmp_path_factory.mktemp("fuseki")
    container, url = _start_fuseki(image, base_dir, host_network)
    try:
        yield url, base_dir
    finally:
        FUSEKI_LOGS.mkdir(parents=True, exist_ok=True)
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        (FUSEKI_LOGS / f"fuseki-{worker}.log").write_text(_container_logs(container))
        _remove_container(container)


@pytest.fixture(scope="session")
def fuseki_url(fuseki_server: tuple[str, Path | None]) -> str:
    """Return the URL of a Fuseki for the tests (`fuseki_server`)."""
    return fuseki_server[0]


@pytest.fixture(scope="session")
def fuseki_base(fuseki_server: tuple[str, Path | None], jena_home: Path) -> Path:
    """Return the base directory of the tests' Fuseki, where tests build stores; skip the test if it's unknown."""
    base = fuseki_server[1]
    if base is None:
        skip_or_fail("BROWL_TEST_FUSEKI_URL is set but BROWL_TEST_FUSEKI_BASE isn't")
    assert base is not None
    return base


@pytest.fixture(scope="session")
def family_dataset(fuseki_url: str) -> Iterator[str]:
    """Yield the name of an in-memory Fuseki dataset holding `tests/data/family.ttl`, removed afterwards."""
    with httpx2.Client(base_url=fuseki_url, timeout=30) as client:
        name = new_test_dataset(client)
        try:
            client.post(
                f"/{name}/data",
                content=(DATA / "family.ttl").read_bytes(),
                headers={"Content-Type": "text/turtle"},
            ).raise_for_status()
            yield name
        finally:
            client.delete(f"/$/datasets/{name}")

"""Tests for the stress switches and `make stress`'s summary (`tests/stress.py`, #206)."""

import asyncio
import importlib.util
import os
import shlex
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi import FastAPI
from playwright.sync_api import Browser
from playwright.sync_api import Error as PlaywrightError

from tests import stress
from tests.conftest import chromium_switches, keep_media
from tests.helpers import OwnServer, StaticServer, make_settings, run_apart
from tests.stress import Flaky

ROOT = Path(__file__).parent.parent
HOME = Path.home()
"""The home directory, which `pytester` changes, and Playwright finds its browsers by."""
DELAY_S = 0.2
"""The delay in `delayed`'s tests: a response it holds takes at least this long, and one it doesn't, less."""


@pytest.fixture
def no_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset the switches in the environment, which a stress run of these tests sets, for code that reads them."""
    for name in stress.SWITCHES:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("spec", "latency"),
    [
        ("", None),
        ("0-500ms", (0.0, 0.5)),
        (" 100 - 250 ms ", (0.1, 0.25)),
        ("0.5-1.5s", (0.5, 1.5)),
        ("200ms", (0.2, 0.2)),
    ],
)
def test_parse_latency(spec: str, latency: tuple[float, float] | None) -> None:
    """Check that a latency spec gives its range in seconds."""
    assert stress.parse_latency(spec) == pytest.approx(latency)


@pytest.mark.parametrize("spec", ["500", "fast", "1-2-3ms", "-5ms", "500-100ms", "1ms-2s"])
def test_parse_latency_refused(spec: str) -> None:
    """Check that a spec that isn't a time or a range of times, or whose range is backwards, is refused."""
    with pytest.raises(ValueError, match=r"time|range"):
        stress.parse_latency(spec)


@pytest.mark.parametrize(
    ("value", "least", "above", "factor"),
    [("", 1, False, 1.0), ("1", 1, False, 1.0), (" 4 ", 1, False, 4.0), ("0.5", 0, True, 0.5)],
)
def test_parse_factor(value: str, least: float, above: bool, factor: float) -> None:
    """Check that a factor is read as a number, 1 if empty."""
    assert stress.parse_factor(value, least, above=above) == factor


@pytest.mark.parametrize(
    ("value", "least", "above", "error"),
    [("x", 1, False, "not a number"), ("0.5", 1, False, "not at least 1"), ("0", 0, True, "not more than 0")],
)
def test_parse_factor_refused(value: str, least: float, above: bool, error: str) -> None:
    """Check that a factor that isn't a number, or is too small, is refused."""
    with pytest.raises(ValueError, match=error):
        stress.parse_factor(value, least, above=above)


def test_parse_seed() -> None:
    """Check that a seed is a whole number, or None if empty."""
    assert stress.parse_seed("") is None
    assert stress.parse_seed("42") == 42
    with pytest.raises(ValueError, match="not a seed"):
        stress.parse_seed("-1")


def test_shuffle() -> None:
    """Check that the order depends only on the seed, keeps each group together, and changes with the seed."""
    items = [f"{group}{number}" for group in "abcdef" for number in range(5)]
    shuffled = stress.shuffle(items, lambda item: item[0], 7)
    assert shuffled == stress.shuffle(items, lambda item: item[0], 7)
    assert sorted(shuffled) == items
    groups = [item[0] for item in shuffled]
    assert all(groups[index] == groups[index + 1] for index in range(len(groups) - 1) if index % 5 != 4)
    assert shuffled != items
    assert stress.shuffle(items, lambda item: item[0], 8) != shuffled


@pytest.mark.parametrize(
    ("name", "count", "base"),
    [
        ("test_a[chromium-3-20]", 20, "test_a[chromium]"),
        ("test_a[x-y-12-20]", 20, "test_a[x-y]"),
        ("test_a[3-20]", 20, "test_a"),
        ("test_a[3-20]", 1, "test_a[3-20]"),
        ("test_a[3-20]", 5, "test_a[3-20]"),
        ("test_a", 5, "test_a"),
    ],
)
def test_without_step(name: str, count: int, base: str) -> None:
    """Check that only the step pytest-repeat's `--count` adds is removed from a test's name."""
    assert stress.without_step(name, count) == base


JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest">
<testcase classname="tests.test_x" name="test_a[chromium-1-3]" />
<testcase classname="tests.test_x" name="test_a[chromium-2-3]">
  <failure message="AssertionError: 2 == 1&#10;more">trace</failure>
</testcase>
<testcase classname="tests.test_x" name="test_a[chromium-3-3]"><failure message="later">trace</failure></testcase>
<testcase classname="tests.test_x" name="test_b[1-3]" />
<testcase classname="tests.test_x" name="test_b[2-3]" />
<testcase classname="tests.test_x" name="test_b[3-3]"><error message="setup failed">trace</error></testcase>
<testcase classname="tests.test_x" name="test_c[1-3]"><skipped message="no browser" /></testcase>
<testcase classname="tests.test_y" name="test_d[1-3]"><failure>Timeout 5000ms exceeded.</failure></testcase>
<testcase classname="tests.test_y" name="test_d[2-3]"><skipped message="no browser" /></testcase>
<testcase classname="tests.test_y" name="test_e[1-3]" />
</testsuite></testsuites>
"""


def test_summarize(tmp_path: Path) -> None:
    """Check that each test failing at least once is counted over its runs, skips aside, the highest rate first."""
    junit = tmp_path / "junit.xml"
    junit.write_text(JUNIT)
    assert stress.summarize(junit, 3) == [
        Flaky("tests.test_y::test_d", 1, 1, "Timeout 5000ms exceeded."),
        Flaky("tests.test_x::test_a[chromium]", 2, 3, "AssertionError: 2 == 1"),
        Flaky("tests.test_x::test_b", 1, 3, "setup failed"),
    ]


def test_report() -> None:
    """Check that the report gives each failing test's rate and first message, or says none failed."""
    assert stress.report([]) == "No test failed."
    assert stress.report([Flaky("tests.test_x::test_a", 1, 4, "boom")]).splitlines() == [
        "Failed at least once (failures/runs):",
        "  1/4 (25%) tests.test_x::test_a",
        "      boom",
    ]


PYTEST_ARGS = ["--co", "--count", "2", "-k", "a or b", "--", "tests/test_x.py"]
"""pytest's arguments, some of them also, or prefixes of, `main`'s options."""


def test_parse_args() -> None:
    """Check that the options are parsed, those after `--` kept for pytest unchanged, and `--shuffle random` seeded."""
    options, pytest_args = stress.parse_args(["--count", "3", "--shuffle", "random", "--", *PYTEST_ARGS])
    assert options.count == 3
    assert getattr(options, stress.SHUFFLE_ENV).isdigit()
    assert pytest_args == PYTEST_ARGS
    options, pytest_args = stress.parse_args([])
    assert options.count == stress.DEFAULT_COUNT
    assert pytest_args == []


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["--latency", "soon"], "argument --latency: not a time"),
        (["--nav-delay", "5-1ms"], "argument --nav-delay: the range ends before it starts"),
        (["--cpu-throttle", "0.5"], "argument --cpu-throttle: not at least 1"),
        (["--time-scale", "0"], "argument --time-scale: not more than 0"),
        (["--shuffle", "x"], "argument --shuffle: not a seed"),
        (["--co", "--", "tests/test_x.py"], "unrecognized arguments: --co (pytest's go after --)"),
        (["tests/test_x.py"], "unrecognized arguments: tests/test_x.py (pytest's go after --)"),
    ],
)
def test_parse_args_refused(argv: list[str], error: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Check that a bad switch, or an option of pytest's before `--`, is refused before pytest runs."""
    with pytest.raises(SystemExit):
        stress.parse_args(argv)
    assert error in capsys.readouterr().err


@pytest.mark.parametrize(
    ("option", "value", "used"),
    [
        ("--cpu-throttle", "1", ""),
        ("--cpu-throttle", "4", "4"),
        ("--time-scale", "1.0", ""),
        ("--latency", "0ms", "0ms"),
    ],
)
def test_parse_args_unchanged(option: str, value: str, used: str) -> None:
    """Check that a switch's option keeps its value as given, or is empty for a factor of 1, which changes nothing."""
    options, _ = stress.parse_args([option, value])
    assert {getattr(options, name) for name in stress.SWITCHES} - {""} == ({used} - {""})


def test_active() -> None:
    """Check that only the switches whose values change the tests are reported."""
    environ = {
        stress.LATENCY_ENV: "0ms",
        stress.NAV_DELAY_ENV: "",
        stress.CPU_THROTTLE_ENV: "1",
        stress.TIME_SCALE_ENV: "0.5",
        "OTHER": "x",
    }
    assert stress.active(environ) == ["BROWL_TEST_LATENCY=0ms", "BROWL_TEST_TIME_SCALE=0.5"]
    assert stress.active({}) == []


def load_stress(monkeypatch: pytest.MonkeyPatch, **environ: str) -> ModuleType:
    """Return a fresh copy of `tests/stress.py`, imported with only these switches set."""
    for name in stress.SWITCHES:
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("stress_copy", stress.__file__)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_switches_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the switches, unset or set to values that change nothing, leave the tests as they are."""
    for environ in [{}, {stress.CPU_THROTTLE_ENV: "1", stress.TIME_SCALE_ENV: "1", stress.LATENCY_ENV: " "}]:
        module = load_stress(monkeypatch, **environ)
        assert (module.LATENCY, module.NAV_DELAY, module.SHUFFLE_SEED) == (None, None, None)
        assert (module.CPU_THROTTLE, module.TIME_SCALE) == (1, 1)
        assert module.scaled(0.2) == 0.2


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (stress.LATENCY_ENV, "soon"),
        (stress.NAV_DELAY_ENV, "500"),
        (stress.CPU_THROTTLE_ENV, "fast"),
        (stress.TIME_SCALE_ENV, "0"),
        (stress.SHUFFLE_ENV, "x"),
    ],
)
def test_switch_refused_by_name(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    """Check that a bad switch value fails the import with an error that names its variable."""
    with pytest.raises(ValueError, match=f"^{name}: "):
        load_stress(monkeypatch, **{name: value})


def test_run_apart(browser: Browser) -> None:
    """Check that `run_apart` runs a coroutine while Playwright's sync API keeps `asyncio.run` from running one."""

    async def answer() -> int:
        return 42

    refused = answer()
    with pytest.raises(RuntimeError, match="running event loop"):
        asyncio.run(refused)
    refused.close()
    assert run_apart(answer()) == 42


def test_delayed() -> None:
    """Check that `delayed` holds an HTTP response for the latency, passes other messages on, and needs a range."""
    sent: list[tuple[str, float]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": f"{scope['type']}.response.start"})
        await send({"type": f"{scope['type']}.response.body"})

    async def send(message: Any) -> None:
        sent.append((message["type"], time.monotonic()))

    async def run(scope_type: str) -> float:
        start = time.monotonic()
        await stress.delayed(app, (DELAY_S, DELAY_S))({"type": scope_type, "headers": []}, None, send)
        return start

    start = run_apart(run("http"))
    assert [kind for kind, _ in sent] == ["http.response.start", "http.response.body"]
    assert sent[0][1] - start >= DELAY_S
    assert sent[1][1] - sent[0][1] < DELAY_S
    sent.clear()
    start = run_apart(run("lifespan"))
    assert sent[-1][1] - start < DELAY_S
    assert stress.delayed(app, None, None) is app


NAVIGATE = [(b"sec-fetch-mode", b"navigate"), (b"accept", b"text/html")]
"""A navigation's request headers, as the ASGI scope has them."""


@pytest.mark.parametrize(
    ("headers", "latency", "delays"),
    [
        (NAVIGATE, False, 1),
        ([(b"sec-fetch-mode", b"cors"), (b"hx-request", b"true")], False, 0),  # htmx's
        ([(b"sec-fetch-mode", b"no-cors")], False, 0),  # a script or image
        ([], False, 0),  # no header, as from a script that isn't a browser
        (NAVIGATE, True, 2),  # both delays
        ([(b"sec-fetch-mode", b"cors")], True, 1),  # only the latency
    ],
)
def test_delayed_navigations(headers: list[tuple[bytes, bytes]], latency: bool, delays: int) -> None:
    """Check that `delayed`'s navigation delay holds only responses to navigations, on top of the latency.

    The bounds are a whole `DELAY_S` apart, so a busy machine doesn't fail it.
    """
    delay = (DELAY_S, DELAY_S)

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start"})

    async def send(message: Any) -> None:
        pass

    async def run() -> float:
        start = time.monotonic()
        await stress.delayed(app, delay if latency else None, delay)({"type": "http", "headers": headers}, None, send)
        return time.monotonic() - start

    assert delays * DELAY_S <= run_apart(run()) < (delays + 1) * DELAY_S


def test_live_server_delayed(
    live_server: Callable[[FastAPI], OwnServer], data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that the live server holds its responses under `BROWL_TEST_LATENCY`."""
    app = FastAPI()
    app.state.settings = make_settings()
    app.get("/")(lambda: "ok")
    monkeypatch.setattr(stress, "LATENCY", (DELAY_S, DELAY_S))
    server = live_server(app)
    start = time.monotonic()
    with urllib.request.urlopen(server.url) as response:
        assert response.read() == b'"ok"'
    assert time.monotonic() - start >= DELAY_S


@pytest.mark.chromium_only(reason="it watches for Chromium's `net::ERR_ABORTED`")
def test_watch_aborts(browser: Browser, site: StaticServer) -> None:
    """Check that a navigation aborted by another, started while it's under way, is recorded; a test's own abort isn't.

    A page of a context of its own, so that the `page` fixture's check doesn't fail this test.
    """
    context = browser.new_context()
    try:
        page = context.new_page()
        first = site.page("/first", "<p>first</p>", content_type="text/html")
        second = site.page("/second", "<p>second</p>", content_type="text/html")
        held = f"{site.url}/held"
        page.route(held, lambda route: None)  # never answered, so the navigation stays under way
        page.goto(first)
        aborted = stress.watch_aborts(page)
        script = "([held, next]) => { location.href = held; setTimeout(() => { location.href = next; }, 100); }"
        page.evaluate(script, [held, second])
        page.wait_for_url(second)
        page.wait_for_load_state()
        assert aborted == [held]
        page.route(f"{site.url}/refused", lambda route: route.abort())
        with pytest.raises(PlaywrightError):
            page.goto(f"{site.url}/refused")
        assert aborted == [held]
    finally:
        context.close()


def test_ignored_switches() -> None:
    """Check that a switch set in the environment, unlike the run's own, gets a warning naming what to use instead."""
    used = {stress.LATENCY_ENV: "", stress.CPU_THROTTLE_ENV: "4", stress.TIME_SCALE_ENV: "", stress.SHUFFLE_ENV: "7"}
    environ = {
        stress.LATENCY_ENV: "0-500ms",
        stress.CPU_THROTTLE_ENV: "4",  # the same as the run's
        stress.TIME_SCALE_ENV: "",  # unset
        stress.SHUFFLE_ENV: "8",
        "OTHER": "x",
    }
    assert stress.ignored_switches(environ, used) == [
        "BROWL_TEST_LATENCY=0-500ms is ignored by make stress; use LATENCY=0-500ms (--latency)",
        "BROWL_TEST_SHUFFLE=8 is ignored by make stress; use SHUFFLE=8 (--shuffle)",
    ]
    assert stress.ignored_switches({}, used) == []


class FakeRun:
    """A stand-in for `subprocess.run` in `main`, recording the commands and environments it's given.

    Attributes:
        status: The exit status it returns.
        report: Whether it writes `JUNIT` where the command asks for its report.
        commands: The commands.
        envs: Their environments.
    """

    def __init__(self, status: int, report: bool = True) -> None:
        """Return one that exits with this status, having written the report or not."""
        self.status = status
        self.report = report
        self.commands: list[list[str]] = []
        self.envs: list[dict[str, str]] = []

    def __call__(self, command: list[str], env: dict[str, str], check: bool) -> Any:
        """Record a command, and write its report."""
        self.commands.append(command)
        self.envs.append(env)
        if self.report:
            junit = Path(command[command.index("--junitxml") + 1])
            junit.parent.mkdir(parents=True)
            junit.write_text(JUNIT)
        return subprocess.CompletedProcess(command, self.status)


@pytest.fixture
def results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_switches: None) -> Path:
    """Return a directory for `main`'s results."""
    monkeypatch.setattr(stress, "RESULTS", tmp_path)
    return tmp_path


def test_main_command(results: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that `main` runs pytest with its options and the arguments after `--`, unchanged.

    It keeps traces and a report in a new directory for each run, and shows only the switches on.
    """
    run = FakeRun(0)
    monkeypatch.setattr(stress.subprocess, "run", run)
    caplog.set_level("INFO", logger=stress.__name__)
    argv = ["--count", "3", "--workers", "2", "--dist", "load", "--cpu-throttle", "1", "--latency", "0ms"]
    assert stress.main([*argv, "--", *PYTEST_ARGS]) == 0
    assert stress.main(["--count", "3"]) == 0
    first, second = run.commands
    output = Path(first[first.index("--output") + 1])
    assert output.parent == results
    assert first == [
        *(sys.executable, "-m", "pytest", "--count", "3", "--numprocesses", "2", "--dist", "load"),
        *("--tracing", "retain-on-failure", "--output", str(output), "--junitxml", str(output / "junit.xml")),
        *PYTEST_ARGS,
    ]
    assert second[second.index("--output") + 1] != str(output)  # each run its own directory
    assert "--numprocesses" not in second
    assert {name: run.envs[0][name] for name in stress.SWITCHES if run.envs[0][name]} == {stress.LATENCY_ENV: "0ms"}
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0].splitlines()[0] == "Conditions: BROWL_TEST_LATENCY=0ms"
    assert "Conditions: none" in messages[-1]


@pytest.mark.parametrize(("status", "returned"), [(4, 4), (0, 1)])
def test_main_without_report(
    results: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int, returned: int
) -> None:
    """Check that `main` fails, with pytest's status if it has one, when pytest wrote no report."""
    monkeypatch.setattr(stress.subprocess, "run", FakeRun(status, report=False))
    assert stress.main([]) == returned
    assert "pytest wrote no report" in caplog.text


def test_main_warns_of_ignored(
    results: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that `main` warns of an ignored switch at the start and again after the summary."""
    monkeypatch.setenv(stress.LATENCY_ENV, "0-500ms")
    run = FakeRun(1)
    monkeypatch.setattr(stress.subprocess, "run", run)
    caplog.set_level("INFO", logger=stress.__name__)
    assert stress.main(["--count", "3"]) == 1
    assert run.envs[0][stress.LATENCY_ENV] == ""
    warning = "BROWL_TEST_LATENCY=0-500ms is ignored by make stress; use LATENCY=0-500ms (--latency)"
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == warning
    assert messages[-1] == warning
    assert any("tests.test_y::test_d" in message for message in messages)


@pytest.mark.parametrize(
    ("latency", "nav_delay", "throttle", "switches"),
    [
        (None, None, 1.0, []),
        ((0.0, 0.0), None, 1.0, [stress.LATENCY_ENV]),
        (None, (0.0, 1.0), 4.0, [stress.NAV_DELAY_ENV, stress.CPU_THROTTLE_ENV]),
    ],
)
def test_chromium_switches(
    monkeypatch: pytest.MonkeyPatch,
    latency: tuple[float, float] | None,
    nav_delay: tuple[float, float] | None,
    throttle: float,
    switches: list[str],
) -> None:
    """Check that `chromium_switches` names the switches set that need Chromium, which `page` fails a test under."""
    monkeypatch.setattr(stress, "LATENCY", latency)
    monkeypatch.setattr(stress, "NAV_DELAY", nav_delay)
    monkeypatch.setattr(stress, "CPU_THROTTLE", throttle)
    assert chromium_switches() == switches


@pytest.mark.chromium_only(reason="it attaches a CDP session")
def test_keep_media(browser: Browser, site: StaticServer) -> None:
    """Check that `keep_media` keeps `page.emulate_media`'s media and color scheme across navigations.

    With a CDP session attached, as the `page` fixture attaches one.
    """
    context = browser.new_context()
    try:
        page = context.new_page()
        session = context.new_cdp_session(page)
        session.send("Emulation.setCPUThrottlingRate", {"rate": 1})
        keep_media(page, session)
        page.emulate_media(media="print", color_scheme="dark")
        page.goto(site.page("/first", "<p>first</p>", content_type="text/html"))
        page.goto(site.page("/second", "<p>second</p>", content_type="text/html"))
        media = "['print', '(prefers-color-scheme: dark)'].map(query => matchMedia(query).matches)"
        assert page.evaluate(media) == [True, True]
    finally:
        context.close()


ABORTS_CONFTEST = """
from tests.conftest import (
    browser, browser_context_args, browser_type, launch_browser, page, playwright, pytest_runtest_makereport, site
)
"""

ABORTS = """
from tests.helpers import until_sync

SCRIPT = "([held, next]) => { location.href = held; setTimeout(() => { location.href = next; }, 100); }"


def abort(page, site):
    held = f"{site.url}/held"
    page.route(held, lambda route: None)  # never answered, so the navigation stays under way
    page.goto(site.page("/first", "<p>first</p>", content_type="text/html"))
    page.evaluate(SCRIPT, [held, site.page("/second", '<img src="/after">', content_type="text/html")])
    # The second page's image is requested once that page has replaced the held navigation, which the browser has
    # reported aborted by then. With a route, every request waits on Playwright, which passes events on in order, so
    # the abort's event comes first. No Playwright call follows, which would take it in: the `page` fixture's teardown
    # must.
    until_sync(lambda: "/after" in site.requested, "the second page's image")


def test_passes(page, site):
    abort(page, site)


def test_fails(page, site):
    abort(page, site)
    assert False, "failed anyway"
"""


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, no_switches: None) -> pytest.Pytester:
    """Return a `pytester` for inner runs in a child process that can import `tests`, with no switches set."""
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("HOME", str(HOME))
    pytester.makeini("[pytest]\naddopts = -p no:sugar -p no:cacheprovider\n")
    return pytester


@pytest.mark.parametrize("switch", [None, stress.LATENCY_ENV, stress.NAV_DELAY_ENV])
def test_aborted_navigation_fails(
    browser: Browser, inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, switch: str | None
) -> None:
    """Check that, under a delay's switch, the `page` fixture fails a passing test whose navigation was aborted.

    It does so even with no Playwright call after the abort, and leaves a test that failed as it is. With no switch,
    both tests are left as they are. The browser is the inner run's; this one is requested only for the browser
    tests' mark, and skip.
    """
    if switch:
        monkeypatch.setenv(switch, "0ms")
    inner.makeconftest(ABORTS_CONFTEST)
    inner.makepyfile(test_aborts=ABORTS)
    result = inner.runpytest_subprocess(timeout=120)
    if switch:
        result.assert_outcomes(passed=1, failed=1, errors=1)
        result.stdout.fnmatch_lines(["*ERROR at teardown of test_passes*", "*#203*/held*"])
    else:
        result.assert_outcomes(passed=1, failed=1)


SHUFFLE_CONFTEST = """\
import pytest

from tests.conftest import pytest_collection_modifyitems, pytest_report_header


@pytest.fixture(scope="session", params=["one"])
def wide(request):
    return request.param
"""
"""The shuffle's hooks, and a fixture like pytest-playwright's `browser_name`, which pytest groups tests by."""


def test_shuffle_hook(inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that `BROWL_TEST_SHUFFLE` shuffles the tests by module, alike in every xdist worker.

    The order collected is the shuffle's, even with tests that pytest groups by a parametrized session fixture. The
    header shows the switch, but not one that changes nothing.
    """
    inner.makeconftest(SHUFFLE_CONFTEST)
    tests = "".join(f"def test_{number}():\n    pass\n\n\n" for number in range(4))
    wide = "".join(f"def test_{number}(wide):\n    pass\n\n\n" for number in range(4))
    inner.makepyfile(test_a=tests, test_b=wide, test_c=tests, test_d=wide)
    count = 16
    grouped = inner.runpytest_subprocess("--co", "-q", timeout=120).stdout.lines[:count]
    assert [nodeid[5] for nodeid in grouped[::4]] == list("abdc")  # pytest groups the tests that use `wide`
    shuffled = stress.shuffle(grouped, lambda nodeid: nodeid.split("::")[0], 4)
    assert [nodeid[5] for nodeid in shuffled[::4]] == list("dacb")  # which a later regrouping would undo
    monkeypatch.setenv(stress.SHUFFLE_ENV, "4")
    monkeypatch.setenv(stress.CPU_THROTTLE_ENV, "1")
    assert inner.runpytest_subprocess("--co", "-q", timeout=120).stdout.lines[:count] == shuffled
    run = inner.runpytest_subprocess("-n", "2", timeout=120)
    run.assert_outcomes(passed=count)  # xdist fails a run whose workers collected differently
    assert "BROWL_TEST_SHUFFLE=4" in run.stdout.lines
    assert not any(stress.CPU_THROTTLE_ENV in line for line in run.stdout.lines)


MAKE_VARIABLES = ("TESTS", "COUNT", "LATENCY", "NAV_DELAY", "CPU_THROTTLE", "TIME_SCALE", "SHUFFLE", "MAKEFLAGS")
"""The variables `make stress` reads, and the one a make running these tests passes on, to unset."""


def test_make_stress() -> None:
    """Check that `make stress` passes on the switches set, and `TESTS` after `--`, unchanged."""
    env = {name: value for name, value in os.environ.items() if name not in MAKE_VARIABLES}
    variables = ["TESTS=--co tests/test_x.py -k 'a or b'", "LATENCY=0-5ms", "TEST_WORKERS=2", "TEST_DIST=load"]
    shown = subprocess.run(
        ["make", "-n", "stress", *variables], cwd=ROOT, env=env, capture_output=True, text=True, check=True
    ).stdout.replace("\\\n", " ")
    command = next(line for line in shown.splitlines() if "tests.stress" in line)
    assert shlex.split(command) == [
        *("poetry", "run", "--", "python", "-m", "tests.stress"),  # without poetry's --, poetry reads the second
        *("--workers", "2", "--dist", "load", "--latency", "0-5ms"),
        *("--", "--co", "tests/test_x.py", "-k", "a or b"),
    ]

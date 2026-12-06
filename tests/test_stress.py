"""Tests for the stress switches and `make stress`'s summary (`tests/stress.py`, #206)."""

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser
from playwright.sync_api import Error as PlaywrightError

from tests import stress
from tests.helpers import StaticServer
from tests.stress import Flaky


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
    """Check that a spec that isn't a time or a range of times, or whose range is backwards, is refused, by name."""
    with pytest.raises(ValueError, match=stress.LATENCY_ENV):
        stress.parse_latency(spec)
    with pytest.raises(ValueError, match=stress.NAV_DELAY_ENV):
        stress.parse_latency(spec, stress.NAV_DELAY_ENV)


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


def test_parse_args() -> None:
    """Check that the options are parsed, the rest kept for pytest, and `--shuffle random` given a seed."""
    options, tests = stress.parse_args(["--count", "3", "--shuffle", "random", "tests/test_x.py", "-k", "a or b"])
    assert options.count == 3
    assert options.shuffle.isdigit()
    assert tests == ["tests/test_x.py", "-k", "a or b"]


@pytest.mark.parametrize("argv", [["--latency", "soon"], ["--shuffle", "x"]])
def test_parse_args_refused(argv: list[str]) -> None:
    """Check that a bad latency spec or seed is refused before pytest runs."""
    with pytest.raises((ValueError, SystemExit)):
        stress.parse_args(argv)


def test_delayed() -> None:
    """Check that `delayed` holds an HTTP response for the latency, and passes other messages on at once."""
    sent: list[tuple[str, float]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": f"{scope['type']}.response.start"})
        await send({"type": f"{scope['type']}.response.body"})

    async def send(message: Any) -> None:
        sent.append((message["type"], time.monotonic()))

    async def run(scope_type: str) -> float:
        start = time.monotonic()
        await stress.delayed(app, (0.05, 0.05))({"type": scope_type, "headers": []}, None, send)
        return start

    start = asyncio.run(run("http"))
    assert [kind for kind, _ in sent] == ["http.response.start", "http.response.body"]
    assert sent[0][1] - start >= 0.05
    assert sent[1][1] - sent[0][1] < 0.05
    sent.clear()
    start = asyncio.run(run("lifespan"))
    assert sent[-1][1] - start < 0.05


NAVIGATE = [(b"sec-fetch-mode", b"navigate"), (b"accept", b"text/html")]
"""A navigation's request headers, as the ASGI scope has them."""


@pytest.mark.parametrize(
    ("headers", "latency", "nav_delay", "least", "most"),
    [
        (NAVIGATE, None, (0.1, 0.1), 0.1, 0.2),
        ([(b"sec-fetch-mode", b"cors"), (b"hx-request", b"true")], None, (0.1, 0.1), 0, 0.05),  # htmx's
        ([(b"sec-fetch-mode", b"no-cors")], None, (0.1, 0.1), 0, 0.05),  # a script or image
        ([], None, (0.1, 0.1), 0, 0.05),  # no header, as from a script that isn't a browser
        (NAVIGATE, (0.1, 0.1), (0.1, 0.1), 0.2, 0.3),  # both delays
        ([(b"sec-fetch-mode", b"cors")], (0.1, 0.1), (0.1, 0.1), 0.1, 0.2),  # only the latency
    ],
)
def test_delayed_navigations(
    headers: list[tuple[bytes, bytes]],
    latency: tuple[float, float] | None,
    nav_delay: tuple[float, float],
    least: float,
    most: float,
) -> None:
    """Check that `delayed`'s navigation delay holds only responses to navigations, on top of the latency."""

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start"})

    async def send(message: Any) -> None:
        pass

    async def run() -> float:
        start = time.monotonic()
        await stress.delayed(app, latency, nav_delay)({"type": "http", "headers": headers}, None, send)
        return time.monotonic() - start

    assert least <= asyncio.run(run()) < most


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
    used = {stress.LATENCY_ENV: "", stress.CPU_THROTTLE_ENV: "4.0", stress.TIME_SCALE_ENV: "1", stress.SHUFFLE_ENV: "7"}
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


def test_main_warns_of_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that `main` warns of an ignored switch at the start and again after the summary."""
    for name in stress.SWITCHES:  # as a stress run of these tests sets
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(stress.LATENCY_ENV, "0-500ms")
    monkeypatch.setattr(stress, "RESULTS", tmp_path)
    runs: list[dict[str, str]] = []

    def run(command: list[str], env: dict[str, str], check: bool) -> Any:
        runs.append(env)
        junit = Path(command[command.index("--junitxml") + 1])
        junit.parent.mkdir(parents=True)
        junit.write_text(JUNIT)
        return type("Done", (), {"returncode": 1})()

    monkeypatch.setattr(stress.subprocess, "run", run)
    caplog.set_level("INFO", logger=stress.__name__)
    assert stress.main(["--count", "3"]) == 1
    assert runs[0][stress.LATENCY_ENV] == ""
    warning = "BROWL_TEST_LATENCY=0-500ms is ignored by make stress; use LATENCY=0-500ms (--latency)"
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == warning
    assert messages[-1] == warning
    assert any("tests.test_y::test_d" in message for message in messages)

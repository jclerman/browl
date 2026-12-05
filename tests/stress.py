"""Switches that run the tests under harsher conditions, to find flaky ones on purpose, and `make stress`.

`docs/STRESS-TESTING.md` says what each exposes, and how to use them.

Each switch is an environment variable, unset by default, which leaves the tests as they are:

- `BROWL_TEST_LATENCY`: delay each live server response by a random time in a range (`parse_latency`), e.g. `0-500ms`.
- `BROWL_TEST_NAV_DELAY`: hold each of the `page` fixture's navigation requests in the browser for a random time in
  a range, e.g. `0-1000ms` (`hold_navigations`).
- `BROWL_TEST_CPU_THROTTLE`: slow the `page` fixture's browser down by this factor, e.g. `4`, through Chromium's
  `Emulation.setCPUThrottlingRate`.
- `BROWL_TEST_TIME_SCALE`: multiply the tests' poll intervals by this factor (`scaled`), e.g. `0.5`.
- `BROWL_TEST_SHUFFLE`: run the tests in an order shuffled with this seed, an integer (`shuffle`).

`python -m tests.stress` (`make stress`) sets them from its options, runs pytest with each test repeated
(pytest-repeat's `--count`), keeping Playwright's traces of failed tests, and ends with how often each failing test
failed (`main`).
"""

import argparse
import asyncio
import contextlib
import logging
import os
import random
import re
import shlex
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Request, Route

LATENCY_ENV = "BROWL_TEST_LATENCY"
NAV_DELAY_ENV = "BROWL_TEST_NAV_DELAY"
CPU_THROTTLE_ENV = "BROWL_TEST_CPU_THROTTLE"
TIME_SCALE_ENV = "BROWL_TEST_TIME_SCALE"
SHUFFLE_ENV = "BROWL_TEST_SHUFFLE"
SWITCHES = (LATENCY_ENV, NAV_DELAY_ENV, CPU_THROTTLE_ENV, TIME_SCALE_ENV, SHUFFLE_ENV)
OPTIONS = {
    LATENCY_ENV: ("LATENCY", "--latency"),
    NAV_DELAY_ENV: ("NAV_DELAY", "--nav-delay"),
    CPU_THROTTLE_ENV: ("CPU_THROTTLE", "--cpu-throttle"),
    TIME_SCALE_ENV: ("TIME_SCALE", "--time-scale"),
    SHUFFLE_ENV: ("SHUFFLE", "--shuffle"),
}
"""Each switch's `make stress` variable and `main`'s option, which set it."""

logger = logging.getLogger(__name__)

RESULTS = Path(__file__).parent.parent / "stress-results"
"""Where `main` keeps each run's JUnit XML and Playwright traces, in a directory of its own (ignored by git).

Not `test-results/`, which pytest-playwright empties at the start of every run.
"""


def parse_latency(spec: str, name: str = LATENCY_ENV) -> tuple[float, float] | None:
    """Return a latency spec's range in seconds, or None for an empty spec; `name` is the setting's, for errors.

    A spec is a time or a range of times, in `ms` or `s`, e.g. `0-500ms`, `0.1-1s` or `200ms`.

    >>> parse_latency("0-500ms")
    (0.0, 0.5)
    >>> parse_latency("2s")
    (2.0, 2.0)

    Raises:
        ValueError: It isn't such a spec, or its range is backwards.
    """
    if not spec.strip():
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?\s*(ms|s)\s*", spec)
    if not match:
        raise ValueError(f"{name}: not a time or range of times in ms or s, such as 0-500ms: {spec!r}")
    unit = 0.001 if match[3] == "ms" else 1.0
    low = float(match[1]) * unit
    high = float(match[2]) * unit if match[2] else low
    if high < low:
        raise ValueError(f"{name}: the range ends before it starts: {spec!r}")
    return low, high


LATENCY = parse_latency(os.environ.get(LATENCY_ENV, ""))
NAV_DELAY = parse_latency(os.environ.get(NAV_DELAY_ENV, ""), NAV_DELAY_ENV)
CPU_THROTTLE = float(os.environ.get(CPU_THROTTLE_ENV) or 1)
TIME_SCALE = float(os.environ.get(TIME_SCALE_ENV) or 1)
SHUFFLE_SEED = int(seed) if (seed := os.environ.get(SHUFFLE_ENV)) else None


def scaled(seconds: float) -> float:
    """Return a test's poll interval, multiplied by `BROWL_TEST_TIME_SCALE`."""
    return seconds * TIME_SCALE


type ASGIApp = Callable[[Any, Any, Any], Any]


def delayed(app: ASGIApp, latency: tuple[float, float]) -> ASGIApp:
    """Return an ASGI app that holds each of an app's HTTP responses, pages and fragments alike, for a random time.

    The time is drawn from the latency's range for each response, and spent once the app has answered, before the
    response's headers are sent: the response then tells of a state that may have changed by the time it arrives.
    """

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def send_later(message: Any) -> None:
            if message["type"] == "http.response.start":
                await asyncio.sleep(random.uniform(*latency))
            await send(message)

        await app(scope, receive, send_later)

    return serve


def hold_navigations(page: Page, delay: tuple[float, float]) -> list[str]:
    """Hold each of a page's navigation requests for a random time in the delay's range, then let it go on.

    The browser is then slow to get a page it navigates to, as a busy one is, while the old page's scripts run on: a
    script that navigates again meanwhile aborts the first navigation (#203). Other requests, such as htmx's, aren't
    held. Routes a test adds later run first, as Playwright runs the latest; this one runs when they fall back.

    Return a list that fills with the URLs of navigations the browser aborts (`net::ERR_ABORTED`), as another starts:
    a test that follows the navigations, as with `page.expect_navigation`, can pass regardless, unless one lands
    between a response and the page's showing, as on a busy CI runner. A test's own `route.abort()` gives another
    error, `net::ERR_FAILED` by default.

    A sync route handler that waited would hold up every other request's handler, and the test, till it returned, so
    the navigation is let go later on Playwright's own event loop, through its internal objects (`_loop`,
    `_impl_obj`). That loop runs while the test waits in a Playwright call, as tests mostly do.
    """

    async def release(route: Route) -> None:
        with contextlib.suppress(PlaywrightError):  # the page closed meanwhile
            await route._impl_obj.fallback(None, None, None, None)

    def hold(route: Route) -> None:
        if not route.request.is_navigation_request():
            route.fallback()
            return
        loop = page._loop
        loop.call_later(random.uniform(*delay), lambda: loop.create_task(release(route)))

    aborted: list[str] = []
    page.on("requestfailed", lambda request: _note_aborted(request, aborted))
    page.route("**/*", hold)
    return aborted


def _note_aborted(request: Request, aborted: list[str]) -> None:
    if request.is_navigation_request() and request.failure == "net::ERR_ABORTED":
        aborted.append(request.url)


def shuffle[T](items: Sequence[T], group: Callable[[T], str], seed: int) -> list[T]:
    """Return items shuffled with a seed, those of each group still together, so module fixtures are set up once."""
    groups: dict[str, list[T]] = {}
    for item in items:
        groups.setdefault(group(item), []).append(item)
    rng = random.Random(seed)
    ordered = list(groups.values())
    rng.shuffle(ordered)
    for members in ordered:
        rng.shuffle(members)
    return [item for members in ordered for item in members]


@dataclass
class Flaky:
    """A test that failed at least once in a stress run.

    Attributes:
        test: Its name, without pytest-repeat's step.
        failures: How many of its runs failed, or had an error.
        runs: How many times it ran, not counting skips.
        message: The first line of its first failure's message.
    """

    test: str
    failures: int
    runs: int
    message: str


def without_step(name: str, count: int) -> str:
    """Return a test's name without the step pytest-repeat's `--count` adds to its parameters.

    >>> without_step("test_a[chromium-3-20]", 20)
    'test_a[chromium]'
    >>> without_step("test_a[3-20]", 20)
    'test_a'
    """
    if count < 2:
        return name
    return re.sub(rf"(?:\[\d+-{count}\]|-\d+-{count}\])$", lambda match: "]" if match[0][0] == "-" else "", name)


def summarize(junit: Path, count: int) -> list[Flaky]:
    """Return the tests that failed at least once in a JUnit XML report, the most failures first."""
    runs: dict[str, int] = defaultdict(int)
    failures: dict[str, int] = defaultdict(int)
    messages: dict[str, str] = {}
    for case in ElementTree.parse(junit).iter("testcase"):
        if case.find("skipped") is not None:
            continue
        test = f"{case.get('classname')}::{without_step(case.get('name', ''), count)}"
        runs[test] += 1
        failed = case.find("failure")
        if failed is None:
            failed = case.find("error")
        if failed is not None:
            failures[test] += 1
            message = (failed.get("message") or failed.text or "").strip()
            messages.setdefault(test, message.splitlines()[0][:200] if message else "")
    flaky = [Flaky(test, failed, runs[test], messages[test]) for test, failed in failures.items()]
    return sorted(flaky, key=lambda each: (-each.failures / each.runs, each.test))


def report(flaky: Sequence[Flaky]) -> str:
    """Return a summary of the tests that failed: how often, and the first failure's message."""
    if not flaky:
        return "No test failed."
    lines = ["Failed at least once (failures/runs):"]
    for each in flaky:
        lines.append(f"  {each.failures}/{each.runs} ({each.failures / each.runs:.0%}) {each.test}")
        lines.append(f"      {each.message}")
    return "\n".join(lines)


def _same(first: str, second: str) -> bool:
    """Return whether two settings' values are the same, numbers compared as numbers (`4` and `4.0`)."""
    try:
        return float(first) == float(second)
    except ValueError:
        return first.strip() == second.strip()


def ignored_switches(environ: Mapping[str, str], used: Mapping[str, str]) -> list[str]:
    """Return a warning for each switch set in `main`'s environment that differs from the value the run uses.

    `main` sets the switches from its options, so a `BROWL_TEST_*` variable set for it is ignored.
    """
    warnings = []
    for name, (variable, option) in OPTIONS.items():
        value = environ.get(name, "")
        if value and not _same(value, used.get(name, "")):
            warnings.append(f"{name}={value} is ignored by make stress; use {variable}={value} ({option})")
    return warnings


def parse_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    """Return `main`'s options, and the rest of its arguments, for pytest: the tests to run."""
    parser = argparse.ArgumentParser(
        prog="python -m tests.stress", description="Run tests repeatedly under harsher conditions, to find flaky ones."
    )
    parser.add_argument("--count", type=int, default=10, help="run each test this many times (default: %(default)s)")
    parser.add_argument("--latency", default="", help="delay the live server's responses, e.g. 0-500ms")
    parser.add_argument("--nav-delay", default="", help="hold the browser's navigation requests, e.g. 0-1000ms")
    parser.add_argument("--cpu-throttle", type=float, default=1, help="slow the browser down this many times, e.g. 4")
    parser.add_argument("--time-scale", type=float, default=1, help="multiply the tests' poll intervals, e.g. 0.5")
    parser.add_argument("--shuffle", help="shuffle the tests' order with this seed, or `random` for a new one")
    parser.add_argument("--workers", default="4", help="pytest-xdist's --numprocesses (default: %(default)s)")
    parser.add_argument("--dist", default="worksteal", help="pytest-xdist's --dist (default: %(default)s)")
    options, tests = parser.parse_known_args(argv)
    parse_latency(options.latency)  # fails early on a bad spec
    parse_latency(options.nav_delay, NAV_DELAY_ENV)
    if options.shuffle == "random":
        options.shuffle = str(random.randrange(2**32))
    if options.shuffle is not None and not options.shuffle.isdigit():
        parser.error(f"--shuffle: not a seed or `random`: {options.shuffle}")
    return options, tests


def main(argv: Sequence[str]) -> int:
    """Run pytest under the conditions `argv` asks for, report which tests failed and how often; return its status."""
    options, tests = parse_args(argv)
    output = RESULTS / f"stress-{datetime.now():%Y%m%d-%H%M%S}"
    junit = output / "junit.xml"
    env = dict(os.environ) | {
        LATENCY_ENV: options.latency,
        NAV_DELAY_ENV: options.nav_delay,
        CPU_THROTTLE_ENV: str(options.cpu_throttle),
        TIME_SCALE_ENV: str(options.time_scale),
        SHUFFLE_ENV: options.shuffle or "",
    }
    command = [
        *(sys.executable, "-m", "pytest", "--count", str(options.count)),
        *("--numprocesses", options.workers, "--dist", options.dist),
        *("--tracing", "retain-on-failure", "--output", str(output), "--junitxml", str(junit)),
        *tests,
    ]
    conditions = {name: env[name] for name in SWITCHES}
    shown = " ".join(f"{name}={value}" for name, value in conditions.items())
    ignored = ignored_switches(os.environ, env)
    for warning in ignored:
        logger.warning("%s", warning)
    logger.info("%s %s", shown, shlex.join(command))
    status = subprocess.run(command, env=env, check=False).returncode
    if not junit.is_file():
        logger.error("pytest wrote no report (exit status %s)", status)
        return status or 1
    logger.info(
        "%s\nConditions: %s\nJUnit report and failed tests' Playwright traces: %s",
        report(summarize(junit, options.count)),
        shown,
        output,
    )
    for warning in ignored:
        logger.warning("%s", warning)
    return status


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main(sys.argv[1:]))

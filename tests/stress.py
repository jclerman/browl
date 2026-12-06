"""Switches that run the tests under harsher conditions, to find flaky ones, and `make stress` (`main`).

`docs/STRESS-TESTING.md` says what each does and how to use them. Each is an environment variable, unset by default,
which leaves the tests as they are: `BROWL_TEST_LATENCY`, `BROWL_TEST_NAV_DELAY`, `BROWL_TEST_CPU_THROTTLE`,
`BROWL_TEST_TIME_SCALE` and `BROWL_TEST_SHUFFLE`.
"""

import argparse
import asyncio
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
from functools import partial
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from playwright.sync_api import Page, Request

LATENCY_ENV = "BROWL_TEST_LATENCY"
NAV_DELAY_ENV = "BROWL_TEST_NAV_DELAY"
CPU_THROTTLE_ENV = "BROWL_TEST_CPU_THROTTLE"
TIME_SCALE_ENV = "BROWL_TEST_TIME_SCALE"
SHUFFLE_ENV = "BROWL_TEST_SHUFFLE"

logger = logging.getLogger(__name__)

RESULTS = Path(__file__).parent.parent / "stress-results"
"""Where `main` keeps each run's JUnit XML and Playwright traces, in a directory of its own (ignored by git).

Not `test-results/`, which pytest-playwright empties at the start of every run.
"""
DEFAULT_COUNT = 10
"""How many times `main` runs each test, unless told otherwise."""


def parse_latency(spec: str) -> tuple[float, float] | None:
    """Return a latency spec's range in seconds, or None for an empty spec.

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
        raise ValueError(f"not a time or range of times in ms or s, such as 0-500ms: {spec!r}")
    unit = 0.001 if match[3] == "ms" else 1.0
    low = float(match[1]) * unit
    high = float(match[2]) * unit if match[2] else low
    if high < low:
        raise ValueError(f"the range ends before it starts: {spec!r}")
    return low, high


def parse_factor(value: str, least: float, *, above: bool = False) -> float:
    """Return a factor, 1 for an empty value; it must be at least `least`, or more than it if `above`.

    Raises:
        ValueError: It isn't a number, or is too small.
    """
    if not value.strip():
        return 1.0
    try:
        factor = float(value)
    except ValueError:
        raise ValueError(f"not a number: {value!r}") from None
    if not (factor > least if above else factor >= least):
        raise ValueError(f"not {'more than' if above else 'at least'} {least:g}: {value!r}")
    return factor


def parse_seed(value: str) -> int | None:
    """Return a shuffle's seed, a whole number, or None for an empty value.

    Raises:
        ValueError: It isn't a whole number.
    """
    if not value.strip():
        return None
    if not value.strip().isdigit():
        raise ValueError(f"not a seed, a whole number: {value!r}")
    return int(value)


@dataclass(frozen=True)
class Switch:
    """How a switch is set, and what its value means.

    Attributes:
        variable: `make stress`'s variable for it.
        option: `main`'s option for it.
        help: The option's help.
        parse: Return what a value means, or raise `ValueError` for a bad one.
        unchanged: What `parse` returns for a value that leaves the tests as they are, such as an empty one.
    """

    variable: str
    option: str
    help: str
    parse: Callable[[str], object]
    unchanged: object


OPTIONS = {
    LATENCY_ENV: Switch("LATENCY", "--latency", "delay the live server's responses, e.g. 0-500ms", parse_latency, None),
    NAV_DELAY_ENV: Switch(
        "NAV_DELAY",
        "--nav-delay",
        "delay the live server's responses to navigations, e.g. 0-1000ms",
        parse_latency,
        None,
    ),
    CPU_THROTTLE_ENV: Switch(
        "CPU_THROTTLE",
        "--cpu-throttle",
        "slow the browser down this many times, e.g. 4",
        partial(parse_factor, least=1),
        1.0,
    ),
    TIME_SCALE_ENV: Switch(
        "TIME_SCALE",
        "--time-scale",
        "multiply the tests' poll intervals, e.g. 0.5",
        partial(parse_factor, least=0, above=True),
        1.0,
    ),
    SHUFFLE_ENV: Switch(
        "SHUFFLE", "--shuffle", "shuffle the tests' order with this seed, or `random` for a new one", parse_seed, None
    ),
}
"""Each switch, by its environment variable."""
SWITCHES = tuple(OPTIONS)
"""The switches' environment variables."""


def _from_environment(name: str) -> Any:
    """Return what a switch's environment variable means, naming it in any error."""
    try:
        return OPTIONS[name].parse(os.environ.get(name, ""))
    except ValueError as error:
        raise ValueError(f"{name}: {error}") from None


LATENCY: tuple[float, float] | None = _from_environment(LATENCY_ENV)
NAV_DELAY: tuple[float, float] | None = _from_environment(NAV_DELAY_ENV)
CPU_THROTTLE: float = _from_environment(CPU_THROTTLE_ENV)
TIME_SCALE: float = _from_environment(TIME_SCALE_ENV)
SHUFFLE_SEED: int | None = _from_environment(SHUFFLE_ENV)


def active(environ: Mapping[str, str]) -> list[str]:
    """Return `NAME=value` for each switch in an environment whose value changes the tests (not a factor of 1)."""
    return [
        f"{name}={value}"
        for name, switch in OPTIONS.items()
        if switch.parse(value := environ.get(name, "")) != switch.unchanged
    ]


def scaled(seconds: float) -> float:
    """Return a test's poll interval, multiplied by `BROWL_TEST_TIME_SCALE`."""
    return seconds * TIME_SCALE


type ASGIApp = Callable[[Any, Any, Any], Any]


def delayed(app: ASGIApp, latency: tuple[float, float] | None, nav_delay: tuple[float, float] | None = None) -> ASGIApp:
    """Return an ASGI app that holds an app's HTTP responses for a random time, drawn for each from a range.

    With neither range, return the app itself.

    `latency` holds every response, pages and htmx fragments alike. `nav_delay` holds only responses to a browser's
    navigations, the requests with `Sec-Fetch-Mode: navigate`: the browser is then slow to get a page it navigates to,
    as from a busy server, while the old page's scripts and polls run on, and a script that navigates again meanwhile
    aborts the first navigation (#203). A navigation with both gets both delays, added together.

    The time is spent once the app has answered, before the response's headers are sent: the response then tells of a
    state that may have changed by the time it arrives.
    """
    if latency is None and nav_delay is None:
        return app

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        delay = 0.0
        if scope["type"] == "http":
            if latency:
                delay += random.uniform(*latency)
            if nav_delay and (b"sec-fetch-mode", b"navigate") in scope["headers"]:
                delay += random.uniform(*nav_delay)
        if not delay:
            await app(scope, receive, send)
            return

        async def send_later(message: Any) -> None:
            if message["type"] == "http.response.start":
                await asyncio.sleep(delay)
            await send(message)

        await app(scope, receive, send_later)

    return serve


def watch_aborts(page: Page) -> list[str]:
    """Return a list that fills with the URLs of a page's navigations that end in `net::ERR_ABORTED`.

    That's usually a navigation the browser aborted as another started, though a download, a 204 response or a test's
    own `route.abort("aborted")` ends so too; a plain `route.abort()` gives `net::ERR_FAILED`. A test that follows the
    navigations, as with `page.expect_navigation`, can pass regardless, and likely fails only when the abort lands at
    a worse moment, as it may on a busy CI runner (#203). Under `BROWL_TEST_LATENCY` or `BROWL_TEST_NAV_DELAY` the
    `page` fixture fails the test instead.
    """
    aborted: list[str] = []
    page.on("requestfailed", lambda request: _note_aborted(request, aborted))
    return aborted


def _note_aborted(request: Request, aborted: list[str]) -> None:
    if request.is_navigation_request() and request.failure == "net::ERR_ABORTED":
        aborted.append(request.url)


def shuffle[T](items: Sequence[T], group: Callable[[T], str], seed: int) -> list[T]:
    """Return items shuffled with a seed, each group's still together.

    Grouped by module, a module's tests aren't interleaved with others', which would set its module fixtures up again
    and again; xdist may still split a module's tests across its workers.
    """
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
    """Return the tests that failed at least once in a JUnit XML report, the highest failure rate first."""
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


def ignored_switches(environ: Mapping[str, str], used: Mapping[str, str]) -> list[str]:
    """Return a warning for each switch set in `main`'s environment that differs from the value the run uses.

    `main` sets the switches from its options, so a `BROWL_TEST_*` variable set for it is ignored.
    """
    warnings = []
    for name, switch in OPTIONS.items():
        value = environ.get(name, "")
        if value and value != used.get(name, ""):
            warnings.append(
                f"{name}={value} is ignored by make stress; use {switch.variable}={value} ({switch.option})"
            )
    return warnings


def _option(name: str) -> Callable[[str], str]:
    """Return an argparse type for a switch's option: a value it accepts, as given, or "" if it changes nothing."""
    switch = OPTIONS[name]

    def check(value: str) -> str:
        if name == SHUFFLE_ENV and value == "random":
            value = str(random.randrange(2**32))
        try:
            parsed = switch.parse(value)
        except ValueError as error:
            raise argparse.ArgumentTypeError(str(error)) from None
        return "" if parsed == switch.unchanged else value

    return check


def parse_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    """Return `main`'s options, each switch's under its variable's name, and the arguments after `--`, for pytest.

    Raises:
        SystemExit: An option before `--` is unknown, or has a bad value.
    """
    argv = list(argv)
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(
        prog="python -m tests.stress",
        usage="%(prog)s [options] [-- pytest's arguments]",
        description="Run tests repeatedly under harsher conditions, to find flaky ones.",
        epilog="The arguments after -- go to pytest unchanged, e.g. -- tests/test_browser.py -k usage.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--count", type=int, default=DEFAULT_COUNT, help="run each test this many times (default: %(default)s)"
    )
    for name, switch in OPTIONS.items():
        parser.add_argument(
            switch.option, dest=name, metavar=switch.variable, type=_option(name), default="", help=switch.help
        )
    parser.add_argument("--workers", help="pytest-xdist's --numprocesses (default: none, so no xdist)")
    parser.add_argument("--dist", help="pytest-xdist's --dist (default: xdist's)")
    options, unknown = parser.parse_known_args(argv[:split])
    if unknown:
        parser.error(f"unrecognized arguments: {shlex.join(unknown)} (pytest's go after --)")
    return options, argv[split + 1 :]


def main(argv: Sequence[str]) -> int:
    """Run pytest under the conditions `argv` asks for, report which tests failed and how often; return its status."""
    options, pytest_args = parse_args(argv)
    output = RESULTS / f"stress-{datetime.now():%Y%m%d-%H%M%S-%f}"
    junit = output / "junit.xml"
    env = dict(os.environ) | {name: getattr(options, name) for name in SWITCHES}
    command = [sys.executable, "-m", "pytest", "--count", str(options.count)]
    if options.workers is not None:
        command += ["--numprocesses", options.workers]
    if options.dist is not None:
        command += ["--dist", options.dist]
    command += ["--tracing", "retain-on-failure", "--output", str(output), "--junitxml", str(junit), *pytest_args]
    shown = " ".join(active(env)) or "none"
    ignored = ignored_switches(os.environ, env)
    for warning in ignored:
        logger.warning("%s", warning)
    logger.info("Conditions: %s\n%s", shown, shlex.join(command))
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

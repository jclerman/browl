"""Tests for the plugin that fails a test that looks up the default `FUSEKI_URL`'s host (`tests.fuseki_guard`)."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FAILED = "*looked up the host *, the default FUSEKI_URL's*"

SYNC = """
import socket
import pytest

@pytest.mark.parametrize("host", ["fuseki", b"fuseki", "FUSEKI.", b"Fuseki."])
def test_lookup(host):
    with pytest.raises(socket.gaierror):  # caught, as an app would
        socket.getaddrinfo(host, 3030)
"""

ASYNC = """
import asyncio
import httpx2
import pytest

def test_lookup():
    async def get():
        async with httpx2.AsyncClient() as client:
            with pytest.raises(httpx2.ConnectError):
                await client.get("http://fuseki:3030/$/ping")
    asyncio.run(get())
"""

LOOK_UP = """
import socket

def look_up():
    try:
        socket.getaddrinfo("fuseki", 3030)
    except socket.gaierror:
        pass
"""

MODULE_FIXTURES = """
import pytest
from look_up import look_up

@pytest.fixture(scope="module")
def at_setup():
    look_up()

@pytest.fixture(scope="module")
def at_teardown():
    yield
    look_up()

def test_setup(at_setup):
    pass

def test_teardown(at_teardown):
    pass
"""

SESSION_FIXTURE = """
import pytest
from look_up import look_up

@pytest.fixture(scope="session")
def at_session_teardown():
    yield
    look_up()

def test_session_teardown(at_session_teardown):
    pass
"""

OTHER_HOST = """
import socket

def test_lookup():
    assert socket.getaddrinfo("localhost", 3030)
"""

UNPATCHED = """
import socket

def test_unpatched():
    assert socket.getaddrinfo.__module__ == "socket"
"""


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """Return a `pytester` whose runs use `tests.fuseki_guard`, with no Fuseki of the tests' own."""
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.delenv("BROWL_TEST_FUSEKI_URL", raising=False)
    addopts = ["-p", "no:sugar", "-p", "no:cacheprovider", "-p", "tests.fuseki_guard"]
    pytester.makepyprojecttoml(f"[tool.pytest]\naddopts = {json.dumps(addopts)}\n")
    return pytester


@pytest.mark.parametrize("workers", ["0", "2"])
def test_sync_lookup_fails(inner: pytest.Pytester, workers: str) -> None:
    """Check that a lookup with `socket.getaddrinfo`, by `str` or `bytes`, in any case, fails, though it was caught."""
    inner.makepyfile(SYNC)
    result = inner.runpytest_subprocess("-n", workers, timeout=60)
    result.assert_outcomes(failed=4)
    result.stdout.fnmatch_lines([f"{FAILED} (1 lookups in all)"])


def test_async_lookup_fails(inner: pytest.Pytester) -> None:
    """Check that an async httpx2 request to the host fails the test, though its `ConnectError` was caught."""
    inner.makepyfile(ASYNC)
    result = inner.runpytest_subprocess("-n", "0", timeout=60)
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines([FAILED])


def test_fixture_lookups_fail(inner: pytest.Pytester) -> None:
    """Check that lookups in a wider fixture's setup or teardown are reported, at the setup or teardown they were in."""
    inner.makepyfile(look_up=LOOK_UP, test_a=MODULE_FIXTURES, test_b=SESSION_FIXTURE)
    result = inner.runpytest_subprocess("-n", "0", timeout=60)
    result.assert_outcomes(passed=2, errors=3)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at setup of test_setup*",
            "*ERROR at teardown of test_teardown*",
            "*ERROR at teardown of test_session_teardown*",
        ]
    )


def test_other_host_passes(inner: pytest.Pytester) -> None:
    """Check that a lookup of another host passes, so the tests above fail only for the host."""
    inner.makepyfile(OTHER_HOST)
    inner.runpytest_subprocess("-n", "0", timeout=60).assert_outcomes(passed=1)


@pytest.mark.parametrize(("url", "patched"), [("http://fuseki:3030", False), ("http://localhost:3030", True)])
def test_off_for_tests_fuseki_there(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, url: str, patched: bool
) -> None:
    """Check that the guard is off when the tests' own Fuseki is at the host, as inside the Compose network."""
    monkeypatch.setenv("BROWL_TEST_FUSEKI_URL", url)
    inner.makepyfile(UNPATCHED)
    inner.runpytest_subprocess("-n", "0", timeout=60).assert_outcomes(passed=0 if patched else 1, failed=int(patched))

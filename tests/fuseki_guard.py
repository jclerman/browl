"""A pytest plugin that refuses lookups of the default `FUSEKI_URL`'s host, `fuseki`, and fails the test that made one.

Why: only Docker Compose's network has that host. An app with the default `FUSEKI_URL` and no stand-in for Fuseki
looked it up for each query, and one slow answer from the resolver failed a test in CI (#255). `helpers.make_app` now
gives such an app `helpers.empty_fuseki`; this plugin makes sure nothing looks the host up anyway.

It patches `socket.getaddrinfo`, through which the sync and async HTTP clients both resolve (asyncio's in a thread),
with the host as `str` or `bytes`. A lookup is refused at once, and reported in the next test report of its process:
the failing phase of the test, or the setup or teardown of a fixture of wider scope. It's off when the tests' own
Fuseki is at that host (`BROWL_TEST_FUSEKI_URL`), as when they run inside the Compose network.

PYTEST_DONT_REWRITE: `tests.helpers` imports it before pytest registers it, and it has no asserts to rewrite.
"""

import os
import socket
import threading
import urllib.parse
from collections.abc import Generator
from typing import Any

import pytest

from browl.settings import Settings

DEFAULT_FUSEKI_HOST: str = Settings.model_fields["fuseki_url"].default.host
"""The host of the settings' default `FUSEKI_URL`."""


class FusekiLookupError(socket.gaierror):
    """Something looked up `DEFAULT_FUSEKI_HOST`."""


class _Lookups:
    """The lookups of `DEFAULT_FUSEKI_HOST` not yet reported: how many, and the first's message."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # lookups come from server threads too
        self.count = 0
        self.first: str | None = None

    def add(self, message: str) -> None:
        """Record a lookup."""
        with self._lock:
            self.count += 1
            self.first = self.first or message

    def take(self) -> str | None:
        """Return a report of the lookups recorded, if any, and forget them."""
        with self._lock:
            count, first = self.count, self.first
            self.count, self.first = 0, None
        return None if first is None else f"{first} ({count} lookups in all)"


LOOKUPS = _Lookups()


def is_default_host(host: object) -> bool:
    """Return whether a host given to `getaddrinfo`, as `str` or `bytes`, is `DEFAULT_FUSEKI_HOST`, in any case."""
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    return isinstance(host, str) and host.lower().rstrip(".") == DEFAULT_FUSEKI_HOST


def pytest_configure(config: pytest.Config) -> None:
    """Refuse lookups of `DEFAULT_FUSEKI_HOST`, in every process, unless the tests' own Fuseki is there."""
    if urllib.parse.urlsplit(os.environ.get("BROWL_TEST_FUSEKI_URL", "")).hostname == DEFAULT_FUSEKI_HOST:
        return
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if is_default_host(host):
            message = (
                f"looked up the host {host!r}, the default FUSEKI_URL's: give the app a Fuseki of the tests' "
                "(`fuseki_url`) or a transport (`make_app`'s default is `empty_fuseki`)"
            )
            LOOKUPS.add(message)
            raise FusekiLookupError(socket.EAI_NONAME, message)
        return real_getaddrinfo(host, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo

    def restore() -> None:
        socket.getaddrinfo = real_getaddrinfo

    config.add_cleanup(restore)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport() -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Fail a test's phase if there were lookups since the last report, even if the app took them in its stride."""
    report = yield
    if (lookups := LOOKUPS.take()) is not None:
        if report.failed:
            report.sections.append(("fuseki lookups", lookups))
        else:
            report.outcome, report.longrepr = "failed", lookups
    return report

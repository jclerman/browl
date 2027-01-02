"""Helpers shared by the tests."""

import asyncio
import base64
import concurrent.futures
import contextlib
import dataclasses
import functools
import html.parser
import http.server
import itertools
import json
import os
import re
import signal
import sqlite3
import ssl
import subprocess
import threading
import time
import urllib.parse
import warnings
from collections import Counter, defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from concurrent.futures import Future
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self, overload

import httpx2
import itsdangerous
import jpype
import pytest
import tinycss2
import tinycss2.ast
import uvicorn
from anyio.from_thread import BlockingPortal
from fastapi import FastAPI, testclient
from rdflib import Dataset, Graph
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.algebra import traverse
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import Query
from rdflib.query import ResultRow
from rdflib.term import Identifier, Variable
from starlette.applications import Starlette
from starlette.datastructures import State
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

import browl.home
import browl.overview
import browl.precache.stage
import browl.usage_tables
import browl.usages
from browl import auth, derived, outbox, render_worker, search
from browl.annotations import AnnotationValue, LiteralValue
from browl.api_tokens import ApiToken, TokenStore
from browl.app import create_app
from browl.derived import DerivedReader
from browl.emails import canonical_email
from browl.enums import EntityType, JobStage, Reasoner
from browl.fuseki import (
    _QUERY_NAME,
    END_VARIABLE,
    NTRIPLES,
    SPARQL_QUERY,
    TSV,
    UNION_GRAPHS,
    FusekiClient,
    NamedQuery,
    SelectResult,
)
from browl.imports import OWL_IMPORTS
from browl.jobs import MIGRATIONS, STATE_DB, JobContext, JobState, ServedLoad, StageFunction
from browl.jobtypes import ImportResult
from browl.loading import dataset_name
from browl.names import curie_prefixes, name_property_iris
from browl.overview import ReadAxioms
from browl.pages import templates
from browl.precache import hierarchies, lists, members, mentions, values
from browl.precache import names as precache_names
from browl.precache.core import Hook
from browl.precache.deprecated import mark_deprecated
from browl.precache.entities import Reserved, fill_hash_prefix, fill_type_count, insert_datatypes, insert_entities
from browl.precache.keys import build_keys
from browl.precache.stage import HOOKS, pre_cache
from browl.precache.usage_table import DERIVED
from browl.rdf import IRI, RDF, RDFS, XSD_STRING, Literal
from browl.rdf_formats import FORMAT_SPECS, RdfFormat
from browl.render import Renderer
from browl.sandbox import Runner
from browl.settings import Settings
from browl.static import STATIC_DIR, VERSION_PARAM, file_version
from browl.token_labels import number_repeated
from browl.urls import URLMapper
from browl.usage_tables import build_file
from browl.usages import UsageStore
from tests import stress
from tests.fuseki_guard import DEFAULT_FUSEKI_HOST

SEED_ADMIN = "seed@example.org"
"""`AUTH_ON`'s seed admin."""

AUTH_ON = {
    "AUTH_DISABLED": False,
    "OIDC_CLIENT_ID": "browl-test",
    "OIDC_CLIENT_SECRET": "test-secret",
    "SEED_ADMINS": [SEED_ADMIN],
}
"""Settings for `make_settings` and `make_app` that turn authentication on, with a seed admin."""

TEST_URL = "http://example.org"
"""`make_settings`'s `BASE_URL`, without the path: where `TestClient` sends its requests."""
STAND_IN_FAILURES: list[str] = []
"""The requests the stand-in Fuseki couldn't answer (`empty_fuseki`), which `conftest.stand_in_answered` fails for."""
THEME_NAMES = {"auto": "Automatic theme (the browser's setting)", "light": "Light theme", "dark": "Dark theme"}
"""The bar's theme switch's radios' names, by value, in order (#274)."""
_EMPTY_DATASET = Dataset()


STATIC_PREFIX = "/_browl/static/"
"""The path the app serves its static files under."""


def render_macro(template: str, macro: str, *args: object) -> str:
    """Return what a template's macro renders with these arguments, importing it as the app's templates do."""
    source = f'{{% from "{template}" import {macro} as macro %}}' + "{{ macro(*args) }}"
    return templates.env.from_string(source).render(args=args)


def static_href(name: str, root_path: str = "") -> str:
    """Return the versioned URL pages link a static file by (`browl.static.static_url`)."""
    return f"{root_path}{STATIC_PREFIX}{name}?{VERSION_PARAM}={file_version(STATIC_DIR / name)}"


class TestClient(testclient.TestClient):
    """FastAPI's `TestClient`, sending its requests to `TEST_URL`'s host, which an app with authentication off allows.

    Starlette's default host, `testserver`, isn't one (`browl.app.allowed_hosts`).
    """

    app: FastAPI

    def __init__(self, app: FastAPI, base_url: str = TEST_URL, **kwargs: Any) -> None:
        """Make a client of the app, at `base_url`."""
        super().__init__(app, base_url=base_url, **kwargs)

    def started_portal(self) -> BlockingPortal:
        """Return the portal to the app's event loop, which the client has only while started (in `with`)."""
        if self.portal is None:
            raise RuntimeError("the test client isn't started: use it in `with`")
        return self.portal

    @overload
    def call[*Ts, T](self, func: Callable[[*Ts], Awaitable[T]], *args: *Ts) -> T: ...

    @overload
    def call[*Ts, T](self, func: Callable[[*Ts], T], *args: *Ts) -> T: ...

    def call[*Ts, T](self, func: Callable[[*Ts], Awaitable[T] | T], *args: *Ts) -> Awaitable[T] | T:
        """Call a function with its arguments on the app's event loop, as the app's own code runs; return its result.

        It takes the function and its arguments, as anyio's `BlockingPortal.call` does, awaiting a coroutine function's
        result; `OwnServer.call` takes a coroutine instead.
        """
        return self.started_portal().call(func, *args)

    def start_task_soon[*Ts, T](self, func: Callable[[*Ts], Awaitable[T]], *args: *Ts) -> Future[T]:
        """Start a coroutine function on the app's event loop, and return a future of its result."""
        return self.started_portal().start_task_soon(func, *args)


def empty_reply(request: render_worker.Request) -> render_worker.Reply | None:
    """Return the reply to a request with no triples, as from `empty_fuseki`, without the JVM; else None.

    It's the reply `browl.render_worker.handle` gives, which `test_helpers.test_empty_reply` checks.
    """
    match request:
        case render_worker.OverviewRequest(ntriples=""):
            return render_worker.OverviewReply(axioms=[])
        case render_worker.UsageRequest(subject="", general="", annotations="", assertions="", subjects=subjects):
            return render_worker.UsageReply(by_subject={subject: [] for subject in subjects}, general=[])
    return None


class LocalRenderer(Renderer):
    """Renders in the test process, whose JVM the `jvm` fixture starts, as a render worker would, its reply as JSON.

    Without the JVM, a request with no triples, as from `empty_fuseki`, gets `empty_reply`.
    """

    async def call(self, request: bytes) -> render_worker.Reply:
        """Render a request here (`browl.render_worker.handle`), and return its reply, through JSON as a worker's."""
        parsed = render_worker.REQUEST.validate_json(request)
        if not jpype.isJVMStarted() and (empty := empty_reply(parsed)) is not None:
            return empty
        reply = render_worker.handle(parsed)
        return render_worker.REPLY.validate_json(render_worker.REPLY.dump_json(reply))


def make_settings(settings: Mapping[str, object] = {}) -> Settings:
    """Return settings for tests: authentication off, DATA_DIR from the environment, and any `settings` given.

    The page cache is off, as many tests change what a page shows (with `monkeypatch`) between requests for it, without
    a load; `tests/test_page_cache.py` turns it on.
    """
    defaults = {
        "BASE_URL": f"{TEST_URL}/",
        "AUTH_DISABLED": True,
        "DATA_DIR": os.environ["DATA_DIR"],
        "PAGE_CACHE_SIZE": 0,
    }
    return Settings.model_validate(defaults | dict(settings))


def make_app(
    fuseki_transport: httpx2.AsyncBaseTransport | None = None,
    oidc_transport: httpx2.AsyncBaseTransport | None = None,
    real_stages: bool = False,
    usage_tables: bool = False,
    search_workers: bool = False,
    settings: Mapping[str, object] = {},
) -> FastAPI:
    """Return an app with `make_settings(settings)` and the transports given, rendering in the test process.

    Without a `fuseki_transport` or a `FUSEKI_URL` in `settings`, an app whose `FUSEKI_URL` is at `DEFAULT_FUSEKI_HOST`
    gets `empty_fuseki`'s (`tests.fuseki_guard`). Its renderer is a `LocalRenderer`. Its load jobs run no background
    stages, unless `real_stages`, when they run the app's own; it builds no usage tables unless `usage_tables`.
    Searches in any order run in this process, unless `search_workers`.
    """
    app_settings = make_settings(settings)
    if (
        fuseki_transport is None
        and "FUSEKI_URL" not in settings
        and app_settings.fuseki_url.host == DEFAULT_FUSEKI_HOST
    ):
        fuseki_transport = httpx2.MockTransport(empty_fuseki)
    return create_app(
        app_settings,
        fuseki_transport=fuseki_transport,
        oidc_transport=oidc_transport,
        renderer=LocalRenderer(),
        stages=None if real_stages else {},
        usage_tables=usage_tables,
        search_workers=search_workers,
    )


def fail_with(error: Exception) -> Callable[..., object]:
    """Return an async function that raises an error."""

    async def fail(*args: object, **kwargs: object) -> object:
        raise error

    return fail


def app_request(**state: object) -> Request:
    """Return a request to an app whose state (`app.state`) is `state`, for code that reads only the app's state."""
    app = Starlette()
    app.state = State(state)
    return Request({"type": "http", "app": app})


def session_cookie(data_dir: Path, email: str, signed_in_at: bool = True) -> str:
    """Return a session cookie's value that signs in an email address now, as the sign-in callback would.

    It's signed as Starlette's `SessionMiddleware` signs one, with the key in `DATA_DIR`. Without `signed_in_at`, it
    lacks the sign-in time, as sessions made before it was kept did.
    """
    session = {auth._SESSION_EMAIL: email}
    if signed_in_at:
        session[auth._SESSION_SIGNED_IN_AT] = datetime.now(UTC).isoformat()
    signer = itsdangerous.TimestampSigner(auth.session_key(data_dir))
    return signer.sign(base64.b64encode(json.dumps(session).encode())).decode()


def sign_in_as(client: TestClient, data_dir: Path, email: str) -> None:
    """Give a client a session signed in as an email address (`session_cookie`)."""
    client.cookies.set(auth.SESSION_COOKIE, session_cookie(data_dir, email))


def tokens_of(store: TokenStore, owner: str | None) -> list[ApiToken]:
    """Return an owner's tokens, given in any form, or for None the service tokens, newest first."""
    with store._connect("ro") as connection:
        return store._tokens(connection, "owner IS ?", None if owner is None else canonical_email(owner))


def service_tokens(store: TokenStore) -> list[ApiToken]:
    """Return the service tokens, whoever issued them, newest first."""
    return tokens_of(store, None)


def served_load(generation: int = 1, usable: bool = True) -> ServedLoad:
    """Return the record of a load that's served, started and ready long ago."""
    then = datetime(2026, 1, 1, tzinfo=UTC)
    return ServedLoad(generation, then, then, usable)


def with_served(state: JobState, **changes: Any) -> JobState:
    """Return the job state with fields of its served load's record changed."""
    assert state.served is not None
    return dataclasses.replace(state, served=dataclasses.replace(state.served, **changes))


def state_at_version(data_dir: Path, version: int, script: str = "") -> Path:
    """Create the persistent database as it was at a schema version, run a script on it, and return its path."""
    path = data_dir / STATE_DB
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.create_function("number_repeated", 1, number_repeated)  # for version 13
        connection.executescript(
            f"BEGIN;\n{';'.join(MIGRATIONS[:version])}\nPRAGMA user_version = {version};\n{script}\nCOMMIT;"
        )
    return path


class StaticServer:
    """A local HTTP server with fixed responses, recording the paths requested.

    Args:
        tls: What to encrypt connections with, for an HTTPS server; None for plain HTTP.

    Attributes:
        url: Its base URL.
        pages: Each path's status, headers and body.
        requested: The paths requested, in order.
    """

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        """Start serving on a free port."""
        self.pages: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.requested: list[str] = []
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.requested.append(self.path)
                status, headers, body = site.pages.get(self.path, (404, {}, b"not found"))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            self._server.socket = tls.wrap_socket(self._server.socket, server_side=True)
        self.url = f"{'http' if tls is None else 'https'}://127.0.0.1:{self._server.server_port}"
        # A short poll interval: `shutdown()` waits up to one, 0.5 s by default, in each test's teardown.
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def page(self, path: str, body: str | bytes, content_type: str = "text/turtle", status: int = 200) -> str:
        """Serve a page, returning its URL."""
        self.pages[path] = (status, {"Content-Type": content_type}, body.encode() if isinstance(body, str) else body)
        return self.url + path

    def close(self) -> None:
        """Stop serving."""
        self._server.shutdown()
        self._server.server_close()


SHUTDOWN_POLL_S = 0.005
"""How often `_QuickServer`'s shutdown checks whether its connections and tasks have finished."""


class _QuickServer(uvicorn.Server):
    """A Uvicorn server that stops as soon as it's told to, not up to 0.2 s later.

    Uvicorn's own checks `should_exit` every 0.1 s, then sleeps 0.1 s more on shutdown; at a server per browser test,
    that's a large share of their time. This one waits on an event (`stop`) instead, and polls more often for its
    connections and tasks to finish. It keeps no clock for the `Date` header, which stays at the start time.
    """

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.stop = asyncio.Event()

    async def main_loop(self) -> None:
        """Wait until told to stop, after one tick to set the default headers."""
        if not await self.on_tick(0):
            await self.stop.wait()

    async def shutdown(self, sockets: list[Any] | None = None) -> None:
        """Shut down as Uvicorn does, but without its fixed 0.1 s sleep (uvicorn.Server.shutdown)."""
        for server in self.servers:
            server.close()
        for connection in list(self.server_state.connections):
            connection.shutdown()
        try:
            async with asyncio.timeout(self.config.timeout_graceful_shutdown):
                while self.server_state.connections or self.server_state.tasks:
                    await asyncio.sleep(SHUTDOWN_POLL_S)
        except TimeoutError:
            for task in self.server_state.tasks:
                task.cancel(msg="Task cancelled, timeout graceful shutdown exceeded")
        await self.lifespan.shutdown()


class ReadOnly:
    """ASGI middleware that answers HTTP requests with 405 (Method Not Allowed), but for GET and HEAD."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an app."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Refuse the request, or pass it on to the app."""
        if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD"):
            refusal = PlainTextResponse("This server is shared, so read-only.", 405, {"Allow": "GET, HEAD"})
            await refusal(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class LiveServer:
    """A live server's address and data directory: all that a test gets of a shared one (`shared_server`).

    A test's own server is an `OwnServer`.

    Attributes:
        url: Its base URL, with no trailing slash.
        data_dir: The app's `DATA_DIR`.
    """

    def __init__(self, url: str, data_dir: Path) -> None:
        """Describe a server that's running."""
        self.url = url
        self.data_dir = data_dir


class OwnServer(LiveServer):
    """An app served by Uvicorn on a free local port, in a thread with its own event loop, for browser tests.

    A browser can't reach the in-process `TestClient`. The server runs in this process, so tests can still reach into
    the app, running its coroutines with `call`. `BROWL_TEST_LATENCY` delays its responses, and `BROWL_TEST_NAV_DELAY`
    those to navigations (`tests/stress.py`).

    Attributes:
        app: The app, with its settings in `app.state.settings`, as `make_app`'s has.
    """

    def __init__(self, app: FastAPI) -> None:
        """Start serving the app, and return once it's ready."""
        self.app = app
        data_dir = app.state.settings.data_dir  # before starting, so an app without settings leaves no server running
        served = stress.delayed(app, stress.LATENCY, stress.NAV_DELAY)
        config = uvicorn.Config(served, host="127.0.0.1", port=0, log_level="warning", timeout_graceful_shutdown=1)
        self._server = _QuickServer(config)
        self._loop = asyncio.new_event_loop()
        # A daemon, so a server that won't stop can't keep pytest from exiting.
        self._thread = threading.Thread(target=self._loop.run_until_complete, args=(self._server.serve(),), daemon=True)
        self._thread.start()
        deadline = time.monotonic() + WAIT_S
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                self.close()
                raise RuntimeError("the live server didn't start")
            time.sleep(0.01)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        super().__init__(f"http://127.0.0.1:{port}", data_dir)

    def call[T](self, coroutine: Coroutine[Any, Any, T]) -> T:
        """Run a coroutine on the server's event loop, as the app's own code runs, and return its result.

        It takes a coroutine, not a function and its arguments as `TestClient.call` does.
        """
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(WAIT_S)

    def wait_idle(self) -> None:
        """Wait until the server has no requests running, failing after `WAIT_S`."""
        until_sync(lambda: not self._server.server_state.tasks, f"the requests to {self.url} to finish")

    def close(self) -> None:
        """Stop serving, running the app's shutdown."""
        self._server.should_exit = True  # in case it's still starting
        self._loop.call_soon_threadsafe(self._server.stop.set)
        self._thread.join(WAIT_S)
        if self._thread.is_alive():
            raise RuntimeError("the live server didn't stop")
        self._loop.close()


def run_apart[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on a new event loop in a thread of its own, and return its result.

    Use it in place of `asyncio.run` in a module with browser tests. While the module-scoped `playwright` fixture lasts
    (`tests/conftest.py`), Playwright's sync API marks the main thread's event loop as running, so `asyncio.run` fails
    there, as do async tests.
    """
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coroutine).result()


def turtle(iri: str, *imports: str, extra: str = "") -> str:
    """Return a Turtle ontology with the IRI and imports."""
    lines = [f"<{iri}> a <http://www.w3.org/2002/07/owl#Ontology> ."]
    lines += [f"<{iri}> <{OWL_IMPORTS}> <{imported}> ." for imported in imports]
    return "\n".join([*lines, extra, ""])


@asynccontextmanager
async def serve_runs(directory: Path, runner: Runner | None = None) -> AsyncIterator[Path]:
    """Serve the sandbox's runs in this process, on this event loop, on a socket in the directory, which it yields.

    It stops as the runner's `serve` does. Give a runner to reach into it.
    """
    socket = directory / "socket"
    runner = runner or Runner()
    server = await asyncio.start_unix_server(runner.handle, socket)
    try:
        yield socket
    finally:
        server.close()
        runner.kill_all()
        await runner.wait_for_starts()


WAIT_S = 10.0
"""How long `until`, `until_sync` and `wait_for` wait."""

GONE_S = 5.0
"""How long `left_in_group` waits for a process group to empty."""

RACE_DELAY_S = stress.scaled(0.2)
"""How long `CancelInMove`'s move waits for its output's removal, which a cleanup that waits for the move never does."""


def endless(entered: asyncio.Event | threading.Event | None = None) -> Callable[..., Coroutine[Any, Any, None]]:
    """Return a stand-in, for a stage or other work, that sets the event, if given, once it's called, and never ends."""

    async def work(*args: object, **kwargs: object) -> None:
        if entered is not None:
            entered.set()
        await asyncio.Event().wait()

    return work


class EndlessStatement:
    """A context manager with an SQL statement that never ends, for checking that a build interrupts it.

    If nothing does, `WAIT_S` after it starts it's stopped, and the block's exit fails.

    Attributes:
        sql: The statement, a `SELECT`.
        running: Set once it runs on a watched connection.
    """

    sql = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n"

    def __init__(self) -> None:
        """Start nothing yet."""
        self.running = threading.Event()
        self._gave_up = False
        self._timer: threading.Timer | None = None

    def __enter__(self) -> Self:
        """Return the statement."""
        return self

    def __exit__(self, *error: object) -> None:
        """Check that it was interrupted, if it ran."""
        if self._timer is not None:
            self._timer.cancel()
        assert not self._gave_up, "nothing interrupted the statement"

    def watch(self, connection: sqlite3.Connection) -> None:
        """Notice when the statement, or one that contains it, starts on a connection."""

        def give_up() -> None:
            self._gave_up = True
            connection.interrupt()

        def started(sql: str) -> None:
            if self.sql in sql and self._timer is None:
                self._timer = threading.Timer(WAIT_S, give_up)
                self._timer.start()
                self.running.set()

        connection.set_trace_callback(started)

    def run(self, connection: sqlite3.Connection) -> None:
        """Run the statement; it leaves the build's progress handler, which may stop it."""
        self.watch(connection)
        connection.execute(self.sql).fetchone()


def cancel_from_thread(loop: asyncio.AbstractEventLoop, task: asyncio.Task[Any]) -> None:
    """Cancel a task from another thread, such as a patched function's it awaits; return once the cancel is requested.

    From Python 3.13.12 and 3.14.3, a thread already done when `asyncio.to_thread` chains its future doesn't make the
    await yield, so without this wait the task's next step could run before the cancel lands (#312).
    """
    requested = threading.Event()

    def cancel() -> None:
        task.cancel()
        requested.set()

    loop.call_soon_threadsafe(cancel)
    assert requested.wait(WAIT_S)


@dataclasses.dataclass
class CancelInMove:
    """Patches that cancel a task from inside a stage's move of `target` (`browl.outbox.move_output`), before it (#314).

    The move then waits for `target`'s removal, up to `RACE_DELAY_S`, and the removal for the move, so a cleanup that
    didn't wait for the move would remove `target` first, and it be moved in after. Set `task` before the move runs.
    """

    target: Path
    task: asyncio.Task[Any] | None = None

    def patch(self, monkeypatch: pytest.MonkeyPatch, module: object) -> None:
        """Patch `module`'s `move_output`, and `browl.outbox.remove_entry`, which the cleanup removes outputs with."""
        move_output, remove_entry = outbox.move_output, outbox.remove_entry
        loop = asyncio.get_running_loop()
        removed, moved = threading.Event(), threading.Event()

        def cancelled_move(source: Path, target: Path) -> None:
            try:
                if target == self.target:
                    assert self.task is not None
                    cancel_from_thread(loop, self.task)
                    removed.wait(RACE_DELAY_S)
                move_output(source, target)
            finally:
                if target == self.target:
                    moved.set()

        def racing_remove(path: Path) -> None:
            remove_entry(path)
            if path == self.target:
                removed.set()
                moved.wait(WAIT_S)

        monkeypatch.setattr(module, "move_output", cancelled_move)
        monkeypatch.setattr(outbox, "remove_entry", racing_remove)


AXIOMS_ONTOLOGY = Path(__file__).parent / "data" / "axioms.ofn"
"""A small ontology with every kind of OWL 2 axiom, in functional syntax."""


_POLL_S = 0.005
"""How often `until` and `until_sync` check their condition."""


async def until(condition: Callable[[], object], what: str) -> None:
    """Wait for a condition to hold, checking it while the event loop runs other tasks, failing after `WAIT_S`.

    Raises:
        AssertionError: It took longer than `WAIT_S`, naming `what` was waited for.
    """
    deadline = time.monotonic() + WAIT_S
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(_POLL_S)


def until_sync(condition: Callable[[], object], what: str) -> None:
    """Wait for a condition, e.g. one another thread sets, failing after `WAIT_S`.

    Raises:
        AssertionError: It took longer than `WAIT_S`, naming `what` was waited for.
    """
    deadline = time.monotonic() + WAIT_S
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(_POLL_S)


async def wait_for[T](path: Path, run: asyncio.Future[T] | None = None) -> int:
    """Wait for a file to hold a number, such as a pid a run writes, and return it.

    Raises:
        AssertionError: It took longer than `WAIT_S`, or the run ended first (or its exception, if it failed).
    """

    def written() -> bool:
        if path.exists() and path.read_text().strip():
            return True
        if run is not None and run.done():
            raise AssertionError(f"the run ended first: {run.result()!r}")  # or raises how it failed
        return False

    await until(written, f"a number in {path}")
    return int(path.read_text())


async def left_in_group(pgid: int) -> list[str]:
    """Wait up to `GONE_S` for a process group to empty, and return the `ps` lines of the processes still running in it.

    Waiting allows for a killed process that is still exiting (`ps` shows it as `[name]`): `stop_group` waits for the
    group's leader, not for the processes it started. Zombies are ignored: a zombie has exited, but stays in its group
    until its parent reaps it, here a child of the killed shell, reparented to a process that may never reap it (as on
    GitHub's runners).
    """
    deadline = time.monotonic() + GONE_S
    while (lines := _running_in_group(pgid)) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    return lines


def _running_in_group(pgid: int) -> list[str]:
    ps = subprocess.run(["ps", "-A", "-o", "pgid=,stat=,pid=,command="], check=True, capture_output=True, text=True)
    return [line for line in ps.stdout.splitlines() if int(line.split()[0]) == pgid and line.split()[1][0] != "Z"]


@contextlib.contextmanager
def group_killed(pid_file: Path) -> Iterator[None]:
    """Kill the process group whose ID the file holds, if any, on leaving, so a failed test leaves nothing running."""
    try:
        yield
    finally:
        if pid_file.exists() and (pgid := pid_file.read_text().strip()):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(int(pgid), signal.SIGKILL)


def hold_pipes(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Hold the connection of a starting process's pipes until the returned event is set.

    The process runs meanwhile, as `create_subprocess_exec` hasn't returned: a cancel then lands as in #236.
    """
    loop = asyncio.get_running_loop()
    connect, released = loop.connect_read_pipe, asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> Any:
        await released.wait()
        return await connect(*args, **kwargs)

    monkeypatch.setattr(loop, "connect_read_pipe", held)
    return released


# Stubs and helpers for the pre-caching tests: a stubbed Fuseki's answers, a job, and its derived database.

EX = "http://example.org/"
ONTOLOGY = IRI(f"{EX}onto")
VERSION = IRI(f"{EX}onto/1.0")
OWL = "http://www.w3.org/2002/07/owl#"
VERSION_IRI = f"<{OWL}versionIRI>"
VERSION_INFO = f"<{OWL}versionInfo>"
DCTERMS_TITLE = "<http://purl.org/dc/terms/title>"
DC_TITLE = "<http://purl.org/dc/elements/1.1/title>"
LABEL = "<http://www.w3.org/2000/01/rdf-schema#label>"
HEADER = f"?ontology\t?property\t?value\t?{END_VARIABLE}\n"
END = "\t\t\ttrue\n"


ONTOLOGY_RESULT = (
    f"{HEADER}<{ONTOLOGY}>\t{VERSION_IRI}\t<{VERSION}>\t\n"
    f'<{ONTOLOGY}>\t{DCTERMS_TITLE}\t"Onto"@en\t\n<{ONTOLOGY}>\t{VERSION_INFO}\t"1.0"\t\n{END}'
)
LOADED_AT = datetime(2026, 11, 17, tzinfo=UTC)
ENTITY_HEADER = f"?entity\t?type\t?{END_VARIABLE}\n"
ENTITY_END = "\t\ttrue\n"
ENTITY_RESULT = f"{ENTITY_HEADER}<{EX}onto#A>\t<{OWL}Class>\t\n{ENTITY_END}"


def entity_result(*entities: tuple[str, str]) -> str:
    """Return the entity list's result for these (IRI, OWL class name) pairs."""
    return ENTITY_HEADER + "".join(f"<{iri}>\t<{OWL}{kind}>\t\n" for iri, kind in entities) + ENTITY_END


def entities_results(
    entity_list: str,
    *,
    kinds: Iterable[tuple[str, str]] = (),
    sub_properties: Iterable[tuple[str, str]] = (),
    predicates: Iterable[str] = (),
    structural: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Return the entities hook's query results after the header's, in the order it sends the queries, as TSV.

    They're the entity list's, then the used annotation properties' (`browl.precache.entities.used_annotation_
    properties`): each property's kinds, as (IRI, kind IRI); the sub-property pairs; the predicates; and, if given, the
    candidates with structural evidence, which the hook asks about only if it has candidates. With only the entity list
    given, no annotation property is used.
    """
    results = (
        entity_list,
        f"?property\t?kind\t?{END_VARIABLE}\n"
        + "".join(f"<{iri}>\t<{kind}>\t\n" for iri, kind in kinds)
        + "\t\ttrue\n",
        f"?sub\t?super\t?{END_VARIABLE}\n"
        + "".join(f"<{sub}>\t<{sup}>\t\n" for sub, sup in sub_properties)
        + "\t\ttrue\n",
        f"?property\t?{END_VARIABLE}\n" + "".join(f"<{iri}>\t\n" for iri in predicates) + "\ttrue\n",
    )
    if structural is None:
        return results
    return (*results, f"?property\t?{END_VARIABLE}\n" + "".join(f"<{iri}>\t\n" for iri in structural) + "\ttrue\n")


ENTITIES_QUERIES = 4
"""How many queries the entities hook sends after the header's, when no property's kind needs structural evidence."""


def entities_graphs(imports: bool) -> list[tuple[str, ...]]:
    """Return the default graphs of the entities hook's queries (`ENTITIES_QUERIES`), with loaded imports or without.

    The predicates are read from each graph apart, with no default graph named (`browl.precache.entities.GRAPHS_
    PREDICATES`); the rest from the ontology and its imports.
    """
    union: tuple[str, ...] = UNION_GRAPHS if imports else ()
    return [union, union, union, ()]


NAME_HEADER = f"?entity\t?name\t?property\t?value\t?{END_VARIABLE}\n"
NAME_END = "\t\t\t\ttrue\n"
NAME_RESULT = f'{NAME_HEADER}<{EX}onto#A>\t{LABEL}\t{LABEL}\t"A"@en\t\n{NAME_END}'

VALUES_HEADER = f"?entity\t?property\t?value\t?{END_VARIABLE}\n"
VALUES_END = "\t\t\ttrue\n"
VALUES_RESULT = f'{VALUES_HEADER}<{EX}onto#A>\t{LABEL}\t"A"@en\t\n{VALUES_END}'
NAMING_RESULT = f"?property\t?{END_VARIABLE}\n\ttrue\n"
"""The annotation values hook's first query (`NAMING_PROPERTIES`): no name property has sub-properties."""

SUB_HEADER = f"?sub\t?property\t?{END_VARIABLE}\n"
SUB_END = "\t\ttrue\n"
SUB_RESULT = SUB_HEADER + SUB_END


EDGE_HEADER = f"?child\t?relation\t?parent\t?{END_VARIABLE}\n"
EDGE_END = "\t\t\ttrue\n"
EDGE_RESULT = EDGE_HEADER + EDGE_END

OWNER_MAP_HEADER = f"?node\t?predicate\t?object\t?blank\t?parent\t?{END_VARIABLE}\n"
OWNER_MAP_END = "\t\t\t\t\ttrue\n"
OWNER_MAP_RESULT = (
    OWNER_MAP_HEADER
    # x SubClassOf p some A; an axiom annotated with A; A in an n-ary DisjointClasses, which is its own.
    + f'"r"\t<{RDFS}subClassOf>\t\t\t<{EX}x>\t\n"r"\t<{OWL}someValuesFrom>\t<{EX}onto#A>\t\t\t\n'
    + f'"r"\t<{OWL}onProperty>\t<{EX}p>\t\t\t\n'
    + f'"a"\t<{RDF}type>\t<{OWL}Axiom>\t\t\t\n"a"\t<{OWL}annotatedSource>\t<{EX}x>\t\t\t\n'
    + f'"a"\t{LABEL}\t<{EX}onto#A>\t\t\t\n"a"\t{LABEL}\t"note"\t\t\t\n'
    + f'"d"\t<{RDF}type>\t<{OWL}AllDisjointClasses>\t\t\t\n"d"\t<{OWL}members>\t\t"l"\t\t\n'
    + f'"l"\t<{RDF}first>\t<{EX}onto#A>\t\t\t\n"l"\t<{RDF}rest>\t<{RDF}nil>\t\t\t\n'
    + OWNER_MAP_END
)


MEMBER_RESULT = f"?individual\t?class\t?{END_VARIABLE}\n\t\ttrue\n"
"""The members hook's types query (`member-types.rq`): no individuals."""


SCAN_RESULT = (
    f"?subject\t?predicate\t?object\t?{END_VARIABLE}\n<{EX}x>\t<{RDFS}subClassOf>\t<{EX}onto#A>\t\n"
    f"<{EX}x>\t{LABEL}\t\t\n_:b\t<{EX}p>\t<{EX}onto#A>\t\n\t\t\ttrue\n"
)
"""The usage table's scan (`usage-scan.rq`): x SubClassOf A, x's label, and a blank subject's triple naming A."""


QUERY_COMMENT = re.compile(rf"# ({_QUERY_NAME.pattern})(?: <[^<>\s]+>)?\n")
"""The comment a query is sent with: its name, and its entity's IRI if it's about one (`NamedQuery.sent`)."""


CANNED_ANSWERS = {
    frozenset({"subject", "predicate", "object", END_VARIABLE}): SCAN_RESULT,
    frozenset({"triples"}): "?triples\n3\n",
    frozenset({"entity", "type", END_VARIABLE}): ENTITY_RESULT,
    frozenset({"node", "predicate", "object", "blank", "parent", END_VARIABLE}): OWNER_MAP_RESULT,
    frozenset({"entity", "name", "property", "value", END_VARIABLE}): NAME_RESULT,
    frozenset({"entity", "property", "value", END_VARIABLE}): VALUES_RESULT,
    frozenset({"sub", "property", END_VARIABLE}): SUB_RESULT,
    frozenset({"child", "relation", "parent", END_VARIABLE}): EDGE_RESULT,
    frozenset({"individual", "class", END_VARIABLE}): MEMBER_RESULT,
    frozenset({"ontology", "property", "value", END_VARIABLE}): ONTOLOGY_RESULT,
}
"""`answer`'s canned results, by the variables of the query they answer (a bulk query's with `END_VARIABLE`)."""


def answer(query: str) -> str:
    """Return a stubbed Fuseki's answer to a query: the canned result for its variables, as rdflib reads them.

    A query with none (`CANNED_ANSWERS`), such as the axiom counts', gets its result on no data (`empty_answer`).
    """
    variables = frozenset(str(variable) for variable in _prepared(query).algebra.PV or ())
    return CANNED_ANSWERS.get(variables) or empty_answer(query)[1]


def query_name(query: str) -> str:
    """Return the name a query, as sent, starts with (`NamedQuery.sent`), checking that it has one."""
    comment = QUERY_COMMENT.match(query)
    assert comment, f"a query without its name was sent: {query[:200]!r}"
    return comment[1]


def named(text: str, prologue: str = "") -> NamedQuery:
    """Return a test's query, named `test`, as `FusekiClient` sends only queries with names."""
    return NamedQuery("test", text, prologue)


def fills(template: NamedQuery, placeholder: str, query: str) -> bool:
    """Return whether a query, as sent, is a template with a placeholder filled, as `NamedQuery.filled` fills it.

    It compares the query with the template's text around the placeholder.
    """
    before, after = template.sent.split(placeholder)
    return query.startswith(before) and query.endswith(after)


def sent_query(request: httpx2.Request) -> tuple[str, tuple[str, ...]]:
    """Return the query a request to Fuseki sends, and its default graphs, from a form or a raw body (`SPARQL_QUERY`).

    A raw body's default graphs are in the URL (`browl.fuseki.FusekiClient._response`). The query must start with its
    name (`NamedQuery.sent`), so each test whose stubbed Fuseki reads its queries checks that they do.
    """
    if request.headers.get("Content-Type") == SPARQL_QUERY:
        query, graphs = request.content.decode(), request.url.params.get_list("default-graph-uri")
    else:
        form = urllib.parse.parse_qs(request.content.decode())
        query, graphs = form["query"][0], form.get("default-graph-uri", [])
    query_name(query)
    return query, tuple(graphs)


def fuseki(
    *bodies: str, queries: list[str] | None = None, graphs: list[tuple[str, ...]] | None = None
) -> httpx2.AsyncClient:
    """Return an HTTP client whose stubbed Fuseki answers the queries with these TSV bodies in turn, recording them.

    Without bodies, each query gets its `answer`; the last body answers the rest of the queries. `queries` records each
    query's text; `graphs`, the default graphs each was sent with (`default-graph-uri`). A query that names its dataset
    in its text fails (`_check_no_dataset`).
    """
    answers = list(bodies)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/$/ping":
            return httpx2.Response(200)
        query, sent_graphs = sent_query(request)
        _check_no_dataset(query)
        if queries is not None:
            queries.append(query)
        if graphs is not None:
            graphs.append(sent_graphs)
        if not answers:
            body = answer(query)
        else:
            body = answers.pop(0) if len(answers) > 1 else answers[0]
        return httpx2.Response(200, headers={"Content-Type": TSV}, content=body)

    return httpx2.AsyncClient(base_url="http://fuseki:3030", transport=httpx2.MockTransport(handler))


RDFLIB_FORMATS = {
    RdfFormat.TURTLE: "turtle",
    RdfFormat.RDF_XML: "xml",
    RdfFormat.N_TRIPLES: "nt",
    RdfFormat.JSON_LD: "json-ld",
}
"""rdflib's name for each RDF format browl serves."""


def parsed_rdf(body: bytes | str, format_: RdfFormat) -> Graph:
    """Return RDF in a format, parsed with rdflib."""
    with warnings.catch_warnings():  # rdflib 7.6.0's JSON-LD parser makes a ConjunctiveGraph itself
        warnings.filterwarnings("ignore", "ConjunctiveGraph is deprecated", DeprecationWarning)
        return Graph().parse(data=body, format=RDFLIB_FORMATS[format_])


class StandInError(Exception):
    """`empty_fuseki` got a request it can't answer as Fuseki would."""


def empty_fuseki(request: httpx2.Request) -> httpx2.Response:
    """Answer as a healthy Fuseki with no data: `make_app`'s stand-in when a test gives no Fuseki of its own.

    A query gets its result on no data (`empty_answer`); the ping succeeds; the admin protocol has no datasets, and
    adding or removing one succeeds.

    Raises:
        StandInError: It can't answer the request: another path, or a query rdflib can't run. The error is also recorded
            (`STAND_IN_FAILURES`), so the test fails even if the app takes it in its stride.
    """
    path = request.url.path
    if request.method == "POST" and path.endswith("/sparql"):
        content_type, body = empty_answer(sent_query(request)[0], request.headers.get("Accept", NTRIPLES))
        return httpx2.Response(200, headers={"Content-Type": content_type}, text=body)
    if path == "/$/ping":
        return httpx2.Response(200)
    if path == "/$/datasets" and request.method == "GET":
        return httpx2.Response(200, json={"datasets": []})
    if path.startswith("/$/datasets") and request.method in ("POST", "DELETE"):
        return httpx2.Response(200)
    raise _stand_in_error(f"empty_fuseki has no answer to {request.method} {path}")


def empty_answer(query: str, accept: str = NTRIPLES) -> tuple[str, str]:
    """Return a query's content type and result on a dataset with no data, as Fuseki sends them, run on rdflib.

    A SELECT query's result is TSV, its terms in N-Triples form; a CONSTRUCT or DESCRIBE query's is in the RDF media
    type `accept` names (`RDFLIB_FORMATS`), as a CONSTRUCT of an entity's RDF asks (`browl.entity_rdf`). The default
    graphs sent with it don't matter, as there's no data.

    Raises:
        StandInError: rdflib can't parse or run the query, or it's of another kind. The error is also recorded, as
            `empty_fuseki`'s are.
    """
    _check_no_dataset(query)
    try:
        result = _EMPTY_DATASET.query(_prepared(query))
        if result.type == "SELECT":
            lines = ["\t".join(f"?{variable}" for variable in result.vars or ())]
            for row in result:
                assert isinstance(row, ResultRow)  # a SELECT query's rows
                lines.append("\t".join("" if term is None else term.n3() for term in row))
            return TSV, "".join(f"{line}\n" for line in lines)
        if result.type in ("CONSTRUCT", "DESCRIBE"):
            format_ = next(each for each, spec in FORMAT_SPECS.items() if spec.media_type == accept)
            serialized = result.serialize(format=RDFLIB_FORMATS[format_])
            assert serialized is not None  # without a destination, rdflib returns the bytes
            return accept, serialized.decode()
    except Exception as error:
        raise _stand_in_error(f"rdflib couldn't run a query ({error!r}): {query}") from error
    raise _stand_in_error(f"empty_answer doesn't answer {result.type} queries: {query}")


def count_of(result: SelectResult) -> int:
    """Return a count query's count: its one row's one cell, a number."""
    ((count,),) = result.rows
    assert isinstance(count, Literal)
    return int(count.value)


def dataset_clause(query: str) -> list[CompValue]:
    """Return a query's dataset clause, its `FROM` and `FROM NAMED`, as rdflib parses it; empty if it has none."""
    return list(_prepared(query).algebra["datasetClause"] or [])


def algebra_nodes(query: str, name: str) -> list[CompValue]:
    """Return the nodes of a query's algebra, as rdflib builds it, that have a name, such as `values` or `Slice`."""
    found: list[CompValue] = []

    def visit(node: object) -> None:
        if isinstance(node, CompValue) and node.name == name:
            found.append(node)

    traverse(_prepared(query).algebra, visitPre=visit)
    return found


def limit_of(query: str) -> int | None:
    """Return a query's `LIMIT`, from the `Slice` at its algebra's top; None if it has none."""
    top = _prepared(query).algebra.p
    return top.length if top.name == "Slice" else None


def values_of(query: str, variable: str) -> list[Identifier]:
    """Return the values a query's `VALUES` blocks give a variable, in order, from its algebra."""
    key = Variable(variable)
    return [row[key] for node in algebra_nodes(query, "values") for row in node.res if key in row]


@functools.cache
def _prepared(query: str) -> Query:
    """Return a query as rdflib parses it, once per text, as tests send the same queries often."""
    return prepareQuery(query)


def _check_no_dataset(query: str) -> None:
    """Check that a query sent to a stand-in Fuseki doesn't name its dataset in its text.

    browl sends a query's dataset as protocol parameters (`browl.fuseki.FusekiClient.select`).

    Raises:
        StandInError: The query names its dataset, or rdflib can't prepare it. The error is also recorded, as
            `empty_fuseki`'s are.
    """
    try:
        clause = dataset_clause(query)
    except Exception as error:
        raise _stand_in_error(f"rdflib couldn't run a query, as it couldn't prepare it ({error!r}): {query}") from error
    if clause:
        raise _stand_in_error(f"a query names its dataset in its text, {clause}: {query}")


def _stand_in_error(message: str) -> StandInError:
    """Return an error for the stand-in Fuseki to raise, and record it (`STAND_IN_FAILURES`)."""
    STAND_IN_FAILURES.append(message)
    return StandInError(message)


def job(settings: Settings, generation: int, imports: list[ImportResult] | None = None) -> JobContext:
    """Return a job's context as the loading stage leaves it, with an empty upload."""
    upload = settings.data_dir / "uploads" / str(generation) / "ontology.ttl"
    upload.parent.mkdir(parents=True, exist_ok=True)
    upload.touch()
    return JobContext(generation, settings, Reasoner.ELK, upload=upload, imports=imports or [], started_at=LOADED_AT)


def connect(settings: Settings, generation: int, hooks: Sequence[Hook] = HOOKS) -> sqlite3.Connection:
    """Open a generation's derived database, built with these settings and hooks (`derived.connect`)."""
    return derived.connect(settings.data_dir, generation, build_keys(settings, hooks))


def iso(text: str) -> str:
    """Return text as titles isolate it, between U+2068 and U+2069."""
    return f"\u2068{text}\u2069"


def set_names(connection: sqlite3.Connection, names: Mapping[str, tuple[str | None, str | None]]) -> None:
    """Set IRIs' display names and CURIEs in a derived database's `entity` and `datatype` tables."""
    for iri, (display_name, curie) in names.items():
        for table in ("entity", "datatype"):
            row = (display_name, curie, iri)
            connection.execute(f"UPDATE {table} SET display_name = ?, curie = ? WHERE iri = ?", row)


def derived_stage(
    entities: Sequence[tuple[str, EntityType]] = (),
    ontology_iri: str | None = None,
    title: str | None = None,
    names: Mapping[str, tuple[str | None, str | None]] | None = None,
    equivalence_groups: Sequence[Sequence[str]] = (),
    edges: Sequence[tuple[str, str, str]] | None = None,
    annotation_values: Sequence[tuple[str, str, str, str | None]] | None = None,
    sub_properties: Sequence[tuple[str, str]] = (),
    types: Sequence[tuple[str, str]] = (),
    undeclared: Collection[str] = (),
    curies: bool = False,
    deprecated: Collection[str] = (),
    datatypes: Sequence[str] = (),
) -> StageFunction:
    """Return a load job stage that builds the job's derived database with these entities, and the ontology if given.

    Their URLs come from the job's settings (`URLMapper`), and the rows and `hash_prefix` are written as the entities
    hook writes them (`browl.precache.entities`). `names` gives IRIs' display names and CURIEs; `equivalence_groups`
    classes' equivalence groups (the `equiv_group` table), each with its representative first. `edges`, if given,
    are the edges query's rows, (child, relation IRI, parent), from which the hierarchies hook fills `equiv_group`,
    `edge`, `counts` and `root`. `annotation_values`, if given, even if empty, gives annotation values, (IRI, property
    IRI, value, language), and `sub_properties` the sub-property query's rows, (sub-property, property), from which the
    annotation values hook fills its tables (`browl.precache.values`) and the search hook its index (`browl.search`).
    `types` gives the members hook's types query's rows, (individual IRI, class IRI), from which it fills `member`
    (`browl.precache.members`), always with every named individual under the stand-in. `undeclared` gives the IRIs of
    annotation properties used but not declared (`entity.undeclared`), and `deprecated` the deprecated IRIs
    (`entity.deprecated`, `browl.precache.deprecated`), and `datatypes` the declared datatypes (`datatype`). The entity
    lists and what finds mentions are always filled, as their hooks fill them (`browl.precache.lists`,
    `browl.precache.mentions`). With `curies`, the job's prefixes are
    stored, and the CURIEs `names` doesn't give are set from them, as the names hook does (`browl.precache.names`), and
    their local parts indexed, as the search hook does (`browl.search.fill_local_parts`).
    """

    def build(context: JobContext) -> None:
        settings = context.settings
        mapper = URLMapper(settings.base_url, settings.reserved_prefix)
        ontology = IRI(ontology_iri) if ontology_iri else None
        meta = derived.Meta(context.generation, context.reasoner, LOADED_AT, ontology_iri=ontology, title=title)
        rows = [*([(ontology_iri, EntityType.ONTOLOGY)] if ontology_iri else []), *entities]
        with derived.build(settings.data_dir, meta, build_keys(settings, HOOKS)) as connection:
            insert_entities(rows, mapper, Reserved(), connection, set(undeclared))
            insert_datatypes(datatypes, connection)
            mark_deprecated(deprecated, connection)
            fill_hash_prefix(connection)
            fill_type_count(connection)
            set_names(connection, names or {})
            if curies:
                prefixes = curie_prefixes(context.prefixes, settings.extra_prefixes)
                precache_names.store_prefixes(prefixes, connection)
                precache_names.set_curies(prefixes, connection)
                search.fill_local_parts(connection)
            members.create_staging(connection)
            connection.executemany("INSERT INTO member_staging VALUES (?, ?)", types)
            members.fill_staged(connection)
            lists.fill_lists(connection)
            for group in equivalence_groups:
                connection.executemany(
                    "INSERT INTO equiv_group (entity, representative) SELECT e.id, r.id FROM entity AS e, entity AS r"
                    " WHERE e.iri = ? AND r.iri = ? AND e.type = 'class' AND r.type = 'class'",
                    [(member, group[0]) for member in group],
                )
            if edges is not None:
                hierarchies.create_staging(connection)
                connection.executemany(
                    "INSERT INTO edge_staging VALUES (?, ?, ?)",
                    [(child, hierarchies.RELATION_CODES[relation], parent) for child, relation, parent in edges],
                )
                hierarchies.fill_staged(connection)
            if annotation_values is not None:
                words: defaultdict[str, Counter[int]] = defaultdict(Counter)
                for _, prop, value, _ in annotation_values:
                    words[prop][len(value.split())] += 1
                values.create_staging(connection)
                connection.executemany("INSERT INTO value_staging VALUES (?, ?, ?, ?)", annotation_values)
                connection.executemany("INSERT INTO sub_staging VALUES (?, ?)", sub_properties)
                prefixes = curie_prefixes(context.prefixes, settings.extra_prefixes)
                values.fill_staged(name_property_iris(settings), words, prefixes, connection)
                search.fill_index(connection, settings.language_ranking)
            mentions.fill_mentions(mentions.id_property_iris(settings), connection)

    async def stage(context: JobContext) -> None:
        await asyncio.to_thread(build, context)

    return stage


def write_usage_counts(app: FastAPI, counts: Mapping[str, tuple[int, int]]) -> None:
    """Write the usage table of an app's ready generation, with these counts alone, which its next `start` finds built.

    `counts` gives IRIs' usages, and how many of those are property axioms, each under its first `entity.id`, as the
    build has them.
    """
    generation, tables = app.state.jobs.state.ready_generation, app.state.usage_tables
    with build_file(tables.data_dir, generation, tables.key) as connection:
        connection.executemany(
            "INSERT INTO usage_count (entity, listed, count, property_axioms, subjects)"
            f" SELECT min(id), ?1, ?1, ?2, ?1 FROM {DERIVED}.entity WHERE iri = ?3 HAVING min(id) NOTNULL",
            [(count, axioms, iri) for iri, (count, axioms) in counts.items()],
        )


SERIAL_BLOCK = 10_000
_serials = itertools.count()


def serial() -> int:
    """Return a number that no other call returns in this test run, in this xdist worker or another.

    xdist worker `gw<i>` (without xdist, worker 0) counts up from i times `SERIAL_BLOCK`, in a block of its own, and
    raises when the block runs out, so the numbers are unique across workers even where they share one Fuseki
    (`BROWL_TEST_FUSEKI_URL`); sharing one isn't otherwise safe (#205).
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
    count = next(_serials)
    if count >= SERIAL_BLOCK:
        raise RuntimeError(f"xdist worker {worker} has used all {SERIAL_BLOCK:,} of its serial numbers")
    return int(worker.removeprefix("gw")) * SERIAL_BLOCK + count


def fresh_generation() -> int:
    """Return a generation that no other test uses in this run: 900,000 and up, clear of the app's own (#205)."""
    return 900_000 + serial()


def new_test_dataset(client: httpx2.Client, tries: int = 5) -> str:
    """Create an empty in-memory Fuseki dataset named `test-<serial>`, and return the name.

    On Fuseki's 409 Conflict, as from a dataset a crashed run left in a reused Fuseki, it takes the next name.
    """
    for _ in range(tries):
        name = f"test-{serial()}"
        response = client.post("/$/datasets", data={"dbName": name, "dbType": "mem"})
        if response.status_code != httpx2.codes.CONFLICT:
            response.raise_for_status()
            return name
    raise AssertionError(f"no free test dataset name in {tries} tries")


@contextlib.contextmanager
def fuseki_dataset(fuseki_url: str, graphs: dict[str | None, bytes]) -> Iterator[str]:
    """Yield the name of an in-memory Fuseki dataset holding N-Triples by graph (None: the default), then remove it."""
    with httpx2.Client(base_url=fuseki_url, timeout=30) as client:
        name = new_test_dataset(client)
        try:
            headers = {"Content-Type": "application/n-triples"}
            for graph, triples in graphs.items():
                params = {"default": ""} if graph is None else {"graph": graph}
                client.post(f"/{name}/data", params=params, content=triples, headers=headers).raise_for_status()
            yield name
        finally:
            client.delete(f"/$/datasets/{name}")


async def no_axioms(*args: object) -> ReadAxioms:
    """Stand in for `browl.overview._read_axioms`, finding no axioms without a query."""
    return ReadAxioms([])


async def no_value_annotations(*args: object) -> dict[object, object]:
    """Stand in for `browl.overview.fetch_value_annotations`, finding no axiom annotations without a query."""
    return {}


def literals(property_: str, texts: Iterable[str]) -> list[tuple[IRI, AnnotationValue]]:
    """Return a property's (property, value) pairs, as `fetch_annotations` would: a plain literal for each text."""
    return [(IRI(property_), LiteralValue(lexical=text, datatype=IRI(XSD_STRING))) for text in texts]


@contextlib.contextmanager
def serving_dataset(
    fuseki_url: str, ntriples: bytes, data_dir: Path, settings: Mapping[str, object] = {}
) -> Iterator[TestClient]:
    """Yield a test client for an app serving N-Triples from Fuseki, with its derived database pre-cached.

    Its Fuseki dataset has a name of its own, whichever generations other tests' apps load.
    """
    generations: list[int] = []  # the app's, whose dataset is the test's; other stores keep theirs

    def name_of(generation: int) -> str:
        return name if generation in generations else dataset_name(generation)

    with pytest.MonkeyPatch.context() as patch, fuseki_dataset(fuseki_url, {None: ntriples}) as name:
        patch.setenv("DATA_DIR", str(data_dir))
        for module in (browl.home, browl.overview, browl.precache.stage, browl.usages, browl.usage_tables):
            patch.setattr(module, "dataset_name", name_of)
        app = make_app(settings={"FUSEKI_URL": fuseki_url} | dict(settings))

        async def stage(context: JobContext) -> None:
            generations.append(context.generation)
            async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
                await pre_cache(context, http)

        with TestClient(app) as client:
            app.state.jobs.register(JobStage.PRE_CACHING, stage)
            client.call(app.state.jobs.start)
            client.call(app.state.jobs.wait)
            yield client


def ontology_ntriples() -> bytes:
    """Return the test ontology as N-Triples, as the OWLAPI writes it: the RDF that browl's store would hold."""
    manager = jpype.JClass("org.semanticweb.owlapi.apibinding.OWLManager").createOWLOntologyManager()
    ontology = manager.loadOntologyFromOntologyDocument(jpype.JClass("java.io.File")(str(AXIOMS_ONTOLOGY)))
    out = jpype.JClass("java.io.ByteArrayOutputStream")()
    manager.saveOntology(ontology, jpype.JClass("org.semanticweb.owlapi.formats.NTriplesDocumentFormat")(), out)
    return bytes(out.toByteArray())


async def new_dataset(http: httpx2.AsyncClient, tries: int = 5) -> int:
    """Create an empty in-memory Fuseki dataset for a fresh test generation, and return the generation.

    On Fuseki's 409 Conflict, as from a dataset a crashed run left in a reused Fuseki, it takes the next generation.
    """
    for _ in range(tries):
        generation = fresh_generation()
        response = await http.post("/$/datasets", data={"dbName": dataset_name(generation), "dbType": "mem"})
        if response.status_code != httpx2.codes.CONFLICT:
            response.raise_for_status()
            return generation
    raise AssertionError(f"no free test generation in {tries} tries")


def load_onto(client: TestClient) -> None:
    """Run a load job, on the client's app, that serves an ontology at `/onto`, with a class."""
    jobs = client.app.state.jobs
    stage = derived_stage(
        [("http://example.org/x", EntityType.CLASS)], "http://example.org/onto", title="Onto", edges=[]
    )
    jobs.register(JobStage.PRE_CACHING, stage)
    client.call(jobs.start)
    client.call(jobs.wait)


@asynccontextmanager
async def loaded(
    fuseki_url: str, settings: Settings, graphs: dict[str | None, bytes], default_graphs: tuple[IRI, ...]
) -> AsyncIterator[UsageStore]:
    """Yield a store of N-Triples by graph (None: the default): an in-memory Fuseki dataset, and its derived database.

    The named graphs are imports, which the pre-caching stage sees.
    """
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        generation = await new_dataset(http)
        name = dataset_name(generation)
        try:
            for graph, triples in graphs.items():
                params = {"default": ""} if graph is None else {"graph": graph}
                headers = {"Content-Type": "application/n-triples"}
                (await http.post(f"/{name}/data", params=params, content=triples, headers=headers)).raise_for_status()
            imports = [ImportResult(graph, triples=1) for graph in graphs if graph is not None]
            await pre_cache(JobContext(generation, settings, Reasoner.NONE, imports=imports), http)
            reader = DerivedReader(settings.data_dir, build_keys(settings, HOOKS))
            try:
                yield UsageStore(FusekiClient(http), reader, generation, default_graphs)
            finally:
                reader.close()
        finally:
            await http.delete(f"/$/datasets/{name}")


def boxed(*texts: str) -> str:
    """Return axiom annotations' markup around each property's HTML: a box each, with visually hidden brackets.

    Each text is the property's HTML, then ": " and its values', and the property is marked: it ends at the first
    ": ", so its own HTML mustn't hold one.
    """
    hidden = '<span class="visually-hidden">{}</span>'.format
    marked = [f'<span class="annotation-property">{text.replace(": ", "</span>: ", 1)}' for text in texts]
    shown = " ".join(f'<span class="axiom-annotation">{hidden("[")}{text}{hidden("]")}</span>' for text in marked)
    return f' <span class="axiom-annotations">{shown}</span>'


# Pages' HTML and the stylesheet, parsed


@dataclasses.dataclass
class Element:
    """An element of a page: its tag, attributes, text, the element it's in, and whether it's in `<head>`."""

    tag: str
    attrs: dict[str, str | None]
    parent: "Element | None"
    in_head: bool
    text: str = ""

    @property
    def words(self) -> str:
        """Return the element's text, its whitespace collapsed."""
        return " ".join(self.text.split())


class Elements(html.parser.HTMLParser):
    """A page's elements, in document order (`Element`).

    Attributes:
        VOID: The elements that have no end tag, so contain nothing.
        all: The page's elements.
    """

    VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"})

    def __init__(self, page: str) -> None:
        """Parse a page."""
        super().__init__()
        self.all: list[Element] = []
        self._open: list[Element] = []
        self._in_head = False
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record an element, open unless it's void."""
        element = Element(tag, dict(attrs), self._open[-1] if self._open else None, self._in_head)
        self.all.append(element)
        self._in_head = self._in_head or tag == "head"
        if tag not in self.VOID:
            self._open.append(element)

    def handle_endtag(self, tag: str) -> None:
        """Close the innermost open element with the tag, and any open inside it."""
        self._in_head = self._in_head and tag != "head"
        for index in reversed(range(len(self._open))):
            if self._open[index].tag == tag:
                del self._open[index:]
                break

    def handle_data(self, data: str) -> None:
        """Add text to each open element."""
        for element in self._open:
            element.text += data

    def by_id(self, id_: str) -> Element:
        """Return the element with an id."""
        (element,) = [each for each in self.all if each.attrs.get("id") == id_]
        return element

    def tagged(self, tag: str, **attrs: str) -> list[Element]:
        """Return the elements with a tag and attributes, `class_` for `class`."""
        wanted = {name.removesuffix("_"): value for name, value in attrs.items()}
        return [each for each in self.all if each.tag == tag and wanted.items() <= each.attrs.items()]

    def buttons(self) -> dict[str, Element]:
        """Return the page's buttons in `<main>`, by their text."""
        return {each.words: each for each in self.all if each.tag == "button" and self.in_main(each)}

    @staticmethod
    def in_main(element: Element) -> bool:
        """Return whether an element is in `<main>`."""
        parent = element.parent
        while parent is not None and parent.tag != "main":
            parent = parent.parent
        return parent is not None


def stylesheet(css: str | None = None) -> Sequence[tinycss2.ast.Node]:
    """Return a stylesheet's top-level rules, parsed, without comments and whitespace: browl's, or some CSS."""
    if css is None:
        css = (STATIC_DIR / "browl.css").read_text()
    return tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True)


def css_text(tokens: Iterable[tinycss2.ast.Node]) -> str:
    """Return CSS tokens serialized, their whitespace collapsed."""
    return " ".join(tinycss2.serialize(tokens).split())


def significant(tokens: Iterable[tinycss2.ast.Node]) -> list[tinycss2.ast.Node]:
    """Return CSS tokens without whitespace and comments."""
    return [each for each in tokens if not isinstance(each, (tinycss2.ast.WhitespaceToken, tinycss2.ast.Comment))]


def selectors(rule: tinycss2.ast.QualifiedRule) -> list[str]:
    """Return a rule's selectors: its prelude split at its top-level commas, whitespace collapsed."""
    parts: list[list[tinycss2.ast.Node]] = [[]]
    for token in rule.prelude:
        if isinstance(token, tinycss2.ast.LiteralToken) and token.value == ",":
            parts.append([])
        else:
            parts[-1].append(token)
    return [css_text(part) for part in parts]


def contents(rule: tinycss2.ast.QualifiedRule | tinycss2.ast.AtRule) -> Sequence[tinycss2.ast.Node]:
    """Return a rule's block parsed: its declarations, and the rules in it (nested, or in `@media`)."""
    return tinycss2.parse_blocks_contents(rule.content or [], skip_comments=True, skip_whitespace=True)


def rule_declarations(
    selector: str, rules: Sequence[tinycss2.ast.Node] | None = None
) -> dict[str, list[tinycss2.ast.Node]]:
    """Return the declarations of the rule with a selector, as name to value tokens (with whitespace).

    Among some rules, by default the stylesheet's top-level ones. The selector's whitespace is collapsed. The rule's
    selector is the one given, else, if none is, a list with it among its selectors.
    """
    qualified = [
        each for each in (stylesheet() if rules is None else rules) if isinstance(each, tinycss2.ast.QualifiedRule)
    ]
    exact = [each for each in qualified if css_text(each.prelude) == selector]
    (rule,) = exact or [each for each in qualified if selector in selectors(each)]
    return {each.name: each.value for each in contents(rule) if isinstance(each, tinycss2.ast.Declaration)}


def all_declarations(rules: Sequence[tinycss2.ast.Node]) -> Iterator[tinycss2.ast.Declaration]:
    """Yield the declarations in some rules, and in the rules within them, in order."""
    for rule in rules:
        if isinstance(rule, tinycss2.ast.Declaration):
            yield rule
        elif isinstance(rule, (tinycss2.ast.QualifiedRule, tinycss2.ast.AtRule)):
            yield from all_declarations(contents(rule))


def arguments(function: tinycss2.ast.FunctionBlock) -> list[list[tinycss2.ast.Node]]:
    """Return a CSS function's comma-separated arguments, each as its tokens without whitespace."""
    parts: list[list[tinycss2.ast.Node]] = [[]]
    for token in significant(function.arguments):
        if isinstance(token, tinycss2.ast.LiteralToken) and token.value == ",":
            parts.append([])
        else:
            parts[-1].append(token)
    return parts

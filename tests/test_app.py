"""Tests for the FastAPI application and its health route."""

import asyncio
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from packaging.version import Version
from starlette.routing import Route

import browl
import browl.app
import browl.usage_tables
from browl import admin
from browl.app import _start_usage_table, create_app
from browl.enums import EntityType, JobStage, SiteState
from browl.fuseki import FusekiClient
from browl.jobs import JobRunner, JobState
from browl.rdf import IRI
from browl.render import RenderPool
from browl.swagger_ui import SWAGGER_UI_URL
from browl.usage_tables import UsageTables
from tests.helpers import AUTH_ON, TestClient, derived_stage, load_onto, make_app, make_settings, served_load

UNREACHABLE = "http://127.0.0.1:1"  # nothing listens on port 1, so connections are refused at once


pytestmark = pytest.mark.usefixtures("data_dir")


Answer = httpx2.Response | Exception | Callable[[httpx2.Request], Awaitable[httpx2.Response]]
"""What the fake Fuseki does with a request: return a response, raise an exception, or call an async handler."""


def check_health(
    answer: Answer, path: str = "/_browl/health", settings: Mapping[str, object] = {}
) -> tuple[Any, list[httpx2.Request]]:
    """Call the health route of an app whose Fuseki client, built from the settings, gets this answer.

    Returns:
        The route's JSON response (after checking its status is 200), and the requests sent to Fuseki.
    """
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx2.Response):
            return answer
        return await answer(request)

    with TestClient(make_app(httpx2.MockTransport(handler), settings=settings)) as client:
        response = client.get(path)
    assert response.status_code == 200
    return response.json(), requests


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Yield a test client for an app with default settings, its lifespan running."""
    with TestClient(make_app()) as test_client:
        yield test_client


def test_health_fuseki_up() -> None:
    """Check that the health route pings Fuseki once and reports it up when it answers."""
    body, requests = check_health(httpx2.Response(200))
    assert body == {"status": "ok", "fuseki": "up"}
    assert [str(request.url) for request in requests] == ["http://fuseki:3030/$/ping"]


@pytest.mark.parametrize(
    ("fuseki_url", "ping_url"),
    [
        ("http://triplestore:3031", "http://triplestore:3031/$/ping"),
        ("http://example.org/fuseki", "http://example.org/fuseki/$/ping"),
        ("http://example.org/fuseki/", "http://example.org/fuseki/$/ping"),
    ],
)
def test_health_pings_fuseki_url(fuseki_url: str, ping_url: str) -> None:
    """Check that the ping goes to FUSEKI_URL, including one with a path, with or without a trailing slash."""
    _, requests = check_health(httpx2.Response(200), settings={"FUSEKI_URL": fuseki_url})
    assert [str(request.url) for request in requests] == [ping_url]


@pytest.mark.parametrize(
    "answer",
    [httpx2.Response(301), httpx2.Response(404), httpx2.Response(503), httpx2.ReadTimeout("timed out")],
    ids=["redirect", "not-found", "unavailable", "timeout"],
)
def test_health_fuseki_down(answer: Answer) -> None:
    """Check that the app stays healthy, reporting Fuseki down, when Fuseki fails or doesn't answer."""
    body, _ = check_health(answer)
    assert body == {"status": "ok", "fuseki": "down"}


def test_health_fuseki_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the time limit covers the whole call to Fuseki, not each phase: a slow answer reports it down."""

    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(1)
        return httpx2.Response(200)

    monkeypatch.setattr(browl.app, "FUSEKI_TIMEOUT_S", 0.05)
    body, _ = check_health(slow)
    assert body == {"status": "ok", "fuseki": "down"}


def test_health_fuseki_unreachable() -> None:
    """Check that the app's default transport reports a refused connection as down."""
    with TestClient(make_app(settings={"FUSEKI_URL": UNREACHABLE})) as client:
        assert client.get("/_browl/health").json() == {"status": "ok", "fuseki": "down"}


def test_reserved_prefix() -> None:
    """Check that the service's own routes live under RESERVED_PREFIX."""
    body, _ = check_health(httpx2.Response(200), path="/_site/health", settings={"RESERVED_PREFIX": "_site"})
    assert body["fuseki"] == "up"
    with TestClient(make_app(settings={"RESERVED_PREFIX": "_site"})) as client:
        # An ordinary path now, so with no ontology loaded it gets the "not available" page.
        assert client.get("/_browl/health").status_code == 503


def test_create_app_loads_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that create_app reads the settings from the environment when none are given."""
    monkeypatch.setenv("BASE_URL", "http://example.org/")
    monkeypatch.setenv("AUTH_DISABLED", "true")
    assert create_app().state.settings.base_url == make_settings().base_url


INFO = "/_browl/api/v1/info"
"""A route that needs no ontology, Fuseki or sign-in."""


def host_status(host: str, settings: Mapping[str, object] = {}) -> int:
    """Return the status of a request for `INFO` with this `Host`, to an app with these settings."""
    with TestClient(make_app(settings=settings)) as client:
        return client.get(INFO, headers={"Host": host}).status_code


@pytest.mark.parametrize(
    "host", ["example.org", "Example.ORG:8000", "localhost", "localhost:8000", "127.0.0.1:8765", "[::1]:8000"]
)
def test_auth_off_serves_local_hosts(host: str) -> None:
    """Check that with authentication off, the app answers to `BASE_URL`'s host and this machine's, on any port."""
    assert host_status(host) == 200


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8000", "example.org.evil.example", "testserver"])
def test_auth_off_refuses_other_hosts(host: str) -> None:
    """Check that with authentication off, another host is refused, so a DNS rebinding site isn't an admin."""
    assert host_status(host) == 400


def test_auth_off_allows_base_url_host() -> None:
    """Check that with authentication off, the host allowed besides this machine's comes from `BASE_URL`."""
    assert host_status("onto.example:8080", settings={"BASE_URL": "http://onto.example:8080/"}) == 200
    assert host_status("example.org", settings={"BASE_URL": "http://onto.example:8080/"}) == 400


def test_auth_on_serves_any_host() -> None:
    """Check that with authentication on, any host is served, as behind a proxy that checks it."""
    assert host_status("evil.example", settings=AUTH_ON) == 200


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("settings", [{}, AUTH_ON])
def test_slash_redirects(scheme: str, settings: Mapping[str, object]) -> None:
    """Check that a path with a slash too many or too few is redirected by `BASE_URL`'s scheme.

    The app gets plain HTTP either way, as from a proxy that serves the site over HTTPS.
    """
    site = f"{scheme}://ontology.example"
    app = make_app(settings={**settings, "BASE_URL": f"{site}/"})
    with TestClient(app, base_url="http://ontology.example", follow_redirects=False) as client:
        load_onto(client)
        for method, path, target in (
            ("POST", "/_browl/mcp/", "/_browl/mcp"),
            ("GET", "/_browl/api/v1/classes/?page=2", "/_browl/api/v1/classes?page=2"),
            ("POST", "/_browl/api/v1/mentions/", "/_browl/api/v1/mentions"),
            ("GET", "/_browl/search/", "/_browl/search"),
            ("GET", "/_browl/static", "/_browl/static/"),
        ):
            response = client.request(method, path)
            assert (response.status_code, response.headers["Location"]) == (307, f"{site}{target}")
        for host, by in (
            ("Ontology.Example:443", scheme),
            ("127.0.0.1:8000", "http"),  # from a proxy that doesn't pass on `Host`, which can then correct it
            ("ontology.example.evil.example", "http"),
        ):
            response = client.get("/_browl/api-access/", headers={"Host": host})
            if response.status_code != 400:  # with authentication off, no other host is served
                assert response.headers["Location"].lower() == f"{by}://{host.lower()}/_browl/api-access"
        # The container's health check, which calls the app itself.
        assert client.get("/_browl/health", headers={"Host": "localhost:8000"}).status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "accept", "status"),
    [
        ("GET", "/", "text/html", 302),  # to the home page
        ("GET", "/_browl/iri?iri=http://example.org/x", "text/html", 302),
        ("GET", "/_browl/iri?iri=http://example.org/vocab%23H", "text/html", 302),
        ("GET", "/onto", "text/turtle", 303),  # to the download
        ("GET", "/x?tab=usage&page=1", "text/html", 301),
        ("GET", "/_browl/individuals?page=1", "text/html", 301),
        ("GET", "/_browl/search?q=x&page=1", "text/html", 301),
        ("GET", "/_browl/search?q=http://example.org/x", "text/html", 303),
        ("GET", "/_browl/search?q=http://other.org/y", "text/html", 303),
        ("GET", "/_browl/admin/sign-in", "text/html", 303),
        ("GET", "/_browl/admin/sign-in?next=//evil.example/", "text/html", 303),
        ("GET", "/_browl/admin/oidc-callback", "text/html", 303),
        ("POST", "/_browl/admin/sign-out", "text/html", 303),
    ],
)
def test_own_redirects_relative(method: str, path: str, accept: str, status: int) -> None:
    """Check that browl's own redirects are relative to the site, so no proxy, `Host` or parameter can misdirect them.

    Only sign-in's to Google isn't (`tests/test_auth.py`), and FastAPI's own (`test_slash_redirects`).
    """
    entities = [f"http://{iri}" for iri in ("example.org/x", "example.org/vocab#H", "other.org/y")]
    stage = derived_stage(
        [(iri, EntityType.CLASS) for iri in entities], "http://example.org/onto", "Onto", annotation_values=[]
    )
    with TestClient(make_app(settings={"BASE_URL": "https://example.org/"}), follow_redirects=False) as client:
        client.app.state.jobs.register(JobStage.PRE_CACHING, stage)
        client.call(client.app.state.jobs.start)
        client.call(client.app.state.jobs.wait)
        response = client.request(method, path, headers={"Accept": accept})
    assert response.status_code == status
    location = response.headers["Location"]
    assert location.startswith("/") and not location.startswith("//")


def test_admin_docs_order(client: TestClient) -> None:
    """Check that the admin docs list the untagged routes, then the downloads, then the API's other sections."""
    tags = client.get("/_browl/admin/openapi.json").json()["tags"]
    assert [tag["name"] for tag in tags] == ["default", "Download", "Public", "Ontology", "Admin"]


def test_api_docs_show_title_and_version(client: TestClient) -> None:
    """Check that the OpenAPI schema, which the Swagger page shows, has browl's title and version.

    The version is the one installed, which the versioning plugin set from git. In CI, which installs browl just before
    the tests, it's also the version scripts/version.sh gives the checkout; locally, it may be from an older install.
    """
    info = client.get("/_browl/admin/openapi.json").json()["info"]
    assert info["title"] == "OWL Ontology Browser"
    assert info["version"] == browl.__version__
    Version(browl.__version__)  # raises InvalidVersion unless it's a PEP 440 version
    if os.environ.get("CI"):
        script = Path(__file__).parent.parent / "scripts" / "version.sh"
        assert browl.__version__ == subprocess.run([script], check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize(("root_path", "servers"), [("", None), ("/site", [{"url": "/site"}])])
def test_api_docs_servers(root_path: str, servers: list[dict[str, str]] | None) -> None:
    """Check that the schema names the root path as its server, so "Try it out" calls paths under it."""
    with TestClient(make_app(), root_path=root_path) as client:
        schema = client.get(f"{root_path}/_browl/admin/openapi.json").json()
    assert schema.get("servers") == servers


@pytest.mark.parametrize("prefix", ["_browl", "_site"])
def test_api_docs_are_under_admin(prefix: str) -> None:
    """Check that the API docs are admin routes, using a pinned Swagger UI, and nothing is at FastAPI's default paths.

    An ontology is loaded, so the gate passes requests through and the default paths reach the catch-all route.
    """
    with TestClient(make_app(settings={"RESERVED_PREFIX": prefix})) as client:
        jobs = client.app.state.jobs
        jobs.register(JobStage.PRE_CACHING, derived_stage())
        client.call(jobs.start)
        client.call(jobs.wait)
        page = client.get(f"/{prefix}/admin/docs").text
        assert f'url: "/{prefix}/admin/openapi.json"' in page
        assert f'window.location.origin + "/{prefix}/admin/docs/oauth2-redirect"' in page
        assert f'src="{SWAGGER_UI_URL}/swagger-ui-bundle.js"' in page
        assert f'href="{SWAGGER_UI_URL}/swagger-ui.css"' in page
        assert "oauth2" in client.get(f"/{prefix}/admin/docs/oauth2-redirect").text
        assert not any(
            "docs" in path or "openapi" in path for path in client.get(f"/{prefix}/admin/openapi.json").json()["paths"]
        )
        for path in ["/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", f"/{prefix}/admin/redoc"]:
            assert client.get(path).status_code == 404
    docs = {"/admin/openapi.json", "/admin/docs", "/admin/docs/oauth2-redirect"}
    paths = set()
    for route in admin.router.routes:
        assert isinstance(route, Route)  # the API's routes and the docs' alike
        paths.add(route.path)
    assert docs <= paths
    assert not any("redoc" in path for path in paths)


def test_startup_starts_render_pool(monkeypatch: pytest.MonkeyPatch, robot_jar: Path) -> None:
    """Check that startup starts a render pool as the settings say, and makes the SPARQL client; shutdown stops it."""
    calls = []

    async def record(pool: RenderPool) -> None:
        calls.append(pool)

    monkeypatch.setattr(RenderPool, "start", record)
    monkeypatch.setattr(RenderPool, "close", record)
    settings = make_settings(
        {"ROBOT_JAR": str(robot_jar), "RENDER_WORKERS": "2", "RENDER_WORKER_HEAP": "48m", "RENDER_WORKER_MAX_RSS": "1g"}
    )
    app = create_app(settings, search_workers=False)
    with TestClient(app):
        assert isinstance(app.state.sparql, FusekiClient)
        assert isinstance(app.state.fuseki_http, httpx2.AsyncClient)
        assert isinstance(app.state.jobs, JobRunner)
        pool = app.state.renderer
        assert calls == [pool]
    assert calls == [pool, pool]
    assert (pool.robot_jar, pool.size, pool.java_options[0], pool.max_rss) == (robot_jar, 2, "-Xmx48m", 2**30)
    assert (pool.wait_s, pool.deadline_s) == (settings.render_wait_s, settings.render_deadline_s)


def test_startup_fails_without_robot_jar(tmp_path: Path) -> None:
    """Check that the app doesn't start when ROBOT_JAR doesn't exist."""
    with (
        pytest.raises(FileNotFoundError, match="ROBOT_JAR"),
        TestClient(create_app(make_settings({"ROBOT_JAR": str(tmp_path / "robot.jar"), "SEARCH_WORKERS": 1}))),
    ):
        pass


def test_startup_opens_job_database(data_dir: Path) -> None:
    """Check that startup opens the job runner on its database in DATA_DIR, with no job yet."""
    app = make_app()
    with TestClient(app):
        assert app.state.jobs.state.site == SiteState.NOT_AVAILABLE
    assert (data_dir / "state.sqlite3").is_file()


def test_usage_table_waits_for_running_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that startup starts no usage table build during a rebuild, whose end starts it, but does during a load."""
    started: list[int] = []

    class Tables(UsageTables):
        async def start(self, generation: int, default_graphs: tuple[IRI, ...]) -> None:
            started.append(generation)

    tables = Tables(tmp_path, FusekiClient(httpx2.AsyncClient()), {})

    monkeypatch.setattr(browl.app.derived, "is_current", lambda *args: True)
    running = JobState(1, JobStage.PRE_CACHING, datetime.now(UTC), served=served_load(1, usable=False))
    asyncio.run(_start_usage_table(tables, running, make_settings(), {}))
    assert started == []
    now = datetime.now(UTC)
    idle = JobState(generation=1, stage=JobStage.READY, started_at=now, finished_at=now, served=served_load())
    asyncio.run(_start_usage_table(tables, idle, make_settings(), {}))
    assert started == [1]
    loading = JobState(generation=2, stage=JobStage.LOADING, started_at=now, served=served_load())
    asyncio.run(_start_usage_table(tables, loading, make_settings(), {}))
    assert started == [1, 1]


def test_usage_table_start_failure(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that a usage table build that fails to start is logged, and older derived databases still deleted."""

    async def fail(*args: object) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(UsageTables, "start", fail)
    with TestClient(make_app(usage_tables=True)) as client:
        jobs = client.app.state.jobs
        jobs.register(JobStage.PRE_CACHING, derived_stage())
        for _ in range(2):
            client.call(jobs.start)
            client.call(jobs.wait)
    assert "Couldn't start the usage table build of generation 2" in caplog.text
    assert sorted(path.name for path in (data_dir / "derived").glob("*.sqlite3")) == ["2.sqlite3"]


def test_shutdown_cancels_usage_table(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that shutting down during a usage table build cancels it, leaving no temporary files."""

    async def endless(*args: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", endless)
    app = make_app(usage_tables=True)
    with TestClient(app) as client:
        jobs = app.state.jobs
        jobs.register(JobStage.PRE_CACHING, derived_stage())
        client.call(jobs.start)
        client.call(jobs.wait)
        assert app.state.usage_tables.building(1)
        temp = data_dir / "usages" / "1.sqlite3.tmp"
        for _ in range(100):
            if temp.exists():
                break
            client.call(asyncio.sleep, 0.02)
        assert temp.exists()
    assert not app.state.usage_tables.building(1)
    assert sorted(path.name for path in (data_dir / "usages").iterdir()) == ["build.lock"]


def test_logs_shown(data_dir: Path) -> None:
    """Check that the app as uvicorn runs it logs browl's own lines from INFO, once each, and others' from WARNING."""
    code = (
        "import logging; from browl.app import create_app; create_app();"
        " logging.getLogger('browl.api').info('ours'); logging.getLogger('httpx2').info('theirs')"
    )
    env = os.environ | {"BASE_URL": "http://localhost:8000/", "AUTH_DISABLED": "true", "DATA_DIR": str(data_dir)}
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    [line] = [line for line in result.stderr.splitlines() if "ours" in line]
    assert line.endswith(" INFO browl.api: ours")
    assert "theirs" not in result.stderr

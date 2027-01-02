"""Tests for the MCP endpoint, its tools, and the page that documents them (P-76; U-61; DESIGN.md §2.13)."""

import gzip
import inspect
import json
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx2
import jsonschema
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent, Tool

import browl.api_models
import browl.api_reads
import browl.mcp_endpoint
import browl.mcp_tools
from browl.api_mentions import max_body_bytes
from browl.api_models import LeftOut
from browl.api_reads import MAX_PAGE, ReadError
from browl.api_tokens import new_token
from browl.derived import NotCurrentError
from browl.enums import EntityType, JobStage, ReadFailure, Role, TokenType
from browl.mcp_tools import MAX_SHOWN_ANNOTATIONS, MAX_TEXT_CHARS, SUBJECT_AXIOMS, TOOLS
from browl.pages import api_access_url, mcp_url
from browl.precache.values import OBO_IN_OWL
from browl.rdf import OWL, RDFS
from browl.search import MAX_CHUNKS, MAX_OFFSET, SearchBusyError, SearchTooLongError, SearchUnavailableError
from tests import test_download
from tests.helpers import (
    AUTH_ON,
    SEED_ADMIN,
    Elements,
    TestClient,
    derived_stage,
    endless,
    fail_with,
    load_onto,
    make_app,
    ontology_ntriples,
    serving_dataset,
    sign_in_as,
)

MCP = "/_browl/mcp"
PAGE = "/_browl/mcp-tools"
API = "/_browl/api/v1"
SITE = "http://example.org"
"""The tests' `BASE_URL`, without its slash."""
NS = "http://example.org/axioms#"
CLASS, INDIVIDUAL, OBJECT_PROPERTY = EntityType.CLASS, EntityType.NAMED_INDIVIDUAL, EntityType.OBJECT_PROPERTY
SUB_CLASS = f"{RDFS}subClassOf"
EQUIVALENT = f"{OWL}equivalentClass"
LABEL = f"{RDFS}label"
VERSION_TRIPLES = f"""
<{SITE}/axioms> <{OWL}versionIRI> <{SITE}/axioms/1.0> .
<{SITE}/axioms> <{OWL}versionInfo> "1.0" .
"""
"""What the test ontology's header lacks."""
MODES = ("auto", "legacy")
"""The SDK client's ways to connect: by the current protocol, and by the handshake of the older ones."""
GATED = [tool.name for tool in TOOLS if not tool.open]
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
"""A request of a client of an older protocol, which takes no handshake first, as there are no sessions."""
HEADERS = {"Accept": "application/json, text/event-stream"}

type Use[T] = Callable[[Client], Awaitable[T]]


def connect[T](client: TestClient, use: Use[T], token: str | None = None, mode: str = "auto") -> T:
    """Connect an MCP client to the test client's app, with an API token if given, and return what `use` does."""

    async def run() -> T:
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        transport = httpx2.ASGITransport(app=client.app)
        async with httpx2.AsyncClient(transport=transport, headers=headers, timeout=60) as http:
            url = mcp_url(client.app)
            async with Client(streamable_http_client(url, http_client=http), mode=mode) as mcp:
                return await use(mcp)

    return client.call(run)


def call(
    client: TestClient, tool: str, arguments: Mapping[str, object] = {}, token: str | None = None, mode: str = "auto"
) -> CallToolResult:
    """Return a tool's result."""

    async def use(mcp: Client) -> CallToolResult:
        return await mcp.call_tool(tool, dict(arguments))

    return connect(client, use, token, mode)


def text_of(result: CallToolResult) -> str:
    """Return a result's text, which is what a model reads."""
    [content] = result.content
    assert isinstance(content, TextContent)
    return content.text


def links_in(result: object) -> Iterator[str]:
    """Yield every link in a result, at any depth."""
    match result:
        case dict():
            for name, value in result.items():
                if name in ("url", "gzipped_url") and value is not None:
                    yield value
                yield from links_in(value)
        case list():
            for each in result:
                yield from links_in(each)


def get(client: TestClient, tool: str, **arguments: object) -> Any:
    """Return what a tool gives, checking that it succeeded, its text says the same, and its links are absolute."""
    result = call(client, tool, arguments)
    assert not result.is_error, text_of(result)
    assert json.loads(text_of(result)) == result.structured_content
    assert [link for link in links_in(result.structured_content) if not link.startswith(f"{SITE}/")] == []
    return result.structured_content


def error(client: TestClient, tool: str, **arguments: object) -> str:
    """Return a tool's error, checking that it failed."""
    result = call(client, tool, arguments)
    assert result.is_error, text_of(result)
    return text_of(result)


def tools_of(client: TestClient, token: str | None = None, mode: str = "auto") -> list[Tool]:
    """Return what `tools/list` gives a client."""

    async def use(mcp: Client) -> list[Tool]:
        return (await mcp.list_tools()).tools

    return connect(client, use, token, mode)


def check_paging(
    client: TestClient, tool: str, items: Callable[[Any], list[Any]], in_order: bool = True, **arguments: object
) -> None:
    """Check that a tool's pages of one item, followed by `next_page`, together have what one large page has.

    Args:
        client: The client.
        tool: The tool.
        items: Returns a page's items.
        in_order: Whether they have it in its order too.
        arguments: The tool's other arguments.
    """
    whole = get(client, tool, page_size=50, **arguments)
    assert whole["next_page"] is None
    assert len(items(whole)) > 1
    found: list[Any] = []
    page: int | None = 1
    while page is not None:
        part = get(client, tool, page=page, page_size=1, **arguments)
        assert (part["page"], part["total"]) == (page, whole["total"])
        assert len(items(part)) <= 1
        found += items(part)
        assert part["next_page"] in (page + 1, None)
        page = part["next_page"]
    assert sorted(found, key=json.dumps) == sorted(items(whole), key=json.dumps)
    if in_order:
        assert found == items(whole)


def check_named(result: Any, axioms: list[Any]) -> None:
    """Check that a result's `entities` have the name and page of every entity its axioms or annotations mention."""
    named = {each["iri"]: each for each in result["entities"]}
    texts = [text for each in axioms for text in (each.get("axiom", ""), *each["annotations"])]
    # A rule's variables aren't entities.
    mentioned = {iri for text in texts for iri in re.findall(r"(?<!Variable\()<([^>]+)>", text)}
    values = {each["value"] for each in axioms if each.get("value", "").startswith(NS)}
    assert mentioned | values
    for iri in mentioned | values:
        assert named[iri]["url"].startswith(f"{SITE}/") and named[iri]["name"]


@contextmanager
def serving(settings: Mapping[str, object] = {}) -> Iterator[TestClient]:
    """Yield a client of an app with a class, `http://example.org/x`, loaded; it doesn't follow redirects."""
    with TestClient(make_app(settings=settings), follow_redirects=False) as client:
        load_onto(client)
        yield client


@contextmanager
def serving_entities(entities: list[tuple[str, EntityType]], **stage: Any) -> Iterator[TestClient]:
    """Yield a client of an app that serves these entities, given as `derived_stage` takes them, with CURIEs."""
    built = derived_stage(entities, f"{SITE}/onto", "Onto", curies=True, **stage)
    with TestClient(make_app(settings={"EXTRA_PREFIXES": {"ex": f"{SITE}/"}})) as client:
        jobs = client.app.state.jobs
        jobs.register(JobStage.PRE_CACHING, built)
        client.call(jobs.start)
        client.call(jobs.wait)
        yield client


@pytest.fixture
def client(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app with authentication off."""
    with serving() as test_client:
        yield test_client


@pytest.fixture
def secured(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app with sign-in on."""
    with serving(AUTH_ON) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def axioms(jvm: None, fuseki_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    """Yield a client of an app that serves the test ontology, with every kind of axiom, from Fuseki."""
    ntriples = ontology_ntriples() + VERSION_TRIPLES.encode()
    with serving_dataset(fuseki_url, ntriples, tmp_path_factory.mktemp("mcp")) as test_client:
        yield test_client


def token_of(client: TestClient, kind: str) -> str:
    """Return a new API token: a user's read-only one, an admin's of either type, or a service's."""
    store, now = client.app.state.api_tokens, datetime.now(UTC)
    match kind:
        case "user":
            email = "user@example.org"
            client.app.state.accounts.add(email, Role.USER, SEED_ADMIN, now)
            token, _ = store.create(email, "app", TokenType.READ_ONLY, now)
        case "service":
            token, _ = store.issue(SEED_ADMIN, "app", now)
        case _:
            token, _ = store.create(SEED_ADMIN, "app", TokenType(kind), now)
    assert isinstance(token, str)
    return token


ARGUMENTS: Mapping[str, Mapping[str, object]] = {
    "ontology_info": {},
    "search": {"query": "x"},
    "get_entity": {"iri": f"{SITE}/x"},
    "browse_hierarchy": {"iri": f"{SITE}/x"},
    "find_usages": {"iri": f"{SITE}/x"},
    "list_individuals": {"class_iri": f"{SITE}/x"},
    "find_mentions": {"text": "http://example.org/x"},
}
"""Arguments for every tool, that the ontology of `serving` answers."""


# Access.


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["user", "service", TokenType.READ_ONLY, TokenType.READ_WRITE])
def test_token(secured: TestClient, kind: str, mode: str) -> None:
    """Check that a client of either protocol era can use every tool with a token of any type."""
    token = token_of(secured, kind)
    assert ARGUMENTS.keys() == {tool.name for tool in TOOLS}
    assert [tool.name for tool in tools_of(secured, token, mode)] == [tool.name for tool in TOOLS]
    for tool, arguments in ARGUMENTS.items():
        result = call(secured, tool, arguments, token, mode)
        assert not result.is_error, (tool, text_of(result))
    info = call(secured, "ontology_info", token=token, mode=mode)
    access = json.loads(text_of(info))
    assert (access["access_granted"], access["to_get_access"]) == (True, None)


@pytest.mark.parametrize("mode", MODES)
def test_no_token(secured: TestClient, mode: str) -> None:
    """Check that without a token a client can connect and list the tools, and only `ontology_info` gives data."""
    assert len(tools_of(secured, mode=mode)) == len(TOOLS)
    info = call(secured, "ontology_info", mode=mode)
    assert info.structured_content is not None
    assert info.structured_content["title"] == "Onto"
    assert info.structured_content["access_granted"] is False
    assert GATED == ["search", "get_entity", "browse_hierarchy", "find_usages", "list_individuals", "find_mentions"]
    to_get_access = info.structured_content["to_get_access"]
    for advice in (to_get_access, *(refused(secured, each) for each in GATED)):
        assert f"{SITE}/_browl/api-access" in advice
        assert "settings" in advice and "not to paste it in the chat" in advice
        assert "Never ask for the token" in advice


def refused(client: TestClient, tool: str, **arguments: object) -> str:
    """Return a tool's refusal of a client without a token, checking that it's a 401, and a tool's error, without data.

    `tests/test_oauth.py` checks it on a site that offers sign-in, which this one, served without encryption, doesn't.
    """
    response = post(client, LIST | {"method": "tools/call", "params": {"name": tool, "arguments": arguments}})
    assert (response.status_code, response.headers["WWW-Authenticate"]) == (401, "Bearer")
    result = CallToolResult.model_validate(response.json()["result"])
    assert result.is_error and result.structured_content is None
    assert "Every tool but ontology_info needs access to this site, and this connection has none." in text_of(result)
    return text_of(result)


@pytest.mark.parametrize("body", [b"\xff\xfe{\x00", b"[[", b"[" * 100_000])
def test_no_token_unreadable(secured: TestClient, body: bytes) -> None:
    """Check that a body that can't be read is left to the SDK, which refuses it."""
    response = secured.post(MCP, content=body, headers=HEADERS | {"Content-Type": "application/json"})
    assert response.status_code == 400


def test_no_token_checked_again(secured: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a call that the first check missed is refused before the tool runs."""
    monkeypatch.setattr(browl.mcp_endpoint, "_gated_call", lambda body: None)
    result = call(secured, "search", {"query": "x"})
    assert result.is_error and "needs access to this site" in text_of(result)


def test_no_token_bad_arguments(secured: TestClient) -> None:
    """Check that access is checked before the arguments, so a client isn't told to correct them first."""
    refused(secured, "get_entity", wrong=1)


def test_instructions(client: TestClient, secured: TestClient) -> None:
    """Check that the server's instructions say how to get access, and with `AUTH_DISABLED`, that none is needed."""

    async def use(mcp: Client) -> str:
        return mcp.instructions or ""

    for mode in MODES:
        text = connect(secured, use, mode=mode)
        assert api_access_url(secured.app) in text
        assert "Every tool but ontology_info needs access to this site." in text
        assert "Never ask for the token" in text and "not to paste it in the chat" in text
    assert "No sign-in or token is needed." in connect(client, use)


def post(client: TestClient, body: Any = LIST, **headers: str) -> httpx2.Response:
    """Return the endpoint's response to a request, as sent."""
    return client.post(MCP, json=body, headers=HEADERS | headers)


@pytest.mark.parametrize("authorization", ["unknown", "revoked", "nonsense", "", "Basic", "bare"])
@pytest.mark.parametrize("message", ["tools/list", "initialize", "ping", "tools/call", "not JSON"])
def test_invalid_token(secured: TestClient, authorization: str, message: str) -> None:
    """Check that a token that isn't valid gets 401 whatever is asked, even what needs none, and where to get one.

    So does an `Authorization` header with no token, as from an app whose setting is incomplete.
    """
    match authorization:
        case "unknown":
            header = f"Bearer {new_token()}"
        case "revoked":
            token, row = secured.app.state.api_tokens.create(SEED_ADMIN, "app", TokenType.READ_ONLY, datetime.now(UTC))
            assert post(secured, Authorization=f"Bearer {token}").status_code == 200
            assert secured.app.state.api_tokens.revoke(SEED_ADMIN, row.id) is not None
            header = f"Bearer {token}"
        case "nonsense":
            header = "Bearer nonsense"
        case "Basic":
            header = "Basic dXNlcjpwYXNz"
        case "bare":
            header = new_token()
        case _:
            header = "Bearer "
    params = {"name": "ontology_info", "arguments": {}} if message == "tools/call" else {}
    body = json.dumps(LIST | {"method": message, "params": params}) if message != "not JSON" else "{"
    response = secured.post(
        MCP, content=body, headers=HEADERS | {"Authorization": header, "Content-Type": "application/json"}
    )
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["detail"].endswith(f" How to get access: {SITE}/_browl/api-access")


def test_token_check_fails(secured: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a request whose token can't be checked fails, without saying why."""

    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("secret")

    monkeypatch.setattr(secured.app.state.api_tokens, "find", fail)
    response = post(secured, Authorization=f"Bearer {new_token()}")
    assert (response.status_code, response.json()) == (500, {"detail": "Couldn't check the request's access."})


def test_session_gives_no_access(secured: TestClient, data_dir: Path) -> None:
    """Check that being signed in, even as an admin, gives no access, so another site's page can't use it."""
    sign_in_as(secured, data_dir, SEED_ADMIN)
    assert secured.get(f"{API}/entity", params={"iri": f"{SITE}/x"}).status_code == 200
    body = LIST | {"method": "tools/call", "params": {"name": "search", "arguments": {"query": "x"}}}
    result = post(secured, body).json()["result"]
    assert result["isError"] and "needs access" in result["content"][0]["text"]


def test_auth_disabled(client: TestClient) -> None:
    """Check that with `AUTH_DISABLED` every tool works without a token, and one that's given is ignored."""
    for tool, arguments in ARGUMENTS.items():
        assert not call(client, tool, arguments).is_error, tool
        assert not call(client, tool, arguments, token=new_token()).is_error, tool


# The transport.


@pytest.mark.parametrize(
    ("base_url", "host", "status"),
    [
        ("http://example.org/", "example.org", 200),
        ("https://ontology.example:8443/", "ontology.example:8443", 200),
        ("https://ontology.example/", "ontology.example", 200),
        ("https://ontology.example/", "ONTOLOGY.example:443", 200),
        ("https://ontology.example/", "127.0.0.1:8000", 200),  # a proxy on the same host that doesn't pass on `Host`
        ("https://ontology.example/", "localhost", 200),
        ("https://ontology.example/", "evil.example", 421),
        ("https://ontology.example/", "ontology.example.evil.example", 421),
    ],
)
def test_hosts(data_dir: Path, base_url: str, host: str, status: int) -> None:
    """Check that the endpoint answers to `BASE_URL`'s host, not only localhost, and to no other site's."""
    with serving(AUTH_ON | {"BASE_URL": base_url}) as client:
        assert post(client, Host=host).status_code == status


@pytest.mark.parametrize("auth", [True, False])
@pytest.mark.parametrize(
    ("origin", "status"), [("https://ontology.example", 200), ("https://evil.example", 403), ("null", 403)]
)
def test_origins(data_dir: Path, origin: str, status: int, auth: bool) -> None:
    """Check that a page of another site can't use the endpoint, nor read what it answers, whether sign-in is on."""
    with serving((AUTH_ON if auth else {}) | {"BASE_URL": "https://ontology.example/"}) as client:
        response = post(client, Host="ontology.example", Origin=origin)
        assert response.status_code == status
        assert "Access-Control-Allow-Origin" not in response.headers
        preflight = {"Origin": origin, "Access-Control-Request-Method": "POST", "Host": "ontology.example"}
        assert "Access-Control-Allow-Origin" not in client.options(MCP, headers=preflight).headers


def test_body_limit(data_dir: Path) -> None:
    """Check that a request's size is limited, with room for the longest text, however it's escaped."""
    most = 100
    with serving({"MENTIONS_MAX_CHARS": most}) as client:
        assert not call(client, "find_mentions", {"text": "\U0001d400" * most}).is_error
        assert "Send it in parts" in text_of(call(client, "find_mentions", {"text": "a" * (most + 1)}))
        limit = max_body_bytes(most)
        for headers in ({}, {"Transfer-Encoding": "chunked"}):
            too_long = b" " * (limit + 1)
            body: Any = iter([too_long]) if headers else too_long
            response = client.post(MCP, content=body, headers=HEADERS | {"Content-Type": "application/json"})
            assert response.status_code == 413


def test_stateless(client: TestClient) -> None:
    """Check that the endpoint answers in JSON, keeps no sessions, and holds no connection open for a client."""
    response = post(client)
    assert response.headers["Content-Type"].startswith("application/json")
    assert "Mcp-Session-Id" not in response.headers
    assert client.get(MCP, headers={"Accept": "text/event-stream"}).status_code == 405
    version = "2026-07-28"
    protocol = "io.modelcontextprotocol"
    meta = {f"{protocol}/protocolVersion": version, f"{protocol}/clientCapabilities": {}}
    params = {"_meta": meta, "notifications": {"toolsListChanged": True}}
    listen = LIST | {"method": "subscriptions/listen", "params": params}
    current = HEADERS | {"MCP-Protocol-Version": version, "Mcp-Method": "subscriptions/listen"}

    async def subscribe() -> httpx2.Response:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=client.app)) as http:
            with anyio.fail_after(10):  # a subscription would be answered for as long as the client stays
                return await http.post(mcp_url(client.app), json=listen, headers=current)

    response = client.call(subscribe)
    assert (response.status_code, response.json()["error"]["message"]) == (404, "Method not found")


def test_under_root_path(data_dir: Path) -> None:
    """Check the endpoint under a root path, with another reserved prefix: its links are absolute, by `BASE_URL`."""
    settings = {"BASE_URL": "https://example.org/root/", "RESERVED_PREFIX": "_site"}
    app = make_app(settings=settings)
    with TestClient(app, root_path="/root") as client:
        load_onto(client)
        assert mcp_url(app) == "https://example.org/root/_site/mcp"
        body = LIST | {"method": "tools/call", "params": {"name": "browse_hierarchy", "arguments": {}}}
        result = client.post("/root/_site/mcp", json=body, headers=HEADERS).json()["result"]
        [node] = result["structuredContent"]["nodes"]
        assert node["url"] == "https://example.org/root/example.org/x"
        assert client.get("/root/_site/mcp-tools").status_code == 200


def test_restart(data_dir: Path) -> None:
    """Check that an app that's stopped and started again serves the endpoint, though the SDK's manager runs once."""
    app = make_app()
    for _ in range(2):
        with TestClient(app) as client:
            assert len(tools_of(client)) == len(TOOLS)


# While no ontology is ready.


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("loading", [False, True])
def test_no_ontology(data_dir: Path, loading: bool, mode: str) -> None:
    """Check that while no ontology is ready clients can connect and list the tools, which say why they can't answer."""
    with TestClient(make_app()) as client:
        if loading:
            client.app.state.jobs.register(JobStage.LOADING, endless())
            client.call(client.app.state.jobs.start)
        assert len(tools_of(client, mode=mode)) == len(TOOLS)
        why = "The ontology is loading. Try again shortly." if loading else "No ontology is available."
        for tool, arguments in ARGUMENTS.items():
            result = call(client, tool, arguments, mode=mode)
            assert (result.is_error, text_of(result)) == (True, why)
        assert client.get(PAGE).status_code == 200


def test_derived_not_current(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a tool says that the ontology is loading while its derived database isn't current, as REST does."""

    async def fail(*args: object) -> None:
        raise NotCurrentError("secret")

    monkeypatch.setattr(client.app.state.derived, "read", fail)
    for tool, arguments in ARGUMENTS.items():
        assert error(client, tool, **arguments) == "The ontology is loading. Try again shortly."


# Errors.


def test_unexpected_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that an unexpected error is logged, and that a client learns only that the tool failed."""

    async def fail(*args: object) -> None:
        raise RuntimeError("secret")

    monkeypatch.setattr(client.app.state.derived, "read", fail)
    with caplog.at_level(logging.ERROR):
        message = error(client, "search", query="x")
    assert message == browl.mcp_endpoint._UNEXPECTED
    assert logged_causes(caplog, "search") == ["RuntimeError('secret')"]


def logged_causes(caplog: pytest.LogCaptureFixture, tool: str) -> list[str]:
    """Return the causes of a tool's unexpected errors that the SDK logged."""
    message = f"Tool {tool!r} raised an unexpected exception"
    errors = [record.exc_info[1] for record in caplog.records if record.getMessage() == message and record.exc_info]
    return [repr(error.__cause__) for error in errors if error is not None]


def test_job_state_unreadable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that a client learns nothing of why the job state couldn't be read, once the site gate has read it."""

    async def fail() -> None:
        raise sqlite3.OperationalError("secret")

    async def then_fail(*args: object) -> bool:
        monkeypatch.setattr(client.app.state.jobs, "current", fail)
        return True

    monkeypatch.setattr(browl.mcp_endpoint.Endpoint, "_has_access", then_fail)  # after the site gate, before the tool
    body = LIST | {"method": "tools/call", "params": {"name": "search", "arguments": {"query": "x"}}}
    with caplog.at_level(logging.ERROR):
        result = post(client, body).json()["result"]
    assert (result["isError"], result["content"][0]["text"]) == (True, browl.mcp_endpoint._UNEXPECTED)
    assert logged_causes(caplog, "search") == ["OperationalError('secret')"]


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        (
            "get_entity",
            {"iri": f"{SITE}/none"},
            "No entity has the IRI 'http://example.org/none'. Find the entity's IRI",
        ),
        ("get_entity", {"iri": "ex:{detail}"}, None),
        ("get_entity", {"iri": "ex:{0}"}, None),
        ("get_entity", {"iri": "not an IRI"}, "iri"),
        ("get_entity", {}, "iri"),
        ("get_entity", {"iri": f"{SITE}/x", "page": 2}, "Page 2 is past the last. Ask for a lower page"),
        ("get_entity", {"iri": f"{SITE}/x", "page_size": 101}, "page_size"),
        (
            "search",
            {"q": "x"},
            "search has no argument q. It takes query, types, exact, any_order, deprecated, page, page_size.",
        ),
        ("ontology_info", {"x": 1}, "ontology_info has no argument x. It takes no arguments."),
        ("search", {"query": "x", "page": 1_000_000}, "Search can't page past its first"),
        ("search", {"query": "x" * 5_000}, "The query isn't valid: too long"),
        ("search", {"query": "x y", "exact": True, "any_order": True}, "exact and any_order can't both be true"),
        ("search", {"query": "a b c d e f g h i j k", "any_order": True}, "at most 10 different words"),
        (
            "browse_hierarchy",
            {"iri": f"{SITE}/onto"},
            "The entity is in no hierarchy: only classes and properties are.",
        ),
        ("browse_hierarchy", {"iri": f"{SITE}/x", "hierarchy": "object-properties"}, "it's in: classes."),
        ("browse_hierarchy", {"iri": f"{SITE}/x", "direction": "parents", "page": 2}, "Page 2 is past the last."),
        ("list_individuals", {"class_iri": f"{SITE}/onto"}, "The entity isn't a class. Give a class's IRI"),
        ("list_individuals", {"query": " "}, "the text is blank; leave it out to list every entity"),
        ("find_mentions", {"text": "x", "types": []}, "types"),
        ("find_mentions", {"text": "x", "types": ["class"] * (len(EntityType) + 1)}, "types"),
        ("no_such_tool", {}, "no_such_tool"),
    ],
)
def test_errors(client: TestClient, tool: str, arguments: dict[str, object], message: str | None) -> None:
    """Check what a model is told of a call that can't be answered: what's wrong, and what to try next."""
    text = error(client, tool, **arguments)
    if message is not None:
        assert message in text


BOUNDS: Mapping[tuple[str, str], tuple[int, int]] = {
    ("search", "page_size"): (1, 50),
    ("get_entity", "page_size"): (1, 100),
    ("browse_hierarchy", "page_size"): (1, 100),
    ("find_usages", "page_size"): (1, 50),
    ("list_individuals", "page_size"): (1, 100),
    ("find_mentions", "max_mentions"): (1, 500),
    **{(tool, "page"): (1, MAX_PAGE) for tool in GATED if tool != "find_mentions"},
}
"""The least and the most that each tool's numbers may be."""


def test_bounds(client: TestClient) -> None:
    """Check that every number a tool takes has bounds, and that one outside them is refused, naming the argument."""
    numbers = {
        (tool.name, name)
        for tool in tools_of(client)
        for name, argument in tool.input_schema.get("properties", {}).items()
        if argument.get("type") == "integer"
    }
    assert numbers == BOUNDS.keys()
    for (tool, name), (least, most) in BOUNDS.items():
        others = dict(ARGUMENTS[tool])
        assert not call(client, tool, others | {name: least}).is_error
        for value in (least - 1, most + 1):
            assert re.search(rf"\b{name}\b", error(client, tool, **others | {name: value})), (tool, name)
        if name != "page":  # there's no such page
            assert not call(client, tool, others | {name: most}).is_error


def test_usages_too_large(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a model is told how to get usages that are too large to give at once."""

    async def fail(*args: object) -> None:
        raise ReadError(500, "The page's usages are too large to give.", ReadFailure.USAGES_TOO_LARGE)

    monkeypatch.setattr(browl.mcp_tools, "read_usage_page", fail)
    message = "The page's usages are too large to give. Ask for fewer, with a smaller page_size."
    assert error(client, "find_usages", iri=f"{SITE}/x") == message


# The tools' results. The JSON API gives the same data, so its own tests cover more of the cases.


def test_ontology_info(axioms: TestClient) -> None:
    """Check that the ontology is described, with absolute URLs."""
    info = get(axioms, "ontology_info")
    served = axioms.get(f"{API}/ontology").json()
    assert (info["title"], info["iri"]) == ("Axioms & <friends>", "http://example.org/axioms")
    assert info["url"] == "http://example.org/axioms"
    assert info["entity_counts"] == served["entity_counts"]
    assert info["axiom_counts"] == served["axiom_counts"]
    [label] = [each for each in info["annotations"] if each["property_iri"] == LABEL]
    assert label["value"] == "Axioms & <friends>"
    assert (info["version_iri"], info["version"]) == (f"{SITE}/axioms/1.0", "1.0")
    assert info["loaded_at"] == served["meta"]["loaded_at"].replace("Z", "+00:00")
    assert info["omissions_and_tips"] == []


def test_ontology_info_cut_short(axioms: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that only the first of many annotations of the ontology are given, with a note."""
    every = get(axioms, "ontology_info")["annotations"]
    monkeypatch.setattr(browl.mcp_tools, "ONTOLOGY_ANNOTATIONS", 1)
    info = get(axioms, "ontology_info")
    assert info["annotations"] == every[:1] != every
    assert info["omissions_and_tips"] == ["Only the first 1 of the ontology's 2 annotations. Its page has them all."]


@pytest.mark.usefixtures("data_dir")
@pytest.mark.parametrize("gzipped", [True, False])
def test_ontology_info_downloads(gzipped: bool) -> None:
    """Check that a file is offered plain and gzipped, and that the size given is that of the form it's stored in."""
    plain = b"<rdf:RDF/>" * 100
    stored = gzip.compress(plain) if gzipped else plain
    with test_download.serving({"ontology.rdf.gz" if gzipped else "ontology.rdf": stored}) as client:
        [file] = get(client, "ontology_info")["downloads"]
        assert file["url"].startswith(f"{SITE}/") and file["gzipped_url"].startswith(f"{SITE}/")
        assert client.get(file["url"]).content == plain
        assert gzip.decompress(client.get(file["gzipped_url"]).content) == plain
    sizes = (None, len(stored)) if gzipped else (len(stored), None)
    assert (file["size"], file["gzipped_size"]) == sizes


@pytest.mark.parametrize("name", ["Dog", "Kidney"])  # the first has no annotations, the second annotated ones
def test_get_entity(axioms: TestClient, name: str) -> None:
    """Check that an entity's details have all that the JSON API gives, over its pages, each entity named."""
    iri = f"{NS}{name}"
    first = get(axioms, "get_entity", iri=iri, page_size=2)
    assert first["entity"]["url"] == f"{SITE}/axioms#{name}"
    assert (first["page"], first["next_page"]) == (1, 2)
    assert first["omissions_and_tips"] == ["There are more annotations or axioms: call get_entity again with page=2."]
    pages = [first]
    while (number := pages[-1]["next_page"]) is not None:
        pages.append(get(axioms, "get_entity", iri=iri, page_size=2, page=number))
    assert pages[-1]["omissions_and_tips"] == []
    served = axioms.get(f"{API}/entity/axioms", params={"iri": iri}).json()
    expected = [(section, each) for section in served["sections"] for each in section["axioms"]]
    found = [each for page in pages for each in page["axioms"]]
    assert [each["axiom"] for each in found] == [each["manchester"] for _, each in expected]
    assert [each["section"] for each in found] == [section["label"] for section, _ in expected]
    assert first["axiom_total"] == len(expected) > 2
    panel = axioms.get(f"{API}/entity/annotations", params={"iri": iri}).json()
    values = [value.get("lexical", value.get("iri")) for group in panel["groups"] for value in group["values"]]
    annotations = [each for page in pages for each in page["annotations"]]
    assert [each["value"] for each in annotations] == values
    assert first["annotation_total"] == len(values) == (0 if name == "Dog" else 3)
    if name == "Kidney":
        assert [(each["language"], each["annotations"]) for each in annotations] == [
            ("fr", [f'<{NS}note> "en français"']),
            (None, [f'<{NS}note> "a source"', f'<{NS}note> "second"']),
            (None, [f"<{NS}remark> <{NS}Organ>"]),
        ]
        assert [f'<{NS}note> "restricted"'] in [each["annotations"] for each in found]
    for page in pages:
        check_named(page, [*page["annotations"], *page["axioms"]])


def test_get_entity_reads_at_once(axioms: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an entity's annotations and axioms are read at the same time, not one after the other."""
    names = ("read_entity_annotations", "read_entity_axioms")
    started = {name: anyio.Event() for name in names}

    def together(name: str) -> None:
        real = getattr(browl.mcp_tools, name)

        async def read(*args: Any) -> Any:
            started[name].set()
            with anyio.fail_after(10):
                for each in started.values():
                    await each.wait()
            return await real(*args)

        monkeypatch.setattr(browl.mcp_tools, name, read)

    for name in names:
        together(name)
    assert get(axioms, "get_entity", iri=f"{NS}Kidney")["annotation_total"] == 3


@pytest.mark.parametrize(
    ("tool", "arguments", "items"),
    [
        ("get_entity", {"iri": f"{NS}Kidney"}, lambda page: page["annotations"]),
        ("get_entity", {"iri": f"{NS}Kidney"}, lambda page: page["axioms"]),
        ("browse_hierarchy", {}, lambda page: page["nodes"]),
        ("browse_hierarchy", {"iri": f"{NS}Animal"}, lambda page: page["nodes"]),
        ("find_usages", {"iri": f"{NS}Animal"}, lambda page: page["usages"]),
        ("find_usages", {"iri": f"{NS}Animal", "subject": f"{NS}Dog"}, lambda page: page["usages"][0]["axioms"]),
        ("find_usages", {"iri": f"{NS}partOf", "subject": "none"}, lambda page: page["usages"][0]["axioms"]),
        ("list_individuals", {}, lambda page: page["individuals"]),
        ("search", {"query": "a"}, lambda page: page["results"]),
    ],
)
def test_paging(
    axioms: TestClient, tool: str, arguments: Mapping[str, object], items: Callable[[Any], list[Any]]
) -> None:
    """Check that each tool's pages have everything, once and in order, in each of its modes."""
    # One subject's usages are put on pages in one order, and each page's sorted in another (`browl.usage_axioms`).
    check_paging(axioms, tool, items, in_order="subject" not in arguments, **arguments)


def test_get_entity_one_generation(axioms: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that all of an entity's details are read by one job state, so from one generation."""
    states = []

    def recorded(name: str) -> None:
        real = getattr(browl.mcp_tools, name)

        async def read(request: Any, state: Any, iri: Any) -> Any:
            states.append(state)
            return await real(request, state, iri)

        monkeypatch.setattr(browl.mcp_tools, name, read)

    for name in ("read_header", "read_entity_annotations", "read_entity_axioms"):
        recorded(name)
    get(axioms, "get_entity", iri=f"{NS}Dog")
    assert len(states) == 3
    assert all(state is states[0] for state in states)


def test_find_usages(axioms: TestClient) -> None:
    """Check that usages are grouped by subject, a few of each, and that one subject's can be had whole."""
    iri = f"{NS}Animal"
    found = get(axioms, "find_usages", iri=iri, page_size=50)
    served = axioms.get(f"{API}/entity/usage", params={"iri": iri, "page_size": 50}).json()
    assert found["total"] == served["total"]
    assert found["usage_total"] == served["usages"] == sum(each["total"] for each in found["usages"])
    assert get(axioms, "find_usages", iri=iri, page_size=1)["usage_total"] == served["usages"]  # not the page's alone
    subjects = [None if each["subject"] is None else each["subject"]["iri"] for each in found["usages"]]
    assert subjects == [None if each["subject"] is None else each["subject"]["iri"] for each in served["items"]]
    assert [each["total"] for each in found["usages"]] == [each["usages"] for each in served["items"]]
    assert all(len(each["axioms"]) <= SUBJECT_AXIOMS for each in found["usages"])
    assert None in subjects
    check_named(found, [axiom for each in found["usages"] for axiom in each["axioms"]])
    for subject in (*[each for each in subjects if each is not None][:2], None):
        whole = get(axioms, "find_usages", iri=iri, subject=subject or "none", page_size=50)
        [group] = whole["usages"]
        assert (
            group["total"]
            == whole["total"]
            == whole["usage_total"]
            == found["usages"][subjects.index(subject)]["total"]
        )
        assert (group["subject"] or {"iri": None})["iri"] == subject
    assert get(axioms, "find_usages", iri=iri, subject="http://example.org/unused")["usages"] == []


def test_find_usages_more(axioms: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a subject whose usages are cut off is noted, with how to get the rest."""
    monkeypatch.setattr(browl.mcp_tools, "SUBJECT_AXIOMS", 1)
    found = get(axioms, "find_usages", iri=f"{NS}Animal", page_size=50)
    assert any(each["total"] > 1 for each in found["usages"])
    assert any("call find_usages with its iri as subject" in note for note in found["omissions_and_tips"])


def test_list_individuals(axioms: TestClient) -> None:
    """Check the lists of every individual, of those by name, and of a class's, against the JSON API's."""
    everyone = get(axioms, "list_individuals", page_size=100)
    served = axioms.get(f"{API}/individuals").json()
    assert [each["iri"] for each in everyone["individuals"]] == [each["iri"] for each in served["items"]]
    assert everyone["total"] == served["total"] > 1
    class_ = next(each["types"][0]["iri"] for each in everyone["individuals"] if each["types"])
    members = get(axioms, "list_individuals", class_iri=class_, query="x")
    of_class = axioms.get(f"{API}/class/individuals", params={"iri": class_}).json()
    assert [each["iri"] for each in members["individuals"]] == [each["iri"] for each in of_class["items"]]
    assert members["omissions_and_tips"] == ["query was ignored, as it can't be used with class_iri."]


ENTITIES = [
    *[(f"{SITE}/{name}", CLASS) for name in ("Heart", "Organ", "Lung", "pun")],
    (f"{SITE}/pun", OBJECT_PROPERTY),
    (f"{SITE}/rex", INDIVIDUAL),
]
NAMES: Mapping[str, tuple[str | None, str | None]] = {
    f"{SITE}/Heart": ("heart", "ex:Heart"),
    f"{SITE}/Organ": ("organ", None),
    f"{SITE}/Lung": ("lung", None),
}


@pytest.fixture
def organs(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app that serves `ENTITIES`, with a small hierarchy, names and CURIEs."""
    values = [(iri, LABEL, name, "en") for iri, (name, _) in NAMES.items() if name is not None]
    edges = [(f"{SITE}/{name}", SUB_CLASS, f"{SITE}/Organ") for name in ("Heart", "Lung", "pun")]
    with serving_entities(ENTITIES, names=NAMES, edges=edges, annotation_values=values) as client:
        yield client


@pytest.fixture
def varied(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app whose entities have what `organs`' don't.

    A class, `leaf`, has three parents, one of them deprecated, and another with two equivalents. Another, `kind`, has
    three instances, one of them deprecated. `leaf` has a broad synonym, "greenery", and the ontology is named "Onto".
    """
    parents = [f"{SITE}/{name}" for name in ("bush", "plant", "tree")]
    equivalents = [f"{SITE}/{name}" for name in ("herb", "shrub")]
    leaf, kind = f"{SITE}/leaf", f"{SITE}/kind"
    individuals = [f"{SITE}/{name}" for name in ("oak", "holm-oak", "pine")]
    iris = [*parents, *equivalents, leaf, kind, *individuals]
    names = {iri: (iri.rpartition("/")[2].replace("-", " "), None) for iri in iris}
    values: list[tuple[str, str, str, str | None]] = [(iri, LABEL, name, None) for iri, (name, _) in names.items()]
    edges = [(leaf, SUB_CLASS, parent) for parent in parents]
    edges += [(parents[0], EQUIVALENT, each) for each in equivalents]
    with serving_entities(
        [(iri, INDIVIDUAL if iri in individuals else CLASS) for iri in iris],
        names=names,
        edges=edges,
        types=[(iri, kind) for iri in individuals],
        deprecated=[parents[2], individuals[1]],
        annotation_values=[
            *values,
            (leaf, f"{OBO_IN_OWL}hasBroadSynonym", "greenery", None),
            (f"{SITE}/onto", LABEL, "Onto", None),
        ],
    ) as client:
        yield client


def test_search(organs: TestClient) -> None:
    """Check a search by name, by the start of one, by type and by CURIE, and what's said when nothing matches."""
    found = get(organs, "search", query="Heart")
    assert found["results"][0] == {
        "iri": f"{SITE}/Heart",
        "name": "heart",
        "url": f"{SITE}/Heart",
        "curie": "ex:Heart",
        "types": ["class"],
        "deprecated": False,
        "matched_by": "value",
        "value": "heart",
        "property": "rdfs:label",
        "exact": True,
    }
    assert [each["name"] for each in get(organs, "search", query="hea")["results"]] == ["heart"]
    assert get(organs, "search", query="hea", exact=True)["results"] == []
    assert get(organs, "search", query="heart", types=["object-property"])["results"] == []
    assert get(organs, "search", query="ex:Heart")["results"][0]["matched_by"] == "curie"
    nothing = get(organs, "search", query="kidney")
    assert (nothing["total"], nothing["next_page"]) == (0, None)
    [tip] = nothing["omissions_and_tips"]
    assert "Try a synonym" in tip


@pytest.mark.parametrize(
    ("query", "exact", "names"),
    [
        ("aortic valve", True, ["aortic valve"]),
        ("AÓRTIC valve", True, ["aortic valve"]),
        ("aortic val", True, []),
        ("aortic val", False, ["aortic valve", "left aortic valve"]),
        ("aortic valve", False, ["aortic valve", "left aortic valve"]),  # the whole name first
        ("aort valve", False, []),  # only the last word may be a part of one
        ("valve aortic", False, []),
        ("ortic", False, []),
        ("aortic-val", False, []),
        ("aortic  val", False, []),
        ("ex:0001", True, ["aortic valve"]),
        ("0001", True, []),
        ("0001", False, ["aortic valve"]),
        ("ex:000", False, ["aortic valve", "left aortic valve", "valve of the aortic root"]),
    ],
)
def test_search_exact(data_dir: Path, query: str, exact: bool, names: list[str]) -> None:
    """Check what a search finds with and without `exact`, as the argument's description says."""
    named = {
        f"{SITE}/0001": "aortic valve",
        f"{SITE}/0002": "left aortic valve",
        f"{SITE}/0003": "valve of the aortic root",
    }
    with serving_entities(
        [(iri, CLASS) for iri in named],
        names={iri: (name, None) for iri, name in named.items()},
        annotation_values=[(iri, LABEL, name, "en") for iri, name in named.items()],
    ) as client:
        assert [each["name"] for each in get(client, "search", query=query, exact=exact)["results"]] == names


def test_search_any_order(data_dir: Path) -> None:
    """Check that `any_order` finds the words in another order, and that a search that needs it says so, just then."""
    lobe = f"{SITE}/lobe"
    with serving_entities(
        [(lobe, CLASS)], names={lobe: ("lobe of lung", None)}, annotation_values=[(lobe, LABEL, "lobe of lung", "en")]
    ) as client:
        [found] = get(client, "search", query="lung lobe", any_order=True)["results"]
        assert (found["name"], found["exact"]) == ("lobe of lung", False)
        nothing = get(client, "search", query="lung lobe")
        assert nothing["results"] == []
        [tip] = nothing["omissions_and_tips"]
        assert "any_order=true" in tip
        too_many = " ".join(f"w{n}" for n in range(MAX_CHUNKS + 1))  # refused in any order
        for arguments in ({"query": "kidney"}, {"query": "lung kidney", "any_order": True}, {"query": too_many}):
            tips = get(client, "search", **arguments)["omissions_and_tips"]
            assert len(tips) == 1 and "any_order" not in tips[0]


@pytest.mark.parametrize("unavailable", [SearchBusyError(), SearchTooLongError()])
def test_search_unavailable(
    organs: TestClient, monkeypatch: pytest.MonkeyPatch, unavailable: SearchUnavailableError
) -> None:
    """Check that a search that can't be answered now says so, and to try again."""
    monkeypatch.setattr(organs.app.state.search, "search", fail_with(unavailable))
    assert str(unavailable) in error(organs, "search", query="wall heart", any_order=True)


def test_search_past_limit(data_dir: Path) -> None:
    """Check that `search` offers no page that it refuses, and says that there are more results, just if there are."""
    count = MAX_OFFSET + 11  # one more than pages of 10 can give
    names = {f"{SITE}/{number}": (f"part {number}", None) for number in range(count)}
    values = [(iri, LABEL, name, None) for iri, (name, _) in names.items()]
    with serving_entities([(iri, CLASS) for iri in names], names=names, annotation_values=values) as client:
        arguments = {"query": "part", "page_size": 10}
        last = MAX_OFFSET // 10 + 1
        before = get(client, "search", page=last - 1, **arguments)
        assert (before["next_page"], before["omissions_and_tips"]) == (last, [])
        found = get(client, "search", page=last, **arguments)
        assert (len(found["results"]), found["total"], found["next_page"]) == (10, count, None)
        [tip] = found["omissions_and_tips"]
        assert "no page after this one can be given" in tip and "narrow the search" in tip
        assert "Search can't page past" in error(client, "search", page=last + 1, **arguments)
        whole = get(client, "search", query="part", page_size=50, page=MAX_OFFSET // 50 + 1)
        assert (len(whole["results"]), whole["next_page"], whole["omissions_and_tips"]) == (11, None, [])


def test_search_total_not_exact(organs: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a search says whether it counted every result."""
    assert get(organs, "search", query="heart")["total_exact"] is True
    monkeypatch.setattr(browl.api_reads, "MAX_COUNT", 1)
    assert get(organs, "search", query="heart")["total_exact"] is False


def test_paging_derived(varied: TestClient) -> None:
    """Check the pages of what the test ontology has too little of: parents, and a class's individuals, or by name."""
    check_paging(varied, "browse_hierarchy", lambda page: page["nodes"], iri=f"{SITE}/leaf", direction="parents")
    check_paging(varied, "list_individuals", lambda page: page["individuals"], class_iri=f"{SITE}/kind")
    check_paging(varied, "list_individuals", lambda page: page["individuals"], query="oak")


def test_list_individuals_query(varied: TestClient) -> None:
    """Check that `query` leaves out the individuals that it doesn't match."""

    def names(**arguments: object) -> list[str]:
        return [each["name"] for each in get(varied, "list_individuals", **arguments)["individuals"]]

    assert names() == ["holm oak", "oak", "pine"]
    assert names(query="oak") == ["holm oak", "oak"]
    assert names(query="hol") == ["holm oak"]


def test_deprecated(varied: TestClient) -> None:
    """Check that every tool says which entities are deprecated, and that `deprecated` leaves out the others."""

    def flags(items: list[Any]) -> dict[str, bool]:
        return {each["name"]: each["deprecated"] for each in items}

    parents = get(varied, "browse_hierarchy", iri=f"{SITE}/leaf", direction="parents")["nodes"]
    assert flags(parents) == {"bush": False, "plant": False, "tree": True}
    individuals = get(varied, "list_individuals")["individuals"]
    assert flags(individuals) == {"holm oak": True, "oak": False, "pine": False}
    for name, deprecated in (("tree", True), ("plant", False)):
        assert get(varied, "get_entity", iri=f"{SITE}/{name}")["entity"]["deprecated"] is deprecated

    def searched(**arguments: object) -> dict[str, bool]:
        return flags(get(varied, "search", query="oak", **arguments)["results"])

    assert searched() == {"oak": False, "holm oak": True}
    assert searched(deprecated=False) == {"oak": False}
    assert searched(deprecated=True) == {"holm oak": True}

    def mentioned(**arguments: object) -> dict[str, bool]:
        found = get(varied, "find_mentions", text="A tree or a plant", **arguments)["mentions"]
        return flags([entity for each in found for entity in each["entities"]])

    assert mentioned() == {"tree": True, "plant": False}
    assert mentioned(deprecated=False) == {"plant": False}


def test_equivalents(varied: TestClient, axioms: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an entity's and a node's equivalents are given, or with many, the first, with a note."""

    def node() -> tuple[list[str], list[str]]:
        found = get(varied, "browse_hierarchy", iri=f"{SITE}/leaf", direction="parents")
        [bush] = [each for each in found["nodes"] if each["name"] == "bush"]
        return [each["name"] for each in bush["equivalents"]], found["omissions_and_tips"]

    def entity() -> tuple[list[str], list[str]]:
        found = get(axioms, "get_entity", iri=f"{NS}LivingThing")
        return [each["iri"].removeprefix(NS) for each in found["equivalents"]], found["omissions_and_tips"]

    assert node() == (["herb", "shrub"], [])
    assert entity() == (["Adult", "Vertebrate"], [])
    monkeypatch.setattr(browl.mcp_tools, "MAX_SHOWN_EQUIVALENTS", 1)
    note = "A class with more than 1 equivalent classes has only the first. Its page (url) has more."
    assert node() == (["herb"], [note])
    assert entity() == (["Adult"], [note])


def test_find_mentions_options(varied: TestClient) -> None:
    """Check that broad synonyms, and the ontology itself, are found just if asked for, and how names fit."""

    def confidences(**arguments: object) -> dict[str, str]:
        found = get(varied, "find_mentions", text="Onto has a leaf in its greenery", **arguments)["mentions"]
        return {each["text"]: each["entities"][0]["confidence"] for each in found}

    assert confidences() == {"leaf": "exact"}
    assert confidences(low_confidence=True) == {"leaf": "exact", "greenery": "low"}
    assert confidences(types=["ontology", "class"]) == {"Onto": "exact", "leaf": "exact"}


def test_browse_hierarchy(organs: TestClient) -> None:
    """Check the roots, children and parents, over pages, each with its counts and absolute URL."""
    roots = get(organs, "browse_hierarchy")
    assert (roots["shown"], [each["name"] for each in roots["nodes"]]) == ("roots", ["organ"])
    [organ] = roots["nodes"]
    assert (organ["children"], organ["descendants"], organ["url"]) == (3, 3, f"{SITE}/Organ")
    first = get(organs, "browse_hierarchy", iri=organ["iri"], page_size=2)
    second = get(organs, "browse_hierarchy", iri=organ["iri"], page_size=2, page=2)
    assert (first["shown"], first["total"], first["next_page"], second["next_page"]) == ("children", 3, 2, None)
    children = [each["iri"] for page in (first, second) for each in page["nodes"]]
    assert sorted(children) == [f"{SITE}/{name}" for name in ("Heart", "Lung", "pun")]
    parents = get(organs, "browse_hierarchy", iri=f"{SITE}/Heart", direction="parents")
    assert (parents["shown"], [each["iri"] for each in parents["nodes"]]) == ("parents", [organ["iri"]])
    assert get(organs, "browse_hierarchy", iri=organ["iri"], direction="parents")["nodes"] == []
    noted = get(organs, "browse_hierarchy", direction="parents", hierarchy="object-properties")
    assert [each["iri"] for each in noted["nodes"]] == [f"{SITE}/pun"]
    assert "direction was ignored" in noted["omissions_and_tips"][0]


def test_punned(organs: TestClient) -> None:
    """Check an IRI that's a class and a property: its types are both given, and a hierarchy must be chosen."""
    iri = f"{SITE}/pun"
    [found] = get(organs, "search", query=iri)["results"]
    assert found["types"] == ["class", "object-property"]
    assert "choose one with hierarchy=: classes, object-properties." in error(organs, "browse_hierarchy", iri=iri)
    assert get(organs, "browse_hierarchy", iri=iri, hierarchy="object-properties")["nodes"] == []
    parents = get(organs, "browse_hierarchy", iri=iri, hierarchy="classes", direction="parents")
    assert [each["iri"] for each in parents["nodes"]] == [f"{SITE}/Organ"]


def test_find_mentions(organs: TestClient) -> None:
    """Check a text's mentions: the same words together, with where they are, and how many are given."""
    text = "A heart and a lung; the heart, ex:Heart."
    found = get(organs, "find_mentions", text=text)
    assert [(each["text"], each["offsets"], each["matched_by"]) for each in found["mentions"]] == [
        ("heart", [2, 24], "name"),
        ("lung", [14], "name"),
        ("ex:Heart", [31], "curie"),
    ]
    heart, _, curie = found["mentions"]
    assert heart["entities"] == [
        {
            "iri": f"{SITE}/Heart",
            "name": "heart",
            "url": f"{SITE}/Heart",
            "curie": "ex:Heart",
            "types": ["class"],
            "deprecated": False,
            "confidence": "exact",
        }
    ]
    assert curie["entities"][0]["confidence"] is None
    assert (found["next_offset"], found["omissions_and_tips"]) == (None, [])
    cut = get(organs, "find_mentions", text=text, max_mentions=2)
    assert ([each["text"] for each in cut["mentions"]], cut["next_offset"]) == (["heart", "lung"], 24)
    assert "from character 24 on" in cut["omissions_and_tips"][0]
    rest = get(organs, "find_mentions", text=text[24:])
    assert [each["text"] for each in rest["mentions"]] == ["heart", "ex:Heart"]
    assert get(organs, "find_mentions", text=text, types=["named-individual"])["mentions"] == []


def test_find_mentions_busy(organs: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that long texts take turns with the JSON API's, and that a model is told if the wait is too long."""
    monkeypatch.setattr(browl.api_mentions, "LOOKUP_WAIT_S", 0.01)
    monkeypatch.setattr(browl.api_mentions, "UNQUEUED_CHARS", 1)
    limiter: anyio.CapacityLimiter = organs.app.state.api_mention_lookups
    holder = object()
    organs.call(limiter.acquire_on_behalf_of, holder)
    try:
        assert "busy with other long texts. Try again shortly." in error(organs, "find_mentions", text="heart")
    finally:
        organs.call(limiter.release_on_behalf_of, holder)
    assert get(organs, "find_mentions", text="heart")["mentions"]


def test_links_elsewhere_relative(organs: TestClient) -> None:
    """Check that the tools' absolute links change none of the JSON API's or the pages', cached ones included."""
    params = {"iri": f"{SITE}/Heart"}
    before = organs.get(f"{API}/entity", params=params).json()
    assert get(organs, "search", query="heart")["results"][0]["url"] == f"{SITE}/Heart"
    assert organs.get(f"{API}/entity", params=params).json() == before
    assert before["href"] == "/Heart"


def test_cut_short(axioms: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that long texts and lists of annotations are cut short, with a note of where to get them whole."""
    assert (MAX_TEXT_CHARS, MAX_SHOWN_ANNOTATIONS) == (2_000, 10)
    whole = get(axioms, "get_entity", iri=f"{NS}Kidney")
    monkeypatch.setattr(browl.mcp_tools, "MAX_SHOWN_ANNOTATIONS", 1)
    found = get(axioms, "get_entity", iri=f"{NS}Kidney")
    assert [each["annotations"] for each in found["annotations"]] == [
        each["annotations"][:1] for each in whole["annotations"]
    ]
    [note] = found["omissions_and_tips"]
    assert "more than 1 annotations of its own has only the first" in note and f"{SITE}{API}/docs" in note
    monkeypatch.setattr(browl.mcp_tools, "MAX_TEXT_CHARS", 10)
    found = get(axioms, "get_entity", iri=f"{NS}Dog")
    assert all(len(each["axiom"]) <= 10 for each in found["axioms"])
    [note] = found["omissions_and_tips"]
    assert "is cut short" in note and f"{SITE}{API}/docs" in note


@pytest.mark.parametrize("why", LeftOut)
def test_annotations_left_out(axioms: TestClient, monkeypatch: pytest.MonkeyPatch, why: LeftOut) -> None:
    """Check that a result says that annotations' or axioms' own annotations couldn't be given."""

    def leave_out(name: str) -> None:
        real = getattr(browl.mcp_tools, name)

        async def read(*args: Any) -> Any:
            return (await real(*args)).model_copy(update={"annotations_left_out": why})

        monkeypatch.setattr(browl.mcp_tools, name, read)

    for name in ("read_entity_annotations", "read_entity_axioms", "read_usage_page", "read_subject_usage_page"):
        leave_out(name)
    assert get(axioms, "get_entity", iri=f"{NS}Kidney")["omissions_and_tips"] == [
        "The annotations' own annotations, such as their sources, couldn't be given.",
        "The axioms' annotations, such as their sources, couldn't be given.",
    ]
    for arguments in ({}, {"subject": f"{NS}Dog"}):
        [note] = get(axioms, "find_usages", iri=f"{NS}Animal", **arguments)["omissions_and_tips"]
        assert "The axioms' annotations couldn't be given" in note


def lose(monkeypatch: pytest.MonkeyPatch, panel: str, too_many: bool) -> None:
    """Have an entity's annotations or axioms not be given: because there are too many, or reading them failed."""

    async def annotations(*args: Any) -> Any:
        return browl.api_models.AnnotationsPanel(groups=None, too_many=too_many, entities={})

    async def axioms(request: Any, state: Any, iri: Any) -> Any:
        return browl.api_models.EntityAxioms(iri=iri, sections=None, too_many=too_many, entities={})

    monkeypatch.setattr(browl.mcp_tools, f"read_entity_{panel}", {"annotations": annotations, "axioms": axioms}[panel])


@pytest.mark.parametrize("too_many", [True, False])
@pytest.mark.parametrize("number", [1, 2, 3, 4])  # the last is past what the other panel has
@pytest.mark.parametrize(("lost", "kept"), [("annotations", "axioms"), ("axioms", "annotations")])
def test_panel_missing(
    axioms: TestClient, monkeypatch: pytest.MonkeyPatch, lost: str, kept: str, number: int, too_many: bool
) -> None:
    """Check that where annotations or axioms can't be given, the others are, on any page, and what a model is told.

    To try again, if reading them failed, but not if there are too many.
    """
    whole = get(axioms, "get_entity", iri=f"{NS}Kidney")
    lose(monkeypatch, lost, too_many)
    found = get(axioms, "get_entity", iri=f"{NS}Kidney", page=number, page_size=1)
    assert found[kept] == whole[kept][number - 1 : number]
    assert (found[lost], found[f"{lost.removesuffix('s')}_total"]) == ([], None)
    assert (found["total"], found[f"{kept.removesuffix('s')}_total"]) == (3, 3)
    assert found["next_page"] == (number + 1 if number < 3 else None)
    note, *others = found["omissions_and_tips"]
    if too_many:
        assert note == f"The {lost} aren't given: there are too many."
        assert not any(f"again with page={number}." in each or "temporary" in each for each in others)
    else:
        assert f"The {lost} couldn't be read, because of a temporary problem on the site." in note
        assert "this page is incomplete, and there may be more pages" in note
        assert f"call get_entity again with page={number}." in note


@pytest.mark.parametrize("too_many", [True, False])
def test_panels_missing(axioms: TestClient, monkeypatch: pytest.MonkeyPatch, too_many: bool) -> None:
    """Check that where neither annotations nor axioms can be given, a result says so, not that there are none."""
    for panel in ("annotations", "axioms"):
        lose(monkeypatch, panel, too_many)
    found = get(axioms, "get_entity", iri=f"{NS}Kidney", page=2)
    totals = [found[name] for name in ("annotation_total", "axiom_total", "total", "next_page")]
    assert totals == [None, None, 0, None]
    why = "there are too many" if too_many else "call get_entity again with page=2"
    assert [why in note for note in found["omissions_and_tips"][:2]] == [True, True]


# The tools' definitions, and the page.


def test_definitions(client: TestClient) -> None:
    """Check that every tool is marked read-only, and that it and each of its arguments and results are described."""
    for tool in tools_of(client):
        assert tool.annotations is not None
        assert (tool.annotations.read_only_hint, tool.annotations.destructive_hint) == (True, False)
        assert tool.title and tool.description
        assert tool.description == inspect.getdoc(getattr(browl.mcp_tools, tool.name))  # without its indentation
        assert "context" not in tool.input_schema.get("properties", {})
        for name, argument in tool.input_schema.get("properties", {}).items():
            assert argument.get("description"), (tool.name, name)
        assert tool.output_schema is not None
        definitions = tool.output_schema.get("$defs", {})
        for schema in (tool.output_schema, *definitions.values()):
            for name, field in schema.get("properties", {}).items():
                assert field.get("description") or "$ref" in field, (tool.name, name)


def test_descriptions_name_own_fields(client: TestClient) -> None:
    """Check that where a tool's descriptions name some tool's field or argument, in backticks, it has that itself."""

    def names(tool: Tool, keyword: str) -> set[str]:
        schemas = (tool.input_schema, tool.output_schema or {})
        parts = [part for each in schemas for part in (each, *each.get("$defs", {}).values())]
        return {name for part in parts for name in part.get(keyword, ())}

    tools = tools_of(client)
    fields = set().union(*(names(tool, "properties") for tool in tools))
    for tool in tools:
        named = set(re.findall(r"`(\w+)`", json.dumps([tool.description, tool.input_schema, tool.output_schema])))
        # Nor any class of browl's, which only its developers know.
        assert not [name for name in named if hasattr(browl.api_models, name)], tool.name
        # It may also name a value of its own that's another tool's field, such as `exact`.
        assert named & fields <= names(tool, "properties") | names(tool, "enum"), tool.name


def test_examples_valid(client: TestClient) -> None:
    """Check that every tool's example fits its input schema, and has only arguments that the tool takes."""
    examples = {tool.name: tool.example for tool in TOOLS}
    for tool in tools_of(client):
        jsonschema.validate(examples[tool.name], tool.input_schema)
        assert examples[tool.name].keys() <= tool.input_schema.get("properties", {}).keys()


def content(client: TestClient, path: str = PAGE) -> tuple[str, dict[str, str | None], Elements]:
    """Return a page's text, spaces collapsed, its links by their text, and its elements."""
    response = client.get(path)
    assert response.status_code == 200
    elements = Elements(response.text)
    [main] = elements.tagged("main")
    links = {each.words: each.attrs["href"] for each in elements.tagged("a") if elements.in_main(each)}
    return main.words, links, elements


def test_page_matches_tools_list(client: TestClient) -> None:
    """Check that the page lists every tool that `tools/list` gives, with its description, arguments and example."""
    text, _, elements = content(client)
    tools = tools_of(client)
    assert [each.words for each in elements.tagged("h2")] == [tool.name for tool in tools]
    examples = {tool.name: tool.example for tool in TOOLS}
    for tool in tools:
        part = text.partition(f"{tool.name} {tool.title}.")[2]
        assert " ".join((tool.description or "").split()) in part
        for name, argument in tool.input_schema.get("properties", {}).items():
            assert re.search(rf"\b{name} \([^)]+\): {re.escape(argument['description'])}", part), (tool.name, name)
        if examples[tool.name]:
            assert json.dumps(examples[tool.name]) in part


def test_page_results(client: TestClient) -> None:
    """Check that the page gives every field of every tool's result, nested as the schema has them, and its type."""
    _, _, elements = content(client)
    shown = [each.words for each in elements.tagged("li") if elements.in_main(each)]
    for tool in tools_of(client):
        assert tool.output_schema is not None
        for schema in (tool.output_schema, *tool.output_schema.get("$defs", {}).values()):
            for name, field in schema.get("properties", {}).items():
                description = " ".join(field["description"].replace("`", "").split())
                pattern = re.compile(rf"{name} \([^)]+\): {re.escape(description)}")
                assert any(pattern.match(each) for each in shown), (tool.name, name)
    text = " ".join(shown)
    assert "next_page (integer or null): The next page's number" in text
    assert "matched_by (string): What matched:" in text and "or a value. One of value, curie, iri." in text
    assert "entity_counts (object of integer): How many" in text and "by type. Its keys are among class," in text
    [usages] = [each for each in shown if each.startswith("usages (list of object): The usages, by subject.")]
    assert "subject (object or null):" in usages and "axiom (string):" in usages  # two levels down


def test_page_arguments(client: TestClient) -> None:
    """Check how the page gives arguments' types, defaults and choices."""
    text, _, _ = content(client)
    assert "query (string, required):" in text
    assert "page_size (integer, default 10):" in text
    assert "One of none" not in text  # find_usages' subject takes any IRI too
    assert "types (list of string, optional): Find only entities of these types. One of ontology, class," in text
    assert 'direction (string, default "children"):' in text
    assert "One of children, parents." in text


def test_page_public(secured: TestClient) -> None:
    """Check that the page is open to all, says which tool needs no token, and is linked where the docs say."""
    text, links, _ = content(secured)
    assert f"at {SITE}{MCP}." in text
    assert text.count("Needs no sign-in or token.") == 1
    assert "The examples are from Uberon" in text
    assert links["API access"] == "/_browl/api-access"
    assert content(secured, "/_browl/api-access")[1]["The tools they use"] == PAGE
    schema = secured.get(f"{API}/openapi.json").json()
    assert f"[MCP tools]({SITE}{PAGE})" in schema["info"]["description"]


def test_not_in_swagger(client: TestClient) -> None:
    """Check that neither the endpoint nor its page is in the API's docs, or the admin's."""
    for docs in (f"{API}/openapi.json", "/_browl/admin/openapi.json"):
        assert not any("mcp" in path for path in client.get(docs).json()["paths"])


@pytest.mark.parametrize("auth", [True, False])
def test_access_page(data_dir: Path, auth: bool) -> None:
    """Check that the API access page gives the endpoint's address and an example, with a token if one is needed."""
    with serving(AUTH_ON if auth else {}) as client:
        text, _, _ = content(client, "/_browl/api-access")
    command = f'claude mcp add --scope user --transport http ontology "{SITE}{MCP}"'
    assert (f'{command} --header "Authorization: Bearer browl_…"' in text) == auth
    assert command in text
    assert ("Use a read-only token" in text) == auth
    assert "Sign in:" not in text  # which a site without encryption doesn't offer

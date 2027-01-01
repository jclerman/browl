"""Tests for connecting AI assistants by signing in (P-92; U-63; DESIGN.md §2.11)."""

import ast
import asyncio
import base64
import hashlib
import json
import re
import socket
import sqlite3
import ssl
import threading
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import anyio
import httpcore2
import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from starlette.types import Message

import browl
import browl.connections
import browl.oauth
import browl.oauth_clients
import browl.owned_access
from browl.accounts import NotAllowedError
from browl.api_mentions import max_body_bytes
from browl.api_tokens import is_token
from browl.auth import SESSION_COOKIE
from browl.connections import (
    ACCESS_PREFIX,
    ACCESS_TOKEN_LIFETIME,
    CODE_LIFETIME,
    CODE_PREFIX,
    CONNECTION_IDLE_LIFETIME,
    REFRESH_PREFIX,
    Connection,
    ConnectionStore,
    Grant,
    InvalidTokenError,
    Tokens,
)
from browl.enums import Role, TokenType
from browl.jobs import STATE_DB
from browl.mcp_endpoint import instructions
from browl.mcp_tools import TOOLS
from browl.oauth import MAX_REQUEST_CHARS
from browl.oauth_clients import (
    FETCHES_PER_ACCOUNT,
    FETCHES_PER_MINUTE,
    MAX_DOCUMENT_BYTES,
    ClientError,
    Clients,
    check_client_id,
    fetch_document,
    parse_document,
)
from browl.pages import CONTENT_SECURITY_POLICY
from tests.helpers import (
    AUTH_ON,
    SEED_ADMIN,
    WAIT_S,
    StaticServer,
    TestClient,
    load_onto,
    make_app,
    session_cookie,
    until,
)

pytestmark = pytest.mark.anyio

SITE = "https://example.org"
MCP = "/_browl/mcp"
AUTHORIZE = "/_browl/oauth/authorize"
TOKEN = "/_browl/oauth/token"
TOKENS_PAGE = "/_browl/admin/tokens"
RESOURCE_METADATA = f"{SITE}/.well-known/oauth-protected-resource{MCP}"
USER, OTHER, VISITOR = "user@example.org", "other@example.org", "visitor@example.org"
CODE_CLIENT = "https://claude.ai/oauth/claude-code-client-metadata"
CHAT_CLIENT = "https://chatgpt.com/oauth/client.json"
WEB_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
VERIFIER = "v" * 43
LOCAL_REDIRECT = "http://localhost:53123/callback"
DOCUMENTS: Mapping[str, dict[str, object]] = {
    CODE_CLIENT: {
        "client_id": CODE_CLIENT,
        "client_name": "Trusted <b>name</b>",
        "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
        "token_endpoint_auth_method": "none",
    },
    CHAT_CLIENT: {
        "client_id": CHAT_CLIENT,
        "redirect_uris": [WEB_REDIRECT],
        "token_endpoint_auth_method": "private_key_jwt",
        "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
    },
}
"""What Claude Code and ChatGPT publish, in part."""


class Site:
    """An app with sign-in on, and what an assistant and a user's browser do with it.

    Attributes:
        client: A client of the app, which doesn't follow redirects.
        data_dir: Its `DATA_DIR`.
        fetched: The documents fetched.
    """

    def __init__(self, client: TestClient, data_dir: Path) -> None:
        """Give the app its users, and the documents of `DOCUMENTS`."""
        self.client = client
        self.data_dir = data_dir
        self.fetched: list[str] = []
        client.app.state.oauth_clients = Clients(self._fetch)
        for email in (USER, OTHER):
            client.app.state.accounts.add(email, Role.USER, SEED_ADMIN, datetime.now(UTC))

    async def _fetch(self, client_id: str) -> bytes:
        self.fetched.append(client_id)
        return json.dumps(DOCUMENTS.get(client_id)).encode()

    @property
    def store(self) -> ConnectionStore:
        """Return the app's connections."""
        store: ConnectionStore = self.client.app.state.connections
        return store

    def sign_in(self, account: str | None) -> None:
        """Have the browser be signed in as an account, or as none."""
        self.client.cookies.clear()
        if account is not None:
            self.client.cookies.set(SESSION_COOKIE, session_cookie(self.data_dir, account))

    def ask(self, **changes: str | None) -> str:
        """Return the URL an assistant opens in the browser, with parameters changed, or left out if None."""
        challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
        query = {
            "response_type": "code",
            "client_id": CODE_CLIENT,
            "redirect_uri": LOCAL_REDIRECT,
            "state": "a state&",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": f"{SITE}{MCP}",
        } | changes
        return f"{AUTHORIZE}?{urlencode({name: value for name, value in query.items() if value is not None})}"

    def decide(self, url: str, decision: str, account: str, **headers: str) -> httpx2.Response:
        """Submit the approval page's form."""
        return self.client.post(url, data={"decision": decision, "account": account}, headers=headers)

    def code(self, account: str = USER, **changes: str | None) -> str:
        """Have an account approve an assistant, and return the code that it gets."""
        self.sign_in(account)
        response = self.decide(self.ask(**changes), "approve", account)
        assert response.status_code == 303, response.text
        [code] = returned(response)["code"]
        self.sign_in(None)
        return code

    def exchange(self, code: str, /, **changes: str) -> httpx2.Response:
        """Return the answer to an assistant that exchanges a code."""
        return self.client.post(
            TOKEN,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LOCAL_REDIRECT,
                "client_id": CODE_CLIENT,
                "code_verifier": VERIFIER,
                "resource": f"{SITE}{MCP}",
            }
            | changes,
        )

    def connect(self, account: str = USER) -> dict[str, Any]:
        """Connect an assistant to an account, and return the token route's answer."""
        response = self.exchange(self.code(account))
        assert response.status_code == 200, response.text
        answer: dict[str, Any] = response.json()
        return answer

    def refresh(self, refresh_token: str, **changes: str) -> httpx2.Response:
        """Return the answer to an assistant that asks for new tokens."""
        data = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CODE_CLIENT}
        return self.client.post(TOKEN, data=data | changes)

    def call(self, token: str | None = None, tool: str = "search", body: Any = None) -> httpx2.Response:
        """Return the MCP endpoint's answer to a tool call."""
        arguments = {"query": "x"} if tool == "search" else {}
        call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post(MCP, json=call if body is None else body, headers=headers)

    def works(self, token: str) -> bool:
        """Return whether a token lets an assistant call a tool; if not, it must get a 401."""
        response = self.call(token)
        if response.status_code == 200:
            assert "isError" not in response.json()["result"] or not response.json()["result"]["isError"]
            return True
        assert response.status_code == 401
        return False


def returned(response: httpx2.Response) -> dict[str, list[str]]:
    """Return the parameters that a redirect takes back to the assistant."""
    return parse_qs(urlsplit(response.headers["Location"]).query)


@pytest.fixture
def site(data_dir: Path) -> Iterator[Site]:
    """Yield an https site with an ontology, two users, and sign-in on."""
    app = make_app(settings=AUTH_ON | {"BASE_URL": f"{SITE}/"})
    with TestClient(app, base_url=SITE, follow_redirects=False) as client:
        load_onto(client)
        yield Site(client, data_dir)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[timedelta]:
    """Return a list whose one item, which a test may replace, is how far ahead the OAuth code's clock is."""
    ahead = [timedelta()]

    monkeypatch.setattr(browl.oauth, "datetime", SimpleNamespace(now=lambda tz: datetime.now(tz) + ahead[0]))
    return ahead


# Finding out how to sign in.


def test_metadata(site: Site) -> None:
    """Check that an assistant can find out how to sign in without calling a tool, and what Claude looks for."""
    resource = site.client.get(f"/.well-known/oauth-protected-resource{MCP}")
    assert resource.status_code == 200
    assert resource.json() == site.client.get("/.well-known/oauth-protected-resource").json()
    assert resource.json()["resource"] == f"{SITE}{MCP}"
    [issuer] = resource.json()["authorization_servers"]
    assert issuer == SITE
    server = site.client.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == issuer
    assert server["authorization_endpoint"] == f"{SITE}{AUTHORIZE}"
    assert server["token_endpoint"] == f"{SITE}{TOKEN}"
    assert server["client_id_metadata_document_supported"] is True
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["authorization_response_iss_parameter_supported"] is True
    assert "registration_endpoint" not in server
    assert site.client.get("/.well-known/other").status_code == 404


@pytest.mark.parametrize("path", ["/onto", "/a%20b/%C3%A9", "/%7Bx%7D/c+d.%7Bx%7D"])
def test_metadata_under_path(data_dir: Path, path: str) -> None:
    """Check the metadata's addresses for a `BASE_URL` with a path: the path comes last, whatever the root path.

    They work if it has percent-escapes, or what a route's path would take for a parameter or a pattern.
    """
    app = make_app(settings=AUTH_ON | {"BASE_URL": f"{SITE}{path}/"})
    with TestClient(app, base_url=SITE, root_path=unquote(path)) as client:
        resource = client.get(f"/.well-known/oauth-protected-resource{path}{MCP}").json()
        assert resource["resource"] == f"{SITE}{path}{MCP}"
        assert resource["authorization_servers"] == [f"{SITE}{path}"]
        server = client.get(f"/.well-known/oauth-authorization-server{path}").json()
        assert server["issuer"] == f"{SITE}{path}"
        assert server["authorization_endpoint"] == f"{SITE}{path}{AUTHORIZE}"
        assert client.get("/.well-known/oauth-authorization-server/other").status_code != 200


def test_advice(site: Site) -> None:
    """Check that assistants are told that the user can sign in now, in the instructions and when a call is refused.

    What's said suits whatever client the assistant runs in, so it names none, nor a command of one's.
    """
    refusal = site.call().json()["result"]["content"][0]["text"]
    for text in (instructions(site.client.app), refusal):
        assert "the user can sign in now" in text and "Work out which client you're running in" in text
        assert "Mention an API token only if that client can't sign in" in text
        assert not re.search(r"claude|chatgpt|openai|codex|gemini|cursor|grok|vs code| /\w", text, re.IGNORECASE)


@pytest.mark.parametrize("depth", [300, 100_000])
def test_deep_nesting(site: Site, depth: int) -> None:
    """Check that a request nested too deeply to parse, which anyone can send, is refused, and calls no tool."""
    nested = "[" * depth + "]" * depth
    call = f'{{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {{"name": "search", "x": {nested}}}}}'
    for body in (nested, call):
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        response = site.client.post(MCP, content=body, headers=headers)
        assert response.status_code == 400 and "result" not in response.json()


def test_challenge(site: Site) -> None:
    """Check the 401 that starts sign-in: the header for Claude, and the same in a tool's error for ChatGPT."""
    response = site.call()
    assert response.status_code == 401
    header = response.headers["WWW-Authenticate"]
    assert header.startswith("Bearer ")
    assert f'resource_metadata="{RESOURCE_METADATA}"' in header and 'scope="ontology:read"' in header
    body = response.json()
    assert body["id"] == 7 and body["result"]["isError"] is True
    assert body["result"]["_meta"] == {"mcp/www_authenticate": [header]}
    assert f"{SITE}/_browl/api-access" in body["result"]["content"][0]["text"]
    listed = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    assert site.call(body=[listed, {"method": "tools/call", "params": {"name": "search"}}]).status_code == 401
    assert site.call(tool="ontology_info").status_code == 200
    tools = site.call(body=listed).json()["result"]["tools"]
    schemes = {tool["name"]: tool["_meta"]["securitySchemes"] for tool in tools}
    oauth2 = [{"type": "oauth2", "scopes": ["ontology:read"]}]
    assert schemes == {tool.name: [{"type": "noauth"}] if tool.open else oauth2 for tool in TOOLS}


@pytest.mark.parametrize(
    "settings", [{"BASE_URL": f"{SITE}/"}, AUTH_ON | {"BASE_URL": "http://example.org/"}], ids=["open", "http"]
)
def test_not_offered(data_dir: Path, settings: Mapping[str, object]) -> None:
    """Check that no sign-in is offered where no access is needed, even over https, nor on a site without encryption."""
    needed = "SEED_ADMINS" in settings
    with TestClient(make_app(settings=settings), follow_redirects=False) as client:
        load_onto(client)
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server", AUTHORIZE):
            assert client.get(path).status_code == 404
        response = Site(client, data_dir).call() if needed else client.get("/_browl/api-access")
        assert response.status_code == (401 if needed else 200)
        assert "resource_metadata" not in response.headers.get("WWW-Authenticate", "")


# A request's body, as it arrives.


def rpc(tool: str, **arguments: object) -> bytes:
    """Return the body of a tool call."""
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return json.dumps(call).encode()


def send_in_pieces(site: Site, pieces: list[bytes], ended: bool = True) -> tuple[int, bytes, int]:
    """Send the MCP endpoint a body in pieces, as a server hands them to the app; the test client joins them.

    Args:
        site: The site.
        pieces: The pieces.
        ended: Whether the last piece says that it is.

    Returns:
        The answer's status and body, and how many pieces were read.
    """
    sent: list[Message] = []
    waiting = [
        {"type": "http.request", "body": piece, "more_body": not ended or number < len(pieces)}
        for number, piece in enumerate(pieces, 1)
    ]
    headers = {
        "host": "example.org",
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": MCP,
        "raw_path": MCP.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
        "client": ("203.0.113.1", 1),
        "server": ("example.org", 443),
        "state": {},
    }

    async def receive() -> Message:
        return waiting.pop(0) if waiting else {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    assert site.client.portal is not None
    site.client.portal.call(site.client.app, scope, receive, send)
    body = b"".join(message.get("body", b"") for message in sent)
    return sent[0]["status"], body, len(pieces) - len(waiting)


def test_body_in_pieces(site: Site) -> None:
    """Check that a call is recognized, and passed on whole, when its body arrives in pieces."""

    def pieces(body: bytes) -> list[bytes]:
        return [body[start : start + 20] for start in range(0, len(body), 20)]

    assert send_in_pieces(site, pieces(rpc("search", query="x")))[0] == 401
    status, body, _ = send_in_pieces(site, pieces(rpc("ontology_info")))
    assert status == 200 and "structuredContent" in json.loads(body)["result"]


def test_body_too_large(site: Site) -> None:
    """Check that no more than the most a request may hold is read of one that's larger, whoever sends it."""
    limit = max_body_bytes(site.client.app.state.settings.mentions_max_chars)
    status, _, read = send_in_pieces(site, [b" " * (limit // 4 + 1)] * 40, ended=False)
    assert status == 413 and read <= 5


# Approving.


def test_flow(site: Site) -> None:
    """Check the whole flow: nothing is granted until the user approves, and then the tools work."""
    url = site.ask()
    site.sign_in(None)
    response = site.client.get(url)
    assert response.status_code == 303
    sign_in = urlsplit(response.headers["Location"])
    assert sign_in.path == "/_browl/admin/sign-in"
    assert parse_qs(sign_in.query)["next"] == [url]
    assert site.fetched == []
    site.sign_in(USER)
    page = site.client.get(url)
    assert page.status_code == 200
    assert "claude.ai" in page.text and "localhost" in page.text and USER in page.text and "read-only" in page.text
    assert "Trusted" not in page.text  # the name it gives itself
    assert page.headers["X-Frame-Options"] == "DENY"
    policy = page.headers["Content-Security-Policy"]
    assert policy == CONTENT_SECURITY_POLICY.replace("; form-action 'self'", "") != CONTENT_SECURITY_POLICY
    assert site.store.visible_to(USER, datetime.now(UTC)) == []
    response = site.decide(url, "approve", USER)
    assert response.headers["Location"].startswith(f"{LOCAL_REDIRECT}?")
    back = returned(response)
    assert (back["state"], back["iss"]) == (["a state&"], [SITE])
    answer = site.exchange(back["code"][0])
    assert answer.headers["Cache-Control"] == "no-store"
    tokens = answer.json()
    assert (tokens["token_type"], tokens["expires_in"], tokens["scope"]) == ("Bearer", 3600, "ontology:read")
    site.sign_in(None)
    assert site.works(tokens["access_token"])
    assert site.fetched == [CODE_CLIENT]


def test_no_ontology(data_dir: Path) -> None:
    """Check that an assistant can find out how to sign in, connect and refresh while the site has no ontology."""
    app = make_app(settings=AUTH_ON | {"BASE_URL": f"{SITE}/"})
    with TestClient(app, base_url=SITE, follow_redirects=False) as client:
        assert client.get("/onto").status_code == 503
        site = Site(client, data_dir)
        for path in (f"/.well-known/oauth-protected-resource{MCP}", "/.well-known/oauth-authorization-server"):
            assert client.get(path).status_code == 200
        assert site.refresh(site.connect()["refresh_token"]).status_code == 200


def test_chatgpt_document(site: Site) -> None:
    """Check that ChatGPT's document is taken, whose older field alone would rule out a client without a secret."""
    code = site.code(client_id=CHAT_CLIENT, redirect_uri=WEB_REDIRECT)
    assert site.exchange(code, client_id=CHAT_CLIENT, redirect_uri=WEB_REDIRECT).status_code == 200


def test_cancel(site: Site) -> None:
    """Check that refusing sends the browser back with `access_denied`, and grants nothing."""
    site.sign_in(USER)
    response = site.decide(site.ask(), "cancel", USER)
    assert response.status_code == 303
    back = returned(response)
    assert (back["error"], back["state"], back["iss"]) == (["access_denied"], ["a state&"], [SITE])
    assert "code" not in back


def test_approval_protected(site: Site) -> None:
    """Check that another site's page can't approve, nor a page that named another account than the one signed in."""
    site.sign_in(USER)
    for origin in ("cross-site", "same-site"):
        assert site.decide(site.ask(), "approve", USER, **{"Sec-Fetch-Site": origin}).status_code == 403
    again = site.decide(site.ask(), "approve", OTHER)
    assert again.status_code == 200 and USER in again.text
    assert site.client.post(site.ask()).status_code == 200
    form = {"decision": "approve", "account": USER}
    by_get = site.client.request("GET", site.ask(), data=form)
    assert by_get.status_code == 200 and "Approve" in by_get.text


def test_session_ended(site: Site) -> None:
    """Check that approving after the session ended leads to signing in, then back to the assistant's request."""
    url = site.ask()
    site.sign_in(None)
    response = site.decide(url, "approve", USER)
    assert response.status_code == 303
    sign_in = urlsplit(response.headers["Location"])
    assert (sign_in.path, parse_qs(sign_in.query)["next"]) == ("/_browl/admin/sign-in", [url])
    token, _ = site.client.app.state.api_tokens.create(USER, "app", TokenType.READ_ONLY, datetime.now(UTC))
    assert site.decide(url, "approve", USER, Authorization=f"Bearer {token}").status_code == 403


def test_approval_links_tokens(site: Site) -> None:
    """Check that the approval page sends a user or an admin to the API section to disconnect an assistant (U-66)."""
    for account in (USER, SEED_ADMIN):
        site.sign_in(account)
        text = site.client.get(site.ask()).text
        assert '<a href="/_browl/api-access/tokens">Tokens &amp; Connections</a>' in text
        assert TOKENS_PAGE not in text


def test_no_role(site: Site) -> None:
    """Check that an account with no role gets no token, and is told how to get access, without any fetch."""
    site.sign_in(VISITOR)
    for response in (site.client.get(site.ask()), site.decide(site.ask(), "approve", VISITOR)):
        assert response.status_code == 403
        assert VISITOR in response.text and "/_browl/api-access" in response.text and "switch=1" in response.text
    assert site.fetched == []
    with pytest.raises(NotAllowedError):
        site.store.add_code(Grant(VISITOR, CODE_CLIENT, LOCAL_REDIRECT, "c", "r"), datetime.now(UTC))


def test_removed_while_approving(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an account that loses its role as it approves gets no code, and is told how to get access."""
    add_code = ConnectionStore.add_code

    def removed_first(store: ConnectionStore, grant: Grant, at: datetime) -> str:
        assert store.accounts.remove(USER, SEED_ADMIN)
        return add_code(store, grant, at)

    monkeypatch.setattr(ConnectionStore, "add_code", removed_first)
    site.sign_in(USER)
    response = site.decide(site.ask(), "approve", USER)
    assert response.status_code == 403 and "/_browl/api-access" in response.text


def test_account_in_any_form(site: Site) -> None:
    """Check that one account is meant by every form of its address, for its connections and its limit of fetches."""
    accounts = site.client.app.state.accounts
    accounts.add("some.one@gmail.com", Role.USER, SEED_ADMIN, datetime.now(UTC))
    signed_in, listed = "Some.One@gmail.com", "someone@gmail.com"
    tokens = site.connect(signed_in)
    assert site.works(tokens["access_token"])
    for form in (signed_in, listed):
        [connection] = site.store.visible_to(form, datetime.now(UTC))
        assert connection.removable
    site.sign_in(signed_in)
    assert "your assistant from claude.ai" in site.client.get(TOKENS_PAGE).text
    site.sign_in(SEED_ADMIN)
    assert "some.one@gmail.com's assistant" in unescape(site.client.get(TOKENS_PAGE).text)
    unknown = site.ask(client_id="https://a.example/client")
    site.sign_in(signed_in)
    for _ in range(FETCHES_PER_ACCOUNT):  # one of which was for `connect`
        page = site.client.get(unknown).text
    assert "You've tried to connect several assistants" in unescape(page)
    site.sign_in(listed)
    assert "You've tried to connect several assistants" in unescape(site.client.get(unknown).text)
    accounts.remove(listed, SEED_ADMIN)
    assert not site.works(tokens["access_token"])


def fail(*args: object) -> None:
    """Fail as the database does, e.g. when it's locked."""
    raise sqlite3.OperationalError("secret")


def test_database_errors(site: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a database error is logged, and answered without its details, and that one in `used` does no harm."""
    tokens = site.connect()
    access, refresh = tokens["access_token"], tokens["refresh_token"]
    code, number = site.code(), connection_of(site, USER).id

    def failing(method: str, request: Callable[[], httpx2.Response]) -> httpx2.Response:
        caplog.clear()
        with monkeypatch.context() as patch:
            patch.setattr(ConnectionStore, method, fail)
            response = request()
        assert "secret" in caplog.text and "secret" not in response.text, method
        return response

    assert failing("used", lambda: site.call(access)).status_code == 200
    assert failing("find", lambda: site.call(access)).status_code == 500
    for answer in (
        failing("grant", lambda: site.exchange(code)),
        failing("connect", lambda: site.exchange(code)),
        failing("refreshable", lambda: site.refresh(refresh)),
        failing("refresh", lambda: site.refresh(refresh)),
        failing("end_reused", lambda: site.refresh("junk")),
    ):
        assert (answer.status_code, answer.json()["error"]) == (500, "server_error")
        assert answer.headers["Cache-Control"] == "no-store"
    site.sign_in(USER)
    page = failing("add_code", lambda: site.decide(site.ask(), "approve", USER))
    assert page.status_code == 500 and "Try again later" in page.text
    page = failing("disconnect", lambda: site.client.post(f"{TOKENS_PAGE}/disconnect", data={"id": number}))
    assert page.status_code == 500 and "Couldn't disconnect the assistant" in unescape(page.text)
    assert site.works(access)
    assert site.exchange(code).status_code == 200


@pytest.mark.parametrize(
    ("changes", "told"),
    [
        ({"code_challenge": None, "code_challenge_method": None}, True),
        ({"code_challenge": "v" * 43, "code_challenge_method": "plain"}, True),
        ({"code_challenge_method": None}, True),
        ({"response_type": "token"}, True),
        ({"resource": f"{SITE}/other"}, True),
        ({"redirect_uri": "https://evil.example/"}, False),
        ({"redirect_uri": "http://localhost:1/other"}, False),
        ({"redirect_uri": "https://localhost/callback"}, False),
        ({"redirect_uri": None}, False),
        ({"client_id": None}, False),
        ({"client_id": "claude"}, False),
        ({"state": "x" * MAX_REQUEST_CHARS}, False),
    ],
)
def test_invalid_request(site: Site, changes: dict[str, str | None], told: bool) -> None:
    """Check that an invalid request is refused on a page, with a link that tells the assistant if its address is valid.

    The browser is never sent there by itself.
    """
    site.sign_in(USER)
    for response in (site.client.get(site.ask(**changes)), site.decide(site.ask(**changes), "approve", USER)):
        assert response.status_code == 400
        assert ("Go back to the assistant" in response.text) is told
        assert "evil.example" not in response.text


def test_sign_in_keeps_request(site: Site) -> None:
    """Check that the longest request fits in the cookie that keeps it while the user signs in."""
    padding = MAX_REQUEST_CHARS - len(urlsplit(site.ask()).query) + len("a+state%26")
    url = site.ask(state="x" * padding)
    assert len(urlsplit(url).query) == MAX_REQUEST_CHARS
    signer_overhead = 60
    state = {"_state_google_" + "s" * 30: {"data": {"redirect_uri": "u" * 80, "nonce": "n" * 20, "url": "u" * 500}}}
    session = json.dumps({"next": url, "page": None, "switching": False, "email": USER} | state)
    assert len(base64.b64encode(session.encode())) + signer_overhead < 4096


def test_account_not_an_email(site: Site) -> None:
    """Check that an account of another kind, as a new identity provider may have, connects and is removed alike."""
    account = "github:12345"
    with closing(sqlite3.connect(site.data_dir / STATE_DB, isolation_level=None)) as connection:
        connection.execute(
            "INSERT INTO account VALUES (?, ?, 'user', '2026-01-01T00:00:00+00:00', NULL)", (account,) * 2
        )
    tokens = site.connect(account)
    assert site.works(tokens["access_token"])
    [listed] = site.store.visible_to(account, datetime.now(UTC))
    assert listed.connection.owner == account and listed.removable
    site.sign_in(account)
    assert "claude.ai" in site.client.get(TOKENS_PAGE).text
    assert site.client.app.state.accounts.remove(account, SEED_ADMIN)
    assert not site.works(tokens["access_token"])


def provider_uses(source: str) -> list[str]:
    """Return what in a module's source is an identity provider's, or takes an account for an email address.

    Of `browl.auth`, which has the sign-in with Google, a module may import only the names that any provider's would
    have, so that they're seen here: not the module itself, under any name.
    """
    allowed = {"SignInRequiredError", "requested_path", "sign_in_again_href"}
    found = []
    for node in ast.walk(ast.parse(source)):
        names: list[str] = []
        match node:
            case ast.ImportFrom(module="browl.auth", names=aliases):
                found += [alias.name for alias in aliases if alias.name not in allowed]
            case ast.ImportFrom(module=module, names=aliases):
                names = [f"{module}.{alias.name}" for alias in aliases]
            case ast.Import(names=aliases):
                names = [alias.name for alias in aliases]
            case ast.Attribute(attr=name) | ast.Name(id=name):
                names = [name]
            case ast.Constant(value=str(text)) if " " not in text:
                names = [text]
        words = ("google", "oidc", "openid", "email", "github")
        found += [
            name for name in names if name in ("auth", "browl.auth") or any(word in name.lower() for word in words)
        ]
    return found


def test_code_knows_no_provider() -> None:
    """Check that the OAuth code uses nothing of an identity provider's, nor takes an account for an email address."""
    for module in (browl.oauth, browl.oauth_clients, browl.connections, browl.owned_access):
        assert module.__file__ is not None
        assert provider_uses(Path(module.__file__).read_text()) == [], module.__name__


@pytest.mark.parametrize(
    "source",
    [
        "from browl import auth as a",
        "import browl.auth as a",
        "import browl\nbrowl.auth.x()",
        "from browl.auth import GOOGLE_METADATA_URL as url",
        "from browl.auth import callback_url",
        "from browl.emails import canonical_email as key",
        "from browl import emails as e",
        "user['email']",
    ],
)
def test_provider_noticed(source: str) -> None:
    """Check that `test_code_knows_no_provider` would notice each way to use a provider's code, renamed or not."""
    assert provider_uses(source) != []


# Tokens.


def test_token_format(site: Site) -> None:
    """Check that codes and tokens are told apart by their prefixes, have 256 random bits, and are stored as digests."""
    code = site.code()
    tokens = site.exchange(code).json()
    family, _, secret = tokens["refresh_token"].removeprefix(REFRESH_PREFIX).partition(".")
    for random in (code.removeprefix(CODE_PREFIX), tokens["access_token"].removeprefix(ACCESS_PREFIX), family, secret):
        assert len(base64.urlsafe_b64decode(random + "=")) == 32
    assert not any(map(is_token, (code, tokens["access_token"], tokens["refresh_token"])))
    stored = b"".join(path.read_bytes() for path in site.data_dir.glob(f"{STATE_DB}*"))
    assert hashlib.sha256(tokens["access_token"].encode()).hexdigest().encode() in stored
    assert b"browl_mcp_" not in stored


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"code_verifier": "w" * 43}, "invalid_grant"),
        ({"code_verifier": ""}, "invalid_request"),
        ({"redirect_uri": "http://localhost:1/callback"}, "invalid_grant"),
        ({"client_id": CHAT_CLIENT}, "invalid_grant"),
        ({"resource": f"{SITE}/other"}, "invalid_target"),
        ({"code": "nonsense"}, "invalid_grant"),
        ({"client_id": ""}, "invalid_client"),
        ({"grant_type": "password"}, "unsupported_grant_type"),
    ],
)
def test_invalid_exchange(site: Site, changes: dict[str, str], error: str) -> None:
    """Check that a code is exchanged only by whoever asked for it, as it was asked for, for this server."""
    response = site.exchange(site.code(), **changes)
    assert (response.status_code, response.json()["error"]) == (400, error)
    assert site.store.visible_to(USER, datetime.now(UTC)) == []


def test_code_reused(site: Site) -> None:
    """Check that a code works once, and that using it again ends the connection."""
    code = site.code()
    tokens = site.exchange(code).json()
    assert site.works(tokens["access_token"])
    assert site.exchange(code).json()["error"] == "invalid_grant"
    assert not site.works(tokens["access_token"])
    assert site.refresh(tokens["refresh_token"]).json()["error"] == "invalid_grant"


def test_code_used_meanwhile(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that of two requests at once with one code, the second, which found it unused, ends the connection."""
    code = site.code()
    grant = site.store.grant(code, datetime.now(UTC))
    tokens = site.exchange(code).json()
    monkeypatch.setattr(ConnectionStore, "grant", lambda *args: grant)
    response = site.exchange(code)
    assert (response.status_code, response.json()["error"]) == (400, "invalid_grant")
    assert not site.works(tokens["access_token"])


def test_junk_takes_no_lock(site: Site) -> None:
    """Check that junk sent for a code or token is refused while another writes to the database, without waiting."""
    with closing(sqlite3.connect(site.data_dir / STATE_DB, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for response in (site.exchange("junk"), site.refresh("junk")):
            assert (response.status_code, response.json()["error"]) == (400, "invalid_grant")


def test_code_expires(site: Site, clock: list[timedelta]) -> None:
    """Check that a code can't be exchanged late."""
    code = site.code()
    clock[0] = CODE_LIFETIME
    assert site.exchange(code).json()["error"] == "invalid_grant"


def test_refresh(site: Site, clock: list[timedelta]) -> None:
    """Check that an access token lasts an hour, and a refresh token gets new ones once, which replace both."""
    first = site.connect()
    clock[0] = ACCESS_TOKEN_LIFETIME
    assert not site.works(first["access_token"])
    second = site.refresh(first["refresh_token"]).json()
    assert site.works(second["access_token"])
    third = site.refresh(second["refresh_token"], resource=f"{SITE}{MCP}").json()
    assert site.works(third["access_token"]) and not site.works(second["access_token"])
    for reused in (first, second):
        assert site.refresh(reused["refresh_token"]).json()["error"] == "invalid_grant"
        assert not site.works(third["access_token"])


@pytest.mark.parametrize("scope", ["ontology:read offline_access", "other", ""])
def test_any_scope(site: Site, scope: str) -> None:
    """Check that whatever scopes an assistant names at each step, it gets the one there is."""
    code = site.code(scope=scope)
    tokens = site.exchange(code).json()
    for answer in (tokens, site.refresh(tokens["refresh_token"], scope=scope).json()):
        assert answer["scope"] == "ontology:read"


def test_resource_in_any_case(site: Site) -> None:
    """Check that the MCP endpoint's URL may have its scheme and host in uppercase, as MCP says, but not its path."""
    asked = f"HTTPS://EXAMPLE.ORG{MCP}"
    tokens = site.exchange(site.code(resource=asked), resource=asked).json()
    assert site.works(tokens["access_token"])
    assert site.refresh(tokens["refresh_token"], resource=asked).status_code == 200
    site.sign_in(USER)
    for other in (f"{SITE}{MCP.upper()}", "nonsense", f"{SITE}{MCP}#x"):
        assert site.client.get(site.ask(resource=other)).status_code == 400


@pytest.mark.parametrize("changes", [{"client_id": CHAT_CLIENT}, {"resource": f"{SITE}/other"}])
def test_invalid_refresh(site: Site, changes: dict[str, str]) -> None:
    """Check that a refresh token works only for its assistant and this server; refusing it ends nothing."""
    tokens = site.connect()
    assert site.refresh(tokens["refresh_token"], **changes).status_code == 400
    assert site.works(tokens["access_token"])


def test_refresh_answer_lost(site: Site) -> None:
    """Check that an assistant that never got its new tokens may ask again, but not once they've been used."""
    first = site.connect()
    lost = site.refresh(first["refresh_token"]).json()
    second = site.refresh(first["refresh_token"]).json()
    assert not site.works(lost["access_token"])
    assert site.works(second["access_token"])
    assert site.refresh(first["refresh_token"]).status_code == 400
    assert not site.works(second["access_token"])


def test_refresh_stolen(site: Site) -> None:
    """Check that the connection ends once both a thief and the assistant use the tokens of one refresh token."""
    first = site.connect()
    stolen = site.refresh(first["refresh_token"]).json()
    assert site.works(stolen["access_token"])
    assert site.refresh(first["refresh_token"]).status_code == 400
    assert not site.works(stolen["access_token"])


def test_unused_connection_ends(site: Site, clock: list[timedelta]) -> None:
    """Check that a connection ends after 30 days without use, and that use keeps it."""
    tokens = site.connect()
    clock[0] = CONNECTION_IDLE_LIFETIME - timedelta(minutes=1)
    tokens = site.refresh(tokens["refresh_token"]).json()
    clock[0] += CONNECTION_IDLE_LIFETIME - timedelta(minutes=1)
    tokens = site.refresh(tokens["refresh_token"]).json()
    clock[0] += CONNECTION_IDLE_LIFETIME
    assert site.refresh(tokens["refresh_token"]).json()["error"] == "invalid_grant"
    assert site.store.visible_to(USER, datetime.now(UTC) + clock[0]) == []


def test_concurrent_exchange(site: Site) -> None:
    """Check that of two exchanges of a code or refresh token at once, both checked before either, one fails."""
    now = datetime.now(UTC)
    code = site.code()
    site.store.connect(code, tokens := Tokens.new(), now)
    with pytest.raises(InvalidTokenError):
        site.store.connect(code, Tokens.new(), now)
    site.store.refresh(tokens.refresh, second := Tokens.new(tokens.refresh), now)
    found = site.store.find(second.access, f"{SITE}{MCP}", now)
    assert found is not None
    site.store.used(found, second.access, now)
    with pytest.raises(InvalidTokenError):
        site.store.refresh(tokens.refresh, Tokens.new(tokens.refresh), now)


def test_refresh_during_request(site: Site) -> None:
    """Check that a request with an access token that's replaced while it's checked leaves the new pair's retry."""
    now, first = datetime.now(UTC), Tokens.new()
    site.store.connect(site.code(), first, now)
    second = Tokens.new(first.refresh)
    site.store.refresh(first.refresh, second, now)
    found = site.store.find(second.access, f"{SITE}{MCP}", now)
    assert found is not None
    site.store.refresh(second.refresh, Tokens.new(second.refresh), now)
    site.store.used(found, second.access, now)
    assert site.store.refreshable(second.refresh, now) is not None


def test_most_connections(site: Site, monkeypatch: pytest.MonkeyPatch, clock: list[timedelta]) -> None:
    """Check that past the most connections an account has, a new one ends the one unused for longest."""
    monkeypatch.setattr(browl.connections, "MAX_CONNECTIONS", 2)
    others = site.connect(OTHER)
    first, second = site.connect(), site.connect()
    clock[0] = timedelta(minutes=10)
    assert site.works(first["access_token"])  # so the older one is used last
    third = site.connect()
    assert [site.works(each["access_token"]) for each in (first, second, third, others)] == [True, False, True, True]


# Where tokens work, and until when.


def test_only_at_mcp_endpoint(site: Site) -> None:
    """Check that even an admin's connection reads only, and only through the MCP endpoint."""
    tokens = site.connect(SEED_ADMIN)
    assert site.works(tokens["access_token"])
    for path in (
        "/_browl/api/v1/classes",
        "/_browl/api/v1/users",
        "/_browl/api/v1/caches",
        TOKENS_PAGE,
        "/_browl/admin/users",
    ):
        for token in (tokens["access_token"], tokens["refresh_token"]):
            assert site.client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 401, path
    assert not site.works(tokens["refresh_token"])


def test_audience(site: Site) -> None:
    """Check that a token for another address, such as the site's before it moved, doesn't work."""
    now, tokens = datetime.now(UTC), Tokens.new()
    code = site.store.add_code(Grant(USER, CODE_CLIENT, LOCAL_REDIRECT, "c", "https://old.example/_browl/mcp"), now)
    site.store.connect(code, tokens, now)
    assert not site.works(tokens.access)


def test_api_token_works(site: Site) -> None:
    """Check that browl's own tokens work at the endpoint as before, beside sign-in."""
    token, _ = site.client.app.state.api_tokens.create(USER, "app", TokenType.READ_ONLY, datetime.now(UTC))
    assert site.works(token)


@pytest.mark.parametrize("how", ["removed", "dropped seed admin"])
def test_account_loses_access(site: Site, how: str) -> None:
    """Check that an account that loses its role loses its connections and codes for good, even if it's added back."""
    tokens, code = site.connect(), site.code()
    accounts = site.client.app.state.accounts
    if how == "removed":
        accounts.remove(USER, SEED_ADMIN)
    else:
        with closing(sqlite3.connect(site.data_dir / STATE_DB, isolation_level=None)) as connection:
            connection.execute("DELETE FROM account WHERE email = ?", (USER,))
        assert not site.works(tokens["access_token"])
        assert accounts.settle() == 2
    accounts.add(USER, Role.USER, SEED_ADMIN, datetime.now(UTC))
    assert not site.works(tokens["access_token"])
    assert site.refresh(tokens["refresh_token"]).json()["error"] == "invalid_grant"
    assert site.exchange(code).json()["error"] == "invalid_grant"


def connection_of(site: Site, account: str) -> Connection:
    """Return an account's one connection."""
    [listed] = [each for each in site.store.visible_to(account, datetime.now(UTC)) if each.connection.owner == account]
    return listed.connection


def test_disconnect(site: Site) -> None:
    """Check who sees a connection on the API tokens page, and who may end it: as for tokens."""
    tokens = {account: site.connect(account) for account in (USER, OTHER, SEED_ADMIN)}
    ids = {account: connection_of(site, account).id for account in tokens}

    def disconnect(by: str, account: str) -> int:
        site.sign_in(by)
        return site.client.post(f"{TOKENS_PAGE}/disconnect", data={"id": ids[account]}).status_code

    site.sign_in(USER)
    page = site.client.get(TOKENS_PAGE).text
    assert page.count(">Disconnect</button>") == 1 and OTHER not in page
    site.sign_in(SEED_ADMIN)
    page = site.client.get(TOKENS_PAGE).text
    assert page.count(">Disconnect</button>") == 3 and OTHER in page
    assert disconnect(USER, OTHER) == disconnect(USER, SEED_ADMIN) == 404
    assert disconnect(USER, USER) == disconnect(SEED_ADMIN, OTHER) == 303
    assert [site.works(each["access_token"]) for each in tokens.values()] == [False, False, True]
    site.client.app.state.accounts.set_role(OTHER, Role.ADMIN, SEED_ADMIN)
    assert disconnect(OTHER, SEED_ADMIN) == 403


def test_disconnect_protected(site: Site) -> None:
    """Check that another site's page can't disconnect the user's own assistant."""
    tokens = site.connect()
    number = connection_of(site, USER).id
    site.sign_in(USER)
    cross = {"Sec-Fetch-Site": "cross-site"}
    response = site.client.post(f"{TOKENS_PAGE}/disconnect", data={"id": number}, headers=cross)
    assert response.status_code == 403
    assert site.works(tokens["access_token"])


def test_visible_connections(site: Site) -> None:
    """Check whose connections the store gives an account, and which of them it says can be disconnected."""
    for account in (USER, OTHER, SEED_ADMIN):
        site.connect(account)

    def visible(account: str) -> dict[str, bool]:
        return {each.connection.owner: each.removable for each in site.store.visible_to(account, datetime.now(UTC))}

    assert visible(USER) == {USER: True}
    assert visible(VISITOR) == {}
    site.client.app.state.accounts.set_role(OTHER, Role.ADMIN, SEED_ADMIN)
    assert visible(OTHER) == {USER: True, OTHER: True, SEED_ADMIN: False}


# The documents that assistants publish.


@pytest.mark.parametrize(
    "client_id",
    [
        "http://claude.ai/client.json",
        "https://claude.ai/",
        "https://claude.ai",
        "https://claude.ai:8443/client.json",
        "https://claude.ai@evil.example/client.json",
        "https://claude.ai/a/../client.json",
        "https://claude.ai/client.json#x",
        "https://\u0441laude.ai/client.json",  # a Cyrillic letter: only the ASCII form that gives it away is taken
        "ftp://claude.ai/client.json",
        f"https://claude.ai/{'x' * 500}",
        "",
    ],
)
def test_client_id_refused(client_id: str) -> None:
    """Check that only a plain https URL in the normalized form is fetched."""
    with pytest.raises(ClientError):
        check_client_id(client_id)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b"\xff",
        b"[" * 9_000,
        b'{"redirect_uris": []}',
        b'{"client_id": "https://claude.ai/other"}',
        json.dumps({"client_id": CODE_CLIENT, "token_endpoint_auth_method": "private_key_jwt"}).encode(),
        json.dumps({"client_id": CODE_CLIENT, "token_endpoint_auth_methods_supported": "none"}).encode(),
    ],
)
def test_document_refused(body: bytes) -> None:
    """Check that a document must be for its own URL, and for a client without a secret."""
    with pytest.raises(ClientError):
        parse_document(CODE_CLIENT, body)


def test_redirects_allowed() -> None:
    """Check that an address must be one listed, but for the port on the user's computer, and never an unsafe one."""
    listed = [
        "https://a.example/back?x=1",
        "http://localhost/callback",
        "http://127.0.0.1:1/callback",
        "http://[::1]/callback",
        "http://plain.example/",
        "javascript:alert(1)",
        "cursor://callback/",
        7,
    ]
    document = parse_document(CODE_CLIENT, json.dumps({"client_id": CODE_CLIENT, "redirect_uris": listed}).encode())
    for allowed in (
        "https://a.example/back?x=1",
        "http://localhost:5000/callback",
        "http://127.0.0.1:5000/callback",
        "http://[::1]:5000/callback",
    ):
        assert document.allows(allowed), allowed
    for refused in (
        "https://a.example/back",
        "https://a.example:444/back?x=1",
        "http://localhost:5000/callback/",
        "http://localhost:5000/callback?x=1",
        "https://localhost:5000/callback",
        "http://localhost.evil.example/callback",
        "http://user@localhost:5000/callback",
        "http://plain.example/",
        "javascript:alert(1)",
        "cursor://callback/",
    ):
        assert not document.allows(refused), refused


class Internet:
    """The network as `fetch_document` finds it, where every name has the same addresses, and each gives one answer.

    Attributes:
        addresses: What a name resolves to.
        answer: What a server answers; None if it refuses to connect.
        silent: The addresses that never answer.
        released: Set for lookups to finish, as they do unless a test clears it; it must set it again, or the event
            loop may wait for them.
        looked_up: The names looked up.
        connected: The hosts connected to, or tried.
    """

    def __init__(self) -> None:
        """Start with one server, at a public address, that refuses to connect."""
        self.addresses = ["93.184.215.14"]
        self.answer: bytes | None = None
        self.silent: set[str] = set()
        self.released = threading.Event()
        self.released.set()
        self.looked_up: list[str] = []
        self.connected: list[str] = []

    def look_up(self, host: str, port: int, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
        """Return a name's addresses, as `socket.getaddrinfo` does."""
        self.looked_up.append(host)
        self.released.wait()
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in self.addresses]

    async def connect(self, host: str, port: int, timeout: float | None, *args: Any) -> httpcore2.AsyncNetworkStream:
        """Connect to a host, as `httpcore2.AnyIOBackend.connect_tcp` does."""
        self.connected.append(host)
        if host in self.silent:
            with anyio.move_on_after(timeout):
                await anyio.sleep_forever()
            raise httpcore2.ConnectTimeout
        if self.answer is None:
            raise httpcore2.ConnectError("refused")
        return httpcore2.AsyncMockStream([self.answer])


@pytest.fixture
def internet(monkeypatch: pytest.MonkeyPatch) -> Internet:
    """Return a fake internet, which everything from name lookups up uses as in production."""
    fake = Internet()
    monkeypatch.setattr(socket, "getaddrinfo", fake.look_up)
    monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", staticmethod(fake.connect))
    return fake


@pytest.mark.parametrize(
    ("addresses", "connected"),
    [
        (["10.0.0.1"], []),
        (["127.0.0.1", "::1", "169.254.169.254"], []),
        ([], []),
        (["10.0.0.1", "93.184.215.14"], ["93.184.215.14"]),
    ],
)
async def test_fetch_public_only(internet: Internet, addresses: list[str], connected: list[str]) -> None:
    """Check that only a public address is connected to, by the address that was checked, not by the name."""
    internet.addresses = addresses
    with pytest.raises(ClientError, match=r"Couldn't read what claude\.ai says"):
        await Clients().get(CODE_CLIENT, USER)
    assert (internet.connected, internet.looked_up) == (connected, ["claude.ai"])


def http(status: str, body: bytes, headers: str = "") -> bytes:
    """Return an HTTP response."""
    return f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n{headers}\r\n".encode() + body


@pytest.mark.parametrize(
    ("answer", "body"),
    [
        (http("200 OK", b"{}"), b"{}"),
        (http("200 OK", b"x" * (MAX_DOCUMENT_BYTES + 1)), None),
        (http("302 Found", b"", "Location: https://evil.example/\r\n"), None),
        (http("404 Not Found", b"{}"), None),
        (b"nonsense", None),
    ],
)
async def test_fetch_limits(internet: Internet, answer: bytes, body: bytes | None) -> None:
    """Check that redirects aren't followed, and that what's too large or isn't an answer is refused."""
    internet.answer = answer
    if body is not None:
        assert await fetch_document(CODE_CLIENT) == body
    else:
        with pytest.raises(ClientError):
            await fetch_document(CODE_CLIENT)
    assert internet.looked_up == ["claude.ai"] and len(internet.connected) == 1


async def test_fetch_time_limit(internet: Internet, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a name that takes too long to look up is given up on."""
    monkeypatch.setattr(browl.oauth_clients, "FETCH_TIMEOUT_S", 0.01)
    internet.released.clear()
    try:
        with anyio.fail_after(WAIT_S), pytest.raises(ClientError):
            await fetch_document(CODE_CLIENT)
    finally:
        internet.released.set()


async def test_slow_lookups_apart(internet: Internet) -> None:
    """Check that lookups that don't finish hold up none of the site's other work in threads, here with just one."""
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
    internet.released.clear()
    clients = Clients()
    fetches = [asyncio.create_task(clients.get(f"https://{name}.example/client", name)) for name in ("a", "b")]
    try:
        await until(lambda: len(internet.looked_up) == 2, "both lookups")
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "done"), WAIT_S) == "done"
    finally:
        internet.released.set()
        assert all(isinstance(each, ClientError) for each in await asyncio.gather(*fetches, return_exceptions=True))


async def test_fetch_tries_next_address(internet: Internet, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an address that never answers, as where IPv6 doesn't work, leaves time for the host's others."""
    monkeypatch.setattr(browl.oauth_clients, "ADDRESS_TIMEOUT_S", 0.01)
    internet.addresses = ["2606:4700::1111", "93.184.215.14"]
    internet.silent = {"2606:4700::1111"}
    internet.answer = http("200 OK", b"{}")
    assert await fetch_document(CODE_CLIENT) == b"{}"
    assert internet.connected == internet.addresses


def certificate(path: Path, host: str) -> Path:
    """Write a new self-signed certificate for a host, with its key, to a file."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    private = key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    path.write_bytes(private + made.public_bytes(pem))
    return path


@pytest.mark.parametrize(
    ("host", "trusted", "fetched"),
    [("claude.ai", True, True), ("evil.example", True, False), ("claude.ai", False, False)],
)
async def test_fetch_checks_certificate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str, trusted: bool, fetched: bool
) -> None:
    """Check that a document is taken only from a server with a trusted certificate for the name, over real TLS."""
    used = certificate(tmp_path / "used.pem", host)
    monkeypatch.setenv("SSL_CERT_FILE", str(used if trusted else certificate(tmp_path / "other.pem", host)))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(used)
    server = StaticServer(context)
    server.page(urlsplit(CODE_CLIENT).path, "{}", "application/json")
    connect = httpcore2.AnyIOBackend.connect_tcp

    async def connect_here(self: httpcore2.AnyIOBackend, address: str, port: int, *args: Any) -> Any:
        return await connect(self, "127.0.0.1", urlsplit(server.url).port or 0, *args)

    monkeypatch.setattr(socket, "getaddrinfo", Internet().look_up)
    monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", connect_here)
    try:
        if fetched:
            assert await fetch_document(CODE_CLIENT) == b"{}"
        else:
            with pytest.raises(ClientError) as refused:
                await fetch_document(CODE_CLIENT)
            assert "CERTIFICATE_VERIFY_FAILED" in repr(refused.value.__cause__)
    finally:
        server.close()


async def test_documents_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a document is kept for a while, an invalid one isn't, and the rate and the number are limited."""
    now = [1000.0]
    monkeypatch.setattr(browl.oauth_clients, "monotonic", lambda: now[0])
    monkeypatch.setattr(browl.oauth_clients, "MAX_CACHED", 2)
    fetched: list[str] = []

    async def fetch(client_id: str) -> bytes:
        fetched.append(client_id)
        return b"" if "bad" in client_id else json.dumps({"client_id": client_id}).encode()

    clients = Clients(fetch)
    url = "https://a.example/{}".format
    for name in ("1", "1", "2", "1", "3", "2", "1"):
        await clients.get(url(name), USER)
    assert fetched == [url(name) for name in ("1", "2", "3", "1")]
    now[0] += browl.oauth_clients.CACHE_SECONDS
    await clients.get(url("1"), USER)
    assert len(fetched) == 5
    for account in range(FETCHES_PER_MINUTE - 5):
        with pytest.raises(ClientError, match="isn't valid"):
            await clients.get(url("bad"), str(account))
    with pytest.raises(ClientError, match="More assistants"):
        await clients.get(url("bad"), OTHER)
    assert len(fetched) == FETCHES_PER_MINUTE


async def test_account_fetch_limit() -> None:
    """Check that an account can't use up the fetches that others need, and still gets a document that's kept."""
    fetched: list[str] = []

    async def fetch(client_id: str) -> bytes:
        fetched.append(client_id)
        return b"" if "bad" in client_id else json.dumps({"client_id": client_id}).encode()

    clients = Clients(fetch)
    good, bad = "https://a.example/good", "https://a.example/bad"
    await clients.get(good, USER)
    for _ in range(FETCHES_PER_ACCOUNT - 1):
        with pytest.raises(ClientError, match="isn't valid"):
            await clients.get(bad, USER)
    with pytest.raises(ClientError, match="You've tried"):
        await clients.get(bad, USER)
    assert len(fetched) == FETCHES_PER_ACCOUNT < FETCHES_PER_MINUTE
    await clients.get(good, USER)
    with pytest.raises(ClientError, match="isn't valid"):
        await clients.get(bad, OTHER)

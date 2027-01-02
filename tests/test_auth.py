"""Tests for admin sign-in and the admin routes' protection (P-22; A-1, O-6, O-7; DESIGN.md §2.11)."""

import logging
import os
import re
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from joserfc import jwt
from joserfc.jwk import RSAKey
from starlette.routing import Mount

import browl.auth
import browl.rate_limit
from browl.accounts import AccountStore
from browl.api_tokens import TokenStore, new_token
from browl.auth import (
    GOOGLE_METADATA_URL,
    SESSION_COOKIE,
    SESSION_KEY_CHARS,
    SESSION_KEY_FILE,
    callback_url,
    safe_next,
    session_key,
)
from browl.connections import ConnectionStore, Grant, Tokens
from browl.enums import Role, TokenType
from browl.jobs import STATE_DB
from browl.pages import mcp_url
from browl.rate_limit import RateLimit
from tests.helpers import AUTH_ON, TestClient, load_onto, make_app, session_cookie

ISSUER = "https://accounts.google.com"
AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
JWKS = "https://www.googleapis.com/oauth2/v3/certs"
SIGN_IN = "/_browl/admin/sign-in"
CALLBACK = "/_browl/admin/oidc-callback"
SIGN_OUT = "/_browl/admin/sign-out"
UPLOAD = "/_browl/admin/upload"
STATUS = "/_browl/admin/status"
TOKENS = "/_browl/admin/tokens"
SEED = "seed@example.org"
VISITOR = "visitor@example.org"
ADMIN_LINK = f'<li class="own-link"><a href="{UPLOAD}"'
API_ACCESS = "/_browl/api-access"
API_TOKENS = "/_browl/api-access/tokens"
API_LINK = f'<li class="own-link"><a href="{API_ACCESS}"'
PUBLIC_PAGES = ["/onto", "/_browl/tree/classes", "/_browl/search"]
"""The ontology's home page, a tree page, and the search page, all served once the fixtures' job has run."""


@pytest.fixture(scope="session")
def signing_key() -> RSAKey:
    """Return the fake Google's key for signing ID tokens."""
    return RSAKey.generate_key(2048, parameters={"kid": "test"})


class FakeGoogle:
    """Google's OpenID Connect endpoints, as an httpx2 transport: it issues an ID token for whoever `user` says.

    Attributes:
        key: The key it signs ID tokens with.
        email: The email address the next ID token gives.
        verified: Whether that address is verified.
        nonce: The nonce the next ID token carries, which the sign-in redirect gave.
        down: Whether to fail every call, as if Google couldn't be reached.
        token_requests: The token requests' forms.
    """

    def __init__(self, key: RSAKey) -> None:
        """Start with no user."""
        self.key = key
        self.email = SEED
        self.verified = True
        self.nonce: str | None = None
        self.down = False
        self.token_requests: list[dict[str, list[str]]] = []
        self.transport = httpx2.MockTransport(self.handle)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        """Answer a call to Google."""
        if self.down:
            raise httpx2.ConnectError("unreachable", request=request)
        url = str(request.url)
        if url == GOOGLE_METADATA_URL:
            return httpx2.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": AUTHORIZE,
                    "token_endpoint": TOKEN,
                    "jwks_uri": JWKS,
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        if url == JWKS:
            return httpx2.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        if url == TOKEN:
            self.token_requests.append(parse_qs(request.content.decode()))
            now = int(time.time())
            claims = {
                "iss": ISSUER,
                "aud": AUTH_ON["OIDC_CLIENT_ID"],
                "sub": "1234",
                "email": self.email,
                "email_verified": self.verified,
                "nonce": self.nonce,
                "iat": now,
                "exp": now + 3600,
            }
            id_token = jwt.encode({"alg": "RS256", "kid": "test"}, claims, self.key)
            body = {"access_token": "at", "token_type": "Bearer", "expires_in": 3600, "id_token": id_token}
            return httpx2.Response(200, json=body)
        return httpx2.Response(404)


@pytest.fixture
def google(signing_key: RSAKey) -> FakeGoogle:
    """Return a fake Google."""
    return FakeGoogle(signing_key)


def auth_app(google: FakeGoogle, settings: Mapping[str, object] = {}) -> FastAPI:
    """Return an app with authentication on, signing in with the fake Google, and any other `settings` given."""
    return make_app(oidc_transport=google.transport, settings=AUTH_ON | dict(settings))


@pytest.fixture
def client(data_dir: Path, google: FakeGoogle) -> Iterator[TestClient]:
    """Yield a client of an app with authentication on, with an ontology loaded; it doesn't follow redirects."""
    with TestClient(auth_app(google), follow_redirects=False) as test_client:
        load_onto(test_client)
        yield test_client


def start_sign_in(client: TestClient, google: FakeGoogle, **params: str) -> dict[str, str]:
    """Start signing in, returning the authorization request's parameters, and give its nonce to Google."""
    response = client.get(SIGN_IN, params=params)
    assert response.status_code == 302
    location = urlsplit(response.headers["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == AUTHORIZE
    query = {name: values[0] for name, values in parse_qs(location.query).items()}
    google.nonce = query["nonce"]
    return query


def sign_in(client: TestClient, google: FakeGoogle, email: str = SEED, **params: str) -> httpx2.Response:
    """Sign in as an email address, returning the callback's response."""
    google.email = email
    query = start_sign_in(client, google, **params)
    return client.get(CALLBACK, params={"code": "the-code", "state": query["state"]})


def add_account(data_dir: Path, email: str, role: Role = Role.ADMIN) -> None:
    """Add an account with a role to the `account` table, as the users page does with sign-in off."""
    AccountStore(data_dir / STATE_DB, [], auth_disabled=True).add(email, role, None, datetime.now(UTC))


@pytest.mark.parametrize(
    ("path", "next_path"),
    [
        (UPLOAD, UPLOAD),
        (f"{STATUS}?a=1&b=%2F", f"{STATUS}?a=1&b=%2F"),
        ("/_browl/admin/docs", "/_browl/admin/docs"),
        ("/_browl/admin/openapi.json", "/_browl/admin/openapi.json"),
    ],
)
def test_admin_get_needs_sign_in(client: TestClient, path: str, next_path: str) -> None:
    """Check that an admin page's GET, from someone not signed in, is sent to sign in and back (A-1)."""
    response = client.get(path)
    assert response.status_code == 303
    location = urlsplit(response.headers["Location"])
    assert location.path == SIGN_IN
    assert parse_qs(location.query) == {"next": [next_path]}
    assert response.headers["Cache-Control"] == "no-store"


def test_admin_post_and_poll_need_sign_in(client: TestClient) -> None:
    """Check that a POST from someone not signed in gets 401, and an htmx poll gets `HX-Refresh` to sign in."""
    response = client.post(UPLOAD, content=b"")
    assert response.status_code == 401
    assert "Sign in required" in response.text
    poll = client.get(STATUS, headers={"HX-Request": "true"})
    assert poll.status_code == 401
    assert poll.headers["HX-Refresh"] == "true"


def test_public_pages_need_no_sign_in(client: TestClient) -> None:
    """Check that only admin routes need sign-in: the other pages and routes are served, with "Sign in" (A-1)."""
    for path in [*PUBLIC_PAGES, "/_browl/health"]:
        response = client.get(path)
        assert response.status_code == 200, path
        assert path == "/_browl/health" or f'href="{SIGN_IN}"' in response.text


@pytest.mark.parametrize(("email", "admin"), [(SEED, True), ("listed@example.org", True), (VISITOR, False)])
def test_public_pages_signed_in(
    client: TestClient, google: FakeGoogle, data_dir: Path, email: str, admin: bool
) -> None:
    """Check that a signed-in user's public pages have "Sign out", and an admin's the admin link (A-1)."""
    add_account(data_dir, "listed@example.org")
    sign_in(client, google, email)
    for path in PUBLIC_PAGES:
        page = client.get(path)
        assert page.status_code == 200, path
        assert f'action="{SIGN_OUT}"' in page.text
        assert f'href="{SIGN_IN}"' not in page.text
        assert (ADMIN_LINK in page.text) is admin, path


def test_sign_in_seed_admin(client: TestClient, google: FakeGoogle) -> None:
    """Check that a seed admin signs in, whatever their address's case, returns to the page asked for, and is in."""
    query = start_sign_in(client, google, next=STATUS)
    assert query["redirect_uri"] == "http://example.org/_browl/admin/oidc-callback"
    assert query["scope"] == "openid email"
    assert query["prompt"] == "select_account"
    google.email = "Seed@Example.ORG"
    response = client.get(CALLBACK, params={"code": "the-code", "state": query["state"]})
    assert response.status_code == 303
    assert response.headers["Location"] == STATUS
    assert google.token_requests[0]["code"] == ["the-code"]
    page = client.get(UPLOAD)
    assert page.status_code == 200
    assert ADMIN_LINK in page.text
    assert f'action="{SIGN_OUT}"' in page.text
    assert f'href="{SIGN_IN}"' not in page.text


def test_sign_in_table_admin(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that an admin in the `account` table is let in, and refused as soon as they're removed."""
    add_account(data_dir, "listed@example.org")
    assert sign_in(client, google, "listed@example.org").headers["Location"] == UPLOAD
    assert client.get(UPLOAD).status_code == 200
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("DELETE FROM account")
    assert client.get(UPLOAD).status_code == 403


def test_sign_in_gmail_dots(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that a Gmail admin is let in when Google gives their address with other dots or case (P-23)."""
    add_account(data_dir, "jdoe@gmail.com")
    assert sign_in(client, google, "J.Doe@Gmail.com").headers["Location"] == UPLOAD
    assert client.get(UPLOAD).status_code == 200


def test_not_admin(client: TestClient, google: FakeGoogle) -> None:
    """Check that a signed-in user who isn't an admin gets 403 on admin routes, and no admin link elsewhere.

    They're offered sign-in with another account, which goes to Google, not back to the refusal. Their htmx poll, e.g.
    after being removed as an admin, gets `HX-Refresh`, so it doesn't poll on (review C6).
    """
    sign_in(client, google, VISITOR)
    for response in [client.get(UPLOAD), client.post(UPLOAD, content=b""), client.get("/_browl/admin/docs")]:
        assert response.status_code == 403
    page = client.get(UPLOAD)
    assert VISITOR in page.text
    assert ADMIN_LINK not in page.text
    assert f'action="{SIGN_OUT}"' in page.text
    assert f'<a href="{SIGN_IN}?switch=1">Sign in</a> with another account' in page.text
    start_sign_in(client, google, switch="1")  # 302 to Google
    poll = client.get(STATUS, headers={"HX-Request": "true"})
    assert poll.status_code == 403
    assert poll.headers["HX-Refresh"] == "true"
    assert poll.headers["Cache-Control"] == "no-store"


def test_unverified_email_refused(client: TestClient, google: FakeGoogle) -> None:
    """Check that an ID token whose email isn't verified doesn't sign anyone in, even a seed admin's address."""
    google.verified = False
    response = sign_in(client, google)
    assert response.status_code == 400
    assert "verified email" in response.text
    assert client.get(UPLOAD).status_code == 303


@pytest.mark.parametrize(
    "params", [{"code": "c", "state": "forged"}, {"error": "access_denied"}, {}], ids=["state", "denied", "empty"]
)
def test_callback_refused(client: TestClient, google: FakeGoogle, params: dict[str, str]) -> None:
    """Check that a callback with a state the sign-in didn't give, or Google's error, signs no one in."""
    start_sign_in(client, google)
    response = client.get(CALLBACK, params=params)
    assert response.status_code == 400
    assert "Sign-in failed" in response.text
    assert client.get(UPLOAD).status_code == 303


def test_callback_refused_logs_safely(client: TestClient, google: FakeGoogle, caplog: pytest.LogCaptureFixture) -> None:
    """Check that Google's error text, which anyone can send, is logged on one line, so it can't forge a log line."""
    start_sign_in(client, google)
    with caplog.at_level(logging.WARNING, logger="browl.auth"):
        response = client.get(CALLBACK, params={"error": "x\nFAKE", "error_description": "a\nFAKE: Signed in: x"})
    assert response.status_code == 400
    assert [record.getMessage().count("\n") for record in caplog.records] == [0]
    assert "FAKE" in caplog.records[0].getMessage()


def test_callback_when_signed_in(client: TestClient, google: FakeGoogle) -> None:
    """Check that an admin back at the callback from an older sign-in, e.g. a second tab, goes to where it leads.

    Authlib keeps only the latest sign-in's state, so the older one's would be refused (review C9).
    """
    first = start_sign_in(client, google, next=STATUS)
    second = start_sign_in(client, google, next=STATUS)
    assert client.get(CALLBACK, params={"code": "c", "state": second["state"]}).headers["Location"] == STATUS
    response = client.get(CALLBACK, params={"code": "c", "state": first["state"]})
    assert response.status_code == 303
    assert response.headers["Location"] == UPLOAD
    assert len(google.token_requests) == 1


def test_token_exchanges_limited(client: TestClient, google: FakeGoogle) -> None:
    """Check that past the app-wide limit, the callback answers 429 without calling Google (review C11)."""
    client.app.state.exchange_limit = RateLimit(per_minute=1)
    assert sign_in(client, google, VISITOR).status_code == 303
    response = sign_in(client, google, VISITOR)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert "<h1>Too many sign-ins</h1>" in response.text
    assert len(google.token_requests) == 1
    assert client.get(CALLBACK, params={"error": "access_denied"}).status_code == 400  # Google isn't called


def test_exchange_limit_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the limit counts exchanges in the last 60 seconds only."""
    now = [1000.0]
    monkeypatch.setattr(browl.rate_limit.time, "monotonic", lambda: now[0])
    limit = RateLimit(per_minute=2)
    assert [limit.allow(), limit.allow(), limit.allow()] == [True, True, False]
    now[0] += 59.9
    assert not limit.allow()
    now[0] += 0.1
    assert [limit.allow(), limit.allow(), limit.allow()] == [True, True, False]


def test_wrong_nonce_refused(client: TestClient, google: FakeGoogle) -> None:
    """Check that an ID token without the sign-in's nonce, e.g. one replayed from another sign-in, is refused."""
    query = start_sign_in(client, google)
    google.nonce = "another"
    assert client.get(CALLBACK, params={"code": "c", "state": query["state"]}).status_code == 400
    assert client.get(UPLOAD).status_code == 303


def test_google_unreachable(client: TestClient, google: FakeGoogle) -> None:
    """Check that sign-in fails with 502 when Google can't be reached, at its start or its end."""
    google.down = True
    response = client.get(SIGN_IN)
    assert response.status_code == 502
    assert "reach Google" in response.text
    google.down = False
    query = start_sign_in(client, google)
    google.down = True
    assert client.get(CALLBACK, params={"code": "c", "state": query["state"]}).status_code == 502


@pytest.mark.parametrize("next_path", ["//evil.example/", "https://evil.example/", "/\\evil.example", "upload"])
def test_sign_in_only_returns_within_app(client: TestClient, google: FakeGoogle, next_path: str) -> None:
    """Check that sign-in returns only to a path of this app, else to the upload page (no open redirect)."""
    assert sign_in(client, google, next=next_path).headers["Location"] == UPLOAD


def test_signed_in_admin_skips_google(client: TestClient, google: FakeGoogle) -> None:
    """Check that an admin already signed in goes straight to the page sign-in would return to."""
    sign_in(client, google)
    response = client.get(SIGN_IN, params={"next": STATUS})
    assert response.status_code == 303
    assert response.headers["Location"] == STATUS


def test_sign_out(client: TestClient, google: FakeGoogle) -> None:
    """Check that signing out ends the session, and goes to the site's root; another site can't sign you out."""
    sign_in(client, google)
    assert client.post(SIGN_OUT, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get(UPLOAD).status_code == 200
    response = client.post(SIGN_OUT, headers={"Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 303
    assert response.headers["Location"] == "/onto"  # the ontology's home page: the site's root may have no page
    assert client.get("/onto").status_code == 200
    assert client.get(UPLOAD).status_code == 303


@pytest.mark.parametrize("email", [SEED, VISITOR])
def test_sign_out_everywhere(client: TestClient, google: FakeGoogle, email: str) -> None:
    """Check that signing out ends the account's other sessions, e.g. a copied cookie, and later sign-ins work (C1)."""
    sign_in(client, google, email)
    copied = client.cookies[SESSION_COOKIE]
    client.post(SIGN_OUT)
    client.cookies.set(SESSION_COOKIE, copied)
    response = client.get("/onto")
    assert f'href="{SIGN_IN}"' in response.text
    assert f"{SESSION_COOKIE}=null" in response.headers["Set-Cookie"]  # cleared
    assert client.get(UPLOAD).status_code == 303
    sign_in(client, google, email)
    assert f'action="{SIGN_OUT}"' in client.get("/onto").text


def test_session_without_sign_in_time(client: TestClient, data_dir: Path) -> None:
    """Check that a session without its sign-in time, which a sign-out can't be checked against, is cleared (C1)."""
    client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, SEED, signed_in_at=False))
    response = client.get(UPLOAD)
    assert response.status_code == 303
    assert f"{SESSION_COOKIE}=null" in response.headers["Set-Cookie"]
    client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, SEED))
    assert client.get(UPLOAD).status_code == 200


def test_admins_unreadable(
    client: TestClient, google: FakeGoogle, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that if the admins can't be read, pages are still served, and the user counts as having no role (S2)."""
    sign_in(client, google)
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("DROP TABLE sign_out")
    with caplog.at_level(logging.ERROR, logger="browl.auth"):
        page = client.get("/onto")
        assert page.status_code == 200
        assert ADMIN_LINK not in page.text
        assert f'action="{SIGN_OUT}"' in page.text
        assert client.get(UPLOAD).status_code == 403
    assert "Couldn't read the accounts" in caplog.text


def test_account_store_missing_file(tmp_path: Path) -> None:
    """Check that the store doesn't create a missing database, which would hide that it's gone (S2)."""
    store = AccountStore(tmp_path / STATE_DB, [])
    with pytest.raises(sqlite3.OperationalError):
        store.account(SEED)
    with pytest.raises(sqlite3.OperationalError):
        store.sign_out(SEED, datetime.now(UTC))
    assert not (tmp_path / STATE_DB).exists()


def test_sign_out_unrecorded(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that if the sign-out can't be stored, this browser is still signed out."""
    sign_in(client, google)
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("DROP TABLE sign_out")
    assert client.post(SIGN_OUT).status_code == 303
    assert client.get(UPLOAD).status_code == 303


def test_signed_out_bar(client: TestClient) -> None:
    """Check that someone not signed in sees the sign-in link, and no sign-out or admin link."""
    page = client.get("/_browl/search").text
    assert f'href="{SIGN_IN}"' in page
    assert "Sign out" not in page
    assert ADMIN_LINK not in page


@pytest.mark.parametrize(("base_url", "secure"), [("http://example.org/", False), ("https://example.org/", True)])
def test_session_cookie(data_dir: Path, google: FakeGoogle, base_url: str, secure: bool) -> None:
    """Check the session cookie's flags: HttpOnly, SameSite=Lax, and Secure when the site is served over HTTPS.

    Lax, so the cookie comes back with Google's redirect to the callback.
    """
    with TestClient(auth_app(google, settings={"BASE_URL": base_url}), follow_redirects=False) as client:
        cookie = client.get(SIGN_IN).headers["Set-Cookie"].lower()
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert ("secure" in cookie.split("; ")) is secure


def test_sign_in_survives_restart(data_dir: Path, google: FakeGoogle) -> None:
    """Check that the session key is kept in `DATA_DIR`, so a new app accepts the old one's sessions."""
    with TestClient(auth_app(google), follow_redirects=False) as client:
        sign_in(client, google)
        cookies = dict(client.cookies)
    with TestClient(auth_app(google), follow_redirects=False, cookies=cookies) as client:
        assert client.get(UPLOAD).status_code == 200


def test_session_key(tmp_path: Path) -> None:
    """Check that the session key is made once, readable only by its owner, then reused."""
    key = session_key(tmp_path / "data")
    path = tmp_path / "data" / SESSION_KEY_FILE
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(key) >= 32
    assert session_key(tmp_path / "data") == key
    assert [file.name for file in path.parent.iterdir()] == [SESSION_KEY_FILE]


@pytest.mark.parametrize("stored", ["", " \n", "x" * (SESSION_KEY_CHARS - 1)])
def test_session_key_too_short(tmp_path: Path, stored: str) -> None:
    """Check that a stored key that's empty or too short is refused, as anyone could sign a session with it (S1)."""
    (tmp_path / SESSION_KEY_FILE).write_text(stored)
    with pytest.raises(RuntimeError, match="delete the file"):
        session_key(tmp_path)


def test_session_key_synced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a new key is synced to disk before it's linked into place, so a crash can't leave it empty (S1)."""
    calls: list[str] = []
    real_link = os.link

    def link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        calls.append("link")
        real_link(src, dst)

    monkeypatch.setattr(browl.auth.os, "fsync", lambda fd: calls.append("fsync"))
    monkeypatch.setattr(browl.auth.os, "link", link)
    session_key(tmp_path)
    assert calls == ["fsync", "link"]


def test_callback_url_from_base_url(data_dir: Path) -> None:
    """Check that the callback URL comes from `BASE_URL`, its path included, and the route's path."""
    app = make_app(settings=AUTH_ON | {"BASE_URL": "https://Example.org/onto/", "RESERVED_PREFIX": "_site"})
    assert callback_url(app) == "https://example.org/onto/_site/admin/oidc-callback"


OPEN_ROUTES = {
    ("GET", "/_browl/health"),
    ("GET", SIGN_IN),
    ("GET", CALLBACK),
    ("POST", SIGN_OUT),
    ("GET", "/_browl/api/v1/info"),
    ("GET", "/_browl/api/v1/ontology"),
    ("GET", "/_browl/api/v1/docs"),
    ("GET", "/_browl/api/v1/openapi.json"),
    ("GET", "/_browl/download/{version}"),
    ("GET", "/_browl/download/{version}.gz"),
    ("GET", "/_browl/rdf"),
    ("GET", "/_browl/iri"),
    ("GET", "/_browl/hash"),
    ("GET", "/_browl/usage-count"),
    ("GET", "/_browl/tree/{slug}"),
    ("GET", "/_browl/search"),
    ("GET", "/_browl/individuals"),
    ("GET", "/_browl/load-progress"),
    ("GET", API_ACCESS),
    ("GET", "/_browl/mcp-tools"),
    ("POST", "/_browl/oauth/token"),
    ("GET", "/.well-known/oauth-protected-resource"),
    ("GET", "/.well-known/oauth-protected-resource/_browl/mcp"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/{_}"),
}
"""The routes anyone may use, by method and path; a HEAD is its GET's. The static files, a mount, aren't routes."""

API_ROUTES = {
    ("GET", "/_browl/api/v1/entity"),
    ("GET", "/_browl/api/v1/entity/annotations"),
    ("GET", "/_browl/api/v1/entity/axioms"),
    ("GET", "/_browl/api/v1/entity/parents"),
    ("GET", "/_browl/api/v1/entity/children"),
    ("GET", "/_browl/api/v1/entity/usage"),
    ("GET", "/_browl/api/v1/entity/usage/subject"),
    ("GET", "/_browl/api/v1/tree/{hierarchy}/roots"),
    ("GET", "/_browl/api/v1/class/individuals"),
    ("GET", "/_browl/api/v1/individual/types"),
    ("GET", "/_browl/api/v1/entities"),
    ("GET", "/_browl/api/v1/classes"),
    ("GET", "/_browl/api/v1/object-properties"),
    ("GET", "/_browl/api/v1/data-properties"),
    ("GET", "/_browl/api/v1/annotation-properties"),
    ("GET", "/_browl/api/v1/datatypes"),
    ("GET", "/_browl/api/v1/individuals"),
    ("GET", "/_browl/api/v1/search"),
    ("GET", "/_browl/api/v1/search/properties"),
    ("POST", "/_browl/api/v1/mentions"),  # it only reads, so a read-only token will do
}
"""The API's routes marked API in DESIGN.md §2.13, for users who aren't admins too, by session or token."""

USER_PAGES = {
    *(("GET", tokens) for tokens in (TOKENS, API_TOKENS)),
    *(("POST", f"{tokens}{action}") for tokens in (TOKENS, API_TOKENS) for action in ("", "/revoke", "/disconnect")),
    ("GET", "/_browl/oauth/authorize"),
    ("POST", "/_browl/oauth/authorize"),
}
"""The pages users who aren't admins may use too, signed in; `test_api_users.py` checks what they're refused there."""


@pytest.fixture
def https_client(data_dir: Path, google: FakeGoogle) -> Iterator[TestClient]:
    """Yield a client as `client` does, of a site on https, where AI assistants can connect by signing in."""
    app = auth_app(google, {"BASE_URL": "https://example.org/"})
    with TestClient(app, base_url="https://example.org", follow_redirects=False) as test_client:
        load_onto(test_client)
        yield test_client


def test_every_route_access(https_client: TestClient, data_dir: Path) -> None:
    """Check who may use every route of the app: anyone, users, or, unless listed above, only admins (S8, P-72).

    So a new route fails until it's either guarded for admins or listed here as open, and to whom. An AI assistant's
    access token opens none that isn't open to anyone: the MCP endpoint, which takes it, has no methods to walk.
    """
    client = https_client
    add_account(data_dir, "user@example.org", Role.USER)
    store: TokenStore = client.app.state.api_tokens
    now = datetime.now(UTC)
    tokens = {
        "user's": store.create("user@example.org", "walk", TokenType.READ_ONLY, now)[0],
        "admin's, read-only": store.create(SEED, "walk", TokenType.READ_ONLY, now)[0],
        "service's": store.issue(SEED, "walk", now)[0],
    }
    connections: ConnectionStore = client.app.state.connections
    assistants = Tokens.new()
    grant = Grant(SEED, "https://assistant.example/client", "https://assistant.example/", "c", mcp_url(client.app))
    connections.connect(connections.add_code(grant, now), assistants, now)
    assert connections.find(assistants.access, mcp_url(client.app), now) is not None
    routes = {
        (method, context.path_format)
        for context in iter_route_contexts(client.app.routes)
        if context.path_format is not None
        for method in context.methods or ()
    }
    assert routes >= OPEN_ROUTES | API_ROUTES | USER_PAGES  # so none is listed that isn't there
    mounts = [route.path for route in client.app.routes if isinstance(route, Mount)]
    assert mounts == ["/_browl/static"]  # an app mounted has routes that the walk doesn't see
    assert {("POST", UPLOAD), ("GET", "/_browl/admin/docs/oauth2-redirect")} < routes

    def refusal(method: str, path: str, email: str | None = None, token: str | None = None) -> int | None:
        """Return the status that refuses a request for want of access, 401 for a redirect to sign in; None if none."""
        client.cookies.clear()
        if email is not None:
            client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, email))
        response = client.request(
            method,
            path.format(version="served", hierarchy="classes", slug="classes", _="onto"),
            headers={} if token is None else {"Authorization": f"Bearer {token}"},
        )
        if response.status_code == 303 and response.headers["Location"].startswith(f"{SIGN_IN}?next="):
            return 401
        return response.status_code if response.status_code in (401, 403) else None

    for method, path in sorted(routes):
        route = (method, path)
        listed = ("GET", path) if method == "HEAD" else route
        is_open = listed in OPEN_ROUTES
        assert refusal(*route) == (None if is_open else 401), route
        assert refusal(*route, email=VISITOR) == (None if is_open else 403), route
        for_users = is_open or listed in API_ROUTES | USER_PAGES
        assert refusal(*route, email="user@example.org") == (None if for_users else 403), route
        assert refusal(*route, email=SEED) is None, route
        for whose, token in tokens.items():
            by_token = is_open or listed in API_ROUTES  # the pages take no token
            assert refusal(*route, token=token) == (None if by_token else 403), (*route, whose)
        for invalid in (new_token(), assistants.access):
            assert refusal(*route, token=invalid) == (None if is_open else 401), route


def test_admin_token_on_pages(client: TestClient) -> None:
    """Check that the pages take no API token, not even a read/write one, and say so in JSON."""
    token, _ = client.app.state.api_tokens.create(SEED, "laptop", TokenType.READ_WRITE, datetime.now(UTC))
    response = client.get(UPLOAD, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 403
    assert "API tokens work only on the API" in response.json()["detail"]
    assert response.headers["Cache-Control"] == "no-store"
    response = client.get(UPLOAD, headers={"Authorization": f"Bearer {new_token()}"})
    assert (response.status_code, response.headers["Cache-Control"]) == (401, "no-store")
    assert client.get("/_browl/api/v1/caches", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_user_sign_in(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that a user's sign-in leads to the home page, with no admin links there or elsewhere (U-59)."""
    add_account(data_dir, "user@example.org", Role.USER)
    assert sign_in(client, google, "user@example.org").headers["Location"] == "/onto"
    for path in [TOKENS, API_TOKENS, *PUBLIC_PAGES]:
        page = client.get(path)
        assert page.status_code == 200, path
        assert API_LINK in page.text
        links = set(re.findall(r'(?:href|action)="(/_browl/admin/[^"]*)"', page.text))
        assert links == {SIGN_OUT}, path
    page = client.get(UPLOAD)
    assert page.status_code == 403
    assert "user@example.org, which isn&#39;t an admin&#39;s account." in page.text


@pytest.mark.parametrize(
    ("role", "referer", "location"),
    [
        (Role.USER, "http://example.org/other.org/y?tab=usage", "/other.org/y?tab=usage"),
        (Role.USER, "http://example.org/%C3%A9?q=a%26b", "/%C3%A9?q=a%26b"),
        (Role.USER, "http://example.org", "/"),
        (Role.USER, None, "/onto"),
        (Role.USER, "not a URL", "/onto"),
        (Role.USER, "https://example.org/other.org/y", "/onto"),  # another scheme, port or host: another site
        (Role.USER, "http://example.org:8001/other.org/y", "/onto"),
        (Role.USER, "http://evil.example/other.org/y", "/onto"),
        (Role.USER, "http://example.org//evil.example/", "/onto"),
        (Role.USER, f"http://example.org{UPLOAD}", "/onto"),  # its refusal: they'd only be refused again
        (Role.USER, f"http://example.org/{'a' * 5000}", "/onto"),
        (Role.ADMIN, "http://example.org/other.org/y", UPLOAD),
        (None, "http://example.org/other.org/y", API_ACCESS),  # which says they have no access, and how to get it
    ],
)
def test_sign_in_returns(
    client: TestClient, google: FakeGoogle, data_dir: Path, role: Role | None, referer: str | None, location: str
) -> None:
    """Check that a user returns to the page they signed in from, if it's this site's; others go where they start."""
    if role is not None:
        add_account(data_dir, "someone@example.org", role)
    if referer is not None:
        client.headers["Referer"] = referer
    assert sign_in(client, google, "someone@example.org").headers["Location"] == location


def test_next_before_page(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that a user sent to sign in by a page that needs it goes on to it, not to the page they came from."""
    add_account(data_dir, "user@example.org", Role.USER)
    client.headers["Referer"] = "http://example.org/onto"
    assert sign_in(client, google, "user@example.org", next=TOKENS).headers["Location"] == TOKENS


def test_own_links_current(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that the bar marks "Admin" on every admin page, and "API" on the API section's, and nowhere else.

    For a user, whose only page under `admin/` is their tokens, that's marked "API" too; for an admin, "Admin".
    """
    add_account(data_dir, "user@example.org", Role.USER)
    current = re.compile(r'<li class="own-link"><a href="[^"]*" aria-current="page">([^<]*)</a>')
    named = re.compile(r'<span class="current-browse">: ([^<]*)</span>')  # by the menu's button, on narrow screens
    pages = [UPLOAD, "/_browl/admin/status", "/_browl/admin/users", TOKENS]
    marked: dict[str, dict[str, list[str]]] = {
        SEED: {path: ["Admin"] for path in pages},
        "user@example.org": {TOKENS: ["API"], UPLOAD: []},
        VISITOR: {TOKENS: [], UPLOAD: []},
    }
    everyone: dict[str, list[str]] = {API_ACCESS: ["API"], API_TOKENS: ["API"], "/onto": [], "/_browl/search": []}
    for email, expected in marked.items():
        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, email))
        for path, labels in (expected | everyone).items():
            text = client.get(path).text
            assert (current.findall(text), named.findall(text)) == (labels, labels), (email, path)
        assert not current.search(client.get("/_browl/tree/classes").text)


def test_signed_in_user_skips_google(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that a user already signed in goes on from sign-in, or the callback of an older one, as an admin does."""
    add_account(data_dir, "user@example.org", Role.USER)
    first = start_sign_in(client, google)
    sign_in(client, google, "user@example.org")
    assert client.get(SIGN_IN).headers["Location"] == "/onto"
    assert client.get(SIGN_IN, params={"next": "/onto"}).headers["Location"] == "/onto"
    response = client.get(CALLBACK, params={"code": "c", "state": first["state"]})
    assert (response.status_code, response.headers["Location"]) == (303, "/onto")
    assert len(google.token_requests) == 1


def test_switch_account(client: TestClient, google: FakeGoogle, data_dir: Path) -> None:
    """Check that a user refused an admin page can sign in with another account, which takes the place of theirs."""
    add_account(data_dir, "user@example.org", Role.USER)
    sign_in(client, google, "user@example.org")
    assert f'<a href="{SIGN_IN}?switch=1">Sign in</a> with another account' in client.get(UPLOAD).text
    assert sign_in(client, google, SEED, switch="1").headers["Location"] == UPLOAD
    assert client.get(UPLOAD).status_code == 200


def test_switch_used_once(client: TestClient, google: FakeGoogle) -> None:
    """Check that after a switch of accounts fails, a callback goes on as the account signed in, as without a switch."""
    sign_in(client, google)
    start_sign_in(client, google, switch="1")
    assert client.get(CALLBACK, params={"error": "access_denied"}).status_code == 400
    response = client.get(CALLBACK)
    assert (response.status_code, response.headers["Location"]) == (303, UPLOAD)


def test_sign_in_accounts_unreadable(
    client: TestClient, google: FakeGoogle, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that someone who signs in when the accounts can't be read counts as having no role, and it's logged."""
    query = start_sign_in(client, google)
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("DROP TABLE account")
        connection.execute("DROP TABLE sign_out")
    response = client.get(CALLBACK, params={"code": "the-code", "state": query["state"]})
    assert (response.status_code, response.headers["Location"]) == (303, API_ACCESS)
    assert "Couldn't read the accounts" in caplog.text


def test_sign_in_no_role(client: TestClient, google: FakeGoogle) -> None:
    """Check that someone with no role who signs in lands on the API access page, and is refused the tokens page."""
    assert sign_in(client, google, VISITOR).headers["Location"] == API_ACCESS
    assert f"{VISITOR}, which has no access yet." in client.get(API_ACCESS).text
    page = client.get(TOKENS)
    assert page.status_code == 403
    assert f"{VISITOR}, which hasn&#39;t been given access. An admin can add it" in page.text


def test_under_root_path(data_dir: Path, google: FakeGoogle) -> None:
    """Check sign-in's links and redirects under a root path, with another reserved prefix (S9)."""
    app = auth_app(google, settings={"BASE_URL": "http://example.org/root/", "RESERVED_PREFIX": "_site"})
    with TestClient(app, root_path="/root", follow_redirects=False) as client:
        response = client.get("/root/_site/admin/upload")
        location = urlsplit(response.headers["Location"])
        assert location.path == "/root/_site/admin/sign-in"
        assert parse_qs(location.query) == {"next": ["/_site/admin/upload"]}
        response = client.get("/root/_site/admin/sign-in", params={"next": "/_site/admin/status"})
        query = {name: values[0] for name, values in parse_qs(urlsplit(response.headers["Location"]).query).items()}
        assert query["redirect_uri"] == "http://example.org/root/_site/admin/oidc-callback"
        google.nonce = query["nonce"]
        response = client.get("/root/_site/admin/oidc-callback", params={"code": "c", "state": query["state"]})
        assert response.headers["Location"] == "/root/_site/admin/status"
        page = client.get("/root/_site/admin/upload").text
        assert 'action="/root/_site/admin/sign-out"' in page
        assert '<a href="/root/_site/admin/upload" aria-current="page">Admin</a>' in page
        # No ontology is loaded, so it has no home page: sign-out goes to the search page.
        assert client.post("/root/_site/admin/sign-out").headers["Location"] == "/root/_site/search"
        assert 'href="/root/_site/admin/sign-in"' in client.get("/root/_site/search").text
        add_account(data_dir, "user@example.org", Role.USER)
        for email, page_url, returned in (
            ("user@example.org", "/root/other", "/root/other"),
            ("user@example.org", "/rooted", "/root/_site/search"),
            (VISITOR, "/root/other", "/root/_site/api-access"),
        ):
            headers = {"Referer": f"http://example.org{page_url}"}
            location = urlsplit(client.get("/root/_site/admin/sign-in", headers=headers).headers["Location"])
            query = {name: values[0] for name, values in parse_qs(location.query).items()}
            google.nonce, google.email = query["nonce"], email
            response = client.get("/root/_site/admin/oidc-callback", params={"code": "c", "state": query["state"]})
            assert response.headers["Location"] == returned
            client.cookies.clear()


def test_auth_disabled(data_dir: Path) -> None:
    """Check that with `AUTH_DISABLED` admin routes are open to everyone, and sign-in goes straight to them (O-7)."""
    with TestClient(make_app(), follow_redirects=False) as client:
        assert client.get(UPLOAD).status_code == 200
        assert client.get(STATUS).status_code == 200
        assert client.get(SIGN_IN, params={"next": STATUS}).headers["Location"] == STATUS
        assert client.get(CALLBACK).headers["Location"] == UPLOAD
        page = client.get("/_browl/search").text
        assert ADMIN_LINK in page
        assert SIGN_IN not in page
        assert "Sign out" not in page


def test_safe_next_examples() -> None:
    """Check `safe_next` beyond its doctest: empty and relative values are refused."""
    assert [safe_next(value) for value in [None, "", "x", "/a?b=c"]] == [None, None, None, "/a?b=c"]

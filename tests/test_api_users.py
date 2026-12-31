"""Tests for users who aren't admins, service tokens, and tokens' labels and access (P-72; U-59, A-14, A-15; §2.11).

`tests/test_auth.py` checks which routes those users may use, and `tests/test_users_page.py` how admins manage them.
"""

import dataclasses
import html
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from fastapi import Request

import browl.api_tokens
from browl.accounts import AccountStore, NotAllowedError
from browl.api_tokens import (
    ApiToken,
    DuplicateLabelError,
    TokenStore,
    digest,
    new_token,
    requester,
    token_role,
)
from browl.auth import SESSION_COOKIE
from browl.enums import Role, TokenType
from browl.jobs import STATE_DB
from tests.helpers import (
    AUTH_ON,
    TestClient,
    load_onto,
    make_app,
    service_tokens,
    session_cookie,
    sign_in_as,
    tokens_of,
)

SEED = "seed@example.org"
USER = "user@example.org"
ADMIN = "admin@example.org"
USERS = "/_browl/admin/users"
TOKENS = "/_browl/admin/tokens"
REVOKE = "/_browl/admin/tokens/revoke"
SEARCH = "/_browl/api/v1/search"
"""An API route for reading: without its `q`, 400 for those who may use it."""
CACHES = "/_browl/api/v1/caches"
CHECKED = re.compile(r'name="choice"[^>]* checked')
"""The create form's choice that's checked."""
NOW = datetime(2026, 12, 1, tzinfo=UTC)
READ_ONLY, READ_WRITE = TokenType.READ_ONLY, TokenType.READ_WRITE


@pytest.fixture
def client(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app with authentication on, a user and an added admin; it follows no redirects."""
    with TestClient(make_app(settings=AUTH_ON), follow_redirects=False) as test_client:
        accounts = test_client.app.state.accounts
        accounts.add(USER, Role.USER, SEED, NOW)
        accounts.add(ADMIN, Role.ADMIN, SEED, NOW)
        yield test_client


@pytest.fixture
def store(client: TestClient) -> TokenStore:
    """Return the app's token store."""
    tokens: TokenStore = client.app.state.api_tokens
    return tokens


def post(client: TestClient, data_dir: Path, email: str, path: str, /, **data: str) -> httpx2.Response:
    """Post a form signed in as an email address, from this site's page."""
    sign_in_as(client, data_dir, email)
    response = client.post(path, data=data, headers={"Sec-Fetch-Site": "same-origin"})
    client.cookies.clear()
    return response


def page(client: TestClient, data_dir: Path, email: str, path: str) -> str:
    """Return a page's HTML, unescaped, signed in as an email address."""
    sign_in_as(client, data_dir, email)
    response = client.get(path)
    client.cookies.clear()
    assert response.status_code == 200
    return html.unescape(response.text)


def shown_token(response: httpx2.Response) -> str:
    """Return the new token a page shows."""
    assert response.status_code == 200, response.text
    match = re.search(r'<code class="token" dir="ltr">([^<]+)<', response.text)
    assert match is not None
    return match[1]


def token_id(text: str) -> str:
    """Return the number of the first token a page lists."""
    match = re.search(r'name="id" value="(\d+)"', text)
    assert match is not None
    return match[1]


def allowed(client: TestClient, token: str) -> tuple[bool, bool]:
    """Return whether a token may read the API, and use its admin routes, checking how it's refused.

    An API route answers 400 or 503 to those it lets through: the request lacks a parameter, or there's no ontology.
    """
    headers = {"Authorization": f"Bearer {token}"}
    read, admin = client.get(SEARCH, headers=headers).status_code, client.get(CACHES, headers=headers).status_code
    assert (read, admin) in {(401, 401), (400, 403), (400, 200)}
    return read == 400, admin == 200


@pytest.fixture(autouse=True)
def ontology(client: TestClient) -> None:
    """Load an ontology, so that the API's routes answer."""
    load_onto(client)


def test_user_tokens(client: TestClient, data_dir: Path) -> None:
    """Check that a user creates a token, which reads the API but can't use its admin routes, and revokes it (U-59)."""
    empty = page(client, data_dir, USER, TOKENS)
    assert 'name="choice"' not in empty and "service" not in empty.lower()  # no choice
    token = shown_token(post(client, data_dir, USER, TOKENS, label="laptop"))
    assert allowed(client, token) == (True, False)
    text = page(client, data_dir, USER, TOKENS)
    assert "laptop" in text and token not in text and ">Owner<" not in text
    assert ">Type<" in text and "<td>Read-only</td>" in text
    assert post(client, data_dir, USER, REVOKE, id=token_id(text)).status_code == 303
    assert allowed(client, token) == (False, False)


@pytest.mark.parametrize("kind", ["read-write", "service"])
def test_user_refused_other_kinds(client: TestClient, data_dir: Path, store: TokenStore, kind: str) -> None:
    """Check that a user's request for a read/write or service token is refused, though the page doesn't offer it."""
    response = post(client, data_dir, USER, TOKENS, label="laptop", choice=kind)
    assert response.status_code == 403
    assert "may not create that kind of token" in response.text
    assert 'class="token"' not in response.text
    assert tokens_of(store, USER) == service_tokens(store) == []


def test_revoke_refused_alike(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that revoking a token one can't see gets one 404, which doesn't say what the number is (#351).

    So a user can't tell a service token's number, another account's, a revoked one's, or one never used; nor an admin
    the last two.
    """
    store.accounts.add("other@example.org", Role.USER, SEED, NOW)
    service, others = store.issue(ADMIN, "indexer", NOW)[1].id, store.create(SEED, "theirs", READ_ONLY, NOW)[1].id
    another = store.create("other@example.org", "theirs", READ_ONLY, NOW)[1].id
    numbers: list[int]
    for email, numbers in [(USER, [service, others, another]), (ADMIN, [])]:
        store.create(email, "kept", READ_ONLY, NOW)
        gone = store.create(email, "gone", READ_ONLY, NOW)[1].id
        assert post(client, data_dir, email, REVOKE, id=str(gone)).status_code == 303
        answers = [post(client, data_dir, email, REVOKE, id=str(number)) for number in [*numbers, gone, 2**63 - 1]]
        for answer in answers:
            assert answer.status_code == 404
            assert "You have no such token. It may have been revoked already." in answer.text
            assert "kept" in answer.text
            assert email == ADMIN or ("theirs" not in answer.text and "indexer" not in answer.text)
            assert answer.text == answers[0].text
            headers = [{**each.headers, "set-cookie": None} for each in (answer, answers[0])]  # the session, re-signed
            assert headers[0] == headers[1]
    assert len(service_tokens(store)) == len(tokens_of(store, SEED)) == 1


def test_numbers_not_reused(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that a stale page's Revoke doesn't revoke a token created since the one it lists was revoked (#351)."""
    _, old = store.issue(ADMIN, "old", NOW)
    assert post(client, data_dir, SEED, REVOKE, id=str(old.id)).status_code == 303
    token, new = store.issue(ADMIN, "new", NOW)
    assert new.id > old.id
    assert post(client, data_dir, ADMIN, REVOKE, id=str(old.id)).status_code == 404
    assert allowed(client, token) == (True, False)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("UPDATE account SET role = 'user' WHERE email = ?", (True, False)),
        ("DELETE FROM account WHERE email = ?", (False, False)),
    ],
    ids=["made a user", "removed"],
)
def test_role_checked_on_request(
    client: TestClient, data_dir: Path, store: TokenStore, change: str, expected: tuple[bool, bool]
) -> None:
    """Check that each request with a token has no more than its owner's current role, whatever type is stored.

    The role is changed in the table alone, so the token stays, read/write, as if startup's correction had failed.
    """
    token, _ = store.create(ADMIN, "laptop", READ_WRITE, NOW)
    assert allowed(client, token) == (True, True)
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute(change, (ADMIN,))
    assert [each.type for each in tokens_of(store, ADMIN)] == [READ_WRITE]
    assert allowed(client, token) == expected


def test_admin_chooses_kind(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that an admin's token is their own and read-only unless they choose otherwise, and that they must choose.

    A request with no choice can only be a form gone wrong, so it doesn't make a token whose owner they didn't mean.
    """
    assert 'value="read-only" checked' in page(client, data_dir, ADMIN, TOKENS)
    response = post(client, data_dir, ADMIN, TOKENS, label="none")
    assert response.status_code == 422 and "Choose whose token it is" in response.text
    assert not CHECKED.search(response.text) and tokens_of(store, ADMIN) == []
    token = shown_token(post(client, data_dir, ADMIN, TOKENS, label="one", choice="read-only"))
    assert allowed(client, token) == (True, False)
    token = shown_token(post(client, data_dir, ADMIN, TOKENS, label="two", choice="read-write"))
    assert allowed(client, token) == (True, True)
    assert [each.type for each in tokens_of(store, ADMIN)] == [READ_WRITE, READ_ONLY]
    assert service_tokens(store) == []
    assert post(client, data_dir, ADMIN, TOKENS, label="three", choice="other").status_code == 422
    response = post(client, data_dir, ADMIN, TOKENS, label="two", choice="read-write")
    assert response.status_code == 409 and 'value="read-write" checked' in response.text  # the choice is kept


def test_admin_table(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that an admin's table has everyone's tokens, with whose each is, and who issued it if that's another."""
    store.create(SEED, "mine", READ_WRITE, NOW)
    store.create(ADMIN, "another admin's", READ_ONLY, NOW)
    store.create(USER, "a user's", READ_ONLY, NOW)
    store.create_for(USER, ADMIN, "for a user", NOW)
    store.issue(ADMIN, "indexer", NOW)
    text = page(client, data_dir, SEED, TOKENS)
    rows = [re.sub(r"<[^>]*>|\s+", " ", row).split() for row in text.split("</table>")[0].split("<tr>")[2:]]
    assert [" ".join(row) for row in rows] == [
        f"indexer Service token issued by {ADMIN} Read-only 2026-12-01 00:00 UTC Never Revoke",
        f"for a user {USER} issued by {ADMIN} Read-only 2026-12-01 00:00 UTC Never Revoke",
        f"a user's {USER} Read-only 2026-12-01 00:00 UTC Never Revoke",
        f"another admin's {ADMIN} Read-only 2026-12-01 00:00 UTC Never",
        "mine You Read/write 2026-12-01 00:00 UTC Never Revoke",
    ]
    assert "Another admin's tokens can\n  only be revoked by that admin." in text


@pytest.mark.parametrize(
    ("email", "choice", "text"),
    [
        (USER, "read-only", "Your new token, “x” (Read-only)."),
        (ADMIN, "read-write", "Your new token, “x” (Read/write)."),
        (ADMIN, "service", "Your new service token, “x” (Read-only)."),
    ],
)
def test_new_token_described(client: TestClient, data_dir: Path, email: str, choice: str, text: str) -> None:
    """Check that a new token's label and type are shown with it, the one time it's shown (A-15)."""
    response = post(client, data_dir, email, TOKENS, label="x", choice=choice)
    assert text in re.sub(r"<[^>]*>", "", response.text)


def test_service_token(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that a service token outlives the admin who issued it, and any admin can revoke it (A-15)."""
    token = shown_token(post(client, data_dir, ADMIN, TOKENS, label="indexer", choice="service"))
    [row] = service_tokens(store)
    assert (row.owner, row.issuer, row.type, row.label) == (None, ADMIN, READ_ONLY, "indexer")
    assert (
        page(client, data_dir, SEED, USERS).count("They issued 1 token to a service or another user, which will keep")
        == 2
    )
    assert post(client, data_dir, SEED, f"{USERS}/remove", email=ADMIN).status_code == 303
    assert allowed(client, token) == (True, False)
    assert token not in page(client, data_dir, SEED, TOKENS)
    assert post(client, data_dir, SEED, REVOKE, id=str(row.id)).status_code == 303
    assert allowed(client, token) == (False, False)


def test_labels(client: TestClient, data_dir: Path) -> None:
    """Check that a label is needed, unique among an owner's tokens, or the service tokens, and free once revoked."""
    for email, kind in [(USER, "read-only"), (ADMIN, "read-only"), (ADMIN, "service")]:  # each may use the same label
        assert post(client, data_dir, email, TOKENS, label=" ", choice=kind).status_code == 422
        shown_token(post(client, data_dir, email, TOKENS, label="ci", choice=kind))
        response = post(client, data_dir, email, TOKENS, label=" ci ", choice=kind)
        assert response.status_code == 409
        whose = "There's a service token" if kind == "service" else "You have a token"
        assert f"{whose} labeled “ci” already" in html.unescape(response.text)
    assert post(client, data_dir, SEED, TOKENS, label="ci", choice="service").status_code == 409  # whoever issued it
    post(client, data_dir, USER, REVOKE, id=token_id(page(client, data_dir, USER, TOKENS)))
    shown_token(post(client, data_dir, USER, TOKENS, label="ci"))


@pytest.mark.parametrize("owner", [USER, None])
def test_labels_unique_in_table(client: TestClient, data_dir: Path, owner: str | None) -> None:
    """Check that the table itself refuses a repeated or empty label, and a read/write service token."""
    insert = "INSERT INTO api_token (digest, owner, issuer, type, label, created_at) VALUES (?, ?, ?, ?, ?, '')"
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection:
        connection.execute(insert, ("1", owner, SEED, "read-only", "ci"))
        for label in ("ci", "", None):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(insert, ("2", owner, SEED, "read-only", label))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(insert, ("2", None, SEED, "read-write", "other"))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(insert, ("2", owner, None, "read-only", "other"))


def test_concurrent_labels(store: TokenStore) -> None:
    """Check that of several requests at once to create a token with one label, one succeeds."""
    start = threading.Barrier(8)

    def create(_: int) -> bool:
        start.wait()
        try:
            store.create(USER, "ci", READ_ONLY, NOW)
        except DuplicateLabelError:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sorted(pool.map(create, range(8))) == [False] * 7 + [True]
    assert len(tokens_of(store, USER)) == 1


def test_removed_user(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that removing a user ends their tokens and session at once, and adding them back revives no token."""
    token, _ = store.create(USER, "laptop", READ_ONLY, NOW)
    session = {"Cookie": f"{SESSION_COOKIE}={session_cookie(data_dir, USER)}"}
    assert client.get(SEARCH, headers=session).status_code == 400  # let through, without its `q`
    assert post(client, data_dir, SEED, f"{USERS}/remove", email=USER).status_code == 303
    assert allowed(client, token) == (False, False)
    assert client.get(SEARCH, headers=session).status_code == 403
    assert client.get(TOKENS, headers=session).status_code == 403
    assert post(client, data_dir, SEED, USERS, email=USER).status_code == 303
    assert allowed(client, token) == (False, False)


def test_change_of_role_keeps_tokens(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that an admin made a user keeps their tokens, all read-only from then on, even if made an admin again.

    A user made an admin keeps theirs, read-only too. The service tokens they issued don't change.
    """
    tokens = [store.create(ADMIN, access, access, NOW)[0] for access in TokenType]
    service, _ = store.issue(ADMIN, "indexer", NOW)
    assert [allowed(client, token) for token in tokens] == [(True, False), (True, True)]
    for role in (Role.USER, Role.ADMIN):
        assert post(client, data_dir, SEED, f"{USERS}/role", email=ADMIN, role=role).status_code == 303
        assert [allowed(client, token) for token in (*tokens, service)] == [(True, False)] * 3
        assert {token.type for token in tokens_of(store, ADMIN)} == {READ_ONLY}


def test_demotion_undone_whole(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that an admin's role isn't changed if their tokens can't be made read-only: both are one transaction."""
    store.create(ADMIN, "laptop", READ_WRITE, NOW)
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("CREATE TRIGGER no BEFORE UPDATE ON api_token BEGIN SELECT RAISE(ABORT, 'no'); END")
    response = post(client, data_dir, SEED, f"{USERS}/role", email=ADMIN, role="user")
    assert response.status_code == 500
    assert f"{ADMIN} couldn't be made a user" in html.unescape(response.text)
    assert store.accounts.account(ADMIN).role is Role.ADMIN


def test_role_checked_when_created(store: TokenStore) -> None:
    """Check that the store refuses a token to an account whose role doesn't allow it, e.g. one just demoted."""
    store.accounts.set_role(ADMIN, Role.USER, SEED)
    with pytest.raises(NotAllowedError):
        store.create(ADMIN, "late", READ_WRITE, NOW)
    with pytest.raises(NotAllowedError):
        store.issue(ADMIN, "late", NOW)
    store.accounts.remove(ADMIN, SEED)
    with pytest.raises(NotAllowedError):
        store.create(ADMIN, "late", READ_ONLY, NOW)
    assert tokens_of(store, ADMIN) == service_tokens(store) == []


def test_token_waits_for_demotion(store: TokenStore) -> None:
    """Check that a read/write token asked for while its owner is being demoted is refused, once that's done."""
    with ThreadPoolExecutor() as pool:
        with store.accounts._transaction() as connection:
            creation = pool.submit(store.create, ADMIN, "late", READ_WRITE, NOW)
            time.sleep(0.1)  # long enough to check the role too soon, if the check weren't in the insert's transaction
            connection.execute("UPDATE account SET role = 'user' WHERE email = ?", (ADMIN,))
        with pytest.raises(NotAllowedError):
            creation.result()
    assert tokens_of(store, ADMIN) == []


def test_demotion_waits_for_token(store: TokenStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an admin demoted while their read/write token is being created has it made read-only."""
    role_in = store.accounts.role_in
    demotions: list[Future[bool]] = []

    def slow_role_in(connection: sqlite3.Connection, email: str) -> Role | None:
        role = role_in(connection, email)
        if not demotions:  # the creation's check: demote its owner before it inserts the token
            demotions.append(pool.submit(store.accounts.set_role, ADMIN, Role.USER, SEED))
            time.sleep(0.1)
        return role

    monkeypatch.setattr(store.accounts, "role_in", slow_role_in)
    with ThreadPoolExecutor() as pool:
        store.create(ADMIN, "laptop", READ_WRITE, NOW)
        assert demotions[0].result()
    assert [token.type for token in tokens_of(store, ADMIN)] == [READ_ONLY]


def test_removal_undone_whole(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that an account isn't removed if its tokens can't be deleted: both are one transaction."""
    store.create(USER, "laptop", READ_ONLY, NOW)
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("CREATE TRIGGER no BEFORE DELETE ON api_token BEGIN SELECT RAISE(ABORT, 'no'); END")
    assert post(client, data_dir, SEED, f"{USERS}/remove", email=USER).status_code == 500
    assert USER in [account.email for account in store.accounts.listed()]


@pytest.mark.parametrize(
    ("token_type", "owner_role", "expected"),
    [
        (READ_ONLY, None, None),
        (READ_ONLY, Role.USER, Role.USER),
        (READ_ONLY, Role.ADMIN, Role.USER),
        (READ_WRITE, None, None),
        (READ_WRITE, Role.USER, Role.USER),
        (READ_WRITE, Role.ADMIN, Role.ADMIN),
    ],
)
def test_token_role(token_type: TokenType, owner_role: Role | None, expected: Role | None) -> None:
    """Check that a request has the lesser of its token's type and its owner's role; a service token only reads."""
    assert token_role(ApiToken(1, "a@example.org", "a@example.org", token_type, "x", NOW, None), owner_role) is expected
    assert token_role(ApiToken(1, None, "a@example.org", token_type, "x", NOW, None), owner_role) is Role.USER


def test_too_many_service_tokens(
    client: TestClient, data_dir: Path, store: TokenStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that service tokens are capped together, whoever issued them, apart from admins' own."""
    monkeypatch.setattr(browl.api_tokens, "MAX_TOKENS", 1)
    store.create(SEED, "own", READ_ONLY, NOW)
    store.issue(ADMIN, "one", NOW)
    response = post(client, data_dir, SEED, TOKENS, label="two", choice="service")
    assert response.status_code == 409
    assert "the most allowed" in response.text


def test_log_lines(client: TestClient, data_dir: Path, store: TokenStore, caplog: pytest.LogCaptureFixture) -> None:
    """Check that logs name tokens by number, label and whose they are, and never show a token."""
    with caplog.at_level(logging.DEBUG):
        service = shown_token(post(client, data_dir, ADMIN, TOKENS, label="indexer", choice="service"))
        own = shown_token(post(client, data_dir, USER, TOKENS, label="laptop"))
        assert allowed(client, service) == allowed(client, own) == (True, False)
        [row] = service_tokens(store)
        [users] = tokens_of(store, USER)
        stored = (data_dir / STATE_DB).read_bytes().decode("latin-1")
        post(client, data_dir, SEED, REVOKE, id=str(row.id))
        post(client, data_dir, USER, REVOKE, id=str(users.id))
    names = [
        f"API token {row.id} ('indexer') for a service, issued by {ADMIN}",
        f"API token {users.id} ('laptop') of {USER}",
    ]
    sly = dataclasses.replace(users, label=f"x') of {ADMIN}, issued by “{SEED}” (\"y")
    assert str(sly) == f"API token {users.id} ('x\\') of {ADMIN}, issued by “{SEED}” (\"y') of {USER}"
    assert [requester(Request({"type": "http", "state": {"api_token": each}})) for each in (row, users)] == names
    assert f"{names[0]} created by {ADMIN}: read-only" in caplog.text
    assert f"{names[1]} created by {USER}: read-only" in caplog.text
    assert f"{names[0]} revoked by {SEED}" in caplog.text and f"{names[1]} revoked by {USER}" in caplog.text
    for token in (service, own):
        assert token not in caplog.text and token not in stored
        assert digest(token) in stored


def test_auth_disabled(data_dir: Path) -> None:
    """Check that with `AUTH_DISABLED` no token is made or revoked, though a session is left from before."""
    with TestClient(make_app(), follow_redirects=False) as client:
        store: TokenStore = client.app.state.api_tokens
        for kind in ("read-only", "read-write", "service"):
            assert client.post(TOKENS, data={"label": "x", "choice": kind}).status_code == 409
            assert post(client, data_dir, SEED, TOKENS, label="x", choice=kind).status_code == 409
        assert "Create a token" not in client.get(TOKENS).text
        assert service_tokens(store) == tokens_of(store, SEED) == []
        before = TokenStore(AccountStore(data_dir / STATE_DB, [SEED]))
        for _, row in (before.create(SEED, "own", READ_ONLY, NOW), before.issue(SEED, "service", NOW)):
            response = post(client, data_dir, SEED, REVOKE, id=str(row.id))
            assert response.status_code == 404 and "You have no such token." in response.text
        assert len(tokens_of(store, SEED)) == len(service_tokens(store)) == 1
        assert client.get(CACHES, headers={"Authorization": f"Bearer {new_token()}"}).status_code == 200

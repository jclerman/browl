"""Tests for the tokens admins manage for users: on the tokens page, and with users through the API (P-73, A-16).

`tests/test_api_users.py` tests users' own tokens and service tokens, and `tests/test_auth.py` who may use which route.
"""

import html
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx2
import pytest

import browl.api_tokens
from browl.accounts import AccountStore, ListedAccount, NotAllowedError, NotAUserError, OwnerIsAdminError
from browl.api import MAX_BODY_BYTES
from browl.api_tokens import ApiToken, TokenStore, new_token
from browl.auth import SESSION_COOKIE
from browl.enums import Role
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
from tests.test_api_users import (
    ADMIN,
    CHECKED,
    NOW,
    READ_ONLY,
    READ_WRITE,
    REVOKE,
    SEED,
    TOKENS,
    USER,
    USERS,
    allowed,
    page,
    post,
    shown_token,
)

OTHER = "other@example.org"
"""Another user who isn't an admin."""
VISITOR = "visitor@example.org"
"""Someone with no role."""
API_USERS = "/_browl/api/v1/users"
API_TOKENS = "/_browl/api/v1/users/tokens"
SAME_SITE = {"Sec-Fetch-Site": "same-origin"}

type Send = Callable[..., httpx2.Response]


@pytest.fixture
def client(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app with an ontology, a seed admin, an added one and two users; it follows no redirects."""
    with TestClient(make_app(settings=AUTH_ON), follow_redirects=False) as test_client:
        accounts = test_client.app.state.accounts
        for email, role in ((USER, Role.USER), (OTHER, Role.USER), (ADMIN, Role.ADMIN)):
            accounts.add(email, role, SEED, NOW)
        load_onto(test_client)
        yield test_client


@pytest.fixture
def store(client: TestClient) -> TokenStore:
    """Return the app's token store."""
    tokens: TokenStore = client.app.state.api_tokens
    return tokens


@pytest.fixture(params=["token", "session"])
def api(request: pytest.FixtureRequest, client: TestClient, data_dir: Path, store: TokenStore) -> Send:
    """Return a function that sends an API request as the added admin, by read/write token or by session."""
    if request.param == "token":
        headers = {"Authorization": f"Bearer {store.create(ADMIN, 'script', READ_WRITE, NOW)[0]}"}
    else:
        headers = SAME_SITE | {"Cookie": f"{SESSION_COOKIE}={session_cookie(data_dir, ADMIN)}"}

    def send(method: str, path: str, **kwargs: object) -> httpx2.Response:
        client.cookies.clear()
        response: httpx2.Response = client.request(method, path, headers=headers, **kwargs)  # type: ignore[arg-type]  # any
        return response

    return send


def everything(store: TokenStore) -> list[ApiToken]:
    """Return every token there is, as an admin sees them."""
    return [listed.token for listed in store.visible_to(SEED)[1]]


def state(store: TokenStore) -> tuple[list[str], list[ListedAccount]]:
    """Return the tokens there are, by number, label, owner and issuer, not last use, and the accounts listed."""
    return [str(token) for token in everything(store)], store.accounts.listed()


def create_for(client: TestClient, data_dir: Path, by: str, owner: str, label: str = "ci") -> httpx2.Response:
    """Ask for a user's token on the page, signed in as an email address."""
    return post(client, data_dir, by, TOKENS, label=label, choice="user", owner=owner)


# On the page.


def test_token_for_user(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that an admin creates a user's token, which works though they never signed in, and they can revoke it."""
    assert f"<option>{USER}</option>" in page(client, data_dir, ADMIN, TOKENS)
    response = create_for(client, data_dir, ADMIN, USER, "laptop")
    token = shown_token(response)
    assert response.headers["Cache-Control"] == "no-store"
    shown = " ".join(html.unescape(re.sub(r"<[^>]*>", "", response.text)).split())
    assert f"New token for {USER}, “laptop” (Read-only). Copy it now: it isn't shown again. Send it" in shown
    assert allowed(client, token) == (True, False)
    [row] = tokens_of(store, USER)
    assert (row.owner, row.issuer, row.type) == (USER, ADMIN, READ_ONLY)
    text = page(client, data_dir, USER, TOKENS)
    assert f'<td>laptop <span class="note">issued by {ADMIN}</span></td>' in text and token not in text
    assert page(client, data_dir, OTHER, TOKENS).count("laptop") == 0
    assert post(client, data_dir, USER, REVOKE, id=str(row.id)).status_code == 303
    assert allowed(client, token) == (False, False)


CONTROL = {
    (USER, USER): True,
    (USER, OTHER): False,
    (USER, ADMIN): False,
    (USER, None): False,
    (ADMIN, USER): True,
    (ADMIN, ADMIN): True,
    (ADMIN, SEED): False,
    (ADMIN, None): True,
}
"""Whether an account, first, may create and revoke the tokens of an owner, second, None for services: the issue's
table, for both kinds of account (#349)."""


@pytest.mark.parametrize(("actor", "owner"), CONTROL)
def test_control_on_page(client: TestClient, data_dir: Path, store: TokenStore, actor: str, owner: str | None) -> None:
    """Check who sees, creates and revokes each kind of token on the page, and that Revoke is offered to match."""
    controlled = CONTROL[actor, owner]
    _, row = store.issue(SEED, "it", NOW) if owner is None else store.create(owner, "it", READ_ONLY, NOW)
    text = page(client, data_dir, actor, TOKENS)
    assert ("<td>it" in text) == (actor == ADMIN or owner == actor)
    assert (f'name="id" value="{row.id}"' in text) == controlled
    if owner is None:
        response = post(client, data_dir, actor, TOKENS, label="new", choice="service")
    elif owner == actor:
        response = post(client, data_dir, actor, TOKENS, label="new", choice="read-only")
    else:
        response = create_for(client, data_dir, actor, owner, "new")
    assert response.status_code == (200 if controlled else 403)
    assert ("new" in [each.label for each in everything(store)]) == controlled
    response = post(client, data_dir, actor, REVOKE, id=str(row.id))
    assert response.status_code == (303 if controlled else 403 if actor == ADMIN else 404)
    assert (row in everything(store)) != controlled


@pytest.mark.parametrize(
    ("owner", "status", "message"),
    [
        (VISITOR, 404, f"{VISITOR} isn't a user. Add them on the Users page first."),
        (SEED, 403, f"{SEED} is an admin, and only they can create their tokens."),
        (ADMIN, 403, f"{ADMIN} is an admin, and only they can create their tokens."),  # their own: another choice
        ("no one", 422, "“no one” isn't an email address."),
        (" ", 422, "Choose the user it's for."),
    ],
)
def test_owner_refused(
    client: TestClient, data_dir: Path, store: TokenStore, owner: str, status: int, message: str
) -> None:
    """Check that a token is created only for a user's address, the page saying why, whatever the request gives."""
    response = create_for(client, data_dir, ADMIN, owner)
    text = html.unescape(response.text)
    assert (response.status_code, everything(store)) == (status, [])
    assert message in text and 'value="user" checked' in text and " selected>" not in text


@pytest.mark.parametrize("choice", ["read-only", "read-write", "service"])
def test_owner_with_other_choice(client: TestClient, data_dir: Path, store: TokenStore, choice: str) -> None:
    """Check that a user counts only with the choice of a user's token, as the page hides it with any other."""
    response = post(client, data_dir, ADMIN, TOKENS, label="ci", choice=choice, owner=USER)
    [row] = everything(store)
    assert (response.status_code, row.owner) == (200, None if choice == "service" else ADMIN)


def test_users_offered(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that the form offers the users who aren't admins, keeps the choice on an error, or says there's none."""
    offered = [account.email for account in store.accounts.users()]
    assert offered
    options = re.findall(r"<option( selected)?>([^<]+)</option>", page(client, data_dir, ADMIN, TOKENS))
    assert options == [("", email) for email in offered]
    refused = post(client, data_dir, ADMIN, TOKENS, label=" ", choice="user", owner=USER)
    assert refused.status_code == 422 and f"<option selected>{USER}</option>" in refused.text
    for email in offered:
        store.accounts.remove(email, SEED)
    text = page(client, data_dir, ADMIN, TOKENS)
    assert "There are no users who aren't admins." in text and 'value="user" disabled' in text
    assert "<select" not in text
    # Refused for a user who was the last: with no choice checked, as a browser wouldn't send this one again.
    lost = create_for(client, data_dir, ADMIN, USER)
    assert lost.status_code == 404 and 'value="user" disabled' in lost.text and not CHECKED.search(lost.text)


def test_user_learns_nothing(client: TestClient, data_dir: Path) -> None:
    """Check that a user asking for someone's token gets one answer, whether or not the address has a role."""
    answers = [create_for(client, data_dir, USER, owner) for owner in (OTHER, ADMIN, SEED, VISITOR)]
    texts = {
        answer.text.replace(owner, "") for answer, owner in zip(answers, (OTHER, ADMIN, SEED, VISITOR), strict=True)
    }
    assert {answer.status_code for answer in answers} == {403} and len(texts) == 1
    assert "token-owner" not in answers[0].text


def test_users_labels_and_limit(
    client: TestClient, data_dir: Path, store: TokenStore, monkeypatch: pytest.MonkeyPatch, api: Send
) -> None:
    """Check that a user's tokens, whoever creates them, count to one limit, and share one set of labels."""
    monkeypatch.setattr(browl.api_tokens, "MAX_TOKENS", 2)
    store.create(USER, "ci", READ_ONLY, NOW)
    response = create_for(client, data_dir, ADMIN, USER)
    assert response.status_code == 409
    assert f"{USER} has a token labeled “ci” already" in html.unescape(response.text)
    response = api("POST", API_TOKENS, json={"email": USER, "label": "ci"})
    assert (response.status_code, response.json()["detail"]) == (409, "The user has a token with that label already.")
    shown_token(create_for(client, data_dir, ADMIN, USER, "two"))
    response = create_for(client, data_dir, ADMIN, USER, "three")
    assert response.status_code == 409 and f"{USER} holds 2 tokens, the most allowed" in response.text
    response = api("POST", API_TOKENS, json={"email": USER, "label": "three"})
    assert response.status_code == 409 and "the most allowed" in response.json()["detail"]
    assert post(client, data_dir, USER, TOKENS, label="three").status_code == 409
    shown_token(create_for(client, data_dir, ADMIN, OTHER))  # another user's label and count are apart


def test_gmail_addresses(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that a Gmail address is taken with any dots, and shown as the Users page lists it.

    As a token's owner, its issuer, whoever is looking at the page, and who added a user.
    """
    store.accounts.add("j.doe@gmail.com", Role.USER, SEED, NOW)
    response = create_for(client, data_dir, ADMIN, "JD.oe@gmail.com")
    shown_token(response)
    assert "New token for j.doe@gmail.com" in response.text and "<td>j.doe@gmail.com" in response.text
    assert [token.issuer for token in tokens_of(store, "j.doe@gmail.com")] == [ADMIN]
    [row] = tokens_of(store, "j.doe@gmail.com")
    own = page(client, data_dir, "J.Doe@gmail.com", TOKENS)
    assert "<td>ci <span" in own and f'name="id" value="{row.id}"' in own
    # The same person as an admin: theirs is "You", and what they issue and add names them as they're listed.
    store.accounts.set_role("j.doe@gmail.com", Role.ADMIN, SEED)
    assert "<td>You <span" in page(client, data_dir, "jdo.e@gmail.com", TOKENS)
    shown_token(create_for(client, data_dir, "jdo.e@gmail.com", USER))
    assert f'<td>{USER} <span class="note">issued by j.doe@gmail.com<' in page(client, data_dir, ADMIN, TOKENS)
    token, _ = store.create("j.doe@gmail.com", "script", READ_WRITE, NOW)
    added = client.post(API_USERS, json={"email": VISITOR}, headers={"Authorization": f"Bearer {token}"})
    assert added.status_code == 201
    assert " by j.doe@gmail.com</td>" in page(client, data_dir, ADMIN, USERS)


# The owner's and the admin's current roles.


def test_control_follows_role(client: TestClient, data_dir: Path, store: TokenStore, api: Send) -> None:
    """Check that a user made an admin alone controls their tokens, and one made a user again no longer does."""
    row = store.create_for(USER, ADMIN, "ci", NOW)[1]
    offered = f'name="id" value="{row.id}"'
    assert offered in page(client, data_dir, ADMIN, TOKENS)
    store.accounts.set_role(USER, Role.ADMIN, SEED)  # after the page loaded, with its Revoke and its address
    assert post(client, data_dir, ADMIN, REVOKE, id=str(row.id)).status_code == 403
    assert create_for(client, data_dir, ADMIN, USER, "late").status_code == 403
    assert api("DELETE", API_TOKENS, params={"id": row.id}).status_code == 404
    assert api("POST", API_TOKENS, json={"email": USER, "label": "late"}).status_code == 404
    assert offered not in page(client, data_dir, ADMIN, TOKENS)
    assert tokens_of(store, USER) == [row]
    store.accounts.set_role(USER, Role.USER, SEED)
    assert offered in page(client, data_dir, ADMIN, TOKENS)
    assert post(client, data_dir, ADMIN, REVOKE, id=str(row.id)).status_code == 303
    assert tokens_of(store, USER) == []


USER_CHANGES: dict[str, Callable[[TokenStore, int], object]] = {
    "create": lambda store, _: store.create_for(USER, ADMIN, "late", NOW),
    "revoke": lambda store, number: store.revoke(ADMIN, number),
    "revoke by API": lambda store, number: store.revoke_users_token(ADMIN, number),
    "remove by API": lambda store, _: store.accounts.remove_user(USER, ADMIN),
}
"""What an admin may do to a user, but not to an admin."""
CHANGES = USER_CHANGES | {"issue": lambda store, _: store.issue(ADMIN, "late", NOW)}
"""What only an admin may do: `USER_CHANGES`, and issuing a service token."""


@pytest.mark.parametrize("change", USER_CHANGES)
def test_waits_for_promotion(store: TokenStore, change: str) -> None:
    """Check that a change to a user asked for while they're being made an admin is refused, once that's done."""
    _, row = store.create(USER, "ci", READ_ONLY, NOW)
    with ThreadPoolExecutor() as pool:
        with store.accounts._transaction() as connection:
            asked = pool.submit(CHANGES[change], store, row.id)
            time.sleep(0.1)  # long enough to check the role too soon, if the check weren't in the write's transaction
            connection.execute("UPDATE account SET role = 'admin' WHERE email = ?", (USER,))
        if change == "revoke by API":
            assert asked.result() is None
        else:
            with pytest.raises(NotAUserError):
                asked.result()
    assert tokens_of(store, USER) == [row]
    assert store.accounts.account(USER).role is Role.ADMIN


@pytest.mark.parametrize("change", CHANGES)
def test_waits_for_demotion_of_actor(store: TokenStore, change: str) -> None:
    """Check that a change asked for while the admin asking is losing the role is refused, once that's done."""
    _, row = store.create(USER, "ci", READ_ONLY, NOW)
    with ThreadPoolExecutor() as pool:
        with store.accounts._transaction() as connection:
            asked = pool.submit(CHANGES[change], store, row.id)
            time.sleep(0.1)  # as above
            connection.execute("UPDATE account SET role = 'user' WHERE email = ?", (ADMIN,))
        if change == "revoke":
            assert asked.result() is None
        else:
            with pytest.raises(NotAllowedError):
                asked.result()
    assert everything(store) == [row]
    assert store.accounts.account(USER).role is Role.USER


@pytest.mark.parametrize("removed", [False, True], ids=["made a user", "removed"])
@pytest.mark.parametrize(
    ("path", "data"),
    [
        (TOKENS, {"label": "late", "choice": "user", "owner": USER}),
        (REVOKE, {"id": "1"}),
        (API_USERS, {"email": VISITOR}),
        (API_TOKENS, {"email": USER, "label": "late"}),
    ],
)
def test_role_lost_during_request(
    client: TestClient, data_dir: Path, store: TokenStore, path: str, data: dict[str, str], removed: bool
) -> None:
    """Check that an admin made a user, or removed, once their request has started can't finish it.

    Nor do they see the admin's page: a user gets their own, and someone removed the page that refuses them.
    """
    _, row = store.create(OTHER, "someone's", READ_ONLY, NOW)
    assert row.id == 1
    is_api = path.startswith("/_browl/api/")

    def body() -> Iterator[bytes]:
        if removed:
            store.accounts.remove(ADMIN, SEED)
        else:
            store.accounts.set_role(ADMIN, Role.USER, SEED)
        yield (httpx2.Request("POST", "http://x", json=data).content if is_api else urlencode(data).encode())

    sign_in_as(client, data_dir, ADMIN)
    kind = "application/json" if is_api else "application/x-www-form-urlencoded"
    response = client.post(path, content=body(), headers=SAME_SITE | {"Content-Type": kind})
    assert response.status_code == (404 if path == REVOKE and not removed else 403)
    assert is_api or ("<h1>API tokens and MCP connections</h1>" in response.text) != removed
    assert is_api or removed or '<nav class="section-tabs" aria-label="API">' in response.text
    assert everything(store) == [row]
    assert "someone&#39;s" not in response.text and "token-owner" not in response.text
    assert VISITOR not in [each.email for each in store.accounts.listed()]


# Removing users and admins.


def test_removals(client: TestClient, data_dir: Path, store: TokenStore, api: Send) -> None:
    """Check that a user's token ends with them, not with the admin who issued it, which the question says (A-16)."""
    token, _ = store.create_for(USER, SEED, "ci", NOW)
    others = [store.create_for(OTHER, ADMIN, label, NOW)[0] for label in ("one", "two")]
    service, _ = store.issue(ADMIN, "indexer", NOW)
    store.create(ADMIN, "own", READ_ONLY, NOW)  # not counted: it's deleted with them
    said = "They issued 3 tokens to services or other users, which will keep working until revoked."
    assert page(client, data_dir, SEED, USERS).count(said) == 2  # on Make user, and on Remove
    assert allowed(client, token) == (True, False)
    assert api("DELETE", API_USERS, params={"email": USER}).status_code == 204
    assert allowed(client, token) == (False, False)
    assert post(client, data_dir, SEED, f"{USERS}/remove", email=ADMIN).status_code == 303
    assert [allowed(client, each) for each in (*others, service)] == [(True, False)] * 3
    assert tokens_of(store, ADMIN) == []


# The API.


def test_api_script(client: TestClient, store: TokenStore, api: Send) -> None:
    """Check that an admin adds a user, creates, lists and revokes their tokens, and removes them, through the API."""
    added = api("POST", API_USERS, json={"email": " New@Example.org "})
    assert (added.status_code, added.json()["email"]) == (201, "new@example.org")
    assert added.json() in api("GET", API_USERS).json()
    assert [each["email"] for each in api("GET", API_USERS).json()] == ["new@example.org", OTHER, USER]
    created = api("POST", API_TOKENS, json={"email": "new@example.org", "label": "ci"})
    assert created.status_code == 201
    token = created.json()["token"]
    assert allowed(client, token) == (True, False)
    listed = api("GET", API_TOKENS, params={"email": "new@example.org"})
    [row] = listed.json()
    assert row | {"created_at": None, "last_used_at": None} == {
        "id": created.json()["id"],
        "label": "ci",
        "type": "read-only",
        "issuer": ADMIN,
        "created_at": None,
        "last_used_at": None,
    }
    assert row["created_at"] == created.json()["created_at"]
    assert created.json()["last_used_at"] is None and row["last_used_at"] is not None
    for response in (added, created, listed, api("GET", API_USERS)):
        assert response.headers["Cache-Control"] == "no-store"
    revoked = api("DELETE", API_TOKENS, params={"id": row["id"]})
    assert (revoked.status_code, revoked.content) == (204, b"")
    assert allowed(client, token) == (False, False)
    assert api("DELETE", API_TOKENS, params={"id": row["id"]}).status_code == 404
    assert api("DELETE", API_USERS, params={"email": "new@example.org"}).status_code == 204
    assert api("DELETE", API_USERS, params={"email": "new@example.org"}).status_code == 404
    [adder] = {each.added_by for each in store.accounts.listed()}
    assert adder == SEED


def test_api_control(store: TokenStore, api: Send) -> None:
    """Check that through the API an admin controls only users' tokens, not their own, other admins' or services'."""
    before = store.accounts.listed()
    kept = [store.create(owner, "own", kind, NOW)[1] for owner, kind in ((ADMIN, READ_ONLY), (SEED, READ_WRITE))]
    kept.append(store.issue(ADMIN, "indexer", NOW)[1])
    _, users = store.create(USER, "ci", READ_ONLY, NOW)
    answers = [api("DELETE", API_TOKENS, params={"id": row.id}) for row in kept]
    answers.append(api("DELETE", API_TOKENS, params={"id": 999}))
    assert {re.sub(r"\d+", "N", answer.text) for answer in answers} == {
        '{"detail":"No user has a token with the number N."}'
    }
    assert {answer.status_code for answer in answers} == {404}
    for owner in (ADMIN, SEED, VISITOR):
        gone = api("DELETE", API_USERS, params={"email": owner})
        listed = api("GET", API_TOKENS, params={"email": owner})
        created = api("POST", API_TOKENS, json={"email": owner, "label": "new"})
        detail = {"detail": f"{owner} isn't a user's address. The API doesn't manage admins or their tokens."}
        assert [(each.status_code, each.json()) for each in (gone, listed, created)] == [(404, detail)] * 3
    for owner in (ADMIN, SEED, USER):
        response = api("POST", API_USERS, json={"email": owner})
        assert (response.status_code, response.json()["detail"]) == (409, f"{owner} has access already.")
    assert [each["email"] for each in api("GET", API_USERS).json()] == [OTHER, USER]
    assert store.accounts.listed() == before
    assert api("DELETE", API_TOKENS, params={"id": users.id}).status_code == 204
    assert {*kept} <= {*everything(store)} and users not in everything(store)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (API_USERS, {"email": VISITOR, "role": "admin"}),
        (API_USERS, {"email": "not an address"}),
        (API_USERS, {}),
        (API_TOKENS, {"email": USER, "label": "ci", "type": "read-write"}),
        (API_TOKENS, {"email": USER, "label": "ci", "choice": "service"}),
        (API_TOKENS, {"email": None, "label": "ci"}),
        (API_TOKENS, {"label": "ci"}),
        (API_TOKENS, {"email": USER, "label": " "}),
        (API_TOKENS, {"email": USER, "label": "a\nb"}),
    ],
)
def test_api_bad_body(store: TokenStore, api: Send, path: str, body: dict[str, object]) -> None:
    """Check that a body asking for a role, a type or a service token, or missing a part, is refused, not ignored."""
    before = state(store)
    response = api("POST", path, json=body)
    assert response.status_code == 400 and isinstance(response.json()["detail"], list)
    assert state(store) == before


@pytest.mark.parametrize(
    "body",
    ['{"email": "\\ud800"}', '{"email": NaN}', f'{{"email": {"[" * 900}{"]" * 900}}}', '{"email": {"a": 1e999}}'],
)
def test_api_unanswerable_body(client: TestClient, data_dir: Path, store: TokenStore, body: str) -> None:
    """Check that a body that JSON can't carry back is refused as any bad one is, saying where, but not repeated."""
    sign_in_as(client, data_dir, SEED)
    response = client.post(API_USERS, content=body, headers=SAME_SITE | {"Content-Type": "application/json"})
    [error] = response.json()["detail"]
    assert (response.status_code, error.keys(), error["loc"]) == (400, {"type", "loc", "msg"}, ["body", "email"])


def test_revoke_from_other_site(client: TestClient, data_dir: Path, store: TokenStore) -> None:
    """Check that the page's Revoke is refused when another site's page sends it, with an admin's session."""
    _, row = store.create(USER, "ci", READ_ONLY, NOW)
    sign_in_as(client, data_dir, ADMIN)
    for site in ("cross-site", "same-site"):
        response = client.post(REVOKE, data={"id": str(row.id)}, headers={"Sec-Fetch-Site": site})
        assert response.status_code == 403
    assert everything(store) == [row]


def test_api_addresses(client: TestClient, store: TokenStore, api: Send) -> None:
    """Check that addresses with a "+" or a "/" work, and that one whose "+" isn't escaped names no one else."""
    for email in ("a+b@example.org", "a/b@example.org", "j.doe@gmail.com"):
        assert api("POST", API_USERS, json={"email": email}).status_code == 201
    store.create("j.doe@gmail.com", "ci", READ_ONLY, NOW)
    assert len(api("GET", f"{API_TOKENS}?email=JD.oe%40gmail.com").json()) == 1
    response = api("DELETE", f"{API_USERS}?email=a+b@example.org")
    assert response.status_code == 400
    assert "write its + as %2B" in response.json()["detail"][0]["msg"]
    for email in ("a+b@example.org", "a/b@example.org", "jdoe@gmail.com"):
        assert api("DELETE", f"{API_USERS}?email={quote(email, safe='')}").status_code == 204
    assert [each.email for each in store.accounts.users()] == [OTHER, USER]


REQUESTS: list[tuple[str, str, dict[str, str]]] = [
    ("GET", API_USERS, {}),
    ("POST", API_USERS, {"email": "{email}"}),
    ("DELETE", API_USERS, {"email": "{email}"}),
    ("GET", API_TOKENS, {"email": "{email}"}),
    ("POST", API_TOKENS, {"email": "{email}", "label": "new"}),
    ("DELETE", API_TOKENS, {"id": "1"}),
]
"""A valid request to each of the routes, with the address to put in it."""


def ask(client: TestClient, method: str, path: str, fields: dict[str, str], **kwargs: object) -> httpx2.Response:
    """Send one of `REQUESTS`, its fields in the body of a POST, or else in the query string."""
    place = {"json": fields} if method == "POST" else {"params": fields}
    response: httpx2.Response = client.request(method, path, **place, **kwargs)  # type: ignore[arg-type]  # any
    return response


@pytest.mark.parametrize(("method", "path", "fields"), REQUESTS)
def test_api_access(
    client: TestClient, data_dir: Path, store: TokenStore, method: str, path: str, fields: dict[str, str]
) -> None:
    """Check who is refused on each route, how, and that the refusal doesn't say whose an address is."""
    refused = {
        "service": store.issue(SEED, "x", NOW)[0],
        "read-only": store.create(SEED, "x", READ_ONLY, NOW)[0],
        "user's": store.create(USER, "x", READ_ONLY, NOW)[0],
    }
    before = state(store)

    def answers(**kwargs: object) -> tuple[int, str]:
        """Return the one answer to the request, whether it names a user, an admin or no one."""
        found = {
            (response.status_code, response.text)
            for email in (USER, ADMIN, VISITOR)
            for response in [
                ask(client, method, path, {key: value.format(email=email) for key, value in fields.items()}, **kwargs)
            ]
        }
        assert len(found) == 1
        return found.pop()

    assert answers()[0] == 401
    assert answers(headers={"Authorization": f"Bearer {new_token()}"})[0] == 401
    for whose, token in refused.items():
        assert answers(headers={"Authorization": f"Bearer {token}"})[0] == 403, whose
    for email in (USER, VISITOR):
        sign_in_as(client, data_dir, email)
        assert answers(headers=SAME_SITE)[0] == 403, email
    sign_in_as(client, data_dir, ADMIN)
    for site in ("cross-site", "same-site"):
        assert answers(headers={"Sec-Fetch-Site": site})[0] == 403, site
    assert state(store) == before


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize("path", [API_USERS, API_TOKENS])
def test_api_preflight_refused(client: TestClient, method: str, path: str) -> None:
    """Check that a browser won't let another site's page change users or tokens, even with a token: no preflight."""
    asked = {"Origin": "https://elsewhere.example", "Access-Control-Request-Method": method}
    response = client.options(path, headers=asked | {"Access-Control-Request-Headers": "authorization"})
    assert response.status_code == 400
    assert method not in response.headers["Access-Control-Allow-Methods"]


@pytest.mark.parametrize("path", [API_USERS, API_TOKENS])
def test_api_body_capped(client: TestClient, path: str) -> None:
    """Check that a body is capped, whoever sends it, as FastAPI reads it before it checks who that is."""
    big = b'{"email": "' + b"x" * MAX_BODY_BYTES + b'"}'
    for content in (big, iter([big])):
        response = client.post(path, content=content, headers={"Content-Type": "application/json"})
        assert response.status_code == 413


def test_api_without_ontology(data_dir: Path) -> None:
    """Check that users and tokens can be managed while no ontology is loaded, as on the pages, but nothing else."""
    with TestClient(make_app(settings=AUTH_ON), follow_redirects=False) as client:
        assert client.get(API_USERS).status_code == 401
        sign_in_as(client, data_dir, SEED)
        assert ask(client, "POST", API_USERS, {"email": USER}, headers=SAME_SITE).status_code == 201
        created = ask(client, "POST", API_TOKENS, {"email": USER, "label": "ci"}, headers=SAME_SITE)
        assert created.status_code == 201
        assert client.get("/_browl/api/v1/caches", headers=SAME_SITE).status_code == 503


def test_api_database_error(client: TestClient, data_dir: Path) -> None:
    """Check that if the database can't be written, the API answers 500 in JSON, without the reason."""
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("CREATE TRIGGER no BEFORE INSERT ON account BEGIN SELECT RAISE(ABORT, 'secret'); END")
    quiet = TestClient(client.app, follow_redirects=False, raise_server_exceptions=False)
    sign_in_as(quiet, data_dir, SEED)
    response = ask(quiet, "POST", API_USERS, {"email": VISITOR}, headers=SAME_SITE)
    assert (response.status_code, response.json()) == (500, {"detail": "Internal server error."})


def test_logged(
    client: TestClient, data_dir: Path, store: TokenStore, api: Send, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that each change is logged with who made it, the label and the owner, and no line has a token."""
    with caplog.at_level(logging.DEBUG):
        by_page = shown_token(create_for(client, data_dir, SEED, USER, "page"))
        by_api = api("POST", API_TOKENS, json={"email": USER, "label": "api"}).json()["token"]
        numbers = {token.label: token.id for token in tokens_of(store, USER)}
        post(client, data_dir, SEED, REVOKE, id=str(numbers["page"]))
        api("DELETE", API_TOKENS, params={"id": numbers["api"]})
        api("POST", API_USERS, json={"email": VISITOR})
        api("DELETE", API_USERS, params={"email": VISITOR})
    [script] = [str(token) for token in tokens_of(store, ADMIN)] or [ADMIN]  # the token used, or who's signed in
    lines = [record.getMessage() for record in caplog.records if record.name.startswith("browl.")]
    for line in (
        f"API token {numbers['page']} ('page') of {USER}, issued by {SEED} created by {SEED}: read-only",
        f"API token {numbers['api']} ('api') of {USER}, issued by {ADMIN} created by {script}: read-only",
        f"API token {numbers['page']} ('page') of {USER}, issued by {SEED} revoked by {SEED}",
        f"API token {numbers['api']} ('api') of {USER}, issued by {ADMIN} revoked by {script}",
        f"User added: {VISITOR}, as user, by {script}",
        f"User removed: {VISITOR}, by {script}",
    ):
        assert line in lines
    for token in (by_page, by_api):
        assert token not in caplog.text and token not in page(client, data_dir, SEED, TOKENS)


def test_api_auth_disabled(data_dir: Path) -> None:
    """Check that with `AUTH_DISABLED` users can be managed, as on the page, but no token made, listed or revoked."""
    with TestClient(make_app(), follow_redirects=False) as client:
        assert ask(client, "POST", API_USERS, {"email": USER}).status_code == 201
        assert [each["email"] for each in client.get(API_USERS).json()] == [USER]
        before = TokenStore(AccountStore(data_dir / STATE_DB, [SEED]))
        _, row = before.create(USER, "ci", READ_ONLY, NOW)
        for method, path, fields in REQUESTS:
            if path == API_TOKENS:
                filled = {key: value.format(email=USER) for key, value in fields.items()}
                response = ask(client, method, path, filled)
                assert response.status_code == 409 and "Sign-in is off" in response.json()["detail"]
        assert tokens_of(before, USER) == [row] and service_tokens(before) == []
        assert post(client, data_dir, SEED, TOKENS, label="x", choice="user", owner=USER).status_code == 409
        assert client.request("DELETE", API_USERS, params={"email": USER}).status_code == 204


# The store.


def test_store_refusals(store: TokenStore) -> None:
    """Check what the store's calls for users refuse, whoever asks: the API's limits hold in it, not in the routes."""
    for owner in (ADMIN, SEED, VISITOR):
        for call in (
            lambda owner=owner: store.create_for(owner, ADMIN, "x", NOW),
            lambda owner=owner: store.users_tokens(owner),
            lambda owner=owner: store.accounts.remove_user(owner, ADMIN),
        ):
            with pytest.raises(NotAUserError):
                call()
    with pytest.raises(OwnerIsAdminError):
        store.create_for(SEED, ADMIN, "x", NOW)
    for actor in (USER, VISITOR):
        for refused in (
            lambda actor=actor: store.create_for(OTHER, actor, "x", NOW),
            lambda actor=actor: store.create_for(actor, actor, "x", NOW),
            lambda actor=actor: store.revoke_users_token(actor, 1),
            lambda actor=actor: store.accounts.add_user("x@example.org", actor, NOW),
            lambda actor=actor: store.accounts.remove_user(OTHER, actor),
        ):
            with pytest.raises(NotAllowedError):
                refused()
    assert everything(store) == []


@pytest.mark.parametrize("role", list(Role))
def test_seed_in_table(store: TokenStore, data_dir: Path, role: Role) -> None:
    """Check that a seed admin is an admin to these calls, whatever role the table gives them too."""
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("INSERT INTO account VALUES (?1, ?1, ?2, ?3, NULL)", (SEED, role, "2026-01-01T00:00:00Z"))
    _, row = store.create(SEED, "ci", READ_ONLY, NOW)
    assert SEED not in [account.email for account in store.accounts.users()]
    with pytest.raises(OwnerIsAdminError):
        store.create_for(SEED, ADMIN, "x", NOW)
    with pytest.raises(OwnerIsAdminError):
        store.revoke(ADMIN, row.id)
    assert store.revoke_users_token(ADMIN, row.id) is None
    with pytest.raises(OwnerIsAdminError):
        store.accounts.remove_user(SEED, ADMIN)
    assert tokens_of(store, SEED) == [row]

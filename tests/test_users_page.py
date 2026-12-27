"""Tests for the users page: listing, adding and removing users, and their roles (P-23, P-72; A-7, A-14; §2.11)."""

import html
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

import pytest

from browl.accounts import AccountStore, AlreadyListedError, ListedAccount, NotAllowedError, SeedAdminError
from browl.api_tokens import TokenStore
from browl.emails import canonical_email, parse_email
from browl.enums import Role, TokenType
from browl.jobs import STATE_DB, JobStore
from browl.pages import FORM_LIMITS
from tests.helpers import AUTH_ON, TestClient, make_app, sign_in_as

USERS = "/_browl/admin/users"
ROLE = "/_browl/admin/users/role"
REMOVE = "/_browl/admin/users/remove"
TOKENS = "/_browl/admin/tokens"
UPLOAD = "/_browl/admin/upload"
SEED = "seed@example.org"
SAME_SITE = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def client(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app with authentication on, signed in as the seed admin; it doesn't follow redirects."""
    with TestClient(make_app(settings=AUTH_ON), follow_redirects=False) as test_client:
        sign_in_as(test_client, data_dir, SEED)
        yield test_client


def store(client: TestClient) -> AccountStore:
    """Return the app's account store."""
    app = client.app
    result: AccountStore = app.state.accounts
    return result


def add(client: TestClient, email: str, role: Role | None = Role.ADMIN) -> None:
    """Add a user through the page, checking it's sent back to the list; with no role, the form's box isn't ticked."""
    data = {"email": email} if role is None else {"email": email, "role": role}
    response = client.post(USERS, data=data, headers=SAME_SITE)
    assert response.status_code == 303, response.text
    assert response.headers["Location"] == USERS


def test_lists_seed_admins(client: TestClient) -> None:
    """Check that the page lists the seed admins, marked as such, with no button to remove them (A-7)."""
    page = client.get(USERS)
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    assert f'{SEED} <span class="note">(you)</span>' in page.text
    assert "Seed admin" in page.text
    assert f'aria-label="Remove {SEED}"' not in page.text


def test_add_and_remove(client: TestClient, data_dir: Path) -> None:
    """Check that an admin added is listed and stored, with who added them, and can sign in; then is removed (A-7)."""
    add(client, " New.Admin@Example.org ")
    [admin] = store(client).listed()
    assert (admin.email, admin.added_by) == ("new.admin@example.org", SEED)
    page = html.unescape(client.get(USERS).text)
    assert 'aria-label="Remove new.admin@example.org"' in page
    assert f"by {SEED}" in page
    question = "Remove new.admin@example.org? They'll lose access at once, and their API tokens will be deleted."
    assert 'data-confirm="' + question in page
    sign_in_as(client, data_dir, "new.admin@example.org")
    assert client.get(UPLOAD).status_code == 200
    sign_in_as(client, data_dir, SEED)
    response = client.post(REMOVE, data={"email": "new.admin@example.org"}, headers=SAME_SITE)
    assert (response.status_code, response.headers["Location"]) == (303, USERS)
    assert store(client).listed() == []
    sign_in_as(client, data_dir, "new.admin@example.org")
    assert client.get(UPLOAD).status_code == 403


def test_survives_restart(client: TestClient, data_dir: Path) -> None:
    """Check that an admin added is still one after a restart: they're in the database on the data volume (O-9)."""
    add(client, "kept@example.org")
    with TestClient(make_app(settings=AUTH_ON), follow_redirects=False) as restarted:
        sign_in_as(restarted, data_dir, "kept@example.org")
        assert restarted.get(UPLOAD).status_code == 200
        assert "kept@example.org" in restarted.get(USERS).text


@pytest.mark.parametrize(
    ("entered", "status", "message"),
    [
        ("not-an-address", 422, "“not-an-address” isn't an email address."),
        ("a@localhost", 422, "isn't an email address."),
        ("a b@example.org", 422, "isn't an email address."),
        ("", 422, "Enter an email address."),
        (f"{'x' * 250}@example.org", 422, "isn't an email address."),
        ("\x1b[2Jx@example.org", 422, "isn't an email address."),
        ("Seed@Example.org", 409, "seed@example.org is a seed admin already."),
    ],
)
def test_add_refused(client: TestClient, entered: str, status: int, message: str) -> None:
    """Check that an invalid address, or a seed admin's, is refused, the page keeping what was entered (A-7)."""
    response = client.post(USERS, data={"email": entered}, headers=SAME_SITE)
    assert response.status_code == status
    assert message in html.unescape(response.text)
    assert 'role="alert"' in response.text
    assert f'value="{html.escape(entered)}"' in response.text
    assert 'aria-describedby="users-error"' in response.text
    assert store(client).listed() == []


def test_add_duplicate(client: TestClient) -> None:
    """Check that an admin already added is refused, also as a Gmail address with other dots or case (A-7)."""
    add(client, "j.doe@gmail.com")
    for entered in ["j.doe@gmail.com", "JDoe@Gmail.com", "j.d.o.e@gmail.com"]:
        response = client.post(USERS, data={"email": entered}, headers=SAME_SITE)
        assert response.status_code == 409
        expected = (
            "j.doe@gmail.com" if entered == "j.doe@gmail.com" else f"{entered.lower()}, listed as j.doe@gmail.com,"
        )
        assert f"{expected} is a user already." in response.text
    assert [admin.email for admin in store(client).listed()] == ["j.doe@gmail.com"]


def test_gmail_dots_shown_but_ignored(client: TestClient, data_dir: Path) -> None:
    """Check that a Gmail admin is shown with the dots they were added with, and is one however they sign in."""
    add(client, "J.Doe@Gmail.com")
    page = client.get(USERS).text
    assert 'aria-label="Remove j.doe@gmail.com"' in page
    for signed_in in ["jdoe@gmail.com", "j.doe@gmail.com", "j.d.o.e@gmail.com"]:
        sign_in_as(client, data_dir, signed_in)
        assert client.get(UPLOAD).status_code == 200, signed_in
        assert 'j.doe@gmail.com <span class="note">(you)</span>' in client.get(USERS).text
    response = client.post(REMOVE, data={"email": "jdoe@gmail.com"}, headers=SAME_SITE)
    assert (response.status_code, store(client).listed()) == (303, [])


def test_gmail_seed_dots_ignored(data_dir: Path) -> None:
    """Check that a seed admin's Gmail address is shown as configured, and matches however they sign in."""
    with TestClient(
        make_app(settings=AUTH_ON | {"SEED_ADMINS": ["J.Doe@gmail.com"]}), follow_redirects=False
    ) as client:
        sign_in_as(client, data_dir, "jdoe@gmail.com")
        page = client.get(USERS)
        assert page.status_code == 200
        assert 'j.doe@gmail.com <span class="note">(you)</span>' in page.text
        response = client.post(USERS, data={"email": "jdo.e@gmail.com"}, headers=SAME_SITE)
        assert (response.status_code, store(client).listed()) == (409, [])
        assert "jdo.e@gmail.com, listed as j.doe@gmail.com, is a seed admin already." in response.text
        response = client.post(REMOVE, data={"email": "jdoe@gmail.com"}, headers=SAME_SITE)
        assert response.status_code == 409


def test_remove_seed_refused(client: TestClient) -> None:
    """Check that a seed admin can't be removed, even by a request the page doesn't offer (A-7)."""
    response = client.post(REMOVE, data={"email": SEED}, headers=SAME_SITE)
    assert response.status_code == 409
    assert "can't be removed here" in html.unescape(response.text)
    assert client.get(UPLOAD).status_code == 200


def test_remove_absent(client: TestClient) -> None:
    """Check that removing an admin who's gone already, e.g. removed by another admin meanwhile, is no error."""
    response = client.post(REMOVE, data={"email": "gone@example.org"}, headers=SAME_SITE)
    assert (response.status_code, response.headers["Location"]) == (303, USERS)


def test_remove_yourself(client: TestClient, data_dir: Path) -> None:
    """Check that an admin removing themselves is warned, and refused the admin pages from then on."""
    add(client, "self@example.org")
    sign_in_as(client, data_dir, "self@example.org")
    page = client.get(USERS).text
    assert "Remove yourself? You'll lose access at once" in html.unescape(page)
    assert client.post(REMOVE, data={"email": "self@example.org"}, headers=SAME_SITE).status_code == 303
    assert client.get(USERS).status_code == 403


@pytest.mark.parametrize("role", list(Role))
def test_seed_also_in_table(client: TestClient, data_dir: Path, role: Role) -> None:
    """Check that a seed admin also in the `account` table is listed once, as a seed admin, whatever role it gives.

    As when they were added before they were seeded. They're an admin, and can't be added or removed.
    """
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("INSERT INTO account VALUES (?1, ?1, ?2, ?3, NULL)", (SEED, role, "2026-01-01T00:00:00Z"))
    page = client.get(USERS).text
    assert page.count(f"<td>{SEED}") == 1
    assert client.post(USERS, data={"email": SEED}, headers=SAME_SITE).status_code == 409
    assert client.post(REMOVE, data={"email": SEED}, headers=SAME_SITE).status_code == 409
    assert f'aria-label="Remove {SEED}"' not in page


def test_cross_site_refused(client: TestClient) -> None:
    """Check that another site's page can't add or remove admins (CSRF)."""
    cross = {"Sec-Fetch-Site": "cross-site"}
    assert client.post(USERS, data={"email": "x@example.org"}, headers=cross).status_code == 403
    add(client, "y@example.org")
    assert client.post(REMOVE, data={"email": "y@example.org"}, headers=cross).status_code == 403
    assert [admin.email for admin in store(client).listed()] == ["y@example.org"]


def test_write_fails(client: TestClient, data_dir: Path) -> None:
    """Check that if the database can't be written, the page says so rather than failing."""
    add(client, "y@example.org")
    with closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        connection.execute("CREATE TRIGGER no_insert BEFORE INSERT ON account BEGIN SELECT RAISE(ABORT, 'no'); END")
        connection.execute("CREATE TRIGGER no_delete BEFORE DELETE ON account BEGIN SELECT RAISE(ABORT, 'no'); END")
    response = client.post(USERS, data={"email": "x@example.org"}, headers=SAME_SITE)
    assert response.status_code == 500
    assert "Couldn't add x@example.org" in html.unescape(response.text)
    response = client.post(REMOVE, data={"email": "y@example.org"}, headers=SAME_SITE)
    assert response.status_code == 500
    assert "y@example.org couldn't be removed" in html.unescape(response.text)


def test_list_unreadable(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that if the admins added here can't be read, the page still lists the seed admins, and says so (C2).

    It does so also after a write fails.
    """

    def fail() -> list[ListedAccount]:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store(client), "listed", fail)
    page = client.get(USERS)
    assert page.status_code == 500
    assert "The users added here couldn&#39;t be read." in page.text
    assert f"<td>{SEED}" in page.text
    monkeypatch.setattr(store(client), "remove", lambda *args: fail())
    response = client.post(REMOVE, data={"email": "y@example.org"}, headers=SAME_SITE)
    assert response.status_code == 500
    text = html.unescape(response.text)
    assert "y@example.org couldn't be removed: the database couldn't be written." in text
    assert "The users added here couldn't be read." in text

    def duplicate(email: str, *args: object) -> None:
        raise AlreadyListedError(email)

    monkeypatch.setattr(store(client), "add", duplicate)
    response = client.post(USERS, data={"email": "dup@example.org"}, headers=SAME_SITE)
    assert response.status_code == 500
    assert "dup@example.org is a user already." in response.text


def test_list_order(data_dir: Path) -> None:
    """Check that the seed admins come first, as configured, then the admins added here, by address."""
    seeds = ["zed@example.org", "amy@example.org"]
    with TestClient(make_app(settings=AUTH_ON | {"SEED_ADMINS": seeds}), follow_redirects=False) as client:
        sign_in_as(client, data_dir, "amy@example.org")
        for email in ["mo@example.org", "bo@example.org"]:
            add(client, email)
        page = client.get(USERS).text
        positions = [page.index(f"<td>{email}") for email in [*seeds, "bo@example.org", "mo@example.org"]]
        assert positions == sorted(positions)


def test_not_admin_cant_change(client: TestClient, data_dir: Path) -> None:
    """Check that a signed-in user who isn't an admin can't add or remove admins (review S3)."""
    add(client, "kept@example.org")
    sign_in_as(client, data_dir, "visitor@example.org")
    assert client.post(USERS, data={"email": "visitor@example.org"}, headers=SAME_SITE).status_code == 403
    assert client.post(REMOVE, data={"email": "kept@example.org"}, headers=SAME_SITE).status_code == 403
    assert [admin.email for admin in store(client).listed()] == ["kept@example.org"]


@pytest.mark.parametrize("role", [None, Role.USER], ids=["removed", "made a user"])
@pytest.mark.parametrize(
    ("path", "data"),
    [
        (USERS, {"email": "acting@example.org", "role": "admin"}),
        (USERS, {"email": "new@example.org", "role": "admin"}),
        (ROLE, {"email": "acting@example.org", "role": "admin"}),
        (ROLE, {"email": "other@example.org", "role": "admin"}),
        (REMOVE, {"email": "other@example.org"}),
        (REMOVE, {"email": SEED}),
    ],
)
def test_role_lost_during_request(
    client: TestClient, data_dir: Path, path: str, data: dict[str, str], role: Role | None
) -> None:
    """Check that an admin who loses the role once their request has started can't finish it, e.g. to undo that (#351).

    The body is sent only once they've lost it, which is after the app has marked the request with their role.
    """
    add(client, "acting@example.org")
    add(client, "other@example.org", role=None)
    accounts = store(client)
    expected = []

    def body() -> Iterator[bytes]:
        if role is None:
            accounts.remove("acting@example.org", SEED)
        else:
            accounts.set_role("acting@example.org", role, SEED)
        expected.extend(accounts.listed())
        yield urlencode(data).encode()

    sign_in_as(client, data_dir, "acting@example.org")
    headers = SAME_SITE | {"Content-Type": "application/x-www-form-urlencoded"}
    response = client.post(path, content=body(), headers=headers)
    assert response.status_code == 403
    message = "hasn't been given access" if role is None else "isn't an admin's account"
    assert f"acting@example.org, which {message}" in html.unescape(response.text)
    assert SEED not in response.text and ">Admin</a>" not in response.text  # not the list, nor an admin's bar
    assert accounts.listed() == expected != []


def test_add_deletes_leftover_tokens(client: TestClient, data_dir: Path) -> None:
    """Check that adding an address deletes tokens left from when it had a role, e.g. if startup couldn't (#351)."""
    owner = "former@example.org"
    former = TokenStore(AccountStore(data_dir / STATE_DB, [owner]))  # when they were a seed admin
    token, _ = former.create(owner, "ci", TokenType.READ_WRITE, datetime.now(UTC))
    add(client, owner)
    assert client.app.state.api_tokens.find(token) is None


def test_auth_disabled(data_dir: Path) -> None:
    """Check that with `AUTH_DISABLED` the page works, says the list has no effect yet, and records no adder."""
    with TestClient(make_app(), follow_redirects=False) as client:
        assert "Sign-in is off" in client.get(USERS).text
        add(client, "x@example.org")
        assert [(admin.email, admin.added_by) for admin in store(client).listed()] == [("x@example.org", None)]
        response = client.post(ROLE, data={"email": "x@example.org", "role": "user"}, headers=SAME_SITE)
        assert (response.status_code, [each.role for each in store(client).listed()]) == (303, [Role.USER])
        assert client.post(REMOVE, data={"email": "x@example.org"}, headers=SAME_SITE).status_code == 303
        assert store(client).listed() == []


def test_admin_nav(client: TestClient) -> None:
    """Check that each admin page links to the others, marking itself, and the bar's Admin link."""
    for path in [UPLOAD, "/_browl/admin/status", USERS, TOKENS]:
        page = client.get(path).text
        assert 'aria-label="Admin"' in page
        assert f'<a href="{path}" aria-current="page">' in page
        assert page.count('aria-current="page"') == 2
        assert '<li class="role-link"><a href="/_browl/admin/upload" aria-current="page">Admin</a>' in page


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("J.Doe@Gmail.com", "jdoe@gmail.com"),
        ("j.doe+tag@gmail.com", "jdoe+tag@gmail.com"),  # + tags kept
        ("j.doe@googlemail.com", "j.doe@googlemail.com"),  # only gmail.com
        ("j.doe@mail.gmail.com", "j.doe@mail.gmail.com"),
        ("no-at-sign", "no-at-sign"),
    ],
)
def test_canonical_email(text: str, expected: str) -> None:
    """Check `canonical_email` beyond its doctest."""
    assert canonical_email(text) == expected


@pytest.mark.parametrize(
    "text", ["...@gmail.com", "@example.org", "a@b", "a@b.", "a@@b.org", "a@b .org", "a\x00@b.org", "a\x85@b.org"]
)
def test_parse_email_refused(text: str) -> None:
    """Check that `parse_email` refuses what isn't an address, also once a Gmail address's dots are dropped.

    Control characters, which would reach the logs, are refused too (review C1).
    """
    with pytest.raises(ValueError):
        parse_email(text)


def test_store_accounts(tmp_path: Path) -> None:
    """Check the store's list: ordered by address, with each user's role, and when and by whom they were added."""
    path = tmp_path / STATE_DB
    JobStore(path)
    accounts = AccountStore(path, [SEED])
    at = datetime(2026, 11, 25, tzinfo=UTC)
    accounts.add("a@example.org", Role.ADMIN, SEED, at)
    accounts.add("b@example.org", Role.USER, "a@example.org", at)
    for role in Role:  # adding doesn't change a role
        with pytest.raises(AlreadyListedError):
            accounts.add("b@example.org", role, SEED, at)
    first = ListedAccount("a@example.org", Role.ADMIN, at, SEED)
    assert accounts.listed() == [first, ListedAccount("b@example.org", Role.USER, at, "a@example.org")]
    assert accounts.set_role("b@example.org", Role.ADMIN, SEED)
    assert accounts.listed() == [first, ListedAccount("b@example.org", Role.ADMIN, at, "a@example.org")]
    assert accounts.remove("a@example.org", SEED)
    assert not accounts.remove("a@example.org", SEED)
    assert not accounts.set_role("a@example.org", Role.ADMIN, SEED)  # gone, so not added
    assert [each.email for each in accounts.listed()] == ["b@example.org"]
    for change in (lambda: accounts.remove(SEED, SEED), lambda: accounts.set_role(SEED, Role.USER, SEED)):
        with pytest.raises(SeedAdminError):
            change()


def test_store_needs_admin(tmp_path: Path) -> None:
    """Check that the store takes no change from no one, unless it's told that sign-in is off."""
    path = tmp_path / STATE_DB
    JobStore(path)
    at = datetime.now(UTC)
    with pytest.raises(NotAllowedError):
        AccountStore(path, [SEED]).add("a@example.org", Role.USER, None, at)
    AccountStore(path, [SEED], auth_disabled=True).add("a@example.org", Role.USER, None, at)


@pytest.mark.parametrize("role", list(Role))
def test_table_takes_each_role(tmp_path: Path, role: Role) -> None:
    """Check that the `account` table's constraint allows each of `Role`'s members, and nothing else."""
    path = tmp_path / STATE_DB
    JobStore(path)
    AccountStore(path, [], auth_disabled=True).add("a@example.org", role, None, datetime.now(UTC))
    with closing(sqlite3.connect(path)) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE account SET role = 'other'")


def test_add_user(client: TestClient, data_dir: Path) -> None:
    """Check that someone added is a user, not an admin, unless that's asked for, and is listed so (A-7, A-14)."""
    add(client, "user@example.org", role=None)
    add(client, "admin@example.org")
    assert [each.role for each in store(client).listed()] == [Role.ADMIN, Role.USER]
    page = client.get(USERS).text
    cells = re.findall(r"<td>([^<\s]+)</td>\s*<td>(\w+)</td>", page)
    assert cells == [("admin@example.org", "Admin"), ("user@example.org", "User")]
    sign_in_as(client, data_dir, "user@example.org")
    assert client.get(USERS).status_code == 403
    assert client.get(TOKENS).status_code == 200
    sign_in_as(client, data_dir, SEED)
    assert client.post(USERS, data={"email": "x@example.org", "role": "other"}, headers=SAME_SITE).status_code == 422


def test_change_role(client: TestClient, data_dir: Path) -> None:
    """Check that an admin makes a user an admin, and a user again, in place, taking effect at once (A-7, A-14)."""
    add(client, "other@example.org", role=None)
    assert 'aria-label="Make admin: other@example.org"' in client.get(USERS).text
    for role, status in [(Role.ADMIN, 200), (Role.USER, 403)]:
        response = client.post(ROLE, data={"email": "Other@example.org", "role": role}, headers=SAME_SITE)
        assert (response.status_code, response.headers["Location"]) == (303, USERS)
        sign_in_as(client, data_dir, "other@example.org")
        assert client.get(UPLOAD).status_code == status
        sign_in_as(client, data_dir, SEED)
        if role is Role.ADMIN:
            question = (
                "Make other@example.org a user, no longer an admin? Their read/write API tokens will become read-only."
            )
            assert f'data-confirm="{question}"' in html.unescape(client.get(USERS).text)
    for data in ({"email": "other@example.org"}, {"role": "admin"}, {"email": "other@example.org", "role": "x"}):
        assert client.post(ROLE, data=data, headers=SAME_SITE).status_code == 422
    assert [each.role for each in store(client).listed()] == [Role.USER]


def test_change_role_refused(client: TestClient) -> None:
    """Check that a seed admin's role can't be changed, nor anyone's from another site's page."""
    response = client.post(ROLE, data={"email": SEED, "role": "user"}, headers=SAME_SITE)
    assert response.status_code == 409
    assert f"{SEED} is a seed admin, set in SEED_ADMINS, so can't be made a user here." in html.unescape(response.text)
    add(client, "other@example.org")
    data = {"email": "other@example.org", "role": "user"}
    assert client.post(ROLE, data=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert [each.role for each in store(client).listed()] == [Role.ADMIN]


def test_give_up_own_role(client: TestClient, data_dir: Path) -> None:
    """Check that an admin giving up their own role is warned, and refused the admin pages from then on."""
    add(client, "self@example.org")
    sign_in_as(client, data_dir, "self@example.org")
    client.app.state.api_tokens.issue("self@example.org", "indexer", datetime.now(UTC))
    page = html.unescape(client.get(USERS).text)
    assert (
        "Give up your admin role? You'll lose access to the admin pages at once, and only another admin can give it"
        " back. Your read/write API tokens will become read-only. You issued 1 token to a service or another user,"
        " which will keep working until revoked." in page
    )
    data = {"email": "self@example.org", "role": "user"}
    assert client.post(ROLE, data=data, headers=SAME_SITE).status_code == 303
    assert client.get(USERS).status_code == 403
    assert client.get(TOKENS).status_code == 200


@pytest.mark.parametrize("path", [USERS, ROLE, REMOVE])
def test_body_capped_before_sign_in(data_dir: Path, path: str) -> None:
    """Check that the forms' bodies are capped, since FastAPI parses them before the admin and CSRF checks (review M1).

    Someone not signed in, from another site, gets 413 for a body over the cap, with or without a Content-Length, and
    400 for a file part, rather than the server reading it all and then refusing them.
    """
    big = b"email=" + b"x" * FORM_LIMITS["max_body_size"]
    form = {"Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Site": "cross-site"}
    with TestClient(make_app(settings=AUTH_ON), follow_redirects=False) as client:
        assert client.post(path, content=big, headers=form).status_code == 413
        assert client.post(path, content=iter([big]), headers=form).status_code == 413
        assert client.post(path, files={"f": ("f", b"x")}).status_code == 400
        assert client.post(path, data={"email": "a@example.org"}).status_code == 401

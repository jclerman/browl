"""Tests for the API and admin sections' tabs, and the tokens page, which is in both (P-95, U-66; DESIGN.md §2.11).

What the page lists, and who may end what, is tested with the tokens (`test_api_users.py`, `test_users_tokens.py`) and
the connections (`test_oauth.py`).
"""

import html
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from browl.api_tokens import TokenStore
from browl.connections import ConnectionStore, Grant, Tokens
from browl.enums import Role, TokenType
from browl.pages import mcp_url
from tests.helpers import AUTH_ON, SEED_ADMIN, Elements, TestClient, load_onto, make_app, sign_in_as

OVERVIEW = "/_browl/api-access"
API_TOKENS = "/_browl/api-access/tokens"
ADMIN_TOKENS = "/_browl/admin/tokens"
BOTH = pytest.mark.parametrize("tokens", [API_TOKENS, ADMIN_TOKENS])
"""For a test of the tokens page at each of its addresses, one in each section."""
UPLOAD = "/_browl/admin/upload"
SIGN_IN = "/_browl/admin/sign-in"
USER = "user@example.org"
ADMIN = "other.admin@example.org"
VISITOR = "visitor@example.org"
"""Someone with a Google account but no role."""
SAME_SITE = {"Sec-Fetch-Site": "same-origin"}
TITLE = "API tokens and MCP connections"
NOW = datetime(2026, 12, 1, tzinfo=UTC)

API_TABS = {"Overview": OVERVIEW, "Tokens & Connections": API_TOKENS}
ADMIN_TABS = {
    "Upload": UPLOAD,
    "Status": "/_browl/admin/status",
    "Users": "/_browl/admin/users",
    "Tokens & Connections": ADMIN_TOKENS,
}
SECTIONS = {API_TOKENS: ("API", API_TABS), ADMIN_TOKENS: ("Admin", ADMIN_TABS)}
"""The section each of the tokens page's addresses is in, by its link in the navigation bar, and its tabs."""


@pytest.fixture
def client(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of a site on https, where assistants can connect, with a user and a second admin.

    It has an ontology, and follows no redirects.
    """
    app = make_app(settings=AUTH_ON | {"BASE_URL": "https://example.org/"})
    with TestClient(app, base_url="https://example.org", follow_redirects=False) as test_client:
        app.state.accounts.add(USER, Role.USER, SEED_ADMIN, NOW)
        app.state.accounts.add(ADMIN, Role.ADMIN, SEED_ADMIN, NOW)
        load_onto(test_client)
        yield test_client


def tabs(text: str) -> tuple[str, dict[str, str | None], list[str]] | None:
    """Return the name of the section whose tabs a page has, their URLs by label, and those marked; None without any."""
    elements = Elements(text)
    navs = elements.tagged("nav", class_="section-tabs")
    if not navs:
        return None
    [nav] = navs
    [items] = [each for each in elements.tagged("ul") if each.parent is nav]
    links = [each for each in elements.tagged("a") if each.parent is not None and each.parent.parent is items]
    marked = [each.words for each in links if each.attrs.get("aria-current") == "page"]
    return str(nav.attrs["aria-label"]), {each.words: each.attrs["href"] for each in links}, marked


def bar(text: str) -> tuple[dict[str, str | None], list[str]]:
    """Return the navigation bar's links to the two sections, by label, and those marked."""
    elements = Elements(text)
    links = [each for each in elements.tagged("a") if each.parent and each.parent.attrs.get("class") == "own-link"]
    marked = [each.words for each in links if each.attrs.get("aria-current") == "page"]
    return {each.words: each.attrs["href"] for each in links}, marked


def assert_in_section(text: str, tokens: str) -> None:
    """Check that a tokens page is in the section of an address: its tabs, what's marked, and where its forms post."""
    name, section_tabs = SECTIONS[tokens]
    assert tabs(text) == (name, section_tabs, ["Tokens & Connections"])
    assert bar(text)[1] == [name]
    elements = Elements(text)
    assert [each.words for each in elements.tagged("h1")] == [TITLE]
    forms = {each.attrs["action"] for each in elements.tagged("form") if elements.in_main(each)}
    assert forms <= {tokens, f"{tokens}/revoke", f"{tokens}/disconnect"} and tokens in forms


def connect(client: TestClient, account: str) -> int:
    """Connect an AI assistant to an account, returning the connection's number."""
    store: ConnectionStore = client.app.state.connections
    grant = Grant(account, "https://assistant.example/client", "https://assistant.example/", "c", mcp_url(client.app))
    now = datetime.now(UTC)
    store.connect(store.add_code(grant, now), Tokens.new(), now)
    [listed] = [each for each in store.visible_to(account, now) if each.connection.owner == account]
    return listed.connection.id


def post(client: TestClient, path: str, **data: str) -> httpx2.Response:
    """Post a form from this site's page."""
    return client.post(path, data=data, headers=SAME_SITE)


@pytest.mark.parametrize("email", [None, VISITOR])
def test_no_access_no_tabs(client: TestClient, data_dir: Path, email: str | None) -> None:
    """Check that someone without access sees the Overview with no tabs, nor a link to the tokens page."""
    if email is not None:
        sign_in_as(client, data_dir, email)
    text = client.get(OVERVIEW).text
    assert tabs(text) is None
    assert bar(text) == ({"API": OVERVIEW}, ["API"])
    assert "/tokens" not in text


@BOTH
def test_no_access_refused(client: TestClient, data_dir: Path, tokens: str) -> None:
    """Check that the tokens page refuses an account with no role, and lets it sign in with another, back to there.

    So do its forms, which return to the page.
    """
    sign_in_as(client, data_dir, VISITOR)
    forms = [post(client, f"{tokens}{action}", id="1", label="x") for action in ("", "/revoke", "/disconnect")]
    for response in (client.get(tokens), *forms):
        assert response.status_code == 403
        assert tabs(response.text) is None
        [link] = [each for each in Elements(response.text).tagged("a") if each.words == "Sign in"]
        query = parse_qs(urlsplit(str(link.attrs["href"])).query)
        assert query == {"switch": ["1"], "next": [tokens]}, response.url


@pytest.mark.parametrize("email", [None, ADMIN])
def test_mcp_tools_no_tabs(client: TestClient, data_dir: Path, email: str | None) -> None:
    """Check that the MCP tools page has no tabs, though the bar marks "API" there."""
    if email is not None:
        sign_in_as(client, data_dir, email)
    response = client.get("/_browl/mcp-tools")
    assert response.status_code == 200
    assert tabs(response.text) is None
    assert bar(response.text)[1] == ["API"]


def test_user_tabs(client: TestClient, data_dir: Path) -> None:
    """Check that a user sees the API section's tabs, and no others, and gets there from any page."""
    sign_in_as(client, data_dir, USER)
    links, marked = bar(client.get("/onto").text)
    assert (links, marked) == ({"API": OVERVIEW}, [])
    overview = client.get(OVERVIEW).text
    assert tabs(overview) == ("API", API_TABS, ["Overview"])
    assert bar(overview) == (links, ["API"])
    text = client.get(API_TOKENS).text
    assert_in_section(text, API_TOKENS)
    assert bar(text)[0] == links


def test_user_at_admin_address(client: TestClient, data_dir: Path) -> None:
    """Check that a user at the admin section's tokens address gets their own page, in the API section."""
    connect(client, USER)
    client.app.state.api_tokens.create(USER, "mine", TokenType.READ_ONLY, NOW)
    client.app.state.api_tokens.create(ADMIN, "theirs", TokenType.READ_ONLY, NOW)
    sign_in_as(client, data_dir, USER)
    text = client.get(ADMIN_TOKENS).text
    assert_in_section(text, API_TOKENS)
    assert text == client.get(API_TOKENS).text
    assert "mine" in text and "theirs" not in text
    assert_in_section(post(client, ADMIN_TOKENS, label=" ").text, API_TOKENS)  # a form from before they lost a role
    [row] = [each.token for each in client.app.state.api_tokens.visible_to(USER)[1]]
    assert post(client, f"{ADMIN_TOKENS}/revoke", id=str(row.id)).headers["Location"] == API_TOKENS


def test_user_no_admin_page(client: TestClient, data_dir: Path) -> None:
    """Check that a user is refused every admin page but the tokens page."""
    sign_in_as(client, data_dir, USER)
    statuses = {path: client.get(path).status_code for path in ADMIN_TABS.values()}
    assert statuses == {path: 200 if path == ADMIN_TOKENS else 403 for path in statuses}


def test_admin_tabs(client: TestClient, data_dir: Path) -> None:
    """Check that an admin sees each section's tabs on its pages, with the page and the section marked."""
    sign_in_as(client, data_dir, ADMIN)
    for name, section_tabs in SECTIONS.values():
        for label, path in section_tabs.items():
            text = client.get(path).text
            assert tabs(text) == (name, section_tabs, [label]), path
            assert bar(text) == ({"API": OVERVIEW, "Admin": UPLOAD}, [name]), path


def test_same_contents(client: TestClient, data_dir: Path) -> None:
    """Check that an admin sees the same tokens and connections at both addresses: everyone's."""
    for account in (USER, ADMIN):
        connect(client, account)
        client.app.state.api_tokens.create(account, f"{account}'s", TokenType.READ_ONLY, NOW)
    sign_in_as(client, data_dir, ADMIN)
    rows = []
    for path in (API_TOKENS, ADMIN_TOKENS):
        response = client.get(path)
        assert response.headers["Cache-Control"] == "no-store"
        rows.append([each.words for each in Elements(response.text).tagged("tr")])
        assert len(rows[-1]) == 6  # two headers, two tokens, two connections
    assert rows[0] == rows[1]


@BOTH
@pytest.mark.parametrize("email", [USER, ADMIN])
def test_changes_stay(client: TestClient, data_dir: Path, email: str, tokens: str) -> None:
    """Check that a change returns to the section it was done in: for a user, always the API section."""
    section = tokens if email == ADMIN else API_TOKENS
    connection = connect(client, email)
    sign_in_as(client, data_dir, email)
    created = post(client, tokens, label="laptop", choice="read-only")
    assert created.status_code == 200 and "Your new token" in created.text
    assert created.headers["Cache-Control"] == "no-store"
    assert_in_section(created.text, section)
    [row] = [each.token for each in client.app.state.api_tokens.visible_to(email)[1]]
    for action, number in (("revoke", row.id), ("disconnect", connection)):
        response = post(client, f"{tokens}/{action}", id=str(number))
        assert (response.status_code, response.headers["Location"]) == (303, section), action


@BOTH
def test_refusals_stay(client: TestClient, data_dir: Path, tokens: str) -> None:
    """Check that a refusal is shown in the section the change was asked for in."""
    store: TokenStore = client.app.state.api_tokens
    theirs = store.create(SEED_ADMIN, "theirs", TokenType.READ_ONLY, NOW)[1].id
    connection = connect(client, SEED_ADMIN)
    sign_in_as(client, data_dir, ADMIN)
    for path, data, status_code in (
        (tokens, {"label": " ", "choice": "read-only"}, 422),
        (tokens, {"label": "x", "choice": "user", "owner": VISITOR}, 404),
        (f"{tokens}/revoke", {"id": str(theirs)}, 403),
        (f"{tokens}/revoke", {"id": "999"}, 404),
        (f"{tokens}/disconnect", {"id": str(connection)}, 403),
        (f"{tokens}/disconnect", {"id": "999"}, 404),
    ):
        response = post(client, path, **data)
        assert response.status_code == status_code, (path, data)
        assert 'role="alert"' in response.text
        assert_in_section(response.text, tokens)


@BOTH
@pytest.mark.parametrize(
    ("action", "store", "method"),
    [
        ("", "api_tokens", "create"),
        ("/revoke", "api_tokens", "revoke"),
        ("/disconnect", "connections", "disconnect"),
        (None, "api_tokens", "visible_to"),
    ],
)
def test_errors_stay(
    client: TestClient,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tokens: str,
    action: str | None,
    store: str,
    method: str,
) -> None:
    """Check that an error is shown in the section the page, or the change, was asked for in."""

    def broken(*args: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(getattr(client.app.state, store), method, broken)
    sign_in_as(client, data_dir, ADMIN)
    if action is None:
        response = client.get(tokens)
    else:
        response = post(client, f"{tokens}{action}", id="1", label="x", choice="read-only")
    assert response.status_code == 500
    assert_in_section(response.text, tokens)


@BOTH
def test_sign_in_returns(client: TestClient, tokens: str) -> None:
    """Check that signing in returns to the section's tokens page, from its address and from a form's.

    A form's own address may have no page to return to, such as `…/revoke`.
    """
    response = client.get(tokens)
    assert response.status_code == 303
    assert parse_qs(urlsplit(response.headers["Location"]).query) == {"next": [tokens]}
    for path in (tokens, f"{tokens}/revoke", f"{tokens}/disconnect"):
        response = post(client, path, id="1", label="x")
        assert response.status_code == 401
        links = [each.attrs["href"] for each in Elements(response.text).tagged("a") if each.words == "Sign in"]
        assert len(links) == 2  # the navigation bar's, and the page's
        for link in links:
            url = urlsplit(str(link))
            assert (url.path, parse_qs(url.query)) == (SIGN_IN, {"next": [tokens]}), path


@BOTH
@pytest.mark.parametrize("email", [USER, ADMIN])
def test_protected(client: TestClient, data_dir: Path, email: str, tokens: str) -> None:
    """Check that each address refuses another site's posts, a body over the limit, and a file."""
    store: TokenStore = client.app.state.api_tokens
    number = store.create(email, "kept", TokenType.READ_ONLY, NOW)[1].id
    connection = connect(client, email)
    sign_in_as(client, data_dir, email)
    for action, id_ in (("", 0), ("/revoke", number), ("/disconnect", connection)):
        data = {"label": "new", "choice": "read-only", "id": str(id_)}
        response = client.post(f"{tokens}{action}", data=data, headers={"Sec-Fetch-Site": "cross-site"})
        assert response.status_code == 403, action
        assert post(client, f"{tokens}{action}", **data, extra="x" * 5000).status_code == 413, action
        assert client.post(f"{tokens}{action}", data=data, files={"f": b"x"}, headers=SAME_SITE).status_code == 400
    assert [each.token.label for each in store.visible_to(email)[1]] == ["kept"]
    assert len(client.app.state.connections.visible_to(email, datetime.now(UTC))) == 1


@pytest.mark.parametrize("email", [None, VISITOR, USER, ADMIN])
def test_overview_links_connections(client: TestClient, data_dir: Path, email: str | None) -> None:
    """Check that the Overview links the list of connected assistants itself, only for those with access."""
    if email is not None:
        sign_in_as(client, data_dir, email)
    text = client.get(OVERVIEW).text
    links = [each.attrs["href"] for each in Elements(text).tagged("a") if each.words == "connected AI assistants"]
    assert "You can disconnect it at any time" in " ".join(text.split())
    if email in (USER, ADMIN):
        assert links == [f"{API_TOKENS}#assistants"]
        assert Elements(client.get(API_TOKENS).text).by_id("assistants").words == "Connected AI assistants"
    else:
        assert links == []


def test_auth_disabled(data_dir: Path) -> None:
    """Check that with `AUTH_DISABLED` everyone sees an admin's tabs, and nothing can be changed at either address."""
    with TestClient(make_app(), follow_redirects=False) as client:
        assert tabs(client.get(OVERVIEW).text) == ("API", API_TABS, ["Overview"])
        for path, (name, section_tabs) in SECTIONS.items():
            pages = [client.get(path), post(client, path, label="x", choice="read-only")]
            pages.append(post(client, f"{path}/revoke", id="1"))
            pages.append(post(client, f"{path}/disconnect", id="1"))
            assert [each.status_code for each in pages] == [200, 409, 404, 404]
            for page in pages:
                assert tabs(page.text) == (name, section_tabs, ["Tokens & Connections"])
                assert "the API needs no token" in html.unescape(page.text)


def test_under_root_path(data_dir: Path) -> None:
    """Check the tabs, the forms and the redirects under a root path, with another reserved prefix."""
    settings = {"BASE_URL": "http://example.org/root/", "RESERVED_PREFIX": "_site"}
    with TestClient(make_app(settings=AUTH_ON | settings), root_path="/root", follow_redirects=False) as client:
        path = "/root/_site/api-access/tokens"
        location = urlsplit(client.get(path).headers["Location"])
        assert parse_qs(location.query) == {"next": ["/_site/api-access/tokens"]}
        refused = Elements(post(client, f"{path}/revoke", id="1").text).tagged("a")
        assert parse_qs(urlsplit(str(refused[-1].attrs["href"])).query) == {"next": ["/_site/api-access/tokens"]}
        sign_in_as(client, data_dir, SEED_ADMIN)
        text = client.get(path).text
        expected = {"Overview": "/root/_site/api-access", "Tokens & Connections": path}
        assert tabs(text) == ("API", expected, ["Tokens & Connections"])
        assert f'action="{path}"' in text
        number = client.app.state.api_tokens.create(SEED_ADMIN, "x", TokenType.READ_ONLY, NOW)[1].id
        assert post(client, f"{path}/revoke", id=str(number)).headers["Location"] == path

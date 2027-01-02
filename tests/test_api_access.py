"""Tests for the API access page, and what leads to it (P-75; U-60, O-14; DESIGN.md §2.11)."""

import html
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from browl.accounts import NotAllowedError
from browl.api_tokens import new_token
from browl.auth import callback_url
from browl.enums import JobStage, Role, TokenType
from browl.pages import api_access_url
from tests.helpers import AUTH_ON, SEED_ADMIN, Elements, TestClient, endless, load_onto, make_app
from tests.helpers import sign_in_as as sign_in

PAGE = "/_browl/api-access"
URL = f"http://example.org{PAGE}"
"""The page's absolute URL, from the tests' `BASE_URL`."""
API = "/_browl/api/v1"
DOCS = f"{API}/docs"
TOKENS = "/_browl/api-access/tokens"
TABS = {"Overview": PAGE, "Tokens & Connections": TOKENS}
"""The section's tabs, for those with a role; the text links the second by the same name."""
SIGN_IN = "/_browl/admin/sign-in"
USER = "user@example.org"
ADMIN = "other.admin@example.org"
VISITOR = "visitor@example.org"
"""Someone with a Google account but no role."""
ASK = "Ask the site's administrator"
ALWAYS = {"The API's docs": DOCS, "The tools they use": "/_browl/mcp-tools"}
"""The page's links for every viewer, whatever else it links."""
SAME_SITE = {"Sec-Fetch-Site": "same-origin"}
ENTITY = f"{API}/entity?iri=http://example.org/onto"


@contextmanager
def serving(settings: Mapping[str, object] = {}, auth: bool = True) -> Iterator[TestClient]:
    """Yield a client of an app with no ontology, a user and a second admin; it doesn't follow redirects."""
    app = make_app(settings=(AUTH_ON if auth else {}) | dict(settings))
    with TestClient(app, follow_redirects=False) as client:
        app.state.accounts.add(USER, Role.USER, SEED_ADMIN, datetime.now(UTC))
        app.state.accounts.add(ADMIN, Role.ADMIN, SEED_ADMIN, datetime.now(UTC))
        yield client


@pytest.fixture
def client(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app with sign-in on."""
    with serving() as test_client:
        yield test_client


def main(client: TestClient, path: str = PAGE) -> tuple[str, dict[str, str | None]]:
    """Return the text of a page's `<main>`, spaces collapsed, and its links' URLs by their text."""
    elements = Elements(client.get(path).text)
    [content] = elements.tagged("main")
    links = {each.words: each.attrs["href"] for each in elements.tagged("a") if elements.in_main(each)}
    return content.words, links


def test_anonymous(client: TestClient) -> None:
    """Check that someone not signed in is told where the API is, how to send a token, and how to be given one."""
    text, links = main(client)
    assert f"through its API at http://example.org{API}." in text
    assert f'curl -H "Authorization: Bearer browl_…" "http://example.org{API}/classes"' in text
    assert f"{ASK} for access." in text
    assert "Add your Google account, so you can sign in and create your own tokens." in text
    assert "Create a token and send it to you." in text
    assert links == ALWAYS | {"sign in": SIGN_IN}


def test_no_role(client: TestClient, data_dir: Path) -> None:
    """Check that an account with no role is named, and told to ask an admin to add it, or to sign in with another."""
    sign_in(client, data_dir, VISITOR)
    text, links = main(client)
    assert f"You're signed in as {VISITOR}, which has no access yet. {ASK} to add this account." in text
    assert links == ALWAYS | {"sign in with that one": f"{SIGN_IN}?switch=1"}


@pytest.mark.parametrize("email", [USER, ADMIN, SEED_ADMIN])
def test_with_role(client: TestClient, data_dir: Path, email: str) -> None:
    """Check that a user or an admin is sent to their tokens, and not told to ask anyone."""
    sign_in(client, data_dir, email)
    text, links = main(client)
    assert "Your account has access. Create and revoke your tokens on the Tokens & Connections page." in text
    assert ASK not in text
    assert links == ALWAYS | TABS


@pytest.mark.parametrize("email", [None, VISITOR, USER, ADMIN])
@pytest.mark.parametrize("contact", ["", "help@example.org"])
def test_contact_reminder(data_dir: Path, email: str | None, contact: str) -> None:
    """Check that only an admin is told that visitors have no one to contact, and only if `ACCESS_CONTACT` is unset."""
    with serving({"ACCESS_CONTACT": contact}) as client:
        if email is not None:
            sign_in(client, data_dir, email)
        text, _ = main(client)
    assert ("visitors aren't told how to contact you" in text) == (email == ADMIN and not contact)
    assert ("ACCESS_CONTACT" in text) == (email == ADMIN and not contact)


@pytest.mark.parametrize("contact", ["", "help@example.org"])
def test_auth_disabled(data_dir: Path, contact: str) -> None:
    """Check that with `AUTH_DISABLED` the page says that no token is needed, and nothing about getting one."""
    with serving({"ACCESS_CONTACT": contact}, auth=False) as client:
        text, links = main(client)
        assert client.get(PAGE).headers["Cache-Control"] == "no-store"
    assert "Sign-in is off on this site, so the API needs no token." in text
    assert "Authorization" not in text and "Ask" not in text
    assert links == ALWAYS | TABS


@pytest.mark.parametrize("email", [None, VISITOR, USER, SEED_ADMIN])
def test_not_cached(client: TestClient, data_dir: Path, email: str | None) -> None:
    """Check that no kind of viewer's page is cached, by the browser or in the page cache."""
    if email is not None:
        sign_in(client, data_dir, email)
    for _ in range(2):
        response = client.get(PAGE)
        assert (response.status_code, response.headers["Cache-Control"]) == (200, "no-store")
    cache = client.app.state.page_cache.cache_info()
    assert (cache.hits, cache.currsize) == (0, 0)


@pytest.mark.parametrize("loading", [False, True])
def test_no_ontology_ready(client: TestClient, loading: bool) -> None:
    """Check that the page, in the site's frame, and the API's docs it links are served while no ontology is ready."""
    if loading:
        client.app.state.jobs.register(JobStage.LOADING, endless())
        client.call(client.app.state.jobs.start)
    assert client.get("/onto").status_code == 503
    page = client.get(PAGE)
    assert page.status_code == 200
    assert '<nav class="site-nav"' in page.text
    assert client.get(DOCS).status_code == 200
    assert client.get(f"{API}/openapi.json").status_code == 200


def test_connect_by_signing_in(data_dir: Path) -> None:
    """Check that the page sets up an assistant in two steps, and gives both ways to do the second."""
    with TestClient(make_app(settings=AUTH_ON | {"BASE_URL": "https://example.org/"})) as client:
        page = client.get(PAGE).text
    parts = ["1. Add this site to your assistant", "2. Give it access", "<b>Sign in:</b>", "<b>Use an API token:</b>"]
    assert sorted(parts, key=page.index) == parts
    assert page.count("Use a read-only token, as the tools need no more.") == 1


@pytest.mark.parametrize(
    ("contact", "text", "href"),
    [
        ("Ontology-Help@Example.org", "ontology-help@example.org", "mailto:ontology-help@example.org"),
        ("a+b?c&d@example.org", "a+b?c&d@example.org", "mailto:a+b%3Fc%26d@example.org"),
        ("https://example.org/ask?for=api&x=1", *["https://example.org/ask?for=api&x=1"] * 2),
        ("http://example.org/ask", *["http://example.org/ask"] * 2),
    ],
)
@pytest.mark.parametrize("email", [None, VISITOR])
def test_contact(data_dir: Path, contact: str, text: str, href: str, email: str | None) -> None:
    """Check that `ACCESS_CONTACT` is linked for those who need access: an email address by `mailto:`, or a URL."""
    with serving({"ACCESS_CONTACT": contact}) as client:
        if email is not None:
            sign_in(client, data_dir, email)
        words, links = main(client)
    assert f"{ASK} ({text}) " in words
    assert links[text] == href


@pytest.mark.parametrize("email", [None, VISITOR, USER])
def test_no_admin_address(client: TestClient, data_dir: Path, email: str | None) -> None:
    """Check that the page shows no admin's address, a seed admin's or another's, to anyone else."""
    if email is not None:
        sign_in(client, data_dir, email)
    text = html.unescape(client.get(PAGE).text)
    assert SEED_ADMIN not in text and ADMIN not in text


def test_refusals_give_url(client: TestClient, data_dir: Path) -> None:
    """Check that every 401 of the API, and every 403 of an account with no role, gives the page's URL.

    On the routes for users and on those for admins; `PAGE` is served under `BASE_URL`, whatever host was asked for.
    """
    store = client.app.state.api_tokens
    token, row = store.create(USER, "laptop", TokenType.READ_ONLY, datetime.now(UTC))
    assert store.revoke(USER, row.id) is not None
    load_onto(client)
    for path in (ENTITY, f"{API}/users"):
        for headers in (
            {},
            {"Authorization": f"Bearer {token}"},  # revoked
            {"Authorization": f"Bearer {new_token()}"},  # unknown
            {"Authorization": "Bearer nonsense"},
            {"Host": "proxy.example"},
        ):
            response = client.get(path, headers=headers)
            assert response.status_code == 401
            assert response.json()["detail"].endswith(f" How to get access: {URL}"), (path, headers)
    sign_in(client, data_dir, VISITOR)
    for path in (ENTITY, f"{API}/users"):
        response = client.get(path, headers=SAME_SITE)
        assert response.status_code == 403
        assert response.json()["detail"].endswith(f" How to get access: {URL}"), path


def test_refusals_with_role(client: TestClient, data_dir: Path) -> None:
    """Check that the 403s of an account that has a role are as they were, without the page's URL."""
    token, _ = client.app.state.api_tokens.create(USER, "laptop", TokenType.READ_ONLY, datetime.now(UTC))
    response = client.get(f"{API}/users", headers={"Authorization": f"Bearer {token}"})
    assert (response.status_code, response.json()["detail"]) == (403, "This needs an admin's read/write API token.")
    sign_in(client, data_dir, USER)
    response = client.get(f"{API}/users", headers=SAME_SITE)
    assert (response.status_code, response.json()["detail"]) == (403, "Only an admin may do this.")


@pytest.mark.parametrize("role", [None, Role.USER])
def test_role_lost_meanwhile(
    client: TestClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch, role: Role | None
) -> None:
    """Check that an admin who lost their role after the request arrived gets the URL only if they have none left."""

    def refuse(*args: object) -> None:
        raise NotAllowedError(role)

    monkeypatch.setattr(client.app.state.accounts, "add_user", refuse)
    sign_in(client, data_dir, ADMIN)
    response = client.post(f"{API}/users", json={"email": "new@example.org"}, headers=SAME_SITE)
    assert response.status_code == 403
    assert (URL in response.json()["detail"]) == (role is None)


def test_under_root_path(data_dir: Path) -> None:
    """Check the page's links and URLs under a root path, with another reserved prefix."""
    settings = {"BASE_URL": "https://example.org/root/", "RESERVED_PREFIX": "_site"}
    url = "https://example.org/root/_site/api-access"
    app = make_app(settings=AUTH_ON | settings)
    with TestClient(app, root_path="/root") as client:
        text, links = main(client, "/root/_site/api-access")
        assert links == {
            "The API's docs": "/root/_site/api/v1/docs",
            "The tools they use": "/root/_site/mcp-tools",
            "sign in": "/root/_site/admin/sign-in",
        }
        assert "at https://example.org/root/_site/api/v1." in text
        assert client.get("/root/_site/api/v1/users").json()["detail"].endswith(url)
        schema = client.get("/root/_site/api/v1/openapi.json").json()
        assert f"[API access]({url})" in schema["info"]["description"]
    assert api_access_url(app) == url
    assert callback_url(app) == "https://example.org/root/_site/admin/oidc-callback"


def test_refusal_links_page(client: TestClient, data_dir: Path) -> None:
    """Check that the pages' refusal of an account with no role links the page, and that of a user doesn't."""
    sign_in(client, data_dir, VISITOR)
    refusal = client.get(TOKENS)
    assert refusal.status_code == 403
    assert "The API access page says how to get access." in main(client, TOKENS)[0]
    assert main(client, TOKENS)[1]["API access"] == PAGE
    sign_in(client, data_dir, USER)
    assert "API access" not in main(client, "/_browl/admin/upload")[1]

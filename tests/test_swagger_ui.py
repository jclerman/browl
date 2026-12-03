"""Tests for the Swagger UI pages (`browl.swagger_ui`; DESIGN.md §2.13): the pinned CDN files, checked by SRI."""

import re
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from browl.swagger_ui import SWAGGER_UI_INTEGRITY, SWAGGER_UI_URL, SWAGGER_UI_VERSION
from tests.helpers import make_app

pytestmark = pytest.mark.usefixtures("data_dir")

FILES = ("swagger-ui-bundle.js", "swagger-ui.css")


def test_hashes_pinned() -> None:
    """Check that the pinned version has a hash for each file, and that no other version's are kept.

    Changing `SWAGGER_UI_VERSION` without hashing its files fails here: the hashes are keyed by the version.
    """
    assert set(SWAGGER_UI_INTEGRITY) == {SWAGGER_UI_VERSION}, (
        f"Swagger UI is pinned at {SWAGGER_UI_VERSION}, but SWAGGER_UI_INTEGRITY has hashes for"
        f" {sorted(SWAGGER_UI_INTEGRITY)}: hash the new version's files (see its docstring), and drop the old."
    )
    hashes = SWAGGER_UI_INTEGRITY[SWAGGER_UI_VERSION]
    assert set(hashes) == set(FILES)
    assert all(re.fullmatch(r"sha384-[A-Za-z0-9+/]{64}", each) for each in hashes.values())
    assert re.fullmatch(r"https://cdn\.jsdelivr\.net/npm/swagger-ui-dist@\d+\.\d+\.\d+", SWAGGER_UI_URL)
    assert SWAGGER_UI_URL.endswith(f"@{SWAGGER_UI_VERSION}")


class _Assets(HTMLParser):
    """The attributes of a page's scripts and stylesheets, by URL, and its inline scripts' text."""

    def __init__(self) -> None:
        super().__init__()
        self.assets: dict[str, dict[str, str | None]] = {}
        self.inline: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        url = found.get("src") if tag == "script" else found.get("href") if found.get("rel") == "stylesheet" else None
        if url is not None:
            self.assets[url] = found
        self._in_script = tag == "script" and url is None

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.inline.append(data)

    def handle_endtag(self, tag: str) -> None:
        self._in_script = False


@pytest.mark.parametrize(
    ("path", "schema"), [("/_browl/admin/docs", "/_browl/admin/openapi.json"), ("/_browl/api/v1/docs", None)]
)
def test_integrity(path: str, schema: str | None) -> None:
    """Check that both docs pages load the pinned files with their hashes, anonymously, and start Swagger UI.

    Swagger UI starts with the plugin that names union members in its type summaries, which wraps the hook its JSON
    Schema views get their functions from. Whether it works is checked by hand in a browser: Swagger UI comes from a
    CDN, out of reach of the offline browser tests.
    """
    with TestClient(make_app()) as client:
        response = client.get(path)
    assert response.status_code == 200
    assert "Content-Security-Policy" not in response.headers  # the init script is inline
    parsed = _Assets()
    parsed.feed(response.text)
    for name in FILES:
        attributes = parsed.assets[f"{SWAGGER_UI_URL}/{name}"]
        assert attributes["integrity"] == SWAGGER_UI_INTEGRITY[SWAGGER_UI_VERSION][name]
        assert attributes["crossorigin"] == "anonymous"
    [init] = [text for text in parsed.inline if text.strip()]
    assert "SwaggerUIBundle({" in init
    assert f'url: "{schema or "/_browl/api/v1/openapi.json"}"' in init
    assert ("oauth2RedirectUrl" in init) == (schema is not None)
    assert "plugins: [NameUnionMembers]," in init
    assert "withJSONSchema202012SystemContext: (original, system) =>" in init

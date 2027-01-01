"""Take the manual's screenshots (docs/manual/screenshots/) from a running browl, signed in as a seed admin.

Uploads the demo ontology, `browl/deploy/pets.ttl` (`browl demo`'s), with ELK, then captures the pages the manual
shows, and adds a user and creates four API tokens to show the API tokens page. Run it against a throwaway stack, never
one serving a real ontology, since it replaces the ontology and signs in without Google:

    BROWL_PORT=127.0.0.1:8765 docker compose -p browl-manual -f docker-compose.yml -f override.yml up -d --build --wait
    BROWL_SESSION_KEY="$(docker compose -p browl-manual exec -T app cat /data/session.key)" \
        poetry run python scripts/manual_screenshots.py http://localhost:8765

where `override.yml` sets the app's `BASE_URL: http://localhost:8765/`, `AUTH_DISABLED: "false"`,
`SEED_ADMINS: '["admin@example.org"]'`, and placeholder `OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET` (any text: sign-in
itself isn't used), overriding any in `.env`. Sign-in stays on because an API token needs an owner. The script signs
in by making the session cookie the app would set for `--admin` (`admin@example.org` by default), signed with the
stack's session key, which the app makes on first start. Remove the stack afterwards with
`docker compose -p browl-manual down -v`.
"""

import argparse
import json
import logging
import os
import time
from base64 import b64encode
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from itsdangerous import TimestampSigner
from playwright.sync_api import Page, ViewportSize, expect, sync_playwright

from browl.auth import SESSION_COOKIE

logger = logging.getLogger(__name__)

SCREENSHOTS = Path(__file__).resolve().parent.parent / "docs" / "manual" / "screenshots"
ONTOLOGY = Path(__file__).resolve().parent.parent / "browl" / "deploy" / "pets.ttl"
NAMESPACE = "https://example.org/pets/"
VIEWPORT: ViewportSize = {"width": 1280, "height": 800}
LOAD_TIMEOUT_MS = 180_000
HOME = "/example.org/pets"
TREE_OPEN = ("LivingThing", "Animal", "Pet", "Vertebrate", "Mammal")
"""The classes open in the tree's screenshot: pet shows the class the reasoner placed under it."""
PROPERTY_TREE_OPEN = "relatedTo"
"""The object property open in the property tree's screenshot."""
API_ENTITY = "/_browl/api/v1/entity"
"""The operation open in the API docs' screenshot."""
API_DOCS_VIEWPORT: ViewportSize = {"width": 1280, "height": 1170}
"""Taller than `VIEWPORT`, so the API docs' screenshot shows the open operation's parameter under the docs' title."""
USER = "user@example.org"
"""The user the script adds, and creates a token for."""
USERS_CHOICE = "A user's, read-only"
"""The choice on the form for a token for `USER`."""
TOKENS = (
    ("notebook", "Yours, read-only"),
    ("ci", "Yours, read/write"),
    ("laptop", USERS_CHOICE),
    ("indexer", "A service token"),
)
"""The API tokens the script creates, each a label and a choice on the form: the user's is shown as just created, then
all are listed."""


def shoot(page: Page, name: str, full_page: bool = False) -> None:
    """Save a screenshot of the page as `name`.png."""
    path = SCREENSHOTS / f"{name}.png"
    page.screenshot(path=path, full_page=full_page)
    logger.info("Saved %s", path)


def served_generation(page: Page, base: str) -> int:
    """Return the number of the load the site serves, from the load status's JSON; 0 if it serves none."""
    status = page.request.get(f"{base}/_browl/admin/status", headers={"Accept": "application/json"})
    return status.json()["served_generation"] or 0


def wait_until_served(page: Page, base: str, previous: int) -> None:
    """Wait for the load just started to be served, in place of the `previous` one (`served_generation`)."""
    deadline = time.monotonic() + LOAD_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        if served_generation(page, base) > previous:
            return
        page.wait_for_timeout(100)
    raise TimeoutError(f"The load wasn't served within {LOAD_TIMEOUT_MS} ms of the upload")


def shoot_property_tree(page: Page, base: str) -> None:
    """Save the object property tree with both kinds of bars, once the usage counts are ready, then turn them off."""
    page.goto(f"{base}/_browl/tree/object-properties?open=" + quote(NAMESPACE + PROPERTY_TREE_OPEN, safe=""))
    deadline = time.monotonic() + LOAD_TIMEOUT_MS / 1000
    while page.locator(".tree-usages-note").count():  # there, though hidden, until they're ready
        if time.monotonic() > deadline:
            raise TimeoutError(f"The usage counts weren't ready within {LOAD_TIMEOUT_MS} ms")
        page.wait_for_timeout(500)
        page.reload()
    chips = [page.get_by_role("checkbox", name=name, exact=True) for name in ("Descendants", "Usages")]
    for chip in chips:
        chip.check(force=True)  # visually hidden, under its label
    shoot(page, "tree-properties")
    for chip in chips:
        chip.uncheck(force=True)


def entity_path(local_name: str) -> str:
    """Return the proxied URL path of a demo ontology entity."""
    return "/example.org/pets/" + local_name


def session_cookie(key: str, email: str) -> str:
    """Return a session cookie's value for an account signed in now, as Starlette's `SessionMiddleware` makes it.

    The session holds the keys `browl.auth` sets on sign-in: the email address, and when the account signed in.
    """
    session = {"email": email, "signed_in_at": datetime.now(UTC).isoformat()}
    return TimestampSigner(key).sign(b64encode(json.dumps(session).encode())).decode()


def main() -> None:
    """Upload the demo ontology and take the screenshots."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url", help="the throwaway browl's address, e.g. http://localhost:8765")
    parser.add_argument("--admin", default="admin@example.org", help="the seed admin to sign in as")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    key = os.environ.get("BROWL_SESSION_KEY")
    if not key:
        parser.error("set BROWL_SESSION_KEY to the stack's session key (see the docstring)")
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport=VIEWPORT, color_scheme="light", timezone_id="UTC")
        page.context.add_cookies([{"name": SESSION_COOKIE, "value": session_cookie(key, args.admin), "url": base}])

        previous = served_generation(page, base)
        page.goto(f"{base}/_browl/admin/upload")
        page.get_by_label("ELK").check()
        page.set_input_files("input[type=file]", ONTOLOGY)
        shoot(page, "admin-upload")
        page.get_by_role("button", name="Upload").click()
        wait_until_served(page, base, previous)
        page.goto(f"{base}/_browl/admin/status")
        expect(page.get_by_text("Published").first).to_be_visible()
        shoot(page, "admin-status")

        page.goto(f"{base}/_browl/admin/users")
        page.get_by_label("Email address").fill(USER)
        page.get_by_role("button", name="Add", exact=True).click()
        expect(page.get_by_role("cell", name=USER, exact=True)).to_be_visible()

        page.goto(f"{base}/_browl/admin/tokens")
        for label, choice in TOKENS:
            page.get_by_label(choice).check()
            if choice == USERS_CHOICE:
                page.get_by_label("Which user").click()
                page.get_by_role("option", name=USER).click()
            page.get_by_label("Label").fill(label)
            page.get_by_role("button", name="Create", exact=True).click()
            expect(page.locator(".new-token")).to_be_visible()
            if choice == USERS_CHOICE:
                shoot(page, "admin-tokens-created")
        page.goto(f"{base}/_browl/admin/tokens")
        shoot(page, "admin-tokens", full_page=True)

        page.goto(base + HOME)
        shoot(page, "home")

        page.goto(base + entity_path("Dog"))
        shoot(page, "entity-overview")

        page.goto(base + entity_path("Person") + "?tab=usage")
        page.wait_for_load_state("networkidle")
        shoot(page, "entity-usage")

        page.goto(base + entity_path("rex"))
        shoot(page, "individual")

        page.goto(f"{base}/_browl/individuals")
        shoot(page, "individuals")

        opened = "&".join("open=" + quote(NAMESPACE + name, safe="") for name in TREE_OPEN)
        page.goto(f"{base}/_browl/tree/classes?{opened}")
        shoot(page, "tree")
        shoot_property_tree(page, base)

        page.goto(base + entity_path("Cat"))
        box = page.locator("#site-search-box")
        box.click()
        box.press_sequentially("do", delay=100)
        expect(page.get_by_role("listbox", name="Suggestions")).to_be_visible()
        shoot(page, "search-suggestions")

        page.goto(f"{base}/_browl/search?q=dog&sub_property_values=true")
        shoot(page, "search-results")

        page.set_viewport_size(API_DOCS_VIEWPORT)
        page.goto(f"{base}/_browl/api/v1/docs")
        page.locator(f'.opblock-summary-path[data-path="{API_ENTITY}"]').click()
        expect(page.locator(".opblock.is-open .parameters")).to_be_visible()
        shoot(page, "api-docs")

        browser.close()


if __name__ == "__main__":
    main()

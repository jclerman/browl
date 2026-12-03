"""Swagger UI, for the JSON API's docs and the admin pages' API docs (DESIGN.md §2.13), from a pinned CDN copy.

The browser checks the CDN's files against their Subresource Integrity hashes, so a file changed on the CDN doesn't
run, same-origin, on a page an admin may be signed in to. FastAPI's `get_swagger_ui_html` can't add `integrity`
attributes, so browl renders the page from its own template, `templates/swagger_ui.html`, with FastAPI's default
parameters.
"""

from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import HTMLResponse

from browl.pages import templates

SWAGGER_UI_VERSION = "5.35.0"
"""The version of `swagger-ui-dist` the docs load, pinned exactly: an accepted exception to the no-CDN rule (§2.13)."""

SWAGGER_UI_URL = f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}"
"""Where the pinned version's files are."""

SWAGGER_UI_INTEGRITY = {
    "5.35.0": {
        "swagger-ui-bundle.js": "sha384-gjRm0bEPMeTmMh5jT2cHccIwCUZSTd8YC+j0d0sXw0MdGEfScduGpSyF3ZSSLkX9",
        "swagger-ui.css": "sha384-WlYgdmXYOOBWL5apwjDEZwN+U3HmXSSu5R6V5aGxEcf7z+KuRNwBhoxKVN1i3D5I",
    },
}
"""The Subresource Integrity hash of each file the docs load, by version: the pinned one's alone, which a test checks.

A new version needs its own: download each file from `SWAGGER_UI_URL` and run
`openssl dgst -sha384 -binary FILE | openssl base64 -A`.
"""


@dataclass(frozen=True)
class Asset:
    """A file of Swagger UI's on the CDN.

    Attributes:
        url: Its URL.
        integrity: Its Subresource Integrity hash.
    """

    url: str
    integrity: str


def asset(name: str) -> Asset:
    """Return a file of the pinned version of Swagger UI, by name, with its hash.

    Raises:
        KeyError: `SWAGGER_UI_INTEGRITY` has no hash for it at the pinned version.
    """
    return Asset(f"{SWAGGER_UI_URL}/{name}", SWAGGER_UI_INTEGRITY[SWAGGER_UI_VERSION][name])


def swagger_ui_html(
    request: Request, openapi_url: str, title: str, oauth2_redirect_url: str | None = None
) -> HTMLResponse:
    """Return the Swagger UI page for an OpenAPI schema, as FastAPI's `get_swagger_ui_html` would, with SRI.

    Args:
        request: The request.
        openapi_url: The schema's root-relative URL.
        title: The page's title.
        oauth2_redirect_url: Swagger UI's OAuth2 redirect page's root-relative URL, if it has one.
    """
    return templates.TemplateResponse(
        request,
        "swagger_ui.html",
        {
            "title": title,
            "openapi_url": openapi_url,
            "oauth2_redirect_url": oauth2_redirect_url,
            "js": asset("swagger-ui-bundle.js"),
            "css": asset("swagger-ui.css"),
        },
    )

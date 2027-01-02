"""The API access page: how to use the JSON API and the MCP endpoint, and how to get access to them.

It's U-60, U-61 and O-14; DESIGN.md §2.11 describes it.

It's public, and served even while no ontology is ready. The API's 401s, and its 403s for an account with no role, give
its URL (`browl.api_tokens.refused`, `browl.api_tokens.forbidden`), and someone with no role lands on it once signed in.
"""

from typing import NamedTuple
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from pydantic import HttpUrl

from browl.api import VERSION_PATH
from browl.api_tokens import tokens_needed
from browl.auth import sign_in_again_href
from browl.oauth import offers_sign_in
from browl.pages import API_ACCESS_PATH, API_SECTION, absolute_url, mcp_url, route_href, templates
from browl.settings import Settings

router = APIRouter()
"""The API access page's route."""


class Contact(NamedTuple):
    """Whom to ask for access, as the page links them.

    Attributes:
        href: The link: a `mailto:` one for an email address.
        text: Its text: the address, or the URL.
    """

    href: str
    text: str


def contact(settings: Settings) -> Contact | None:
    """Return the contact `ACCESS_CONTACT` gives, if it's set."""
    match settings.access_contact:
        case None:
            return None
        case HttpUrl() as url:
            return Contact(str(url), str(url))
        case address:
            return Contact(f"mailto:{quote(address, safe='@+')}", address)


@router.api_route(f"/{API_ACCESS_PATH}", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def api_access_page(request: Request) -> HTMLResponse:
    """Say where the API and the MCP endpoint are, how to send a token, and what the viewer does next to get one.

    That depends on whether they're signed in, and with what role, so the page isn't cached.
    """
    settings: Settings = request.app.state.settings
    return templates.TemplateResponse(
        request,
        "api_access.html",
        {
            "api_url": absolute_url(request.app, f"/{settings.reserved_prefix}/{VERSION_PATH}"),
            "api_docs": route_href(request, "api_swagger_ui"),
            "mcp_url": mcp_url(request.app),
            "mcp_tools": route_href(request, "mcp_tools_page"),
            "tokens": route_href(request, API_SECTION.tokens_route),
            "sign_in": sign_in_again_href(request),
            "auth_disabled": settings.auth_disabled,
            "access_needed": tokens_needed(settings),
            "offers_sign_in": offers_sign_in(settings),
            "user": request.state.user,
            "role": request.state.role,
            "contact": contact(settings),
        },
        headers={"Cache-Control": "no-store"},
    )

"""Sign-in with Google through OpenID Connect, and the guards of the pages that need it (DESIGN.md §2.11).

A signed-in user's verified email is kept in a signed session cookie (Starlette's `SessionMiddleware`), with when they
signed in. `RoleMark` marks each request with the user's role; `require_admin` guards the admin routes, and
`require_role` the page that users who aren't admins may use too. The routes here, signing in and out, are open to
everyone.
"""

import asyncio
import logging
import os
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx2
from authlib.integrations.starlette_client import OAuth, OAuthError, StarletteOAuth2App
from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import RedirectResponse
from joserfc.errors import JoseError
from pydantic import HttpUrl
from starlette.applications import Starlette
from starlette.types import ASGIApp, Receive, Scope, Send

from browl.accounts import AccountStore
from browl.enums import Role
from browl.pages import (
    absolute_url,
    app_path,
    front_href,
    href,
    is_htmx,
    is_under,
    is_under_any,
    link_root,
    return_path,
    route_href,
    same_origin,
    templates,
)
from browl.rate_limit import RateLimit
from browl.settings import Settings

logger = logging.getLogger(__name__)

GOOGLE_METADATA_URL = "https://accounts.google.com/.well-known/openid-configuration"
"""Google's OpenID Connect discovery document."""

SESSION_COOKIE = "browl_session"
"""The session cookie's name."""

SESSION_MAX_AGE_S = 12 * 60 * 60
"""How long a sign-in lasts: the session cookie's lifetime."""

SESSION_KEY_FILE = "session.key"
"""The file in `DATA_DIR` holding the key that signs session cookies, made on first start."""

SESSION_KEY_CHARS = 43
"""The length of the session key `session_key` makes, `secrets.token_urlsafe(32)`; a shorter stored key is refused."""

TOKEN_EXCHANGES_PER_MINUTE = 30
"""How many token exchanges with Google the sign-in callback may make in any minute, app-wide.

Anonymous requests reach the callback, so without a cap they could make browl call Google often (C11)."""

_SESSION_EMAIL = "email"
"""The session's key for the signed-in user's email address."""

_SESSION_SIGNED_IN_AT = "signed_in_at"
"""The session's key for when the user signed in, in ISO 8601: a sign-out since then ends the session."""

_SESSION_NEXT = "next"
"""The session's key for the path to return to once signed in, if one was asked for."""

_SESSION_PAGE = "page"
"""The session's key for the page the sign-in link was on (`_page_before`), if known."""

MAX_PAGE_CHARS = 1000
"""The longest path to a page kept while signing in: a browser drops a cookie over 4 KB, and the sign-in with it."""

_SESSION_SWITCHING = "switching"
"""The session's key for whether a signed-in user is signing in with another account."""


class SignInRequiredError(Exception):
    """A route that needs sign-in was requested by someone not signed in.

    Args:
        reopen: Whether the URL, given by a POST, is also that of the page with the form, so that it can be opened
            again once they signed in.
    """

    def __init__(self, reopen: bool = False) -> None:
        """Say whether the URL can be opened again."""
        super().__init__()
        self.reopen = reopen


class RoleNeededError(Exception):
    """A route was requested by a signed-in user without the role it needs."""


def session_key(data_dir: Path) -> str:
    """Return the key that signs session cookies, making and storing one if there's none yet.

    It's kept in `DATA_DIR`, so sign-ins survive restarts; deleting the file signs everyone out at the next start.

    Raises:
        RuntimeError: The stored key is shorter than `SESSION_KEY_CHARS`, e.g. an emptied file, which would let anyone
            sign a session.
    """
    path = data_dir / SESSION_KEY_FILE
    if path.exists():
        return _read_key(path)
    data_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(32)
    # Written to a private temporary file, synced, then linked into place, so the key is never readable by others or
    # half written, even after a crash, and a key another process stored first wins.
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        file.write(key)
        file.flush()
        os.fsync(file.fileno())
    try:
        os.link(temporary, path)
    except FileExistsError:
        key = _read_key(path)
    finally:
        temporary.unlink()
    return key


def _read_key(path: Path) -> str:
    key = path.read_text().strip()
    if len(key) < SESSION_KEY_CHARS:
        raise RuntimeError(
            f"The session key in {path} is {len(key)} characters, under {SESSION_KEY_CHARS}: delete the file, and"
            " browl makes a new one at its next start (everyone signed in is signed out)"
        )
    return key


def oidc_client(settings: Settings, transport: httpx2.AsyncBaseTransport | None = None) -> StarletteOAuth2App | None:
    """Return the OpenID Connect client for Google sign-in; None if authentication is off.

    Args:
        settings: The settings, with the OAuth client's ID and secret.
        transport: The transport for its calls to Google, which tests replace; httpx2's default if not given.
    """
    if settings.auth_disabled:
        return None
    assert settings.oidc_client_secret is not None  # the settings require it unless auth is off
    client_kwargs: dict[str, Any] = {"scope": "openid email"}
    if transport is not None:
        client_kwargs["transport"] = transport
    client: StarletteOAuth2App = OAuth().register(
        "google",
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret.get_secret_value(),
        server_metadata_url=GOOGLE_METADATA_URL,
        client_kwargs=client_kwargs,
    )
    return client


def callback_url(app: Starlette) -> str:
    """Return the sign-in callback's absolute URL."""
    return absolute_url(app, app.url_path_for("oidc_callback"))


def safe_next(value: str | None) -> str | None:
    """Return a path to return to after signing in, if it's one of this app's: None for any other value.

    Examples:
        >>> safe_next("/_browl/admin/status"), safe_next("//evil.example/"), safe_next("https://evil.example/")
        ('/_browl/admin/status', None, None)
    """
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return None
    parts = urlsplit(value)
    return None if parts.scheme or parts.netloc else value


def sign_in_href(request: Request, next_path: str | None = None) -> str:
    """Return the link to sign in, then to return to a path relative to the app's root, if given."""
    return route_href(request, "sign_in", {"next": next_path} if next_path else None)


def sign_in_again_href(request: Request, next_path: str | None = None) -> str:
    """Return the link to sign in, or for someone signed in, to sign in with another account.

    It then returns to a path relative to the app's root, if given.
    """
    query = {"switch": "1"} if request.state.user is not None else {}
    return route_href(request, "sign_in", query | ({"next": next_path} if next_path else {}))


def requested_path(request: Request) -> str:
    """Return a request's path, relative to the app's root, and its query string, to return to after signing in."""
    path = quote(app_path(request.scope))
    return f"{path}?{request.url.query}" if request.url.query else path


def _page_before(request: Request) -> str | None:
    """Return the page the browser came from (`Referer`), as a path relative to the app's root; None if it isn't known.

    That's the page shown, even after htmx changed the URL, as when switching tabs, which a link in the page wouldn't
    follow. The browser leaves out any fragment. None too for another site's page (by `BASE_URL`), and for one under
    `admin/`: a refusal, or a page needing sign-in, which names itself in `next`.
    """
    settings: Settings = request.app.state.settings
    root, admin = link_root(request.scope), f"/{settings.reserved_prefix}/admin"
    try:
        url = HttpUrl(request.headers.get("Referer", ""))
    except ValueError:
        return None
    here = settings.base_url
    path = url.path or "/"
    if (url.scheme, url.host, url.port) != (here.scheme, here.host, here.port):
        return None
    if root and not is_under(path, root):
        return None
    path = path[len(root) :] or "/"
    if is_under(unquote(path), admin):
        return None
    page = safe_next(f"{path}?{url.query}" if url.query else path)
    return page if page is not None and len(page) <= MAX_PAGE_CHARS else None


def _pop_destination(request: Request) -> tuple[str | None, str | None]:
    """Take from the session the path asked for and the page signed in from, as `_signed_in_redirect` takes them."""
    return safe_next(request.session.pop(_SESSION_NEXT, None)), safe_next(request.session.pop(_SESSION_PAGE, None))


def _signed_in_redirect(
    request: Request, role: Role | None, next_path: str | None, page: str | None
) -> RedirectResponse:
    """Send someone signed in to `next`, or if none was asked for, to where their role starts.

    An admin starts at the upload page, which shows the site's status too. A user stays on the page they signed in
    from, or if that's unknown, goes to the home page. Someone with no role goes to the API access page, which says so,
    and how to get one.

    Args:
        request: The request.
        role: Their role.
        next_path: The path asked for, relative to the app's root.
        page: The page they signed in from, likewise (`_page_before`).
    """
    if next_path is not None:
        target = href(request, next_path)
    elif role is Role.ADMIN:
        target = route_href(request, "upload_page")
    elif role is Role.USER:
        target = href(request, page) if page is not None else front_href(request)
    else:
        target = route_href(request, "api_access_page")
    return RedirectResponse(target, status.HTTP_303_SEE_OTHER, headers={"Cache-Control": "no-store"})


class RoleMark:
    """Record who's signed in (`request.state.user`), and their role (`request.state.role`), None if they have none.

    Every page needs the mark, for the navigation bar's links. With `AUTH_DISABLED`, everyone is an admin. It must run
    inside `SessionMiddleware`. A session from before its account last signed out is cleared, so signing out ends the
    account's sessions on every device. If the database can't be read, the user counts as having no role.

    Args:
        app: The application it wraps.
        passthrough: Path prefixes that serve no pages, e.g. static files, or take no session, so need no mark.
    """

    def __init__(self, app: ASGIApp, passthrough: list[str]) -> None:
        """Wrap the app."""
        self.app = app
        self.passthrough = passthrough

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, marked."""
        if scope["type"] == "http" and not is_under_any(app_path(scope), self.passthrough):
            request = Request(scope)
            settings: Settings = request.app.state.settings
            if settings.auth_disabled:
                request.state.user = request.session.get(_SESSION_EMAIL)
                request.state.role = Role.ADMIN
            else:
                await self._mark(request)
        await self.app(scope, receive, send)

    @staticmethod
    async def _mark(request: Request) -> None:
        request.state.user, request.state.role = None, None
        email = request.session.get(_SESSION_EMAIL)
        if email is None:
            return  # no database read
        signed_in_at = request.session.get(_SESSION_SIGNED_IN_AT)
        if signed_in_at is None:  # a session from before sign-in times were kept
            request.session.clear()
            return
        store: AccountStore = request.app.state.accounts
        try:
            # Read on every request, so removing an account (P-23), or signing out elsewhere, takes effect at once.
            account = await asyncio.to_thread(store.account, email)
        except sqlite3.Error:
            logger.exception("Couldn't read the accounts from %s; treating the user as having no role", store.path)
            request.state.user = email
            return
        if account.signed_out_at is not None and datetime.fromisoformat(signed_in_at) <= account.signed_out_at:
            request.session.clear()
            return
        request.state.user = email
        request.state.role = account.role


async def require_admin(request: Request) -> None:
    """Let only admins through to the admin routes (A-1).

    Raises:
        SignInRequiredError: No one is signed in.
        RoleNeededError: The user signed in isn't an admin.
    """
    await require_role(request)
    if request.state.role is not Role.ADMIN:
        raise RoleNeededError


async def require_role(request: Request) -> None:
    """Let through anyone with a role, user or admin (U-59): only for pages both may use.

    Raises:
        SignInRequiredError: No one is signed in.
        RoleNeededError: The user signed in has no role.
    """
    if request.state.role is not None:
        return
    raise SignInRequiredError if request.state.user is None else RoleNeededError


async def sign_in_required(request: Request, error: Exception) -> Response:
    """Send someone not signed in to sign in, then back to the page they asked for.

    A GET, or a POST to a page's own URL (`SignInRequiredError`), is redirected to sign in; an htmx request, such as the
    status poll after the session expired, gets `HX-Refresh`, so the page reloads and its GET is redirected; any other
    request gets 401 and a link to sign in.
    """
    headers = {"Cache-Control": "no-store"}
    if is_htmx(request):
        return Response(status_code=status.HTTP_401_UNAUTHORIZED, headers=headers | {"HX-Refresh": "true"})
    if request.method == "GET" or (isinstance(error, SignInRequiredError) and error.reopen):
        return RedirectResponse(
            sign_in_href(request, requested_path(request)), status.HTTP_303_SEE_OTHER, headers=headers
        )
    return auth_page(request, "Sign in required", "Sign in to use this page.", status.HTTP_401_UNAUTHORIZED)


async def role_needed(request: Request, error: Exception) -> Response:
    """Refuse a signed-in user without the role a page needs, with 403, saying what their account may do.

    Someone with no role at all also gets a link to the API access page.

    An htmx request, such as the status poll of an admin removed meanwhile, gets `HX-Refresh`, so the page reloads
    and shows the refusal, rather than polling on with stale content.
    """
    if is_htmx(request):
        headers = {"Cache-Control": "no-store", "HX-Refresh": "true"}
        return Response(status_code=status.HTTP_403_FORBIDDEN, headers=headers)
    if request.state.role is Role.USER:
        title, access = "Not an admin", "isn't an admin's account. Only admins can use this page."
    else:
        title, access = "No access", "hasn't been given access. An admin can add it."
    message = f"You're signed in as {request.state.user}, which {access}"
    api_access = route_href(request, "api_access_page") if request.state.role is None else None
    return auth_page(request, title, message, status.HTTP_403_FORBIDDEN, api_access=api_access)


def auth_page(
    request: Request,
    title: str,
    message: str,
    status_code: int,
    headers: dict[str, str] | None = None,
    api_access: str | None = None,
) -> Response:
    """Return a page saying why sign-in failed or a page was refused, with a link to sign in (`sign_in_again_href`).

    Signing in returns to where the route says, if it does (`browl.pages.return_path`).

    Args:
        request: The request.
        title: The page's title.
        message: Why.
        status_code: The response's status.
        headers: Any headers to add.
        api_access: The link to the API access page, if the page is to give it.
    """
    return templates.TemplateResponse(
        request,
        "admin/auth.html",
        {
            "title": title,
            "message": message,
            "sign_in": sign_in_again_href(request, return_path(request)),
            "api_access": api_access,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"} | (headers or {}),
    )


router = APIRouter(prefix="/admin", include_in_schema=False)
"""Signing in and out, under `/{RESERVED_PREFIX}/admin` with the admin routes, but open to everyone."""


@router.get("/sign-in")
async def sign_in(request: Request, next: str | None = None, switch: bool = False) -> Response:
    """Send the browser to Google to sign in, then back to `next`, a path relative to the app's root (A-1).

    Without `next`, or with one that isn't a path of this app, where it returns to depends on the user's role
    (`_signed_in_redirect`). Someone with a role already signed in goes straight there, unless they're to `switch`
    accounts; so does anyone with `AUTH_DISABLED`.
    """
    settings: Settings = request.app.state.settings
    target, page = safe_next(next), _page_before(request)
    if settings.auth_disabled or (request.state.role is not None and not switch):
        return _signed_in_redirect(request, request.state.role, target, page)
    client: StarletteOAuth2App = request.app.state.oidc
    request.session[_SESSION_NEXT] = target
    request.session[_SESSION_PAGE] = page
    request.session[_SESSION_SWITCHING] = switch
    try:
        # select_account, so someone signed in to Google with an account that has no role here can pick another.
        response: Response = await client.authorize_redirect(
            request, callback_url(request.app), prompt="select_account"
        )
    except httpx2.HTTPError:
        logger.exception("Couldn't reach Google to start signing in")
        return auth_page(
            request, "Sign-in failed", "Couldn't reach Google. Try again later.", status.HTTP_502_BAD_GATEWAY
        )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/oidc-callback")
async def oidc_callback(request: Request) -> Response:
    """Finish signing in: Google sends the browser back here with an authorization code (A-1).

    The ID token Google returns for the code gives the user's email address, which must be verified. Then the browser
    returns to the path the sign-in started with, or else to where the address's role starts (`_signed_in_redirect`);
    it's refused there if its role doesn't allow it. Someone with a role already signed in, e.g. back from a second
    sign-in tab, or with Back, goes straight there, as Authlib keeps only the latest sign-in's state; but not if they're
    switching accounts.
    """
    settings: Settings = request.app.state.settings
    switching = request.session.pop(_SESSION_SWITCHING, False)
    if settings.auth_disabled or (request.state.role is not None and not switching):
        return _signed_in_redirect(request, request.state.role, *_pop_destination(request))
    # Only a callback with a code makes Authlib call Google; one with `error`, or without a code, is refused first.
    limit: RateLimit = request.app.state.exchange_limit
    if "code" in request.query_params and "error" not in request.query_params and not limit.allow():
        logger.warning("Refused a sign-in: over %d a minute", limit.per_minute)
        message = "More people are signing in than browl allows right now. Try again in a minute."
        return auth_page(
            request, "Too many sign-ins", message, status.HTTP_429_TOO_MANY_REQUESTS, {"Retry-After": "60"}
        )
    client: StarletteOAuth2App = request.app.state.oidc
    try:
        token: dict[str, Any] = await client.authorize_access_token(request)
    except (OAuthError, JoseError) as error:  # JoseError: an ID token that's invalid, e.g. with the wrong nonce
        logger.warning("Sign-in failed: %r", str(error))  # repr, as anyone can send Google's error text, e.g. newlines
        message = "Google didn't confirm the sign-in. Try again."
        return auth_page(request, "Sign-in failed", message, status.HTTP_400_BAD_REQUEST)
    except httpx2.HTTPError:
        logger.exception("Couldn't reach Google to finish signing in")
        return auth_page(
            request, "Sign-in failed", "Couldn't reach Google. Try again later.", status.HTTP_502_BAD_GATEWAY
        )
    claims: dict[str, Any] = token.get("userinfo") or {}
    email = claims.get("email")
    if not isinstance(email, str) or claims.get("email_verified") is not True:
        message = "Google didn't give a verified email address."
        return auth_page(request, "Sign-in failed", message, status.HTTP_400_BAD_REQUEST)
    email = email.lower()
    request.session[_SESSION_EMAIL] = email
    request.session[_SESSION_SIGNED_IN_AT] = datetime.now(UTC).isoformat()
    logger.info("Signed in: %s", email)
    store: AccountStore = request.app.state.accounts
    try:
        role = (await asyncio.to_thread(store.account, email)).role
    except sqlite3.Error:
        logger.exception("Couldn't read the accounts from %s; treating the user as having no role", store.path)
        role = None
    return _signed_in_redirect(request, role, *_pop_destination(request))


@router.post("/sign-out", dependencies=[Depends(same_origin)])
async def sign_out(request: Request) -> RedirectResponse:
    """Sign out, on every device, and go to the ontology's home page, or the search page if it has none.

    The site's root may have no page: it's an entity's only if one's IRI maps there.

    The time is stored for the account, so its other sessions, and any copy of this one's cookie, are refused from
    now on (`RoleMark`). If it can't be stored, this browser is still signed out.
    """
    email = request.state.user
    request.session.clear()
    if email is not None and not request.app.state.settings.auth_disabled:
        store: AccountStore = request.app.state.accounts
        try:
            await asyncio.to_thread(store.sign_out, email, datetime.now(UTC))
        except sqlite3.Error:
            logger.exception("Couldn't record a sign-out in %s; other sessions stay signed in", store.path)
    return RedirectResponse(front_href(request), status.HTTP_303_SEE_OTHER)

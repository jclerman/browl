"""The JSON API's tokens (DESIGN.md §2.11, API tokens): their store, who may use the API, and the admin page for them.

An admin creates and revokes their own tokens on the API tokens page, under `/{RESERVED_PREFIX}/admin`. A token is
shown once, when it's created; the persistent database's `api_token` table keeps only its SHA-256 digest, with its
owner's canonical email (`browl.admins.canonical_email`), a label, and when it was created and last used. A request's
token is valid while it's in the table and its owner may use the API (`has_api_access`), checked on each request.
Removing an admin deletes their tokens; those of a seed admin dropped from the settings are deleted at startup
(`TokenStore.remove_orphans`).
"""

import asyncio
import hashlib
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, Security, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic.dataclasses import dataclass as validated_dataclass

from browl.admins import AdminStore, canonical_email
from browl.auth import require_admin
from browl.pages import route_href, same_origin, templates
from browl.settings import Settings

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "browl_"
"""What every token starts with, so one found in a log or a repository can be recognized as browl's."""

MAX_LABEL_CHARS = 100
"""The longest label a token may have."""

MAX_TOKENS = 100
"""The most tokens an admin may hold at once, so the table stays small."""

LAST_USED_STEP = timedelta(minutes=1)
"""How stale a token's last use may be before a request records a new one: one write a minute at most, per token."""

MAX_TOKEN_ID = 2**63 - 1
"""The largest token number the revoke form takes: SQLite's largest integer, past which a lookup would fail."""

MAX_FORM_BYTES = 4096
"""The largest request body the API tokens page's forms accept: a label or a token's number, with room to spare."""

bearer = HTTPBearer(auto_error=False, description="An API token, which an admin creates on the API tokens page.")
"""The API's `Authorization: Bearer …` header; absent or of another scheme, it's None, and a session may be used."""


@validated_dataclass(frozen=True)
class ApiToken:
    """A row of the `api_token` table, without its digest.

    Attributes:
        id: Its number, by which its owner revokes it.
        owner: Its owner's email address, canonical (`browl.admins.canonical_email`).
        label: What its owner called it.
        created_at: When it was created.
        last_used_at: When a request last used it, to within `LAST_USED_STEP`; None if none has.
    """

    id: int
    owner: str
    label: str
    created_at: datetime
    last_used_at: datetime | None


def digest(token: str) -> str:
    """Return a token's SHA-256 digest, in hex, as the table stores it.

    Examples:
        >>> digest("browl_0b6c8f3e-6f1a-4c5d-9e2b-7a4d1c3e5f60")[:16]
        '03407a864da6c612'
    """
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    """Return a new random token: `TOKEN_PREFIX`, then a random (version 4) UUID, which `os.urandom` draws.

    That's 122 random bits, in the UUID's 36-character form, e.g. `browl_0b6c8f3e-6f1a-4c5d-9e2b-7a4d1c3e5f60`.
    """
    return f"{TOKEN_PREFIX}{uuid.uuid4()}"


def is_token(text: str) -> bool:
    """Return whether a text has a token's form (`new_token`), so one that hasn't is refused without a lookup.

    Examples:
        >>> is_token("browl_0b6c8f3e-6f1a-4c5d-9e2b-7a4d1c3e5f60")
        True
        >>> is_token("browl_0B6C8F3E-6F1A-4C5D-9E2B-7A4D1C3E5F60")  # not as `new_token` writes it
        False
        >>> is_token("browl_0b6c8f3e-6f1a-1c5d-9e2b-7a4d1c3e5f60")  # version 1
        False
    """
    rest = text.removeprefix(TOKEN_PREFIX)
    if rest == text:
        return False
    try:
        parsed = uuid.UUID(rest)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == rest


def parse_label(text: str) -> str:
    """Return a token's label as typed, trimmed.

    Raises:
        ValueError: It's empty, longer than `MAX_LABEL_CHARS`, or has control characters, which would reach the logs.
    """
    label = text.strip()
    if not label or len(label) > MAX_LABEL_CHARS or not label.isprintable():
        raise ValueError(text)
    return label


class TooManyTokensError(Exception):
    """An admin already holds `MAX_TOKENS` tokens."""


class TokenStore:
    """The persistent database's `api_token` table; `browl.jobs.JobStore` creates and migrates it.

    Each call opens its own connection, so calls can run on any thread.

    Args:
        path: The database file. It must exist: a missing one is an error, not created.
    """

    def __init__(self, path: Path) -> None:
        """Use the database at a path; nothing is opened until a call."""
        self.path = path

    def _connect(self, mode: str) -> closing[sqlite3.Connection]:
        uri = f"{self.path.absolute().as_uri()}?mode={mode}"
        return closing(sqlite3.connect(uri, uri=True, isolation_level=None))

    def create(self, owner: str, label: str, at: datetime) -> tuple[str, ApiToken]:
        """Create a token for an owner, returning it, which isn't stored, and its row.

        Args:
            owner: The owner's email address, in any form.
            label: Its label (`parse_label`).
            at: When it's created.

        Raises:
            TooManyTokensError: The owner holds `MAX_TOKENS` already.
            sqlite3.Error: The database couldn't be written.
        """
        token = new_token()
        key = canonical_email(owner)
        with self._connect("rw") as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                (count,) = connection.execute("SELECT count(*) FROM api_token WHERE owner = ?", (key,)).fetchone()
                if count >= MAX_TOKENS:
                    raise TooManyTokensError(f"{owner} holds {count} tokens")
                cursor = connection.execute(
                    "INSERT INTO api_token (digest, owner, label, created_at) VALUES (?, ?, ?, ?)",
                    (digest(token), key, label, at.isoformat()),
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        assert cursor.lastrowid is not None  # an INSERT's
        return token, ApiToken(cursor.lastrowid, key, label, at, None)

    def tokens(self, owner: str) -> list[ApiToken]:
        """Return an owner's tokens, newest first.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            rows = connection.execute(
                "SELECT id, owner, label, created_at, last_used_at FROM api_token WHERE owner = ?"
                " ORDER BY created_at DESC, id DESC",
                (canonical_email(owner),),
            ).fetchall()
        return [ApiToken(*row) for row in rows]

    def revoke(self, owner: str, token_id: int) -> bool:
        """Delete an owner's token, returning whether it was there: another's is left alone.

        Raises:
            sqlite3.Error: The database couldn't be written.
        """
        with self._connect("rw") as connection:
            cursor = connection.execute(
                "DELETE FROM api_token WHERE id = ? AND owner = ?", (token_id, canonical_email(owner))
            )
        return cursor.rowcount == 1

    def find(self, token: str) -> ApiToken | None:
        """Return the row of a token, by its digest; None if it isn't stored, e.g. revoked.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            row = connection.execute(
                "SELECT id, owner, label, created_at, last_used_at FROM api_token WHERE digest = ?", (digest(token),)
            ).fetchone()
        return None if row is None else ApiToken(*row)

    def remove_orphans(self, seed_admins: Iterable[str]) -> int:
        """Delete the tokens of owners who are no longer admins, neither seed admins nor in `admin`; return how many.

        Removing an admin deletes their tokens (`browl.admins.AdminStore.remove`), but a seed admin dropped from
        `SEED_ADMINS` keeps theirs, which `has_api_access` then refuses; deleting them at startup keeps them from
        working again if the address is added back. It decides as `has_api_access` does, so changes with it.

        Raises:
            sqlite3.Error: The database couldn't be written.
        """
        seeds = json.dumps(sorted({canonical_email(email) for email in seed_admins}))
        with self._connect("rw") as connection:
            cursor = connection.execute(
                "DELETE FROM api_token WHERE owner NOT IN (SELECT email FROM admin)"
                " AND owner NOT IN (SELECT value FROM json_each(?))",
                (seeds,),
            )
        return cursor.rowcount

    def used(self, token: ApiToken, at: datetime) -> None:
        """Record that a request used a token, unless one did within `LAST_USED_STEP` of it.

        Raises:
            sqlite3.Error: The database couldn't be written.
        """
        if token.last_used_at is not None and at - token.last_used_at < LAST_USED_STEP:
            return
        with self._connect("rw") as connection:
            connection.execute("UPDATE api_token SET last_used_at = ? WHERE id = ?", (at.isoformat(), token.id))


def is_admin(settings: Settings, admins: AdminStore, email: str) -> bool:
    """Return whether an account is an admin's: a seed admin's, or listed in the `admin` table (§2.11).

    Raises:
        sqlite3.Error: The database couldn't be read.
    """
    return settings.is_seed_admin(email) or admins.account(email).listed


def has_api_access(settings: Settings, admins: AdminStore, email: str) -> bool:
    """Return whether an account may use the API's non-public routes: for now, whether it's an admin's (§2.11).

    The one place that decides it, for a token's owner and for a signed-in user alike; an "api-access" permission
    will replace the admin check here, and in `TokenStore.remove_orphans`, which deletes the tokens it would refuse.

    Raises:
        sqlite3.Error: The database couldn't be read.
    """
    return is_admin(settings, admins, email)


def refused(detail: str) -> HTTPException:
    """Return the API's 401 for a request without valid credentials, saying what it needs."""
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"})


async def checked_token(
    request: Request, given: str, allowed: Callable[[Settings, AdminStore, str], bool], refusal: str
) -> ApiToken:
    """Return the stored row of a request's API token, if its owner is `allowed`, and record its use.

    The token is kept in `request.state.api_token`, for logs (`requester`). Failing to record its use is logged, but
    doesn't fail the request.

    Args:
        request: The request.
        given: The token it gave (`Authorization: Bearer …`).
        allowed: Whether the token's owner may use the route, such as `has_api_access`.
        refusal: The 401's message for a token that isn't valid or allowed.

    Raises:
        HTTPException: 401, a token unknown, revoked, or whose owner isn't allowed; 500, the database couldn't be read.
    """
    settings: Settings = request.app.state.settings
    admins: AdminStore = request.app.state.admins
    tokens: TokenStore = request.app.state.api_tokens
    try:
        token = await asyncio.to_thread(tokens.find, given) if is_token(given) else None
        if token is None or not await asyncio.to_thread(allowed, settings, admins, token.owner):
            raise refused(refusal)
    except sqlite3.Error as error:
        logger.exception("Couldn't check an API request's access in %s", tokens.path)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Couldn't check the request's access.") from error
    try:
        await asyncio.to_thread(tokens.used, token, datetime.now(UTC))
    except sqlite3.Error as error:  # e.g. the database locked: access is granted, so the request goes on
        logger.warning("Couldn't record API token %d's use in %s: %s", token.id, tokens.path, error)
    request.state.api_token = token
    return token


def requester(request: Request) -> str:
    """Return who sent a request, for a log line: an API token's number and owner, else the account signed in."""
    token: ApiToken | None = getattr(request.state, "api_token", None)
    if token is not None:
        return f"API token {token.id} of {token.owner}"
    user: str | None = getattr(request.state, "user", None)
    return user or "no one signed in (AUTH_DISABLED)"


async def require_api_access(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]
) -> None:
    """Let through only a request with a valid API token, or from an account with API access signed in (§2.13).

    With `AUTH_DISABLED`, everyone has access, as everyone is an admin. A token given is used even with a session.
    Failing to record a token's use is logged, but doesn't fail the request.

    Raises:
        HTTPException: 401, with neither, or with a token that isn't valid (unknown, revoked, or its owner's access
            ended); 500, the database couldn't be read.
    """
    settings: Settings = request.app.state.settings
    if settings.auth_disabled:
        return
    if credentials is not None:
        refusal = "The API token isn't valid: it's unknown, revoked, or its owner has no API access."
        await checked_token(request, credentials.credentials, has_api_access, refusal)
        return
    admins: AdminStore = request.app.state.admins
    user = getattr(request.state, "user", None)
    try:
        if user is not None and await asyncio.to_thread(has_api_access, settings, admins, user):
            return
    except sqlite3.Error as error:
        logger.exception("Couldn't check an API request's access in %s", admins.path)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Couldn't check the request's access.") from error
    raise refused("An API token (Authorization: Bearer …) or an admin's session is required.")


async def require_admin_access(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]
) -> None:
    """Let through only an admin: with an API token of an admin's, or an admin's session from this site (§2.13).

    A session's request sent from another site's page is refused (`browl.pages.same_origin`), as for the other admin
    POSTs; a token can't be sent by another site's page without its script knowing it. With `AUTH_DISABLED`, everyone
    is an admin.

    Raises:
        HTTPException: 401, with neither, or with a token that isn't an admin's; 403, a session's from another site, or
            not an admin's; 500, the database couldn't be read.
    """
    settings: Settings = request.app.state.settings
    if credentials is None:
        same_origin(request)
        if settings.auth_disabled or getattr(request.state, "is_admin", False) is True:
            return
        if getattr(request.state, "user", None) is not None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an admin may do this.")
        raise refused("An admin's API token (Authorization: Bearer …) or session is required.")
    if settings.auth_disabled:
        return
    refusal = "The API token isn't valid: it's unknown, revoked, or not an admin's."
    await checked_token(request, credentials.credentials, is_admin, refusal)


router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(require_admin)],
    include_in_schema=False,
    max_body_size=MAX_FORM_BYTES,
    form_limits={"max_files": 0},
)
"""The API tokens page's routes; every one needs an admin signed in. Form bodies are capped, as on the admins page."""


async def _tokens_page(
    request: Request,
    error: str | None = None,
    created: str | None = None,
    entered: str = "",
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    settings: Settings = request.app.state.settings
    store: TokenStore = request.app.state.api_tokens
    user: str | None = request.state.user
    rows: list[ApiToken] = []
    if user is not None:
        try:
            rows = await asyncio.to_thread(store.tokens, user)
        except sqlite3.Error:
            logger.exception("Couldn't read the API tokens from %s", store.path)
            error = " ".join(filter(None, [error, "Your tokens couldn't be read."]))
            status_code = max(status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
    return templates.TemplateResponse(
        request,
        "admin/tokens.html",
        {
            "tokens": rows,
            "signed_in": user is not None,
            "auth_disabled": settings.auth_disabled,
            "error": error,
            "created": created,
            "entered": entered,
            "max_label_chars": MAX_LABEL_CHARS,
            "api_docs": route_href(request, "api_swagger_ui"),
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/tokens", response_class=HTMLResponse)
async def tokens_page(request: Request) -> HTMLResponse:
    """List the admin's API tokens, with a form to create one and a button to revoke each (§2.11)."""
    return await _tokens_page(request)


@router.post("/tokens", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def create_token(request: Request, label: Annotated[str, Form()] = "") -> Response:
    """Create an API token for the admin signed in, and show it, once, above their tokens.

    The page isn't a redirect, as the token is shown only in this response. Without anyone signed in (with
    `AUTH_DISABLED`), no token can have an owner, so none is made.
    """
    user: str | None = request.state.user
    if user is None:
        message = "Sign-in is off (AUTH_DISABLED), so a token would have no owner; the API needs none."
        return await _tokens_page(request, message, entered=label, status_code=status.HTTP_409_CONFLICT)
    try:
        text = parse_label(label)
    except ValueError:
        message = f"Enter a label of up to {MAX_LABEL_CHARS} characters, without control characters."
        return await _tokens_page(request, message, entered=label, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
    store: TokenStore = request.app.state.api_tokens
    try:
        token, row = await asyncio.to_thread(store.create, user, text, datetime.now(UTC))
    except TooManyTokensError:
        message = f"You hold {MAX_TOKENS} tokens, the most allowed: revoke one first."
        return await _tokens_page(request, message, entered=label, status_code=status.HTTP_409_CONFLICT)
    except sqlite3.Error:
        logger.exception("Couldn't add an API token to %s", store.path)
        message = "Couldn't create the token: the database couldn't be written."
        return await _tokens_page(request, message, entered=label, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
    logger.info("API token %d created by %s", row.id, user)
    return await _tokens_page(request, created=token)


@router.post("/tokens/revoke", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def revoke_token(request: Request, token_id: Annotated[int, Form(alias="id", ge=1, le=MAX_TOKEN_ID)]) -> Response:
    """Revoke one of the admin's API tokens, then show the list; one already revoked is no error."""
    user: str | None = request.state.user
    if user is None:
        return RedirectResponse(route_href(request, "tokens_page"), status.HTTP_303_SEE_OTHER)
    store: TokenStore = request.app.state.api_tokens
    try:
        revoked = await asyncio.to_thread(store.revoke, user, token_id)
    except sqlite3.Error:
        logger.exception("Couldn't revoke an API token in %s", store.path)
        message = "Couldn't revoke the token: the database couldn't be written."
        return await _tokens_page(request, message, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
    if revoked:
        logger.info("API token %d revoked by %s", token_id, user)
    return RedirectResponse(route_href(request, "tokens_page"), status.HTTP_303_SEE_OTHER)

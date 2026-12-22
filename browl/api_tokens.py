"""The JSON API's tokens (DESIGN.md §2.11, API tokens): their store, who may use the API, and the page to manage them.

On the API tokens page, under `/{RESERVED_PREFIX}/admin`, a user creates and revokes their own tokens, and an admin also
the service tokens, which have no owner. A token is shown once, when it's created; the persistent database's `api_token`
table keeps only its SHA-256 digest, with its owner's and its issuer's canonical emails
(`browl.emails.canonical_email`), its type, a label, and when it was created and last used. A request with a token has
the lesser of what the token's type allows and its owner's current role (`token_role`), checked on each request.

Only an admin ever has a read/write token: `TokenStore` creates none for anyone else, and changing an account's role, or
removing it, changes its tokens to match in the same transaction (`browl.accounts.AccountStore`).
"""

import asyncio
import hashlib
import logging
import sqlite3
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, Security, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic.dataclasses import dataclass as validated_dataclass

from browl.accounts import AccountStore, StateStore
from browl.auth import require_role, sign_in_required
from browl.emails import canonical_email
from browl.enums import Role, TokenType
from browl.pages import route_href, same_origin, templates
from browl.settings import Settings
from browl.token_labels import MAX_LABEL_CHARS, parse_label

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "browl_"
"""What every token starts with, so one found in a log or a repository can be recognized as browl's."""

MAX_TOKENS = 100
"""The most tokens an account may hold at once, and the most service tokens there may be, so the table stays small."""

LAST_USED_STEP = timedelta(minutes=1)
"""How stale a token's last use may be before a request records a new one: one write a minute at most, per token."""

MAX_TOKEN_ID = 2**63 - 1
"""The largest token number the revoke form takes: SQLite's largest integer, past which a lookup would fail."""

MAX_FORM_BYTES = 4096
"""The largest request body the API tokens page's forms accept: a label or a token's number, with room to spare."""

bearer = HTTPBearer(
    auto_error=False,
    description="An API token, which its owner, or an admin for a service, creates on the API tokens page.",
)
"""The API's `Authorization: Bearer …` header; absent or of another scheme, it's None, and a session may be used."""

_COLUMNS = "id, owner, issuer, type, label, created_at, last_used_at"
"""The columns of `api_token` that `ApiToken` holds, in its order."""


class TokenChoice(StrEnum):
    """What an admin chooses a new token to be, in the create form; any other user's is read-only.

    Attributes:
        READ_ONLY: Their own, read-only.
        READ_WRITE: Their own, read/write.
        SERVICE: A service token, which is always read-only.
    """

    READ_ONLY = "read-only"
    READ_WRITE = "read-write"
    SERVICE = "service"


TYPE_LABELS = {TokenType.READ_ONLY: "Read-only", TokenType.READ_WRITE: "Read/write"}
"""What the page calls each type of token."""

CHOICE_LABELS = {
    TokenChoice.READ_ONLY: "Yours, read-only",
    TokenChoice.READ_WRITE: "Yours, read/write: also for the API's admin routes, which report and clear the caches",
    TokenChoice.SERVICE: "A service token, read-only: it belongs to the site, so it keeps working if you leave",
}
"""The create form's choices, for an admin."""


@validated_dataclass(frozen=True)
class ApiToken:
    """A row of the `api_token` table, without its digest.

    Attributes:
        id: Its number, by which it's revoked.
        owner: Its owner's email address, canonical (`browl.emails.canonical_email`); None for a service token.
        issuer: The canonical address of who created it: its owner, or the admin who issued it.
        type: Whether it's read-only or read/write.
        label: Its name, unique among its owner's, or among the service tokens.
        created_at: When it was created.
        last_used_at: When a request last used it, to within `LAST_USED_STEP`; None if none has.
    """

    id: int
    owner: str | None
    issuer: str
    type: TokenType
    label: str
    created_at: datetime
    last_used_at: datetime | None


def token_role(token: ApiToken, owner_role: Role | None) -> Role | None:
    """Return the role a request with a token acts in: the lesser of what its type allows and its owner's role.

    The one place that decides it. None if the owner has no role, so the token isn't valid.

    Args:
        token: The token's row.
        owner_role: Its owner's role; ignored for a service token, which has no owner, and is read-only.
    """
    if token.owner is None:
        return Role.USER
    if owner_role is None:
        return None
    return Role.ADMIN if token.type is TokenType.READ_WRITE and owner_role is Role.ADMIN else Role.USER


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


class TooManyTokensError(Exception):
    """An account holds `MAX_TOKENS` tokens already, or there are that many service tokens."""


class DuplicateLabelError(Exception):
    """The owner has a token with that label already, or for a service token, another service token has it."""


class NotAllowedError(Exception):
    """The account's role doesn't let it create the token."""


class TokenStore(StateStore):
    """The persistent database's `api_token` table.

    Args:
        accounts: Who has which role, in the same database.
    """

    def __init__(self, accounts: AccountStore) -> None:
        """Use the accounts' database; nothing is opened until a call."""
        super().__init__(accounts.path)
        self.accounts = accounts

    def create(self, owner: str, label: str, token_type: TokenType, at: datetime) -> tuple[str, ApiToken]:
        """Create a token for the account asking for it, returning it, which isn't stored, and its row.

        Args:
            owner: The owner's email address, in any form.
            label: Its label (`browl.token_labels.parse_label`).
            token_type: Its type.
            at: When it's created.

        Raises:
            NotAllowedError: The owner has no role, or asks for a read/write token without being an admin.
            TooManyTokensError: The owner holds `MAX_TOKENS` already.
            DuplicateLabelError: The owner has a token with that label.
            sqlite3.Error: The database couldn't be written.
        """
        return self._insert(owner, owner, token_type, label, at)

    def issue(self, issuer: str, label: str, at: datetime) -> tuple[str, ApiToken]:
        """Issue a service token, read-only and with no owner, returning it, which isn't stored, and its row.

        Args:
            issuer: The email address of the admin issuing it, in any form.
            label: Its label (`browl.token_labels.parse_label`).
            at: When it's issued.

        Raises:
            NotAllowedError: The issuer isn't an admin.
            TooManyTokensError: There are `MAX_TOKENS` service tokens already.
            DuplicateLabelError: Another service token has that label.
            sqlite3.Error: The database couldn't be written.
        """
        return self._insert(None, issuer, TokenType.READ_ONLY, label, at)

    def _insert(
        self, owner: str | None, issuer: str, token_type: TokenType, label: str, at: datetime
    ) -> tuple[str, ApiToken]:
        token = new_token()
        owner_key, issuer_key = None if owner is None else canonical_email(owner), canonical_email(issuer)
        with self._transaction() as connection:
            # In the transaction, so a token can't outlive its owner's removal, or be read/write past their demotion.
            role = self.accounts.role_in(connection, issuer if owner is None else owner)
            for_admins = owner is None or token_type is TokenType.READ_WRITE
            if role is None or (for_admins and role is not Role.ADMIN):
                raise NotAllowedError(f"{owner or issuer}, whose role is {role}, can't have the token")
            labels = {
                each for (each,) in connection.execute("SELECT label FROM api_token WHERE owner IS ?", (owner_key,))
            }
            if len(labels) >= MAX_TOKENS:
                raise TooManyTokensError(f"{owner or 'services'}: {len(labels)} tokens")
            if label in labels:
                raise DuplicateLabelError(label)
            cursor = connection.execute(
                "INSERT INTO api_token (digest, owner, issuer, type, label, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (digest(token), owner_key, issuer_key, token_type, label, at.isoformat()),
            )
        assert cursor.lastrowid is not None  # an INSERT's
        return token, ApiToken(cursor.lastrowid, owner_key, issuer_key, token_type, label, at, None)

    def tokens(self, owner: str) -> list[ApiToken]:
        """Return an owner's tokens, newest first.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        return self._tokens(canonical_email(owner))

    def service_tokens(self) -> list[ApiToken]:
        """Return the service tokens, whoever issued them, newest first.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        return self._tokens(None)

    def _tokens(self, owner_key: str | None) -> list[ApiToken]:
        with self._connect("ro") as connection:
            rows = connection.execute(
                f"SELECT {_COLUMNS} FROM api_token WHERE owner IS ? ORDER BY created_at DESC, id DESC", (owner_key,)
            ).fetchall()
        return [ApiToken(*row) for row in rows]

    def issued_counts(self) -> Counter[str]:
        """Return how many service tokens each admin issued, by canonical email address.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        return Counter(token.issuer for token in self.service_tokens())

    def revoke(self, by: str, token_id: int) -> bool:
        """Delete a token of an account's own, or for an admin, a service token; return whether there was one to delete.

        Another account's own token is left alone, even for an admin.

        Args:
            by: The email address of the account revoking it, in any form.
            token_id: The token's number.

        Raises:
            NotAllowedError: It's a service token, and the account isn't an admin's.
            sqlite3.Error: The database couldn't be written.
        """
        key = canonical_email(by)
        with self._transaction() as connection:
            row = connection.execute("SELECT owner FROM api_token WHERE id = ?", (token_id,)).fetchone()
            if row is None or row[0] not in (key, None):
                return False
            if row[0] is None and self.accounts.role_in(connection, by) is not Role.ADMIN:
                raise NotAllowedError(f"{by} isn't an admin, so can't revoke service token {token_id}")
            connection.execute("DELETE FROM api_token WHERE id = ?", (token_id,))
        return True

    def find(self, token: str) -> tuple[ApiToken, Role] | None:
        """Return the row of a token, by its digest, and the role a request with it acts in (`token_role`).

        None if it isn't valid: it isn't stored, e.g. revoked, or its owner has no role.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            values = connection.execute(
                f"SELECT {_COLUMNS} FROM api_token WHERE digest = ?", (digest(token),)
            ).fetchone()
            if values is None:
                return None
            row = ApiToken(*values)
            role = token_role(row, None if row.owner is None else self.accounts.role_in(connection, row.owner))
        return None if role is None else (row, role)

    def used(self, token: ApiToken, at: datetime) -> None:
        """Record that a request used a token, unless one did within `LAST_USED_STEP` of it.

        Raises:
            sqlite3.Error: The database couldn't be written.
        """
        if token.last_used_at is not None and at - token.last_used_at < LAST_USED_STEP:
            return
        with self._connect("rw") as connection:
            connection.execute("UPDATE api_token SET last_used_at = ? WHERE id = ?", (at.isoformat(), token.id))


def refused(detail: str) -> HTTPException:
    """Return the API's 401 for a request without valid credentials, saying what it needs."""
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"})


async def checked_token(request: Request, given: str) -> Role:
    """Return the role a request acts in with the API token it gave, and record the token's use.

    The token is kept in `request.state.api_token`, for logs (`requester`). Failing to record its use is logged, but
    doesn't fail the request.

    Args:
        request: The request.
        given: The token it gave (`Authorization: Bearer …`).

    Raises:
        HTTPException: 401, a token unknown, revoked, or whose owner has no role; 500, the database couldn't be read.
    """
    tokens: TokenStore = request.app.state.api_tokens
    try:
        found = await asyncio.to_thread(tokens.find, given) if is_token(given) else None
    except sqlite3.Error as error:
        logger.exception("Couldn't check an API request's access in %s", tokens.path)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Couldn't check the request's access.") from error
    if found is None:
        raise refused("The API token isn't valid: it's unknown, revoked, or its owner's access has ended.")
    token, role = found
    try:
        await asyncio.to_thread(tokens.used, token, datetime.now(UTC))
    except sqlite3.Error as error:  # e.g. the database locked: access is granted, so the request goes on
        logger.warning("Couldn't record API token %d's use in %s: %s", token.id, tokens.path, error)
    request.state.api_token = token
    return role


def requester(request: Request) -> str:
    """Return who sent a request, for a log line: an API token's number and whose it is, else the account signed in."""
    token: ApiToken | None = getattr(request.state, "api_token", None)
    if token is not None:
        whose = f"of {token.owner}" if token.owner is not None else f"for a service, issued by {token.issuer}"
        return f"API token {token.id} {whose}"
    user: str | None = getattr(request.state, "user", None)
    return user or "no one signed in (AUTH_DISABLED)"


async def require_api_access(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]
) -> None:
    """Let through only a request with a valid API token, or from an account with a role signed in (§2.13).

    With `AUTH_DISABLED`, everyone has access, as everyone is an admin. A token given is used even with a session.

    Raises:
        HTTPException: 401, with neither, or with a token that isn't valid; 403, an account with no role signed in; 500,
            the database couldn't be read.
    """
    settings: Settings = request.app.state.settings
    if settings.auth_disabled:
        return
    if credentials is not None:
        await checked_token(request, credentials.credentials)
    elif request.state.role is None:
        if request.state.user is not None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "The account signed in has no access to the API.")
        raise refused(
            "An API token (Authorization: Bearer …), or signing in with an account that has access, is required."
        )


async def require_admin_access(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]
) -> None:
    """Let through only an admin: with a read/write API token, or an admin's session from this site (§2.13).

    A session's request sent from another site's page is refused (`browl.pages.same_origin`), as for the other admin
    POSTs; a token can't be sent by another site's page without its script knowing it. With `AUTH_DISABLED`, everyone
    is an admin.

    Raises:
        HTTPException: 401, with neither, or with a token that isn't valid; 403, a session's from another site, or a
            read-only token's, or an account's that isn't an admin's; 500, the database couldn't be read.
    """
    settings: Settings = request.app.state.settings
    if credentials is None:
        same_origin(request)
        if request.state.role is Role.ADMIN:
            return
        if request.state.user is not None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an admin may do this.")
        raise refused("A read/write API token (Authorization: Bearer …), or an admin's session, is required.")
    if settings.auth_disabled:
        return
    if await checked_token(request, credentials.credentials) is not Role.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This needs an admin's read/write API token.")


async def page_sign_in_required(request: Request, error: Exception) -> Response:
    """Answer a request without a session for a page that needs one: as `sign_in_required`, unless it gave a token.

    The pages take no API token, whatever its type. So a program that sends one is told so, in JSON, rather than sent
    to sign in: with 403 if the token is valid, else 401.
    """
    credentials = await bearer(request)
    if credentials is None:
        return await sign_in_required(request, error)
    try:
        await checked_token(request, credentials.credentials)
        refusal = HTTPException(status.HTTP_403_FORBIDDEN, "API tokens work only on the API: this page needs sign-in.")
    except HTTPException as invalid:
        refusal = invalid
    headers = {"Cache-Control": "no-store"} | dict(refusal.headers or {})
    return JSONResponse({"detail": refusal.detail}, refusal.status_code, headers=headers)


router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(require_role)],
    include_in_schema=False,
    max_body_size=MAX_FORM_BYTES,
    form_limits={"max_files": 0},
)
"""The API tokens page's routes, the only pages that users who aren't admins may use too.

So what only an admin may do here is checked in the store, with the write. Form bodies are capped, as on the users page.
"""


@dataclass(frozen=True)
class _Form:
    """What the create form holds, kept when it's shown again with an error."""

    label: str = ""
    choice: TokenChoice = TokenChoice.READ_ONLY


async def _tokens_page(
    request: Request,
    error: str | None = None,
    created: tuple[str, ApiToken] | None = None,
    entered: _Form = _Form(),
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    """Return the API tokens page: the user's own tokens, and for an admin, the service tokens too, newest first.

    With `AUTH_DISABLED`, it says that the API needs no token, and lists none.
    """
    settings: Settings = request.app.state.settings
    store: TokenStore = request.app.state.api_tokens
    user: str | None = None if settings.auth_disabled else request.state.user
    is_admin = request.state.role is Role.ADMIN
    rows: list[ApiToken] = []
    if user is not None:
        try:
            rows = await asyncio.to_thread(store.tokens, user)
            if is_admin:
                rows += await asyncio.to_thread(store.service_tokens)
        except sqlite3.Error:
            logger.exception("Couldn't read the API tokens from %s", store.path)
            error = " ".join(filter(None, [error, "The tokens couldn't be read."]))
            status_code = max(status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
    return templates.TemplateResponse(
        request,
        "admin/tokens.html",
        {
            "tokens": sorted(rows, key=lambda token: (token.created_at, token.id), reverse=True),
            "is_admin": is_admin,
            "auth_disabled": settings.auth_disabled,
            "error": error,
            "created": created,
            "entered": entered,
            "choices": CHOICE_LABELS,
            "type_labels": TYPE_LABELS,
            "max_label_chars": MAX_LABEL_CHARS,
            "api_docs": route_href(request, "api_swagger_ui"),
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/tokens", response_class=HTMLResponse)
async def tokens_page(request: Request) -> HTMLResponse:
    """List the user's API tokens, and an admin's service tokens, with a form to create one (§2.11)."""
    return await _tokens_page(request)


@router.post("/tokens", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def create_token(
    request: Request, label: Annotated[str, Form()] = "", choice: Annotated[TokenChoice, Form()] = TokenChoice.READ_ONLY
) -> Response:
    """Create an API token for the user signed in, or for a service, and show it, once, above the list.

    The page isn't a redirect, as the token is shown only in this response. Only an admin may choose anything but
    read-only (`TokenStore`). With `AUTH_DISABLED`, none is made: the API needs none, and a token needs an issuer.
    """
    settings: Settings = request.app.state.settings
    user: str | None = request.state.user

    async def refuse(message: str, status_code: int) -> Response:
        return await _tokens_page(request, message, entered=_Form(label, choice), status_code=status_code)

    if settings.auth_disabled or user is None:
        message = "Sign-in is off (AUTH_DISABLED), so no token can be created; the API needs none."
        return await refuse(message, status.HTTP_409_CONFLICT)
    try:
        text = parse_label(label)
    except ValueError:
        message = f"Enter a label of up to {MAX_LABEL_CHARS} characters, without control characters."
        return await refuse(message, status.HTTP_422_UNPROCESSABLE_CONTENT)
    store: TokenStore = request.app.state.api_tokens
    now = datetime.now(UTC)
    try:
        match choice:
            case TokenChoice.SERVICE:
                token, row = await asyncio.to_thread(store.issue, user, text, now)
            case TokenChoice.READ_WRITE:
                token, row = await asyncio.to_thread(store.create, user, text, TokenType.READ_WRITE, now)
            case TokenChoice.READ_ONLY:
                token, row = await asyncio.to_thread(store.create, user, text, TokenType.READ_ONLY, now)
    except NotAllowedError:
        message = "Your account may not create that kind of token: only an admin's may."
        return await refuse(message, status.HTTP_403_FORBIDDEN)
    except DuplicateLabelError:
        whose = "There's a service token" if choice is TokenChoice.SERVICE else "You have a token"
        message = f"{whose} labeled “{text}” already: choose another label, or revoke that one first."
        return await refuse(message, status.HTTP_409_CONFLICT)
    except TooManyTokensError:
        whose = "There are" if choice is TokenChoice.SERVICE else "You hold"
        what = "service tokens" if choice is TokenChoice.SERVICE else "tokens"
        message = f"{whose} {MAX_TOKENS} {what}, the most allowed: revoke one first."
        return await refuse(message, status.HTTP_409_CONFLICT)
    except sqlite3.Error:
        logger.exception("Couldn't add an API token to %s", store.path)
        message = "Couldn't create the token: the database couldn't be written."
        return await refuse(message, status.HTTP_500_INTERNAL_SERVER_ERROR)
    logger.info("API token %d created by %s: %s", row.id, user, choice)
    return await _tokens_page(request, created=(token, row))


@router.post("/tokens/revoke", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def revoke_token(request: Request, token_id: Annotated[int, Form(alias="id", ge=1, le=MAX_TOKEN_ID)]) -> Response:
    """Revoke one of the user's own tokens, or for an admin, a service token, then show the list.

    One already revoked is no error; a service token is refused to a user who isn't an admin (`TokenStore.revoke`).
    """
    settings: Settings = request.app.state.settings
    user: str | None = request.state.user
    if not settings.auth_disabled and user is not None:
        store: TokenStore = request.app.state.api_tokens
        try:
            revoked = await asyncio.to_thread(store.revoke, user, token_id)
        except NotAllowedError:
            message = "Only an admin may revoke a service token."
            return await _tokens_page(request, message, status_code=status.HTTP_403_FORBIDDEN)
        except sqlite3.Error:
            logger.exception("Couldn't revoke an API token in %s", store.path)
            message = "Couldn't revoke the token: the database couldn't be written."
            return await _tokens_page(request, message, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
        if revoked:
            logger.info("API token %d revoked by %s", token_id, user)
    return RedirectResponse(route_href(request, "tokens_page"), status.HTTP_303_SEE_OTHER)

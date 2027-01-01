"""The JSON API's tokens (DESIGN.md §2.11, API tokens): their store, who may use the API, and the page to manage them.

On the API tokens page, under `/{RESERVED_PREFIX}/admin`, a user creates and revokes their own tokens, and an admin also
those of users who aren't admins, and the service tokens, which have no owner (`controls`); `browl.api` has routes for
the users' tokens. A token is shown once, when it's created; the persistent database's `api_token` table keeps only its
SHA-256 digest, with its owner's and its issuer's canonical emails (`browl.emails.canonical_email`), its type, a label,
and when it was created and last used. A request with a token has the lesser of what the token's type allows and its
owner's current role (`token_role`), checked on each request.

Only an admin ever has a read/write token (`browl.accounts.AccountStore._settle_tokens`).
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
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, Security, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic.dataclasses import dataclass as validated_dataclass

from browl.accounts import AccountStore, NotAllowedError, NotAUserError, OwnerIsAdminError, StateStore
from browl.auth import RoleNeededError, require_role, sign_in_required
from browl.emails import canonical_email, parse_email
from browl.enums import Role, TokenType
from browl.oauth_clients import host_of
from browl.pages import FORM_LIMITS, api_access_url, route_href, same_origin, templates
from browl.settings import Settings
from browl.token_labels import MAX_LABEL_CHARS, parse_label

if TYPE_CHECKING:  # not imported: it imports this module
    from browl.connections import Connection, ConnectionStore, ListedConnection

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "browl_"
"""What every token starts with, so one found in a log or a repository can be recognized as browl's."""

MAX_TOKENS = 100
"""The most tokens an account may hold at once, and the most service tokens there may be, so the table stays small."""

LAST_USED_STEP = timedelta(minutes=1)
"""How stale a token's last use may be before a request records a new one: one write a minute at most, per token."""

MAX_TOKEN_ID = 2**63 - 1
"""The largest token number the revoke form takes: SQLite's largest integer, past which a lookup would fail."""

bearer = HTTPBearer(
    auto_error=False,
    description="An API token, which its owner, or an admin for a user or a service, creates on the API tokens page.",
)
"""The API's `Authorization: Bearer …` header; absent or of another scheme, it's None, and a session may be used."""

ONLY_ADMINS = "Only an admin may do this."
"""Why the API refuses an account that isn't an admin's on an admin route."""

_COLUMNS = "id, owner, issuer, type, label, created_at, last_used_at"
"""The columns of `api_token` that `ApiToken` holds, in its order."""


class TokenChoice(StrEnum):
    """What an admin chooses a new token to be, in the create form; any other user's is read-only.

    Attributes:
        READ_ONLY: Their own, of that type.
        READ_WRITE: Their own, of that type.
        USER: A user's, which is always read-only.
        SERVICE: A service token, which is always read-only.
    """

    READ_ONLY = TokenType.READ_ONLY
    READ_WRITE = TokenType.READ_WRITE
    USER = "user"
    SERVICE = "service"


TYPE_LABELS = {TokenType.READ_ONLY: "Read-only", TokenType.READ_WRITE: "Read/write"}
"""What the page calls each type of token."""

CHOICE_LABELS = {
    TokenChoice.READ_ONLY: "Yours, read-only",
    TokenChoice.READ_WRITE: "Yours, read/write: also for the API's admin routes, e.g. to manage users with a script",
    TokenChoice.USER: "A user's, read-only: they see it on this page, and it stops working if they're removed",
    TokenChoice.SERVICE: "A service token, read-only: it belongs to the site, so it keeps working if you leave",
}
"""The create form's choices, for an admin."""


@validated_dataclass(frozen=True)
class ApiToken:
    """A row of the `api_token` table, without its digest.

    Attributes:
        id: Its number, by which it's revoked, and which no other token ever has.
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

    def __str__(self) -> str:
        """Name the token, for a log line, by its number and label, and whose it is.

        The label is quoted as Python writes it, any quotes in it escaped, so it can't pass for the rest of the line.
        """
        whose = "for a service" if self.owner is None else f"of {self.owner}"
        if self.owner != self.issuer:
            whose += f", issued by {self.issuer}"
        return f"API token {self.id} ({self.label!r}) {whose}"


def controls(actor: str, actor_role: Role | None, owner: str | None, owner_role: Role | None) -> bool:
    """Return whether an account may create and revoke the tokens of an owner: its own, a user's, or a service's.

    The one place that decides it, for the pages and the API, from the roles both have at the time. An admin controls
    everyone's tokens but the other admins'; anyone else with a role, only their own.

    Args:
        actor: The email address of the account asking, in any form.
        actor_role: Its role.
        owner: The owner's email address, likewise; None for service tokens.
        owner_role: The owner's role; None for service tokens too.

    Examples:
        >>> user, admin = Role.USER, Role.ADMIN
        >>> controls("a@x.org", user, "a@x.org", user), controls("a@x.org", user, "b@x.org", user)
        (True, False)
        >>> controls("a@x.org", admin, "b@x.org", user), controls("a@x.org", admin, "b@x.org", admin)
        (True, False)
    """
    if owner is not None and canonical_email(owner) == canonical_email(actor):
        return actor_role is not None
    return actor_role is Role.ADMIN and owner_role is not Role.ADMIN


@dataclass(frozen=True)
class ListedToken:
    """A token as the API tokens page lists it for a viewer.

    Attributes:
        token: Its row.
        revocable: Whether the viewer may revoke it (`controls`).
    """

    token: ApiToken
    revocable: bool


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


class OwnedStore(StateStore):
    """A table of the persistent database whose rows give access as the account that owns them.

    Args:
        accounts: Who has which role, in the same database.
    """

    def __init__(self, accounts: AccountStore) -> None:
        """Use the accounts' database; nothing is opened until a call."""
        super().__init__(accounts.path)
        self.accounts = accounts

    def _check_control(self, connection: sqlite3.Connection, actor: str, owner: str | None) -> Role | None:
        """Return an owner's role, once `controls` allows an account to manage their tokens.

        Every write calls it in its own transaction, so the roles it goes by are still so when the write is done.

        Args:
            connection: The transaction's connection.
            actor: The email address of the account asking, in any form.
            owner: The owner's, likewise; None for service tokens.

        Raises:
            OwnerIsAdminError: The account is an admin's, but the owner is another admin.
            NotAllowedError: The account isn't an admin's, and the owner is someone else, or it has no role.
        """
        actor_role = self.accounts.role_in(connection, actor)
        owner_role = None if owner is None else self.accounts.role_in(connection, owner)
        if controls(actor, actor_role, owner, owner_role):
            return owner_role
        if owner is not None and actor_role is Role.ADMIN:
            raise OwnerIsAdminError(owner)
        raise NotAllowedError(actor_role)


class TokenStore(OwnedStore):
    """The persistent database's `api_token` table."""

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
        # In one transaction, so a token can't outlive its owner's removal, or be read/write past their demotion.
        with self._transaction() as connection:
            role = self._check_control(connection, owner, owner)
            if token_type is TokenType.READ_WRITE and role is not Role.ADMIN:
                raise NotAllowedError(role)
            return self._insert(connection, owner, owner, token_type, label, at)

    def create_for(self, owner: str, issuer: str, label: str, at: datetime) -> tuple[str, ApiToken]:
        """Create a plain user's token, always read-only, for an admin, returning it, which isn't stored, and its row.

        Args:
            owner: The user's email address, in any form.
            issuer: The email address of the admin creating it, in any form.
            label: Its label (`browl.token_labels.parse_label`).
            at: When it's created.

        Raises:
            NotAllowedError: The issuer isn't an admin.
            OwnerIsAdminError: The address is an admin's, the issuer's own included.
            NotAUserError: The address has no role.
            TooManyTokensError: The user holds `MAX_TOKENS` already.
            DuplicateLabelError: The user has a token with that label.
            sqlite3.Error: The database couldn't be written.
        """
        with self._transaction() as connection:
            self._check_control(connection, issuer, None)  # as for service tokens: only an admin
            role = self.accounts.role_in(connection, owner)
            if role is Role.ADMIN:
                raise OwnerIsAdminError(owner)
            if role is None:
                raise NotAUserError(owner)
            return self._insert(connection, owner, issuer, TokenType.READ_ONLY, label, at)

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
        with self._transaction() as connection:
            self._check_control(connection, issuer, None)
            return self._insert(connection, None, issuer, TokenType.READ_ONLY, label, at)

    @staticmethod
    def _insert(
        connection: sqlite3.Connection, owner: str | None, issuer: str, token_type: TokenType, label: str, at: datetime
    ) -> tuple[str, ApiToken]:
        """Insert a new token, which the caller has checked may be created, in the caller's transaction."""
        token = new_token()
        owner_key, issuer_key = None if owner is None else canonical_email(owner), canonical_email(issuer)
        labels = {each for (each,) in connection.execute("SELECT label FROM api_token WHERE owner IS ?", (owner_key,))}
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

    def visible_to(self, viewer: str) -> tuple[Role | None, list[ListedToken]]:
        """Return an account's role, and the tokens it may see, newest first: an admin's all, anyone else's their own.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            role = self.accounts.role_in(connection, viewer)
            rows = self._tokens(connection, "? OR owner = ?", role is Role.ADMIN, canonical_email(viewer))
            owner_roles = {
                owner: self.accounts.role_in(connection, owner)
                for owner in {row.owner for row in rows}
                if owner is not None
            }
        return role, [
            ListedToken(row, controls(viewer, role, row.owner, owner_roles.get(row.owner or ""))) for row in rows
        ]

    def users_tokens(self, user: str) -> list[ApiToken]:
        """Return a plain user's tokens, newest first: for the API, which doesn't list an admin's.

        Raises:
            NotAUserError: The address isn't a plain user's: it has no role, or it's an admin's.
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            if self.accounts.role_in(connection, user) is not Role.USER:
                raise NotAUserError(user)
            return self._tokens(connection, "owner = ?", canonical_email(user))

    @staticmethod
    def _tokens(connection: sqlite3.Connection, condition: str, *values: object) -> list[ApiToken]:
        rows = connection.execute(
            f"SELECT {_COLUMNS} FROM api_token WHERE {condition} ORDER BY created_at DESC, id DESC", values
        ).fetchall()
        return [ApiToken(*row) for row in rows]

    @classmethod
    def _token(cls, connection: sqlite3.Connection, condition: str, value: object) -> ApiToken | None:
        """Return the token that a condition on a unique column finds, if any."""
        return next(iter(cls._tokens(connection, condition, value)), None)

    def issued_counts(self) -> Counter[str]:
        """Return how many tokens each account issued to others, services' and users', by canonical email address.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            return Counter(token.issuer for token in self._tokens(connection, "owner IS NOT issuer"))

    def revoke(self, by: str, token_id: int) -> ApiToken | None:
        """Delete a token that an account controls (`controls`), returning its row.

        None if there's none with that number, or the account isn't an admin's and the token isn't its own: which of
        them isn't said, so no one learns of others' tokens.

        Args:
            by: The email address of the account revoking it, in any form.
            token_id: The token's number.

        Raises:
            OwnerIsAdminError: The account is an admin's, and the token another admin's, which the account may see.
            sqlite3.Error: The database couldn't be written.
        """
        with self._transaction() as connection:
            row = self._token(connection, "id = ?", token_id)
            if row is None:
                return None
            try:
                self._check_control(connection, by, row.owner)
            except NotAllowedError:
                return None
            self._delete(connection, row)
        return row

    def revoke_users_token(self, by: str, token_id: int) -> ApiToken | None:
        """Delete a plain user's token, for an admin, returning its row: for the API, which can't revoke any other.

        None if there's none with that number, or it's an admin's, `by`'s own included, or a service token.

        Raises:
            NotAllowedError: `by` isn't an admin.
            sqlite3.Error: The database couldn't be written.
        """
        with self._transaction() as connection:
            self._check_control(connection, by, None)  # as for service tokens: only an admin
            row = self._token(connection, "id = ?", token_id)
            if row is None or row.owner is None or self.accounts.role_in(connection, row.owner) is not Role.USER:
                return None
            self._delete(connection, row)
        return row

    @staticmethod
    def _delete(connection: sqlite3.Connection, token: ApiToken) -> None:
        connection.execute("DELETE FROM api_token WHERE id = ?", (token.id,))

    def find(self, token: str) -> tuple[ApiToken, Role] | None:
        """Return the row of a token, by its digest, and the role a request with it acts in (`token_role`).

        None if it isn't valid: it isn't stored, e.g. revoked, or its owner has no role.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            row = self._token(connection, "digest = ?", digest(token))
            if row is None:
                return None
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


def tokens_needed(settings: Settings) -> bool:
    """Return whether the MCP endpoint's tools need a token, other than those open to all.

    The one place that decides it, for the endpoint, its sign-in (`browl.oauth.offers_sign_in`) and what the pages say.
    """
    return not settings.auth_disabled


def refused(request: Request, detail: str) -> HTTPException:
    """Return the API's 401 for a request without valid credentials, saying what it needs, and where to get access."""
    headers = {"WWW-Authenticate": "Bearer"}
    return HTTPException(status.HTTP_401_UNAUTHORIZED, _with_api_access(request, detail), headers=headers)


def forbidden(request: Request, detail: str, role: Role | None) -> HTTPException:
    """Return the API's 403 for a request whose role doesn't allow it.

    Args:
        request: The request.
        detail: Why.
        role: The role it acts in; for None, an account with no role, the detail also says where to get access.
    """
    return HTTPException(status.HTTP_403_FORBIDDEN, detail if role is not None else _with_api_access(request, detail))


def _with_api_access(request: Request, detail: str) -> str:
    """Return a refusal's detail with the API access page's URL, last, so nothing after it reads as part of it."""
    return f"{detail} How to get access: {api_access_url(request.app)}"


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
        raise refused(request, "The API token isn't valid: it's unknown, revoked, or its owner's access has ended.")
    token, role = found
    try:
        await asyncio.to_thread(tokens.used, token, datetime.now(UTC))
    except sqlite3.Error as error:  # e.g. the database locked: access is granted, so the request goes on
        logger.warning("Couldn't record the use of %s in %s: %s", token, tokens.path, error)
    request.state.api_token = token
    return role


def requester(request: Request) -> str:
    """Return who sent a request, for a log line: the API token it gave (`ApiToken.__str__`), else who's signed in."""
    token: ApiToken | None = getattr(request.state, "api_token", None)
    if token is not None:
        return str(token)
    user: str | None = getattr(request.state, "user", None)
    return user or "no one signed in (AUTH_DISABLED)"


def acting_account(request: Request) -> str | None:
    """Return the email address of the account an API request acts for: its token's owner's, else who's signed in.

    None if there's none: with `AUTH_DISABLED` and no session. Never a service token's on an admin route, as those are
    read-only.
    """
    token: ApiToken | None = getattr(request.state, "api_token", None)
    user: str | None = request.state.user if token is None else token.owner
    return user


async def token_access(request: Request, credentials: HTTPAuthorizationCredentials | None) -> Role | None:
    """Return the role a request may read the API in, by its API token alone; None if it gave none.

    The one check of a token for reading, for the JSON API and the MCP endpoint. With `AUTH_DISABLED`, everyone is an
    admin, and no token is looked at.

    Raises:
        HTTPException: As `checked_token` does, for a token that isn't valid.
    """
    settings: Settings = request.app.state.settings
    if settings.auth_disabled:
        return Role.ADMIN
    return None if credentials is None else await checked_token(request, credentials.credentials)


async def require_api_access(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]
) -> None:
    """Let through only a request with a valid API token, or from an account with a role signed in (§2.13).

    With `AUTH_DISABLED`, everyone has access, as everyone is an admin. A token given is used even with a session.

    Raises:
        HTTPException: 401, with neither, or with a token that isn't valid; 403, an account with no role signed in; 500,
            the database couldn't be read.
    """
    if await token_access(request, credentials) is None and request.state.role is None:
        if request.state.user is not None:
            raise forbidden(request, "The account signed in has no access to the API.", None)
        raise refused(
            request,
            "An API token (Authorization: Bearer …), or signing in with an account that has access, is required.",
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
            raise forbidden(request, ONLY_ADMINS, request.state.role)
        raise refused(request, "A read/write API token (Authorization: Bearer …), or an admin's session, is required.")
    if settings.auth_disabled:
        return
    role = await checked_token(request, credentials.credentials)
    if role is not Role.ADMIN:
        raise forbidden(request, "This needs an admin's read/write API token.", role)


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
    **FORM_LIMITS,
)
"""The API tokens page's routes, the only pages that users who aren't admins may use too.

So what only an admin may do here is checked in the store, with the write.
"""


@dataclass(frozen=True)
class _Form:
    """What the create form holds, kept when it's shown again with an error."""

    label: str = ""
    choice: TokenChoice | None = TokenChoice.READ_ONLY
    owner: str = ""


async def _tokens_page(
    request: Request,
    error: str | None = None,
    created: tuple[str, ApiToken] | None = None,
    entered: _Form = _Form(),
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    """Return the API tokens page: the user's own tokens and assistants, or for an admin, everyone's, newest first.

    The page is for the role the user has as the tokens are read, which may have changed since the request arrived.
    With `AUTH_DISABLED`, it says that the API needs no token, and lists none.

    Raises:
        RoleNeededError: The user has no role any more.
    """
    settings: Settings = request.app.state.settings
    store: TokenStore = request.app.state.api_tokens
    user: str | None = None if settings.auth_disabled else request.state.user
    rows: list[ListedToken] = []
    connections: list[ListedConnection] = []
    addresses: dict[str, str] = {}
    users: list[str] = []
    if user is not None:
        try:
            request.state.role, rows = await asyncio.to_thread(store.visible_to, user)
            connections = await asyncio.to_thread(request.app.state.connections.visible_to, user, datetime.now(UTC))
            listed = await asyncio.to_thread(store.accounts.listed)
            addresses = store.accounts.addresses(listed)
            if request.state.role is Role.ADMIN:
                users = [account.email for account in listed if account.role is Role.USER]
        except sqlite3.Error:
            logger.exception("Couldn't read the API tokens from %s", store.path)
            error = " ".join(filter(None, [error, "The tokens couldn't be read."]))
            status_code = max(status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        if request.state.role is None:
            raise RoleNeededError
    return templates.TemplateResponse(
        request,
        "admin/tokens.html",
        {
            "tokens": rows,
            "connections": connections,
            "host_of": host_of,
            "viewer": None if user is None else canonical_email(user),
            "addresses": addresses,
            "users": users,
            "is_admin": request.state.role is Role.ADMIN,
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
    """List the user's API tokens, or for an admin, everyone's, with a form to create one (§2.11)."""
    return await _tokens_page(request)


@router.post("/tokens", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def create_token(
    request: Request,
    label: Annotated[str, Form()] = "",
    choice: Annotated[TokenChoice | None, Form()] = None,
    owner: Annotated[str, Form()] = "",
) -> Response:
    """Create an API token for the user signed in, another user or a service, and show it, once, above the list.

    The page isn't a redirect, as the token is shown only in this response. An admin must choose what it is to be; only
    they may choose anything but read-only (`TokenStore`), so anyone else's form has no choice. An `owner` counts only
    with the choice of a user's: with another, the page hides it. With `AUTH_DISABLED`, none is made: the API needs
    none, and a token needs an issuer.
    """
    settings: Settings = request.app.state.settings
    user: str | None = request.state.user

    async def refuse(message: str, status_code: int) -> Response:
        return await _tokens_page(request, message, entered=_Form(label, choice, owner), status_code=status_code)

    if settings.auth_disabled or user is None:
        message = "Sign-in is off (AUTH_DISABLED), so no token can be created; the API needs none."
        return await refuse(message, status.HTTP_409_CONFLICT)
    if choice is None:
        if request.state.role is Role.ADMIN:
            return await refuse("Choose whose token it is, and which type.", status.HTTP_422_UNPROCESSABLE_CONTENT)
        choice = TokenChoice.READ_ONLY
    try:
        text = parse_label(label)
    except ValueError:
        message = f"Enter a label of up to {MAX_LABEL_CHARS} characters, without control characters."
        return await refuse(message, status.HTTP_422_UNPROCESSABLE_CONTENT)
    address = owner.strip()
    if choice is TokenChoice.USER:
        try:
            address = parse_email(address)
        except ValueError:
            message = f"“{address}” isn't an email address." if address else "Choose the user it's for."
            return await refuse(message, status.HTTP_422_UNPROCESSABLE_CONTENT)
    store: TokenStore = request.app.state.api_tokens
    now = datetime.now(UTC)
    try:
        match choice:
            case TokenChoice.SERVICE:
                token, row = await asyncio.to_thread(store.issue, user, text, now)
            case TokenChoice.USER:
                token, row = await asyncio.to_thread(store.create_for, address, user, text, now)
            case TokenChoice.READ_ONLY | TokenChoice.READ_WRITE:
                token, row = await asyncio.to_thread(store.create, user, text, TokenType(choice.value), now)
    except NotAllowedError:
        message = "Your account may not create that kind of token: only an admin's may."
        return await refuse(message, status.HTTP_403_FORBIDDEN)
    except OwnerIsAdminError:
        message = f"{address} is an admin, and only they can create their tokens."
        return await refuse(message, status.HTTP_403_FORBIDDEN)
    except NotAUserError:
        message = f"{address} isn't a user. Add them on the Users page first."
        return await refuse(message, status.HTTP_404_NOT_FOUND)
    except DuplicateLabelError:
        whose = {TokenChoice.SERVICE: "There's a service token", TokenChoice.USER: f"{address} has a token"}
        message = (
            f"{whose.get(choice, 'You have a token')} labeled “{text}” already: choose another label, or revoke that"
            " one first."
        )
        return await refuse(message, status.HTTP_409_CONFLICT)
    except TooManyTokensError:
        held = {
            TokenChoice.SERVICE: f"There are {MAX_TOKENS} service tokens",
            TokenChoice.USER: f"{address} holds {MAX_TOKENS} tokens",
        }
        message = f"{held.get(choice, f'You hold {MAX_TOKENS} tokens')}, the most allowed: revoke one first."
        return await refuse(message, status.HTTP_409_CONFLICT)
    except sqlite3.Error:
        logger.exception("Couldn't add an API token to %s", store.path)
        message = "Couldn't create the token: the database couldn't be written."
        return await refuse(message, status.HTTP_500_INTERNAL_SERVER_ERROR)
    logger.info("%s created by %s: %s", row, user, row.type)
    return await _tokens_page(request, created=(token, row))


@router.post("/tokens/revoke", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def revoke_token(request: Request, token_id: Annotated[int, Form(alias="id", ge=1, le=MAX_TOKEN_ID)]) -> Response:
    """Revoke a token the user controls (`controls`), then show the list.

    Another admin's gets an admin 403, as they can see it. Any other number gets one 404, whoever asks and whatever it
    is, one already revoked included (`TokenStore.revoke`). So does every number with `AUTH_DISABLED`, when no one has
    tokens.
    """
    settings: Settings = request.app.state.settings
    user: str | None = request.state.user
    store: TokenStore = request.app.state.api_tokens
    revoked: ApiToken | None = None
    if not settings.auth_disabled and user is not None:
        try:
            revoked = await asyncio.to_thread(store.revoke, user, token_id)
        except OwnerIsAdminError as error:
            message = f"That token is {error.email}'s, who is an admin, so only they can revoke it."
            return await _tokens_page(request, message, status_code=status.HTTP_403_FORBIDDEN)
        except sqlite3.Error:
            logger.exception("Couldn't revoke an API token in %s", store.path)
            message = "Couldn't revoke the token: the database couldn't be written."
            return await _tokens_page(request, message, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
    if revoked is None:
        message = "You have no such token. It may have been revoked already."
        return await _tokens_page(request, message, status_code=status.HTTP_404_NOT_FOUND)
    logger.info("%s revoked by %s", revoked, user)
    return RedirectResponse(route_href(request, "tokens_page"), status.HTTP_303_SEE_OTHER)


@router.post("/tokens/disconnect", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def disconnect(
    request: Request, connection_id: Annotated[int, Form(alias="id", ge=1, le=MAX_TOKEN_ID)]
) -> Response:
    """End the connection of an AI assistant that the user controls (`controls`), then show the list.

    Refusals are as for `revoke_token`.
    """
    user: str | None = request.state.user
    store: ConnectionStore = request.app.state.connections
    ended: Connection | None = None
    if not request.app.state.settings.auth_disabled and user is not None:
        try:
            ended = await asyncio.to_thread(store.disconnect, user, connection_id)
        except OwnerIsAdminError as error:
            message = f"That assistant is {error.email}'s, who is an admin, so only they can disconnect it."
            return await _tokens_page(request, message, status_code=status.HTTP_403_FORBIDDEN)
        except sqlite3.Error:
            logger.exception("Couldn't disconnect an AI assistant in %s", store.path)
            message = "Couldn't disconnect the assistant: the database couldn't be written."
            return await _tokens_page(request, message, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
    if ended is None:
        message = "You have no such assistant connected. It may have been disconnected already."
        return await _tokens_page(request, message, status_code=status.HTTP_404_NOT_FOUND)
    logger.info("Disconnected by %s: %s", user, ended)
    return RedirectResponse(route_href(request, "tokens_page"), status.HTTP_303_SEE_OTHER)

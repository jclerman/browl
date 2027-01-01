"""The AI assistants that users connected by signing in, and the tokens browl gave them (U-63; DESIGN.md §2.11).

A connection lets one assistant use the MCP endpoint, read-only, as the account that approved it. `browl.oauth` makes
one in two steps, which OAuth prescribes: when the user approves, the assistant gets an authorization code
(`ConnectionStore.add_code`), which it then exchanges for tokens (`ConnectionStore.connect`):

- An access token, which it sends with each request. It lasts `ACCESS_TOKEN_LIFETIME`.
- A refresh token, which gets it a new pair of tokens when the access token expires (`ConnectionStore.refresh`).

Each is a random value that means nothing by itself: what it gives access to is in the `oauth_connection` table, which
holds only its SHA-256 digest. So deleting a connection's row stops its tokens at once.

Accounts are identified only by their key (`browl.accounts.AccountStore.key`), which needn't be an email address.
"""

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Self

from pydantic.dataclasses import dataclass as validated_dataclass

from browl.accounts import NotAllowedError
from browl.enums import Role
from browl.owned_access import LAST_USED_STEP, TOKEN_PREFIX, OwnedStore, controls, digest

CODE_PREFIX = f"{TOKEN_PREFIX}mcp_code_"
"""What an authorization code starts with. These prefixes tell a leaked value's kind, and that it isn't an API token."""

ACCESS_PREFIX = f"{TOKEN_PREFIX}mcp_access_"
"""What an access token starts with, by which the MCP endpoint tells it from an API token."""

REFRESH_PREFIX = f"{TOKEN_PREFIX}mcp_refresh_"
"""What a refresh token starts with."""

RANDOM_BYTES = 32
"""The random bytes in a code or token: 256 bits, so guessing one is hopeless (RFC 6749 §10.10 asks for 128)."""

CODE_LIFETIME = timedelta(minutes=1)
"""How long an assistant has to exchange a code, which it does as soon as the browser brings it back."""

ACCESS_TOKEN_LIFETIME = timedelta(hours=1)
"""How long an access token works."""

CONNECTION_IDLE_LIFETIME = timedelta(days=30)
"""How long a connection lasts without use."""

MAX_CONNECTIONS = 100
"""The most connections an account has: a new one past that ends the one unused for longest."""


def _random() -> str:
    return secrets.token_urlsafe(RANDOM_BYTES)


def _family(refresh_token: str) -> str:
    """Return the part of a refresh token that all those of its connection share."""
    return refresh_token.partition(".")[0]


@dataclass(frozen=True)
class Tokens:
    """A new access token and refresh token, to give to an assistant.

    A refresh token is `REFRESH_PREFIX`, a random part that stays the same for the whole connection, its family, a
    dot, and a random part of its own. By the family, a token that was replaced long ago is still recognized.
    """

    access: str
    refresh: str

    @classmethod
    def new(cls, replacing: str | None = None) -> Self:
        """Return new tokens: for a new connection, or in place of those of the refresh token given."""
        family = f"{REFRESH_PREFIX}{_random()}" if replacing is None else _family(replacing)
        return cls(f"{ACCESS_PREFIX}{_random()}", f"{family}.{_random()}")


@validated_dataclass(frozen=True)
class Grant:
    """What a user approved, kept with the authorization code until the assistant exchanges it.

    Attributes:
        owner: The key of the account that approved it.
        client_id: The URL that identifies the assistant (`browl.oauth_clients`).
        redirect_uri: Where the code was sent.
        code_challenge: The PKCE challenge: a hash of a secret that only the assistant knows, and must show to exchange
            the code.
        resource: The URL of the MCP endpoint that the tokens will be for.
    """

    owner: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    resource: str


@validated_dataclass(frozen=True)
class Connection:
    """A row of the `oauth_connection` table, without its digests.

    Attributes:
        id: Its number, by which it's disconnected, and which no other connection ever has.
        owner: The key of the account it acts for.
        client_id: The URL that identifies the assistant.
        created_at: When the assistant was connected.
        last_used_at: When it last made a request or refreshed its tokens, to within `LAST_USED_STEP`.
        retryable: Whether none of its requests has used the current access token yet, so that the refresh token before
            may be used again (`ConnectionStore.refresh`).
    """

    id: int
    owner: str
    client_id: str
    created_at: datetime
    last_used_at: datetime
    retryable: bool

    def __str__(self) -> str:
        """Name the connection, for a log line."""
        return f"connection {self.id} ({self.client_id!r}) of {self.owner!r}"


_COLUMNS = "id, owner, client_id, created_at, last_used_at, retry_digest IS NOT NULL"
"""The columns of `oauth_connection` that `Connection` holds, in its order."""


@dataclass(frozen=True)
class ListedConnection:
    """A connection as the API tokens page lists it.

    Attributes:
        connection: Its row.
        removable: Whether the viewer may disconnect it (`browl.owned_access.controls`).
    """

    connection: Connection
    removable: bool


class InvalidTokenError(Exception):
    """A code or refresh token can't be exchanged: it's unknown, expired or used, or its account's access has ended."""


class ConnectionStore(OwnedStore):
    """The persistent database's `oauth_code` and `oauth_connection` tables.

    A code or token that isn't valid is an `InvalidTokenError`, or None from a lookup. Every method raises
    `sqlite3.Error` if the database can't be read or written.
    """

    def add_code(self, grant: Grant, at: datetime) -> str:
        """Store what a user approved, and return the new authorization code for it, which isn't stored.

        Raises:
            NotAllowedError: The account has no role.
        """
        code = f"{CODE_PREFIX}{_random()}"
        with self._transaction() as connection:
            role = self.accounts.role_in(connection, grant.owner)
            if role is None:
                raise NotAllowedError(role)
            self._delete_expired(connection, at)
            connection.execute(
                "INSERT INTO oauth_code (digest, owner, client_id, redirect_uri, code_challenge, resource, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    digest(code),
                    self.accounts.key(grant.owner),
                    grant.client_id,
                    grant.redirect_uri,
                    grant.code_challenge,
                    grant.resource,
                    (at + CODE_LIFETIME).isoformat(),
                ),
            )
        return code

    @staticmethod
    def _delete_expired(connection: sqlite3.Connection, at: datetime) -> None:
        """Delete the codes and connections that have expired, which no lookup finds any more."""
        connection.execute("DELETE FROM oauth_code WHERE expires_at <= ?", (at.isoformat(),))
        connection.execute(
            "DELETE FROM oauth_connection WHERE last_used_at <= ?", ((at - CONNECTION_IDLE_LIFETIME).isoformat(),)
        )

    def grant(self, code: str, at: datetime) -> Grant | None:
        """Return what a code was given for, if it can still be exchanged."""
        with self._connect("ro") as connection:
            return self._grant(connection, code, at)

    def _grant(self, connection: sqlite3.Connection, code: str, at: datetime) -> Grant | None:
        row = connection.execute(
            "SELECT owner, client_id, redirect_uri, code_challenge, resource FROM oauth_code"
            " WHERE digest = ? AND expires_at > ?",
            (digest(code), at.isoformat()),
        ).fetchone()
        if row is None:
            return None
        grant = Grant(*row)
        return None if self.accounts.role_in(connection, grant.owner) is None else grant

    def connect(self, code: str, tokens: Tokens, at: datetime) -> Connection:
        """Exchange a code for tokens, making a connection. The code is used up in the same transaction.

        The caller has checked that the code is the assistant's (`grant`), and its PKCE secret.

        Raises:
            InvalidTokenError: The code can't be exchanged, e.g. as another request just did.
        """
        with self._transaction() as connection:
            grant = self._grant(connection, code, at)
            if grant is None:
                raise InvalidTokenError
            connection.execute("DELETE FROM oauth_code WHERE digest = ?", (digest(code),))
            self._delete_expired(connection, at)
            cursor = connection.execute(
                "INSERT INTO oauth_connection (owner, client_id, resource, created_at, last_used_at, code_digest,"
                " access_digest, access_expires_at, family_digest, refresh_digest)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    grant.owner,
                    grant.client_id,
                    grant.resource,
                    at.isoformat(),
                    at.isoformat(),
                    digest(code),
                    digest(tokens.access),
                    (at + ACCESS_TOKEN_LIFETIME).isoformat(),
                    digest(_family(tokens.refresh)),
                    digest(tokens.refresh),
                ),
            )
            assert cursor.lastrowid is not None  # an INSERT's
            connection.execute(
                "DELETE FROM oauth_connection WHERE id IN (SELECT id FROM oauth_connection WHERE owner = ?"
                " ORDER BY last_used_at DESC, id DESC LIMIT -1 OFFSET ?)",
                (grant.owner, MAX_CONNECTIONS),
            )
        return Connection(cursor.lastrowid, grant.owner, grant.client_id, at, at, False)

    def refreshable(self, refresh_token: str, at: datetime) -> Connection | None:
        """Return the connection that a refresh token can get new tokens for, if any (`refresh`)."""
        with self._connect("ro") as connection:
            return self._refreshable(connection, refresh_token, at)

    def _refreshable(self, connection: sqlite3.Connection, refresh_token: str, at: datetime) -> Connection | None:
        given = digest(refresh_token)
        return self._active(
            connection,
            "family_digest = ? AND ? IN (refresh_digest, retry_digest)",
            at,
            self._family_digest(refresh_token),
            given,
        )

    @staticmethod
    def _family_digest(refresh_token: str) -> str:
        return digest(_family(refresh_token))

    def refresh(self, refresh_token: str, tokens: Tokens, at: datetime) -> Connection:
        """Replace a connection's tokens with new ones, in exchange for its refresh token.

        The refresh token before the current one is taken too, as long as no request has used the current access token.
        An assistant that never got browl's answer, e.g. as its network failed, can so try again. Each time, the tokens
        that it replaces stop working, so there's never more than one working pair.

        Raises:
            InvalidTokenError: The refresh token is neither.
        """
        with self._transaction() as connection:
            row = self._refreshable(connection, refresh_token, at)
            if row is None:
                raise InvalidTokenError
            connection.execute(
                "UPDATE oauth_connection SET access_digest = ?, access_expires_at = ?, refresh_digest = ?,"
                " retry_digest = ?, last_used_at = ? WHERE id = ?",
                (
                    digest(tokens.access),
                    (at + ACCESS_TOKEN_LIFETIME).isoformat(),
                    digest(tokens.refresh),
                    digest(refresh_token),
                    at.isoformat(),
                    row.id,
                ),
            )
        return row

    def end_reused(self, token: str) -> Connection | None:
        """End the connection that a code or refresh token was already used for, returning its row, if there's one.

        Two parties then have it, one of whom may have stolen it, and browl can't tell which (RFC 9700 §4.14.2). A
        refresh token that can still be used (`refresh`) hasn't been reused, so it ends nothing.
        """
        with self._connect("ro") as connection:  # so that junk, which anyone can send, doesn't lock the database
            if self._reused(connection, token) is None:
                return None
        with self._transaction() as connection:
            row = self._reused(connection, token)
            if row is not None:
                self._delete(connection, row)
        return row

    def _reused(self, connection: sqlite3.Connection, token: str) -> Connection | None:
        return self._row(
            connection,
            "code_digest = ? OR (family_digest = ? AND ? NOT IN (refresh_digest, coalesce(retry_digest, '')))",
            digest(token),
            self._family_digest(token),
            digest(token),
        )

    def find(self, access_token: str, resource: str, at: datetime) -> Connection | None:
        """Return the connection of an access token, if it's valid at the MCP endpoint with this URL.

        None if it's unknown, expired or for another URL, or if the account has no role now.
        """
        with self._connect("ro") as connection:
            return self._active(
                connection,
                "access_digest = ? AND resource = ? AND access_expires_at > ?",
                at,
                digest(access_token),
                resource,
                at.isoformat(),
            )

    def used(self, row: Connection, access_token: str, at: datetime) -> None:
        """Record that a request used a connection's access token, unless that's recorded already.

        From the first one on, the refresh token before can't be used again (`refresh`). Nothing is recorded if the
        token has been replaced since it was looked up (`find`), as its use says nothing of the new one's.
        """
        if not row.retryable and at - row.last_used_at < LAST_USED_STEP:
            return
        with self._connect("rw") as connection:
            connection.execute(
                "UPDATE oauth_connection SET last_used_at = ?, retry_digest = NULL WHERE id = ? AND access_digest = ?",
                (at.isoformat(), row.id, digest(access_token)),
            )

    def _active(
        self, connection: sqlite3.Connection, condition: str, at: datetime, *values: object
    ) -> Connection | None:
        """Return the connection that a condition finds, if it was used lately and its account has a role."""
        row = self._row(connection, condition, *values)
        if row is None or at - row.last_used_at >= CONNECTION_IDLE_LIFETIME:
            return None
        return None if self.accounts.role_in(connection, row.owner) is None else row

    @staticmethod
    def _rows(connection: sqlite3.Connection, condition: str, *values: object) -> list[Connection]:
        rows = connection.execute(
            f"SELECT {_COLUMNS} FROM oauth_connection WHERE {condition} ORDER BY created_at DESC, id DESC", values
        ).fetchall()
        return [Connection(*row) for row in rows]

    @classmethod
    def _row(cls, connection: sqlite3.Connection, condition: str, *values: object) -> Connection | None:
        return next(iter(cls._rows(connection, condition, *values)), None)

    @staticmethod
    def _delete(connection: sqlite3.Connection, row: Connection) -> None:
        connection.execute("DELETE FROM oauth_connection WHERE id = ?", (row.id,))

    def visible_to(self, viewer: str, at: datetime) -> list[ListedConnection]:
        """Return the connections an account may see, newest first: an admin's all, anyone else's their own."""
        with self._connect("ro") as connection:
            role = self.accounts.role_in(connection, viewer)
            rows = self._rows(
                connection,
                "last_used_at > ? AND (? OR owner = ?)",
                (at - CONNECTION_IDLE_LIFETIME).isoformat(),
                role is Role.ADMIN,
                self.accounts.key(viewer),
            )
            roles = {owner: self.accounts.role_in(connection, owner) for owner in {row.owner for row in rows}}
        return [ListedConnection(row, controls(viewer, role, row.owner, roles[row.owner])) for row in rows]

    def disconnect(self, by: str, connection_id: int) -> Connection | None:
        """End a connection that an account controls (`browl.owned_access.controls`), returning its row.

        None if there's none with that number, or the account isn't an admin's and the connection isn't its own: which
        of them isn't said, so no one learns of others' connections.

        Raises:
            OwnerIsAdminError: The account is an admin's, and the connection another admin's, which the account may see.
        """
        with self._transaction() as connection:
            row = self._row(connection, "id = ?", connection_id)
            if row is None:
                return None
            try:
                self._check_control(connection, by, row.owner)
            except NotAllowedError:
                return None
            self._delete(connection, row)
        return row

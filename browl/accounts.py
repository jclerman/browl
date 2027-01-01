"""Who may do what: the users and their roles, and when each account last signed out (DESIGN.md §2.11).

The seed admins come from the settings; the others are in the persistent database's `account` table, each with one role
(`browl.enums.Role`). `browl.jobs.JobStore` creates and migrates the database at startup; this reads and writes its
`account` and `sign_out` tables. What an account owns, its API tokens (`browl.api_tokens`) and its connected AI
assistants (`browl.connections`), goes with its role (`AccountStore._settle`).

Email addresses are shown as given, lowercased, but compared in their canonical form
(`browl.emails.canonical_email`), so an address typed in any case, or a Gmail address with or without dots, matches the
account Google signs in. The store's methods take addresses in either form.
"""

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic.dataclasses import dataclass as pydantic_dataclass

from browl.emails import canonical_email
from browl.enums import Role, TokenType

_OWNED_TABLES = ("api_token", "oauth_code", "oauth_connection")
"""The tables of what gives access as an account, each row with its `owner`'s key (`AccountStore.key`)."""


class _AddressError(Exception):
    """What was asked can't be done to an address, or to its account or tokens.

    Attributes:
        email: The address, as it's listed, or if it may not be, as it was given.
    """

    def __init__(self, email: str) -> None:
        """Keep the address."""
        super().__init__(email)
        self.email = email


class SeedAdminError(_AddressError):
    """An address can't be added, changed or removed, as it's a seed admin's."""


class AlreadyListedError(_AddressError):
    """An address can't be added, as it's in the `account` table already."""


class NotAUserError(_AddressError):
    """An address isn't a plain user's, one who isn't an admin, so what's only for those can't be done to it."""


class OwnerIsAdminError(NotAUserError):
    """An address is an admin's, who alone controls their account's tokens."""


class NotAllowedError(Exception):
    """An account's role doesn't allow what it asked for.

    Attributes:
        role: The role it has now; None if it has none.
    """

    def __init__(self, role: Role | None) -> None:
        """Keep the role."""
        super().__init__(f"not allowed with the role {role}")
        self.role = role


@dataclass(frozen=True)
class Account:
    """What's known about a signed-in account.

    Attributes:
        role: Its role; None if it has none.
        signed_out_at: When it last signed out; None if it never has.
    """

    role: Role | None
    signed_out_at: datetime | None


@pydantic_dataclass(frozen=True)
class ListedAccount:
    """A user added in the UI, admin or not: a row of the `account` table.

    Attributes:
        email: Their email address as it was added, lowercased.
        role: Their role.
        added_at: When they were added.
        added_by: The address of the admin who added them: as they signed in, or canonical, if with an API token. None
            if no one was signed in, with `AUTH_DISABLED`.
    """

    email: str
    role: Role
    added_at: datetime
    added_by: str | None


class StateStore:
    """A part of the persistent database, which `browl.jobs.JobStore` creates and migrates.

    Each call opens its own connection, so calls can run on any thread.

    Args:
        path: The database file. It must exist: a missing one is an error, not created.
    """

    def __init__(self, path: Path) -> None:
        """Use the database at a path; nothing is opened until a call."""
        self.path = path

    def _connect(self, mode: str) -> closing[sqlite3.Connection]:
        # Opened by URI with a mode, so a missing file is an error rather than a new, empty database.
        uri = f"{self.path.absolute().as_uri()}?mode={mode}"
        return closing(sqlite3.connect(uri, uri=True, isolation_level=None))

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Run the block in one transaction, which no other writer can come between, undone if it raises."""
        with self._connect("rw") as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise


class AccountStore(StateStore):
    """Who has which role: the seed admins, and the persistent database's `account` table; and its `sign_out` table.

    Args:
        path: The database file.
        seed_admins: The seed admins' addresses (`SEED_ADMINS`), who are admins whatever the table says.
        auth_disabled: Whether sign-in is off (`AUTH_DISABLED`), so anyone may change the table.
    """

    def __init__(self, path: Path, seed_admins: Iterable[str], auth_disabled: bool = False) -> None:
        """Use the database at a path, and the seed admins; nothing is opened until a call."""
        super().__init__(path)
        self._auth_disabled = auth_disabled
        self._seeds = {canonical_email(email): email for email in seed_admins}

    @staticmethod
    def key(account: str) -> str:
        """Return the key that the tables know an account by, given its identity, as it signed in, in any form."""
        return canonical_email(account)

    def role_in(self, connection: sqlite3.Connection, email: str) -> Role | None:
        """Return an account's role, None if it has none, as a connection's transaction sees it.

        The one place that decides it, so a write that depends on a role can check it in its own transaction.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        key = canonical_email(email)
        if key in self._seeds:
            return Role.ADMIN
        row = connection.execute("SELECT role FROM account WHERE email = ?", (key,)).fetchone()
        return None if row is None else Role(row[0])

    def account(self, email: str) -> Account:
        """Return an account's role, and when it last signed out.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            row = connection.execute(
                "SELECT signed_out_at FROM sign_out WHERE email = ?", (canonical_email(email),)
            ).fetchone()
            return Account(self.role_in(connection, email), None if row is None else datetime.fromisoformat(row[0]))

    def sign_out(self, email: str, at: datetime) -> None:
        """Record that an email address signed out, ending its sessions that started at or before then.

        Raises:
            sqlite3.Error: The database couldn't be written.
        """
        with self._connect("rw") as connection:
            connection.execute(
                "INSERT INTO sign_out (email, signed_out_at) VALUES (?, ?)"
                " ON CONFLICT (email) DO UPDATE SET signed_out_at = excluded.signed_out_at",
                (canonical_email(email), at.isoformat()),
            )

    def listed(self) -> list[ListedAccount]:
        """Return the accounts in the `account` table, by email address, leaving out seed admins'.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        with self._connect("ro") as connection:
            rows = connection.execute(
                "SELECT email, display_email, role, added_at, added_by FROM account ORDER BY display_email"
            ).fetchall()
        return [ListedAccount(*row) for key, *row in rows if key not in self._seeds]

    def users(self) -> list[ListedAccount]:
        """Return the plain users, those who aren't admins, by email address.

        Raises:
            sqlite3.Error: The database couldn't be read.
        """
        return [account for account in self.listed() if account.role is Role.USER]

    def addresses(self, listed: Iterable[ListedAccount]) -> dict[str, str]:
        """Return the address each account with a role is listed by, by its canonical address.

        Args:
            listed: Those in the `account` table (`listed`), which the seed admins are added to.
        """
        return {canonical_email(account.email): account.email for account in listed} | self._seeds

    @contextmanager
    def _change(self, email: str, by: str | None) -> Iterator[tuple[sqlite3.Connection, str]]:
        """Run the block, which changes an address's row, in a transaction, given its connection and the row's key.

        The transaction checks that whoever asks is still an admin: they may have stopped being one since their request
        arrived.

        Args:
            email: The address.
            by: The address of the admin asking; None if no one is signed in, allowed only with `AUTH_DISABLED`.

        Raises:
            NotAllowedError: They aren't an admin.
            SeedAdminError: The address is a seed admin's, whose role the table doesn't give.
        """
        key = canonical_email(email)
        with self._transaction() as connection:
            if not self._auth_disabled:
                role = None if by is None else self.role_in(connection, by)
                if role is not Role.ADMIN:
                    raise NotAllowedError(role)
            if key in self._seeds:
                raise SeedAdminError(self._seeds[key])
            yield connection, key

    def add(self, email: str, role: Role, by: str | None, at: datetime) -> None:
        """Add an email address to the `account` table.

        Any API tokens or connected AI assistants left from when it had a role, e.g. a dropped seed admin's that startup
        couldn't delete, are deleted, so adding it back revives none.

        Args:
            email: The address, lowercased; it's shown as given.
            role: Its role.
            by: The address of the admin adding it; None if no one is signed in, with `AUTH_DISABLED`.
            at: When it's added.

        Raises:
            NotAllowedError: `by` isn't an admin.
            SeedAdminError: It's a seed admin's.
            AlreadyListedError: It's in the table already, whatever its role (`set_role` changes that).
            sqlite3.Error: The database couldn't be written.
        """
        with self._change(email, by) as (connection, key):
            row = connection.execute("SELECT display_email FROM account WHERE email = ?", (key,)).fetchone()
            if row is not None:
                raise AlreadyListedError(row[0])
            self._settle(connection, key)
            connection.execute(
                "INSERT INTO account (email, display_email, role, added_at, added_by) VALUES (?, ?, ?, ?, ?)",
                (key, email, role, at.isoformat(), by),
            )

    def add_user(self, email: str, by: str | None, at: datetime) -> None:
        """Add an email address as a plain user: `add`, for the API, which can't give anyone another role."""
        self.add(email, Role.USER, by, at)

    def set_role(self, email: str, role: Role, by: str | None) -> bool:
        """Change the role of an address in the `account` table, returning whether it was there.

        Its tokens are brought in line with the role in the same transaction (`_settle`). `by` is as for `add`,
        and may be the address itself.

        Raises:
            NotAllowedError: `by` isn't an admin.
            SeedAdminError: It's a seed admin's.
            sqlite3.Error: The database couldn't be written.
        """
        with self._change(email, by) as (connection, key):
            cursor = connection.execute("UPDATE account SET role = ? WHERE email = ?", (role, key))
            self._settle(connection, key)
        return cursor.rowcount == 1

    def remove(self, email: str, by: str | None) -> bool:
        """Remove an address from the `account` table, returning whether it was there.

        Its own API tokens, and its connected AI assistants, are deleted in the same transaction (`_settle`). The tokens
        an admin issued to others stay, as they aren't the admin's. `by` is as for `add`, and may be the address itself.

        Raises:
            NotAllowedError: `by` isn't an admin.
            SeedAdminError: It's a seed admin's.
            sqlite3.Error: The database couldn't be written.
        """
        with self._change(email, by) as (connection, key):
            return self._delete(connection, key)

    def remove_user(self, email: str, by: str | None) -> None:
        """Remove a plain user, as `remove` does: for the API, which can't touch an admin's account.

        Their role is checked in the transaction, so someone being made an admin meanwhile isn't removed.

        Raises:
            NotAllowedError: `by` isn't an admin.
            NotAUserError: The address isn't a plain user's: it has no role, or it's an admin's.
            sqlite3.Error: The database couldn't be written.
        """
        try:
            with self._change(email, by) as (connection, key):
                if self.role_in(connection, key) is not Role.USER:
                    raise NotAUserError(email)
                self._delete(connection, key)
        except SeedAdminError as error:
            raise OwnerIsAdminError(email) from error

    def _delete(self, connection: sqlite3.Connection, key: str) -> bool:
        """Delete an address's row, and with it what it owns (`_settle`), returning whether it was there."""
        cursor = connection.execute("DELETE FROM account WHERE email = ?", (key,))
        self._settle(connection, key)
        return cursor.rowcount == 1

    def settle(self) -> int:
        """Bring what every account owns in line with its role, returning how many rows were deleted or changed.

        Every change to an account does it for that account (`_settle`); this is for startup, for seed admins dropped
        from `SEED_ADMINS`.

        Raises:
            sqlite3.Error: The database couldn't be written.
        """
        with self._transaction() as connection:
            owners = {
                owner
                for table in _OWNED_TABLES
                for (owner,) in connection.execute(f"SELECT owner FROM {table} WHERE owner IS NOT NULL")
            }
            return sum(self._settle(connection, owner) for owner in owners)

    def _settle(self, connection: sqlite3.Connection, key: str) -> int:
        """Bring what an account owns in line with its role, as the transaction sees it; return how many rows changed.

        With no role, its API tokens and its connected AI assistants are deleted; a user's tokens become read-only; an
        admin's stay as they are. So only an admin ever has a read/write token (DESIGN.md §2.11), and access that an
        account has lost doesn't come back if it's added, or made an admin, again.
        """
        match self.role_in(connection, key):
            case None:
                return sum(
                    connection.execute(f"DELETE FROM {table} WHERE owner = ?", (key,)).rowcount
                    for table in _OWNED_TABLES
                )
            case Role.USER:
                cursor = connection.execute(
                    "UPDATE api_token SET type = ? WHERE owner = ? AND type != ?",
                    (TokenType.READ_ONLY, key, TokenType.READ_ONLY),
                )
                return cursor.rowcount
            case Role.ADMIN:
                return 0

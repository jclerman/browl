"""What API tokens (`browl.api_tokens`) and connected AI assistants (`browl.connections`) have in common.

Each gives a program access as the account that owns it, is known to the persistent database only by a digest, and is
managed by its owner or an admin (`controls`).
"""

import hashlib
import sqlite3
from datetime import timedelta

from browl.accounts import AccountStore, NotAllowedError, OwnerIsAdminError, StateStore
from browl.enums import Role

TOKEN_PREFIX = "browl_"
"""What every token starts with, so one found in a log or a repository can be recognized as browl's."""

LAST_USED_STEP = timedelta(minutes=1)
"""How stale a token's last use may be before a request records a new one: one write a minute at most, per token."""


def controls(actor: str, actor_role: Role | None, owner: str | None, owner_role: Role | None) -> bool:
    """Return whether an account may manage what an owner has: its own, a user's, or a service's.

    The one place that decides it, for API tokens and connected AI assistants, on the pages and in the API, from the
    roles both have at the time. An admin controls everyone's but the other admins'; anyone else with a role, only
    their own.

    Args:
        actor: The account asking, by its identity in any form (`browl.accounts.AccountStore.key`).
        actor_role: Its role.
        owner: The owner, likewise; None for service tokens.
        owner_role: The owner's role; None for service tokens too.

    Examples:
        >>> user, admin = Role.USER, Role.ADMIN
        >>> controls("a@x.org", user, "a@x.org", user), controls("a@x.org", user, "b@x.org", user)
        (True, False)
        >>> controls("a@x.org", admin, "b@x.org", user), controls("a@x.org", admin, "b@x.org", admin)
        (True, False)
    """
    if owner is not None and AccountStore.key(owner) == AccountStore.key(actor):
        return actor_role is not None
    return actor_role is Role.ADMIN and owner_role is not Role.ADMIN


def digest(token: str) -> str:
    """Return a token's SHA-256 digest, in hex, as the table stores it.

    Examples:
        >>> digest("browl_0b6c8f3e-6f1a-4c5d-9e2b-7a4d1c3e5f60")[:16]
        '03407a864da6c612'
    """
    return hashlib.sha256(token.encode()).hexdigest()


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
        """Return an owner's role, once `controls` allows an account to manage what they have.

        Every write calls it in its own transaction, so the roles it goes by are still so when the write is done.

        Args:
            connection: The transaction's connection.
            actor: The account asking, by its identity in any form.
            owner: The owner, likewise; None for service tokens.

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

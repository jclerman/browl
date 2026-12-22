"""The users page, under `/{RESERVED_PREFIX}/admin`: list the users, and manage them and their roles (A-7, A-14; §2.11).

Everyone listed may use the API and hold API tokens; an admin may do everything (`browl.enums.Role`). Seed admins, from
`SEED_ADMINS`, are listed but can't be changed here. The others are in the persistent database's `account` table
(`browl.accounts.AccountStore`), read on every request, so a change takes effect at once.
"""

import asyncio
import logging
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse

from browl.accounts import AccountStore, AlreadyListedError, ListedAccount, NotAllowedError, SeedAdminError
from browl.api_tokens import TokenStore
from browl.auth import RoleNeededError, require_admin
from browl.emails import canonical_email, parse_email
from browl.enums import Role
from browl.pages import route_href, same_origin, templates
from browl.settings import Settings

logger = logging.getLogger(__name__)

MAX_FORM_BYTES = 4096
"""The largest request body the users page's forms accept: one email address and a role, with room to spare."""

ROLE_LABELS = {Role.USER: "User", Role.ADMIN: "Admin"}
"""What the page calls each role."""

_WITH_ARTICLE = {Role.USER: "a user", Role.ADMIN: "an admin"}
"""Each role in a sentence."""

# FastAPI parses a `Form()` body before the dependencies run, so before `require_admin` and `same_origin`; the caps
# bound what anyone, signed in or not, can make it read: a body over `MAX_FORM_BYTES` gets 413, and a file part 400.
router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(require_admin)],
    include_in_schema=False,
    max_body_size=MAX_FORM_BYTES,
    form_limits={"max_files": 0},
)
"""The users page's routes; every one needs an admin signed in."""


@dataclass(frozen=True)
class Change:
    """The change of role the page offers for a user.

    Attributes:
        role: The role it gives them.
        label: Its button's text.
        question: What it asks first; None to ask nothing.
    """

    role: Role
    label: str
    question: str | None


@dataclass(frozen=True)
class UserRow:
    """A user, as the users page lists them.

    Attributes:
        email: Their email address, as configured or added, lowercased.
        role: Their role, as `ROLE_LABELS` names it.
        you: Whether they're the admin viewing the page.
        added_at: When they were added; None for a seed admin, who can't be changed or removed here.
        added_by: Who added them, by the address that person is listed by, if they still are; None for a seed admin, or
            one added with `AUTH_DISABLED`.
        change: The change of role offered; None for a seed admin.
        remove_question: What removing them asks first; None for a seed admin.
    """

    email: str
    role: str
    you: bool
    added_at: datetime | None = None
    added_by: str | None = None
    change: Change | None = None
    remove_question: str | None = None


def _row(
    account: ListedAccount, viewer: str | None, issued_counts: Counter[str], addresses: Mapping[str, str]
) -> UserRow:
    """Return the row of a user who isn't a seed admin.

    Args:
        account: The user.
        viewer: The canonical address of the admin viewing the page; None if no one is signed in.
        issued_counts: How many tokens each admin has issued to others, by canonical address, which the questions say,
            as those outlive their access.
        addresses: The address each account is listed by, by canonical address (`AccountStore.addresses`).
    """
    key = canonical_email(account.email)
    you, issued = key == viewer, issued_counts[key]
    tokens = ""
    if issued:
        count = "1 token to a service or another user" if issued == 1 else f"{issued} tokens to services or other users"
        tokens = f" {'You' if you else 'They'} issued {count}, which will keep working until revoked."
    if account.role is Role.USER:
        change = Change(Role.ADMIN, "Make admin", None)
    elif you:
        question = (
            "Give up your admin role? You'll lose access to the admin pages at once, and only another admin can give"
            f" it back. Your read/write API tokens will become read-only.{tokens}"
        )
        change = Change(Role.USER, "Make user", question)
    else:
        question = (
            f"Make {account.email} a user, no longer an admin? Their read/write API tokens will become"
            f" read-only.{tokens}"
        )
        change = Change(Role.USER, "Make user", question)
    if you:
        remove = (
            "Remove yourself? You'll lose access at once, and your API tokens will be deleted. Only another admin can"
            f" add you back.{tokens}"
        )
    else:
        remove = f"Remove {account.email}? They'll lose access at once, and their API tokens will be deleted.{tokens}"
    adder = account.added_by and addresses.get(canonical_email(account.added_by), account.added_by)
    return UserRow(account.email, ROLE_LABELS[account.role], you, account.added_at, adder, change, remove)


@dataclass(frozen=True)
class _Form:
    """What the add form holds, kept when it's shown again with an error."""

    email: str = ""
    role: Role = Role.USER


async def _users_page(
    request: Request, error: str | None = None, entered: _Form | None = None, status_code: int = status.HTTP_200_OK
) -> HTMLResponse:
    settings: Settings = request.app.state.settings
    accounts: AccountStore = request.app.state.accounts
    tokens: TokenStore = request.app.state.api_tokens
    viewer = None if request.state.user is None else canonical_email(request.state.user)
    listed: list[ListedAccount] = []
    issued: Counter[str] = Counter()
    try:
        listed = await asyncio.to_thread(accounts.listed)
        issued = await asyncio.to_thread(tokens.issued_counts)
    except sqlite3.Error:
        # Still a page, e.g. for a write that failed too, with the seed admins, who don't need the database.
        logger.exception("Couldn't read the users from %s", accounts.path)
        error = " ".join(filter(None, [error, "The users added here couldn't be read."]))
        status_code = max(status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
    admin = ROLE_LABELS[Role.ADMIN]
    seeds = [UserRow(email, admin, canonical_email(email) == viewer) for email in settings.seed_admins]
    addresses = accounts.addresses(listed)
    added = [_row(account, viewer, issued, addresses) for account in listed]
    return templates.TemplateResponse(
        request,
        "admin/users.html",
        {
            "rows": seeds + added,
            "auth_disabled": settings.auth_disabled,
            "error": error,
            "entered": entered or _Form(),
            "form_error": entered is not None,
            "admin_role": Role.ADMIN,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _no_longer_admin(request: Request, error: NotAllowedError) -> RoleNeededError:
    """Return the refusal (403) of someone who stopped being an admin after their request arrived.

    The request is marked with the role they have now, for the refusal's page.
    """
    request.state.role = error.role
    return RoleNeededError()


def _as_listed(address: str, listed: str) -> str:
    """Name an address typed, and the form it's listed in if that differs, e.g. a Gmail address with other dots."""
    return address if address == listed else f"{address}, listed as {listed},"


@router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request) -> HTMLResponse:
    """List the users, seed admins first, with forms to add one, and to change the role of or remove each other one."""
    return await _users_page(request)


@router.post("/users", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def add_user(
    request: Request, email: Annotated[str, Form()] = "", role: Annotated[Role, Form()] = Role.USER
) -> Response:
    """Add a user by email address, as an admin if asked, then show the list (A-7, A-14).

    An invalid address is refused, and one already listed, whose role is changed in the list.
    """
    text = email.strip()
    entered = _Form(email, role)
    try:
        address = parse_email(text)
    except ValueError:
        message = f"“{text}” isn't an email address." if text else "Enter an email address."
        return await _users_page(request, message, entered, status.HTTP_422_UNPROCESSABLE_CONTENT)
    accounts: AccountStore = request.app.state.accounts
    try:
        await asyncio.to_thread(accounts.add, address, role, request.state.user, datetime.now(UTC))
    except NotAllowedError as error:
        raise _no_longer_admin(request, error) from error
    except SeedAdminError as error:
        message = f"{_as_listed(address, error.email)} is a seed admin already."
        return await _users_page(request, message, entered, status.HTTP_409_CONFLICT)
    except AlreadyListedError as error:
        message = (
            f"{_as_listed(address, error.email)} is a user already. To change their role, use the button in the list."
        )
        return await _users_page(request, message, entered, status.HTTP_409_CONFLICT)
    except sqlite3.Error:
        logger.exception("Couldn't add a user to %s", accounts.path)
        message = f"Couldn't add {address}: the database couldn't be written."
        return await _users_page(request, message, entered, status.HTTP_500_INTERNAL_SERVER_ERROR)
    logger.info("User added: %s, as %s, by %s", address, role, request.state.user)
    return RedirectResponse(route_href(request, "users_page"), status.HTTP_303_SEE_OTHER)


async def _change(request: Request, address: str, what: str, write: Callable[[], bool]) -> Response:
    """Change a listed user, then show the list; a seed admin is refused.

    One already removed, e.g. by another admin meanwhile, is no error. An admin who gives up the role, or removes
    themselves, is refused the admin pages from their next request.

    Args:
        request: The request.
        address: The user's email address.
        what: What the change does to them, in the past tense, e.g. "removed".
        write: Make the change, returning whether they were listed.
    """
    accounts: AccountStore = request.app.state.accounts
    try:
        found = await asyncio.to_thread(write)
    except NotAllowedError as error:
        raise _no_longer_admin(request, error) from error
    except SeedAdminError:
        message = f"{address} is a seed admin, set in SEED_ADMINS, so can't be {what} here."
        return await _users_page(request, message, status_code=status.HTTP_409_CONFLICT)
    except sqlite3.Error:
        logger.exception("Couldn't change a user in %s", accounts.path)
        message = f"{address} couldn't be {what}: the database couldn't be written."
        return await _users_page(request, message, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
    if found:
        logger.info("User %s: %s, by %s", what, address, request.state.user)
    return RedirectResponse(route_href(request, "users_page"), status.HTTP_303_SEE_OTHER)


@router.post("/users/role", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def change_role(request: Request, email: Annotated[str, Form()], role: Annotated[Role, Form()]) -> Response:
    """Change a user's role; an admin made a user keeps their API tokens, now read-only (`_change`; A-7, A-14)."""
    accounts: AccountStore = request.app.state.accounts
    address = email.strip().lower()
    user: str | None = request.state.user
    what = f"made {_WITH_ARTICLE[role]}"
    return await _change(request, address, what, lambda: accounts.set_role(address, role, user))


@router.post("/users/remove", response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def remove_user(request: Request, email: Annotated[str, Form()] = "") -> Response:
    """Remove a user, and delete their own API tokens (`_change`; A-7, A-14)."""
    accounts: AccountStore = request.app.state.accounts
    address = email.strip().lower()
    user: str | None = request.state.user
    return await _change(request, address, "removed", lambda: accounts.remove(address, user))

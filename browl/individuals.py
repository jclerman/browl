"""Named individuals listed (U-18, DESIGN.md §2.8, §2.9): a class's Individuals tab, and the list of them all.

Both read `member` (`browl.precache.members`): a class's members, or every named individual under the stand-in class
(`browl.derived.ALL_INDIVIDUALS`), numbered in name order, so a page is a range read. Each line is an individual and up
to `MAX_MEMBER_TYPES` of its other types, by name, read for the whole page at once with a cap per individual. The list
page, `individuals` under the reserved prefix, is served here; the tab is an entity page's (`browl.lookup`).
"""

import sqlite3
from collections.abc import Sequence
from itertools import batched
from typing import NamedTuple

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, NonNegativeInt, PositiveInt

from browl.derived import ALL_INDIVIDUALS
from browl.links import LOOKUP_BATCH, EntityLink, read_entity_links
from browl.pager import first_page_redirect, make_pager, page_count, read_page
from browl.pages import (
    INDIVIDUALS_LABEL,
    INDIVIDUALS_PATH,
    PANEL_HEADERS,
    href,
    link_root,
    not_found,
    read_derived,
    templates,
)
from browl.rdf import IRI
from browl.tabs import read_tab_query

PAGE_MEMBERS = 50
"""How many individuals a page of the tab or the list shows, one line each."""

MAX_MEMBER_TYPES = 5
"""The most of an individual's other types its line shows, by name; "+N more" counts the rest."""

router = APIRouter()
"""The list page's route, under the reserved prefix."""


class PageNotFoundError(LookupError):
    """A page past the last, which gets a 404."""


class Member(BaseModel):
    """A line of the tab or the list: an individual and some of its other types.

    Attributes:
        iri: The individual's IRI.
        types: Its first `MAX_MEMBER_TYPES` types by name (`member.type_index`), but for the class whose tab it's on.
        more_types: How many more types it has, past those.
    """

    model_config = ConfigDict(frozen=True)

    iri: IRI
    types: list[IRI]
    more_types: NonNegativeInt


class MemberPage(BaseModel):
    """A page of a class's Individuals tab, or of the list of every named individual.

    Attributes:
        count: How many individuals there are in all.
        page: The page's number, from 1.
        page_size: How many individuals a page holds, but the last.
        pages: How many pages there are; at least one, which is empty if there are none.
        members: The page's individuals, in name order: by display name, case-folded, then IRI.
        links: How the page shows each IRI on it, by IRI (`browl.links.read_entity_links`).
    """

    model_config = ConfigDict(frozen=True)

    count: NonNegativeInt
    page: PositiveInt
    page_size: PositiveInt
    pages: PositiveInt
    members: list[Member]
    links: dict[IRI, EntityLink]

    @property
    def first(self) -> int:
        """Return the page's first individual's place in the list, from 1."""
        return (self.page - 1) * self.page_size + 1

    @property
    def last(self) -> int:
        """Return the page's last individual's place in the list, from 1; one less than `first` if it has none."""
        return self.first + len(self.members) - 1


def member_count(connection: sqlite3.Connection, class_id: int) -> int:
    """Return how many members a class has, or with `ALL_INDIVIDUALS`, how many named individuals there are.

    It's the last position plus one, read from the primary key's end, so no rows are counted.
    """
    (last,) = connection.execute("SELECT max(position) FROM member WHERE class = ?", (class_id,)).fetchone()
    return 0 if last is None else last + 1


class FirstTypes(NamedTuple):
    """An individual's first `MAX_MEMBER_TYPES` types by name, but one left out, and how many more it has past those."""

    iris: list[IRI]
    more: int


def read_first_types(
    connection: sqlite3.Connection, individuals: Sequence[int], left_out: int = ALL_INDIVIDUALS
) -> dict[int, FirstTypes]:
    """Return named individuals' first types, by `entity.id`, read for them all at once, with a cap per individual.

    Args:
        connection: The derived database.
        individuals: The individuals' `entity.id`s.
        left_out: A class, by `entity.id`, to leave out, which each of them is a member of; none if not given.
    """
    counts: dict[int, int] = {}
    types: dict[int, list[IRI]] = {individual: [] for individual in individuals}
    for batch in batched(types, LOOKUP_BATCH):
        placeholders = ", ".join("?" * len(batch))
        # Its row under the stand-in, the only one with no `type_index`.
        counts |= connection.execute(
            f"SELECT individual, type_count FROM member WHERE individual IN ({placeholders}) AND type_index IS NULL",
            batch,
        )
        # At most one past the cap for each, as one may be the class left out.
        for individual, iri in connection.execute(
            "SELECT t.individual, e.iri FROM member AS t JOIN entity AS e ON e.id = t.class"
            f" WHERE t.individual IN ({placeholders}) AND t.type_index <= ? AND t.class <> ?"
            " ORDER BY t.individual, t.type_index",
            (*batch, MAX_MEMBER_TYPES, left_out),
        ):
            types[individual].append(IRI.trusted(iri))
    others = 0 if left_out == ALL_INDIVIDUALS else 1
    return {
        individual: FirstTypes(iris[:MAX_MEMBER_TYPES], counts[individual] - others - len(iris[:MAX_MEMBER_TYPES]))
        for individual, iris in types.items()
    }


def read_member_page(
    connection: sqlite3.Connection,
    class_id: int,
    page: int,
    prefix: str,
    root: str,
    count: int | None = None,
    page_size: int | None = None,
) -> MemberPage:
    """Return a page of a class's members, or with `ALL_INDIVIDUALS`, of every named individual.

    Args:
        connection: The derived database.
        class_id: The class's `entity.id`, or `ALL_INDIVIDUALS`.
        page: The page's number, from 1.
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).
        count: How many members there are (`member_count`), if known.
        page_size: How many members a page holds; `PAGE_MEMBERS` if not given.

    Raises:
        PageNotFoundError: The page is past the last; the first never is.
    """
    if count is None:
        count = member_count(connection, class_id)
    if page_size is None:
        page_size = PAGE_MEMBERS
    pages = page_count(count, page_size)
    if page > pages:
        raise PageNotFoundError(page)
    start = (page - 1) * page_size
    rows = connection.execute(
        "SELECT m.individual, e.iri FROM member AS m JOIN entity AS e ON e.id = m.individual"
        " WHERE m.class = ? AND m.position >= ? AND m.position < ? ORDER BY m.position",
        (class_id, start, start + page_size),
    ).fetchall()
    types = read_first_types(connection, [individual for individual, _ in rows], class_id)
    members = [
        Member(iri=IRI.trusted(iri), types=types[individual].iris, more_types=types[individual].more)
        for individual, iri in rows
    ]
    iris = [iri for member in members for iri in (member.iri, *member.types)]
    links = read_entity_links(connection, iris, prefix, root)
    return MemberPage(count=count, page=page, page_size=page_size, pages=pages, members=members, links=links)


def individuals_label(count: int) -> str:
    """Return the tab's label, with its count, e.g. "Individuals (1,280)"."""
    return f"{INDIVIDUALS_LABEL} ({count:,})"


@router.api_route(f"/{INDIVIDUALS_PATH}", methods=["GET", "HEAD"], include_in_schema=False)
async def individuals_page(request: Request) -> Response:
    """Serve the list of every named individual (U-18), paged by `page=`, or a page's panel alone with `panel=1`.

    It's linked whether or not the ontology has any, as the tree pages are, and with none says "None.".
    """
    query = read_tab_query(request)
    page = read_page(request)
    if query is None or page is None:
        return not_found(request)
    prefix: str = request.app.state.settings.reserved_prefix
    path = f"/{prefix}/{INDIVIDUALS_PATH}"
    if not query.panel and (redirect := first_page_redirect(request, page, href(request, path))) is not None:
        return redirect
    request.state.current_browse = INDIVIDUALS_PATH  # marked in the navigation bar
    root = link_root(request.scope)
    try:
        members = await read_derived(
            request, lambda connection: read_member_page(connection, ALL_INDIVIDUALS, page, prefix, root)
        )
    except PageNotFoundError:
        return not_found(request)
    pager = make_pager(request, INDIVIDUALS_LABEL, members.page, members.pages, path, [], htmx=True, nofollow=True)
    context = {"members": members, "pager": pager, "name": INDIVIDUALS_LABEL}
    if query.panel:
        return templates.TemplateResponse(request, "individuals_panel.html", context, headers=PANEL_HEADERS)
    return templates.TemplateResponse(request, "individuals.html", context)

"""Named individuals listed (U-18, DESIGN.md §2.8, §2.9): a class's Individuals tab, and the list of them all.

Both read `member` (`browl.precache.members`): a class's members, or every named individual under the stand-in class
(`browl.derived.ALL_INDIVIDUALS`), numbered in name order, so a page is a range read. Each line is an individual and up
to `MAX_MEMBER_TYPES` of its other types, by name. The list page, `individuals` under the reserved prefix, is served
here; the tab is an entity page's (`browl.lookup`).
"""

import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from browl.derived import ALL_INDIVIDUALS
from browl.links import EntityLink, read_entity_links
from browl.pager import Pager, first_page_redirect, make_pager, page_count, read_page
from browl.pages import INDIVIDUALS_PATH, PANEL_HEADERS, href, link_root, not_found, read_derived, templates
from browl.tabs import read_tab_query

PAGE_MEMBERS = 50
"""How many individuals a page of the tab or the list shows, one line each."""

MAX_MEMBER_TYPES = 5
"""The most of an individual's other types its line shows, by name; "+N more" counts the rest."""

INDIVIDUALS_LABEL = "Individuals"
"""The tab's label, before its count, and the list page's title."""

router = APIRouter()
"""The list page's route, under the reserved prefix."""


class PageNotFoundError(LookupError):
    """A page past the last, which gets a 404."""


class Member(BaseModel):
    """A line of the tab or the list: an individual and some of its other types.

    Attributes:
        iri: The individual's IRI.
        types: Its first `MAX_MEMBER_TYPES` types by name (`member.class_rank`), but for the class whose tab it's on.
        more_types: How many more types it has, past those.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    types: list[str]
    more_types: int = Field(ge=0)


class MemberPage(BaseModel):
    """A page of a class's Individuals tab, or of the list of every named individual.

    Attributes:
        count: How many individuals there are in all.
        page: The page's number, from 1.
        pages: How many pages there are; at least one, which is empty if there are none.
        members: The page's individuals, in name order: by display name, case-folded, then IRI.
        links: How the page shows each IRI on it, by IRI (`browl.links.read_entity_links`).
    """

    model_config = ConfigDict(frozen=True)

    count: int = Field(ge=0)
    page: int = Field(ge=1)
    pages: int = Field(ge=1)
    members: list[Member]
    links: dict[str, EntityLink]

    @property
    def first(self) -> int:
        """Return the page's first individual's place in the list, from 1."""
        return (self.page - 1) * PAGE_MEMBERS + 1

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


def read_member_page(connection: sqlite3.Connection, class_id: int, page: int, prefix: str, root: str) -> MemberPage:
    """Return a page of a class's members, or with `ALL_INDIVIDUALS`, of every named individual.

    Args:
        connection: The derived database.
        class_id: The class's `entity.id`, or `ALL_INDIVIDUALS`.
        page: The page's number, from 1.
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).

    Raises:
        PageNotFoundError: The page is past the last; the first never is.
    """
    count = member_count(connection, class_id)
    pages = page_count(count, PAGE_MEMBERS)
    if page > pages:
        raise PageNotFoundError(page)
    start = (page - 1) * PAGE_MEMBERS
    rows = connection.execute(
        "SELECT m.individual, e.iri FROM member AS m JOIN entity AS e ON e.id = m.individual"
        " WHERE m.class = ? AND m.position >= ? AND m.position < ? ORDER BY m.position",
        (class_id, start, start + PAGE_MEMBERS),
    ).fetchall()
    members = [_member(connection, class_id, individual, iri) for individual, iri in rows]
    iris = [iri for member in members for iri in (member.iri, *member.types)]
    links = read_entity_links(connection, iris, prefix, root)
    return MemberPage(count=count, page=page, pages=pages, members=members, links=links)


def _member(connection: sqlite3.Connection, class_id: int, individual: int, iri: str) -> Member:
    """Return an individual's line: its first types by name, but for the class shown, then how many more it has.

    Read from the `member_individual` index, a range per individual, so one with very many types keeps the page small.
    """
    types = [
        type_iri
        for (type_iri,) in connection.execute(
            "SELECT e.iri FROM member AS m JOIN entity AS e ON e.id = m.class"
            " WHERE m.individual = ? AND m.class_rank >= 0 AND m.class <> ? ORDER BY m.class_rank LIMIT ?",
            (individual, class_id, MAX_MEMBER_TYPES),
        )
    ]
    (total,) = connection.execute(
        "SELECT count(*) FROM member WHERE individual = ? AND class_rank >= 0", (individual,)
    ).fetchone()
    shown_class = 0 if class_id == ALL_INDIVIDUALS else 1
    return Member(iri=iri, types=types, more_types=total - shown_class - len(types))


def member_pager(
    request: Request,
    members: MemberPage,
    url: str,
    params: list[tuple[str, str]],
    *,
    fragment: str | None = None,
    panel: str | None = None,
    nofollow: bool = False,
) -> Pager | None:
    """Return the tab's or the list's pager, swapping pages in with htmx (`browl.pager.make_pager`)."""
    return make_pager(
        request,
        INDIVIDUALS_LABEL,
        members.page,
        members.pages,
        url,
        params,
        fragment=fragment,
        htmx=True,
        panel=panel,
        nofollow=nofollow,
    )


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
    request.state.current_tree = INDIVIDUALS_PATH  # marked in the navigation bar
    root = link_root(request.scope)
    try:
        members = await read_derived(
            request, lambda connection: read_member_page(connection, ALL_INDIVIDUALS, page, prefix, root)
        )
    except PageNotFoundError:
        return not_found(request)
    pager = member_pager(request, members, path, [], nofollow=True)
    context = {"members": members, "pager": pager, "name": INDIVIDUALS_LABEL}
    if query.panel:
        return templates.TemplateResponse(request, "members_panel.html", context, headers=PANEL_HEADERS)
    return templates.TemplateResponse(request, "individuals.html", context)

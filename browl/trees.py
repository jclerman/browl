"""The tree pages, `tree/{hierarchy}`, and their htmx fragments (U-7–U-9, U-17; DESIGN.md §2.9 "Tree pages")."""

import asyncio
import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from fastapi import APIRouter, Request
from fastapi.responses import Response

from browl.enums import EntityType
from browl.hierarchy import (
    CHILD_PAGE,
    ChildPage,
    TreeNode,
    child_index,
    count_children,
    count_roots,
    first_path,
    most_descendants,
    node_ids,
    node_iris,
    page_offset,
    read_ancestors,
    read_children,
    read_node,
    sole_root,
)
from browl.pages import (
    PANEL_HEADERS,
    TREES,
    TreePage,
    href,
    link_root,
    not_found,
    read_derived,
    read_offset,
    single_params,
    templates,
    tree_path,
)
from browl.tabs import with_query

TREE_PAGES = {tree.slug: tree for tree in TREES}
"""Each tree page, by its path segment under `tree/`."""

OPEN_PARAM = "open"
"""The query parameter, repeated, that names each node a tree page shows open, by IRI. If it's the URL's last, it's the
node a button of the page's form opens (`TreeForm`), which is shown open before the others."""

CLOSED_PARAM = "closed"
"""The query parameter, repeated, that names each node a tree page shows closed, by IRI, even if `open=` names it, or
it's open by default: a hierarchy's root, if it has only one (`open_by_default`)."""

MAX_CLOSED = 10
"""The most `closed=` IRIs a page takes from its URL, which needs only one for a node open by default, and one for the
node a button closes; the rest are ignored."""

NODE_PARAM = "node"
"""The query parameter that asks for a node's children alone, as an htmx fragment, by its IRI."""

AT_PARAM = "at"
"""The query parameter that gives the fragment's node's element id, from which its children's ids follow."""

OFFSET_PARAM = "offset"
"""The query parameter that says how many children, or roots, come before those a fragment shows; absent for none."""

SIBLINGS_PARAM = "siblings-of"
"""The query parameter that asks the hierarchy column's fragment for the page of `node`'s children, or of the roots,
that holds this node, by IRI: the page's entity, which is shown open and marked."""

BEFORE_PARAM = "before"
"""The query parameter that asks a fragment for the page of `node`'s children, or of the roots, before the one at this
offset, which it goes before: the page's part before it, if the offset isn't where a page starts."""

CUT_PARAM = "cut"
"""The query parameter, `1`, that asks a tree page's `offset=` or `before=` fragment for `CUT_PAGE` nodes, as its list
was cut around the path to a place, and to go on so."""

SHOW_PARAM = "show"
"""The query parameter that names the node a tree page shows and marks, by IRI. Alone, it opens the node's ancestors,
along first parents; with any of `open=`, `closed=` or `place=`, those say what's open."""

SHOWN_ID = "shown"
"""The element id in the node `show=` names, once a page, which links to it end in, so the page scrolls to it."""

PLACE_PARAM = "place"
"""The query parameter that gives the element id of a node whose surroundings a tree page shows: in its own list, the
page of nodes that holds it, and in each list above that, a few nodes around the path to it (`_Builder.reserve`). The
last counts most, as a paging button's comes after its form's (`TreeForm`); then the first is shown too where it can."""

MAX_OPEN = 100
"""The most open nodes a page takes from its URL; the rest are ignored, but a node a button opens takes the place of
another."""

MAX_ADDRESS_CHARS = 7_500
"""The longest address `static/tree.js` gives a tree page, so that a request line or header with it fits in the 8 KB
proxies such as nginx allow; the open nodes that don't fit are left out."""

MAX_SHOWN = 5_000
"""About the most nodes a page or fragment shows; past it, the open nodes left are shown closed (§2.9, Limits)."""

MAX_CHILDREN_READ = 100_000
"""About the most children, or roots, a page's or fragment's reads sort in all, as each sorts all of its node's."""

MAX_PATH_ROWS = 1_000
"""About the most nodes the lists down to a page's place show in all, before other open nodes: its own list's page, and
the lists above it, cut to what's left, but to at least `MIN_PATH_ROWS` each."""

MAX_PATH_SIBLINGS = 50
"""The most nodes each list above a place's own shows, around the path; more siblings of its ancestors say little."""

CUT_PAGE = 50
"""How many nodes a control of a list cut around the path to a place adds, in place of the rest of a `CHILD_PAGE`."""

MIN_PATH_ROWS = 10
"""The fewest nodes each list above a place's own is cut to, so some neighbors show however deep it is."""

FORM_ID = "tree-form"
"""The element id of a tree page's form, by which its buttons, outside it, belong to it."""

ROOT_ID = "t"
"""The element id the roots' ids follow from: `t-0`, `t-1`, …; a node's children's from its own, `t-0-0`, …."""

COLUMN_IDS = {
    EntityType.CLASS: "hc",
    EntityType.OBJECT_PROPERTY: "ho",
    EntityType.DATA_PROPERTY: "hd",
    EntityType.ANNOTATION_PROPERTY: "ha",
}
"""Each hierarchy's prefix of the hierarchy column's element ids (`browl.hierarchy_column`), in place of `ROOT_ID`, so
a punned IRI's trees can share the page."""

INDIVIDUAL_COLUMN_ID = "hi"
"""The prefix of the element ids of an individual's tree in the hierarchy column, its types' ancestors in the class
hierarchy (`browl.hierarchy_column`), so a class punned as an individual can show both trees."""

MAX_AT_CHARS = 256
"""The longest element id `at=…` may give, as each child's ids and links repeat it."""

MAX_PLACE_CHARS = 1_100
"""The longest element id `place=…` may give: more than any on a page has, at `MAX_OPEN` levels of up to 10 each."""

_ELEMENT_ID = re.compile(r"[a-z]+(?:-[0-9]{1,9})+")
"""An element id `at=…` may give, as `ShownNode.id` makes them, its prefix one of `_ID_PREFIXES`."""

_ROOTS_ID = re.compile(r"[a-z]+")
"""The prefix of the roots' ids `at=…` may give, without `node=`: one of `_ID_PREFIXES`."""

_COLUMN_PREFIXES = frozenset({*COLUMN_IDS.values(), INDIVIDUAL_COLUMN_ID})
"""The prefixes of the hierarchy column's element ids."""

_ID_PREFIXES = {ROOT_ID, *_COLUMN_PREFIXES}
"""The prefixes of element ids: the tree pages', and the hierarchy column's."""

router = APIRouter()
"""The tree routes, under the reserved prefix."""

templates.env.globals |= {"shown_id": SHOWN_ID, "tree_form_id": FORM_ID}


def _depth(element_id: str) -> int:
    """Return the level of a node drawn with an element id, from 0 at the roots: its id's indices from the roots."""
    return element_id.count("-") - 1


@dataclass(frozen=True)
class TreeForm:
    """A tree page's form, which names what the page shows, once, for all its buttons.

    Without JS, a button loads the page with one change: its own parameter, which comes last, as the form is before the
    tree. The form has no `closed=`: with the node open by default closed, the page's only button opens it.

    Attributes:
        action: The tree page.
        inputs: Its parameters: the nodes shown open, but for those open by default, the node marked, and the place.
    """

    action: str
    inputs: list[tuple[str, str]]


@dataclass(frozen=True)
class TreeButton:
    """A button of a tree page's form (`TreeForm`).

    Attributes:
        name: Its parameter.
        value: Its parameter's value.
        action: The tree page, at the element to scroll to.
    """

    name: str
    value: str
    action: str


@dataclass(frozen=True)
class ShownNode:
    """A node as a tree shows it.

    Attributes:
        node: The node.
        id: Its element id, unique on the page; its children's follow from it.
        toggle: What opens or closes it without JS: in the hierarchy column, a link, and on a tree page, a button; None
            for a leaf.
        load: The URL of its children's fragment, for htmx; None for a leaf.
        children: Its children shown, if it's open; else None.
        current: Whether it's the node of the page's entity, in the hierarchy column.
        drawn: For a reference in the hierarchy column to a node drawn elsewhere in it, where: "above" or "below";
            else None.
        refers_to_current: Whether it's such a reference to the node of the page's entity.
        default_open: Whether it's open by default (`open_by_default`), so an address names it only while it's closed.
        marked: Whether it's the node a tree page's `show=` names; a node under several parents is marked under each.
        target: Whether it's the one of those that the page scrolls to (`SHOWN_ID`).
    """

    node: TreeNode
    id: str
    toggle: str | TreeButton | None
    load: str | None
    children: "ShownList | None" = None
    current: bool = False
    drawn: str | None = None
    refers_to_current: bool = False
    default_open: bool = False
    marked: bool = False
    target: bool = False

    @property
    def depth(self) -> int:
        """Its level as drawn, from 0 at the roots, which its element id gives."""
        return _depth(self.id)


@dataclass(frozen=True)
class ShownList:
    """A page of a node's children, or of the roots, as a tree shows it.

    Attributes:
        page: The page.
        nodes: Its nodes.
        previous: What loads the page before it, without JS, a link or button as `ShownNode.toggle` is; None for the
            first, and in a fragment, which goes after the page before it, except in `before=` fragments, and the
            hierarchy column's siblings'.
        more: What loads the page after it, without JS; None for the last, and in a `before=` fragment.
        more_load: The URL of the next page's fragment, for htmx, which adds it in place; None if `more` is.
        siblings: In the hierarchy column, after the page's entity's first parent's children: its siblings' link.
        previous_load: The URL of the page before's fragment (`BEFORE_PARAM`), which htmx adds in place; None if
            `previous` is.
        cut: Whether the list was cut around the path to a place, so that its controls show `CUT_PAGE` nodes each.
    """

    page: ChildPage
    nodes: "Sequence[ShownNode | Elided]"
    previous: str | TreeButton | None = None
    more: str | TreeButton | None = None
    more_load: str | None = None
    siblings: "Siblings | None" = None
    previous_load: str | None = None
    cut: bool = False

    @property
    def previous_count(self) -> int:
        """Return how many nodes before it the control before it shows."""
        return min(self.page.offset, CUT_PAGE) if self.cut else self.page.previous_count

    @property
    def next_count(self) -> int:
        """Return how many nodes after it the control after it shows."""
        return min(self.page.total - self.page.end, CUT_PAGE) if self.cut else self.page.next_count


@dataclass(frozen=True)
class Elided:
    """The hierarchy column's row that stands for the levels it leaves out (`browl.hierarchy_column.MAX_COLUMN_DEPTH`).

    Attributes:
        id: Its element id, unique on the page; the ids of the nodes below it follow from it.
        levels: How many levels it stands for.
        href: The link to the tree page, with the path to the page's entity open.
        children: The nodes drawn below the levels left out.
    """

    id: str
    levels: int
    href: str
    children: ShownList

    @property
    def depth(self) -> int:
        """Its level as drawn, from 0 at the roots, which its element id gives."""
        return _depth(self.id)


@dataclass(frozen=True)
class Siblings:
    """The hierarchy column's link that shows the page's entity's siblings, after its first parent's children shown.

    Attributes:
        count: How many siblings it has.
        href: Without JS, the page that shows them: its parent's, or the tree page with the roots.
        load: The URL of the fragment that shows them, in place of its parent's children shown (`SIBLINGS_PARAM`).
    """

    count: int
    href: str
    load: str


@dataclass(frozen=True)
class _Query:
    """What a tree page's URL asks for.

    Attributes:
        open: The open nodes' IRIs, in order, each once, at most `MAX_OPEN`, and then `opening`.
        opening: The IRI of the node a button of the page opens, which `open=` names last; None for none.
        closed: The IRIs of the nodes shown closed, each once, at most `MAX_CLOSED`.
        offset: For a fragment, how many children, or roots, come before those shown.
        node: The IRI of the node whose children alone are asked for, as a fragment; None for the page, or the roots.
        at: For a fragment, its node's element id, or for the roots, their ids' prefix; None for the page.
        siblings_of: For the hierarchy column's fragment, the IRI of the node whose page of siblings it shows.
        before: For a fragment that goes before a page, the page's offset; else 0.
        cut: Whether it's for a fragment of a list that was cut (`CUT_PARAM`).
        show: The IRI of the node to mark, and for a page with no `explicit` state, to show; None for none.
        places: The element ids of the nodes whose surroundings the page shows, the first and the last the URL gives,
            each once; none for the first pages.
        explicit: Whether the URL says what's open, by `open=`, even empty, `closed=` or `place=`.
    """

    open: list[str]
    opening: str | None = None
    closed: list[str] = field(default_factory=list)
    offset: int = 0
    node: str | None = None
    at: str | None = None
    siblings_of: str | None = None
    before: int = 0
    show: str | None = None
    places: list[str] = field(default_factory=list)
    explicit: bool = False
    cut: bool = False


def _read_query(request: Request) -> _Query | None:
    """Return what a tree page's URL asks for; None if it repeats a parameter, or gives one that isn't valid."""
    names = (
        OFFSET_PARAM,
        NODE_PARAM,
        AT_PARAM,
        SIBLINGS_PARAM,
        BEFORE_PARAM,
        CUT_PARAM,
        SHOW_PARAM,
    )
    single = single_params(request, names)
    if single is None:
        return None
    offset = single[OFFSET_PARAM]
    node, at, siblings_of = single[NODE_PARAM], single[AT_PARAM], single[SIBLINGS_PARAM]
    show, places = single[SHOW_PARAM], request.query_params.getlist(PLACE_PARAM)
    places = list(dict.fromkeys([*places[:1], *places[-1:]]))
    number, before = read_offset(offset), read_offset(single[BEFORE_PARAM])
    if number is None or before is None:
        return None
    if siblings_of is not None and before:
        return None
    if (siblings_of is not None or before) and (at is None or offset is not None):
        return None  # a fragment's, which give the page by these, not by its offset
    if siblings_of is not None and at is not None and not is_column_id(at):
        return None
    cut = single[CUT_PARAM] is not None
    if cut and (single[CUT_PARAM] != "1" or at is None or is_column_id(at) or not (number or before)):
        return None
    if places and (at is not None or not all(map(_is_place, places))):
        return None
    if show is not None and at is not None and is_column_id(at):
        return None
    if at is None:  # the page
        if node is not None or offset is not None:
            return None
    elif (
        len(at) > MAX_AT_CHARS
        or not (_ROOTS_ID if node is None else _ELEMENT_ID).fullmatch(at)
        or at.partition("-")[0] not in _ID_PREFIXES
    ):
        return None
    name, value = request.query_params.multi_items()[-1] if request.query_params else ("", "")
    opening = value if name == OPEN_PARAM and at is None else None
    others = dict.fromkeys(iri for iri in request.query_params.getlist(OPEN_PARAM) if iri != opening)
    opened = [*list(others)[:MAX_OPEN], *([] if opening is None else [opening])]
    closed = list(dict.fromkeys(request.query_params.getlist(CLOSED_PARAM)))[:MAX_CLOSED]
    explicit = bool(places) or any(name in request.query_params for name in (OPEN_PARAM, CLOSED_PARAM))
    return _Query(opened, opening, closed, number, node, at, siblings_of, before, show, places, explicit, cut)


def _is_place(element_id: str) -> bool:
    """Return whether `place=` may give an element id: a tree page's, not too long."""
    return (
        len(element_id) <= MAX_PLACE_CHARS
        and _ELEMENT_ID.fullmatch(element_id) is not None
        and element_id.partition("-")[0] == ROOT_ID
    )


def _indices(element_id: str) -> list[int]:
    """Return a node's index in each list down to it, from the roots', which its element id gives."""
    return [int(index) for index in element_id.split("-")[1:]]


def _path_width(levels: int) -> int:
    """Return the most nodes each list above a place's own may show, given how many lists lead to it, its own included.

    It leaves room for a whole page of the place's own (`MAX_PATH_ROWS`).

    Examples:
        >>> _path_width(3), _path_width(26), _path_width(100)
        (50, 20, 10)
    """
    share = (MAX_PATH_ROWS - CHILD_PAGE) // max(levels - 1, 1)
    return max(MIN_PATH_ROWS, min(MAX_PATH_SIBLINGS, share))


def _around(index: int, total: int, width: int) -> tuple[int, int]:
    """Return the offset and length of the part, at most `width` nodes, of a list's page around the node at an index.

    Examples:
        >>> _around(300, 520, 50), _around(3, 520, 50), _around(510, 520, 50), _around(300, 520, 500)
        ((275, 50), (0, 50), (500, 20), (0, 500))
    """
    start = page_offset(index)
    size = min(CHILD_PAGE, total - start)
    length = min(size, width)
    return start + max(0, min(index - start - length // 2, size - length)), length


def _extended(start: int, end: int, index: int, total: int) -> tuple[int, int]:
    """Return the offset and length of a cut list's part, from `start` to `end`, extended to show the node at an index.

    It grows by `CUT_PAGE` nodes at a time, as its controls add them. Past `CHILD_PAGE` nodes in all, it loses the part,
    and then the first nodes added.

    Examples:
        >>> _extended(675, 725, 700, 1250), _extended(675, 725, 725, 1250), _extended(675, 725, 600, 1250)
        ((675, 50), (675, 100), (575, 150))
        >>> _extended(675, 725, 1249, 1250), _extended(675, 725, 0, 1250)
        ((775, 475), (0, 475))
    """
    most = CHILD_PAGE // CUT_PAGE
    if index >= end:
        steps = (index - end) // CUT_PAGE + 1
        last = min(total, end + steps * CUT_PAGE)
        first = start if last - start <= CHILD_PAGE else end + max(0, steps - most) * CUT_PAGE
    elif index < start:
        steps = (start - index - 1) // CUT_PAGE + 1
        first = max(0, start - steps * CUT_PAGE)
        last = end if end - first <= CHILD_PAGE else start - max(0, steps - most) * CUT_PAGE
    else:
        first, last = start, end
    return first, last - first


@dataclass
class _Builder:
    """Builds a tree page's, or a fragment's, nodes, reading each page of children once.

    It lays the nodes out first, and then gives them their links and buttons.

    Attributes:
        request: The request.
        connection: The derived database.
        hierarchy: The hierarchy.
        page_path: The tree page's path, from the app's root.
        query: What the URL asks for.
        open_ids: The nodes the URL opens, by id.
        opening: The node a button opens, by id, which has room before others (`page`); None for none.
        shown: How many nodes have been shown so far.
        read: How many children, or roots, the reads so far have sorted (`MAX_CHILDREN_READ`).
        opened: The IRIs of the nodes shown open, by id, in tree order.
        refused: The element id of the node a button opens, where it was first shown closed, for want of room.
        column: Whether the nodes are the hierarchy column's (`is_column_id`), whose links name no open nodes.
        current: In the hierarchy column, the node of the page's entity, shown open and marked.
        defaults: The nodes open by default (`open_by_default`), which the page's form doesn't name.
        show: The node to mark, by id; None for none. `show_iri` is its IRI, as the URL gives it, which the form
            repeats.
        places: The places the form gives, the page's own (`PLACE_PARAM`); none if it shows every list's first page.
        marked: The element ids of the marked nodes shown so far, in order.
        target: The one of them the page scrolls to; None in a fragment.
        path: The pages, or parts of them, of the lists down to the page's places, by their node's element id
            (`reserve`).
        unread: The element ids of the nodes on the way to a place that aren't open.
        cut: The lists above the own list of the first of `places`, by their node's element id, which are cut. The
            page's form and address keep that place, so its pages can tell, and go on adding `CUT_PAGE` nodes.
    """

    request: Request
    connection: sqlite3.Connection
    hierarchy: EntityType
    page_path: str
    query: _Query
    open_ids: set[int]
    opening: int | None = None
    shown: int = 0
    read: int = 0
    opened: dict[int, str] = field(default_factory=dict)
    refused: str | None = None
    column: bool = False
    current: int | None = None
    defaults: frozenset[int] = frozenset()
    show: int | None = None
    show_iri: str | None = None
    places: list[str] = field(default_factory=list)
    marked: list[str] = field(default_factory=list)
    target: str | None = None
    path: dict[str, ChildPage] = field(default_factory=dict)
    unread: set[str] = field(default_factory=set)
    cut: set[str] = field(default_factory=set)
    _pages: dict[tuple[int | None, int, int], ChildPage] = field(default_factory=dict)

    def page(self, places: Sequence[str]) -> ShownList:
        """Return the roots as shown, the open nodes among them opened, around some places, the last first.

        If the node a button opens has no room (`_has_room`), they're laid out again, around it instead.
        """
        for place in reversed(places):
            self.reserve(place, places[0])
        shown = self.build(None, ROOT_ID, 0)
        if self.refused is None or self.opening in self.opened:
            return shown
        at = f"{self.refused}-0"
        self.shown, self.read, self.refused, self.places = 0, 0, None, []
        self.path, self.unread, self.cut = {}, set(), set()
        self.opened, self._pages = {}, {}  # read again, to count what this layout reads alone
        self.marked, self.target = [], None
        self.reserve(at, at)
        return self.build(None, ROOT_ID, 0)

    def build(self, parent: TreeNode | None, parent_id: str, offset: int) -> ShownList:
        """Return a page of a node's children, or of the roots, as shown, with the open nodes among them opened.

        Args:
            parent: The node; None for the roots.
            parent_id: Its element id, from which its children's follow.
            offset: How many children come before the page.
        """
        limit = CUT_PAGE if self.query.cut else None
        if self.query.before:
            limit = self.query.before - offset
        if self.query.cut:
            self.cut.add(parent_id)
        shown = self._lay_out(parent, parent_id, offset, limit)
        if self.query.at is None and self.marked:
            self.target = self.target if self.target in self.marked else self.marked[0]
        return self._linked(shown, parent, parent_id)

    def form(self) -> TreeForm:
        """Return the page's form, once it's built."""
        inputs = [(OPEN_PARAM, iri) for node, iri in self.opened.items() if node not in self.defaults]
        if self.show_iri is not None:
            inputs.append((SHOW_PARAM, self.show_iri))
        inputs += [(PLACE_PARAM, place) for place in self.places]
        return TreeForm(href(self.request, self.page_path), inputs)

    def reserve(self, place: str, first: str) -> None:
        """Read the lists down to a place while its nodes are open, before any other, so they have room (`MAX_SHOWN`).

        Its own list shows the page that holds it, and each list above, a few nodes around the path (`_path_width`),
        which alone are read. A list above the first place's own is instead cut around the path to that one, and
        extended to this one (`_extended`), so it shows both if they're near enough. The lists of a place read before
        stay as they are, so this one is left out if they don't show it, unless it's what the list was cut around. From
        an index past its list's end, e.g. after a new load, lists show their first pages.

        Args:
            place: The place.
            first: The page's first place, which may be the same.
        """
        parent, parent_id = None, ROOT_ID
        indices, firsts = _indices(place), _indices(first)
        width, first_width = _path_width(len(indices)), _path_width(len(firsts))
        is_first = True  # whether each list so far shows its first page
        above: set[str] = set()
        for level, index in enumerate(indices, start=1):
            total = count_roots(self.connection, self.hierarchy) if parent is None else parent.children
            if index >= total:
                break
            if level < len(indices):
                above.add(parent_id)
            shared = level < len(firsts) and indices[: level - 1] == firsts[: level - 1] and firsts[level - 1] < total
            page = self.path.get(parent_id)
            if page is None:
                if shared:
                    start, length = _around(firsts[level - 1], total, first_width)
                    part = _extended(start, start + length, index, total)
                else:
                    part = _around(index, total, width if level < len(indices) else CHILD_PAGE)
                page = self.children(parent, *part)
                self.path[parent_id] = page
                self.shown += len(page.nodes)
            elif not page.offset <= index < page.end:
                if not shared:
                    return
                is_first = False  # too far from the last place to show, but what the list is cut around
                break
            # A cut list may have been extended to just its first page.
            is_first = is_first and (len(page.nodes) == total if shared else page.is_first)
            if level == len(indices):
                break
            parent, parent_id = page.nodes[index - page.offset], f"{parent_id}-{index}"
            if not parent.children or parent.id not in self.open_ids or self.read >= MAX_CHILDREN_READ:
                self.unread.add(parent_id)
                is_first = False  # it may be opened, and is then shown around the place
                break
        if not is_first:
            self.places.insert(0, place)
            self.cut = above

    def children(self, parent: TreeNode | None, offset: int, limit: int | None = None) -> ChildPage:
        """Return some of a node's children, or of the roots, up to where a page ends, or `limit`; read once each."""
        limit = CHILD_PAGE - offset % CHILD_PAGE if limit is None else limit
        key = (None if parent is None else parent.id, offset, limit)
        if key not in self._pages:
            prefix: str = self.request.app.state.settings.reserved_prefix
            root = link_root(self.request.scope)
            self._pages[key] = read_children(self.connection, self.hierarchy, parent, prefix, root, offset, limit)
            self.read += self._pages[key].total
        return self._pages[key]

    def _lay_out(self, parent: TreeNode | None, parent_id: str, offset: int, limit: int | None = None) -> ShownList:
        """Return some of a node's children, or of the roots, with the open nodes among them opened, without links."""
        page = self.path.get(parent_id)
        if page is None:
            page = self.children(parent, offset, limit)
            self.shown += len(page.nodes)
        nodes = []
        for index, node in enumerate(page.nodes, start=page.offset):
            element_id = f"{parent_id}-{index}"
            marked = node.id == self.show
            if marked:
                self.marked.append(element_id)
            children = None
            if node.children and node.id in self.open_ids:
                if element_id in self.path or self._has_room():
                    self.opened.setdefault(node.id, node.link.iri)
                    children = self._lay_out(node, element_id, 0)
                elif node.id == self.opening and self.refused is None:
                    self.refused = element_id
            nodes.append(ShownNode(node, element_id, None, None, children, marked=marked))
        return ShownList(page, nodes)

    def _has_room(self) -> bool:
        """Return whether the page has room for another open node's children (`MAX_SHOWN`, `MAX_CHILDREN_READ`)."""
        return self.shown < MAX_SHOWN and self.read < MAX_CHILDREN_READ

    def _linked(self, shown: ShownList, parent: TreeNode | None, parent_id: str) -> ShownList:
        """Return a page of nodes laid out, with their links and buttons, and those to the pages before and after it.

        Args:
            shown: The page.
            parent: Its node; None for the roots.
            parent_id: Its node's element id.
        """
        nodes: list[ShownNode | Elided] = []
        for item in shown.nodes:
            assert isinstance(item, ShownNode)  # only the hierarchy column's merged tree elides levels
            if item.id == self.target:
                item = replace(item, target=True)
            node = item.node
            current = node.id == self.current
            if not node.children:
                nodes.append(replace(item, current=True) if current else item)
                continue
            children = None
            if item.children is not None:
                children = self._linked(item.children, node, item.id)
            if self.column:
                nodes.append(column_node(self.request, self.page_path, node, item.id, children, current))
                continue
            toggle = self._button(OPEN_PARAM if children is None else CLOSED_PARAM, node.link.iri, item.id)
            load = fragment_link(self.request, self.page_path, node, item.id, show=self.show_iri)
            default = node.id in self.defaults
            nodes.append(replace(item, toggle=toggle, load=load, children=children, default_open=default))
        page = shown.page
        if self.column:
            return self._column_paged(ShownList(page, nodes), parent, parent_id)
        linked = ShownList(page, nodes, cut=parent_id in self.cut)
        previous = previous_load = more = more_load = None
        has_previous, has_more = self._has_pages(page)
        if has_previous:
            before = f"{parent_id}-{page.offset - linked.previous_count}"
            previous = self._button(PLACE_PARAM, before, None if parent is None else parent_id)
            previous_load = fragment_link(
                self.request,
                self.page_path,
                parent,
                parent_id,
                before=page.offset,
                show=self.show_iri,
                cut=linked.cut,
            )
        if has_more:
            following = f"{parent_id}-{page.end}"
            # A cut list is extended as far as its place, so that's the last node the control shows.
            place = f"{parent_id}-{page.end + linked.next_count - 1}" if linked.cut else following
            more = self._button(PLACE_PARAM, place, following)
            more_load = fragment_link(
                self.request, self.page_path, parent, parent_id, page.end, show=self.show_iri, cut=linked.cut
            )
        return replace(linked, previous=previous, more=more, more_load=more_load, previous_load=previous_load)

    def _has_pages(self, page: ChildPage) -> tuple[bool, bool]:
        """Return whether a page shows controls for the page before it, and the one after.

        A fragment's page goes after the page before it, but for one that goes before a page, or in the hierarchy
        column, shows the entity's siblings.
        """
        goes_before = self.query.before > 0
        starts = self.query.at is None or self.current is not None or goes_before
        return page.offset > 0 and starts, page.next_count > 0 and not goes_before

    def _button(self, name: str, value: str, anchor: str | None) -> TreeButton:
        """Return a button that loads the page with one parameter more, scrolled to an element; None for the top."""
        return TreeButton(name, value, href(self.request, self.page_path, anchor))

    def _column_paged(self, shown: ShownList, parent: TreeNode | None, parent_id: str) -> ShownList:
        """Return a page of the hierarchy column's nodes with the links to the pages before and after it.

        With htmx they add the page in place, after it or before it; without, they load the tree page showing it, the
        nodes above it open.

        Args:
            shown: The page, its nodes linked.
            parent: Its node; None for the roots.
            parent_id: Its node's element id.
        """
        page = shown.page
        previous = previous_load = more = more_load = None
        has_previous, has_more = self._has_pages(page)
        if has_previous:
            previous = self._column_page(parent, page.offset - page.previous_count)
            previous_load = fragment_link(self.request, self.page_path, parent, parent_id, before=page.offset)
        if has_more:
            more = self._column_page(parent, page.end)
            more_load = fragment_link(self.request, self.page_path, parent, parent_id, page.end)
        return replace(shown, previous=previous, more=more, more_load=more_load, previous_load=previous_load)

    def _column_page(self, parent: TreeNode | None, offset: int) -> str:
        """Return a link to the tree page at a page of a node's children, or of the roots, the nodes above them open.

        If they're too deep for the tree page to show (`_path_to`), it's to as far as it shows.
        """
        path: list[int] = []
        element_id = ROOT_ID
        if parent is not None:
            path, found = _path_to(self.connection, self.hierarchy, parent.id)
            if found is None or path[-1] != parent.id or len(path) > MAX_OPEN:
                return show_link(self.request, self.page_path, parent.link.iri)
            element_id = found
        iris = node_iris(self.connection, path)
        place = f"{element_id}-{offset}"
        params = [*((OPEN_PARAM, iris[node]) for node in path), (PLACE_PARAM, place)]
        return href(self.request, with_query(self.page_path, params), place)


def show_link(request: Request, page_path: str, iri: str) -> str:
    """Return a link to the tree page that shows a node, its ancestors open along first parents, scrolled to it."""
    return href(request, with_query(page_path, [(SHOW_PARAM, iri)]), SHOWN_ID)


def fragment_link(
    request: Request,
    page_path: str,
    node: TreeNode | None,
    element_id: str,
    offset: int = 0,
    *,
    before: int = 0,
    siblings_of: str | None = None,
    show: str | None = None,
    cut: bool = False,
) -> str:
    """Return the URL of a node's children's fragment, or the roots', from an offset.

    Args:
        request: The request.
        page_path: The tree page's path, from the app's root.
        node: The node; None for the roots.
        element_id: Its element id, or for the roots, their ids' prefix.
        offset: How many of its children, or of the roots, come before those shown.
        before: The offset of the page after the one shown, instead (`BEFORE_PARAM`).
        siblings_of: In the hierarchy column, the IRI of the node whose page of siblings it shows (`SIBLINGS_PARAM`).
        show: On a tree page, the IRI of the node to mark (`SHOW_PARAM`).
        cut: On a tree page, whether the list was cut (`CUT_PARAM`).
    """
    params = [*([(NODE_PARAM, node.link.iri)] if node is not None else []), (AT_PARAM, element_id)]
    if offset:
        params.append((OFFSET_PARAM, str(offset)))
    if before:
        params.append((BEFORE_PARAM, str(before)))
    if cut:
        params.append((CUT_PARAM, "1"))
    if siblings_of is not None:
        params.append((SIBLINGS_PARAM, siblings_of))
    if show is not None:
        params.append((SHOW_PARAM, show))
    return href(request, with_query(page_path, params))


def open_by_default(connection: sqlite3.Connection, hierarchy: EntityType) -> frozenset[int]:
    """Return the nodes a tree page shows open unless `closed=` names them: its root, if it has only one.

    A lone root's children are what a reader wants to see first, e.g. RadLex's.
    """
    root = sole_root(connection, hierarchy)
    return frozenset() if root is None else frozenset({root})


def is_column_id(element_id: str) -> bool:
    """Return whether an element id is the hierarchy column's (`_COLUMN_PREFIXES`), not a tree page's."""
    return element_id.partition("-")[0] in _COLUMN_PREFIXES


def _path_to(connection: sqlite3.Connection, hierarchy: EntityType, node: int) -> tuple[list[int], str | None]:
    """Return the nodes down to a node, along first parents, and its element id with those above it open.

    At most `MAX_OPEN` nodes above it, in lists of at most about `MAX_CHILDREN_READ` in all: past either, the path ends
    at the last node they show on the way, whose id it is. There's none if the node's path has no root (`first_path`).
    """
    whole = first_path(connection, hierarchy, node)
    sizes = count_children(connection, hierarchy, whole)
    path: list[int] = []
    element_id, read = ROOT_ID, count_roots(connection, hierarchy)
    for each in whole:
        index = child_index(connection, hierarchy, path[-1] if path else None, each)
        if index is None:
            return [], None
        element_id = f"{element_id}-{index}"
        path.append(each)
        read += sizes[each]
        if len(path) > MAX_OPEN or read > MAX_CHILDREN_READ:
            break
    return path, element_id


def column_node(
    request: Request,
    page_path: str,
    node: TreeNode,
    element_id: str,
    children: ShownList | None = None,
    current: bool = False,
) -> ShownNode:
    """Return a node with children as the hierarchy column shows it.

    Without JS, its toggle loads its page, whose column shows its children.

    Args:
        request: The request.
        page_path: Its tree page's path, from the app's root.
        node: The node.
        element_id: Its element id.
        children: Its children shown, if it's open.
        current: Whether it's the node of the page's entity.
    """
    load = fragment_link(request, page_path, node, element_id)
    return ShownNode(node, element_id, node.link.href or href(request, page_path), load, children, current)


def shown_children(
    request: Request,
    connection: sqlite3.Connection,
    tree: TreePage,
    parent: TreeNode,
    parent_id: str,
) -> ShownList:
    """Return the first page of a node's children, closed, as the hierarchy column shows them.

    Args:
        request: The request.
        connection: The derived database.
        tree: The node's tree page.
        parent: The node.
        parent_id: Its element id, from which its children's follow.
    """
    page_path = tree_path(request.app.state.settings.reserved_prefix, tree)
    query = _Query([], node=parent.link.iri, at=parent_id)
    builder = _Builder(
        request,
        connection,
        tree.hierarchy,
        page_path,
        query,
        set(),
        column=True,
    )
    return builder.build(parent, parent_id, 0)


def _script_data(builder: _Builder) -> dict[str, str | int | None]:
    """Return what `static/tree.js` needs to give a tree page its address, by the tree's `data-` attributes.

    `lists` gives the part shown of each list that the places have show other than its first page, by its node's element
    id: the index of its first node, and of the one after its last. A list on the way to a place, but closed, shows none
    that the script can tell.
    """
    lists = {each: (page.offset, page.end) for each, page in builder.path.items() if not page.is_first}
    lists |= dict.fromkeys(builder.unread, (0, 0))
    return {
        "show": builder.show_iri,
        "places": json.dumps(builder.places),
        "lists": json.dumps(lists),
        "child-page": CHILD_PAGE,
        "max-open": MAX_OPEN,
        "max-shown": MAX_SHOWN,
        "max-address": MAX_ADDRESS_CHARS,
    }


@router.api_route("/tree/{slug}", methods=["GET", "HEAD"], include_in_schema=False)
async def tree_page(request: Request, slug: str) -> Response:
    """Serve a hierarchy's tree page, or with `at=`, a page of a node's children, or of the roots, as a fragment."""
    tree = TREE_PAGES.get(slug)
    query = _read_query(request)
    if tree is None or query is None:
        return not_found(request)
    request.state.current_browse = slug  # marked in the navigation bar
    hierarchy = tree.hierarchy
    prefix: str = request.app.state.settings.reserved_prefix
    page_path = tree_path(prefix, tree)

    def build(connection: sqlite3.Connection) -> tuple[ShownList, _Builder, int] | None:
        wanted = [
            *query.open,
            *query.closed,
            *([] if query.node is None else [query.node]),
            *([] if query.siblings_of is None else [query.siblings_of]),
            *([] if query.show is None else [query.show]),
        ]
        ids = node_ids(connection, hierarchy, wanted)
        if query.node is not None and query.node not in ids:
            return None
        node = None if query.node is None else ids[query.node]
        offset, current = query.offset, None
        if query.before:
            offset = max(0, query.before - CUT_PAGE) if query.cut else page_offset(query.before - 1)
        if query.siblings_of is not None:
            current = ids.get(query.siblings_of)
            index = None if current is None else child_index(connection, hierarchy, node, current)
            if current is None or index is None:
                return None
            offset = page_offset(index)
        named = list(dict.fromkeys(ids[iri] for iri in query.open if iri in ids))
        opening = None if query.opening is None else ids.get(query.opening)
        if opening is not None and len(named) > MAX_OPEN:  # in place of the last that isn't above it, if there's one
            above_it = read_ancestors(connection, hierarchy, opening)
            named.remove(next((node for node in reversed(named) if node not in above_it), opening))
        show = None if query.show is None else ids.get(query.show)
        show_iri = None if show is None else query.show
        places = query.places
        if show is not None and not query.explicit and query.at is None:
            named, place = _path_to(connection, hierarchy, show)
            places = [] if place is None else [place]
            named = named[:-1]  # those above it
        column = query.at is not None and is_column_id(query.at)
        defaults = frozenset() if column else open_by_default(connection, hierarchy)  # the column opens its own
        closed = {ids[iri] for iri in query.closed if iri in ids}
        opens = (set(named) | defaults) - closed | ({current} if current is not None else set())
        builder = _Builder(
            request,
            connection,
            hierarchy,
            page_path,
            query,
            opens,
            opening,
            column=column,
            current=current,
            defaults=defaults,
            show=show,
            show_iri=show_iri,
            target=places[0] if places else None,
        )
        if query.at is None:
            # The most is the page's alone: a fragment's nodes go in its tree.
            return builder.page(places), builder, most_descendants(connection, hierarchy)
        parent = None if node is None else read_node(connection, hierarchy, node, prefix, link_root(request.scope))
        if query.offset or query.before:  # checked before any page is read
            total = count_roots(connection, hierarchy) if parent is None else parent.children
            if query.offset >= total or query.before > total:
                return None
        return builder.build(parent, query.at, offset), builder, 0

    built = await read_derived(request, build)
    if built is None:
        return not_found(request)
    shown, builder, most = built
    # Rendered in the thread pool, as a page of `MAX_SHOWN` nodes takes about 100 ms.
    if query.at is not None:
        return await asyncio.to_thread(
            templates.TemplateResponse, request, "tree_fragment.html", {"list": shown}, headers=PANEL_HEADERS
        )
    headers = PANEL_HEADERS if request.url.query else None  # the tree as it opens is at the plain URL
    context = {
        "name": tree.label,
        "tree": shown,
        "form": builder.form(),
        "most": most,
        "script_data": _script_data(builder),
    }
    return await asyncio.to_thread(templates.TemplateResponse, request, "tree.html", context, headers=headers)

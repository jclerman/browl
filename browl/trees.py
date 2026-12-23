"""The tree pages, `tree/{hierarchy}`, and their htmx fragments (U-7–U-9, U-17; DESIGN.md §2.9 "Tree pages")."""

import asyncio
import re
import sqlite3
from collections.abc import Iterable, Sequence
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

CHILDREN_OF_PARAM = "children-of"
"""The query parameter that names the node, by IRI, whose children a tree page shows from `offset`; else the roots."""

OFFSET_PARAM = "offset"
"""The query parameter that says how many children, or roots, come before those shown; absent for none."""

SIBLINGS_PARAM = "siblings-of"
"""The query parameter that asks the hierarchy column's fragment for the page of `node`'s children, or of the roots,
that holds this node, by IRI: the page's entity, which is shown open and marked."""

BEFORE_PARAM = "before"
"""The query parameter that asks the hierarchy column's fragment for the page of `node`'s children, or of the roots,
before the one at this offset, which it goes before."""

SHOW_PARAM = "show"
"""The query parameter that names the node a tree page shows and marks, by IRI. Alone, it opens the node's ancestors,
along first parents; with any of `open=`, `closed=` or `place=`, those say what's open."""

SHOWN_ID = "shown"
"""The element id in the node `show=` names, once a page, which links to it end in, so the page scrolls to it."""

PLACE_PARAM = "place"
"""The query parameter that gives the element id of a node whose surroundings a tree page shows: in each list down to
it, the page of nodes that holds it. The last counts, as a paging button's comes after its form's (`TreeForm`)."""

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

MIN_PATH_ROWS = 10
"""The fewest nodes a list on the way to a page's place is cut to (`_Builder.reserve`), so some neighbors show."""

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
            first, and in a fragment, which goes after the page before it, except in the hierarchy column's siblings'
            and `before=` fragments.
        more: What loads the page after it, without JS; None for the last, and in a `before=` fragment.
        more_load: The URL of the next page's fragment, for htmx, which adds it in place; None if `more` is.
        siblings: In the hierarchy column, after the page's entity's first parent's children: its siblings' link.
        previous_load: In the hierarchy column, the URL of the page before's fragment (`BEFORE_PARAM`), which htmx
            adds in place; None if `previous` is.
    """

    page: ChildPage
    nodes: "Sequence[ShownNode | Elided]"
    previous: str | TreeButton | None = None
    more: str | TreeButton | None = None
    more_load: str | None = None
    siblings: "Siblings | None" = None
    previous_load: str | None = None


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
        children_of: The IRI of the node whose children are shown from `offset`; None for the roots.
        offset: How many of its children, or of the roots, come before those shown.
        node: The IRI of the node whose children alone are asked for, as a fragment; None for the page, or the roots.
        at: For a fragment, its node's element id, or for the roots, their ids' prefix; None for the page.
        siblings_of: For the hierarchy column's fragment, the IRI of the node whose page of siblings it shows.
        before: For the hierarchy column's fragment, the offset of the page after the one it shows; else 0.
        show: The IRI of the node to mark, and for a page with no `explicit` state, to show; None for none.
        place: The element id of the node whose surroundings the page shows; None for the first pages.
        explicit: Whether the URL says what's open, by `open=`, even empty, `closed=` or `place=`.
    """

    open: list[str]
    opening: str | None = None
    closed: list[str] = field(default_factory=list)
    children_of: str | None = None
    offset: int = 0
    node: str | None = None
    at: str | None = None
    siblings_of: str | None = None
    before: int = 0
    show: str | None = None
    place: str | None = None
    explicit: bool = False


def _read_query(request: Request) -> _Query | None:
    """Return what a tree page's URL asks for; None if it repeats a parameter, or gives one that isn't valid."""
    names = (
        CHILDREN_OF_PARAM,
        OFFSET_PARAM,
        NODE_PARAM,
        AT_PARAM,
        SIBLINGS_PARAM,
        BEFORE_PARAM,
        SHOW_PARAM,
    )
    single = single_params(request, names)
    if single is None:
        return None
    children_of, offset = single[CHILDREN_OF_PARAM], single[OFFSET_PARAM]
    node, at, siblings_of = single[NODE_PARAM], single[AT_PARAM], single[SIBLINGS_PARAM]
    show, place = single[SHOW_PARAM], request.query_params.get(PLACE_PARAM)  # the last
    number, before = read_offset(offset), read_offset(single[BEFORE_PARAM])
    if number is None or before is None or before % CHILD_PAGE:
        return None
    if siblings_of is not None and before:
        return None
    if (siblings_of is not None or before) and (at is None or not is_column_id(at) or offset is not None):
        return None  # the column's, which give the page by these, not by its offset
    if place is not None and (at is not None or offset is not None or not _is_place(place)):
        return None
    if show is not None and (offset is not None if at is None else is_column_id(at)):
        return None
    if at is None:  # the page
        if node is not None or (children_of is not None and offset is None):
            return None
    elif (
        children_of is not None
        or len(at) > MAX_AT_CHARS
        or not (_ROOTS_ID if node is None else _ELEMENT_ID).fullmatch(at)
        or at.partition("-")[0] not in _ID_PREFIXES
    ):
        return None
    name, value = request.query_params.multi_items()[-1] if request.query_params else ("", "")
    opening = value if name == OPEN_PARAM and at is None else None
    others = dict.fromkeys(iri for iri in request.query_params.getlist(OPEN_PARAM) if iri != opening)
    opened = [*list(others)[:MAX_OPEN], *([] if opening is None else [opening])]
    closed = list(dict.fromkeys(request.query_params.getlist(CLOSED_PARAM)))[:MAX_CLOSED]
    explicit = place is not None or any(name in request.query_params for name in (OPEN_PARAM, CLOSED_PARAM))
    return _Query(opened, opening, closed, children_of, number, node, at, siblings_of, before, show, place, explicit)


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


def _path_width(sizes: Iterable[int], room: int) -> int:
    """Return the most nodes each list on a path may show for all to fit in some room, at least `MIN_PATH_ROWS`.

    Examples:
        >>> _path_width([500, 20, 500], 5_000), _path_width([500, 20, 500], 420)
        (500, 200)
    """
    ordered = sorted(sizes)
    for index, size in enumerate(ordered):
        share = room // (len(ordered) - index)
        if size > share:
            return max(share, MIN_PATH_ROWS)
        room -= size
    return CHILD_PAGE


def _around(page: ChildPage, index: int, width: int) -> ChildPage:
    """Return the part of a page, at most `width` nodes, around the node at an index among all its list's."""
    start = max(0, min(index - page.offset - width // 2, len(page.nodes) - width))
    return page.model_copy(update={"nodes": page.nodes[start : start + width], "offset": page.offset + start})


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
        window: The node whose children the page shows from the query's offset, by id; None for the roots. For a
            fragment, its node.
        opening: The node a button opens, by id, which has room before others (`page`); None for none.
        shown: How many nodes have been shown so far.
        read: How many children, or roots, the reads so far have sorted (`MAX_CHILDREN_READ`).
        opened: The IRIs of the nodes shown open, by id, in tree order.
        refused: The element id of the node a button opens, where it was first shown closed, for want of room.
        column: Whether the nodes are the hierarchy column's (`is_column_id`), whose links name no open nodes.
        current: In the hierarchy column, the node of the page's entity, shown open and marked.
        column_above: In the hierarchy column, the IRIs of the nodes above `window`, from a root down along first
            parents, which its links without JS to pages of children open; read when first needed if None.
        defaults: The nodes open by default (`open_by_default`), which the page's form doesn't name.
        show: The node to mark, by id; None for none. `show_iri` is its IRI, as the URL gives it, which the form
            repeats.
        place: The place the form gives, the page's own (`PLACE_PARAM`); None if it shows every list's first page.
        marked: The element ids of the marked nodes shown so far, in order.
        target: The one of them the page scrolls to; None in a fragment.
        path: The pages of the lists down to the page's place, by their node's element id (`reserve`).
        cut: Whether any of those is cut to the nodes around the place.
    """

    request: Request
    connection: sqlite3.Connection
    hierarchy: EntityType
    page_path: str
    query: _Query
    open_ids: set[int]
    window: int | None
    opening: int | None = None
    shown: int = 0
    read: int = 0
    opened: dict[int, str] = field(default_factory=dict)
    refused: str | None = None
    column: bool = False
    current: int | None = None
    column_above: list[str] | None = None
    defaults: frozenset[int] = frozenset()
    show: int | None = None
    show_iri: str | None = None
    place: str | None = None
    marked: list[str] = field(default_factory=list)
    target: str | None = None
    path: dict[str, ChildPage] = field(default_factory=dict)
    cut: bool = False
    _pages: dict[tuple[int | None, int], ChildPage] = field(default_factory=dict)

    def page(self, place: str | None, offset: int) -> ShownList:
        """Return the roots, from an offset, as shown, the open nodes among them opened, around a place, if given.

        If the node a button opens has no room (`_has_room`), they're laid out again, around it instead.
        """
        if place is not None:
            self.reserve(place)
        shown = self.build(None, ROOT_ID, offset)
        if self.refused is None or self.opening in self.opened:
            return shown
        at = f"{self.refused}-0"
        self.shown, self.read, self.refused, self.place = 0, 0, None, None
        self.opened, self._pages = {}, {}  # read again, to count what this layout reads alone
        self.marked, self.target = [], None
        self.reserve(at)
        return self.build(None, ROOT_ID, 0)

    def build(self, parent: TreeNode | None, parent_id: str, offset: int) -> ShownList:
        """Return a page of a node's children, or of the roots, as shown, with the open nodes among them opened.

        Args:
            parent: The node; None for the roots.
            parent_id: Its element id, from which its children's follow.
            offset: How many children come before the page.
        """
        shown = self._lay_out(parent, parent_id, offset)
        if self.query.at is None and self.marked:
            self.target = self.target if self.target in self.marked else self.marked[0]
        return self._linked(shown, parent, parent_id, [] if parent is None else [parent.link.iri])

    def form(self) -> TreeForm:
        """Return the page's form, once it's built."""
        inputs = [(OPEN_PARAM, iri) for node, iri in self.opened.items() if node not in self.defaults]
        if self.show_iri is not None:
            inputs.append((SHOW_PARAM, self.show_iri))
        if self.place is not None:
            inputs.append((PLACE_PARAM, self.place))
        return TreeForm(href(self.request, self.page_path), inputs)

    def reserve(self, place: str) -> None:
        """Read the pages that hold a place, in each list down to it while its nodes are open, before any other.

        So they have room (`MAX_SHOWN`), whatever else is open. If they'd take more than all of it, the longest are cut
        to the nodes around the place. An index past its list's end, e.g. after a new load, gives the first page.
        """
        parent, parent_id = None, ROOT_ID
        found: list[tuple[str, ChildPage, int]] = []
        for index in _indices(place):
            total = count_roots(self.connection, self.hierarchy) if parent is None else parent.children
            page = self.children(parent, page_offset(index) if index < total else 0)
            found.append((parent_id, page, index))
            if index >= total:
                break
            parent, parent_id = page.nodes[index - page.offset], f"{parent_id}-{index}"
            if not parent.children or parent.id not in self.open_ids or self.read >= MAX_CHILDREN_READ:
                break
        width = _path_width((len(page.nodes) for _, page, _ in found), MAX_SHOWN)
        self.path = {
            each_id: _around(page, index, width) if len(page.nodes) > width else page for each_id, page, index in found
        }
        self.shown = sum(len(page.nodes) for page in self.path.values())
        self.cut = any(len(page.nodes) > width for _, page, _ in found)
        self.place = self._needed(place)

    def _needed(self, place: str) -> str | None:
        """Return a place if the page needs it: a list down to it is past its first page, or the lists are cut."""
        return place if self.cut or any(index >= CHILD_PAGE for index in _indices(place)) else None

    def children(self, parent: TreeNode | None, offset: int) -> ChildPage:
        """Return a page of a node's children, or of the roots, read once per request."""
        key = (None if parent is None else parent.id, offset)
        if key not in self._pages:
            prefix: str = self.request.app.state.settings.reserved_prefix
            root = link_root(self.request.scope)
            self._pages[key] = read_children(self.connection, self.hierarchy, parent, prefix, root, offset)
            self.read += self._pages[key].total
        return self._pages[key]

    def _lay_out(self, parent: TreeNode | None, parent_id: str, offset: int) -> ShownList:
        """Return a page of a node's children, or of the roots, with the open nodes among them opened, without links."""
        page = self.path.get(parent_id)
        if page is None:
            page = self.children(parent, offset)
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
                    start = self.query.offset if node.id == self.window else 0
                    if start and self.place is None:  # the form gives a window as a place
                        self.place = self._needed(f"{element_id}-{start}")
                    children = self._lay_out(node, element_id, start)
                elif node.id == self.opening and self.refused is None:
                    self.refused = element_id
            nodes.append(ShownNode(node, element_id, None, None, children, marked=marked))
        return ShownList(page, nodes)

    def _has_room(self) -> bool:
        """Return whether the page has room for another open node's children (`MAX_SHOWN`, `MAX_CHILDREN_READ`)."""
        return self.shown < MAX_SHOWN and self.read < MAX_CHILDREN_READ

    def _linked(self, shown: ShownList, parent: TreeNode | None, parent_id: str, path: list[str]) -> ShownList:
        """Return a page of nodes laid out, with their links and buttons, and those to the pages before and after it.

        Args:
            shown: The page.
            parent: Its node; None for the roots.
            parent_id: Its node's element id.
            path: The IRIs of the open nodes above the page's nodes, from a fragment's node, its own node last.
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
                children = self._linked(item.children, node, item.id, [*path, node.link.iri])
            if self.column:
                nodes.append(column_node(self.request, self.page_path, node, item.id, children, current))
                continue
            toggle = self._button(OPEN_PARAM if children is None else CLOSED_PARAM, node.link.iri, item.id)
            load = fragment_link(self.request, self.page_path, node, item.id, show=self.show_iri)
            default = node.id in self.defaults
            nodes.append(replace(item, toggle=toggle, load=load, children=children, default_open=default))
        page = shown.page
        if self.column:
            return self._column_paged(ShownList(page, nodes), parent, parent_id, path)
        previous = more = more_load = None
        if page.offset and self.query.at is None:  # a fragment's page goes after the page before it
            before = f"{parent_id}-{page.offset - page.previous_count}"
            previous = self._button(PLACE_PARAM, before, None if parent is None else parent_id)
        if page.next_count:
            following = f"{parent_id}-{page.end}"
            more = self._button(PLACE_PARAM, following, following)
            more_load = fragment_link(self.request, self.page_path, parent, parent_id, page.end, show=self.show_iri)
        return ShownList(page, nodes, previous, more, more_load)

    def _button(self, name: str, value: str, anchor: str | None) -> TreeButton:
        """Return a button that loads the page with one parameter more, scrolled to an element; None for the top."""
        return TreeButton(name, value, href(self.request, self.page_path, anchor))

    def _column_paged(self, shown: ShownList, parent: TreeNode | None, parent_id: str, path: list[str]) -> ShownList:
        """Return a page of the hierarchy column's nodes with the links to the pages before and after it.

        With htmx they add the page in place, after it or before it; without, they load the tree page showing it, the
        nodes above it open.

        Args:
            shown: The page, its nodes linked.
            parent: Its node; None for the roots.
            parent_id: Its node's element id.
            path: The IRIs of the nodes above the page's nodes in the fragment, its own node last.
        """
        page = shown.page
        previous = previous_load = more = more_load = None
        # A fragment's page goes after the page before it, but for one that shows the entity's siblings or goes before.
        if page.offset and (self.current is not None or self.query.before):
            previous = self._column_page(parent, path, page.offset - page.previous_count)
            previous_load = fragment_link(self.request, self.page_path, parent, parent_id, before=page.offset)
        if page.next_count and not self.query.before:  # one that goes before a page has it after
            more = self._column_page(parent, path, page.end)
            more_load = fragment_link(self.request, self.page_path, parent, parent_id, page.end)
        return replace(shown, previous=previous, more=more, more_load=more_load, previous_load=previous_load)

    def _column_page(self, parent: TreeNode | None, path: list[str], offset: int) -> str:
        """Return a link to the tree page showing a page of a node's children, or of the roots, the nodes above open."""
        if parent is None:
            return page_link(self.request, self.page_path, offset=offset)
        if self.column_above is None:
            above = [] if self.window is None else first_path(self.connection, self.hierarchy, self.window)[:-1]
            iris = node_iris(self.connection, above)
            self.column_above = [iris[each] for each in above]
        opened = [*self.column_above, *path][:MAX_OPEN]
        return page_link(self.request, self.page_path, opened, children_of=parent.link.iri, offset=offset)


def page_link(
    request: Request, page_path: str, opened: Sequence[str] = (), *, children_of: str | None = None, offset: int = 0
) -> str:
    """Return the hierarchy column's link to the tree page showing a page of a node's children, or of the roots.

    Args:
        request: The request.
        page_path: The tree page's path, from the app's root.
        opened: The open nodes' IRIs.
        children_of: The IRI of the node; None for the roots.
        offset: How many of its children, or of the roots, come before those shown.
    """
    params = [(OPEN_PARAM, iri) for iri in opened]
    if offset and children_of is not None:
        params.append((CHILDREN_OF_PARAM, children_of))
    if offset:
        params.append((OFFSET_PARAM, str(offset)))
    return href(request, with_query(page_path, params))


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
) -> str:
    """Return the URL of a node's children's fragment, or the roots', from an offset.

    Args:
        request: The request.
        page_path: The tree page's path, from the app's root.
        node: The node; None for the roots.
        element_id: Its element id, or for the roots, their ids' prefix.
        offset: How many of its children, or of the roots, come before those shown.
        before: In the hierarchy column, the offset of the page after the one shown, instead (`BEFORE_PARAM`).
        siblings_of: In the hierarchy column, the IRI of the node whose page of siblings it shows (`SIBLINGS_PARAM`).
        show: On a tree page, the IRI of the node to mark (`SHOW_PARAM`).
    """
    params = [*([(NODE_PARAM, node.link.iri)] if node is not None else []), (AT_PARAM, element_id)]
    if offset:
        params.append((OFFSET_PARAM, str(offset)))
    if before:
        params.append((BEFORE_PARAM, str(before)))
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
    """Return the nodes to open to show a node, along first parents, and its element id then.

    At most `MAX_OPEN` nodes, in lists of at most about `MAX_CHILDREN_READ` in all: past either, the id is that of the
    last node they show on the way. It's None if the node's path has no root (`first_path`).
    """
    path = first_path(connection, hierarchy, node)
    sizes = count_children(connection, hierarchy, path)
    above: list[int] = []
    element_id, read = ROOT_ID, count_roots(connection, hierarchy)
    for each in path:
        index = child_index(connection, hierarchy, above[-1] if above else None, each)
        if index is None:
            return [], None
        element_id = f"{element_id}-{index}"
        read += sizes[each]
        if each == node or len(above) == MAX_OPEN or read > MAX_CHILDREN_READ:
            break
        above.append(each)
    return above, element_id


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
    above: list[tuple[int, str]],
) -> ShownList:
    """Return the first page of a node's children, closed, as the hierarchy column shows them.

    Args:
        request: The request.
        connection: The derived database.
        tree: The node's tree page.
        parent: The node.
        parent_id: Its element id, from which its children's follow.
        above: The nodes above it, along its first parents, and the node, by id and IRI. Without JS, the link after
            the page loads the tree page with them open, showing the next page.
    """
    page_path = tree_path(request.app.state.settings.reserved_prefix, tree)
    query = _Query([], node=parent.link.iri, at=parent_id)
    column_above = [iri for _, iri in above[:-1]]
    builder = _Builder(
        request,
        connection,
        tree.hierarchy,
        page_path,
        query,
        set(),
        parent.id,
        column=True,
        column_above=column_above,
    )
    return builder.build(parent, parent_id, 0)


def _script_data(builder: _Builder) -> dict[str, str | int | None]:
    """Return what `static/tree.js` needs to give a tree page its address, by the tree's `data-` attributes."""
    return {
        "show": builder.show_iri,
        "place": builder.place,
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
        target = query.children_of if query.at is None else query.node
        wanted = [
            *query.open,
            *query.closed,
            *([] if target is None else [target]),
            *([] if query.siblings_of is None else [query.siblings_of]),
            *([] if query.show is None else [query.show]),
        ]
        ids = node_ids(connection, hierarchy, wanted)
        if target is not None and target not in ids:
            return None
        window = None if target is None else ids[target]
        offset, current = query.offset or max(query.before - CHILD_PAGE, 0), None
        if query.siblings_of is not None:
            current = ids.get(query.siblings_of)
            index = None if current is None else child_index(connection, hierarchy, window, current)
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
        place = query.place
        if show is not None and not query.explicit and query.at is None:
            named, place = _path_to(connection, hierarchy, show)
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
            window,
            opening,
            column=column,
            current=current,
            defaults=defaults,
            show=show,
            show_iri=show_iri,
            target=place,
        )
        parent = None if window is None else read_node(connection, hierarchy, window, prefix, link_root(request.scope))
        if query.offset or query.before:  # checked before any page is read
            total = count_roots(connection, hierarchy) if parent is None else parent.children
            if query.offset >= total or query.before > total:
                return None
        most = 0
        if query.at is not None:
            shown = builder.build(parent, query.at, offset)
        else:
            # A window on a node that isn't shown open is ignored, e.g. once a link has closed it or its parent.
            shown = builder.page(place, 0 if window is not None else query.offset)
            most = most_descendants(connection, hierarchy)  # the page's alone: a fragment's nodes go in its tree
        return shown, builder, most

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

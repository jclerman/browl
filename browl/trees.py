"""The tree pages, `tree/{hierarchy}`, and their htmx fragments (U-7–U-9, U-17; DESIGN.md §2.9 "Tree pages")."""

import asyncio
import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from functools import partial

from fastapi import APIRouter, Request
from fastapi.responses import Response

from browl.derived import PROPERTY_TYPES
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
from browl.property_usages import PropertyUsages, read_property_usages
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
offset, which it goes before."""

SHOW_PARAM = "show"
"""The query parameter that names the node a tree page shows and marks, by IRI. Alone, it opens the node's ancestors,
along first parents; with any of `open=`, `closed=` or `place=`, those say what's open. The lists of those ancestors,
alone, are cut around the path to it (`_Builder.part`), so a fragment has it too."""

SHOWN_ID = "shown"
"""The element id in the node `show=` names, once a page, which links to it end in, so the page scrolls to it."""

PLACE_PARAM = "place"
"""The query parameter that gives the element id of a node a tree page shows: each list down to it shows the page of
nodes that holds the next on the way, before other lists have room (`_Builder.follow`). The last counts most, as a
paging button's comes after its form's (`TreeForm`); the one before it shows too where it can. Others are ignored."""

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
"""About the most nodes the lists down to the entity `show=` names show in all: its own list's page, and the lists of
its ancestors, cut to what's left, but to at least `MIN_PATH_ROWS` each."""

MAX_PATH_SIBLINGS = 50
"""The most nodes each list of a shown entity's ancestors has, around the path; more of their siblings say little."""

CUT_PAGE = 50
"""How many nodes a control of a list cut around the path to an entity adds, in place of a `CHILD_PAGE`."""

MIN_PATH_ROWS = 10
"""The fewest nodes each list of a shown entity's ancestors is cut to, so some neighbors show however deep it is."""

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
        step: How many nodes each of its controls shows, if there are as many: `CUT_PAGE` in a list cut around
            the path to an entity.
    """

    page: ChildPage
    nodes: "Sequence[ShownNode | Elided]"
    previous: str | TreeButton | None = None
    more: str | TreeButton | None = None
    more_load: str | None = None
    siblings: "Siblings | None" = None
    previous_load: str | None = None
    step: int = CHILD_PAGE

    @property
    def previous_count(self) -> int:
        """Return how many nodes before it the control before it shows."""
        return min(self.page.offset, self.step)

    @property
    def next_count(self) -> int:
        """Return how many nodes after it the control after it shows."""
        return min(self.page.total - self.page.end, self.step)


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


def shown_nodes(shown: ShownList) -> Iterator[ShownNode]:
    """Yield every node a tree shows, references included, in no particular order."""
    lists = [shown]
    while lists:
        for each in lists.pop().nodes:
            if isinstance(each, ShownNode):
                yield each
            if each.children is not None:
                lists.append(each.children)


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
        show: The IRI of the node to mark, and for a page with no `explicit` state, to show; None for none.
        places: The element ids of the nodes the page shows, the last two the URL gives, each once; none for the first
            pages.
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


def _read_query(request: Request) -> _Query | None:
    """Return what a tree page's URL asks for; None if it repeats a parameter, or gives one that isn't valid."""
    names = (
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
    offset = single[OFFSET_PARAM]
    node, at, siblings_of = single[NODE_PARAM], single[AT_PARAM], single[SIBLINGS_PARAM]
    show, places = single[SHOW_PARAM], request.query_params.getlist(PLACE_PARAM)
    places = list(dict.fromkeys(places[-2:]))
    number, before = read_offset(offset), read_offset(single[BEFORE_PARAM])
    if number is None or before is None:
        return None
    if siblings_of is not None and before:
        return None
    if (siblings_of is not None or before) and (at is None or offset is not None):
        return None  # a fragment's, which give the page by these, not by its offset
    if siblings_of is not None and at is not None and not is_column_id(at):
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
    return _Query(opened, opening, closed, number, node, at, siblings_of, before, show, places, explicit)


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
    """Return the most nodes each list of an entity's ancestors may show, given how many lists lead to the entity.

    Those lists include its own, which has room for a whole page (`MAX_PATH_ROWS`).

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
    if index >= end:
        steps = (index - end) // CUT_PAGE + 1
        last = min(total, end + steps * CUT_PAGE)
        first = start if last - start <= CHILD_PAGE else end + steps * CUT_PAGE - CHILD_PAGE
    elif index < start:
        steps = (start - index - 1) // CUT_PAGE + 1
        first = max(0, start - steps * CUT_PAGE)
        last = end if end - first <= CHILD_PAGE else start - steps * CUT_PAGE + CHILD_PAGE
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
        opening: The node a button opens, and those above it, by id, which have twice the room of others; none if none.
        shown: How many nodes have been shown so far.
        read: How many children, or roots, the reads so far have sorted (`MAX_CHILDREN_READ`).
        opened: The IRIs of the nodes shown open, by id, in tree order.
        column: Whether the nodes are the hierarchy column's (`is_column_id`), whose links name no open nodes.
        current: In the hierarchy column, the node of the page's entity, shown open and marked.
        defaults: The nodes open by default (`open_by_default`), which the page's form doesn't name.
        show: The node to mark, by id; None for none. `show_iri` is its IRI, as the URL gives it, which the form
            repeats.
        entity: That node's element id, below its first parents (`_path_to`), or that of the last node on the way that a
            page can show; None for none. The lists of its ancestors, alone, are cut (`part`).
        places: The places the form gives (`PLACE_PARAM`), once the page is built.
        marked: The element ids of the marked nodes shown so far, in order.
        target: The one of them the page scrolls to; None in a fragment.
        path: The parts shown of the lists down to the page's places and entity, by their node's element id (`follow`).
    """

    request: Request
    connection: sqlite3.Connection
    hierarchy: EntityType
    page_path: str
    query: _Query
    open_ids: set[int]
    opening: frozenset[int] = frozenset()
    shown: int = 0
    read: int = 0
    opened: dict[int, str] = field(default_factory=dict)
    column: bool = False
    current: int | None = None
    defaults: frozenset[int] = frozenset()
    show: int | None = None
    show_iri: str | None = None
    entity: str | None = None
    places: list[str] = field(default_factory=list)
    marked: list[str] = field(default_factory=list)
    target: str | None = None
    path: dict[str, ChildPage] = field(default_factory=dict)
    _pages: dict[tuple[int | None, int, int], ChildPage] = field(default_factory=dict)

    def page(self, places: Sequence[str]) -> ShownList:
        """Return the roots as shown, the open nodes among them opened, with some places among them, the last first."""
        followed = [self.follow(place) for place in reversed(places)]
        if self.entity is not None:
            self.follow(self.entity)
        shown = self.build(None, ROOT_ID)
        # With no room left, a place is kept too, so that its lists go on having room before others.
        reached = [place for place, needed in reversed(followed) if needed or not self._has_room()]
        self.places = [place for place in dict.fromkeys(reached) if place != ROOT_ID]
        return shown

    def build(self, parent: TreeNode | None, parent_id: str, part: tuple[int, int] | None = None) -> ShownList:
        """Return some of a node's children, or of the roots, as shown, with the open nodes among them opened.

        Args:
            parent: The node; None for the roots.
            parent_id: Its element id, from which its children's follow.
            part: The offset and length of the part of the list to show; None for what a page shows (`part`).
        """
        shown = self._lay_out(parent, parent_id, part)
        if self.query.at is None and self.marked:
            self.target = self.entity if self.entity in self.marked else self.marked[0]
        return self._linked(shown, parent, parent_id)

    def fragment(self, parent: TreeNode | None, parent_id: str, index: int | None = None) -> ShownList:
        """Return the part of a node's children, or of the roots, that a fragment's URL asks for, as shown.

        Args:
            parent: The node; None for the roots.
            parent_id: Its element id.
            index: In the hierarchy column, the index of the page's entity among them, to show its page.
        """
        total, step = self.total(parent), self.step(parent_id)
        if self.query.before:
            start = max(0, self.query.before - step)
            part = start, self.query.before - start
        elif self.query.offset:
            part = self.query.offset, min(step, total - self.query.offset)
        else:
            part = self.part(parent_id, total, index)
        return self.build(parent, parent_id, part)

    def form(self) -> TreeForm:
        """Return the page's form, once it's built."""
        inputs = [(OPEN_PARAM, iri) for node, iri in self.opened.items() if node not in self.defaults]
        if self.show_iri is not None:
            inputs.append((SHOW_PARAM, self.show_iri))
        inputs += [(PLACE_PARAM, place) for place in self.places]
        return TreeForm(href(self.request, self.page_path), inputs)

    def total(self, parent: TreeNode | None) -> int:
        """Return how many children a node has, or how many roots there are."""
        return count_roots(self.connection, self.hierarchy) if parent is None else parent.children

    def _toward_entity(self, parent_id: str) -> tuple[int | None, bool]:
        """Return the index of the node on the way to the entity in a node's list, and whether the list is cut.

        It's cut if that node is an ancestor of the entity. The index is None if the entity isn't below the list's node.
        """
        if self.entity is None or not self.entity.startswith(f"{parent_id}-"):
            return None, False
        index, _, below = self.entity.removeprefix(f"{parent_id}-").partition("-")
        return int(index), below != ""

    def step(self, parent_id: str) -> int:
        """Return how many nodes a control of a node's list, or of the roots, adds."""
        return CUT_PAGE if self._toward_entity(parent_id)[1] else CHILD_PAGE

    def part(self, parent_id: str, total: int, index: int | None = None) -> tuple[int, int]:
        """Return the offset and length of the part a page shows of a node's list, or of the roots.

        It's the page that holds the node at an index, by default the entity, if it's in the list, or the first node.
        But a list of the entity's ancestors' is cut around the path (`_path_width`), and extended to the index
        (`_extended`), so it shows both if they're near enough.

        Args:
            parent_id: The list's node's element id.
            total: How many nodes the list has.
            index: The index; None for the default.
        """
        toward, is_cut = self._toward_entity(parent_id)
        if toward is not None and toward >= total:  # a fragment's `at=` that isn't its node's
            toward, is_cut = None, False
        if is_cut and toward is not None and self.entity is not None:
            start, length = _around(toward, total, _path_width(len(_indices(self.entity))))
            return (start, length) if index is None else _extended(start, start + length, index, total)
        return _around(index if index is not None else toward or 0, total, CHILD_PAGE)

    def follow(self, element_id: str) -> tuple[str, bool]:
        """Read the lists down to a node, while those above it are open, before any others, so they have room.

        A list that another node was followed through before stays as it is, so this one isn't reached if it isn't in
        it. Nor is it past `MAX_SHOWN` nodes in all, but for the lists down to the entity, which are few enough by
        themselves. From an index past its list's end, e.g. after a new load, lists show what they do by default.

        Args:
            element_id: The node's element id.

        Returns:
            The element id of the last node reached on the way, and whether a list shows it only as it was followed.
        """
        parent, parent_id, needed = None, ROOT_ID, False
        for index in _indices(element_id):
            total = self.total(parent)
            if index >= total:
                break
            page = self.path.get(parent_id)
            if page is None:
                if self.shown >= MAX_SHOWN and self._toward_entity(parent_id)[0] is None:
                    break
                part = self.part(parent_id, total, index)
                needed = needed or part != self.part(parent_id, total)
                page = self.path[parent_id] = self.children(parent, *part)
                self.shown += len(page.nodes)
            elif not page.offset <= index < page.end:
                break
            parent, parent_id = page.nodes[index - page.offset], f"{parent_id}-{index}"
            if not parent.children or parent.id not in self.open_ids or self.read >= MAX_CHILDREN_READ:
                break
        return parent_id, needed

    def children(self, parent: TreeNode | None, offset: int, limit: int) -> ChildPage:
        """Return some of a node's children, or of the roots; read once each."""
        key = (None if parent is None else parent.id, offset, limit)
        if key not in self._pages:
            prefix: str = self.request.app.state.settings.reserved_prefix
            root = link_root(self.request.scope)
            self._pages[key] = read_children(self.connection, self.hierarchy, parent, prefix, root, offset, limit)
            self.read += self._pages[key].total
        return self._pages[key]

    def _lay_out(self, parent: TreeNode | None, parent_id: str, part: tuple[int, int] | None = None) -> ShownList:
        """Return some of a node's children, or of the roots, with the open nodes among them opened, without links."""
        page = self.path.get(parent_id)
        if page is None:
            page = self.children(parent, *(part or self.part(parent_id, self.total(parent))))
            self.shown += len(page.nodes)
        nodes = []
        for index, node in enumerate(page.nodes, start=page.offset):
            element_id = f"{parent_id}-{index}"
            marked = node.id == self.show
            if marked:
                self.marked.append(element_id)
            children = None
            is_open = node.children > 0 and node.id in self.open_ids
            if is_open and (element_id in self.path or self._has_room(2 if node.id in self.opening else 1)):
                self.opened.setdefault(node.id, node.link.iri)
                children = self._lay_out(node, element_id)
            nodes.append(ShownNode(node, element_id, None, None, children, marked=marked))
        return ShownList(page, nodes, step=self.step(parent_id))

    def _has_room(self, times: int = 1) -> bool:
        """Return whether the page has room for another open node's children, given how many times the limits it has.

        The limits are `MAX_SHOWN` and `MAX_CHILDREN_READ`.
        """
        return self.shown < times * MAX_SHOWN and self.read < times * MAX_CHILDREN_READ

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
        page, linked = shown.page, replace(shown, nodes=nodes)
        fragment = partial(fragment_link, self.request, self.page_path, parent, parent_id, show=self.show_iri)
        previous = previous_load = more = more_load = None
        has_previous, has_more = self._has_pages(page)
        if has_previous:
            start = page.offset - linked.previous_count
            previous = self._page_control(parent, parent_id, start, None if parent is None else parent_id)
            previous_load = fragment(before=page.offset)
        if has_more:
            # A cut list is extended as far as its place, so that's the last node the control shows.
            index = page.end + linked.next_count - 1 if linked.step == CUT_PAGE else page.end
            more = self._page_control(parent, parent_id, index, f"{parent_id}-{page.end}")
            more_load = fragment(page.end)
        return replace(linked, previous=previous, more=more, more_load=more_load, previous_load=previous_load)

    def _page_control(
        self, parent: TreeNode | None, parent_id: str, index: int, anchor: str | None
    ) -> str | TreeButton:
        """Return what loads, without JS, the tree page showing one of a node's children, or of the roots, by index.

        It's a link in the hierarchy column (`_column_page`), and on a tree page, a button that scrolls to the anchor.
        """
        if self.column:
            return self._column_page(parent, index)
        return self._button(PLACE_PARAM, f"{parent_id}-{index}", anchor)

    def _has_pages(self, page: ChildPage) -> tuple[bool, bool]:
        """Return whether a page shows controls for the page before it, and the one after.

        A fragment that adds a page goes after the page before it (`offset=`), or before the one after it (`before=`).
        """
        return page.offset > 0 and not self.query.offset, page.end < page.total and not self.query.before

    def _button(self, name: str, value: str, anchor: str | None) -> TreeButton:
        """Return a button that loads the page with one parameter more, scrolled to an element; None for the top."""
        return TreeButton(name, value, href(self.request, self.page_path, anchor))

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
    return builder.build(parent, parent_id)


def _bars(shown: ShownList, most: int, usages: PropertyUsages | None) -> tuple[list[str], list[str]]:
    """Return the statistics a tree page's "Bars" box has chips for, and those it has columns for, each in order.

    With no chips, the page has no box, and with no columns, no handle (DESIGN.md §2.9 "Bars"). Usages have a chip even
    if they aren't ready, as the note that says so shows only while it's on.

    Args:
        shown: The page's roots.
        most: The most descendants of any node in the hierarchy.
        usages: Its nodes' usage counts, or why there are none; None if it isn't a property tree.
    """
    chips = []
    if most:
        chips.append("descendants")
    if usages is not None and shown.page.total:
        chips.append("usages")
    ready = usages is not None and usages.state == "ready"
    return chips, [name for name in chips if name != "usages" or ready]


def _script_data(builder: _Builder) -> dict[str, str | int | None]:
    """Return what `static/tree.js` needs to give a tree page its address, by the tree's `data-` attributes."""
    return {
        "show": builder.show_iri,
        "places": json.dumps(builder.places),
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
    state = await request.app.state.jobs.current()

    def build(connection: sqlite3.Connection) -> tuple[ShownList, _Builder, int, list[int]] | None:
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
        current = index = None
        if query.siblings_of is not None:
            current = ids.get(query.siblings_of)
            index = None if current is None else child_index(connection, hierarchy, node, current)
            if current is None or index is None:
                return None
        named = list(dict.fromkeys(ids[iri] for iri in query.open if iri in ids))
        opening = None if query.opening is None else ids.get(query.opening)
        leading = frozenset() if opening is None else frozenset(read_ancestors(connection, hierarchy, opening))
        if opening is not None and len(named) > MAX_OPEN:  # in place of the last that isn't above it, if there's one
            named.remove(next((node for node in reversed(named) if node not in leading), opening))
        show = None if query.show is None else ids.get(query.show)
        show_iri = None if show is None else query.show
        column = query.at is not None and is_column_id(query.at)
        path, entity = ([], None) if show is None or column else _path_to(connection, hierarchy, show)
        if show is not None and not query.explicit and query.at is None:
            named = path[:-1]  # those above it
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
            leading,
            column=column,
            current=current,
            defaults=defaults,
            show=show,
            show_iri=show_iri,
            entity=entity,
        )
        if query.at is None:
            # The most is the page's alone: a fragment's nodes go in its tree.
            most = most_descendants(connection, hierarchy)
            page = builder.page(query.places)
            return page, builder, most, [each.node.id for each in shown_nodes(page)]
        parent = None if node is None else read_node(connection, hierarchy, node, prefix, link_root(request.scope))
        if query.offset or query.before:  # checked before any page is read
            total = builder.total(parent)
            if query.offset >= total or query.before > total:
                return None
        fragment = builder.fragment(parent, query.at, index)
        return fragment, builder, 0, [each.node.id for each in shown_nodes(fragment)]

    built = await read_derived(request, build, state)
    if built is None:
        return not_found(request)
    shown, builder, most, counted = built
    usages = None
    if hierarchy in PROPERTY_TYPES:
        most_in = hierarchy if query.at is None else None  # a fragment's bars are on its tree's scale
        usages = await read_property_usages(request, state, counted, most_in)
    # Rendered in the thread pool, as a page of `MAX_SHOWN` nodes takes about 100 ms.
    if query.at is not None:
        context: dict[str, object] = {"list": shown, "usages": usages}
        return await asyncio.to_thread(
            templates.TemplateResponse, request, "tree_fragment.html", context, headers=PANEL_HEADERS
        )
    headers = PANEL_HEADERS if request.url.query else None  # the tree as it opens is at the plain URL
    chips, columns = _bars(shown, most, usages)
    context = {
        "name": tree.label,
        "tree": shown,
        "form": builder.form(),
        "most": most,
        "usages": usages,
        "chips": chips,
        "columns": columns,
        "script_data": _script_data(builder),
    }
    return await asyncio.to_thread(templates.TemplateResponse, request, "tree.html", context, headers=headers)

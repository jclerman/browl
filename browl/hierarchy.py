"""Hierarchy nodes and their children (U-7–U-9), from the derived database's `edge`, `counts`, `root` and `equiv_group`.

A node is an entity of the hierarchy's type, or a group of equivalent classes, which its representative stands for
(DESIGN.md §2.5). Children and roots are read a page at a time, by display name, as a node can have tens of thousands
(NCBITaxon). The tree pages (`browl.trees`) and the hierarchy column (`browl.hierarchy_column`) build on this, and so
will the JSON API (P-33).
"""

import json
import logging
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import closing
from itertools import batched
from typing import NamedTuple

from pydantic import BaseModel, ConfigDict, NonNegativeInt

from browl.annotation_properties import BUILT_IN
from browl.caches import lru_cache
from browl.database_file import DatabaseFile
from browl.enums import EntityType
from browl.links import LOOKUP_BATCH, EntityLink, read_entity_links
from browl.precache.hierarchies import HIERARCHIES
from browl.rdf import IRI

logger = logging.getLogger(__name__)

CHILD_PAGE = 500
"""The most children, or roots, read and shown at a time; "Show more" reads the next page."""

MAX_GROUP_NAMES = 3
"""The most members of an equivalence group a node's label names, its representative included."""

MAX_ANCESTORS = 300
"""The most ancestors `read_ancestors` reads, nearest first; past it, the walk up stops."""

_ORDER = "coalesce(e.display_name, e.iri) COLLATE NOCASE, e.iri"
"""The order of a node's children, and of a group's members, as entities `e`: by display name, then IRI, so it's
total."""

_ANCESTORS = (
    "WITH RECURSIVE up(node) AS (SELECT value FROM json_each(?) UNION SELECT e.parent FROM up JOIN edge AS e"
    " ON e.hierarchy = ? AND e.child = up.node LIMIT ?)"
    " SELECT up.node, e.parent FROM up LEFT JOIN edge AS e ON e.hierarchy = ? AND e.child = up.node"
)
"""Some nodes, their ancestors, nearest first (`UNION` walks a queue, level by level, each node once), up to a limit,
and each one's parents, looked up by `edge_child`."""


class RootStatistics(NamedTuple):
    """What a hierarchy's roots say of the whole of it.

    Attributes:
        roots: How many roots it has.
        most_descendants: The most descendants a node of it has; 0 if it has no nodes.
    """

    roots: int
    most_descendants: int


class TreeNode(BaseModel):
    """A hierarchy node, as a tree shows it.

    Attributes:
        id: Its representative's `entity.id`, which stands for it in `edge` and `counts`.
        link: Its representative's link, labeled with its display name.
        equivalents: The other members of its equivalence group that its label names, by name (`MAX_GROUP_NAMES`),
            or all of them if read so (`read_nodes`); empty if it's no group.
        more_equivalents: How many other members its label doesn't name.
        children: How many immediate children it has (U-7).
        descendants: How many distinct descendants it has (U-8).
        individual: Whether it's a named individual beneath its types, in its hierarchy column (P-47), not a class;
            its label leads with a diamond.
        undeclared: Whether its representative is an undeclared annotation property (U-55), marked so.
        undeclared_equivalents: The IRIs of the `equivalents` that are undeclared annotation properties, each marked
            so: a declared member doesn't make its equivalents declared.
        curies: The CURIEs its label shows after names, by IRI: a built-in annotation property's, if the ontology
            names it otherwise, so its label can't pass for another property's (U-55). Only trees show them.
    """

    model_config = ConfigDict(frozen=True)

    id: int
    link: EntityLink
    equivalents: list[EntityLink] = []
    more_equivalents: NonNegativeInt = 0
    children: NonNegativeInt
    descendants: NonNegativeInt
    individual: bool = False
    undeclared: bool = False
    undeclared_equivalents: frozenset[IRI] = frozenset()
    curies: dict[str, str] = {}


class ChildPage(BaseModel):
    """A page of a node's children, or of a hierarchy's roots, by display name, or part of one.

    Pages start at multiples of `CHILD_PAGE`.

    Attributes:
        nodes: The page's nodes.
        offset: How many come before them.
        total: How many there are in all.
    """

    model_config = ConfigDict(frozen=True)

    nodes: list[TreeNode]
    offset: NonNegativeInt
    total: NonNegativeInt

    @property
    def end(self) -> int:
        """Return how many come before the next page."""
        return self.offset + len(self.nodes)


def node_ids(connection: sqlite3.Connection, hierarchy: EntityType, iris: Iterable[str]) -> dict[str, int]:
    """Return the node each IRI is in, by IRI: its group's representative's `entity.id`, or its own.

    An IRI with no entity of the hierarchy's type, or one in no hierarchy (`owl:Thing`, which has no `counts` row), is
    left out.
    """
    wanted = list(dict.fromkeys(iris))
    found: dict[str, int] = {}
    for batch in batched(wanted, LOOKUP_BATCH):
        rows = connection.execute(
            "SELECT e.iri, c.node FROM entity AS e LEFT JOIN equiv_group AS g ON g.entity = e.id"
            " JOIN counts AS c ON c.hierarchy = e.type AND c.node = coalesce(g.representative, e.id)"
            f" WHERE e.type = ? AND e.iri IN ({', '.join('?' * len(batch))})",
            (hierarchy, *batch),
        )
        found.update(rows)
    return found


def node_iris(connection: sqlite3.Connection, nodes: Iterable[int]) -> dict[int, IRI]:
    """Return the IRI of each node's representative, by its `entity.id` (`node_ids`)."""
    found: dict[int, IRI] = {}
    for batch in batched(dict.fromkeys(nodes), LOOKUP_BATCH):
        rows = connection.execute(f"SELECT id, iri FROM entity WHERE id IN ({', '.join('?' * len(batch))})", batch)
        found.update((node, IRI.trusted(iri)) for node, iri in rows)
    return found


def read_node(
    connection: sqlite3.Connection, hierarchy: EntityType, node: int, prefix: str, root: str
) -> TreeNode | None:
    """Return a node by its representative's `entity.id`; None if the hierarchy has no such node.

    Args:
        connection: The derived database.
        hierarchy: The hierarchy, by its entities' type.
        node: The node's representative (`node_ids`).
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).
    """
    nodes = read_nodes(connection, hierarchy, [node], prefix, root)
    return nodes[0] if nodes else None


def read_nodes(
    connection: sqlite3.Connection,
    hierarchy: EntityType,
    nodes: Iterable[int],
    prefix: str,
    root: str,
    group_names: int | None = MAX_GROUP_NAMES,
) -> list[TreeNode]:
    """Return nodes by their representatives' `entity.id`s, in a node's children's order; those not in it left out.

    Args:
        connection: The derived database.
        hierarchy: The hierarchy, by its entities' type.
        nodes: The nodes' representatives (`node_ids`).
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).
        group_names: The most members of an equivalence group a node names, its representative included; None for
            all, as the JSON API gives them (DESIGN.md §2.13).
    """
    rows = connection.execute(
        "SELECT c.node, e.iri, c.children, c.descendants, e.undeclared"
        " FROM counts AS c JOIN entity AS e ON e.id = c.node"
        f" WHERE c.hierarchy = ? AND c.node IN (SELECT value FROM json_each(?)) ORDER BY {_ORDER}",
        (hierarchy, json.dumps(list(dict.fromkeys(nodes)))),
    ).fetchall()
    return _nodes(connection, hierarchy, rows, prefix, root, group_names)


@lru_cache(maxsize=16)  # each hierarchy's, of the load served and the one before: 8
def root_statistics(file: DatabaseFile, hierarchy: EntityType) -> RootStatistics:
    """Return a hierarchy's `RootStatistics`, given the derived database's file, worked out once per load."""
    with closing(file.connect()) as connection:
        return _read_root_statistics(connection, hierarchy)


def _read_root_statistics(connection: sqlite3.Connection, hierarchy: EntityType) -> RootStatistics:
    """Read a hierarchy's `RootStatistics`.

    The most descendants are read from the roots alone, as a node's parent has more than it does, so no other can have
    the most: all of NCBITaxon's 2.7 M nodes would take 130 ms.
    """
    row = connection.execute(
        "SELECT count(*), coalesce(max(c.descendants), 0) FROM root AS r"
        " LEFT JOIN counts AS c ON c.hierarchy = r.hierarchy AND c.node = r.node WHERE r.hierarchy = ?",
        (hierarchy,),
    ).fetchone()
    return RootStatistics(*row)


def _root_statistics_of(connection: sqlite3.Connection, hierarchy: EntityType) -> RootStatistics:
    """Return a hierarchy's `root_statistics`, given a connection to the derived database."""
    try:
        file = DatabaseFile.of(connection)
    except FileNotFoundError:  # an older load's, deleted since the request opened it
        return _read_root_statistics(connection, hierarchy)
    return root_statistics(file, hierarchy)


def warm_up(connection: sqlite3.Connection) -> None:
    """Work out each hierarchy's `root_statistics`, before a page needs them; a failure is only logged."""
    for hierarchy in HIERARCHIES:
        try:
            _root_statistics_of(connection, hierarchy)
        except Exception:  # whatever it is, a page that needs them tries again
            logger.exception("Couldn't work out the statistics of the %s hierarchy", hierarchy)


def count_roots(connection: sqlite3.Connection, hierarchy: EntityType) -> int:
    """Return how many roots a hierarchy has (`root_statistics`)."""
    return _root_statistics_of(connection, hierarchy).roots


def count_children(connection: sqlite3.Connection, hierarchy: EntityType, nodes: Iterable[int]) -> dict[int, int]:
    """Return how many children each of some nodes has, by node."""
    rows = connection.execute(
        "SELECT node, children FROM counts WHERE hierarchy = ? AND node IN (SELECT value FROM json_each(?))",
        (hierarchy, json.dumps(list(nodes))),
    )
    return dict(rows)


def most_descendants(connection: sqlite3.Connection, hierarchy: EntityType) -> int:
    """Return the most descendants a node of a hierarchy has; 0 if it has no nodes (`root_statistics`)."""
    return _root_statistics_of(connection, hierarchy).most_descendants


def sole_root(connection: sqlite3.Connection, hierarchy: EntityType) -> int | None:
    """Return a hierarchy's root, by its representative's `entity.id`, if it has only one; else None."""
    rows = connection.execute("SELECT node FROM root WHERE hierarchy = ? LIMIT 2", (hierarchy,)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def read_children(
    connection: sqlite3.Connection,
    hierarchy: EntityType,
    parent: TreeNode | None,
    prefix: str,
    root: str,
    offset: int = 0,
    limit: int = CHILD_PAGE,
    group_names: int | None = MAX_GROUP_NAMES,
) -> ChildPage:
    """Return a page of a node's children, or of the hierarchy's roots, by display name, then IRI.

    Args:
        connection: The derived database.
        hierarchy: The hierarchy, by its entities' type.
        parent: The node; None for the roots.
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).
        offset: How many to skip.
        limit: The most to return.
        group_names: The most members of an equivalence group a node names (`read_nodes`); None for all.
    """
    total = count_roots(connection, hierarchy) if parent is None else parent.children
    source, where, params = _children(hierarchy, None if parent is None else parent.id)
    columns = "c.node, e.iri, c.children, c.descendants, e.undeclared"
    counts = "JOIN counts AS c ON c.hierarchy = r.hierarchy AND c.node = e.id"
    rows = connection.execute(
        f"SELECT {columns} FROM {source} {counts} WHERE {where} ORDER BY {_ORDER} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    nodes = _nodes(connection, hierarchy, rows, prefix, root, group_names)
    return ChildPage(nodes=nodes, offset=offset, total=total)


def _nodes(
    connection: sqlite3.Connection,
    hierarchy: EntityType,
    rows: list[tuple[int, str, int, int, int]],
    prefix: str,
    root: str,
    group_names: int | None,
) -> list[TreeNode]:
    """Return the nodes for rows of (representative, IRI, children, descendants, undeclared), with groups and links."""
    groups = _group_members(connection, [row[0] for row in rows], group_names)
    row_iris = [IRI.trusted(row[1]) for row in rows]
    iris = row_iris + [iri for members, _ in groups.values() for iri, _ in members]
    links = read_entity_links(connection, iris, prefix, root)
    curies = _built_in_curies(connection, iris) if hierarchy == EntityType.ANNOTATION_PROPERTY else {}
    nodes = []
    for (node, _, children, descendants, undeclared), iri in zip(rows, row_iris, strict=True):
        members, more = groups.get(node, ([], 0))
        equivalents = [links[member] for member, _ in members]
        nodes.append(
            TreeNode(
                id=node,
                link=links[iri],
                equivalents=equivalents,
                more_equivalents=more,
                children=children,
                descendants=descendants,
                undeclared=bool(undeclared),
                undeclared_equivalents=frozenset(member for member, flagged in members if flagged),
                curies={each: curies[each] for each in (iri, *(member for member, _ in members)) if each in curies},
            )
        )
    return nodes


def _built_in_curies(connection: sqlite3.Connection, iris: Iterable[str]) -> dict[str, str]:
    """Return the CURIEs of the built-in annotation properties among some IRIs, by IRI, but those that are names."""
    built_ins = set(BUILT_IN).intersection(iris)
    if not built_ins:
        return {}
    rows = connection.execute(
        "SELECT iri, curie FROM entity"
        f" WHERE type = ? AND iri IN ({', '.join('?' * len(built_ins))})"
        " AND curie IS NOT NULL AND display_name IS NOT curie",
        (EntityType.ANNOTATION_PROPERTY, *built_ins),
    )
    return dict(rows)


def _group_members(
    connection: sqlite3.Connection, nodes: list[int], names: int | None
) -> dict[int, tuple[list[tuple[IRI, bool]], int]]:
    """Return the other members of each node's equivalence group that its label names, by name, and how many more.

    Args:
        connection: The derived database.
        nodes: The nodes' representatives.
        names: The most members a label names, its representative included; None for all.

    Returns:
        For each node that's a group, by representative, its first `names - 1` other members, or all, each as its IRI
        and whether it's undeclared (`entity.undeclared`), and how many others there are beyond them.
    """
    groups: dict[int, tuple[list[tuple[IRI, bool]], int]] = {}
    capped = "" if names is None else " WHERE number < ?"
    for batch in batched(nodes, LOOKUP_BATCH):
        rows = connection.execute(
            "SELECT representative, iri, undeclared, size FROM (SELECT g.representative, e.iri, e.undeclared,"
            f"  row_number() OVER (PARTITION BY g.representative ORDER BY {_ORDER}) AS number,"
            "  count(*) OVER (PARTITION BY g.representative) AS size"
            "  FROM equiv_group AS g JOIN entity AS e ON e.id = g.entity"
            f"  WHERE g.representative IN ({', '.join('?' * len(batch))}) AND g.entity != g.representative)"
            f"{capped} ORDER BY representative, number",
            batch if names is None else (*batch, names),
        )
        for node, iri, undeclared, size in rows:
            members, _ = groups.setdefault(node, ([], 0))
            members.append((IRI.trusted(iri), bool(undeclared)))
            groups[node] = (members, size - len(members))
    return groups


def child_index(connection: sqlite3.Connection, hierarchy: EntityType, parent: int | None, node: int) -> int | None:
    """Return a node's index among a node's children, or the hierarchy's roots, in their order; None if it isn't one.

    It sorts them as `read_children` does, so the index is the node's place on its pages.

    Args:
        connection: The derived database.
        hierarchy: The hierarchy, by its entities' type.
        parent: The parent node; None for the roots.
        node: The node.
    """
    source, where, params = _children(hierarchy, parent)
    found = connection.execute(
        f"SELECT place FROM (SELECT e.id, row_number() OVER (ORDER BY {_ORDER}) - 1 AS place"
        f" FROM {source} WHERE {where}) WHERE id = ?",
        (*params, node),
    ).fetchone()
    return None if found is None else int(found[0])


def page_offset(index: int) -> int:
    """Return the offset of the page of children, or roots, that holds the one at an index.

    Examples:
        >>> page_offset(0), page_offset(499), page_offset(1249)
        (0, 0, 1000)
    """
    return index - index % CHILD_PAGE


def first_path(connection: sqlite3.Connection, hierarchy: EntityType, node: int) -> list[int]:
    """Return the nodes from a root down to a node, along first parents by display name, the node last.

    The hierarchy column draws a node under its first parent (`browl.hierarchy_column`). Past `MAX_ANCESTORS`, the
    nodes above are left out, so the path starts below its root.
    """
    path = [node]
    while len(path) <= MAX_ANCESTORS:
        row = connection.execute(
            "SELECT r.parent FROM edge AS r JOIN entity AS e ON e.id = r.parent"
            f" WHERE r.hierarchy = ? AND r.child = ? ORDER BY {_ORDER} LIMIT 1",
            (hierarchy, path[-1]),
        ).fetchone()
        if row is None:
            break
        path.append(row[0])
    return path[::-1]


def read_ancestors(connection: sqlite3.Connection, hierarchy: EntityType, node: int) -> dict[int, list[int]]:
    """Return a node's and each of its ancestors' parents, by node, in one query.

    Past `MAX_ANCESTORS`, the nearest are kept, level by level, and a parent beyond them is left out, so an ancestor
    whose parents all are has none.
    """
    return read_ancestors_of(connection, hierarchy, [node], MAX_ANCESTORS + 1)


def read_ancestors_of(
    connection: sqlite3.Connection, hierarchy: EntityType, nodes: Sequence[int], limit: int
) -> dict[int, list[int]]:
    """Return some nodes' and each of their ancestors' parents, by node, in one query, at most `limit` nodes in all.

    The nodes come first, then their ancestors, nearest first, level by level; a parent beyond the limit is left out,
    so an ancestor whose parents all are has none.
    """
    parents: dict[int, list[int]] = {}
    for child, parent in connection.execute(_ANCESTORS, (json.dumps(list(nodes)), hierarchy, limit, hierarchy)):
        above = parents.setdefault(child, [])
        if parent is not None:
            above.append(parent)
    return {child: [each for each in above if each in parents] for child, above in parents.items()}


def _children(hierarchy: EntityType, parent: int | None) -> tuple[str, str, list[str | int]]:
    """Return the source and condition of a node's children, or of the roots, each an entity `e`, and the parameters."""
    if parent is None:
        return "root AS r JOIN entity AS e ON e.id = r.node", "r.hierarchy = ?", [hierarchy]
    return "edge AS r JOIN entity AS e ON e.id = r.child", "r.hierarchy = ? AND r.parent = ?", [hierarchy, parent]

"""The usage counts the property trees show beside each property (P-74; DESIGN.md §2.9 "Usage counts").

They come from the usage table alone (`browl.usage_tables`), in one read for all of a page's or fragment's nodes, and
never from Fuseki. Nothing else a page shows depends on them: `read_property_usages` neither waits for the table's build
nor raises, but says why there are none, which the page notes.
"""

import functools
import json
import logging
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from fastapi import Request

from browl.derived import ready_generation
from browl.enums import EntityType
from browl.jobs import JobState
from browl.pages import read_derived
from browl.usage_tables import TableNotReadyError, TableState, TableStuckError, UsageTables

logger = logging.getLogger(__name__)

READ_TIMEOUT_S = 1.0
"""The longest a page waits for its counts, which take milliseconds; past it, e.g. if the disk is stuck, it has none,
and other pages don't wait until that read ends."""

_KEYS = (
    "WITH node (id) AS MATERIALIZED (SELECT value FROM json_each(?)),"
    " member (node, entity) AS (SELECT id, id FROM node UNION SELECT g.representative, g.entity"
    "  FROM node CROSS JOIN equiv_group AS g ON g.representative = node.id)"
    " SELECT m.node, min(pun.id) FROM member AS m CROSS JOIN entity AS e ON e.id = m.entity"
    " CROSS JOIN entity AS pun ON pun.iri = e.iri GROUP BY m.node, m.entity"
)
"""Each node's members, itself included, by the `entity.id` the usage table has their IRIs' usages under: their first.
`CROSS JOIN` keeps SQLite to this order, each join a lookup by key or index."""

_COUNTS = "SELECT entity, count, property_axioms FROM usage_count WHERE entity IN (SELECT value FROM json_each(?))"


@dataclass(frozen=True)
class NodeUsages:
    """A property node's usages.

    Attributes:
        count: How many it has that aren't property axioms, which its tree shows: at least 1. An equivalence group's is
            its members' sum.
        property_axioms: How many property axioms that leaves out.
        properties: How many properties the node stands for: an equivalence group's members, else 1.
    """

    count: int
    property_axioms: int
    properties: int = 1


@dataclass(frozen=True)
class PropertyUsages:
    """The usage counts of some property nodes.

    Attributes:
        state: Whether they could be read, or if not, why; `failed` for any failure.
        nodes: Each node's usages, by its representative's `entity.id`; one with none to show is left out.
        most: The largest count of any node in the hierarchy asked about, shown or not; 0 if none has any, or none was
            asked about.
    """

    state: TableState
    nodes: Mapping[int, NodeUsages] = field(default_factory=dict)
    most: int = 0


def table_state(request: Request, state: JobState) -> TableState:
    """Return the state of the usage table of the job state's ready generation, as this process knows it."""
    tables: UsageTables = request.app.state.usage_tables
    return tables.state(ready_generation(state))


async def read_property_usages(
    request: Request, state: JobState, nodes: Iterable[int], most_in: EntityType | None = None
) -> PropertyUsages:
    """Return some property nodes' usage counts, from the usage table of the job state's ready generation.

    A failure is logged, but not a table that isn't ready, nor what the log says already: that the table can't be read
    (`UsageTables.set_unreadable`), or that a read is stuck, for which no other waits (`UsageTables.in_time`).

    Args:
        request: The request.
        state: The job state the nodes were read with.
        nodes: The nodes, by their representatives' `entity.id`s, of any property hierarchies.
        most_in: The property hierarchy whose largest count to return too (`PropertyUsages.most`); None for none.
    """
    try:
        tables: UsageTables = request.app.state.usage_tables
        read = functools.partial(_read, request, state, json.dumps(list(nodes)), most_in)
        return await tables.in_time(ready_generation(state), read, READ_TIMEOUT_S)
    except TableStuckError:
        return PropertyUsages("failed")
    except Exception:  # whatever it is, the page shows all but the counts
        logger.exception("Couldn't read the property trees' usage counts")
        return PropertyUsages("failed")


async def _read(request: Request, state: JobState, nodes: str, most_in: EntityType | None) -> PropertyUsages:
    """Return some property nodes' usage counts, given as a JSON list, and record whether the table could be read."""
    tables: UsageTables = request.app.state.usage_tables
    generation = ready_generation(state)
    members = await read_derived(request, lambda connection: _read_members(connection, nodes), state)

    def read(connection: sqlite3.Connection) -> tuple[dict[int, NodeUsages], int]:
        most = 0 if most_in is None else tables.most_usages(generation, most_in)
        return _read_nodes(connection, members), most

    known = tables.state(generation)  # before the read, as the build can end meanwhile
    try:
        found, most = await tables.read(generation, read)
    except TableNotReadyError as error:
        if known != "ready":
            return PropertyUsages(known)
        tables.set_unreadable(generation, error)
        return PropertyUsages("failed")
    except (sqlite3.Error, OSError) as error:
        tables.set_unreadable(generation, error)
        return PropertyUsages("failed")
    if members:  # else it read nothing of the table
        await tables.set_readable(generation)
    return PropertyUsages("ready", found, most)


def _read_members(connection: sqlite3.Connection, nodes: str) -> dict[int, list[int]]:
    """Return each node's members' keys in the usage table (`_KEYS`), by node, given the nodes as a JSON list."""
    members: dict[int, list[int]] = {}
    for node, key in connection.execute(_KEYS, (nodes,)):
        members.setdefault(node, []).append(key)
    return members


def _read_nodes(connection: sqlite3.Connection, members: Mapping[int, list[int]]) -> dict[int, NodeUsages]:
    """Return the usages of each node that has any to show, from the usage table, given its members' keys."""
    wanted = json.dumps([key for keys in members.values() for key in keys])
    counts = {key: (count, axioms) for key, count, axioms in connection.execute(_COUNTS, (wanted,))}
    nodes = {}
    for node, keys in members.items():
        found = [counts[key] for key in keys if key in counts]  # one with no usages has no row
        axioms = sum(each for _, each in found)
        if shown := sum(count for count, _ in found) - axioms:
            nodes[node] = NodeUsages(shown, axioms, len(keys))
    return nodes

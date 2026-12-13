"""A graph's weakly and strongly connected components, for grouping a hierarchy's nodes (DESIGN.md §2.5).

In NumPy rather than SciPy, to keep SciPy out of the app's image (#266).
"""

from array import array

import numpy as np
import numpy.typing as npt

Edges = npt.NDArray[np.int64]
"""Edges between node numbers, as an array of shape (n, 2): a row is (source, target)."""

Labels = npt.NDArray[np.int64]
"""Each node's component's lowest node number, by node number."""

_STALL = 100
"""Trimming rounds stop, for frontier peeling, once a round removes under 1 in this many of the edges left: on a deep
chain each round removes only its ends, and a round costs far more than a level of peeling."""


def weakly_connected(count: int, edges: Edges) -> Labels:
    """Find a graph's weakly connected components, by union-find over arrays.

    Each round hooks the higher root of each edge whose ends have different roots under the lower one, then follows
    pointers until every node points at its root. A root is always its component's lowest node so far.

    Args:
        count: How many nodes there are, numbered from 0.
        edges: The edges; their direction, duplicates and self-loops don't matter.

    Returns:
        Each node's component's lowest number: the node's own number if it's alone.

    >>> weakly_connected(5, np.array([[3, 1], [4, 3]])).tolist()
    [0, 1, 2, 1, 1]
    """
    labels = np.arange(count, dtype=np.int64)
    sources, targets = edges[:, 0], edges[:, 1]
    while len(sources):
        source_roots, target_roots = labels[sources], labels[targets]
        unsettled = source_roots != target_roots
        if not unsettled.any():
            break
        sources, targets = sources[unsettled], targets[unsettled]
        source_roots, target_roots = source_roots[unsettled], target_roots[unsettled]
        np.minimum.at(labels, np.maximum(source_roots, target_roots), np.minimum(source_roots, target_roots))
        while True:
            jumped = labels[labels]
            if np.array_equal(jumped, labels):
                break
            labels = jumped
    return labels


def strongly_connected(count: int, edges: Edges) -> Labels:
    """Find a graph's strongly connected components.

    Nodes on no cycle are removed first, since in a hierarchy that's nearly all of them: cheap rounds remove those with
    no in-edges or no out-edges until a round stalls (`_STALL`), then frontier peeling removes the rest of them, in one
    cheap step per level of depth. Tarjan's algorithm then finds the components of what's left.

    Args:
        count: How many nodes there are, numbered from 0.
        edges: The edges, perhaps with duplicates and self-loops.

    Returns:
        Each node's component's lowest number: the node's own number if it's on no cycle.

    >>> strongly_connected(5, np.array([[1, 3], [3, 1], [3, 4]])).tolist()
    [0, 1, 2, 1, 4]
    """
    remaining = edges[edges[:, 0] != edges[:, 1]]
    while len(remaining):
        kept = _trim(count, remaining)
        stalled = (len(remaining) - len(kept)) * _STALL < len(kept)
        remaining = kept
        if stalled:
            break
    labels = np.arange(count, dtype=np.int64)
    if not len(remaining):
        return labels
    alive = np.zeros(count, bool)
    alive[remaining.ravel()] = True
    _peel(remaining, alive)  # what no cycle reaches
    remaining = remaining[alive[remaining[:, 0]] & alive[remaining[:, 1]]]
    _peel(remaining[:, ::-1], alive)  # what reaches no cycle
    remaining = remaining[alive[remaining[:, 0]] & alive[remaining[:, 1]]]
    if not len(remaining):
        return labels
    nodes = np.unique(remaining)
    offsets, targets = _csr(len(nodes), np.searchsorted(nodes, remaining))
    labels[nodes] = nodes[np.frombuffer(_tarjan(memoryview(offsets), memoryview(targets)), np.int64)]
    return labels


def _trim(count: int, edges: Edges) -> Edges:
    """Return the edges left once the nodes with no in-edges or no out-edges are removed: one trimming round.

    Args:
        count: How many nodes there are, numbered from 0.
        edges: The edges.
    """
    has_in = np.zeros(count, bool)
    has_in[edges[:, 1]] = True
    has_out = np.zeros(count, bool)
    has_out[edges[:, 0]] = True
    inside = has_in & has_out
    return edges[inside[edges[:, 0]] & inside[edges[:, 1]]]


def _csr(count: int, edges: Edges) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.int64]]:
    """Return a graph's adjacency in compressed sparse row form.

    Args:
        count: How many nodes there are, numbered from 0.
        edges: The edges.

    Returns:
        The offsets, of length `count + 1`, and the targets: node `n`'s are `targets[offsets[n]:offsets[n + 1]]`.
    """
    offsets = np.zeros(count + 1, np.int64)
    np.cumsum(np.bincount(edges[:, 0], minlength=count), out=offsets[1:])
    return offsets, edges[np.argsort(edges[:, 0], kind="stable"), 1]


def _peel(edges: Edges, alive: npt.NDArray[np.bool]) -> None:
    """Clear `alive` for the nodes no cycle reaches, by Kahn's algorithm from the sources, a frontier at a time.

    Args:
        edges: The edges, between nodes still alive.
        alive: Which nodes are still in the graph, by node number. Updated in place.
    """
    count = len(alive)
    in_degree = np.bincount(edges[:, 1], minlength=count)
    offsets, heads = _csr(count, edges)
    frontier = np.flatnonzero(alive & (in_degree == 0))
    while len(frontier):
        alive[frontier] = False
        starts = offsets[frontier]
        lengths = offsets[frontier + 1] - starts
        total = int(lengths.sum())
        if not total:
            break
        # The frontier's out-edges, as positions in `heads`: each node's run, starting at its offset.
        positions = np.repeat(starts - np.cumsum(lengths) + lengths, lengths) + np.arange(total)
        reached = heads[positions]
        np.subtract.at(in_degree, reached, 1)
        reached = np.unique(reached)
        frontier = reached[alive[reached] & (in_degree[reached] == 0)]


def _tarjan(offsets: memoryview, targets: memoryview) -> array[int]:
    """Find a graph's strongly connected components by Tarjan's algorithm, iteratively.

    In plain Python, since it visits one node at a time, where NumPy's per-call cost dominates; over typed arrays, not
    lists, which would take about four times the memory.

    Args:
        offsets: The graph's compressed sparse row offsets (`_csr`), as 64-bit integers.
        targets: Its targets, likewise.

    Returns:
        Each node's component's lowest number, as 64-bit integers.
    """
    count = len(offsets) - 1
    order = array("q", [-1]) * count  # each node's visiting order, once visited
    low = array("q", bytes(8 * count))  # the lowest order reachable from each node's subtree, through the stack
    on_stack = bytearray(count)
    stack = array("q")
    lowest = array("q", bytes(8 * count))
    path = array("q")  # the depth-first path
    nexts = array("q")  # the next edge of each node on the path, as a position in `targets`
    visited = 0
    for root in range(count):
        if order[root] != -1:
            continue
        order[root] = low[root] = visited
        visited += 1
        stack.append(root)
        on_stack[root] = True
        path.append(root)
        nexts.append(offsets[root])
        while path:
            node = path[-1]
            position = nexts[-1]
            if position < offsets[node + 1]:
                nexts[-1] = position + 1
                target = targets[position]
                if order[target] == -1:
                    order[target] = low[target] = visited
                    visited += 1
                    stack.append(target)
                    on_stack[target] = True
                    path.append(target)
                    nexts.append(offsets[target])
                elif on_stack[target] and order[target] < low[node]:
                    low[node] = order[target]
                continue
            path.pop()
            nexts.pop()
            if path and low[node] < low[path[-1]]:
                low[path[-1]] = low[node]
            if low[node] == order[node]:  # the node and those above it on the stack are a component
                start = len(stack) - 1
                while stack[start] != node:
                    start -= 1
                members = stack[start:]
                del stack[start:]
                first = min(members)
                for member in members:
                    lowest[member] = first
                    on_stack[member] = False
    return lowest

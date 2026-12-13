"""Tests for `browl.precache.components`, against SciPy's `connected_components` (a dev dependency only, #266)."""

import numpy as np
import pytest
from scipy.sparse import coo_array
from scipy.sparse.csgraph import connected_components

from browl.precache.components import Edges, strongly_connected, weakly_connected


def reference(count: int, edges: Edges, directed: bool) -> np.ndarray:
    """Return each node's component's lowest number, by SciPy."""
    if not len(edges):
        return np.arange(count)
    graph = coo_array((np.ones(len(edges), np.int8), (edges[:, 0], edges[:, 1])), shape=(count, count)).tocsr()
    _, labels = connected_components(graph, directed=directed, connection="strong")
    _, first = np.unique(labels, return_index=True)
    return first[labels]


def check(count: int, edges: Edges) -> None:
    """Check both functions against SciPy on one graph."""
    edges = np.asarray(edges, np.int64).reshape(-1, 2)
    assert strongly_connected(count, edges).tolist() == reference(count, edges, directed=True).tolist()
    assert weakly_connected(count, edges).tolist() == reference(count, edges, directed=False).tolist()


def chain(count: int) -> Edges:
    """Return a chain through the nodes, each under the one before."""
    nodes = np.arange(count)
    return np.column_stack([nodes[1:], nodes[:-1]])


@pytest.mark.parametrize(
    ("count", "edges"),
    [
        (1, []),
        (5, []),
        (3, [(1, 1)]),
        (3, [(0, 1), (0, 1), (1, 0), (2, 2)]),
        (6, [(5, 4), (4, 3)]),
        (2_000, chain(2_000)),
        (2_000, np.vstack([chain(2_000), [(0, 1_999)]])),
    ],
    ids=["one-node", "no-edges", "self-loop", "duplicates", "isolated-nodes", "long-chain", "big-cycle"],
)
def test_matches_scipy(count: int, edges: Edges) -> None:
    """Check edge cases against SciPy."""
    check(count, edges)


@pytest.mark.parametrize("seed", range(100))
def test_matches_scipy_random(seed: int) -> None:
    """Check random graphs against SciPy: sparse and dense, with self-loops, duplicates and isolated nodes."""
    rng = np.random.default_rng(seed)
    for _ in range(10):
        count = int(rng.integers(1, 60))
        check(count, rng.integers(0, count, (int(rng.integers(0, 4 * count)), 2)))
    count = int(rng.integers(100, 1_000))  # a tree, with a few edges back up that make cycles
    children = np.arange(1, count)
    tree = np.column_stack([children, (rng.random(count - 1) * children).astype(np.int64)])
    check(count, np.vstack([tree, tree[rng.choice(len(tree), 5)][:, ::-1], rng.integers(0, count, (5, 2))]))

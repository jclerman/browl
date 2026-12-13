"""Tests for `browl.precache.components`, against SciPy's `connected_components` (a dev dependency only, #266)."""

from collections.abc import Callable

import numpy as np
import pytest
from scipy.sparse import coo_array
from scipy.sparse.csgraph import connected_components

from browl.precache import components
from browl.precache.components import Edges, strongly_connected, weakly_connected


def reference(count: int, edges: Edges, directed: bool) -> np.ndarray:
    """Return each node's component's lowest number, by SciPy."""
    if not len(edges):
        return np.arange(count)
    graph = coo_array((np.ones(len(edges), np.int8), (edges[:, 0], edges[:, 1])), shape=(count, count)).tocsr()
    _, labels = connected_components(graph, directed=directed, connection="strong")
    _, first = np.unique(labels, return_index=True)
    return first[labels]


def check(count: int, edges: Edges | list[tuple[int, int]]) -> None:
    """Check both functions against SciPy on one graph: an array as given, whatever its type and layout."""
    if not isinstance(edges, np.ndarray):
        edges = np.array(edges, np.int64).reshape(-1, 2)
    assert strongly_connected(count, edges).tolist() == reference(count, edges, directed=True).tolist()
    assert weakly_connected(count, edges).tolist() == reference(count, edges, directed=False).tolist()


def chain(count: int) -> Edges:
    """Return a chain through the nodes, each under the one before."""
    nodes = np.arange(count)
    return np.column_stack([nodes[1:], nodes[:-1]])


def path(*nodes: int) -> Edges:
    """Return the edges of a path through the nodes, in order."""
    return np.column_stack([nodes[:-1], nodes[1:]]).astype(np.int64)


def cycle(first: int, stop: int) -> Edges:
    """Return the edges of a cycle through the nodes from `first` up to `stop`."""
    return path(*range(first, stop), first)


def chain_with_cycles(count: int, seed: int) -> Edges:
    """Return a chain through the nodes with a few random edges back along it, each making a cycle."""
    rng = np.random.default_rng(seed)
    later = rng.integers(1, count, 5)
    return np.vstack([chain(count), np.column_stack([later - rng.integers(1, 50, 5).clip(max=later), later])])


def trees_around_cycle(count: int, seed: int) -> Edges:
    """Return a random tree whose leaves lead into a cycle, and a mirror image of it that the cycle leads into.

    Peeling starts at each tree's root, and its frontiers are whole levels, of nodes with different numbers of edges.
    """
    rng = np.random.default_rng(seed)
    size = (count - 10) // 2
    children = np.arange(1, size)
    tree = np.column_stack([(rng.random(size - 1) * children).astype(np.int64), children])
    leaves = np.setdiff1d(np.arange(size), tree[:, 0])
    into = np.vstack([tree, np.column_stack([leaves, rng.integers(2 * size, 2 * size + 10, len(leaves))])])
    out_of = (into + np.where(into < size, size, 0))[:, ::-1]  # the mirror image, its tree's nodes renumbered
    return np.vstack([into, out_of, cycle(2 * size, 2 * size + 10)])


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
        # Peeling leaves cycles for Tarjan: a chain into a cycle, a long chain on to another, and a chain out of it,
        # with chains off the first cycle and into the second; nodes past the last are in no edge.
        (
            2_100,
            np.vstack(
                [
                    path(*range(500)),
                    path(499, 500),
                    cycle(500, 510),
                    path(*range(505, 1_511)),
                    cycle(1_510, 1_520),
                    path(*range(1_515, 2_020)),
                    path(*range(2_020, 2_040), 1_512),
                    path(503, *range(2_040, 2_060)),
                ]
            ),
        ),
        (2_000, np.vstack([chain(2_000), chain(2_000)[100::300, ::-1]])),  # 2-cycles along a chain
        (2_000, np.vstack([chain(2_000), np.repeat(np.arange(0, 2_000, 97), 2).reshape(-1, 2), [(700, 1_300)]])),
        *[(2_000, chain_with_cycles(2_000, seed)) for seed in range(5)],
        *[(2_000, trees_around_cycle(2_000, seed)) for seed in range(5)],
    ],
    ids=[
        "one-node",
        "no-edges",
        "self-loop",
        "duplicates",
        "isolated-nodes",
        "long-chain",
        "big-cycle",
        "cycles-joined-by-chains",
        "two-cycles-along-chain",
        "self-loops-along-chain",
        *[f"deep-chain-back-edges-{seed}" for seed in range(5)],
        *[f"trees-around-cycle-{seed}" for seed in range(5)],
    ],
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


GRAPHS = {
    "random": np.random.default_rng(0).integers(0, 300, (600, 2)),
    "deep-chain-back-edges": chain_with_cycles(2_000, 0),
}

LAYOUTS: dict[str, Callable[[Edges], np.ndarray]] = {
    "int32": lambda edges: edges.astype(np.int32),
    "strided-rows": lambda edges: np.repeat(edges, 2, axis=0)[::2],
    "strided-columns": lambda edges: np.repeat(edges, 2, axis=1)[:, ::2],
    "reversed-rows": lambda edges: edges[::-1],
    "reversed-columns": lambda edges: edges[:, ::-1],
}


@pytest.mark.parametrize("graph", GRAPHS)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_layouts(graph: str, layout: str) -> None:
    """Check against SciPy edges given as 32-bit integers, or as a strided or reversed view."""
    edges = LAYOUTS[layout](GRAPHS[graph])
    assert edges.dtype == np.int32 or not edges.flags.c_contiguous
    check(2_000, edges)


def test_trimming_rounds_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a deep chain, trimming rounds stop after a few, leaving the rest to peeling, not a round per level."""
    rounds = 0
    trim = components._trim

    def counted(count: int, edges: Edges) -> Edges:
        nonlocal rounds
        rounds += 1
        return trim(count, edges)

    monkeypatch.setattr(components, "_trim", counted)
    count = 2_000
    edges = np.vstack([chain(count), [(1_000, 1_001), (1_001, 1_000)]])
    check(count, edges)
    assert rounds <= 3

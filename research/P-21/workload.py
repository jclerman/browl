"""P-21's baseline user-behavior model: which page each request asks for (README, "Workload").

Each request is for one entity's page: its Overview (the entity's URL) with probability `OVERVIEW_SHARE`, else its
Usage tab's first page (`?tab=usage`). The entity is drawn from a Zipf distribution over all the ontology's entities
with pages: the entity of rank r with probability proportional to 1 / r**alpha. Ranks are assigned one of two ways:

- `random`: a seeded random permutation, so popularity is independent of what a page costs.
- `usage`: by usage count, most-used first (ties in seeded random order), so the popular pages are also the costly
  ones.

Each client draws independently from its own seeded generator (the independent reference model). Stdlib only, so it
runs in the app's image (loadgen.py) as well as on the host (simulate.py).
"""

import csv
import itertools
import random
from dataclasses import dataclass
from pathlib import Path

OVERVIEW_SHARE = 0.8
RANKINGS = ("random", "usage")
SEED = 21


@dataclass(frozen=True)
class Entity:
    id: int
    type: str
    usages: int
    overview: str

    @property
    def usage(self) -> str:
        """The URL of the entity's Usage tab's first page."""
        return f"{self.overview}{'&' if '?' in self.overview else '?'}tab=usage"


@dataclass(frozen=True)
class Request:
    entity: Entity
    rank: int  # from 1
    kind: str  # "overview" or "usage"

    @property
    def url(self) -> str:
        return self.entity.overview if self.kind == "overview" else self.entity.usage


def read_entities(path: Path) -> list[Entity]:
    """Read entities.py's TSV."""
    with path.open(newline="") as f:
        return [
            Entity(int(row["id"]), row["type"], int(row["usages"]), row["overview"])
            for row in csv.DictReader(f, delimiter="\t")
        ]


def ranked(entities: list[Entity], ranking: str, seed: int = SEED) -> list[Entity]:
    """The entities in rank order, most popular first."""
    if ranking not in RANKINGS:
        raise ValueError(f"unknown ranking {ranking!r}; expected one of {RANKINGS}")
    order = list(entities)
    random.Random(seed).shuffle(order)
    if ranking == "usage":
        order.sort(key=lambda e: -e.usages)  # stable, so ties keep the shuffle's order
    return order


def zipf_weights(n: int, alpha: float) -> list[float]:
    """Each rank's probability, ranks 1 to n."""
    raw = [r**-alpha for r in range(1, n + 1)]
    total = sum(raw)
    return [w / total for w in raw]


class Workload:
    """Draws requests: Zipf(alpha) over ranked entities, then Overview or Usage."""

    def __init__(self, entities: list[Entity], alpha: float, ranking: str, seed: int = SEED) -> None:
        self.alpha = alpha
        self.ranking = ranking
        self.entities = ranked(entities, ranking, seed)
        self.weights = zipf_weights(len(self.entities), alpha)
        self._cum = list(itertools.accumulate(self.weights))
        self._ranks = range(len(self.entities))

    def draw(self, rng: random.Random) -> Request:
        i = rng.choices(self._ranks, cum_weights=self._cum)[0]
        kind = "overview" if rng.random() < OVERVIEW_SHARE else "usage"
        return Request(self.entities[i], i + 1, kind)

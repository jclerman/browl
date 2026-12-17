"""Simulate the page cache's LRU over workload.py's request streams: hit rate and expected time saved per request.

For each entity count N and Zipf exponent alpha, one seeded stream of requests: a rank drawn from Zipf(alpha) over N
entities and a kind (Overview with workload.OVERVIEW_SHARE, else Usage), the cache key being the (rank, kind) pair, as
the page cache keys each tab's page apart (DESIGN.md §2.10). An LRU of each size runs over the stream; hits are counted
after `--warmup` requests. Che's approximation (Che, Tung and Wang 2002; Fricker, Robert and Roberts 2012) is given
beside each simulated rate as a check: for the independent reference model it is accurate to well under a percentage
point at these sizes.

Hit rates depend only on the ranks, so they're the same for both rank assignments. The time a hit saves does not: with
the sweep's miss costs (loadgen.py `sweep`), each hit saves its page's miss cost less the hit cost, and the simulation
adds that up per request:

- `usage` ranking: rank r is the r-th most-used entity. The sweep measured each of the top `top` entities' pages; a
  page below them costs the mean of the sweep's uniformly sampled pages in its band of ranks (BANDS).
- `random` ranking: any rank's entity is a random one, so a page costs the population mean for its kind (the sampled
  pages', with the top ones weighted by their share of the entities).

The hit cost is `--hit-ms`, phase 2's measurement; without it, the sweep's median not-found page (a page browl
renders from its template with no entity's data), marked provisional in the output, as phase 1 had it. Costs exist for
Uberon only, so the N = 3 M rows give hit rates alone.

Usage (on the host): poetry run python research/P-21/simulate.py ENTITIES SWEEP OUT.jsonl
    [--n 3000000] [--alpha 0.6,0.8,1.0] [--sizes 50,100,...] [--requests 2000000] [--warmup 500000] [--hit-ms MS]
"""

import argparse
import json
import statistics
import sys
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from workload import OVERVIEW_SHARE, SEED, read_entities

SIZES = (0, 50, 100, 250, 500, 1000, 2500, 5000, 10000)
BANDS = (1000, 2500, 5000, 10000)  # upper rank bounds of the bands below the measured top; the last band runs to N
KINDS = ("overview", "usage")  # key = 2 * (rank - 1) + kind index


def zipf_p(n: int, alpha: float) -> np.ndarray:
    p = np.arange(1, n + 1, dtype=np.float64) ** -alpha
    return p / p.sum()


def che_hit_rate(page_p: np.ndarray, size: int) -> float:
    """Che's approximation: the characteristic time T with sum(1 - exp(-p T)) = size, then sum(p (1 - exp(-p T)))."""
    if size == 0:
        return 0.0
    lo, hi = 0.0, 1.0
    while np.sum(-np.expm1(-page_p * hi)) < size:
        hi *= 2
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if np.sum(-np.expm1(-page_p * mid)) < size else (lo, mid)
    return float(np.sum(page_p * -np.expm1(-page_p * hi)))


def cost_model(entities_n: int, sweep: Path, label: str | None) -> tuple[dict[str, np.ndarray], dict[str, float], dict]:
    """Each page's miss cost under the `usage` ranking (by rank - 1, per kind), and the population mean per kind."""
    rows = [json.loads(line) for line in sweep.read_text().splitlines() if line.strip()]
    rows = [r for r in rows if r["mode"] == "sweep" and (label is None or r["label"] == label)]
    pages = [r for r in rows if r["group"] in ("top", "sample") and r["status"] == 200]
    top_n = max(r["usage_rank"] for r in pages if r["group"] == "top")
    by_rank: dict[str, np.ndarray] = {}
    population: dict[str, float] = {}
    bands_out = {}
    for kind in KINDS:
        cost = np.full(entities_n, np.nan)
        for r in pages:
            if r["kind"] == kind and r["group"] == "top":
                cost[r["usage_rank"] - 1] = r["ms"]
        sample = [r for r in pages if r["kind"] == kind and r["group"] == "sample"]
        lower = top_n
        for upper in (*[b for b in BANDS if top_n < b < entities_n], entities_n):
            in_band = [r["ms"] for r in sample if lower < r["usage_rank"] <= upper]
            mean = statistics.fmean(in_band) if in_band else statistics.fmean(r["ms"] for r in sample)
            cost[lower:upper] = mean
            bands_out[f"{kind} {lower + 1}-{upper}"] = {"n": len(in_band), "mean_ms": round(mean, 1)}
            lower = upper
        by_rank[kind] = cost
        top_mean = statistics.fmean(cost[:top_n])
        rest_mean = statistics.fmean(r["ms"] for r in sample)
        population[kind] = (top_n * top_mean + (entities_n - top_n) * rest_mean) / entities_n
    not_found = [r["ms"] for r in rows if r["group"] == "probe" and r["kind"] == "not-found"]
    info = {
        "top": top_n,
        "bands": bands_out,
        "population_mean_ms": {k: round(v, 1) for k, v in population.items()},
        "not_found_p50_ms": round(statistics.median(not_found), 2) if not_found else None,
    }
    return by_rank, population, info


def simulate(
    n: int,
    alpha: float,
    sizes: list[int],
    requests: int,
    warmup: int,
    costs: dict | None,
    hit_ms: float,
    hit_ms_provisional: bool = True,
) -> list[dict]:
    rng = np.random.default_rng([SEED, n, int(alpha * 1000)])
    total = warmup + requests
    ranks = rng.choice(n, size=total, p=zipf_p(n, alpha))  # rank - 1
    kinds = (rng.random(total) >= OVERVIEW_SHARE).astype(np.int64)  # 0 overview, 1 usage
    keys = (2 * ranks + kinds).tolist()
    key_cost = None
    if costs is not None:
        by_rank, population = costs
        key_cost = np.empty(2 * n)
        key_cost[0::2] = by_rank["overview"]
        key_cost[1::2] = by_rank["usage"]
        key_cost = key_cost.tolist()
    page_p = np.empty(2 * n)
    entity_p = zipf_p(n, alpha)
    page_p[0::2] = entity_p * OVERVIEW_SHARE
    page_p[1::2] = entity_p * (1 - OVERVIEW_SHARE)
    out = []
    for size in sizes:
        t = time.monotonic()
        hits = [0, 0]  # by kind
        saved = 0.0  # under the usage ranking: the sum of the hit pages' miss costs
        if size > 0:
            cache: OrderedDict[int, None] = OrderedDict()
            for i, key in enumerate(keys):
                if key in cache:
                    cache.move_to_end(key)
                    if i >= warmup:
                        hits[key & 1] += 1
                        if key_cost is not None:
                            saved += key_cost[key]
                else:
                    cache[key] = None
                    if len(cache) > size:
                        cache.popitem(last=False)
        row = {
            "n": n,
            "alpha": alpha,
            "size": size,
            "requests": requests,
            "warmup": warmup,
            "hit_rate": round(sum(hits) / requests, 5),
            "hit_rate_by_kind": {
                "overview": round(hits[0] / max(1, requests - int(kinds[warmup:].sum())), 5),
                "usage": round(hits[1] / max(1, int(kinds[warmup:].sum())), 5),
            },
            "che_hit_rate": round(che_hit_rate(page_p, size), 5),
        }
        if key_cost is not None:
            n_hits = sum(hits)
            usage_saved = (saved - n_hits * hit_ms) / requests
            random_saved = (hits[0] * (population["overview"] - hit_ms) + hits[1] * (population["usage"] - hit_ms)) / (
                requests
            )
            row |= {
                "hit_ms": hit_ms,
                "hit_ms_provisional": hit_ms_provisional,
                "saved_ms_per_request": {"usage": round(usage_saved, 2), "random": round(random_saved, 2)},
                "mean_miss_ms_of_hits": {
                    "usage": round(saved / n_hits, 1) if n_hits else None,
                    "random": round((hits[0] * population["overview"] + hits[1] * population["usage"]) / n_hits, 1)
                    if n_hits
                    else None,
                },
            }
        out.append(row)
        print(f"N={n} alpha={alpha} size={size}: {row['hit_rate']} ({time.monotonic() - t:.0f} s)", file=sys.stderr)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("entities", type=Path, help="entities.py's TSV (N, the entity count)")
    parser.add_argument("sweep", type=Path, help="loadgen.py sweep's JSONL (miss costs)")
    parser.add_argument("out", type=Path)
    parser.add_argument("--label", default=None, help="only the sweep's lines with this label")
    parser.add_argument("--n", type=int, action="append", default=None, help="other entity counts (default 3 M)")
    parser.add_argument("--alpha", type=lambda s: [float(a) for a in s.split(",")], default=[0.6, 0.8, 1.0])
    parser.add_argument("--sizes", type=lambda s: [int(c) for c in s.split(",")], default=list(SIZES))
    parser.add_argument("--requests", type=int, default=2_000_000)
    parser.add_argument("--warmup", type=int, default=500_000)
    parser.add_argument(
        "--hit-ms", type=float, default=None, help="measured (phase 2); default: the sweep's median not-found page"
    )
    args = parser.parse_args()
    entities_n = len(read_entities(args.entities))
    by_rank, population, info = cost_model(entities_n, args.sweep, args.label)
    hit_ms = args.hit_ms if args.hit_ms is not None else info["not_found_p50_ms"]
    with args.out.open("w") as f:
        # With no cache, the mean miss cost per request under each alpha and ranking.
        mixed = OVERVIEW_SHARE * by_rank["overview"] + (1 - OVERVIEW_SHARE) * by_rank["usage"]
        no_cache = {
            str(a): {
                "usage": round(float(zipf_p(entities_n, a) @ mixed), 1),
                "random": round(
                    OVERVIEW_SHARE * population["overview"] + (1 - OVERVIEW_SHARE) * population["usage"], 1
                ),
            }
            for a in args.alpha
        }
        info["mean_miss_ms_per_request"] = no_cache
        provisional = args.hit_ms is None
        f.write(
            json.dumps(
                {"cost_model": info, "entities": entities_n, "hit_ms": hit_ms, "hit_ms_provisional": provisional}
            )
            + "\n"
        )
        for n in [entities_n, *(args.n or [3_000_000])]:
            costs = (by_rank, population) if n == entities_n else None
            for alpha in args.alpha:
                for row in simulate(n, alpha, args.sizes, args.requests, args.warmup, costs, hit_ms, provisional):
                    f.write(json.dumps(row) + "\n")
                    f.flush()


if __name__ == "__main__":
    main()

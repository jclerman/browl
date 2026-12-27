"""P-21's load generator: entity pages drawn from workload.py's model, from one or more concurrent clients.

Each request fetches only the page's HTML document: not its static files, nor the Usage tab label's follow-up request
for the count (`usage-count`), which a browser also makes. Runs in a container on the stack's network (run.sh), so
requests don't cross Docker Desktop's port forwarding, and prints one JSON object per line.

Modes:

- `sweep`: one client, no concurrency, each page of a fixed set of entities once (Overview, then Usage), and then
  `--probes` requests each for a not-found page and the health check: the miss cost of each page, when the stack has no
  cache (or a cold one), and the cost of browl's cheapest pages. The set is the `--top` entities by usage count, plus
  `--sample` others drawn uniformly at random (seeded). One line per request.
- `load`: for each client count, `--warmup` seconds unmeasured and then `--duration` seconds measured, each client a
  loop of requests drawn independently (the independent reference model, seeded by client), one connection each. One
  line per client count: pages per second, latency percentiles, errors, and the generator's own CPU use. `--fixed URL`
  requests that one URL instead (to check the generator isn't the bottleneck, against a trivially cheap URL).

Phase 2 (the page cache's branch): `--clear-cache` empties the app's caches (`DELETE api/v1/caches`, which also zeroes
the page cache's counts) before the sweep or the run. `load --cache-stats` reads the page cache's statistics
(`GET api/v1/caches`, its entry `page`) just before and just after each point's measured window, when no request is in
flight, and records the difference: the hit rate the cache saw. `--prewarm-clients N` (with `--cache-stats`) first
fills the cache from N clients until it holds `maxsize` pages, then sends as many requests again, so the LRU's
contents reach steady state before the first point (capped at `--prewarm-max` seconds). The sweep records the cache's
statistics at its end.

Usage (run.sh runs it): python loadgen.py sweep ENTITIES [--top 500] [--sample 1000] [--probes 200]
                         python loadgen.py load ENTITIES [--clients 1,2,4,8,16] [--alpha 0.8] [--ranking usage]
                             [--warmup 30] [--duration 60] [--cache-size N] [--label L] [--fixed URL]
                             [--clear-cache] [--cache-stats] [--prewarm-clients N] [--prewarm-max S]
"""

import argparse
import asyncio
import contextlib
import json
import random
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

import httpx2

sys.path.insert(0, str(Path(__file__).parent))
from workload import SEED, Workload, ranked, read_entities

NOT_FOUND = "/purl.obolibrary.org/obo/P21_NOT_AN_ENTITY"
CACHES = "/_browl/api/v1/caches"
PAGE_CACHE = "page"  # the page cache's entry in the caches' statistics


async def clear_cache(client: httpx2.AsyncClient) -> None:
    """Empty the app's caches and zero the page cache's counts (sign-in is off on P-21's stack)."""
    r = await client.delete(CACHES)
    r.raise_for_status()


async def page_cache_stats(client: httpx2.AsyncClient) -> dict:
    """The page cache's statistics: hits, misses, maxsize, size."""
    r = await client.get(CACHES)
    r.raise_for_status()
    (entry,) = [c for c in r.json() if c["name"] == PAGE_CACHE]
    return {k: entry[k] for k in ("hits", "misses", "maxsize", "size")}


def stats_delta(before: dict, after: dict) -> dict:
    hits, misses = after["hits"] - before["hits"], after["misses"] - before["misses"]
    return {
        "hits": hits,
        "misses": misses,
        "hit_rate": round(hits / (hits + misses), 4) if hits + misses else None,
        "size_before": before["size"],
        "size_after": after["size"],
        "maxsize": after["maxsize"],
    }


def percentile(ordered: list[float], q: float) -> float:
    """Nearest-rank percentile of sorted values (scripts/benchmark_tools/benchmark_queries.py's)."""
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def summary(ms: list[float]) -> dict[str, float]:
    if not ms:
        return {}
    o = sorted(ms)
    return {
        "n": len(o),
        "mean": round(statistics.fmean(o), 1),
        "p50": round(percentile(o, 0.5), 1),
        "p95": round(percentile(o, 0.95), 1),
        "p99": round(percentile(o, 0.99), 1),
        "max": round(o[-1], 1),
    }


def emit(obj: dict) -> None:
    print(json.dumps(obj), flush=True)


async def fetch(client: httpx2.AsyncClient, url: str) -> tuple[int, float, httpx2.Response]:
    t = time.perf_counter()
    r = await client.get(url)
    return r.status_code, (time.perf_counter() - t) * 1000, r


async def sweep(args: argparse.Namespace) -> None:
    entities = read_entities(args.entities)
    by_usage = ranked(entities, "usage")
    usage_rank = {e.id: i + 1 for i, e in enumerate(by_usage)}
    top = by_usage[: args.top]
    rest = by_usage[args.top :]
    chosen = top + random.Random(SEED).sample(rest, args.sample)
    started = time.time()
    async with httpx2.AsyncClient(base_url=args.base, headers={"Host": args.host}, timeout=120) as client:
        await client.get("/_browl/health")  # opens the connection, so the first page isn't charged for it
        if args.clear_cache:
            await clear_cache(client)
        for e in chosen:
            group = "top" if usage_rank[e.id] <= args.top else "sample"
            for kind, url in (("overview", e.overview), ("usage", e.usage)):
                status, ms, r = await fetch(client, url)
                emit(
                    {
                        "mode": "sweep",
                        "label": args.label,
                        "cache_size": args.cache_size,
                        "group": group,
                        "id": e.id,
                        "type": e.type,
                        "usages": e.usages,
                        "usage_rank": usage_rank[e.id],
                        "kind": kind,
                        "url": url,
                        "status": status,
                        "ms": round(ms, 2),
                        "bytes": len(r.content),
                        # What the page would take in memory as a Python str (the HTML Jinja renders) or as bytes.
                        "str_size": sys.getsizeof(r.text),
                        "bytes_size": sys.getsizeof(r.content),
                        "max_char": max(map(ord, r.text)) if r.text else 0,
                    }
                )
        for kind, url in (("not-found", NOT_FOUND), ("health", "/_browl/health")):
            for _ in range(args.probes):
                status, ms, r = await fetch(client, url)
                emit(
                    {
                        "mode": "sweep",
                        "label": args.label,
                        "cache_size": args.cache_size,
                        "group": "probe",
                        "kind": kind,
                        "url": url,
                        "status": status,
                        "ms": round(ms, 2),
                        "bytes": len(r.content),
                    }
                )
        if args.cache_stats:
            emit(
                {
                    "mode": "sweep-cache",
                    "label": args.label,
                    "cache_size": args.cache_size,
                    "cache": await page_cache_stats(client),
                }
            )
    print(f"sweep: {len(chosen)} entities in {time.time() - started:.0f} s", file=sys.stderr)


async def run_point(args: argparse.Namespace, workload: Workload | None, clients: int) -> dict:
    """One client count: warm up, then measure."""
    measuring = False
    stop_at = 0.0
    latencies: list[float] = []
    by_kind: dict[str, list[float]] = {}
    statuses: Counter[str] = Counter()

    async def client_loop(client: httpx2.AsyncClient, rng: random.Random) -> None:
        while time.monotonic() < stop_at:
            if workload is None:
                url, kind = args.fixed, "fixed"
            else:
                req = workload.draw(rng)
                url, kind = req.url, req.kind
            t = time.perf_counter()
            try:
                r = await client.get(url)
                # A fixed URL may be the not-found page: any response counts.
                outcome = "2xx" if 200 <= r.status_code < 300 or workload is None else str(r.status_code)
            except httpx2.HTTPError as error:
                outcome = type(error).__name__
            ms = (time.perf_counter() - t) * 1000
            if measuring and time.monotonic() < stop_at:
                statuses[outcome] += 1
                if outcome == "2xx":
                    latencies.append(ms)
                    by_kind.setdefault(kind, []).append(ms)

    limits = httpx2.Limits(max_connections=clients, max_keepalive_connections=clients)
    async with httpx2.AsyncClient(
        base_url=args.base, headers={"Host": args.host}, timeout=120, limits=limits
    ) as client:
        rngs = [random.Random(f"{SEED}-{clients}-{i}") for i in range(clients)]
        stop_at = time.monotonic() + args.warmup
        await asyncio.gather(*(client_loop(client, rng) for rng in rngs))
        cache_before = await page_cache_stats(client) if args.cache_stats else None
        measuring = True
        wall0, cpu0, t0 = time.time(), time.process_time(), time.monotonic()
        stop_at = t0 + args.duration
        await asyncio.gather(*(client_loop(client, rng) for rng in rngs))
        elapsed = time.monotonic() - t0  # past the duration by the last requests' drain
        cpu = time.process_time() - cpu0
        cache_after = await page_cache_stats(client) if args.cache_stats else None
    seconds = args.duration  # only requests that finished within it are counted
    errors = sum(n for outcome, n in statuses.items() if outcome != "2xx")
    return {
        "mode": "load",
        "label": args.label,
        "cache_size": args.cache_size,
        "alpha": None if workload is None else workload.alpha,
        "ranking": None if workload is None else workload.ranking,
        "fixed": args.fixed,
        "clients": clients,
        "start": round(wall0, 1),
        "end": round(wall0 + seconds, 1),
        "seconds": round(seconds, 1),
        "pages": len(latencies),
        "pages_per_s": round(len(latencies) / seconds, 2),
        "errors": errors,
        "statuses": dict(statuses),
        "ms": summary(latencies),
        "ms_by_kind": {k: summary(v) for k, v in sorted(by_kind.items())},
        # The generator's CPU time over the measured window, as a share of one core (it's one asyncio thread).
        "generator_cpu": round(cpu / elapsed, 3),
        # The page cache's hits and misses over the measured window (and the drain), from the app's own count.
        "cache": stats_delta(cache_before, cache_after) if cache_before is not None else None,
        # The Docker VM's load average at the end (the container sees the VM's /proc/loadavg).
        "vm_loadavg": Path("/proc/loadavg").read_text().split()[:3] if Path("/proc/loadavg").exists() else None,
    }


async def prewarm(args: argparse.Namespace, workload: Workload) -> None:
    """Fill the page cache from --prewarm-clients clients, then send as many requests again (README, phase 2)."""
    clients = args.prewarm_clients
    limits = httpx2.Limits(max_connections=clients + 1, max_keepalive_connections=clients + 1)
    sent = 0
    filled_at: int | None = None
    t0 = time.monotonic()
    deadline = t0 + args.prewarm_max
    done = False

    async def client_loop(client: httpx2.AsyncClient, rng: random.Random) -> None:
        nonlocal sent
        while not done and time.monotonic() < deadline:
            with contextlib.suppress(httpx2.HTTPError):
                await client.get(workload.draw(rng).url)
            sent += 1

    async def watch(client: httpx2.AsyncClient) -> None:
        nonlocal filled_at, done
        while time.monotonic() < deadline:
            await asyncio.sleep(1)
            stats = await page_cache_stats(client)
            if filled_at is None and stats["size"] >= stats["maxsize"]:
                filled_at = sent
            if filled_at is not None and sent >= 2 * filled_at:
                break
        done = True

    async with httpx2.AsyncClient(
        base_url=args.base, headers={"Host": args.host}, timeout=120, limits=limits
    ) as client:
        rngs = [random.Random(f"{SEED}-prewarm-{i}") for i in range(clients)]
        await asyncio.gather(watch(client), *(client_loop(client, rng) for rng in rngs))
        stats = await page_cache_stats(client)
    row = {
        "mode": "prewarm",
        "label": args.label,
        "cache_size": args.cache_size,
        "ranking": workload.ranking,
        "alpha": workload.alpha,
        "clients": clients,
        "seconds": round(time.monotonic() - t0, 1),
        "requests": sent,
        "filled_after_requests": filled_at,
        "cache": stats,
    }
    emit(row)
    print(f"prewarm: {sent} requests in {row['seconds']} s, filled after {filled_at}, {stats}", file=sys.stderr)


async def load(args: argparse.Namespace) -> None:
    workload = None if args.fixed else Workload(read_entities(args.entities), args.alpha, args.ranking)
    if args.clear_cache:
        async with httpx2.AsyncClient(base_url=args.base, headers={"Host": args.host}, timeout=120) as client:
            await clear_cache(client)
    if args.prewarm_clients and workload is not None:
        await prewarm(args, workload)
    for clients in args.clients:
        row = await run_point(args, workload, clients)
        emit(row)
        print(
            f"load {args.label} {args.ranking} a={args.alpha} c={clients}: {row['pages_per_s']} pages/s, "
            f"p50 {row['ms'].get('p50')} ms, errors {row['errors']}, generator CPU {row['generator_cpu']}, "
            f"cache {row['cache']}",
            file=sys.stderr,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("sweep", "load"))
    parser.add_argument("entities", type=Path, help="entities.py's TSV")
    parser.add_argument("--base", default="http://app:8000", help="browl's root URL")
    parser.add_argument("--host", default="localhost:8002", help="the Host header: BASE_URL's, which browl requires")
    parser.add_argument("--label", default="", help="recorded on each line, e.g. the image's branch")
    parser.add_argument("--cache-size", type=int, default=None, help="the stack's PAGE_CACHE_SIZE, recorded")
    parser.add_argument("--top", type=int, default=500)
    parser.add_argument("--sample", type=int, default=1000)
    parser.add_argument("--probes", type=int, default=200)
    parser.add_argument("--clients", type=lambda s: [int(c) for c in s.split(",")], default=[1, 2, 4, 8, 16])
    parser.add_argument("--alpha", type=float, default=0.8)
    parser.add_argument("--ranking", choices=("random", "usage"), default="usage")
    parser.add_argument("--warmup", type=float, default=30)
    parser.add_argument("--duration", type=float, default=60)
    parser.add_argument("--fixed", default=None, help="request this URL only")
    parser.add_argument("--clear-cache", action="store_true", help="empty the app's caches first")
    parser.add_argument("--cache-stats", action="store_true", help="record the page cache's hits and misses")
    parser.add_argument("--prewarm-clients", type=int, default=0, help="fill the cache first, from this many clients")
    parser.add_argument("--prewarm-max", type=float, default=900, help="the prewarm's limit, seconds")
    args = parser.parse_args()
    asyncio.run(sweep(args) if args.mode == "sweep" else load(args))


if __name__ == "__main__":
    main()

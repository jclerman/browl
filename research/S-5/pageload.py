"""Entity-page load on browl's Fuseki or on OLS4's API, from the same generator.

A browl "page" is P-3's four queries (DESCRIBE, children, reference count, first 50 references), without rendering.
An OLS4 "page" is the API calls its class page makes (frontend/src/pages/ontologies/ontologiesSlice.ts): the
ontology, the entity, its individuals, every page of "Related from", and the tree's hierarchical ancestors,
hierarchical children and direct children. Both run their requests one after another.

S-5b adds two targets, for whole pages rather than the store's queries, run from the host (`poetry run python …`):

- `browl-page`: what a visitor's browser fetches from browl for one entity, the Overview page's HTML, then the Usage
  tab's count label (`/_browl/usage-count`), then the Usage tab's panel (`?tab=usage&panel=1`), as a click on the tab
  fetches it. Each is rendered on the server, so this is the whole server time.
- `ols4-page`: the API calls current OLS4's class page makes (frontend at 972777b: `ontologiesSlice.ts`,
  `EntityPage.tsx`, `EntityTree.tsx`), in the browser's order and with its parallelism: the ontology and the entity;
  then its individuals and the first page of `relatedFrom`, then its other pages; then the tree's `treeAncestors`, then
  the subset property's children and the tree's `entityFacets` counts (and the subset facets, if the ontology has
  subsets). Its "Similar classes" calls (`llm_models`, `llm_similar`) are left out: this local stack has no embedding
  model, so they return nothing (README).

The page time is the wall time of all its requests. Base URLs come from BROWL_URL (default http://localhost:8001) and
OLS4_API (default http://localhost:8080/api/v2).

Usage, in a container on the stack's network (S-5a's targets, browl and ols4), or on the host (S-5b's):
    python pageload.py browl <dataset> <concurrency> <seconds> <iris-file>
    python pageload.py ols4 <ontology-id> <concurrency> <seconds> <iris-file>
    python pageload.py ols4 <ontology-id> once <iri>      # one page's requests, with each request's time and size
    python pageload.py browl-page <onto> <concurrency> <seconds> <iris-file> [label]  # 0 s: until SIGTERM/SIGINT
    python pageload.py ols4-page <ontology-id> serial <n> <iris-file> [label]  # one client, each sampled page once
The serial sample is pagetimes.py's (`sample`): the file's 5 hubs and n - 5 others from a fixed seed.
"""

import asyncio
import json
import os
import random
import signal
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx2

FUSEKI = "http://fuseki:3030"
OLS4 = "http://ols4-backend:8080/api/v2"
BROWL_URL = os.environ.get("BROWL_URL", "http://localhost:8001")
OLS4_API = os.environ.get("OLS4_API", "http://localhost:8080/api/v2")
SEED = 56  # pagetimes.py's
PREFIXES = "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\nPREFIX owl: <http://www.w3.org/2002/07/owl#>\n"
TSV = "text/tab-separated-values"


async def browl_page(client: httpx2.AsyncClient, dataset: str, iri: str) -> list[tuple[str, float, int]]:
    url = f"{FUSEKI}/{dataset}/sparql"
    x = f"<{iri}>"
    queries = [
        ("describe", f"DESCRIBE {x}", "application/n-triples"),
        ("children", f"SELECT ?c WHERE {{ ?c rdfs:subClassOf {x} FILTER isIRI(?c) }} LIMIT 200", TSV),
        ("ref-count", f"SELECT (COUNT(*) AS ?n) WHERE {{ ?s ?p {x} }}", TSV),
        ("refs", f"SELECT ?s ?p WHERE {{ ?s ?p {x} }} LIMIT 50", TSV),
    ]
    out = []
    for name, q, accept in queries:
        t = time.perf_counter()
        r = await client.post(url, data={"query": PREFIXES + q}, headers={"Accept": accept})
        r.raise_for_status()
        out.append((name, (time.perf_counter() - t) * 1000, len(r.content)))
    return out


async def ols4_page(client: httpx2.AsyncClient, onto: str, iri: str) -> list[tuple[str, float, int]]:
    base = f"{OLS4}/ontologies/{onto}"
    cls = f"{base}/classes/{quote(quote(iri, safe=''), safe='')}"
    tree = "?size=1000&lang=en&includeObsoleteEntities=false"
    calls = [
        ("ontology", f"{base}?lang=en"),
        ("entity", f"{cls}?lang=en"),
        ("individuals", f"{cls}/individuals?lang=en"),
        ("related-from", f"{cls}/relatedFrom?lang=en"),
        ("hier-ancestors", f"{cls}/hierarchicalAncestors{tree}"),
        ("hier-children", f"{cls}/hierarchicalChildren{tree}"),
        ("children", f"{cls}/children{tree}"),
    ]
    out = []
    for name, url in calls:
        t = time.perf_counter()
        r = await client.get(url)
        r.raise_for_status()
        size = len(r.content)
        if name == "related-from":  # the frontend then fetches the remaining pages
            for page in range(1, r.json().get("totalPages", 1)):
                r2 = await client.get(f"{url}&page={page}")
                r2.raise_for_status()
                size += len(r2.content)
        out.append((name, (time.perf_counter() - t) * 1000, size))
    return out


async def timed(client: httpx2.AsyncClient, name: str, url: str) -> tuple[str, float, int, httpx2.Response]:
    t = time.perf_counter()
    r = await client.get(url)
    r.raise_for_status()
    return name, (time.perf_counter() - t) * 1000, len(r.content), r


async def browl_whole_page(client: httpx2.AsyncClient, onto: str, iri: str) -> list[tuple[str, float, int]]:
    parts = urlsplit(iri)
    page = f"{BROWL_URL}/{parts.netloc}{parts.path}"  # browl/urls.py, rule 2; the sampled IRIs need no escaping
    calls = [
        ("overview", page),
        ("usage-count", f"{BROWL_URL}/_browl/usage-count?iri={quote(iri, safe='')}"),
        ("usage-panel", f"{page}?tab=usage&panel=1"),
    ]
    return [(await timed(client, name, url))[:3] for name, url in calls]


async def ols4_whole_page(client: httpx2.AsyncClient, onto: str, iri: str) -> list[tuple[str, float, int]]:
    base = f"{OLS4_API}/ontologies/{onto}"
    enc = quote(quote(iri, safe=""), safe="")
    cls = f"{base}/classes/{enc}"
    out: list[tuple[str, float, int]] = []

    async def wave(*calls: tuple[str, str]) -> list[httpx2.Response]:
        results = await asyncio.gather(*(timed(client, name, url) for name, url in calls))
        out.extend(r[:3] for r in results)
        return [r[3] for r in results]

    await wave(("ontology", f"{base}?lang=en"), ("entity", f"{cls}?lang=en&includeObsoleteEntities=true"))
    _, related = await wave(
        ("individuals", f"{cls}/individuals?lang=en"), ("related-from", f"{cls}/relatedFrom?lang=en")
    )
    pages = related.json().get("totalPages", 1)
    if pages > 1:
        await wave(*((f"related-from-{n}", f"{cls}/relatedFrom?lang=en&page={n}") for n in range(1, pages)))
    tree = "size=1000&lang=en&view=tree"
    await wave(("tree-ancestors", f"{base}/entities/{enc}/treeAncestors?{tree}"))
    subset = quote(quote("http://www.geneontology.org/formats/oboInOwl#SubsetProperty", safe=""), safe="")
    facets = f"{base}/entityFacets?type=class%2Cindividual&lang=en&includeObsoleteEntities=false&facetFields="
    subsets, _ = await wave(
        ("subsets", f"{base}/properties/{subset}/children?{tree}"), ("tree-counts", f"{facets}treeAncestor")
    )
    if subsets.json().get("elements"):
        await wave(("subset-facets", f"{facets}subset"))
    return out


PAGE = {"browl": browl_page, "ols4": ols4_page, "browl-page": browl_whole_page, "ols4-page": ols4_whole_page}


def sample(iris_file: Path, n: int) -> list[str]:
    iris = iris_file.read_text().split()
    return iris[:5] + random.Random(SEED).sample(iris[5:], n - 5)


def stats(v: list[float]) -> dict[str, float]:
    """Median, 95th percentile (nearest rank, as scripts/benchmark_queries.py) and maximum, in ms."""
    o = sorted(v)
    return {
        "p50": round(statistics.median(o), 1),
        "p95": round(o[min(len(o) - 1, round(0.95 * (len(o) - 1)))], 1),
        "max": round(o[-1], 1),
    }


async def serial(target: str, name: str, iris: list[str], label: str) -> None:
    """One client, each page once in order: each page's wall time and each call's (S-5b's server times).

    For browl, the Usage tab's own URL is timed too, after the page and outside its time.
    """
    pages: list[float] = []
    per_call: dict[str, list[float]] = {}
    async with httpx2.AsyncClient(timeout=120) as client:
        await PAGE[target](client, name, iris[0])  # opens the connections, so the first page isn't charged for it
        for iri in iris:
            t = time.perf_counter()
            calls = await PAGE[target](client, name, iri)
            pages.append((time.perf_counter() - t) * 1000)
            if target == "browl-page":  # and the Usage tab's own URL, which pagetimes.py also times, not in a page view
                parts = urlsplit(iri)
                calls.append(
                    (await timed(client, "usage-page", f"{BROWL_URL}/{parts.netloc}{parts.path}?tab=usage"))[:3]
                )
            for call, ms, _ in calls:
                per_call.setdefault("related-from-more" if call.startswith("related-from-") else call, []).append(ms)
    print(
        json.dumps(
            {
                "target": target,
                "name": name,
                "label": label,
                "pages": len(pages),
                "page_ms": stats(pages),
                "call_ms": {k: stats(v) | {"n": len(v)} for k, v in per_call.items()},
            }
        ),
        flush=True,
    )


async def load(target: str, name: str, concurrency: int, seconds: float, iris: list[str], label: str = "") -> None:
    page = PAGE[target]
    latencies: list[float] = []
    per_call: dict[str, list[float]] = {}
    errors = 0
    # Requests by outcome: "2xx", a failed request's status code, or its exception's name. A page stops at a failure.
    statuses: Counter[str] = Counter()
    deadline = time.monotonic() + (seconds or 10**9)
    started = time.monotonic()

    def stop() -> None:
        nonlocal deadline
        deadline = 0

    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop)

    async def worker(client: httpx2.AsyncClient, rng: random.Random) -> None:
        nonlocal errors
        while time.monotonic() < deadline:
            t = time.perf_counter()
            try:
                calls = await page(client, name, rng.choice(iris))
            except httpx2.HTTPStatusError as error:
                errors += 1
                statuses[str(error.response.status_code)] += 1
                continue
            except httpx2.HTTPError as error:
                errors += 1
                statuses[type(error).__name__] += 1
                continue
            statuses["2xx"] += len(calls)
            latencies.append((time.perf_counter() - t) * 1000)
            for call, ms, _ in calls:
                per_call.setdefault(call, []).append(ms)

    limits = httpx2.Limits(max_connections=concurrency)
    async with httpx2.AsyncClient(timeout=120, limits=limits) as client:
        await asyncio.gather(*(worker(client, random.Random(i)) for i in range(concurrency)))
    seconds = time.monotonic() - started
    q = statistics.quantiles(latencies, n=100)
    print(
        json.dumps(
            {
                "target": target,
                "name": name,
                "label": label,
                "concurrency": concurrency,
                "seconds": round(seconds, 1),
                "pages": len(latencies),
                "errors": errors,
                "statuses": dict(statuses),
                "page_ms": stats(latencies),
                "pages_per_s": round(len(latencies) / seconds, 1),
                "page_ms_p50": round(q[49], 1),
                "page_ms_p95": round(q[94], 1),
                "page_ms_max": round(max(latencies), 1),
                "call_ms_p50": {k: round(statistics.median(v), 1) for k, v in per_call.items()},
            }
        ),
        flush=True,
    )


async def once(target: str, name: str, iri: str) -> None:
    async with httpx2.AsyncClient(timeout=120) as client:
        for call, ms, size in await PAGE[target](client, name, iri):
            print(json.dumps({"call": call, "ms": round(ms, 1), "bytes": size}))


if __name__ == "__main__":
    target, name = sys.argv[1], sys.argv[2]
    if sys.argv[3] == "serial":
        label = sys.argv[6] if len(sys.argv) > 6 else ""
        asyncio.run(serial(target, name, sample(Path(sys.argv[5]), int(sys.argv[4])), label))
    elif sys.argv[3] == "once":
        asyncio.run(once(target, name, sys.argv[4]))
    else:
        iris = Path(sys.argv[5]).read_text().split()
        label = sys.argv[6] if len(sys.argv) > 6 else ""
        asyncio.run(load(target, name, int(sys.argv[3]), float(sys.argv[4]), iris, label))

"""P-48: N-3 for the Individuals tab and the list of every named individual (p95 under 300 ms), on S-7's Fuseki.

Usage: poetry run python research/P-48/pages.py URL NAME [--runs N]

Runs browl's app in a test client, with a load job whose only stage pre-caches every hook from Fuseki's `gen-1`
(generation 1, no imports) into data/NAME-pages/. Then times, `--runs` times each after a warm-up, server and client in
one process: every page of every class's Individuals tab, whole (its own URL, `?tab=individuals&page=…`: header,
column and tab) and as a panel alone (`panel=1`); and every page of the list (`/_browl/individuals?page=…`), whole and
as a panel. Writes data/NAME-pages.json. Start Fuseki with research/S-7/fuseki.sh; see research/S-7/README.md.
"""

import argparse
import json
import shutil
import sqlite3
import statistics
import time
from pathlib import Path

import httpx2
from fastapi.testclient import TestClient

from browl.app import create_app
from browl.derived import ALL_INDIVIDUALS, derived_path
from browl.enums import JobStage
from browl.individuals import PAGE_MEMBERS
from browl.jobs import JobContext
from browl.pager import page_count
from browl.precache.stage import pre_cache
from browl.settings import Settings

DATA = Path(__file__).parent / "data"


def summary(values: list[float]) -> dict:
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return {
        "n": len(ordered),
        "p50": round(statistics.median(ordered), 1),
        "p95": round(p95, 1),
        "max": round(ordered[-1], 1),
    }


def timed(client: TestClient, path: str, params: dict[str, str], runs: int) -> tuple[list[float], int]:
    """Return a URL's times in ms, after a warm-up, and its size; fail unless it's served."""
    client.get(path, params=params)
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        response = client.get(path, params=params)
        times.append((time.perf_counter() - start) * 1000)
        assert response.status_code == 200, (path, params, response.status_code)
    return times, len(response.content)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("name")
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()
    data_dir = DATA / f"{args.name}-pages"
    shutil.rmtree(data_dir, ignore_errors=True)
    settings = Settings.model_validate(
        {
            "BASE_URL": "http://purl.obolibrary.org/obo/",
            "AUTH_DISABLED": True,
            "DATA_DIR": str(data_dir),
            "FUSEKI_URL": args.url,
        }
    )

    async def stage(context: JobContext) -> None:
        async with httpx2.AsyncClient(base_url=args.url, timeout=3600) as http:
            await pre_cache(context, http)

    app = create_app(settings, start_jvm=False, stages={JobStage.PRE_CACHING: stage}, usage_tables=False)
    with TestClient(app) as client:
        start = time.perf_counter()
        client.portal.call(app.state.jobs.start)
        client.portal.call(app.state.jobs.wait)
        print(f"pre-cached in {time.perf_counter() - start:.0f} s", flush=True)
        with sqlite3.connect(derived_path(data_dir, 1)) as connection:
            classes = connection.execute(
                "SELECT e.path, max(m.position) + 1 FROM member AS m JOIN entity AS e ON e.id = m.class"
                " WHERE m.class <> ? GROUP BY m.class ORDER BY e.path",
                (ALL_INDIVIDUALS,),
            ).fetchall()
            (individuals,) = connection.execute(
                "SELECT count(*) FROM member WHERE class = ?", (ALL_INDIVIDUALS,)
            ).fetchone()
        times: dict[str, list[float]] = {"tab": [], "tab_panel": [], "list": [], "list_panel": []}
        largest: dict[str, int] = dict.fromkeys(times, 0)
        for path, count in classes:
            for page in range(1, page_count(count, PAGE_MEMBERS) + 1):
                params = {"tab": "individuals", **({"page": str(page)} if page > 1 else {})}
                for kind, extra in (("tab", {}), ("tab_panel", {"panel": "1"})):
                    ms, size = timed(client, path, params | extra, args.runs)
                    times[kind] += ms
                    largest[kind] = max(largest[kind], size)
        for page in range(1, page_count(individuals, PAGE_MEMBERS) + 1):
            params = {"page": str(page)} if page > 1 else {}
            for kind, extra in (("list", {}), ("list_panel", {"panel": "1"})):
                ms, size = timed(client, "/_browl/individuals", params | extra, args.runs)
                times[kind] += ms
                largest[kind] = max(largest[kind], size)
    result = {
        "individuals": individuals,
        "classes_with_members": len(classes),
        "largest_class": max((count for _, count in classes), default=0),
        "ms": {kind: summary(values) for kind, values in times.items() if values},
        "largest_bytes": largest,
    }
    (DATA / f"{args.name}-pages.json").write_text(json.dumps(result, indent=1))
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()

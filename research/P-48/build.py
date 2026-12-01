"""P-48: the members hook's build time and size, on a TDB2 store S-7's Fuseki serves.

Usage: poetry run python research/P-48/build.py URL NAME [--runs N]

Builds a derived database with the entities, names and members hooks (`browl.precache.stage.pre_cache`, generation 1,
so dataset `gen-1`, no imports) into data/NAME/, `--runs` times, timing each hook from the stage's progress reports;
the members hook's time includes the build's end (its last indexes, ANALYZE and the swap), so `member_query` times its
query alone. Then records the `member` rows, its and its index's sizes (SQLite's `dbstat`), and the file's size.
Writes data/NAME.json. Start Fuseki with research/S-7/fuseki.sh; see research/S-7/README.md.
"""

import argparse
import asyncio
import json
import shutil
import sqlite3
import statistics
import time
from pathlib import Path

import httpx2

from browl.derived import ALL_INDIVIDUALS, derived_path
from browl.fuseki import FusekiClient
from browl.jobs import JobContext
from browl.jobtypes import Reasoner
from browl.precache.core import PREFIXES, sparql_file
from browl.precache.stage import FINISHING, HOOKS, pre_cache
from browl.settings import Settings

DATA = Path(__file__).parent / "data"
GENERATION = 1
USED = ("entities", "names", "members")


async def build(url: str, data_dir: Path) -> dict[str, float]:
    """Build the derived database once; return each hook's seconds, and the members query's alone."""
    shutil.rmtree(data_dir, ignore_errors=True)
    settings = Settings.model_validate(
        {"BASE_URL": "http://purl.obolibrary.org/obo/", "AUTH_DISABLED": True, "DATA_DIR": str(data_dir)}
    )
    hooks = tuple(hook for hook in HOOKS if hook.name in USED)
    marks: dict[str, float] = {}

    def progress(detail: str, fraction: float | None, iri: str | None) -> None:
        step = FINISHING if detail == FINISHING else detail.split(" · ")[0].split(", ")[-1]
        marks.setdefault(step, time.monotonic())

    context = JobContext(GENERATION, settings, Reasoner.NONE, on_progress=progress)
    async with httpx2.AsyncClient(base_url=url, timeout=3600) as http:
        start = time.monotonic()
        await pre_cache(context, http, hooks)
        end = time.monotonic()
        query_start = time.monotonic()
        rows = 0
        async with FusekiClient(http).bulk_select("gen-1", sparql_file("member-types.rq"), PREFIXES, "") as stream:
            async for _ in stream:
                rows += 1
        query_s = time.monotonic() - query_start
    times = [marks[hook.name] for hook in hooks] + [end]
    hook_s = {hook.name: times[i + 1] - times[i] for i, hook in enumerate(hooks)}
    return {"total": end - start} | hook_s | {"member_query": query_s, "member_query_rows": rows}


def sizes(data_dir: Path) -> dict:
    """Return the derived database's `member` rows and sizes."""
    path = derived_path(data_dir, GENERATION)
    with sqlite3.connect(path) as connection:
        individuals = connection.execute("SELECT count(*) FROM member WHERE class = ?", (ALL_INDIVIDUALS,)).fetchone()[
            0
        ]
        typed = connection.execute("SELECT count(*) FROM member WHERE class <> ?", (ALL_INDIVIDUALS,)).fetchone()[0]
        classes = connection.execute(
            "SELECT count(DISTINCT class) FROM member WHERE class <> ?", (ALL_INDIVIDUALS,)
        ).fetchone()[0]
        try:
            tables = dict(
                connection.execute(
                    "SELECT name, sum(pgsize) FROM dbstat WHERE name LIKE 'member%' GROUP BY name ORDER BY name"
                )
            )
        except sqlite3.OperationalError:  # no dbstat
            tables = {}
    return {
        "file_bytes": path.stat().st_size,
        "individuals": individuals,
        "memberships": typed,
        "classes_with_members": classes,
        "table_bytes": tables,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("name")
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    data_dir = DATA / args.name
    runs = []
    for _ in range(args.runs):
        runs.append(await build(args.url, data_dir))
        print(json.dumps({key: round(value, 2) for key, value in runs[-1].items()}), flush=True)
    result = {
        "runs_s": runs,
        "median_s": {key: round(statistics.median(run[key] for run in runs), 2) for key in runs[0]},
    } | sizes(data_dir)
    (DATA / f"{args.name}.json").write_text(json.dumps(result, indent=1))
    print(json.dumps({key: value for key, value in result.items() if key != "runs_s"}, indent=1))


asyncio.run(main())

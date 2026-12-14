"""P-51: the pre-caching stage's time, the derived database's and the usage table's sizes, before and after P-51.

Usage: poetry run python research/P-51/precache.py URL NAME LABEL [--runs N] [--no-usages]

Builds the derived database with every hook (`browl.precache.stage.pre_cache`, generation 1, so dataset `gen-1`, no
imports) into data/NAME-LABEL/, `--runs` times, timing each hook from the stage's progress reports (the last hook's
time includes the build's end) and, where the code has it (P-51's), the entities hook's scan for used annotation
properties (`used_annotation_properties`). Then records `entity`'s rows by type and its undeclared ones, the tables'
and indexes' sizes (SQLite's `dbstat`) and the file's size. Unless `--no-usages`, it then builds the usage table
(`browl.usage_tables.build_file`, `fill_usage_table`) once into the same directory, as research/P-27c/bench.py does,
and records its time, size, rows and the most-used entities. Writes data/NAME-LABEL.json. LABEL names the code: run
it with `PYTHONPATH` set to another checkout's root to time that code (as `before`, main's). Serve the store with the
`browl-fuseki` image, as README.md's Setup says.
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

import browl
import browl.precache.entities as entities_module
from browl.derived import derived_path
from browl.fuseki import FusekiClient
from browl.jobs import JobContext
from browl.jobtypes import Reasoner
from browl.precache.stage import FINISHING, HOOKS, on_thread, pre_cache
from browl.precache.usage_table import Progress, fill_usage_table
from browl.settings import Settings
from browl.usage_tables import build_file, table_path

DATA = Path(__file__).parent / "data"
GENERATION = 1


async def build(url: str, data_dir: Path) -> dict[str, float]:
    """Build the derived database once; return the stage's and each hook's seconds."""
    shutil.rmtree(data_dir, ignore_errors=True)
    settings = Settings.model_validate(
        {"BASE_URL": "http://purl.obolibrary.org/obo/", "AUTH_DISABLED": True, "DATA_DIR": str(data_dir)}
    )
    marks: dict[str, float] = {}
    times: dict[str, float] = {}

    def progress(detail: str, fraction: float | None, iri: str | None) -> None:
        step = FINISHING if detail == FINISHING else detail.split(" · ")[0].split(", ")[-1]
        marks.setdefault(step, time.monotonic())

    original = getattr(entities_module, "used_annotation_properties", None)
    if original is not None:

        async def timed(context):
            start = time.monotonic()
            try:
                return await original(context)
            finally:
                times["used_annotation_properties"] = time.monotonic() - start

        entities_module.used_annotation_properties = timed
    context = JobContext(GENERATION, settings, Reasoner.NONE, on_progress=progress)
    try:
        async with httpx2.AsyncClient(base_url=url, timeout=3600) as http:
            start = time.monotonic()
            await pre_cache(context, http, HOOKS)
            end = time.monotonic()
    finally:
        if original is not None:
            entities_module.used_annotation_properties = original
    hooks = [marks[hook.name] for hook in HOOKS] + [end]
    return (
        {"total": end - start, "header": hooks[0] - start}
        | {hook.name: hooks[i + 1] - hooks[i] for i, hook in enumerate(HOOKS)}
        | times
    )


def sizes(data_dir: Path) -> dict:
    """Return the derived database's rows and sizes."""
    path = derived_path(data_dir, GENERATION)
    with sqlite3.connect(path) as connection:
        types = dict(connection.execute("SELECT type, count(*) FROM entity GROUP BY type ORDER BY type"))
        columns = [row[1] for row in connection.execute("PRAGMA table_info(entity)")]
        undeclared = (
            [iri for (iri,) in connection.execute("SELECT iri FROM entity WHERE undeclared ORDER BY iri")]
            if "undeclared" in columns
            else None
        )
        tables = dict(connection.execute("SELECT name, sum(pgsize) FROM dbstat GROUP BY name ORDER BY name"))
        indexes = dict(connection.execute("SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"))
        type_count = dict(connection.execute("SELECT type, count FROM type_count ORDER BY type"))
    entity = {name: size for name, size in tables.items() if name == "entity" or indexes.get(name) == "entity"}
    return {
        "file_bytes": path.stat().st_size,
        "entities": types,
        "type_count": type_count,
        "undeclared": undeclared,
        "entity_bytes": entity,
        "entity_total_bytes": sum(entity.values()),
        "table_bytes": tables,
    }


async def usages(url: str, data_dir: Path) -> dict:
    """Build the usage table once; return its time, size and rows."""
    async with httpx2.AsyncClient(base_url=url, timeout=3600) as http:
        progress = Progress()
        start = time.monotonic()
        async with on_thread(build_file(data_dir, GENERATION, "bench"), "usage-table") as db:
            await fill_usage_table(FusekiClient(http), "gen-1", (), db, progress)
        end = time.monotonic()
    path = table_path(data_dir, GENERATION)
    with sqlite3.connect(path) as table, sqlite3.connect(derived_path(data_dir, GENERATION)) as derived:
        rows = table.execute("SELECT count(*) FROM usage").fetchone()[0]
        entities = table.execute("SELECT count(*) FROM usage_count").fetchone()[0]
        runs = table.execute("SELECT count(*) FROM usage_subject").fetchone()[0]
        shared = table.execute("SELECT count(*) FROM usage_count WHERE subjects < listed").fetchone()[0]
        top = table.execute("SELECT entity, listed, count FROM usage_count ORDER BY count DESC LIMIT 8").fetchall()
        tables = dict(table.execute("SELECT name, sum(pgsize) FROM dbstat GROUP BY name"))
        named = [
            (derived.execute("SELECT iri FROM entity WHERE id = ?", (entity,)).fetchone()[0], listed, count)
            for entity, listed, count in top
        ]
    return {
        "total_s": round(end - start, 1),
        "scan_s": round(progress.scanned_at - progress.started, 1),
        "write_s": round(end - progress.scanned_at, 1),
        "triples": progress.triples,
        "usages": rows,
        "entities_with_usages": entities,
        "subject_runs": runs,
        "entities_with_runs": shared,
        "top": named,
        "file_bytes": path.stat().st_size,
        "table_bytes": tables,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("name")
    parser.add_argument("label")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--no-usages", action="store_true")
    args = parser.parse_args()
    data_dir = DATA / f"{args.name}-{args.label}"
    runs = []
    for _ in range(args.runs):
        runs.append(await build(args.url, data_dir))
        print(json.dumps({key: round(value, 2) for key, value in runs[-1].items()}), flush=True)
    result = {
        "code": str(Path(browl.__file__).parent),
        "runs_s": runs,
        "median_s": {key: round(statistics.median(run[key] for run in runs), 2) for key in runs[0]},
    } | sizes(data_dir)
    if not args.no_usages:
        result["usage_table"] = await usages(args.url, data_dir)
    (DATA / f"{args.name}-{args.label}.json").write_text(json.dumps(result, indent=1))
    print(json.dumps({key: value for key, value in result.items() if key not in ("runs_s", "table_bytes")}, indent=1))


asyncio.run(main())

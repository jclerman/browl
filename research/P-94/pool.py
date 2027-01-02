"""Time searches in any order in threads and in the pool of search workers (research/P-94/README.md, The workers).

Usage: python research/P-94/pool.py DERIVED_DB

The database is read only, through a link, with its own generation and build keys, so an older build's will do. For each
concurrency, that many clients search in any order, one search after another, for `SECONDS`, while an as-typed search
runs every `PROBE_S`. Then come the pool's overhead, the workers' memory, and the time to replace one.
"""

import asyncio
import sqlite3
import statistics
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from browl.derived import DerivedReader, derived_path, read_meta
from browl.search import MAX_COUNT, SearchBackend, SearchBusyError, SearchQuery, SqliteSearch
from browl.search_pool import SearchPool
from browl.settings import default_search_workers
from browl.worker_pool import process_rss

QUERIES = ["virus influenza a", "sp. virus", "lung lobe"]
FAST = "zzz yyy"
TYPED = "influ"
LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
THREAD_CLIENTS = (1, 2, 4)  # with 6, a search took 27 s on NCBITaxon
POOL_CLIENTS = (1, 2, 4, 12)
SECONDS = 4.0
PROBE_S = 0.02


def any_order(text: str) -> SearchQuery:
    return SearchQuery(text, order=(LABEL,), match="any-order", count_to=MAX_COUNT)


def spread(seconds: list[float]) -> str:
    if not seconds:
        return "none finished"
    ms = sorted(1000 * each for each in seconds)
    return f"median {statistics.median(ms):6.0f}  p95 {ms[int(0.95 * (len(ms) - 1))]:6.0f}  max {ms[-1]:6.0f} ms"


async def timed(backend: SearchBackend, generation: int, query: SearchQuery) -> float:
    began = time.perf_counter()
    await backend.search(generation, query)
    return time.perf_counter() - began


async def load(name: str, backend: SearchBackend, generation: int, clients: int) -> None:
    took: list[float] = []
    typed: list[float] = []
    refused = 0
    began = time.perf_counter()

    async def client(number: int) -> None:
        nonlocal refused
        turn = number
        while time.perf_counter() - began < SECONDS:
            try:
                took.append(await timed(backend, generation, any_order(QUERIES[turn % len(QUERIES)])))
            except SearchBusyError:
                refused += 1
            turn += 1

    async def probe() -> None:
        while True:
            typed.append(await timed(backend, generation, SearchQuery(TYPED, order=(LABEL,))))
            await asyncio.sleep(PROBE_S)

    probing = asyncio.create_task(probe())
    await asyncio.gather(*(client(number) for number in range(clients)))
    elapsed = time.perf_counter() - began
    probing.cancel()
    print(f"{name:8} {clients:3} clients  {len(took) / elapsed:5.1f}/s  {spread(took)}  refused {refused}")
    print(f"{'':21} beside them, as typed: {spread(typed)}  ({len(typed)})", flush=True)


async def main(database: Path) -> None:
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        generation = read_meta(connection).generation
        keys = dict(connection.execute("SELECT component, key FROM build_key"))
    with tempfile.TemporaryDirectory() as directory:
        link = derived_path(Path(directory), generation)
        link.parent.mkdir()
        link.symlink_to(database.resolve())
        reader = DerivedReader(Path(directory), keys)
        size = default_search_workers()
        pool = SearchPool(Path(directory), keys, size, wait_s=5.0, deadline_s=60.0)
        began = time.perf_counter()
        await pool.start()
        print(f"{size} workers, started in {1000 * (time.perf_counter() - began):.0f} ms")

        async def memory() -> str:
            rss = [await process_rss(worker.process.pid) or 0 for worker in pool._workers]
            return f"{min(rss) >> 20} to {max(rss) >> 20} MB each"

        idle = await memory()
        threads, processes = SqliteSearch(reader), SqliteSearch(reader, pool)
        for backend in (threads, processes):
            for text in (*QUERIES, FAST):
                await timed(backend, generation, any_order(text))  # into the file system's cache
        for text in (*QUERIES, FAST):
            for name, backend in (("thread", threads), ("pool", processes)):
                took = [await timed(backend, generation, any_order(text)) for _ in range(9)]
                print(f"alone, {name:7} {text!r:20} {spread(took)}", flush=True)
        for clients in THREAD_CLIENTS:
            await load("threads", threads, generation, clients)
        for clients in POOL_CLIENTS:
            await load("pool", processes, generation, clients)
        print(f"memory: idle {idle}; after these {await memory()}")
        restarts = []
        for _ in range(5):
            worker = await pool.free_worker()
            began = time.perf_counter()
            pool._replace(worker)
            while pool._starting:
                await asyncio.wait(set(pool._starting))
            restarts.append(time.perf_counter() - began)
        print(f"replacing a worker: {spread(restarts)}")
        await pool.close()
        reader.close()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))

"""Tests for the search workers (P-94, DESIGN.md §2.6, Any order): the pool, and what a worker answers.

A worker is held by stopping its process (SIGSTOP), not by a slow search, so nothing depends on how fast one is.
"""

import asyncio
import logging
import os
import signal
import sqlite3
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from browl import search, search_pool, search_worker
from browl.derived import DerivedReader, NotCurrentError, derived_path
from browl.enums import EntityType, SearchMatchedBy
from browl.precache.keys import build_keys
from browl.rdf import IRI
from browl.search import (
    MAX_COUNT,
    SearchBusyError,
    SearchQuery,
    SearchResults,
    SearchTooLongError,
    SqliteSearch,
)
from browl.search_pool import SearchPool
from browl.settings import Settings
from browl.worker_pool import WorkerLostError
from tests.helpers import LABEL, make_app, make_settings, until
from tests.test_search import HOOKS_USED, RDFS_LABEL, XREF, XREF_IRI, build, query
from tests.test_search_page import ANY_ORDER, SEARCH, search_stage
from tests.test_trees import loaded

pytestmark = pytest.mark.anyio

LONG = "lung " + "y " * 200 + "lobe"
VALUES = [
    ("exact", LABEL, LABEL, '"Lung lobe"@en'),
    ("phrase", LABEL, LABEL, '"left lung lobe"@en'),
    ("other", LABEL, LABEL, '"lobe of lung"@en'),
    ("prop", LABEL, LABEL, '"lobe of a lung"@en'),
    ("naïve", LABEL, LABEL, '"lobe de poumon (lung) 細胞"@fr'),
    ("long", LABEL, LABEL, f'"{LONG}"'),
    ("synonym", XREF, XREF, '"lobe x of lung"'),
    *((name, LABEL, LABEL, '"lobe of common lung"@en') for name in ("common1", "common2")),
]
"""The values to search: with `COMMON_MIN` 2, the last is a common one."""
DECLARED = [(name, "ObjectProperty" if name == "prop" else "Class") for name, *_ in VALUES]


@pytest.fixture
async def settings(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Return settings, with `VALUES` in generation 1's derived database."""
    monkeypatch.setattr(search, "COMMON_MIN", 2)
    found = make_settings()
    await build(found, VALUES, DECLARED, deprecated=["phrase"])
    return found


@pytest.fixture
async def started(settings: Settings) -> AsyncIterator[Callable[..., Any]]:
    """Yield a function that starts a pool of one worker, with the settings given; each is closed after the test."""
    pools: list[SearchPool] = []

    async def start(size: int = 1, wait_s: float = 60.0, deadline_s: float = 60.0) -> SearchPool:
        pool = SearchPool(settings.data_dir, build_keys(settings, HOOKS_USED), size, wait_s, deadline_s)
        pools.append(pool)
        await pool.start()
        return pool

    yield start
    for pool in pools:
        await pool.close()


def any_order(text: str = "lung lobe") -> SearchQuery:
    """Return a query in any order of the labels."""
    return SearchQuery(text, order=(RDFS_LABEL,), match="any-order")


def pid(pool: SearchPool) -> int:
    """Return the process ID of a pool's one worker."""
    [worker] = pool._workers
    return worker.process.pid


@contextmanager
def held(pool: SearchPool) -> Iterator[int]:
    """Stop a pool's one worker for the duration, yielding its process ID; it may be killed meanwhile."""
    process_id = pid(pool)
    os.kill(process_id, signal.SIGSTOP)
    try:
        yield process_id
    finally:
        if any(worker.process.pid == process_id for worker in pool._workers):
            os.kill(process_id, signal.SIGCONT)


async def running(pool: SearchPool, query: SearchQuery | None = None) -> asyncio.Task[SearchResults]:
    """Start a search, and return its task once it has a worker."""
    task = asyncio.create_task(pool.search(1, query or any_order()))
    await until(lambda: pool._searches, "the search to take a worker")
    return task


async def test_same_as_in_process(settings: Settings, started: Callable[..., Any]) -> None:
    """Check that a worker answers as the search in this process does, for every kind of result and filter."""
    reader = DerivedReader(settings.data_dir, build_keys(settings, HOOKS_USED))
    here, pooled = SqliteSearch(reader), SqliteSearch(reader, await started())
    queries = [
        query(settings, "lung lobe", match="any-order", count_to=MAX_COUNT),
        query(settings, "lung lobe", match="any-order", limit=2, offset=1),
        query(settings, "lung lobe", match="any-order", types=frozenset({EntityType.OBJECT_PROPERTY})),
        query(settings, "lung lobe", match="any-order", types=frozenset()),
        query(settings, "lung lobe", match="any-order", properties=frozenset({XREF_IRI}), entailed=False),
        query(settings, "lung lobe", match="any-order", deprecated=True),
        query(settings, "細胞 LUNG", match="any-order"),
        query(settings, "qqq zzz", match="any-order", count_to=MAX_COUNT),
    ]
    try:
        for each in queries:
            assert await pooled.search(1, each) == await here.search(1, each)
        everything = await pooled.search(1, queries[0])
    finally:
        reader.close()
    values = [hit.value for hit in everything.hits]
    assert values[:2] == ["Lung lobe", "left lung lobe"] and LONG in values and everything.count == 7
    assert [common.value for common in everything.common] == ["lobe of common lung"]
    # Equal to plain strings, so the comparison above doesn't check their types.
    assert isinstance(everything.hits[0].iri, IRI) and isinstance(everything.hits[0].by, SearchMatchedBy)


async def test_only_several_words_in_any_order(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that only searches of several words in any order use the pool."""
    sent: list[str] = []
    pool = SearchPool(settings.data_dir, {}, 1, 1.0, 1.0)

    async def sent_search(generation: int, query: SearchQuery) -> SearchResults:
        sent.append(query.text)
        return SearchResults((), more=False)

    monkeypatch.setattr(pool, "search", sent_search)
    reader = DerivedReader(settings.data_dir, build_keys(settings, HOOKS_USED))
    backend = SqliteSearch(reader, pool)
    try:
        for each in (any_order(), any_order("lung"), any_order("lung LUNG"), SearchQuery("lung lobe")):
            await backend.search(1, each)
        await backend.search(1, SearchQuery("lung lobe", match="exact"))
    finally:
        reader.close()
    assert sent == ["lung lobe"]


async def test_any_order_kept(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a search in any order is kept for the same query of the same generation, but not one that failed."""
    sent: list[tuple[int, str]] = []
    pool = SearchPool(settings.data_dir, {}, 1, 1.0, 1.0)
    failing = [SearchBusyError()]

    async def sent_search(generation: int, query: SearchQuery) -> SearchResults:
        sent.append((generation, query.text))
        if failing:
            raise failing.pop()
        return SearchResults((), more=False, count=generation)

    monkeypatch.setattr(pool, "search", sent_search)
    backend = SqliteSearch(DerivedReader(settings.data_dir, {}), pool)
    with pytest.raises(SearchBusyError):
        await backend.search(1, any_order())
    for generation, text in ((1, "lung lobe"), (1, "lung lobe"), (1, "lobe lung"), (2, "lung lobe"), (1, "lung lobe")):
        assert (await backend.search(generation, any_order(text))).count == generation
    assert sent == [(1, "lung lobe"), (1, "lung lobe"), (1, "lobe lung"), (2, "lung lobe")]


async def test_not_current(settings: Settings, started: Callable[..., Any]) -> None:
    """Check that a worker checks the database as the web process does, and is kept."""
    pool = await started()
    before = pid(pool)
    with pytest.raises(NotCurrentError, match="doesn't exist"):
        await pool.search(2, any_order())
    derived_path(settings.data_dir, 1).rename(derived_path(settings.data_dir, 2))
    with pytest.raises(NotCurrentError, match="built for generation 1, not 2"):
        await pool.search(2, any_order())
    derived_path(settings.data_dir, 2).rename(derived_path(settings.data_dir, 1))
    pool.command = (pool.command[0], pool.command[1], '{"other": "key"}')
    os.kill(before, signal.SIGKILL)
    [worker] = pool._workers
    await until(lambda: worker.process.returncode is not None, "the worker to end")
    with pytest.raises(NotCurrentError, match="other build keys"):
        await pool.search(1, any_order())


def test_closes_database(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a worker closes the database after each search, so it never keeps a deleted one's space."""
    settings = make_settings()
    asyncio.run(build(settings, VALUES, DECLARED))
    opened: list[sqlite3.Connection] = []
    connect = search_worker.connect

    def spy(*args: Any) -> sqlite3.Connection:
        opened.append(connect(*args))
        return opened[-1]

    monkeypatch.setattr(search_worker, "connect", spy)
    answer = search_worker.prepare(settings.data_dir, build_keys(settings, HOOKS_USED))
    request = search_worker.Request(generation=1, query=any_order()).model_dump_json().encode()
    for _ in range(2):
        assert isinstance(search_worker.REPLY.validate_json(answer(request)), search_worker.FoundReply)
    assert len(opened) == 2
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


async def test_busy(started: Callable[..., Any], caplog: pytest.LogCaptureFixture) -> None:
    """Check that a search is refused once it has waited for its time, and that refusals share a log line."""
    pool = await started(wait_s=0.05)
    with held(pool), caplog.at_level(logging.WARNING):
        first = await running(pool)
        for _ in range(3):
            with pytest.raises(SearchBusyError, match="busy"):
                await pool.search(1, any_order())
    assert (await first).hits
    lines = [record.getMessage() for record in caplog.records]
    assert lines == ["Refused 1 searches in any order: no search worker was free within 0.05 s"]
    assert pool._refused == 2  # for the next line


async def test_waiting_unlimited(started: Callable[..., Any]) -> None:
    """Check that however many searches wait, each is answered."""
    pool = await started()
    with held(pool):
        tasks = [asyncio.create_task(pool.search(1, any_order())) for _ in range(50)]
        await until(lambda: pool._searches, "a search to take the worker")
    assert all(result.hits for result in await asyncio.gather(*tasks))


async def test_deadline(started: Callable[..., Any], caplog: pytest.LogCaptureFixture) -> None:
    """Check that a search past its deadline is stopped and logged, and its worker replaced."""
    pool = await started(deadline_s=0.05)
    with held(pool) as before, pytest.raises(SearchTooLongError, match="too long"):
        await pool.search(1, any_order("lobe lung\nforged"))
    assert "Stopped a search at its deadline, 0.05 s: 'lobe lung\\nforged'" in caplog.text
    pool.deadline_s = 60.0
    assert (await pool.search(1, any_order())).hits
    assert pid(pool) != before


async def test_cancelled_waiting(started: Callable[..., Any]) -> None:
    """Check that a search cancelled while it waits is dropped, and uses no worker."""
    pool = await started()
    with held(pool) as before:
        first = await running(pool)
        waiting = asyncio.create_task(pool.search(1, any_order()))
        await asyncio.sleep(0)  # it starts waiting
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert len(pool._searches) == 1
    assert (await first).hits
    assert (await pool.search(1, any_order())).hits
    assert pid(pool) == before


async def test_cancelled_early(started: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a search cancelled soon after it started is left to finish, and its worker kept."""
    monkeypatch.setattr(search_pool, "FINISH_S", 60.0)
    pool = await started()
    with held(pool) as before:
        task = await running(pool)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool._searches
    await until(lambda: pool._free.qsize() == 1, "the worker to be free again")
    assert pid(pool) == before


async def test_cancelled_late(started: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a search cancelled once it has run for a while is stopped, and its worker replaced."""
    monkeypatch.setattr(search_pool, "FINISH_S", 0.0)
    pool = await started()
    with held(pool) as before:
        task = await running(pool)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await until(lambda: pool._free.qsize() == 1, "a new worker")
        assert pid(pool) != before
    assert (await pool.search(1, any_order())).hits


async def test_worker_lost(started: Callable[..., Any]) -> None:
    """Check that a worker that dies fails its search alone, and is replaced."""
    pool = await started()
    with held(pool) as before:
        task = await running(pool)
        os.kill(before, signal.SIGKILL)
        with pytest.raises(WorkerLostError, match="exit status -9"):
            await task
    assert (await pool.search(1, any_order())).hits


async def test_close(started: Callable[..., Any]) -> None:
    """Check that closing the pool ends its workers and searches, and that it then refuses others."""
    pool = await started(size=2)
    processes = [worker.process for worker in pool._workers]
    for process in processes:
        os.kill(process.pid, signal.SIGSTOP)
    task = await running(pool)
    await pool.close()
    assert all(process.returncode is not None for process in processes)
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(SearchBusyError):
        await pool.search(1, any_order())


def test_app(data_dir: Path) -> None:
    """Check that the app starts its search workers as the settings say, searches with them, and ends them."""
    app = make_app(search_workers=True, settings={"SEARCH_WORKERS": 1, "SEARCH_WAIT_S": 50, "SEARCH_DEADLINE_S": 40})
    with loaded(app, search_stage()) as client:
        pool = app.state.search.pool
        assert (pool.size, pool.wait_s, pool.deadline_s) == (1, 50, 40)
        [worker] = pool._workers
        response = client.get(SEARCH, params=[("q", "muscle heart"), ANY_ORDER])
        assert response.status_code == 200 and "heart</mark> <mark>muscle" in response.text
    assert worker.process.returncode is not None

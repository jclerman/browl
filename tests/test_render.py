"""Tests for the render workers (P-35, DESIGN.md §2.1): the pool, its deadlines, the failure record and the worker."""

import asyncio
import logging
import os
import signal
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

import browl.render
from browl import owl
from browl.render import (
    STRIKES,
    WORKER_ENVIRONMENT,
    FailureKey,
    FailureRecord,
    NoWorkerError,
    Panel,
    RenderFailedError,
    RenderPool,
    process_rss,
    worker_environment,
)
from browl.settings import size_bytes

pytestmark = pytest.mark.anyio

NS = "urn:render:"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
OWL = "http://www.w3.org/2002/07/owl#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
SMALL = (
    f"<{NS}A> <{RDF}type> <{OWL}Class> .\n<{NS}B> <{RDF}type> <{OWL}Class> .\n<{NS}A> <{RDFS}subClassOf> <{NS}B> .\n"
).encode()
"""A fragment whose one axiom is `A SubClassOf B`."""
SLOW_JAVA = 40_000
"""How many annotations on one axiom make the OWLAPI's parse take seconds (it grows with their square): no page sends
so many (`browl.axioms.MAX_FRAGMENT_ANNOTATIONS`)."""
SLOW_PYTHON = 40_000
"""How many usages on a page make their conversion to nodes take seconds."""
KEY = FailureKey(1, f"{NS}A", Panel.OVERVIEW)
FAST_S = 1.0
"""Ample for rendering `SMALL`, which takes milliseconds."""


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    """Run the tests on asyncio, which the pool uses."""
    return "asyncio"


def annotated(count: int) -> bytes:
    """Return a fragment whose axiom `A SubClassOf B` has `count` annotations."""
    lines = [
        SMALL.decode(),
        f"<{NS}note> <{RDF}type> <{OWL}AnnotationProperty> .\n",
        f"_:x <{RDF}type> <{OWL}Axiom> .\n_:x <{OWL}annotatedSource> <{NS}A> .\n",
        f"_:x <{OWL}annotatedProperty> <{RDFS}subClassOf> .\n_:x <{OWL}annotatedTarget> <{NS}B> .\n",
        *(f'_:x <{NS}note> "{i}" .\n' for i in range(count)),
    ]
    return "".join(lines).encode()


def subclasses(count: int) -> tuple[bytes, dict[str, int]]:
    """Return a Usage page's subject fragment of `count` subclasses of A, and its subjects."""
    lines = [f"<{NS}A> <{RDF}type> <{OWL}Class> .\n"]
    for i in range(count):
        lines.append(f"<{NS}C{i}> <{RDF}type> <{OWL}Class> .\n<{NS}C{i}> <{RDFS}subClassOf> <{NS}A> .\n")
    return "".join(lines).encode(), {f"{NS}C{i}": 1 for i in range(count)}


def large_literal(size: int) -> bytes:
    """Return a fragment of a class with a label of `size` characters."""
    return f'<{NS}A> <{RDF}type> <{OWL}Class> .\n<{NS}A> <{RDFS}label> "{"x" * size}" .\n'.encode()


def pool_of(robot_jar: Path, **overrides: Any) -> RenderPool:
    """Return a pool of one worker, by default, with the default settings but those given."""
    arguments: dict[str, Any] = {
        "robot_jar": robot_jar,
        "size": 1,
        "heap": "64m",
        "max_rss": size_bytes("300m"),
        "wait_s": 1.0,
        "deadline_s": 3.0,
    }
    return RenderPool(**(arguments | overrides))


@pytest.fixture
async def started(java: None, robot_jar: Path) -> AsyncIterator[list[RenderPool]]:
    """Yield a list to put pools in, each started when it's put in (`start`); each is closed after the test."""
    pools: list[RenderPool] = []
    yield pools
    for pool in pools:
        await pool.close()


async def start(pools: list[RenderPool], pool: RenderPool) -> RenderPool:
    """Start a pool, kept in `started`'s list to be closed after the test."""
    pools.append(pool)
    await pool.start()
    return pool


def pids(pool: RenderPool) -> set[int]:
    """Return the pool's workers' process IDs."""
    return {worker.process.pid for worker in pool._workers}


async def ready(pool: RenderPool) -> None:
    """Wait until the pool has all its workers free, as after starting a replacement."""
    async with asyncio.timeout(60):
        while pool._free.qsize() < pool.size:
            await asyncio.sleep(0.05)


async def timed[T](awaitable: Awaitable[T]) -> tuple[T, float]:
    """Return what an awaitable returns, and how long it took."""
    began = time.perf_counter()
    result = await awaitable
    return result, time.perf_counter() - began


def test_failure_record() -> None:
    """Check the two strikes: a lost worker fails a key the second time, running out of heap at once."""
    record = FailureRecord()
    other = KEY._replace(panel=Panel.USAGE, page=(1, 50, None))
    record.strike(KEY, out_of_heap=False)
    assert not record.failed(KEY)
    record.strike(KEY, out_of_heap=False)
    assert record.failed(KEY)
    assert not record.failed(other)
    record.strike(other, out_of_heap=True)
    assert record.failed(other)
    assert not record.failed(other._replace(page=(2, 50, None)))  # a Usage page's key includes its page
    record.clear()
    assert not record.failed(KEY) and not record.failed(other)


def test_failure_record_generation() -> None:
    """Check that a key of a newer generation, after a load, clears the older one's."""
    record = FailureRecord()
    record.strike(KEY, out_of_heap=True)
    newer = KEY._replace(generation=2)
    assert not record.failed(newer)
    record.strike(newer, out_of_heap=False)
    assert not record.failed(KEY)
    assert record._strikes == {newer: 1}


def test_worker_environment() -> None:
    """Check that a worker's environment keeps only what Python and Java need."""
    environment = {"PATH": "/bin", "JAVA_HOME": "/java", "OIDC_CLIENT_SECRET": "secret", "BASE_URL": "http://x/"}
    assert worker_environment(environment) == {"PATH": "/bin", "JAVA_HOME": "/java"}


async def test_renders(started: list[RenderPool], robot_jar: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a worker renders both panels' axioms.

    It starts with the worker's JVM options, and a scrubbed environment, which holds none of the app's secrets.
    """
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "not-for-workers")
    spawned: list[dict[str, str]] = []
    spawn = asyncio.create_subprocess_exec

    async def spy(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if "browl.render_worker" in args:
            spawned.append(kwargs["env"])
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(browl.render.asyncio, "create_subprocess_exec", spy)
    pool = await start(started, pool_of(robot_jar))
    [env] = spawned
    assert set(env) <= set(WORKER_ENVIRONMENT) and "not-for-workers" not in env.values()
    [pid] = pids(pool)
    environ = Path(f"/proc/{pid}/environ")  # Linux's, as in the app's image
    if environ.exists():
        assert b"not-for-workers" not in environ.read_bytes()
    ps = await asyncio.create_subprocess_exec("ps", "-o", "command=", "-p", str(pid), stdout=subprocess.PIPE)
    command, _ = await ps.communicate()
    options = "-Xmx64m -XX:+UseSerialGC -XX:TieredStopAtLevel=1 -XX:ReservedCodeCacheSize=32m -Xss512k"
    assert f"-m browl.render_worker {robot_jar} {options} -XX:+ExitOnOutOfMemoryError -Xrs" in command.decode()
    [axiom] = await pool.entity_axioms(KEY, SMALL, f"{NS}A")
    assert isinstance(axiom, owl.SubClassOf) and axiom.manchester == f"<{NS}A> SubClassOf <{NS}B>"
    subject, subjects = subclasses(2)
    by_subject, general = await pool.usage_axioms(KEY._replace(panel=Panel.USAGE), subject, b"", f"{NS}A", subjects)
    assert [len(each) for each in by_subject.values()] == [1, 1] and general == []
    assert pids(pool) == {pid}


async def test_failed_reply(started: list[RenderPool], robot_jar: Path) -> None:
    """Check that a fragment the OWLAPI can't parse fails as in the web process, keeping its worker, unrecorded."""
    pool = await start(started, pool_of(robot_jar))
    before = pids(pool)
    with pytest.raises(browl.render.FragmentError, match="couldn't parse"):
        await pool.entity_axioms(KEY, b"<urn:x> <urn:y", f"{NS}A")
    assert pids(pool) == before
    assert not pool.failures._strikes


@pytest.mark.parametrize("slow", ["java", "python"])
async def test_deadline(
    started: list[RenderPool], robot_jar: Path, caplog: pytest.LogCaptureFixture, slow: str
) -> None:
    """Check that a slow render, in Java or Python, fails at its deadline, and other renders are served meanwhile.

    Its worker is killed and replaced; the render fails for good the second time.
    """
    deadline_s = 1.5
    pool = await start(started, pool_of(robot_jar, size=2, deadline_s=deadline_s))
    if slow == "java":
        key = KEY
        render = lambda: pool.entity_axioms(key, annotated(SLOW_JAVA), f"{NS}A")  # noqa: E731
    else:
        key = KEY._replace(panel=Panel.USAGE, page=(1, 50, None))
        subject, subjects = subclasses(SLOW_PYTHON)
        render = lambda: pool.usage_axioms(key, subject, b"", f"{NS}A", subjects)  # noqa: E731
    before = pids(pool)
    slow_task = asyncio.create_task(timed(render()))
    await asyncio.sleep(0.1)  # the slow render takes its worker
    while not slow_task.done():
        _, took = await timed(pool.entity_axioms(KEY._replace(iri=f"{NS}B"), SMALL, f"{NS}A"))
        assert took < FAST_S
    with pytest.raises(RenderFailedError, match="deadline"):
        await slow_task
    assert not pool.failures.failed(key)
    await ready(pool)
    assert len(pids(pool) & before) == 1  # the slow render's worker was replaced
    with pytest.raises(RenderFailedError, match="deadline"):
        await render()
    assert pool.failures.failed(key)
    with pytest.raises(RenderFailedError, match="failed before"):  # without using a worker
        await render()
    await ready(pool)
    [axiom] = await pool.entity_axioms(KEY._replace(iri=f"{NS}B"), SMALL, f"{NS}A")
    assert axiom.manchester == f"<{NS}A> SubClassOf <{NS}B>"


async def test_out_of_heap(started: list[RenderPool], robot_jar: Path) -> None:
    """Check that a worker that runs out of heap fails only that render, at once and for good, and is replaced."""
    pool = await start(started, pool_of(robot_jar, heap="16m"))
    before = pids(pool)
    with pytest.raises(RenderFailedError, match="exit status 3"):
        await pool.entity_axioms(KEY, large_literal(20_000_000), f"{NS}A")
    assert pool.failures.failed(KEY)
    await ready(pool)
    [axiom] = await pool.entity_axioms(KEY._replace(iri=f"{NS}B"), SMALL, f"{NS}A")
    assert axiom.manchester == f"<{NS}A> SubClassOf <{NS}B>"
    assert pids(pool).isdisjoint(before)


async def test_worker_killed(started: list[RenderPool], robot_jar: Path) -> None:
    """Check that a worker dying any other way, as by the kernel's OOM killer, counts against its input twice."""
    pool = await start(started, pool_of(robot_jar, deadline_s=30.0))
    for strikes in range(1, STRIKES + 1):
        await ready(pool)
        [pid] = pids(pool)
        render = asyncio.create_task(pool.entity_axioms(KEY, annotated(SLOW_JAVA), f"{NS}A"))
        await asyncio.sleep(0.5)
        os.kill(pid, signal.SIGKILL)
        with pytest.raises(RenderFailedError, match=f"exit status {-signal.SIGKILL}"):
            await render
        assert pool.failures._strikes == {KEY: strikes}
    assert pool.failures.failed(KEY)


async def test_no_worker_free(started: list[RenderPool], robot_jar: Path) -> None:
    """Check that a panel waits only so long for a free worker, which isn't recorded against its input."""
    pool = await start(started, pool_of(robot_jar, wait_s=0.2, deadline_s=30.0))
    slow = asyncio.create_task(pool.entity_axioms(KEY, annotated(SLOW_JAVA), f"{NS}A"))
    await asyncio.sleep(0.1)
    other = KEY._replace(iri=f"{NS}B")
    with pytest.raises(NoWorkerError, match=r"within 0\.2 s"):
        await pool.entity_axioms(other, SMALL, f"{NS}A")
    assert not pool.failures._strikes
    slow.cancel()  # a cancelled render's worker is replaced, as it may be mid-render
    with pytest.raises(asyncio.CancelledError):
        await slow
    assert not pool.failures._strikes
    await ready(pool)


async def test_rss_replacement(started: list[RenderPool], robot_jar: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a worker past its resident memory's limit after a render is replaced, the render kept."""
    pool = await start(started, pool_of(robot_jar))
    [pid] = pids(pool)
    rss = await process_rss(pid)
    assert rss is not None and 50 * 2**20 < rss < pool.max_rss
    pool.max_rss = rss // 2
    with caplog.at_level(logging.INFO, logger="browl.render"):
        [axiom] = await pool.entity_axioms(KEY, SMALL, f"{NS}A")
    assert axiom.manchester == f"<{NS}A> SubClassOf <{NS}B>"
    assert "Replacing a render worker whose resident memory" in caplog.text
    await ready(pool)
    assert pid not in pids(pool)
    assert not pool.failures._strikes


@pytest.mark.parametrize("bad", ["invalid", "too-large", "wrong-kind"])
async def test_bad_reply(started: list[RenderPool], robot_jar: Path, monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    """Check that a reply that isn't valid, isn't the kind asked for, or is past its size cap, never reaches the page.

    It counts against its input, and an invalid or oversized one replaces its worker.
    """
    pool = await start(started, pool_of(robot_jar))
    before = pids(pool)
    if bad == "invalid":
        monkeypatch.setattr(browl.render, "REPLY", TypeAdapter(list[int]))
        match = "reply isn't valid"
    elif bad == "too-large":
        monkeypatch.setattr(browl.render, "MAX_REPLY_BYTES", 100)
        match = "more than 100"
    else:
        monkeypatch.setattr(browl.render, "OverviewReply", browl.render.UsageReply)
        match = "replied with overview"
    with pytest.raises(RenderFailedError, match=match):
        await pool.entity_axioms(KEY, SMALL, f"{NS}A")
    assert pool.failures._strikes == {KEY: 1}
    await ready(pool)
    if bad != "wrong-kind":  # it kept its worker: the reply was valid, just not what was asked
        assert pids(pool).isdisjoint(before)


async def test_close(started: list[RenderPool], robot_jar: Path) -> None:
    """Check that closing the pool ends its workers, and that it then renders nothing."""
    pool = await start(started, pool_of(robot_jar, size=2))
    processes = [worker.process for worker in pool._workers]
    await pool.close()
    assert all(process.returncode is not None for process in processes)
    with pytest.raises(NoWorkerError, match="stopped"):
        await pool.entity_axioms(KEY, SMALL, f"{NS}A")


async def test_no_robot_jar(tmp_path: Path) -> None:
    """Check that a missing robot.jar is reported by its setting's name, before any worker starts."""
    with pytest.raises(FileNotFoundError, match="ROBOT_JAR"):
        await pool_of(tmp_path / "robot.jar").start()


async def test_start_fails(started: list[RenderPool], tmp_path: Path) -> None:
    """Check that the pool doesn't start if a worker doesn't, as when robot.jar isn't a jar."""
    jar = tmp_path / "robot.jar"
    jar.write_text("not a jar")
    with pytest.raises(browl.render.WorkerStartError, match="didn't start"):
        await start(started, pool_of(jar, size=2))

"""Tests for the render workers (P-35, DESIGN.md §2.1): the pool, its deadlines, the failure record and the worker."""

import asyncio
import io
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

import browl.axioms
import browl.render
import browl.worker_pool
from browl import owl
from browl.enums import EntityKind, RenderPanel
from browl.rdf import IRI
from browl.render import (
    STRIKES,
    FailureKey,
    FailureRecord,
    NoWorkerError,
    Renderer,
    RenderFailedError,
    RenderPool,
)
from browl.render_worker import (
    REPLY,
    REQUEST,
    FailedReply,
    OverviewReply,
    OverviewRequest,
    Reply,
    Request,
    UsageReply,
)
from browl.settings import size_bytes
from browl.worker import frame, read_frame
from browl.worker_pool import (
    WORKER_ENVIRONMENT,
    WorkerLostError,
    WorkerStartError,
    process_rss,
    worker_environment,
)
from tests.helpers import until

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
KEY = FailureKey(1, f"{NS}A", RenderPanel.OVERVIEW)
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
        "max_input_bytes": 4_000_000,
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


def overview_request(ntriples: bytes) -> bytes:
    """Return an Overview request for A, as JSON, as `RenderPool.call` takes it."""
    return REQUEST.dump_json(OverviewRequest(ntriples=ntriples.decode(), iri=f"{NS}A"))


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
    other = KEY._replace(panel=RenderPanel.USAGE, page=(1, 50, None))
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


def test_failure_record_older_generation() -> None:
    """Check that a late strike of an older generation, from a render begun before a load, is ignored."""
    record = FailureRecord()
    newer = KEY._replace(generation=2)
    record.strike(newer, out_of_heap=False)
    record.strike(newer, out_of_heap=False)
    record.strike(KEY, out_of_heap=False)
    assert record.failed(newer)
    assert record._strikes == {newer: STRIKES}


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

    monkeypatch.setattr(browl.worker_pool.asyncio, "create_subprocess_exec", spy)
    pool = await start(started, pool_of(robot_jar))
    [env] = spawned
    assert set(env) <= set(WORKER_ENVIRONMENT) and "not-for-workers" not in env.values()
    [pid] = pids(pool)
    environ = Path(f"/proc/{pid}/environ")  # Linux's, as in the app's image
    if environ.exists():
        assert b"not-for-workers" not in environ.read_bytes()
    ps = await asyncio.create_subprocess_exec("ps", "-ww", "-o", "command=", "-p", str(pid), stdout=subprocess.PIPE)
    command, _ = await ps.communicate()
    options = "-Xmx64m -XX:+UseSerialGC -XX:TieredStopAtLevel=1 -XX:ReservedCodeCacheSize=32m -Xss512k"
    assert f"-I -m browl.render_worker {robot_jar} {options} -XX:+ExitOnOutOfMemoryError -Xrs" in command.decode()
    [axiom] = await pool.entity_axioms(KEY, SMALL, f"{NS}A")
    assert isinstance(axiom, owl.SubClassOf) and axiom.manchester == f"<{NS}A> SubClassOf <{NS}B>"
    subject, subjects = subclasses(2)
    monkeypatch.setattr(browl.worker_pool, "THREAD_VALIDATION_BYTES", 0)  # validated in a thread, as a large reply is
    by_subject, general = await pool.usage_axioms(
        KEY._replace(panel=RenderPanel.USAGE), subject, b"", f"{NS}A", subjects
    )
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
async def test_deadline(started: list[RenderPool], robot_jar: Path, slow: str) -> None:
    """Check that a slow render, in Java or Python, fails at its deadline, and other renders are served meanwhile.

    Its worker is killed and replaced; the render fails for good the second time.
    """
    deadline_s = 1.5
    pool = await start(started, pool_of(robot_jar, size=2, deadline_s=deadline_s))
    render: Callable[[], Awaitable[object]]  # the two renders return different types; only their failures matter
    if slow == "java":
        key = KEY
        render = lambda: pool.entity_axioms(key, annotated(SLOW_JAVA), f"{NS}A")  # noqa: E731
    else:
        key = KEY._replace(panel=RenderPanel.USAGE, page=(1, 50, None))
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
    [pid] = pids(pool)
    slow = asyncio.create_task(pool.call(overview_request(annotated(SLOW_JAVA))))
    await until(pool._free.empty, "the slow render to take the worker")
    other = KEY._replace(iri=f"{NS}B")
    with pytest.raises(NoWorkerError, match=r"within 0\.2 s"):
        await pool.entity_axioms(other, SMALL, f"{NS}A")
    assert not pool.failures._strikes
    slow.cancel()  # a cancelled call's worker is replaced, as it may be mid-render
    with pytest.raises(asyncio.CancelledError):
        await slow
    assert not pool.failures._strikes
    await ready(pool)
    assert pid not in pids(pool)


async def test_rss_replacement(started: list[RenderPool], robot_jar: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a worker past its resident memory's limit after a render is replaced, the render kept."""
    pool = await start(started, pool_of(robot_jar))
    [pid] = pids(pool)
    rss = await process_rss(pid)
    assert rss is not None and rss > 50 * 2**20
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
        pool.max_reply_bytes = 100
        match = "more than 100"
    else:
        monkeypatch.setattr(browl.render, "OverviewReply", browl.render.UsageReply)
        match = "replied with overview"
    with pytest.raises(RenderFailedError, match=match):
        await pool.entity_axioms(KEY, SMALL, f"{NS}A")
    assert pool.failures._strikes == {KEY: 1}
    await ready(pool)
    if bad == "wrong-kind":  # it kept its worker: the reply was valid, just not what was asked
        assert pids(pool) == before
    else:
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
    with pytest.raises(WorkerStartError, match="didn't start"):
        await start(started, pool_of(jar, size=2))


class Stub(Renderer):
    """A renderer whose calls are recorded, each answered by `answer`, once `go` is set."""

    def __init__(self, answer: Reply | Exception) -> None:
        """Answer every call with `answer`: a reply, or an error to raise."""
        super().__init__()
        self.answer = answer
        self.calls: list[Request] = []
        self.go = asyncio.Event()

    async def call(self, request: bytes) -> Reply:
        """Record the request, and answer it once `go` is set."""
        self.calls.append(REQUEST.validate_json(request))
        await self.go.wait()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def test_shared_render() -> None:
    """Check that requests for one key at once share its render, which a request cancelled leaves to the others."""
    axiom = owl.SubClassOf(
        sub=owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{NS}A")),
        super=owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{NS}B")),
    )
    renderer = Stub(OverviewReply(axioms=[axiom]))
    first, second, cancelled = (asyncio.create_task(renderer.entity_axioms(KEY, SMALL, f"{NS}A")) for _ in range(3))
    other = asyncio.create_task(renderer.entity_axioms(KEY._replace(iri=f"{NS}B"), SMALL, f"{NS}B"))
    await until(lambda: len(renderer.calls) == 2, "the renders to start")
    cancelled.cancel()
    renderer.go.set()
    assert await first == await second == await other == [axiom]
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert [each.iri for each in renderer.calls] == [f"{NS}A", f"{NS}B"]
    assert not renderer._rendering


async def test_shared_render_lost() -> None:
    """Check that requests for one key at once that lose their worker count one strike, not one each."""
    renderer = Stub(WorkerLostError("the worker ended with exit status -9"))
    tasks = [asyncio.create_task(renderer.entity_axioms(KEY, SMALL, f"{NS}A")) for _ in range(3)]
    await until(lambda: renderer.calls, "the render to start")
    renderer.go.set()
    for task in tasks:
        with pytest.raises(RenderFailedError, match="exit status -9"):
            await task
    assert len(renderer.calls) == 1
    assert renderer.failures._strikes == {KEY: 1}


async def test_shared_render_left() -> None:
    """Check that a render all its requests left runs on, its error retrieved, and later requests start their own."""
    renderer = Stub(WorkerLostError("lost"))
    task = asyncio.create_task(renderer.entity_axioms(KEY, SMALL, f"{NS}A"))
    await until(lambda: renderer.calls, "the render to start")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [shared] = renderer._rendering.values()
    renderer.go.set()
    with pytest.raises(RenderFailedError):
        await shared
    assert not renderer._rendering
    assert renderer.failures._strikes == {KEY: 1}


async def test_usage_reply_subjects() -> None:
    """Check that a Usage reply whose subjects aren't the page's counts as a lost worker, not a 500."""
    key = KEY._replace(panel=RenderPanel.USAGE, page=(1, 50, None))
    renderer = Stub(UsageReply(by_subject={f"{NS}C0": []}, general=[]))
    renderer.go.set()
    with pytest.raises(RenderFailedError, match="isn't for the page's subjects"):
        await renderer.usage_axioms(key, SMALL, b"", f"{NS}A", {f"{NS}C0": 1, f"{NS}C1": 1})
    assert renderer.failures._strikes == {key: 1}
    by_subject, _ = await renderer.usage_axioms(key, SMALL, b"", f"{NS}A", {f"{NS}C0": 1})
    assert by_subject == {f"{NS}C0": []}


async def test_failed_reply_logged_safely() -> None:
    """Check that a failed render's message, from the worker, is cut short and quoted, so it can't forge log lines."""
    renderer = Stub(FailedReply(too_many=False, message="bad\nINFO forged" + "x" * 10_000))
    renderer.go.set()
    with pytest.raises(browl.render.FragmentError) as error:
        await renderer.entity_axioms(KEY, SMALL, f"{NS}A")
    message = str(error.value)
    assert "\n" not in message and message.startswith("'bad\\nINFO forged")
    assert len(message) < browl.worker_pool.MAX_LOGGED_CHARS + 10


def test_invalid_reply_message() -> None:
    """Check that a large invalid reply fails fast, and its message is short, never the reply (M1)."""
    payload = b'{"kind":"overview","axioms":[' + b",".join([b"1"] * 500_000) + b"]}"
    with pytest.raises(ValidationError) as error:
        REPLY.validate_json(payload)
    assert error.value.error_count() == 1  # Pydantic would report each of the 500,000 (`owl.FirstErrorOnly`)
    nested = b'{"kind":"usage","general":[],"by_subject":{"s":[{"type":"ObjectUnionOf","operands":[1,1,1]}]}}'
    with pytest.raises(ValidationError) as nested_error:
        REPLY.validate_json(nested)
    assert nested_error.value.error_count() < 5
    message = browl.worker_pool._invalid(error.value)
    assert message.startswith("the worker's reply isn't valid (1 errors), at 'overview.axioms.0'")
    assert len(message) < 200


class FakeProcess:
    """A worker's process that's running, and does nothing."""

    pid = os.getpid()
    returncode = None

    def kill(self) -> None:
        """Do nothing."""

    async def wait(self) -> int:
        """Return at once."""
        return 0


class FakeWorker:
    """A worker that replies to every request with `payload`."""

    def __init__(self, payload: bytes) -> None:
        """Reply with `payload`."""
        self.process = FakeProcess()
        self.payload = payload

    async def exchange(self, request: bytes, max_bytes: int) -> bytes:
        """Return the payload."""
        return self.payload

    def kill(self) -> None:
        """Do nothing."""


async def test_invalid_reply_logged_short(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a large invalid reply, here 1 MB, fails with a short message, not one listing every error (M1)."""
    pool = pool_of(tmp_path / "robot.jar")
    monkeypatch.setattr(pool, "_start_worker", asyncio.Event().wait)  # no replacement starts
    payload = b'{"kind":"overview","axioms":[' + b",".join([b"1"] * 500_000) + b"]}"
    # FakeWorker isn't a Worker: a Worker's process must be a real subprocess (asyncio.subprocess.Process).
    pool._free.put_nowait(FakeWorker(payload))  # type: ignore[arg-type]
    try:
        with pytest.raises(WorkerLostError) as error:
            await pool.call(overview_request(SMALL))
    finally:
        await pool.close()
    assert len(str(error.value)) < 200
    assert str(error.value).startswith("the worker's reply isn't valid (1 errors), at 'overview.axioms.0'")


async def test_process_rss_proc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Check that where there's a `/proc`, a process's RSS is read from it, and is None once the process has ended."""
    monkeypatch.setattr(browl.worker_pool, "_PROC", tmp_path)

    async def no_ps(*args: object, **kwargs: object) -> None:
        raise AssertionError("ps was run")

    monkeypatch.setattr(browl.worker_pool.asyncio, "create_subprocess_exec", no_ps)
    (tmp_path / "12").mkdir()
    (tmp_path / "12" / "status").write_text("Name:\tpython\nVmRSS:\t  2048 kB\n")
    assert await process_rss(12) == 2048 * 1024
    assert await process_rss(13) is None  # ended


async def test_process_rss_ps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Check that without `/proc`, `ps` reads a process's RSS, and that `ps` missing or slow gives None."""
    monkeypatch.setattr(browl.worker_pool, "_PROC", tmp_path / "none")
    assert await process_rss(os.getpid()) is not None
    spawn = asyncio.create_subprocess_exec

    async def slow(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        return await spawn(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)

    monkeypatch.setattr(browl.worker_pool, "PS_TIMEOUT_S", 0.1)
    monkeypatch.setattr(browl.worker_pool.asyncio, "create_subprocess_exec", slow)
    assert await process_rss(os.getpid()) is None

    async def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("ps")

    monkeypatch.setattr(browl.worker_pool.asyncio, "create_subprocess_exec", missing)
    assert await process_rss(os.getpid()) is None


async def test_worker_ended_while_free(started: list[RenderPool], robot_jar: Path) -> None:
    """Check that a free worker that ended, as by the kernel's OOM killer, is replaced, counting against no input."""
    # Its only worker's replacement must start within the wait: about 1.1 s, longer on a busy runner.
    pool = await start(started, pool_of(robot_jar, wait_s=10.0))
    [worker] = pool._workers
    os.kill(worker.process.pid, signal.SIGKILL)
    await until(lambda: worker.process.returncode is not None, "the worker to end")
    [axiom] = await pool.entity_axioms(KEY, SMALL, f"{NS}A")
    assert axiom.manchester == f"<{NS}A> SubClassOf <{NS}B>"
    assert not pool.failures._strikes
    assert worker.process.pid not in pids(pool)


async def test_too_many_axioms(started: list[RenderPool], robot_jar: Path) -> None:
    """Check that a worker's "too many axioms" reply reaches the panel as such, keeping its worker, unrecorded."""
    pool = await start(started, pool_of(robot_jar))
    before = pids(pool)
    count = browl.axioms.MAX_AXIOMS + 1
    lines = [f"<{NS}A> <{RDF}type> <{OWL}Class> .\n"]
    lines += (f"<{NS}B{i}> <{RDF}type> <{OWL}Class> .\n<{NS}A> <{RDFS}subClassOf> <{NS}B{i}> .\n" for i in range(count))
    with pytest.raises(browl.axioms.TooManyAxiomsError, match=f"{count} axioms"):
        await pool.entity_axioms(KEY, "".join(lines).encode(), f"{NS}A")
    assert pids(pool) == before
    assert not pool.failures._strikes


async def test_restart_retries(started: list[RenderPool], robot_jar: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a replacement that doesn't start is tried again, until one does."""
    pool = await start(started, pool_of(robot_jar))
    real = pool._start_worker
    tries: list[int] = []

    async def flaky() -> Any:
        tries.append(1)
        if len(tries) == 1:
            raise WorkerStartError("no luck")
        return await real()

    monkeypatch.setattr(browl.worker_pool, "RESTART_DELAY_S", 0.01)
    monkeypatch.setattr(pool, "_start_worker", flaky)
    worker = pool._free.get_nowait()  # as `call` takes it
    pool._replace(worker)
    await ready(pool)
    assert len(tries) == 2
    assert worker.process.returncode is not None


async def test_close_while_restarting(
    started: list[RenderPool], robot_jar: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that closing the pool while it starts a replacement stops it, and waits for every worker killed."""
    pool = await start(started, pool_of(robot_jar))
    began = asyncio.Event()

    async def stuck() -> Any:
        began.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(pool, "_start_worker", stuck)
    worker = pool._free.get_nowait()  # as `call` takes it
    pool._replace(worker)
    await began.wait()
    await pool.close()
    assert not pool._starting
    assert worker.process.returncode is not None


async def test_start_one_fails(started: list[RenderPool], robot_jar: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that if one worker doesn't start, those that did are killed, and the pool doesn't start."""
    pool = pool_of(robot_jar, size=2)
    real = pool._start_worker
    workers: list[Any] = []

    async def one_fails() -> Any:
        if not workers:
            workers.append(None)
            raise WorkerStartError("no luck")
        worker = await real()
        workers.append(worker)
        return worker

    monkeypatch.setattr(pool, "_start_worker", one_fails)
    with pytest.raises(WorkerStartError, match="no luck"):
        await start(started, pool)
    [_, worker] = workers
    await asyncio.wait_for(worker.process.wait(), 10)
    assert not pool._workers


@pytest.mark.parametrize("failure", ["not-ready", "timeout", "cancelled"])
async def test_start_worker_fails(
    started: list[RenderPool], robot_jar: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Check that a worker that isn't ready, or not in time, or whose start is cancelled, is killed."""
    pool = pool_of(robot_jar)
    started.append(pool)
    spawned: list[asyncio.subprocess.Process] = []
    spawn = asyncio.create_subprocess_exec

    async def spy(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        spawned.append(await spawn(*args, **kwargs))
        return spawned[-1]

    monkeypatch.setattr(browl.worker_pool.asyncio, "create_subprocess_exec", spy)
    if failure == "not-ready":
        monkeypatch.setattr(browl.worker_pool, "READY", b"howdy")
        with pytest.raises(WorkerStartError, match="didn't say it was ready"):
            await pool._start_worker()
    elif failure == "timeout":
        monkeypatch.setattr(browl.worker_pool, "START_TIMEOUT_S", 0.01)
        with pytest.raises(WorkerStartError, match="didn't start"):
            await pool._start_worker()
    else:
        task = asyncio.create_task(pool._start_worker())
        await until(lambda: spawned, "the worker's process to start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    [process] = spawned
    await asyncio.wait_for(process.wait(), 10)
    assert not pool._workers


@pytest.mark.parametrize(("data", "message"), [(b"\x00\x00", "header"), (frame(b"payload")[:-1], "within a frame")])
def test_read_frame_cut_short(data: bytes, message: str) -> None:
    """Check that a stream that ends within a frame is an error, and one that ends between frames isn't."""
    with pytest.raises(EOFError, match=message):
        read_frame(io.BytesIO(data))
    stream = io.BytesIO(frame(b"payload"))
    assert read_frame(stream) == b"payload"
    assert read_frame(stream) is None

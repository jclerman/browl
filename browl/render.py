"""Rendering panels' axioms in render workers: killable processes, each with its own JVM (P-35, DESIGN.md §2.1).

A page's panel sends the triples it fetched to a worker (`browl.render_worker`) through a `Renderer`, and gets back its
axioms as nodes (`browl.owl`), as JSON validated here, never pickled: a worker parses crafted content, and the web
process holds the app's secrets. The app's renderer is a `RenderPool`; tests give the app one of their own.

A panel waits at most `RENDER_WAIT_S` for a free worker (`NoWorkerError`), then at most `RENDER_DEADLINE_S` for its
render; past it, the worker is killed and replaced. A worker that dies on an input, misses its deadline or sends a reply
that isn't valid counts against the input in the `FailureRecord`, which then fails the panel without using a worker
(`RenderFailedError`). Either way only that panel fails, with its short message.
"""

import asyncio
import logging
import os
import sys
from abc import ABC, abstractmethod
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple, Self

from pydantic import ValidationError

from browl import owl
from browl.axioms import TooManyAxiomsError
from browl.owlapi import FragmentError
from browl.process import NO_NETWORK_JAVA_OPTIONS
from browl.render_worker import (
    FRAME_HEADER_BYTES,
    READY,
    REPLY,
    REQUEST,
    FailedReply,
    OverviewReply,
    OverviewRequest,
    Reply,
    Request,
    UsageReply,
    UsageRequest,
)
from browl.settings import Settings, size_bytes

logger = logging.getLogger(__name__)

MAX_REPLY_BYTES = 32 * 2**20
"""The largest reply taken from a worker. A reply's JSON is at most about three times its input's N-Triples
(research/P-35, Crossing the process boundary), and an input is at most `RENDER_MAX_BYTES`, 4 MB by default."""

START_TIMEOUT_S = 60.0
"""The longest a worker may take to be ready; it takes about a second (research/P-35, Starting a worker)."""

RESTART_DELAY_S = 1.0
"""How long to wait before trying again to start a worker in place of one replaced, if starting one failed."""

STRIKES = 2
"""How many times rendering an input may lose its worker, by a missed deadline or any death but running out of heap,
before the input's panel is failed without using a worker."""

OUT_OF_HEAP_STATUS = 3
"""A worker's exit status on running out of heap, from `-XX:+ExitOnOutOfMemoryError`: its input is failed at once."""

WORKER_JAVA_OPTIONS = (
    "-XX:+UseSerialGC",
    "-XX:TieredStopAtLevel=1",
    "-XX:ReservedCodeCacheSize=32m",
    "-Xss512k",
    "-XX:+ExitOnOutOfMemoryError",
    "-Xrs",
    *NO_NETWORK_JAVA_OPTIONS,
)
"""A worker JVM's options, but its heap: the Serial collector and C1 only, which keep a worker small
(research/P-35); exit on running out of heap; and signals left to Python (`browl.render_worker.start_java`)."""

WORKER_ENVIRONMENT = ("PATH", "JAVA_HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
"""The only environment variables a worker gets: what Python and Java need, and none of the app's settings."""


class Panel(StrEnum):
    """A panel whose axioms a worker renders."""

    OVERVIEW = "overview"
    USAGE = "usage"


class FailureKey(NamedTuple):
    """What the failure record counts failures by.

    Attributes:
        generation: The generation whose store the input came from.
        iri: The entity's IRI.
        panel: The panel.
        page: A Usage page's number, size and most usages per subject (`browl.usage_tab.read_usage_tab`); else None.
    """

    generation: int
    iri: str
    panel: Panel
    page: tuple[int, int, int | None] | None = None


class RenderError(Exception):
    """A panel's axioms couldn't be rendered: the panel shows its short message."""


class NoWorkerError(RenderError):
    """No worker was free within `RENDER_WAIT_S`. It says nothing about the input, so it isn't recorded."""


class RenderFailedError(RenderError):
    """Rendering the input lost its worker, now or before, or its key has failed (`FailureRecord`)."""


class WorkerLostError(Exception):
    """A worker died, missed its deadline, or sent a reply that isn't valid, and was killed and replaced.

    Attributes:
        out_of_heap: Whether it ran out of heap (`OUT_OF_HEAP_STATUS`).
    """

    def __init__(self, message: str, out_of_heap: bool = False) -> None:
        """Say why, and whether the worker ran out of heap."""
        super().__init__(message)
        self.out_of_heap = out_of_heap


class FailureRecord:
    """How often rendering each input lost its worker, by `FailureKey`, apart from any page cache (DESIGN.md §2.1).

    Running out of heap fails a key at once; a missed deadline, or any other death, on its `STRIKES`th time, so one
    deadline missed under CPU contention isn't enough. It holds one generation's keys: a key of another, after a load,
    clears it, as does the admin route (`browl.api.clear_caches`).
    """

    def __init__(self) -> None:
        """Start empty."""
        self._strikes: dict[FailureKey, int] = {}
        self._generation: int | None = None

    def failed(self, key: FailureKey) -> bool:
        """Return whether a key has failed, so its panel fails without using a worker."""
        return key.generation == self._generation and self._strikes.get(key, 0) >= STRIKES

    def strike(self, key: FailureKey, out_of_heap: bool) -> None:
        """Count a lost worker against a key."""
        if key.generation != self._generation:
            self.clear()
            self._generation = key.generation
        self._strikes[key] = STRIKES if out_of_heap else self._strikes.get(key, 0) + 1

    def clear(self) -> None:
        """Forget every failure."""
        self._strikes.clear()


class Renderer(ABC):
    """Renders panels' axioms, failing a panel whose key has failed (`FailureRecord`) without rendering it.

    Attributes:
        failures: The failure record.
    """

    def __init__(self) -> None:
        """Start with an empty failure record."""
        self.failures = FailureRecord()

    async def start(self) -> None:  # noqa: B027  (a renderer may need no starting)
        """Get ready to render."""

    async def close(self) -> None:  # noqa: B027
        """Stop rendering, ending whatever the renderer started."""

    async def entity_axioms(self, key: FailureKey, ntriples: bytes, iri: str) -> list[owl.AnyAxiom]:
        """Return an entity's axioms, from the fragment fetched for it (`browl.axioms.entity_axioms`).

        Raises:
            RenderError: They couldn't be rendered.
            FragmentError: The OWLAPI couldn't parse the fragment.
            TooManyAxiomsError: The entity has too many axioms.
        """
        reply = await self._render(key, OverviewRequest(ntriples=ntriples.decode(), iri=iri), OverviewReply)
        return reply.axioms

    async def usage_axioms(
        self,
        key: FailureKey,
        subject: bytes,
        general: bytes,
        iri: str,
        subjects: Mapping[str, int],
        annotations: bytes = b"",
        assertions: bytes = b"",
    ) -> tuple[dict[str, list[owl.AnyAxiom]], list[owl.AnyAxiom]]:
        """Return a Usage tab page's axioms by subject, and the rest (`browl.usage_axioms.usage_axioms`).

        Raises:
            RenderError: They couldn't be rendered.
            FragmentError: The OWLAPI couldn't parse a fragment.
        """
        request = UsageRequest(
            subject=subject.decode(),
            general=general.decode(),
            iri=iri,
            subjects=dict(subjects),
            annotations=annotations.decode(),
            assertions=assertions.decode(),
        )
        reply = await self._render(key, request, UsageReply)
        return reply.by_subject, reply.general

    async def _render[R: OverviewReply | UsageReply](self, key: FailureKey, request: Request, expected: type[R]) -> R:
        if self.failures.failed(key):
            raise RenderFailedError("rendering it failed before")
        try:
            reply = await self.call(REQUEST.dump_json(request))
            if not isinstance(reply, expected | FailedReply):
                raise WorkerLostError(f"the worker replied with {reply.kind}, not {expected.__name__}")
        except WorkerLostError as error:
            self.failures.strike(key, error.out_of_heap)
            raise RenderFailedError(str(error)) from error
        if isinstance(reply, FailedReply):
            raise TooManyAxiomsError(reply.message) if reply.too_many else FragmentError(reply.message)
        return reply

    @abstractmethod
    async def call(self, request: bytes) -> Reply:
        """Render a request (`browl.render_worker.Request`, as JSON) and return the reply.

        Raises:
            NoWorkerError: No worker was free in time.
            WorkerLostError: The worker was lost on the request.
        """


def worker_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Return a worker's environment: `WORKER_ENVIRONMENT`'s variables from an environment, and no others."""
    return {name: environment[name] for name in WORKER_ENVIRONMENT if name in environment}


async def process_rss(pid: int) -> int | None:
    """Return a process's resident memory in bytes, from `/proc` or else `ps`; None if it can't be read."""
    status = Path(f"/proc/{pid}/status")
    try:
        text = await asyncio.to_thread(status.read_text)
    except FileNotFoundError:  # not Linux, such as macOS in development
        ps = await asyncio.create_subprocess_exec(
            "ps", "-o", "rss=", "-p", str(pid), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        output, _ = await ps.communicate()
        found = output.strip()
        return int(found) * 1024 if ps.returncode == 0 and found.isdigit() else None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return None


class _Worker:
    """A worker's process, and the frames to and from it (`browl.render_worker.write_frame`)."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    async def exchange(self, request: bytes, max_bytes: int) -> bytes:
        """Send a request and return the reply.

        Raises:
            WorkerLostError: The worker ended, or its reply is larger than `max_bytes`.
        """
        assert self.process.stdin is not None
        try:
            self.process.stdin.write(len(request).to_bytes(FRAME_HEADER_BYTES) + request)
            await self.process.stdin.drain()
        except ConnectionError:
            raise await self._lost() from None
        return await self.read(max_bytes)

    async def read(self, max_bytes: int) -> bytes:
        """Read a frame's payload.

        Raises:
            WorkerLostError: The worker ended, or the payload is larger than `max_bytes`.
        """
        assert self.process.stdout is not None
        try:
            length = int.from_bytes(await self.process.stdout.readexactly(FRAME_HEADER_BYTES))
            if length > max_bytes:
                raise WorkerLostError(f"the worker's reply is {length:,} bytes, more than {max_bytes:,}")
            return await self.process.stdout.readexactly(length)
        except asyncio.IncompleteReadError:
            raise await self._lost() from None

    async def _lost(self) -> WorkerLostError:
        status = await self.process.wait()
        return WorkerLostError(f"the worker ended with exit status {status}", out_of_heap=status == OUT_OF_HEAP_STATUS)

    def kill(self) -> None:
        """Kill the process, unless it has ended."""
        if self.process.returncode is None:
            self.process.kill()


class WorkerStartError(RuntimeError):
    """A worker didn't start."""


class RenderPool(Renderer):
    """`RENDER_WORKERS` render workers, each a process with its own JVM, rendering one request at a time (§2.1).

    browl's own pool, as `concurrent.futures.ProcessPoolExecutor` breaks entirely when one of its processes is killed.
    A worker lost on a request (`WorkerLostError`), or past `RENDER_WORKER_MAX_RSS` after it, is replaced, without
    limit: the failure record bounds how often one input can cost a worker.

    Args:
        robot_jar: The `robot.jar` the workers' JVMs load.
        size: How many workers.
        heap: Each worker JVM's heap, in `-Xmx` syntax.
        max_rss: The resident memory, in bytes, past which a worker is replaced after its render.
        wait_s: The longest a request waits for a free worker.
        deadline_s: The longest a render may take.
    """

    def __init__(self, robot_jar: Path, size: int, heap: str, max_rss: int, wait_s: float, deadline_s: float) -> None:
        """Make the pool; `start` starts its workers."""
        super().__init__()
        self.robot_jar = robot_jar
        self.size = size
        self.java_options = (f"-Xmx{heap}", *WORKER_JAVA_OPTIONS)
        self.max_rss = max_rss
        self.wait_s = wait_s
        self.deadline_s = deadline_s
        self._free: asyncio.Queue[_Worker] = asyncio.Queue()
        self._workers: set[_Worker] = set()
        self._starting: set[asyncio.Task[None]] = set()
        self._closed = False

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Make a pool as the settings say."""
        return cls(
            settings.robot_jar,
            settings.render_workers,
            settings.render_worker_heap,
            size_bytes(settings.render_worker_max_rss),
            settings.render_wait_s,
            settings.render_deadline_s,
        )

    async def start(self) -> None:
        """Start the workers, and wait until they're ready.

        Raises:
            FileNotFoundError: `robot_jar` doesn't exist.
            WorkerStartError: A worker didn't start.
        """
        if not self.robot_jar.is_file():
            raise FileNotFoundError(f"ROBOT_JAR: no such file: {self.robot_jar}")
        started = await asyncio.gather(*(self._start_worker() for _ in range(self.size)), return_exceptions=True)
        workers = [each for each in started if isinstance(each, _Worker)]
        for each in started:
            if isinstance(each, BaseException):
                for worker in workers:
                    self._discard(worker)
                raise each
        for worker in workers:
            self._free.put_nowait(worker)
        logger.info("Started %d render workers, with %s", self.size, " ".join(self.java_options))

    async def close(self) -> None:
        """Stop starting workers, and kill those running."""
        self._closed = True
        for task in self._starting:
            task.cancel()
        await asyncio.gather(*self._starting, return_exceptions=True)
        for worker in self._workers:
            worker.kill()
        await asyncio.gather(*(worker.process.wait() for worker in self._workers))
        self._workers.clear()

    async def call(self, request: bytes) -> Reply:
        """Render a request in a free worker, killing and replacing it if it's lost on it (`Renderer.call`)."""
        if self._closed:
            raise NoWorkerError("the render workers have stopped")
        try:
            worker = await asyncio.wait_for(self._free.get(), self.wait_s)
        except TimeoutError as error:
            raise NoWorkerError(f"no render worker was free within {self.wait_s} s") from error
        keep = False
        try:
            try:
                async with asyncio.timeout(self.deadline_s):
                    payload = await worker.exchange(request, MAX_REPLY_BYTES)
            except TimeoutError as error:
                raise WorkerLostError(f"the render took longer than its deadline, {self.deadline_s} s") from error
            try:
                reply = REPLY.validate_json(payload)
            except ValidationError as error:
                raise WorkerLostError(f"the worker's reply isn't valid: {error}") from error
            rss = await process_rss(worker.process.pid)
            if rss is not None and rss > self.max_rss:
                logger.info("Replacing a render worker whose resident memory, %d MB, is past its limit", rss >> 20)
            else:
                keep = True
            return reply
        finally:
            if keep and not self._closed:
                self._free.put_nowait(worker)
            else:  # whatever went wrong, even a cancelled request, the worker may be mid-render
                self._replace(worker)

    def _replace(self, worker: _Worker) -> None:
        worker.kill()
        self._workers.discard(worker)
        if self._closed:
            return
        task = asyncio.create_task(self._restart(worker))
        self._starting.add(task)
        task.add_done_callback(self._starting.discard)

    async def _restart(self, old: _Worker) -> None:
        """Start a worker in place of one replaced, trying again until one starts or the pool closes."""
        await old.process.wait()
        while True:
            try:
                worker = await self._start_worker()
            except WorkerStartError:
                logger.exception("Couldn't start a render worker; trying again in %s s", RESTART_DELAY_S)
                await asyncio.sleep(RESTART_DELAY_S)
                continue
            if self._closed:
                worker.kill()
                await worker.process.wait()
                return
            self._free.put_nowait(worker)
            return

    async def _start_worker(self) -> _Worker:
        """Start a worker's process, and wait until it's ready.

        Raises:
            WorkerStartError: It didn't start, or wasn't ready within `START_TIMEOUT_S`.
        """
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "browl.render_worker",
                str(self.robot_jar),
                *self.java_options,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                env=worker_environment(os.environ),
            )
        except OSError as error:
            raise WorkerStartError(f"a render worker's process didn't start: {error}") from error
        worker = _Worker(process)
        self._workers.add(worker)
        try:
            async with asyncio.timeout(START_TIMEOUT_S):
                ready = await worker.read(len(READY))
            if ready != READY:
                raise WorkerStartError("a render worker didn't say it was ready")
        except (WorkerLostError, TimeoutError) as error:
            self._discard(worker)
            raise WorkerStartError(f"a render worker didn't start: {error}") from error
        except BaseException:
            self._discard(worker)
            raise
        return worker

    def _discard(self, worker: _Worker) -> None:
        worker.kill()
        self._workers.discard(worker)

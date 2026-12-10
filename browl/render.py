"""Rendering panels' axioms in render workers: killable processes, each with its own JVM (P-35, DESIGN.md §2.1).

A page's panel sends the triples it fetched to a worker (`browl.render_worker`) through a `Renderer`, and gets back its
axioms as nodes (`browl.owl`), as JSON validated here, never pickled: a worker parses crafted content, and the web
process holds the app's secrets. The app's renderer is a `RenderPool`; tests give the app one of their own.

A panel waits at most `RENDER_WAIT_S` for a free worker (`NoWorkerError`), then at most `RENDER_DEADLINE_S` for its
render; past it, the worker is killed and replaced. A worker that dies on an input, misses its deadline or sends a reply
that isn't valid counts against the input in the `FailureRecord`, which then fails the panel without using a worker
(`RenderFailedError`). Either way only that panel fails, with its short message. Concurrent requests for one input
share its render, so it costs at most one worker at a time.
"""

import asyncio
import functools
import logging
import os
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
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
    frame,
)
from browl.settings import Settings, size_bytes

logger = logging.getLogger(__name__)

REPLY_SIZE_FACTOR = 3
"""How many times its input's size (`RENDER_MAX_BYTES`) a reply may be, 12 MB at the default. A reply's JSON was at
most 2.3 times its input's N-Triples (research/P-35, Crossing the process boundary); this leaves a margin."""

THREAD_VALIDATION_BYTES = 2**20
"""The size from which a reply is validated in a thread: validating a large one, which runs Pydantic's Python
validators, held the event loop for a third of a second, and in a thread for under a tenth."""

MAX_LOGGED_CHARS = 500
"""The most characters of a worker's text, such as a failed render's message, that a log line shows."""

PS_TIMEOUT_S = 5.0
"""The longest `ps` may take to read a worker's resident memory, where there's no `/proc`."""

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

type UsagePageKey = tuple[int, int, int | None]
"""A Usage page's number, size and most usages per subject (`browl.usage_tab.read_usage_tab`)."""

_PROC = Path("/proc")  # Linux's, as in the app's image; elsewhere, such as macOS in development, `ps` reads RSS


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
        page: A Usage page's key (`UsagePageKey`); else None.
        without_annotations: Whether the input is the Overview's fragment without its annotations, read again when
            the fragment with them failed (`browl.overview`).
    """

    generation: int
    iri: str
    panel: Panel
    page: UsagePageKey | None = None
    without_annotations: bool = False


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
    deadline missed under CPU contention isn't enough. It holds one generation's keys: a key of a newer one, after a
    load, clears it, and one of an older one, from a render begun before the load, is ignored; so does the admin route
    (`browl.api.clear_caches`).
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
        if self._generation is not None and key.generation < self._generation:
            return
        if key.generation != self._generation:
            self.clear()
            self._generation = key.generation
        self._strikes[key] = STRIKES if out_of_heap else self._strikes.get(key, 0) + 1

    def clear(self) -> None:
        """Forget every failure."""
        self._strikes.clear()


def logged_text(text: str) -> str:
    r"""Return a worker's text as a log line shows it: cut short, and quoted, so its newlines can't forge log lines.

    Examples:
        >>> print(logged_text("line\nforged"))
        'line\nforged'
    """
    return repr(text if len(text) <= MAX_LOGGED_CHARS else f"{text[:MAX_LOGGED_CHARS]}…")


class Renderer(ABC):
    """Renders panels' axioms, failing a panel whose key has failed (`FailureRecord`) without rendering it.

    Requests for one key at once share its render, which is the same input, so a crafted panel requested many times
    at once costs one worker, and one strike. A request cancelled leaves the render to the others; one that all its
    requests have left runs on until its reply or its deadline, its reply unused.

    Attributes:
        failures: The failure record.
    """

    def __init__(self) -> None:
        """Start with an empty failure record."""
        self.failures = FailureRecord()
        self._rendering: dict[FailureKey, asyncio.Task[Reply]] = {}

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

        def check(reply: UsageReply) -> str | None:
            if reply.by_subject.keys() != request.subjects.keys():
                return "the worker's reply isn't for the page's subjects"
            return None

        reply = await self._render(key, request, UsageReply, check)
        return reply.by_subject, reply.general

    async def _render[R: OverviewReply | UsageReply](
        self, key: FailureKey, request: Request, expected: type[R], check: Callable[[R], str | None] | None = None
    ) -> R:
        """Render a request, or share the render of its key already running (`Renderer`).

        `check` says what's wrong with a reply of the kind expected, if anything, which counts as a lost worker.
        """
        if self.failures.failed(key):
            raise RenderFailedError("rendering it failed before")
        task = self._rendering.get(key)
        if task is None:
            task = asyncio.create_task(self._rendered(key, request, expected, check))
            self._rendering[key] = task
            task.add_done_callback(functools.partial(self._done, key))
        reply = await asyncio.shield(task)
        if isinstance(reply, FailedReply):
            message = logged_text(reply.message)
            raise TooManyAxiomsError(message) if reply.too_many else FragmentError(message)
        assert isinstance(reply, expected)
        return reply

    async def _rendered[R: OverviewReply | UsageReply](
        self, key: FailureKey, request: Request, expected: type[R], check: Callable[[R], str | None] | None
    ) -> Reply:
        """Render a request, counting a lost worker, a reply of another kind or one `check` refuses against its key."""
        try:
            reply = await self.call(REQUEST.dump_json(request))
            if isinstance(reply, FailedReply):
                return reply
            if not isinstance(reply, expected):
                raise WorkerLostError(f"the worker replied with {reply.kind}, not {expected.__name__}")
            if check is not None and (problem := check(reply)) is not None:
                raise WorkerLostError(problem)
        except WorkerLostError as error:
            self.failures.strike(key, error.out_of_heap)
            raise RenderFailedError(str(error)) from error
        return reply

    def _done(self, key: FailureKey, task: asyncio.Task[Reply]) -> None:
        if self._rendering.get(key) is task:
            del self._rendering[key]
        if not task.cancelled():
            task.exception()  # retrieved, so a render all its requests left isn't logged as never retrieved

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
    """Return a process's resident memory in bytes, from `/proc` if there is one, else `ps`; None if it can't be read.

    It can't, for one, once the process has ended.
    """
    if _PROC.is_dir():
        try:
            text = (_PROC / str(pid) / "status").read_text()  # a small file in memory: no need for a thread
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
        return None
    try:
        ps = await asyncio.create_subprocess_exec(
            "ps", "-o", "rss=", "-p", str(pid), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return None
    try:
        async with asyncio.timeout(PS_TIMEOUT_S):
            output, _ = await ps.communicate()
    except TimeoutError:
        ps.kill()
        await ps.wait()
        return None
    found = output.strip()
    return int(found) * 1024 if ps.returncode == 0 and found.isdigit() else None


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
            self.process.stdin.write(frame(request))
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
    limit: the failure record bounds how often one input can cost a worker. So is a free worker found ended, as by the
    kernel's OOM killer, which counts against no input.

    Args:
        robot_jar: The `robot.jar` the workers' JVMs load.
        size: How many workers.
        heap: Each worker JVM's heap, in `-Xmx` syntax.
        max_rss: The resident memory, in bytes, past which a worker is replaced after its render.
        wait_s: The longest a request waits for a free worker.
        deadline_s: The longest a render may take.
        max_input_bytes: The largest input a worker is given (`RENDER_MAX_BYTES`); a reply may be `REPLY_SIZE_FACTOR`
            times it.
    """

    def __init__(
        self,
        robot_jar: Path,
        size: int,
        heap: str,
        max_rss: int,
        wait_s: float,
        deadline_s: float,
        max_input_bytes: int,
    ) -> None:
        """Make the pool; `start` starts its workers."""
        super().__init__()
        self.robot_jar = robot_jar
        self.size = size
        self.java_options = (f"-Xmx{heap}", *WORKER_JAVA_OPTIONS)
        self.max_rss = max_rss
        self.wait_s = wait_s
        self.deadline_s = deadline_s
        self.max_reply_bytes = REPLY_SIZE_FACTOR * max_input_bytes
        self._free: asyncio.Queue[_Worker] = asyncio.Queue()
        self._workers: set[_Worker] = set()
        self._killed: set[_Worker] = set()  # killed, maybe not yet ended, for `close` to wait for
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
            settings.render_max_bytes,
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
                    self._kill(worker)
                raise each
        for worker in workers:
            self._free.put_nowait(worker)
        logger.info("Started %d render workers, with %s", self.size, " ".join(self.java_options))

    async def close(self) -> None:
        """Stop rendering and starting workers, and kill those running, waiting until they've ended."""
        self._closed = True
        for task in [*self._starting, *self._rendering.values()]:
            task.cancel()
        await asyncio.gather(*self._starting, *self._rendering.values(), return_exceptions=True)
        for worker in list(self._workers):
            self._kill(worker)
        await asyncio.gather(*(worker.process.wait() for worker in self._killed))
        self._killed.clear()

    async def call(self, request: bytes) -> Reply:
        """Render a request in a free worker, killing and replacing it if it's lost on it (`Renderer.call`)."""
        if self._closed:
            raise NoWorkerError("the render workers have stopped")
        worker = await self._free_worker()
        keep = False
        try:
            try:
                async with asyncio.timeout(self.deadline_s):
                    payload = await worker.exchange(request, self.max_reply_bytes)
            except TimeoutError as error:
                raise WorkerLostError(f"the render took longer than its deadline, {self.deadline_s} s") from error
            try:
                if len(payload) < THREAD_VALIDATION_BYTES:
                    reply = REPLY.validate_json(payload)
                else:
                    reply = await asyncio.to_thread(REPLY.validate_json, payload)
            except ValidationError as error:
                raise WorkerLostError(_invalid(error)) from error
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

    async def _free_worker(self) -> _Worker:
        """Return a free worker, within `wait_s`, replacing any found ended, as by the kernel's OOM killer, unrecorded.

        Raises:
            NoWorkerError: No worker was free in time.
        """
        deadline = asyncio.get_running_loop().time() + self.wait_s
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    worker = await self._free.get()
            except TimeoutError as error:
                raise NoWorkerError(f"no render worker was free within {self.wait_s} s") from error
            if worker.process.returncode is None:
                return worker
            status = worker.process.returncode
            logger.warning("Replacing a render worker that ended while free, with exit status %d", status)
            self._replace(worker)

    def _kill(self, worker: _Worker) -> None:
        worker.kill()
        self._workers.discard(worker)
        self._killed = {each for each in self._killed if each.process.returncode is None}
        self._killed.add(worker)

    def _replace(self, worker: _Worker) -> None:
        self._kill(worker)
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
                "-I",  # isolated: the working directory, PYTHONPATH and the user's site-packages aren't on its path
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
            self._kill(worker)
            raise WorkerStartError(f"a render worker didn't start: {error}") from error
        except BaseException:
            self._kill(worker)
            raise
        return worker


def _invalid(error: ValidationError) -> str:
    """Return why a reply isn't valid: how many errors, and the first, never the reply, which may be large.

    Its models stop at the first error in each container (`browl.owl.FirstErrorOnly`), so there are few.
    """
    first = error.errors(include_url=False, include_context=False, include_input=False)[0]
    where = ".".join(str(each) for each in first["loc"])
    return f"the worker's reply isn't valid ({error.error_count()} errors), at {logged_text(where)}: {first['msg']}"

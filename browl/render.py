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
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple, Self

from browl import owl
from browl.axioms import TooManyAxiomsError
from browl.enums import RenderPanel
from browl.owlapi import FragmentError
from browl.process import NO_NETWORK_JAVA_OPTIONS
from browl.render_worker import (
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
from browl.usages import OneSubject
from browl.worker_pool import NoFreeWorkerError, WorkerLostError, WorkerPool, logged_text

logger = logging.getLogger(__name__)

REPLY_SIZE_FACTOR = 3
"""How many times its input's size (`RENDER_MAX_BYTES`) a reply may be, 12 MB at the default. A reply's JSON was at
most 2.3 times its input's N-Triples (research/P-35, Crossing the process boundary); this leaves a margin."""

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

type UsagePageKey = tuple[int, int, int | OneSubject | None]
"""A Usage page's number and size, and its most usages per subject or its one subject, if it has either
(`browl.usage_tab.read_usage_tab`)."""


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
    panel: RenderPanel
    page: UsagePageKey | None = None
    without_annotations: bool = False


class RenderError(Exception):
    """A panel's axioms couldn't be rendered: the panel shows its short message."""


class NoWorkerError(RenderError):
    """No worker was free within `RENDER_WAIT_S`. It says nothing about the input, so it isn't recorded."""


class RenderFailedError(RenderError):
    """Rendering the input lost its worker, now or before, or its key has failed (`FailureRecord`)."""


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
            self.failures.strike(key, out_of_heap=error.status == OUT_OF_HEAP_STATUS)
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


class RenderPool(WorkerPool[Reply], Renderer):
    """`RENDER_WORKERS` render workers, each with its own JVM, rendering one request at a time (§2.1).

    The failure record bounds how often one input can cost a worker, lost on it or past `RENDER_WORKER_MAX_RSS`
    after it.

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
        Renderer.__init__(self)
        self.robot_jar = robot_jar
        self.java_options = (f"-Xmx{heap}", *WORKER_JAVA_OPTIONS)
        WorkerPool.__init__(
            self,
            logger,
            "render",
            ("browl.render_worker", str(robot_jar), *self.java_options),
            size=size,
            wait_s=wait_s,
            deadline_s=deadline_s,
            max_rss=max_rss,
            max_reply_bytes=REPLY_SIZE_FACTOR * max_input_bytes,
        )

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
        await super().start()
        logger.info("Started %d render workers, with %s", self.size, " ".join(self.java_options))

    async def call(self, request: bytes) -> Reply:
        """Render a request in a free worker, killing and replacing it if it's lost on it (`Renderer.call`)."""
        try:
            return await self.exchange(await self.free_worker(), request)
        except NoFreeWorkerError as error:
            raise NoWorkerError(str(error)) from error

    def parse(self, payload: bytes) -> Reply:
        """Validate a reply's JSON."""
        return REPLY.validate_json(payload)

    def running(self) -> list[asyncio.Task[Reply]]:
        """Return the renders running."""
        return list(self._rendering.values())

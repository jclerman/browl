"""Pools of worker processes, killable, for work that could stall the web process (DESIGN.md §2.1).

A `WorkerPool` starts its workers (`browl.worker`), gives each one request at a time, and replaces those it loses. What
they do is its subclass's: rendering panels (`browl.render.RenderPool`) or searching (`browl.search_pool.SearchPool`).
Requests and replies are JSON, and a reply is validated, never unpickled: a worker may read crafted content, and the web
process holds the app's secrets.
"""

import asyncio
import logging
import os
import sys
from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from browl.worker import FRAME_HEADER_BYTES, READY, frame

THREAD_VALIDATION_BYTES = 2**20
"""The size from which a reply is validated in a thread: validating a large one, which runs Pydantic's Python
validators, held the event loop for a third of a second, and in a thread for under a tenth."""

MAX_LOGGED_CHARS = 500
"""The most characters of a text, such as a failed render's message, that a log line shows."""

PS_TIMEOUT_S = 5.0
"""The longest `ps` may take to read a worker's resident memory, where there's no `/proc`."""

START_TIMEOUT_S = 60.0
"""The longest a worker may take to be ready; a render worker takes about a second (research/P-35)."""

RESTART_DELAY_S = 1.0
"""How long to wait before trying again to start a worker in place of one replaced, if starting one failed."""

WORKER_ENVIRONMENT = ("PATH", "JAVA_HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
"""The only environment variables a worker gets: what Python and Java need, and none of the app's settings."""

_PROC = Path("/proc")  # Linux's, as in the app's image; elsewhere, such as macOS in development, `ps` reads RSS


class NoFreeWorkerError(Exception):
    """No worker was free in time, or the pool has closed."""


class WorkerLostError(Exception):
    """A worker died, missed its deadline, or sent a reply that isn't valid, and was killed and replaced.

    Attributes:
        status: Its exit status, if it died.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        """Say why, and with what exit status."""
        super().__init__(message)
        self.status = status


class DeadlineError(WorkerLostError):
    """A worker missed its deadline on a request."""


def logged_text(text: str) -> str:
    r"""Return a text, such as a worker's, as a log line shows it: cut short, and quoted, so it can't forge log lines.

    Examples:
        >>> print(logged_text("line\nforged"))
        'line\nforged'
    """
    return repr(text if len(text) <= MAX_LOGGED_CHARS else f"{text[:MAX_LOGGED_CHARS]}…")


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


class Worker:
    """A worker's process, and the frames to and from it (`browl.worker.frame`)."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        """Wrap a process."""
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
        return WorkerLostError(f"the worker ended with exit status {status}", status)

    def kill(self) -> None:
        """Kill the process, unless it has ended."""
        if self.process.returncode is None:
            self.process.kill()


class WorkerStartError(RuntimeError):
    """A worker didn't start."""


class WorkerPool[R](ABC):
    """Worker processes, each answering one request at a time with an `R`.

    browl's own pool, as `concurrent.futures.ProcessPoolExecutor` breaks entirely when one of its processes is killed.
    A worker lost on a request (`WorkerLostError`), or past `max_rss` after it, is replaced, without limit. So is a free
    worker found ended, as by the kernel's OOM killer.

    Args:
        logger: The logger for what happens to the workers.
        kind: What a worker does to a request, e.g. "render", for messages.
        command: The workers' module, which calls `browl.worker.run`, and its arguments.
        size: How many workers.
        wait_s: The longest a request waits for a free worker.
        deadline_s: The longest a worker may take over a request.
        max_rss: The resident memory, in bytes, past which a worker is replaced after a request.
        max_reply_bytes: The largest reply accepted.
    """

    def __init__(
        self,
        logger: logging.Logger,
        kind: str,
        command: Collection[str],
        *,
        size: int,
        wait_s: float,
        deadline_s: float,
        max_rss: int,
        max_reply_bytes: int,
    ) -> None:
        """Make the pool; `start` starts its workers."""
        self.logger = logger
        self.kind = kind
        self.command = command
        self.size = size
        self.wait_s = wait_s
        self.deadline_s = deadline_s
        self.max_rss = max_rss
        self.max_reply_bytes = max_reply_bytes
        self._free: asyncio.Queue[Worker] = asyncio.Queue()
        self._workers: set[Worker] = set()
        self._killed: set[Worker] = set()  # killed, maybe not yet ended, for `close` to wait for
        self._starting: set[asyncio.Task[None]] = set()
        self._closed = False

    @abstractmethod
    def parse(self, payload: bytes) -> R:
        """Return a reply from its JSON.

        Raises:
            ValidationError: It isn't valid.
        """

    @abstractmethod
    def running(self) -> Collection[asyncio.Task[Any]]:
        """Return the tasks that use workers, for `close` to cancel."""

    async def start(self) -> None:
        """Start the workers, and wait until they're ready.

        Raises:
            WorkerStartError: A worker didn't start.
        """
        started = await asyncio.gather(*(self._start_worker() for _ in range(self.size)), return_exceptions=True)
        workers = [each for each in started if isinstance(each, Worker)]
        for each in started:
            if isinstance(each, BaseException):
                for worker in workers:
                    self._kill(worker)
                raise each
        for worker in workers:
            self._free.put_nowait(worker)

    async def close(self) -> None:
        """Stop answering requests and starting workers, and kill those running, waiting until they've ended."""
        self._closed = True
        tasks = [*self._starting, *self.running()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for worker in list(self._workers):
            self._kill(worker)
        await asyncio.gather(*(worker.process.wait() for worker in self._killed))
        self._killed.clear()

    async def exchange(self, worker: Worker, request: bytes) -> R:
        """Send a request to a worker from `free_worker`, and return its reply, then put the worker back.

        If the worker is lost on the request, or the exchange is cancelled, it's killed and replaced instead.

        Raises:
            DeadlineError: It took longer than `deadline_s`.
            WorkerLostError: The worker was lost on it otherwise.
        """
        keep = False
        try:
            try:
                async with asyncio.timeout(self.deadline_s):
                    payload = await worker.exchange(request, self.max_reply_bytes)
            except TimeoutError as error:
                raise DeadlineError(f"the {self.kind} took longer than its deadline, {self.deadline_s} s") from error
            try:
                if len(payload) < THREAD_VALIDATION_BYTES:
                    reply = self.parse(payload)
                else:
                    reply = await asyncio.to_thread(self.parse, payload)
            except ValidationError as error:
                raise WorkerLostError(_invalid(error)) from error
            rss = await process_rss(worker.process.pid)
            if rss is not None and rss > self.max_rss:
                self.logger.info(
                    "Replacing a %s worker whose resident memory, %d MB, is past its limit", self.kind, rss >> 20
                )
            else:
                keep = True
            return reply
        finally:
            if keep and not self._closed:
                self._free.put_nowait(worker)
            else:  # whatever went wrong, even a cancelled request, the worker may be mid-request
                self._replace(worker)

    async def free_worker(self) -> Worker:
        """Take a free worker, within `wait_s`, replacing any found ended, as by the kernel's OOM killer.

        `exchange` puts it back.

        Raises:
            NoFreeWorkerError: No worker was free in time, or the pool has closed.
        """
        if self._closed:
            raise NoFreeWorkerError(f"the {self.kind} workers have stopped")
        deadline = asyncio.get_running_loop().time() + self.wait_s
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    worker = await self._free.get()
            except TimeoutError as error:
                raise NoFreeWorkerError(f"no {self.kind} worker was free within {self.wait_s} s") from error
            if worker.process.returncode is None:
                return worker
            status = worker.process.returncode
            self.logger.warning("Replacing a %s worker that ended while free, with exit status %d", self.kind, status)
            self._replace(worker)

    def _kill(self, worker: Worker) -> None:
        worker.kill()
        self._workers.discard(worker)
        self._killed = {each for each in self._killed if each.process.returncode is None}
        self._killed.add(worker)

    def _replace(self, worker: Worker) -> None:
        self._kill(worker)
        if self._closed:
            return
        task = asyncio.create_task(self._restart(worker))
        self._starting.add(task)
        task.add_done_callback(self._starting.discard)

    async def _restart(self, old: Worker) -> None:
        """Start a worker in place of one replaced, trying again until one starts or the pool closes."""
        await old.process.wait()
        while True:
            try:
                worker = await self._start_worker()
            except WorkerStartError:
                self.logger.exception("Couldn't start a %s worker; trying again in %s s", self.kind, RESTART_DELAY_S)
                await asyncio.sleep(RESTART_DELAY_S)
                continue
            if self._closed:
                worker.kill()
                await worker.process.wait()
                return
            self._free.put_nowait(worker)
            return

    async def _start_worker(self) -> Worker:
        """Start a worker's process, and wait until it's ready.

        Raises:
            WorkerStartError: It didn't start, or wasn't ready within `START_TIMEOUT_S`.
        """
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",  # isolated: the working directory, PYTHONPATH and the user's site-packages aren't on its path
                "-m",
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                env=worker_environment(os.environ),
            )
        except OSError as error:
            raise WorkerStartError(f"a {self.kind} worker's process didn't start: {error}") from error
        worker = Worker(process)
        self._workers.add(worker)
        try:
            async with asyncio.timeout(START_TIMEOUT_S):
                ready = await worker.read(len(READY))
            if ready != READY:
                raise WorkerStartError(f"a {self.kind} worker didn't say it was ready")
        except (WorkerLostError, TimeoutError) as error:
            self._kill(worker)
            raise WorkerStartError(f"a {self.kind} worker didn't start: {error}") from error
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

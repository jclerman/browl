"""The tool sandbox's runner (P-30): runs ROBOT and the OFN lister for the app, in a container with no network.

`python -m browl.sandbox SOCKET_PATH JOBS_DIR` serves runs on a Unix socket that only its user can use, once it has
checked that it can't write to the jobs volume, `JOBS_DIR`, but only to its outbox (`check_jobs_volume`, P-64). A run
is one connection: the client sends a `browl.process.Request` as one JSON line; the runner starts the command as
`browl.process.run_process` does, in its own process group with `tool_environment()` and `env`, and sends each output
line as a `Reply`, `{"line": "..."}`. Once the process ends, or the client closes its side of the connection, the runner
stops what's left of the group and sends `{"status": <exit status>}`. A request it can't run gets `{"error": "..."}`.

On SIGTERM or SIGINT, the runner kills every process group it started, refuses new runs, and waits for those still
starting, killing each group as it starts, before it exits (#227).

The client (`run_process` with `sandbox`) keeps the time limit and the free-space watch.
"""

import asyncio
import logging
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path

from browl.outbox import OUTBOX_DIR
from browl.process import READ_BYTES, Reply, Request, output_lines, start_process, stop_group

logger = logging.getLogger(__name__)

STARTS_S = 10.0
"""How long the runner, stopping, waits for runs still starting; only a guard against a hang, since starts are quick."""


class Runner:
    """Runs each connection's command, and stops every process group it started when it shuts down.

    Attributes:
        processes: The processes running.
        stopping: Whether `kill_all` has run, so no run starts, and a process still starting is killed once it has.
    """

    def __init__(self) -> None:  # noqa: D107
        self.processes: set[asyncio.subprocess.Process] = set()
        self.stopping = False
        self._starting = 0
        self._starts_ended = asyncio.Event()  # set once stopping with no process starting

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve one run."""
        try:
            await self._run(reader, writer)
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def kill_all(self) -> None:
        """Kill every process group still running, and any that starts later; refuse new runs."""
        self.stopping = True
        for process in self.processes:
            _kill_group(process)
        self._note_starts()

    async def wait_for_starts(self) -> None:
        """Wait, after `kill_all`, for the processes still starting to start, and so be killed.

        Stopping the event loop would cancel a start, and asyncio then kills only the process, not its group (#227).
        No start begins once `stopping` is set, and one in progress doesn't wait on the process, so this ends quickly;
        if it takes `STARTS_S`, it logs a warning and returns.
        """
        try:
            async with asyncio.timeout(STARTS_S):
                await self._starts_ended.wait()
        except TimeoutError:
            logger.warning("Runs still starting after %s s: %d", STARTS_S, self._starting)

    def _note_starts(self) -> None:
        if self.stopping and not self._starting:
            self._starts_ended.set()

    async def _start(self, request: Request) -> asyncio.subprocess.Process:
        """Start a request's process, unless stopping; if the runner stops meanwhile, kill its group once started."""
        if self.stopping:
            raise ValueError("the tool sandbox is stopping")
        self._starting += 1
        try:
            process = await start_process(request.command, request.env, name=request.name)
            # No await since start_process returned, so kill_all either saw this process or set stopping (#227).
            self.processes.add(process)
            if self.stopping:
                _kill_group(process)
            return process
        finally:
            self._starting -= 1
            self._note_starts()

    async def _run(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            if not line:
                return  # a connection with no request, as the health check makes
            if not line.endswith(b"\n"):
                raise ValueError("the connection closed before the request ended")
            request = Request.model_validate_json(line)
            process = await self._start(request)
        except (ValueError, OSError) as error:  # pydantic's ValidationError is a ValueError
            logger.warning("Refused a request: %s", error)
            with suppress(OSError):
                await _send(writer, Reply(error=str(error)))
            return
        name = request.name
        logger.info("Running %s (pid %d): %s", name, process.pid, " ".join(request.command))
        output = asyncio.ensure_future(_forward(process, writer))
        hangup = asyncio.ensure_future(_hangup(reader))
        try:
            await asyncio.wait({output, hangup}, return_when=asyncio.FIRST_COMPLETED)
            if hangup.done():
                logger.info("%s (pid %d): the client hung up; stopping it", name, process.pid)
        finally:
            await stop_group(process, name)
            self.processes.discard(process)
            for task in (output, hangup):
                task.cancel()
            await asyncio.gather(output, hangup, return_exceptions=True)
        logger.info("%s (pid %d) ended with status %s", name, process.pid, process.returncode)
        with suppress(OSError):
            await _send(writer, Reply(status=process.returncode))


def _kill_group(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


async def _send(writer: asyncio.StreamWriter, reply: Reply) -> None:
    writer.write(reply.model_dump_json(exclude_none=True).encode() + b"\n")
    await writer.drain()  # so a slow client holds the process back, rather than its output piling up here


async def _forward(process: asyncio.subprocess.Process, writer: asyncio.StreamWriter) -> None:
    assert process.stdout is not None
    async for line in output_lines(process.stdout):
        await _send(writer, Reply(line=line))
    await process.wait()


async def _hangup(reader: asyncio.StreamReader) -> None:
    """Return when the client closes its side of the connection, or the connection fails."""
    while await reader.read(READ_BYTES):
        pass


async def serve(socket: Path) -> None:
    """Serve runs on the socket until SIGTERM or SIGINT, then kill every process group still running."""
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_ in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signal_, stopping.set)
    runner = Runner()
    socket.unlink(missing_ok=True)  # left by a runner that was killed
    umask = os.umask(0o177)  # the socket is made 0600, for the app's user only, before anyone can connect
    try:
        server = await asyncio.start_unix_server(runner.handle, socket)
    finally:
        os.umask(umask)
    logger.info("Serving runs on %s", socket)
    try:
        await stopping.wait()
    finally:
        server.close()  # not wait_closed(), which waits for the runs
        runner.kill_all()
        await runner.wait_for_starts()
    logger.info("Stopped")


def outbox_entry_inode(jobs: Path) -> int | None:
    """Return the inode the listing of `jobs` gives for `outbox`: the volume's own directory, under any mount on it.

    None if there's no such entry, or its inode is reported as 0.
    """
    with os.scandir(jobs) as entries:
        for entry in entries:
            if entry.name == OUTBOX_DIR:
                return entry.inode() or None
    return None


def check_jobs_volume(jobs: Path) -> None:
    """Check that the runner can't write to the jobs volume, mounted at `jobs`, but can write to its outbox.

    The outbox must be the volume's own `outbox/` directory: not the volume's root, which an engine that ignores the
    outbox's subpath mount could mount in its place, nor another volume or a tmpfs (DESIGN.md §2.4, "The sandbox").
    Where the volume's listing gives no inode for `outbox`, that can't be checked, and only a warning is logged.

    Raises:
        SystemExit: It can write to the volume, or not to its outbox, or the outbox is the volume's root or another
            directory than the volume's `outbox/`.
    """
    outbox = jobs / OUTBOX_DIR
    if os.access(jobs, os.W_OK):
        raise SystemExit(f"The jobs volume, {jobs}, must be mounted read-only in the sandbox")
    try:
        volume, mounted = jobs.stat(), outbox.stat()
        listed = outbox_entry_inode(jobs)
    except OSError as error:
        raise SystemExit(f"The outbox, {outbox}, can't be found: {error}") from error
    if (volume.st_dev, volume.st_ino) == (mounted.st_dev, mounted.st_ino):
        raise SystemExit(
            f"{outbox} is the jobs volume itself, not its outbox/ subpath: Docker Engine 26 or later is needed"
        )
    if listed is None:
        logger.warning("The jobs volume's listing gives no inode for outbox/, so %s wasn't checked to be it", outbox)
    elif (mounted.st_dev, mounted.st_ino) != (volume.st_dev, listed):
        raise SystemExit(f"{outbox} isn't the jobs volume's outbox/ directory, but another volume or file system")
    if not os.access(outbox, os.W_OK):
        raise SystemExit(f"The outbox, {outbox}, must be mounted read-write in the sandbox")


def main() -> None:
    """Check the jobs volume's mounts (`check_jobs_volume`), then serve runs on the socket the command line names."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if len(sys.argv) != 3:
        raise SystemExit(
            "usage: python -m browl.sandbox SOCKET JOBS: after the socket, name the jobs volume's mount, "
            "/data/uploads, as the compose file and the Kubernetes manual's manifest do"
        )
    [socket, jobs] = sys.argv[1:]
    check_jobs_volume(Path(jobs))
    asyncio.run(serve(Path(socket)))


if __name__ == "__main__":
    main()

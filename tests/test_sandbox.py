"""Tests for the tool sandbox (P-30): its runner, and `run_process` running a command through it."""

import asyncio
import json
import logging
import os
import signal
import socket as socket_
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import browl.ofn
import browl.process
import browl.robot
import browl.sandbox
from browl.enums import Reasoner
from browl.jobtypes import StageError
from browl.outbox import OUTBOX_DIR
from browl.process import run_process
from browl.robot import reasoning_stage
from browl.sandbox import Runner, check_jobs_volume, outbox_entry_inode
from browl.settings import Settings
from tests.conftest import find_robot_jar
from tests.helpers import (
    StaticServer,
    group_killed,
    hold_pipes,
    left_in_group,
    make_settings,
    serve_runs,
    wait_for,
)
from tests.test_robot import job

pytestmark = pytest.mark.anyio

STARTUP_S = 10.0
"""How long the runner, started as a subprocess, gets to start serving."""


async def sandboxed(socket: Path, script: str, timeout_s: float = 10) -> tuple[browl.process.Completed, list[str]]:
    """Run a shell script through the sandbox, returning how it ended and its output lines."""
    lines: list[str] = []
    completed = await run_process(["sh", "-c", script], lines.append, sandbox=socket, timeout_s=timeout_s)
    return completed, lines


async def test_output_and_status(short_dir: Path) -> None:
    """Check that output lines, stdout's and stderr's, and the exit status come through."""
    async with serve_runs(short_dir) as socket:
        completed, lines = await sandboxed(socket, "echo one; echo two >&2; printf 'Bär'")
        assert completed.ok
        assert lines == ["one", "two", "Bär"]
        completed, _ = await sandboxed(socket, "exit 3")
        assert completed.status == 3
        assert not completed.ok


@pytest.mark.parametrize(
    "script",
    [
        "echo $$ > {pid}; sleep 60 &",  # the shell exits; the sleep it started holds the output open
        "echo $$ > {pid}; trap '' TERM; sleep 60 & wait",  # the shell ignores SIGTERM, so gets SIGKILL
    ],
)
async def test_time_limit_stops_group(short_dir: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Check that a run past its time limit is stopped, its whole process group too."""
    monkeypatch.setattr(browl.process, "TERM_GRACE_S", 0.2)
    pid = short_dir / "pid"
    async with serve_runs(short_dir) as socket:
        for timeout_s in (0.2, 1, 5):  # longer if the shell was too slow to start, as on a loaded machine
            completed, _ = await sandboxed(socket, script.format(pid=pid), timeout_s=timeout_s)
            if pid.exists() and pid.read_text():
                break
    assert completed.timed_out
    assert completed.status is not None
    assert await left_in_group(int(pid.read_text())) == []


async def test_ended_run_stops_group(short_dir: Path) -> None:
    """Check that what's left of a run's process group, once its leader has exited, is stopped."""
    async with serve_runs(short_dir) as socket:
        completed, lines = await sandboxed(socket, "sleep 60 >/dev/null 2>&1 & echo $$")
    assert completed.ok
    assert await left_in_group(int(lines[0])) == []


async def test_hangup_stops_group(short_dir: Path) -> None:
    """Check that the runner stops a run's process group when its client disconnects."""
    pid = short_dir / "pid"
    async with serve_runs(short_dir) as socket:
        _, writer = await asyncio.open_unix_connection(socket)
        request = {"command": ["sh", "-c", f"sleep 60 & echo $$ > {pid}; wait"]}
        writer.write(json.dumps(request).encode() + b"\n")
        pgid = await wait_for(pid)
        writer.close()
        assert await left_in_group(pgid) == []


async def test_unavailable(short_dir: Path) -> None:
    """Check that a run fails, naming the socket, when the sandbox isn't there."""
    socket = short_dir / "socket"
    with pytest.raises(StageError, match=f"^the tool sandbox isn't available at {socket}: "):
        await sandboxed(socket, "true")


async def test_on_stdout_refused(short_dir: Path) -> None:
    """Check that standard output can't be read as chunks through the sandbox."""
    with pytest.raises(ValueError, match="on_stdout"):
        await run_process(["true"], timeout_s=1, on_stdout=print, sandbox=short_dir / "socket")


@pytest.mark.parametrize(
    "request_",
    [
        b"not json\n",
        b'{"command": []}\n',
        b'{"command": "ls"}\n',
        b'{"command": ["ls"], "env": {"A": 1}}\n',
        b'{"command": ["ls"], "cwd": "/"}\n',
        b'{"command": ["/nonexistent/program"]}\n',
        b'{"command": ["ls"]}',  # no newline: the client closed before ending the request
    ],
)
async def test_bad_request(short_dir: Path, request_: bytes) -> None:
    """Check that a request the runner can't run gets an error, and the connection is closed."""
    async with serve_runs(short_dir) as socket:
        reader, writer = await asyncio.open_unix_connection(socket)
        writer.write(request_)
        writer.write_eof()
        reply = await reader.read()
        writer.close()
    assert list(json.loads(reply)) == ["error"]


async def test_empty_connection(short_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a connection with no request, as the health check makes, is closed without a word."""
    async with serve_runs(short_dir) as socket:
        reader, writer = await asyncio.open_unix_connection(socket)
        writer.write_eof()
        assert await reader.read() == b""
        writer.close()
    assert caplog.records == []


async def test_refused_run_fails(short_dir: Path) -> None:
    """Check that a run the sandbox refuses fails, saying why."""
    async with serve_runs(short_dir) as socket:
        with pytest.raises(StageError, match=r"^the tool sandbox couldn't run process: .*No such file"):
            await run_process(["/nonexistent/program"], timeout_s=10, sandbox=socket)


async def test_no_status(short_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a run whose status never comes ends anyway, with no status."""
    monkeypatch.setattr(browl.process, "TERM_GRACE_S", 0.1)
    monkeypatch.setattr(browl.process, "SANDBOX_STOP_EXTRA_S", 0.1)

    released = asyncio.Event()

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await released.wait()

    socket = short_dir / "socket"
    server = await asyncio.start_unix_server(silent, socket)
    try:
        completed, _ = await sandboxed(socket, "true", timeout_s=0.2)
    finally:
        released.set()
        server.close()
    assert completed.timed_out
    assert completed.status is None


@pytest.mark.parametrize(
    "reply",
    [
        b"garbage\n",
        b'{"line": "cut',
        b"{}\n",
        b"[]\n",
        b'{"status": false}\n',
        b'{"status": null}\n',
        b'{"line": "a", "status": 0}\n',
    ],
)
async def test_malformed_reply(short_dir: Path, reply: bytes) -> None:
    """Check that a run fails, saying so, when the sandbox's reply isn't one it sends."""

    async def malformed(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()  # unread, it would make Linux reset the connection (`test_connection_reset`)
        writer.write(reply)
        writer.close()

    socket = short_dir / "socket"
    server = await asyncio.start_unix_server(malformed, socket)
    try:
        with pytest.raises(StageError, match=r"^the tool sandbox sent a malformed reply while process ran$"):
            await sandboxed(socket, "true")
    finally:
        server.close()


async def test_connection_reset(short_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a connection reset while reading replies fails the run as a closed connection."""

    async def reset(self: browl.process._Remote) -> bool:
        raise ConnectionResetError(104, "Connection reset by peer")

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    monkeypatch.setattr(browl.process._Remote, "_read", reset)
    socket = short_dir / "socket"
    server = await asyncio.start_unix_server(accept, socket)
    try:
        with pytest.raises(StageError, match=r"^the tool sandbox closed the connection while process ran$"):
            await sandboxed(socket, "true")
    finally:
        server.close()


class RunnerProcess(NamedTuple):
    """A runner the `runner_process` fixture started.

    Attributes:
        process: Its process.
        socket: The socket it serves runs on.
        log: The file it logs to, its stderr.
    """

    process: subprocess.Popen[bytes]
    socket: Path
    log: Path


@pytest.fixture
def jobs_volume(short_dir: Path) -> Iterator[Path]:
    """Return a jobs directory laid out as the sandbox mounts the volume: read-only, but for a writable `outbox/`.

    Skips the test as root, who can write to it anyway, so the runner's self-check refuses it.
    """
    if os.geteuid() == 0:
        pytest.skip("root ignores the modes")
    jobs = short_dir / "jobs"
    (jobs / OUTBOX_DIR).mkdir(parents=True)
    jobs.chmod(0o555)
    try:
        yield jobs
    finally:
        jobs.chmod(0o755)


def test_check_jobs_volume_passes(jobs_volume: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A read-only volume with a writable outbox, the directory its listing names, passes, with no warning."""
    with caplog.at_level(logging.WARNING, "browl.sandbox"):
        check_jobs_volume(jobs_volume)
    assert caplog.records == []


@pytest.mark.parametrize(
    ("layout", "message"),
    [
        ("writable", "must be mounted read-only in the sandbox"),
        ("no outbox", "can't be found"),
        ("outbox is the volume", "is the jobs volume itself, not its outbox/ subpath: Docker Engine 26 or later"),
        ("outbox read-only", "must be mounted read-write in the sandbox"),
    ],
)
def test_check_jobs_volume_refuses(jobs_volume: Path, layout: str, message: str) -> None:
    """The runner refuses a writable volume, a missing or read-only outbox, and an outbox that's the volume's root."""
    outbox = jobs_volume / OUTBOX_DIR
    jobs_volume.chmod(0o755)
    if layout == "no outbox":
        outbox.rmdir()
    elif layout == "outbox is the volume":  # as an engine that ignores the subpath mounts it
        outbox.rmdir()
        outbox.symlink_to(".")
    elif layout == "outbox read-only":
        outbox.chmod(0o555)
    if layout != "writable":
        jobs_volume.chmod(0o555)
    try:
        with pytest.raises(SystemExit, match=message):
            check_jobs_volume(jobs_volume)
    finally:
        if layout == "outbox read-only":
            outbox.chmod(0o755)


def test_outbox_entry_inode(short_dir: Path) -> None:
    """The listing's inode for `outbox` is its directory's, and there's none without it."""
    assert outbox_entry_inode(short_dir) is None
    (short_dir / OUTBOX_DIR).mkdir()
    assert outbox_entry_inode(short_dir) == (short_dir / OUTBOX_DIR).stat().st_ino


def test_check_jobs_volume_refuses_another_directory(jobs_volume: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An outbox other than the one the volume's listing gives, as another volume mounted there, is refused (C3)."""
    other = (jobs_volume / OUTBOX_DIR).stat().st_ino + 1
    monkeypatch.setattr(browl.sandbox, "outbox_entry_inode", lambda jobs: other)
    with pytest.raises(
        SystemExit, match="isn't the jobs volume's outbox/ directory, but another volume or file system"
    ):
        check_jobs_volume(jobs_volume)


def test_check_jobs_volume_warns_when_unsure(
    jobs_volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With no inode for `outbox` in the volume's listing, the runner warns, and starts."""
    monkeypatch.setattr(browl.sandbox, "outbox_entry_inode", lambda jobs: None)
    with caplog.at_level(logging.WARNING, "browl.sandbox"):
        check_jobs_volume(jobs_volume)
    assert [record.getMessage() for record in caplog.records] == [
        f"The jobs volume's listing gives no inode for outbox/, so {jobs_volume / OUTBOX_DIR} wasn't checked to be it"
    ]


def test_runner_needs_the_jobs_volume(short_dir: Path) -> None:
    """`python -m browl.sandbox` with only the socket, as before P-64, exits saying what the command lacks."""
    command = [sys.executable, "-m", "browl.sandbox", str(short_dir / "socket")]
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 1
    assert "usage: python -m browl.sandbox SOCKET JOBS: after the socket, name the jobs volume's mount" in result.stderr


def test_runner_refuses_a_writable_volume(short_dir: Path) -> None:
    """`python -m browl.sandbox` exits, saying why, before serving anything, if it can write to the jobs volume."""
    (short_dir / "jobs" / OUTBOX_DIR).mkdir(parents=True)
    socket = short_dir / "socket"
    command = [sys.executable, "-m", "browl.sandbox", str(socket), str(short_dir / "jobs")]
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 1
    assert "must be mounted read-only in the sandbox" in result.stderr
    assert not socket.exists()


@pytest.fixture
def runner_process(short_dir: Path, jobs_volume: Path) -> Iterator[RunnerProcess]:
    """Start the runner as the sandbox does, `python -m browl.sandbox`, with an environment of its own.

    It starts over a socket left by a runner that was killed, and is ready once it accepts a connection, as the
    sandbox's health check finds. Its log, its stderr, goes to a file, since pytest's capture misses later output from a
    process a fixture starts. Teardown copies it to stderr for a failure's report.
    """
    socket = short_dir / "socket"
    log = short_dir / "runner.log"
    with socket_.socket(socket_.AF_UNIX) as stale:
        stale.bind(str(socket))
    env = {**os.environ, "LANG": "runner-lang", "BROWL_SECRET": "runner-secret"}
    with log.open("wb") as stderr:
        command = [sys.executable, "-m", "browl.sandbox", str(socket), str(jobs_volume)]
        process = subprocess.Popen(command, env=env, stderr=stderr)
    try:
        deadline = time.monotonic() + STARTUP_S
        while True:
            try:
                with socket_.socket(socket_.AF_UNIX) as client:
                    client.connect(str(socket))
                break
            except OSError:
                assert process.poll() is None, "the runner exited"
                assert time.monotonic() < deadline, "the runner didn't start"
                time.sleep(0.02)
        yield RunnerProcess(process, socket, log)
    finally:
        process.terminate()
        process.wait()
        sys.stderr.write(log.read_text())


async def test_runner_environment(runner_process: RunnerProcess, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a tool gets the runner's `ENVIRONMENT` variables and those requested, but none of the app's."""
    assert runner_process.socket.stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("LANG", "app-lang")
    monkeypatch.setenv("BROWL_SECRET", "s3cret")
    lines: list[str] = []
    command = ["sh", "-c", 'echo "lang=$LANG secret=$BROWL_SECRET added=$ADDED"']
    completed = await run_process(
        command, lines.append, timeout_s=10, env={"ADDED": "yes"}, sandbox=runner_process.socket
    )
    assert completed.ok
    assert lines == ["lang=runner-lang secret= added=yes"]


async def test_runner_shutdown(runner_process: RunnerProcess, short_dir: Path) -> None:
    """Check that the runner, on SIGTERM, kills the process groups it runs and exits, and that their runs fail.

    It mustn't wait for a group that ignores SIGTERM, as `stop_group` would, which logs a warning after `TERM_GRACE_S`.
    So the test checks for that warning, not how long the runner takes to exit, which a loaded machine can stretch
    (#227).
    """
    process = runner_process.process
    pid = short_dir / "pid"
    task = asyncio.create_task(sandboxed(runner_process.socket, f"trap '' TERM; sleep 60 & echo $$ > {pid}; wait"))
    pgid = await wait_for(pid, task)
    process.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(process.wait, 2 * browl.process.TERM_GRACE_S) == 0
    logged = runner_process.log.read_text()
    # So a log written elsewhere can't pass the next check; and in the app's format, though not a `browl` logger's.
    assert " INFO __main__: Stopped\n" in logged
    assert "didn't exit on SIGTERM" not in logged
    with pytest.raises(StageError, match=r"^the tool sandbox closed the connection while process ran$"):
        await task
    assert await left_in_group(pgid) == []


async def test_run_refused_while_stopping(short_dir: Path) -> None:
    """Check that a run requested after the runner's `kill_all`, as it gets SIGTERM, is refused, not started (#227)."""
    runner = Runner()
    async with serve_runs(short_dir, runner) as socket:
        runner.kill_all()
        with pytest.raises(StageError, match=r"^the tool sandbox couldn't run process: the tool sandbox is stopping$"):
            await sandboxed(socket, "true")


async def test_run_starting_while_stopping(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that the runner, stopping, waits for a run still starting, then kills its whole group at once.

    Were the runner to exit first, the start would be cancelled, and asyncio then kills only the process, not its group
    (#227). A stub holds the start after the process has started, as a loaded machine can.
    """
    released = asyncio.Event()
    start_process = browl.sandbox.start_process

    async def held(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await start_process(*args, **kwargs)
        await released.wait()
        return process

    monkeypatch.setattr(browl.sandbox, "start_process", held)
    pid = short_dir / "pid"
    runner = Runner()
    async with serve_runs(short_dir, runner) as socket:
        run = asyncio.create_task(sandboxed(socket, f"trap '' TERM; sleep 60 & echo $$ > {pid}; wait"))
        pgid = await wait_for(pid, run)
        runner.kill_all()
        starts = asyncio.create_task(runner.wait_for_starts())
        await asyncio.sleep(0)
        assert not starts.done()
        released.set()
        await starts
        completed, _ = await run
    assert completed.status == -signal.SIGKILL
    assert not completed.timed_out
    assert await left_in_group(pgid) == []
    assert "still starting" not in caplog.text
    assert "didn't exit on SIGTERM" not in caplog.text


async def test_run_cancelled_while_starting(short_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a run whose start the runner cancels, once the process runs, still has its whole group stopped.

    As when the runner exits with a run still starting after `STARTS_S` (#236).
    """
    monkeypatch.setattr(browl.process, "TERM_GRACE_S", 0.2)
    released = hold_pipes(monkeypatch)
    runner, handlers = Runner(), list[asyncio.Task[Any]]()
    handle = runner.handle

    async def recorded(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        handlers.append(task)
        await handle(reader, writer)

    monkeypatch.setattr(runner, "handle", recorded)
    pid = short_dir / "pid"
    async with serve_runs(short_dir, runner) as socket:
        run = asyncio.create_task(sandboxed(socket, f"trap '' TERM; sleep 60 & echo $$ > {pid}; wait"))
        with group_killed(pid):
            pgid = await wait_for(pid, run)  # running, while its start waits for the pipes
            [handler] = handlers
            handler.cancel()
            released.set()
            with pytest.raises(StageError, match="closed the connection"):
                await run
            assert await left_in_group(pgid) == []


async def test_robot_in_sandbox(
    java: None, site: StaticServer, short_dir: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that ROBOT runs through the sandbox: it fails on an import missing from the catalog, naming it."""
    path = data_dir / "uploads" / "1" / "ontology.ttl"
    path.parent.mkdir(parents=True)
    path.write_text(
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
        f"<http://example.org/o> a owl:Ontology ; owl:imports <{site.url}/missing> .\n"
    )
    async with serve_runs(short_dir) as socket:
        settings = make_settings({"ROBOT_JAR": str(find_robot_jar()), "SANDBOX_SOCKET": str(socket)})
        context = job(settings, Reasoner.ELK, path)
        with (
            caplog.at_level(logging.INFO, "browl.sandbox"),
            pytest.raises(StageError, match=f"Could not load imported ontology: <{site.url}/missing>"),
        ):
            await reasoning_stage(context)
    assert site.requested == []
    assert any(record.name == "browl.sandbox" and "Running ROBOT" in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("module", "call"),
    [
        (
            browl.robot,
            lambda out, settings: browl.robot.robot_to_file([], out / "o.partial.ttl", out / "o.ttl", settings),
        ),
        (browl.ofn, lambda out, settings: browl.ofn.convert_ofn(out.parent / "o.ofn", out / "o.ttl", settings)),
    ],
)
async def test_tools_use_sandbox(
    module: object,
    call: Callable[[Path, Settings], Awaitable[object]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
) -> None:
    """Check that ROBOT and the OFN lister run in the sandbox, watching the volume of the directory they write into."""
    calls: list[dict[str, object]] = []

    async def run_process(command: list[str], *args: object, **kwargs: object) -> browl.process.Completed:
        calls.append(kwargs)
        return browl.process.Completed(1)

    monkeypatch.setattr(module, "run_process", run_process)
    with pytest.raises(StageError):
        await call(tmp_path / "out", make_settings({"SANDBOX_SOCKET": "/sandbox/socket"}))
    [kwargs] = calls
    assert kwargs["sandbox"] == Path("/sandbox/socket")
    assert kwargs["watch"] == [tmp_path / "out"]

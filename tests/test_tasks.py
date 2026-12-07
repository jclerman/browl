"""Tests for `browl.tasks`."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from browl.tasks import to_thread_shielded, wait_to_end
from tests.helpers import WAIT_S

pytestmark = pytest.mark.anyio

NOT_YET_S = 0.1
"""How long a test checks that something doesn't happen yet."""


async def test_to_thread_shielded_returns() -> None:
    """Check that it returns the function's result, and raises its error, as `asyncio.to_thread` does."""
    assert await to_thread_shielded(pow, 2, 10) == 1024
    with pytest.raises(ZeroDivisionError):
        await to_thread_shielded(divmod, 1, 0)


@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("fails", [False, True], ids=["returns", "fails"])
async def test_to_thread_shielded_waits_when_cancelled(
    cancels: int, fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that a cancel, even a repeated one, ends it only once the thread has, and then raises `CancelledError`.

    A thread that fails meanwhile is logged, and isn't left as an error never retrieved: the cancellation is raised.
    """
    started, release, ended = threading.Event(), threading.Event(), threading.Event()

    def work() -> None:
        started.set()
        release.wait(WAIT_S)
        ended.set()
        if fails:
            raise RuntimeError("failed after the cancel")

    task = asyncio.create_task(to_thread_shielded(work))
    assert await asyncio.to_thread(started.wait, WAIT_S)  # so the task is awaiting the thread it started
    for _ in range(cancels):
        task.cancel()
        await asyncio.sleep(0)
    done, _ = await asyncio.wait({task}, timeout=NOT_YET_S)
    assert not done  # still waiting for the thread
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()
    assert ("A thread failed after its caller was cancelled" in caplog.text) == fails
    assert ("failed after the cancel" in caplog.text) == fails


def test_to_thread_shielded_outlasts_loop_teardown() -> None:
    """Check that `asyncio.run`'s teardown, which cancels every task, still waits for the thread before cleanup.

    The thread waits briefly for the caller's cleanup, which mustn't come until it ends.
    """
    started, returning, cleaned = threading.Event(), threading.Event(), threading.Event()
    order: list[str] = []

    def work() -> None:
        started.set()
        returning.wait(WAIT_S)
        cleaned.wait(NOT_YET_S)  # it doesn't come
        order.append("thread ended")

    async def caller() -> None:
        try:
            await to_thread_shielded(work)
        finally:
            order.append("cleanup")
            cleaned.set()

    async def main() -> asyncio.Task[None]:
        task = asyncio.create_task(caller())
        assert await asyncio.to_thread(started.wait, WAIT_S)
        returning.set()
        return task  # still pending, so the teardown cancels it

    asyncio.run(main())
    assert order == ["thread ended", "cleanup"]


async def test_wait_to_end_leaves_error_readable() -> None:
    """Check that, once `wait_to_end` raises the cancellation, the thread's error can be read from its future.

    As `on_thread` reads it, from its own executor's future.
    """
    started, release = threading.Event(), threading.Event()
    ends: list[asyncio.Future[None]] = []

    def work() -> None:
        started.set()
        release.wait(WAIT_S)
        raise RuntimeError("the end failed")

    with ThreadPoolExecutor(max_workers=1) as executor:
        loop = asyncio.get_running_loop()

        async def end() -> None:
            ends.append(loop.run_in_executor(executor, work))
            await wait_to_end(ends[0])

        task = asyncio.create_task(end())
        assert await asyncio.to_thread(started.wait, WAIT_S)  # so the task is awaiting the thread it started
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert isinstance(ends[0].exception(), RuntimeError)

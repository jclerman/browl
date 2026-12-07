"""Tests for `browl.tasks`."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from browl.tasks import to_thread_to_end, wait_to_end

pytestmark = pytest.mark.anyio

WAIT_S = 10.0
"""How long a test waits for a thread to reach a point."""


async def test_to_thread_to_end_returns() -> None:
    """Check that it returns the function's result, and raises its error, as `asyncio.to_thread` does."""
    assert await to_thread_to_end(pow, 2, 10) == 1024
    with pytest.raises(ZeroDivisionError):
        await to_thread_to_end(divmod, 1, 0)


@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("fails", [False, True], ids=["returns", "fails"])
async def test_to_thread_to_end_waits_when_cancelled(cancels: int, fails: bool) -> None:
    """Check that a cancel, even a repeated one, ends it only once the thread has, and then raises `CancelledError`.

    A thread that fails meanwhile isn't left as an error never retrieved: the cancellation is what's raised.
    """
    started, release, ended = threading.Event(), threading.Event(), threading.Event()

    def work() -> None:
        started.set()
        release.wait(WAIT_S)
        ended.set()
        if fails:
            raise RuntimeError("failed after the cancel")

    task = asyncio.create_task(to_thread_to_end(work))
    assert await asyncio.to_thread(started.wait, WAIT_S)
    for _ in range(cancels):
        task.cancel()
        await asyncio.sleep(0)
    done, _ = await asyncio.wait({task}, timeout=0.1)
    assert not done  # still waiting for the thread
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()


async def test_wait_to_end_executor_future() -> None:
    """Check that `wait_to_end` waits out an executor's future too, as `on_thread` uses it, and returns its result.

    The thread's error, once the cancellation is raised, can be read from the future.
    """
    started, release = threading.Event(), threading.Event()

    def work() -> int:
        started.set()
        release.wait(WAIT_S)
        raise RuntimeError("the end failed")

    with ThreadPoolExecutor(max_workers=1) as executor:
        loop = asyncio.get_running_loop()
        assert await wait_to_end(loop.run_in_executor(executor, pow, 3, 2)) == 9
        end = loop.run_in_executor(executor, work)
        task = asyncio.create_task(wait_to_end(end))
        assert await asyncio.to_thread(started.wait, WAIT_S)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.1)
        assert not done  # still waiting for the thread
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert isinstance(end.exception(), RuntimeError)

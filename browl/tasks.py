"""Asyncio helpers: concurrent reads, and waits that outlast a cancel."""

import asyncio
import contextvars
import functools
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

logger = logging.getLogger(__name__)


@asynccontextmanager
async def task_group() -> AsyncIterator[asyncio.TaskGroup]:
    """Yield a task group that raises the first error of its tasks, not an `ExceptionGroup`.

    Unlike `gather`, a task group cancels the other tasks when one fails.
    """
    try:
        async with asyncio.TaskGroup() as group:
            yield group
    except ExceptionGroup as errors:
        raise errors.exceptions[0]  # noqa: B904 -- the task's own error, with the group as its context


async def caught[T, E: Exception](awaitable: Awaitable[T], *errors: type[E]) -> T | E:
    """Return what an awaitable returns, or the error of these types it raises.

    In a task group, the error then doesn't cancel the other tasks, and the caller can log it only if they succeed.
    """
    try:
        return await awaitable
    except errors as error:
        return error


async def wait_to_end[T](work: asyncio.Future[T]) -> T:
    """Await work, such as a thread's; if cancelled meanwhile, wait for it to end before the cancellation goes on.

    However often it's cancelled, e.g. by an anyio cancel scope, it waits, so the caller's cleanup, such as releasing a
    lock, can't overlap the work. The cancellation is then raised, not the work's error, which the caller can read from
    the future.

    It waits out a future that only its awaiter can cancel, such as an executor's. A task passed to it can still be
    cancelled directly, e.g. by `asyncio.run`'s teardown, which ends the wait at once.
    """
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait({work})
        if not work.cancelled():
            work.exception()  # retrieved, so it isn't logged as never retrieved
        raise


async def to_thread_shielded[*Ts, T](function: Callable[[*Ts], T], *args: *Ts) -> T:
    """Run a function in a thread, as `asyncio.to_thread` does; if cancelled meanwhile, wait for the thread to end.

    So the caller's cleanup can't overlap the thread's work. A thread that fails after the cancel is logged.
    """
    loop = asyncio.get_running_loop()
    # As `asyncio.to_thread` does, but a plain future, not a task, which e.g. `asyncio.run`'s teardown would cancel.
    thread = loop.run_in_executor(None, functools.partial(contextvars.copy_context().run, function, *args))
    try:
        return await wait_to_end(thread)
    except asyncio.CancelledError:
        if not thread.cancelled() and (error := thread.exception()) is not None:
            logger.warning("A thread failed after its caller was cancelled", exc_info=error)
        raise

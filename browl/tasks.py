"""Asyncio helpers: running reads concurrently, and work, such as a thread's, that a cancel waits for."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress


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


async def to_thread_to_end[*Ts, T](function: Callable[[*Ts], T], *args: *Ts) -> T:
    """Run a function in a thread, as `asyncio.to_thread` does; if cancelled meanwhile, wait for the thread to end.

    `asyncio.to_thread`'s thread runs on after a cancel, so the caller's cleanup can overlap the thread's work; here
    (`wait_to_end`) it can't. A usage table build cancelled during `remove_others` used to release its lock while that
    ran on, deleting the newer build's files (#216).
    """
    return await wait_to_end(asyncio.ensure_future(asyncio.to_thread(function, *args)))

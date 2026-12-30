"""Waiting for a turn at work that only so many requests may do at once, for a limited time (DESIGN.md §2.8, §3)."""

import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio


class BusyError(Exception):
    """No turn came in time, or too many were waiting for one already."""


@asynccontextmanager
async def turn(limiter: anyio.CapacityLimiter, wait_s: float, max_waiting: float = math.inf) -> AsyncIterator[None]:
    """Wait for a turn, and hold it for the duration.

    Args:
        limiter: Gives the turns.
        wait_s: How long to wait, in seconds.
        max_waiting: How many may wait at once; one more is refused without waiting.

    Raises:
        BusyError: No turn came; nothing in the body raises it.
    """
    if limiter.statistics().tasks_waiting >= max_waiting:
        raise BusyError
    try:
        with anyio.fail_after(wait_s):
            await limiter.acquire()
    except TimeoutError as error:
        raise BusyError from error
    try:
        yield
    finally:
        limiter.release()

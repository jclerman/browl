"""P-24b's inline variant (inline.yml): `asyncio.to_thread` runs its function on the event loop, not in a thread.

browl calls `asyncio.to_thread` by attribute at each call, so replacing it at startup takes effect everywhere. For
measuring only: a long call now blocks every other request's progress.
"""

import asyncio


async def _inline[T](func, /, *args, **kwargs) -> T:
    return func(*args, **kwargs)


asyncio.to_thread = _inline

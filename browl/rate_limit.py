"""A cap on how often the app does something that anyone can ask of it, such as calling another server."""

import time
from collections import deque


class RateLimit:
    """An app-wide cap on how often something happens, in any 60 seconds.

    It's kept in memory: the app runs one worker. There's no per-client tracking, so a flood also holds back real
    users, for a minute at most.

    Args:
        per_minute: How often it may happen in any 60 seconds.
    """

    def __init__(self, per_minute: int) -> None:
        """Start with nothing counted."""
        self.per_minute = per_minute
        self._times: deque[float] = deque()

    def allow(self) -> bool:
        """Return whether it may happen now, counting it if so."""
        now = time.monotonic()
        while self._times and now - self._times[0] >= 60:
            self._times.popleft()
        if len(self._times) >= self.per_minute:
            return False
        self._times.append(now)
        return True

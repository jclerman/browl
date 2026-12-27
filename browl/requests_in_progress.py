"""The requests this process is answering, which may still read a load that's no longer served (DESIGN.md §2.4)."""

import asyncio
import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)


class RequestsInProgress:
    """The HTTP requests an app is answering, each until the first piece of its response's body is sent.

    What follows that piece comes from memory or from a file already open, which deleting it doesn't affect, so a slow
    download isn't waited for.
    """

    def __init__(self) -> None:
        """Hold none yet."""
        self._in_progress: set[asyncio.Event] = set()  # one for each request, set once it's answered

    def begin(self) -> asyncio.Event:
        """Add a request, returning what to give `end`."""
        answered = asyncio.Event()
        self._in_progress.add(answered)
        return answered

    def end(self, answered: asyncio.Event) -> None:
        """Take a request out, if it's still here."""
        self._in_progress.discard(answered)
        answered.set()

    async def wait(self, limit_s: float) -> None:
        """Wait for the requests in progress now, but not for later ones, for at most `limit_s`."""
        waiting = set(self._in_progress)
        try:
            async with asyncio.timeout(limit_s):
                for answered in waiting:
                    await answered.wait()
        except TimeoutError:
            left = len(waiting & self._in_progress)
            logger.warning("%d requests are still in progress after %g s, so they may fail", left, limit_s)


class TrackRequests:
    """ASGI middleware that keeps the app's `RequestsInProgress` (`app.state.requests`)."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the app."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, counted until its response's body starts, or it ends without one."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        requests: RequestsInProgress = scope["app"].state.requests
        request = requests.begin()

        async def tracked(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.body":
                requests.end(request)

        try:
            await self.app(scope, receive, tracked)
        finally:
            requests.end(request)

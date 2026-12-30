"""browl's own app, instrumented for P-89's measurements (research/P-89/README.md): run by stack.sh.

A request with the header `x-p89-links: off` gets its page without links: `read_prose` does nothing for it. Each
response says how long, in ms, `read_prose` took with its waits (`x-p89-prose`), `link_prose` alone (`x-p89-lookup`),
and the template (`x-p89-render`). P89_THREADS and P89_CHARS replace `browl.prose`'s LOOKUP_THREADS and MAX_PROSE_CHARS.
With P89_FREE_CHARS, a page whose literals have fewer characters is looked up without waiting for LOOKUP_THREADS.
"""

import os
import time
from contextvars import ContextVar

import browl.lookup
import browl.prose
from browl.app import create_app
from browl.prose import LinkedProse

browl.prose.LOOKUP_THREADS = int(os.environ.get("P89_THREADS", browl.prose.LOOKUP_THREADS))
browl.prose.MAX_PROSE_CHARS = int(os.environ.get("P89_CHARS", browl.prose.MAX_PROSE_CHARS))
FREE_CHARS = int(os.environ.get("P89_FREE_CHARS", "0"))
free: ContextVar[bool] = ContextVar("free", default=False)
lookup_ms: dict[int, float] = {}  # by the id of the `LinkedProse`


class Limiter:
    """`app.state.mention_lookups`, but for the pages that don't wait for it."""

    def __init__(self, limiter):
        self.limiter = limiter

    async def __aenter__(self):
        if not free.get():
            await self.limiter.acquire()

    async def __aexit__(self, *_):
        if not free.get():
            self.limiter.release()


def timed_link_prose(connection, index, literals, *args):
    start = time.perf_counter()
    linked = link_prose(connection, index, literals, *args)
    lookup_ms[id(linked)] = (time.perf_counter() - start) * 1000
    return linked


async def timed_read_prose(request, state, panel, *args):
    if request.headers.get("x-p89-links") == "off":
        return LinkedProse()
    if FREE_CHARS:
        if not isinstance(request.app.state.mention_lookups, Limiter):
            request.app.state.mention_lookups = Limiter(request.app.state.mention_lookups)
        values = [value for group in panel.groups or () for value in group.values]
        free.set(sum(len(getattr(value, "lexical", "")) for value in values) < FREE_CHARS)
    start = time.perf_counter()
    linked = await read_prose(request, state, panel, *args)
    request.scope["p89"]["prose"] = (time.perf_counter() - start) * 1000
    request.scope["p89"]["lookup"] = lookup_ms.pop(id(linked), 0)
    return linked


def timed_response(request, *args, **kwargs):
    start = time.perf_counter()
    response = template_response(request, *args, **kwargs)
    if "p89" in request.scope:
        request.scope["p89"]["render"] = (time.perf_counter() - start) * 1000
    return response


link_prose, browl.prose.link_prose = browl.prose.link_prose, timed_link_prose
read_prose, browl.lookup.read_prose = browl.lookup.read_prose, timed_read_prose
templates = browl.lookup.templates
template_response, templates.TemplateResponse = templates.TemplateResponse, timed_response
browl_app = create_app()


async def app(scope, receive, send):
    if scope["type"] != "http":
        return await browl_app(scope, receive, send)
    times = scope["p89"] = {}

    async def send_with_times(message):
        if message["type"] == "http.response.start":
            headers = [(f"x-p89-{name}".encode(), f"{ms:.3f}".encode()) for name, ms in times.items()]
            message = message | {"headers": [*message["headers"], *headers]}
        await send(message)

    await browl_app(scope, receive, send_with_times)

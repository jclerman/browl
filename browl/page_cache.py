"""The page cache: rendered entity pages, tab panels, disambiguation pages and the home page (DESIGN.md §2.10).

`browl.lookup` works out a page's key, from what names the page and what it shows, and `cached_page` serves the page
from the cache, or renders it and keeps it. The key gains, from the request, the frame's ontology link
(`browl.pages.PageFrame`) and per-user part (`browl.pages.frame_role`), and the app's root path.

A page isn't kept unless it's a 200 with a body, its frame has the ontology's link, and nothing while it rendered
called `not_cached`: a panel that failed, or a Usage tab still preparing, shows what changes before the next load. The
cache itself rejects a page larger than `max_page_bytes`, and counts it.
"""

import logging
from collections.abc import Awaitable, Callable, Hashable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import NamedTuple

from fastapi import Request
from starlette.applications import Starlette
from starlette.responses import Response

from browl.caches import LRUCache
from browl.pages import NO_LINK, OntologyLink, frame_role, link_root
from browl.settings import Settings

logger = logging.getLogger(__name__)


class CachedPage(NamedTuple):
    """A page as cached: what its response sends, but the headers middleware adds on every response (`PageFrame`).

    Attributes:
        body: The rendered page.
        headers: Its response's headers, as sent: `Content-Type`, `Content-Length`, and any of its own, such as a
            panel's `PANEL_HEADERS`.
    """

    body: bytes
    headers: list[tuple[bytes, bytes]]


@dataclass
class _Rendering:
    """Whether the page being rendered can be cached (`not_cached`)."""

    cacheable: bool = True


MAX_CACHED_PAGE_BYTES = 512 * 1024
"""The largest page kept, as `page_size` gives it, so one page can't evict many (DESIGN.md §2.10); less if a quarter of
`PAGE_CACHE_MAX_MB` is less (`max_page_bytes`)."""

PageCache = LRUCache[Hashable, CachedPage]
"""The page cache, an app's (`app.state.page_cache`), of `PAGE_CACHE_SIZE` entries and `PAGE_CACHE_MAX_MB` MiB."""

_RENDERING: ContextVar[_Rendering | None] = ContextVar("rendering", default=None)
"""The page `cached_page` is rendering, if any; the tasks and threads it starts get it too, copying the context."""


def page_size(page: CachedPage) -> int:
    """Return a cached page's size in bytes: its body's and its headers'."""
    return len(page.body) + sum(len(name) + len(value) for name, value in page.headers)


def page_cache(settings: Settings) -> PageCache:
    """Return a new page cache, of `PAGE_CACHE_SIZE` entries and `PAGE_CACHE_MAX_MB` MiB, if that isn't 0."""
    maxbytes = settings.page_cache_max_mb * 1024 * 1024 or None
    return PageCache(settings.page_cache_size, maxbytes, lambda _, page: page_size(page), max_page_bytes(maxbytes))


def max_page_bytes(maxbytes: int | None) -> int:
    """Return the largest page a page cache of this byte limit keeps: `MAX_CACHED_PAGE_BYTES`, or a quarter if less."""
    return MAX_CACHED_PAGE_BYTES if maxbytes is None else min(MAX_CACHED_PAGE_BYTES, maxbytes // 4)


def not_cached() -> None:
    """Keep the page being rendered, if any, out of the cache: a part of it failed, or will change before the next load.

    Its callers render parts of pages, which are cached only through `cached_page`; elsewhere, such as in the JSON API,
    it does nothing. So it must run in the render's context, or a copy: in the render's tasks, or a thread started with
    `asyncio.to_thread`, but not with `loop.run_in_executor`, which doesn't copy the context, nor in a task another
    request started, such as a render the render pool shares; there it does nothing, and the failed page is cached.
    """
    rendering = _RENDERING.get()
    if rendering is not None:
        rendering.cacheable = False


async def cached_page(request: Request, key: Hashable, render: Callable[[], Awaitable[Response]]) -> Response:
    """Return a page from the app's page cache, or else render it, keeping it if it can be cached.

    Args:
        request: The request.
        key: What the page shows, from what names it and its query, and the generation it's of (DESIGN.md §2.10).
        render: Render the page.
    """
    cache: PageCache = request.app.state.page_cache
    if cache.maxsize == 0:
        return await render()
    link: OntologyLink = getattr(request.state, "ontology_link", NO_LINK)
    # The frame's link is read before the route reads the job state, so a load can become ready between them.
    key = (key, link, frame_role(request), link_root(request.scope))
    page = cache.get(key)
    if page is not None:
        logger.debug("Page cache hit: %s", request.url.path)
        response = Response(page.body)
        response.raw_headers = list(page.headers)
        return response
    logger.debug("Page cache miss: %s", request.url.path)
    rendering = _Rendering()
    token = _RENDERING.set(rendering)
    try:
        response = await render()
    finally:
        _RENDERING.reset(token)
    if (
        rendering.cacheable
        and response.status_code == 200
        and hasattr(response, "body")  # not a streamed response
        and link is not NO_LINK  # else the frame lacks the ontology's name
    ):
        cache.put(key, CachedPage(bytes(response.body), list(response.raw_headers)))
    return response


def clear_page_cache(app: Starlette) -> None:
    """Empty an app's page cache, and reset its statistics: when what's served changes (DESIGN.md §2.4), or on request.

    A function of its own so tests can record its calls.
    """
    cache: PageCache = app.state.page_cache
    cache.cache_clear()

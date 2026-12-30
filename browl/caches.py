"""The app's in-process caches, and the registry the JSON API reports them from (DESIGN.md §2.10, Cache report).

A module-level function is cached with `lru_cache` here, in place of `functools`' own, which wraps it with
`functools.lru_cache` and registers it under its module and qualified name, so `GET api/v1/caches` reports it with no
more code. The registry holds each cache itself (`Cache`), so its statistics can be read, and tests can clear it.

Only caches the app's own process fills are registered: a function cached in render workers (P-35), such as the JVM's
class lookups (`browl.owlapi`, `browl.axioms`), keeps plain `functools.cache`, as the app's copy would always be empty.
The page cache (`browl.page_cache`) is the app's, not the module's, so the report adds it from the app's state.
"""

import functools
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable
from typing import NamedTuple, Protocol


class CacheInfo(NamedTuple):
    """An `LRUCache`'s statistics, with the fields of `functools.lru_cache`'s `cache_info()`.

    Attributes:
        hits: How many lookups found an entry.
        misses: How many didn't.
        maxsize: The most entries it keeps; None if unbounded.
        currsize: How many entries it has.
    """

    hits: int
    misses: int
    maxsize: int | None
    currsize: int


class Statistics(Protocol):
    """A cache's statistics, as `cache_info()` gives them: `functools`' own named tuple, or a `CacheInfo`."""

    @property
    def hits(self) -> int:
        """How many lookups found an entry."""
        ...

    @property
    def misses(self) -> int:
        """How many didn't."""
        ...

    @property
    def maxsize(self) -> int | None:
        """The most entries it keeps; None if unbounded."""
        ...

    @property
    def currsize(self) -> int:
        """How many entries it has."""
        ...


class Cache(Protocol):
    """A cache with `functools.lru_cache`'s methods: a function it wraps, or an `LRUCache`."""

    def cache_info(self) -> Statistics:
        """Return its statistics."""
        ...

    def cache_clear(self) -> None:
        """Remove every entry, and reset the statistics."""
        ...


_REGISTRY: dict[str, Cache] = {}
"""Each registered cache, by name."""


def register(name: str, cache: Cache) -> None:
    """Register a cache under a name, for the cache report.

    Raises:
        ValueError: Another cache has the name.
    """
    if name in _REGISTRY:
        raise ValueError(f"a cache named {name!r} is registered already")
    _REGISTRY[name] = cache


def registered() -> dict[str, Cache]:
    """Return each registered cache, by name, sorted."""
    return {name: _REGISTRY[name] for name in sorted(_REGISTRY)}


def lru_cache[T](
    maxsize: int | None = 128, name: str | None = None
) -> Callable[[Callable[..., T]], "functools._lru_cache_wrapper[T]"]:
    """Return a decorator that caches a function as `functools.lru_cache(maxsize)` does, and registers it.

    Args:
        maxsize: The most results it keeps; None for no limit.
        name: The name it's reported by; by default, the function's module and qualified name.
    """

    def decorator(function: Callable[..., T]) -> "functools._lru_cache_wrapper[T]":
        wrapper = functools.lru_cache(maxsize)(function)
        register(name or f"{function.__module__}.{function.__qualname__}", wrapper)
        return wrapper

    return decorator


class LRUCache[K: Hashable, V]:
    """A least-recently-used cache of values by key, which counts its hits and misses, bounded by entries and bytes.

    For values cached other than by calling a function, such as pages, whose key and value an async handler works out.
    A plain `OrderedDict`, as no maintained package that browl uses has one with statistics; cachetools' `LRUCache`,
    which isn't a dependency, can bound by size, but only by one measure, and keeps no statistics. Threads can share it.

    Args:
        maxsize: The most entries it keeps; 0 keeps none.
        maxbytes: The most bytes its entries take in all, as `sizeof` gives them; None for no limit. It evicts the least
            recently used entries until both limits hold.
        sizeof: An entry's size in bytes, given its key and value; needed with `maxbytes` or `maxentrybytes`.
        maxentrybytes: The most bytes one entry takes, as `sizeof` gives it; None for no limit. A larger one isn't
            kept, and counts as rejected (`rejected`).

    Raises:
        ValueError: `maxbytes` or `maxentrybytes` without `sizeof`.
    """

    def __init__(
        self,
        maxsize: int,
        maxbytes: int | None = None,
        sizeof: Callable[[K, V], int] | None = None,
        maxentrybytes: int | None = None,
    ) -> None:
        """Start empty."""
        if (maxbytes is not None or maxentrybytes is not None) and sizeof is None:
            raise ValueError("a byte limit needs a way to size entries")
        self.maxsize = maxsize
        self.maxbytes = maxbytes
        self.maxentrybytes = maxentrybytes
        self._sizeof = sizeof
        self._lock = threading.Lock()
        self._entries: OrderedDict[K, tuple[V, int]] = OrderedDict()
        self._bytes = 0
        self._hits = 0
        self._misses = 0
        self._rejected = 0

    @property
    def currbytes(self) -> int:
        """Return how many bytes its entries take, as `sizeof` gives them; 0 without it."""
        return self._bytes

    @property
    def rejected(self) -> int:
        """Return how many times it didn't keep a value as larger than `maxentrybytes`: each `put` counts."""
        return self._rejected

    @property
    def largest(self) -> int | None:
        """Return the bytes of its largest entry, as `sizeof` gives it; None if it's empty."""
        with self._lock:
            return max((size for _, size in self._entries.values()), default=None)

    def get(self, key: K) -> V | None:
        """Return a key's value, as most recently used, counting a hit; None if it has none, counting a miss."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            self._hits += 1
            self._entries.move_to_end(key)
            return entry[0]

    def put(self, key: K, value: V) -> None:
        """Keep a key's value, as most recently used, evicting the least recently used past `maxsize` or `maxbytes`.

        An entry larger than `maxentrybytes` isn't kept, and counts as rejected; one larger than `maxbytes` alone evicts
        every other, and isn't kept.
        """
        if self.maxsize <= 0:
            return
        size = 0 if self._sizeof is None else self._sizeof(key, value)
        with self._lock:
            if self.maxentrybytes is not None and size > self.maxentrybytes:
                self._rejected += 1
                return
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[1]
            self._entries[key] = (value, size)
            self._bytes += size
            while self._entries and (
                len(self._entries) > self.maxsize or (self.maxbytes is not None and self._bytes > self.maxbytes)
            ):
                self._bytes -= self._entries.popitem(last=False)[1][1]

    def cache_clear(self) -> None:
        """Remove every entry, and reset the statistics, as `functools`' `cache_clear()` does."""
        with self._lock:
            self._entries.clear()
            self._bytes = self._hits = self._misses = self._rejected = 0

    def cache_info(self) -> CacheInfo:
        """Return its statistics, with `functools`' fields: entries, not bytes (`currbytes`)."""
        return CacheInfo(self._hits, self._misses, self.maxsize, len(self._entries))

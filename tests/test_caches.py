"""Tests for the caches' decorators, registry and LRU cache (`browl.caches`)."""

import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

import browl.caches
from browl.caches import CacheInfo, LRUCache, lru_cache, registered


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test an empty registry, so its functions don't join the app's."""
    monkeypatch.setattr(browl.caches, "_REGISTRY", {})


def test_lru_cache() -> None:
    """Check that a function cached with `lru_cache` is cached as `functools` does, and registered by its name."""

    @lru_cache(maxsize=2)
    def double(x: int) -> int:
        return 2 * x

    assert [double(each) for each in (1, 1, 2, 3, 1)] == [2, 2, 4, 6, 2]
    name = f"{__name__}.test_lru_cache.<locals>.double"
    assert registered() == {name: double}
    assert double.cache_info() == CacheInfo(hits=1, misses=4, maxsize=2, currsize=2)
    registered()[name].cache_clear()  # the registry's entry is the function's cache itself
    assert double.cache_info() == CacheInfo(hits=0, misses=0, maxsize=2, currsize=0)


def test_unbounded() -> None:
    """Check that a function cached with `maxsize=None` keeps every result, and is registered under the name given."""

    @lru_cache(maxsize=None)
    def one() -> int:
        return 1

    @lru_cache(maxsize=None, name="two")
    def two() -> int:
        return 2

    assert (one(), one(), two()) == (1, 1, 2)
    assert {name: each.cache_info() for name, each in registered().items()} == {
        f"{__name__}.test_unbounded.<locals>.one": CacheInfo(hits=1, misses=1, maxsize=None, currsize=1),
        "two": CacheInfo(hits=0, misses=1, maxsize=None, currsize=1),
    }


def test_duplicate_name() -> None:
    """Check that two caches can't have one name, so neither's statistics hide the other's."""
    lru_cache(name="same")(lambda: None)
    with pytest.raises(ValueError, match="'same' is registered already"):
        lru_cache(name="same")(lambda: None)


def test_lru() -> None:
    """Check that `LRUCache` evicts the least recently used entry, and counts hits and misses until it's cleared."""
    lru: LRUCache[str, int] = LRUCache(2)
    lru.put("a", 1)
    lru.put("b", 2)
    assert lru.get("a") == 1  # now more recently used than b
    lru.put("c", 3)
    assert (lru.get("b"), lru.get("a"), lru.get("c")) == (None, 1, 3)
    assert lru.cache_info() == CacheInfo(hits=3, misses=1, maxsize=2, currsize=2)
    lru.cache_clear()
    assert lru.cache_info() == CacheInfo(hits=0, misses=0, maxsize=2, currsize=0)


def test_lru_off() -> None:
    """Check that an `LRUCache` of size 0 keeps nothing."""
    lru: LRUCache[str, int] = LRUCache(0)
    lru.put("a", 1)
    assert (lru.get("a"), lru.cache_info()) == (None, CacheInfo(hits=0, misses=1, maxsize=0, currsize=0))


def lengths() -> LRUCache[str, str]:
    """Return an `LRUCache` of 3 strings, of 5 bytes in all, sized by their length."""
    return LRUCache(3, maxbytes=5, sizeof=lambda _, value: len(value))


def test_lru_bytes() -> None:
    """Check that an `LRUCache` with a byte limit evicts the least recently used past it, and counts its bytes."""
    lru = lengths()
    lru.put("a", "xx")
    lru.put("b", "xx")
    assert lru.get("a") == "xx"  # now more recently used than b
    lru.put("c", "xx")  # 6 bytes: b goes
    assert (lru.get("b"), lru.get("a"), lru.get("c"), lru.currbytes) == (None, "xx", "xx", 4)
    lru.put("d", "xxxxxx")  # alone past the limit: evicts every other, and isn't kept
    assert (lru.cache_info().currsize, lru.currbytes) == (0, 0)


def test_lru_count_and_bytes() -> None:
    """Check that an `LRUCache` with both limits evicts past either."""
    lru = lengths()
    for key in "abcd":
        lru.put(key, "x")  # 4 bytes, but 4 entries: a goes
    assert ([lru.get(key) for key in "abcd"], lru.currbytes) == ([None, "x", "x", "x"], 3)
    lru.put("e", "xxxx")  # 4 entries and 7 bytes: b goes for the count, then c for the bytes
    assert ([lru.get(key) for key in "bcde"], lru.currbytes) == ([None, None, "x", "xxxx"], 5)


def test_lru_replace() -> None:
    """Check that replacing a key's value counts only the new value's bytes."""
    lru = lengths()
    lru.put("a", "xxxx")
    lru.put("a", "x")
    lru.put("b", "xxxx")
    assert (lru.get("a"), lru.currbytes) == ("x", 5)


def test_lru_clear_bytes() -> None:
    """Check that clearing an `LRUCache` resets its bytes."""
    lru = lengths()
    lru.put("a", "xx")
    lru.cache_clear()
    assert lru.currbytes == 0
    lru.put("b", "xxxxx")
    assert lru.get("b") == "xxxxx"


def test_lru_bytes_need_size() -> None:
    """Check that a byte limit, total or per value, needs a way to size values."""
    with pytest.raises(ValueError, match="needs a way to size"):
        LRUCache(3, maxbytes=5)
    with pytest.raises(ValueError, match="needs a way to size"):
        LRUCache(3, maxentrybytes=5)


def test_lru_threads() -> None:
    """Check that threads can share an `LRUCache`: none finds an entry gone midway, and its bytes stay right."""
    lru = lengths()

    def use(first: int) -> None:
        for n in range(first, first + 20_000):
            lru.put(str(n % 7), "x" * (n % 3))
            lru.get(str((n + first) % 7))

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(use, range(4)))
    finally:
        sys.setswitchinterval(interval)
    kept = [value for key in map(str, range(7)) if (value := lru.get(key)) is not None]
    assert lru.currbytes == sum(map(len, kept)) <= 5


def test_lru_rejected() -> None:
    """Check that an `LRUCache` doesn't keep a value larger than `maxentrybytes`, counts it, and resets the count."""
    lru: LRUCache[str, str] = LRUCache(3, maxbytes=10, sizeof=lambda _, value: len(value), maxentrybytes=3)
    lru.put("a", "xxx")
    lru.put("b", "xxxx")
    lru.put("a", "xxxxx")  # leaves the old value
    assert ([lru.get(key) for key in "ab"], lru.currbytes, lru.rejected) == (["xxx", None], 3, 2)
    lru.cache_clear()
    assert lru.rejected == 0


def test_lru_largest() -> None:
    """Check that an `LRUCache` reports its largest value's size: None while empty, and after replacing or evicting."""
    lru = lengths()
    assert lru.largest is None
    lru.put("a", "xxx")
    lru.put("b", "x")
    assert lru.largest == 3
    lru.put("a", "xx")
    assert lru.largest == 2
    lru.put("c", "xxx")  # evicts b
    assert (lru.get("b"), lru.largest) == (None, 3)
    lru.put("d", "x")  # evicts a
    lru.put("e", "xx")  # evicts c, the largest
    assert ([lru.get(key) for key in "acde"], lru.largest) == ([None, None, "x", "xx"], 2)
    lru.cache_clear()
    assert lru.largest is None

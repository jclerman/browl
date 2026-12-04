"""Tests for gzipped load files' names and the streaming check of their content (P-29a)."""

import gzip
import random
from pathlib import Path

import pytest

from browl.compressed import (
    Gunzip,
    GunzipError,
    GunzipLimitError,
    decompressed_start,
    is_gzipped,
    open_file,
    plain_path,
)

DATA = random.Random(0).randbytes(100_000) + b"x" * 3_000_000
"""Data some of which compresses, and some doesn't."""


def pieces(data: bytes, size: int) -> list[bytes]:
    """Return the data split into pieces of `size` bytes."""
    return [data[start : start + size] for start in range(0, len(data), size)]


def test_names(tmp_path: Path) -> None:
    """A name ending in `.gz`, in any case, says gzipped; its plain path drops only that suffix."""
    assert is_gzipped("o.ttl.gz") and is_gzipped(Path("o.TTL.GZ"))
    assert not is_gzipped("o.ttl")
    assert plain_path(Path("a/o.ofn.gz")) == Path("a/o.ofn")
    assert plain_path(Path("a/o.ofn")) == Path("a/o.ofn")


def test_open_file(tmp_path: Path) -> None:
    """A gzipped file is read decompressed, any other as it is."""
    (tmp_path / "o.ttl.gz").write_bytes(gzip.compress(b"content"))
    (tmp_path / "o.ttl").write_bytes(b"plain")
    with open_file(tmp_path / "o.ttl.gz") as file:
        assert file.read() == b"content"
    with open_file(tmp_path / "o.ttl") as file:
        assert file.read() == b"plain"


@pytest.mark.parametrize("size", [1, 7777, 1 << 20, len(DATA)])
def test_gunzip(size: int) -> None:
    """A stream fed in pieces of any size, over several members, is counted whole, and its start kept."""
    compressed = gzip.compress(DATA[:5000]) + gzip.compress(DATA[5000:]) + gzip.compress(b"")
    gunzip = Gunzip(len(DATA), 100)
    split = pieces(compressed, size) if size > 1 else [*pieces(compressed[:50_000], 1), compressed[50_000:]]
    for piece in split:
        gunzip.feed(piece)
    gunzip.finish()
    assert gunzip.size == len(DATA)
    assert gunzip.sample == DATA[:100]


def test_gunzip_limit() -> None:
    """A stream that decompresses past its limit is stopped within a piece of output, not after decompressing it all."""
    gunzip = Gunzip(1_000_000)
    with pytest.raises(GunzipLimitError, match=r"^it decompresses to more than 1,000,000 bytes$"):
        gunzip.feed(gzip.compress(bytes(100_000_000)))  # about 100 KB, expanding a thousandfold
    assert gunzip.size <= 1_000_000 + (1 << 20)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"not gzip", "^it isn't valid gzip"),
        (gzip.compress(b"data") + b"junk", "^it isn't valid gzip"),
        (b"\x1f\x8b\x07" + bytes(7), "^it isn't valid gzip"),
    ],
    ids=["not-gzip", "trailing-junk", "bad-method"],
)
def test_gunzip_invalid(data: bytes, message: str) -> None:
    """Data that isn't gzip, even after a valid member, is refused."""
    with pytest.raises(GunzipError, match=message):
        Gunzip(1000).feed(data)


@pytest.mark.parametrize(
    "data", [b"", gzip.compress(b"data")[:-1], gzip.compress(b"data")[:5]], ids=["empty", "last-byte", "header"]
)
def test_gunzip_cut_short(data: bytes) -> None:
    """A stream that's empty, or ends within a member, is cut short."""
    gunzip = Gunzip(1000)
    gunzip.feed(data)
    with pytest.raises(GunzipError, match=r"^its gzip stream is cut short$"):
        gunzip.finish()


def test_decompressed_start() -> None:
    """The start of a stream's start is decompressed, up to the size asked for."""
    compressed = gzip.compress(DATA)
    assert decompressed_start(compressed[:8192], 1000) == DATA[:1000]
    assert decompressed_start(compressed[:5], 1000) == b""
    with pytest.raises(GunzipError):
        decompressed_start(b"not gzip", 1000)

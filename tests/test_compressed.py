"""Tests for gzipped load files' names and the streaming check of their content (P-29a)."""

import errno
import gzip
import io
import random
from pathlib import Path

import pytest

from browl.compressed import INPUT_SLACK_BYTES, Gunzip, GunzipError, GunzipLimitError, is_gzipped, open_file, plain_path

DATA = random.Random(0).randbytes(100_000) + b"x" * 3_000_000
"""Data some of which compresses, and some doesn't."""


def gz(data: bytes) -> bytes:
    """Return the data gzipped, the same each time (no timestamp)."""
    return gzip.compress(data, mtime=0)


def with_name(member: bytes, name_bytes: int) -> bytes:
    """Return a gzip member with a file name (FNAME) of `name_bytes` in its header, which decompresses to nothing."""
    flags = member[3] | 0x08
    return member[:3] + bytes([flags]) + member[4:10] + b"n" * name_bytes + b"\0" + member[10:]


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


@pytest.mark.parametrize("name", ["converted.ttl", "ontology.ttl.gz"])
def test_open_file_refuses_a_symlink(tmp_path: Path, name: str) -> None:
    """A job's file, plain or gzipped, is opened refusing a symlink (P-64; M1 of P-61's review)."""
    (tmp_path / "secret").write_bytes(gzip.compress(b"secret"))
    (tmp_path / name).symlink_to(tmp_path / "secret")
    with pytest.raises(OSError) as raised:
        open_file(tmp_path / name)
    assert raised.value.errno == errno.ELOOP


def test_gzipped_file_closed(tmp_path: Path) -> None:
    """Closing a gzipped file read decompressed closes the file it reads, too."""
    (tmp_path / "o.ttl.gz").write_bytes(gzip.compress(b"content"))
    file = open_file(tmp_path / "o.ttl.gz")
    assert isinstance(file, gzip.GzipFile)
    raw = file.fileobj
    file.close()
    assert isinstance(raw, io.IOBase)
    assert raw.closed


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
        (bytes(20), "^it isn't valid gzip"),  # padding with no member before it
        (gzip.compress(b"data") + b"junk", "^it isn't valid gzip"),
        (b"\x1f\x8b\x07" + bytes(7), "^it isn't valid gzip"),
    ],
    ids=["not-gzip", "zeros", "trailing-junk", "bad-method"],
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


@pytest.mark.parametrize(
    "data",
    [with_name(gz(b"x"), INPUT_SLACK_BYTES), gz(b"") * (INPUT_SLACK_BYTES // len(gz(b"")) + 1) + gz(b"x")],
    ids=["file-name", "empty-members"],
)
def test_gunzip_far_larger(data: bytes) -> None:
    """A stream whose header fields or empty members put its input more than the slack ahead of its output is refused.

    The check counts every piece fed, so it holds however the stream is split.
    """
    gunzip = Gunzip(len(DATA))
    with pytest.raises(
        GunzipError, match=r"^its gzip headers, empty members or padding are far larger than its content$"
    ):
        for piece in pieces(data, 1 << 16):
            gunzip.feed(piece)


def test_gunzip_slack() -> None:
    """Data that doesn't compress, larger than the slack, a header with a long name, and empty members, all pass."""
    data = random.Random(1).randbytes(3 * INPUT_SLACK_BYTES)
    compressed = with_name(gz(b""), 1000) + gz(b"") * 1000 + gz(data)
    assert len(compressed) > len(data)
    gunzip = Gunzip(len(data))
    for piece in pieces(compressed, 1 << 20):
        gunzip.feed(bytearray(piece))
    gunzip.finish()
    assert gunzip.size == len(data)


@pytest.mark.parametrize("split", [False, True], ids=["whole", "split"])
def test_gunzip_padding(split: bool) -> None:
    """Zeros after the last member are padding, also when fed apart from it."""
    data = gz(b"data") + bytes(1000)
    gunzip = Gunzip(1000)
    for piece in [data[:30], data[30:31], data[31:]] if split else [data]:
        gunzip.feed(piece)
    gunzip.finish()
    assert gunzip.size == 4


@pytest.mark.parametrize(
    ("data", "single"),
    [
        (gz(b"data"), True),
        (gz(b"data") + gz(b"more"), False),
        (gz(b"") + gz(b"data"), False),
        (gz(b"data") + bytes(1), False),
    ],
    ids=["one", "two", "empty-first", "padded"],
)
def test_gunzip_single_member(data: bytes, single: bool) -> None:
    """A stream is a single member only if it has one, with no padding after it: what HTTP clients decode whole."""
    gunzip = Gunzip(1000)
    for piece in pieces(data, 7):
        gunzip.feed(piece)
    gunzip.finish()
    assert gunzip.single_member is single


@pytest.mark.parametrize(
    "data",
    [gz(b"data") + bytes(10) + gz(b"data"), gz(b"data") + bytes(10) + b"junk"],
    ids=["member", "junk"],
)
def test_gunzip_after_padding(data: bytes) -> None:
    """Data after the padding, even another member, is refused: Java's readers stop at the padding."""
    gunzip = Gunzip(1000)
    with pytest.raises(GunzipError, match=r"^it isn't valid gzip: it has data after its zero padding$"):
        gunzip.feed(data)

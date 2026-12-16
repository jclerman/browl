"""Gzipped load files (P-29a, DESIGN.md §2.4 "Gzipped files"): their names, and checking them as they stream in."""

import gzip
import hashlib
import io
import os
import zlib
from collections.abc import Buffer
from pathlib import Path

GZIP_SUFFIX = ".gz"

GZIP_MAGIC = b"\x1f\x8b"
"""How a gzip stream starts."""

GZIP_WBITS = 16 + zlib.MAX_WBITS
"""zlib's window bits for a gzip header and trailer. Compressing with them writes a header with no file name and a time
of 0, so a fixed level gives the same bytes every time (`browl.download.COMPRESS_LEVEL`)."""

INPUT_SLACK_BYTES = 1 << 20
"""How far a stream's input may run ahead of its output. gzip adds about 20 bytes a member, and at most 0.03% to data
that doesn't compress, so a real ontology never gets this far ahead; huge header fields, empty members or padding would,
costing storage and time that the decompressed size doesn't count."""

_OUTPUT_BYTES = 1 << 20
"""The most decompressed output held at once, however much one piece of input expands to."""


def is_gzipped(path: Path | str) -> bool:
    """Return whether a file's name says it's gzipped."""
    return str(path).lower().endswith(GZIP_SUFFIX)


def plain_path(path: Path) -> Path:
    """Return a file's path without its `.gz` suffix, if it has one."""
    return path.with_suffix("") if is_gzipped(path) else path


OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
"""How a job's file is opened to read (`open_file`)."""


def open_file(path: Path) -> io.BufferedIOBase:
    """Open a job's file to read, decompressing it if its name says it's gzipped.

    It's opened refusing a symlink (`O_NOFOLLOW`), as defense in depth behind the check of each tool's output
    (`browl.outbox.move_output`) and of each download (`browl.download.find_file`), so a file swapped for a symlink
    since its check isn't followed; and with `O_NONBLOCK`, so a FIFO in its place fails the read rather than blocking
    the open. It changes nothing for a regular file.

    Raises:
        OSError: `ELOOP`, it's a symlink; or it can't be opened.
    """
    descriptor = os.open(path, OPEN_FLAGS)
    return _GzipReader(descriptor) if is_gzipped(path) else open(descriptor, "rb")


class _GzipReader(gzip.GzipFile):
    """A gzipped file read decompressed, closing the file it reads when it's closed, as `GzipFile` doesn't."""

    def __init__(self, descriptor: int) -> None:
        """Read the file open at `descriptor`, which it takes over."""
        self._raw = io.FileIO(descriptor)
        super().__init__(fileobj=self._raw, mode="rb")

    def close(self) -> None:
        """Close it, and the file it reads."""
        try:
            super().close()
        finally:
            self._raw.close()


class GunzipError(ValueError):
    """A gzipped file isn't valid gzip, is cut short, or decompresses to more than its limit."""


class GunzipLimitError(GunzipError):
    """A gzipped file decompresses to more than its limit."""


class Gunzip:
    """Decompress a gzip stream fed in pieces, keeping only its start and counting its size.

    Several gzip members one after another (as `bgzip` and `cat a.gz b.gz` write) are one stream, as `gzip -d` reads
    them; zeros after the last member are padding, as Python's `gzip` reads them.

    Args:
        limit: The most the stream may decompress to.
        sample_bytes: How much of the decompressed start to keep (`sample`).
        digest: Whether to hash what it decompresses to (`sha256`).

    Attributes:
        size: How many bytes it has decompressed to so far.
        sample: The decompressed stream's start, up to `sample_bytes`.
        sha256: The SHA-256 of what it has decompressed to so far, if `digest`; else None.
    """

    def __init__(self, limit: int, sample_bytes: int = 0, digest: bool = False) -> None:
        """Start a stream."""
        self._limit = limit
        self._sample_bytes = sample_bytes
        self._member = zlib.decompressobj(GZIP_WBITS)
        self._in_member = False  # whether the current member has had any input
        self._members = 0  # members ended
        self._padded = False  # whether zero padding has started, after the last member
        self._fed = 0
        self.size = 0
        self.sample = bytearray()
        self.sha256 = hashlib.sha256() if digest else None

    def feed(self, data: Buffer) -> None:
        """Decompress the stream's next piece.

        Raises:
            GunzipError: It isn't gzip, or its input runs more than `INPUT_SLACK_BYTES` ahead of its output.
            GunzipLimitError: The stream decompresses to more than the limit.
        """
        view = memoryview(data)
        self._fed += view.nbytes
        while view or self._in_member:
            if not self._in_member and (self._padded or (self._members and view[0] == 0)):
                if view.tobytes().lstrip(b"\0"):
                    raise GunzipError("it isn't valid gzip: it has data after its zero padding")
                self._padded = True
                break
            self._in_member = True
            try:
                output = self._member.decompress(view, _OUTPUT_BYTES)
            except zlib.error as error:
                raise GunzipError(f"it isn't valid gzip ({error})") from error
            self._count(output)
            if self._member.eof:
                view = memoryview(self._member.unused_data)
                self._member = zlib.decompressobj(GZIP_WBITS)
                self._in_member = False
                self._members += 1
            elif self._member.unconsumed_tail or len(output) == _OUTPUT_BYTES:
                view = memoryview(self._member.unconsumed_tail)  # more output waits for it, or in zlib
            else:
                break
        if self._fed > self.size + INPUT_SLACK_BYTES:
            raise GunzipError("its gzip headers, empty members or padding are far larger than its content")

    def finish(self) -> None:
        """Check that the stream ended where its last member, or the padding after it, did.

        Raises:
            GunzipError: It's cut short, or empty.
        """
        if self._in_member or not self._members:
            raise GunzipError("its gzip stream is cut short")

    @property
    def single_member(self) -> bool:
        """Whether the stream so far is one gzip member, with no padding: what HTTP clients decode whole."""
        return self._members == 1 and not self._in_member and not self._padded

    def _count(self, output: bytes) -> None:
        self.size += len(output)
        if self.size > self._limit:
            raise GunzipLimitError(f"it decompresses to more than {self._limit:,} bytes")
        if self.sha256 is not None:
            self.sha256.update(output)
        if len(self.sample) < self._sample_bytes:
            self.sample += output[: self._sample_bytes - len(self.sample)]

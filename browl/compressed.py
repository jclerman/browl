"""Gzip-compressed load files (P-29a): their names, and checking them as they stream in.

An upload or a fetched import may be gzipped. It's stored as it arrived, with `.gz` after its syntax's suffix
(`ontology.ttl.gz`), and read as it is: Jena's `riot` and `tdb2.tdbloader`, and ROBOT, decompress a `.gz` file by its
suffix; the OWLAPI, from a gzip document source (`browl.ofn`). Only gzip is read: ROBOT reads no other compression.

As a gzipped file streams in, `Gunzip` decompresses it, keeping only its start and its size, so a file that would
decompress to more than the limit (a decompression bomb) is stopped before it's stored whole.
"""

import gzip
import io
import zlib
from pathlib import Path

GZIP_SUFFIX = ".gz"

GZIP_MAGIC = b"\x1f\x8b"
"""How a gzip stream starts."""

COMPRESSION_RATIO = 5
"""What a gzipped upload's size is limited to, as a fraction of `MAX_UPLOAD_BYTES`, which limits its decompressed size.

It's lower than gzip achieves on real ontologies (research/P-29a), so a compressed upload that's within the
decompressed limit is never refused for its compressed size."""

_OUTPUT_BYTES = 1 << 20
"""The most decompressed output held at once, however much one piece of input expands to."""

_GZIP_WBITS = 16 + zlib.MAX_WBITS
"""zlib's window bits for a gzip header and trailer."""


def is_gzipped(path: Path | str) -> bool:
    """Return whether a file's name says it's gzipped."""
    return str(path).lower().endswith(GZIP_SUFFIX)


def plain_path(path: Path) -> Path:
    """Return a file's path without its `.gz` suffix, if it has one."""
    return path.with_suffix("") if is_gzipped(path) else path


def open_file(path: Path) -> io.BufferedIOBase:
    """Open a file to read, decompressing it if its name says it's gzipped."""
    return gzip.open(path, "rb") if is_gzipped(path) else path.open("rb")


class GunzipError(ValueError):
    """A gzipped file isn't valid gzip, is cut short, or decompresses to more than its limit."""


class GunzipLimitError(GunzipError):
    """A gzipped file decompresses to more than its limit."""


class Gunzip:
    """Decompress a gzip stream fed in pieces, keeping only its start and counting its size.

    Several gzip members one after another (as `pigz` and `cat` can write) are one stream, as `gzip -d` reads them.

    Args:
        limit: The most the stream may decompress to.
        sample_bytes: How much of the decompressed start to keep (`sample`).

    Attributes:
        size: How many bytes it has decompressed to so far.
        sample: The decompressed stream's start, up to `sample_bytes`.
    """

    def __init__(self, limit: int, sample_bytes: int = 0) -> None:
        """Start a stream."""
        self._limit = limit
        self._sample_bytes = sample_bytes
        self._member = zlib.decompressobj(_GZIP_WBITS)
        self._in_member = False  # whether the current member has had any input
        self._members = 0  # members ended
        self.size = 0
        self.sample = bytearray()

    def feed(self, data: bytes) -> None:
        """Decompress the stream's next piece.

        Raises:
            GunzipError: It isn't gzip.
            GunzipLimitError: The stream decompresses to more than the limit.
        """
        while data or self._in_member:
            self._in_member = True
            try:
                output = self._member.decompress(data, _OUTPUT_BYTES)
            except zlib.error as error:
                raise GunzipError(f"it isn't valid gzip ({error})") from error
            self._count(output)
            if self._member.eof:
                data = self._member.unused_data
                self._member = zlib.decompressobj(_GZIP_WBITS)
                self._in_member = False
                self._members += 1
            elif self._member.unconsumed_tail or len(output) == _OUTPUT_BYTES:
                data = self._member.unconsumed_tail  # more output waits for it, or in zlib
            else:
                return

    def finish(self) -> None:
        """Check that the stream ended where its last member did.

        Raises:
            GunzipError: It's cut short, or empty.
        """
        if self._in_member or not self._members:
            raise GunzipError("its gzip stream is cut short")

    def _count(self, output: bytes) -> None:
        self.size += len(output)
        if self.size > self._limit:
            raise GunzipLimitError(f"it decompresses to more than {self._limit:,} bytes")
        if len(self.sample) < self._sample_bytes:
            self.sample += output[: self._sample_bytes - len(self.sample)]


def decompressed_start(data: bytes, sample_bytes: int) -> bytes:
    """Return the decompressed start of a gzip stream's start, up to `sample_bytes`; less if `data` holds less.

    Raises:
        GunzipError: It isn't gzip.
    """
    try:
        return zlib.decompressobj(_GZIP_WBITS).decompress(data, sample_bytes)
    except zlib.error as error:
        raise GunzipError(f"it isn't valid gzip ({error})") from error

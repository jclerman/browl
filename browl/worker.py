"""A worker's side of a pool of worker processes (`browl.worker_pool`, DESIGN.md §2.1): frames, and the loop it runs.

A worker takes requests on its standard input, each a frame (`frame`), and answers each with a frame on its standard
output, once it has sent `READY`. Anything else written to its standard output goes to its standard error.

It imports little, as every worker does (`tests/test_worker_imports.py`).
"""

import logging
import os
import signal
import sys
from collections.abc import Callable
from typing import BinaryIO

from browl import logs
from browl.prctl import die_with_parent

READY = b"ready"
"""The frame a worker sends once it can take requests."""

FRAME_HEADER_BYTES = 4
"""The length of a frame's header: its payload's length, big-endian."""


def frame(payload: bytes) -> bytes:
    """Return a frame: the payload's length (`FRAME_HEADER_BYTES`, big-endian), then the payload."""
    return len(payload).to_bytes(FRAME_HEADER_BYTES) + payload


def write_frame(stream: BinaryIO, payload: bytes) -> None:
    """Write a frame (`frame`)."""
    stream.write(frame(payload))
    stream.flush()


def read_frame(stream: BinaryIO) -> bytes | None:
    """Read a frame (`write_frame`); return its payload, or None at the stream's end.

    Raises:
        EOFError: The stream ended within the frame.
    """
    header = stream.read(FRAME_HEADER_BYTES)
    if not header:
        return None
    if len(header) < FRAME_HEADER_BYTES:
        raise EOFError("the stream ended within a frame's header")
    length = int.from_bytes(header)
    payload = stream.read(length)
    if len(payload) < length:
        raise EOFError("the stream ended within a frame")
    return payload


def run(prepare: Callable[[], Callable[[bytes], bytes]]) -> None:
    """Run a worker: get ready, say so, and answer requests until the standard input ends.

    Args:
        prepare: Gets ready, and returns what answers a request with a reply; called once what it writes to the
            standard output goes to the standard error.
    """
    die_with_parent(os.getppid())
    logs.configure(others=logging.INFO)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C reaches the whole process group; the web process stops it
    replies = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    answer = prepare()
    write_frame(replies, READY)
    requests = sys.stdin.buffer
    while (request := read_frame(requests)) is not None:
        write_frame(replies, answer(request))

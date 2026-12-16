"""Putting a finished file in place durably: synced, renamed over its target, and the rename synced."""

import os
from pathlib import Path


def replace_durably(temp: Path, path: Path) -> None:
    """Sync a complete temporary file, rename it to its path, and sync the directory: a crash leaves one or the other.

    Raises:
        OSError: A sync or the rename failed.
    """
    fsync(temp)
    os.replace(temp, path)
    fsync(path.parent)


def fsync(path: Path) -> None:
    """Flush a file's or directory's data and metadata to disk."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

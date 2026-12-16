"""The tools' outbox (P-64): where ROBOT and the OFN conversion write, and how their outputs reach the job's directory.

In the Compose deployment the sandbox mounts the jobs volume (`DATA_DIR/uploads`) read-only, and only its `outbox/`
directory read-write, so a tool that ran code there can't change what the app wrote. Each output goes to its own name in
the outbox (`outbox_path`); once the tool has succeeded, the app moves it into the job's directory with `rename()`,
which moves a symlink rather than following it, and then checks it there, where only the app writes (`move_output`).
The app's single mount of the volume holds both directories, so the move is atomic and copies nothing. Without the
sandbox (no `SANDBOX_SOCKET`), the tools run in the app's container and use the same outbox.

The app empties the outbox on each upload (`clear_outbox`), but never removes the directory: the sandbox's mount of it
would then hold a directory no longer on the volume. A one-shot service creates it before the sandbox starts, since
Docker mounts only a subpath that exists (DESIGN.md §2.4, "The sandbox").

This module needs only the standard library and `StageError`, as `browl.ofn` imports it in the sandbox too.
"""

import os
import secrets
import shutil
import stat
from pathlib import Path

from browl.jobtypes import StageError

OUTBOX_DIR = "outbox"
"""The outbox's directory in the uploads directory, beside the jobs' directories."""
UPLOADS_DIR = "uploads"
"""The uploads' directory in `DATA_DIR`, the jobs volume in the Compose deployment; each job's files go in a
subdirectory named for its generation (`browl.upload.upload_path`)."""


def outbox_dir(data_dir: Path) -> Path:
    """Return the outbox's directory, `DATA_DIR/uploads/outbox`."""
    return data_dir / UPLOADS_DIR / OUTBOX_DIR


def outbox_path(data_dir: Path, target: Path) -> Path:
    """Return a new name in the outbox for a tool's output bound for `target`, creating the outbox if it's missing.

    The name is unique to this run, and ends with `target`'s name, whose suffix tells ROBOT the syntax to write.
    """
    outbox = outbox_dir(data_dir)
    outbox.mkdir(parents=True, exist_ok=True)
    return outbox / f"{secrets.token_hex(8)}-{target.name}"


def check_regular(path: Path) -> None:
    """Check, without following a symlink, that `path` is a regular file with one link.

    Raises:
        StageError: It isn't, naming it and what it is.
    """
    try:
        status = path.lstat()
    except FileNotFoundError as error:
        raise StageError(f"{path.name} wasn't written") from error
    if stat.S_ISLNK(status.st_mode):
        raise StageError(f"{path.name} is a symlink, not a regular file")
    if not stat.S_ISREG(status.st_mode):
        raise StageError(f"{path.name} isn't a regular file")
    if status.st_nlink != 1:
        raise StageError(f"{path.name} has {status.st_nlink} links, not one")


def move_output(source: Path, target: Path) -> None:
    """Move a tool's output from the outbox to `target` in the job's directory, and check it there (`check_regular`).

    `rename()` moves a symlink or directory as it is, so nothing is followed; one that fails the check is removed.

    Raises:
        StageError: The output is missing, or isn't a regular file with one link.
    """
    try:
        source.rename(target)
    except FileNotFoundError as error:
        raise StageError(f"{target.name} wasn't written") from error
    try:
        check_regular(target)
    except StageError:
        remove_entry(target)
        raise


def remove_entry(path: Path) -> None:
    """Remove a file, symlink or directory, if it's there, without following a symlink."""
    try:
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
    except FileNotFoundError:
        pass


def clear_outbox(data_dir: Path) -> None:
    """Remove everything in the outbox, keeping the directory; create it if it's missing."""
    outbox = outbox_dir(data_dir)
    outbox.mkdir(parents=True, exist_ok=True)
    for entry in outbox.iterdir():
        remove_entry(entry)


def open_job_file(path: Path) -> int:
    """Open a job's file to read, refusing a symlink (`O_NOFOLLOW`), as defense in depth behind `check_regular`.

    Returns:
        The file descriptor, which the caller closes, e.g. by `open(fd, "rb")`.

    Raises:
        OSError: It couldn't be opened, e.g. it's a symlink (`ELOOP`).
    """
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

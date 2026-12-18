"""The tools' outbox (P-64; DESIGN.md §2.4, "The sandbox"): where ROBOT and the OFN conversion write their outputs.

Each output goes to a name of its own in the outbox (`outbox_path`), and once its tool has succeeded, the app moves it
into the job's directory and checks it there (`move_output`). The app empties the outbox (`clear_outbox`) but never
removes it, as the sandbox mounts it.

This module needs only the standard library and `StageError`, as `browl.ofn` imports it in the sandbox too.
"""

import logging
import os
import secrets
import shutil
import stat
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from browl.jobtypes import StageError

logger = logging.getLogger(__name__)

OUTBOX_DIR = "outbox"
"""The outbox's directory in the uploads directory, beside the jobs' directories."""
UPLOADS_DIR = "uploads"
"""The uploads' directory in `DATA_DIR`, the jobs volume in the Compose deployment; each job's files go in a
subdirectory named for its generation (`browl.upload.upload_path`)."""

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
"""How a directory is opened to remove what's in it, relative to its descriptor: refusing a symlink in its place."""
_OWNER_ONLY = 0o700
"""The mode a directory gets when the sandbox's mode (it runs as the app's user) stops the app removing its entries."""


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


def check_regular(path: Path, name: str | None = None) -> os.stat_result:
    """Check, without following a symlink, that `path` is a regular file with one link, and return its `lstat` result.

    Raises:
        StageError: It isn't, naming it, or `name` if given, and saying what it is.
    """
    name = name or path.name
    try:
        status = path.lstat()
    except FileNotFoundError as error:
        raise StageError(f"{name} wasn't written") from error
    if stat.S_ISLNK(status.st_mode):
        raise StageError(f"{name} is a symlink, not a regular file")
    if not stat.S_ISREG(status.st_mode):
        raise StageError(f"{name} isn't a regular file")
    if status.st_nlink != 1:
        raise StageError(f"{name} has {status.st_nlink} links, not one")
    return status


def move_output(source: Path, target: Path) -> None:
    """Move a tool's output from the outbox to `target` in the job's directory, checking it before and after.

    It's checked in the outbox first, so a directory or symlink is never moved in, and again in the job's directory,
    where only the app writes, as the sandbox could have replaced it in between. `rename()` moves the entry itself,
    following no symlink. One that fails the second check is removed.

    Raises:
        StageError: The output is missing, isn't a regular file with one link, or couldn't be moved; each names
            `target`.
    """
    check_regular(source, target.name)
    try:
        source.rename(target)
    except OSError as error:
        raise StageError(f"{target.name} couldn't be moved into the job's directory: {error.strerror}") from error
    try:
        check_regular(target)
    except StageError:
        try:
            remove_entry(target)
        except OSError:
            logger.exception("%s, which failed its check, couldn't be removed", target)
        raise


def remove_entry(path: Path) -> None:
    """Remove a file, symlink or directory, if it's there, following no symlink (`_remove_at`)."""
    try:
        parent = os.open(path.parent, _DIRECTORY_FLAGS)
    except FileNotFoundError:
        return
    try:
        _remove_at(parent, path.name)
    finally:
        os.close(parent)


def clear_outbox(data_dir: Path) -> None:
    """Remove everything in the outbox, keeping the directory, and create it if it's missing.

    It's the sandbox's to write, so it can hold anything, with any mode (`_remove_at`). A failure to clear it is logged,
    not raised: the next run's outputs get names of their own, and a stage's own error, or an upload, mustn't be lost
    to it.
    """
    outbox = outbox_dir(data_dir)
    try:
        outbox.mkdir(parents=True, exist_ok=True)
        outbox.chmod(_OWNER_ONLY)  # Only the app can replace it, so its path is safe to follow.
        directory = os.open(outbox, _DIRECTORY_FLAGS)
        try:
            for name in os.listdir(directory):
                _remove_at(directory, name)
        finally:
            os.close(directory)
    except (OSError, RecursionError) as error:  # RecursionError: Python 3.12's rmtree, on a very deep tree
        logger.warning("The outbox, %s, couldn't be cleared: %s", outbox, error)


def clean_up(data_dir: Path, *paths: Path) -> None:
    """Remove these entries from the job's directory (`remove_entry`), then empty the outbox, even if a removal failed.

    A stage runs it in one thread (`browl.tasks.to_thread_shielded`), so a cancel can't skip a step.
    """
    try:
        for path in paths:
            remove_entry(path)
    finally:
        clear_outbox(data_dir)


def _remove_at(directory: int, name: str, *, restore: bool = False) -> None:
    """Remove the entry `name` in the open `directory`, if it's there, following no symlink.

    A directory's tree is removed with `rmtree`, relative to descriptors, so a symlink swapped in isn't followed. The
    sandbox runs as the app's user, so it can set a mode that stops the removal, which the app, owning the files, can
    restore (`_restoring`). With `restore`, a directory's own mode is restored first.
    """
    try:
        status = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(status.st_mode):
        if restore:
            _chmod_directory(directory, name)
        shutil.rmtree(name, dir_fd=directory, onexc=_restoring(directory, name if restore else None))
    else:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)


def _restoring(base: int, restored: str | None) -> Callable[[Callable[..., object], str, BaseException], None]:
    """Return an `onexc` for `rmtree(..., dir_fd=base)` that restores the modes a permission error needs, and retries.

    On such an error at `path`, a path relative to `base`, it opens `path`'s directory one component at a time,
    refusing symlinks, makes that directory, and `path` if it's one, `_OWNER_ONLY`, and removes `path` again. It gives
    up, raising the error, on a path whose mode it restored already: `restored`. An entry removed meanwhile, as by a
    retry, is no error.
    """

    def onexc(function: Callable[..., object], path: str, error: BaseException) -> None:
        if isinstance(error, FileNotFoundError):
            return
        if not isinstance(error, PermissionError) or path == restored:
            raise error
        *parents, name = path.split(os.sep)
        directory = os.dup(base)
        try:
            for parent in parents:
                opened = os.open(parent, _DIRECTORY_FLAGS, dir_fd=directory)
                os.close(directory)
                directory = opened
            os.fchmod(directory, _OWNER_ONLY)
            _remove_at(directory, name, restore=True)
        finally:
            os.close(directory)

    return onexc


def _chmod_directory(directory: int, name: str) -> None:
    """Make the directory `name`, in the open `directory`, `_OWNER_ONLY`, unless it's been replaced by a symlink.

    A symlink's own mode is changed where the platform can (macOS); Linux can't, raising `ValueError` or
    `NotImplementedError`, so it's left: removing it follows nothing.
    """
    with suppress(ValueError, NotImplementedError):
        os.chmod(name, _OWNER_ONLY, dir_fd=directory, follow_symlinks=False)

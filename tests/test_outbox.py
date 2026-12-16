"""Tests for the tools' outbox (`browl.outbox`, P-64): the move into the job's directory, its checks and the cleanup."""

import errno
import os
from pathlib import Path

import pytest

from browl.jobtypes import StageError
from browl.outbox import (
    OUTBOX_DIR,
    UPLOADS_DIR,
    clear_outbox,
    move_output,
    open_job_file,
    outbox_dir,
    outbox_path,
    remove_entry,
)


@pytest.fixture
def job_dir(data_dir: Path) -> Path:
    """Return a job's directory, with a file the app wrote."""
    job = data_dir / UPLOADS_DIR / "1"
    job.mkdir(parents=True)
    (job / "ontology.ttl").write_text("secret")
    return job


def test_outbox_path(data_dir: Path) -> None:
    """Each output gets a name of its own in the outbox, made if missing, ending with its target's name."""
    target = data_dir / UPLOADS_DIR / "1" / "reasoned.ttl"
    first, second = outbox_path(data_dir, target), outbox_path(data_dir, target)
    assert first.parent == second.parent == data_dir / UPLOADS_DIR / OUTBOX_DIR
    assert first.parent.is_dir()
    assert first != second
    assert first.name.endswith("-reasoned.ttl")


def test_move_output_renames(data_dir: Path, job_dir: Path) -> None:
    """A regular file is moved, the same file rather than a copy, so the move needs no more space."""
    partial = outbox_path(data_dir, job_dir / "reasoned.ttl")
    partial.write_text("x")
    inode = partial.stat().st_ino
    move_output(partial, job_dir / "reasoned.ttl")
    assert not partial.exists()
    assert (job_dir / "reasoned.ttl").stat().st_ino == inode
    assert (job_dir / "reasoned.ttl").read_text() == "x"


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("symlink", "is a symlink, not a regular file"),
        ("dangling symlink", "is a symlink, not a regular file"),
        ("directory", "isn't a regular file"),
        ("linked", "has 2 links, not one"),
        ("fifo", "isn't a regular file"),
        ("missing", "wasn't written"),
    ],
)
def test_move_output_refuses(data_dir: Path, job_dir: Path, kind: str, reason: str) -> None:
    """A symlink, directory, multiply linked file or other non-file fails, naming the output, and is removed."""
    target = job_dir / "reasoned.ttl"
    partial = outbox_path(data_dir, target)
    if kind == "symlink":
        partial.symlink_to(job_dir / "ontology.ttl")
    elif kind == "dangling symlink":
        partial.symlink_to(data_dir / "missing")
    elif kind == "directory":
        partial.mkdir()
        (partial / "file").write_text("x")
    elif kind == "linked":
        partial.write_text("x")
        partial.with_name("link").hardlink_to(partial)
    elif kind == "fifo":
        os.mkfifo(partial)
    with pytest.raises(StageError, match=f"^reasoned.ttl {reason}$"):
        move_output(partial, target)
    assert not target.exists() and not target.is_symlink()
    assert (job_dir / "ontology.ttl").read_text() == "secret"


def test_remove_entry(tmp_path: Path) -> None:
    """A file, a directory and a symlink are removed, without following the symlink; a missing one is no error."""
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "file").write_text("x")
    (tmp_path / "file").write_text("x")
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "file").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "kept")
    for name in ("file", "dir", "link", "missing"):
        remove_entry(tmp_path / name)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["kept"]
    assert (tmp_path / "kept" / "file").read_text() == "x"


def test_clear_outbox_keeps_the_directory(data_dir: Path, tmp_path: Path) -> None:
    """The outbox is emptied, not removed, as the sandbox mounts it; it's made if missing."""
    clear_outbox(data_dir)
    outbox = outbox_dir(data_dir)
    inode = outbox.stat().st_ino
    (outbox / "file").write_text("x")
    (outbox / "dir").mkdir()
    (outbox / "link").symlink_to(data_dir / UPLOADS_DIR)
    clear_outbox(data_dir)
    assert list(outbox.iterdir()) == []
    assert outbox.stat().st_ino == inode
    assert (data_dir / UPLOADS_DIR).is_dir()


def test_open_job_file_refuses_a_symlink(job_dir: Path) -> None:
    """A job's file is opened refusing a symlink, as defense in depth."""
    with open(open_job_file(job_dir / "ontology.ttl"), "rb") as file:
        assert file.read() == b"secret"
    (job_dir / "link.ttl").symlink_to(job_dir / "ontology.ttl")
    with pytest.raises(OSError) as raised:
        open_job_file(job_dir / "link.ttl")
    assert raised.value.errno == errno.ELOOP

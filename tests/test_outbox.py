"""Tests for the tools' outbox (`browl.outbox`, P-64): the move into the job's directory, its checks and the cleanup."""

import errno
import logging
import os
from pathlib import Path

import pytest

import browl.outbox
from browl.jobtypes import StageError
from browl.outbox import OUTBOX_DIR, UPLOADS_DIR, clear_outbox, move_output, outbox_dir, outbox_path, remove_entry

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the modes tested")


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
    # Refused in the outbox, before it's moved: a directory, say, never reaches the job's directory.
    assert partial.exists(follow_symlinks=False) == (kind != "missing")


@pytest.mark.parametrize(
    ("case", "reason"),
    [("no job directory", "No such file or directory"), ("directory in the way", "Is a directory")],
)
def test_move_output_names_a_failed_move(data_dir: Path, case: str, reason: str) -> None:
    """A move that fails fails the stage, naming the output and saying why."""
    job = data_dir / UPLOADS_DIR / "1"
    partial = outbox_path(data_dir, job / "reasoned.ttl")
    partial.write_text("x")
    if case == "directory in the way":
        (job / "reasoned.ttl").mkdir(parents=True)
    with pytest.raises(StageError, match=f"^reasoned.ttl couldn't be moved into the job's directory: {reason}$"):
        move_output(partial, job / "reasoned.ttl")


@pytest.mark.parametrize("removal_fails", [False, True])
def test_move_output_checks_after_the_move(
    data_dir: Path, job_dir: Path, monkeypatch: pytest.MonkeyPatch, removal_fails: bool
) -> None:
    """The output is checked again once moved: a symlink swapped in as it's moved fails, and is removed.

    The stage's error is raised even if the removal fails.
    """
    target = job_dir / "reasoned.ttl"
    partial = outbox_path(data_dir, target)
    partial.write_text("x")
    rename = Path.rename

    def swapping_rename(self: Path, destination: Path) -> Path:
        moved = rename(self, destination)
        destination.unlink()
        destination.symlink_to(job_dir / "ontology.ttl")
        return moved

    monkeypatch.setattr(Path, "rename", swapping_rename)
    if removal_fails:

        def failing_remove(path: Path) -> None:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))

        monkeypatch.setattr(browl.outbox, "remove_entry", failing_remove)
    with pytest.raises(StageError, match=r"^reasoned\.ttl is a symlink, not a regular file$"):
        move_output(partial, target)
    assert target.is_symlink() == removal_fails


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


def plant(outbox: Path) -> list[Path]:
    """Plant, in `outbox`, directories whose modes stop their removal, as the sandbox could; return them, to restore."""
    (outbox / "read-only" / "inner").mkdir(parents=True)
    (outbox / "read-only" / "inner" / "file").write_text("x")
    (outbox / "read-only" / "file").write_text("x")
    (outbox / "unreadable" / "deeper").mkdir(parents=True)
    (outbox / "unreadable" / "deeper" / "file").write_text("x")
    (outbox / "file").write_text("x")
    modes = {
        outbox / "read-only" / "inner": 0o500,
        outbox / "read-only": 0o500,
        outbox / "unreadable" / "deeper": 0o000,
        outbox / "unreadable": 0o300,
        outbox: 0o500,
    }
    for path, mode in modes.items():
        path.chmod(mode)
    return list(modes)


def restore(paths: list[Path]) -> None:
    """Make the directories `plant` returned, if they're left, writable again, so pytest can remove them."""
    for path in reversed(paths):
        if path.exists():
            path.chmod(0o700)


@not_root
def test_clear_outbox_restores_modes(data_dir: Path) -> None:
    """Directories whose modes the sandbox set to stop their removal (`chmod 500`, `chmod 0`) are removed anyway.

    The sandbox runs as the app's user, so the app, owning them, restores their modes.
    """
    outbox = outbox_dir(data_dir)
    outbox.mkdir(parents=True)
    planted = plant(outbox)
    try:
        clear_outbox(data_dir)
        assert list(outbox.iterdir()) == []
    finally:
        restore(planted)


@not_root
def test_remove_entry_restores_modes(data_dir: Path, job_dir: Path) -> None:
    """A directory in a job's directory, as a volume from before P-64 can hold, is removed despite its modes."""
    planted = plant(job_dir / "planted")
    try:
        remove_entry(job_dir / "planted")
        assert sorted(path.name for path in job_dir.iterdir()) == ["ontology.ttl"]
    finally:
        restore(planted)


@not_root
def test_clear_outbox_logs_a_failure(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure to clear the outbox that persists is logged, naming it, not raised."""
    outbox = outbox_dir(data_dir)
    outbox.mkdir(parents=True)
    planted = plant(outbox)
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: None)  # as if the modes couldn't be restored
    monkeypatch.setattr(browl.outbox, "_chmod_directory", lambda directory, name: None)
    try:
        with caplog.at_level(logging.WARNING, logger="browl.outbox"):
            clear_outbox(data_dir)
    finally:
        monkeypatch.undo()
        restore(planted)
    assert [record.getMessage().split(":")[0] for record in caplog.records] == [
        f"The outbox, {outbox}, couldn't be cleared"
    ]

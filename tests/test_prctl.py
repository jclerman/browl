"""Tests for `browl.prctl`: what the web process and its render workers ask of Linux's kernel (DESIGN.md §2.1)."""

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

import browl.prctl
from browl.prctl import PR_SET_DUMPABLE, PR_SET_PDEATHSIG, die_with_parent, forbid_inspection, prctl

ROOT = Path(__file__).parent.parent


class FakeLibc:
    """A C library whose `prctl` records its calls and returns `result`."""

    def __init__(self, result: int = 0) -> None:
        """Return `result` from every call."""
        self.calls: list[tuple[int, int]] = []
        self.result = result

    def prctl(self, option: int, value: object, *rest: int) -> int:
        """Record the option and its value."""
        self.calls.append((option, getattr(value, "value", value)))  # type: ignore[arg-type]
        return self.result


@pytest.fixture
def libc(monkeypatch: pytest.MonkeyPatch) -> FakeLibc:
    """Make `browl.prctl` think it's on Linux, with a fake C library."""
    fake = FakeLibc()
    monkeypatch.setattr(browl.prctl.sys, "platform", "linux")
    monkeypatch.setattr(browl.prctl.ctypes, "CDLL", lambda *args, **kwargs: fake)
    return fake


def test_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that on another system, such as macOS, nothing is called."""
    monkeypatch.setattr(browl.prctl.sys, "platform", "darwin")
    monkeypatch.setattr(browl.prctl.ctypes, "CDLL", None)
    assert not prctl(PR_SET_DUMPABLE, 0)
    forbid_inspection()
    die_with_parent(os.getppid() + 1)  # doesn't exit


def test_calls(libc: FakeLibc, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the calls on Linux, and that a worker whose parent has already ended exits."""
    forbid_inspection()
    die_with_parent(os.getppid())
    assert libc.calls == [(PR_SET_DUMPABLE, 0), (PR_SET_PDEATHSIG, 9)]

    def exit_(status: int) -> None:
        raise SystemExit(status)

    monkeypatch.setattr(browl.prctl.os, "_exit", exit_)
    with pytest.raises(SystemExit):
        die_with_parent(os.getppid() + 1)


def test_fails(libc: FakeLibc, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a failed call raises `OSError`, with its errno."""
    libc.result = -1
    monkeypatch.setattr(browl.prctl.ctypes, "get_errno", lambda: errno.EINVAL)
    with pytest.raises(OSError, match="Invalid argument"):
        prctl(PR_SET_DUMPABLE, 0)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl(2) is Linux's")
def test_undumpable_on_linux() -> None:
    """Check, in a fresh interpreter, that the web process's call makes it undumpable (`PR_GET_DUMPABLE`, 3)."""
    probe = (
        "import ctypes; from browl.prctl import forbid_inspection; forbid_inspection(); "
        "print(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))"
    )
    output = subprocess.run([sys.executable, "-c", probe], check=True, capture_output=True, text=True, cwd=ROOT)
    assert output.stdout.strip() == "0"

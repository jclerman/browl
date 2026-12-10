"""Linux's `prctl(2)`, for what the web process and its render workers ask of the kernel (DESIGN.md §2.1).

On other systems, such as macOS in development, each function does nothing.
"""

import ctypes
import os
import signal
import sys

PR_SET_PDEATHSIG = 1
"""The signal the kernel sends a process when the thread that started it ends."""

PR_SET_DUMPABLE = 4
"""Whether a process is dumpable: if not, another process of its user can't read its memory or `/proc/<pid>/environ`,
nor trace it, and it leaves no core dump."""


def prctl(option: int, value: int) -> bool:
    """Call `prctl(2)` with an option and its value, on Linux; return whether it was called.

    Raises:
        OSError: The call failed.
    """
    if not sys.platform.startswith("linux"):
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(option, ctypes.c_ulong(value), 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))
    return True


def forbid_inspection() -> None:
    """Make this process undumpable (`PR_SET_DUMPABLE`), so its render workers, of the same user, can't read it.

    Its environment holds the OIDC client's secret, and its memory the session key; a process exec'd from it, such as a
    worker, is dumpable again.
    """
    prctl(PR_SET_DUMPABLE, 0)


def die_with_parent(parent: int) -> None:
    """Have the kernel kill this process when the thread that started it ends (`PR_SET_PDEATHSIG`).

    So a worker stuck in Java doesn't outlive a web process that was killed. If the parent, `parent` (its process ID,
    read at start), has ended already, exit now.
    """
    if prctl(PR_SET_PDEATHSIG, signal.SIGKILL) and os.getppid() != parent:
        os._exit(1)

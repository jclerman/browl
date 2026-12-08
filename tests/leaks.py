"""A pytest plugin that makes sure a SQLite connection a test leaves open fails the run (#200).

`pyproject.toml`'s filters turn the warning for an unclosed connection into an error, but Python only gives it when
the connection is garbage-collected, which may not happen until pytest finishes, too late to fail an xdist worker's
run.
"""

import gc
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True, scope="session")
def collect_garbage_at_end() -> Iterator[None]:
    """Collect garbage after each worker's last test, so a connection still unreported fails its teardown."""
    yield
    gc.collect()

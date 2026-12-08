"""Tests for the check that fails a run when a test leaves a SQLite connection open (#200)."""

import json
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FILTERS = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["filterwarnings"]

pytestmark = pytest.mark.skipif(sys.version_info < (3, 13), reason="Python warns of unclosed connections from 3.13")


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """Return a `pytester` whose runs use the project's warning filters and `tests.leaks`."""
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pytester.makepyprojecttoml(
        "[tool.pytest]\n"
        'addopts = ["-p", "no:sugar", "-p", "no:cacheprovider", "-p", "tests.leaks"]\n'
        f"filterwarnings = {json.dumps(FILTERS)}\n"
    )
    return pytester


@pytest.mark.parametrize("workers", ["0", "2"])
def test_leak_fails(inner: pytest.Pytester, workers: str) -> None:
    """Check that a connection left open fails the run, in one process and under xdist."""
    inner.makepyfile(
        "import sqlite3\n"
        "\n"
        "def test_leaks():\n"
        "    with sqlite3.connect(':memory:') as connection:\n"  # commits, but doesn't close
        "        connection.execute('SELECT 1')\n"
    )
    result = inner.runpytest_subprocess("-n", workers, timeout=60)
    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["*unclosed database*"])


def test_closed_passes(inner: pytest.Pytester) -> None:
    """Check that a closed connection passes, so `test_leak_fails` fails only for the leak."""
    inner.makepyfile(
        "import sqlite3\n"
        "from contextlib import closing\n"
        "\n"
        "def test_closes():\n"
        "    with closing(sqlite3.connect(':memory:')) as connection:\n"
        "        connection.execute('SELECT 1')\n"
    )
    inner.runpytest_subprocess("-n", "2", timeout=60).assert_outcomes(passed=1)

"""Tests for helpers in `tests/helpers.py`."""

import itertools

import httpx2
import pytest

from browl.loading import dataset_name
from tests import helpers
from tests.helpers import fresh_generation, new_dataset, new_test_dataset, serial

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("worker", "workers", "expected"),
    [(None, None, [0, 1, 2]), ("gw0", "3", [0, 3, 6]), ("gw2", "3", [2, 5, 8])],
    ids=["no-xdist", "gw0-of-3", "gw2-of-3"],
)
def test_serial(monkeypatch: pytest.MonkeyPatch, worker: str | None, workers: str | None, expected: list[int]) -> None:
    """Check that each xdist worker counts in its own residue class, so no two workers' numbers meet (#205)."""
    for name, value in (("PYTEST_XDIST_WORKER", worker), ("PYTEST_XDIST_WORKER_COUNT", workers)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(helpers, "_serials", itertools.count())
    assert [serial() for _ in expected] == expected


def test_fresh_generation() -> None:
    """Check that each generation is new, and clear of the app's own."""
    generations = [fresh_generation() for _ in range(3)]
    assert len(set(generations)) == 3
    assert min(generations) >= 900_000


async def test_new_dataset_skips_a_live_name(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a generation whose dataset is still live, as a crashed run's, is skipped for the next, on 409."""
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        taken = await new_dataset(http)
        free = fresh_generation()
        try:
            monkeypatch.setattr(helpers, "fresh_generation", iter([taken, free]).__next__)
            assert await new_dataset(http) == free
            assert (await http.get(f"/$/datasets/{dataset_name(free)}")).is_success
        finally:
            for generation in (taken, free):
                await http.delete(f"/$/datasets/{dataset_name(generation)}")


async def test_new_dataset_gives_up(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that after its tries all meet live datasets, it fails instead of trying forever."""
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        taken = await new_dataset(http)
        try:
            monkeypatch.setattr(helpers, "fresh_generation", iter([taken, taken]).__next__)
            with pytest.raises(AssertionError, match="no free test generation in 2 tries"):
                await new_dataset(http, tries=2)
        finally:
            await http.delete(f"/$/datasets/{dataset_name(taken)}")


def test_new_test_dataset_skips_a_live_name(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a test dataset's name that's still live, as a crashed run's, is skipped for the next, on 409."""
    with httpx2.Client(base_url=fuseki_url, timeout=60) as client:
        taken = new_test_dataset(client)
        number = int(taken.removeprefix("test-"))
        free = serial()
        try:
            monkeypatch.setattr(helpers, "serial", iter([number, free]).__next__)
            assert new_test_dataset(client) == f"test-{free}"
            assert client.get(f"/$/datasets/test-{free}").is_success
        finally:
            for name in (taken, f"test-{free}"):
                client.delete(f"/$/datasets/{name}")


def test_new_test_dataset_gives_up(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that after its tries all meet live datasets, it fails instead of trying forever."""
    with httpx2.Client(base_url=fuseki_url, timeout=60) as client:
        taken = new_test_dataset(client)
        number = int(taken.removeprefix("test-"))
        try:
            monkeypatch.setattr(helpers, "serial", iter([number, number]).__next__)
            with pytest.raises(AssertionError, match="no free test dataset name in 2 tries"):
                new_test_dataset(client, tries=2)
        finally:
            client.delete(f"/$/datasets/{taken}")

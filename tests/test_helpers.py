"""Tests for helpers in `tests/helpers.py`."""

import uuid

import httpx2
import pytest

from browl.loading import dataset_name
from tests.helpers import new_dataset

pytestmark = pytest.mark.anyio


def uuids(*generations: int) -> list[uuid.UUID]:
    """Return UUIDs that `new_dataset` turns into these generations (900,000 to 999,999)."""
    return [uuid.UUID(int=generation - 900_000) for generation in generations]


async def test_new_dataset_skips_a_live_name(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a random generation whose dataset is still live is skipped for another, on Fuseki's 409 (#201)."""
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        taken = await new_dataset(http)
        free = 900_000 + (taken - 900_000 + 1) % 100_000
        try:
            monkeypatch.setattr(uuid, "uuid4", iter(uuids(taken, free)).__next__)
            assert await new_dataset(http) == free
            assert (await http.get(f"/$/datasets/{dataset_name(free)}")).is_success
        finally:
            for generation in (taken, free):
                await http.delete(f"/$/datasets/{dataset_name(generation)}")


async def test_new_dataset_gives_up(fuseki_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that after its tries all draw live names, it fails instead of trying forever."""
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        taken = await new_dataset(http)
        try:
            monkeypatch.setattr(uuid, "uuid4", iter(uuids(taken, taken)).__next__)
            with pytest.raises(AssertionError, match="no free test generation in 2 tries"):
                await new_dataset(http, tries=2)
        finally:
            await http.delete(f"/$/datasets/{dataset_name(taken)}")

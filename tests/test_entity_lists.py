"""Tests for reading pages of the entity lists (P-60): `browl.entity_lists.read_list_page`."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from browl.derived import SCHEMA
from browl.entity_lists import EntityList, read_list_page
from browl.pager import page_count
from browl.precache.lists import fill_lists

KINDS = ("class", "named_individual")
"""The types of each entity but the first, which is only a class."""


@pytest.mark.parametrize("text", [None, "name"])
@pytest.mark.parametrize("total", range(1, 8))
def test_pages_from_either_end(tmp_path: Path, total: int, text: str | None) -> None:
    """Check that each page, of any size, is the list's next items, and is read from the list's nearer end."""
    iris = [f"http://example.org/{n}" for n in range(total)]
    statements: list[str] = []
    with closing(sqlite3.connect(tmp_path / "derived.sqlite3")) as connection, connection:
        connection.executescript(SCHEMA)
        connection.executemany(
            "INSERT INTO entity (iri, type, path, display_name) VALUES (?, ?, '/', ?)",
            [(iri, type_, f"Name {n}") for n, iri in enumerate(iris) for type_ in KINDS[: n + 1]],
        )
        connection.execute("INSERT INTO member SELECT 0, id, id, NULL, 0 FROM entity WHERE type = 'named_individual'")
        fill_lists(connection)
        connection.commit()
        connection.set_trace_callback(statements.append)
        for size in range(1, total + 2):
            pages = page_count(total, size)
            for page in range(1, pages + 1):
                statements.clear()
                found = read_list_page(connection, EntityList(text=text), page, size, "_browl", "")
                start = (page - 1) * size
                assert ([entity.iri for entity in found.entities], found.total) == (iris[start : start + size], total)
                order = "ASC" if start <= len(iris[start + size :]) else "DESC"
                assert sum(f"ORDER BY rowid {order}" in statement for statement in statements) == 1, (page, size)

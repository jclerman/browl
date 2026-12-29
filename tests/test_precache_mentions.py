"""Tests for the mentions pre-caching hook (P-88): its trie, built in a process of its own, and the files between."""

import asyncio
import os
import re
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest

from browl import trie_builder
from browl.derived import derived_dir
from browl.enums import EntityType, MentionMatchedBy
from browl.jobtypes import StageError
from browl.loading import dataset_name
from browl.mentions import MentionIndex, find_mentions
from browl.precache import mentions as module
from browl.precache.core import Hook, PreCacheContext, hook
from browl.precache.mentions import mentions
from browl.precache.stage import HOOKS, pre_caching_stage
from browl.rdf import RDFS
from browl.settings import Settings
from browl.trie import TokenTrie
from tests.helpers import connect, derived_stage, fuseki, job, make_settings, new_dataset, until, wait_for

pytestmark = pytest.mark.anyio

EX = "http://example.org/"
LABEL = f"{RDFS}label"
FILLED = ("mention_trie", "mention_id", "mention_name")
VALUES = [
    (f"{EX}Heart", LABEL, "heart", "en"),
    (f"{EX}Lung", LABEL, "left lung", "en"),
    (f"{EX}Lung", LABEL, "Left Lung", None),
    (f"{EX}Lotus", LABEL, "\u0915\u092e\u0932 \u2028 \r\n x", "hi"),
    (f"{EX}Bold", LABEL, "\U0001d400\U0001d401 gene", None),
]


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    """Return the test settings, with `DATA_DIR` an empty directory."""
    return make_settings()


def rows(settings: Settings, generation: int, hooks: Iterable[Hook], table: str) -> list[tuple[object, ...]]:
    """Return a table's rows in a generation's derived database, built with these hooks."""
    with closing(connect(settings, generation, tuple(hooks))) as connection:
        return connection.execute(f"SELECT * FROM {table}").fetchall()


@pytest.fixture
async def before(settings: Settings) -> Hook:
    """Return a hook that fills the tables the mentions hook reads, as generation 1 has them.

    That generation's own tables of mentions are filled in this process (`fill_mentions`, by `derived_stage`).
    """
    entities = [(iri, EntityType.CLASS) for iri in dict.fromkeys(iri for iri, *_ in VALUES)]
    await derived_stage(entities, annotation_values=VALUES, curies=True)(job(settings, 1))
    tables = {table: rows(settings, 1, HOOKS, table) for table in ("entity", "annotation_value", "search_property")}

    @hook()
    async def copied(context: PreCacheContext) -> None:
        for table, found in tables.items():
            await context.db.insert(f"INSERT INTO {table} VALUES ({', '.join('?' * len(found[0]))})", found)

    return copied


async def run(settings: Settings, before: Hook) -> None:
    """Build generation 2 with the real hook, through the stage."""
    async with fuseki() as http:
        await pre_caching_stage(job(settings, 2), http, hooks=[before, mentions])


def files(settings: Settings) -> list[str]:
    """Return the names of the files in the derived databases' directory."""
    return sorted(path.name for path in derived_dir(settings.data_dir).iterdir())


@pytest.fixture
def stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Path]:
    """Return a function that has a shell script run in place of the trie builder, returning where it writes its pid.

    The script starts by writing part of a trie.
    """

    def replace(script: str) -> Path:
        pid, program = tmp_path / "pid", tmp_path / "python"
        program.write_text(f'#!/bin/sh\nprintf part > "$4"\necho $$ > {pid}.tmp\nmv {pid}.tmp {pid}\n{script}\n')
        program.chmod(0o755)
        monkeypatch.setattr(module, "sys", SimpleNamespace(executable=str(program)))
        return pid

    return replace


async def test_same_as_in_process(settings: Settings, before: Hook) -> None:
    """Check that the hook, whose trie another process builds, fills the tables as `fill_mentions` does, and tidies."""
    await run(settings, before)
    for table in FILLED:
        found = rows(settings, 2, [before, mentions], table)
        assert found and found == rows(settings, 1, HOOKS, table)
    assert files(settings) == ["1.sqlite3", "2.sqlite3"]


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ("echo oops; exit 3", r"^building the trie of names and IDs failed \(exit status 3\):\noops$"),
        ("kill -9 $$", "^memory limit: building the trie of names and IDs most likely ran out of memory: "),
        ("echo MemoryError; exit 1", "^memory limit: building the trie of names and IDs most likely ran out of memory"),
        ("exec sleep 600", r"^time limit: building the trie of names and IDs took longer than 0\.5 s$"),
    ],
    ids=["fails", "killed", "out of memory", "times out"],
)
async def test_builder_fails(
    settings: Settings,
    before: Hook,
    stub: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    reason: str,
) -> None:
    """Check that the load fails with the reason the builder did, and no file is left."""
    if "sleep" in script:
        monkeypatch.setattr(module, "TRIE_TIMEOUT_S", 0.5)
    stub(script)
    with pytest.raises(StageError, match=reason):
        await run(settings, before)
    assert files(settings) == ["1.sqlite3"]


async def test_builder_cancelled(settings: Settings, before: Hook, stub: Callable[[str], Path]) -> None:
    """Check that a cancel stops the builder, then deletes the files."""
    pid = stub("exec sleep 600")
    task = asyncio.create_task(run(settings, before))
    process = await wait_for(pid, task)
    assert {"2.sqlite3.mention-keys.tmp", "2.sqlite3.mention-trie.tmp"} < set(files(settings))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(process, 0)
    assert files(settings) == ["1.sqlite3"]


async def test_cancelled_writing_keys(settings: Settings, before: Hook, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a cancel while the database's thread writes the keys leaves no file, though the thread goes on."""
    written, release = threading.Event(), threading.Event()
    write = trie_builder.write_keys

    def held(keys: Iterable[str], path: Path) -> None:
        write(keys, path)
        written.set()
        release.wait(10)

    monkeypatch.setattr(trie_builder, "write_keys", held)
    task = asyncio.create_task(run(settings, before))
    await until(written.is_set, "the keys to be written")
    assert "2.sqlite3.mention-keys.tmp" in files(settings)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert files(settings) == ["1.sqlite3"]


async def test_key_budget(settings: Settings, before: Hook, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that keys that cost more than the budget, by their bytes and number, fail the load before being written."""
    keys: list[str] = []
    write = trie_builder.write_keys

    def recorded(found: Iterable[str], path: Path) -> None:
        keys.extend(found)
        write(keys, path)

    monkeypatch.setattr(trie_builder, "write_keys", recorded)
    await run(settings, before)
    count, size = len(keys), sum(len(key.encode()) for key in keys)
    assert size > sum(map(len, keys))  # so bytes are counted, not characters
    total = size + module.KEY_OVERHEAD_BYTES * count
    monkeypatch.setattr(module, "KEY_BUDGET_BYTES", total)
    keys.clear()
    await run(settings, before)
    monkeypatch.setattr(module, "KEY_BUDGET_BYTES", total - 1)
    keys.clear()
    reason = rf": {count}, of {size:,} bytes in all, cost {total:,} bytes, .* over the limit of {total - 1:,}$"
    with pytest.raises(StageError, match=reason):
        await run(settings, before)
    assert keys == []
    assert files(settings) == ["1.sqlite3", "2.sqlite3"]  # the last build's


async def test_builder_reports_error(tmp_path: Path) -> None:
    """Check that the real builder's error is in the reason."""
    keys = tmp_path / "keys"
    keys.write_bytes(b"\xff \n")
    with pytest.raises(StageError, match=re.compile(r"failed \(exit status 1\):.*UnicodeDecodeError", re.DOTALL)):
        await module.build_trie(keys, tmp_path / "trie")


def test_keys_file(tmp_path: Path) -> None:
    """Check that keys come back from their file as they were, whatever they contain, and what can't is refused."""
    path = tmp_path / "keys"
    keys = [TokenTrie.key([token, "x"]) for token in ("a", "\r", "\x0b\x0c\x1c\x85\u2028\u2029", "\0", "\U0001d400é")]
    trie_builder.write_keys([*keys, "", keys[0]], path)
    assert list(trie_builder.read_keys(path)) == [*keys, "", keys[0]]
    for bad in ("a\nb ", "\ud800 "):
        with pytest.raises(ValueError):
            trie_builder.write_keys([bad], path)


# All the hooks, on a real Fuseki.

CODE = f"{EX}code"
TURTLE = f"""
<{EX}Heart> a <http://www.w3.org/2002/07/owl#Class> ; <{LABEL}> "heart"@en ; <{CODE}> "RID7" .
<http://purl.obolibrary.org/obo/HP_0001250> a <http://www.w3.org/2002/07/owl#Class> ; <{LABEL}> "Seizure" .
<{CODE}> a <http://www.w3.org/2002/07/owl#AnnotationProperty> .
"""


@pytest.fixture
async def loaded(fuseki_url: str) -> AsyncIterator[tuple[httpx2.AsyncClient, int]]:
    """Yield a client for the tests' Fuseki, and a generation whose dataset holds `TURTLE`."""
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        generation = await new_dataset(http)
        name = dataset_name(generation)
        try:
            headers = {"Content-Type": "text/turtle"}
            (await http.post(f"/{name}/data", content=TURTLE.encode(), headers=headers)).raise_for_status()
            yield http, generation
        finally:
            await http.delete(f"/$/datasets/{name}")


async def test_all_hooks_on_real_fuseki(data_dir: Path, loaded: tuple[httpx2.AsyncClient, int]) -> None:
    """Check that the hooks the app runs, in their order, find a name, a CURIE, an ID property's value and an IRI's ID.

    Each needs a table, or a column, that an earlier hook fills, and `RID7` the `ID_PROPERTIES` setting.
    """
    http, generation = loaded
    settings = make_settings({"ID_PROPERTIES": [CODE]})
    context = job(settings, generation)
    context.prefixes = {"ex": EX}
    await pre_caching_stage(context, http)
    text = "heart, ex:Heart, RID7, HP:0001250"

    def found(connection: sqlite3.Connection) -> list[tuple[str, MentionMatchedBy, list[str]]]:
        mentions = find_mentions(connection, text, MentionIndex.read(connection, settings))
        return [(text[m.start : m.end], m.by, [entity.iri for entity in m.entities]) for m in mentions]

    with closing(connect(settings, generation)) as connection:
        assert found(connection) == [
            ("heart", MentionMatchedBy.NAME, [f"{EX}Heart"]),
            ("ex:Heart", MentionMatchedBy.CURIE, [f"{EX}Heart"]),
            ("RID7", MentionMatchedBy.ID, [f"{EX}Heart"]),
            ("HP:0001250", MentionMatchedBy.ID, ["http://purl.obolibrary.org/obo/HP_0001250"]),
        ]

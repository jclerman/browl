"""Tests for the load job: its persistent state, schema migrations, and the runner."""

import asyncio
import errno
import itertools
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from pydantic import ValidationError

import browl.jobs
from browl.accounts import AccountStore
from browl.api_tokens import TokenStore
from browl.enums import Cancellable, JobStage, Reasoner, SiteState, TokenType
from browl.job_view import job_elapsed
from browl.jobs import (
    AN_ADMIN,
    CANCELLED,
    CANCELLED_BY,
    INTERRUPTED_BY_RESTART,
    INTERRUPTED_BY_SHUTDOWN,
    JOB_LOCK,
    REBUILD_INTERRUPTED_BY_RESTART,
    REBUILDING,
    STATE_DB,
    STOPPED_UNRECORDED,
    JobCancelledError,
    JobContext,
    JobLock,
    JobRunner,
    JobRunningError,
    JobState,
    JobStore,
    NotCancelledError,
    ServedLoad,
    StageFunction,
    time_limit,
)
from browl.jobtypes import ImportResult, StageError, UnregisteredTags
from browl.progress_text import format_duration
from tests import stress
from tests.helpers import WAIT_S, endless, make_settings, served_load, state_at_version, until, with_served

pytestmark = pytest.mark.anyio

STARTED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

NOT_YET_S = stress.scaled(0.1)
"""How long a held write waits for another that mustn't overtake it."""


async def open_runner(data_dir: Path, stages: Mapping[JobStage, StageFunction] | None = None) -> JobRunner:
    """Open a runner on the database in `data_dir`, the `DATA_DIR` that `make_settings` reads, with these functions."""
    return await JobRunner.open(make_settings(), stages)


async def run_job(runner: JobRunner) -> JobState:
    """Start a job, wait for it to finish, and return the runner's state."""
    await runner.start()
    await runner.wait()
    return runner.state


def schema_version(path: Path) -> int:
    """Return the schema version of the database at `path`."""
    with closing(sqlite3.connect(path)) as connection:
        version: int = connection.execute("PRAGMA user_version").fetchone()[0]
        return version


def test_store_migrates_new_database(data_dir: Path) -> None:
    """Check that a new database is created at the latest schema version, with no job."""
    store = JobStore(data_dir / "sub" / STATE_DB)
    assert schema_version(store.path) == len(browl.jobs.MIGRATIONS) == 16
    assert store.read() == JobState()


def test_store_migrates_forward(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that reopening a database runs only the migrations past its version, keeping its data."""
    path = data_dir / STATE_DB
    state = JobState(generation=1, stage=JobStage.READY, started_at=STARTED).ready(STARTED)
    JobStore(path).write(state)
    monkeypatch.setattr(browl.jobs, "MIGRATIONS", [*browl.jobs.MIGRATIONS, "CREATE TABLE later (x TEXT);"])
    store = JobStore(path)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)
    assert store.read() == state
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute("SELECT count(*) FROM later").fetchone() == (0,)


def test_store_rolls_back_failed_migration(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a failing migration leaves the database at its previous version, with none of its changes."""
    path = data_dir / STATE_DB
    JobStore(path)
    bad = "CREATE TABLE later (x TEXT); INSERT INTO missing VALUES (1);"
    monkeypatch.setattr(browl.jobs, "MIGRATIONS", [*browl.jobs.MIGRATIONS, bad])
    with pytest.raises(sqlite3.OperationalError, match="missing"):
        JobStore(path)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS) - 1
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'later'").fetchone() is None


def test_store_refuses_newer_schema(data_dir: Path) -> None:
    """Check that a database from a newer browl is refused, not used."""
    path = data_dir / STATE_DB
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError, match="schema version 99"):
        JobStore(path)


def test_store_refuses_state_without_job(data_dir: Path) -> None:
    """Check that the empty state can't be stored."""
    with pytest.raises(ValueError, match="generation"):
        JobStore(data_dir / STATE_DB).write(JobState())


@pytest.mark.parametrize(
    ("state", "site"),
    [
        (JobState(), SiteState.NOT_AVAILABLE),
        (JobState(generation=1, stage=JobStage.LOADING, started_at=STARTED), SiteState.LOADING),
        (JobState(generation=2, stage=JobStage.IMPORTS, started_at=STARTED, served=served_load()), SiteState.AVAILABLE),
        (
            JobState(generation=1, stage=JobStage.PRE_CACHING, started_at=STARTED, served=served_load(usable=False)),
            SiteState.LOADING,
        ),
        (JobState(generation=1, stage=JobStage.READY, started_at=STARTED).ready(STARTED), SiteState.AVAILABLE),
        (
            JobState(
                generation=2,
                stage=JobStage.LOADING,
                started_at=STARTED,
                finished_at=STARTED,
                failed_stage=JobStage.LOADING,
                reason="boom",
                served=served_load(),
            ),
            SiteState.AVAILABLE,
        ),
        (JobState(1, JobStage.LOADING, STARTED, STARTED, JobStage.LOADING, "boom"), SiteState.NOT_AVAILABLE),
        (
            JobState(2, JobStage.LOADING, STARTED, STARTED, JobStage.LOADING, "x", served=served_load(usable=False)),
            SiteState.NOT_AVAILABLE,
        ),
    ],
    ids=["never-loaded", "first-load", "reload", "rebuild", "ready", "failed", "first-failed", "failed-unusable"],
)
def test_site(state: JobState, site: SiteState) -> None:
    """Check what the site serves in each job state: a usable served load whenever there is one."""
    assert state.site == site


async def test_runs_stages_in_order(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a job records each stage before running its function, in order, and ends ready."""
    times = (STARTED + timedelta(seconds=n) for n in itertools.count())
    monkeypatch.setattr(browl.jobs, "_now", lambda: next(times))
    seen: list[tuple[JobStage, JobStage | None, int]] = []
    runner: JobRunner

    def stage(name: JobStage) -> StageFunction:
        async def run(context: JobContext) -> None:
            seen.append((name, runner.state.stage, context.generation))

        return run

    runner = await open_runner(
        data_dir, {JobStage.IMPORTS: stage(JobStage.IMPORTS), JobStage.LOADING: stage(JobStage.LOADING)}
    )
    runner.register(JobStage.PRE_CACHING, stage(JobStage.PRE_CACHING))
    state = await run_job(runner)
    assert seen == [
        (JobStage.IMPORTS, JobStage.IMPORTS, 1),
        (JobStage.LOADING, JobStage.LOADING, 1),
        (JobStage.PRE_CACHING, JobStage.PRE_CACHING, 1),
    ]
    assert state.stage == JobStage.READY
    assert state.ready_generation == state.generation == 1
    assert state.failed_stage is None
    # Each stage's start and the job's end take a time: each stage took 1 s.
    assert (state.started_at, state.finished_at) == (STARTED, STARTED + timedelta(seconds=5))
    assert state.stage_started_at == state.finished_at
    assert state.stage_seconds == dict.fromkeys(list(JobStage)[:-1], 1.0)
    assert JobStore(data_dir / STATE_DB).read().stage_seconds == state.stage_seconds
    assert state.site == SiteState.AVAILABLE
    assert (await run_job(runner)).ready_generation == 2


async def test_state_persists(data_dir: Path) -> None:
    """Check that a reopened runner reads the state the previous one stored."""
    state = await run_job(await open_runner(data_dir))
    assert (await open_runner(data_dir)).state == state


async def test_refuses_second_job(data_dir: Path) -> None:
    """Check that a job can't start while one runs, and can once it has finished."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(context: JobContext) -> None:
        entered.set()
        await release.wait()

    runner = await open_runner(data_dir, {JobStage.REASONING: blocked})
    await runner.start()
    async with asyncio.timeout(5):
        await entered.wait()
    assert (runner.state.stage, runner.state.site) == (JobStage.REASONING, SiteState.LOADING)
    with pytest.raises(JobRunningError, match="running"):
        await runner.start()
    with pytest.raises(JobRunningError):
        async with runner.upload():
            pass
    release.set()
    await runner.wait()
    assert runner.state.generation == 1
    assert (await run_job(runner)).generation == 2


async def test_refuses_second_job_while_starting(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a job can't start while another is still recording its start."""
    runner = await open_runner(data_dir)
    entered, release = threading.Event(), threading.Event()
    claim = runner._store.claim

    def blocked(*args: Any) -> JobState:
        entered.set()
        release.wait(timeout=5)
        return claim(*args)

    monkeypatch.setattr(runner._store, "claim", blocked)
    first = asyncio.create_task(runner.start())
    assert await asyncio.to_thread(entered.wait, 5)
    with pytest.raises(JobRunningError):
        await runner.start()
    release.set()
    assert (await first).generation == 1
    await runner.wait()
    assert runner.state.site == SiteState.AVAILABLE


async def test_start_not_stored(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a job whose start can't be stored doesn't start, and frees the runner."""
    runner = await open_runner(data_dir)
    write = JobStore._write

    def broken(connection: sqlite3.Connection, state: JobState) -> None:
        write(connection, state)  # rolled back
        monkeypatch.setattr(JobStore, "_write", staticmethod(write))
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(JobStore, "_write", staticmethod(broken))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        await runner.start()
    assert runner.state == JobState() == JobStore(data_dir / STATE_DB).read()
    assert (await run_job(runner)).site == SiteState.AVAILABLE


async def test_upload_stage(data_dir: Path) -> None:
    """Check that the upload block runs in the uploading stage, and the other stages only after it."""
    runner = await open_runner(data_dir)
    async with runner.upload() as context:
        assert context.generation == 1
        assert runner.state.stage == JobStage.UPLOADING
        assert runner.state.site == SiteState.LOADING
    await runner.wait()
    assert runner.state.stage == JobStage.READY


async def test_reasoner_choice(data_dir: Path) -> None:
    """Check that a job's reasoner reaches its stage functions and its stored state, and the next job's replaces it."""
    seen: list[Reasoner] = []

    async def reasoning(context: JobContext) -> None:
        seen.append(context.reasoner)

    runner = await open_runner(data_dir, {JobStage.REASONING: reasoning})
    assert runner.state.reasoner == Reasoner.NONE
    async with runner.upload(Reasoner.HERMIT) as context:
        assert context.reasoner == runner.state.reasoner == Reasoner.HERMIT
        assert JobStore(data_dir / STATE_DB).read().reasoner == Reasoner.HERMIT
    await runner.wait()
    assert seen == [Reasoner.HERMIT]
    assert (await open_runner(data_dir)).state.reasoner == Reasoner.HERMIT
    await runner.start(Reasoner.ELK)
    await runner.wait()
    assert seen == [Reasoner.HERMIT, Reasoner.ELK]
    assert runner.state.reasoner == Reasoner.ELK


def test_store_migrates_version_1(data_dir: Path) -> None:
    """Check that a version 1 database migrates, its job read as having no reasoner and no upload recorded."""
    path = state_at_version(
        data_dir,
        1,
        "INSERT INTO job VALUES (1, 4, 'ready', '2026-01-02T03:04:05+00:00', '2026-01-02T03:04:06+00:00',"
        " NULL, NULL, 4);",
    )
    state = JobStore(path).read()
    assert (state.generation, state.reasoner) == (4, Reasoner.NONE)
    assert (state.upload_name, state.upload_syntax, state.upload_bytes) == (None, None, None)
    assert (state.imports, state.triples) == ((), None)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)


def test_store_migrates_version_2(data_dir: Path) -> None:
    """Check that a version 2 database migrates, its job keeping its upload and read as having no imports or count."""
    path = state_at_version(
        data_dir,
        2,
        "INSERT INTO job VALUES (1, 4, 'ready', '2026-01-02T03:04:05+00:00', '2026-01-02T03:04:06+00:00',"
        " NULL, NULL, 4, 'elk', 'o.ttl', 'Turtle', 123);",
    )
    state = JobStore(path).read()
    assert (state.generation, state.reasoner) == (4, Reasoner.ELK)
    assert (state.upload_name, state.upload_syntax, state.upload_bytes) == ("o.ttl", "Turtle", 123)
    assert (state.imports, state.triples) == ((), None)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)


def test_store_migrates_version_3(data_dir: Path) -> None:
    """Check that a version 3 database migrates, its job keeping its imports and count, with no prefixes."""
    imports = '[{"iri": "http://a/", "imported_by": null, "reason": null, "triples": 3}]'
    path = state_at_version(
        data_dir,
        3,
        "INSERT INTO job VALUES (1, 4, 'ready', '2026-01-02T03:04:05+00:00', '2026-01-02T03:04:06+00:00',"
        f" NULL, NULL, 4, 'elk', 'o.ttl', 'Turtle', 123, '{imports}', 9);",
    )
    state = JobStore(path).read()
    assert (state.generation, state.reasoner, state.upload_name) == (4, Reasoner.ELK, "o.ttl")
    assert (state.imports, state.triples) == ((ImportResult("http://a/", triples=3),), 9)
    assert state.prefixes == {}
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)


def test_store_migrates_version_11(data_dir: Path) -> None:
    """Check that a version 11 database migrates, its job with no hashes, as recorded before them (P-61)."""
    path = state_at_version(
        data_dir,
        11,
        "INSERT INTO job (id, generation, stage, started_at, ready_generation)"
        " VALUES (1, 4, 'ready', '2026-01-02T03:04:05+00:00', 4);",
    )
    state = JobStore(path).read()
    assert (state.generation, state.sha256, state.single_gzip_member) == (4, {}, False)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)
    JobStore(path).write(replace(state, sha256={"ontology.ttl.gz": "0" * 64}, single_gzip_member=True))
    assert JobStore(path).read() == replace(state, sha256={"ontology.ttl.gz": "0" * 64}, single_gzip_member=True)


@pytest.mark.parametrize(
    ("generation", "stage", "finished", "failed", "served", "usable"),
    [
        pytest.param(4, "ready", True, False, True, True, id="ready"),
        pytest.param(4, "pre-caching", True, True, True, False, id="rebuild failed"),
        pytest.param(4, "pre-caching", False, False, True, False, id="rebuilding"),
        pytest.param(5, "imports", True, True, False, False, id="later load failed"),
        pytest.param(5, "loading", False, False, False, False, id="later load running"),
        pytest.param(5, "pre-caching", True, True, False, False, id="later load failed in pre-caching"),
    ],
)
def test_store_migrates_version_13(
    data_dir: Path, generation: int, stage: str, finished: bool, failed: bool, served: bool, usable: bool
) -> None:
    """Check that a version 13 database migrates with its ready load served, if its record is still the latest job's.

    A later job's record has replaced the ready load's, so nothing is served, as before the upgrade.
    """
    imports = '[{"iri": "http://a/", "imported_by": null, "reason": null, "triples": 3}]'
    path = state_at_version(
        data_dir,
        13,
        "INSERT INTO job (id, generation, stage, started_at, finished_at, failed_stage, reason, ready_generation,"
        " reasoner, upload_name, upload_syntax, upload_bytes, imports, triples, prefixes, stage_seconds,"
        " declared_annotation_properties, sha256, single_gzip_member)"
        f" VALUES (1, {generation}, '{stage}', '2026-01-02T03:04:05+00:00',"
        f" {"'2026-01-02T03:05:17+00:00'" if finished else 'NULL'}, {f"'{stage}'" if failed else 'NULL'},"
        f" {"'boom'" if failed else 'NULL'}, 4, 'elk', 'o.ttl.gz', 'Turtle', 123, '{imports}', 9,"
        """ '{"ex": "http://example.org/"}', '{"loading": 2.5}', '["http://p/"]', '{"ontology.ttl": "ab"}', 1);""",
    )
    state = JobStore(path).read()
    assert (state.generation, state.next_generation, state.stop_serving) == (generation, generation + 1, False)
    assert (state.triples, state.upload_name, state.running) == (9, "o.ttl.gz", not finished)
    if not served:
        assert state.served is None
        assert state.site == (SiteState.NOT_AVAILABLE if finished else SiteState.LOADING)
        return
    assert state.served == ServedLoad(
        generation=4,
        started_at=STARTED,
        ready_at=STARTED + timedelta(seconds=72 if finished else 0),
        usable=usable,
        reasoner=Reasoner.ELK,
        upload_name="o.ttl.gz",
        upload_syntax="Turtle",
        upload_bytes=123,
        imports=(ImportResult("http://a/", triples=3),),
        triples=9,
        prefixes={"ex": "http://example.org/"},
        stage_seconds={JobStage.LOADING: 2.5},
        declared_annotation_properties=frozenset({"http://p/"}),
        sha256={"ontology.ttl": "ab"},
        single_gzip_member=True,
    )
    assert (state.site is SiteState.AVAILABLE) is usable


def test_store_migrates_version_14(data_dir: Path) -> None:
    """Check that a version 14 database migrates, its job and its served load with no language tags to warn of."""
    path = state_at_version(
        data_dir,
        14,
        "INSERT INTO job (id, generation, stage, started_at, finished_at)"
        " VALUES (1, 4, 'ready', '2026-01-02T03:04:05+00:00', '2026-01-02T03:05:17+00:00');"
        " INSERT INTO served (id, generation, started_at, ready_at, usable, reasoner, imports, prefixes, stage_seconds,"
        " sha256, single_gzip_member)"
        " VALUES (1, 4, '2026-01-02T03:04:05+00:00', '2026-01-02T03:05:17+00:00', 1, 'none',"
        " '[]', '{}', '{}', '{}', 0);",
    )
    state = JobStore(path).read()
    assert state.served is not None
    assert (state.unregistered_tags, state.served.unregistered_tags) == ((), ())
    assert state.site is SiteState.AVAILABLE


def test_store_migrates_version_13_without_job(data_dir: Path) -> None:
    """Check that a version 13 database with no job migrates to the empty state."""
    assert JobStore(state_at_version(data_dir, 13)).read() == JobState()


async def test_served_load_recorded(data_dir: Path) -> None:
    """Check that the served load's record stays as it was through later jobs, and goes in the takedown's write."""
    writes: list[tuple[JobStage | None, int | None]] = []

    async def fail(context: JobContext) -> None:
        raise StageError("boom")

    runner = await open_runner(data_dir)
    first = (await run_job(runner)).served
    assert first is not None
    runner.register(JobStage.PRE_CACHING, fail)
    assert (await run_job(runner)).served == first == JobStore(data_dir / STATE_DB).read().served
    write = JobStore.write

    def recorded(store: JobStore, state: JobState) -> None:
        writes.append((state.stage, state.ready_generation))
        write(store, state)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(JobStore, "write", recorded)
        await runner.start(stop_serving=True)
        await runner.wait()
    assert writes == [
        (JobStage.IMPORTS, 1),
        (JobStage.REASONING, 1),
        (JobStage.LOADING, None),
        (JobStage.PRE_CACHING, None),
        (JobStage.PRE_CACHING, None),  # its failure
    ]
    assert runner.state.site is SiteState.NOT_AVAILABLE


async def test_on_switch(data_dir: Path) -> None:
    """Check that `on_switch` runs when what's served changes: a takedown and a ready load, not a failed one's end.

    Also in another server worker, once it reads the state.
    """
    switches: list[str] = []
    runner = await JobRunner.open(make_settings(), on_switch=lambda: switches.append("own"))
    other = await JobRunner.open(make_settings(), on_switch=lambda: switches.append("other"))

    async def seen() -> list[str]:
        other._read_at = -math.inf  # as after `STATE_TTL_S`
        await other.current()
        found = switches[:]
        switches.clear()
        return found

    await run_job(runner)
    assert await seen() == ["own", "other"]

    async def fail(context: JobContext) -> None:
        raise StageError("boom")

    runner.register(JobStage.IMPORTS, fail)
    await run_job(runner)
    assert await seen() == []
    runner.register(JobStage.IMPORTS, lambda context: asyncio.sleep(0))
    await runner.start(stop_serving=True)
    await runner.wait()
    assert await seen() == ["own", "own", "other"]  # taken down, then the new one


def test_store_migrates_version_6(data_dir: Path) -> None:
    """Check that a version 6 database migrates, its job read with no stage times or progress, timed start to end."""
    path = state_at_version(
        data_dir,
        6,
        "INSERT INTO job VALUES (1, 4, 'ready', '2026-01-02T03:04:05+00:00', '2026-01-02T03:05:17+00:00',"
        " NULL, NULL, 4, 'elk', 'o.ttl', 'Turtle', 123, '[]', 9, '{}');",
    )
    state = JobStore(path).read()
    assert (state.generation, state.stage, state.triples) == (4, JobStage.READY, 9)
    assert (state.stage_started_at, state.stage_seconds) == (None, {})
    assert (state.detail, state.fraction, state.detail_iri) == (None, None, None)
    assert job_elapsed(state, datetime.now(UTC)) == "1 min 12 s"
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)


def test_store_migrates_version_8(data_dir: Path) -> None:
    """Check that a version 8 database migrates: keyed by canonical addresses, shown as stored, with no adder (P-23).

    Gmail rows that then coincide merge into the earliest addition and the latest sign-out. Each `added_at` becomes
    ISO 8601 in UTC; one SQLite can't read as a time becomes the migration's (review C4).
    """
    path = state_at_version(
        data_dir,
        8,
        "INSERT INTO admin VALUES ('j.doe@gmail.com', '2026-01-02T00:00:00+00:00'),"
        " ('jdoe@gmail.com', '2026-01-01T00:00:00+00:00'), ('a.b@example.org', '2026-01-03T00:00:00+00:00'),"
        " ('by-hand@example.org', '2026-01-05 10:00:00'), ('zone@example.org', '2026-01-04T01:00:00+01:00'),"
        " ('junk@example.org', 'yesterday');\n"
        "INSERT INTO sign_out VALUES ('j.doe@gmail.com', '2026-02-02T00:00:00+00:00'),"
        " ('jdoe@gmail.com', '2026-02-01T00:00:00+00:00'), ('a.b@example.org', '2026-02-03T00:00:00+00:00');",
    )
    before = datetime.now(UTC)
    JobStore(path)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)
    with closing(sqlite3.connect(path)) as connection:
        admins = connection.execute("SELECT * FROM account WHERE email != 'junk@example.org' ORDER BY email").fetchall()
        sign_outs = connection.execute("SELECT * FROM sign_out ORDER BY email").fetchall()
    assert admins == [
        ("a.b@example.org", "a.b@example.org", "admin", "2026-01-03T00:00:00.000+00:00", None),
        ("by-hand@example.org", "by-hand@example.org", "admin", "2026-01-05T10:00:00.000+00:00", None),
        ("jdoe@gmail.com", "j.doe@gmail.com", "admin", "2026-01-01T00:00:00.000+00:00", None),
        ("zone@example.org", "zone@example.org", "admin", "2026-01-04T00:00:00.000+00:00", None),
    ]
    assert sign_outs == [
        ("a.b@example.org", "2026-02-03T00:00:00+00:00"),
        ("jdoe@gmail.com", "2026-02-02T00:00:00+00:00"),
    ]
    [junk] = [admin for admin in AccountStore(path, []).listed() if admin.email == "junk@example.org"]
    assert before - timedelta(seconds=1) <= junk.added_at <= datetime.now(UTC)


def test_store_migrates_version_12(data_dir: Path) -> None:
    """Check that a version 12 database migrates its admins and API tokens (P-72).

    Admins stay admins. Every token keeps its number, digest and times, and is read/write, with its owner as its
    issuer; an owner's repeated labels are numbered, past labels already there, and a long one is cut to fit. A number
    revoked after the migration isn't used again (#351).
    """
    path = state_at_version(data_dir, 12)
    long = "x" * 100
    labels = [("a", "ci"), ("a", "ci"), ("a", "ci (2)"), ("a", "ci"), ("b", "ci"), ("b", long), ("b", long)]
    at, used = "2026-01-02T00:00:00+00:00", "2026-01-03T00:00:00+00:00"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("INSERT INTO admin VALUES ('jdoe@gmail.com', 'j.doe@gmail.com', ?, 'a@example.org')", (at,))
        connection.execute("INSERT INTO sign_out VALUES ('a@example.org', ?)", (at,))
        connection.executemany(
            "INSERT INTO api_token VALUES (?, ?, ?, ?, ?, ?)",
            [(3 * i, f"d{i}", f"{owner}@example.org", label, at, used) for i, (owner, label) in enumerate(labels, 1)],
        )
        connection.commit()
    JobStore(path)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT * FROM account").fetchall() == [
            ("jdoe@gmail.com", "j.doe@gmail.com", "admin", at, "a@example.org")
        ]
        assert connection.execute("SELECT * FROM sign_out").fetchall() == [("a@example.org", at)]
        rows = connection.execute(
            "SELECT id, digest, owner, issuer, type, label, created_at, last_used_at FROM api_token ORDER BY id"
        ).fetchall()
    new = ["ci", "ci (3)", "ci (2)", "ci (4)", "ci", long, "x" * 96 + " (2)"]
    assert rows == [
        (3 * i, f"d{i}", f"{owner}@example.org", f"{owner}@example.org", "read-write", label, at, used)
        for i, ((owner, _), label) in enumerate(zip(labels, new, strict=True), 1)
    ]
    tokens = TokenStore(AccountStore(path, ["a@example.org", "b@example.org"]))
    assert tokens.revoke("b@example.org", 21) is not None  # the newest, whose number SQLite would else use again
    assert tokens.create("a@example.org", "new", TokenType.READ_ONLY, datetime.now(UTC))[1].id == 22


@pytest.mark.parametrize(
    "stored",
    [{"iri": "http://a/", "triples": -1}, {"iri": "http://a/", "size": 1}, {"iri": None}],
    ids=["negative-triples", "unknown-key", "no-iri"],
)
def test_import_result_refuses_bad_values(stored: dict[str, Any]) -> None:
    """Check that an `ImportResult` refuses a negative count, or a key it doesn't know, as when read back from JSON."""
    with pytest.raises(ValidationError):
        ImportResult(**stored)


async def test_stage_results_recorded(data_dir: Path) -> None:
    """Check that the imports, declarations, triple counts and prefixes the stages set are stored, also on failure."""
    imports = [ImportResult("http://a/", None, None, 3), ImportResult("file:/x", "http://a/", "not allowed")]

    async def listing(context: JobContext) -> None:
        context.imports = imports
        context.declared_annotation_properties = frozenset({"http://a/note"})
        context.unregistered_tags = [UnregisteredTags(None, ("jp",), 1)]

    async def loading(context: JobContext) -> None:
        context.triples = 7
        context.prefixes = {"ex": "http://example.org/"}

    async def pre_caching(context: JobContext) -> None:
        raise StageError("boom")

    stages = {JobStage.IMPORTS: listing, JobStage.LOADING: loading, JobStage.PRE_CACHING: pre_caching}
    runner = await open_runner(data_dir, stages)
    await runner.start()
    await runner.wait()
    stored = JobStore(data_dir / STATE_DB).read()
    assert (stored.failed_stage, stored.imports, stored.triples) == (JobStage.PRE_CACHING, tuple(imports), 7)
    assert stored.prefixes == {"ex": "http://example.org/"}
    assert stored.declared_annotation_properties == {"http://a/note"}
    assert stored.unregistered_tags == (UnregisteredTags(None, ("jp",), 1),)
    assert stored.dropped_imports == [imports[1]]
    assert imports[1].dropped and not imports[0].dropped


async def test_upload_recorded(data_dir: Path) -> None:
    """Check that an upload's name and syntax are stored at the job's start, and its size when the block ends."""
    runner = await open_runner(data_dir)
    async with runner.upload(Reasoner.NONE, "onto.ttl", "Turtle") as context:
        stored = JobStore(data_dir / STATE_DB).read()
        assert (stored.upload_name, stored.upload_syntax, stored.upload_bytes) == ("onto.ttl", "Turtle", None)
        context.upload_bytes = 1234
    await runner.wait()
    stored = JobStore(data_dir / STATE_DB).read()
    assert (stored.stage, stored.upload_name, stored.upload_bytes) == (JobStage.READY, "onto.ttl", 1234)
    await runner.start()
    await runner.wait()
    assert (runner.state.upload_name, runner.state.upload_bytes) == (None, None)


async def test_upload_recorded_on_failure(data_dir: Path) -> None:
    """Check that a failed upload's size so far is stored with its failure."""
    runner = await open_runner(data_dir)
    with pytest.raises(StageError):
        async with runner.upload(Reasoner.NONE, "onto.ttl", "Turtle") as context:
            context.upload_bytes = 99
            raise StageError("cut short")
    await runner.close()
    stored = JobStore(data_dir / STATE_DB).read()
    assert (stored.failed_stage, stored.upload_bytes) == (JobStage.UPLOADING, 99)


async def test_upload_failure(data_dir: Path) -> None:
    """Check that an error in the upload block fails the job in the uploading stage, and frees the runner."""
    runner = await open_runner(data_dir)
    with pytest.raises(OSError, match="disk full"):
        async with runner.upload():
            raise OSError("disk full")
    assert runner.state.failed_stage == JobStage.UPLOADING
    assert runner.state.reason == "internal error: OSError: disk full"
    assert (await run_job(runner)).site == SiteState.AVAILABLE


async def upload_slowly(runner: JobRunner, started: asyncio.Event) -> None:
    """Take a second over an upload, setting `started` once it has started."""
    async with runner.upload():
        started.set()
        await asyncio.sleep(1)


@pytest.mark.parametrize("scope", ["anyio", "asyncio", "task"])
async def test_upload_cancelled(data_dir: Path, scope: str) -> None:
    """Check that an upload cancelled from outside is recorded as cancelled, and frees the runner.

    It's cancelled by a cancel scope, a time limit, or cancelling the request's task, as a server may when a client
    disconnects. An anyio cancel scope also cancels the failure record, which must still stop the site serving. Each
    cancels once the upload has started, not after a fixed time, which a slow machine may spend still claiming the job
    (`test_claim_cancelled` covers that).
    """
    runner = await open_runner(data_dir)
    started = asyncio.Event()
    if scope == "anyio":

        async def cancel_once_started(cancel_scope: anyio.CancelScope) -> None:
            await started.wait()
            cancel_scope.cancel()

        with anyio.CancelScope() as cancel_scope:
            async with anyio.create_task_group() as group:
                group.start_soon(cancel_once_started, cancel_scope)
                await upload_slowly(runner, started)
    elif scope == "asyncio":

        async def expire_once_started(timeout: asyncio.Timeout) -> None:
            await started.wait()
            timeout.reschedule(asyncio.get_running_loop().time())

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(None) as timeout:
                expiry = asyncio.create_task(expire_once_started(timeout))
                await upload_slowly(runner, started)
        await expiry
    else:
        task = asyncio.create_task(upload_slowly(runner, started))
        async with asyncio.timeout(5):
            await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    state = runner.state
    assert (state.failed_stage, state.reason, state.site) == (JobStage.UPLOADING, CANCELLED, SiteState.NOT_AVAILABLE)
    await runner.close()
    assert (await open_runner(data_dir)).state == state
    assert (await run_job(runner)).site == SiteState.AVAILABLE


async def test_upload_time_limit(data_dir: Path) -> None:
    """Check that a time limit inside the upload block gives its reason."""
    runner = await open_runner(data_dir)
    with pytest.raises(StageError):
        async with runner.upload(), time_limit(0.05, "reading took too long"):
            await asyncio.sleep(1)
    assert runner.state.reason == "reading took too long"


async def fuseki_timeout() -> None:
    """Raise the timeout of a request to a Fuseki that doesn't answer in time."""

    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(slow), timeout=7.5) as client:
        await client.post("http://user:secret@fuseki:3030/$/datasets?dbName=gen-2")


async def other_timeout() -> None:
    """Raise a timeout from inside a time limit that isn't reached."""
    async with time_limit(10, "building took too long"):
        raise TimeoutError("lock wait")


async def time_limit_reached() -> None:
    """Exceed a time limit."""
    async with time_limit(0.01, "storing took too long"):
        await asyncio.sleep(1)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (StageError("time limit"), "time limit"),
        (ValueError("bad value"), "internal error: ValueError: bad value"),
        (KeyError(), "internal error: KeyError"),
        (TimeoutError(), "timed out; the app's log shows where"),
        (other_timeout, "timed out: lock wait"),
        (time_limit_reached, "storing took too long"),
        (fuseki_timeout, "HTTP request POST http://fuseki:3030/$/datasets timed out after 7.5 s (ReadTimeout)"),
        (httpx2.ConnectTimeout("no route"), "HTTP request timed out (ConnectTimeout)"),
    ],
)
async def test_stage_failure(data_dir: Path, error: Exception | Callable[[], Awaitable[None]], reason: str) -> None:
    """Check that a failing stage records the stage and reason, leaving the previous load served."""
    fail = False

    async def reasoning(context: JobContext) -> None:
        if not fail:
            return
        if isinstance(error, Exception):
            raise error
        await error()

    runner = await open_runner(data_dir, {JobStage.REASONING: reasoning})
    await run_job(runner)
    fail = True
    state = await run_job(runner)
    assert (state.generation, state.failed_stage, state.reason) == (2, JobStage.REASONING, reason)
    assert state.ready_generation == 1
    assert state.finished_at is not None
    assert state.site == SiteState.AVAILABLE
    assert (await open_runner(data_dir)).state == state


async def test_failure_not_stored(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a failure the database can't record still stops the site serving, and doesn't block the next job."""
    runner: JobRunner
    write = JobStore.write

    async def loading(context: JobContext) -> None:
        if context.generation == 1:

            def broken(state: JobState) -> None:
                monkeypatch.setattr(runner._store, "write", write.__get__(runner._store))
                raise sqlite3.OperationalError("disk I/O error")

            monkeypatch.setattr(runner._store, "write", broken)
            raise StageError("boom")

    runner = await open_runner(data_dir, {JobStage.LOADING: loading})
    state = await run_job(runner)
    assert (state.failed_stage, state.reason, state.site) == (JobStage.LOADING, "boom", SiteState.NOT_AVAILABLE)
    assert JobStore(data_dir / STATE_DB).read().running
    monkeypatch.setattr(browl.jobs, "STATE_TTL_S", 0)
    assert (await runner.current()) == state
    assert (await run_job(runner)).generation == 2
    assert (await runner.current()).site == SiteState.AVAILABLE


async def test_failure_record_interrupted(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a job that ends without recording its failure is still failed, so the site doesn't stay loading."""

    async def reasoning(context: JobContext) -> None:
        raise StageError("boom")

    async def interrupted(error: BaseException) -> None:
        raise RuntimeError("failure record interrupted")

    runner = await open_runner(data_dir, {JobStage.REASONING: reasoning})
    monkeypatch.setattr(runner, "_fail", interrupted)
    await runner.start()
    with pytest.raises(RuntimeError, match="interrupted"):
        await runner.wait()
    state = runner.state
    assert (state.failed_stage, state.reason, state.site) == (
        JobStage.REASONING,
        STOPPED_UNRECORDED,
        SiteState.NOT_AVAILABLE,
    )
    await runner.close()
    assert (await open_runner(data_dir)).state == state


@pytest.mark.parametrize(
    ("stage", "seconds", "elapsed"),
    [(JobStage.LOADING, {JobStage.UPLOADING: 3.0, JobStage.IMPORTS: 4.0}, "7 s"), (JobStage.UPLOADING, {}, "0 s")],
)
async def test_restart_fails_running_job(
    data_dir: Path, stage: JobStage, seconds: dict[JobStage, float], elapsed: str
) -> None:
    """Check that a job left running by a previous process is recorded as failed in its stage.

    That stage gets no time, and the job's is its other stages', as when it stopped isn't known: not the downtime.
    """
    JobStore(data_dir / STATE_DB).write(
        JobState(
            generation=3,
            stage=stage,
            started_at=STARTED,
            stage_started_at=STARTED,
            stage_seconds=seconds,
        )
    )
    state = (await open_runner(data_dir)).state
    assert (state.failed_stage, state.reason, state.site) == (stage, INTERRUPTED_BY_RESTART, SiteState.NOT_AVAILABLE)
    assert state.stage_seconds == seconds
    assert job_elapsed(state, datetime.now(UTC)) == elapsed


async def test_close_cancels_job(data_dir: Path) -> None:
    """Check that closing the runner cancels a running job's task and records the job as interrupted."""
    entered = asyncio.Event()

    runner = await open_runner(data_dir, {JobStage.PRE_CACHING: endless(entered)})
    await runner.start()
    async with asyncio.timeout(5):
        await entered.wait()
    task = runner._task
    await runner.close()
    assert task is not None and task.cancelled()
    state = (await open_runner(data_dir)).state
    assert (state.failed_stage, state.reason) == (JobStage.PRE_CACHING, INTERRUPTED_BY_SHUTDOWN)


def hold_write(
    runner: JobRunner, monkeypatch: pytest.MonkeyPatch, stage: JobStage, fail_end: bool = False
) -> tuple[threading.Event, threading.Event]:
    """Hold the write that a job has reached a stage until told, then to see whether the job's failure overtakes it.

    Returns:
        An event set once the write is held, and the one that lets it go on. With `fail_end`, the failure's write fails.
    """
    held, go_on, failure_written = threading.Event(), threading.Event(), threading.Event()
    write = runner._store.write

    def holding(state: JobState) -> None:
        if state.failed_stage is not None:
            if fail_end:
                raise sqlite3.OperationalError("disk I/O error")
            write(state)
            failure_written.set()
            return
        if state.stage is stage:
            held.set()
            go_on.wait(WAIT_S)
            failure_written.wait(NOT_YET_S)
        write(state)

    monkeypatch.setattr(runner._store, "write", holding)
    return held, go_on


ADMIN = "admin@example.org"
BY_ADMIN = f"canceled by {ADMIN}"
"""The reason of a job that `ADMIN` canceled."""

STOPS = {"shutdown": INTERRUPTED_BY_SHUTDOWN, "admin": BY_ADMIN, "both": BY_ADMIN}
"""How `stop_while_held` stops a job, and the reason recorded."""


def cancel(runner: JobRunner, by: str = ADMIN) -> bool:
    """Cancel the runner's running job, as an admin whose page is up to date does; return whether that did it."""
    state = runner.state
    assert state.generation is not None
    return runner.cancel(state.kind, state.generation, stays_available=state.site is SiteState.AVAILABLE, by=by)


async def stop_while_held(
    runner: JobRunner, held: threading.Event, go_on: threading.Event, how: str = "shutdown"
) -> None:
    """Stop the runner's job while a write is held (`hold_write`): an admin's cancel, closing the runner, or both."""
    assert await asyncio.to_thread(held.wait, WAIT_S)
    if how != "shutdown":
        cancel(runner)
        assert runner.cancelling
    closing = asyncio.create_task(runner.close()) if how != "admin" else None
    await asyncio.sleep(0)  # so it has cancelled the job
    go_on.set()
    if closing is not None:
        await closing
    await until(lambda: runner._work is None, "the job to be over with")


async def open_recording(kept: list[frozenset[int]]) -> JobRunner:
    """Open a runner that lists the generations each of its removals keeps, instead of deleting the others."""

    async def remove(state: JobState, retired: bool) -> None:
        kept.append(state.kept_generations)

    return await JobRunner.open(make_settings(), remove_unserved=remove)


@pytest.mark.parametrize(
    ("stage", "failed_stage"),
    [(JobStage.READY, JobStage.PRE_CACHING), (JobStage.LOADING, JobStage.REASONING)],
    ids=["ready", "taken down"],
)
@pytest.mark.parametrize("how", STOPS)
async def test_cancelled_while_storing(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, stage: JobStage, failed_stage: JobStage, how: str
) -> None:
    """Check that a job cancelled while a change of what's served is stored fails, and changes nothing of it.

    The database, the runner, its removal and the next start agree on what's served: the load from before.
    """
    kept: list[frozenset[int]] = []
    runner = await open_recording(kept)
    await run_job(runner)
    held, go_on = hold_write(runner, monkeypatch, stage)
    await runner.start(stop_serving=stage is JobStage.LOADING)
    await stop_while_held(runner, held, go_on, how)
    state = runner.state
    assert (state.failed_stage, state.reason) == (failed_stage, STOPS[how])
    assert state.ready_generation == 1
    assert JobStore(data_dir / STATE_DB).read() == state
    assert kept[-1] == {1}
    assert (await open_recording(kept)).state == state
    assert kept[-1] == {1}


async def test_cancelled_ready_end_not_stored(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that nothing is deleted if "ready" was stored but not the cancellation after it: the new load is served."""
    kept: list[frozenset[int]] = []
    runner = await open_recording(kept)
    await run_job(runner)
    held, go_on = hold_write(runner, monkeypatch, JobStage.READY, fail_end=True)
    await runner.start()
    assert await asyncio.to_thread(held.wait, WAIT_S)
    kept.clear()
    await stop_while_held(runner, held, go_on)
    assert runner.state.ready_generation == 1
    assert kept == []
    monkeypatch.setattr(browl.jobs, "STATE_TTL_S", 0)
    assert (await runner.current()).ready_generation == 2
    assert (await open_recording(kept)).state.ready_generation == 2
    assert kept == [{2}]


async def test_close_cancelled(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that cancelling a runner's closing doesn't stop its job's end being stored, or what follows it."""
    kept: list[frozenset[int]] = []
    runner = await open_recording(kept)
    entered = asyncio.Event()

    runner.register(JobStage.IMPORTS, endless(entered))
    await runner.start()
    async with asyncio.timeout(WAIT_S):
        await entered.wait()
    held, go_on = threading.Event(), threading.Event()
    write = runner._store.write

    def holding(state: JobState) -> None:
        held.set()
        go_on.wait(WAIT_S)
        write(state)

    monkeypatch.setattr(runner._store, "write", holding)
    kept.clear()
    closing = asyncio.create_task(runner.close())
    assert await asyncio.to_thread(held.wait, WAIT_S)
    while not closing.done():  # the first cancel ends its wait for the job, the next its wait for the write
        closing.cancel()
        await asyncio.sleep(0)
    go_on.set()
    await until(lambda: runner._work is None, "the job lock to be released")
    assert kept == [frozenset()]
    assert JobStore(data_dir / STATE_DB).read() == runner.state


async def cancel_and_wait(runner: JobRunner, by: str = ADMIN) -> JobState:
    """Cancel the runner's running job, wait until it's over with, and return the state, which the database has too."""
    cancel(runner, by)
    await until(lambda: runner._work is None, "the job to be over with")
    assert not runner.cancelling
    assert runner._store.read() == runner.state
    return runner.state


@pytest.mark.parametrize("stop_serving", [False, True])
@pytest.mark.parametrize("stage", browl.jobs.BACKGROUND_STAGES)
async def test_admin_cancels_in_stage(
    data_dir: Path, caplog: pytest.LogCaptureFixture, stage: JobStage, stop_serving: bool
) -> None:
    """Check an admin's cancel in each stage: what's recorded, served and kept, and that another job can run (A-10).

    The served load stays so, unless the job had taken it down.
    """
    caplog.set_level(logging.DEBUG)
    kept: list[frozenset[int]] = []
    runner = await open_recording(kept)
    await run_job(runner)
    entered = asyncio.Event()
    runner.register(stage, endless(entered))
    await runner.start(stop_serving=stop_serving)
    await asyncio.wait_for(entered.wait(), WAIT_S)
    state = await cancel_and_wait(runner)
    taken_down = stop_serving and stage in (JobStage.LOADING, JobStage.PRE_CACHING)
    assert (state.generation, state.failed_stage, state.reason, state.cancelled) == (2, stage, BY_ADMIN, True)
    assert state.site is (SiteState.NOT_AVAILABLE if taken_down else SiteState.AVAILABLE)
    assert kept[-1] == (frozenset() if taken_down else {1})
    assert f"Load job 2 stopped in stage {stage}: canceled" in caplog.messages
    assert (await open_recording(kept)).state == state

    async def pass_by(context: JobContext) -> None:
        pass

    runner.register(stage, pass_by)
    assert (await run_job(runner)).ready_generation == 3


async def test_admin_cancels_before_first_step(data_dir: Path) -> None:
    """Check that a job canceled before its task has run a step records who canceled it, and frees the runner."""
    runner = await open_runner(data_dir)
    await runner.start()
    state = await cancel_and_wait(runner)
    assert (state.failed_stage, state.reason) == (JobStage.UPLOADING, BY_ADMIN)
    assert (await run_job(runner)).site == SiteState.AVAILABLE


@pytest.mark.parametrize("ending", [False, True], ids=["waiting", "ending"])
async def test_admin_cancels_upload(data_dir: Path, ending: bool) -> None:
    """Check that an upload canceled by an admin ends in the request that runs it, even if just as the file is in."""
    runner = await open_runner(data_dir)
    started = asyncio.Event()

    async def upload() -> None:
        async with runner.upload():
            started.set()
            if ending:
                cancel(runner)
            else:
                await asyncio.Event().wait()

    task = asyncio.create_task(upload())
    await asyncio.wait_for(started.wait(), WAIT_S)
    if not ending:
        cancel(runner)
    with pytest.raises(JobCancelledError, match=f"^{BY_ADMIN}$"):
        await asyncio.wait_for(task, WAIT_S)
    assert (runner.state.failed_stage, runner.state.reason) == (JobStage.UPLOADING, BY_ADMIN)
    assert runner._store.read() == runner.state
    assert (await run_job(runner)).site == SiteState.AVAILABLE


async def test_admin_cancels_before_upload(data_dir: Path) -> None:
    """Check that an upload can be canceled while what an earlier removal left is deleted, before its file is read."""
    removing, removed = asyncio.Event(), asyncio.Event()

    async def remove(state: JobState, retired: bool) -> None:
        removing.set()
        await removed.wait()

    runner = await JobRunner.open(make_settings(), remove_unserved=remove)

    async def upload() -> None:
        async with runner.upload():
            pytest.fail("the file was read")

    task = asyncio.create_task(upload())
    await asyncio.wait_for(removing.wait(), WAIT_S)
    try:
        cancel(runner)
    finally:
        removed.set()
    with pytest.raises(JobCancelledError):
        await asyncio.wait_for(task, WAIT_S)
    assert runner.state.reason == BY_ADMIN


async def test_admin_cancels_failing_upload(data_dir: Path) -> None:
    """Check that an upload that fails as it's canceled counts as canceled."""
    runner = await open_runner(data_dir)
    with pytest.raises(JobCancelledError):
        async with runner.upload():
            cancel(runner)
            raise OSError("disk full")
    assert runner.state.reason == BY_ADMIN


async def test_second_cancel(data_dir: Path) -> None:
    """Check that canceling a job twice changes nothing: the first admin's reason is recorded."""
    entered = asyncio.Event()
    runner = await open_runner(data_dir, {JobStage.IMPORTS: endless(entered)})
    await runner.start()
    await asyncio.wait_for(entered.wait(), WAIT_S)
    assert cancel(runner, AN_ADMIN)
    assert runner.cancelling
    assert not cancel(runner)
    assert (await cancel_and_wait(runner)).reason == f"{CANCELLED_BY}{AN_ADMIN}"


async def test_cancel_while_closing(data_dir: Path) -> None:
    """Check that an admin's cancel once a shutdown is stopping the job changes nothing: the shutdown is the reason."""
    entered, stopping, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_to_stop(context: JobContext) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await stop.wait()

    runner = await open_runner(data_dir, {JobStage.IMPORTS: slow_to_stop})
    await runner.start()
    await asyncio.wait_for(entered.wait(), WAIT_S)
    closing = asyncio.create_task(runner.close())
    await asyncio.wait_for(stopping.wait(), WAIT_S)
    assert not cancel(runner)
    stop.set()
    await asyncio.wait_for(closing, WAIT_S)
    assert runner.state.reason == INTERRUPTED_BY_SHUTDOWN


async def test_cancel_refused(data_dir: Path) -> None:
    """Check that a cancel from an outdated page changes nothing, and says why."""
    runner = await open_runner(data_dir)
    await run_job(runner)
    ended = "^The load had already ended, so nothing was canceled.$"
    load, rebuild = Cancellable.LOAD, Cancellable.REBUILD
    with pytest.raises(NotCancelledError, match=ended):
        runner.cancel(load, 1, stays_available=True, by=ADMIN)
    entered = asyncio.Event()
    runner.register(JobStage.LOADING, endless(entered))
    await runner.start(stop_serving=True)
    with pytest.raises(NotCancelledError, match=ended):
        runner.cancel(load, 1, stays_available=True, by=ADMIN)
    with pytest.raises(NotCancelledError, match=r"^The rebuild had already ended"):
        runner.cancel(rebuild, 2, stays_available=True, by=ADMIN)
    await asyncio.wait_for(entered.wait(), WAIT_S)
    with pytest.raises(NotCancelledError, match="the current ontology has been taken down since you were asked"):
        runner.cancel(load, 2, stays_available=True, by=ADMIN)
    assert runner.state.running and not runner.cancelling
    other = await open_runner(data_dir)
    with pytest.raises(NotCancelledError, match=r"^The load runs in another of browl's server processes"):
        cancel(other)
    assert not other.cancelling
    assert runner.cancel(load, 2, stays_available=False, by=ADMIN)  # told so
    assert runner.cancelling
    await runner.close()


async def test_admin_cancels_rebuild(data_dir: Path) -> None:
    """Check that a canceled rebuild keeps the store, leaves the site "not available", and is tried again at a start.

    Unlike one that a restart interrupted.
    """
    kept: list[frozenset[int]] = []
    await run_job(await open_runner(data_dir))
    runner = await open_recording(kept)
    entered = asyncio.Event()
    assert await runner.rebuild(endless(entered), not_current)
    await asyncio.wait_for(entered.wait(), WAIT_S)
    state = await cancel_and_wait(runner)
    assert (state.failed_stage, state.reason) == (JobStage.PRE_CACHING, f"{REBUILDING}: {BY_ADMIN}")
    assert state.cancelled and state.site == SiteState.NOT_AVAILABLE
    assert kept[-1] == {1}
    restarted = await open_runner(data_dir)

    async def pre_caching(context: JobContext) -> None:
        pass

    assert await restarted.rebuild(pre_caching, not_current)
    await restarted.wait()
    assert restarted.state.site == SiteState.AVAILABLE


async def test_wait_cancelled(data_dir: Path) -> None:
    """Check that cancelling a caller waiting for a job doesn't cancel the job."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(context: JobContext) -> None:
        entered.set()
        await release.wait()

    runner = await open_runner(data_dir, {JobStage.REASONING: blocked})
    await runner.start()
    waiter = asyncio.create_task(runner.wait())
    async with asyncio.timeout(5):
        await entered.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    await runner.wait()
    assert runner.state.site == SiteState.AVAILABLE


async def test_register_replaces(data_dir: Path) -> None:
    """Check that registering a function for a stage replaces the one registered before."""
    seen: list[str] = []

    async def first(context: JobContext) -> None:
        seen.append("first")

    async def second(context: JobContext) -> None:
        seen.append("second")

    runner = await open_runner(data_dir, {JobStage.IMPORTS: first})
    runner.register(JobStage.IMPORTS, second)
    await run_job(runner)
    assert seen == ["second"]


@pytest.mark.parametrize("stage", [JobStage.UPLOADING, JobStage.READY])
async def test_register_refuses_stage(data_dir: Path, stage: JobStage) -> None:
    """Check that only the background stages take functions."""

    async def noop(context: JobContext) -> None:
        pass

    with pytest.raises(ValueError, match=str(stage)):
        (await open_runner(data_dir)).register(stage, noop)


async def test_close_right_after_start(data_dir: Path) -> None:
    """Check that closing the runner before its job's task has run a step still records the job as interrupted."""
    runner = await open_runner(data_dir)
    await runner.start()
    await runner.close()
    state = runner.state
    assert (state.failed_stage, state.reason) == (JobStage.UPLOADING, INTERRUPTED_BY_SHUTDOWN)
    assert (await open_runner(data_dir)).state == state
    assert (await run_job(await open_runner(data_dir))).site == SiteState.AVAILABLE  # the job lock was released


@pytest.mark.parametrize("claimed", [True, False])
async def test_claim_cancelled(data_dir: Path, monkeypatch: pytest.MonkeyPatch, claimed: bool) -> None:
    """Check that a job claimed after its start was cancelled is failed as cancelled; either way the runner is freed."""
    runner = await open_runner(data_dir)
    entered, release = threading.Event(), threading.Event()
    claim = runner._store.claim

    def blocked(*args: Any) -> JobState:
        entered.set()
        release.wait(timeout=5)
        if not claimed:
            raise sqlite3.OperationalError("database is locked")
        return claim(*args)

    monkeypatch.setattr(runner._store, "claim", blocked)
    task = asyncio.create_task(runner.start())
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await until(lambda: runner._work is None, "the runner to be idle")
    state = runner.state
    if claimed:
        assert (state.generation, state.failed_stage, state.reason) == (1, JobStage.UPLOADING, CANCELLED)
    else:
        assert state == JobState()
    assert (await open_runner(data_dir)).state == state
    monkeypatch.undo()
    assert (await run_job(runner)).generation == (2 if claimed else 1)


async def test_workers_share_state(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that runners on one `DATA_DIR`, as in several server workers, share the job state through the database.

    One worker's job is refused in the others, and a worker starting up while it runs leaves it running.
    """
    release = asyncio.Event()

    async def blocked(context: JobContext) -> None:
        await release.wait()

    first, second = await open_runner(data_dir, {JobStage.REASONING: blocked}), await open_runner(data_dir)
    assert (await second.current()).site == SiteState.NOT_AVAILABLE
    await first.start()
    assert (await first.current()).site == SiteState.LOADING  # its own change shows at once
    assert (await second.current()).site == SiteState.NOT_AVAILABLE  # read less than STATE_TTL_S ago
    monkeypatch.setattr(browl.jobs, "STATE_TTL_S", 0)
    assert (await second.current()).site == SiteState.LOADING
    with pytest.raises(JobRunningError, match="another server worker"):
        await second.start()
    assert (await open_runner(data_dir)).state.running
    release.set()
    await first.wait()
    assert (await second.current()) == first.state
    assert (await run_job(second)).generation == 2
    assert (await first.current()).generation == 2


async def test_refresh_keeps_newer_change(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a database read that a change by the runner overtakes doesn't overwrite that change."""
    runner = await open_runner(data_dir)
    entered, release = threading.Event(), threading.Event()
    read = runner._store.read

    def blocked() -> JobState:
        state = read()
        entered.set()
        release.wait(timeout=5)
        return state

    monkeypatch.setattr(browl.jobs, "STATE_TTL_S", 0)
    monkeypatch.setattr(runner._store, "read", blocked)
    refresh = asyncio.create_task(runner.current())
    assert await asyncio.to_thread(entered.wait, 5)
    await run_job(runner)
    release.set()
    assert (await refresh).site == SiteState.AVAILABLE


async def test_refresh_reads_once(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that requests that find the state stale together read the database once between them."""
    runner = await open_runner(data_dir)
    reads: list[JobState] = []
    read = runner._store.read

    def counted() -> JobState:
        reads.append(read())
        return reads[-1]

    monkeypatch.setattr(runner._store, "read", counted)
    runner._read_at -= browl.jobs.STATE_TTL_S
    await asyncio.gather(*(runner.current() for _ in range(3)))
    assert reads == [JobState()]


async def test_long_reason_cut_short(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a long failure reason is stored cut short, and logged in full."""
    message = "x" * (browl.jobs.MAX_REASON_CHARS * 2)

    async def reasoning(context: JobContext) -> None:
        raise StageError(message)

    state = await run_job(await open_runner(data_dir, {JobStage.REASONING: reasoning}))
    assert state.reason == f"{message[: browl.jobs.MAX_REASON_CHARS]}… (cut short; the app's log has it all)"
    assert message in caplog.text


async def test_upload_progress(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a running upload's size so far is recorded once `PROGRESS_S` has passed, if it has grown."""
    runner = await open_runner(data_dir)
    writes: list[JobState] = []
    write = runner._store.write

    def recorded(state: JobState) -> None:
        writes.append(state)
        write(state)

    monkeypatch.setattr(runner._store, "write", recorded)
    async with runner.upload(Reasoner.NONE, "onto.ttl", "Turtle") as context:
        context.upload_bytes = 5
        await runner.record_upload_progress(context)  # too soon after the claim
        assert runner.state.upload_bytes is None
        monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
        await runner.record_upload_progress(context)
        await runner.record_upload_progress(context)  # not grown
        stored = JobStore(data_dir / STATE_DB).read()
        assert (stored.stage, stored.finished_at, stored.upload_bytes) == (JobStage.UPLOADING, None, 5)
        assert runner.state.upload_bytes == 5
        context.upload_bytes = 10
    await runner.wait()
    assert [state.upload_bytes for state in writes if state.stage == JobStage.UPLOADING] == [5]
    assert JobStore(data_dir / STATE_DB).read().upload_bytes == 10


async def test_upload_progress_write_fails(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that a failed progress write is logged and skipped, leaving the upload to carry on."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
    runner = await open_runner(data_dir)
    write = runner._store.write

    def failing(state: JobState) -> None:
        if state.stage == JobStage.UPLOADING:
            raise sqlite3.OperationalError("database is locked")
        write(state)

    monkeypatch.setattr(runner._store, "write", failing)
    async with runner.upload() as context:
        context.upload_bytes = 5
        await runner.record_upload_progress(context)
    await runner.wait()
    assert runner.state.stage == JobStage.READY
    assert "Couldn't record load job 1's progress" in caplog.text


async def test_upload_progress_write_before_end(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a progress write still running when the upload is cancelled can't overwrite the job's end."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
    runner = await open_runner(data_dir)
    release = threading.Event()
    write = runner._store.write
    loop = asyncio.get_running_loop()

    def slow(state: JobState) -> None:
        if state.stage == JobStage.UPLOADING and state.finished_at is None:
            loop.call_soon_threadsafe(scope.cancel)
            release.wait(timeout=5)
        write(state)

    monkeypatch.setattr(runner._store, "write", slow)
    # anyio's cancellation, as Starlette's, cancels every await in the scope, even the upload's wait for the write.
    with anyio.CancelScope() as scope:
        async with runner.upload() as context:
            context.upload_bytes = 5
            await runner.record_upload_progress(context)
    # The end can't be stored while the progress write runs. On a slow machine this wait could end before a wrongly
    # unordered end is stored, letting the test pass when it shouldn't, but never failing it when it should pass.
    done, _ = await asyncio.wait(runner._writes, timeout=0.1)
    assert not done
    release.set()
    await runner.close()
    stored = JobStore(data_dir / STATE_DB).read()
    assert (stored.failed_stage, stored.reason, stored.upload_bytes) == (JobStage.UPLOADING, CANCELLED, 5)


async def test_on_ready_runs_under_lock(data_dir: Path) -> None:
    """Check that the after-ready work runs once the job is recorded ready, while the job lock is still held."""
    seen: list[tuple[int, JobStage | None, bool]] = []
    runner: JobRunner

    async def on_ready(context: JobContext) -> None:
        other = JobLock(data_dir / JOB_LOCK)
        seen.append((context.generation, JobStore(data_dir / STATE_DB).read().stage, other.acquire()))
        other.release()

    runner = await JobRunner.open(make_settings(), on_ready=on_ready)
    state = await run_job(runner)
    assert seen == [(1, JobStage.READY, False)]
    assert state.stage == JobStage.READY
    assert (await run_job(runner)).ready_generation == 2  # the lock was released


async def test_on_ready_failure(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that failed after-ready work is logged, and the job stays ready."""

    async def on_ready(context: JobContext) -> None:
        raise OSError("can't delete")

    runner = await JobRunner.open(make_settings(), on_ready=on_ready)
    state = await run_job(runner)
    assert (state.stage, state.ready_generation, state.failed_stage) == (JobStage.READY, 1, None)
    assert "Load job 1 is ready, but its after-ready work failed" in caplog.text
    assert "can't delete" in caplog.text
    assert (await run_job(runner)).ready_generation == 2


async def test_on_ready_cancelled(data_dir: Path) -> None:
    """Check that a shutdown during the after-ready work waits for it, and leaves the job ready."""
    started = asyncio.Event()
    release = asyncio.Event()
    finished: list[int] = []

    async def on_ready(context: JobContext) -> None:
        started.set()
        await asyncio.shield(release.wait())
        finished.append(context.generation)

    runner = await JobRunner.open(make_settings(), on_ready=on_ready)
    await runner.start()
    await started.wait()
    closing_task = asyncio.create_task(runner.close())
    await asyncio.sleep(0.01)
    assert not closing_task.done()
    release.set()
    await closing_task
    assert finished == [1]
    assert JobStore(data_dir / STATE_DB).read().stage == JobStage.READY
    assert runner.state.stage == JobStage.READY


async def test_on_ready_cancelled_twice(data_dir: Path) -> None:
    """Check that a repeated cancel, as an anyio scope's, still waits for the after-ready work, under the lock."""
    started, release = asyncio.Event(), asyncio.Event()
    finished: list[int] = []

    async def on_ready(context: JobContext) -> None:
        started.set()
        await release.wait()
        finished.append(context.generation)

    runner = await JobRunner.open(make_settings(), on_ready=on_ready)
    await runner.start()
    job = runner._task
    assert job is not None
    await started.wait()  # so the job, which started this work, is waiting for it
    for _ in range(2):
        job.cancel()
        await asyncio.sleep(0)
    done, _ = await asyncio.wait({job}, timeout=0.1)
    assert not done  # still waiting for the after-ready work
    other = JobLock(data_dir / JOB_LOCK)
    assert not other.acquire()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert finished == [1]
    assert other.acquire()
    other.release()
    await runner.close()


READY = JobState(
    generation=3,
    stage=JobStage.READY,
    started_at=STARTED,
    reasoner=Reasoner.ELK,
    upload_name="o.ttl",
    upload_syntax="Turtle",
    upload_bytes=10,
    imports=(ImportResult("http://example.org/i", triples=2),),
    triples=5,
    prefixes={"ex": "http://example.org/"},
    declared_annotation_properties=frozenset({"http://example.org/note"}),
    sha256={"ontology.ttl": "0" * 64},
    single_gzip_member=True,
    unregistered_tags=(UnregisteredTags(None, ("jp",), 1), UnregisteredTags("http://example.org/i", ("en-yue",), 1)),
).ready(STARTED + timedelta(minutes=1))
"""A job that reached ready, whose pre-caching a restart may re-run."""


def not_current(generation: int) -> bool:
    """Report every generation's pre-caching output as not current."""
    return False


async def test_upload_context_start(data_dir: Path) -> None:
    """Check that a job's context has the start time the job state records."""
    runner = await open_runner(data_dir)
    context = await runner.start()
    await runner.wait()
    assert context.started_at == runner.state.started_at


async def test_rebuild(data_dir: Path) -> None:
    """Check that a rebuild re-runs the ready job's pre-caching, recorded as running under the job's own generation.

    Meanwhile the site is "loading" in every worker, and no job can start; then the job is ready again, and the next
    job gets the next generation.
    """
    JobStore(data_dir / STATE_DB).write(READY)
    entered, release = asyncio.Event(), asyncio.Event()
    contexts: list[JobContext] = []
    checked: list[int] = []

    async def pre_caching(context: JobContext) -> None:
        contexts.append(context)
        entered.set()
        await release.wait()

    def current(generation: int) -> bool:
        checked.append(generation)
        assert not JobLock(data_dir / JOB_LOCK).acquire()  # called under the job lock
        return False

    runner = await open_runner(data_dir)
    assert await runner.rebuild(pre_caching, current)
    async with asyncio.timeout(5):
        await entered.wait()
    assert checked == [3]
    [context] = contexts
    assert (
        context.generation,
        context.reasoner,
        context.imports,
        context.triples,
        context.prefixes,
        context.declared_annotation_properties,
        context.sha256,
        context.single_gzip_member,
        context.unregistered_tags,
        context.started_at,
    ) == (
        3,
        Reasoner.ELK,
        list(READY.imports),
        5,
        READY.prefixes,
        READY.declared_annotation_properties,
        READY.sha256,
        True,
        list(READY.unregistered_tags),
        STARTED,
    )
    for state in runner.state, JobStore(data_dir / STATE_DB).read():
        assert (state.generation, state.stage, state.started_at, state.ready_generation, state.site) == (
            3,
            JobStage.PRE_CACHING,
            STARTED,
            3,
            SiteState.LOADING,
        )
    with pytest.raises(JobRunningError, match="load job 3 is running, in stage pre-caching"):
        await runner.start()
    with pytest.raises(JobRunningError, match="another server worker"):
        await (await open_runner(data_dir)).start()
    assert not await runner.rebuild(pre_caching, current)
    release.set()
    await runner.wait()
    state = runner.state
    assert (state.generation, state.stage, state.ready_generation, state.failed_stage, state.site) == (
        3,
        JobStage.READY,
        3,
        None,
        SiteState.AVAILABLE,
    )
    assert (state.started_at, state.upload_name, state.imports, state.triples) == (STARTED, "o.ttl", READY.imports, 5)
    assert (state.sha256, state.single_gzip_member) == (READY.sha256, True)  # kept: a rebuild writes no such file
    assert JobStore(data_dir / STATE_DB).read() == state
    assert (await run_job(runner)).ready_generation == 4


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(None, id="no job"),
        pytest.param(replace(READY, generation=4, stage=JobStage.LOADING, finished_at=None), id="running"),
        pytest.param(
            JobState(4, JobStage.REASONING, STARTED, STARTED, JobStage.REASONING, "x"), id="failed, none served"
        ),
    ],
)
async def test_rebuild_not_needed(data_dir: Path, state: JobState | None) -> None:
    """Check that nothing is rebuilt with no load served, while a job runs, or when the served output is current."""
    if state is not None:
        JobStore(data_dir / STATE_DB).write(state)
    checked: list[int] = []

    def current(generation: int) -> bool:
        checked.append(generation)
        return True

    async def pre_caching(context: JobContext) -> None:
        raise AssertionError("not rebuilt")

    runner = await open_runner(data_dir)
    if state is not None and state.stage == JobStage.LOADING:
        # a running job that its process left running is failed at startup; record it running again, as it would be
        # while its end couldn't be stored
        JobStore(data_dir / STATE_DB).write(state)
    before = JobStore(data_dir / STATE_DB).read()
    assert not await runner.rebuild(pre_caching, current)
    assert checked == []
    assert JobStore(data_dir / STATE_DB).read() == before
    JobStore(data_dir / STATE_DB).write(READY)
    assert not await runner.rebuild(pre_caching, current)  # current
    assert checked == [3]
    assert (await run_job(runner)).ready_generation == 4  # the lock was released


async def test_rebuild_failure(data_dir: Path) -> None:
    """Check that a failed rebuild leaves the site "not available", saying why, and the next start tries again."""
    JobStore(data_dir / STATE_DB).write(READY)

    async def failing(context: JobContext) -> None:
        raise StageError("pre-caching query failed: boom")

    runner = await open_runner(data_dir)
    assert await runner.rebuild(failing, not_current)
    await runner.wait()
    state = runner.state
    assert (state.generation, state.failed_stage, state.ready_generation, state.site) == (
        3,
        JobStage.PRE_CACHING,
        3,
        SiteState.NOT_AVAILABLE,
    )
    assert state.reason == "rebuilding after a restart: pre-caching query failed: boom"
    assert JobStore(data_dir / STATE_DB).read() == state

    async def ok(context: JobContext) -> None:
        pass

    restarted = await open_runner(data_dir, {JobStage.LOADING: failing})
    assert await restarted.rebuild(ok, not_current)
    await restarted.wait()
    assert (restarted.state.stage, restarted.state.failed_stage, restarted.state.site) == (
        JobStage.READY,
        None,
        SiteState.AVAILABLE,
    )
    state = await run_job(restarted)  # a later job's failure isn't the rebuild's
    assert (state.generation, state.reason) == (4, "pre-caching query failed: boom")


async def test_rebuild_lock_held(data_dir: Path) -> None:
    """Check that a worker that can't take the job lock, as while another worker rebuilds, rebuilds nothing."""
    JobStore(data_dir / STATE_DB).write(READY)
    runner = await open_runner(data_dir)
    other = JobLock(data_dir / JOB_LOCK)
    assert other.acquire()
    try:
        assert not await runner.rebuild(lambda context: asyncio.sleep(0), not_current)
    finally:
        other.release()
    assert runner.state == JobStore(data_dir / STATE_DB).read() == READY
    assert await runner.rebuild(lambda context: asyncio.sleep(0), not_current)  # it wasn't left busy
    await runner.wait()


async def test_rebuild_cancelled_at_close(data_dir: Path) -> None:
    """Check that closing the runner cancels a rebuild, recording why, and the next start tries again."""
    JobStore(data_dir / STATE_DB).write(READY)
    entered = asyncio.Event()

    runner = await open_runner(data_dir)
    assert await runner.rebuild(endless(entered), not_current)
    async with asyncio.timeout(5):
        await entered.wait()
    await runner.close()
    state = JobStore(data_dir / STATE_DB).read()
    assert (state.failed_stage, state.reason) == (
        JobStage.PRE_CACHING,
        f"{REBUILDING}: {INTERRUPTED_BY_SHUTDOWN}",
    )
    assert not await runner.rebuild(endless(entered), not_current)  # closed
    restarted = await open_runner(data_dir)
    assert await restarted.rebuild(lambda context: asyncio.sleep(0), not_current)
    await restarted.wait()
    assert restarted.state.site == SiteState.AVAILABLE


async def test_rebuild_claim_cancelled(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a rebuild cancelled while it claims the job fails it as a cancelled rebuild, releasing the lock."""
    JobStore(data_dir / STATE_DB).write(READY)
    runner = await open_runner(data_dir)
    entered, release = threading.Event(), threading.Event()
    claim = runner._claim_rebuild

    def blocked(current: Callable[[int], bool]) -> JobState | None:
        entered.set()
        release.wait(timeout=5)
        return claim(current)

    monkeypatch.setattr(runner, "_claim_rebuild", blocked)
    task = asyncio.create_task(runner.rebuild(lambda context: asyncio.sleep(0), not_current))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await until(lambda: runner._work is None, "the runner to be idle")
    state = JobStore(data_dir / STATE_DB).read()
    assert (state.failed_stage, state.reason) == (JobStage.PRE_CACHING, f"{REBUILDING}: {CANCELLED}")
    assert (await run_job(await open_runner(data_dir))).ready_generation == 4


async def test_rebuild_claim_cancelled_usable(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a claim cancelled while it records the served load usable, with no rebuild to run, fails nothing."""
    JobStore(data_dir / STATE_DB).write(with_served(READY, usable=False))
    runner = await open_runner(data_dir)
    entered, release = threading.Event(), threading.Event()

    def current(generation: int) -> bool:
        entered.set()
        return release.wait(WAIT_S)

    task = asyncio.create_task(runner.rebuild(lambda context: asyncio.sleep(0), current))
    assert await asyncio.to_thread(entered.wait, WAIT_S)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await until(lambda: runner._work is None, "the runner to be idle")
    state = runner.state
    assert (state.failed_stage, state.reason, state.site) == (None, None, SiteState.AVAILABLE)
    assert JobStore(data_dir / STATE_DB).read() == state
    assert (await run_job(runner)).ready_generation == 4  # the lock was released


async def test_on_switch_after_rebuild(data_dir: Path) -> None:
    """Check that `on_switch`, which clears the page cache, runs once a rebuild is ready, though the load is the same.

    Also in another server worker, once it reads the state.
    """
    JobStore(data_dir / STATE_DB).write(READY)
    switches: list[str] = []
    runner = await JobRunner.open(make_settings(), on_switch=lambda: switches.append("own"))
    other = await JobRunner.open(make_settings(), on_switch=lambda: switches.append("other"))
    switches.clear()
    assert await runner.rebuild(lambda context: asyncio.sleep(0), not_current)
    await runner.wait()
    other._read_at = -math.inf  # as after `STATE_TTL_S`
    assert (await other.current()).ready_generation == 3
    assert switches == ["own", "other"]


async def test_restart_fails_running_rebuild(data_dir: Path) -> None:
    """Check that a rebuild left running by a previous process is recorded as a rebuild interrupted by a restart."""
    JobStore(data_dir / STATE_DB).write(READY.rebuilding(STARTED))
    state = (await open_runner(data_dir)).state
    assert (state.failed_stage, state.reason, state.site) == (
        JobStage.PRE_CACHING,
        f"{REBUILDING}: {INTERRUPTED_BY_RESTART}",
        SiteState.NOT_AVAILABLE,
    )


@pytest.mark.parametrize(
    ("ready_generation", "reason"),
    [(3, f"{REBUILDING}: {STOPPED_UNRECORDED}"), (2, STOPPED_UNRECORDED), (None, STOPPED_UNRECORDED)],
    ids=["rebuild", "load", "first load"],
)
def test_failed_reason(ready_generation: int | None, reason: str) -> None:
    """Check that a rebuild's failure, and only a rebuild's, says it was the rebuild, however it failed."""
    served = None if ready_generation is None else served_load(ready_generation)
    running = replace(READY, stage=JobStage.PRE_CACHING, finished_at=None, served=served)
    assert running.failed(STOPPED_UNRECORDED).reason == reason


FAILED_REBUILD = replace(READY.rebuilding(STARTED), failed_stage=JobStage.PRE_CACHING, finished_at=STARTED)
"""A rebuild of `READY` that failed; its reason is to be set."""

FAILED_LOAD = JobState(4, JobStage.PRE_CACHING, STARTED, STARTED, JobStage.PRE_CACHING, "x", served=READY.served)
"""The job after `READY`, which failed in its pre-caching stage."""

FAILED_UNUSABLE = replace(FAILED_LOAD, served=FAILED_REBUILD.served)
"""The same after a rebuild of `READY` that failed, so there's nothing to serve."""


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(
            replace(FAILED_REBUILD, reason=f"{REBUILDING}: {INTERRUPTED_BY_SHUTDOWN}"), id="rebuild, shutdown"
        ),
        pytest.param(replace(FAILED_REBUILD, reason=REBUILD_INTERRUPTED_BY_RESTART), id="rebuild, restart"),
        pytest.param(replace(FAILED_REBUILD, reason=f"{REBUILDING}: internal error: OSError"), id="rebuild, error"),
    ],
)
async def test_restart_failed_but_current(data_dir: Path, state: JobState) -> None:
    """Check that a rebuild that failed, but whose output is current, is recorded ready at the next start.

    So a failure after the output was swapped in, e.g. a shutdown during the build's end, doesn't leave the site "not
    available". Nothing is rebuilt.
    """
    JobStore(data_dir / STATE_DB).write(state)
    assert state.generation is not None

    async def pre_caching(context: JobContext) -> None:
        raise AssertionError("not rebuilt")

    runner = await open_runner(data_dir)
    assert runner.state.site == SiteState.NOT_AVAILABLE
    assert not await runner.rebuild(pre_caching, lambda generation: generation == state.generation)
    for stored in runner.state, JobStore(data_dir / STATE_DB).read():
        assert (stored.stage, stored.failed_stage, stored.reason, stored.ready_generation, stored.site) == (
            JobStage.READY,
            None,
            None,
            state.generation,
            SiteState.AVAILABLE,
        )
        assert (stored.generation, stored.started_at) == (state.generation, state.started_at)
    assert (await run_job(runner)).ready_generation == state.generation + 1  # the lock was released


async def test_restart_current_after_failed_load(data_dir: Path) -> None:
    """Check that a load whose rebuild failed is served again once it's current; a later load's failure is kept."""
    JobStore(data_dir / STATE_DB).write(FAILED_UNUSABLE)
    runner = await open_runner(data_dir)
    assert runner.state.site == SiteState.NOT_AVAILABLE
    assert not await runner.rebuild(lambda context: asyncio.sleep(0), lambda generation: generation == 3)
    state = runner.state
    assert (state.site, state.ready_generation) == (SiteState.AVAILABLE, 3)
    assert (state.generation, state.failed_stage, state.reason) == (4, JobStage.PRE_CACHING, "x")
    assert JobStore(data_dir / STATE_DB).read() == state


@pytest.mark.parametrize("state", [FAILED_LOAD, FAILED_UNUSABLE], ids=["served", "rebuild failed before"])
async def test_restart_rebuilds_after_failed_load(data_dir: Path, state: JobState) -> None:
    """Check that a served load that isn't current is rebuilt though a later load failed, and its number isn't reused.

    The rebuild has the served load's record, not the failed one's, and takes the failed job's place as the latest.
    """
    JobStore(data_dir / STATE_DB).write(state)
    contexts: list[JobContext] = []

    async def pre_caching(context: JobContext) -> None:
        contexts.append(context)

    runner = await open_runner(data_dir)
    assert await runner.rebuild(pre_caching, not_current)
    assert runner.state.site == SiteState.LOADING
    await runner.wait()
    [context] = contexts
    assert (context.generation, context.imports, context.prefixes) == (3, list(READY.imports), READY.prefixes)
    rebuilt = runner.state
    assert (rebuilt.generation, rebuilt.stage, rebuilt.site) == (3, JobStage.READY, SiteState.AVAILABLE)
    assert (rebuilt.upload_name, rebuilt.triples, rebuilt.sha256) == ("o.ttl", 5, READY.sha256)
    assert (await run_job(runner)).ready_generation == 5  # load 4 failed


STAGE_SECONDS = {JobStage.UPLOADING: 8.0, JobStage.IMPORTS: 27.0, JobStage.LOADING: 78.0, JobStage.PRE_CACHING: 450.0}
"""How long each stage of a job took, for the tests of stage times."""


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(
            replace(
                READY,
                started_at=datetime.now(UTC) - timedelta(minutes=40),
                stage_seconds=STAGE_SECONDS,
            ).ready(datetime.now(UTC) - timedelta(minutes=30)),
            id="ready 30 min ago",
        ),
        pytest.param(
            replace(
                READY,
                stage_seconds=STAGE_SECONDS,
            )
            .ready(STARTED)
            .rebuilding(STARTED)
            .failed("x"),
            id="rebuild failed after swap-in",
        ),
    ],
)
async def test_rebuild_times(data_dir: Path, state: JobState) -> None:
    """Check that a rebuild's stage times, and so the job's, leave out the time the job sat ready.

    Also for a rebuild that failed after its output was swapped in, which a start records ready
    (`_restart_state`), and a later start's rebuild re-runs.
    """
    JobStore(data_dir / STATE_DB).write(state)
    runner = await open_runner(data_dir)
    if state.failed_stage is not None:
        assert not await runner.rebuild(lambda context: asyncio.sleep(0), lambda generation: True)
        assert runner.state.stage == JobStage.READY
        runner = await open_runner(data_dir)
    assert await runner.rebuild(lambda context: asyncio.sleep(0), not_current)
    await runner.wait()
    rebuilt = runner.state
    assert (rebuilt.stage, rebuilt.failed_stage) == (JobStage.READY, None)
    assert JobStage.READY not in rebuilt.stage_seconds  # neither the time it sat ready, nor any
    assert rebuilt.stage_seconds[JobStage.PRE_CACHING] < 5  # the rebuild's, not the load's
    assert job_elapsed(rebuilt, datetime.now(UTC)) == format_duration(sum(rebuilt.stage_seconds.values()))


async def test_restart_not_rebuilt(data_dir: Path) -> None:
    """Check that a restart doesn't rebuild again a rebuild that a restart interrupted.

    It may have crashed the app, which would crash it again on every start. The site stays "not available", saying why,
    until an upload replaces the ontology.
    """
    JobStore(data_dir / STATE_DB).write(READY.rebuilding(STARTED))

    async def pre_caching(context: JobContext) -> None:
        raise AssertionError("not rebuilt")

    runner = await open_runner(data_dir)
    failed = runner.state
    assert (failed.failed_stage, failed.site) == (JobStage.PRE_CACHING, SiteState.NOT_AVAILABLE)
    assert failed.reason == REBUILD_INTERRUPTED_BY_RESTART
    for _ in range(2):  # nor at the start after
        assert not await runner.rebuild(pre_caching, not_current)
        assert runner.state == JobStore(data_dir / STATE_DB).read() == failed
        runner = await open_runner(data_dir)
    assert (await run_job(runner)).ready_generation == (failed.generation or 0) + 1


async def test_rebuild_check_fails(data_dir: Path) -> None:
    """Check that a failed check of the derived data fails the startup, releasing the lock and the runner."""
    JobStore(data_dir / STATE_DB).write(READY)

    def broken(generation: int) -> bool:
        raise OSError("unreadable")

    runner = await open_runner(data_dir)
    with pytest.raises(OSError, match="unreadable"):
        await runner.rebuild(lambda context: asyncio.sleep(0), broken)
    assert JobStore(data_dir / STATE_DB).read() == READY
    assert (await run_job(runner)).ready_generation == 4


def recording_writes(runner: JobRunner, monkeypatch: pytest.MonkeyPatch, fail: bool = False) -> list[JobState]:
    """Record each state the runner's store is asked to write; if `fail`, fail the writes of progress."""
    writes: list[JobState] = []
    write = runner._store.write

    def recorded(state: JobState) -> None:
        writes.append(state)
        if fail and state.detail is not None:
            raise sqlite3.OperationalError("database is locked")
        write(state)

    monkeypatch.setattr(runner._store, "write", recorded)
    return writes


async def test_progress_rate_limited(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a stage's progress is recorded at most every `PROGRESS_S`, the latest reported, and then cleared.

    Reports that come faster are kept, and the latest recorded once `PROGRESS_S` has passed, so the last isn't lost.
    """
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0.2)
    shown: list[tuple[str | None, float | None]] = []
    runner: JobRunner
    started, waited = 0.0, 0.0

    async def loading(context: JobContext) -> None:
        for number in range(1, 1001):
            context.report(f"step {number}", number / 1000)
        # The latest is recorded once 0.2 s have passed since the job started.
        await until(lambda: runner.state.detail is not None, "the progress to be recorded")
        nonlocal waited
        waited = time.monotonic() - started
        shown.append((runner.state.detail, runner.state.fraction))
        context.report("last")
        await until(lambda: runner.state.detail == "last", "the last progress to be recorded")

    runner = await open_runner(data_dir, {JobStage.LOADING: loading})
    writes = recording_writes(runner, monkeypatch)
    started = time.monotonic()  # before the job starts, so before the time progress is first recorded from
    state = await run_job(runner)
    assert waited >= 0.2  # not recorded at once
    assert shown == [("step 1000", 1.0)]
    assert [(write.detail, write.fraction) for write in writes if write.detail is not None] == [
        ("step 1000", 1.0),
        ("last", None),
    ]
    assert all(write.stage == JobStage.LOADING for write in writes if write.detail is not None)
    assert (state.stage, state.detail, state.fraction) == (JobStage.READY, None, None)


async def test_progress_dropped_at_stage_end(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that progress not yet recorded when its stage ends is dropped, so it can't show under the next stage."""

    async def report_soon(context: JobContext) -> None:
        context.report("soon")
        await asyncio.sleep(0)

    runner = await open_runner(data_dir, {JobStage.IMPORTS: report_soon})
    writes = recording_writes(runner, monkeypatch)
    await run_job(runner)
    assert [write.detail for write in writes] == [None] * len(writes)
    assert runner.state.detail is None


async def test_stage_change_waits_for_progress_write(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a change of stage waits for a progress write still running, so the stored stage never goes back."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
    writing = threading.Event()

    async def imports(context: JobContext) -> None:
        context.report("reading")
        await until(writing.is_set, "the progress write to start")

    runner = await open_runner(data_dir, {JobStage.IMPORTS: imports})
    stored: list[tuple[JobStage | None, str | None]] = []
    write = runner._store.write

    def slow(state: JobState) -> None:
        if state.detail is not None:
            writing.set()
            threading.Event().wait(0.3)  # a slow write, not a wait
        write(state)
        stored.append((state.stage, state.detail))

    monkeypatch.setattr(runner._store, "write", slow)
    await run_job(runner)
    assert stored[:3] == [(JobStage.IMPORTS, None), (JobStage.IMPORTS, "reading"), (JobStage.REASONING, None)]
    assert JobStore(data_dir / STATE_DB).read().stage == JobStage.READY


async def test_late_report_not_recorded(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a report made while "ready" is being stored is dropped, as its write could undo that one."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
    contexts: list[JobContext] = []

    async def keep(context: JobContext) -> None:
        contexts.append(context)

    runner = await open_runner(data_dir, {JobStage.PRE_CACHING: keep})
    loop, reported = asyncio.get_running_loop(), threading.Event()
    late: list[JobState] = []
    write = runner._store.write

    def reporting(state: JobState) -> None:
        if state.detail is not None:
            late.append(state)
            reported.set()
        elif state.stage is JobStage.READY:
            loop.call_soon_threadsafe(contexts[0].report, "late")
            reported.wait(NOT_YET_S)
        write(state)

    monkeypatch.setattr(runner._store, "write", reporting)
    state = await run_job(runner)
    assert late == []
    assert JobStore(data_dir / STATE_DB).read() == state
    assert state.ready_generation == 1


async def test_progress_writes_dont_queue(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that while a progress write runs, only the latest progress waits to be written, so slow writes can't queue.

    The latest is still recorded.
    """
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)

    async def loading(context: JobContext) -> None:
        for number in range(1, 11):
            context.report(f"step {number}")
            await asyncio.sleep(0.02)

    runner = await open_runner(data_dir, {JobStage.LOADING: loading})
    written: list[str] = []
    write = runner._store.write

    def slow(state: JobState) -> None:
        if state.detail is not None:
            threading.Event().wait(0.1)  # a slow write, not a wait
            written.append(state.detail)
        write(state)

    monkeypatch.setattr(runner._store, "write", slow)
    await run_job(runner)
    assert written[0] == "step 1"
    assert written[-1] == "step 10"
    assert len(written) <= 4  # not one a report


async def test_progress_write_fails(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that a failed progress write is logged and skipped, and the job carries on to ready."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)

    runner: JobRunner

    async def loading(context: JobContext) -> None:
        context.report("adding triples", 0.5)
        await until(lambda: runner.state.detail is not None, "the progress to be recorded")

    runner = await open_runner(data_dir, {JobStage.LOADING: loading})
    writes = recording_writes(runner, monkeypatch, fail=True)
    state = await run_job(runner)
    assert [write.detail for write in writes if write.detail is not None] == ["adding triples"]
    assert state.stage == JobStage.READY
    assert JobStore(data_dir / STATE_DB).read().stage == JobStage.READY
    assert "Couldn't record load job 1's progress" in caplog.text


async def test_progress_detail_cut_short(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a detail longer than `MAX_DETAIL_CHARS`, e.g. naming a long IRI, is cut short."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
    details: list[str | None] = []
    runner: JobRunner

    async def imports(context: JobContext) -> None:
        context.report("x" * 1000)
        await until(lambda: runner.state.detail is not None, "the progress to be recorded")
        details.append(runner.state.detail)

    runner = await open_runner(data_dir, {JobStage.IMPORTS: imports})
    await run_job(runner)
    assert details == ["x" * browl.jobs.MAX_DETAIL_CHARS + "…"]


def test_report_without_runner(data_dir: Path) -> None:
    """Check that a context no runner made takes reports, and ignores them."""
    JobContext(1, make_settings()).report("nothing listens")


def test_state_entering_and_failed() -> None:
    """Check that moving on records how long the stage left took, and clears its progress; and a failure likewise."""
    later = STARTED + timedelta(seconds=7)
    state = JobState(1, JobStage.IMPORTS, STARTED, stage_started_at=STARTED, detail="x", fraction=0.5)
    moved = state.entering(JobStage.REASONING, later)
    assert (moved.stage, moved.stage_started_at, moved.detail, moved.fraction) == (
        JobStage.REASONING,
        later,
        None,
        None,
    )
    assert moved.stage_seconds == {JobStage.IMPORTS: 7.0}
    failed = moved.failed("boom")
    assert failed.stage_seconds.keys() == {JobStage.IMPORTS, JobStage.REASONING}
    assert JobState(1, JobStage.IMPORTS, STARTED).entering(JobStage.LOADING, later).stage_seconds == {}  # start unknown
    ready = moved.entering(JobStage.READY, later)
    assert ready.entering(JobStage.PRE_CACHING, later + timedelta(hours=1)).stage_seconds.keys() == {
        JobStage.IMPORTS,
        JobStage.REASONING,
    }  # ready's time isn't recorded, so Publish shows none


def without_hashes(state: JobState) -> JobState:
    """Return the state with no hashes recorded of the served load's files."""
    return replace(state, served=None if state.served is None else replace(state.served, sha256={}))


def served_hashes(state: JobState) -> Mapping[str, str]:
    """Return the hashes of the served load's files; none if none is served."""
    return {} if state.served is None else state.served.sha256


@pytest.mark.parametrize(
    ("state", "hashed"),
    [
        pytest.param(READY, True, id="ready"),
        pytest.param(FAILED_LOAD, True, id="later load failed"),
        pytest.param(replace(READY, generation=4, stage=JobStage.LOADING, finished_at=None), True, id="interrupted"),
        pytest.param(replace(FAILED_LOAD, served=None), False, id="none served"),
        pytest.param(JobState(), False, id="no job"),
    ],
)
async def test_restart_records_hashes_of_served_load(data_dir: Path, state: JobState, hashed: bool) -> None:
    """Check that a restart records the served load's hashes, if it was stored before they were, whatever came after.

    A load whose files are gone gets none.
    """
    store = JobStore(data_dir / STATE_DB)
    if state.generation is not None:
        store.write(without_hashes(state))
    found: dict[str, str] = {}
    hashed_for: list[int | None] = []

    def kept_hashes(directory: Path, kept: ServedLoad) -> ServedLoad:
        assert directory == data_dir
        hashed_for.append(kept.generation)
        return replace(kept, sha256={**kept.sha256, **found})

    runner = await JobRunner.open(make_settings(), kept_hashes=kept_hashes)
    assert served_hashes(runner.state) == {}  # its files are gone
    found["ontology.ttl"] = "1" * 64
    runner = await JobRunner.open(make_settings(), kept_hashes=kept_hashes)
    assert hashed_for == ([3] * 2 if hashed else [])
    assert served_hashes(runner.state) == served_hashes(store.read()) == (found if hashed else {})


async def test_restart_hash_failure(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a failure to record a served load's hashes at startup is logged, and the app starts all the same (S1).

    As with a jobs volume whose directory can't be listed.
    """
    store = JobStore(data_dir / STATE_DB)
    store.write(without_hashes(READY))

    def kept_hashes(directory: Path, kept: ServedLoad) -> ServedLoad:
        raise PermissionError(errno.EACCES, "Permission denied", str(directory))

    with caplog.at_level(logging.ERROR, logger="browl.jobs"):
        runner = await JobRunner.open(make_settings(), kept_hashes=kept_hashes)
    assert runner.state == store.read()
    assert served_hashes(runner.state) == {}
    assert caplog.messages == [f"Couldn't record the SHA-256 of load job {READY.generation}'s files"]


def test_store_migrates_to_connections(tmp_path: Path) -> None:
    """Check that version 16 adds the tables of connected AI assistants, and leaves accounts and tokens as they are."""
    account = ("a@x.org", "a@x.org", "user", "2026-01-01T00:00:00+00:00", "b@x.org")
    token = (7, "d1", "a@x.org", "b@x.org", "read-only", "laptop", "2026-01-02T00:00:00+00:00", None)
    path = state_at_version(tmp_path, 15, "")
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("INSERT INTO account VALUES (?, ?, ?, ?, ?)", account)
        connection.execute("INSERT INTO api_token VALUES (?, ?, ?, ?, ?, ?, ?, ?)", token)
    JobStore(path)
    assert schema_version(path) == len(browl.jobs.MIGRATIONS)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT * FROM account").fetchall() == [account]
        assert connection.execute("SELECT * FROM api_token").fetchall() == [token]
        for table in ("oauth_code", "oauth_connection"):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)

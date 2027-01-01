"""The load job (DESIGN.md §2.4): its stages, its state in a persistent SQLite database, and the runner.

A job starts with `JobRunner.upload`, which the upload handler (`browl.upload`) runs.
"""

import asyncio
import fcntl
import functools
import json
import logging
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Self

import httpx2

from browl.enums import Cancellable, JobStage, Reasoner, SiteState, Work
from browl.jobtypes import ImportResult, StageError, UnregisteredTags
from browl.settings import Settings
from browl.tasks import to_thread_shielded, wait_to_end
from browl.token_labels import number_repeated

logger = logging.getLogger(__name__)

STATE_DB = "state.sqlite3"
"""The persistent database's file name in `DATA_DIR`: job state, and the accounts, sign-outs and API tokens (§2.11)."""

JOB_LOCK = "job.lock"
"""The job lock's file name in `DATA_DIR` (`JobLock`)."""

STATE_TTL_S = 1.0
"""How long a runner serves the job state it last read before reading the database again."""

PROGRESS_S = 2.0
"""The least time between records of a running upload's size or stage's progress (`JobContext.report`), as often as the
status polls."""

MAX_DETAIL_CHARS = 300
"""The longest progress detail, or IRI, recorded; a longer one, e.g. a long import IRI, is cut short."""

INTERRUPTED_BY_RESTART = "interrupted by restart"
REBUILDING = "rebuilding after a restart"
INTERRUPTED_BY_SHUTDOWN = "interrupted by shutdown"
CANCELLED = "canceled"
"""A job's reason when its request's task was canceled, not by an admin (`CANCELLED_BY`)."""
CANCELLED_BY = "canceled by "
"""How the reason of a job an admin canceled starts, followed by their email address, which only admins may see."""
AN_ADMIN = "an admin"
"""Who canceled a job, where that isn't known, as with `AUTH_DISABLED`."""
REBUILD_INTERRUPTED_BY_RESTART = f"{REBUILDING}: {INTERRUPTED_BY_RESTART}"
"""A rebuild's reason when a restart found it running (`_recover`): it may have crashed the app, so isn't retried."""
STOPPED_UNRECORDED = "internal error: the job stopped without recording why"

MAX_REASON_CHARS = 2000
"""The longest failure reason stored and shown to admins; a longer one, e.g. a tool's whole stderr, is cut short."""

MIGRATIONS: list[str] = [
    # Version 1. The job table has at most one row, the latest job.
    """
    CREATE TABLE job (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        generation INTEGER NOT NULL,
        stage TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        failed_stage TEXT,
        reason TEXT,
        ready_generation INTEGER
    );
    """,
    # Version 2: the reasoner the admin chose for the job (A-3), and the file uploaded.
    """
    ALTER TABLE job ADD COLUMN reasoner TEXT NOT NULL DEFAULT 'none';
    ALTER TABLE job ADD COLUMN upload_name TEXT;
    ALTER TABLE job ADD COLUMN upload_syntax TEXT;
    ALTER TABLE job ADD COLUMN upload_bytes INTEGER;
    """,
    # Version 3: the ontology's imports, as a JSON list of `ImportResult`s, and the triples loaded into the default
    # graph (P-8).
    """
    ALTER TABLE job ADD COLUMN imports TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE job ADD COLUMN triples INTEGER;
    """,
    # Version 4: the prefixes the ontology file declares, as a JSON object, for CURIEs (P-11).
    """
    ALTER TABLE job ADD COLUMN prefixes TEXT NOT NULL DEFAULT '{}';
    """,
    # Version 5: the admins added in the UI (§2.11; P-22 creates the table, P-23 manages it), beside the seed list.
    """
    CREATE TABLE admin (
        email TEXT PRIMARY KEY CHECK (email = lower(email)),
        added_at TEXT NOT NULL
    );
    """,
    # Version 6: when each account last signed out, which ends its sessions on every device (§2.11).
    """
    CREATE TABLE sign_out (
        email TEXT PRIMARY KEY CHECK (email = lower(email)),
        signed_out_at TEXT NOT NULL
    );
    """,
    # Version 7: the running stage's progress (P-31): when it started, what it's doing, and how far it has got; and
    # how long each stage that ended took, as a JSON object.
    """
    ALTER TABLE job ADD COLUMN stage_started_at TEXT;
    ALTER TABLE job ADD COLUMN stage_seconds TEXT NOT NULL DEFAULT '{}';
    ALTER TABLE job ADD COLUMN detail TEXT;
    ALTER TABLE job ADD COLUMN fraction REAL;
    """,
    # Version 8: the IRI the running stage is working on, which only admins see (P-31).
    """
    ALTER TABLE job ADD COLUMN detail_iri TEXT;
    """,
    # Version 9 (P-23): each admin's address as added, to show, and who added them; and both tables keyed by the
    # canonical address (`browl.emails.canonical_email`, here in SQL, for stored addresses: lowercase, one `@`), so a
    # Gmail address with dots and one without match. Rows that then coincide are merged: the earliest addition, the
    # latest sign-out. An `added_at` SQLite can't read as a time, e.g. one typed in by hand, becomes the migration's.
    """
    CREATE TABLE admin_new (
        email TEXT PRIMARY KEY CHECK (email = lower(email)),
        display_email TEXT NOT NULL CHECK (display_email = lower(display_email)),
        added_at TEXT NOT NULL,
        added_by TEXT
    );
    INSERT INTO admin_new (email, display_email, added_at)
        SELECT
            CASE WHEN email LIKE '%@gmail.com'
            THEN replace(substr(email, 1, instr(email, '@') - 1), '.', '') || substr(email, instr(email, '@'))
            ELSE email END,
            min(email),
            coalesce(
                min(strftime('%Y-%m-%dT%H:%M:%f+00:00', added_at)), strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
            )
        FROM admin GROUP BY 1;
    DROP TABLE admin;
    ALTER TABLE admin_new RENAME TO admin;
    CREATE TABLE sign_out_new (
        email TEXT PRIMARY KEY CHECK (email = lower(email)),
        signed_out_at TEXT NOT NULL
    );
    INSERT INTO sign_out_new
        SELECT
            CASE WHEN email LIKE '%@gmail.com'
            THEN replace(substr(email, 1, instr(email, '@') - 1), '.', '') || substr(email, instr(email, '@'))
            ELSE email END,
            max(signed_out_at)
        FROM sign_out GROUP BY 1;
    DROP TABLE sign_out;
    ALTER TABLE sign_out_new RENAME TO sign_out;
    """,
    # Version 10 (P-33): the JSON API's tokens, each by its SHA-256 digest, never the token itself.
    """
    CREATE TABLE api_token (
        id INTEGER PRIMARY KEY,
        digest TEXT NOT NULL UNIQUE,
        owner TEXT NOT NULL CHECK (owner = lower(owner)),
        label TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_used_at TEXT
    );
    CREATE INDEX api_token_owner ON api_token (owner);
    """,
    # Version 11 (P-51): the IRIs the job's files declare annotation properties, as uploaded, as a JSON list; NULL if
    # not recorded.
    """
    ALTER TABLE job ADD COLUMN declared_annotation_properties TEXT;
    """,
    # Version 12 (P-61): the SHA-256 of each file the job kept to download, as a JSON object, and whether a gzipped
    # upload is one gzip member; '{}' and 0 until recorded. Startup records a served older load's (`_recover`).
    """
    ALTER TABLE job ADD COLUMN sha256 TEXT NOT NULL DEFAULT '{}';
    ALTER TABLE job ADD COLUMN single_gzip_member INTEGER NOT NULL DEFAULT 0;
    """,
    # Version 13 (P-72): users who aren't admins, in one table with those who are, each with a role; and who issued each
    # API token, and its type. Tokens from before stay read/write, and were each made by their owner; startup corrects
    # those whose owner isn't an admin (`browl.accounts.AccountStore.settle_tokens`). A service token has no owner.
    # Labels are now unique, so repeated ones are numbered (`number_repeated`, which `JobStore` gives SQLite); the
    # service tokens' need an index of their own, as SQLite takes NULL owners as distinct. A revoked token's number is
    # never used again (AUTOINCREMENT), so a page from before can't revoke another token by it.
    """
    CREATE TABLE account (
        email TEXT PRIMARY KEY CHECK (email = lower(email)),
        display_email TEXT NOT NULL CHECK (display_email = lower(display_email)),
        role TEXT NOT NULL CHECK (role IN ('user', 'admin')),
        added_at TEXT NOT NULL,
        added_by TEXT
    );
    INSERT INTO account (email, display_email, role, added_at, added_by)
        SELECT email, display_email, 'admin', added_at, added_by FROM admin;
    DROP TABLE admin;
    CREATE TABLE api_token_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        digest TEXT NOT NULL UNIQUE,
        owner TEXT CHECK (owner = lower(owner)),
        issuer TEXT NOT NULL CHECK (issuer = lower(issuer)),
        type TEXT NOT NULL CHECK (type IN ('read-only', 'read-write')),
        label TEXT NOT NULL CHECK (label != ''),
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        CHECK (owner IS NOT NULL OR type = 'read-only')
    );
    INSERT INTO api_token_new (id, digest, owner, issuer, type, label, created_at, last_used_at)
        SELECT old.id, digest, owner, owner, 'read-write', coalesce(renamed.value, label), created_at, last_used_at
        FROM api_token AS old LEFT JOIN json_each(
            (SELECT number_repeated(json_group_array(json_array(id, owner, label))) FROM api_token)
        ) AS renamed ON CAST(renamed.key AS INTEGER) = old.id;
    DROP TABLE api_token;
    ALTER TABLE api_token_new RENAME TO api_token;
    CREATE UNIQUE INDEX api_token_owner_label ON api_token (owner, label);
    CREATE UNIQUE INDEX api_token_service_label ON api_token (label) WHERE owner IS NULL;
    """,
    # Version 14 (P-86): the served load's record, apart from the latest job's, which a new job replaces; whether the
    # admin let the job stop the serving of the load before it; and the highest generation used, as a rebuild of the
    # served load may follow a failed newer one. Where the latest job wasn't the ready load's, that load's record is
    # lost, so nothing is served, as the release before did after a failed load; an upload is needed.
    """
    CREATE TABLE served (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        generation INTEGER NOT NULL,
        started_at TEXT NOT NULL,
        ready_at TEXT NOT NULL,
        usable INTEGER NOT NULL,
        reasoner TEXT NOT NULL,
        upload_name TEXT,
        upload_syntax TEXT,
        upload_bytes INTEGER,
        imports TEXT NOT NULL,
        triples INTEGER,
        prefixes TEXT NOT NULL,
        stage_seconds TEXT NOT NULL,
        declared_annotation_properties TEXT,
        sha256 TEXT NOT NULL,
        single_gzip_member INTEGER NOT NULL
    );
    INSERT INTO served
        SELECT
            1, generation, started_at, coalesce(finished_at, started_at),
            finished_at IS NOT NULL AND failed_stage IS NULL,
            reasoner, upload_name, upload_syntax, upload_bytes, imports, triples, prefixes, stage_seconds,
            declared_annotation_properties, sha256, single_gzip_member
        FROM job WHERE generation = ready_generation;
    ALTER TABLE job DROP COLUMN ready_generation;
    ALTER TABLE job ADD COLUMN stop_serving INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE job ADD COLUMN last_generation INTEGER;
    UPDATE job SET last_generation = generation;
    """,
    # Version 15 (#393): the files' language tags whose language isn't registered, as a JSON list of
    # `UnregisteredTags`; '[]' for a load from before they were checked.
    """
    ALTER TABLE job ADD COLUMN unregistered_tags TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE served ADD COLUMN unregistered_tags TEXT NOT NULL DEFAULT '[]';
    """,
    # Version 16 (P-92): the AI assistants connected by signing in, and the authorization codes that they haven't
    # exchanged for tokens yet (`browl.connections`). Codes and tokens are kept only as SHA-256 digests.
    """
    CREATE TABLE oauth_code (
        digest TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        client_id TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        code_challenge TEXT NOT NULL,
        resource TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );
    CREATE TABLE oauth_connection (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner TEXT NOT NULL,
        client_id TEXT NOT NULL,
        resource TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_used_at TEXT NOT NULL,
        code_digest TEXT NOT NULL UNIQUE,
        access_digest TEXT NOT NULL UNIQUE,
        access_expires_at TEXT NOT NULL,
        family_digest TEXT NOT NULL UNIQUE,
        refresh_digest TEXT NOT NULL,
        retry_digest TEXT
    );
    CREATE INDEX oauth_connection_owner ON oauth_connection (owner);
    """,
]
"""The persistent database's schema migrations: entry n migrates from version n to n + 1."""


def _records_json(records: tuple[ImportResult | UnregisteredTags, ...]) -> str:
    return json.dumps([vars(record) for record in records])


def _imports_from_json(text: str) -> tuple[ImportResult, ...]:
    return tuple(ImportResult(**result) for result in json.loads(text))


def _tags_from_json(text: str) -> tuple[UnregisteredTags, ...]:
    return tuple(UnregisteredTags(**found) for found in json.loads(text))


BACKGROUND_STAGES = (JobStage.IMPORTS, JobStage.REASONING, JobStage.LOADING, JobStage.PRE_CACHING)
"""The stages that run as registered functions, after the upload and before ready."""


@dataclass(frozen=True, kw_only=True)
class LoadRecord:
    """What's recorded of a load both while its job is the latest and while it's served.

    A field added here goes from the job's state to the served load's record, and back for a rebuild (`_shared`).

    Attributes:
        reasoner: The reasoner chosen for it.
        upload_name: The name of the file uploaded for it, as the admin's browser gave it; None if it had none.
        upload_syntax: The file's syntax, e.g. "RDF/XML".
        upload_bytes: The file's size, or while uploading or after a failed upload, how much had arrived.
        imports: The ontology's imports, direct and indirect, once the imports stage has listed them.
        triples: How many triples the store's default graph holds, once loaded: the ontology without its imports.
        prefixes: The prefixes the ontology file declares, name → namespace, once the loading stage has read them.
        stage_seconds: How long each stage that ended took, in seconds, the stage the job failed in included.
        declared_annotation_properties: The IRIs the upload and its imports declare annotation properties, as
            uploaded, once the imports stage has listed them (`JobContext.declared_annotation_properties`).
        sha256: The SHA-256 of each file it kept to download, by name (`JobContext.sha256`); empty until recorded.
        single_gzip_member: Whether the upload is gzipped as one member (`JobContext.single_gzip_member`); False until
            recorded, as with `sha256`.
        unregistered_tags: The language tags to warn admins about, in the upload and each import that has any.
    """

    reasoner: Reasoner = Reasoner.NONE
    upload_name: str | None = None
    upload_syntax: str | None = None
    upload_bytes: int | None = None
    imports: tuple[ImportResult, ...] = ()
    triples: int | None = None
    prefixes: Mapping[str, str] = field(default_factory=dict)
    stage_seconds: Mapping[JobStage, float] = field(default_factory=dict)
    declared_annotation_properties: frozenset[str] | None = None
    sha256: Mapping[str, str] = field(default_factory=dict)
    single_gzip_member: bool = False
    unregistered_tags: tuple[UnregisteredTags, ...] = ()


@dataclass(frozen=True)
class ServedLoad(LoadRecord):
    """The record of the load whose ontology the site serves, kept apart from the latest job's (`JobState.served`).

    Attributes:
        generation: The load's generation number.
        started_at: When its job started.
        ready_at: When it was ready, or its rebuild after a restart was.
        usable: Whether its derived database is current; False from the start of its rebuild (`JobRunner.rebuild`)
            until that succeeds, when the site can't serve it.
    """

    generation: int
    started_at: datetime
    ready_at: datetime
    usable: bool = True

    @property
    def version(self) -> tuple[int, datetime]:
        """Return what tells what's served from what was before: it changes with each load, and with a rebuild."""
        return self.generation, self.ready_at

    @property
    def job(self) -> "JobState":
        """Return the state its job ended in, to show it by, whatever the latest job is.

        With no stage's time, as in a load stored before they were recorded, it has only its start and end.
        """
        return JobState(
            stage=JobStage.READY,
            finished_at=self.ready_at,
            stage_started_at=self.ready_at if self.stage_seconds else None,
            served=self,
            **_shared(self),
        )


@dataclass(frozen=True)
class JobState(LoadRecord):
    """The state of the latest load job, and the load that's served. `LoadRecord`'s attributes are the job's.

    Attributes:
        generation: The latest job's generation number; None if no job has run.
        stage: The latest job's current stage, or the stage it failed in or reached.
        started_at: When the latest job started.
        finished_at: When it finished, reaching ready or failing; None while it runs.
        failed_stage: The stage it failed in; None unless it failed.
        reason: Why it failed.
        stage_started_at: When the current stage started; None in a state stored before it was recorded.
        detail: What the running stage is doing, e.g. "Checking for unsatisfiable classes"; None if it hasn't said.
        fraction: How far it has got, from 0 to 1; None if it can't tell.
        detail_iri: The IRI it's working on, e.g. the import being fetched, which only the admin status shows, as the
            "loading" page is public; None if none.
        stop_serving: Whether the admin let the site stop serving the current ontology during this load, to make room:
            it's then retired as the loading stage starts (`JobRunner._run`).
        last_generation: The highest generation a job has had; None in a state no job has started from.
        served: The load that's served, whatever became of the latest job; None if none is.
    """

    generation: int | None = None
    stage: JobStage | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    failed_stage: JobStage | None = None
    reason: str | None = None
    stage_started_at: datetime | None = None
    detail: str | None = None
    fraction: float | None = None
    detail_iri: str | None = None
    stop_serving: bool = False
    last_generation: int | None = None
    served: ServedLoad | None = None

    @property
    def ready_generation(self) -> int | None:
        """Return the served load's generation; None if none is served."""
        return None if self.served is None else self.served.generation

    @property
    def next_generation(self) -> int:
        """Return the next job's generation number, which no job has had."""
        return max(self.generation or 0, self.last_generation or 0) + 1

    @property
    def kept_generations(self) -> frozenset[int]:
        """Return the generations whose stores, files and derived data are needed: the served one, and a running job's.

        Whatever else is on the volumes can be deleted, by whoever holds the job lock.
        """
        needed = {self.ready_generation, self.generation if self.running else None}
        return frozenset(generation for generation in needed if generation is not None)

    @property
    def dropped_imports(self) -> list[ImportResult]:
        """Return the imports that couldn't be fetched or weren't allowed."""
        return [result for result in self.imports if result.dropped]

    @property
    def running(self) -> bool:
        """Whether a job is running."""
        return self.started_at is not None and self.finished_at is None

    @property
    def is_rebuild(self) -> bool:
        """Whether the running job is a rebuild of the served load's derived data (`JobRunner.rebuild`)."""
        return self.running and self.generation == self.ready_generation

    @property
    def kind(self) -> Cancellable:
        """What a cancel of the running job cancels: a load, or a rebuild."""
        return Cancellable.REBUILD if self.is_rebuild else Cancellable.LOAD

    @property
    def cancelled(self) -> bool:
        """Whether an admin canceled the job (`JobRunner.cancel`)."""
        return self.reason is not None and self.reason.removeprefix(f"{REBUILDING}: ").startswith(CANCELLED_BY)

    @property
    def site(self) -> SiteState:
        """Return what the site serves: the served load whenever it's usable, whatever the latest job does."""
        if self.served is not None and self.served.usable:
            return SiteState.AVAILABLE
        return SiteState.LOADING if self.running else SiteState.NOT_AVAILABLE

    def failed(self, reason: str) -> Self:
        """Return this state with the running job failed in its current stage.

        A rebuild's reason (`JobRunner.rebuild`, a job running under the served generation) starts with `REBUILDING`,
        however it failed. A reason longer than `MAX_REASON_CHARS` is cut short.
        """
        if self.is_rebuild:
            reason = f"{REBUILDING}: {reason}"
        if len(reason) > MAX_REASON_CHARS:
            reason = f"{reason[:MAX_REASON_CHARS]}… (cut short; the app's log has it all)"
        now = _now()
        return replace(self._timed(now), failed_stage=self.stage, reason=reason, finished_at=now)

    def entering(self, stage: JobStage, now: datetime) -> Self:
        """Return this state with the job moved on to a stage, recording how long the one it leaves took."""
        return replace(self._timed(now), stage=stage, stage_started_at=now)

    def ready(self, now: datetime) -> Self:
        """Return this state with the job ready, and its load served in place of any other."""
        ended = replace(self.entering(JobStage.READY, now), finished_at=now, failed_stage=None, reason=None)
        return replace(ended, served=ServedLoad(ready_at=now, **_shared(ended)))

    def rebuilding(self, now: datetime) -> "JobState":
        """Return the state of a job that rebuilds the served load's derived data, which can't be served meanwhile."""
        assert self.served is not None
        return JobState(
            stage=JobStage.PRE_CACHING,
            stage_started_at=now,
            last_generation=self.next_generation - 1,
            served=replace(self.served, usable=False),
            **_shared(self.served),
        )

    def _timed(self, now: datetime) -> Self:
        """Return this state with the current stage's time recorded, and its progress cleared.

        A stage's time ends when the job did, if it has: a restart records ready a rebuild that failed after its file
        was in place (`_restart_state`). Ready's time isn't recorded: it has no work to time.
        """
        seconds = dict(self.stage_seconds)
        if self.stage not in (None, JobStage.READY) and self.stage_started_at is not None:
            end = now if self.finished_at is None else min(now, self.finished_at)
            seconds[self.stage] = max(0.0, (end - self.stage_started_at).total_seconds())
        return replace(self, stage_seconds=seconds, detail=None, fraction=None, detail_iri=None)


_SHARED = tuple({each.name for each in fields(ServedLoad)} & {each.name for each in fields(JobState)})
"""The names of the fields a served load's record and its job's state share: `LoadRecord`'s, and the generation and the
start time, which only a job's state can lack."""


def _shared(record: JobState | ServedLoad) -> dict[str, Any]:
    """Return the fields that a job's state and its served load's record share, to make one from the other."""
    return {name: getattr(record, name) for name in _SHARED}


_AS_IS: tuple[Callable[[Any], Any], Callable[[Any], Any]] = (lambda value: value, lambda value: value)
_TIME = (datetime.isoformat, datetime.fromisoformat)
_FLAG = (int, bool)
_JSON = (json.dumps, json.loads)
_CODECS: dict[str, tuple[Callable[[Any], Any], Callable[[Any], Any]]] = {
    "stage": (str, JobStage),
    "started_at": _TIME,
    "finished_at": _TIME,
    "failed_stage": (str, JobStage),
    "reasoner": (str, Reasoner),
    "imports": (_records_json, _imports_from_json),
    "unregistered_tags": (_records_json, _tags_from_json),
    "prefixes": _JSON,
    "stage_started_at": _TIME,
    "stage_seconds": (json.dumps, lambda text: {JobStage(stage): time for stage, time in json.loads(text).items()}),
    "declared_annotation_properties": (lambda iris: json.dumps(sorted(iris)), lambda text: frozenset(json.loads(text))),
    "sha256": _JSON,
    "single_gzip_member": _FLAG,
    "stop_serving": _FLAG,
    "ready_at": _TIME,
    "usable": _FLAG,
}
"""How a field of `JobState` or `ServedLoad` is stored in the column of its name, and read back, unless it's None; as
it is if it isn't here."""

_JOB_COLUMNS = tuple(each.name for each in fields(JobState) if each.name != "served")
"""The `job` table's columns but its id, `JobState`'s fields: the served load has a table of its own."""

_SERVED_COLUMNS = tuple(each.name for each in fields(ServedLoad))
"""The `served` table's columns but its id, `ServedLoad`'s fields."""


def _read_row(connection: sqlite3.Connection, table: str, columns: Sequence[str]) -> dict[str, Any] | None:
    """Return the fields a table's one row holds, by name; None if it has no row."""
    row = connection.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchone()
    if row is None:
        return None
    return {
        name: None if value is None else _CODECS.get(name, _AS_IS)[1](value)
        for name, value in zip(columns, row, strict=True)
    }


def _write_row(
    connection: sqlite3.Connection, table: str, columns: Sequence[str], record: JobState | ServedLoad
) -> None:
    """Store a record as a table's one row, replacing any."""
    values = [getattr(record, name) for name in columns]
    connection.execute(
        f"INSERT OR REPLACE INTO {table} (id, {', '.join(columns)}) VALUES (1{', ?' * len(columns)})",
        [
            None if value is None else _CODECS.get(name, _AS_IS)[0](value)
            for name, value in zip(columns, values, strict=True)
        ],
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _cut_short(text: str) -> str:
    return f"{text[:MAX_DETAIL_CHARS]}…" if len(text) > MAX_DETAIL_CHARS else text


class JobStore:
    """The persistent SQLite database that holds the job state.

    Each call opens its own connection, so calls can run on any thread, and in any server worker.

    Args:
        path: The database file, created if missing; its schema is migrated to the latest version.

    Raises:
        RuntimeError: The database's schema is newer than this version of browl knows.
    """

    def __init__(self, path: Path) -> None:
        """Open the database, creating or migrating it as needed."""
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def _connect(self) -> closing[sqlite3.Connection]:
        # Autocommit: each statement is its own transaction, and scripts manage theirs.
        return closing(sqlite3.connect(self.path, isolation_level=None))

    @contextmanager
    def _transaction(self, begin: str) -> Iterator[sqlite3.Connection]:
        """Yield a connection in a transaction, begun as given, so the job's row and the served load's agree."""
        with self._connect() as connection:
            connection.execute(begin)
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise

    def _migrate(self) -> None:
        with self._connect() as connection:
            connection.create_function("number_repeated", 1, number_repeated)  # for version 13
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise RuntimeError(
                    f"{self.path} has schema version {version}; this browl knows up to {len(MIGRATIONS)}"
                )
            for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
                logger.info("Migrating %s to schema version %d", self.path, number)
                try:
                    connection.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
                except sqlite3.Error:
                    if connection.in_transaction:
                        connection.rollback()
                    raise

    def read(self) -> JobState:
        """Return the stored job state; the empty state if no job has run."""
        with self._transaction("BEGIN") as connection:
            return self._read(connection)

    def write(self, state: JobState) -> None:
        """Store the job state, the served load's record included, replacing the previous one, in one transaction.

        Raises:
            ValueError: The state has no job.
        """
        with self._transaction("BEGIN IMMEDIATE") as connection:
            self._write(connection, state)

    def claim(
        self,
        started_at: datetime,
        reasoner: Reasoner = Reasoner.NONE,
        upload_name: str | None = None,
        upload_syntax: str | None = None,
        stop_serving: bool = False,
    ) -> JobState:
        """Record the start of the next job, in the uploading stage, in one transaction, and return its state.

        The caller holds the job lock (`JobLock`), so a job still recorded as running belongs to a process that
        stopped without recording its end; it's replaced. The load served stays so.
        """
        with self._transaction("BEGIN IMMEDIATE") as connection:  # the write lock first, so no other writer intervenes
            previous = self._read(connection)
            if previous.running:
                logger.warning("Load job %d was left running by a process that stopped", previous.generation)
            state = JobState(
                generation=previous.next_generation,
                stage=JobStage.UPLOADING,
                started_at=started_at,
                reasoner=reasoner,
                upload_name=upload_name,
                upload_syntax=upload_syntax,
                stage_started_at=started_at,
                stop_serving=stop_serving,
                last_generation=previous.next_generation,
                served=previous.served,
            )
            self._write(connection, state)
        return state

    @staticmethod
    def _read(connection: sqlite3.Connection) -> JobState:
        job = _read_row(connection, "job", _JOB_COLUMNS)
        served = _read_row(connection, "served", _SERVED_COLUMNS)
        return JobState(**job or {}, served=None if served is None else ServedLoad(**served))

    @staticmethod
    def _write(connection: sqlite3.Connection, state: JobState) -> None:
        if state.generation is None or state.stage is None or state.started_at is None:
            raise ValueError("a stored job state needs a generation, stage and start time")
        _write_row(connection, "job", _JOB_COLUMNS, state)
        if state.served is None:
            connection.execute("DELETE FROM served")
        else:
            _write_row(connection, "served", _SERVED_COLUMNS, state.served)


class JobLock:
    """The job lock: an exclusive `flock` on a file, which the process running a job holds until it's done with it.

    That's once the job's end is stored and what no load needs any more is deleted (`RemoveUnserved`).

    The operating system releases it when the process ends, however it ends, so a job recorded as running while
    nobody holds the lock was interrupted. It works between processes on one host, as the server workers are.

    Args:
        path: The lock file, created if missing.
    """

    def __init__(self, path: Path) -> None:
        """Make the lock, not yet held."""
        self.path = path
        self._file: IO[bytes] | None = None

    def acquire(self) -> bool:
        """Take the lock if no one holds it, without waiting; return whether it was taken."""
        file = self.path.open("ab")
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.close()
            return False
        self._file = file
        return True

    def release(self) -> None:
        """Release the lock, if held."""
        if self._file is not None:
            self._file.close()  # which releases the flock
            self._file = None


@dataclass
class JobContext:
    """What a job's stage functions get.

    Attributes:
        generation: The job's generation number: a new one, but for a rebuild, which has the served load's.
        settings: The app's settings.
        reasoner: The reasoner the admin chose.
        upload: The uploaded file, its suffix naming its format (`browl.upload.FORMATS`); None until it's stored.
        upload_bytes: How much of the file has arrived.
        converted: An OWL Functional Syntax upload converted to Turtle by the imports stage, which stands in for it
            from then on; None for any other upload.
        reasoned: The reasoned ontology the reasoning stage made; None if it made none.
        catalog: The catalog that maps each import in the closure to a local file, written by the imports stage.
        imports: The imports, direct and indirect, listed by the imports stage.
        import_files: The RDF file to load for each import that was fetched, by its IRI.
        triples: How many triples the store's default graph holds, once loaded.
        prefixes: The prefixes the ontology file declares (`browl.loading.read_upload_prefixes`), read by the loading
            stage.
        started_at: When the job started.
        triple_counts: How many triples an RDF file holds, by its path, where the imports stage counted them.
        declared_annotation_properties: The IRIs the upload and its imports declare annotation properties, as uploaded,
            before a reasoning run declares every entity, listed by the imports stage; None if it hasn't run, or they're
            too many (`browl.ofn.MAX_DECLARED`). The entities hook marks the others undeclared (U-55).
        sha256: The SHA-256 of each file kept to download, in hex, by its name in the generation's directory: the upload
            (hashed as it's stored), `converted.ttl` and `reasoned.ttl` (once written); a gzipped upload's decompressed
            content under its name without `.gz`.
        single_gzip_member: Whether the upload is gzipped as one gzip member with no padding after it, which HTTP
            clients decode whole, so its download may be sent as stored with `Content-Encoding: gzip`.
        unregistered_tags: The language tags to warn admins about, found by the imports stage.
        on_progress: Records the running stage's progress (`report`); the job runner sets it.
    """

    generation: int
    settings: Settings
    reasoner: Reasoner = Reasoner.NONE
    upload: Path | None = None
    upload_bytes: int | None = None
    converted: Path | None = None
    reasoned: Path | None = None
    catalog: Path | None = None
    imports: list[ImportResult] = field(default_factory=list)
    import_files: dict[str, Path] = field(default_factory=dict)
    triples: int | None = None
    prefixes: dict[str, str] = field(default_factory=dict)
    started_at: datetime = field(default_factory=_now)
    triple_counts: dict[Path, int] = field(default_factory=dict)
    declared_annotation_properties: frozenset[str] | None = None
    sha256: dict[str, str] = field(default_factory=dict)
    single_gzip_member: bool = False
    unregistered_tags: list[UnregisteredTags] = field(default_factory=list)
    on_progress: Callable[[str, float | None, str | None], None] | None = field(default=None, repr=False)

    def report(self, detail: str, fraction: float | None = None, iri: str | None = None) -> None:
        """Say what the running stage is doing, how far it has got, from 0 to 1, if it can tell, and on what IRI.

        The detail is public, as the "loading" page shows it; an IRI it works on, e.g. an import's, which may name an
        intranet host or carry a token, goes in `iri`, which only the admin status shows.

        Call it as often as is handy, e.g. per line of a tool's output: the runner records the latest at most every
        `PROGRESS_S`, and a failed record doesn't fail the job.
        """
        if self.on_progress is not None:
            self.on_progress(detail, fraction, iri)

    @property
    def ontology(self) -> Path | None:
        """Return the ontology to serve: the reasoned one if reasoning ran, else the upload, converted if it's OFN."""
        return self.reasoned or self.converted or self.upload


StageFunction = Callable[[JobContext], Awaitable[None]]
"""A stage's work. It runs on the event loop, so it runs blocking work in a thread or subprocess."""

ReadyFunction = Callable[[JobContext], Awaitable[None]]
"""Work after a job is recorded ready, while the job lock is still held, e.g. starting the usage table's build. Its
failure is logged; the job stays ready."""

RemoveUnserved = Callable[[JobState, bool], Awaitable[None]]
"""Deletes the stores, files and derived data of every generation but the job state's `kept_generations`, given whether
requests in progress may still read one of them, which it then waits for (`browl.generations.Generations`).

It's run under the job lock, after the job state is recorded, wherever a generation may have become unneeded: at
startup; as a job starts, before its loading stage if it takes the served load down, once it's ready, and when it
fails. So one interrupted part-way is completed by the next. A failure is logged."""

KeptHashes = Callable[[Path, ServedLoad], ServedLoad]
"""Returns the served load's record with what it lacks of the SHA-256 of each file the load kept to download recorded
(`JobContext.sha256`, and `JobContext.single_gzip_member` with the upload's), given `DATA_DIR` and the record
(`browl.download.kept_hashes`)."""


class JobRunningError(RuntimeError):
    """A job was started while another one holds the job lock."""


class JobFinishingError(JobRunningError):
    """A job was started while the last one, though it has ended, still holds the job lock. Admins see the message."""

    def __init__(self, work: Work) -> None:
        """Make the error, given what the lock is held for."""
        super().__init__(f"browl is still {work}; try again shortly")


class JobCancelledError(Exception):
    """An upload's job was canceled by an admin while the file arrived. Admins see the message, the job's reason."""


class NotCancelledError(Exception):
    """A job or build wasn't canceled, as it isn't what the admin was asked about. Admins see the message."""


@asynccontextmanager
async def time_limit(seconds: float, reason: str) -> AsyncIterator[None]:
    """Fail the stage if the block takes longer than `seconds`, with a reason that says what did (A-6).

    `browl.process.time_limit_reason` words it. Other timeouts get a generic reason (see `_reason`).

    Raises:
        StageError: The block took too long.
    """
    timeout = asyncio.timeout(seconds)
    try:
        async with timeout:
            yield
    except TimeoutError as error:
        if not timeout.expired():
            raise
        raise StageError(reason) from error


def _reason(error: BaseException) -> str:
    if isinstance(error, StageError):
        return str(error)
    if isinstance(error, httpx2.TimeoutException):
        return _http_timeout_reason(error)
    if isinstance(error, TimeoutError):
        return f"timed out: {error}" if str(error) else "timed out; the app's log shows where"
    name = f"internal error: {type(error).__name__}"
    return f"{name}: {error}" if str(error) else name


def _http_timeout_reason(error: httpx2.TimeoutException) -> str:
    try:
        request = error.request
    except RuntimeError:  # not set
        return f"HTTP request timed out ({type(error).__name__})"
    url = request.url.copy_with(userinfo=b"", query=None)
    phase = type(error).__name__.removesuffix("Timeout").lower()  # connect, read, write or pool
    limit = request.extensions.get("timeout", {}).get(phase)
    after = "" if limit is None else f" after {limit:g} s"
    return f"HTTP request {request.method} {url} timed out{after} ({type(error).__name__})"


class JobRunner:
    """Run one load job at a time, recording its state in a `JobStore`, the state's source of truth.

    Make one with `open`, which marks failed a job that a stopped process left running. Each server worker has a
    runner; a job runs in the worker that started it, which holds the `JobLock` until the job's end is stored and what
    no load needs any more is deleted.

    Args:
        store: The persistent database.
        lock: The job lock.
        settings: The app's settings, given to the stage functions.
        state: The state read from the store.
        stages: Stage functions for the background stages; more can be registered later.
        on_ready: Run after each job is recorded ready, before the job lock is released.
        on_switch: Called when this runner first sees that what's served has changed (`ServedLoad.version`), whichever
            server worker changed it.
        remove_unserved: Deletes what's no longer needed (`RemoveUnserved`); nothing is if not given.
    """

    def __init__(
        self,
        store: JobStore,
        lock: JobLock,
        settings: Settings,
        state: JobState,
        stages: Mapping[JobStage, StageFunction] | None = None,
        on_ready: ReadyFunction | None = None,
        on_switch: Callable[[], None] | None = None,
        remove_unserved: RemoveUnserved | None = None,
    ) -> None:
        """Make a runner with no job running."""
        self._on_ready = on_ready
        self._on_switch = on_switch
        self._remove_unserved = remove_unserved
        self._store = store
        self._lock = lock
        self._settings = settings
        self._stages: dict[JobStage, StageFunction] = {}
        for stage, function in (stages or {}).items():
            self.register(stage, function)
        self._work: Work | None = None  # set before a job is claimed, until its end releases the job lock
        self._closing = False
        self._task: asyncio.Task[None] | None = None  # the latest job's stages after its upload
        self._uploading: asyncio.Timeout | None = None  # the uploading stage's scope, which `cancel` expires
        self._cancelled: str | None = None  # the running job's reason once an admin has canceled it, until it's over
        self._writes: set[asyncio.Task[None]] = set()
        self._unstored: JobState | None = None  # the end of this runner's last job, if it couldn't be stored
        self._progress_write: asyncio.Future[None] | None = None  # the last progress write
        self._progress_pending: JobState | None = None  # the state the last write stores, until it starts
        self._progress_at = 0.0  # when progress was last recorded
        self._progress: tuple[str, float | None, str | None] | None = None  # reported, not yet recorded
        self._progress_flush: asyncio.TimerHandle | None = None  # when it will be
        self._recording = False  # whether a stage or "ready" is being stored, so the last stage's reports are too late
        self._refreshing = asyncio.Lock()
        self._changes = 0
        self._state = state
        self._set(state)

    @classmethod
    async def open(
        cls,
        settings: Settings,
        stages: Mapping[JobStage, StageFunction] | None = None,
        on_ready: ReadyFunction | None = None,
        kept_hashes: KeptHashes | None = None,
        on_switch: Callable[[], None] | None = None,
        remove_unserved: RemoveUnserved | None = None,
    ) -> Self:
        """Open the persistent database and job lock in `DATA_DIR`, mark failed an interrupted job, and return a runner.

        A job recorded as running is interrupted unless another process holds the job lock, as another server
        worker running it would. `kept_hashes` records the hashes of a load stored before they were (`_recover`).
        What an interrupted job, or an interrupted removal, left behind is then deleted (`remove_unserved`).

        Raises:
            RuntimeError: The database's schema is newer than this version of browl knows.
        """
        store = await asyncio.to_thread(JobStore, settings.data_dir / STATE_DB)
        lock = JobLock(settings.data_dir / JOB_LOCK)
        state = await asyncio.to_thread(_recover, store, lock, settings.data_dir, kept_hashes)
        runner = cls(store, lock, settings, state, stages, on_ready, on_switch, remove_unserved)
        await runner._remove_leftovers()
        return runner

    async def _remove_leftovers(self) -> None:
        """At startup, delete what no load needs, unless another process holds the job lock, or no job has ever run.

        A job state that has never had a job may be a new one beside volumes kept from another, so they're left until
        it has.
        """
        if not self._lock.acquire():
            return
        try:
            self._set(await asyncio.to_thread(self._store.read))
            if self._state.generation is not None and not self._state.running:
                await self._clean_up()
        finally:
            self._lock.release()

    @property
    def state(self) -> JobState:
        """Return the job state as this runner last read or changed it, without reading the database."""
        return self._state

    @property
    def finishing(self) -> Work | None:
        """Return what this runner still does under the job lock after its job's end, refusing uploads; None if nothing.

        It's of this server worker's job only: another worker's shows as ended, though an upload is refused.
        """
        return None if self._work is Work.JOB else self._work

    @property
    def cancelling(self) -> bool:
        """Whether an admin has canceled the running job, which hasn't stopped yet; of this server worker's only."""
        return self._cancelled is not None and self._state.running

    def cancel(self, kind: Cancellable, generation: int, *, stays_available: bool, by: str) -> bool:
        """Cancel the running job, if it's the one the admin was asked about, and with the outcome they were told.

        It stops in its own time, as at a shutdown, but with a reason that names the admin; until it has, `cancelling`
        is true. From when this returns until "ready" is shown, the cancellation wins: the job can't become ready
        (`_record`).

        Args:
            kind: Whether it's a load, or a rebuild, which has the served load's generation.
            generation: The job's generation.
            stays_available: Whether the admin was told that the site goes on serving an ontology.
            by: The admin's email address, or `AN_ADMIN`.

        Returns:
            Whether this canceled it; if not, it was stopping already, and this changes nothing.

        Raises:
            NotCancelledError: The job has ended, or another runs; the site would no longer serve an ontology; or the
                job runs in another server worker.
        """
        state = self._state
        if not state.running or (state.kind, state.generation) != (kind, generation):
            raise NotCancelledError(f"The {kind} had already ended, so nothing was canceled.")
        if stays_available and state.site is not SiteState.AVAILABLE:
            raise NotCancelledError(
                "The load wasn't canceled: the current ontology has been taken down since you were asked, so the"
                " site would have none to serve. To cancel it anyway, choose Cancel again."
            )
        if self._cancelled is not None or self._closing:
            return False
        if self._uploading is None and (self._task is None or self._task.done()):
            raise NotCancelledError(f"The {kind} runs in another of browl's server processes, so it wasn't canceled.")
        self._cancelled = f"{CANCELLED_BY}{by}"
        if self._uploading is not None:
            self._uploading.reschedule(asyncio.get_running_loop().time())
        elif self._task is not None:
            self._task.cancel()
        return True

    async def current(self) -> JobState:
        """Return the job state, reading the database at most every `STATE_TTL_S` (this runner's changes show at once).

        While this runner has a job, it is the only writer, so its own state is the stored one.
        """
        if self._work is not None or time.monotonic() - self._read_at < STATE_TTL_S:
            return self._state
        async with self._refreshing:
            if self._work is not None or time.monotonic() - self._read_at < STATE_TTL_S:
                return self._state
            changes = self._changes
            state = await asyncio.to_thread(self._store.read)
            if self._changes == changes:  # else this runner changed it meanwhile, which is newer
                unstored = self._unstored
                if unstored is not None and state.running and state.generation == unstored.generation:
                    state = unstored
                else:
                    self._unstored = None
                self._set(state)
        return self._state

    def register(self, stage: JobStage, function: StageFunction) -> None:
        """Make the function do the stage's work, replacing any registered before.

        Raises:
            ValueError: The stage isn't one of `BACKGROUND_STAGES`.
        """
        if stage not in BACKGROUND_STAGES:
            raise ValueError(f"no function can be registered for stage {stage}")
        self._stages[stage] = function

    @asynccontextmanager
    async def upload(
        self,
        reasoner: Reasoner = Reasoner.NONE,
        name: str | None = None,
        syntax: str | None = None,
        stop_serving: bool = False,
    ) -> AsyncIterator[JobContext]:
        """Start a job in the uploading stage; on leaving the block, run its other stages in the background.

        The block stores the file, sets the context's `upload` and `upload_bytes`, and records the size as it grows
        (`record_upload_progress`).

        A request handler streams the upload inside the block, as it can't hand its request body to a background task.
        If the block raises, the job fails in the uploading stage and the exception propagates. A time limit on the
        upload belongs inside the block (`time_limit`), so the reason names it; a cancellation from outside is
        recorded only as "canceled". An admin's (`cancel`) cancels the block's await, then raises `JobCancelledError`.

        The load served stays so until this one is ready; with `stop_serving`, only until its loading stage starts.

        Raises:
            JobRunningError: A job is already running, in this server worker or another; or the last one hasn't
                released the job lock (`JobFinishingError`).
            JobCancelledError: An admin canceled the job before the block ended.
        """
        if (work := self.finishing) is not None:
            raise JobFinishingError(work)
        if self._work is not None:
            raise JobRunningError(f"load job {self._state.generation} is running, in stage {self._state.stage}")
        self._work = Work.JOB  # set before any await, so a concurrent call is refused
        await self._claim(functools.partial(self._claim_in_thread, _now(), reasoner, name, syntax, stop_serving))
        context = JobContext(
            self._state.generation or 0,
            self._settings,
            reasoner,
            started_at=self._state.started_at or _now(),
            on_progress=self._report,
        )
        logger.info("Load job %d started", context.generation)
        self._progress_at = time.monotonic()
        try:
            async with self._cancellable():
                await self._clean_up()  # what an earlier removal failed to
                try:
                    yield context
                finally:  # stored with the end or next stage
                    self._set(replace(self._state, upload_bytes=context.upload_bytes))
        except BaseException as error:
            try:
                await self._fail(error)
            finally:
                self._settle()
            raise
        self._start_task(self._run(context), f"load job {context.generation}")

    @asynccontextmanager
    async def _cancellable(self) -> AsyncIterator[None]:
        """Let an admin cancel the block (`cancel`), which runs in a request's task, not one of the runner's.

        Raises:
            JobCancelledError: They did, however the block then ended, but for a cancellation from outside.
        """
        self._uploading = asyncio.timeout(None)
        try:
            async with self._uploading:
                yield
        except Exception as error:
            if self._cancelled is not None:
                raise JobCancelledError(self._cancelled) from error
            raise
        finally:
            self._uploading = None
        if self._cancelled is not None:  # as the block ended
            raise JobCancelledError(self._cancelled)

    def _start_task(self, run: Coroutine[Any, Any, None], name: str) -> None:
        """Run a job's stages in a task of their own; however it ends, even unstarted, the job is settled."""
        self._task = asyncio.create_task(run, name=name)
        self._task.add_done_callback(lambda _: self._settle())

    async def start(self, reasoner: Reasoner = Reasoner.NONE, stop_serving: bool = False) -> JobContext:
        """Start a job with nothing to upload, running all its other stages in the background.

        Raises:
            JobRunningError: A job is already running, in this server worker or another; or the last one hasn't
                released the job lock (`JobFinishingError`).
        """
        async with self.upload(reasoner, stop_serving=stop_serving) as context:
            return context

    async def rebuild(self, function: StageFunction, current: Callable[[int], bool]) -> bool:
        """At startup, bring the served load's derived data up to date, as DESIGN.md §2.4 (App restart) describes.

        Only in the server worker that takes the job lock, which it holds as a job's runner does. Whatever became of
        the latest job, a served load whose output isn't current has its pre-caching stage re-run in the background,
        recorded as a job running under its generation, then ready or failed (`JobState.failed` marks the reason as the
        rebuild's); one whose rebuild failed but whose output is current is recorded usable (`_restart_state`).

        Args:
            function: The pre-caching stage's work, run with a context made from the served load's record.
            current: Whether a generation's pre-caching output is current; called in a thread, under the job lock.

        Returns:
            Whether the rebuild started.
        """
        if self._work is not None or self._closing:
            return False
        self._work = Work.JOB
        state = await self._claim(functools.partial(self._claim_rebuild, current))
        if state is None:
            return False
        if not state.running:  # recorded usable
            self._unlock()
            return False
        assert state.generation is not None and state.started_at is not None  # a stored job has them
        context = JobContext(
            state.generation,
            self._settings,
            state.reasoner,
            imports=list(state.imports),
            triples=state.triples,
            prefixes=dict(state.prefixes),
            declared_annotation_properties=state.declared_annotation_properties,
            sha256=dict(state.sha256),
            single_gzip_member=state.single_gzip_member,
            unregistered_tags=list(state.unregistered_tags),
            started_at=state.started_at,
            on_progress=self._report,
        )
        logger.warning("Load job %d's derived data isn't current; %s", context.generation, REBUILDING)
        self._start_task(
            self._run(context, {JobStage.PRE_CACHING: function}), f"rebuild of load job {context.generation}"
        )
        return True

    def _claim_rebuild(self, current: Callable[[int], bool]) -> JobState | None:
        """Take the job lock and record the state `_restart_state` gives, keeping the lock; else return None."""
        if not self._lock.acquire():
            return None  # a job, or another worker's rebuild, is running
        try:
            state = _restart_state(self._store.read(), current)
            if state is None:
                self._lock.release()
            else:
                self._store.write(state)
        except BaseException:
            self._lock.release()
            raise
        return state

    async def wait(self) -> None:
        """Wait for the running job, if any, to finish."""
        if self._task is not None:
            await asyncio.shield(self._task)

    async def close(self) -> None:
        """Cancel the running job, if any, recording it as interrupted by shutdown; wait for its end to be stored."""
        self._closing = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        if self._writes:
            await asyncio.wait(self._writes)  # not `gather`, which would cancel them if this is cancelled

    async def record_upload_progress(self, context: JobContext) -> None:
        """Record the running upload's size so far, if it has grown and `PROGRESS_S` has passed since last time.

        The upload handler calls it as data arrives. A failed write is logged and skipped: the status just shows an
        older size.
        """
        now = time.monotonic()
        if now - self._progress_at < PROGRESS_S or context.upload_bytes == self._state.upload_bytes:
            return
        self._progress_at = now
        # A cancelled await leaves the write running, so the job's end waits for it (`_store_end`).
        await asyncio.shield(self._write_progress(replace(self._state, upload_bytes=context.upload_bytes)))

    def _report(self, detail: str, fraction: float | None, iri: str | None) -> None:
        """Keep the running stage's progress, to record once `PROGRESS_S` has passed since the last record."""
        if self._recording or not self._state.running:
            return
        self._progress = (detail, fraction, iri)
        if self._progress_flush is None:
            delay = max(0.0, self._progress_at + PROGRESS_S - time.monotonic())
            self._progress_flush = asyncio.get_running_loop().call_later(delay, self._flush_progress)

    def _flush_progress(self) -> None:
        self._progress_flush = None
        progress, self._progress = self._progress, None
        if progress is None or not self._state.running:
            return
        self._progress_at = time.monotonic()
        detail, fraction, iri = progress
        self._write_progress(
            replace(
                self._state,
                detail=_cut_short(detail),
                fraction=fraction,
                detail_iri=None if iri is None else _cut_short(iri),
            )
        )

    def _drop_progress(self) -> None:
        """Forget progress not yet recorded, as the stage it belongs to has ended."""
        if self._progress_flush is not None:
            self._progress_flush.cancel()
            self._progress_flush = None
        self._progress = None

    def _write_progress(self, state: JobState) -> asyncio.Future[None]:
        """Show a state with new progress at once, and store it after any earlier progress write; return the write.

        A write still waiting for an earlier one stores this state instead of its own, so writes slower than the
        reports can't queue up: at most one runs and one waits.
        """
        self._set(state)
        write = self._progress_write
        if self._progress_pending is None or write is None or write.done():
            write = self._progress_write = asyncio.ensure_future(self._store_progress(write))
        self._progress_pending = state
        return write

    async def _store_progress(self, previous: asyncio.Future[None] | None) -> None:
        """Store the latest progress state, once the previous write is done; a failure is logged and skipped."""
        if previous is not None:
            await asyncio.wait({previous})
        state, self._progress_pending = self._progress_pending, None
        assert state is not None  # set when this write was made, and taken only by it
        try:
            await self._write(state)
        except Exception:
            logger.warning("Couldn't record load job %d's progress", state.generation, exc_info=True)

    async def _progress_written(self) -> None:
        """Drop progress not yet recorded, and wait for any progress write, so none overwrites what's recorded next."""
        self._drop_progress()
        if self._progress_write is not None:
            await asyncio.wait({self._progress_write})

    async def _write(self, state: JobState) -> None:
        """Store a state; if cancelled meanwhile, end only once the write has, so it can't overtake a later one."""
        await to_thread_shielded(self._store.write, state)

    def _set(self, state: JobState) -> None:
        before, self._state = self._state, state
        self._read_at = time.monotonic()
        self._changes += 1
        if self._on_switch is not None and _version(before) != _version(state):
            self._on_switch()

    async def _claim(self, claim_in_thread: Callable[[], JobState | None]) -> JobState | None:
        """Run a claim, which takes the job lock and records a job's start, in a thread that runs to its end.

        The caller has set `_work`. The claim returns the state it recorded, holding the lock, which becomes this
        runner's; or None, having claimed nothing, which frees the runner, as does an exception, which propagates. If
        this is cancelled, a job claimed afterwards is failed as cancelled, so it doesn't hold the lock for good.
        """
        claim = asyncio.ensure_future(asyncio.to_thread(claim_in_thread))
        try:
            state = await asyncio.shield(claim)
        except asyncio.CancelledError:
            claim.add_done_callback(self._abandon_claim)
            raise
        except BaseException:
            self._work = None
            raise
        if state is None:
            self._work = None
        else:
            self._set(state)
        return state

    def _claim_in_thread(
        self, started_at: datetime, reasoner: Reasoner, name: str | None, syntax: str | None, stop_serving: bool
    ) -> JobState:
        if not self._lock.acquire():
            if not self._store.read().running:  # its job has ended, or it's about to record one's start
                raise JobFinishingError(Work.FINISHING)
            raise JobRunningError("a load job is running in another server worker")
        try:
            return self._store.claim(started_at, reasoner, name, syntax, stop_serving)
        except BaseException:
            self._lock.release()
            raise

    def _abandon_claim(self, claim: asyncio.Future[JobState | None]) -> None:
        state = None if claim.cancelled() or claim.exception() is not None else claim.result()
        if state is None:
            self._work = None
            return
        self._set(state)
        if state.running:
            self._record_end(state.failed(CANCELLED))
        else:  # no rebuild was needed: the served load was only recorded usable
            self._unlock()

    async def _record(self, state: JobState) -> bool:
        """Store a state, then show it; return whether it retires a load, which requests in progress may still read.

        If cancelled, it never shows the state, though it may have stored it. The job's failure, stored next, replaces
        it, so the load served before stays served, even if the state was "ready", or took that load down.
        """
        retired = self._state.ready_generation not in (None, state.ready_generation)
        self._recording = True
        try:
            await self._progress_written()
            await self._write(state)
        finally:
            self._recording = False
        self._set(state)
        return retired

    async def _fail(self, error: BaseException) -> None:
        if self._cancelled is not None or isinstance(error, asyncio.CancelledError):
            reason = self._stop_reason() or CANCELLED
            self._log_stop(logging.WARNING, reason)
            if isinstance(error, Exception) and not isinstance(error, JobCancelledError):
                logger.warning("Load job %d failed as it was canceled", self._state.generation, exc_info=error)
        else:
            reason = _reason(error)
            logger.error(
                "Load job %d failed in stage %s: %s",
                self._state.generation,
                self._state.stage,
                reason,
                exc_info=not isinstance(error, StageError),
            )
        # Shielded: a second cancellation, e.g. from an anyio cancel scope, mustn't stop the failure being stored.
        await asyncio.shield(self._record_end(self._state.failed(reason)))

    def _stop_reason(self) -> str | None:
        """Return why the running job was stopped: by an admin, else a shutdown; None if by neither."""
        return self._cancelled or (INTERRUPTED_BY_SHUTDOWN if self._closing else None)

    def _log_stop(self, level: int, reason: str) -> None:
        """Log that the running job stopped, and why; who canceled it is logged as they do (`browl.admin.cancel`)."""
        logged = reason if self._cancelled is None else CANCELLED
        logger.log(level, "Load job %d stopped in stage %s: %s", self._state.generation, self._state.stage, logged)

    def _record_end(self, state: JobState) -> asyncio.Task[None]:
        """Show the job's end at once, so the site stops serving "loading", and store it in a task of its own.

        Once it's stored, or couldn't be, the task deletes what the job left (`RemoveUnserved`), unless the database
        may need it (`_can_clean_up`), then frees the runner and releases the job lock.
        """
        self._drop_progress()
        self._work = Work.REMOVING_CANCELLED if state.cancelled else Work.REMOVING_FAILED
        self._set(state)
        task = asyncio.create_task(self._store_end(state))
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)
        return task

    async def _store_end(self, state: JobState) -> None:
        try:
            await self._progress_written()
            await self._write(state)
        except Exception:
            # Other workers keep reading it as running until the next job or a restart; this one serves its end.
            logger.exception("Couldn't record the end of load job %d", state.generation)
            self._unstored = state
        try:
            if self._unstored is not state or await self._can_clean_up(state):
                await self._clean_up()
        finally:
            self._unlock()

    async def _can_clean_up(self, state: JobState) -> bool:
        """Return whether what a job's end doesn't need can be deleted, though that end couldn't be stored.

        Not if the database has another load served, as when the job was cancelled just as "ready" was stored, or can't
        be read: this runner and the next start go by the database, so they'd serve a deleted load and delete the other.
        """
        try:
            stored = await asyncio.to_thread(self._store.read)
        except Exception:
            logger.exception("Couldn't read the job state, so nothing is deleted for now")
            return False
        return stored.ready_generation in (None, state.ready_generation)

    def _unlock(self) -> None:
        self._lock.release()
        self._work = None
        self._cancelled = None

    def _settle(self) -> None:
        """Fail a job that stopped while still recorded as running, so the site can't stay on "loading" for good."""
        if self._state.running:
            reason = self._stop_reason()
            self._log_stop(logging.ERROR if reason is None else logging.WARNING, reason or STOPPED_UNRECORDED)
            self._record_end(self._state.failed(reason or STOPPED_UNRECORDED))

    def _with_results(self, context: JobContext) -> JobState:
        """Return the state with what the stages have found so far, e.g. imports, triples and prefixes."""
        return replace(
            self._state,
            imports=tuple(context.imports),
            triples=context.triples,
            prefixes=dict(context.prefixes),
            declared_annotation_properties=context.declared_annotation_properties,
            sha256=dict(context.sha256),
            single_gzip_member=context.single_gzip_member,
            unregistered_tags=tuple(context.unregistered_tags),
        )

    async def _run(self, context: JobContext, stages: Mapping[JobStage, StageFunction] | None = None) -> None:
        """Run the job's background stages, from `stages` if given, else the registered functions, then record it ready.

        `stages` gives a rebuild its only stage. The load served until now is retired once this one is recorded ready,
        in the same write; or, if the admin let it (`JobState.stop_serving`), as the loading stage starts, which writes
        that nothing is served. Either way it's then deleted (`RemoveUnserved`).
        """
        order, functions = (BACKGROUND_STAGES, self._stages) if stages is None else (tuple(stages), stages)
        try:
            for stage in order:
                state = self._with_results(context).entering(stage, _now())
                if stage is JobStage.LOADING and state.stop_serving:
                    state = replace(state, served=None)
                if await self._record(state):
                    context.report("Removing the ontology served until now")
                    await self._clean_up(retired=True)
                if function := functions.get(stage):
                    logger.info("Load job %d: %s", context.generation, stage)
                    try:
                        await function(context)
                    finally:
                        self._set(self._with_results(context))  # stored with the next stage, or the job's end
            retired = await self._record(self._state.ready(_now()))
            self._work = Work.REMOVING_PREVIOUS if retired else Work.FINISHING  # no await since the state was shown
        except asyncio.CancelledError as error:
            await self._fail(error)
            raise
        except Exception as error:  # noqa: BLE001  # any stage failure fails the job; _fail logs it
            await self._fail(error)
            return
        logger.info("Load job %d is ready", context.generation)
        try:
            if self._on_ready is not None:
                await _to_end(
                    self._on_ready(context), f"Load job {context.generation} is ready, but its after-ready work"
                )
            await self._clean_up(retired=retired)
        finally:
            self._unlock()

    async def _clean_up(self, retired: bool = False) -> None:
        """Delete what the state, already recorded, no longer needs (`RemoveUnserved`); the caller holds the job lock.

        Args:
            retired: Whether that includes a load served until just now.
        """
        if self._remove_unserved is not None:
            await _to_end(self._remove_unserved(self._state, retired), "Deleting what no load needs")


async def _to_end(work: Awaitable[None], what: str) -> None:
    """Await work done under the job lock, logging its failure, which fails nothing.

    A cancellation waits for it to finish, so it never runs once the job lock is released, when the next job may be
    writing what it cleans up.
    """

    def log_failure(task: asyncio.Future[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("%s failed", what, exc_info=error)

    task = asyncio.ensure_future(work)
    task.add_done_callback(log_failure)
    with suppress(Exception):  # the callback logs it
        await wait_to_end(task)


def _version(state: JobState) -> tuple[int, datetime] | None:
    return None if state.served is None else state.served.version


def _restart_state(state: JobState, current: Callable[[int], bool]) -> JobState | None:
    """Return the state a restart records for the served load (`JobRunner.rebuild`): usable, or rebuilding; or None.

    A load that failed isn't considered, even one whose output was complete: its data was deleted as it failed, or by
    this start if it was interrupted.
    """
    served = state.served
    if served is None or state.running:
        return None
    if current(served.generation):
        if served.usable:
            return None
        logger.warning("Load job %d's rebuild failed, but its output is current: ready", served.generation)
        now = _now()  # entering ready from now, so a later rebuild doesn't count the restart's downtime in it
        if state.generation == served.generation:
            return state.ready(now)
        return replace(state, served=replace(served, usable=True, ready_at=now))
    if state.reason == REBUILD_INTERRUPTED_BY_RESTART:
        logger.warning("Load job %d's rebuild was interrupted by a restart, so it isn't tried again", served.generation)
        return None
    return state.rebuilding(_now())


def _recover(store: JobStore, lock: JobLock, data_dir: Path, kept_hashes: KeptHashes | None = None) -> JobState:
    """Return the stored job state, failing a job recorded as running unless another process holds the job lock.

    The stage it was interrupted in gets no time: it ended at some unknown point before the restart, which would
    count the app's downtime. What the job left is deleted next (`JobRunner.open`). A served load that lacks a hash
    of a file it kept, as one stored by browl 0.2.1 or earlier, gets it from `kept_hashes`, if given, so downloads have
    it (`_record_hashes`).
    """
    if not lock.acquire():
        return store.read()  # another server worker is running the job, or recovering it
    try:
        state = store.read()
        if state.running:
            logger.warning("Load job %d was interrupted by a restart in stage %s", state.generation, state.stage)
            state = state.failed(INTERRUPTED_BY_RESTART)
            seconds = {stage: time for stage, time in state.stage_seconds.items() if stage != state.stage}
            state = replace(state, stage_seconds=seconds)
            store.write(state)
        if kept_hashes is not None and state.served is not None:
            state = _record_hashes(store, state, state.served, data_dir, kept_hashes)
        return state
    finally:
        lock.release()


def _record_hashes(
    store: JobStore, state: JobState, served: ServedLoad, data_dir: Path, kept_hashes: KeptHashes
) -> JobState:
    """Return the job state with the hashes its served load lacked of its files (`kept_hashes`), storing any added.

    A file whose hash is missing (one that couldn't be read) is tried again at the next start. A failure is logged and
    leaves the state as it was: the downloads lack those hashes, but the site starts.
    """
    try:
        recorded = kept_hashes(data_dir, served)
        if recorded == served:
            return state
        state = replace(state, served=recorded)
        store.write(state)
    except Exception:
        logger.exception("Couldn't record the SHA-256 of load job %d's files", served.generation)
        return replace(state, served=served)
    added = ", ".join(sorted(recorded.sha256.keys() - served.sha256.keys()))
    logger.info("Recorded the SHA-256 of load job %d's %s", served.generation, added)
    return state

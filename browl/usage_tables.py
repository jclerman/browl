"""The usage tables (P-27c, DESIGN.md §2.5): one file per generation, built in the background once it's live.

`UsageTables` builds a generation's table (`browl.precache.usage_table`) after its load job is ready, or at startup if
the ready generation's table isn't current, and cancels an older generation's build when a newer one goes live. A
table is written to a temporary file and renamed into place once complete, so it's read only then; a restart during
the build starts it again. Its key (`browl.precache.keys.usage_table_key`) covers its code and the derived database's
keys, so a file another browl built, or built from another derived database, isn't current and is built again; so is
one built from another file of the generation's derived database, e.g. one rebuilt by hand (`derived_stamp`).
"""

import asyncio
import functools
import logging
import sqlite3
import time
from collections.abc import Callable, Collection, Coroutine, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from browl import derived
from browl.caches import lru_cache
from browl.database_file import DatabaseFile
from browl.durable import replace_durably
from browl.enums import EntityType
from browl.fuseki import FusekiClient
from browl.jobs import JobLock, NotCancelledError
from browl.loading import dataset_name
from browl.precache.keys import usage_table_key
from browl.precache.stage import on_thread
from browl.precache.usage_table import DERIVED, SCHEMA, Progress, fill_usage_table
from browl.rdf import IRI
from browl.tasks import to_thread_shielded

logger = logging.getLogger(__name__)

USAGES_DIR = "usages"
"""The directory in `DATA_DIR` that holds the usage tables."""

LOCK_RETRY_S = 1.0
"""How often a build waits to take the build lock again, which another server worker's build holds."""

WRITE_SHARE = 0.25
"""The share of a build's time spent writing, after the scan, for its estimate (`UsageTables.remaining_s`): 0.23–0.27
on NCBITaxon, Uberon and HPO (P-27c)."""

BUILD_CACHE_KIB = 256 * 1024
"""The table's page cache, as the derived database's build has (`browl.derived.BUILD_CACHE_KIB`), which also bounds
the memory of the positions' sort before it spills to temporary files."""

SCRATCH_CACHE_KIB = 64 * 1024
"""The page cache of the scratch database, which the scan appends to, and the positions' sort reads in order."""

BUILD_THREADS = 4
"""How many helper threads SQLite may use to sort, as the derived database's build does."""

type _Ended = Literal["ready", "failed", "cancelled", "unreadable"]
"""What became of a generation's table, once its build has ended: `failed` is the build's failure, `cancelled` is an
admin's choice (`UsageTables.cancel_build`), and `unreadable` a ready table's that then couldn't be read."""

_SUFFIX = ".sqlite3"
_TEMP_SUFFIX = ".tmp"
_SCRATCH_SUFFIX = ".scratch.tmp"
_LOCK = "build.lock"

_MOST_USAGES = f"""
SELECT coalesce(max(uses), 0) FROM (
    SELECT sum(u.count - u.property_axioms) AS uses
    FROM {DERIVED}.counts AS c
    LEFT JOIN {DERIVED}.equiv_group AS g ON g.representative = c.node
    CROSS JOIN {DERIVED}.entity AS e ON e.id = coalesce(g.entity, c.node)
    CROSS JOIN usage_count AS u ON u.entity = (SELECT min(pun.id) FROM {DERIVED}.entity AS pun WHERE pun.iri = e.iri)
    WHERE c.hierarchy = ? GROUP BY c.node
)
"""
"""The most usages any node of a hierarchy has: its members' sum, an equivalence group's representative among them, each
under its IRI's first `entity.id`. `CROSS JOIN` keeps SQLite to this order, each join a lookup by key or index."""


class TableNotReadyError(Exception):
    """A generation's usage table is missing, unreadable, or was built for another generation or key."""


class TableStuckError(Exception):
    """A read of a usage table took too long, or an earlier one that did is still running (`UsageTables.in_time`)."""


type TableState = Literal["ready", "preparing", "failed"]
"""Whether a generation's usage table is ready, as this process knows it (`UsageTables.state`): `preparing` if it isn't
known to be, as it's being built, or about to be, or another process has built it; `failed` if its build failed or was
cancelled, or if it was ready but then couldn't be read.

Not an enum, which would be in `browl.enums`, as other modules use it: a change there makes every derived database out
of date."""


def table_path(data_dir: Path, generation: int) -> Path:
    """Return the path of a generation's usage table."""
    return data_dir / USAGES_DIR / f"{generation}{_SUFFIX}"


@contextmanager
def build_file(data_dir: Path, generation: int, key: str) -> Iterator[sqlite3.Connection]:
    """Build a generation's usage table, and rename it into place once the block exits cleanly.

    The connection yielded is in a transaction, with the schema created, the `meta` row written (with the derived
    database's `derived_stamp`, taken before it's attached, so a file replaced meanwhile makes the table stale), the
    generation's
    derived database attached read-only as `DERIVED`, and a scratch database for the staged rows as `scratch`, deleted
    after. If the block, or the end, fails, the temporary files are deleted and any file in place is left as it was.
    The connection may be used only on the thread that called this.
    """
    path = table_path(data_dir, generation)
    temp = path.with_name(path.name + _TEMP_SUFFIX)
    scratch = path.with_name(path.name + _SCRATCH_SUFFIX)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp.unlink(missing_ok=True)
    scratch.unlink(missing_ok=True)
    source = derived.derived_path(data_dir, generation)
    stamp = derived_stamp(data_dir, generation)
    try:
        with closing(sqlite3.connect(temp.as_uri(), uri=True, isolation_level=None)) as connection:
            # Thrown away if anything fails, so neither file needs a journal or syncing until the end.
            connection.executescript(
                "PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF;"
                f" PRAGMA cache_size = -{BUILD_CACHE_KIB}; PRAGMA threads = {BUILD_THREADS};"
            )
            connection.execute(f"ATTACH ? AS {DERIVED}", (f"{source.as_uri()}?mode=ro&immutable=1",))
            connection.execute("ATTACH ? AS scratch", (scratch.as_uri(),))
            connection.executescript(
                "PRAGMA scratch.journal_mode = OFF; PRAGMA scratch.synchronous = OFF;"
                f" PRAGMA scratch.cache_size = -{SCRATCH_CACHE_KIB};"
            )
            connection.executescript(SCHEMA)
            connection.execute(
                "INSERT INTO meta (id, generation, key, derived) VALUES (1, ?, ?, ?)", (generation, key, stamp)
            )
            connection.execute("BEGIN")
            yield connection
            if connection.in_transaction:
                connection.execute("COMMIT")
            connection.execute(f"DETACH {DERIVED}")
            connection.execute("DETACH scratch")
        replace_durably(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    finally:
        scratch.unlink(missing_ok=True)


def derived_stamp(data_dir: Path, generation: int) -> str:
    """Return what tells this file of a generation's derived database from another: its inode and modification time.

    A derived database is written to a temporary file and renamed into place, so each build's file has its own.

    Raises:
        OSError: The file can't be read, e.g. it's missing.
    """
    return DatabaseFile.at(derived.derived_path(data_dir, generation)).stamp


def connect(data_dir: Path, generation: int, key: str) -> sqlite3.Connection:
    """Open a generation's usage table read-only and immutable, after checking that it's current.

    Raises:
        TableNotReadyError: The file is missing or unreadable, or was built for another generation or key, or from
            another file of the derived database (`derived_stamp`), or that's missing.
    """
    path = table_path(data_dir, generation)
    try:
        exists = path.is_file()
    except OSError as error:  # e.g. its directory can't be searched
        raise TableNotReadyError(f"{path} can't be read: {error}") from error
    if not exists:
        raise TableNotReadyError(f"{path} doesn't exist")
    try:
        stamp = derived_stamp(data_dir, generation)
    except OSError as error:
        raise TableNotReadyError(f"the derived database of generation {generation} can't be read: {error}") from error
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
    except sqlite3.Error as error:  # e.g. the file's permissions
        raise TableNotReadyError(f"{path} can't be opened: {error}") from error
    try:
        row = connection.execute("SELECT generation, key, derived FROM meta").fetchone()
        if row is None or row[:2] != (generation, key):
            raise TableNotReadyError(f"{path} was built for another generation or with another key")
        if row[2] != stamp:
            raise TableNotReadyError(f"{path} was built from another file of the derived database")
    except sqlite3.Error as error:
        connection.close()
        raise TableNotReadyError(f"{path} can't be read: {error}") from error
    except BaseException:
        connection.close()
        raise
    return connection


def is_current(data_dir: Path, generation: int, key: str) -> bool:
    """Return whether a generation's usage table exists and is current (`connect`)."""
    try:
        connection = connect(data_dir, generation, key)
    except TableNotReadyError:
        return False
    connection.close()
    return True


@lru_cache(maxsize=16)  # each property hierarchy's, of the load served and the one before: 6
def most_usages(table: DatabaseFile, source: DatabaseFile, hierarchy: EntityType) -> int:
    """Return the largest usage count the tree of a property hierarchy shows; 0 if none, worked out once per table.

    Property axioms aren't counted, and an equivalence group has its members' sum (`browl.property_usages.NodeUsages`).

    Args:
        table: The usage table's file.
        source: The file of the derived database it was built from.
        hierarchy: The hierarchy.
    """
    with closing(table.connect()) as connection:
        connection.execute(f"ATTACH ? AS {DERIVED}", (source.uri,))
        most: int = connection.execute(_MOST_USAGES, (hierarchy,)).fetchone()[0]
        return most


def remove_others(data_dir: Path, keep: Collection[int]) -> None:
    """Delete every usage table but those of `keep`'s generations, and the temporary files their builds left.

    A kept generation's temporary files stay, as it may be building; its next build replaces them (`build_file`). A
    file it can't delete is logged, and left.
    """
    directory = data_dir / USAGES_DIR
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        stem = path.name.removesuffix(_SCRATCH_SUFFIX).removesuffix(_TEMP_SUFFIX).removesuffix(_SUFFIX)
        ours = path.name.endswith((_SUFFIX, _TEMP_SUFFIX)) and stem.isascii() and stem.isdigit()
        if ours and int(stem) not in keep and path.is_file():
            logger.info("Deleting %s", path)
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                logger.warning("Couldn't delete %s: %s", path, error)


@dataclass(frozen=True)
class _Build:
    """A build running in this process."""

    generation: int
    task: asyncio.Task[None]
    progress: Progress


class _Reader:
    """A generation's table, read on a thread of its own, which opens its connection at the first read."""

    def __init__(self, data_dir: Path, generation: int, key: str) -> None:
        self.generation = generation
        self._open = functools.partial(connect, data_dir, generation, key)
        self._connection: sqlite3.Connection | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="usage-read")

    async def read[T](self, function: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._executor, self._read, function)

    def _read[T](self, function: Callable[[sqlite3.Connection], T]) -> T:
        if self._connection is None:
            self._connection = self._open()
        return function(self._connection)

    def close(self) -> Future[None]:
        """Close the connection once the reads queued end; no read may follow."""
        closed = self._executor.submit(self._close)
        self._executor.shutdown(wait=False)
        return closed

    def _close(self) -> None:
        if self._connection is not None:
            with suppress(sqlite3.Error):
                self._connection.close()
            self._connection = None


class UsageTables:
    """Builds the usage tables in the background, and reads the ready generation's.

    A build runs in the server worker that starts it, holding a lock (`JobLock` on `usages/build.lock`) so another
    worker's doesn't write the same files; it waits for one already running elsewhere. A build that fails is logged,
    and tried again at the next `start` of its generation. Once closed, it starts no build.

    Args:
        data_dir: The data directory.
        sparql: The Fuseki client.
        derived_keys: The build keys of the derived databases the tables are built from
            (`browl.precache.keys.build_keys`).
    """

    def __init__(self, data_dir: Path, sparql: FusekiClient, derived_keys: Mapping[str, str]) -> None:
        """Run no build yet."""
        self.data_dir = data_dir
        self.key = usage_table_key(derived_keys)
        self._sparql = sparql
        self._build: _Build | None = None
        self._ended: dict[int, _Ended] = {}
        self._late: dict[asyncio.Task[Any], int] = {}  # the reads still running past their time, and their generations
        self._starting = asyncio.Lock()  # so a start or cancel sees no other's half done
        self._closing = False
        self._reader: _Reader | None = None  # the newest generation read

    async def start(self, generation: int, default_graphs: tuple[IRI, ...]) -> None:
        """Build a generation's table in the background, unless it's current or building; cancel an older one's build.

        Nothing changes once a newer generation's build has started, unless it was cancelled, or once closed.

        Args:
            generation: The generation, which is ready.
            default_graphs: The default graphs that make its queries see its imports (`browl.fuseki.dataset_graphs`).
        """
        async with self._starting:
            if self._closing or self.building(generation) or (self._build and self._build.generation > generation):
                return
            await self._cancel()
            self._ended.pop(generation, None)
            if await asyncio.to_thread(is_current, self.data_dir, generation, self.key):
                await self._set_ready(generation)
                return
            progress = Progress()
            task = asyncio.create_task(
                self._run(generation, default_graphs, progress), name=f"usage table {generation}"
            )
            self._build = _Build(generation, task, progress)

    async def cancel(self) -> None:
        """Cancel the running build, if any, and wait for it to end."""
        async with self._starting:
            await self._cancel()

    async def cancel_build(self, generation: int) -> bool:
        """Cancel a generation's build for an admin, and wait for it to end.

        Until browl restarts or a new ontology is loaded, pages then show what they do after a build that failed.

        Returns:
            Whether this cancelled it; if not, another admin had.

        Raises:
            NotCancelledError: It had ended, or ended first.
        """
        ended = "The build had already ended, so nothing was cancelled."
        async with self._starting:
            if self.cancelled(generation):
                return False
            if not self.building(generation):
                raise NotCancelledError(ended)
            self._ended[generation] = "cancelled"  # first, in case this is itself cancelled
            await self._cancel()
            if await to_thread_shielded(is_current, self.data_dir, generation, self.key):  # it was in place already
                await self._set_ready(generation)
            if not self.cancelled(generation):
                raise NotCancelledError(ended)
            return True

    async def _cancel(self) -> None:
        build, self._build = self._build, None
        if build is None or build.task.done():
            return
        logger.info("Cancelling the usage table build of generation %d", build.generation)
        build.task.cancel()
        await asyncio.wait({build.task})  # not `await build.task`, whose CancelledError couldn't be told from ours

    async def drop(self, keep: Collection[int]) -> None:
        """Cancel the build, and close the connection being read, of a generation about to be deleted: not in `keep`."""
        async with self._starting:
            if self._build is not None and self._build.generation not in keep:
                await self._cancel()
            if self._reader is not None and self._reader.generation not in keep:
                reader, self._reader = self._reader, None
                reader.close()  # once the reads queued for it end

    async def wait(self) -> None:
        """Wait for the running build, if any, to end."""
        if self._build is not None:
            await asyncio.wait({self._build.task})

    async def close(self) -> None:
        """Cancel the running build, if any, start no other, and close the connection being read, once its reads end."""
        self._closing = True
        await self.cancel()
        reader, self._reader = self._reader, None
        if reader is not None:
            await asyncio.wrap_future(reader.close())

    def building(self, generation: int) -> bool:
        """Return whether this process is building a generation's table."""
        return self._running(generation) is not None

    def _running(self, generation: int) -> _Build | None:
        build = self._build
        return build if build is not None and build.generation == generation and not build.task.done() else None

    def progress(self, generation: int) -> Progress | None:
        """Return how far this process's build of a generation's table has got; None if it isn't building it."""
        build = self._running(generation)
        return None if build is None else build.progress

    def failed(self, generation: int) -> bool:
        """Return whether a generation's build failed in this process, not whether its table became unreadable."""
        return self._ended.get(generation) == "failed"

    def cancelled(self, generation: int) -> bool:
        """Return whether an admin cancelled a generation's build in this process (`cancel_build`)."""
        return self._ended.get(generation) == "cancelled"

    def state(self, generation: int) -> TableState:
        """Return whether a generation's table is ready, as this process knows it, without reading the file."""
        ended = self._ended.get(generation)
        if ended is None:
            return "preparing"
        return "ready" if ended == "ready" else "failed"

    def remaining_s(self, generation: int, now: float | None = None) -> float | None:
        """Return about how long a generation's build has left, in seconds; None if it isn't building or can't tell.

        The scan's rate so far gives its time left, and the writing after it takes about `WRITE_SHARE` of the whole.

        Args:
            generation: The generation.
            now: The time (`time.monotonic`); now if not given.
        """
        if (build := self._running(generation)) is None:
            return None
        progress = build.progress
        now = time.monotonic() if now is None else now
        if progress.scanned_at is not None:
            scan_s = progress.scanned_at - progress.started
        elif progress.triples and progress.scanned:
            scan_s = (now - progress.started) * progress.triples / progress.scanned
        else:
            return None
        return max(0.0, scan_s / (1 - WRITE_SHARE) - (now - progress.started))

    def most_usages(self, generation: int, hierarchy: EntityType) -> int:
        """Return the largest usage count in a property hierarchy, from a generation's table, which is ready.

        It's cached (`most_usages`, above) from before the table is ready, so it only blocks if that failed.

        Raises:
            OSError: The table's or the derived database's file can't be read.
            sqlite3.Error: Nor can what's in them.
        """
        table = DatabaseFile.at(table_path(self.data_dir, generation))
        return most_usages(table, DatabaseFile.at(derived.derived_path(self.data_dir, generation)), hierarchy)

    async def _set_ready(self, generation: int) -> None:
        """Record that a generation's table is ready, once what pages need of the whole of it is cached."""
        await to_thread_shielded(self._warm_up, generation)
        self._ended[generation] = "ready"

    def set_unreadable(self, generation: int, error: Exception) -> None:
        """Record that a generation's table, which was ready, can't be read, and log the error a read of it raised.

        It's logged once, not for each read, until `set_readable`.
        """
        if self.state(generation) == "failed":
            return
        logger.warning("The usage table of generation %d can't be read", generation, exc_info=error)
        if self.state(generation) == "ready":  # else a build may be about to replace it
            self._ended[generation] = "unreadable"

    async def set_readable(self, generation: int) -> None:
        """Record that a generation's table was read, so it's ready, though its `state` was `failed`.

        E.g. the disk's fault has passed, or another process has built it.
        """
        ended = self._ended.get(generation)
        if self.state(generation) == "failed":
            await to_thread_shielded(self._warm_up, generation)
            if self._ended.get(generation) == ended:  # not being built again meanwhile
                self._ended[generation] = "ready"
                logger.info("The usage table of generation %d can be read again", generation)

    async def in_time[T](self, generation: int, read: Callable[[], Coroutine[Any, Any, T]], timeout_s: float) -> T:
        """Return what a read of a generation's table gives, unless it takes too long.

        A read that does is left to run, and until it ends, none of the generation's others is started, so nothing
        waits again for what holds it up, e.g. a stuck disk, or a slow read before it on the reader's thread (`read`).
        Only the first is logged.

        Raises:
            TableStuckError: It took longer than `timeout_s`, or an earlier read that did is still running.
        """
        if generation in self._late.values():
            raise TableStuckError
        task = asyncio.create_task(read())
        try:
            await asyncio.wait({task}, timeout=timeout_s)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task.done():
            return task.result()
        if generation not in self._late.values():  # else another that began before it was late has logged it
            logger.warning(
                "Reading the usage table of generation %d took over %g s; pages go without its counts until it ends",
                generation,
                timeout_s,
            )
        self._late[task] = generation
        task.add_done_callback(self._end_late)
        raise TableStuckError

    def _end_late(self, task: asyncio.Task[Any]) -> None:
        del self._late[task]
        if not task.cancelled():
            task.exception()  # retrieved, or asyncio logs it; if it lasts, the next read has it too

    def _warm_up(self, generation: int) -> None:
        """Work out each property hierarchy's `most_usages`; a failure is only logged."""
        for hierarchy in derived.PROPERTY_TYPES:
            try:
                self.most_usages(generation, hierarchy)
            except Exception:  # whatever it is, the table is ready, and a page that needs it tries again
                logger.exception("Couldn't work out the most usages in the %s hierarchy", hierarchy)

    async def read[T](self, generation: int, function: Callable[[sqlite3.Connection], T]) -> T:
        """Return a function's result on a connection to a generation's table, run on another thread.

        Reads of the newest generation read share one connection, on a thread of its own, one at a time, as each is a
        range read, so waiting reads don't hold the thread pool's threads; a read of an older one, or once closed,
        opens its own, in the thread pool.

        Raises:
            TableNotReadyError: The table isn't built, or isn't current.
        """
        reader = self._reader
        if not self._closing and (reader is None or generation > reader.generation):
            if reader is not None:
                reader.close()  # once the reads queued for it end
            reader = self._reader = _Reader(self.data_dir, generation, self.key)
        if reader is None or generation != reader.generation:
            return await asyncio.to_thread(self._read_once, generation, function)
        return await reader.read(function)

    def _read_once[T](self, generation: int, function: Callable[[sqlite3.Connection], T]) -> T:
        with closing(connect(self.data_dir, generation, self.key)) as connection:
            return function(connection)

    async def _run(self, generation: int, default_graphs: tuple[IRI, ...], progress: Progress) -> None:
        """Build a generation's table, once this process holds the build lock; log a failure."""
        lock = JobLock(self.data_dir / USAGES_DIR / _LOCK)
        try:
            (self.data_dir / USAGES_DIR).mkdir(parents=True, exist_ok=True)
            try:
                # On the event loop, as it doesn't wait, so a cancel can't land while it takes the lock.
                while not lock.acquire():
                    await asyncio.sleep(LOCK_RETRY_S)
                if await to_thread_shielded(is_current, self.data_dir, generation, self.key):
                    await self._set_ready(generation)
                    return  # another worker built it meanwhile
                start = time.perf_counter()
                logger.info("Building the usage table of generation %d", generation)
                manager = build_file(self.data_dir, generation, self.key)
                async with on_thread(manager, "usage-table") as db:
                    await fill_usage_table(self._sparql, dataset_name(generation), default_graphs, db, progress)
                await self._set_ready(generation)
                logger.info("Built the usage table of generation %d in %.0f s", generation, time.perf_counter() - start)
            finally:
                lock.release()
        except asyncio.CancelledError:
            logger.info("The usage table build of generation %d was cancelled", generation)
            raise
        except Exception:
            logger.exception("The usage table build of generation %d failed", generation)
            self._ended[generation] = "failed"

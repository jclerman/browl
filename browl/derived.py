"""The derived SQLite database (DESIGN.md §2.5): whole-ontology data computed once per load.

Each generation has its own file, written whole by `build` and never again (DESIGN.md §2.4, the pre-caching stage).
It stores the build keys it was built with, one per component, and is current only if they're the ones the running
code computes (`connect`, `browl.precache.keys`); otherwise it's rebuilt. On Linux, deleting an old one
(`remove_others`) leaves it readable to connections already open on it; macOS's SQLite may fail their reads instead
(`SQLITE_IOERR_VNODE`).
"""

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import PositiveInt
from pydantic.dataclasses import dataclass as validated_dataclass

from browl.durable import replace_durably
from browl.enums import AxiomCountKind, EntityType, Reasoner
from browl.rdf import IRI

if TYPE_CHECKING:
    from browl.jobs import JobState, ServedLoad

logger = logging.getLogger(__name__)

DERIVED_DIR = "derived"
"""The directory in `DATA_DIR` that holds the derived databases."""

BUILD_CACHE_KIB = 256 * 1024
"""The build's page cache: SQLite's default 2 MB would thrash on inserts in no key order into the `WITHOUT ROWID`
tables, and spill the index builds' sorts to temporary files early."""

BUILD_THREADS = 4
"""How many helper threads SQLite may use to sort, as for an index build."""

ALL_INDIVIDUALS = 0
"""The stand-in class id under which `member` lists every named individual, for the list page; no entity has it."""

LIST_SEPARATOR = "X"
"""What separates the pieces of a name in `list_index` (`browl.list_index`): an upper-case letter, as a normalized name
(`browl.names.normalize`) has none."""

_SUFFIX = ".sqlite3"
_TEMP_SUFFIX = ".tmp"

SCHEMA = f"""
CREATE TABLE meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation INTEGER NOT NULL,
    ontology_iri TEXT,
    version_iri TEXT,
    title TEXT,
    version_info TEXT,
    reasoner TEXT NOT NULL,
    loaded_at TEXT NOT NULL
);
CREATE TABLE build_key (
    component TEXT PRIMARY KEY,
    key TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE entity (
    id INTEGER PRIMARY KEY,
    iri TEXT NOT NULL,
    type TEXT NOT NULL,
    path TEXT NOT NULL,
    fragment TEXT,
    display_name TEXT,
    curie TEXT,
    undeclared INTEGER NOT NULL DEFAULT 0,
    deprecated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE datatype (
    id INTEGER PRIMARY KEY,
    iri TEXT NOT NULL,
    display_name TEXT,
    curie TEXT,
    deprecated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE list_item (
    position INTEGER PRIMARY KEY,
    entity INTEGER,
    datatype INTEGER,
    CHECK (entity IS NOT NULL OR datatype IS NOT NULL)
);
CREATE VIRTUAL TABLE list_index USING fts5 (
    facet,
    name,
    content = '',
    columnsize = 0,
    prefix = '1',
    tokenize = "unicode61 remove_diacritics 0 categories 'L* M* N* P* S* Z* C*' separators '{LIST_SEPARATOR}'"
);
CREATE TABLE list_count (
    kinds TEXT NOT NULL,
    deprecated INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (kinds, deprecated)
) WITHOUT ROWID;
CREATE TABLE list_field (
    field TEXT PRIMARY KEY,
    max_terms INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE member (
    class INTEGER NOT NULL,
    position INTEGER NOT NULL,
    individual INTEGER NOT NULL,
    type_index INTEGER,
    type_count INTEGER NOT NULL,
    PRIMARY KEY (class, position)
) WITHOUT ROWID;
CREATE TABLE name_value (
    entity INTEGER NOT NULL,
    property TEXT NOT NULL,
    value TEXT NOT NULL,
    normalized TEXT NOT NULL,
    language TEXT,
    direct INTEGER NOT NULL
);
CREATE TABLE annotation_value (
    entity INTEGER NOT NULL,
    property INTEGER NOT NULL,
    value TEXT NOT NULL,
    language TEXT
);
CREATE TABLE search_property (
    id INTEGER PRIMARY KEY,
    iri TEXT NOT NULL,
    prose INTEGER NOT NULL,
    by_default INTEGER NOT NULL,
    value_count INTEGER NOT NULL,
    curie TEXT
);
CREATE TABLE sub_property (
    property INTEGER NOT NULL,
    sub INTEGER NOT NULL,
    PRIMARY KEY (property, sub)
) WITHOUT ROWID;
CREATE TABLE search_value (
    type TEXT NOT NULL,
    property INTEGER NOT NULL,
    language_rank INTEGER NOT NULL,
    word INTEGER NOT NULL,
    length INTEGER NOT NULL,
    normalized TEXT NOT NULL,
    value TEXT NOT NULL,
    deprecated INTEGER NOT NULL,
    entity INTEGER NOT NULL,
    normalized_rest TEXT,
    value_rest TEXT,
    language TEXT,
    word_start INTEGER NOT NULL,
    PRIMARY KEY (type, property, language_rank, word, length, normalized, value, deprecated, entity, word_start)
) WITHOUT ROWID;
CREATE TABLE search_lane (
    type TEXT NOT NULL,
    property INTEGER NOT NULL,
    language_rank INTEGER NOT NULL,
    word INTEGER NOT NULL,
    max_length INTEGER NOT NULL,
    PRIMARY KEY (type, property, language_rank, word)
) WITHOUT ROWID;
CREATE TABLE search_local_part (
    type TEXT NOT NULL,
    normalized TEXT NOT NULL,
    deprecated INTEGER NOT NULL,
    entity INTEGER NOT NULL,
    PRIMARY KEY (type, normalized, deprecated, entity)
) WITHOUT ROWID;
CREATE TABLE common_value (
    property INTEGER NOT NULL,
    value TEXT NOT NULL,
    type TEXT NOT NULL,
    normalized TEXT NOT NULL,
    entities INTEGER NOT NULL,
    deprecated_entities INTEGER NOT NULL,
    of_type INTEGER NOT NULL,
    deprecated_of_type INTEGER NOT NULL,
    PRIMARY KEY (property, value, type)
) WITHOUT ROWID;
CREATE TABLE mention_trie (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    trie BLOB NOT NULL
);
CREATE TABLE mention_name (
    name INTEGER NOT NULL,
    property INTEGER NOT NULL,
    value INTEGER NOT NULL,
    PRIMARY KEY (name, property, value)
) WITHOUT ROWID;
CREATE TABLE mention_id (
    name INTEGER NOT NULL,
    type TEXT NOT NULL,
    entity INTEGER NOT NULL,
    PRIMARY KEY (name, type, entity)
) WITHOUT ROWID;
CREATE TABLE edge (
    hierarchy TEXT NOT NULL,
    parent INTEGER NOT NULL,
    child INTEGER NOT NULL,
    PRIMARY KEY (hierarchy, parent, child)
) WITHOUT ROWID;
CREATE TABLE equiv_group (
    entity INTEGER PRIMARY KEY,
    representative INTEGER NOT NULL
);
CREATE TABLE counts (
    hierarchy TEXT NOT NULL,
    node INTEGER NOT NULL,
    children INTEGER NOT NULL,
    descendants INTEGER NOT NULL,
    PRIMARY KEY (hierarchy, node)
) WITHOUT ROWID;
CREATE TABLE root (
    hierarchy TEXT NOT NULL,
    node INTEGER NOT NULL,
    PRIMARY KEY (hierarchy, node)
) WITHOUT ROWID;
CREATE TABLE usage_root (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    owner INTEGER,
    owner_iri TEXT,
    predicate TEXT,
    object TEXT
);
CREATE TABLE usage_ref (
    entity INTEGER NOT NULL,
    root INTEGER NOT NULL,
    PRIMARY KEY (entity, root)
) WITHOUT ROWID;
CREATE TABLE usage_blank (
    entity INTEGER PRIMARY KEY,
    object INTEGER NOT NULL,
    predicate INTEGER NOT NULL
);
CREATE TABLE hash_prefix (
    path TEXT PRIMARY KEY
) WITHOUT ROWID;
CREATE TABLE prefix (
    prefix TEXT PRIMARY KEY,
    namespace TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE type_count (
    type TEXT PRIMARY KEY,
    count INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE axiom_count (
    kind TEXT PRIMARY KEY,
    count INTEGER NOT NULL
) WITHOUT ROWID;
"""
"""The tables (§2.5). Entities are referred to by `entity.id`, a dense integer (e.g. for descendant bitmaps); an IRI
declared with several types (punning) has a row for each. Datatypes have no pages, so they're apart, in `datatype`. The
`build_key` table and its columns, and `meta.generation`, must keep their names, since `connect` reads them from a file
built by any browl."""

INDEXES: dict[str, tuple[str, ...]] = {
    "entity": (
        "CREATE UNIQUE INDEX IF NOT EXISTS entity_iri_type ON entity (iri, type)",
        "CREATE INDEX IF NOT EXISTS entity_path ON entity (path, fragment)",
    ),
    # Search by CURIE, exact or by prefix, per type (`browl.search`, U-21). Created by the names hook once it has set
    # the CURIEs, after `entity`'s other indexes: on NCBITaxon, setting them with the index in place took 13 s longer
    # than building it afterwards (research/P-52).
    # Its twin has only the deprecated, as `search_value`'s index below does.
    "entity.curie": (
        "CREATE INDEX IF NOT EXISTS entity_type_curie ON entity (type, curie)",
        "CREATE INDEX IF NOT EXISTS entity_deprecated_curie ON entity (type, curie) WHERE deprecated = 1",
    ),
    "datatype": ("CREATE UNIQUE INDEX IF NOT EXISTS datatype_iri ON datatype (iri)",),
    # An individual's types, in name order (`type_index`), for the members' lines (`browl.individuals`).
    "member": ("CREATE INDEX IF NOT EXISTS member_individual ON member (individual, type_index)",),
    "name_value": ("CREATE INDEX IF NOT EXISTS name_value_entity ON name_value (entity)",),
    "annotation_value": ("CREATE INDEX IF NOT EXISTS annotation_value_entity ON annotation_value (entity)",),
    "search_property": ("CREATE UNIQUE INDEX IF NOT EXISTS search_property_iri ON search_property (iri)",),
    # The deprecated entities' rows alone, in the tables' own order, so that a search for them (U-57), which names
    # these indexes, doesn't read past every current entity that matches.
    "search_value": (
        (
            "CREATE INDEX IF NOT EXISTS search_value_deprecated ON search_value"
            " (type, property, language_rank, word, length, normalized, value, entity, word_start) WHERE deprecated = 1"
        ),
    ),
    "search_local_part": (
        (
            "CREATE INDEX IF NOT EXISTS search_local_part_deprecated ON search_local_part (type, normalized, entity)"
            " WHERE deprecated = 1"
        ),
    ),
    "edge": ("CREATE INDEX IF NOT EXISTS edge_child ON edge (hierarchy, child)",),
    "equiv_group": ("CREATE INDEX IF NOT EXISTS equiv_group_representative ON equiv_group (representative)",),
    # The home page's order (`browl.home`), so it reads the first prefixes rather than sorting them all per view.
    "prefix": ("CREATE INDEX IF NOT EXISTS prefix_name ON prefix (prefix COLLATE NOCASE, prefix)",),
}
"""Each table's secondary indexes, created once the table is filled, which is faster than keeping them up to date
(`create_indexes`); and, as `table.column`, those on a column a later hook fills, which that hook creates."""


@validated_dataclass(frozen=True)
class Meta:
    """What the derived database was built from: the ontology's header, and the load that read it.

    The IRIs, title and version info are the upload's, unchecked: a page may link an IRI only if it's `http` or
    `https`, since autoescaping doesn't stop a `javascript:` IRI in an `href` (P-17), and so should an API client.

    Attributes:
        generation: The load job's generation number.
        reasoner: The reasoner the load ran.
        loaded_at: When the load job started; a rebuild after a restart keeps it (`browl.precache.stage.pre_cache`).
        ontology_iri: The ontology's IRI; None if it has none.
        version_iri: Its version IRI; None if it has none.
        title: Its display name (`browl.precache.header.ontology_header`); None if it has none, and pages show the IRI.
        version_info: Its `owl:versionInfo`; None if it has none.
    """

    generation: PositiveInt
    reasoner: Reasoner
    loaded_at: datetime
    ontology_iri: IRI | None = None
    version_iri: IRI | None = None
    title: str | None = None
    version_info: str | None = None


PROPERTY_TYPES = frozenset({EntityType.OBJECT_PROPERTY, EntityType.DATA_PROPERTY, EntityType.ANNOTATION_PROPERTY})
"""The entity types that are properties."""


TYPE_LABELS = {
    EntityType.ONTOLOGY: "Ontology",
    EntityType.CLASS: "Class",
    EntityType.OBJECT_PROPERTY: "Object property",
    EntityType.DATA_PROPERTY: "Data property",
    EntityType.ANNOTATION_PROPERTY: "Annotation property",
    EntityType.NAMED_INDIVIDUAL: "Named individual",
}
"""Each entity type's name, as pages show it."""


@validated_dataclass(frozen=True)
class Entity:
    """A row of the `entity` table.

    Attributes:
        id: The entity's number, by which the other tables refer to it.
        iri: Its IRI.
        type: Its type; an IRI declared with several types has an `Entity` for each.
        path: The path of its URL (`browl.urls.EntityURL`).
        fragment: The fragment of a hash IRI's URL; None for any other.
        display_name: Its display name (DESIGN.md §2.7): its best name value, else its CURIE, else its IRI.
        curie: Its CURIE; None if no prefix covers it.
        undeclared: Whether it's an undeclared annotation property (U-55).
        deprecated: Whether its IRI is deprecated (`owl:deprecated true`, U-46), which every pun of it shares.
    """

    id: int
    iri: IRI
    type: EntityType
    path: str
    fragment: str | None
    display_name: str | None = None
    curie: str | None = None
    undeclared: bool = False
    deprecated: bool = False


def entities_at(connection: sqlite3.Connection, path: str, fragment: str | None = None) -> list[Entity]:
    """Return the entities whose URL has this path and fragment, by IRI then type (the `entity_path` index).

    Several IRIs can share a URL: the `http` and `https` forms of an IRI always do, and so can IRIs that differ only in
    their host's case, or whose native and proxied URLs coincide (`browl.urls.URLMapper`). The page for such a URL lets
    the visitor choose (U-15). An IRI with several types (punning) has an entity for each.
    """
    return entities_where(connection, "path = ? AND fragment IS ?", (path, fragment))


def entities_with_iri(connection: sqlite3.Connection, iri: str) -> list[Entity]:
    """Return the entities with this IRI, one for each of its types, by type (the `entity_iri_type` index)."""
    return entities_where(connection, "iri = ?", (iri,))


def placeholders(values: Collection[object]) -> str:
    """Return a placeholder for each value, for an SQL list."""
    return ", ".join("?" * len(values))


def entities_where(connection: sqlite3.Connection, condition: str, parameters: Collection[Any]) -> list[Entity]:
    """Return the entities that meet an SQL condition on `entity`, by IRI then type.

    Args:
        connection: The derived database.
        condition: The condition, with a `?` for each value.
        parameters: The values.
    """
    rows = connection.execute(
        "SELECT id, iri, type, path, fragment, display_name, curie, undeclared, deprecated FROM entity"
        f" WHERE {condition} ORDER BY iri, type",
        tuple(parameters),
    )
    return [_entity(row) for row in rows]


def _entity(row: tuple[Any, ...]) -> Entity:
    """Return an `entity` row as an `Entity`, its IRI unchecked: the load-time check passed it."""
    return Entity(row[0], IRI.trusted(row[1]), *row[2:])


def is_hash_prefix(connection: sqlite3.Connection, path: str) -> bool:
    """Return whether hash entities have URLs with this path (the `hash_prefix` table)."""
    return connection.execute("SELECT 1 FROM hash_prefix WHERE path = ?", (path,)).fetchone() is not None


class NotCurrentError(Exception):
    """The derived database for a generation is missing, unreadable, or built for another generation or build keys.

    A download raises it too, for a file whose hash the job state lacks (`browl.download`).
    """


def served_load(state: "JobState") -> "ServedLoad":
    """Return the record of a job state's served load, which pages show.

    Raises:
        NotCurrentError: No generation is ready.
    """
    if state.served is None:
        raise NotCurrentError("no generation is ready")
    return state.served


def ready_generation(state: "JobState") -> int:
    """Return a job state's ready generation, the served load's, whose derived database pages read.

    Raises:
        NotCurrentError: No generation is ready.
    """
    return served_load(state).generation


def derived_dir(data_dir: Path) -> Path:
    """Return the directory that holds the derived databases."""
    return data_dir / DERIVED_DIR


def derived_path(data_dir: Path, generation: int) -> Path:
    """Return the path of a generation's derived database."""
    return derived_dir(data_dir) / f"{generation}{_SUFFIX}"


@contextmanager
def build(data_dir: Path, meta: Meta, keys: Mapping[str, str]) -> Iterator[sqlite3.Connection]:
    """Build a generation's derived database, and swap it in atomically once the block exits cleanly.

    The block fills the tables through the connection yielded, which is in a transaction; it needn't commit. It creates
    a table's indexes once it has filled it (`create_indexes`), so it can use them for the rest of the build. On a clean
    exit any indexes not yet created are, the database is analyzed, and the file is synced to disk and renamed to
    `derived_path`, replacing any file there. If the block, or any of that, fails, the temporary file is deleted and
    any file at `derived_path` is left as it was. The connection may be used only on the thread that called `build`.
    However the build ends, its scratch files (`scratch_path`) are deleted.

    Args:
        data_dir: The data directory.
        meta: What the database is built from; stored in its `meta` table.
        keys: Its build keys, by component (`browl.precache.keys.build_keys`); stored in its `build_key` table.

    Yields:
        A connection to the new database, with its tables created and empty but for `meta` and `build_key`.
    """
    path = derived_path(data_dir, meta.generation)
    temp = path.with_name(path.name + _TEMP_SUFFIX)
    path.parent.mkdir(parents=True, exist_ok=True)
    _remove_temporary(path)
    try:
        with closing(sqlite3.connect(temp, isolation_level=None)) as connection:
            # The file is thrown away if anything fails, so there's no need for a journal or for syncing until the end.
            connection.executescript(
                "PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF;"
                f" PRAGMA cache_size = -{BUILD_CACHE_KIB}; PRAGMA threads = {BUILD_THREADS};"
            )
            connection.executescript(SCHEMA)
            connection.execute(
                "INSERT INTO meta (id, generation, ontology_iri, version_iri, title, version_info, reasoner, loaded_at)"
                " VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    meta.generation,
                    meta.ontology_iri,
                    meta.version_iri,
                    meta.title,
                    meta.version_info,
                    str(meta.reasoner),
                    meta.loaded_at.isoformat(),
                ),
            )
            connection.executemany("INSERT INTO build_key (component, key) VALUES (?, ?)", sorted(keys.items()))
            connection.execute("BEGIN")
            yield connection
            if connection.in_transaction:
                connection.execute("COMMIT")
            for group in INDEXES:
                create_indexes(connection, group)
            connection.executescript("PRAGMA analysis_limit = 1000; ANALYZE;")
        replace_durably(temp, path)
    finally:
        _remove_temporary(path)
    logger.info("Built the derived database for generation %d", meta.generation)


def scratch_path(connection: sqlite3.Connection, name: str) -> Path:
    """Return the path of a scratch file, by name, for the build of the database a connection is to.

    It's beside the database, and is deleted at the build's end (`build`), or if that was cut short, with what else it
    left (`remove_others`). Whatever writes or reads it must have ended by then.
    """
    [database] = [file for _, schema, file in connection.execute("PRAGMA database_list") if schema == "main"]
    return Path(f"{database.removesuffix(_TEMP_SUFFIX)}.{name}{_TEMP_SUFFIX}")


def _remove_temporary(path: Path) -> None:
    """Delete the temporary files of the build of a derived database: the database's own, and any scratch files."""
    for temp in path.parent.glob(f"{path.name}.*"):
        if temp.suffix == _TEMP_SUFFIX:
            temp.unlink(missing_ok=True)


def create_indexes(connection: sqlite3.Connection, group: str) -> None:
    """Create a group of secondary indexes (`INDEXES`), those not created yet; do nothing for a table that has none.

    Args:
        connection: The database being built.
        group: A table's name, or `table.column` (`INDEXES`).

    Raises:
        ValueError: There's no such group, and the database has no such table.
    """
    if group not in INDEXES:
        query = "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?"
        if connection.execute(query, (group,)).fetchone() is None:
            raise ValueError(f"the derived database has no table {group!r}")
    for statement in INDEXES.get(group, ()):
        connection.execute(statement)  # IF NOT EXISTS: the build creates any not yet created at its end


def remove_others(data_dir: Path, keep: Collection[int]) -> None:
    """Delete every derived database but `keep`'s, and every temporary file a build left.

    The caller holds the job lock, so no build is running.

    Args:
        data_dir: The data directory.
        keep: The generations whose databases stay.
    """
    directory = derived_dir(data_dir)
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        generation = path.stem if path.suffix == _SUFFIX else ""
        old = generation.isascii() and generation.isdigit() and int(generation) not in keep
        if old or path.suffix == _TEMP_SUFFIX:
            logger.info("Deleting %s", path)
            path.unlink(missing_ok=True)


def connect(data_dir: Path, generation: int, keys: Mapping[str, str]) -> sqlite3.Connection:
    """Open a generation's derived database read-only, after checking that it's current.

    The file is opened as immutable, so reads take no locks: `build` never writes a file at its final name.

    Args:
        data_dir: The data directory.
        generation: The generation.
        keys: The build keys it must have been built with, by component: no more, no fewer.

    Raises:
        NotCurrentError: The file is missing or unreadable, or was built for another generation or with other keys.
    """
    path = derived_path(data_dir, generation)
    if not path.is_file():
        raise NotCurrentError(f"{path} doesn't exist")
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
    try:
        if connection.execute("SELECT 1 FROM sqlite_schema WHERE name = 'build_key'").fetchone() is None:
            raise NotCurrentError(f"{path} has no build keys, so an older browl built it")
        row = connection.execute("SELECT generation FROM meta").fetchone()
        if row is None:
            raise NotCurrentError(f"{path} has no meta row")
        if row[0] != generation:
            raise NotCurrentError(f"{path} was built for generation {row[0]}, not {generation}")
        stored = dict(connection.execute("SELECT component, key FROM build_key"))
        if stored != dict(keys):
            raise NotCurrentError(f"{path} was built with other build keys: {_differences(stored, keys)}")
    except sqlite3.Error as error:
        connection.close()
        raise NotCurrentError(f"{path} can't be read: {error}") from error
    except BaseException:
        connection.close()
        raise
    return connection


def _differences(stored: Mapping[str, str], keys: Mapping[str, str]) -> str:
    """Describe how a file's build keys differ from the ones expected."""
    differences = [
        (label, sorted(names))
        for label, names in [
            ("changed", {name for name in stored.keys() & keys.keys() if stored[name] != keys[name]}),
            ("missing", keys.keys() - stored.keys()),
            ("extra", stored.keys() - keys.keys()),
        ]
        if names
    ]
    return "; ".join(f"{label} {', '.join(names)}" for label, names in differences)


def is_current(data_dir: Path, generation: int, keys: Mapping[str, str]) -> bool:
    """Return whether a generation's derived database exists and was built for it with these build keys (`connect`)."""
    try:
        connection = connect(data_dir, generation, keys)
    except NotCurrentError as error:
        logger.info("The derived database isn't current: %s", error)
        return False
    connection.close()
    return True


def read_type_counts(connection: sqlite3.Connection) -> dict[EntityType, int]:
    """Return how many entities have each type (the `type_count` table); a type with none has no key."""
    return {EntityType(kind): count for kind, count in connection.execute("SELECT type, count FROM type_count")}


def read_axiom_counts(connection: sqlite3.Connection) -> dict[AxiomCountKind, int]:
    """Return how many of the ontology's own axioms there are of each kind (the `axiom_count` table)."""
    return {AxiomCountKind(kind): count for kind, count in connection.execute("SELECT kind, count FROM axiom_count")}


def read_meta(connection: sqlite3.Connection) -> Meta:
    """Return the `meta` row of a derived database."""
    row = connection.execute(
        "SELECT generation, reasoner, loaded_at, ontology_iri, version_iri, title, version_info FROM meta"
    ).fetchone()
    generation, reasoner, loaded_at, ontology_iri, version_iri, title, version_info = row
    return Meta(
        generation,
        reasoner,
        loaded_at,
        IRI.trusted_or_none(ontology_iri),
        IRI.trusted_or_none(version_iri),
        title,
        version_info,
    )


class DerivedReader:
    """A pool of read-only connections to the derived database, for the newest generation asked for.

    A `sqlite3.Connection` mustn't be used by two threads at once, so each read takes an idle connection, or opens
    one, and puts it back when done. Once a newer generation is asked for, the older one's connections are closed: the
    idle ones then, the busy ones when their read ends; and so they are before its file is deleted (`drop`), so none
    outlives that, which would keep the file's space in use. A read of an older generation, e.g. by a request that
    read the job state just before, opens a connection of its own and closes it after.

    Args:
        data_dir: The data directory.
        keys: The build keys a file must have (`connect`).
    """

    def __init__(self, data_dir: Path, keys: Mapping[str, str]) -> None:
        """Hold no connections yet."""
        self.data_dir = data_dir
        self.keys = dict(keys)
        self._lock = threading.Lock()
        self._generation: int | None = None  # the newest asked for
        self._idle: list[sqlite3.Connection] = []  # the newest generation's
        self._closed = False

    async def read[T](self, generation: int, function: Callable[[sqlite3.Connection], T]) -> T:
        """Return a function's result on a connection to a generation's derived database, run in the thread pool.

        Raises:
            NotCurrentError: The database for the generation is not current (`connect`).
        """
        return await asyncio.to_thread(self._read, generation, function)

    def drop(self, keep: Collection[int]) -> None:
        """Close the connections to a generation's database, each busy one when its read ends, unless it's in `keep`."""
        with self._lock:
            if self._generation is None or self._generation in keep:
                return
            self._generation = None
            idle, self._idle = self._idle, []
        _close_all(idle)

    def close(self) -> None:
        """Close every connection, each busy one when its read ends; later reads close theirs after."""
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        _close_all(idle)

    def _read[T](self, generation: int, function: Callable[[sqlite3.Connection], T]) -> T:
        connection = self._take(generation)
        try:
            return function(connection)
        finally:
            self._put_back(generation, connection)

    def _take(self, generation: int) -> sqlite3.Connection:
        """Return an idle connection to a generation's database, or a new one; close older generations' idle ones."""
        stale: list[sqlite3.Connection] = []
        connection = None
        with self._lock:
            if self._generation is None or generation > self._generation:
                self._generation = generation
                stale, self._idle = self._idle, []
            elif generation == self._generation and self._idle:
                connection = self._idle.pop()
        _close_all(stale)
        return connection if connection is not None else connect(self.data_dir, generation, self.keys)

    def _put_back(self, generation: int, connection: sqlite3.Connection) -> None:
        """Keep the connection for the next read if its generation is still the newest; else close it."""
        with self._lock:
            if generation == self._generation and not self._closed:
                self._idle.append(connection)
                return
        _close_all([connection])


class PerGeneration[T]:
    """What's read alike of every generation's derived database, kept for the newest generation asked for.

    It's read once per generation, as a derived database never changes once it's current. Two threads that ask for a
    new generation at once may each read it.

    Args:
        read: Reads it from the database.
    """

    def __init__(self, read: Callable[[sqlite3.Connection], T]) -> None:
        """Hold nothing yet."""
        self._read = read
        self._kept: tuple[int, T] | None = None

    def get(self, generation: int, connection: sqlite3.Connection) -> T:
        """Return a generation's, from an earlier call if it was the newest's, else read through the connection."""
        kept = self._kept
        if kept is not None and kept[0] == generation:
            return kept[1]
        value = self._read(connection)
        if kept is None or kept[0] < generation:
            self._kept = (generation, value)
        return value


def _close_all(connections: Iterable[sqlite3.Connection]) -> None:
    for connection in connections:
        with suppress(sqlite3.Error):
            connection.close()

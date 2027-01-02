"""Search (DESIGN.md §2.6): the `SearchBackend` interface, and its v1 implementation over SQLite, `SqliteSearch`.

Only this module knows the search engine (N-5): pre-caching calls `BACKEND.index`, and pages call a backend's `search`.
"""

import heapq
import itertools
import sqlite3
import sys
import unicodedata
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass
from functools import cache, cached_property, partial
from operator import itemgetter
from typing import TYPE_CHECKING, Annotated, Any, Literal, NamedTuple, Self

from pydantic import AfterValidator, Field, model_validator
from pydantic.dataclasses import dataclass as validated_dataclass

from browl.caches import LRUCache
from browl.derived import DerivedReader, PerGeneration, placeholders
from browl.enums import EntityType, SearchMatchedBy
from browl.names import LAST_CHAR, language_ranks, normalize, word_starts
from browl.rdf import IRI

if TYPE_CHECKING:
    from browl.precache.core import PreCacheContext
    from browl.search_pool import SearchPool

type SearchMatch = Literal["exact", "phrase", "any-order"]
"""How a query's text matches values (`SearchQuery.match`)."""

RETRY_AFTER_S = 5
"""The `Retry-After` of a search that can't be answered now (`SearchUnavailableError`), in seconds."""

SEARCH_LIMIT = 10
"""How many results a query returns by default."""

MAX_LIMIT = 100
"""The most results a query may ask for at once."""

MAX_OFFSET = 1000
"""The most results a query may skip: paging deeper reads more of the index for each page."""

MAX_COUNT = MAX_OFFSET + MAX_LIMIT + 1
"""The most results a query may count (`SearchQuery.count_to`): those of its deepest page, and one more."""

MAX_QUERY_CHARS = 1000
"""The longest query text."""

MAX_CHUNKS = 10
"""The most different chunks (`chunks`) a query in any order may have: each adds the seeks that count its matches."""

COMMON_SHARE = 0.1
"""A name-like value on more than this share of the ontology's entities, and on at least `COMMON_MIN`, is _common_: too
common to tell entities apart, so it isn't indexed by entity, only counted (`common_value`)."""

COMMON_MIN = 1000
"""The fewest entities a common value is on, so a small ontology's values are always indexed."""

KEY_CHARS = 256
"""How many characters of a normalized value, and of the value, the index's key holds. A query seeks each lane at each
length up to this, at most, however long its values are; longer values rank among themselves by these characters."""


def encodable(text: str) -> str:
    """Return the text if it encodes as UTF-8; it doesn't if it has a lone surrogate, which a JSON string can carry.

    Raises:
        ValueError: It doesn't.
    """
    try:
        text.encode()
    except UnicodeEncodeError as error:
        raise ValueError("the text isn't valid Unicode") from error
    return text


def chunks(text: str) -> list[str]:
    """Return the chunks of a query in any order: its text, normalized, split at whitespace alone, each once.

    Examples:
        >>> chunks("CT-chest  with-contrast ct-chest")
        ['ct-chest', 'with-contrast']
    """
    return list(dict.fromkeys(normalize(text).split()))


def reorderable(wanted: Sequence[str]) -> bool:
    """Return whether chunks can be searched for in any order: there are several, but not too many."""
    return 1 < len(wanted) <= MAX_CHUNKS


@validated_dataclass(frozen=True)
class SearchQuery:
    """A search (U-10): values whose start or a word's matches the text (U-19), ignoring case and accents (U-11).

    A word starts after a character that isn't a letter or digit (`word_starts`),
    within a value's first `MAX_QUERY_CHARS` normalized characters. The text also finds the entity it's the IRI or
    CURIE of, and the entities whose CURIEs start with it, or whose CURIE's local part does, as a word; text without a
    colon also completes the CURIEs whose prefix starts with it (U-21, `SearchMatchedBy`).

    Attributes:
        text: What the values, or their later words, start with; leading whitespace is ignored, and a query of only
            whitespace finds nothing.
        types: The entity types to find; None for all, and an empty set for none.
        properties: The properties (IRIs) whose values to search; None for those searched by default (names, IDs and
            synonyms, `SearchProperty.by_default`), and an empty set for none. A prose property's values aren't in
            this index, so it finds nothing. CURIEs and IRIs are matched whatever it says.
        order: The properties to walk first, in this order (§2.6, rule 3); then those searched by default, then the
            rest, each by label (`SearchProperty.label`).
        entailed: Whether values entailed through a sub-property count too, or only direct ones: a chosen property's
            sub-properties' values, transitively, rank after its own (rule 5).
        deprecated: Whether the entities found are deprecated; None for either (U-57). It applies however they match,
            by their exact IRI too, and to the counts of common values.
        match: How the text matches. Exact matches always come first: a value that is the whole text once normalized,
            or an entity's IRI or CURIE.
            - `exact`: those alone.
            - `phrase`: then values that have the text as a phrase, whose last word may be only the start of one.
            - `any-order`: then values that have all the text's chunks (`chunks`), at most `MAX_CHUNKS`, those that have
              them as a phrase first. Each chunk matches as a phrase does, but only complete words, the last one too.
        limit: How many results to return.
        offset: How many of the best results to skip, for paging.
        count_to: How many results to count, at most, for `SearchResults.count`; 0 to count none, so a query reads
            only as many as it returns. Counting reads every result up to it.
    """

    text: Annotated[str, Field(max_length=MAX_QUERY_CHARS), AfterValidator(encodable)]
    types: frozenset[EntityType] | None = None
    properties: frozenset[str] | None = None
    order: tuple[str, ...] = ()
    entailed: bool = True
    deprecated: bool | None = None
    match: SearchMatch = "phrase"
    limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] = SEARCH_LIMIT
    offset: Annotated[int, Field(ge=0, le=MAX_OFFSET)] = 0
    count_to: Annotated[int, Field(ge=0, le=MAX_COUNT)] = 0

    @model_validator(mode="after")
    def _check_chunks(self) -> Self:
        """Refuse a query in any order with too many chunks."""
        if len(self.chunks) > MAX_CHUNKS:
            raise ValueError(f"a query in any order has at most {MAX_CHUNKS} different words")
        return self

    @cached_property
    def chunks(self) -> list[str]:
        """Return its text's chunks (`chunks`), if it's in any order; else none."""
        return chunks(self.text) if self.match == "any-order" else []


@dataclass(frozen=True)
class SearchHit:
    """An IRI that matches, with its best-matching value (U-12).

    Attributes:
        iri: The IRI; a punned IRI is one hit.
        types: Its types that the query's filter allows, in `EntityType` order.
        value: Its best-matching value, as written; for a match by CURIE, the CURIE, with the prefix as the site maps
            it; for a match by IRI, the IRI.
        property: The IRI of the property that value is asserted with; None for a match by CURIE or IRI.
        language: That value's language tag, lowercased; None if it has none.
        exact: Whether the value is the whole query, rather than a prefix match.
        word_start: Where in the normalized value (`browl.names.normalize`) the match starts: 0 if the value starts with
            the query, else the start of the later word that does (`word_starts`), or of a CURIE's local part. For
            chunks matched apart (`SearchQuery.match`), the first one's start.
        by: What it matched by.
    """

    iri: IRI
    types: tuple[EntityType, ...]
    value: str
    property: IRI | None
    language: str | None
    exact: bool
    word_start: int
    by: SearchMatchedBy = SearchMatchedBy.VALUE


@dataclass(frozen=True)
class SearchProperty:
    """A property with values in the served ontology (§2.6, Every annotation property).

    Attributes:
        iri: Its IRI.
        name: Its display name; None if it isn't an entity (e.g. a synonym property the ontology doesn't use).
        curie: Its CURIE, as its entity page gives it (`entity.curie`), or if it isn't an entity, by the same rule;
            None if no prefix covers it.
        prose: Whether it's prose, rather than name-like: prose isn't in the lane index.
        by_default: Whether a query searches it when it names no properties.
        values: How many values it has, on declared entities; a property searched by default, or with sub-properties
            that have values, is listed even with none.
        sub_values: How many values its sub-properties have, transitively, which a search of it with entailed values
            also reaches.
    """

    iri: IRI
    name: str | None
    curie: str | None
    prose: bool
    by_default: bool
    values: int
    sub_values: int

    @property
    def label(self) -> str:
        """Return its display name, else its CURIE, else its IRI."""
        return self.name or self.curie or self.iri


@dataclass(frozen=True)
class CommonValue:
    """A common value that matches a query: on too many entities to list them, so only counted (§2.6, Common values).

    Attributes:
        value: The value, as written.
        property: The IRI of the property it's asserted with.
        counts: For each entity type it's on, in `EntityType` order: the type, how many entities of that type have it,
            and how many entities that type has. Only the types and entities the query's filters allow count.
        exact: Whether the value is the whole query, rather than a prefix match.
    """

    value: str
    property: IRI
    counts: tuple[tuple[EntityType, int, int], ...]
    exact: bool


@dataclass(frozen=True)
class SearchResults:
    """A page of a search's results, best first.

    Attributes:
        hits: The results.
        more: Whether there are more after them.
        count: How many results there are, up to the query's `SearchQuery.count_to`, which it is if there are as
            many or more; None if the query counts none.
        common: The common values that match, best first, which no hit lists: given with the first page only.
    """

    hits: tuple[SearchHit, ...]
    more: bool
    common: tuple[CommonValue, ...] = ()
    count: int | None = None


class SearchUnavailableError(Exception):
    """A search can't be answered now, though another could be; its message is for whoever searched."""


class SearchBusyError(SearchUnavailableError):
    """Too many searches are running."""

    def __init__(self) -> None:
        """Say so."""
        super().__init__("Search is busy. Try again in a moment.")


class SearchTooLongError(SearchUnavailableError):
    """A search was stopped, as it took too long."""

    def __init__(self) -> None:
        """Say so."""
        super().__init__("The search took too long. Try again, or use less common words.")


class SearchBackend(ABC):
    """A search engine: indexes the annotation values during pre-caching, and answers queries (N-5).

    Args:
        reader: Reads the derived database.
        pool: Runs the slow searches in worker processes; without one, they run where the others do.
    """

    def __init__(self, reader: DerivedReader, pool: "SearchPool | None" = None) -> None:
        """Read through the reader, and the pool if there's one."""
        self.reader = reader
        self.pool = pool

    @staticmethod
    @abstractmethod
    async def index(context: "PreCacheContext") -> None:
        """Index the new generation's name-like values, during pre-caching, once `annotation_value` is filled."""

    @abstractmethod
    async def search(self, generation: int, query: SearchQuery) -> SearchResults:
        """Return a page of a query's results in a generation, ranked by §2.6.

        Raises:
            NotCurrentError: The generation's derived database isn't current.
            SearchUnavailableError: It can't be answered now.
        """

    @abstractmethod
    async def properties(self, generation: int, order: Sequence[str] = ()) -> list[SearchProperty]:
        """Return the properties search knows in a generation, in a query's walk order (`SearchQuery.order`).

        Raises:
            NotCurrentError: The generation's derived database isn't current.
        """


KEPT_SEARCHES = 200
"""How many searches in any order are kept (`SqliteSearch.search`), so that opening the results page doesn't repeat the
suggestions' search."""

KEPT_SEARCHES_BYTES = 8 * 1024 * 1024
"""The most memory the searches kept take, about (`_results_size`); one takes at most an eighth of it."""


def _results_size(key: object, results: SearchResults) -> int:
    """Return about how many bytes a kept search takes: its strings, which may be long, and a little for each result."""
    texts = [text for hit in results.hits for text in (hit.iri, hit.value)]
    texts += [text for common in results.common for text in (common.property, common.value)]
    return sum(sys.getsizeof(text) + 200 for text in texts)


class SqliteSearch(SearchBackend):
    """Search over the derived database's `search_value` table, keyed in ranking order (DESIGN.md §2.6).

    What every query reads alike (`Fixed`) is read once per generation and kept for the newest: a generation's
    derived database never changes once it's current, and only a current one is read. A query of several words in any
    order runs in the pool, if there's one, as it's mostly Python; the others in the thread pool, as they're mostly
    SQLite, which releases the GIL.
    """

    def __init__(self, reader: DerivedReader, pool: "SearchPool | None" = None) -> None:
        """Read through the reader, and the pool if there's one, with nothing kept yet."""
        super().__init__(reader, pool)
        self._fixed = PerGeneration(Fixed.read)
        self._kept: LRUCache[tuple[int, SearchQuery], SearchResults] = LRUCache(
            KEPT_SEARCHES, KEPT_SEARCHES_BYTES, _results_size, KEPT_SEARCHES_BYTES // 8
        )

    @staticmethod
    async def index(context: "PreCacheContext") -> None:
        """Fill `search_value` and `search_lane` from `annotation_value`'s name-like values (`fill_index`).

        Then `search_local_part`, from the CURIEs the names hook set (`fill_local_parts`).
        """
        ranking = context.job.settings.language_ranking
        await context.db.run(lambda connection: fill_index(connection, ranking))
        await context.db.run(fill_local_parts)

    async def search(self, generation: int, query: SearchQuery) -> SearchResults:
        """Return a page of a query's results in a generation (`search`).

        Those of several words in any order are kept for the same query again.
        """
        if len(query.chunks) < 2:
            return await self._search(generation, query)
        key = (generation, query)
        results = self._kept.get(key)
        if results is None:
            search_in = self._search if self.pool is None else self.pool.search
            results = await search_in(generation, query)
            self._kept.put(key, results)
        return results

    async def _search(self, generation: int, query: SearchQuery) -> SearchResults:
        """Search in the thread pool."""
        return await self.reader.read(
            generation, lambda connection: search(connection, query, self._fixed.get(generation, connection))
        )

    async def properties(self, generation: int, order: Sequence[str] = ()) -> list[SearchProperty]:
        """Return the properties search knows in a generation, in walk order (`search_properties`)."""
        fixed = await self.reader.read(generation, lambda connection: self._fixed.get(generation, connection))
        return [found for _, found in _walk(fixed.properties, order)]


BACKEND: type[SearchBackend] = SqliteSearch
"""The search engine in use, whose `index` pre-caching calls."""


def fill_index(connection: sqlite3.Connection, ranking: Sequence[str]) -> None:
    """Fill the index from `annotation_value`'s values of the properties that aren't prose, by the language ranking.

    Each value gets a row for the whole value, and a word row for each later word start (`_keys`), in its property's
    lanes. A value that normalizes to nothing (e.g. only whitespace or combining marks) is left out, as no query
    matches it. Of an entity's values that differ only in language tags that rank alike, one is kept. A common value
    (`COMMON_SHARE`) gets no rows, only its counts in `common_value` (`_fill_common`).
    """
    _fill_common(connection)
    # Keys are cut in Python, in one pass: SQLite's length() and substr() stop at a NUL, which a literal may hold, and
    # calling Python functions from SQL for each row took about 10 s longer on NCBITaxon (research/P-41).
    connection.execute(
        "CREATE TEMP TABLE search_key (source INTEGER NOT NULL, word INTEGER NOT NULL, length INTEGER NOT NULL,"
        " key TEXT NOT NULL, value TEXT NOT NULL, key_rest TEXT, value_rest TEXT, word_start INTEGER NOT NULL)"
    )
    try:
        values = connection.execute(
            "SELECT v.rowid, v.value FROM annotation_value AS v JOIN search_property AS p ON p.id = v.property"
            " WHERE NOT p.prose AND NOT EXISTS"
            "  (SELECT 1 FROM common_value AS c WHERE c.property = v.property AND c.value = v.value)"
        )
        connection.executemany("INSERT INTO search_key VALUES (?, ?, ?, ?, ?, ?, ?, ?)", _keys(values))
        tags = connection.execute(
            "SELECT DISTINCT language FROM annotation_value"
            " WHERE property IN (SELECT id FROM search_property WHERE NOT prose)"
        ).fetchall()
        with language_ranks(connection, [tag for (tag,) in tags], ranking):
            # Grouping by the key keeps one row of an entity's value in languages that rank alike, the first tag's.
            connection.execute(
                "INSERT INTO search_value"
                " SELECT entity.type, v.property, l.rank, k.word, k.length, k.key, k.value, entity.deprecated,"
                "  v.entity, min(k.key_rest), min(k.value_rest), min(v.language), k.word_start"
                " FROM search_key AS k JOIN annotation_value AS v ON v.rowid = k.source"
                " JOIN entity ON entity.id = v.entity JOIN language_rank AS l ON l.language IS v.language"
                " GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 13"
                " ORDER BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 13"
            )
            connection.execute(
                "INSERT INTO search_lane SELECT type, property, language_rank, word, max(length) FROM search_value"
                " GROUP BY type, property, language_rank, word"
            )
    finally:
        connection.execute("DROP TABLE search_key")


def fill_local_parts(connection: sqlite3.Connection) -> None:
    """Fill `search_local_part` from the entities' CURIEs (`entity.curie`): each local part, normalized, by type.

    Within a local part, the deprecated entities' rows come last (`entity.deprecated`, §2.6 rule 8).

    The local part is what follows the CURIE's first colon, as a prefix's name has none. Its key is normalized as a
    value's (`browl.names.normalize`), at most `MAX_QUERY_CHARS` characters, as no query compares more; one that
    normalizes to nothing gets no row. The rows are staged, then inserted in key order, as SQLite sorts them faster
    than a `WITHOUT ROWID` table takes them out of order.
    """
    connection.execute(
        "CREATE TEMP TABLE local_part_key"
        " (type TEXT NOT NULL, normalized TEXT NOT NULL, deprecated INTEGER NOT NULL, entity INTEGER NOT NULL)"
    )
    try:
        rows = connection.execute("SELECT type, curie, deprecated, id FROM entity WHERE curie IS NOT NULL")
        connection.executemany(
            "INSERT INTO local_part_key VALUES (?, ?, ?, ?)",
            (
                (kind, key, deprecated, entity)
                for kind, curie, deprecated, entity in rows
                if (key := normalize(curie.partition(":")[2])[:MAX_QUERY_CHARS])
            ),
        )
        connection.execute("INSERT INTO search_local_part SELECT * FROM local_part_key ORDER BY 1, 2, 3, 4")
    finally:
        connection.execute("DROP TABLE local_part_key")


def _fill_common(connection: sqlite3.Connection) -> None:
    """Fill `common_value` with the common name-like values: each with, per entity type, its entities and the type's.

    A value is counted by its lexical form, whatever its languages, and its entities are `entity` rows, as are the
    total's: a punned IRI counts once per type, as the counts shown are per type. The deprecated ones are counted apart
    too. Found by one pass over the name-like values, grouped, then one more over every value, joined to the common
    ones, and to `entity` for the types.
    """
    total = connection.execute("SELECT count(*) FROM entity").fetchone()[0]
    least = max(COMMON_MIN, int(total * COMMON_SHARE) + 1)
    common = connection.execute(
        "SELECT v.property, v.value FROM annotation_value AS v JOIN search_property AS p ON p.id = v.property"
        " WHERE NOT p.prose GROUP BY v.property, v.value HAVING count(DISTINCT v.entity) >= ?",
        (least,),
    ).fetchall()
    if not common:
        return
    of_type = {
        kind: (count, deprecated)
        for kind, count, deprecated in connection.execute(
            "SELECT type, count(*), sum(deprecated) FROM entity GROUP BY type"
        )
    }
    connection.execute("CREATE TEMP TABLE common_key (property INTEGER NOT NULL, value TEXT NOT NULL)")
    try:
        connection.executemany("INSERT INTO common_key VALUES (?, ?)", common)
        rows = connection.execute(
            "SELECT v.property, v.value, entity.type, count(DISTINCT v.entity),"
            " count(DISTINCT CASE WHEN entity.deprecated THEN v.entity END) FROM annotation_value AS v"
            " JOIN common_key AS k ON k.property = v.property AND k.value = v.value"
            " JOIN entity ON entity.id = v.entity GROUP BY 1, 2, 3"
        ).fetchall()
    finally:
        connection.execute("DROP TABLE common_key")
    connection.executemany(
        "INSERT INTO common_value"
        " (property, value, type, normalized, entities, deprecated_entities, of_type, deprecated_of_type)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        sorted((p, value, kind, normalize(value), n, old, *of_type[kind]) for p, value, kind, n, old in rows),
    )


type _Key = tuple[int, bool, int, str, str, str | None, str | None, int]


def _keys(values: Iterator[tuple[int, str]]) -> Iterator[_Key]:
    """Yield the index's keys of `annotation_value` rows: the whole value's, then one per later word start.

    A word row's key is the normalized value from its word on, at most `MAX_QUERY_CHARS` characters, as no query
    compares more, and it holds only the value's first `KEY_CHARS` characters; a hit reads the rest from
    `annotation_value`. Only word starts within the first `MAX_QUERY_CHARS` normalized characters get one, so a value's
    rows hold at most about `MAX_QUERY_CHARS` ** 2 / 2 characters, however long it is. A value that normalizes to
    nothing gets none.

    Args:
        values: The rows, as (row id, value).

    Yields:
        Keys as (row id, word, key length, key, value, rest of key, rest of value, word start), with at most
        `KEY_CHARS` characters of the key and of the value, and the rest None if there's none.
    """
    for source, value in values:
        normalized = normalize(value)
        if not normalized:
            continue
        yield source, False, min(len(normalized), KEY_CHARS), *_cut(normalized, value), 0
        for start in word_starts(normalized[:MAX_QUERY_CHARS]):
            key = normalized[start : start + MAX_QUERY_CHARS]
            yield source, True, min(len(key), KEY_CHARS), *_cut(key, value[:KEY_CHARS]), start


def _cut(key: str, value: str) -> tuple[str, str, str | None, str | None]:
    """Return a key's and a value's first `KEY_CHARS` characters, then the rest of each; None if there's none."""
    return key[:KEY_CHARS], value[:KEY_CHARS], key[KEY_CHARS:] or None, value[KEY_CHARS:] or None


class _Lane(NamedTuple):
    """A lane of `search_value`: its rows of one type, property, language rank and word, and its place in a query.

    Its values are stored by length, then normalized value, then value, then deprecated last (rule 8), so a query reads
    its matches of one length in rank order.

    Attributes:
        type: Its entities' type.
        property: Its property's id (`search_property.id`).
        language_rank: Its languages' rank by `LANGUAGE_RANKING`, from 0; languages that rank alike share one.
        word: Whether its rows are word rows, keyed from a later word start, rather than whole values.
        max_length: Its longest normalized value's length, at most `KEY_CHARS`.
        iri: Its property's IRI.
        rank: Its place in the query's walk: the position of the chosen property it's searched for (rule 3).
        entailed: Whether it's searched as a sub-property of that chosen property, rather than as the property itself.
    """

    type: EntityType
    property: int
    language_rank: int
    word: bool
    max_length: int
    iri: IRI
    rank: int
    entailed: bool

    def tier(self) -> tuple[bool, int, int, bool]:
        """Return its rank among the query's lanes (§2.6, rules 2-5); a tier's lanes tie."""
        return self.word, self.rank, self.language_rank, self.entailed


class _Match(NamedTuple):
    normalized: str
    value: str
    iri: str
    entity: int
    language: str | None
    word_start: int
    lane: _Lane
    deprecated: bool

    def rank(self) -> tuple[str, str, bool]:
        """Return its rank among a tier's matches of one length, in `search_value`'s order (rules 7 and 8)."""
        return self.normalized[:KEY_CHARS], self.value[:KEY_CHARS], self.deprecated


class _IdMatch(NamedTuple):
    """A match by an entity's CURIE or IRI: its IRI, the CURIE or IRI matched (`SearchHit.value`), and which.

    `word_start` is where the match starts in the normalized value (`SearchHit.word_start`), a local part's start.
    """

    iri: str
    value: str
    by: SearchMatchedBy
    word_start: int = 0


class _Seek(NamedTuple):
    """A query that seeks a table's rows by a key's start, in rank order, for any deprecation filter (`filtered`).

    Attributes:
        sql: The query, with `{index}` after the table's name, and `{deprecation}` after its other conditions.
        column: The table's column that says whether an entity is deprecated.
        partial: The table's index of the deprecated entities' rows alone (`browl.derived.INDEXES`).
    """

    sql: str
    column: str
    partial: str

    def filtered(self, deprecated: bool | None) -> str:
        """Return the query for the entities a filter (`SearchQuery.deprecated`) allows.

        For the deprecated, it names their index, or SQLite might read past every current match to find them: its
        planner chose the whole table's on a small one.
        """
        if deprecated is None:
            return self.sql.format(index="", deprecation="")
        index = f" INDEXED BY {self.partial}" if deprecated else ""
        return self.sql.format(index=index, deprecation=f" AND {self.column} = {deprecated:d}")


_MATCHES = _Seek(
    "SELECT s.normalized, s.normalized_rest, s.value, s.value_rest, entity.iri, s.entity, s.language, s.word_start,"
    " s.deprecated FROM search_value AS s{index} JOIN entity ON entity.id = s.entity"
    " WHERE s.type = ? AND s.property = ? AND s.language_rank = ? AND s.word = ? AND s.length = ?"
    " AND s.normalized >= ? AND s.normalized < ?{deprecation}"
    " ORDER BY s.normalized, s.value, s.deprecated, s.entity, s.word_start",
    column="s.deprecated",
    partial="search_value_deprecated",
)
"""A lane's values of a length whose key starts with a key, in rank order."""

_CHUNK_SEEK = (
    "WITH RECURSIVE lengths (length) AS (SELECT ? UNION ALL SELECT length + 1 FROM lengths WHERE length < ?)"
    " SELECT {columns} FROM lengths CROSS JOIN search_value AS s{{index}}"
    " WHERE s.type = ? AND s.property = ? AND s.language_rank = ? AND s.word = ? AND s.length = lengths.length"
    " AND s.normalized >= ? AND s.normalized < ?{{deprecation}}"
)
"""A lane's values of any length whose key starts with a key, in no useful order: one seek per length."""

_CHUNK_COUNT = _Seek(
    f"SELECT count(*) FROM ({_CHUNK_SEEK.format(columns='1')} LIMIT ?)",
    column="s.deprecated",
    partial="search_value_deprecated",
)
"""How many values `_CHUNK_ROWS` gives, counting no further than a limit."""

_CHUNK_ROWS = _Seek(
    _CHUNK_SEEK.format(
        columns="s.normalized, s.normalized_rest, s.value, s.value_rest, '', s.entity, s.language, s.word_start,"
        " s.deprecated"
    ),
    column="s.deprecated",
    partial="search_value_deprecated",
)
"""The values that may have a chunk, as `_rows` reads them, but without IRIs, as most values lack the other chunks."""

_FIRST_COUNT = 1000
"""How far each chunk's matches are counted at first, to find the rarest chunk (`_rarest`)."""


def _spans(text: str, whole: bool) -> list[tuple[str, str]]:
    """Return the ranges of keys, each from one up to another, that start with normalized text, in order.

    With `whole`, they leave out the keys where an ASCII letter or digit continues the text's last word, so a common
    start of words, such as "a", doesn't read them all. One that another character continues is left to `_ends_word`.

    Examples:
        >>> [(start, end) for start, end in _spans("a", whole=True)][:2]
        [('a', 'a0'), ('a:', 'aa')]
    """
    key = text[:KEY_CHARS]
    if not whole or len(text) >= KEY_CHARS or not text[-1].isalnum():
        return [(key, key + LAST_CHAR)]
    # The ASCII characters before, between and after the digits and the lowercase letters; folding leaves no capitals.
    return [(key, key + "0"), (key + ":", key + "a"), (key + "{", key + LAST_CHAR)]


def _ends_word(normalized: str, end: int) -> bool:
    """Return whether a match that ends there in a normalized value ends with a complete word, or with no word."""
    return end >= len(normalized) or not (normalized[end - 1].isalnum() and normalized[end].isalnum())


def _chunk_start(normalized: str, chunk: str) -> int | None:
    """Return where a normalized value first has a chunk as complete words; None if it doesn't.

    As in the index, a chunk starts where the value does, or where a later word does (`word_starts`).

    Examples:
        >>> _chunk_start("lobes of lobe", "lobe"), _chunk_start("lobes", "lobe"), _chunk_start("x (adult)", "adult")
        (9, None, 3)
    """
    start = normalized.find(chunk)
    while 0 <= start < MAX_QUERY_CHARS:
        starts = start == 0 or (chunk[0].isalnum() and not normalized[start - 1].isalnum())
        if starts and _ends_word(normalized, start + len(chunk)):
            return start
        start = normalized.find(chunk, start + 1)
    return None


def _chunks_start(normalized: str, wanted: Sequence[str]) -> int | None:
    """Return where the first of the chunks starts in a normalized value; None unless it has them all."""
    first = len(normalized)
    for chunk in wanted:
        start = _chunk_start(normalized, chunk)
        if start is None:
            return None
        first = min(first, start)
    return first


def chunk_matches(normalized: str, wanted: Sequence[str]) -> list[tuple[int, str]]:
    """Return where a normalized value first has each of the chunks it has, and the text there, in order, to mark.

    Chunks that overlap are one match.

    Examples:
        >>> chunk_matches("lobe of lung", ["lung", "lobe"]), chunk_matches("ct-chest", ["ct", "ct-chest"])
        ([(0, 'lobe'), (8, 'lung')], [(0, 'ct-chest')])
    """
    found = sorted(
        (start, start + len(chunk)) for chunk in wanted if (start := _chunk_start(normalized, chunk)) is not None
    )
    spans: list[tuple[int, int]] = []
    for start, end in found:
        if spans and start < spans[-1][1]:
            spans[-1] = spans[-1][0], max(end, spans[-1][1])
        else:
            spans.append((start, end))
    return [(start, normalized[start:end]) for start, end in spans]


def _chunk_seeks(lanes: Sequence[_Lane], chunk: str) -> Iterator[tuple[_Lane, tuple[object, ...]]]:
    """Yield the lanes that may have a chunk, with the parameters of each seek of them (`_CHUNK_SEEK`)."""
    length = min(len(chunk), KEY_CHARS)
    for lane in lanes:
        if length <= lane.max_length:
            for span in _spans(chunk, whole=True):
                yield (
                    lane,
                    (length, lane.max_length, lane.type, lane.property, lane.language_rank, lane.word, *span),
                )


def _rarest(connection: sqlite3.Connection, lanes: Sequence[_Lane], wanted: Sequence[str], sql: str) -> str:
    """Return the chunk with the fewest matches in the lanes.

    Every chunk's are counted up to a limit, which grows until one has fewer, so counting reads few more of a common
    chunk's matches than the rarest has.
    """

    def count(chunk: str, limit: int) -> int:
        found = 0
        for _, params in _chunk_seeks(lanes, chunk):
            found += connection.execute(sql, (*params, limit - found)).fetchone()[0]
            if found >= limit:
                break
        return found

    limit = _FIRST_COUNT
    while True:
        counts = {chunk: count(chunk, limit) for chunk in wanted}
        rarest = min(counts, key=counts.__getitem__)
        if counts[rarest] < limit:
            return rarest
        limit *= 8


class _LongValue(NamedTuple):
    """A value that an index row may hold only the start of, with where its first chunk starts (`_chunks_start`)."""

    value: str
    language: str | None
    normalized: str
    word_start: int


def _long_values(
    connection: sqlite3.Connection, wanted: Sequence[str], entity: int, property_id: int
) -> dict[str, list[_LongValue]]:
    """Return an entity's values of a property that have all the chunks and fill a row's `value`, by what it holds.

    A row can stand for several: values of languages that rank alike, with the same first `KEY_CHARS` characters
    (`fill_index`).
    """
    found: dict[str, list[_LongValue]] = {}
    rows = connection.execute(
        "SELECT value, language FROM annotation_value WHERE entity = ? AND property = ? ORDER BY value, language",
        (entity, property_id),
    )
    for value, language in rows:
        if len(value) >= KEY_CHARS:
            normalized = normalize(value)
            start = _chunks_start(normalized, wanted)
            if start is not None:
                found.setdefault(value[:KEY_CHARS], []).append(_LongValue(value, language, normalized, start))
    return found


def _any_order_matches(
    connection: sqlite3.Connection, lanes: Sequence[_Lane], wanted: Sequence[str], deprecated: bool | None
) -> Generator[_Match]:
    """Yield the values that have all the chunks, in any order, ranked by §2.6's rules 3 to 8.

    It reads every value with the rarest chunk, looks for the others in each, and sorts those that have them: no index
    has them in rank order. A value's length is the whole value's, wherever its chunks are, so rule 2 doesn't apply.
    Each entity's long values are read once (`_long_values`), however many of their words are the rarest chunk.
    """
    rarest = _rarest(connection, lanes, wanted, _CHUNK_COUNT.filtered(deprecated))
    sql = _CHUNK_ROWS.filtered(deprecated)
    long_values = cache(partial(_long_values, connection, wanted))

    def whole_values(row: _Match) -> Iterator[_Match]:
        """Yield the values a row stands for that have all the chunks."""
        if len(row.value) < KEY_CHARS:
            normalized = normalize(row.value) if row.lane.word else row.normalized
            start = _chunks_start(normalized, wanted)
            if start is not None:
                yield row._replace(normalized=normalized, word_start=start)
        else:
            for found in long_values(row.entity, row.lane.property).get(row.value[:KEY_CHARS], ()):
                yield row._replace(**found._asdict())

    ranked: dict[int, tuple[tuple[object, ...], _Match]] = {}
    for lane, params in _chunk_seeks(lanes, rarest):
        tier = lane.rank, lane.language_rank, lane.entailed
        for row in _rows(connection.execute(sql, params), lane):
            for match in whole_values(row):
                other = match.language != row.language  # the row's first, for a value with both
                rank = (*tier, len(match.normalized), *match.rank(), lane.type, match.entity, other)
                if match.entity not in ranked or rank < ranked[match.entity][0]:
                    ranked[match.entity] = rank, match
    for _, match in sorted(ranked.values(), key=itemgetter(0)):
        (iri,) = connection.execute("SELECT iri FROM entity WHERE id = ?", (match.entity,)).fetchone()
        yield match._replace(iri=iri)


def search(connection: sqlite3.Connection, query: SearchQuery, fixed: "Fixed | None" = None) -> SearchResults:
    """Return a page of a query's results, ranked by §2.6, one per IRI with its best-matching value.

    Values rank by §2.6's rules, a word match as the normalized value from its word on. Values longer than `KEY_CHARS`
    rank among themselves by their first `KEY_CHARS` characters. An IRI ranks by its best value; IRIs with the same
    best value keep an order that's arbitrary but the same for every query. An entity whose IRI or CURIE the text is
    comes before them all, and the entities whose CURIEs start with it come after the exact matches, by CURIE
    (`_curie`, `_exact_ids`, `_curie_completions`). After every value come the entities whose CURIE's local part
    starts with the text, as a later word (`_local_part_matches`), then, for text without a colon, those whose CURIE's
    prefix does (`_prefix_completions`). Text that ends in whitespace, a finished word, completes no CURIE. A deprecated
    IRI ranks after those whose best match ties with its (rule 8), as the indexes store it (`search_value`,
    `search_local_part`).

    A query in any order (`SearchQuery.match`) takes its chunks as a phrase first, the same way but matching
    complete words alone, so it completes no CURIE; then come the values that have them in any order
    (`_any_order_matches`). A single chunk is only a phrase.

    Args:
        connection: A connection to the derived database.
        query: The query.
        fixed: What every query reads alike in the database, if it's been read (`Fixed`); else it's read.
    """
    text = normalize(query.text)
    any_order = query.match == "any-order"
    if any_order:  # one chunk repeated is that chunk
        text = " ".join(query.chunks if len(query.chunks) == 1 else text.split())
    empty_count = 0 if query.count_to else None
    if not text:
        return SearchResults((), more=False, count=empty_count)
    if fixed is None:
        fixed = Fixed.read(connection)
    lanes, places, iris = _lanes(fixed, query)
    common = _common(fixed, query, text, places, iris) if query.offset == 0 else ()
    kinds = [kind for kind in EntityType if query.types is None or kind in query.types]
    typed = query.text.strip()
    curie = _curie(typed, fixed.prefixes)
    wanted = max(query.offset + query.limit + 1, query.count_to)  # one more, to tell whether there are more
    best: dict[str, tuple[_Match | _IdMatch, bool]] = {}

    def take(matches: Generator[_Match | _IdMatch], exact: bool) -> bool:
        """Keep each new IRI's first match; return whether there are enough.

        The matches are closed when it returns, so the cursors of a length left part-read are closed then.
        """
        with closing(matches):
            for match in matches:
                if match.iri not in best:
                    best[match.iri] = (match, exact)
                    if len(best) >= wanted:
                        return True
        return False

    tiers = [list(group) for _, group in itertools.groupby(lanes, key=_Lane.tier)]
    key_length = min(len(text), KEY_CHARS)
    # Only a single chunk starts enough longer words to be worth three seeks rather than one.
    spans = _spans(text, whole=len(query.chunks) == 1)

    def matches(tier: list[_Lane], length: int) -> Generator[_Match]:
        return _tier_matches(connection, tier, spans, length, query.deprecated)

    whole = [tier for tier in tiers if not tier[0].word]
    exact_matches = (match for tier in whole for match in matches(tier, key_length) if match.normalized == text)

    def prefix_matches() -> Generator[_Match]:
        for tier in tiers:
            # A word row whose key is the query itself isn't an exact match, as the value is longer.
            word = tier[0].word
            first = len(text) if word else len(text) + 1
            for length in range(min(first, KEY_CHARS), max(lane.max_length for lane in tier) + 1):
                with closing(matches(tier, length)) as found:
                    for match in found:
                        if (
                            match.normalized.startswith(text)
                            and (word or match.normalized != text)
                            and (not any_order or _ends_word(match.normalized, len(text)))
                        ):
                            yield match

    sources: list[tuple[Generator[_Match | _IdMatch], bool]] = [
        (_exact_ids(connection, typed, curie, kinds, query.deprecated), True),
        (exact_matches, True),
    ]
    if query.match != "exact":
        completes = not any_order and not query.text[-1].isspace()  # no CURIE has whitespace
        starts = [str(curie)] if curie and completes else []
        prefixed = _prefix_completions(typed, fixed.prefixes) if completes else []
        local_parts = _local_part_matches(
            connection, text, kinds, fixed.prefixes.local_starts, query.deprecated, whole=any_order
        )
        sources += [
            (_curie_completions(connection, starts, kinds, query.deprecated), False),
            (prefix_matches(), False),
            (local_parts, False),
            (_curie_completions(connection, prefixed, kinds, query.deprecated), False),
        ]
    if len(query.chunks) > 1:
        sources.append((_any_order_matches(connection, lanes, query.chunks, query.deprecated), False))
    for source, exact in sources:
        if take(source, exact):
            break
    found = list(best.values())[query.offset : query.offset + query.limit]
    types = _types(connection, [match.iri for match, _ in found], query.types)
    hits = tuple(_hit(connection, match, exact, types[match.iri]) for match, exact in found)
    more = len(best) > query.offset + query.limit
    count = min(len(best), query.count_to) if query.count_to else None
    return SearchResults(hits, more=more, common=common, count=count)


def _hit(
    connection: sqlite3.Connection, match: _Match | _IdMatch, exact: bool, types: tuple[EntityType, ...]
) -> SearchHit:
    """Return a match as a hit, with its types; a word row's with its whole value (`_with_value`)."""
    if isinstance(match, _IdMatch):
        return SearchHit(IRI.trusted(match.iri), types, match.value, None, None, exact, match.word_start, match.by)
    if match.lane.word and len(match.value) == KEY_CHARS:
        match = _with_value(connection, match)
    return SearchHit(
        IRI.trusted(match.iri), types, match.value, match.lane.iri, match.language, exact, match.word_start
    )


class _Curie(NamedTuple):
    """Search text taken as a CURIE: its prefix's name, as the site maps it, the prefix's namespace, and the rest."""

    name: str
    namespace: str
    local: str

    def __str__(self) -> str:
        """Return the CURIE, with the prefix's name as the site maps it."""
        return f"{self.name}:{self.local}"


@dataclass(frozen=True)
class _Prefixes:
    """The site's CURIE prefixes (`prefix`), as search matches their names; built once per generation (`Fixed`).

    A name is matched in NFKC, as is the text, so `rdf` in full-width letters is `rdf`. Case counts, but a name the text
    matches only with case ignored is taken if no other name differs from it only in case: `go` matches `GO`, unless
    the site also has `Go`.

    Attributes:
        namespaces: Each prefix's name with its namespace.
        names: Each name, with it in NFKC, and that case-folded, by name.
        folds: How many names each case-folded name is that of.
        local_starts: Each name with where a CURIE's local part starts in the CURIE normalized (`normalize`).
    """

    namespaces: dict[str, str]
    names: tuple[tuple[str, str, str], ...]
    folds: Counter[str]
    local_starts: dict[str, int]

    @classmethod
    def of(cls, namespaces: dict[str, str]) -> "_Prefixes":
        """Return the prefixes with these namespaces, by name."""
        keys = {name: _nfkc(name) for name in namespaces}
        names = tuple(sorted((name, key, key.casefold()) for name, key in keys.items()))
        folds = Counter(folded for _, _, folded in names)
        return cls(namespaces, names, folds, {name: len(normalize(f"{name}:")) for name in namespaces})

    def matching(self, text: str, whole: bool) -> list[str]:
        r"""Return the names that are the text, or with `whole` false, that start with it, sorted.

        Examples:
            >>> prefixes = _Prefixes.of(dict.fromkeys(["GO", "rdf", "rdfs", "ex", "Ex"], ""))
            >>> prefixes.matching("rdf", whole=False), prefixes.matching("RDF", whole=False)
            (['rdf', 'rdfs'], ['rdf', 'rdfs'])
            >>> prefixes.matching("e", whole=False), prefixes.matching("EX", whole=False)
            (['ex'], [])
            >>> prefixes.matching("go", whole=True), prefixes.matching("g", whole=True)
            (['GO'], [])
            >>> prefixes.matching("\uff52\uff44\uff46", whole=True)  # full-width
            ['rdf']
        """
        key = _nfkc(text)
        folded = key.casefold()

        def fits(name: str, start: str) -> bool:
            return name == start if whole else name.startswith(start)

        return [
            name
            for name, name_key, name_folded in self.names
            if fits(name_key, key) or (fits(name_folded, folded) and self.folds[name_folded] == 1)
        ]


def _nfkc(text: str) -> str:
    """Return text in NFKC, as prefix names are matched (`_Prefixes`)."""
    return unicodedata.normalize("NFKC", text)


def _curie(text: str, prefixes: _Prefixes) -> _Curie | None:
    """Return search text as a CURIE with one of the site's prefixes (§2.7); None if it isn't one.

    Its prefix is matched by `_Prefixes.matching`; the rest must match as it is. As in `browl.names.expand_curie`,
    text whose rest starts with `//` is an IRI, not a CURIE.

    Args:
        text: The text, without surrounding whitespace.
        prefixes: The site's prefixes.

    Examples:
        >>> prefixes = _Prefixes.of({"GO": "http://purl.obolibrary.org/obo/GO_", "ex": "http://e.org/", "Ex": "e:"})
        >>> str(_curie("go:0008150", prefixes)), _curie("EX:a", prefixes), _curie("http://e.org/a", prefixes)
        ('GO:0008150', None, None)
    """
    prefix, colon, local = text.partition(":")
    if not colon or local.startswith("//"):
        return None
    names = prefixes.matching(prefix, whole=True)
    if len(names) != 1:
        return None
    return _Curie(names[0], prefixes.namespaces[names[0]], local)


def _prefix_completions(text: str, prefixes: _Prefixes) -> list[str]:
    """Return what the CURIEs that text without a colon completes start with: each prefix that starts with it, colon.

    The prefixes are matched by `_Prefixes.matching`. Text with a colon completes none this way, but as a CURIE
    (`_curie`).

    Examples:
        >>> prefixes = _Prefixes.of(dict.fromkeys(["rdf", "rdfs", "owl"], ""))
        >>> _prefix_completions("rdf", prefixes), _prefix_completions("rdf:", prefixes)
        (['rdf:', 'rdfs:'], [])
    """
    if ":" in text:
        return []
    return [f"{name}:" for name in prefixes.matching(text, whole=False)]


def _exact_ids(
    connection: sqlite3.Connection,
    text: str,
    curie: _Curie | None,
    kinds: Sequence[EntityType],
    deprecated: bool | None,
) -> Generator[_IdMatch]:
    """Yield the entity whose IRI is the text, then the one the text names as a CURIE, if the filters allow them.

    Text without a colon is no IRI. A CURIE with no local part (`ex:`) names no entity, as a CURIE needs a proper
    prefix of the IRI (§2.7), though its namespace may be an entity's IRI, such as the ontology's.
    """
    candidates = [(text, text, SearchMatchedBy.IRI)] if ":" in text else []
    if curie is not None and curie.local:
        candidates.append((curie.namespace + curie.local, str(curie), SearchMatchedBy.CURIE))
    for iri, value, by in candidates:
        found = connection.execute("SELECT type, iri, deprecated FROM entity WHERE iri = ?", (iri,)).fetchall()
        allowed = (stored for kind, stored, old in found if kind in kinds and deprecated in (None, bool(old)))
        if stored := next(allowed, None):
            yield _IdMatch(stored, value, by)  # the stored IRI, not the text, as it's trusted (`IRI.trusted`)


_CURIE_STARTS = _Seek(
    "SELECT curie, iri FROM entity{index} WHERE type = ? AND curie >= ? AND curie < ?{deprecation} ORDER BY curie",
    column="deprecated",
    partial="entity_deprecated_curie",
)
"""The entities of a type whose CURIEs start with a key, by CURIE: a seek of the `entity_type_curie` index, or of the
deprecated's. A CURIE is one IRI's, so none tie (rule 8)."""

_LOCAL_PARTS = _Seek(
    "SELECT l.normalized, l.deprecated, entity.curie, entity.iri"
    " FROM search_local_part AS l{index} JOIN entity ON entity.id = l.entity"
    " WHERE l.type = ? AND l.normalized >= ? AND l.normalized < ?{deprecation}"
    " ORDER BY l.normalized, l.deprecated, l.entity",
    column="l.deprecated",
    partial="search_local_part_deprecated",
)
"""The entities of a type whose CURIE's local part, normalized, starts with a key, by local part, the deprecated last
among those that tie (rule 8): a seek of `search_local_part`."""


def _curie_completions(
    connection: sqlite3.Connection, keys: Sequence[str], kinds: Sequence[EntityType], deprecated: bool | None
) -> Generator[_IdMatch]:
    """Yield the entities the filters allow whose CURIEs (`entity.curie`) start with any of the keys, by CURIE.

    One seek per key and type, merged (`_merged`). A CURIE is the one pages show, so a CURIE with another prefix for
    the same namespace completes none of them.
    """
    params = [(kind, key, key + LAST_CHAR) for key in keys for kind in kinds]
    sql = _CURIE_STARTS.filtered(deprecated)
    with closing(_merged(connection, sql, params, key=itemgetter(0))) as rows:
        for value, iri in rows:
            yield _IdMatch(iri, value, SearchMatchedBy.CURIE)


def _local_part_matches(
    connection: sqlite3.Connection,
    text: str,
    kinds: Sequence[EntityType],
    starts: Mapping[str, int],
    deprecated: bool | None,
    whole: bool = False,
) -> Generator[_IdMatch]:
    """Yield the entities the filters allow whose CURIE's local part starts with normalized text, by local part.

    One seek per type, merged (`_merged`). Ties, the same local part under different prefixes, rank the deprecated last
    (rule 8), then keep the order of their entities' ids. A local part's key holds at most `MAX_QUERY_CHARS`
    characters, so longer text, which normalizing can make, matches none, as it matches no value's word row.

    Args:
        connection: A connection to the derived database.
        text: The text, normalized.
        kinds: The types allowed.
        starts: Each prefix's name with where its CURIEs' local parts start (`_Prefixes.local_starts`).
        deprecated: Whether the entities are deprecated; None for either.
        whole: Whether the text must end with a complete word of the local part.
    """
    spans = _spans(text, whole=True) if whole else [(text, text + LAST_CHAR)]
    params = [(kind, *span) for kind in kinds for span in spans]
    sql = _LOCAL_PARTS.filtered(deprecated)
    with closing(_merged(connection, sql, params, key=itemgetter(0, 1))) as rows:
        for normalized, _, curie, iri in rows:
            if whole and not (normalized.startswith(text) and _ends_word(normalized, len(text))):
                continue
            yield _IdMatch(iri, curie, SearchMatchedBy.CURIE, starts[curie.partition(":")[0]])


def _merged(
    connection: sqlite3.Connection,
    sql: str,
    params: Iterable[Sequence[object]],
    key: Callable[[tuple[Any, ...]], Any],
) -> Generator[tuple[Any, ...]]:
    """Yield the rows of a query run with each set of parameters, merged by a key that each is sorted by.

    Each cursor is read as its rows are needed, and closed when the generator is.
    """
    with ExitStack() as cursors:
        streams = []
        for each in params:
            cursor = connection.execute(sql, each)
            cursors.callback(cursor.close)
            streams.append(cursor)
        yield from heapq.merge(*streams, key=key)


def _with_value(connection: sqlite3.Connection, match: _Match) -> _Match:
    """Return a word row's match with its whole value, of which word rows hold the first `KEY_CHARS` characters.

    It's read from `annotation_value`: of the entity's values with the row's property and language, the first by value
    that starts with the row's and whose normalized value has the key at the word's start.
    """
    rows = connection.execute(
        "SELECT value FROM annotation_value WHERE entity = ? AND property = ? AND language IS ? ORDER BY value",
        (match.entity, match.lane.property, match.language),
    )
    for (value,) in rows:
        if value.startswith(match.value) and normalize(value).startswith(match.normalized, match.word_start):
            return match._replace(value=value)
    return match  # not reached: the row was built from such a value


@dataclass(frozen=True)
class Fixed:
    """What every query reads alike of a derived database, which never changes once built.

    Attributes:
        properties: The properties search knows, with their ids, in no order.
        subs: Each property's sub-properties' ids, transitively, by id (`sub_property`).
        lanes: Every lane, as (type, property id, language rank, word, longest length) (`search_lane`).
        common: Every common value, as (property id, value, type, normalized value, entities, deprecated ones, entities
            of the type, deprecated ones) (`common_value`).
        prefixes: The site's CURIE prefixes (`prefix`).
    """

    properties: tuple[tuple[int, SearchProperty], ...]
    subs: dict[int, tuple[int, ...]]
    lanes: tuple[tuple[str, int, int, int, int], ...]
    common: tuple[tuple[int, str, str, str, int, int, int, int], ...]
    prefixes: _Prefixes

    @classmethod
    def read(cls, connection: sqlite3.Connection) -> "Fixed":
        """Read it from the database.

        A property's count of its sub-properties' values counts only name-like ones', which a search of it reaches.
        """
        sub_values = dict(
            connection.execute(
                "SELECT s.property, sum(p.value_count) FROM sub_property AS s JOIN search_property AS p ON p.id = s.sub"
                " WHERE NOT p.prose GROUP BY s.property"
            ).fetchall()
        )
        rows = connection.execute(
            "SELECT p.id, p.iri, e.display_name, coalesce(e.curie, p.curie), p.prose, p.by_default, p.value_count"
            " FROM search_property AS p"
            " LEFT JOIN entity AS e ON e.id = (SELECT id FROM entity WHERE entity.iri = p.iri ORDER BY type LIMIT 1)"
        )
        properties = tuple(
            (
                id_,
                SearchProperty(
                    IRI.trusted(iri), name, curie, bool(prose), bool(default), count, sub_values.get(id_, 0)
                ),
            )
            for id_, iri, name, curie, prose, default, count in rows
        )
        subs: dict[int, list[int]] = {}
        for property_id, sub in connection.execute("SELECT property, sub FROM sub_property"):
            subs.setdefault(property_id, []).append(sub)
        return cls(
            properties,
            {property_id: tuple(found) for property_id, found in subs.items()},
            tuple(connection.execute("SELECT type, property, language_rank, word, max_length FROM search_lane")),
            tuple(
                connection.execute(
                    "SELECT property, value, type, normalized, entities, deprecated_entities, of_type,"
                    " deprecated_of_type FROM common_value"
                )
            ),
            _Prefixes.of(dict(connection.execute("SELECT prefix, namespace FROM prefix"))),
        )


def search_properties(connection: sqlite3.Connection, order: Sequence[str] = ()) -> list[SearchProperty]:
    """Return the properties search knows, in a query's walk order (`SearchQuery.order`).

    Those in the order come first, in it; then those searched by default; then the others; each group by label
    (`SearchProperty.label`), case ignored, then IRI.
    """
    return [found for _, found in _walk(Fixed.read(connection).properties, order)]


def _walk(properties: Iterable[tuple[int, SearchProperty]], order: Sequence[str]) -> list[tuple[int, SearchProperty]]:
    """Return properties, with their ids, in walk order (`search_properties`)."""
    first = {iri: n for n, iri in enumerate(dict.fromkeys(order))}

    def place(item: tuple[int, SearchProperty]) -> tuple[int, bool, str, str]:
        found = item[1]
        return first.get(found.iri, len(first)), not found.by_default, found.label.casefold(), found.iri

    return sorted(properties, key=place)


type _Places = dict[int, tuple[int, bool]]
"""Each property a query searches, by id, with its place in the walk: its rank, and whether it's entailed."""


def _lanes(fixed: Fixed, query: SearchQuery) -> tuple[list[_Lane], _Places, dict[int, IRI]]:
    """Return the lanes the query's filters allow, in tier order, and the properties it searches, with their IRIs.

    Each chosen property's lanes take its place in the walk; with entailed values, so do its sub-properties' lanes,
    after its own (rule 5). A lane reached through several chosen properties takes its best place.
    """
    properties = _walk(fixed.properties, query.order)
    ids: dict[str, int] = {found.iri: id_ for id_, found in properties}
    iris = {id_: found.iri for id_, found in properties}
    rank = {id_: n for n, (id_, _) in enumerate(properties)}
    if query.properties is None:
        chosen = [id_ for id_, found in properties if found.by_default]
    else:
        chosen = [ids[iri] for iri in query.properties if iri in ids]
    places = {id_: (rank[id_], False) for id_ in chosen}
    if query.entailed:
        for chosen_id in chosen:
            for sub in fixed.subs.get(chosen_id, ()):
                places[sub] = min(places.get(sub, (rank[chosen_id], True)), (rank[chosen_id], True))
    lanes = [
        _Lane(EntityType(kind), property_id, language_rank, bool(word), max_length, iris[property_id], *place)
        for kind, property_id, language_rank, word, max_length in fixed.lanes
        if (place := places.get(property_id)) is not None and (query.types is None or kind in query.types)
    ]
    return sorted(lanes, key=lambda lane: (*lane.tier(), lane.type)), places, iris


def _common(
    fixed: Fixed, query: SearchQuery, text: str, places: _Places, iris: dict[int, IRI]
) -> tuple[CommonValue, ...]:
    """Return the common values that match a normalized query, of the properties and types it searches.

    They match as indexed values do, by the query's `SearchQuery.match`, and rank exact first, then by the property's
    place, then by normalized value and value. Only the entities the deprecation filter allows are counted, and a value
    on none of them isn't given.
    """

    def allowed(count: int, deprecated: int) -> int:
        """Return how many of a count's entities the filter allows, given how many are deprecated."""
        if query.deprecated is None:
            return count
        return deprecated if query.deprecated else count - deprecated

    found: dict[tuple[int, str], list[tuple[EntityType, int, int]]] = {}
    keys: dict[tuple[int, str], str] = {}
    for property_id, value, kind, normalized, entities, deprecated_entities, *of_type in fixed.common:
        if property_id not in places or (query.types is not None and kind not in query.types):
            continue
        counted = allowed(entities, deprecated_entities)
        if not counted:
            continue
        if query.match == "exact" and normalized != text:
            continue
        if query.match == "any-order":
            matches = _chunks_start(normalized, query.chunks) is not None
        else:
            starts = [0, *word_starts(normalized[:MAX_QUERY_CHARS])]
            matches = any(normalized.startswith(text, start) for start in starts)
        if matches:
            found.setdefault((property_id, value), []).append((EntityType(kind), counted, allowed(*of_type)))
            keys[property_id, value] = normalized
    order = list(EntityType)

    def rank(key: tuple[int, str]) -> tuple[bool, tuple[int, bool], str, str]:
        return keys[key] != text, places[key[0]], keys[key], key[1]

    return tuple(
        CommonValue(
            value,
            iris[property_id],
            tuple(sorted(found[property_id, value], key=lambda count: order.index(count[0]))),
            keys[property_id, value] == text,
        )
        for property_id, value in sorted(found, key=rank)
    )


def _tier_matches(
    connection: sqlite3.Connection,
    tier: list[_Lane],
    spans: Sequence[tuple[str, str]],
    length: int,
    deprecated: bool | None,
) -> Generator[_Match]:
    """Yield a tier's values of a key length whose key is in one of the spans (`_spans`), merged in rank order.

    Each lane's rows are read as they're needed; its cursor is closed once they're all read, or the generator is
    closed. Equal ranks keep their lanes' order, by type, as `heapq.merge` is stable.
    `deprecated` is the query's filter.
    """
    sql = _MATCHES.filtered(deprecated)
    with ExitStack() as cursors:
        lanes = []
        for lane in tier:
            if length <= lane.max_length:
                for span in spans:
                    cursor = connection.execute(
                        sql, (lane.type, lane.property, lane.language_rank, lane.word, length, *span)
                    )
                    cursors.callback(cursor.close)
                    lanes.append(_rows(cursor, lane))
        yield from heapq.merge(*lanes, key=_Match.rank)


def _rows(cursor: sqlite3.Cursor, lane: _Lane) -> Iterator[_Match]:
    """Yield a lane's rows as matches, with their whole key (a word row's from its word on) and value."""
    for normalized, normalized_rest, value, value_rest, iri, entity, language, word_start, deprecated in cursor:
        whole_key, whole_value = normalized + (normalized_rest or ""), value + (value_rest or "")
        yield _Match(whole_key, whole_value, iri, entity, language, word_start, lane, bool(deprecated))


def _types(
    connection: sqlite3.Connection, iris: Sequence[str], allowed: frozenset[EntityType] | None
) -> dict[str, tuple[EntityType, ...]]:
    """Return each IRI's types that the filter allows, in `EntityType` order."""
    found: dict[str, set[EntityType]] = {iri: set() for iri in iris}
    if iris:
        # At most MAX_LIMIT.
        for iri, kind in connection.execute(f"SELECT iri, type FROM entity WHERE iri IN ({placeholders(iris)})", iris):
            found[iri].add(EntityType(kind))
    return {
        iri: tuple(kind for kind in EntityType if kind in kinds and (allowed is None or kind in allowed))
        for iri, kinds in found.items()
    }

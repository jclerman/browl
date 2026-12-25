"""Lists of the ontology's entities by type (P-60, DESIGN.md §2.13, Entity lists).

The JSON API pages through them, and so does the Advanced search page, without datatypes (`browl.search_page`).

Every list is a query of `list_index` (`browl.list_index`), and its total is always exact.
"""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby
from operator import attrgetter
from typing import Annotated, NamedTuple

from pydantic import Field
from pydantic.dataclasses import dataclass as validated_dataclass

from browl.caches import lru_cache
from browl.database_file import DatabaseFile
from browl.enums import EntityKind, EntityType, kind_of
from browl.individuals import FirstTypes, read_first_types
from browl.links import EntityLink, read_entity_links, shown_name
from browl.list_index import match, term_count
from browl.pager import PageNotFoundError, page_count
from browl.pages import MAX_NAME_CHARS, name_sql
from browl.rdf import IRI

_PAGE = f"""
WITH page AS MATERIALIZED (
    SELECT rowid AS position FROM list_index WHERE list_index MATCH ? ORDER BY rowid {{order}} LIMIT ? OFFSET ?
)
SELECT position, e.type, e.id, e.iri, {name_sql("e.display_name")}, e.curie, e.deprecated, e.undeclared
FROM page CROSS JOIN list_item USING (position) CROSS JOIN entity AS first ON first.id = list_item.entity
    CROSS JOIN entity AS e ON e.iri = first.iri
WHERE e.type <> 'ontology'
UNION ALL
SELECT position, NULL, d.id, d.iri, {name_sql("d.display_name")}, d.curie, d.deprecated, 0
FROM page CROSS JOIN list_item USING (position) CROSS JOIN datatype AS d ON d.id = list_item.datatype
ORDER BY position
"""
"""A page's IRIs in order, a row for each of an IRI's types; a datatype's has no type. Names are cut (`name_sql`).
`{order}` is `ASC`, or `DESC` to skip matches from the list's end."""


class _Row(NamedTuple):
    """A row of `_PAGE`."""

    position: int
    type: str | None
    id: int
    iri: str
    display_name: str | None
    curie: str | None
    deprecated: int
    undeclared: int

    @property
    def kind(self) -> EntityKind:
        """Return the kind the row lists its IRI as."""
        return EntityKind.DATATYPE if self.type is None else kind_of(self.type)


@validated_dataclass(frozen=True)
class EntityList:
    """Which entities a list has.

    Attributes:
        kinds: The kinds listed.
        text: What a name, or a later word in it, starts with, normalized (`browl.names.normalize`); None for any name.
        deprecated: Whether they're deprecated; None for either.
    """

    kinds: Annotated[frozenset[EntityKind], Field(min_length=1)] = frozenset(EntityKind)
    text: Annotated[str, Field(min_length=1)] | None = None
    deprecated: bool | None = None

    @property
    def query(self) -> str:
        """Return the `list_index` query that matches its entities."""
        return match(self.kinds, self.deprecated, self.text)


@dataclass(frozen=True)
class EntityRow:
    """A listed IRI, as read; `browl.api_models.ListedEntity` is how the API gives it.

    Attributes:
        iri: The IRI; a punned IRI is listed once, whichever of its kinds the list has.
        name: The name pages show for it, cut short (`browl.pages.cut_name`).
        name_truncated: Whether its name was longer.
        href: Its page's link; None if it's only a datatype, which has no page.
        curie: Its CURIE; None if no prefix covers it.
        kinds: All its kinds, in `EntityKind` order.
        deprecated: Whether it's deprecated.
        undeclared: Whether it's an undeclared annotation property (U-55).
    """

    iri: IRI
    name: str
    name_truncated: bool
    href: str | None
    curie: str | None
    kinds: tuple[EntityKind, ...]
    deprecated: bool
    undeclared: bool


@dataclass(frozen=True)
class IndividualRow(EntityRow):
    """A listed IRI that's a named individual, whatever else it is.

    Attributes:
        class_types: Its first types by name.
    """

    class_types: FirstTypes


@dataclass(frozen=True)
class ListPage:
    """A page of a list.

    Attributes:
        entities: Its entities, by name, case-folded, then IRI.
        links: How pages show each IRI it mentions, the classes of its individuals included.
        total: How many entities the whole list has.
    """

    entities: list[EntityRow]
    links: dict[IRI, EntityLink]
    total: int


def read_list_page(
    connection: sqlite3.Connection, listed: EntityList, page: int, page_size: int, prefix: str, root: str
) -> ListPage:
    """Return a page of a list, with the list's total.

    Args:
        connection: The derived database.
        listed: The list.
        page: The page's number, from 1.
        page_size: The most entities it holds.
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).

    Raises:
        PageNotFoundError: The page is past the last; the first never is.
    """
    total = list_total(connection, listed)
    if page > page_count(total, page_size):
        raise PageNotFoundError(page)
    if total == 0:
        return ListPage([], {}, 0)
    before = (page - 1) * page_size
    size = min(page_size, total - before)
    after = total - before - size
    order, skipped = ("ASC", before) if before <= after else ("DESC", after)  # from the nearer end
    found = map(_Row._make, connection.execute(_PAGE.format(order=order), (listed.query, size, skipped)))
    shown = [list(rows) for _, rows in groupby(found, key=attrgetter("position"))]
    individuals = {row.iri: row.id for rows in shown for row in rows if row.type == EntityType.NAMED_INDIVIDUAL}
    types = read_first_types(connection, list(individuals.values()))
    mentioned = [rows[0].iri for rows in shown] + [iri for first in types.values() for iri in first.iris]
    links = read_entity_links(connection, map(IRI.trusted, mentioned), prefix, root)
    entities = []
    for rows in shown:
        first = rows[0]
        iri = IRI.trusted(first.iri)
        name = shown_name(first.display_name, iri)
        name_truncated = len(first.display_name or iri) > MAX_NAME_CHARS
        kinds = tuple(kind for kind in EntityKind if any(row.kind == kind for row in rows))
        undeclared = any(row.undeclared for row in rows)
        if iri in individuals:
            entity: EntityRow = IndividualRow(
                iri=iri,
                name=name,
                name_truncated=name_truncated,
                href=links[iri].href,
                curie=first.curie,
                kinds=kinds,
                deprecated=bool(first.deprecated),
                undeclared=undeclared,
                class_types=types[individuals[iri]],
            )
        else:
            entity = EntityRow(
                iri=iri,
                name=name,
                name_truncated=name_truncated,
                href=links[iri].href,
                curie=first.curie,
                kinds=kinds,
                deprecated=bool(first.deprecated),
                undeclared=undeclared,
            )
        entities.append(entity)
    return ListPage(entities, links, total)


def list_total(connection: sqlite3.Connection, listed: EntityList) -> int:
    """Return how many entities a list has: from `list_count`, or with text, by counting its matches once per load.

    Text with more terms than any name has can't match, so it isn't searched for: a search reads the rows of each of its
    terms, so many common words would take seconds.
    """
    if listed.text is not None:
        (max_terms,) = connection.execute("SELECT max_terms FROM list_field WHERE field = 'name'").fetchone()
        if term_count(listed.text) > max_terms:
            return 0
        try:
            file = DatabaseFile.of(connection)
        except FileNotFoundError:  # an older load's, deleted since the request opened it
            return _read_match_count(connection, listed)
        return match_count(file, listed)
    return sum(
        count
        for kinds, deprecated, count in connection.execute("SELECT kinds, deprecated, count FROM list_count")
        if listed.deprecated in (None, bool(deprecated)) and not listed.kinds.isdisjoint(kinds.split(" "))
    )


@lru_cache(maxsize=1024)  # searches being paged through, of the load served and those before
def match_count(file: DatabaseFile, listed: EntityList) -> int:
    """Return how many entities a list with text has, given the derived database's file, counted once per load."""
    with closing(file.connect()) as connection:
        return _read_match_count(connection, listed)


def _read_match_count(connection: sqlite3.Connection, listed: EntityList) -> int:
    """Count the matches of a list's query."""
    (count,) = connection.execute(
        "SELECT count(*) FROM list_index WHERE list_index MATCH ?", (listed.query,)
    ).fetchone()
    return int(count)

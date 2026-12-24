"""Lists of the ontology's entities by type (P-60, DESIGN.md §2.13, Entity lists), as the JSON API pages through them.

Every list is a query of `list_index` (`browl.list_index`), whose rows are the listed IRIs in name order, from where the
last page ended, so a page costs the same however deep it is. A cursor says where that was, and in which list.
"""

import base64
import hashlib
import json
import sqlite3
import struct
from dataclasses import dataclass
from itertools import groupby
from operator import attrgetter
from typing import Annotated, NamedTuple

from pydantic import Field
from pydantic.dataclasses import dataclass as validated_dataclass

from browl.enums import EntityKind, EntityType
from browl.individuals import FirstTypes, read_first_types
from browl.links import EntityLink, read_entity_links
from browl.list_index import match
from browl.pages import cut_name
from browl.rdf import IRI

_CURSOR = struct.Struct(">I8s8s")
"""A cursor's bytes: the place of its page's last IRI (`list_item.position`), which build of the derived database
numbers it (`_build_digest`), and which list it's of (`EntityList.digest`)."""

_PAGE = """
WITH page AS MATERIALIZED (
    SELECT rowid AS position FROM list_index WHERE list_index MATCH ? AND rowid > ? ORDER BY rowid LIMIT ?
)
SELECT position, e.type, e.id, e.iri, e.display_name, e.curie, e.deprecated, e.undeclared
FROM page CROSS JOIN list_item USING (position) CROSS JOIN entity AS first ON first.id = list_item.entity
    CROSS JOIN entity AS e ON e.iri = first.iri
WHERE e.type <> 'ontology'
UNION ALL
SELECT position, NULL, d.id, d.iri, d.display_name, d.curie, d.deprecated, 0
FROM page CROSS JOIN list_item USING (position) CROSS JOIN datatype AS d ON d.id = list_item.datatype
ORDER BY position
"""
"""A page's IRIs in order, with a row for each of an IRI's types; a datatype's has no type."""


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
        return EntityKind.DATATYPE if self.type is None else EntityKind[EntityType(self.type).name]


class BadCursorError(ValueError):
    """A cursor that isn't one browl gave for this list."""


class StaleCursorError(ValueError):
    """A cursor from another build of the derived database, such as an earlier load's, whose places may differ."""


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

    def digest(self) -> bytes:
        """Return what tells the list from others in a cursor."""
        return _digest([sorted(self.kinds), self.text, self.deprecated])


@dataclass(frozen=True)
class EntityRow:
    """A listed IRI, as read; `browl.api_models.ListedEntity` is how the API gives it.

    Attributes:
        iri: The IRI; a punned IRI is listed once, whichever of its kinds the list has.
        name: The name pages show for it.
        href: Its page's link; None if it's only a datatype, which has no page.
        curie: Its CURIE; None if no prefix covers it.
        kinds: All its kinds, in `EntityKind` order.
        deprecated: Whether it's deprecated.
        undeclared: Whether it's an undeclared annotation property (U-55).
    """

    iri: IRI
    name: str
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
        cursor: The cursor of the page after it; None if it's the last.
        total: How many entities the list has; None for a list with text, as counting them would read them all.
    """

    entities: list[EntityRow]
    links: dict[IRI, EntityLink]
    cursor: str | None
    total: int | None


def read_list_page(
    connection: sqlite3.Connection, listed: EntityList, cursor: str | None, page_size: int, prefix: str, root: str
) -> ListPage:
    """Return a page of a list: the first, or the one a cursor is for.

    Args:
        connection: The derived database.
        listed: The list.
        cursor: The cursor an earlier page of the list gave (`ListPage.cursor`); None for the first page.
        page_size: The most entities it holds.
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).

    Raises:
        BadCursorError: The cursor is malformed, or of another list.
        StaleCursorError: The cursor is of another build of the derived database.
    """
    build = _build_digest(connection)
    after = 0 if cursor is None else _place(cursor, build, listed)
    query = match(listed.kinds, listed.deprecated, listed.text)
    found = map(_Row._make, connection.execute(_PAGE, (query, after, page_size + 1)))  # one more, to tell if there are
    groups = [list(rows) for _, rows in groupby(found, key=attrgetter("position"))]
    shown = groups[:page_size]
    individuals = {row.iri: row.id for rows in shown for row in rows if row.type == EntityType.NAMED_INDIVIDUAL}
    types = read_first_types(connection, list(individuals.values()))
    mentioned = [rows[0].iri for rows in shown] + [iri for first in types.values() for iri in first.iris]
    links = read_entity_links(connection, map(IRI.trusted, mentioned), prefix, root)
    entities = []
    for rows in shown:
        iri = IRI.trusted(rows[0].iri)
        entity = EntityRow(
            iri=iri,
            name=cut_name(rows[0].display_name or iri),
            href=links[iri].href,
            curie=rows[0].curie,
            kinds=tuple(kind for kind in EntityKind if any(row.kind == kind for row in rows)),
            deprecated=bool(rows[0].deprecated),
            undeclared=any(row.undeclared for row in rows),
        )
        if iri in individuals:
            entity = IndividualRow(**vars(entity), class_types=types[individuals[iri]])
        entities.append(entity)
    following = None
    if len(groups) > page_size:
        following = _encoded(_CURSOR.pack(shown[-1][0].position, build, listed.digest()))
    return ListPage(entities, links, following, _total(connection, listed))


def _total(connection: sqlite3.Connection, listed: EntityList) -> int | None:
    """Return how many entities a list has, from `list_count`; None for a list with text."""
    if listed.text is not None:
        return None
    return sum(
        count
        for kinds, deprecated, count in connection.execute("SELECT kinds, deprecated, count FROM list_count")
        if listed.deprecated in (None, bool(deprecated)) and not listed.kinds.isdisjoint(kinds.split(" "))
    )


def _place(cursor: str, build: bytes, listed: EntityList) -> int:
    """Return the place a cursor's page starts after.

    Raises:
        BadCursorError: The cursor is malformed, or of another list.
        StaleCursorError: It's of another build.
    """
    try:
        position, cursor_build, digest = _CURSOR.unpack(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, struct.error) as error:
        raise BadCursorError("malformed") from error
    if _encoded(_CURSOR.pack(position, cursor_build, digest)) != cursor:  # decoding skips characters it doesn't know
        raise BadCursorError("malformed")
    if cursor_build != build:
        raise StaleCursorError("of another build")
    if digest != listed.digest():
        raise BadCursorError("of another list")
    return int(position)


def _encoded(cursor: bytes) -> str:
    return base64.urlsafe_b64encode(cursor).decode().rstrip("=")


def _build_digest(connection: sqlite3.Connection) -> bytes:
    """Return what tells a build of the derived database from others in a cursor: its generation and build keys."""
    generation = connection.execute("SELECT generation FROM meta").fetchone()
    return _digest(
        [generation, connection.execute("SELECT component, key FROM build_key ORDER BY component").fetchall()]
    )


def _digest(value: object) -> bytes:
    """Return a short hash of a JSON value."""
    return hashlib.blake2b(json.dumps(value).encode(), digest_size=8).digest()

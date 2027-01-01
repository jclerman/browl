"""Links to entity pages (U-4), labeled with display names (U-6); see DESIGN.md §2.9, Rendering names and IRIs."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import batched

from browl.derived import Entity
from browl.documented import Documented
from browl.pages import cut_name, join_link, name_sql
from browl.rdf import IRI
from browl.urls import fallback_path

LOOKUP_BATCH = 500
"""The most IRIs or ids one query looks up: well under SQLite's limit on a statement's parameters."""


@dataclass(frozen=True)
class EntityLink(Documented):
    """How a page shows an entity it mentions.

    Attributes:
        iri: The entity's IRI.
        name: Its display name, else its IRI, cut short (`browl.pages.cut_name`).
        href: Its page's root-relative link; None if the IRI has no page, and it's shown as text.
        deprecated: Whether it's deprecated: its IRI is annotated `owl:deprecated` true. The pages show its name
            struck through (U-46).
    """

    iri: IRI
    name: str
    href: str | None  # absolute in the MCP endpoint's results (`browl.pages.link_base`), which the API's docs leave out
    deprecated: bool = False


def shown_name(display_name: str | None, iri: str) -> str:
    """Return the name a page shows for an entity: its display name, else its IRI, cut short."""
    return cut_name(display_name or iri)


def entity_name(entity: Entity) -> str:
    """Return the name a page shows for an entity (`shown_name`)."""
    return shown_name(entity.display_name, entity.iri)


def no_link(iri: IRI) -> EntityLink:
    """Return how a page shows an IRI that has no page: as text."""
    return EntityLink(iri, cut_name(iri), None)


def read_entity_links(
    connection: sqlite3.Connection, iris: Iterable[IRI], prefix: str, root: str
) -> dict[IRI, EntityLink]:
    """Return how a page shows each IRI it mentions, from the derived database.

    An entity links to its page: at its own URL, or at its fallback URL if other IRIs share its URL, so the link doesn't
    lead to the disambiguation page (U-15). An IRI the `entity` table lacks has no page. A deprecated IRI's link says
    so (`entity.deprecated`, U-46).

    Args:
        connection: The derived database.
        iris: The IRIs; repeats are fine.
        prefix: The reserved prefix.
        root: What links start with (`browl.pages.link_base`).
    """
    wanted = list(dict.fromkeys(iris))
    links: dict[IRI, EntityLink] = {}
    for batch in batched(wanted, LOOKUP_BATCH):
        rows = connection.execute(
            f"SELECT DISTINCT e.iri, e.path, e.fragment, {name_sql('e.display_name')}, e.deprecated,"
            " EXISTS (SELECT 1 FROM entity AS o WHERE o.path = e.path AND o.fragment IS e.fragment AND o.iri != e.iri)"
            f" FROM entity AS e WHERE e.iri IN ({', '.join('?' * len(batch))})",
            batch,
        )
        for raw, path, fragment, display_name, deprecated, shared in rows:
            iri = IRI.trusted(raw)
            link = join_link(root, fallback_path(prefix, iri)) if shared else join_link(root, path, fragment)
            links[iri] = EntityLink(iri, shown_name(display_name, iri), link, bool(deprecated))
    return {iri: links.get(iri) or no_link(iri) for iri in wanted}


def read_page_links(
    connection: sqlite3.Connection, iris: Iterable[IRI], prefix: str, root: str
) -> dict[IRI, EntityLink]:
    """Return the links of those IRIs that have a page here (`read_entity_links`), by IRI; the others are left out.

    For the IRIs of `xsd:anyURI` values (`browl.annotations.value_uris`), which a page links to an entity's page only
    if there is one, and which the JSON API's `entities` leave out (P-58).
    """
    return {
        iri: link for iri, link in read_entity_links(connection, iris, prefix, root).items() if link.href is not None
    }

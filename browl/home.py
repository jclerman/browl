"""The ontology's home page (U-1, DESIGN.md §2.8, The home page).

Its metadata from the derived database's `meta` row, its entity and axiom counts from `type_count` and `axiom_count`,
and its prefixes from `prefix`; its triple counts and imports, the dropped ones with why, from the job state (P-8); its
annotations from Fuseki, as an entity page's annotations panel reads them (`browl.overview.read_annotations`); and its
downloads from the files its load kept (`browl.download`).
"""

import sqlite3
from functools import cached_property

from fastapi import Request
from pydantic import BaseModel, ConfigDict, NonNegativeInt, PositiveInt

from browl.annotations import value_uris
from browl.derived import Meta, read_axiom_counts, read_type_counts
from browl.download import Download, read_downloads
from browl.enums import AxiomCountKind, EntityType
from browl.jobs import JobState
from browl.jobtypes import ImportResult
from browl.links import EntityLink, read_entity_links, read_page_links
from browl.loading import dataset_name
from browl.overview import (
    AnnotationsPanel,
    ReadAnnotations,
    annotation_iris,
    annotation_properties_kept,
    annotations_panel,
    read_annotations,
)
from browl.pages import LIST_FOLD, link_root, read_derived
from browl.rdf import DC, DCTERMS, FOAF, IRI, OWL, RDFS
from browl.settings import Settings
from browl.usages import ready_store

MAX_PREFIXES = 1_000
"""The most prefixes the page lists; an ontology file may declare many more, and the page says how many."""


WELL_KNOWN_FIRST = (
    f"{DCTERMS}title",
    f"{DC}title",
    f"{DCTERMS}description",
    f"{DC}description",
    f"{RDFS}comment",
    f"{OWL}versionInfo",
    f"{DCTERMS}license",
    f"{DC}rights",
    f"{DCTERMS}rights",
    f"{FOAF}homepage",
    f"{DCTERMS}creator",
    f"{DC}creator",
    f"{DCTERMS}contributor",
    f"{DC}contributor",
)
"""The ontology annotations the home page shows first, after the name properties, in this order (DESIGN.md §2.8, The
home page): what it is, its version, its terms of use, where it lives, and who made it. The rest follow by name."""


class Home(BaseModel):
    """The home page's data.

    Attributes:
        meta: The ontology's IRIs, title, version info, reasoner and load time.
        entity_counts: How many entities have each type, the ontology's own left out; a type with none has no key.
        axiom_counts: How many of the ontology's own axioms, without its imports, there are of each kind.
        prefixes: The prefixes the site's CURIEs use, name → namespace, by name: the first `MAX_PREFIXES` of them.
        prefix_count: How many prefixes there are in all.
        triples: How many triples the ontology holds, without its imports; None if unknown.
        imports: The ontology's imports, direct and indirect, each loaded, with its triple count, or dropped, with why;
            None if unknown.
        annotations: The ontology's annotations panel.
        links: Each IRI the annotations mention, their properties included (`browl.links.read_entity_links`).
        uri_links: The IRIs of the annotations' `xsd:anyURI` values that have a page (`browl.links.read_page_links`,
            P-58).
        downloads: The versions of the ontology to download, the one served first (`browl.download.read_downloads`).
    """

    model_config = ConfigDict(frozen=True)

    meta: Meta
    entity_counts: dict[EntityType, PositiveInt]
    axiom_counts: dict[AxiomCountKind, NonNegativeInt]
    prefixes: dict[str, IRI]
    prefix_count: NonNegativeInt
    triples: NonNegativeInt | None
    imports: tuple[ImportResult, ...] | None
    annotations: AnnotationsPanel
    links: dict[str, EntityLink]
    uri_links: dict[str, EntityLink] = {}
    downloads: tuple[Download, ...]

    @cached_property
    def page_links(self) -> dict[str, EntityLink]:
        """Return the links the page shows the annotations with: `links`, and `uri_links` for `xsd:anyURI` values."""
        return self.uri_links | self.links

    @property
    def dropped_imports(self) -> list[ImportResult]:
        """Return the imports that couldn't be loaded, so the site leaves out what they declare."""
        return [result for result in self.imports or () if result.dropped]

    @property
    def folded_imports(self) -> tuple[list[ImportResult], list[ImportResult]]:
        """Return the imports the Imports panel shows, and those it folds (`LIST_FOLD`): never a dropped one."""
        imports = self.imports or ()
        _, folded = LIST_FOLD.split([result for result in imports if not result.dropped])
        hidden = set(folded)
        return [result for result in imports if result not in hidden], list(folded)

    @property
    def import_triples(self) -> int | None:
        """Return how many triples the loaded imports hold in all; None if none were loaded, or a count is unknown."""
        loaded = [result.triples for result in self.imports or () if not result.dropped]
        if not loaded or None in loaded:
            return None
        return sum(count for count in loaded if count is not None)


async def read_home(request: Request, state: JobState, meta: Meta) -> Home:
    """Return the home page's data, from the store and derived database of the job state's ready generation.

    A failed annotations query fails only the annotations panel, as on an entity page.

    Args:
        request: The request.
        state: The job state the page read its entities with, so all its data is of one generation.
        meta: The ready generation's `meta` row. The home page is the ontology's, so it has an IRI; the JSON API reads
            it whether or not it does, and an ontology without one has no annotations.

    Raises:
        NotCurrentError: No generation is ready, or its derived database isn't current (`browl.pages.read_derived`).
    """
    generation, graphs = ready_store(state)
    annotations = ReadAnnotations([])
    if meta.ontology_iri is not None:
        annotations = await read_annotations(request, dataset_name(generation), meta.ontology_iri, graphs)
    mentioned = annotation_iris(annotations.pairs)
    uris = value_uris(annotations.pairs)
    settings: Settings = request.app.state.settings
    prefix, root = settings.reserved_prefix, link_root(request.scope)

    def read(
        connection: sqlite3.Connection,
    ) -> tuple[
        dict[EntityType, int],
        dict[AxiomCountKind, int],
        tuple[dict[str, IRI], int],
        ReadAnnotations,
        dict[str, EntityLink],
        dict[str, EntityLink],
    ]:
        return (
            read_type_counts(connection),
            read_axiom_counts(connection),
            _read_prefixes(connection),
            annotation_properties_kept(connection, annotations),
            read_entity_links(connection, mentioned, prefix, root),
            read_page_links(connection, uris, prefix, root),
        )

    counts, axioms, (prefixes, prefix_count), kept, links, uri_links = await read_derived(request, read, state)
    downloads = await read_downloads(request, meta, state)
    counts.pop(EntityType.ONTOLOGY, None)
    # The job state's counts and imports are the latest job's: the ready generation's unless another job has started
    # since the page read the state (`browl.usages.ready_store`), when they're left out rather than shown wrongly.
    current = state.generation == generation
    return Home(
        meta=meta,
        entity_counts=counts,
        axiom_counts=axioms,
        prefixes=prefixes,
        prefix_count=prefix_count,
        triples=state.triples if current else None,
        imports=state.imports if current else None,
        annotations=annotations_panel(kept, uri_links | links, settings, WELL_KNOWN_FIRST),
        links=links,
        uri_links=uri_links,
        downloads=downloads,
    )


def _read_prefixes(connection: sqlite3.Connection) -> tuple[dict[str, IRI], int]:
    """Return the first `MAX_PREFIXES` prefixes of the `prefix` table, by name, and how many it holds in all.

    Each namespace was checked as an IRI before it was stored, the configured ones at startup (`Settings`).
    """
    rows = connection.execute(
        "SELECT prefix, namespace FROM prefix ORDER BY prefix COLLATE NOCASE, prefix LIMIT ?", (MAX_PREFIXES,)
    )
    prefixes = {prefix: IRI.trusted(namespace) for prefix, namespace in rows}
    count = len(prefixes)
    if count == MAX_PREFIXES:
        count = connection.execute("SELECT count(*) FROM prefix").fetchone()[0]
    return prefixes, count

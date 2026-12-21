"""An entity page's Overview tab (DESIGN.md §2.8).

The entity's annotations (`browl.annotations`), with their axiom annotations, and axioms (`browl.axioms`), fetched
concurrently; one derived-database lookup gives the links for both.
"""

import asyncio
import itertools
import logging
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from functools import cached_property
from typing import NamedTuple

from fastapi import Request
from pydantic import BaseModel, ConfigDict

from browl.annotation_properties import BUILT_IN
from browl.annotations import (
    AnnotationGroup,
    AnnotationValue,
    IRIValue,
    TooManyAnnotationsError,
    TooManyAxiomAnnotationsError,
    annotated,
    axiom_uris,
    fetch_annotations,
    fetch_value_annotations,
    group_annotations,
    shown_annotations,
    value_uris,
)
from browl.axioms import Fragment, TooManyAxiomsError, fetch_fragment, fragment_predicates, with_declarations
from browl.derived import DerivedReader
from browl.enums import AnnotationsLeftOut, EntityType, RenderPanel
from browl.frames import AxiomGroup, KindGroups, by_kind, frame_groups
from browl.fuseki import SparqlError
from browl.jobs import JobState
from browl.links import LOOKUP_BATCH, EntityLink, read_entity_links, read_page_links
from browl.loading import dataset_name
from browl.names import name_property_iris
from browl.owl import Annotation, AnyAxiom, prefixed_name
from browl.owlapi import FragmentError
from browl.page_cache import not_cached
from browl.pages import is_linkable_web_iri, links_root, read_derived, templates
from browl.precache.core import logged_iri
from browl.rdf import IRI, RDFSyntaxError
from browl.render import FailureKey, Renderer, RenderError, RenderFailedError
from browl.settings import Settings
from browl.tasks import caught, task_group
from browl.usages import ready_store

logger = logging.getLogger(__name__)

MAX_EQUIVALENTS = 1_000
"""The most members of a class's equivalence group a page reads and shows as its implied equivalents, as the group,
unlike the class's axioms, has no bound: a cycle of n subclass axioms makes a group of n."""


class AnnotationsPanel(BaseModel):
    """The entity's annotations.

    Attributes:
        groups: The annotations, by property, in the order shown (`browl.annotations.group_annotations`); None if
            they couldn't be read, or are too many to show, when the page says so.
        too_many: Whether they're too many to show (`browl.annotations.TooManyAnnotationsError`).
        annotations_left_out: Why the values are shown without their axiom annotations, if they are: too many
            (`browl.annotations.TooManyAxiomAnnotationsError`), or the query failed; else None.
    """

    model_config = ConfigDict(frozen=True)

    groups: list[AnnotationGroup] | None
    too_many: bool = False
    annotations_left_out: AnnotationsLeftOut | None = None


class AxiomsPanel(BaseModel):
    """The entity's logical axioms, as a frame's sections (`browl.frames`).

    Attributes:
        groups: The sections, in the order shown (`browl.frames.frame_groups`); None if the axioms couldn't be read, or
            are too many to show, when the page says so.
        too_many: Whether the axioms are too many to show (`browl.axioms.TooManyAxiomsError`).
        more_equivalents: Whether the class's equivalence group has more members than `MAX_EQUIVALENTS`, so not all
            its implied equivalents are shown.
        annotations_left_out: Why the axioms are shown without their annotations, if they are
            (`browl.axioms.Fragment`); else None.
    """

    model_config = ConfigDict(frozen=True)

    groups: list[AxiomGroup] | None
    too_many: bool = False
    more_equivalents: bool = False
    annotations_left_out: AnnotationsLeftOut | None = None

    def kind_groups(self) -> list[KindGroups]:
        """Return the sections under their kinds' headings, if a punned IRI has sections for several (`by_kind`)."""
        return by_kind(self.groups or [])


class Overview(BaseModel):
    """An entity's Overview tab: its two panels (U-30), and how the page shows each IRI they mention.

    Attributes:
        annotations: The annotations panel.
        axioms: The logical-axioms panel.
        links: Each IRI the panels mention, the annotations' properties included, by IRI
            (`browl.links.read_entity_links`).
        uri_links: The IRIs of the panels' `xsd:anyURI` values that have a page, by IRI
            (`browl.links.read_page_links`, P-58).
    """

    model_config = ConfigDict(frozen=True)

    annotations: AnnotationsPanel
    axioms: AxiomsPanel
    links: dict[IRI, EntityLink]
    uri_links: dict[IRI, EntityLink] = {}

    @cached_property
    def page_links(self) -> dict[IRI, EntityLink]:
        """Return the links the page shows the panels with: `links`, and `uri_links` for the `xsd:anyURI` values."""
        return self.uri_links | self.links


def shown_name(iri: IRI, links: Mapping[IRI, EntityLink], text: str | None = None) -> str:
    """Return the name a page shows for an IRI (`templates/links.html`'s `named_iri` shows it).

    That's its link's name if it has a page, else its prefixed name if it's in a standard vocabulary (`rdfs:label`),
    else `text`, the IRI by default.
    """
    link = links.get(iri)
    if link is not None and link.href is not None:
        return link.name
    return prefixed_name(iri) or (iri if text is None else text)


def page_annotations(annotations: Iterable[Annotation], links: Mapping[IRI, EntityLink]) -> list[AnnotationGroup]:
    """Return axiom annotations as a page shows them (`browl.annotations.shown_annotations`), with `links`' names."""
    return shown_annotations(annotations, lambda each: shown_name(each, links))


def shown_iri(value: AnnotationValue, links: Mapping[IRI, EntityLink]) -> str | None:
    """Return the IRI a page shows an annotation's value as, from `links`; None if it shows it as a literal.

    An IRI value is shown as its IRI. So is an `xsd:anyURI` literal (`browl.annotations.LiteralValue.uri`), if it'd be a
    link: to an entity's page, or to itself (`browl.pages.is_linkable_web_iri`, P-58).
    """
    if isinstance(value, IRIValue):
        return value.iri
    iri = value.uri
    if iri is None:
        return None
    link = links.get(iri)
    return iri if (link is not None and link.href is not None) or is_linkable_web_iri(iri) else None


def distinct_values(values: Iterable[AnnotationValue], links: Mapping[IRI, EntityLink]) -> list[AnnotationValue]:
    """Return a property's values as a page shows them, from `links`: those shown as the same IRI only once (P-58).

    An IRI value and `xsd:anyURI` literals of its IRI are distinct values, but would show the same link (`shown_iri`).
    The first in order is kept, with the union of their axiom annotations. The JSON API gives them all.
    """
    kept: dict[int | str, AnnotationValue] = {}
    for index, value in enumerate(values):
        iri = shown_iri(value, links)
        key = index if iri is None else iri
        if (first := kept.get(key)) is None:
            kept[key] = value
        else:
            kept[key] = first.model_copy(
                update={"annotations": tuple(dict.fromkeys((*first.annotations, *value.annotations)))}
            )
    return list(kept.values())


class ReadAnnotations(NamedTuple):
    """An entity's annotations as `read_annotations` read them.

    Attributes:
        pairs: The (property, value) pairs, each value with its axiom annotations; None if they can't be shown.
        too_many: Whether they're too many to show.
        annotations_left_out: Why the values have no axiom annotations, if they've been left out; else None.
    """

    pairs: list[tuple[IRI, AnnotationValue]] | None
    too_many: bool = False
    annotations_left_out: AnnotationsLeftOut | None = None


class ReadAxioms(NamedTuple):
    """An entity's axioms as `_read_axioms` read them.

    Attributes:
        axioms: The axioms, with their annotations; None if they can't be shown.
        too_many: Whether they're too many to show.
        annotations_left_out: Why the axioms have no annotations, if they've been left out; else None.
    """

    axioms: list[AnyAxiom] | None
    too_many: bool = False
    annotations_left_out: AnnotationsLeftOut | None = None


# Globals, so `named_iri` and the annotations' sort share one rule; this module is imported with the entity pages.
templates.env.globals["shown_name"] = shown_name
templates.env.globals["page_annotations"] = page_annotations
templates.env.globals["shown_iri"] = shown_iri
templates.env.globals["distinct_values"] = distinct_values


async def read_overview(request: Request, state: JobState, iri: str, *, individual: bool = False) -> Overview:
    """Return an entity's Overview tab, from the store of the job state's ready generation.

    A failure to fetch or parse either panel's data fails only that panel, not the page: the full error is logged (for
    a fragment the OWLAPI couldn't parse, with its parser's log and stack trace), and the page shows a short message
    instead.

    Args:
        request: The request.
        state: The job state the page read its entity with, so the panels show the same generation.
        iri: The entity's IRI.
        individual: Whether the IRI is a named individual, whose Types section is shown even if it has no types.

    Raises:
        NotCurrentError: No generation is ready, or its derived database isn't current (`browl.pages.read_derived`).
    """
    generation, graphs = ready_store(state)
    dataset = dataset_name(generation)
    async with task_group() as group:
        annotations_task = group.create_task(read_annotations(request, dataset, iri, graphs))
        axioms_task = group.create_task(_read_axioms(request, generation, iri, graphs))
    annotations = annotations_task.result()
    read_axioms = axioms_task.result()
    axioms = read_axioms.axioms
    mentioned = [each for axiom in axioms or () for each in axiom.iris()] + annotation_iris(annotations.pairs)
    uris = value_uris(annotations.pairs) + axiom_uris(axioms)
    settings: Settings = request.app.state.settings
    prefix, root = links_root(request)

    def read_links(
        connection: sqlite3.Connection,
    ) -> tuple[ReadAnnotations, tuple[dict[IRI, EntityLink], list[AxiomGroup] | None, bool], dict[IRI, EntityLink]]:
        kept = annotation_properties_kept(connection, annotations)
        frame = _frame(connection, iri, axioms, mentioned, prefix, root, individual)
        return kept, frame, read_page_links(connection, uris, prefix, root)

    annotations, (links, axiom_groups, more_equivalents), uri_links = await read_derived(request, read_links, state)
    return Overview(
        annotations=annotations_panel(annotations, uri_links | links, settings),
        axioms=_axioms_panel(read_axioms, axiom_groups, more_equivalents),
        links=links,
        uri_links=uri_links,
    )


async def read_annotations_panel(
    request: Request, state: JobState, iri: str
) -> tuple[AnnotationsPanel, dict[IRI, EntityLink]]:
    """Return an entity's annotations panel alone, with the links of the IRIs it mentions, for the JSON API.

    Raises:
        NotCurrentError: No generation is ready, or its derived database isn't current.
    """
    generation, graphs = ready_store(state)
    annotations = await read_annotations(request, dataset_name(generation), iri, graphs)
    settings: Settings = request.app.state.settings
    prefix, root = links_root(request)
    mentioned = annotation_iris(annotations.pairs)
    uris = value_uris(annotations.pairs)

    def read(connection: sqlite3.Connection) -> tuple[ReadAnnotations, dict[IRI, EntityLink], dict[IRI, EntityLink]]:
        return (
            annotation_properties_kept(connection, annotations),
            read_entity_links(connection, mentioned, prefix, root),
            read_page_links(connection, uris, prefix, root),
        )

    kept, links, uri_links = await read_derived(request, read, state)
    # The `xsd:anyURI` values' links only sort them as the page does (P-58): they aren't entities the panel mentions.
    return annotations_panel(kept, uri_links | links, settings), links


async def read_axioms_panel(
    request: Request, state: JobState, iri: str, *, individual: bool = False
) -> tuple[AxiomsPanel, dict[IRI, EntityLink]]:
    """Return an entity's logical-axioms panel alone, with the links of the IRIs it mentions, for the JSON API.

    Args:
        request: The request.
        state: The job state to read the ready generation of.
        iri: The entity's IRI.
        individual: Whether the IRI is a named individual (`read_overview`).

    Raises:
        NotCurrentError: No generation is ready, or its derived database isn't current.
    """
    generation, graphs = ready_store(state)
    read = await _read_axioms(request, generation, iri, graphs)
    prefix, root = links_root(request)
    mentioned = [each for axiom in read.axioms or () for each in axiom.iris()]

    def read_links(connection: sqlite3.Connection) -> tuple[dict[IRI, EntityLink], list[AxiomGroup] | None, bool]:
        return _frame(connection, iri, read.axioms, mentioned, prefix, root, individual)

    links, groups, more = await read_derived(request, read_links, state)
    return _axioms_panel(read, groups, more), links


def _axioms_panel(read: ReadAxioms, groups: list[AxiomGroup] | None, more_equivalents: bool) -> AxiomsPanel:
    return AxiomsPanel(
        groups=groups,
        too_many=read.too_many,
        more_equivalents=more_equivalents,
        annotations_left_out=read.annotations_left_out,
    )


def _frame(
    connection: sqlite3.Connection,
    iri: str,
    axioms: list[AnyAxiom] | None,
    mentioned: list[IRI],
    prefix: str,
    root: str,
    individual: bool,
) -> tuple[dict[IRI, EntityLink], list[AxiomGroup] | None, bool]:
    """Return the links of the IRIs mentioned, the axioms' frame sections, and whether equivalents are left out.

    It reads the class's implied equivalents too, and, as grouping is CPU-bound, runs off the event loop.
    """
    if axioms is None:
        return read_entity_links(connection, mentioned, prefix, root), None, False
    equivalents, more = read_equivalents(connection, iri)
    links = read_entity_links(connection, [*mentioned, *equivalents], prefix, root)
    groups = frame_groups(axioms, iri, equivalents, lambda each: shown_name(each, links), individual=individual)
    return links, groups, more


async def read_annotations(request: Request, dataset: str, iri: str, graphs: tuple[IRI, ...]) -> ReadAnnotations:
    """Return an entity's annotations (`browl.annotations.fetch_annotations`), with their axiom annotations.

    The two queries run at the same time. The annotations are None if they can't be shown: too many, or the query
    failed, which is logged. If the axiom annotations' query fails, or they're too many, the values are shown without
    them, which is logged too.
    """
    async with task_group() as group:
        pairs_task = group.create_task(_read_pairs(request, dataset, iri, graphs))
        annotations_task = group.create_task(
            caught(
                fetch_value_annotations(request.app.state.sparql, dataset, iri, graphs),
                TooManyAxiomAnnotationsError,
                SparqlError,
                RDFSyntaxError,
            )
        )
    pairs, too_many = pairs_task.result()
    if pairs is None:
        return ReadAnnotations(None, too_many=too_many)
    annotations = annotations_task.result()
    if isinstance(annotations, TooManyAxiomAnnotationsError):
        logger.warning(
            "Showing the annotations of %s without their axiom annotations: %s", logged_iri(iri), annotations
        )
        return ReadAnnotations(pairs, annotations_left_out=AnnotationsLeftOut.TOO_MANY)
    if isinstance(annotations, Exception):
        logger.error(
            "Couldn't show the axiom annotations on the annotations of %s", logged_iri(iri), exc_info=annotations
        )
        not_cached()
        return ReadAnnotations(pairs, annotations_left_out=AnnotationsLeftOut.FAILED)
    return ReadAnnotations(annotated(pairs, annotations))


async def _read_pairs(
    request: Request, dataset: str, iri: str, graphs: tuple[IRI, ...]
) -> tuple[list[tuple[IRI, AnnotationValue]] | None, bool]:
    """Return an entity's annotations, or None, and whether they're too many, if they can't be shown."""
    try:
        return await fetch_annotations(request.app.state.sparql, dataset, iri, graphs), False
    except TooManyAnnotationsError as error:
        logger.warning("Not showing the annotations of %s: %s", logged_iri(iri), error)
        return None, True
    except (SparqlError, RDFSyntaxError):
        logger.exception("Couldn't show the annotations of %s", logged_iri(iri))
        not_cached()
        return None, False


def annotation_properties_kept(connection: sqlite3.Connection, read: ReadAnnotations) -> ReadAnnotations:
    """Return annotations as read, but only those whose property is an annotation property by the `entity` table.

    That's one with an annotation-property row, or a built-in one with no row of another kind, which OWL 2 makes one
    unless it's declared otherwise. The query's pre-filter (`sparql/entity-annotations.rq`) keeps a few others, such as
    an undeclared property's that the entities hook found to be an object or data property
    (`browl.annotation_properties`).
    """
    if not read.pairs:
        return read
    properties = list({property_ for property_, _ in read.pairs})
    kinds: dict[str, set[str]] = {}
    for batch in itertools.batched(properties, LOOKUP_BATCH):
        rows = connection.execute(f"SELECT iri, type FROM entity WHERE iri IN ({', '.join('?' * len(batch))})", batch)
        for iri, type_ in rows:
            kinds.setdefault(iri, set()).add(type_)
    kept = {
        iri
        for iri in properties
        if EntityType.ANNOTATION_PROPERTY in (found := kinds.get(iri, set()))
        or (iri in BUILT_IN and not found & {EntityType.OBJECT_PROPERTY, EntityType.DATA_PROPERTY})
    }
    return read._replace(pairs=[(property_, value) for property_, value in read.pairs if property_ in kept])


def annotation_iris(annotations: Iterable[tuple[IRI, AnnotationValue]] | None) -> list[IRI]:
    """Return the IRIs annotations mention, their properties', IRI values' and axiom annotations', for their links."""
    mentioned: list[IRI] = []
    for property_, value in annotations or ():
        mentioned.append(property_)
        if isinstance(value, IRIValue):
            mentioned.append(value.iri)
        mentioned += (each for annotation in value.annotations for each in annotation.iris())
    return mentioned


def annotations_panel(
    read: ReadAnnotations, links: Mapping[IRI, EntityLink], settings: Settings, first: Sequence[str] = ()
) -> AnnotationsPanel:
    """Return the annotations panel for annotations `read_annotations` read, with their IRIs' links.

    The name properties come first, then the properties in `first`, in its order, then the rest (`group_annotations`).
    """
    if read.pairs is None:
        return AnnotationsPanel(groups=None, too_many=read.too_many)
    groups = group_annotations(
        read.pairs,
        [*name_property_iris(settings), *first],
        lambda each: shown_name(each, links),
        settings.language_ranking,
    )
    return AnnotationsPanel(groups=groups, annotations_left_out=read.annotations_left_out)


async def _read_axioms(request: Request, generation: int, iri: str, graphs: tuple[IRI, ...]) -> ReadAxioms:
    """Return an entity's axioms, rendered in a render worker, whether they're too many, and why not annotated.

    The axioms are None if they can't be shown: too many, or reading or rendering them failed, which is logged. If the
    fragment with its annotations fails, the OWLAPI on a malformed annotation or the render losing its worker, it's
    read again without them, under a key of its own (`FailureKey.without_annotations`), which is logged too.
    """
    settings: Settings = request.app.state.settings
    renderer: Renderer = request.app.state.renderer
    key = FailureKey(generation, iri, RenderPanel.OVERVIEW)
    try:
        fragment = await fetch_fragment(
            request.app.state.sparql, dataset_name(generation), iri, graphs, max_bytes=settings.render_max_bytes
        )
        fragment = await declared(request, generation, fragment, iri)
        left_out = fragment.annotations_left_out
        try:
            axioms = await renderer.entity_axioms(key, fragment.ntriples, iri)
        except (FragmentError, RenderFailedError) as error:
            if not fragment.annotations:
                raise
            logger.error(
                "Showing the axioms of %s without their annotations, which couldn't be read: %s", logged_iri(iri), error
            )
            axioms = await renderer.entity_axioms(key._replace(without_annotations=True), fragment.axioms, iri)
            left_out = AnnotationsLeftOut.FAILED
    except TooManyAxiomsError as error:
        logger.warning("Not showing the axioms of %s: %s", logged_iri(iri), error)
        return ReadAxioms(None, too_many=True)
    except (RenderError, FragmentError) as error:
        logger.error("Couldn't show the axioms of %s: %s", logged_iri(iri), error)
        not_cached()
        return ReadAxioms(None)
    except (SparqlError, RDFSyntaxError):
        logger.exception("Couldn't show the axioms of %s", logged_iri(iri))
        not_cached()
        return ReadAxioms(None)
    if left_out == AnnotationsLeftOut.FAILED:  # here, or reading the fragment (`fetch_fragment`)
        not_cached()
    return ReadAxioms(axioms, annotations_left_out=left_out)


async def declared(request: Request, generation: int, fragment: Fragment, iri: str) -> Fragment:
    """Return an entity's fragment with declarations of the undeclared object and data properties it uses.

    The entities hook decided their kinds from the whole ontology (`browl.axioms.with_declarations`), so the OWLAPI
    reads the fragment's assertions as it reads the ontology's.
    """
    predicates = await asyncio.to_thread(fragment_predicates, fragment.axioms, iri)
    if not predicates:
        return fragment
    reader: DerivedReader = request.app.state.derived
    logical = await reader.read(generation, lambda connection: undeclared_logical(connection, predicates))
    return with_declarations(fragment, logical)


def undeclared_logical(connection: sqlite3.Connection, predicates: Mapping[str, bool]) -> dict[str, bool]:
    """Return the predicates (`browl.axioms.fragment_predicates`) with no row in `entity`: undeclared logical ones.

    An undeclared property used as a predicate has an annotation-property row unless it's an object or data property.
    """
    listed: set[str] = set()
    for batch in itertools.batched(list(predicates), LOOKUP_BATCH):
        rows = connection.execute(f"SELECT iri FROM entity WHERE iri IN ({', '.join('?' * len(batch))})", batch)
        listed.update(iri for (iri,) in rows)
    return {iri: objects for iri, objects in predicates.items() if iri not in listed}


def read_equivalents(connection: sqlite3.Connection, iri: str) -> tuple[list[IRI], bool]:
    """Return the IRIs of the other members of a class's equivalence group (the `equiv_group` table), if it's in one.

    At most `MAX_EQUIVALENTS` of them, unsorted, so a huge group's query stops early, and whether there are more.
    """
    rows = connection.execute(
        "SELECT o.iri FROM entity AS e JOIN equiv_group AS g ON g.entity = e.id"
        " JOIN equiv_group AS m ON m.representative = g.representative JOIN entity AS o ON o.id = m.entity"
        " WHERE e.iri = ? AND e.type = ? AND o.id != e.id LIMIT ?",
        (iri, EntityType.CLASS, MAX_EQUIVALENTS + 1),
    )
    equivalents = [IRI.trusted(each) for (each,) in rows]
    return equivalents[:MAX_EQUIVALENTS], len(equivalents) > MAX_EQUIVALENTS

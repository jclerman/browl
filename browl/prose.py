"""Links to the entities that a page's prose mentions (U-53, DESIGN.md §3, Entity mentions in prose).

The annotations panel's values of prose properties, such as definitions, are split into segments, each plain text, a
link, or a choice among several entities, which `templates/annotations.html` renders and escapes.
"""

import itertools
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import NamedTuple

import anyio
from fastapi import Request

from browl.annotations import AnnotationValue, LiteralValue
from browl.derived import TYPE_LABELS, Entity, placeholders, ready_generation
from browl.enums import EntityType
from browl.jobs import JobState
from browl.links import LOOKUP_BATCH, EntityLink, read_entity_links
from browl.mentions import Mention, MentionFinder, MentionIndex, find_mentions
from browl.overview import AnnotationsPanel, shown_iri
from browl.pages import MAX_LITERAL_CHARS, cut_text, kept_chars, links_root, read_derived
from browl.precache.values import PROSE_PROPERTIES
from browl.rdf import IRI
from browl.settings import Settings
from browl.tokenizer import words
from browl.trie import MAX_KEY_CHARS

MAX_PROSE_CHARS = 20_000
"""The most characters of prose, as shown, whose mentions are looked up for a page, in the page's order. The values past
that are shown without links. The most on a page of HPO, Uberon or RadLex is 2,848 (`research/P-89`)."""

MAX_CHOICES = 500
"""The most entities that a page's choices offer in all, because each mention can name `browl.mentions.MAX_NAMES`. A
mention whose choices would exceed that is shown as text. The most on a page of those ontologies is 17."""

UNQUEUED_CHARS = 5_000
"""The most characters of literals, as shown, with which a page's lookup doesn't wait for its turn."""

LOOKUP_THREADS = 2
"""How many lookups for pages with more than `UNQUEUED_CHARS` run at once, so that they don't hold up other pages."""


@dataclass(frozen=True)
class Choice:
    """An entity that an ambiguous mention names.

    Attributes:
        link: How the page shows it.
        curie: Its CURIE; None if it has none.
        types: The labels of its types that the mention names: several if its IRI is punned.
        is_page: Whether it's the page's own entity, so it isn't linked.
    """

    link: EntityLink
    curie: str | None
    types: tuple[str, ...]
    is_page: bool


@dataclass(frozen=True)
class ChoiceList:
    """The entities to choose from, shared by all of a page's mentions that name the same ones by the same name.

    Attributes:
        number: Its number on the page, from 1, which its element's ID ends with.
        choices: The entities: first those whose display name is the mention's text, then by display name.
        more: Whether the mention can name others too (`browl.mentions.Mention.more`).
    """

    number: int
    choices: tuple[Choice, ...]
    more: bool


@dataclass(frozen=True)
class Segment:
    """A piece of a value's text, as written.

    Attributes:
        text: The text.
        link: The entity it mentions, if that's just one.
        choice: The entities it mentions, if they're several. At most one of `link` and `choice` is given.
    """

    text: str
    link: EntityLink | None = None
    choice: ChoiceList | None = None


@dataclass(frozen=True)
class LinkedProse:
    """The links in an annotations panel's prose.

    Attributes:
        segments: Each value with a link or choice, by its property and itself, as segments that make up the text shown.
        choice_lists: What the segments' choices offer, by number.
    """

    segments: Mapping[tuple[IRI, AnnotationValue], Sequence[Segment]] = field(default_factory=dict)
    choice_lists: Sequence[ChoiceList] = ()


async def read_prose(
    request: Request, state: JobState, panel: AnnotationsPanel, links: Mapping[IRI, EntityLink], page_iri: str | None
) -> LinkedProse:
    """Return the links in an annotations panel's prose, after waiting for a turn if it's long (`UNQUEUED_CHARS`).

    Args:
        request: The request.
        state: The job state the panel was read with.
        panel: The panel.
        links: The links the page shows the panel with; a value shown as an IRI (`shown_iri`) is left as it is.
        page_iri: The IRI of the page's own entity, which isn't linked.

    Raises:
        NotCurrentError: No generation is ready, or its derived database isn't current.
    """
    literals = [
        (group.property, value)
        for group in panel.groups or ()
        for value in group.values
        if isinstance(value, LiteralValue) and shown_iri(value, links) is None
    ]
    if not literals:
        return LinkedProse()
    settings: Settings = request.app.state.settings
    finder: MentionFinder = request.app.state.mentions
    limiter: anyio.CapacityLimiter = request.app.state.mention_lookups
    generation = ready_generation(state)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> LinkedProse:
        index = finder.index(generation, connection)
        return link_prose(connection, index, literals, settings, page_iri, prefix, root)

    shown = sum(kept_chars(value.lexical, MAX_LITERAL_CHARS) for _, value in literals)
    async with limiter if shown > UNQUEUED_CHARS else nullcontext():
        return await read_derived(request, read, state)


def link_prose(
    connection: sqlite3.Connection,
    index: MentionIndex,
    literals: Sequence[tuple[IRI, LiteralValue]],
    settings: Settings,
    page_iri: str | None,
    prefix: str,
    root: str,
) -> LinkedProse:
    """Return the links in the prose among an annotations panel's literals.

    Args:
        connection: The derived database.
        index: What every lookup of the database reads alike.
        literals: The panel's (property, value) pairs, in the page's order.
        settings: The settings, for which mentions are linked.
        page_iri: The IRI of the page's own entity.
        prefix: The reserved prefix.
        root: The app's root path, for links (`browl.pages.link_root`).
    """
    prose = prose_properties(connection, {property_ for property_, _ in literals})
    found: list[tuple[tuple[IRI, LiteralValue], list[tuple[Mention, dict[IRI, list[Entity]]]]]] = []
    offered = _Offered()
    room = MAX_PROSE_CHARS
    for property_, value in literals:
        if property_ not in prose:
            continue
        kept = kept_chars(value.lexical, MAX_LITERAL_CHARS)
        room -= kept
        if room < 0:
            break
        mentions = [
            (mention, named)
            for mention in find_mentions(
                connection,
                # Past the cut too, so that what's cut there isn't taken for a shorter name.
                value.lexical[: kept + MAX_KEY_CHARS],
                index,
                index.linked if settings.link_names else (),
                value.language,
                settings.link_entity_types,
            )
            if mention.end <= kept
            and (named := entities_to_link(mention, settings, page_iri))
            and (
                _is_link(mention, named)
                or offered.add(_offer(value.lexical[mention.start : mention.end], mention, named), len(named))
            )
        ]
        if mentions:
            found.append(((property_, value), mentions))
    iris = (iri for _, mentions in found for _, named in mentions for iri in named)
    links = read_entity_links(connection, iris, prefix, root)
    lists: dict[_Offer, ChoiceList] = {}

    def segment(text: str, mention: Mention, named: Mapping[IRI, Sequence[Entity]]) -> Segment:
        if _is_link(mention, named):
            (iri,) = named
            return Segment(text, link=links[iri])
        offer = _offer(text, mention, named)
        if offer not in lists:
            choices = [
                Choice(links[iri], entities[0].curie, _type_labels(entities), iri == page_iri)
                for iri, entities in named.items()
            ]
            choices.sort(key=lambda choice: _place(choice.link.name, offer.name))
            lists[offer] = ChoiceList(len(lists) + 1, tuple(choices), mention.more)
        return Segment(text, choice=lists[offer])

    segments: dict[tuple[IRI, AnnotationValue], Sequence[Segment]] = {}
    for key, mentions in found:
        shown = cut_text(key[1].lexical, MAX_LITERAL_CHARS)
        parts, end = [], 0
        for mention, named in mentions:
            parts.append(Segment(shown[end : mention.start]))
            parts.append(segment(shown[mention.start : mention.end], mention, named))
            end = mention.end
        parts.append(Segment(shown[end:]))
        segments[key] = [part for part in parts if part.text]
    return LinkedProse(segments, tuple(lists.values()))


class _Offer(NamedTuple):
    """What decides a choice's list, which mentions that agree on it share.

    Attributes:
        name: The words of the text, normalized, because entities with that name come first.
        entities: The entities' ids.
        more: Whether there are more (`Mention.more`).
    """

    name: tuple[str, ...]
    entities: tuple[int, ...]
    more: bool


class _Offered:
    """What a page's choices offer so far, each list once: at most `MAX_CHOICES` entities in all."""

    def __init__(self) -> None:
        self._offers: set[_Offer] = set()
        self._room = MAX_CHOICES

    def add(self, offer: _Offer, size: int) -> bool:
        """Add a list of this many entities if there's room; return whether it's offered."""
        if offer in self._offers:
            return True
        if size > self._room:
            return False
        self._offers.add(offer)
        self._room -= size
        return True


def _offer(text: str, mention: Mention, named: Mapping[IRI, Sequence[Entity]]) -> _Offer:
    """Return what decides the list of a mention with this text."""
    ids = tuple(entity.id for entities in named.values() for entity in entities)
    return _Offer(tuple(words(text)), ids, mention.more)


def _place(name: str, wanted: tuple[str, ...]) -> tuple[bool, str]:
    """Return an entity's sort key in a list, by its display name: first those with the name wanted, then by name."""
    return tuple(words(name)) != wanted, name.casefold()


def _is_link(mention: Mention, named: Mapping[IRI, Sequence[Entity]]) -> bool:
    """Return whether a mention of these entities, by IRI, is a link, rather than a choice."""
    return len(named) == 1 and not mention.more


def _type_labels(entities: Iterable[Entity]) -> tuple[str, ...]:
    """Return the labels of entities' types, in the order pages list them."""
    types = {entity.type for entity in entities}
    return tuple(TYPE_LABELS[type_] for type_ in EntityType if type_ in types)


def prose_properties(connection: sqlite3.Connection, properties: Iterable[IRI]) -> set[IRI]:
    """Return those of the properties that are prose: as pre-caching classified them, else if built in as such.

    Pre-caching doesn't classify a property without a string value, but its other values are on pages too.
    """
    wanted = list(properties)
    classified: dict[str, bool] = {}
    for batch in itertools.batched(wanted, LOOKUP_BATCH):
        rows = connection.execute(f"SELECT iri, prose FROM search_property WHERE iri IN ({placeholders(batch)})", batch)
        classified.update((iri, bool(prose)) for iri, prose in rows)
    return {iri for iri in wanted if classified.get(iri, iri in PROSE_PROPERTIES)}


def entities_to_link(mention: Mention, settings: Settings, page_iri: str | None) -> dict[IRI, list[Entity]]:
    """Return the entities a mention is linked to, by IRI, those of a punned IRI together; none if it isn't linked.

    Deprecated ones are left out if there's a current one, or `LINK_DEPRECATED` is off. The page's own is kept only
    with others, as one of the choices.
    """
    if not settings.link_stop_words and any(name.stop_word for name in mention.names):
        return {}
    current = [entity for entity in mention.entities if not entity.deprecated]
    named: dict[IRI, list[Entity]] = {}
    for entity in current or (mention.entities if settings.link_deprecated else ()):
        named.setdefault(entity.iri, []).append(entity)
    return {} if named.keys() == {page_iri} else named

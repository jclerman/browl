"""Links to the entities that a page's prose mentions (U-53, DESIGN.md §3, Entity mentions in prose).

The annotations panel's values of prose properties, such as definitions, are split into segments, each plain text, a
link, or a choice among several entities, which `templates/annotations.html` renders and escapes.
"""

import itertools
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import NamedTuple

import anyio
from fastapi import Request

from browl.annotations import AnnotationValue, LiteralValue
from browl.derived import TYPE_LABELS, Entity, ready_generation
from browl.enums import EntityType
from browl.jobs import JobState
from browl.links import EntityLink, read_entity_links
from browl.mentions import Mention, MentionFinder, MentionIndex, MentionLookup
from browl.overview import AnnotationsPanel, shown_iri
from browl.pages import MAX_LITERAL_CHARS, cut_text, kept_chars, links_root, read_derived
from browl.rdf import IRI
from browl.settings import Settings
from browl.tokenizer import words
from browl.trie import MAX_KEY_CHARS

MAX_PROSE_CHARS = 20_000
"""The most characters of prose, as shown, whose mentions are looked up for a page, in the page's order. The values past
that are shown without links."""

MAX_LOOKUPS = 250
"""The most terms looked up for a page that aren't cached (`browl.mentions.MentionLookup`). What it mentions by others
is shown as text, so a page can have more links once they're cached."""

MAX_LINK_CHARS = 200_000
"""The most characters that links and choices add to a page, about: their URLs and names, and `MARKUP_CHARS`. From the
first mention that would exceed it, all are shown as text."""

MARKUP_CHARS = 150
"""About how many characters the markup of a link, a choice's button or an entity in a choice's list has."""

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
    lookup = MentionLookup(
        connection,
        index,
        index.linked if settings.link_names else (),
        settings.link_entity_types,
        deprecated=settings.link_deprecated,
        stop_words=settings.link_stop_words,
        limit=MAX_LOOKUPS,
    )
    found: dict[tuple[IRI, LiteralValue], list[Mention]] = {}
    room = MAX_PROSE_CHARS
    for property_, value in literals:
        if property_ not in index.prose:
            continue
        kept = kept_chars(value.lexical, MAX_LITERAL_CHARS)
        room -= kept
        if room < 0:
            break
        # Past the cut too, so that what's cut there isn't taken for a shorter name.
        mentions = lookup.find(value.lexical[: kept + MAX_KEY_CHARS], value.language)
        found[property_, value] = [
            mention
            for mention in mentions
            if mention.end <= kept and any(entity.iri != page_iri for entity in mention.entities)
        ]
    every = [
        (_unique(value.lexical, mention), mention) for (_, value), mentions in found.items() for mention in mentions
    ]
    targets = _targets(connection, every, page_iri, prefix, root)
    segments: dict[tuple[IRI, AnnotationValue], Sequence[Segment]] = {}
    lists: dict[int, ChoiceList] = {}
    for key, mentions in found.items():
        shown = cut_text(key[1].lexical, MAX_LITERAL_CHARS)
        parts, end = [], 0
        # `targets` ends early once the page has had its links' characters; and it's last, so none is taken in vain.
        for mention, target in zip(mentions, targets, strict=False):
            parts.append(Segment(shown[end : mention.start]))
            text = shown[mention.start : mention.end]
            if isinstance(target, ChoiceList):
                lists[target.number] = target
                parts.append(Segment(text, choice=target))
            else:
                parts.append(Segment(text, link=target))
            end = mention.end
        if parts:
            parts.append(Segment(shown[end:]))
            segments[key] = [part for part in parts if part.text]
    return LinkedProse(segments, tuple(lists.values()))


class _Unique(NamedTuple):
    """What decides what a mention becomes, so that mentions that agree on it become the same.

    Attributes:
        name: The words of its text, normalized, because entities with that name come first in a choice.
        entities: The ids of the entities it names.
        more: Whether it can name others too (`Mention.more`).
    """

    name: tuple[str, ...]
    entities: tuple[int, ...]
    more: bool


def _unique(lexical: str, mention: Mention) -> _Unique:
    """Return what decides what a mention in a literal becomes."""
    ids = tuple(entity.id for entity in mention.entities)
    return _Unique(tuple(words(lexical[mention.start : mention.end])), ids, mention.more)


def _by_iri(entities: Iterable[Entity]) -> dict[IRI, list[Entity]]:
    """Return entities by IRI: those of a punned one are one entity to a reader."""
    named: dict[IRI, list[Entity]] = {}
    for entity in entities:
        named.setdefault(entity.iri, []).append(entity)
    return named


def _targets(
    connection: sqlite3.Connection,
    mentions: Sequence[tuple[_Unique, Mention]],
    page_iri: str | None,
    prefix: str,
    root: str,
) -> Iterator[EntityLink | ChoiceList]:
    """Yield what each of a page's mentions becomes, a link or a choice, until `MAX_LINK_CHARS` is spent.

    Each unique mention is decided once. A choice's list counts once, and is never cut. The other arguments are
    `link_prose`'s.
    """
    # Those whose markup alone fits, and the first whose doesn't: so few entities' links are read, whatever is found.
    named: dict[_Unique, dict[IRI, list[Entity]]] = {}
    room = MAX_LINK_CHARS
    for unique, mention in mentions:
        if unique not in named:
            named[unique] = _by_iri(mention.entities)
            room -= MARKUP_CHARS * len(named[unique])
            if room < 0:
                break
    links = read_entity_links(connection, (iri for entities in named.values() for iri in entities), prefix, root)
    decided: dict[_Unique, EntityLink | ChoiceList] = {}
    lists = itertools.count(1)
    room = MAX_LINK_CHARS
    for unique, _ in mentions:
        repeated = unique in decided
        if not repeated:
            decided[unique] = _target(unique, named[unique], links, page_iri, lists)
        target = decided[unique]
        if isinstance(target, EntityLink):
            room -= _cost(target)
        else:
            room -= MARKUP_CHARS + (0 if repeated else sum(_cost(choice.link) for choice in target.choices))
        if room < 0:
            return
        yield target


def _target(
    unique: _Unique,
    named: Mapping[IRI, Sequence[Entity]],
    links: Mapping[IRI, EntityLink],
    page_iri: str | None,
    numbers: Iterator[int],
) -> EntityLink | ChoiceList:
    """Return what a unique mention becomes, given the entities it names, by IRI, and the numbers left for lists.

    A choice's list has first those whose display name is the mention's text.
    """
    if len(named) == 1 and not unique.more:
        return links[next(iter(named))]
    choices = [
        Choice(links[iri], entities[0].curie, _type_labels(entities), iri == page_iri)
        for iri, entities in named.items()
    ]
    choices.sort(key=lambda choice: (tuple(words(choice.link.name)) != unique.name, choice.link.name.casefold()))
    return ChoiceList(next(numbers), tuple(choices), unique.more)


def _cost(link: EntityLink) -> int:
    """Return about how many characters a link to an entity adds to a page."""
    return MARKUP_CHARS + len(link.href or "") + len(link.name)


def _type_labels(entities: Iterable[Entity]) -> tuple[str, ...]:
    """Return the labels of entities' types, in the order pages list them."""
    types = {entity.type for entity in entities}
    return tuple(TYPE_LABELS[type_] for type_ in EntityType if type_ in types)

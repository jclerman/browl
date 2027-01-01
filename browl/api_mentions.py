"""The JSON API's answer to a text: the entities it mentions (U-54; DESIGN.md §3, Entity mentions in prose, The route).

`browl.mentions` finds them. This makes the response, as JSON, within a limit on its size. All of it runs in the thread
pool, as a long text's takes a while.
"""

import logging
import sqlite3
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import nullcontext

import anyio
from fastapi import Request, status
from pydantic_core import to_json

from browl import enums
from browl.api_models import (
    EntityType,
    MentionedEntity,
    MentionMatch,
    MentionMatchedBy,
    MentionName,
    Mentions,
    MentionsRequest,
    NameConfidence,
    TextMention,
    TextUnits,
    api_value,
)
from browl.api_reads import ReadError
from browl.derived import Entity, entities_where, placeholders, ready_generation
from browl.enums import ReadFailure
from browl.links import read_entity_links
from browl.mentions import Mention, MentionFinder, MentionIndex, MentionLookup, names_under
from browl.pages import cut_name, cut_text, links_root, read_derived
from browl.prose import UNQUEUED_CHARS
from browl.rdf import IRI
from browl.turns import BusyError, turn

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 8_000_000
"""The largest response, in bytes. The mentions from the first that doesn't fit are left out."""

MAX_VALUE_CHARS = 1_000
"""The most characters of a name given, the `…` that ends a longer one included."""

LOOKUP_THREADS = 1
"""How many texts longer than `UNQUEUED_CHARS` are looked up at once, apart from pages' prose (`browl.prose`)."""

LOOKUP_WAIT_S = 10
"""How long such a text waits for its turn before it gets 503, in seconds; also the 503's `Retry-After`."""

MAX_WAITING = 10
"""How many such texts wait at once. Any more get 503 without waiting, as each holds its text and options in memory."""

MAX_ESCAPED_CHAR_BYTES = 12
"""The most bytes a character takes in JSON: escaped as two UTF-16 code units, as in `\\ud83d\\ude00`."""

MENTIONS_OPTIONS_BYTES = 64 * 1024
"""The most bytes a request for a text's mentions may take besides the text, such as the properties' IRIs."""

READ_AHEAD = 100
"""How many entities are read at a time, as reading each match's alone takes two queries for each."""


def max_body_bytes(max_chars: int) -> int:
    """Return the largest body of a request for a text's mentions, given the longest text accepted.

    Every such text fits, however it's escaped.
    """
    return max_chars * MAX_ESCAPED_CHAR_BYTES + MENTIONS_OPTIONS_BYTES


async def read_mentions[T](
    request: Request, query: MentionsRequest, answer: Callable[[Mentions], T], most: int | None = None
) -> T:
    """Return the mentions in a text, in the form `answer` gives them.

    Args:
        request: The request.
        query: The text, and which mentions to find.
        answer: Makes the caller's answer, in the thread pool, as there can be many.
        most: The most mentions to give; None for as many as fit in `MAX_RESPONSE_BYTES`.

    Raises:
        ReadError: 400, a property has no names to find; 413, the text is longer than `MENTIONS_MAX_CHARS`; 503, other
            long texts are being looked up.
        NotCurrentError: No generation is ready, or its derived database isn't current.
    """
    max_chars: int = request.app.state.settings.mentions_max_chars
    if len(query.text) > max_chars:
        raise ReadError(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"The text has {len(query.text):,} characters; the most this site accepts is {max_chars:,}.",
            ReadFailure.TEXT_TOO_LONG,
        )
    finder: MentionFinder = request.app.state.mentions
    prefix, root = links_root(request)
    long = len(query.text) > UNQUEUED_CHARS
    limiter: anyio.CapacityLimiter = request.app.state.api_mention_lookups
    try:
        async with turn(limiter, LOOKUP_WAIT_S, MAX_WAITING) if long else nullcontext():
            # Only now, so that a text that waited is looked up in the ontology served by then.
            state = await request.app.state.jobs.current()
            generation = ready_generation(state)

            def read(connection: sqlite3.Connection) -> T:
                return answer(find(connection, finder.index(generation, connection), query, prefix, root, most))

            return await read_derived(request, read, state)
    except BusyError as error:
        logger.warning("Refused a text of %d characters: others are being looked up", len(query.text))
        raise ReadError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The server is busy with other long texts. Try again shortly.",
            headers={"Retry-After": str(LOOKUP_WAIT_S)},
        ) from error


def find(
    connection: sqlite3.Connection,
    index: MentionIndex,
    query: MentionsRequest,
    prefix: str,
    root: str,
    most: int | None = None,
) -> Mentions:
    """Return the mentions in a text.

    Args:
        connection: The derived database.
        index: What every lookup of the database reads alike.
        query: The text, and which mentions to find.
        prefix: The reserved prefix.
        root: What links start with (`browl.pages.link_base`).
        most: The most mentions to give; None for as many as fit in `MAX_RESPONSE_BYTES`.

    Raises:
        ReadError: 400, a property listed has no names to find.
    """
    types = [api_value(enums.EntityType, each) for each in query.type]
    lookup = MentionLookup(
        connection,
        index,
        _name_properties(connection, index, query),
        types,
        deprecated=query.deprecated,
        stop_words=query.stop_words,
    )
    found = lookup.find(query.text, query.language)
    return _response(connection, query.text, found, query.units, prefix, root, most)


def _name_properties(connection: sqlite3.Connection, index: MentionIndex, query: MentionsRequest) -> Collection[str]:
    """Return the IRIs of the properties whose names count: by default, those by which pages link names.

    Raises:
        ReadError: 400, a property listed has no names to find.
    """
    if not query.names:
        return ()
    if query.property is None:
        return index.linked | (index.low_confidence - index.blocked) if query.low_confidence else index.linked
    under = {iri: names_under(connection, index.properties, [iri]) for iri in query.property}
    if nameless := [iri for iri, iris in under.items() if not iris]:
        raise ReadError(
            status.HTTP_400_BAD_REQUEST,
            f"This ontology has no names to find by: {', '.join(map(cut_name, nameless))}.",
        )
    return frozenset().union(*under.values())


def _utf_16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


_LENGTH: Mapping[TextUnits, Callable[[str], int]] = {TextUnits.CODE_POINTS: len, TextUnits.UTF_16: _utf_16_length}


def _size(value: object) -> int:
    """Return how many bytes a value takes in a JSON list, with its comma."""
    return len(to_json(value)) + 1


def _response(
    connection: sqlite3.Connection,
    text: str,
    found: Sequence[Mention],
    units: TextUnits,
    prefix: str,
    root: str,
    most: int | None,
) -> Mentions:
    """Return a text's mentions, up to the first that would exceed `MAX_RESPONSE_BYTES` in JSON, or `most`.

    What a mention matches, and an entity, counts once, with the first mention that has it.
    """
    length = _LENGTH[units]
    mentions: list[TextMention] = []
    matches: list[MentionMatch] = []
    entities: dict[IRI, MentionedEntity] = {}
    reader = _EntityReader(connection, found, prefix, root)
    # Each match's number, by identity, as comparing up to 50 entities and names for each mention is slow: a lookup
    # gives the same tuples for each mention of a term. They stay alive in `found`, so no two have the same id.
    numbers: dict[tuple[enums.MentionMatchedBy, int, int], int] = {}
    # Also by its JSON, as terms can match the same: an ID's spellings, such as `Heart_1` and `ex:heart_1`.
    by_json: dict[bytes, int] = {}
    empty = Mentions(mentions=[], matches=[], entities={}, units=units, next_offset=length(text))
    room = MAX_RESPONSE_BYTES - len(to_json(empty))
    offset, end = 0, 0  # of the last mention's end: in the units, and in code points
    next_offset = None
    for mention in found:
        offset += length(text[end : mention.start])
        if len(mentions) == most:
            next_offset = offset
            break
        key = mention.by, id(mention.entities), id(mention.names)
        match, added = None, {}
        if key not in numbers:
            match = _match(mention)
            numbers[key] = by_json.setdefault(to_json(match), len(matches))
            if numbers[key] < len(matches):
                match = None  # given already
        placed = TextMention(offset=offset, length=length(text[mention.start : mention.end]), match=numbers[key])
        room -= _size(placed)
        if match is not None:
            added = {iri: entity for iri, entity in reader.read(match.entities).items() if iri not in entities}
            room -= _size(match) + _size(added)
        if room < 0:
            next_offset = offset
            break
        mentions.append(placed)
        if match is not None:
            matches.append(match)
            entities |= added
        offset, end = offset + placed.length, mention.end
    return Mentions(mentions=mentions, matches=matches, entities=entities, units=units, next_offset=next_offset)


def _match(mention: Mention) -> MentionMatch:
    """Return what a mention matches as the API gives it: a punned IRI's entities are one."""
    iris = {entity.id: entity.iri for entity in mention.entities}
    names = [
        MentionName(
            entity=iris[name.entity],
            value=cut_text(name.value, MAX_VALUE_CHARS),
            value_truncated=len(name.value) > MAX_VALUE_CHARS,
            property=name.property,
            language=name.language,
            confidence=api_value(NameConfidence, name.confidence),
            stop_word=name.stop_word,
        )
        for name in mention.names
    ]
    return MentionMatch(
        matched_by=api_value(MentionMatchedBy, mention.by),
        entities=list(dict.fromkeys(iris.values())),
        more_entities=mention.more,
        names=list(dict.fromkeys(names)),
    )


class _EntityReader:
    """Reads the entities that mentions name, `READ_AHEAD` at a time, so at most about that many that aren't given.

    Args:
        connection: The derived database.
        found: The mentions, in the order in which their entities are asked for.
        prefix: The reserved prefix.
        root: What links start with (`browl.pages.link_base`).
    """

    def __init__(self, connection: sqlite3.Connection, found: Sequence[Mention], prefix: str, root: str) -> None:
        """Read nothing yet."""
        self._connection = connection
        self._ahead = _iris(found)
        self._prefix = prefix
        self._root = root
        self._known: dict[IRI, MentionedEntity] = {}

    def read(self, iris: Collection[IRI]) -> dict[IRI, MentionedEntity]:
        """Return entities as the API gives them, by IRI, in the order given."""
        wanted = {iri: None for iri in iris if iri not in self._known}
        if wanted:
            while len(wanted) < READ_AHEAD and (iri := next(self._ahead, None)) is not None:
                if iri not in self._known:
                    wanted[iri] = None
            self._known |= _entities(self._connection, wanted, self._prefix, self._root)
        return {iri: self._known[iri] for iri in iris}


def _iris(found: Iterable[Mention]) -> Iterator[IRI]:
    """Yield the IRIs of the entities that mentions name, those of a repeated mention once."""
    seen = set()
    for mention in found:
        if id(mention.entities) not in seen:  # as in `_response`
            seen.add(id(mention.entities))
            yield from (entity.iri for entity in mention.entities)


def _entities(
    connection: sqlite3.Connection, iris: Collection[IRI], prefix: str, root: str
) -> dict[IRI, MentionedEntity]:
    """Return entities as the API gives them, by IRI, each with all its types."""
    typed: dict[IRI, list[Entity]] = {iri: [] for iri in iris}
    for entity in entities_where(connection, f"iri IN ({placeholders(iris)})", iris):
        typed[entity.iri].append(entity)
    links = read_entity_links(connection, iris, prefix, root)
    return {
        iri: MentionedEntity(
            name=links[iri].name,
            href=links[iri].href,
            deprecated=links[iri].deprecated,
            curie=each[0].curie,
            types=[api_value(EntityType, entity.type) for entity in each],
        )
        for iri, each in typed.items()
    }

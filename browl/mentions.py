"""Finding the entities mentioned in a text (DESIGN.md §3, Entity mentions in prose).

The mentions hook (`browl.precache.mentions`) stores what the lookup reads. The guards against false matches are here,
so that changing them needs no rebuild.
"""

import logging
import re
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from typing import NamedTuple

from browl.caches import LRUCache
from browl.derived import DerivedReader, Entity, PerGeneration, entities_where, placeholders
from browl.enums import EntityType, MentionMatchedBy, NameConfidence
from browl.language_tags import is_language_tag
from browl.names import properties_by_iri
from browl.precache.mentions import default_properties, with_sub_properties
from browl.precache.values import PROSE_PROPERTIES
from browl.rdf import IRI
from browl.settings import Settings
from browl.tokenizer import Token, cased_words, normalized, tokenize, words
from browl.trie import MAX_KEY_CHARS, Match, TokenTrie

logger = logging.getLogger(__name__)

ANY_CASE_CHARS = 3
"""The fewest letters and digits of a name that matches in any case. A shorter one matches only as it's written, but for
accents and such (`browl.tokenizer.cased_words`): "CT" does, but the "al" of "et al." isn't aluminum, "Al"."""

STOP_WORDS = frozenset(
    words(
        """
        a about above after against all also am among an and any are as at be because been before being below between
        both but by can could did do does during each either else for from had has have he hence her here him his how if
        in into is it its may me might more most must my neither no nor not of off on only onto or other our out over
        own per same shall she should so some such than that the their them then there these they this those through
        thus to too under until up upon us very via was we were what when where whether which while who whom whose why
        will with within without would yet you your
        """
    )
)
"""English words that say how others relate. A name made only of them matches only as it's written too, however long:
"US", for ultrasound, isn't "us"."""

MAX_ENTITIES = 50
"""The most entities a mention gives (`Mention.more`), because any number can share a name or ID. Those with exact names
come before those with low-confidence ones, which only fill the places left."""

MAX_NAMES = 50
"""Once a mention has this many names, it gives only the first of each entity's, because one can have any number."""

TERM_CACHE_BYTES = 32 * 1024 * 1024
"""The most memory that what's cached of the terms looked up takes, about (`MentionIndex.terms`)."""

MAX_CACHED_TERMS = 100_000
"""The most terms cached. Those that name one entity take about 1.5 KB each, so the memory runs out first."""

_SURROGATE = re.compile("[\ud800-\udfff]")  # alone, because a string's pairs are one character
_SIGNS = frozenset("+-")
_WORD = re.compile(r"[^\W_]+")  # of a name's tokens, as several can be one token: "of:the"
_NO_LANGUAGE = "-"  # for a tag that no name has
_OBJECT_BYTES = 400  # about what an entity, a name or a cache entry takes, but for its strings

type _Case = tuple[str, ...] | None  # a name's words, case kept, if it matches only as it's written; else None


@dataclass(frozen=True)
class MatchedName:
    """A name-like value that a mention matched.

    Attributes:
        entity: The entity it's on (`Entity.id`).
        value: It, as the ontology has it.
        property: The IRI of the property it's asserted with.
        language: Its language tag, lowercased; None if it has none.
        confidence: Its property's: `LOW` for those of `LOW_CONFIDENCE_NAME_PROPERTIES` and their sub-properties.
        stop_word: Whether it's made only of `STOP_WORDS`, and isn't all in capitals with at least 2 letters: "with"
            and "In" (indium), but not "US". The text may then well not mean the entity. It doesn't lower `confidence`.
    """

    entity: int
    value: str
    property: IRI
    language: str | None
    confidence: NameConfidence
    stop_word: bool


@dataclass(frozen=True)
class Mention:
    """A mention of one or more entities in a text: `text[start:end]`, in code points.

    Attributes:
        start: Where it starts.
        end: Where it ends.
        by: How it matched.
        entities: The entities it names, by IRI, then type: a punned IRI has one for each of its types.
        names: The names that matched, in the entities' order: at least one of each entity's, and all unless they're
            many (`MAX_NAMES`). None unless `by` is `NAME`: a mention by ID is always certain.
        more: Whether it names more entities than `MAX_ENTITIES`, so it doesn't give them all. If it gives one by a
            low-confidence name alone, it gives every one with an exact name.
    """

    start: int
    end: int
    by: MentionMatchedBy
    entities: tuple[Entity, ...]
    names: tuple[MatchedName, ...] = ()
    more: bool = False


class _Options(NamedTuple):
    """The options of a lookup that decide what a term names.

    Attributes:
        properties: The numbers of the properties whose names count, as the bits of an integer, which is small however
            many there are.
        types: The types of entity that count.
        deprecated: As for `MentionLookup`.
        stop_words: As for `MentionLookup`.
    """

    properties: int
    types: frozenset[EntityType]
    deprecated: bool
    stop_words: bool


class _Key(NamedTuple):
    """What decides what a term names. Its size is bounded, whatever the text (`MAX_KEY_CHARS`, `_primary_language`).

    Attributes:
        term: Its number in the trie.
        written: How the text has it, where that matters: a name's words, with their case (`_case_matters`), or for a
            tie between IDs, the exact text; else None.
        language: The text's primary language (`_primary_language`); None if it isn't known.
        options: The lookup's.
    """

    term: int
    written: tuple[str, ...] | str | None
    language: str | None
    options: _Options


@dataclass(frozen=True)
class _Named:
    """What a term names.

    Attributes:
        entities: As `Mention.entities`.
        names: As `Mention.names`: none if it's an ID.
        more: As `Mention.more`.
        tied: Whether it's the ID of several entities, so how the text has it decides (`MentionLookup._settled`).
        hides: Whether it counts among overlapping matches: always if it names any entity; if it names none, because
            it names only deprecated ones that aren't wanted, or wasn't looked up.
    """

    entities: tuple[Entity, ...] = ()
    names: tuple[MatchedName, ...] = ()
    more: bool = False
    tied: bool = False
    hides: bool = True


_NOTHING = _Named(hides=False)
_HIDDEN = _Named()


def _size(key: _Key, named: _Named) -> int:
    """Return about how many bytes an entry of `MentionIndex.terms` takes."""
    entities = ((e.iri, e.path, e.fragment, e.display_name, e.curie) for e in named.entities)
    strings = [key.written or "", *(text for texts in entities for text in texts), *(n.value for n in named.names)]
    if isinstance(key.written, tuple):
        strings += key.written
    objects = 1 + len(named.entities) + len(named.names)
    return objects * _OBJECT_BYTES + sys.getsizeof(key.options.properties) + sum(map(sys.getsizeof, strings))


@dataclass(frozen=True)
class MentionIndex:
    """What every lookup of a derived database reads alike.

    Attributes:
        trie: The names and identifiers (`mention_trie`).
        properties: The properties whose values are names in it, by IRI, with their ids.
        low_confidence: The IRIs of those that are in `LOW_CONFIDENCE_NAME_PROPERTIES`, or sub-properties of one.
        linked: The IRIs of those by which pages link names (`browl.prose`): the ones in `LINK_NAME_PROPERTIES`, or
            sub-properties of one, whatever their confidence; if it's empty, all but the low-confidence ones. Either way
            without those in `BLOCKED_LINK_NAME_PROPERTIES`, or sub-properties of one.
        blocked: The IRIs of those that are in `BLOCKED_LINK_NAME_PROPERTIES`, or sub-properties of one.
        prose: The IRIs of the prose properties: as pre-caching classified them, and the built-in ones that it didn't,
            because they have no string value.
        unmatched: The entries of `LINK_NAME_PROPERTIES` and `BLOCKED_LINK_NAME_PROPERTIES`, by setting, that change
            nothing, because no property of `properties` is one or under one.
        terms: What each term looked up names, "nothing" included.
    """

    trie: TokenTrie
    properties: Mapping[str, int]
    low_confidence: frozenset[str]
    linked: frozenset[str]
    blocked: frozenset[str]
    prose: frozenset[str]
    unmatched: Mapping[str, Sequence[str]]
    terms: LRUCache[_Key, _Named] = field(
        default_factory=lambda: LRUCache(MAX_CACHED_TERMS, TERM_CACHE_BYTES, _size), compare=False
    )

    @classmethod
    def read(cls, connection: sqlite3.Connection, settings: Settings) -> "MentionIndex":
        """Read it from the database, which must have been built with the same `EXTRA_PREFIXES`."""
        (data,) = connection.execute("SELECT trie FROM mention_trie").fetchone()
        names = default_properties(connection)
        rows = connection.execute("SELECT iri, id, prose FROM search_property").fetchall()
        properties = {iri: id_ for iri, id_, _ in rows if id_ in names}
        prose = {iri for iri, _, prose in rows if prose} | (set(PROSE_PROPERTIES) - {iri for iri, *_ in rows})

        def under(listed: Collection[str]) -> frozenset[str]:
            """Return the IRIs of the properties that a setting lists, or sub-properties of one."""
            return names_under(connection, properties, properties_by_iri(listed, settings))

        chosen = {name: under([name]) for name in settings.link_name_properties}
        blocked = {name: under([name]) for name in settings.blocked_link_name_properties}
        unmatched = {
            setting: tuple(name for name, iris in resolved.items() if not iris)
            for setting, resolved in (("LINK_NAME_PROPERTIES", chosen), ("BLOCKED_LINK_NAME_PROPERTIES", blocked))
        }
        for setting, entries in unmatched.items():
            for name in entries:
                logger.warning("%s has %r, by which this ontology has no names that can be linked", setting, name)
        low = under(settings.low_confidence_name_properties)
        linked = frozenset().union(*chosen.values()) if chosen else properties.keys() - low
        all_blocked = frozenset[str]().union(*blocked.values())
        return cls(
            TokenTrie.from_bytes(data),
            properties,
            low,
            frozenset(linked) - all_blocked,
            all_blocked,
            frozenset(prose),
            unmatched,
        )


def names_under(
    connection: sqlite3.Connection, properties: Mapping[str, int], listed: Collection[str]
) -> frozenset[str]:
    """Return the IRIs of the properties with names to find that are listed, or are sub-properties of one listed.

    Args:
        connection: The derived database.
        properties: The properties with names to find (`MentionIndex.properties`).
        listed: IRIs of properties, whether they have such names or not.
    """
    ids = with_sub_properties(connection, listed)
    return frozenset(iri for iri, id_ in properties.items() if id_ in ids)


class MentionFinder:
    """Finds the entities mentioned in texts, keeping what every lookup reads alike for the newest generation.

    Args:
        reader: Reads the derived database.
        settings: The settings, for `MentionIndex.read`.
    """

    def __init__(self, reader: DerivedReader, settings: Settings) -> None:
        """Read through the reader, with nothing kept yet."""
        self.reader = reader
        self._index = PerGeneration(lambda connection: MentionIndex.read(connection, settings))

    def index(self, generation: int, connection: sqlite3.Connection) -> MentionIndex:
        """Return what every lookup of a generation reads alike, for a caller with a connection to its database."""
        return self._index.get(generation, connection)

    async def find(
        self,
        generation: int,
        text: str,
        properties: Collection[str] | None = None,
        language: str | None = None,
        types: Collection[EntityType] = tuple(EntityType),
        *,
        include_low_confidence: bool = False,
        deprecated: bool = True,
        stop_words: bool = True,
    ) -> list[Mention]:
        """Return the mentions in a text of a generation's entities (`find_mentions`).

        Raises:
            NotCurrentError: The generation's derived database isn't current.
        """
        return await self.reader.read(
            generation,
            lambda connection: find_mentions(
                connection,
                text,
                self.index(generation, connection),
                properties,
                language,
                types,
                include_low_confidence=include_low_confidence,
                deprecated=deprecated,
                stop_words=stop_words,
            ),
        )


def find_mentions(
    connection: sqlite3.Connection,
    text: str,
    index: MentionIndex,
    properties: Collection[str] | None = None,
    language: str | None = None,
    types: Collection[EntityType] = tuple(EntityType),
    *,
    include_low_confidence: bool = False,
    deprecated: bool = True,
    stop_words: bool = True,
) -> list[Mention]:
    """Return the mentions of entities in a text, in order; no two overlap.

    A match covers whole tokens (`browl.tokenizer`), so an ID or name isn't found within a longer one that joins words:
    `:0001250` isn't in `MP:0001250`, nor `part_of` in `proper_part_of`.

    An entity is mentioned by one of its own IDs, or by a name. Its IDs are its IRI, its CURIE, the end of its IRI
    (`browl.precache.mentions.iri_id`) and its values of the ID properties. IDs and names match if their normalized
    tokens do, so in any case, and with `_` for `:`; a name only if the guards allow it too (a letter in it,
    `ANY_CASE_CHARS`, `STOP_WORDS`, the language). A run of tokens that's an ID mentions only the entities whose own it
    is, not those that have it as a name, such as a former ID. If it's the ID of several, and exactly the IRI or CURIE
    of some, it mentions only those: `ex:Disease` isn't `ex:disease`. Of the entities left, by ID or name, it mentions
    the deprecated ones only if there's no current one.

    Of overlapping matches, the longest is taken, in tokens, then the leftmost, once those that name nothing that counts
    are dropped. So to leave out an entity, such as the page's own, drop it from the result: a mention within one of its
    names isn't found instead. Nothing sets a web address apart: a name or ID within one matches, unless the whole of it
    is an entity's IRI, which is longer.

    The time it takes grows with the text's length, not its square: a token starts at most
    `browl.precache.mentions.MAX_NAME_TOKENS` matches, each found within `browl.trie.MAX_KEY_CHARS` characters and
    giving at most `MAX_ENTITIES` entities, exact names before low-confidence ones. To find names, it may read
    past all of a name's values in other languages, or cases if case matters, but only once per text, in however many
    cases the text has the name. What a term names is cached (`MentionIndex.terms`). The caller limits the text's
    length. To limit the terms looked up for several texts together, use `MentionLookup`.

    Args:
        connection: The derived database.
        text: The text. A lone surrogate, which no name has, matches nothing.
        index: What every lookup of the database reads alike.
        properties: The IRIs of the properties whose names count, whatever their confidence, without their
            sub-properties unless listed too. Only those in `MentionIndex.properties` have names to find. None for all
            of these, but for the low-confidence ones, unless `include_low_confidence`.
        language: The text's language tag, if known: names tagged with another language don't count. Any string will
            do: one that's no tag is another language than any name's.
        types: The types of entity to find; the others are as if the ontology didn't have them. So a caller can leave
            out relations, such as "contains", with all but `browl.derived.PROPERTY_TYPES`.
        include_low_confidence: Whether low-confidence names count too, if `properties` is None; it changes nothing
            otherwise. Names that don't count are as if the ontology didn't have them: they can't hide others.
        deprecated: Whether to give mentions that name only deprecated entities. Even if not, they hide others: "lung"
            isn't found in "old lung".
        stop_words: Whether names tagged as stop words count (`MatchedName.stop_word`).
    """
    if properties is None:
        properties = index.properties.keys() - (frozenset() if include_low_confidence else index.low_confidence)
    lookup = MentionLookup(connection, index, properties, types, deprecated=deprecated, stop_words=stop_words)
    return lookup.find(text, language)


def _storable(text: str) -> str:
    """Return a text without lone surrogates, which SQLite refuses."""
    return _SURROGATE.sub("\ufffd", text)


def _primary_language(tag: str | None) -> str | None:
    """Return the first part of a language tag, by which languages are compared; `_NO_LANGUAGE` if no name can have it.

    So there are few of them, whatever the texts' tags are.
    """
    if tag is None:
        return None
    primary = tag.partition("-")[0].lower()
    return primary if is_language_tag(primary) else _NO_LANGUAGE


def _signed(tokens: Sequence[Token], match: Match) -> bool:
    """Return whether a `-` or `+` is directly after a match, which can change its meaning, as in "CD4-"."""
    if match.end == len(tokens):
        return False
    following = tokens[match.end]
    return following.start == tokens[match.end - 1].end and following.text in _SIGNS


def _without_overlaps(found: Iterable[tuple[Match, _Key, _Named]], length: int) -> list[tuple[Match, _Key, _Named]]:
    """Return the matches to keep of those found in `length` tokens, by start: the longest first, then the leftmost."""
    taken = bytearray(length)
    kept = []
    for each in sorted(found, key=lambda item: (item[0].start - item[0].end, item[0].start)):
        match = each[0]
        # No match kept is shorter, so one that overlaps this covers its first token or its last.
        if not taken[match.start] and not taken[match.end - 1]:
            taken[match.start : match.end] = b"\x01" * (match.end - match.start)
            kept.append(each)
    return sorted(kept, key=lambda item: item[0].start)


class MentionLookup:
    """Finds the mentions in texts with the same options (`find_mentions`), such as those of a page.

    Args:
        connection: The derived database.
        index: What every lookup of the database reads alike.
        properties: The IRIs of the properties whose names count.
        types: The types of entity to find.
        deprecated: Whether to give mentions that name only deprecated entities.
        stop_words: Whether names tagged as stop words count.
        limit: The most terms to look up that aren't cached, for all the texts together; None for any number. A match
            past that isn't given, but hides those it overlaps, so a shorter name is never found in its place. A name
            counts once for each language, and if its case matters, each case; an ID of several entities also once for
            each way it's written.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        index: MentionIndex,
        properties: Collection[str],
        types: Collection[EntityType] = tuple(EntityType),
        *,
        deprecated: bool = True,
        stop_words: bool = True,
        limit: int | None = None,
    ) -> None:
        """Look nothing up yet."""
        self._connection = connection
        self._index = index
        counted = index.properties.keys() & set(properties)
        rated = {
            NameConfidence.EXACT: counted - index.low_confidence,
            NameConfidence.LOW: counted & index.low_confidence,
        }
        # Exact ones first, because `_rows` reads them in this order.
        self._properties = {
            confidence: {index.properties[iri]: IRI.trusted(iri) for iri in iris}
            for confidence, iris in rated.items()
            if iris
        }
        numbers = sum(1 << index.properties[iri] for iri in counted)
        self._options = _Options(numbers, frozenset(types), deprecated, stop_words)
        self._types = tuple(self._options.types)
        self._left = limit

    def find(self, text: str, language: str | None = None) -> list[Mention]:
        """Return the mentions in a text, in order, as `find_mentions` does, given its language tag if known."""
        text = _storable(text)
        tokens = normalized(tokenize(text))
        matches = self._index.trie.matches([token.text for token in tokens])
        found = self._named_by(text, tokens, (match for match in matches if not _signed(tokens, match)), language)
        mentions = []
        for match, key, named in _without_overlaps(found, len(tokens)):
            start, end = tokens[match.start].start, tokens[match.end - 1].end
            written = text[start:end]
            if named.tied:
                named = self._settled(key, written, named)
            if named.entities:
                by = MentionMatchedBy.NAME if named.names else _matched_by(written, named.entities)
                mentions.append(Mention(start, end, by, named.entities, named.names, named.more))
        return mentions

    def _named_by(
        self, text: str, tokens: Sequence[Token], matches: Iterable[Match], language: str | None
    ) -> Iterator[tuple[Match, _Key, _Named]]:
        """Yield the matches that count among overlapping ones, each with its key and what it names.

        Args:
            text: The whole text.
            tokens: Its tokens.
            matches: The matches, which can overlap: any number at a token, if names are nested.
            language: The text's language tag, if known.
        """
        primary = _primary_language(language)
        names: dict[int, tuple[str, bool]] = {}  # each term's name, and whether its case matters
        found: list[tuple[Match, _Key]] = []
        known: dict[_Key, _Named] = {}
        unread: defaultdict[int, list[_Key]] = defaultdict(list)
        for match in matches:
            if match.id not in names:
                name = " ".join(token.text for token in tokens[match.start : match.end])
                names[match.id] = name, _case_matters(name)
            case = None
            if names[match.id][1]:
                case = tuple(cased_words(text[tokens[match.start].start : tokens[match.end - 1].end]))
            key = _Key(match.id, case, primary, self._options)
            found.append((match, key))
            if key in known:
                continue
            cached = self._index.terms.get(key)
            known[key] = _HIDDEN if cached is None else cached  # hidden until it's read, if it is
            if cached is None and self._spend():
                unread[match.id].append(key)
        # Only now that every case of a name in the text is known, so that its values are read once.
        for term, keys in unread.items():
            for key, named in self._read(term, names[term][0], keys, primary).items():
                known[key] = named
                self._index.terms.put(key, named)
        return ((match, key, known[key]) for match, key in found if known[key].hides)

    def _spend(self) -> bool:
        """Return whether one more term may be looked up, and count it."""
        if self._left is None:
            return True
        self._left -= 1
        return self._left >= 0

    def _read(self, term: int, name: str, keys: Sequence[_Key], language: str | None) -> Mapping[_Key, _Named]:
        """Return what a term names, by key: the entities whose own ID it is, else those with it as a name.

        Args:
            term: Its number in the trie.
            name: It, normalized.
            keys: The keys: they differ only in the case.
            language: The text's primary language.
        """
        identified = self._by_id(term)
        if identified.hides or not any(map(str.isalpha, name)):
            return dict.fromkeys(keys, identified)
        by_case = {key: key.written for key in keys if not isinstance(key.written, str)}
        named = self._by_name(term, set(by_case.values()), language)
        return {key: named.get(case, _NOTHING) for key, case in by_case.items()}

    def _settled(self, key: _Key, written: str, tied: _Named) -> _Named:
        """Return what a text that's the ID of several entities names: those whose IRI or CURIE it is exactly, or all.

        It's settled by the indexes of `entity`, not by going through the entities that tie: there can be any number,
        and the text can have the ID in any number of spellings. A text longer than any key isn't settled.
        """
        if len(written) > MAX_KEY_CHARS:
            return tied
        key = key._replace(written=written, language=None)
        exact = self._index.terms.get(key)
        if exact is None:
            if not self._spend():
                return _HIDDEN
            types = placeholders(self._types)
            # Each by its own index: with OR, SQLite may read every entity of the types.
            iris = f"SELECT id FROM entity WHERE iri = ? AND type IN ({types})"
            curies = f"SELECT id FROM entity WHERE type IN ({types}) AND curie = ?"
            entities = entities_where(
                self._connection, f"id IN ({iris} UNION {curies})", [written, *self._types, *self._types, written]
            )
            current = [entity for entity in entities if not entity.deprecated]
            exact = self._named(current or entities)
            self._index.terms.put(key, exact)
        return exact if exact.hides else tied

    def _by_id(self, term: int) -> _Named:
        """Return the first `MAX_ENTITIES` entities whose own ID a term is: current, or if none are, deprecated ones.

        Whether it's tied counts both, because the text can be exactly the IRI of a deprecated one.
        """
        current = self._with_id(term, MAX_ENTITIES + 1, deprecated=False)
        wanted = not current and self._options.deprecated
        old = self._with_id(term, MAX_ENTITIES + 1 if wanted else 1, deprecated=True)
        ids = current or old
        more, tied = len(ids) > MAX_ENTITIES, len(current) + len(old) > 1
        return self._named(self._entities(ids[:MAX_ENTITIES]), more=more, tied=tied)

    def _with_id(self, term: int, limit: int, *, deprecated: bool) -> list[int]:
        """Return the ids of the first entities with an ID, given its number in the trie."""
        rows = self._connection.execute(
            "SELECT i.entity FROM mention_id AS i JOIN entity AS e ON e.id = i.entity"
            f" WHERE i.name = ? AND i.type IN ({placeholders(self._types)}) AND e.deprecated = ? LIMIT ?",
            (term, *self._types, deprecated, limit),
        )
        return [id_ for (id_,) in rows]

    def _named(
        self, entities: Sequence[Entity], names: Sequence[MatchedName] = (), *, more: bool = False, tied: bool = False
    ) -> _Named:
        """Return what a term names, given the entities, all current or all deprecated, and the names that matched."""
        if not entities:
            return _NOTHING
        if entities[0].deprecated and not self._options.deprecated:
            return _HIDDEN
        return _Named(tuple(entities), tuple(names), more, tied)

    def _by_name(self, term: int, cases: Collection[_Case], language: str | None) -> dict[_Case, _Named]:
        """Return what a name in the trie names in each of the cases a text has it in, if anything that counts.

        Args:
            term: Its number.
            cases: The cases: only None if any counts, else none of them None.
            language: The text's primary language.
        """
        named = {}
        for case, (names, more) in self._values(term, cases, language).items():
            entities = self._entities({matched.entity for matched in names})
            order = {entity.id: place for place, entity in enumerate(entities)}
            ordered = sorted(
                names,
                key=lambda matched: (order[matched.entity], matched.property, matched.value, matched.language or ""),
            )
            named[case] = self._named(entities, ordered, more=more)
        return named

    def _values(
        self, term: int, cases: Collection[_Case], language: str | None
    ) -> dict[_Case, tuple[list[MatchedName], bool]]:
        """Return a name's values that count, by case, exact ones first, and whether more entities have it.

        They're those of current entities, or if a case has none, of deprecated ones: just one if those aren't wanted.
        The rows are read once for each, and only until every case has one entity more than `MAX_ENTITIES`, so values
        that don't count can't crowd out those that do, nor low-confidence ones the exact. The arguments are
        `_by_name`'s.
        """
        stop_words = {case for case in cases if case is not None and _is_stop_word(case)}
        wanted = set(cases) if self._options.stop_words else set(cases) - stop_words
        values: defaultdict[_Case, list[MatchedName]] = defaultdict(list)
        owners: defaultdict[_Case, set[int]] = defaultdict(set)
        more = set()
        for deprecated in (False, True):
            only_whether = deprecated and not self._options.deprecated
            unfilled = wanted - values.keys()
            if not unfilled:
                break
            with closing(self._rows(term, language, deprecated=deprecated)) as rows:
                for entity, value, property_, tag, confidence in rows:
                    case = None if None in cases else tuple(cased_words(value))
                    if case not in unfilled:
                        continue
                    new = entity not in owners[case]
                    if new and len(owners[case]) == MAX_ENTITIES:
                        more.add(case)
                    elif new or len(values[case]) < MAX_NAMES:
                        owners[case].add(entity)
                        values[case].append(MatchedName(entity, value, property_, tag, confidence, case in stop_words))
                    if case in more or only_whether:
                        unfilled.remove(case)
                        if not unfilled:
                            break
        return {case: (names, case in more) for case, names in values.items()}

    def _rows(
        self, term: int, language: str | None, *, deprecated: bool
    ) -> Generator[tuple[int, str, IRI, str | None, NameConfidence]]:
        """Yield a name's values with a property, type and language that count, exact ones first, as they're read.

        Each is its entity, value, property, language and confidence. The low-confidence ones have a query of their own,
        run only once the exact ones are used up. They're either of deprecated entities or of current ones.
        """
        for confidence, properties in self._properties.items():
            rows = self._connection.execute(
                "SELECT v.entity, v.value, v.property, v.language FROM mention_name AS n"
                " JOIN annotation_value AS v ON v.rowid = n.value"
                " JOIN entity AS e ON e.id = v.entity"
                f" WHERE n.name = ?2 AND n.property IN ({placeholders(properties)})"
                f" AND e.type IN ({placeholders(self._types)}) AND e.deprecated = ?"
                " AND (v.language IS NULL OR ?1 IS NULL OR substr(v.language || '-', 1, length(?1)) = ?1)",
                (None if language is None else f"{language}-", term, *properties, *self._types, deprecated),
            )
            with closing(rows):
                for entity, value, property_, tag in rows:
                    yield entity, value, properties[property_], tag, confidence

    def _entities(self, ids: Collection[int]) -> list[Entity]:
        """Return the entities with these ids, by IRI, then type."""
        return entities_where(self._connection, f"id IN ({placeholders(ids)})", ids) if ids else []


def _matched_by(written: str, entities: Iterable[Entity]) -> MentionMatchedBy:
    """Return which ID of the entities a text is: `ID` unless it's exactly the IRI or CURIE of one."""
    if any(entity.iri == written for entity in entities):
        return MentionMatchedBy.IRI
    if any(entity.curie == written for entity in entities):
        return MentionMatchedBy.CURIE
    return MentionMatchedBy.ID


def _case_matters(name: str) -> bool:
    """Return whether a name, normalized, matches only as it's written: if it's short, or only stop words."""
    return sum(map(str.isalnum, name)) < ANY_CASE_CHARS or _only_stop_words(name)


def _only_stop_words(name: str) -> bool:
    return STOP_WORDS.issuperset(_WORD.findall(name))


def _is_stop_word(case: Sequence[str]) -> bool:
    """Return whether a name, given its words with their case, is to be tagged so (`MatchedName.stop_word`)."""
    name = " ".join(case)
    return _only_stop_words(name.casefold()) and not (name.isupper() and sum(map(str.isalpha, name)) > 1)

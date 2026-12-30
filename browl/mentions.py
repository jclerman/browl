"""Finding the entities mentioned in a text (DESIGN.md §3, Entity mentions in prose).

The mentions hook (`browl.precache.mentions`) stores what the lookup reads. The guards against false matches are here,
so that changing them needs no rebuild.
"""

import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass

from browl.derived import DerivedReader, Entity, PerGeneration, entities_where, placeholders
from browl.enums import EntityType, MentionMatchedBy, NameConfidence
from browl.names import properties_by_iri
from browl.precache.mentions import default_properties, with_sub_properties
from browl.rdf import IRI
from browl.settings import Settings
from browl.tokenizer import Token, cased_words, normalized, tokenize, words
from browl.trie import Match, TokenTrie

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

MAX_NAMES = 100
"""The most names a mention gives, or entities by ID (`Mention.more`), because any number of entities can share either.
Exact names come before low-confidence ones, which only fill the places left."""

_SURROGATE = re.compile("[\ud800-\udfff]")  # alone, because a string's pairs are one character
_SIGNS = frozenset("+-")
_WORD = re.compile(r"[^\W_]+")  # of a name's tokens, as several can be one token: "of:the"

type _Case = tuple[str, ...] | None  # a name's words, case kept, if it matches only as it's written; else None
type _Names = tuple[tuple[Entity, ...], tuple[MatchedName, ...], bool]  # as `Mention` has them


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
        names: The names that matched, in the entities' order; none unless `by` is `NAME`. A mention by ID has none:
            it's always certain.
        more: Whether more than `MAX_NAMES` names matched, or entities by ID, so it doesn't give them all. If it gives
            any low-confidence name, it gives every exact one.
    """

    start: int
    end: int
    by: MentionMatchedBy
    entities: tuple[Entity, ...]
    names: tuple[MatchedName, ...] = ()
    more: bool = False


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
    """

    trie: TokenTrie
    properties: Mapping[str, int]
    low_confidence: frozenset[str]
    linked: frozenset[str]

    @classmethod
    def read(cls, connection: sqlite3.Connection, settings: Settings) -> "MentionIndex":
        """Read it from the database, which must have been built with the same `EXTRA_PREFIXES`."""
        (data,) = connection.execute("SELECT trie FROM mention_trie").fetchone()
        names = default_properties(connection)
        properties = {
            iri: id_ for iri, id_ in connection.execute("SELECT iri, id FROM search_property") if id_ in names
        }

        def under(listed: Collection[str]) -> frozenset[str]:
            """Return the IRIs of the properties that a setting lists, or sub-properties of one."""
            ids = with_sub_properties(connection, properties_by_iri(listed, settings))
            return frozenset(iri for iri, id_ in properties.items() if id_ in ids)

        low = under(settings.low_confidence_name_properties)
        chosen = settings.link_name_properties
        for name in chosen:
            if not under([name]):
                logger.warning(
                    "LINK_NAME_PROPERTIES has %r, by which this ontology has no names that can be linked", name
                )
        linked = under(chosen) if chosen else properties.keys() - low
        return cls(
            TokenTrie.from_bytes(data),
            properties,
            low,
            frozenset(linked - under(settings.blocked_link_name_properties)),
        )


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
) -> list[Mention]:
    """Return the mentions of entities in a text, in order; no two overlap.

    A match covers whole tokens (`browl.tokenizer`), so an ID or name isn't found within a longer one that joins words:
    `:0001250` isn't in `MP:0001250`, nor `part_of` in `proper_part_of`.

    An entity is mentioned by one of its own IDs, or by a name. Its IDs are its IRI, its CURIE, the end of its IRI
    (`browl.precache.mentions.iri_id`) and its values of the ID properties. IDs and names match if their normalized
    tokens do, so in any case, and with `_` for `:`; a name only if the guards allow it too (a letter in it,
    `ANY_CASE_CHARS`, `STOP_WORDS`, the language). A run of tokens that's an ID mentions only the entities whose own it
    is, not those that have it as a name, such as a former ID. If it's the ID of several, and exactly the IRI or CURIE
    of some, it mentions only those: `ex:Disease` isn't `ex:disease`.

    Of overlapping matches, the longest is taken, in tokens, then the leftmost, once those that name nothing that counts
    are dropped. So to leave out an entity, such as the page's own, drop it from the result: a mention within one of its
    names isn't found instead. Nothing sets a web address apart: a name or ID within one matches, unless the whole of it
    is an entity's IRI, which is longer.

    The time it takes grows with the text's length, not its square: a token starts at most
    `browl.precache.mentions.MAX_NAME_TOKENS` matches, each found within `browl.trie.MAX_KEY_CHARS` characters and
    giving at most `MAX_NAMES` names or entities, exact names before low-confidence ones. To find names, it may read
    past all of a name's values in other languages, or cases if case matters, but only once per text, in however many
    cases the text has the name. The caller limits the text's length.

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
    """
    if properties is None:
        properties = index.properties.keys() - (frozenset() if include_low_confidence else index.low_confidence)
    lookup = _Lookup(connection, index, properties, None if language is None else _storable(language), types)
    text = _storable(text)
    tokens = normalized(tokenize(text))
    matches = (match for match in index.trie.matches([token.text for token in tokens]) if not _signed(tokens, match))
    return [mention for _, mention in _without_overlaps(lookup.mentions(text, tokens, matches), len(tokens))]


def _storable(text: str) -> str:
    """Return a text without lone surrogates, which SQLite refuses."""
    return _SURROGATE.sub("\ufffd", text)


def _signed(tokens: Sequence[Token], match: Match) -> bool:
    """Return whether a `-` or `+` is directly after a match, which can change its meaning, as in "CD4-"."""
    if match.end == len(tokens):
        return False
    following = tokens[match.end]
    return following.start == tokens[match.end - 1].end and following.text in _SIGNS


def _without_overlaps(found: Iterable[tuple[Match, Mention]], length: int) -> list[tuple[Match, Mention]]:
    """Return the matches to keep of those found in `length` tokens, by start: the longest first, then the leftmost."""
    taken = bytearray(length)
    kept = []
    for match, mention in sorted(found, key=lambda item: (item[0].start - item[0].end, item[0].start)):
        # No match kept is shorter, so one that overlaps this covers its first token or its last.
        if not taken[match.start] and not taken[match.end - 1]:
            taken[match.start : match.end] = b"\x01" * (match.end - match.start)
            kept.append((match, mention))
    return sorted(kept, key=lambda item: item[0].start)


class _Lookup:
    """Looks up what the matches in a text mention, each once however often the text repeats it."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        index: MentionIndex,
        properties: Iterable[str],
        language: str | None,
        types: Collection[EntityType],
    ) -> None:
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
        self._language = None if language is None else f"{language.partition('-')[0].lower()}-"
        self._types = tuple(types)
        self._identified: dict[int, tuple[Sequence[Entity], bool]] = {}
        self._exact: dict[str, Sequence[Entity]] = {}

    def mentions(self, text: str, tokens: Sequence[Token], matches: Iterable[Match]) -> list[tuple[Match, Mention]]:
        """Return the matches that name something that counts, each with the mention it is, in no particular order.

        Args:
            text: The whole text.
            tokens: Its tokens.
            matches: The matches, which can overlap.
        """
        found = []
        names: list[tuple[Match, int, int, _Case]] = []
        cases: defaultdict[int, set[_Case]] = defaultdict(set)
        for match in matches:
            matched = tokens[match.start : match.end]
            start, end = matched[0].start, matched[-1].end
            written = text[start:end]
            entities, more = self._by_id(written, match.id)
            if entities:
                found.append((match, Mention(start, end, _matched_by(written, entities), tuple(entities), more=more)))
                continue
            name = " ".join(token.text for token in matched)
            if any(map(str.isalpha, name)):
                case = tuple(cased_words(written)) if _case_matters(name) else None
                cases[match.id].add(case)
                names.append((match, start, end, case))
        # Only now that every case of a name in the text is known, so that its values are read once.
        named = {name: self._by_name(name, written_in) for name, written_in in cases.items()}
        for match, start, end, case in names:
            if case in named[match.id]:
                found.append((match, Mention(start, end, MentionMatchedBy.NAME, *named[match.id][case])))
        return found

    def _by_id(self, written: str, name: int) -> tuple[Sequence[Entity], bool]:
        """Return the entities whose own ID a text is, at most `MAX_NAMES`, and if there are more.

        Only a tie is settled by how the text is written, and by the indexes on `entity`, not by going through the
        entities that tie: there can be any number, and the text can have the ID in any number of spellings.

        Args:
            written: The text.
            name: Its number in the trie.
        """
        if name not in self._identified:
            self._identified[name] = self._with_id(name)
        entities, more = self._identified[name]
        if len(entities) < 2:
            return entities, more
        if written not in self._exact:
            types = placeholders(self._types)
            # Each by its own index: with OR, SQLite may read every entity of the types.
            iris = f"SELECT id FROM entity WHERE iri = ? AND type IN ({types})"
            curies = f"SELECT id FROM entity WHERE type IN ({types}) AND curie = ?"
            self._exact[written] = entities_where(
                self._connection, f"id IN ({iris} UNION {curies})", [written, *self._types, *self._types, written]
            )
        exact = self._exact[written]
        return (exact, False) if exact else (entities, more)

    def _with_id(self, name: int) -> tuple[Sequence[Entity], bool]:
        """Return the first `MAX_NAMES` entities with an ID in the trie, given its number, and if there are more."""
        rows = self._connection.execute(
            f"SELECT entity FROM mention_id WHERE name = ? AND type IN ({placeholders(self._types)}) LIMIT ?",
            (name, *self._types, MAX_NAMES + 1),
        )
        ids = [id_ for (id_,) in rows]
        return self._entities(ids[:MAX_NAMES]), len(ids) > MAX_NAMES

    def _by_name(self, name: int, cases: Collection[_Case]) -> dict[_Case, _Names]:
        """Return what a name in the trie names in each of the cases a text has it in, if anything that counts.

        Args:
            name: Its number.
            cases: The cases: only None if any counts, else none of them None.
        """
        named = {}
        for case, names in self._values(name, cases).items():
            entities = self._entities({matched.entity for matched in names[:MAX_NAMES]})
            order = {entity.id: place for place, entity in enumerate(entities)}
            ordered = sorted(
                names[:MAX_NAMES],
                key=lambda matched: (order[matched.entity], matched.property, matched.value, matched.language or ""),
            )
            named[case] = tuple(entities), tuple(ordered), len(names) > MAX_NAMES
        return named

    def _values(self, name: int, cases: Collection[_Case]) -> dict[_Case, list[MatchedName]]:
        """Return a name's values that count, by case, at most one more than `MAX_NAMES` for each, exact ones first.

        The rows are read once, and only until each case has enough, so values that don't count can't crowd out those
        that do, nor low-confidence ones the exact. The arguments are `_by_name`'s.
        """
        any_case = None in cases
        stop_words = {case for case in cases if case is not None and _is_stop_word(case)}
        wanted = set(cases)
        values: defaultdict[_Case, list[MatchedName]] = defaultdict(list)
        with closing(self._rows(name)) as rows:
            for entity, value, property_, language, confidence in rows:
                case = None if any_case else tuple(cased_words(value))
                if case not in wanted:
                    continue
                values[case].append(MatchedName(entity, value, property_, language, confidence, case in stop_words))
                if len(values[case]) > MAX_NAMES:
                    wanted.remove(case)
                    if not wanted:
                        break
        return values

    def _rows(self, name: int) -> Generator[tuple[int, str, IRI, str | None, NameConfidence]]:
        """Yield a name's values with a property, type and language that count, exact ones first, as they're read.

        Each is its entity, value, property, language and confidence. The low-confidence ones have a query of their own,
        run only once the exact ones are used up.
        """
        for confidence, properties in self._properties.items():
            rows = self._connection.execute(
                "SELECT v.entity, v.value, v.property, v.language FROM mention_name AS n"
                " JOIN annotation_value AS v ON v.rowid = n.value"
                " JOIN entity AS e ON e.id = v.entity"
                f" WHERE n.name = ?2 AND n.property IN ({placeholders(properties)})"
                f" AND e.type IN ({placeholders(self._types)})"
                " AND (v.language IS NULL OR ?1 IS NULL OR substr(v.language || '-', 1, length(?1)) = ?1)",
                (self._language, name, *properties, *self._types),
            )
            with closing(rows):
                for entity, value, property_, language in rows:
                    yield entity, value, properties[property_], language, confidence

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

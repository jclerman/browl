"""Finding the entities mentioned in a text (DESIGN.md §3, Entity mentions in prose).

The mentions hook (`browl.precache.mentions`) stores what the lookup reads. The guards against false matches are here,
so that changing them needs no rebuild.
"""

import re
import sqlite3
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from browl.derived import DerivedReader, Entity, PerGeneration, entities_where, entities_with_iri
from browl.enums import EntityType, MentionMatchedBy
from browl.precache.mentions import DEFAULT_PROPERTIES, identifiers
from browl.precache.values import LOOSE_SYNONYMS
from browl.rdf import IRI
from browl.tokenizer import Token, tokenize, words
from browl.trie import Match, TokenTrie

MIN_NAME_CHARS = 3
"""The fewest letters and digits of a name that matches."""

FUNCTION_WORDS = frozenset(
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
"""English words that say how others relate. A name made only of them doesn't match."""

MAX_NAMES = 100
"""The most names a mention gives (`Mention.more`), as a name can be on any number of entities."""

MAX_IRI_TRIM = 10
"""How many punctuation characters at the end of an IRI in a text are tried as part of it, or not, one by one."""

_SCHEME_END = "://"
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_IRI_END = re.compile(r'[\s<>"{}|\\^`]|\Z')  # whitespace, or a character no IRI has
_SURROGATE = re.compile("[\ud800-\udfff]")  # alone, as a string's pairs are one character
_SIGNS = frozenset("+-")
_IDENTIFIER_MARKS = frozenset(":_")


@dataclass(frozen=True)
class MatchedName:
    """A name-like value that a mention matched.

    Attributes:
        entity: The entity it's on (`Entity.id`).
        value: It, as the ontology has it.
        property: The IRI of the property it's asserted with.
        language: Its language tag, lowercased; None if it has none.
    """

    entity: int
    value: str
    property: IRI
    language: str | None


@dataclass(frozen=True)
class Mention:
    """A mention of one or more entities in a text: `text[start:end]`, in code points.

    Attributes:
        start: Where it starts.
        end: Where it ends.
        by: How it matched.
        entities: The entities it names, by IRI, then type: a punned IRI has one for each of its types.
        names: The names that matched, in the entities' order; none unless `by` is `NAME`.
        more: Whether there are more names, and maybe entities, than the `MAX_NAMES` read.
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
        properties: The properties whose names it has, by IRI, with their ids.
        default: The IRIs of those that count by default: all but broad, narrow and related synonyms, and their
            sub-properties.
        prefixes: The site's CURIE prefixes, with their namespaces.
    """

    trie: TokenTrie
    properties: Mapping[str, int]
    default: frozenset[str]
    prefixes: Mapping[str, str]

    @classmethod
    def read(cls, connection: sqlite3.Connection) -> "MentionIndex":
        """Read it from the database."""
        (data,) = connection.execute("SELECT trie FROM mention_trie").fetchone()
        properties = dict(
            connection.execute(f"SELECT iri, id FROM search_property WHERE id IN ({DEFAULT_PROPERTIES})").fetchall()
        )
        loose = set(LOOSE_SYNONYMS)
        subs = connection.execute(
            "SELECT p.iri, s.iri FROM sub_property JOIN search_property AS p ON p.id = sub_property.property"
            " JOIN search_property AS s ON s.id = sub_property.sub"
        )
        loose.update([sub for property_, sub in subs if property_ in LOOSE_SYNONYMS])
        prefixes = dict(connection.execute("SELECT prefix, namespace FROM prefix").fetchall())
        return cls(TokenTrie.from_bytes(data), properties, frozenset(properties.keys() - loose), prefixes)


class MentionFinder:
    """Finds the entities mentioned in texts, keeping what every lookup reads alike for the newest generation.

    Args:
        reader: Reads the derived database.
    """

    def __init__(self, reader: DerivedReader) -> None:
        """Read through the reader, with nothing kept yet."""
        self.reader = reader
        self._index = PerGeneration(MentionIndex.read)

    async def find(
        self, generation: int, text: str, properties: Collection[str] | None = None, language: str | None = None
    ) -> list[Mention]:
        """Return the mentions in a text of a generation's entities (`find_mentions`).

        Raises:
            NotCurrentError: The generation's derived database isn't current.
        """
        return await self.reader.read(
            generation,
            lambda connection: find_mentions(
                connection, text, properties, language, self._index.get(generation, connection)
            ),
        )


def find_mentions(
    connection: sqlite3.Connection,
    text: str,
    properties: Collection[str] | None = None,
    language: str | None = None,
    index: MentionIndex | None = None,
) -> list[Mention]:
    """Return the mentions of entities in a text, in order; no two overlap.

    An entity is mentioned by its IRI, its CURIE or ID (`identifiers`), or a name. The first three match exactly, and
    nothing but the whole IRI matches within one. A name matches if its tokens do (`browl.tokenizer`) and the guards
    allow it (`_may_name`, `_same_language`). If a run of tokens is both an identifier and a name, it's the identifier.
    Of overlapping matches, the longest is taken, in tokens, then the leftmost, once those that name nothing that counts
    are dropped. So to leave out an entity, such as the page's own, drop it from the result: a mention within one of its
    names isn't found instead.

    The time it takes grows with the text's length, not its square: a token starts at most
    `browl.precache.mentions.MAX_NAME_TOKENS` matches, each found within `browl.trie.MAX_KEY_CHARS` characters and
    giving at most `MAX_NAMES` names. The caller limits the text's length.

    Args:
        connection: The derived database.
        text: The text. A lone surrogate, which no name has, matches nothing.
        properties: The IRIs of the properties whose names count, without their sub-properties unless listed too; None
            for `MentionIndex.default`. Only those in `MentionIndex.properties` have names to find.
        language: The text's language tag, if known: names tagged with another language don't count.
        index: What every lookup of the database reads alike, if it's been read; else it's read.
    """
    if index is None:
        index = MentionIndex.read(connection)
    counted = index.default if properties is None else properties
    lookup = _Lookup(connection, index, counted, language)
    text = _SURROGATE.sub("\ufffd", text)
    mentions: list[Mention] = []
    done = 0
    for start, end in _iri_spans(text):
        mentions += _in_words(text[done:start], done, lookup)
        if (mention := _iri_mention(connection, text, start, end)) is not None:
            mentions.append(mention)
        done = end
    mentions += _in_words(text[done:], done, lookup)
    return mentions


def _iri_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield where each IRI in a text starts and ends, punctuation at its end included.

    An IRI is a scheme and `://`, then all up to whitespace or a character that no IRI has.
    """
    done = 0
    while (colon := text.find(_SCHEME_END, done)) != -1:
        start = colon
        while start > done and text[start - 1] in _SCHEME_CHARS:
            start -= 1
        while start < colon and not text[start].isalpha():  # a scheme starts with a letter
            start += 1
        if start == colon:
            done = colon + len(_SCHEME_END)
            continue
        found = _IRI_END.search(text, colon)
        assert found is not None  # it matches at the text's end
        done = found.start()
        yield start, done


def _iri_mention(connection: sqlite3.Connection, text: str, start: int, end: int) -> Mention | None:
    """Return the mention of the longest entity IRI that an IRI in a text is, less any punctuation at its end."""
    for _ in range(MAX_IRI_TRIM + 1):
        if found := entities_with_iri(connection, text[start:end]):
            return Mention(start, end, MentionMatchedBy.IRI, tuple(found))
        if not unicodedata.category(text[end - 1]).startswith("P"):
            break
        end -= 1
    return None


def _in_words(text: str, offset: int, lookup: "_Lookup") -> list[Mention]:
    """Return the mentions in a text that has no IRI, in order.

    Args:
        text: The text.
        offset: Where it starts in the whole text, which the mentions' spans are in.
        lookup: Looks up what a match names.
    """
    tokens = tokenize(text)
    found: list[tuple[Match, Mention]] = []
    for match in lookup.index.trie.matches([token.text for token in tokens]):
        if not _is_whole(tokens, match):
            continue
        start, end = tokens[match.start].start, tokens[match.end - 1].end
        mention = lookup.mention(tokens[match.start : match.end], match.id, text[start:end], offset + start)
        if mention is not None:
            found.append((match, mention))
    return [mention for _, mention in _without_overlaps(found, len(tokens))]


def _is_whole(tokens: Sequence[Token], match: Match) -> bool:
    """Return whether a match is whole: not cut from a character that has several tokens, nor from a sign after it.

    A `-` or `+` directly after a name can change its meaning, as in "CD4-".
    """
    first, last = tokens[match.start], tokens[match.end - 1]
    if match.start and tokens[match.start - 1].end > first.start:
        return False
    if match.end == len(tokens):
        return True
    following = tokens[match.end]
    return following.start > last.end or (following.start == last.end and following.text not in _SIGNS)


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
    """Looks up what the matches in a text name, each name once however often the text repeats it."""

    def __init__(
        self, connection: sqlite3.Connection, index: MentionIndex, properties: Iterable[str], language: str | None
    ) -> None:
        self.index = index
        self._connection = connection
        self._properties = {id_: IRI.trusted(iri) for iri in properties if (id_ := index.properties.get(iri))}
        self._language = language
        self._identities: dict[str, tuple[MentionMatchedBy, tuple[Entity, ...]] | None] = {}
        self._named: dict[int, _Named | None] = {}

    def mention(self, tokens: Sequence[Token], name: int, text: str, start: int) -> Mention | None:
        """Return the mention that a match is; None if it names nothing that counts.

        Args:
            tokens: Its tokens.
            name: Its number in the trie.
            text: It, as the text has it.
            start: Where it starts in the whole text.
        """
        end = start + len(text)
        if any(token.text in _IDENTIFIER_MARKS for token in tokens):
            if text not in self._identities:
                self._identities[text] = self._identified(text)
            if (identified := self._identities[text]) is not None:
                by, entities = identified
                return Mention(start, end, by, entities)
        if not _may_name([token.text for token in tokens]):
            return None
        if name not in self._named:
            self._named[name] = self._read(name)
        if (named := self._named[name]) is None:
            return None
        return Mention(start, end, MentionMatchedBy.NAME, named.entities, named.names, named.more)

    def _identified(self, text: str) -> tuple[MentionMatchedBy, tuple[Entity, ...]] | None:
        """Return the entities whose CURIE or ID a text is, and which it is; None if there are none."""
        if found := self._with_curies([text]):
            return MentionMatchedBy.CURIE, found
        prefixes = self.index.prefixes
        ends = [mark.start() for mark in re.finditer("_", text)]
        if not ends:
            return None
        iris = {f"{namespace}{text}" for namespace in prefixes.values()}
        found = (
            *entities_where(self._connection, f"iri IN ({_marks(iris)})", iris),
            *self._with_curies([f"{text[:end]}:{text[end + 1 :]}" for end in ends if text[:end] in prefixes]),
        )
        by_id = {
            entity.id: entity for entity in found if entity.curie and text in identifiers(entity.curie, entity.iri)
        }
        return (MentionMatchedBy.ID, _ordered(by_id.values())) if by_id else None

    def _with_curies(self, curies: Collection[str]) -> tuple[Entity, ...]:
        """Return the entities with these CURIEs, by the index on their types and CURIEs."""
        condition = f"type IN ({_marks(EntityType)}) AND curie IN ({_marks(curies)})"
        return tuple(entities_where(self._connection, condition, [*EntityType, *curies]))

    def _read(self, name: int) -> "_Named | None":
        """Return what a name in the trie names; None if nothing that counts."""
        rows = self._connection.execute(
            "SELECT v.entity, v.value, v.property, v.language FROM mention_name AS n"
            " JOIN annotation_value AS v ON v.rowid = n.value"
            f" WHERE n.name = ? AND n.property IN ({_marks(self._properties)}) LIMIT ?",
            (name, *self._properties, MAX_NAMES + 1),
        ).fetchall()
        names = [
            MatchedName(entity, value, self._properties[property_], language)
            for entity, value, property_, language in rows[:MAX_NAMES]
            if _same_language(language, self._language)
        ]
        if not names:
            return None
        ids = {matched.entity for matched in names}
        entities = entities_where(self._connection, f"id IN ({_marks(ids)})", ids)
        order = {entity.id: place for place, entity in enumerate(entities)}
        names.sort(key=lambda matched: (order[matched.entity], matched.property, matched.value, matched.language or ""))
        return _Named(tuple(entities), tuple(names), len(rows) > MAX_NAMES)


@dataclass(frozen=True)
class _Named:
    """What a name names, as `Mention` has it."""

    entities: tuple[Entity, ...]
    names: tuple[MatchedName, ...]
    more: bool


def _may_name(tokens: Sequence[str]) -> bool:
    """Return whether tokens may be a name: not too short, nor without a letter, nor only function words."""
    chars = [char for token in tokens for char in token if char.isalnum()]
    return (
        len(chars) >= MIN_NAME_CHARS
        and any(char.isalpha() for char in chars)
        and not FUNCTION_WORDS.issuperset(token for token in tokens if token.isalnum())
    )


def _same_language(name: str | None, text: str | None) -> bool:
    """Return whether two language tags have the same primary language, or either is unknown.

    Examples:
        >>> _same_language("en-us", "en"), _same_language("fr", "en"), _same_language(None, "en")
        (True, False, True)
    """
    return name is None or text is None or _primary(name) == _primary(text)


def _primary(tag: str) -> str:
    return tag.partition("-")[0].lower()


def _ordered(entities: Iterable[Entity]) -> tuple[Entity, ...]:
    return tuple(sorted(entities, key=lambda entity: (entity.iri, entity.type)))


def _marks(values: Collection[object]) -> str:
    """Return a placeholder for each value, for an SQL list."""
    return ", ".join("?" * len(values))

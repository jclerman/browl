"""Finding the entities mentioned in a text (DESIGN.md §3, Entity mentions in prose).

The mentions hook (`browl.precache.mentions`) stores what the lookup reads. The guards against false matches are here,
so that changing them needs no rebuild.
"""

import re
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import islice

from browl.derived import DerivedReader, Entity, PerGeneration, entities_where
from browl.enums import EntityType, MentionMatchedBy
from browl.names import properties_by_iri
from browl.precache.mentions import (
    default_properties,
    id_property_iris,
    iri_id,
    placeholders,
    with_sub_properties,
)
from browl.rdf import IRI
from browl.settings import Settings
from browl.tokenizer import Token, cased_words, tokenize, words
from browl.trie import Match, TokenTrie

ANY_CASE_CHARS = 3
"""The fewest letters and digits of a name that matches in any case. A shorter one matches only as it's written, but for
accents and such (`browl.tokenizer.cased_words`): "CT" does, but the "al" of "et al." isn't aluminum, "Al"."""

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

_SURROGATE = re.compile("[\ud800-\udfff]")  # alone, as a string's pairs are one character
_SIGNS = frozenset("+-")
_SEPARATOR = ":"  # of an ID, as its token; `_` is the same token

type _Names = tuple[tuple[Entity, ...], tuple[MatchedName, ...], bool]  # as `Mention` has them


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
        more: Whether more than `MAX_NAMES` values matched, so there are names, and maybe entities, it doesn't give.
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
        properties: The properties whose values it has, by IRI, with their ids.
        linked: The IRIs of those whose names count by default: those a search reads by default, but for
            `UNLINKED_NAME_PROPERTIES` and their sub-properties.
        id_properties: The ids of the ID properties (`ID_PROPERTIES`), and of their sub-properties.
        namespaces: The namespaces of the IRIs that end with an ID (`mention_namespace`).
    """

    trie: TokenTrie
    properties: Mapping[str, int]
    linked: frozenset[str]
    id_properties: frozenset[int]
    namespaces: tuple[str, ...]

    @classmethod
    def read(cls, connection: sqlite3.Connection, settings: Settings) -> "MentionIndex":
        """Read it from the database, which must have been built with the same `ID_PROPERTIES` and `EXTRA_PREFIXES`."""
        (data,) = connection.execute("SELECT trie FROM mention_trie").fetchone()
        ids = with_sub_properties(connection, id_property_iris(settings))
        names = default_properties(connection)
        unlinked = properties_by_iri(settings.unlinked_name_properties, settings)
        linked = names - with_sub_properties(connection, unlinked)
        properties = {
            iri: id_ for iri, id_ in connection.execute("SELECT iri, id FROM search_property") if id_ in names | ids
        }
        namespaces = tuple(namespace for (namespace,) in connection.execute("SELECT namespace FROM mention_namespace"))
        return cls(
            TokenTrie.from_bytes(data),
            properties,
            frozenset(iri for iri, id_ in properties.items() if id_ in linked),
            frozenset(ids),
            namespaces,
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

    async def find(
        self,
        generation: int,
        text: str,
        properties: Collection[str] | None = None,
        language: str | None = None,
        types: Collection[EntityType] = tuple(EntityType),
    ) -> list[Mention]:
        """Return the mentions in a text of a generation's entities (`find_mentions`).

        Raises:
            NotCurrentError: The generation's derived database isn't current.
        """
        return await self.reader.read(
            generation,
            lambda connection: find_mentions(
                connection, text, self._index.get(generation, connection), properties, language, types
            ),
        )


def find_mentions(
    connection: sqlite3.Connection,
    text: str,
    index: MentionIndex,
    properties: Collection[str] | None = None,
    language: str | None = None,
    types: Collection[EntityType] = tuple(EntityType),
) -> list[Mention]:
    """Return the mentions of entities in a text, in order; no two overlap.

    An entity is mentioned by one of its own IDs, or by a name. Its IDs are its IRI, its CURIE, the end of its IRI
    (`browl.precache.mentions.iri_id`) and its values of the ID properties. They match exactly, but that all except the
    IRI can have either `_` or `:` as their separator, the last of either in them. A name matches if its tokens do
    (`browl.tokenizer`) and the guards allow it (`_may_name`, `ANY_CASE_CHARS`, the language). A run of tokens that's an
    ID mentions only the entities whose own it is, not those that have it as a name, such as a former ID.

    Of overlapping matches, the longest is taken, in tokens, then the leftmost, once those that name nothing that counts
    are dropped. So to leave out an entity, such as the page's own, drop it from the result: a mention within one of its
    names isn't found instead. Nothing sets a web address apart: a name or ID within one matches, unless the whole of it
    is an entity's IRI, which is longer.

    The time it takes grows with the text's length, not its square: a token starts at most
    `browl.precache.mentions.MAX_NAME_TOKENS` matches, each found within `browl.trie.MAX_KEY_CHARS` characters and
    giving at most `MAX_NAMES` names. To find those, it may read past all of a name's values in other languages or, if
    it's short, cases, but only once a text. The caller limits the text's length.

    Args:
        connection: The derived database.
        text: The text. A lone surrogate, which no name has, matches nothing.
        index: What every lookup of the database reads alike.
        properties: The IRIs of the properties whose names count, without their sub-properties unless listed too; None
            for `MentionIndex.linked`. Only those in `MentionIndex.properties` have names to find.
        language: The text's language tag, if known: names tagged with another language don't count.
        types: The types of entity to find; the others are as if the ontology didn't have them. So a caller can leave
            out relations, such as "contains", with all but `browl.derived.PROPERTY_TYPES`.
    """
    lookup = _Lookup(connection, index, index.linked if properties is None else properties, language, types)
    text = _SURROGATE.sub("\ufffd", text)
    tokens = tokenize(text)
    found: list[tuple[Match, Mention]] = []
    for match in index.trie.matches([token.text for token in tokens]):
        if _is_whole(tokens, match) and (mention := lookup.mention(text, tokens[match.start : match.end], match.id)):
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
        self._properties = {id_ for iri in properties if (id_ := index.properties.get(iri))}
        self._iris = {id_: IRI.trusted(iri) for iri, id_ in index.properties.items()}
        self._language = None if language is None else f"{language.partition('-')[0].lower()}-"
        self._types = tuple(types)
        self._identified: dict[str, tuple[MentionMatchedBy, _Names] | None] = {}
        self._named: dict[tuple[int, tuple[str, ...] | None], _Names | None] = {}

    def mention(self, text: str, tokens: Sequence[Token], name: int) -> Mention | None:
        """Return the mention that a match is; None if it names nothing that counts.

        Args:
            text: The whole text.
            tokens: The match's tokens.
            name: Its number in the trie.
        """
        start, end = tokens[0].start, tokens[-1].end
        written = text[start:end]
        if written not in self._identified:
            separated = any(token.text == _SEPARATOR for token in tokens)
            self._identified[written] = self._by_id(written, name, separated)
        if (identified := self._identified[written]) is not None:
            by, (entities, _, more) = identified
            return Mention(start, end, by, entities, more=more)
        folded = [token.text for token in tokens]
        if not _may_name(folded):
            return None
        cased = tuple(cased_words(written)) if _letters_and_digits(folded) < ANY_CASE_CHARS else None
        if (name, cased) not in self._named:
            self._named[name, cased] = self._by_name(name, cased)
        if (named := self._named[name, cased]) is None:
            return None
        return Mention(start, end, MentionMatchedBy.NAME, *named)

    def _by_id(self, text: str, name: int, separated: bool) -> tuple[MentionMatchedBy, _Names] | None:
        """Return the entities one of whose own IDs a text is, and which it is; None if there are none.

        Args:
            text: The text.
            name: Its number in the trie.
            separated: Whether it has a separator, without which it's no IRI, CURIE or end of one.
        """
        spellings = _spellings(text)
        entities: list[Entity] = []
        if separated:
            underscored = spellings[0]
            iris = {text, *(f"{namespace}{underscored}" for namespace in self._index.namespaces)}
            iris = {iri for iri in iris if iri == text or iri_id(iri) == underscored}
            for column, values in (("iri", iris), ("curie", spellings)):  # each by its index with the type
                condition = f"type IN ({placeholders(self._types)}) AND {column} IN ({placeholders(values)})"
                entities += entities_where(self._connection, condition, [*self._types, *values])
        named, more = self._values(name, self._index.id_properties, lambda value: value in spellings)
        entities += self._entities(named)
        if not entities:
            return None
        by = MentionMatchedBy.ID
        if any(entity.iri == text for entity in entities):
            by = MentionMatchedBy.IRI
        elif any(entity.curie == text for entity in entities):
            by = MentionMatchedBy.CURIE
        distinct = {entity.id: entity for entity in entities}.values()
        return by, (tuple(sorted(distinct, key=lambda entity: (entity.iri, entity.type))), (), more)

    def _by_name(self, name: int, cased: tuple[str, ...] | None) -> _Names | None:
        """Return what a name in the trie names; None if nothing that counts.

        Args:
            name: Its number.
            cased: The words, case kept, that a value must have to count; None if any case counts.
        """
        names, more = self._values(
            name,
            self._properties,
            lambda value: cased is None or tuple(cased_words(value)) == cased,
            "v.language IS NULL OR ?1 IS NULL OR substr(v.language || '-', 1, length(?1)) = ?1",
        )
        if not names:
            return None
        entities = self._entities(names)
        order = {entity.id: place for place, entity in enumerate(entities)}
        names.sort(key=lambda matched: (order[matched.entity], matched.property, matched.value, matched.language or ""))
        return tuple(entities), tuple(names), more

    def _values(
        self, name: int, properties: Collection[int], counts: Callable[[str], bool], condition: str = "TRUE"
    ) -> tuple[list[MatchedName], bool]:
        """Return the first `MAX_NAMES` values that a name in the trie came from and that count, and if there are more.

        Only those on entities of the types to find count.

        The rows are read only until there are enough, so values that don't count can't crowd out those that do.

        Args:
            name: The name's number.
            properties: The ids of the properties whose values count.
            counts: Tells whether a value counts.
            condition: An SQL condition on the values' rows, `v`; `?1` is the text's language (`_language`).
        """
        if not properties:
            return [], False
        rows = self._connection.execute(
            "SELECT v.entity, v.value, v.property, v.language FROM mention_name AS n"
            " JOIN annotation_value AS v ON v.rowid = n.value"
            " JOIN entity AS e ON e.id = v.entity"
            f" WHERE n.name = ?2 AND n.property IN ({placeholders(properties)})"
            f" AND e.type IN ({placeholders(self._types)}) AND ({condition})",
            (self._language, name, *properties, *self._types),
        )
        counted = (
            MatchedName(entity, value, self._iris[property_], language)
            for entity, value, property_, language in rows
            if counts(value)
        )
        values = list(islice(counted, MAX_NAMES + 1))
        rows.close()
        return values[:MAX_NAMES], len(values) > MAX_NAMES

    def _entities(self, values: Iterable[MatchedName]) -> list[Entity]:
        """Return the entities that values are on, by IRI, then type."""
        ids = {value.entity for value in values}
        return entities_where(self._connection, f"id IN ({placeholders(ids)})", ids) if ids else []


def _spellings(id_: str) -> tuple[str, ...]:
    """Return an ID with `_`, then `:`, as its separator, which is the last of either; or alone, if it has none.

    Examples:
        >>> _spellings("APOLLO_SV:00000001"), _spellings("RID1301")
        (('APOLLO_SV_00000001', 'APOLLO_SV:00000001'), ('RID1301',))
    """
    at = max(id_.rfind("_"), id_.rfind(":"))
    return (id_,) if at < 0 else tuple(f"{id_[:at]}{separator}{id_[at + 1 :]}" for separator in "_:")


def _may_name(tokens: Sequence[str]) -> bool:
    """Return whether tokens may be a name: not without a letter, nor only function words."""
    return any(char.isalpha() for token in tokens for char in token) and not FUNCTION_WORDS.issuperset(
        token for token in tokens if token.isalnum()
    )


def _letters_and_digits(tokens: Sequence[str]) -> int:
    return sum(len(token) for token in tokens if token.isalnum())

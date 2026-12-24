"""The entity lists' index (P-60, DESIGN.md §2.5, Entity lists): what `list_index` holds, and the queries that match it.

`list_index` is an FTS5 table with a row per listed IRI, whose rowid is the IRI's place in name order
(`list_item.position`). FTS5 keeps each term's rows in rowid order, so any filter's matches come in name order without a
sort, and skipping or counting them reads the index alone. The code that fills it (`browl.precache.lists`) and the code
that reads it (`browl.entity_lists`) share this module, so they can't disagree.
"""

from collections.abc import Collection, Iterable
from itertools import pairwise, product
from typing import NamedTuple

from browl.derived import LIST_SEPARATOR
from browl.enums import EntityKind
from browl.names import normalize, word_starts

_FACETS = {key: chr(0xE000 + number) for number, key in enumerate(product(EntityKind, (False, True)))}
"""The term each kind has in `list_index.facet`, for IRIs that aren't deprecated, and for those that are. Each is one
private-use character, which keeps them small in the index of prefixes that names need."""
_NUL = {0: "\ufffd"}
"""Replaces a NUL, which would end a query's text early, in names and queries alike."""


def facets(kinds: Iterable[EntityKind], deprecated: bool) -> str:
    """Return the `facet` of an IRI of these kinds."""
    return LIST_SEPARATOR.join(_FACETS[kind, deprecated] for kind in kinds)


class IndexedName(NamedTuple):
    """A name as `list_index.name` holds it, and how many terms it has."""

    text: str
    terms: int


def index_name(name: str) -> IndexedName:
    """Return a name as it's indexed: normalized as search does, a term for each word (`_terms`).

    Examples:
        >>> index_name("T-cell Réceptor")
        IndexedName(text='t-Xcell Xreceptor', terms=3)
    """
    terms = _terms(normalize(name))
    return IndexedName(LIST_SEPARATOR.join(terms), len(terms))


def term_count(text: str) -> int:
    """Return how many terms a query's text, normalized, has; only a name with at least as many can match it."""
    return len(_terms(text))


def match(kinds: Collection[EntityKind], deprecated: bool | None, text: str | None) -> str:
    """Return the FTS5 query for the IRIs of any of these kinds.

    With `text`, normalized, it finds those whose name, or a later word in it, starts with it. As text that starts where
    a word does splits into terms where the name does (`_terms`), that's its terms in a row, the last only a prefix.
    Every kind, deprecated or not, needs no filter, so with text the query has none, which takes half as long.

    Args:
        kinds: The kinds.
        deprecated: Whether the IRIs are deprecated; None for either.
        text: The text, normalized (`browl.names.normalize`) and not empty; None for any name.
    """
    wanted = [_FACETS[kind, each] for kind in kinds for each in (False, True) if deprecated in (None, each)]
    facet = f"facet : ({' OR '.join(wanted)})"
    if text is None:
        return facet
    phrase = " + ".join('"' + term.replace('"', '""') + '"' for term in _terms(text))
    name = f"name : {phrase} *"
    return name if set(wanted) == set(_FACETS.values()) else f"{facet} AND {name}"


def _terms(normalized: str) -> list[str]:
    """Return a normalized name's parts: each word (`browl.names.word_starts`) with what follows it, up to the next.

    Anything before the first word is a part too, so joined, they're the name.
    """
    text = normalized.translate(_NUL)
    return [text[start:end] for start, end in pairwise([0, *word_starts(text), len(text)])]

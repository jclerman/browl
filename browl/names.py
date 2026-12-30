"""Name values (DESIGN.md §2.6, §2.7): the name properties, language ranking, normalization and CURIE expansion."""

import itertools
import logging
import sqlite3
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager

from browl.rdf import DC, DCTERMS, IRI, OWL, RDF, RDFS, XSD, Literal, RDFSyntaxError
from browl.settings import UNTAGGED, Settings

logger = logging.getLogger(__name__)

BUILTIN_PREFIXES = {
    "rdf": RDF,
    "rdfs": RDFS,
    "owl": OWL,
    "xsd": XSD,
    "skos": "http://www.w3.org/2004/02/skos/core#",
    "obo": "http://purl.obolibrary.org/obo/",
    "dc": DC,
    "dcterms": DCTERMS,
    "oboInOwl": "http://www.geneontology.org/formats/oboInOwl#",
}
"""The built-in CURIE prefixes (§2.7), which `EXTRA_PREFIXES` overrides."""

BLANK = " \t\n\r"
"""The characters of a blank name value or title, which is never a display name: its links would have no text."""

LAST_CHAR = "\U0010ffff"
"""Sorts after any other character, as UTF-8 bytes too: strings that start with `p` sort before `p + LAST_CHAR`."""

MAX_MARKS = 30
"""The most combining marks kept in a row, as in Unicode's Stream-Safe Text Format (UAX #15); words have a few at most.
Normalization sorts them in quadratic time, in one call that holds the GIL: 99,000 would stop the whole app for several
seconds."""

_LETTER_MARKS = "\uff9e\uff9f"  # halfwidth katakana sound marks: letters, but they decompose to marks


def expand_curie(name: str, prefixes: Mapping[str, str]) -> str:
    """Return the IRI a CURIE stands for, or the name itself if its prefix isn't known (it's taken to be an IRI)."""
    prefix, colon, local = name.partition(":")
    if colon and prefix in prefixes and not local.startswith("//"):
        return prefixes[prefix] + local
    return name


def curie_prefixes(declared: Mapping[str, str], configured: Mapping[str, str]) -> list[tuple[str, str]]:
    """Return the CURIE prefixes (§2.7), as (name, namespace), in the order an IRI that several cover takes them.

    They're the built-in ones, overridden by those the ontology file declares, overridden by `EXTRA_PREFIXES`. The
    longest namespace comes first; of several prefixes for one namespace, the one of the best source (configured, then
    declared, then built in), then a named one rather than the default (empty) prefix, then by name.

    Args:
        declared: The prefixes the ontology file declares.
        configured: `EXTRA_PREFIXES`.
    """
    prefixes = {**BUILTIN_PREFIXES, **declared, **configured}
    source_rank = {name: 0 if name in configured else 1 if name in declared else 2 for name in prefixes}

    def preference(item: tuple[str, str]) -> tuple[int, int, bool, str]:
        name, namespace = item
        return -len(namespace), source_rank[name], name == "", name

    return sorted(prefixes.items(), key=preference)


def curie(iri: str, prefixes: Iterable[tuple[str, str]]) -> str | None:
    """Return an IRI's CURIE, by the first prefix whose namespace is a proper prefix of it; None if none is.

    Examples:
        >>> prefixes = curie_prefixes({"ex": "http://example.org/", "a": "http://example.org/a/"}, {})
        >>> curie("http://example.org/a/b", prefixes), curie("http://example.org/", prefixes)
        ('a:b', None)
    """
    for name, namespace in prefixes:
        if iri.startswith(namespace) and len(iri) > len(namespace):
            return f"{name}:{iri[len(namespace) :]}"
    return None


def properties_by_iri(listed: Iterable[str], settings: Settings) -> dict[str, str]:
    """Return the properties a setting lists, in its order, by IRI, each with the first name given for it.

    A CURIE is expanded with the built-in prefixes and `EXTRA_PREFIXES`, not the ontology's own, so a setting means the
    same whatever is loaded. A name that's still not an IRI is left out, with a warning.

    Args:
        listed: The setting's value: IRIs and CURIEs.
        settings: The settings, for `EXTRA_PREFIXES`.
    """
    prefixes = BUILTIN_PREFIXES | settings.extra_prefixes
    names: dict[str, str] = {}
    for name in listed:
        try:
            names.setdefault(IRI(expand_curie(name, prefixes)), name)
        except RDFSyntaxError:
            logger.warning("The property %r isn't an IRI or a known CURIE; it's left out", name)
    return names


def name_properties(settings: Settings) -> dict[str, str]:
    """Return the name properties (`NAME_PROPERTIES`, O-4), best first (`properties_by_iri`)."""
    return properties_by_iri(settings.name_properties, settings)


def name_property_iris(settings: Settings) -> list[str]:
    """Return the IRIs of the name properties, best first, without repeats (`name_properties`)."""
    return list(name_properties(settings))


def normalize(text: str) -> str:
    """Return a name value as search compares it (§2.6): folded (`fold`), without leading whitespace.

    Search's queries are normalized with it too, so a query matches a value whatever its accents and case.
    """
    return fold(text).lstrip()


def fold(text: str) -> str:
    """Return a text in NFKD, without accents, and case folded. Runs of marks are cut (`MAX_MARKS`)."""
    if text.isascii():
        # The same, as NFKD leaves ASCII as it is and folds its case as lower() does, but 20 times faster: it saves
        # 2.4 s of NCBITaxon's 3.0 M CURIEs' local parts (research/P-52).
        return text.lower()
    # Unicode's compatibility caseless matching (D146) normalizes again after folding, as folding can leave a string
    # unnormalized (U+0345, a combining mark, folds to a letter that may need reordering against the marks around it).
    return without_accents(_nfkd(text).casefold())


def without_accents(text: str) -> str:
    """Return a text in NFKD, without accents, its case kept. Runs of marks are cut (`MAX_MARKS`)."""
    if text.isascii():
        return text
    return "".join(char for char in _nfkd(text) if not unicodedata.combining(char))


def _nfkd(text: str) -> str:
    """Return a text in NFKD, its runs of marks cut to `MAX_MARKS` first."""
    if len(text) > MAX_MARKS:  # else it has no longer run: most names and words skip the search for one
        runs = itertools.groupby(text, _is_mark)
        text = "".join("".join(itertools.islice(run, MAX_MARKS) if marks else run) for marks, run in runs)
    return unicodedata.normalize("NFKD", text)


def _is_mark(char: str) -> bool:
    """Return whether normalization can sort a character: whether it decomposes to start with a combining one."""
    # Not `regex`'s `\p{M}`: render workers import this module, and it would add about 2 MB to each.
    return unicodedata.category(char)[0] == "M" or char in _LETTER_MARKS


def word_starts(normalized: str) -> list[int]:
    """Return where a normalized value's later words start: each alphanumeric character after one that isn't (§2.6).

    Alphanumeric is `str.isalnum`, Unicode's letters and numbers, so a change between letters and digits isn't a word
    start. The value's own start isn't listed, as its row for the whole value covers it.

    Examples:
        >>> word_starts("t-cell")
        [2]
        >>> word_starts("1,3-dimethylbutane")
        [2, 4]
        >>> word_starts("h2o")
        []
    """
    return [
        index
        for index in range(1, len(normalized))
        if normalized[index].isalnum() and not normalized[index - 1].isalnum()
    ]


def language_rank(language: str | None, ranking: Sequence[str]) -> float:
    """Return a language tag's position in the language ranking (O-5), lower first, by §2.7's matching rules.

    The tag is lowercased, and falls back as RFC 4647 "lookup" does, dropping subtags from the end (and a singleton left
    last) until one is listed. An untagged value matches `UNTAGGED`. A tag that matches nothing ranks after every
    listed language: just before `UNTAGGED` when it's last, otherwise last.

    Args:
        language: The literal's language tag; None if it has none.
        ranking: The language ranking, lowercased (`Settings.language_ranking`).
    """
    positions = {tag: index for index, tag in enumerate(ranking)}
    if language is None:
        return positions.get(UNTAGGED, len(ranking))
    subtags = language.lower().split("-")
    while subtags:
        position = positions.get("-".join(subtags))
        if position is not None:
            return position
        subtags.pop()
        while subtags and len(subtags[-1]) == 1:
            subtags.pop()
    return len(ranking) - 1.5 if ranking and ranking[-1] == UNTAGGED else len(ranking)


def best_values(values: Iterable[Literal], ranking: Sequence[str]) -> list[str]:
    """Return the distinct lexical forms of the values whose language ranks best (`language_rank`), sorted.

    The first is the one to take; more than one is a tie that only lexical order breaks. Empty if there are no values.
    """
    ranked: dict[str, float] = {}
    for literal in values:
        rank = language_rank(literal.language, ranking)
        ranked[literal.value] = min(rank, ranked.get(literal.value, rank))
    if not ranked:
        return []
    best = min(ranked.values())
    return sorted(value for value, rank in ranked.items() if rank == best)


@contextmanager
def rank_tables(
    connection: sqlite3.Connection, properties: Sequence[str], ranking: Sequence[str], values: str = "name_value"
) -> Iterator[None]:
    """Create temporary tables of name values' ranks for the duration, for display names.

    `property_rank (property, rank)` gives each name property's position, and `language_rank` each language tag of the
    values its rank (`language_ranks`).

    Args:
        connection: A connection to the derived database, with the table of values filled.
        properties: The name properties' IRIs, best first (`name_property_iris`).
        ranking: The language ranking, lowercased (`Settings.language_ranking`).
        values: The table of values.
    """
    tags = [row[0] for row in connection.execute(f"SELECT DISTINCT language FROM {values}")]
    connection.execute("CREATE TEMP TABLE property_rank (property TEXT PRIMARY KEY, rank INTEGER NOT NULL)")
    connection.executemany("INSERT INTO property_rank VALUES (?, ?)", [(iri, n) for n, iri in enumerate(properties)])
    try:
        with language_ranks(connection, tags, ranking):
            yield
    finally:
        connection.execute("DROP TABLE property_rank")


@contextmanager
def language_ranks(
    connection: sqlite3.Connection, tags: Iterable[str | None], ranking: Sequence[str]
) -> Iterator[None]:
    """Create a temporary table of language tags' ranks for the duration, for display names and search.

    `language_rank (language, rank)` gives each tag its rank by `language_rank`, as dense integers from 0: tags that
    rank alike share one.

    Args:
        connection: A connection to the derived database.
        tags: The language tags to rank; None for untagged values.
        ranking: The language ranking, lowercased (`Settings.language_ranking`).
    """
    ranks = {tag: language_rank(tag, ranking) for tag in tags}
    dense = {rank: n for n, rank in enumerate(sorted(set(ranks.values())))}
    connection.execute("CREATE TEMP TABLE language_rank (language TEXT, rank INTEGER NOT NULL)")
    connection.executemany(
        "INSERT INTO language_rank VALUES (?, ?)", [(tag, dense[rank]) for tag, rank in ranks.items()]
    )
    try:
        yield
    finally:
        connection.execute("DROP TABLE language_rank")


def sort_name(iri: str, display_name: str | None) -> str:
    """Return the name an entity IRI sorts by, given its first entity's display name: that, else the IRI, casefolded."""
    return (display_name or iri).casefold()

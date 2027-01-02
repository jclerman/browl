"""The search route, `search`: the autocomplete fragment and the full results page (U-10, U-17; DESIGN.md §2.9)."""

import bisect
import sqlite3
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from typing import NamedTuple

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import ValidationError

from browl.derived import PROPERTY_TYPES, TYPE_LABELS, placeholders, ready_generation
from browl.entity_lists import EntityList, read_list_page
from browl.enums import EntityKind, EntityType, SearchMatchedBy, kind_of
from browl.links import EntityLink, read_entity_links
from browl.names import name_properties, normalize
from browl.pager import PAGE_PARAM, PageNotFoundError, first_page_redirect, make_pager, page_count, read_page
from browl.pages import (
    MAX_IRI_CHARS,
    PANEL_HEADERS,
    SEARCH_PATH,
    SUB_PROPERTY_VALUES_PARAM,
    SUGGEST_PARAM,
    cut_name,
    cut_text,
    href,
    link_root,
    name_sql,
    not_found,
    read_derived,
    single_params,
    templates,
)
from browl.precache.values import PROSE_PROPERTIES
from browl.rdf import IRI
from browl.requests_in_progress import while_connected
from browl.search import (
    MAX_CHUNKS,
    MAX_OFFSET,
    MAX_QUERY_CHARS,
    RETRY_AFTER_S,
    SEARCH_LIMIT,
    CommonValue,
    SearchBackend,
    SearchHit,
    SearchMatch,
    SearchProperty,
    SearchQuery,
    SearchResults,
    SearchUnavailableError,
    chunk_matches,
    chunks,
    reorderable,
)
from browl.settings import Settings
from browl.tabs import with_query

QUERY_PARAM = "q"
"""The query parameter that gives the search's text."""

TYPE_PARAM = "type"
"""The query parameter, repeated, that names each entity type to find; none for all."""

PROPERTY_PARAM = "property"
"""The query parameter, repeated, that names each property, by IRI, whose values to search; none for the defaults."""

DEPRECATED_PARAM = "deprecated"
"""The query parameter that says which entities count: `any`, the default, or only those deprecated (`true`) or not
(`false`), as the JSON API's `deprecated=` has it (U-57)."""

MATCH_PARAM = "match"
"""The query parameter that says how the text matches (`browl.search.SearchQuery.match`), one of `_MATCHES`."""

_MATCHES: dict[SearchMatch, str] = {"phrase": "As typed", "any-order": "Any"}
"""What `match=` may give, the default first, with each one's label as a word order (U-65)."""

_DEFAULT_MATCH = next(iter(_MATCHES))
"""What `match=` is if it isn't given; links leave it out."""

PAGE_SIZE = 50
"""How many results the full results page shows at once."""

LAST_PAGE = MAX_OFFSET // PAGE_SIZE + 1
"""The deepest page of results the results page shows, as deep as a query may skip."""

COUNT_TO = MAX_OFFSET + PAGE_SIZE + 1
"""How many results the results page counts, at most: those of its deepest page, and one more, to tell whether there
are more than it shows. An exact count would read every match."""

_DEPRECATED = {"any": None, "true": True, "false": False}
"""What `deprecated=` may give, with what each means to a search (`SearchQuery.deprecated`)."""

TYPE_PLURALS = {
    EntityType.ONTOLOGY: "ontologies",
    EntityType.CLASS: "classes",
    EntityType.OBJECT_PROPERTY: "object properties",
    EntityType.DATA_PROPERTY: "data properties",
    EntityType.ANNOTATION_PROPERTY: "annotation properties",
    EntityType.NAMED_INDIVIDUAL: "named individuals",
}
"""Each entity type's name for a count of them, as the results page's common values show it."""

_DEPRECATED_VALUES = {meaning: value for value, meaning in _DEPRECATED.items()}
"""What `deprecated=` gives for each meaning."""

MATCHED_BY_LABELS = {SearchMatchedBy.CURIE: "CURIE", SearchMatchedBy.IRI: "IRI"}
"""What the results page's Property column shows for a match by CURIE or IRI (U-21)."""

router = APIRouter()
"""The search route, under the reserved prefix."""


@dataclass(frozen=True)
class SearchRequest:
    """What a search URL asks for.

    Attributes:
        text: The query's text, as given.
        types: The entity types to find, in `EntityType`'s order; empty for all.
        properties: The properties to search, by IRI, each once, sorted; empty for those searched by default. Once
            checked against the served ontology's (`property_choices`), in their walk order
            (`browl.search.SearchBackend.properties`).
        entailed: Whether values entailed through a sub-property count too, not only direct ones.
        deprecated: Whether the entities to find are deprecated; None for either.
        match: How the text matches, one of `_MATCHES`. Any order matters only for a text of several words
            (`reordered`).
        page: The page of results it shows, from 1.
        suggest: Whether it asks for the autocomplete fragment.
    """

    text: str
    types: tuple[EntityType, ...]
    properties: tuple[str, ...]
    entailed: bool
    deprecated: bool | None
    match: SearchMatch
    page: int
    suggest: bool

    @property
    def offset(self) -> int:
        """Return how many results come before those shown."""
        return (self.page - 1) * PAGE_SIZE

    @cached_property
    def normalized(self) -> str:
        """Return its text, normalized for search."""
        return normalize(self.text)

    @cached_property
    def words(self) -> list[str]:
        """Return its text's different words, as a search in any order splits it (`browl.search.chunks`)."""
        return chunks(self.text)

    @property
    def any_order(self) -> bool:
        """Return whether it asks for the text's words in any order."""
        return self.match == "any-order"

    @property
    def reorderable(self) -> bool:
        """Return whether its words can be searched for in any order."""
        return reorderable(self.words)

    @property
    def reordered(self) -> bool:
        """Return whether its results are those with its words in any order."""
        return self.any_order and self.reorderable

    @property
    def offers_order(self) -> bool:
        """Return whether to offer a choice of word order.

        It's offered while any order is on even if the text has one word, as it stays on for the next text.
        """
        return not self.blank and (self.reorderable or self.any_order)

    @property
    def too_many_words(self) -> bool:
        """Return whether it asks for more words in any order than a search takes, so it isn't searched for."""
        return self.any_order and len(self.words) > MAX_CHUNKS

    @property
    def blank(self) -> bool:
        """Return whether its text would find nothing, as nothing is left of it once normalized."""
        return not self.normalized

    @property
    def lists(self) -> bool:
        """Return whether it asks for a list of entities: a filter of them, without text to find them by.

        The autocomplete lists none.
        """
        return self.blank and not self.suggest and (bool(self.types) or self.deprecated is not None)


class Marked(NamedTuple):
    """Text cut short (`MAX_MATCH_CHARS`), split around its match of the query.

    Attributes:
        before: What comes before the match: empty unless the match is a later word's (`SearchHit.word_start`).
        marked: The match; empty if none is marked.
        rest: The rest, up to the next match if there's one.
        later: Each later match, with what follows it, for a search in any order.
    """

    before: str
    marked: str
    rest: str
    later: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ShownHit:
    """A search hit as the autocomplete and the results page show it.

    Attributes:
        link: The entity's link, with its name.
        term: The matched value; None if it's the name, which then shows the match.
        name: The entity's name, with the match marked if it's the matched value.
        types: Its types' labels, joined.
        id_text: Its CURIE, else its IRI cut short, which the results page shows; None in the autocomplete.
        property: The label of the property the value is from, which the results page shows; None in the
            autocomplete.
    """

    link: EntityLink
    term: Marked | None
    name: Marked
    types: str
    id_text: str | None
    property: str | None = None


@dataclass(frozen=True)
class PropertyChoice:
    """A property the results page lets the visitor search: a name-like one with values (DESIGN.md §2.6).

    Attributes:
        iri: Its IRI.
        label: Its display name, else its name in `NAME_PROPERTIES`, else its CURIE, else its IRI, cut short.
        values: How many values it has.
        sub_values: How many values its sub-properties have, which a search with entailed values reaches too.
        by_default: Whether a search that checks none searches it.
        checked: Whether the query names it.
    """

    iri: IRI
    label: str
    values: int
    sub_values: int
    by_default: bool
    checked: bool


def read_request(request: Request) -> SearchRequest | None:
    """Return what a search URL asks for; None if a parameter is repeated where it mustn't be, or isn't valid.

    The properties `property=` names are checked once the served ontology's are read (`property_choices`).
    """
    params = request.query_params
    single = single_params(
        request, (QUERY_PARAM, MATCH_PARAM, SUB_PROPERTY_VALUES_PARAM, DEPRECATED_PARAM, SUGGEST_PARAM)
    )
    if single is None:
        return None
    text, suggest = single[QUERY_PARAM] or "", single[SUGGEST_PARAM]
    if len(text) > MAX_QUERY_CHARS or suggest not in (None, "1"):
        return None
    sub_values = single[SUB_PROPERTY_VALUES_PARAM]
    if sub_values not in (None, "true"):
        return None
    deprecated = single[DEPRECATED_PARAM] or "any"
    if deprecated not in _DEPRECATED:
        return None
    match = next((each for each in _MATCHES if each == (single[MATCH_PARAM] or _DEFAULT_MATCH)), None)
    if match is None:
        return None
    page = read_page(request)
    if page is None or (PAGE_PARAM in params and suggest):  # the fragment isn't paged
        return None
    try:
        kinds = {EntityType(kind) for kind in params.getlist(TYPE_PARAM)}
    except ValueError:
        return None
    # In a fixed order, each once, so a query's links, and the page cache's key (DESIGN.md §2.10), don't depend on
    # the URL's.
    types = tuple(kind for kind in EntityType if kind in kinds)
    named = tuple(sorted(set(params.getlist(PROPERTY_PARAM))))
    asked = SearchRequest(
        text,
        types,
        named,
        entailed=sub_values is not None,
        deprecated=_DEPRECATED[deprecated],
        match=match,
        page=page,
        suggest=suggest == "1",
    )
    return asked if asked.lists or page <= LAST_PAGE else None  # a list pages to its end


def _normalized_length(value: str, end: int) -> int:
    """Return the length of a value's first characters once normalized (`browl.names.normalize`)."""
    return len(normalize(value[:end]))


def marked_length(value: str, query: str) -> int:
    """Return how many of a value's first characters match a normalized query (`browl.names.normalize`), to mark.

    A value's characters and its normalized ones don't line up one to one (accents, case folding, leading
    whitespace), so this is the shortest start of the value that normalizes to the query, or past it, with any
    combining marks that follow.

    Examples:
        >>> marked_length("Ångström", "angs")
        4
        >>> marked_length("  Heart", "he")
        4
    """
    ends = range(len(value) + 1)
    end = min(bisect.bisect_left(ends, len(query), key=lambda end: _normalized_length(value, end)), len(value))
    while 0 < end < len(value) and unicodedata.combining(value[end]):
        end += 1
    return end


def value_offset(value: str, offset: int) -> int:
    """Return where in a value an offset in its normalized value (`browl.names.normalize`) falls, such as a word start.

    It's the longest start of the value that normalizes to at most that many characters, so a character that
    normalizing expands, holding the offset, is included.

    Examples:
        >>> value_offset("Ångström-unit", 9)
        9
        >>> value_offset("A\u030angstro\u0308m-unit", 9)
        11
        >>> value_offset("½ cup", 2)  # ½ normalizes to three characters
        0
    """
    ends = range(len(value) + 1)
    return bisect.bisect_right(ends, offset, key=lambda end: _normalized_length(value, end)) - 1


MAX_MATCH_CHARS = 100
"""The longest text of a hit a search shows, around its match: less than a whole name may take (`cut_name`)."""

_WORD_SCAN = 3 * MAX_QUERY_CHARS
"""How many of a value's characters `_split` reads to find a word past what's shown, so a hit's cost is bounded."""


def _split(text: str, matches: Sequence[tuple[int, str]]) -> Marked:
    """Return a text cut to `MAX_MATCH_CHARS`, split around its matches.

    A first match in what's shown is marked there, up to any "…" the cut added. One past it is shown from its word on,
    after "…", unless it's further in than `_WORD_SCAN` characters of the text, when nothing is marked. Later matches
    are marked if they're in what's then shown.

    Args:
        text: The text.
        matches: Where each match starts in the normalized text (`SearchHit.word_start`), and its normalized text, in
            order, without overlaps; at least one.
    """
    first = matches[0][0]
    shown = cut_text(text, MAX_MATCH_CHARS)
    head = _before_cut(text, shown)
    if first < _normalized_length(head, len(head)) or not first:
        return _marked("", head, shown[len(head) :], matches)
    scanned = text[:_WORD_SCAN]
    start = value_offset(scanned, first)
    if start == len(scanned):
        return Marked("", "", shown)
    tail = cut_text(text[start:], MAX_MATCH_CHARS)
    head = _before_cut(text[start:], tail)
    skipped = _normalized_length(text, start)
    return _marked("…", head, tail[len(head) :], [(at - skipped, match) for at, match in matches])


def _before_cut(text: str, shown: str) -> str:
    """Return what `cut_text` kept of a text, without any "…" it added."""
    return shown if shown == text else shown[:-1]


def _marked(before: str, kept: str, after: str, matches: Sequence[tuple[int, str]]) -> Marked:
    """Return a text split around its matches (`_split`), with what comes before and after it."""
    spans: list[tuple[int, int]] = []
    for at, match in matches:
        start = value_offset(kept, at)
        if spans and not spans[-1][1] <= start < len(kept):  # cut off, or in a character that's already marked
            continue
        # Only what's shown: the match may be far longer.
        spans.append((start, start + marked_length(kept[start:], match)))
    ends = [*(start for start, _ in spans[1:]), len(kept)]
    pieces = [(kept[start:end], kept[end:until]) for (start, end), until in zip(spans, ends, strict=True)]
    pieces[-1] = pieces[-1][0], pieces[-1][1] + after
    return Marked(before + kept[: spans[0][0]], *pieces[0], tuple(pieces[1:]))


def _hit_matches(hit: SearchHit, query: str, words: Sequence[str]) -> list[tuple[int, str]]:
    """Return a hit's matches, to mark (`_split`): the query's, or if words are given, their phrase's, else each's."""
    if words:
        normalized = normalize(hit.value[:_WORD_SCAN])
        phrase = " ".join(query.split())  # as the search collapses it
        if found := chunk_matches(normalized, [phrase]) or chunk_matches(normalized, words):
            return found
    return [(hit.word_start, query)]


class EntityId(NamedTuple):
    """What tells an entity apart in a list of results, beside its name: its CURIE, and whether it's undeclared.

    Attributes:
        curie: Its CURIE; None if no prefix covers it.
        undeclared: Whether it's an undeclared annotation property (U-55).
    """

    curie: str | None
    undeclared: bool


def read_ids(connection: sqlite3.Connection, iris: Sequence[str]) -> dict[str, EntityId]:
    """Return each entity's `EntityId`, by IRI, given at most `browl.search.MAX_LIMIT` of them."""
    rows = connection.execute(
        f"SELECT iri, max(curie), max(undeclared) FROM entity WHERE iri IN ({placeholders(iris)}) GROUP BY iri",
        list(iris),
    )
    return {iri: EntityId(curie, bool(undeclared)) for iri, curie, undeclared in rows}


def _id_text(iri: str, curie: str | None) -> str:
    """Return how a result shows which entity it is: its CURIE, else its IRI, cut short."""
    return cut_text(curie or iri, MAX_IRI_CHARS)


def _id_texts(connection: sqlite3.Connection, iris: Sequence[str]) -> dict[str, str]:
    """Return each entity's `_id_text`, by IRI."""
    return {iri: _id_text(iri, found.curie) for iri, found in read_ids(connection, iris).items()}


def shown_hits(
    connection: sqlite3.Connection,
    hits: Sequence[SearchHit],
    query: str,
    prefix: str,
    root: str,
    with_ids: bool = False,
    words: Sequence[str] = (),
) -> list[ShownHit]:
    """Return how the hits are shown, from the derived database.

    Args:
        connection: The derived database.
        hits: The hits, best first.
        query: The query's text, normalized.
        prefix: The reserved prefix.
        root: The app's root path, for links (`browl.pages.link_root`).
        with_ids: Whether to read their CURIEs, which the results page shows, and the autocomplete doesn't.
        words: The query's words, to mark each apart, if it was searched for in any order.
    """
    iris = [hit.iri for hit in hits]
    links = read_entity_links(connection, iris, prefix, root)
    ids: dict[str, str] = _id_texts(connection, iris) if with_ids else {}
    shown = []
    for hit in hits:
        link = links[hit.iri]
        matched = _split(hit.value, _hit_matches(hit, query, words))
        if cut_name(hit.value) == link.name:  # the name is the value that matched
            term, name = None, matched
        else:
            term, name = matched, Marked("", "", link.name)
        types = ", ".join(TYPE_LABELS[kind] for kind in hit.types)
        shown.append(ShownHit(link, term, name, types, ids.get(hit.iri)))
    return shown


@dataclass(frozen=True)
class Listing:
    """A page of a list of entities, for a search with filters but no text (`SearchRequest.lists`).

    Attributes:
        hits: The entities, as hits without a match.
        offset: How many entities come before them.
        count: How many the whole list has.
        pages: How many pages it fills.
    """

    hits: list[ShownHit]
    offset: int
    count: int
    pages: int


def read_listing(connection: sqlite3.Connection, asked: SearchRequest, prefix: str, root: str) -> Listing:
    """Return the page a request asks for of the entities its filters allow, by name.

    They're an entity list's (`browl.entity_lists`), without datatypes, which search doesn't find and have no page. If
    the filters name the ontology's type, which entity lists don't have, the ontology comes first, on the first page,
    beside the `PAGE_SIZE` entities of the list's own.

    Args:
        connection: The derived database.
        asked: The request.
        prefix: The reserved prefix, for links.
        root: The app's root path, for links (`browl.pages.link_root`).

    Raises:
        PageNotFoundError: The page is past the last.
    """
    types = asked.types or tuple(kind for kind in EntityType if kind is not EntityType.ONTOLOGY)
    kinds = frozenset(kind_of(kind) for kind in types if kind is not EntityType.ONTOLOGY)
    ontologies = _ontology_curies(connection, asked.deprecated) if EntityType.ONTOLOGY in types else {}

    def shown_types(iri: IRI, of: Sequence[EntityKind]) -> list[EntityType]:
        return [kind for kind in types if (iri in ontologies if kind is EntityType.ONTOLOGY else kind_of(kind) in of)]

    # One whose IRI is also a listed entity's is in the list itself.
    alone = [iri for iri in ontologies if not kinds.intersection(_kinds(connection, iri))]
    links = read_entity_links(connection, alone, prefix, root)
    first = [_listed_hit(links[iri], ontologies[iri], shown_types(iri, ())) for iri in alone]
    if not kinds:
        if asked.page > 1:
            raise PageNotFoundError(asked.page)
        return Listing(first, 0, len(first), 1)
    listed = EntityList(kinds, deprecated=asked.deprecated)
    found = read_list_page(connection, listed, asked.page, PAGE_SIZE, prefix, root)
    hits = [_listed_hit(found.links[row.iri], row.curie, shown_types(row.iri, row.kinds)) for row in found.entities]
    on_first = asked.page == 1
    return Listing(
        hits=[*first, *hits] if on_first else hits,
        offset=0 if on_first else asked.offset + len(first),
        count=found.total + len(first),
        pages=page_count(found.total, PAGE_SIZE),
    )


def _listed_hit(link: EntityLink, curie: str | None, types: Iterable[EntityType]) -> ShownHit:
    """Return an entity of a list as a hit: its name, with no match to mark."""
    shown_types = ", ".join(TYPE_LABELS[kind] for kind in types)
    return ShownHit(link, None, Marked("", "", link.name), shown_types, _id_text(link.iri, curie))


def _ontology_curies(connection: sqlite3.Connection, deprecated: bool | None) -> dict[IRI, str | None]:
    """Return the ontology's IRI, with its CURIE, if it has one that the deprecation filter allows."""
    rows = connection.execute(
        "SELECT iri, curie FROM entity WHERE type = ?1 AND (?2 IS NULL OR deprecated = ?2)",
        (EntityType.ONTOLOGY, deprecated),
    )
    return {IRI.trusted(iri): curie for iri, curie in rows}


def _kinds(connection: sqlite3.Connection, iri: IRI) -> list[EntityKind]:
    """Return the kinds of entity an IRI is, beside an ontology."""
    rows = connection.execute("SELECT type FROM entity WHERE iri = ? AND type <> ?", (iri, EntityType.ONTOLOGY))
    return [kind_of(kind) for (kind,) in rows]


def property_label(found: SearchProperty, names: Mapping[str, str]) -> str:
    """Return how a property is labeled, cut short.

    Its display name, else its name in `NAME_PROPERTIES`, else its CURIE, else its IRI.

    Args:
        found: The property.
        names: The name properties, by IRI, each with its name in `NAME_PROPERTIES` (`name_properties`).
    """
    return cut_name(found.name or names.get(found.iri) or found.label)


def property_choices(
    properties: Sequence[SearchProperty], names: Mapping[str, str], chosen: Sequence[str]
) -> list[PropertyChoice]:
    """Return the properties the results page offers: the name-like ones with values, or sub-properties with values.

    Args:
        properties: The properties search knows, in walk order, the name properties first.
        names: The name properties, by IRI, each with its name in `NAME_PROPERTIES` (`name_properties`).
        chosen: The IRIs of those the query names.
    """
    return [
        PropertyChoice(
            found.iri,
            property_label(found, names),
            found.values,
            found.sub_values,
            found.by_default,
            found.iri in chosen,
        )
        for found in properties
        if (found.values or found.sub_values) and not found.prose
    ]


def empty_choices(
    connection: sqlite3.Connection, properties: Iterable[SearchProperty], names: Mapping[str, str]
) -> list[PropertyChoice]:
    """Return the ontology's annotation properties that search covers but finds no values of, by label, then IRI.

    They're those `property_choices` leaves out, but for prose and those that aren't in the ontology. The results page
    doesn't offer them, but the JSON API can list them.

    Args:
        connection: The derived database.
        properties: The properties search knows.
        names: As `property_choices` takes them.
    """
    known = {found.iri: found for found in properties}
    rows = connection.execute(
        f"SELECT iri, {name_sql('display_name')}, curie FROM entity WHERE type = ?", (EntityType.ANNOTATION_PROPERTY,)
    )
    every = (
        known.get(iri) or SearchProperty(IRI.trusted(iri), name, curie, iri in PROSE_PROPERTIES, False, 0, 0)
        for iri, name, curie in rows
    )
    empty = [
        PropertyChoice(found.iri, property_label(found, names), 0, 0, found.by_default, checked=False)
        for found in every
        if not (found.prose or found.values or found.sub_values)
    ]
    return sorted(empty, key=lambda choice: (choice.label.casefold(), choice.iri))


@dataclass(frozen=True)
class ShownCommon:
    """A common value as the results page shows it: counted, as it's on too many entities to list (DESIGN.md §2.6).

    Attributes:
        value: The value, cut short.
        property: The label of the property it's asserted with.
        counts: How many entities of each type have it, and their share of that type, e.g. "2,291,619 classes (76%)".
    """

    value: str
    property: str
    counts: str


def share(part: int, whole: int) -> str:
    """Return a share as a whole percentage, or "<1%" for a share that rounds to none.

    Examples:
        >>> share(2_291_619, 3_025_059), share(3, 1000)
        ('76%', '<1%')
    """
    percent = round(100 * part / whole)
    return f"{percent}%" if percent else "<1%"


def shown_common(common: Sequence[CommonValue], labels: Mapping[IRI, str]) -> list[ShownCommon]:
    """Return how the results page shows common values, each property by its label (`property_label`)."""
    return [
        ShownCommon(
            cut_name(found.value),
            labels.get(found.property, cut_name(found.property)),
            " and ".join(f"{n:,} {TYPE_PLURALS[kind]} ({share(n, of)})" for kind, n, of in found.counts),
        )
        for found in common
    ]


def _property_shown(hit: SearchHit, labels: Mapping[IRI, str]) -> str | None:
    """Return what the results page's Property column shows for a hit: its property's label, or how else it matched."""
    if hit.property is None:
        return MATCHED_BY_LABELS[hit.by]
    return labels.get(hit.property)


def named_hit(hits: Sequence[SearchHit]) -> int | None:
    """Return where among the hits is the one entity the query names exactly by CURIE or IRI, if there's one (U-21).

    None if it names none, or more than one: a punned IRI, of more than one type the query allows, or an IRI that's
    another's CURIE too.
    """
    named = [n for n, hit in enumerate(hits) if hit.exact and hit.by is not SearchMatchedBy.VALUE]
    if len(named) == 1 and len(hits[named[0]].types) == 1:
        return named[0]
    return None


def _params(asked: SearchRequest) -> list[tuple[str, str]]:
    """Return a search URL's parameters for the same query and filters, without the page; without `q=` if it's empty."""
    params = [(QUERY_PARAM, asked.text)] if asked.text else []
    if asked.match != _DEFAULT_MATCH:
        params.append((MATCH_PARAM, asked.match))
    params += [(TYPE_PARAM, kind.value) for kind in asked.types]
    params += [(PROPERTY_PARAM, iri) for iri in asked.properties]
    if asked.entailed:
        params.append((SUB_PROPERTY_VALUES_PARAM, "true"))
    if asked.deprecated is not None:
        params.append((DEPRECATED_PARAM, _DEPRECATED_VALUES[asked.deprecated]))
    return params


class WordOrder(NamedTuple):
    """A choice of word order (U-65), as the results page and the suggestions offer it.

    Attributes:
        label: Its label.
        match: Its `match=`; empty for the default, which links leave out.
        link: The link to the same search, in this order.
        chosen: Whether it's the search's own.
    """

    label: str
    match: str
    link: str
    chosen: bool


def _word_orders(request: Request, asked: SearchRequest, page_path: str) -> list[WordOrder]:
    """Return the choices of word order for a search, given the search page's path."""
    return [
        WordOrder(
            label,
            "" if match == _DEFAULT_MATCH else match,
            href(request, with_query(page_path, _params(replace(asked, match=match)))),
            match == asked.match,
        )
        for match, label in _MATCHES.items()
    ]


def _type_columns(checked: Sequence[EntityType]) -> list[list[tuple[str, str, bool]]]:
    """Return the entity types' checkboxes, as (value, label, whether checked), in columns: properties in the second."""
    others = [kind for kind in EntityType if kind not in PROPERTY_TYPES]
    properties = [kind for kind in EntityType if kind in PROPERTY_TYPES]
    return [[(kind.value, TYPE_LABELS[kind], kind in checked) for kind in kinds] for kinds in (others, properties)]


def _pages(count: int | None) -> tuple[int, bool]:
    """Return how many pages of results the results page can show, and whether there are more results past them.

    Args:
        count: How many results there are, up to `COUNT_TO`; None if they weren't counted, as for a blank query.

    Examples:
        >>> _pages(0), _pages(51), _pages(COUNT_TO - 1), _pages(COUNT_TO)
        ((1, False), (2, False), (21, False), (21, True))
    """
    if count is None or count < COUNT_TO:
        return page_count(count or 0, PAGE_SIZE), False
    return LAST_PAGE, True


@router.api_route(f"/{SEARCH_PATH}", methods=["GET", "HEAD"], include_in_schema=False)
async def search_page(request: Request) -> Response:
    """Serve the full results page, or with `suggest=1`, the navigation bar's autocomplete fragment (DESIGN.md §2.13).

    A blank query finds nothing: the fragment is then empty, and the page shows only its form, or with a filter by type
    or deprecation, a list of the entities it allows (`read_listing`). A query that names one entity exactly, by its
    CURIE or IRI, opens its page instead of the results page (`named_hit`).

    A search that can't be answered now gets the page that says so, with its form as asked, and status 503. The fragment
    says so too, but with 200, as htmx shows no other.
    """
    settings: Settings = request.app.state.settings
    names = name_properties(settings)
    asked_candidate = read_request(request)
    if asked_candidate is None:
        return not_found(request)
    else:
        asked = asked_candidate
    # Suggestions in any order search for the first page of results, which "All results…" then opens without searching
    # again (`SqliteSearch.search`). As typed, they search for no more than they show, to be quick (N-2).
    whole_page = not asked.suggest or asked.reordered
    try:
        query = SearchQuery(
            asked.text,
            types=frozenset(asked.types) or None,
            properties=frozenset(asked.properties) or None,
            order=tuple(names),
            entailed=asked.entailed,
            deprecated=asked.deprecated,
            match="any-order" if asked.reordered else "phrase",
            limit=PAGE_SIZE if whole_page else SEARCH_LIMIT,
            offset=0 if asked.lists else asked.offset,  # a list isn't searched, and may be deeper
            count_to=COUNT_TO if whole_page else 0,
        )
    except ValidationError:
        return not_found(request)  # e.g. a lone surrogate
    if asked.suggest and asked.blank:
        return templates.TemplateResponse(request, "search_suggestions.html", {"blank": True}, headers=PANEL_HEADERS)
    state = await request.app.state.jobs.current()
    generation = ready_generation(state)
    backend: SearchBackend = request.app.state.search
    choices = property_choices(await backend.properties(generation, list(names)), names, asked.properties)
    offered = [choice.iri for choice in choices]
    if not set(asked.properties) <= set(offered):
        return not_found(request)
    asked = replace(asked, properties=tuple(iri for iri in offered if iri in asked.properties))
    prefix = settings.reserved_prefix
    page_path = f"/{prefix}/{SEARCH_PATH}"
    first = href(request, with_query(page_path, _params(asked)))
    if (redirect := first_page_redirect(request, asked.page, first)) is not None:
        return redirect
    results = SearchResults((), more=False)  # the page's form alone
    unavailable: str | None = None
    if not asked.blank and not asked.too_many_words:
        try:
            results = await while_connected(request, backend.search(generation, query))
        except SearchUnavailableError as error:
            unavailable = str(error)
    if asked.suggest:
        results = replace(results, hits=results.hits[:SEARCH_LIMIT])
    root = link_root(request.scope)
    named = named_hit(results.hits) if not asked.suggest and asked.page == 1 else None
    if named is not None:  # read only its link, not the other hits'
        iri = results.hits[named].iri
        links = await read_derived(
            request, lambda connection: read_entity_links(connection, [iri], prefix, root), state
        )
        if (location := links[iri].href) is not None:
            return Response(status_code=303, headers={"Location": location})

    labels = {choice.iri: choice.label for choice in choices}

    def read(connection: sqlite3.Connection) -> list[ShownHit] | Listing:
        if asked.lists:
            return read_listing(connection, asked, prefix, root)
        words = asked.words if asked.reordered else ()
        hits = shown_hits(connection, results.hits, asked.normalized, prefix, root, not asked.suggest, words)
        if asked.suggest:
            return hits
        return [
            replace(hit, property=_property_shown(found, labels)) for hit, found in zip(hits, results.hits, strict=True)
        ]

    try:
        found = await read_derived(request, read, state)
    except PageNotFoundError:
        return not_found(request)
    listing = found if isinstance(found, Listing) else None
    hits = found.hits if isinstance(found, Listing) else found
    orders = _word_orders(request, asked, page_path)
    order: dict[str, object] = {
        "offers_order": asked.offers_order,
        "word_orders": orders,
        "reordered": asked.reordered,
        "max_words": MAX_CHUNKS if asked.too_many_words else None,
        "unavailable": unavailable,
    }
    if asked.suggest:
        context = {"hits": hits, "blank": False, "all_results": first, **order}
        headers = PANEL_HEADERS if unavailable is None else {**PANEL_HEADERS, "Cache-Control": "no-store"}
        return templates.TemplateResponse(request, "search_suggestions.html", context, headers=headers)
    pages, more = _pages(results.count) if listing is None else (listing.pages, False)
    # None past the last page, which has no more results.
    pager = None
    if asked.page <= pages:
        pager = make_pager(request, "Result", asked.page, pages, page_path, _params(asked), more=more, nofollow=True)
    context = {
        "noindex": True,
        "text": asked.text,
        "search_text": asked.text,  # the navigation bar's box
        "blank": asked.blank,
        "listed": asked.lists,
        "unused_filters": asked.lists and (bool(asked.properties) or not asked.entailed),
        "hits": hits,
        "common": shown_common(results.common, labels),
        "offset": asked.offset if listing is None else listing.offset,
        "count": results.count if listing is None else listing.count,
        "more": more,
        "shown_cap": COUNT_TO - 1,  # with `more`, there are more results than this
        "pager": pager,
        "action": href(request, page_path),
        "types": _type_columns(asked.types),
        "properties": choices,
        "entailed": asked.entailed,
        "deprecated": _DEPRECATED_VALUES[asked.deprecated],
        **order,
        "any_order": next(each for each in orders if each.match == "any-order"),
        "try_any_order": asked.reorderable and not asked.any_order and not asked.offset,
        "max_query_chars": MAX_QUERY_CHARS,
    }
    if unavailable is None:
        return templates.TemplateResponse(request, "search.html", context)
    headers = {"Retry-After": str(RETRY_AFTER_S), "Cache-Control": "no-store"}
    return templates.TemplateResponse(request, "search.html", context, status_code=503, headers=headers)

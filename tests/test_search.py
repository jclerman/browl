"""Tests for search (P-19): the search hook's index and `SqliteSearch`'s ranking, filters and paging."""

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, Unpack

import pytest
from pydantic import TypeAdapter, ValidationError

from browl import search as search_module
from browl.derived import SCHEMA, DerivedReader
from browl.enums import EntityType, SearchMatchedBy
from browl.fuseki import END_VARIABLE
from browl.names import name_property_iris, normalize
from browl.precache.core import Hook, PreCacheContext, hook
from browl.precache.deprecated import deprecated as deprecated_hook
from browl.precache.entities import entities
from browl.precache.keys import build_keys
from browl.precache.names import names
from browl.precache.search import search as search_hook
from browl.precache.stage import HOOKS, pre_caching_stage
from browl.precache.values import annotation_values
from browl.rdf import IRI
from browl.search import (
    KEY_CHARS,
    MAX_CHUNKS,
    MAX_COUNT,
    MAX_LIMIT,
    MAX_OFFSET,
    MAX_QUERY_CHARS,
    SearchMatch,
    SearchQuery,
    SearchResults,
    SqliteSearch,
    search,
    search_properties,
    word_starts,
)
from browl.settings import Settings
from tests.helpers import (
    LABEL,
    NAMING_RESULT,
    ONTOLOGY_RESULT,
    SUB_END,
    SUB_HEADER,
    VALUES_END,
    VALUES_HEADER,
    connect,
    entities_results,
    fuseki,
    job,
    make_settings,
)
from tests.test_precache_names import PREF_LABEL, SKOS, entity_result, name_result

if TYPE_CHECKING:  # `_typeshed` exists only for type checkers; sqlite3's parameters are typed with it
    from _typeshed import SupportsLenAndGetItem

pytestmark = pytest.mark.anyio

EX = "http://example.org/"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
SUB = f"<{EX}sub>"  # a sub-property of a name property: its values are entailed
HOOKS_USED: Sequence[Hook] = (entities, deprecated_hook, names, annotation_values, search_hook)

type Value = tuple[str, str, str, str]  # entity's local name, name property, property, literal


def values_result(*values: tuple[str, str, str]) -> str:
    """Return the annotation values query's result for (entity IRI, property, literal) rows."""
    return VALUES_HEADER + "".join(f"<{e}>\t{p}\t{v}\t\n" for e, p, v in values) + VALUES_END


def sub_result(*pairs: tuple[str, str]) -> str:
    """Return the sub-properties query's result for (sub-property, property) rows."""
    return SUB_HEADER + "".join(f"{sub}\t{prop}\t\n" for sub, prop in pairs) + SUB_END


def deprecated_result(*iris: str) -> str:
    """Return the deprecation hook's query's result, deprecating these IRIs."""
    rows = "".join(f"<{iri}>\ttrue\t\n" for iri in iris)
    return f"?entity\t?value\t?{END_VARIABLE}\n{rows}\t\ttrue\n"


async def build(
    settings: Settings,
    values: Sequence[Value],
    declared: Sequence[tuple[str, str]] = (),
    deprecated: Sequence[str] = (),
) -> None:
    """Build generation 1's derived database, declaring the entities given (local name, OWL type), else classes.

    Without declared entities, each entity named in the values is a class. A value's property is a sub-property of its
    name property, if they differ. `deprecated` names the deprecated entities, by local name.
    """
    kinds = declared or [(name, "Class") for name in dict.fromkeys(name for name, *_ in values)]
    rows = [(f"{EX}{name}", n, p, literal) for name, n, p, literal in values]
    found = [(f"{EX}{name}", kind) for name, kind in kinds]
    asserted = dict.fromkeys((entity, p, literal) for entity, _, p, literal in rows)
    subs = dict.fromkeys((p, n) for _, n, p, _ in rows if p != n)
    bodies = (
        deprecated_result(*(f"{EX}{name}" for name in deprecated)),
        name_result(*rows),
        NAMING_RESULT,
        values_result(*asserted),
        sub_result(*subs),
    )
    async with fuseki(ONTOLOGY_RESULT, *entities_results(entity_result(*found)), *bodies) as http:
        await pre_caching_stage(job(settings, 1), http, hooks=HOOKS_USED)


class Filters(TypedDict, total=False):
    """A query's fields besides its text and order, as `SearchQuery` takes them."""

    types: frozenset[EntityType] | None
    properties: frozenset[str] | None
    entailed: bool
    deprecated: bool | None
    match: SearchMatch
    limit: int
    offset: int
    count_to: int


def query(settings: Settings, text: str, **filters: Unpack[Filters]) -> SearchQuery:
    """Return a query, walking the name properties first, in order, as the search page's do."""
    return replace(SearchQuery(text, order=tuple(name_property_iris(settings))), **filters)


def find(settings: Settings, text: str, **filters: Unpack[Filters]) -> SearchResults:
    """Return the results of a query on generation 1."""
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        return search(connection, query(settings, text, **filters))


def found(settings: Settings, text: str, **filters: Unpack[Filters]) -> list[str]:
    """Return the local names of the IRIs a query finds, best first."""
    return [hit.iri.removeprefix(EX) for hit in find(settings, text, **filters).hits]


def seeks(settings: Settings, text: str, **filters: Unpack[Filters]) -> int:
    """Return how many reads of `search_value` a query makes."""
    statements: list[str] = []
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        connection.set_trace_callback(statements.append)
        search(connection, query(settings, text, **filters))
    return sum("FROM search_value" in statement for statement in statements)


def indexed(settings: Settings) -> list[tuple[object, ...]]:
    """Return each `search_value` row's entity's local name, length, and whole normalized value and value."""
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        rows = connection.execute(
            "SELECT iri, length, normalized || coalesce(normalized_rest, ''),"
            " value || coalesce(value_rest, ''), language"
            " FROM search_value JOIN entity ON entity.id = search_value.entity ORDER BY iri"
        )
        return [(str(iri).removeprefix(EX), *rest) for iri, *rest in rows]


@pytest.mark.parametrize(
    ("normalized", "starts"),
    [
        ("t-cell", [2]),
        ("1,3-dimethylbutane", [2, 4]),
        ("red blood cell", [4, 10]),
        ("h2o", []),  # a change between letters and digits isn't a word start
        ("abc123 def", [7]),
        ("cafe-creme", [5]),
        ("\u03b1-actin", [2]),  # non-Latin letters (here alpha) are alphanumeric
        ("белок клетки", [6]),
        ("細胞 核", [3]),
        ("(r)-lactate", [1, 4]),  # the value's own start isn't listed, but a word after punctuation there is
        ("a  b", [3]),  # a run of separators starts one word
        ("x--", []),
        ("_x", [1]),  # an underscore isn't alphanumeric
        ("", []),
    ],
)
def test_word_starts(normalized: str, starts: list[int]) -> None:
    """Check where a normalized value's later words start (§2.6, Any word)."""
    assert word_starts(normalized) == starts


@pytest.mark.parametrize(
    ("value", "query", "found"),
    [
        ("T-cell", "cell", True),
        ("1,3-dimethylbutane", "dimethyl", True),
        ("1,3-dimethylbutane", "3-dim", True),
        ("H2O", "2", False),
        ("H2O", "o", False),
        ("naïve T-cell", "cell", True),
        ("Ångström unit", "ngstrom", False),  # accents never split a word
        ("Ångström unit", "unit", True),
        ("Café crème", "creme", True),  # an accent in the word is ignored too
        ("\u03b1-Actin", "actin", True),
        ("белок Клетки", "клет", True),
        ("red blood cell", "blood cell", True),  # from a word on, across later words
        ("red blood cell", "lood", False),
        ("red blood cell", "  cell", True),  # the query's leading whitespace is ignored
    ],
)
async def test_word_match(data_dir: Path, value: str, query: str, found: bool) -> None:
    """Check that a query matches the start of a later word, and nowhere else inside a value (U-19)."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, f'"{value}"@en')])
    assert [hit.value for hit in find(settings, query).hits] == ([value] if found else [])


async def test_whole_value_before_word(data_dir: Path) -> None:
    """Check that matches from a whole value's start rank before word matches (rule 2), which rank by the later rules.

    A whole value's match ranks first even under a later name property, in a worse language, or longer.
    """
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"], "LANGUAGE_RANKING": ["en"]})
    await build(
        settings,
        [
            ("word_long", LABEL, LABEL, '"B-cell lymphoma"@en'),
            ("word_exact", LABEL, LABEL, '"T-cell"@en'),
            ("word_pref", PREF_LABEL, PREF_LABEL, '"A-cel"@en'),
            ("whole", PREF_LABEL, PREF_LABEL, '"cellular component of something"@fr'),
        ],
    )
    results = find(settings, "cel")
    assert [(hit.iri.removeprefix(EX), hit.exact, hit.word_start) for hit in results.hits] == [
        ("whole", False, 0),
        ("word_exact", False, 2),  # rdfs:label, then shorter from the word on
        ("word_long", False, 2),
        ("word_pref", False, 2),  # skos:prefLabel
    ]


async def test_word_match_once_per_iri(data_dir: Path) -> None:
    """Check that an IRI whose values match from the start and from a word is one hit, with its best match."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, '"cell"@en'), ("x", LABEL, LABEL, '"T-cell cell"@en')])
    results = find(settings, "cell")
    assert [(hit.value, hit.exact, hit.word_start) for hit in results.hits] == [("cell", True, 0)]
    assert not results.more


async def test_word_rows(data_dir: Path) -> None:
    """Check the index's rows of a value: the whole value's, then one per later word start, keyed from it."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, '"Red  Blood-Cell"@en')])
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        rows = connection.execute(
            "SELECT word, length, normalized, value, word_start FROM search_value ORDER BY word, word_start"
        ).fetchall()
        lanes = connection.execute("SELECT word, max_length FROM search_lane ORDER BY word").fetchall()
    assert rows == [
        (0, 15, "red  blood-cell", "Red  Blood-Cell", 0),
        (1, 10, "blood-cell", "Red  Blood-Cell", 5),
        (1, 4, "cell", "Red  Blood-Cell", 11),
    ]
    assert lanes == [(0, 15), (1, 10)]


async def test_word_rows_bounded(data_dir: Path) -> None:
    """Check that a long value of many words stores a bounded amount in its word rows.

    Only words within its first `MAX_QUERY_CHARS` normalized characters get rows, each keyed by at most that many, with
    at most `KEY_CHARS` characters of the value.
    """
    settings = make_settings()
    value = " ".join(f"w{n:04}" for n in range(2_000))  # 11,999 characters; a word every 6
    await build(settings, [("x", LABEL, LABEL, f'"{value}"@en')])
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        rows, stored = connection.execute(
            "SELECT count(*), sum(length(normalized) + length(coalesce(normalized_rest, ''))"
            " + length(value) + length(coalesce(value_rest, ''))) FROM search_value WHERE word = 1"
        ).fetchone()
    assert rows == len(range(6, MAX_QUERY_CHARS, 6))
    assert stored <= rows * (MAX_QUERY_CHARS + KEY_CHARS)  # unbounded, about 18 M characters
    assert [hit.word_start for hit in find(settings, "w0100 w0101").hits] == [600]
    assert find(settings, "w0500").hits == ()  # at 3,000, past the bound


async def test_long_word_match(data_dir: Path) -> None:
    """Check that queries longer than `KEY_CHARS` match word rows, and that a hit has the whole value.

    The value's word rows share their first `KEY_CHARS` characters of key from many word starts on, and each is kept.
    """
    settings = make_settings()
    repeated = "x-" * 300 + "end"
    await build(settings, [("rep", LABEL, LABEL, f'"{repeated}"@en'), ("pre", LABEL, LABEL, f'"pre {"y" * 300}"@en')])
    assert [(hit.value, hit.word_start) for hit in find(settings, "x-" * 140 + "end").hits] == [(repeated, 320)]
    assert [(hit.value, hit.word_start) for hit in find(settings, "y" * 290).hits] == [(f"pre {'y' * 300}", 4)]


async def test_word_paging(data_dir: Path) -> None:
    """Check that paging runs on from whole-value matches into word matches, and `more` says when it ends."""
    settings = make_settings()
    whole = [(f"w{n}", LABEL, LABEL, f'"cel{n}"@en') for n in range(3)]
    words = [(f"x{n}", LABEL, LABEL, f'"a cel{n}"@en') for n in range(3)]
    await build(settings, whole + words)
    pages = [find(settings, "cel", limit=2, offset=offset) for offset in (0, 2, 4)]
    assert [[hit.value for hit in page.hits] for page in pages] == [
        ["cel0", "cel1"],
        ["cel2", "a cel0"],
        ["a cel1", "a cel2"],
    ]
    assert [page.more for page in pages] == [True, True, False]


async def test_word_filters(data_dir: Path) -> None:
    """Check that the property, type and entailment filters choose word lanes as they do whole-value ones."""
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"]})
    values = [
        ("label", LABEL, LABEL, '"a cell"@en'),
        ("pref", PREF_LABEL, PREF_LABEL, '"b cell"@en'),
        ("entailed", LABEL, SUB, '"c cell"@en'),
        ("prop", LABEL, LABEL, '"d cell"@en'),
    ]
    kinds = [("label", "Class"), ("pref", "Class"), ("entailed", "Class"), ("prop", "AnnotationProperty")]
    await build(settings, values, kinds)
    assert found(settings, "cell") == ["label", "prop", "entailed", "pref"]
    assert found(settings, "cell", properties=frozenset({f"{SKOS}prefLabel"})) == ["pref"]
    names = frozenset({RDFS_LABEL, f"{SKOS}prefLabel"})
    assert found(settings, "cell", properties=names, entailed=False) == ["label", "prop", "pref"]
    assert found(settings, "cell", types=frozenset({EntityType.ANNOTATION_PROPERTY})) == ["prop"]


async def test_word_rows_one_per_language_rank(data_dir: Path) -> None:
    """Check that a value in two languages that rank alike gets one word row, as it gets one whole-value row."""
    settings = make_settings({"LANGUAGE_RANKING": ["en"]})
    await build(settings, [("x", LABEL, LABEL, '"T-cell"@de'), ("x", LABEL, LABEL, '"T-cell"@fr')])
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        rows = connection.execute("SELECT word, language FROM search_value ORDER BY word").fetchall()
    assert rows == [(0, "de"), (1, "de")]


async def test_exact_match_first(data_dir: Path) -> None:
    """Check that an exact match ranks first, even under a later name property and a worse language (rule 1)."""
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"]})
    await build(settings, [("prefix", LABEL, LABEL, '"bones"@en'), ("exact", PREF_LABEL, PREF_LABEL, '"Bone"@de')])
    results = find(settings, "bone")
    assert [(hit.iri, hit.exact) for hit in results.hits] == [(f"{EX}exact", True), (f"{EX}prefix", False)]


async def test_property_position(data_dir: Path) -> None:
    """Check that a value of an earlier name property ranks first, even if it's longer (rule 3)."""
    settings = make_settings({"NAME_PROPERTIES": ["skos:prefLabel", "rdfs:label"]})
    await build(settings, [("label", LABEL, LABEL, '"cat"@en'), ("pref", PREF_LABEL, PREF_LABEL, '"catalogue"@en')])
    assert found(settings, "ca") == ["pref", "label"]


async def test_language_position(data_dir: Path) -> None:
    """Check that values rank by language: listed first, then unlisted, then untagged (rule 4, O-5)."""
    settings = make_settings({"LANGUAGE_RANKING": ["fr", "en"]})
    values = [
        ("untagged", LABEL, LABEL, '"do"'),
        ("unlisted", LABEL, LABEL, '"dog"@de'),
        ("en", LABEL, LABEL, '"dogs"@en-GB'),  # falls back to en
        ("fr", LABEL, LABEL, '"doggies"@fr'),
    ]
    await build(settings, values)
    assert found(settings, "d") == ["fr", "en", "unlisted", "untagged"]
    assert [hit.language for hit in find(settings, "d").hits] == ["fr", "en-gb", "de", None]


async def test_unlisted_languages_tie(data_dir: Path) -> None:
    """Check that unlisted languages rank alike, so length decides between them."""
    settings = make_settings({"LANGUAGE_RANKING": ["en"]})
    await build(settings, [("de", LABEL, LABEL, '"hunde"@de'), ("it", LABEL, LABEL, '"hu"@it')])
    assert found(settings, "h") == ["it", "de"]


async def test_direct_first(data_dir: Path) -> None:
    """Check that a direct value ranks before one entailed through a sub-property, even if it's longer."""
    settings = make_settings()
    await build(settings, [("entailed", LABEL, SUB, '"fish"@en'), ("direct", LABEL, LABEL, '"fishes"@en')])
    assert found(settings, "fi") == ["direct", "entailed"]


async def test_shorter_first(data_dir: Path) -> None:
    """Check that a shorter value ranks first (rule 6), by the normalized value's length."""
    settings = make_settings()
    await build(settings, [("longer", LABEL, LABEL, '"abcd"@en'), ("shorter", LABEL, LABEL, '"abc"@en')])
    assert found(settings, "ab") == ["shorter", "longer"]


async def test_alphabetical(data_dir: Path) -> None:
    """Check that values of a length rank by normalized value, then by value (rule 7), across entity types."""
    settings = make_settings()
    values = [
        ("anu", LABEL, LABEL, '"anu"@en'),
        ("lower", LABEL, LABEL, '"ant"@en'),
        ("upper", LABEL, LABEL, '"Ant"@en'),
        ("accent", LABEL, LABEL, '"Âns"@en'),
        ("property", LABEL, LABEL, '"anz"@en'),
    ]
    declared = [(name, "Class") for name in ("anu", "lower", "upper", "accent")] + [("property", "ObjectProperty")]
    await build(settings, values, declared)
    assert found(settings, "an") == ["accent", "upper", "lower", "anu", "property"]


async def test_alphabetical_across_lanes(data_dir: Path) -> None:
    """Check that equal normalized values rank by value across lanes, not by their lanes' order."""
    settings = make_settings()
    values = [("lower", LABEL, LABEL, '"ant"@en'), ("upper", LABEL, LABEL, '"Ant"@en')]
    await build(settings, values, [("lower", "Class"), ("upper", "ObjectProperty")])
    assert found(settings, "an") == ["upper", "lower"]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([("label", LABEL, LABEL, '"cat"@de'), ("pref", PREF_LABEL, PREF_LABEL, '"ca"@en')], ["label", "pref"]),
        ([("direct", LABEL, LABEL, '"cat"@de'), ("entailed", LABEL, SUB, '"ca"@en')], ["entailed", "direct"]),
        ([("pref", PREF_LABEL, PREF_LABEL, '"ca"@en'), ("entailed", LABEL, SUB, '"cat"@en')], ["entailed", "pref"]),
    ],
    ids=["property before language", "language before direct", "property before direct"],
)
async def test_rule_order(data_dir: Path, values: list[Value], expected: list[str]) -> None:
    """Check that the rules after exact match apply in order: property, then language, then direct (rules 3-5)."""
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"], "LANGUAGE_RANKING": ["en"]})
    await build(settings, values)
    assert found(settings, "c") == expected


async def test_exact_matches_in_tier_order(data_dir: Path) -> None:
    """Check that exact matches rank among themselves by the later rules, here the property's position."""
    settings = make_settings({"NAME_PROPERTIES": ["skos:prefLabel", "rdfs:label"]})
    await build(settings, [("label", LABEL, LABEL, '"bone"@en'), ("pref", PREF_LABEL, PREF_LABEL, '"Bone"@en')])
    assert found(settings, "bone") == ["pref", "label"]


async def test_best_value_found_later(data_dir: Path) -> None:
    """Check that an IRI's best value is its exact match, even under a later property than a prefix match."""
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"]})
    await build(settings, [("x", LABEL, LABEL, '"bones"@en'), ("x", PREF_LABEL, PREF_LABEL, '"bone"@en')])
    assert [(hit.value, hit.exact) for hit in find(settings, "bone").hits] == [("bone", True)]


@pytest.mark.parametrize(
    ("ranking", "tags"), [(["en"], ("en-GB", "en-US")), (["en"], ("de", "fr"))], ids=["fallback", "unlisted"]
)
async def test_same_value_languages_alike(data_dir: Path, ranking: list[str], tags: tuple[str, str]) -> None:
    """Check that one value in two languages that rank alike is indexed once, under the first tag."""
    settings = make_settings({"LANGUAGE_RANKING": ranking})
    await build(settings, [("x", LABEL, LABEL, f'"Bone"@{tag}') for tag in tags])
    assert [(hit.value, hit.language) for hit in find(settings, "bone").hits] == [("Bone", tags[0].lower())]


async def test_long_values(data_dir: Path) -> None:
    """Check values longer than the key: found by prefix, and by a query longer than the key, exactly or not."""
    settings = make_settings()
    long = "a" * KEY_CHARS
    values = [
        ("x", LABEL, LABEL, f'"{long}x"@en'),
        ("xy", LABEL, LABEL, f'"{long}xy"@en'),
        ("b", LABEL, LABEL, '"ab"@en'),
    ]
    await build(settings, values)
    assert [length for _, length, *_ in indexed(settings)] == [2, KEY_CHARS, KEY_CHARS]
    assert found(settings, "a") == ["b", "x", "xy"]
    assert [(hit.iri.removeprefix(EX), hit.exact) for hit in find(settings, f"{long}x").hits] == [
        ("x", True),
        ("xy", False),
    ]
    assert found(settings, f"{long}xy") == ["xy"]
    assert found(settings, f"{long}z") == []
    assert [hit.value for hit in find(settings, f"{long}xy").hits] == [f"{long}xy"]


async def test_long_values_bound_the_walk(data_dir: Path) -> None:
    """Check that a value far longer than the key doesn't make a query seek more than the key's length."""
    settings = make_settings()
    await build(settings, [("long", LABEL, LABEL, f'"b{"x" * 10_000}"@en'), ("short", LABEL, LABEL, '"ab"@en')])
    assert found(settings, "a") == ["short"]
    assert seeks(settings, "a") <= KEY_CHARS


async def test_long_word_values_bound_the_walk(data_dir: Path) -> None:
    """Check that a long value with word starts makes a query seek at most `KEY_CHARS` lengths a lane, word ones too."""
    settings = make_settings()
    await build(settings, [("long", LABEL, LABEL, f'"b x{"x" * 10_000}"@en'), ("short", LABEL, LABEL, '"ab"@en')])
    assert found(settings, "a") == ["short"]
    assert seeks(settings, "a") <= 2 * KEY_CHARS  # a whole-value lane and a word lane


async def test_nul_counted(data_dir: Path) -> None:
    """Check that a value's length counts the characters after a NUL, which SQLite's length() wouldn't."""
    settings = make_settings()
    await build(settings, [("nul", LABEL, LABEL, '"ab\\u0000cd"@en'), ("abz", LABEL, LABEL, '"abz"@en')])
    assert [(hit.iri.removeprefix(EX), hit.exact) for hit in find(settings, "ab").hits] == [
        ("abz", False),
        ("nul", False),
    ]
    assert found(settings, "ab\x00c") == ["nul"]


@pytest.mark.parametrize(
    ("value", "query"),
    [("École", "ecole"), ("ecole", "ÉCOLE"), ("STRASSE", "straße"), ("ﬁsh", "fi")],
    ids=["accent in value", "accent in query", "case folding", "compatibility"],
)
async def test_case_and_accents(data_dir: Path, value: str, query: str) -> None:
    """Check that matching ignores case and accents (U-11)."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, f'"{value}"@en')])
    assert [hit.value for hit in find(settings, query).hits] == [value]


async def test_matches_start_of_value(data_dir: Path) -> None:
    """Check that a query matches the start of a whole value or of a word, and that leading whitespace is ignored."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, '"red blood cell"@en'), ("y", LABEL, LABEL, '" \\nHomo sapiens"@en')])
    assert found(settings, "lood") == []
    assert [(hit.value, hit.exact, hit.word_start) for hit in find(settings, "blood").hits] == [
        ("red blood cell", False, 4)
    ]
    assert found(settings, "  red b") == ["x"]
    assert found(settings, "red blood cells") == []
    assert [(hit.value, hit.exact) for hit in find(settings, " homo sapiens").hits] == [(" \nHomo sapiens", True)]


async def test_nothing_to_find(data_dir: Path) -> None:
    """Check that a blank query finds nothing, and that a value that normalizes to nothing isn't indexed.

    Such a value (only whitespace, or combining marks) matches no query, and would give its lane a longest value of 0.
    """
    settings = make_settings()
    values = [("x", LABEL, LABEL, '"  "@en'), ("y", LABEL, LABEL, '"y"@en'), ("z", LABEL, SUB, '"\u0301"@en')]
    await build(settings, values)
    assert [name for name, *_ in indexed(settings)] == ["y"]
    assert find(settings, "") == SearchResults((), more=False)
    assert find(settings, " \t") == SearchResults((), more=False)
    assert found(settings, "y") == ["y"]


async def test_grouped_per_iri(data_dir: Path) -> None:
    """Check that an IRI is one hit with its best value, and that a punned IRI is one hit listing its types."""
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"]})
    values = [
        ("x", PREF_LABEL, PREF_LABEL, '"tree"@en'),
        ("x", LABEL, LABEL, '"treelike"@en'),
        ("x", LABEL, LABEL, '"trees"@en'),
        ("p", LABEL, LABEL, '"trunk"@en'),
    ]
    await build(settings, values, [("x", "Class"), ("p", "Class"), ("p", "AnnotationProperty")])
    results = find(settings, "tr")
    assert [(hit.iri, hit.value, hit.property, hit.types) for hit in results.hits] == [
        (f"{EX}x", "trees", RDFS_LABEL, (EntityType.CLASS,)),
        (f"{EX}p", "trunk", RDFS_LABEL, (EntityType.CLASS, EntityType.ANNOTATION_PROPERTY)),
    ]
    assert results.more is False
    assert [hit.types for hit in find(settings, "tr", types=frozenset({EntityType.ANNOTATION_PROPERTY})).hits] == [
        (EntityType.ANNOTATION_PROPERTY,)
    ]


async def test_filters(data_dir: Path) -> None:
    """Check the filters by entity type, name property, and direct values only (U-10)."""
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"]})
    values = [
        ("class", LABEL, LABEL, '"ka"@en'),
        ("property", LABEL, LABEL, '"kb"@en'),
        ("pref", PREF_LABEL, PREF_LABEL, '"kc"@en'),
        ("entailed", LABEL, SUB, '"kd"@en'),
    ]
    declared = [("class", "Class"), ("property", "DatatypeProperty"), ("pref", "Class"), ("entailed", "Class")]
    await build(settings, values, declared)
    assert found(settings, "k") == ["class", "property", "entailed", "pref"]
    assert found(settings, "k", types=frozenset({EntityType.DATA_PROPERTY})) == ["property"]
    assert found(settings, "k", properties=frozenset({f"{SKOS}prefLabel"})) == ["pref"]
    names = frozenset({RDFS_LABEL, f"{SKOS}prefLabel"})
    assert found(settings, "k", properties=names, entailed=False) == ["class", "property", "pref"]
    assert found(settings, "k", types=frozenset({EntityType.CLASS}), properties=names, entailed=False) == [
        "class",
        "pref",
    ]
    assert found(settings, "k", types=frozenset({EntityType.DATA_PROPERTY}), properties=frozenset({RDFS_LABEL})) == [
        "property"
    ]
    assert found(settings, "k", types=frozenset()) == []
    assert found(settings, "k", properties=frozenset()) == []


async def test_paging(data_dir: Path) -> None:
    """Check that the offset and limit page through the results, and that `more` says whether any follow."""
    settings = make_settings()
    await build(settings, [(f"e{n}", LABEL, LABEL, f'"m{n}"@en') for n in range(5)])
    assert find(settings, "m", limit=2) == find(settings, "m", limit=2, offset=0)
    pages = [find(settings, "m", limit=2, offset=offset) for offset in (0, 2, 4)]
    assert [[hit.value for hit in page.hits] for page in pages] == [["m0", "m1"], ["m2", "m3"], ["m4"]]
    assert [page.more for page in pages] == [True, True, False]
    assert find(settings, "m", limit=1, offset=4) == find(settings, "m", limit=2, offset=4)  # ends at the last
    assert find(settings, "m", limit=1, offset=4).more is False
    assert find(settings, "m", offset=5) == SearchResults((), more=False)


async def test_count(data_dir: Path) -> None:
    """Check that `count_to` counts the results up to it, past the page, and that a query without it counts none."""
    settings = make_settings()
    await build(settings, [(f"e{n}", LABEL, LABEL, f'"m{n}"@en') for n in range(5)])
    assert find(settings, "m", limit=1).count is None
    assert [find(settings, "m", limit=1, count_to=to).count for to in (3, 5, 6)] == [3, 5, 5]
    assert find(settings, "m", limit=2, offset=4, count_to=6).count == 5
    counted = find(settings, "m", limit=1, count_to=3)
    assert ([hit.value for hit in counted.hits], counted.more) == (["m0"], True)  # the page is the same
    under_page = find(settings, "m", limit=4, count_to=2)  # the page, and one more, are still read
    assert (len(under_page.hits), under_page.more, under_page.count) == (4, True, 2)
    assert find(settings, "q", count_to=3).count == 0
    assert find(settings, " ", count_to=3) == SearchResults((), more=False, count=0)


async def test_paging_across_exact_matches(data_dir: Path) -> None:
    """Check paging from the exact matches into the prefix matches.

    Exact matches enough for the page, and one more, end the search before the prefix matches.
    """
    settings = make_settings()
    values = [("lower", LABEL, LABEL, '"m"@en'), ("upper", LABEL, LABEL, '"M"@en'), ("prefix", LABEL, LABEL, '"mm"@en')]
    await build(settings, values)
    first, second = (find(settings, "m", limit=2, offset=offset) for offset in (0, 2))
    assert [(hit.value, hit.exact) for hit in first.hits] == [("M", True), ("m", True)]
    assert first.more is True
    assert [(hit.value, hit.exact) for hit in second.hits] == [("mm", False)]
    assert second.more is False
    assert seeks(settings, "m", limit=1) < seeks(settings, "m", limit=2)


def test_search_hook_after_values() -> None:
    """Check that the search hook runs after the annotation values hook, whose `annotation_value` it reads."""
    assert HOOKS.index(search_hook) > HOOKS.index(annotation_values) > HOOKS.index(entities)


async def test_many_lengths(data_dir: Path) -> None:
    """Check that the search reaches long values past many lengths with no match, and stops once it has enough."""
    settings = make_settings()
    await build(settings, [("long", LABEL, LABEL, f'"q{"x" * 200}"@en'), ("short", LABEL, LABEL, '"qq"@en')])
    assert found(settings, "q") == ["short", "long"]
    assert found(settings, "q", limit=1) == ["short"]


async def test_backend(data_dir: Path) -> None:
    """Check that `SqliteSearch` reads the generation's derived database in the thread pool."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, '"apple"@en')])
    reader = DerivedReader(settings.data_dir, build_keys(settings, HOOKS_USED))
    try:
        results = await SqliteSearch(reader).search(1, SearchQuery("APP"))
    finally:
        reader.close()
    assert [hit.value for hit in results.hits] == ["apple"]


async def test_backend_reads_fixed_once(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that `SqliteSearch` reads what every query reads alike once per generation, for queries and properties."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, '"apple"@en')])
    reads = []
    read = search_module._Fixed.read

    def counted(connection: sqlite3.Connection) -> search_module._Fixed:
        reads.append(1)
        return read(connection)

    monkeypatch.setattr(search_module._Fixed, "read", counted)
    reader = DerivedReader(settings.data_dir, build_keys(settings, HOOKS_USED))
    backend = SqliteSearch(reader)
    try:
        first = await backend.search(1, SearchQuery("app"))
        second = await backend.search(1, SearchQuery("ap"))
        properties = await backend.properties(1, [RDFS_LABEL])
    finally:
        reader.close()
    assert len(reads) == 1
    assert [hit.value for hit in (*first.hits, *second.hits)] == ["apple", "apple"]
    assert properties[0].iri == RDFS_LABEL


async def test_blank_query_reads_nothing(data_dir: Path) -> None:
    """Check that a blank query returns before reading the database."""
    settings = make_settings()
    await build(settings, [("x", LABEL, LABEL, '"apple"@en')])
    statements: list[str] = []
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        connection.set_trace_callback(statements.append)
        results = search(connection, SearchQuery("  "))
    assert results == SearchResults((), more=False)
    assert statements == []


class CountingCursor(sqlite3.Cursor):
    """A cursor that counts how many such cursors are open, and the most at once."""

    open = 0
    most = 0

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Count it open."""
        super().__init__(connection)
        CountingCursor.open += 1
        CountingCursor.most = max(CountingCursor.most, CountingCursor.open)

    def close(self) -> None:
        """Count it closed."""
        CountingCursor.open -= 1
        super().close()


class CountingConnection(sqlite3.Connection):
    """A connection whose reads of `search_value` are on `CountingCursor`s."""

    def execute(
        self, sql: str, parameters: "SupportsLenAndGetItem[object] | Mapping[str, object]" = (), /
    ) -> sqlite3.Cursor:
        """Execute, on a counting cursor if it reads `search_value`."""
        cursor = self.cursor(CountingCursor) if "FROM search_value" in sql else self.cursor()
        return cursor.execute(sql, parameters)


async def test_cursors_closed_per_length(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a query that seeks many lengths closes each length's cursors once it's read them (P-42's review)."""
    settings = make_settings()
    values = [(f"c{n}", LABEL, LABEL, f'"q{"x" * (n * 10)}"@en') for n in range(20)]
    await build(settings, values, [(f"c{n}", "Class" if n % 2 else "AnnotationProperty") for n in range(20)])
    monkeypatch.setattr(CountingCursor, "open", 0)
    monkeypatch.setattr(CountingCursor, "most", 0)
    with closing(connect(settings, 1, HOOKS_USED)) as plain:
        path = plain.execute("PRAGMA database_list").fetchone()[2]
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, factory=CountingConnection)) as connection:
        assert not search(connection, query(settings, "qz")).hits  # seeks each length of both types' lanes
        assert CountingCursor.most == 2  # one tier's lanes, at one length
        assert search(connection, query(settings, "q", limit=3)).hits  # stops part-way through a length
    assert CountingCursor.open == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"limit": 0},
        {"limit": MAX_LIMIT + 1},
        {"offset": -1},
        {"offset": MAX_OFFSET + 1},
        {"count_to": -1},
        {"count_to": MAX_COUNT + 1},
        {"text": "x" * (MAX_QUERY_CHARS + 1)},
        {"text": "a\ud800"},
        {"match": "all"},  # the JSON API's old name for `phrase`
        {"text": " ".join(f"w{n}" for n in range(MAX_CHUNKS + 1)), "match": "any-order"},
    ],
    ids=[
        "no results",
        "too many results",
        "negative offset",
        "offset too deep",
        "negative count",
        "count too high",
        "text too long",
        "lone surrogate",
        "unknown match",
        "too many chunks",
    ],
)
def test_query_checked(fields: dict[str, object]) -> None:
    """Check the bounds of a query's fields, checked when it's made."""
    with pytest.raises(ValidationError):
        TypeAdapter(SearchQuery).validate_python({"text": "x"} | fields)


def test_query_filters_frozen() -> None:
    """Check that a query's filters are frozensets, whatever collection they're given as."""
    fields = {"text": "x", "types": [EntityType.CLASS], "properties": (RDFS_LABEL,)}
    query = TypeAdapter(SearchQuery).validate_python(fields)
    assert (query.types, query.properties) == (frozenset({EntityType.CLASS}), frozenset({RDFS_LABEL}))


XREF = "<http://www.geneontology.org/formats/oboInOwl#hasDbXref>"
XREF_IRI = XREF.strip("<>")


async def build_common(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Build 20 classes, each labelled, 15 with the cross-reference `GC_ID:1` and one with `PMID:1`.

    With `COMMON_MIN` 5, `GC_ID:1` is common: on more than 10% of the 21 entities (with the ontology), and at least 5.
    """
    monkeypatch.setattr(search_module, "COMMON_MIN", 5)
    values = [(f"c{n}", LABEL, LABEL, f'"class {n}"@en') for n in range(20)]
    values += [(f"c{n}", XREF, XREF, '"GC_ID:1"') for n in range(15)]
    values.append(("c19", XREF, XREF, '"PMID:1"'))
    await build(settings, values)


async def test_common_value_counted(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a common value gets no index rows, only its counts by type; a rarer one is indexed (§2.6)."""
    settings = make_settings()
    await build_common(settings, monkeypatch)
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        common = connection.execute(
            "SELECT p.iri, value, type, normalized, entities, deprecated_entities, of_type, deprecated_of_type"
            " FROM common_value JOIN search_property AS p ON p.id = common_value.property"
        ).fetchall()
        rows = connection.execute("SELECT count(*) FROM search_value WHERE value = 'GC_ID:1'").fetchone()[0]
    assert common == [(XREF_IRI, "GC_ID:1", "class", "gc_id:1", 15, 0, 20, 0)]
    assert rows == 0
    assert found(settings, "pmid", properties=frozenset({XREF_IRI})) == ["c19"]


@pytest.mark.parametrize(
    ("text", "filters", "expected"),
    [
        ("gc", {"properties": frozenset({XREF_IRI})}, [("GC_ID:1", False)]),
        ("GC_ID:1", {"properties": frozenset({XREF_IRI})}, [("GC_ID:1", True)]),
        ("id", {"properties": frozenset({XREF_IRI})}, [("GC_ID:1", False)]),  # from a later word
        ("d", {"properties": frozenset({XREF_IRI})}, []),  # not inside a word
        ("gc", {}, []),  # not searched by default
        ("gc", {"properties": frozenset({XREF_IRI}), "types": frozenset({EntityType.OBJECT_PROPERTY})}, []),
        ("gc", {"properties": frozenset({XREF_IRI}), "offset": 10}, []),  # with the first page only
    ],
    ids=["prefix", "exact", "word", "inside", "default", "type", "later page"],
)
async def test_common_value_found(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    filters: Filters,
    expected: list[tuple[str, bool]],
) -> None:
    """Check that a query finds a common value as indexed values match, with its counts, never as hits."""
    settings = make_settings()
    await build_common(settings, monkeypatch)
    results = find(settings, text, **filters)
    assert [(common.value, common.exact) for common in results.common] == expected
    assert all(common.counts == ((EntityType.CLASS, 15, 20),) for common in results.common)
    assert all(hit.value != "GC_ID:1" for hit in results.hits)


async def build_shared(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, classes: int, on: int, common_min: int, languages: int = 1
) -> None:
    """Build labelled classes, `on` of them with the cross-reference `X:1`, in this many languages, and `COMMON_MIN`."""
    monkeypatch.setattr(search_module, "COMMON_MIN", common_min)
    values = [(f"c{n}", LABEL, LABEL, f'"class {n}"@en') for n in range(classes)]
    tags = ["en", "fr", "de"][:languages]
    values += [(f"c{n}", XREF, XREF, f'"X:1"@{tag}') for n in range(on) for tag in tags]
    await build(settings, values)


@pytest.mark.parametrize(
    ("classes", "on", "common_min", "languages", "common"),
    [
        (20, 4, 5, 1, False),  # on fewer than COMMON_MIN
        (20, 5, 5, 1, True),
        (29, 3, 1, 1, False),  # on exactly 10% of the 30 entities, with the ontology
        (29, 4, 1, 1, True),
        (20, 3, 5, 2, False),  # 6 values, but on 3 entities
    ],
    ids=["under the minimum", "at the minimum", "at the share", "over the share", "two languages"],
)
async def test_common_value_threshold(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    classes: int,
    on: int,
    common_min: int,
    languages: int,
    common: bool,
) -> None:
    """Check which values are common: on at least `COMMON_MIN` entities and more than `COMMON_SHARE` of them.

    Entities count, not values: a value in two languages on an entity counts once.
    """
    settings = make_settings()
    await build_shared(settings, monkeypatch, classes, on, common_min, languages)
    results = find(settings, "x:1", properties=frozenset({XREF_IRI}))
    assert [(found.value, found.counts) for found in results.common] == (
        [("X:1", ((EntityType.CLASS, on, classes),))] if common else []
    )
    assert len(results.hits) == (0 if common else on)


async def test_id_in_two_languages_searched_by_default(data_dir: Path) -> None:
    """Check that a property whose values are each on one entity, in two languages, is searched by default.

    Its reuse counts entities, not values (`NAME_REUSE`).
    """
    settings = make_settings()
    ident = f"<{EX}id>"
    await build(settings, [(f"c{n}", ident, ident, f'"ID:{n}"@{tag}') for n in range(3) for tag in ("en", "fr")])
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        defaults = {p.iri: p.by_default for p in search_properties(connection)}
    assert defaults[IRI(f"{EX}id")]
    assert found(settings, "id:1") == ["c1"]


async def test_common_value_types(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check a common value's counts on several types: in `EntityType` order, and only those the filter allows."""
    monkeypatch.setattr(search_module, "COMMON_MIN", 5)
    settings = make_settings()
    kinds = [(f"c{n}", "Class") for n in range(10)] + [(f"p{n}", "AnnotationProperty") for n in range(10)]
    values = [(name, LABEL, LABEL, f'"{name}"@en') for name, _ in kinds]
    values += [(name, XREF, XREF, '"GC"') for name in [*(f"c{n}" for n in range(8)), *(f"p{n}" for n in range(4))]]
    await build(settings, values, kinds)
    xref = frozenset({XREF_IRI})
    both = find(settings, "gc", properties=xref).common
    classes = find(settings, "gc", properties=xref, types=frozenset({EntityType.CLASS})).common
    assert [found.counts for found in both] == [((EntityType.CLASS, 8, 10), (EntityType.ANNOTATION_PROPERTY, 4, 10))]
    assert [found.counts for found in classes] == [((EntityType.CLASS, 8, 10),)]


async def test_common_value_entailed(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a common value is found through a chosen super-property, with entailed values only."""
    monkeypatch.setattr(search_module, "COMMON_MIN", 5)
    settings = make_settings()
    above = f"<{EX}above>"
    values = [(f"c{n}", LABEL, LABEL, f'"class {n}"@en') for n in range(20)]
    values += [(f"c{n}", above, XREF, '"GC"') for n in range(15)]  # XREF, a sub-property of above
    await build(settings, values)
    chosen = frozenset({f"{EX}above"})
    assert [found.value for found in find(settings, "gc", properties=chosen).common] == ["GC"]
    assert find(settings, "gc", properties=chosen, entailed=False).common == ()


async def test_common_exact_first(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an exact common match comes before one from a later word, though it sorts after."""
    monkeypatch.setattr(search_module, "COMMON_MIN", 5)
    settings = make_settings()
    values = [(f"c{n}", LABEL, LABEL, f'"class {n}"@en') for n in range(20)]
    values += [(f"c{n}", XREF, XREF, '"GC"') for n in range(10)]
    values += [(f"c{n}", XREF, XREF, '"AB GC"') for n in range(10, 20)]
    await build(settings, values)
    found = find(settings, "gc", properties=frozenset({XREF_IRI})).common
    assert [(common.value, common.exact) for common in found] == [("GC", True), ("AB GC", False)]


async def test_long_word_match_value(data_dir: Path) -> None:
    """Check that a word match on a long value shows the value it was in, of two that share their first characters."""
    settings = make_settings()
    start = "a" * KEY_CHARS
    other, matched = f"{start} bar foo two", f"{start} foo one"  # sorted so, so the first must be passed over
    await build(settings, [("x", LABEL, LABEL, f'"{other}"@en'), ("x", LABEL, LABEL, f'"{matched}"@en')])
    hits = find(settings, "foo o").hits
    assert [(hit.value, hit.word_start) for hit in hits] == [(matched, KEY_CHARS + 1)]


async def test_entailed_lane_better_place(data_dir: Path) -> None:
    """Check that a default property also reached as a name property's sub-property takes the better place.

    Its own place, by its IRI, is after the synonym's; under `rdfs:label`, before it.
    """
    settings = make_settings()
    sub = "<http://zz.example/sub>"
    synonym = "<http://www.geneontology.org/formats/oboInOwl#hasExactSynonym>"
    await build(settings, [("a", synonym, synonym, '"fooa"'), ("b", LABEL, sub, '"foob"')])
    assert found(settings, "foo") == ["b", "a"]


def test_property_labels() -> None:
    """Check a property's label: its display name, else its entity's CURIE, else its own if undeclared, else its IRI.

    And that a property's count of its sub-properties' values is transitive, as `sub_property` is, and leaves out
    prose ones', which a search of it doesn't reach.
    """
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(SCHEMA)
        connection.executemany(
            "INSERT INTO entity (iri, type, path, display_name, curie) VALUES (?, 'annotation_property', '', ?, ?)",
            [(f"{EX}named", "a name", "ex:named"), (f"{EX}a/sub", None, "chosen:sub")],
        )
        rows = [
            (1, "http://www.w3.org/2002/07/owl#versionInfo", 1, "owl:versionInfo"),
            (2, f"{EX}named", 0, None),
            (3, f"{EX}a/sub", 5, None),
            (4, f"{EX}a/subsub", 7, "exa:subsub"),
            (5, "urn:x", 2, None),
        ]
        connection.executemany("INSERT INTO search_property VALUES (?, ?, 0, 0, ?, ?)", rows)
        connection.execute("INSERT INTO search_property VALUES (6, ?, 1, 0, 9, NULL)", (f"{EX}note",))  # prose
        connection.executemany("INSERT INTO sub_property VALUES (?, ?)", [(2, 3), (2, 4), (3, 4), (2, 6)])
        found = {p.iri: (p.label, p.sub_values) for p in search_properties(connection)}
    assert found == {
        "http://www.w3.org/2002/07/owl#versionInfo": ("owl:versionInfo", 0),
        f"{EX}named": ("a name", 12),
        f"{EX}a/sub": ("chosen:sub", 7),  # the entity's, as the names hook chose it
        f"{EX}a/subsub": ("exa:subsub", 0),
        "urn:x": ("urn:x", 0),
        f"{EX}note": (f"{EX}note", 0),
    }


GO = "http://purl.obolibrary.org/obo/GO_"


async def build_ids(
    settings: Settings,
    entities: Sequence[tuple[str, str]],
    labels: Sequence[tuple[str, str]] = (),
    prefixes: dict[str, str] | None = None,
    deprecated: Sequence[str] = (),
) -> None:
    """Build generation 1's derived database from entities, as (IRI, OWL type), and their labels, as (IRI, literal).

    The ontology declares the prefixes given. `rdfs:label` is used, so it's an entity too, its CURIE by the built-in
    `rdfs` prefix (P-51). `deprecated` gives the deprecated IRIs.
    """
    context = job(settings, 1)
    context.prefixes = prefixes or {}
    names = name_result(*((iri, LABEL, LABEL, literal) for iri, literal in labels))
    values = values_result(*((iri, LABEL, literal) for iri, literal in labels))
    bodies = (deprecated_result(*deprecated), names, NAMING_RESULT, values, sub_result())
    found = entities_results(entity_result(*entities), predicates=[RDFS_LABEL])
    async with fuseki(ONTOLOGY_RESULT, *found, *bodies) as http:
        await pre_caching_stage(context, http, hooks=HOOKS_USED)


def id_hits(settings: Settings, text: str, **filters: Unpack[Filters]) -> list[tuple[str, str, SearchMatchedBy, bool]]:
    """Return a query's hits as (IRI, value, what it matched by, whether exactly)."""
    return [(hit.iri, hit.value, hit.by, hit.exact) for hit in find(settings, text, **filters).hits]


async def build_hearts(settings: Settings) -> None:
    """Build a heart, its wall, and two entities with labels that are, or start with, the heart's CURIE."""
    entities = [(f"{EX}{name}", "Class") for name in ("heart", "heartwall", "notes", "named")]
    labels = [
        (f"{EX}heart", '"Heart"@en'),
        (f"{EX}heartwall", '"Heart wall"@en'),
        (f"{EX}notes", '"ex:heart notes"@en'),
        (f"{EX}named", '"ex:heart"@en'),
    ]
    await build_ids(settings, entities, labels, {"ex": EX})


async def test_curie_found_first(data_dir: Path) -> None:
    """Check that a CURIE with the ontology's prefix finds its entity first, then exact values, then CURIEs it starts.

    Then values it starts (U-21). A match by CURIE has no property, and its value is the CURIE.
    """
    settings = make_settings()
    await build_hearts(settings)
    assert id_hits(settings, "ex:heart") == [
        (f"{EX}heart", "ex:heart", SearchMatchedBy.CURIE, True),
        (f"{EX}named", "ex:heart", SearchMatchedBy.VALUE, True),
        (f"{EX}heartwall", "ex:heartwall", SearchMatchedBy.CURIE, False),
        (f"{EX}notes", "ex:heart notes", SearchMatchedBy.VALUE, False),
    ]
    [hit, *_] = find(settings, "ex:heart").hits
    assert (hit.property, hit.language, hit.word_start, hit.types) == (None, None, 0, (EntityType.CLASS,))
    assert id_hits(settings, "ex:heart", match="exact") == id_hits(settings, "ex:heart")[:2]


async def test_iri_found_first(data_dir: Path) -> None:
    """Check that an entity's IRI finds it first, whitespace around it ignored; and that an IRI isn't a CURIE."""
    settings = make_settings()
    await build_hearts(settings)
    assert id_hits(settings, f" {EX}heart\n") == [(f"{EX}heart", f"{EX}heart", SearchMatchedBy.IRI, True)]
    assert id_hits(settings, f"{EX}heart", match="exact") == [(f"{EX}heart", f"{EX}heart", SearchMatchedBy.IRI, True)]
    assert id_hits(settings, f"{EX}hea") == []  # IRIs don't complete
    assert id_hits(settings, f"{EX}nothing") == []


async def test_curie_prefixes(data_dir: Path) -> None:
    """Check CURIEs under a built-in prefix, under `EXTRA_PREFIXES`, and under another prefix for the same IRI."""
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    entities = [(f"{GO}0008150", "Class"), (f"{GO}0008152", "Class")]
    await build_ids(settings, entities, [(f"{GO}0008150", '"biological_process"'), (f"{GO}0008152", '"metabolism"')])
    assert id_hits(settings, "rdfs:label") == [(RDFS_LABEL, "rdfs:label", SearchMatchedBy.CURIE, True)]
    assert id_hits(settings, "GO:0008150") == [(f"{GO}0008150", "GO:0008150", SearchMatchedBy.CURIE, True)]
    # The built-in obo prefix expands to the same IRI, though its pages show GO's CURIE.
    assert id_hits(settings, "obo:GO_0008150") == [(f"{GO}0008150", "obo:GO_0008150", SearchMatchedBy.CURIE, True)]


async def test_partial_curie_completes(data_dir: Path) -> None:
    """Check that the start of a CURIE finds the entities whose CURIEs start with it, by CURIE, not those of others."""
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    entities = [(f"{GO}0008152", "Class"), (f"{GO}0008150", "ObjectProperty"), (f"{GO}0009000", "Class")]
    await build_ids(settings, entities, [(f"{GO}0008150", '"biological_process"')])
    assert id_hits(settings, "GO:0008") == [
        (f"{GO}0008150", "GO:0008150", SearchMatchedBy.CURIE, False),
        (f"{GO}0008152", "GO:0008152", SearchMatchedBy.CURIE, False),
    ]
    assert id_hits(settings, "GO:0008", types=frozenset({EntityType.CLASS})) == [
        (f"{GO}0008152", "GO:0008152", SearchMatchedBy.CURIE, False)
    ]
    assert id_hits(settings, "GO:0008", match="exact") == []
    assert id_hits(settings, "rdfs:lab") == [(RDFS_LABEL, "rdfs:label", SearchMatchedBy.CURIE, False)]
    assert [hit[0] for hit in id_hits(settings, "GO:")] == [f"{GO}0008150", f"{GO}0008152", f"{GO}0009000"]
    assert id_hits(settings, "obo:GO_0008") == []  # pages show these CURIEs with GO, not obo
    paged = find(settings, "GO:", limit=1, offset=1, count_to=10)
    assert ([hit.iri for hit in paged.hits], paged.more, paged.count) == ([f"{GO}0008152"], True, 3)


@pytest.mark.parametrize(
    ("text", "value", "exact"),
    [("go:0008150", "GO:0008150", True), ("Go:0008", "GO:0008150", False), ("RDFS:label", "rdfs:label", True)],
)
async def test_prefix_case_ignored_if_unambiguous(data_dir: Path, text: str, value: str, exact: bool) -> None:
    """Check that a prefix typed in another case is taken if only one prefix matches it, case ignored."""
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    await build_ids(settings, [(f"{GO}0008150", "Class")], [(f"{GO}0008150", '"biological_process"')])
    assert [(hit.value, hit.by, hit.exact) for hit in find(settings, text).hits] == [
        (value, SearchMatchedBy.CURIE, exact)
    ]


async def test_ambiguous_prefix_case_not_matched(data_dir: Path) -> None:
    """Check that a prefix that matches several prefixes, case ignored, matches none, and the rest's case counts."""
    settings = make_settings({"EXTRA_PREFIXES": {"Ex": f"{EX}other/"}})
    await build_hearts(settings)
    assert id_hits(settings, "ex:heart")[0] == (f"{EX}heart", "ex:heart", SearchMatchedBy.CURIE, True)
    assert [by for _, _, by, _ in id_hits(settings, "EX:heart")] == [SearchMatchedBy.VALUE, SearchMatchedBy.VALUE]
    assert [by for _, _, by, _ in id_hits(settings, "ex:HEART")] == [SearchMatchedBy.VALUE, SearchMatchedBy.VALUE]


async def test_punned_iri_one_hit(data_dir: Path) -> None:
    """Check that a punned IRI's CURIE finds one hit listing its types that the filter allows, and the filter."""
    settings = make_settings()
    entities = [(f"{EX}pun", "Class"), (f"{EX}pun", "AnnotationProperty"), (f"{EX}punch", "Class")]
    await build_ids(settings, entities, prefixes={"ex": EX})
    [hit, completion] = find(settings, "ex:pun").hits
    assert (hit.iri, hit.by, hit.exact, hit.types) == (
        f"{EX}pun",
        SearchMatchedBy.CURIE,
        True,
        (EntityType.CLASS, EntityType.ANNOTATION_PROPERTY),
    )
    assert (completion.iri, completion.exact) == (f"{EX}punch", False)
    [only] = find(settings, "ex:pun", types=frozenset({EntityType.ANNOTATION_PROPERTY})).hits
    assert (only.iri, only.types) == (f"{EX}pun", (EntityType.ANNOTATION_PROPERTY,))
    assert find(settings, f"{EX}pun", types=frozenset({EntityType.DATA_PROPERTY})).hits == ()


@pytest.mark.parametrize("text", ["zz:heart", "ex heart", "zz", "http://example.org/"])
async def test_not_a_curie(data_dir: Path, text: str) -> None:
    """Check that text that isn't an entity's CURIE or IRI, nor starts a CURIE or its local part, finds only values."""
    settings = make_settings()
    await build_hearts(settings)
    assert all(by is SearchMatchedBy.VALUE for _, _, by, _ in id_hits(settings, text))


async def build_go(settings: Settings) -> None:
    """Build two GO classes, one labeled, and a class whose label starts with the prefix's letters."""
    entities = [(f"{GO}0008150", "Class"), (f"{GO}0009000", "Class"), (f"{EX}golgi", "Class")]
    labels = [(f"{GO}0008150", '"biological_process"'), (f"{EX}golgi", '"Golgi apparatus"')]
    await build_ids(settings, entities, labels)


@pytest.mark.parametrize("text", ["G", "go", "GO", "Go"])
async def test_prefix_start_completes(data_dir: Path, text: str) -> None:
    """Check that text without a colon that starts a prefix's name completes its CURIEs, after every value.

    A prefix that starts with the text only with case ignored is taken, as it's the only one of its name.
    """
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    await build_go(settings)
    assert id_hits(settings, text) == [
        (f"{EX}golgi", "Golgi apparatus", SearchMatchedBy.VALUE, False),
        (f"{GO}0008150", "GO:0008150", SearchMatchedBy.CURIE, False),
        (f"{GO}0009000", "GO:0009000", SearchMatchedBy.CURIE, False),
    ]
    assert id_hits(settings, text, match="exact") == []
    [*_, hit] = find(settings, text).hits
    assert (hit.word_start, hit.property) == (0, None)


@pytest.mark.parametrize("text", ["r", "rdf", "rdfs", "RDFS", "Rdf"])
async def test_built_in_prefix_start_completes(data_dir: Path, text: str) -> None:
    """Check that the start of a built-in prefix's name completes its CURIEs: `rdf` completes `rdfs:` ones too."""
    settings = make_settings()
    await build_ids(settings, [(f"{EX}heart", "Class")])
    assert id_hits(settings, text) == [(RDFS_LABEL, "rdfs:label", SearchMatchedBy.CURIE, False)]


async def test_prefix_start_case_ambiguous(data_dir: Path) -> None:
    """Check that a prefix the text starts only case ignored isn't taken if another differs from it only in case."""
    settings = make_settings({"EXTRA_PREFIXES": {"Ex": "http://other.org/"}})
    await build_ids(settings, [(f"{EX}heart", "Class"), ("http://other.org/lung", "Class")], prefixes={"ex": EX})
    classes = frozenset({EntityType.CLASS})
    assert [value for _, value, _, _ in id_hits(settings, "e", types=classes)] == ["ex:heart"]
    assert [value for _, value, _, _ in id_hits(settings, "E", types=classes)] == ["Ex:lung"]
    assert id_hits(settings, "EX") == []


def curie_seeks(settings: Settings, text: str) -> int:
    """Return how many seeks of `entity_type_curie` a query makes."""
    statements: list[str] = []
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        connection.set_trace_callback(statements.append)
        search(connection, query(settings, text))
    return sum("FROM entity WHERE type = " in statement and "curie >=" in statement for statement in statements)


async def test_prefix_start_checked_first(data_dir: Path) -> None:
    """Check that text that starts no prefix's name seeks no CURIEs, and that text that does seeks each such prefix."""
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    await build_go(settings)
    assert curie_seeks(settings, "zz") == 0
    assert curie_seeks(settings, "rdf") == 2 * len(EntityType)  # rdf: and rdfs:


@pytest.mark.parametrize(
    ("text", "value"),
    [("0008", "GO:0008150"), ("0008150", "GO:0008150"), ("lab", "rdfs:label"), ("LABEL", "rdfs:label")],
)
async def test_local_part_matches(data_dir: Path, text: str, value: str) -> None:
    """Check that the start of a CURIE's local part finds it, normalized as values are, as a later word."""
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    await build_go(settings)
    [hit] = find(settings, text).hits
    assert (hit.value, hit.by, hit.exact, hit.property) == (value, SearchMatchedBy.CURIE, False, None)
    assert hit.word_start == len(value.partition(":")[0]) + 1
    assert find(settings, text, match="exact").hits == ()


async def test_local_part_type_filter(data_dir: Path) -> None:
    """Check that a local part matches only entities of the types the query allows, by local part, then entity."""
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    entities = [(f"{GO}0008152", "Class"), (f"{GO}0008150", "ObjectProperty"), (f"{GO}0009000", "Class")]
    await build_ids(settings, entities)
    assert [value for _, value, _, _ in id_hits(settings, "000")] == ["GO:0008150", "GO:0008152", "GO:0009000"]
    classes = frozenset({EntityType.CLASS})
    assert [value for _, value, _, _ in id_hits(settings, "000", types=classes)] == ["GO:0008152", "GO:0009000"]


async def test_curie_matches_rank_after_values(data_dir: Path) -> None:
    """Check the order: whole values, later words, CURIEs whose local part starts with the text, then whose prefix does.

    An entity found by a value isn't listed again by its CURIE.
    """
    settings = make_settings()
    entities = [(f"{EX}{name}", "Class") for name in ("heart", "exam", "notes", "extra")]
    labels = [(f"{EX}exam", '"Exam"'), (f"{EX}notes", '"notes on ex"'), (f"{EX}extra", '"Additional"')]
    await build_ids(settings, entities, labels, {"ex": EX})
    assert id_hits(settings, "ex", types=frozenset({EntityType.CLASS})) == [
        (f"{EX}exam", "Exam", SearchMatchedBy.VALUE, False),
        (f"{EX}notes", "notes on ex", SearchMatchedBy.VALUE, False),
        (f"{EX}extra", "ex:extra", SearchMatchedBy.CURIE, False),
        (f"{EX}heart", "ex:heart", SearchMatchedBy.CURIE, False),
    ]
    paged = find(settings, "ex", limit=1, offset=2, count_to=10)
    assert ([hit.iri for hit in paged.hits], paged.more, paged.count) == ([f"{EX}extra"], True, 5)  # and the ontology


async def test_local_part_rows(data_dir: Path) -> None:
    """Check `search_local_part`'s rows: each CURIE's local part normalized, by type; an IRI without one has none."""
    settings = make_settings()
    entities = [(f"{EX}Ärzte", "Class"), (f"{EX}Ärzte", "NamedIndividual"), ("urn:x:none", "Class")]
    await build_ids(settings, entities, prefixes={"ex": EX})
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        rows = connection.execute(
            "SELECT l.type, l.normalized, entity.iri FROM search_local_part AS l JOIN entity ON entity.id = l.entity"
            " ORDER BY 1, 2"
        ).fetchall()
    assert rows == [
        ("annotation_property", "label", RDFS_LABEL),
        ("class", "arzte", f"{EX}Ärzte"),
        ("named_individual", "arzte", f"{EX}Ärzte"),
        ("ontology", "onto", f"{EX}onto"),
    ]


async def test_ids_whatever_the_properties(data_dir: Path) -> None:
    """Check that CURIEs and IRIs are matched whatever properties the query searches, as they aren't values."""
    settings = make_settings()
    await build_hearts(settings)
    assert id_hits(settings, "ex:heartw", properties=frozenset()) == [
        (f"{EX}heartwall", "ex:heartwall", SearchMatchedBy.CURIE, False)
    ]


async def test_completions_seek_the_index(data_dir: Path) -> None:
    """Check that completing a CURIE seeks the `entity_type_curie` index, rather than scanning `entity`."""
    settings = make_settings()
    await build_hearts(settings)
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT curie, iri FROM entity WHERE type = ? AND curie >= ? AND curie < ?"
            " ORDER BY curie",
            ("class", "ex:h", "ex:i"),
        ).fetchall()
    assert [detail for *_, detail in plan] == [
        "SEARCH entity USING INDEX entity_type_curie (type=? AND curie>? AND curie<?)"
    ]


async def test_empty_local_part_not_exact(data_dir: Path) -> None:
    """Check that a CURIE with no local part names nothing, though its namespace is the ontology's IRI, but completes.

    So `onto:` neither finds the ontology exactly nor opens its page (§2.7 needs a proper prefix).
    """
    settings = make_settings()
    await build_ids(settings, [(f"{EX}ontoHeart", "Class")], prefixes={"onto": f"{EX}onto"})
    assert id_hits(settings, "onto:") == [(f"{EX}ontoHeart", "onto:Heart", SearchMatchedBy.CURIE, False)]
    assert id_hits(settings, "onto:", match="exact") == []


@pytest.mark.parametrize(("text", "found"), [("rdf ", []), ("rdfs:lab ", []), ("\uff52\uff44\uff46", ["rdfs:label"])])
async def test_prefix_text_normalized(data_dir: Path, text: str, found: list[str]) -> None:
    """Check that text ending in whitespace, a finished word, completes no CURIE, and that prefixes match in NFKC."""
    settings = make_settings()
    await build_ids(settings, [(f"{EX}heart", "Class")])
    assert [value for _, value, by, _ in id_hits(settings, text) if by is SearchMatchedBy.CURIE] == found


async def test_prefix_counts_read_once(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a query matches the prefixes' names without counting them again, as they're counted per generation."""
    settings = make_settings()
    await build_ids(settings, [(f"{EX}heart", "Class")])
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        fixed = search_module._Fixed.read(connection)
        monkeypatch.setattr(search_module, "Counter", None)
        hits = search(connection, query(settings, "RDF"), fixed).hits  # matched with case ignored
    assert [hit.value for hit in hits] == ["rdfs:label"]


async def test_default_prefix(data_dir: Path) -> None:
    """Check that a CURIE with the empty default prefix (`:heart`) finds its entity, and completes."""
    settings = make_settings()
    await build_ids(settings, [(f"{EX}heart", "Class"), (f"{EX}heartwall", "Class")], prefixes={"": EX})
    assert id_hits(settings, ":heart") == [
        (f"{EX}heart", ":heart", SearchMatchedBy.CURIE, True),
        (f"{EX}heartwall", ":heartwall", SearchMatchedBy.CURIE, False),
    ]


async def test_prefix_precedence(data_dir: Path) -> None:
    """Check that the ontology's prefixes override the built-in ones, and `EXTRA_PREFIXES` the ontology's."""
    settings = make_settings({"EXTRA_PREFIXES": {"ex": f"{EX}other/"}})
    entities = [(f"{EX}heart", "Class"), (f"{EX}other/heart", "Class")]
    await build_ids(settings, entities, prefixes={"ex": EX, "rdfs": EX})
    assert id_hits(settings, "rdfs:heart", match="exact") == [(f"{EX}heart", "rdfs:heart", SearchMatchedBy.CURIE, True)]
    assert id_hits(settings, "ex:heart", match="exact") == [
        (f"{EX}other/heart", "ex:heart", SearchMatchedBy.CURIE, True)
    ]


def entity_seeks(settings: Settings, text: str) -> int:
    """Return how many times a query looks up an IRI in `entity`."""
    statements: list[str] = []
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        connection.set_trace_callback(statements.append)
        search(connection, query(settings, text))
    return sum("FROM entity WHERE iri = " in statement for statement in statements)


async def test_iri_needs_a_colon(data_dir: Path) -> None:
    """Check that text without a colon isn't looked up as an IRI, as no IRI lacks one."""
    settings = make_settings()
    await build_hearts(settings)
    assert entity_seeks(settings, "heart") == 0
    assert entity_seeks(settings, "ex:heart") == 2  # as an IRI, and as the CURIE's


async def test_long_local_part(data_dir: Path) -> None:
    """Check that text longer than a local part's key, once normalized, matches no local part that shares the key."""
    settings = make_settings()
    local = "fi" * (MAX_QUERY_CHARS // 2) + "x"
    await build_ids(settings, [(f"{EX}{local}", "Class")], prefixes={"ex": EX})
    assert [value for _, value, _, _ in id_hits(settings, "fi" * 10)] == [f"ex:{local}"]
    # Normalizing turns each ligature into two letters, so the text is a key's length and a letter more.
    assert id_hits(settings, "ﬁ" * (MAX_QUERY_CHARS // 2) + "f") == []


async def test_local_parts_seek_the_index(data_dir: Path) -> None:
    """Check that matching local parts seeks `search_local_part`, joined to `entity` by id, rather than scanning."""
    settings = make_settings()
    await build_hearts(settings)
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        sql = search_module._LOCAL_PARTS.filtered(None)
        plan = connection.execute(f"EXPLAIN QUERY PLAN {sql}", ("class", "he", "hf")).fetchall()
    assert [detail for *_, detail in plan] == [
        "SEARCH l USING PRIMARY KEY (type=? AND normalized>? AND normalized<?)",
        "SEARCH entity USING INTEGER PRIMARY KEY (rowid=?)",
    ]


async def test_curie_index_after_names(data_dir: Path) -> None:
    """Check that `entity_type_curie` exists once the names hook has run, for the hooks after it to use."""
    settings = make_settings()
    seen: list[set[str]] = []

    @hook()
    async def after_names(context: PreCacheContext) -> None:
        rows = await context.db.run(
            lambda connection: connection.execute("SELECT name FROM sqlite_schema WHERE type = 'index'").fetchall()
        )
        seen.append({name for (name,) in rows})

    context = job(settings, 1)
    found = entities_results(entity_result((f"{EX}heart", "Class")), predicates=[RDFS_LABEL])
    async with fuseki(ONTOLOGY_RESULT, *found, name_result()) as http:
        await pre_caching_stage(context, http, hooks=(entities, names, after_names))
    assert "entity_type_curie" in seen[0]


async def test_deprecated_after_ties(data_dir: Path) -> None:
    """Check that deprecated entities rank after the others whose best values tie with theirs, not after worse ones.

    Here the two deprecated hearts come first by entity without deprecation. The index stores them last, so a page
    ranks them alike whatever its size or offset (U-46, rule 8).
    """
    settings = make_settings()
    names = ["old1", "old2", "new", "worse", "wordy"]
    values = ["Heart", "Heart", "Heart", "Heart attack", "Left heart"]
    labels = [(name, LABEL, LABEL, f'"{value}"@en') for name, value in zip(names, values, strict=True)]
    await build(settings, labels)
    assert found(settings, "heart") == names
    await build(settings, labels, deprecated=["old1", "old2", "worse"])
    assert found(settings, "heart") == ["new", "old1", "old2", "worse", "wordy"]
    assert [found(settings, "heart", limit=1, offset=offset) for offset in range(5)] == [
        ["new"],
        ["old1"],
        ["old2"],
        ["worse"],
        ["wordy"],
    ]
    first = find(settings, "heart", limit=1, count_to=2)
    assert (first.more, first.count) == (True, 2)


async def test_deprecated_after_prefix_and_word_ties(data_dir: Path) -> None:
    """Check that deprecated entities rank last among ties by prefix and by word, whatever the page's size or offset.

    Several current and deprecated entities tie in each (U-46, rule 8).
    """
    settings = make_settings()
    names = ["a", "b", "c", "d", "e", "f", "g", "h"]
    values = ["Heart attack"] * 4 + ["Left heart"] * 4
    labels = [(name, LABEL, LABEL, f'"{value}"@en') for name, value in zip(names, values, strict=True)]
    await build(settings, labels, deprecated=["a", "c", "e", "g"])
    ranked = ["b", "d", "a", "c", "f", "h", "e", "g"]
    assert [found(settings, "heart", limit=limit) for limit in range(1, 9)] == [ranked[:n] for n in range(1, 9)]
    assert [found(settings, "heart", limit=3, offset=offset) for offset in range(8)] == [
        ranked[offset : offset + 3] for offset in range(8)
    ]


async def test_deprecated_after_ties_across_types(data_dir: Path) -> None:
    """Check that a deprecated class ranks after a property whose value ties with its (U-46, rule 8).

    Classes' lanes, merged with properties', come first, so the merge ranks by deprecation too.
    """
    settings = make_settings()
    labels = [("old", LABEL, LABEL, '"Heart"@en'), ("property", LABEL, LABEL, '"Heart"@en')]
    declared = [("old", "Class"), ("property", "ObjectProperty")]
    await build(settings, labels, declared)
    assert found(settings, "heart") == ["old", "property"]
    await build(settings, labels, declared, deprecated=["old"])
    assert found(settings, "heart") == ["property", "old"]


async def test_deprecated_after_local_part_ties(data_dir: Path) -> None:
    """Check that among entities whose CURIEs' local parts tie, the deprecated come last; and so for a CURIE's start."""
    xo = "http://example.org/XO_"
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO, "XO": xo}})
    classes = [(f"{GO}0001", "Class"), (f"{xo}0001", "Class"), (f"{GO}0002", "Class")]
    await build_ids(settings, classes)
    assert [value for _, value, _, _ in id_hits(settings, "0001")] == ["GO:0001", "XO:0001"]
    await build_ids(settings, classes, deprecated=[f"{GO}0001"])
    assert [value for _, value, _, _ in id_hits(settings, "0001")] == ["XO:0001", "GO:0001"]
    assert [value for _, value, _, _ in id_hits(settings, "0001", limit=1)] == ["XO:0001"]
    assert [value for _, value, _, _ in id_hits(settings, "GO:000")] == ["GO:0001", "GO:0002"]  # no tie: by CURIE


@pytest.mark.parametrize("deprecated", [None, False, True])
@pytest.mark.parametrize("text", ["heart", "hea", "att", "0001", "GO:000", "GO", "GO:0001", f"{GO}0001"])
async def test_deprecated_filter(data_dir: Path, text: str, deprecated: bool | None) -> None:
    """Check that the filter keeps the hits it allows, in their order, however they match (U-57).

    By value, whole, from its start or a later word; by a CURIE's prefix, start or local part; by exact CURIE or IRI.
    """
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    labels = ["Heart", "Heart", "Heart attack", "Heart attack", "Left heart", "Left heart"]
    entities = [(f"{GO}000{n}", "Class") for n in range(1, 7)]
    old = {f"{GO}000{n}" for n in (1, 3, 5)}
    named = [(iri, f'"{label}"@en') for (iri, _), label in zip(entities, labels, strict=True)]
    await build_ids(settings, entities, named, deprecated=sorted(old))
    every = id_hits(settings, text)
    assert {iri in old for iri, *_ in every} >= {True}  # so each filter leaves some out, or all
    expected = [hit for hit in every if deprecated in (None, hit[0] in old)]
    assert id_hits(settings, text, deprecated=deprecated) == expected
    counted = find(settings, text, deprecated=deprecated, limit=1, count_to=MAX_COUNT)
    assert (counted.count, counted.more) == (len(expected), len(expected) > 1)


async def test_deprecated_filter_exact(data_dir: Path) -> None:
    """Check that the filter applies with only exact matches asked for, by value and by CURIE."""
    settings = make_settings({"EXTRA_PREFIXES": {"GO": GO}})
    entities = [(f"{GO}0001", "Class"), (f"{GO}0002", "Class")]
    await build_ids(settings, entities, [(iri, '"Heart"@en') for iri, _ in entities], deprecated=[f"{GO}0001"])
    assert [iri for iri, *_ in id_hits(settings, "heart", match="exact", deprecated=True)] == [f"{GO}0001"]
    assert [iri for iri, *_ in id_hits(settings, "heart", match="exact", deprecated=False)] == [f"{GO}0002"]
    assert id_hits(settings, "GO:0001", match="exact", deprecated=False) == []


@pytest.mark.parametrize(
    ("seek", "params"),
    [
        (search_module._MATCHES, ("class", 1, 0, 0, 5, "he", "hf")),
        (search_module._LOCAL_PARTS, ("class", "he", "hf")),
        (search_module._CURIE_STARTS, ("class", "ex:h", "ex:i")),
    ],
    ids=["values", "local parts", "CURIEs"],
)
async def test_deprecated_seek_their_indexes(
    data_dir: Path, seek: search_module._Seek, params: tuple[str | int, ...]
) -> None:
    """Check that a search for the deprecated seeks the index of them alone, already in rank order.

    One for the others, or for either, doesn't use it.
    """
    settings = make_settings()
    await build_hearts(settings)

    def plan(deprecated: bool | None) -> str:
        rows = connection.execute(f"EXPLAIN QUERY PLAN {seek.filtered(deprecated)}", params)
        return " ".join(detail for *_, detail in rows)

    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        assert f"INDEX {seek.partial} (type=?" in plan(True)
        assert "TEMP B-TREE" not in plan(True)
        assert seek.partial not in plan(False) + plan(None)


@pytest.mark.parametrize(
    ("deprecated", "counts"),
    [(None, [(15, 20), (2, 3)]), (False, [(12, 16), (1, 1)]), (True, [(3, 4), (1, 2)])],
    ids=["either", "not", "only"],
)
async def test_common_value_deprecated(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, deprecated: bool | None, counts: list[tuple[int, int]]
) -> None:
    """Check that a common value is counted, and its share taken, among the entities the filter allows (U-57).

    Each entity counts once, though it has the value twice, and each type's share is of its own entities.
    """
    monkeypatch.setattr(search_module, "COMMON_MIN", 5)
    settings = make_settings()
    values = [(f"c{n}", LABEL, LABEL, f'"class {n}"@en') for n in range(20)]
    having = [*(f"c{n}" for n in range(15)), "p0", "p1"]
    values += [(name, XREF, XREF, literal) for name in having for literal in ('"GC"', '"GC"@en')]
    declared = [*((f"c{n}", "Class") for n in range(20)), *((f"p{n}", "AnnotationProperty") for n in range(3))]
    await build(settings, values, declared, deprecated=["c0", "c1", "c2", "c19", "p1", "p2"])
    [common] = find(settings, "gc", properties=frozenset({XREF_IRI}), deprecated=deprecated).common
    assert [(n, of) for _, n, of in common.counts] == counts


async def test_common_value_on_none_deprecated(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a common value on no deprecated entity isn't given to a search for them."""
    settings = make_settings()
    await build_common(settings, monkeypatch)
    assert find(settings, "gc", properties=frozenset({XREF_IRI}), deprecated=True).common == ()


# Any order (P-94).


@pytest.mark.parametrize(
    ("value", "text", "matches"),
    [
        ("lobe of lung", "lung lobe", True),
        ("Lobe of Lúng", "LUNG löbe", True),
        ("lobe of lung", "  lung \t lobe ", True),
        ("lobe of lung", "lung lob", False),  # each word is complete, the last one too
        ("lobe of lung", "lun lobe", False),
        ("lobe of lung", "lung kidney", False),
        ("lobe of lung", "lobe of lu", False),  # as a phrase too
        ("lobe of lung", "lung lung", True),  # a repeated word counts once
        ("lobe of lung", "lung lobe lung", True),
        ("lobe of lung", "lung", True),
        ("lobe of lung", "lun", False),
        ("lobes of lung lobe", "lung lobe", True),  # a word that only starts another before it
        ("melanoma (adult)", "adult melanoma", True),
        ("melanoma (adult)", "melanoma (adult)", True),
        ("with-contrast CT-chest", "CT-chest with-contrast", True),
        ("contrast with CT chest", "CT-chest with-contrast", False),  # only whitespace splits the text
        ("chest-CT with-contrast", "CT-chest with-contrast", False),
        ("with-contrasts CT-chest", "CT-chest with-contrast", False),
        ("strain sp.nov", "sp. strain", True),  # text that ends in punctuation ends no word
        ("naïveté of cell", "cell naïve", False),
        ("клетка крови", "крови клетка", True),
        ("клетка крови", "кров клетка", False),  # not an ASCII letter after it
        ("a\u03b1 b", "b a", False),
        ("x" * 300 + " lung", "lung " + "x" * 300, True),
        ("x" * 301 + " lung", "lung " + "x" * 300, False),
        ("lung " + "y " * 200 + "lobe", "lobe lung", True),  # past what the index's key holds
    ],
)
async def test_any_order_match(data_dir: Path, value: str, text: str, matches: bool) -> None:
    """Check which values have all of a text's chunks, each of complete words, in any order."""
    settings = make_settings()
    await build(settings, [("a", LABEL, LABEL, f'"{value}"@en'), ("b", LABEL, LABEL, '"other"@en')])
    hits = find(settings, text, match="any-order").hits
    assert [(hit.iri, hit.value) for hit in hits] == ([(f"{EX}a", value)] if matches else [])


async def test_any_order_off_by_default(data_dir: Path) -> None:
    """Check that a search finds only the phrase unless it asks for any order."""
    settings = make_settings()
    await build(settings, [("a", LABEL, LABEL, '"lobe of lung"@en')])
    assert found(settings, "lung lobe") == []


async def test_any_order_one_value(data_dir: Path) -> None:
    """Check that the chunks must all be in one value, not spread over an entity's."""
    settings = make_settings()
    values = [
        ("a", LABEL, LABEL, '"lobe"@en'),
        ("a", LABEL, LABEL, '"lung"@en'),
        ("b", LABEL, LABEL, '"lobe, lung"@en'),
    ]
    await build(settings, values)
    assert found(settings, "lung lobe", match="any-order") == ["b"]


async def test_any_order_ranking(data_dir: Path) -> None:
    """Check that exact matches come first, then phrases, then the rest, shorter first, each entity once."""
    settings = make_settings()
    values = {
        "long": "lobe of the left lung",
        "short": "lobe of lung",
        "phrase": "the very long name of a lung lobe",
        "start": "lung lobe of someone",
        "exact": "Lung lobe",
    }
    rows = [(name, LABEL, LABEL, f'"{value}"@en') for name, value in values.items()]
    await build(settings, [*rows, ("short", LABEL, LABEL, '"lobe of a lung"@en')], deprecated=["short"])
    hits = find(settings, "lung lobe", match="any-order", count_to=MAX_COUNT)
    assert [hit.iri.removeprefix(EX) for hit in hits.hits] == ["exact", "start", "phrase", "short", "long"]
    assert [hit.exact for hit in hits.hits] == [True, False, False, False, False]
    assert (hits.hits[3].value, hits.hits[3].word_start, hits.count) == ("lobe of lung", 0, 5)


async def test_any_order_filters_and_paging(data_dir: Path) -> None:
    """Check that the filters, paging and counting apply to matches in any order as to others."""
    settings = make_settings()
    values = [(f"c{n}", LABEL, LABEL, f'"lobe {n} of lung"@en') for n in range(6)]
    values += [("p", LABEL, LABEL, '"lobe p of lung"@en'), ("x", XREF, XREF, '"lobe x of lung"')]
    declared = [(name, "ObjectProperty" if name == "p" else "Class") for name, *_ in values]
    await build(settings, values, declared, deprecated=["c1", "c3"])

    def names(filters: Filters) -> list[str]:
        merged: Filters = {**filters, "match": "any-order"}
        return found(settings, "lung lobe", **merged)

    labels: Filters = {"properties": frozenset({RDFS_LABEL})}
    classes: Filters = {**labels, "types": frozenset({EntityType.CLASS})}
    every = names(labels)
    assert every == ["c0", "c1", "c2", "c3", "c4", "c5", "p"]
    assert names({**labels, "types": frozenset({EntityType.OBJECT_PROPERTY})}) == ["p"]
    assert names({"properties": frozenset({XREF_IRI})}) == ["x"]
    assert names({**classes, "deprecated": True}) == ["c1", "c3"]
    assert names({**classes, "deprecated": False}) == ["c0", "c2", "c4", "c5"]
    pages = [names({**labels, "limit": 3, "offset": offset}) for offset in (0, 3, 6)]
    assert [name for page in pages for name in page] == every
    counted = find(
        settings, "lung lobe", match="any-order", properties=frozenset({RDFS_LABEL}), limit=2, count_to=MAX_COUNT
    )
    assert (len(counted.hits), counted.more, counted.count) == (2, True, 7)


async def test_any_order_ids(data_dir: Path) -> None:
    """Check that a CURIE, an IRI and a whole local part are found, and that none is completed."""
    settings = make_settings()
    await build_hearts(settings)
    any_order: Filters = {"match": "any-order"}
    assert id_hits(settings, "ex:heart", **any_order)[0] == (f"{EX}heart", "ex:heart", SearchMatchedBy.CURIE, True)
    assert id_hits(settings, f"{EX}heart", **any_order)[0][2] == SearchMatchedBy.IRI
    assert id_hits(settings, "heartwall", **any_order) == [
        (f"{EX}heartwall", "ex:heartwall", SearchMatchedBy.CURIE, False)
    ]
    assert id_hits(settings, "heartwal", **any_order) == []
    assert id_hits(settings, "ex:heartw", **any_order) == []


async def test_any_order_common_value(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a common value is counted if it has the chunks, as complete words."""
    settings = make_settings()
    await build_common(settings, monkeypatch)
    xref: Filters = {"properties": frozenset({XREF_IRI}), "match": "any-order"}
    assert [common.value for common in find(settings, "1 GC_ID:1", **xref).common] == ["GC_ID:1"]
    assert find(settings, "1 GC_I", **xref).common == ()


async def test_any_order_rarest_chunk_read(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that only the rarest chunk's values are read, also once every count has passed its first limit."""
    monkeypatch.setattr(search_module, "_FIRST_COUNT", 2)
    settings = make_settings()
    values = [(f"c{n}", LABEL, LABEL, f'"common {n}"@en') for n in range(40)]
    values += [(f"r{n}", LABEL, LABEL, f'"rare {n} common"@en') for n in range(3)]
    await build(settings, values)
    read: list[str] = []
    checked = search_module._chunks_start

    def spy(normalized: str, wanted: Sequence[str]) -> int | None:
        read.append(normalized)
        return checked(normalized, wanted)

    monkeypatch.setattr(search_module, "_chunks_start", spy)
    assert found(settings, "common rare", match="any-order") == ["r0", "r1", "r2"]
    assert sorted(read) == [f"rare {n} common" for n in range(3)]


@pytest.mark.parametrize("tags", [("en", "en"), ("de", "fr")], ids=["one language", "languages that rank alike"])
async def test_any_order_similar_long_values(data_dir: Path, tags: tuple[str, str]) -> None:
    """Check that either of two values that the index can't tell apart is found, whichever word comes first."""
    settings = make_settings({"LANGUAGE_RANKING": ["en"]})
    start = "alpha " + "y " * 200
    values = {end: (f"{start}{end}", tag) for end, tag in zip(("gamma", "zeta"), tags, strict=True)}
    await build(settings, [("x", LABEL, LABEL, f'"{value}"@{tag}') for value, tag in values.values()])
    for end, expected in values.items():
        for text in (f"{end} alpha", f"alpha {end}"):
            hits = find(settings, text, match="any-order").hits
            assert [(hit.value, hit.language) for hit in hits] == [expected]


async def test_any_order_long_values_read_once(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a long value is normalized once, however often it has the rarest word."""
    settings = make_settings()
    long = ["lung " * 60 + end for end in ("lobe", "node")]
    await build(settings, [("x", LABEL, LABEL, f'"{value}"@en') for value in long])
    asked = query(settings, "lobe lung", match="any-order")
    normalized: list[str] = []

    def spy(text: str) -> str:
        normalized.append(text)
        return normalize(text)

    monkeypatch.setattr(search_module, "_rarest", lambda *_: "lung")
    monkeypatch.setattr(search_module, "normalize", spy)
    with closing(connect(settings, 1, HOOKS_USED)) as connection:
        assert [hit.value for hit in search(connection, asked).hits] == long[:1]
    assert sorted(text for text in normalized if text in long) == long


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ((LABEL, LABEL, '"lobe of the lung"@de'), (PREF_LABEL, PREF_LABEL, '"lobe of lung"@en')),
        ((LABEL, SUB, '"lobe of the lung"@en'), (LABEL, LABEL, '"lobe of lung"@de')),
        ((LABEL, LABEL, '"lobe of the lung"@en'), (LABEL, SUB, '"lobe of lung"@en')),
        ((LABEL, LABEL, '"lobe z lung"@en'), (LABEL, LABEL, '"lobe of lung"@en')),
        ((LABEL, LABEL, '"lobe a lung"@en'), (LABEL, LABEL, '"lobe b lung"@en')),
        ((LABEL, LABEL, '"Lobe a lung"@en'), (LABEL, LABEL, '"lobe a lung"@en')),
        ((LABEL, LABEL, '"lobe a lung"@en'), (LABEL, LABEL, '"lobe a lung"@en')),
    ],
    ids=["property", "language", "direct", "length", "normalized value", "value", "deprecated"],
)
async def test_any_order_rule_order(data_dir: Path, first: tuple[str, str, str], last: tuple[str, str, str]) -> None:
    """Check that matches in any order rank by rules 3 to 8, each before those after it."""
    settings = make_settings({"NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"], "LANGUAGE_RANKING": ["en"]})
    await build(settings, [("a", *last), ("b", *first)], deprecated=["a"])
    assert found(settings, "lung lobe", match="any-order") == ["b", "a"]


async def test_any_order_paging_across_sources(data_dir: Path) -> None:
    """Check that pages run on from exact matches through phrases into other orders, with each entity once."""
    settings = make_settings()
    values = [("exact", LABEL, LABEL, '"lung lobe"@en')]
    phrases = ["lung lobe of someone", "lung lobe of somebody", "a lung lobe", "the lung lobe"]  # not by length
    values += [(f"phrase{n}", LABEL, LABEL, f'"{phrase}"@en') for n, phrase in enumerate(phrases)]
    values += [(f"other{n}", LABEL, LABEL, f'"lobe {n} of lung"@en') for n in range(4)]
    values += [(name, LABEL, LABEL, '"lobe of lung"@en') for name in ("exact", "phrase1", "phrase3")]  # match both ways
    await build(settings, values)
    pages = [
        find(settings, "lung lobe", match="any-order", limit=2, offset=offset, count_to=MAX_COUNT)
        for offset in range(0, 10, 2)
    ]
    names = [hit.iri.removeprefix(EX) for page in pages for hit in page.hits]
    assert names == ["exact", *(f"phrase{n}" for n in range(4)), *(f"other{n}" for n in range(4))]
    assert [(page.more, page.count) for page in pages] == [(True, 9)] * 4 + [(False, 9)]


async def test_any_order_after_local_parts(data_dir: Path) -> None:
    """Check that an entity whose CURIE has the text as a phrase comes before those with its words in another order.

    The CURIE's space is a character that normalizes to one.
    """
    settings = make_settings()
    spaced = "lung\u00a8lobe"
    entities = [(f"{EX}{name}", "Class") for name in ("words", spaced)]
    await build_ids(settings, entities, [(f"{EX}words", '"lobe of lung"@en')], {"ex": EX})
    assert found(settings, "lung lobe", match="any-order") == [spaced, "words"]


async def test_any_order_extra_spaces(data_dir: Path) -> None:
    """Check that the text's extra spaces don't keep an exact match or a phrase from coming first."""
    settings = make_settings()
    values = {"exact": "lung lobe", "phrase": "the long name of a lung lobe", "other": "lobe of lung"}
    await build(settings, [(name, LABEL, LABEL, f'"{value}"@en') for name, value in values.items()])
    hits = find(settings, " lung \t  lobe ", match="any-order").hits
    assert [(hit.iri.removeprefix(EX), hit.exact) for hit in hits] == [
        ("exact", True),
        ("phrase", False),
        ("other", False),
    ]

"""Tests for finding the entities mentioned in a text (P-88): the hook's tables, and `find_mentions`."""

import asyncio
import itertools
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path

import pytest

from browl.derived import DerivedReader, NotCurrentError
from browl.enums import EntityType, MentionMatchedBy
from browl.mentions import MAX_NAMES, Mention, MentionFinder, MentionIndex, find_mentions
from browl.precache.keys import build_keys
from browl.precache.mentions import MAX_NAME_TOKENS
from browl.precache.stage import HOOKS
from browl.precache.values import OBO_IN_OWL
from browl.rdf import RDFS
from browl.settings import Settings
from browl.trie import MAX_KEY_CHARS
from tests.helpers import connect, derived_stage, job, make_settings

EX = "http://example.org/"
OBO = "http://purl.obolibrary.org/obo/"
LABEL = f"{RDFS}label"
EXACT = f"{OBO_IN_OWL}hasExactSynonym"
RELATED = f"{OBO_IN_OWL}hasRelatedSynonym"
ACRONYM = f"{EX}acronym"  # under the related synonyms
PREFIXES = {"ex": EX, "HP": f"{OBO}HP_"}
CLASS, INDIVIDUAL = EntityType.CLASS, EntityType.NAMED_INDIVIDUAL

type Value = tuple[str, str, str, str | None]  # entity's IRI, property, value, language

VALUES: Sequence[Value] = [
    (f"{EX}Heart", LABEL, "heart", "en"),
    (f"{EX}Lung", LABEL, "Lung", "en"),
    (f"{EX}LeftLung", LABEL, "left lung", "en"),
    (f"{EX}TCell", LABEL, "T-cell", "en"),
    (f"{EX}TCell", EXACT, "T cell", None),
    (f"{EX}TLymphocyte", EXACT, "t CELL", "en-us"),
    (f"{EX}CD4", LABEL, "CD4", None),
    (f"{EX}Crohn", LABEL, "Crohn's disease", "en"),
    (f"{EX}Cafe", LABEL, "café", None),
    (f"{EX}Street", LABEL, "Straße", None),
    (f"{EX}Bold", LABEL, "\U0001d400\U0001d401\U0001d402 gene", None),
    (f"{EX}Hand", LABEL, "main", "fr"),
    (f"{EX}Failure", RELATED, "heart of the left lung", "en"),
    (f"{EX}Failure", ACRONYM, "lung heart", None),
    (f"{EX}Short", LABEL, "pH", None),
    (f"{EX}Number", LABEL, "1234", None),
    (f"{EX}With", LABEL, "with the", None),
    (f"{EX}Definition", f"{RDFS}comment", "prose words", None),
    (f"{OBO}HP_0001250", LABEL, "Seizure", "en"),
]


async def build_async(settings: Settings, values: Sequence[Value], generation: int = 1) -> None:
    """Build a derived database of the values, on classes; the seizure is also an individual."""
    entities = [(iri, CLASS) for iri in dict.fromkeys(iri for iri, *_ in values)]
    entities += [(iri, INDIVIDUAL) for iri, _ in entities if iri.endswith("HP_0001250")]
    context = job(settings, generation)
    context.prefixes = PREFIXES
    stage = derived_stage(entities, annotation_values=values, sub_properties=[(ACRONYM, RELATED)], curies=True)
    await stage(context)


def build(settings: Settings, values: Sequence[Value]) -> None:
    """Build generation 1's derived database of the values (`build_async`)."""
    asyncio.run(build_async(settings, values))


@pytest.fixture
def built(data_dir: Path) -> Iterator[sqlite3.Connection]:
    """Yield a connection to a derived database of `VALUES`."""
    settings = make_settings()
    build(settings, VALUES)
    with closing(connect(settings, 1)) as connection:
        yield connection


def found(text: str, mentions: Sequence[Mention]) -> list[tuple[str, list[str]]]:
    """Return each mention's text, and its entities' IRIs, `EX` left out."""
    return [(text[m.start : m.end], [entity.iri.removeprefix(EX) for entity in m.entities]) for m in mentions]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The Heart and the lung.", [("Heart", ["Heart"]), ("lung", ["Lung"])]),
        ("a left lung", [("left lung", ["LeftLung"])]),
        ("left-Lung", [("left-Lung", ["LeftLung"])]),
        ("a left\n  lung", [("left\n  lung", ["LeftLung"])]),
        ("The left. Lung", [("Lung", ["Lung"])]),
        ("left \u2014 lung", [("lung", ["Lung"])]),
        ("hearts", []),
        ("CD4 or CD4/heart", [("CD4", ["CD4"]), ("CD4", ["CD4"]), ("heart", ["Heart"])]),
        ("CD4- cells, CD4+ ones, CD4\u2212", []),
        ("CD4 - or CD4 + heart", [("CD4", ["CD4"]), ("CD4", ["CD4"]), ("heart", ["Heart"])]),
        ("anti-CD4", [("CD4", ["CD4"])]),
        ("Crohn\u2019s disease", [("Crohn\u2019s disease", ["Crohn"])]),
        ("pH 1234 with the prose words", []),
        ("", []),
    ],
)
def test_names(built: sqlite3.Connection, text: str, expected: list[tuple[str, list[str]]]) -> None:
    """Check which names match: whole tokens, not before a sign, and as the guards allow."""
    assert found(text, find_mentions(built, text)) == expected


@pytest.mark.parametrize(
    ("text", "spans"),
    [
        pytest.param("Le CAFÉ, cafe\u0301.", ["CAFÉ", "cafe\u0301"], id="accents"),
        pytest.param("\U0001f600 heart \U0001f600 lung", ["heart", "lung"], id="after astral characters"),
        pytest.param("the \U0001d400BC gene", ["\U0001d400BC gene"], id="astral characters"),
        pytest.param("STRASSE, Straße, heart", ["STRASSE", "Straße", "heart"], id="another length"),
        pytest.param("ﬁne ½ ﬃ heart", ["heart"], id="after characters that fold to several"),
        pytest.param("heart, heart heart", ["heart"] * 3, id="repeated"),
        pytest.param("\ud800heart\udfff", ["heart"], id="lone surrogates"),
        pytest.param(f"heart {EX}Heart heart", ["heart", f"{EX}Heart", "heart"], id="around an IRI"),
    ],
)
def test_spans(built: sqlite3.Connection, text: str, spans: list[str]) -> None:
    """Check that spans are in the text as given, in order."""
    mentions = find_mentions(built, text)
    assert [text[m.start : m.end] for m in mentions] == spans
    assert all(before.end <= after.start for before, after in itertools.pairwise(mentions))


def test_every_entity_and_name(built: sqlite3.Connection) -> None:
    """Check that a mention gives each entity it names, and each name as written, with its property and language."""
    (mention,) = find_mentions(built, "a T cell")
    names = {entity.id: entity.iri for entity in mention.entities}
    assert (mention.by, mention.more) == (MentionMatchedBy.NAME, False)
    assert [(names[name.entity], name.value, name.property, name.language) for name in mention.names] == [
        (f"{EX}TCell", "T cell", EXACT, None),
        (f"{EX}TCell", "T-cell", LABEL, "en"),
        (f"{EX}TLymphocyte", "t CELL", EXACT, "en-us"),
    ]


def test_properties(built: sqlite3.Connection) -> None:
    """Check that a longer name through a property that doesn't count doesn't hide a shorter one that does.

    By default, related synonyms don't count, nor do their sub-properties.
    """
    text = "the heart of the left lung heart"
    shorter = [("heart", ["Heart"]), ("left lung", ["LeftLung"]), ("heart", ["Heart"])]
    assert found(text, find_mentions(built, text)) == shorter
    assert found(text, find_mentions(built, text, {LABEL})) == shorter
    every = MentionIndex.read(built).properties
    assert {RELATED, ACRONYM} <= every.keys()
    longer = [("heart of the left lung", ["Failure"]), ("heart", ["Heart"])]
    assert found(text, find_mentions(built, text, every)) == longer
    assert find_mentions(built, text, set()) == []
    assert find_mentions(built, "prose words", {f"{RDFS}comment"}) == []


def test_languages(built: sqlite3.Connection) -> None:
    """Check that a name in another language than the text's doesn't match, where both are known."""
    text = "the main T cell"
    assert found(text, find_mentions(built, text)) == [("main", ["Hand"]), ("T cell", ["TCell", "TLymphocyte"])]
    assert found(text, find_mentions(built, text, language="en-GB")) == [("T cell", ["TCell", "TLymphocyte"])]
    assert found(text, find_mentions(built, text, language="fr")) == [("main", ["Hand"]), ("T cell", ["TCell"])]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("(HP:0001250)", [("HP:0001250", MentionMatchedBy.CURIE)]),
        ("HP_0001250, ex:Heart", [("HP_0001250", MentionMatchedBy.ID), ("ex:Heart", MentionMatchedBy.CURIE)]),
        ("hp:0001250 Hp_0001250 HP:000125 HP:00012500", []),
        ("ex:heart", [("heart", MentionMatchedBy.NAME)]),  # not the CURIE, whose case differs
        (f"<{OBO}HP_0001250>", [(f"{OBO}HP_0001250", MentionMatchedBy.IRI)]),
        (f"(see {EX}Heart).", [(f"{EX}Heart", MentionMatchedBy.IRI)]),
        (f"see {EX}Heart/b and {EX}heart", []),
        (f"{EX}left-lung?q=heart&HP:0001250", []),
        ("https://example.org/Heart", []),
        ("heart://lung heart", [("heart", MentionMatchedBy.NAME)]),
        ("://heart", [("heart", MentionMatchedBy.NAME)]),
    ],
)
def test_identifiers(built: sqlite3.Connection, text: str, expected: list[tuple[str, MentionMatchedBy]]) -> None:
    """Check that CURIEs, IDs and IRIs match exactly, and nothing but the whole IRI within one."""
    mentions = find_mentions(built, text, set() if "0001250" in text else None)
    assert [(text[m.start : m.end], m.by) for m in mentions] == expected


@pytest.mark.parametrize("text", ["HP:0001250", "HP_0001250", f"{OBO}HP_0001250", "seizure"])
def test_punned(built: sqlite3.Connection, text: str) -> None:
    """Check that a mention of a punned IRI gives its entity of each type."""
    (mention,) = find_mentions(built, text)
    assert [(entity.iri, entity.type) for entity in mention.entities] == [
        (f"{OBO}HP_0001250", CLASS),
        (f"{OBO}HP_0001250", INDIVIDUAL),
    ]


def test_local_part_with_underscore(data_dir: Path) -> None:
    """Check that an ID is found where the CURIE has it whole, as `obo:MP_1`; and that an identifier beats a name."""
    settings = make_settings()
    build(settings, [(f"{OBO}MP_1", LABEL, "mouse", None), (f"{EX}Other", EXACT, "MP_1", None)])
    text = "obo:MP_1 MP_1 mp_1"
    with closing(connect(settings, 1)) as connection:
        mentions = find_mentions(connection, text)
    assert found(text, mentions) == [("obo:MP_1", [f"{OBO}MP_1"]), ("MP_1", [f"{OBO}MP_1"]), ("mp_1", ["Other"])]
    assert [m.by for m in mentions] == [MentionMatchedBy.CURIE, MentionMatchedBy.ID, MentionMatchedBy.NAME]


def test_longest_then_leftmost(data_dir: Path) -> None:
    """Check the choice among overlapping matches: the longest, then the leftmost, and any shorter one that fits."""
    settings = make_settings()
    names = ["aaa", "aaa bbb ccc", "bbb ccc ddd eee", "fff ggg", "ggg hhh"]
    build(settings, [(f"{EX}{n}", LABEL, name, None) for n, name in enumerate(names)])
    text = "aaa bbb ccc ddd eee; fff ggg hhh"
    with closing(connect(settings, 1)) as connection:
        assert found(text, find_mentions(connection, text)) == [
            ("aaa", ["0"]),
            ("bbb ccc ddd eee", ["2"]),
            ("fff ggg", ["3"]),
        ]


def test_part_of_a_character(data_dir: Path) -> None:
    """Check that a match doesn't start or end within a character that folds to several tokens."""
    settings = make_settings()
    build(settings, [(f"{EX}Dose", LABEL, "dose 1", None), (f"{EX}Half", LABEL, "dose 1\u20442", None)])
    with closing(connect(settings, 1)) as connection:
        assert found("dose ½", find_mentions(connection, "dose ½", language="en")) == [("dose ½", ["Half"])]
        assert find_mentions(connection, "dose ¼") == []


def test_bounds(data_dir: Path) -> None:
    """Check that names too long are left out, and a name on many entities gives some, and says there are more."""
    settings = make_settings()
    longest = " ".join(["word"] * MAX_NAME_TOKENS)
    values: list[Value] = [
        (f"{EX}Longest", LABEL, longest, None),
        (f"{EX}Longer", LABEL, f"longer {longest}", None),
        (f"{EX}Wide", LABEL, "w" * MAX_KEY_CHARS, None),
        *((f"{EX}{n}", LABEL, "common", None) for n in range(MAX_NAMES + 1)),
        *((f"{EX}{n}", LABEL, "shared", None) for n in range(MAX_NAMES)),
    ]
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        assert found(longest, find_mentions(connection, longest)) == [(longest, ["Longest"])]
        (after,) = find_mentions(connection, f"longer {longest}")
        assert after.start == len("longer ")
        assert find_mentions(connection, "w" * MAX_KEY_CHARS) == []
        (common, shared) = find_mentions(connection, "common, shared")
        assert (len(common.entities), len(common.names), common.more) == (MAX_NAMES, MAX_NAMES, True)
        assert (len(shared.entities), shared.more) == (MAX_NAMES, False)


def test_no_names(data_dir: Path) -> None:
    """Check that an ontology without names has no mentions."""
    settings = make_settings()
    build(settings, [])
    with closing(connect(settings, 1)) as connection:
        assert find_mentions(connection, "heart") == []


@pytest.mark.anyio
async def test_finder(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the finder reads the index once per generation, and finds each generation's own entities."""
    settings = make_settings()
    await build_async(settings, VALUES)
    await build_async(settings, [(f"{EX}New", LABEL, "heart", None)], 2)
    reads = []
    read = MentionIndex.read

    def counted(connection: sqlite3.Connection) -> MentionIndex:
        reads.append(connection)
        return read(connection)

    monkeypatch.setattr(MentionIndex, "read", counted)
    reader = DerivedReader(settings.data_dir, build_keys(settings, HOOKS))
    finder = MentionFinder(reader)
    try:
        for generation, expected in ((1, "Heart"), (1, "Heart"), (2, "New"), (2, "New")):
            assert found("heart", await finder.find(generation, "heart")) == [("heart", [expected])]
        assert len(reads) == 2
        with pytest.raises(NotCurrentError):
            await finder.find(3, "heart")
    finally:
        reader.close()

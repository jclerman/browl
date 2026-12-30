"""Tests for finding the entities mentioned in a text (P-88): the hook's tables, and `find_mentions`."""

import asyncio
import itertools
import sqlite3
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

import browl.mentions
from browl.derived import PROPERTY_TYPES, DerivedReader, NotCurrentError
from browl.enums import EntityType, MentionMatchedBy, NameConfidence
from browl.mentions import MAX_ENTITIES, MAX_NAMES, Mention, MentionFinder, MentionIndex, MentionLookup
from browl.mentions import find_mentions as find_with_index
from browl.precache.keys import build_keys
from browl.precache.mentions import MAX_NAME_TOKENS, MAX_VALUE_CHARS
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
ALTERNATIVE = f"{OBO_IN_OWL}hasAlternativeId"
OWN = f"{OBO_IN_OWL}id"
ACRONYM = f"{EX}acronym"  # under the related synonyms
DEFAULT = "http://example.net/"
PREFIXES = {"ex": EX, "HP": f"{OBO}HP_", "": f"{DEFAULT}default#"}
CLASS, INDIVIDUAL = EntityType.CLASS, EntityType.NAMED_INDIVIDUAL
RELATION = EntityType.OBJECT_PROPERTY
RELATIONS = {f"{OBO}RO_0001019", *(f"{EX}relation{n}" for n in range(MAX_ENTITIES + 1))}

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
    (f"{EX}Tomography", EXACT, "CT", None),
    (f"{EX}Aluminum", LABEL, "Al", None),
    (f"{EX}Number", LABEL, "1234", None),
    (f"{EX}With", LABEL, "with the", None),
    (f"{EX}With", LABEL, "of_the", None),
    (f"{EX}Joined", LABEL, "x_Y", None),
    (f"{EX}Hyphen", LABEL, "C-T", None),
    (f"{EX}Lotus", LABEL, "\u0915\u092e\u0932", "hi"),
    (f"{EX}Definition", f"{RDFS}comment", "prose words", None),
    (f"{OBO}HP_0001250", LABEL, "Seizure", "en"),
]


async def build_async(
    settings: Settings,
    values: Sequence[Value],
    generation: int = 1,
    sub_properties: Sequence[tuple[str, str]] = ((ACRONYM, RELATED),),
    deprecated: Collection[str] = (),
) -> None:
    """Build a derived database of the values, on classes but for `RELATIONS`; the seizure is also an individual."""
    entities = [(iri, RELATION if iri in RELATIONS else CLASS) for iri in dict.fromkeys(iri for iri, *_ in values)]
    entities += [(iri, INDIVIDUAL) for iri, _ in entities if iri.endswith("HP_0001250")]
    context = job(settings, generation)
    context.prefixes = PREFIXES
    stage = derived_stage(
        entities, annotation_values=values, sub_properties=sub_properties, curies=True, deprecated=deprecated
    )
    await stage(context)


def build(settings: Settings, values: Sequence[Value], deprecated: Collection[str] = ()) -> None:
    """Build generation 1's derived database of the values (`build_async`)."""
    asyncio.run(build_async(settings, values, deprecated=deprecated))


@pytest.fixture
def built(data_dir: Path) -> Iterator[sqlite3.Connection]:
    """Yield a connection to a derived database of `VALUES`."""
    settings = make_settings()
    build(settings, VALUES)
    with closing(connect(settings, 1)) as connection:
        yield connection


def find_mentions(
    connection: sqlite3.Connection,
    text: str,
    properties: Collection[str] | None = None,
    language: str | None = None,
    settings: Mapping[str, object] = {},
    types: Collection[EntityType] = tuple(EntityType),
    **options: bool,
) -> list[Mention]:
    """Return the mentions in a text, reading the index with `make_settings(settings)`."""
    index = MentionIndex.read(connection, make_settings(settings))
    return find_with_index(connection, text, index, properties, language, types, **options)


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
        ("1234 with the prose words", [("with the", ["With"])]),
        ("pH, PH, ph, a CT, Ct", [("pH", ["Short"]), ("CT", ["Tomography"])]),
        ("et al. AL Al", [("Al", ["Aluminum"])]),
        ("of the of_the", [("of_the", ["With"])]),
        ("x_Y x:Y X_Y x_y", [("x_Y", ["Joined"]), ("x:Y", ["Joined"])]),
        ("left_heart heart_lung lung:heart lung.heart", []),
        ("C-T c-t c/t", [("C-T", ["Hyphen"])]),
        ("The lung.Heart: _heart_", [("lung", ["Lung"]), ("Heart", ["Heart"]), ("heart", ["Heart"])]),
        ("\u0915\u092e\u0932 \u0915\u092e\u0932\u093e", [("\u0915\u092e\u0932", ["Lotus"])]),
        ("http://example.com/heart", [("heart", ["Heart"])]),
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

    By default, related synonyms don't count, nor do their sub-properties, unless asked for by the option, or by name.
    """
    text = "the heart of the left lung heart"
    shorter = [("heart", ["Heart"]), ("left lung", ["LeftLung"]), ("heart", ["Heart"])]
    assert found(text, find_mentions(built, text)) == shorter
    assert found(text, find_mentions(built, text, {LABEL})) == shorter
    every = MentionIndex.read(built, make_settings()).properties
    assert {RELATED, ACRONYM} <= every.keys()
    longer = [("heart of the left lung", ["Failure"]), ("heart", ["Heart"])]
    assert found(text, find_mentions(built, text, every)) == longer
    assert found(text, find_mentions(built, text, include_low_confidence=True)) == longer
    assert found(text, find_mentions(built, text, {LABEL}, include_low_confidence=True)) == shorter
    assert found("lung heart", find_mentions(built, "lung heart", {ACRONYM})) == [("lung heart", ["Failure"])]
    assert found(text, find_mentions(built, text, settings={"LOW_CONFIDENCE_NAME_PROPERTIES": []})) == longer
    assert find_mentions(built, text, settings={"LOW_CONFIDENCE_NAME_PROPERTIES": [LABEL, RELATED]}) == []
    assert find_mentions(built, text, set()) == []
    assert find_mentions(built, "prose words", {f"{RDFS}comment"}) == []


def test_confidence(data_dir: Path) -> None:
    """Check that each name has its own property's confidence, and that the low ones left out don't fill the limit."""
    settings = make_settings()
    values: list[Value] = [
        (f"{EX}Lung", LABEL, "lung", None),
        (f"{EX}Lung", RELATED, "Lung", None),
        (f"{EX}Lobe", ACRONYM, "LUNG", None),
        *((f"{EX}{n}", RELATED, "lung", None) for n in range(MAX_ENTITIES)),
    ]
    build(settings, values)
    exact, low = NameConfidence.EXACT, NameConfidence.LOW

    def rated(**options: Any) -> tuple[set[tuple[str, NameConfidence]], bool]:
        (mention,) = find_mentions(connection, "lung", **options)
        return {(name.property, name.confidence) for name in mention.names}, mention.more

    with closing(connect(settings, 1)) as connection:
        assert rated() == ({(LABEL, exact)}, False)
        assert rated(properties={LABEL, ACRONYM}) == ({(LABEL, exact), (ACRONYM, low)}, False)
        assert rated(properties={RELATED}) == ({(RELATED, low)}, True)
        assert rated(include_low_confidence=True)[1]
        chosen = {"LOW_CONFIDENCE_NAME_PROPERTIES": [LABEL]}
        assert rated(properties={LABEL, ACRONYM}, settings=chosen) == ({(LABEL, low), (ACRONYM, exact)}, False)


def test_entities_counted(data_dir: Path) -> None:
    """Check that the limit counts entities, not their names: many names of one can't hide another, nor seem more.

    Each entity has at least one name given.
    """
    settings = make_settings()
    spellings = [f"T{' ' * n}cell" for n in range(1, 2 * MAX_NAMES + 1)]
    values: list[Value] = [
        *((f"{EX}A", LABEL, spelling, None) for spelling in spellings),
        *((f"{EX}B", property_, value, None) for property_ in (LABEL, EXACT) for value in ("lung", *["Lung"] * 60)),
        (f"{EX}C", EXACT, "lung", None),
    ]
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        cell, lung = find_mentions(connection, "T-cell, lung")
    assert ([entity.iri for entity in cell.entities], len(cell.names), cell.more) == ([f"{EX}A"], MAX_NAMES, False)
    assert ([entity.iri for entity in lung.entities], lung.more) == ([f"{EX}B", f"{EX}C"], False)
    assert {name.entity for name in lung.names} == {entity.id for entity in lung.entities}


@pytest.mark.parametrize("name", ["lung", "with"], ids=["any case", "its own case"])
@pytest.mark.parametrize(
    ("exact", "low", "given", "more"),
    [
        (2, MAX_ENTITIES, (2, MAX_ENTITIES - 2), True),
        (2, MAX_ENTITIES - 2, (2, MAX_ENTITIES - 2), False),
        (MAX_ENTITIES, 1, (MAX_ENTITIES, 0), True),
        (MAX_ENTITIES, 0, (MAX_ENTITIES, 0), False),
        (MAX_ENTITIES + 1, 1, (MAX_ENTITIES, 0), True),
    ],
)
def test_exact_names_first(data_dir: Path, name: str, exact: int, low: int, given: tuple[int, int], more: bool) -> None:
    """Check that low-confidence names only fill the places that exact ones leave, and that `more` counts both.

    The exact names' property has the later number, so reading them in the table's order would give the low ones first.
    """
    settings = make_settings({"LOW_CONFIDENCE_NAME_PROPERTIES": [EXACT]})
    values: list[Value] = [
        *((f"{EX}low{n}", EXACT, name, None) for n in range(low)),
        *((f"{EX}exact{n}", LABEL, name, None) for n in range(exact)),
    ]
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        index = MentionIndex.read(connection, settings)
        assert index.properties[EXACT] < index.properties[LABEL]
        chosen: list[dict[str, Any]] = [{"include_low_confidence": True}, {"properties": [EXACT, LABEL]}]
        for options in chosen:
            (mention,) = find_with_index(connection, name, index, **options)
            counts = Counter(matched.confidence for matched in mention.names)
            assert (counts[NameConfidence.EXACT], counts[NameConfidence.LOW]) == given
            assert mention.more == more


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("US, us, Us", [("US", False)]),
        ("CT with contrast", [("with", True)]),
        ("With contrast; WITH", []),
        ("It can. Can it? CAN", [("CAN", False)]),
        ("In an in vitro IN", [("In", True)]),
        ("may be, May be, may  be", [("may be", True), ("may  be", True)]),
        ("AS WELL as", []),
        ("A a", [("A", True)]),
        ("and/or And/Or", [("and/or", True)]),
        ("Loss Of The Lung, loss of the lung", [("Loss Of The Lung", False), ("loss of the lung", False)]),
    ],
)
def test_stop_words(data_dir: Path, text: str, expected: list[tuple[str, bool]]) -> None:
    """Check that a name of only stop words matches only as it's written, and is tagged unless it's in capitals."""
    settings = make_settings()
    names = ["US", "with", "CAN", "In", "may be", "A", "and/or", "loss of the lung"]
    build(settings, [(f"{EX}{n}", LABEL, name, None) for n, name in enumerate(names)])
    with closing(connect(settings, 1)) as connection:
        mentions = find_mentions(connection, text)
    assert [(text[m.start : m.end], name.stop_word) for m in mentions for name in m.names] == expected
    assert {name.confidence for m in mentions for name in m.names} <= {NameConfidence.EXACT}


def test_stop_words_left_out(data_dir: Path) -> None:
    """Check that names tagged as stop words can be left out, so that they hide no others; IDs count anyway."""
    settings = make_settings()
    names = {"A": "with the", "B": "the heart", "C": "heart", "D": "US", "E": "of"}
    build(settings, [*((f"{EX}{id_}", LABEL, name, None) for id_, name in names.items()), (f"{EX}F", OWN, "of", None)])
    text = "with the heart of US"
    with closing(connect(settings, 1)) as connection:
        assert found(text, find_mentions(connection, text)) == [
            ("with the", ["A"]),
            ("heart", ["C"]),
            ("of", ["F"]),
            ("US", ["D"]),
        ]
        assert found(text, find_mentions(connection, text, stop_words=False)) == [
            ("the heart", ["B"]),
            ("of", ["F"]),
            ("US", ["D"]),
        ]


def test_current_first(data_dir: Path) -> None:
    """Check that deprecated entities are given only if there's no current one, however many they are, and if wanted.

    If not, they still hide what's within their names. A text that's exactly the IRI or CURIE of a deprecated one
    doesn't mention a current one that shares the ID.
    """
    settings = make_settings()
    old = [f"{EX}old{n}" for n in range(MAX_ENTITIES + 1)]
    upper, lower = f"{EX}Disease", f"{EX}disease"
    values: list[Value] = [
        *((iri, property_, value, None) for iri in old for property_, value in ((LABEL, "lung"), (OWN, "ID:1"))),
        (f"{EX}Lung", RELATED, "lung", None),
        (f"{EX}Lung", OWN, "ID:1", None),
        (old[0], LABEL, "old lung", None),
        (old[0], LABEL, "CT", None),
        (f"{EX}Lung", LABEL, "Ct", None),
        (old[1], OWN, "old ID:1", None),
        (upper, LABEL, "x", None),
        (lower, LABEL, "x", None),
    ]
    build(settings, values, deprecated=[*old, upper])
    text = f"lung ID:1; old lung, old ID:1; CT Ct; ex:disease ex:DISEASE; ex:Disease {upper}"
    current = [("lung", ["Lung"]), ("ID:1", ["Lung"])]
    ids = [("ex:disease", ["disease"]), ("ex:DISEASE", ["disease"])]
    with closing(connect(settings, 1)) as connection:
        assert found(text, find_mentions(connection, text, include_low_confidence=True)) == [
            *current,
            ("old lung", ["old0"]),
            ("old ID:1", ["old1"]),
            ("CT", ["old0"]),
            ("Ct", ["Lung"]),
            *ids,
            ("ex:Disease", ["Disease"]),
            (upper, ["Disease"]),
        ]
        only_current = find_mentions(connection, text, include_low_confidence=True, deprecated=False)
        assert found(text, only_current) == [*current, ("Ct", ["Lung"]), *ids]
        (many,) = find_mentions(connection, "lung")  # not by the related synonym
        assert (len(many.entities), many.more) == (MAX_ENTITIES, True)


def test_languages(built: sqlite3.Connection) -> None:
    """Check that a name in another language than the text's doesn't match, where both are known."""
    text = "the main T cell"
    assert found(text, find_mentions(built, text)) == [("main", ["Hand"]), ("T cell", ["TCell", "TLymphocyte"])]
    assert found(text, find_mentions(built, text, language="en-GB")) == [("T cell", ["TCell", "TLymphocyte"])]
    assert found(text, find_mentions(built, text, language="fr")) == [("main", ["Hand"]), ("T cell", ["TCell"])]
    # Only a tag's first part counts, whole, and in any case.
    assert found(text, find_mentions(built, text, language="FR-ca")) == [("main", ["Hand"]), ("T cell", ["TCell"])]
    assert found(text, find_mentions(built, text, language="frm")) == [("T cell", ["TCell"])]
    assert found(text, find_mentions(built, text, language="f")) == [("T cell", ["TCell"])]
    for none in ("", "\0", "\ud800", "fr\udfff"):
        assert found(text, find_mentions(built, text, language=none)) == [("T cell", ["TCell"])]


def test_ids_ignore_language(data_dir: Path) -> None:
    """Check that an ID is found whatever the text's language, and its value's."""
    settings = make_settings()
    build(settings, [(f"{OBO}HP_0001250", f"{OBO_IN_OWL}id", "Seizure:1", "en")])
    text = "Seizure:1 HP:0001250"
    with closing(connect(settings, 1)) as connection:
        assert [m.by for m in find_mentions(connection, text, language="fr")] == [
            MentionMatchedBy.ID,
            MentionMatchedBy.CURIE,
        ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("(HP:0001250)", [("HP:0001250", MentionMatchedBy.CURIE)]),
        ("HP_0001250, ex:Heart", [("HP_0001250", MentionMatchedBy.ID), ("ex:Heart", MentionMatchedBy.CURIE)]),
        ("hp:0001250 Hp_0001250", [("hp:0001250", MentionMatchedBy.ID), ("Hp_0001250", MentionMatchedBy.ID)]),
        ("HP:000125 HP:00012500 HP0001250", []),
        ("ex:heart ex_Heart", [("ex:heart", MentionMatchedBy.ID), ("ex_Heart", MentionMatchedBy.ID)]),
        (f"<{OBO}HP_0001250>", [(f"{OBO}HP_0001250", MentionMatchedBy.IRI)]),
        (f"{OBO}HP:0001250", [(f"{OBO}HP:0001250", MentionMatchedBy.ID)]),
        ("https://example.net/HP_0001250?a", [("HP_0001250", MentionMatchedBy.ID)]),
        (f"(see {EX}Heart).", [(f"{EX}Heart", MentionMatchedBy.IRI)]),
        (f"{EX}Heart/b", [(f"{EX}Heart", MentionMatchedBy.IRI)]),
        (f"{EX}heart", [(f"{EX}heart", MentionMatchedBy.ID)]),
        (f"{EX}Heartless", []),
    ],
)
def test_identifiers(built: sqlite3.Connection, text: str, expected: list[tuple[str, MentionMatchedBy]]) -> None:
    """Check that CURIEs, IDs and IRIs match whole, in any case, and that a web address has no rule of its own."""
    mentions = find_mentions(built, text, set() if "HP" in text else None)
    assert [(text[m.start : m.end], m.by) for m in mentions] == expected


@pytest.mark.parametrize("text", ["HP:0001250", "HP_0001250", f"{OBO}HP_0001250", "seizure"])
def test_punned(built: sqlite3.Connection, text: str) -> None:
    """Check that a mention of a punned IRI gives its entity of each type."""
    (mention,) = find_mentions(built, text)
    assert [(entity.iri, entity.type) for entity in mention.entities] == [
        (f"{OBO}HP_0001250", CLASS),
        (f"{OBO}HP_0001250", INDIVIDUAL),
    ]


def test_own_id_wins(data_dir: Path) -> None:
    """Check that an entity's own ID wins over a value another entity has, which counts where it's nobody's own ID."""
    settings = make_settings()
    values: list[Value] = [
        (f"{OBO}MP_1", LABEL, "mouse", None),
        (f"{EX}Merged", ALTERNATIVE, "MP:1", None),
        (f"{EX}Merged", ALTERNATIVE, "MP:2", None),
        (f"{OBO}part_of", LABEL, "is in", None),
    ]
    build(settings, values)
    text = "obo:MP_1 MP_1 MP:1 mp_1; MP_2 MP:2; part_of obo:part_of"
    with closing(connect(settings, 1)) as connection:
        mentions = find_mentions(connection, text)
    own, merged = [f"{OBO}MP_1"], ["Merged"]
    assert [(*each, m.by) for each, m in zip(found(text, mentions), mentions, strict=True)] == [
        ("obo:MP_1", own, MentionMatchedBy.CURIE),
        ("MP_1", own, MentionMatchedBy.ID),
        ("MP:1", own, MentionMatchedBy.ID),
        ("mp_1", own, MentionMatchedBy.ID),
        ("MP_2", merged, MentionMatchedBy.NAME),
        ("MP:2", merged, MentionMatchedBy.NAME),
        ("obo:part_of", [f"{OBO}part_of"], MentionMatchedBy.CURIE),
    ]


def test_types(data_dir: Path) -> None:
    """Entities of other types are as if the ontology didn't have them: nor can they hide others, or fill the limit."""
    relation = f"{OBO}RO_0001019"
    values: list[Value] = [
        (relation, LABEL, "contains the lung", None),
        (relation, f"{OBO_IN_OWL}id", "contains", None),
        (f"{EX}Lung", LABEL, "lung", None),
        (f"{EX}Contents", LABEL, "contains", None),
        *((iri, LABEL, "shared", None) for iri in sorted(RELATIONS - {relation})),
        (f"{EX}Shared", LABEL, "shared", None),
    ]
    others = set(EntityType) - PROPERTY_TYPES
    settings = make_settings()
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        text = "contains the lung, contains"
        assert found(text, find_mentions(connection, text)) == [
            ("contains the lung", [relation]),
            ("contains", [relation]),
        ]
        assert found(text, find_mentions(connection, text, types=others)) == [
            ("contains", ["Contents"]),
            ("lung", ["Lung"]),
            ("contains", ["Contents"]),
        ]
        for id_ in ("RO:0001019", "obo:RO_0001019", relation):
            assert found(id_, find_mentions(connection, id_)) == [(id_, [relation])]
            assert find_mentions(connection, id_, types=others) == []
        assert found("shared", find_mentions(connection, "shared", types=others)) == [("shared", ["Shared"])]
        assert find_mentions(connection, text, types=()) == []


def test_id_without_curie(data_dir: Path) -> None:
    """Check that the end of an IRI no prefix covers is an ID, its prefix's underscore included."""
    settings = make_settings()
    iri = "http://example.net/onto#APOLLO_SV_00000001"
    build(settings, [(iri, LABEL, "epidemic", None)])
    spellings = ["APOLLO_SV_00000001", "APOLLO_SV:00000001", "apollo_sv_00000001"]
    text = f"{' '.join(spellings)} SV_00000001"
    with closing(connect(settings, 1)) as connection:
        mentions = find_mentions(connection, text)
    assert found(text, mentions) == [(spelling, [iri]) for spelling in spellings]
    assert {m.by for m in mentions} == {MentionMatchedBy.ID}


def test_id_properties(data_dir: Path) -> None:
    """Check that values of the ID properties, or their sub-properties, are IDs, of every entity that has one.

    They're found though a search doesn't read the property by default, or the caller counts no names.
    """
    id_, other = f"{EX}RadLexID", f"{EX}otherID"
    shared: list[Value] = [(f"{EX}{n}", id_, f"RID{n % 2}", None) for n in range(4)]
    values = [*shared, (f"{EX}4", other, "X:5", None), (f"{EX}5", LABEL, "RID0", None), (f"{EX}6", LABEL, "7", None)]
    chosen: dict[str, object] = {"ID_PROPERTIES": ["ex:RadLexID", other], "EXTRA_PREFIXES": {"ex": EX}}
    text = "RID0, rid1, X_5"
    settings = make_settings(chosen)
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        mentions = find_mentions(connection, text, set(), settings=chosen)
        assert found(text, mentions) == [("RID0", ["0", "2"]), ("rid1", ["1", "3"]), ("X_5", ["4"])]
        assert {(m.by, m.names) for m in mentions} == {(MentionMatchedBy.ID, ())}


def repeated(property_: str, value: str) -> list[Value]:
    """Return a value of a property on two entities, so that a search doesn't read the property by default."""
    return [(f"{EX}{value}{n}", property_, value, None) for n in range(2)]


def test_name_properties(data_dir: Path) -> None:
    """Check whose values are names: those a search reads by default, and their sub-properties, but not others.

    So an ID property's aren't either, unless a search reads it by default.
    """
    category, id_ = f"{EX}category", f"{EX}code"
    chosen = {"ID_PROPERTIES": [id_], "LOW_CONFIDENCE_NAME_PROPERTIES": []}
    settings = make_settings(chosen)
    build(settings, [*repeated(category, "organ"), *repeated(id_, "ID7"), *repeated(ACRONYM, "lung heart")])
    text = "organ ID7 lung heart"
    with closing(connect(settings, 1)) as connection:
        defaults = {iri for (iri,) in connection.execute("SELECT iri FROM search_property WHERE by_default")}
        assert defaults.isdisjoint({category, id_, ACRONYM})
        index = MentionIndex.read(connection, settings)
        assert index.properties.keys() & {category, id_, ACRONYM, RELATED} == {ACRONYM, RELATED}
        for properties in (None, {category, id_, ACRONYM}):
            mentions = find_with_index(connection, text, index, properties)
            assert [(text[m.start : m.end], m.by) for m in mentions] == [
                ("ID7", MentionMatchedBy.ID),
                ("lung heart", MentionMatchedBy.NAME),
            ]
        assert connection.execute("SELECT count(*) FROM mention_name").fetchone() == (2,)


def test_id_sub_properties(data_dir: Path) -> None:
    """Check that a value of an ID property's sub-property is an ID, though its values are no names."""
    chosen = {"ID_PROPERTIES": [f"{EX}id"]}
    settings = make_settings(chosen)
    asyncio.run(build_async(settings, repeated(f"{EX}code", "ID7"), sub_properties=[(f"{EX}code", f"{EX}id")]))
    with closing(connect(settings, 1)) as connection:
        (mention,) = find_mentions(connection, "ID7", settings=chosen)
        assert f"{EX}code" not in MentionIndex.read(connection, settings).properties
    assert (mention.by, len(mention.entities)) == (MentionMatchedBy.ID, 2)


def test_tied_ids(data_dir: Path) -> None:
    """Check that a text that's the exact IRI or CURIE of some of the entities that share an ID mentions only those."""
    upper, lower, other = f"{EX}Disease", f"{EX}disease", f"{EX}Other"
    values = [(iri, LABEL, "x", None) for iri in (upper, lower)]
    settings = make_settings()
    build(settings, [*values, (other, f"{OBO_IN_OWL}id", "ex:Disease", None)])
    text = f"ex:Disease ex:disease ex:DISEASE {upper} {lower} {EX}DISEASE"
    with closing(connect(settings, 1)) as connection:
        mentions = find_mentions(connection, text)
    assert [([entity.iri for entity in m.entities], m.by) for m in mentions] == [
        ([upper], MentionMatchedBy.CURIE),
        ([lower], MentionMatchedBy.CURIE),
        ([upper, other, lower], MentionMatchedBy.ID),
        ([upper], MentionMatchedBy.IRI),
        ([lower], MentionMatchedBy.IRI),
        ([upper, lower], MentionMatchedBy.ID),
    ]


def find_counting_steps(connection: sqlite3.Connection, text: str, index: MentionIndex) -> tuple[list[Mention], int]:
    """Return the mentions in a text, and the steps SQLite took to find them."""
    ticks = itertools.count()
    connection.set_progress_handler(lambda: next(ticks) < 0, 1)
    try:
        mentions = find_with_index(connection, text, index)
    finally:
        connection.set_progress_handler(None, 1)
    return mentions, next(ticks)


def test_shared_id_work(data_dir: Path) -> None:
    """Check that the work for an ID, however many spellings of it a text has, doesn't grow with the entities it's of.

    One of them has it as its CURIE, and is found though it's past the first `MAX_ENTITIES`.
    """
    settings = make_settings()
    text = " ".join(map("".join, itertools.product("eE", "xX", ":", "zZ", "yY", "wW")))
    steps = []
    for generation, count in enumerate((2 * MAX_ENTITIES, 20 * MAX_ENTITIES), 1):
        shared: list[Value] = [(f"{EX}{n}", f"{OBO_IN_OWL}id", "ex:zyw", None) for n in range(count)]
        asyncio.run(build_async(settings, [*shared, (f"{EX}zyw", LABEL, "last", None)], generation))
        with closing(connect(settings, generation)) as connection:
            index = MentionIndex.read(connection, settings)
            (first, *others), took = find_counting_steps(connection, text, index)
        steps.append(took)
        assert found(text, [first]) == [("ex:zyw", ["zyw"])]
        assert (first.by, first.more) == (MentionMatchedBy.CURIE, False)
        assert len(others) == 2**5 - 1
        assert {(m.by, len(m.entities), m.more) for m in others} == {(MentionMatchedBy.ID, MAX_ENTITIES, True)}
    assert steps[1] < steps[0] * 1.1


@pytest.mark.parametrize("count", [MAX_ENTITIES, MAX_ENTITIES + 1])
def test_shared_id_limit(data_dir: Path, count: int) -> None:
    """Check that an ID gives at most `MAX_ENTITIES` entities, and says if there are more."""
    settings = make_settings()
    build(settings, [(f"{EX}{n}", f"{OBO_IN_OWL}id", "ZZ:1", None) for n in range(count)])
    with closing(connect(settings, 1)) as connection:
        (mention,) = find_mentions(connection, "ZZ:1")
    assert (len(mention.entities), mention.more) == (MAX_ENTITIES, count > MAX_ENTITIES)


def test_shared_stop_word_work(data_dir: Path) -> None:
    """Check that the values of a name whose case matters are read once, in however many cases a text has it."""
    settings = make_settings()
    build(settings, [(f"{EX}{n}", LABEL, "with the", None) for n in range(20 * MAX_ENTITIES)])
    cases = list(map("".join, itertools.product("wW", "iI", "tT", "hH", " ", "tT", "hH", "eE")))
    with closing(connect(settings, 1)) as connection:
        index = MentionIndex.read(connection, settings)
        none, once = find_counting_steps(connection, "With the", index)
        mentions, often = find_counting_steps(connection, ", ".join(cases), index)
    assert none == []
    assert [(m.start, len(m.names), m.more) for m in mentions] == [(0, MAX_ENTITIES, True)]
    assert often < once * 1.5


def test_longest_then_leftmost(data_dir: Path) -> None:
    """Check the choice among overlapping matches: the longest, then the leftmost, and any shorter one that fits."""
    settings = make_settings()
    names = ["aaa", "aaa bbb ccc", "bbb ccc ddd eee", "fff ggg", "ggg hhh", "i i j", "j kkkkkkkkkk"]
    build(settings, [(f"{EX}{n}", LABEL, name, None) for n, name in enumerate(names)])
    text = "aaa bbb ccc ddd eee; fff ggg hhh; i i j kkkkkkkkkk"
    with closing(connect(settings, 1)) as connection:
        assert found(text, find_mentions(connection, text)) == [
            ("aaa", ["0"]),
            ("bbb ccc ddd eee", ["2"]),
            ("fff ggg", ["3"]),
            ("i i j", ["5"]),  # the longest in tokens, not characters
        ]


def test_part_of_a_character(data_dir: Path) -> None:
    """Check that a match doesn't start or end within a character that folds to several."""
    settings = make_settings()
    names = {"Dose": "dose 1", "Half": "dose ½", "Cups": "2 cups"}
    build(settings, [(f"{EX}{entity}", LABEL, name, None) for entity, name in names.items()])
    with closing(connect(settings, 1)) as connection:
        assert found("dose ½", find_mentions(connection, "dose ½")) == [("dose ½", ["Half"])]
        assert find_mentions(connection, "dose ¼, ½ cups") == []


def test_parts_of_identifiers(data_dir: Path) -> None:
    """Check that an ID isn't found within a longer one: with an empty prefix, a CURIE is the end of others."""
    settings = make_settings()
    seizure, part_of = f"{DEFAULT}default#0001250", f"{EX}part_of"
    values: list[Value] = [
        (seizure, LABEL, "seizure", None),
        (part_of, f"{OBO_IN_OWL}id", "part_of", None),
        (f"{EX}Merged", ALTERNATIVE, "EC:1.1", None),
        (f"{EX}Merged", ALTERNATIVE, "HP:0000123", None),
    ]
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        assert find_mentions(connection, "MP:0001250 MP::0001250 proper_part_of part_of_x EC:1.1.2 x:HP:0000123") == []
        text = ":0001250 (:0001250), part_of. EC:1.1. HP_0000123"
        assert [(*each, m.by) for m in find_mentions(connection, text) for each in found(text, [m])] == [
            (":0001250", [seizure], MentionMatchedBy.CURIE),
            (":0001250", [seizure], MentionMatchedBy.CURIE),
            ("part_of", ["part_of"], MentionMatchedBy.ID),
            ("EC:1.1", ["Merged"], MentionMatchedBy.NAME),
            ("HP_0000123", ["Merged"], MentionMatchedBy.NAME),
        ]


def test_bounds(data_dir: Path) -> None:
    """Check that names too long are left out, and a name on many entities gives some, and says there are more."""
    settings = make_settings()
    longest = " ".join(["word"] * MAX_NAME_TOKENS)
    values: list[Value] = [
        (f"{EX}Longest", LABEL, longest, None),
        (f"{EX}Longer", LABEL, f"longer {longest}", None),
        (f"{EX}Wide", LABEL, "w" * MAX_KEY_CHARS, None),
        (f"{EX}Spaced", LABEL, "spaced out".center(MAX_VALUE_CHARS), None),
        (f"{EX}Sparse", LABEL, "too spaced out".center(MAX_VALUE_CHARS + 1), None),
        *((f"{EX}{n}", LABEL, "common", None) for n in range(MAX_ENTITIES + 1)),
        *((f"{EX}{n}", LABEL, "shared", None) for n in range(MAX_ENTITIES)),
    ]
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        assert found(longest, find_mentions(connection, longest)) == [(longest, ["Longest"])]
        (after,) = find_mentions(connection, f"longer {longest}")
        assert after.start == len("longer ")
        assert find_mentions(connection, "w" * MAX_KEY_CHARS) == []
        assert found("too spaced out", find_mentions(connection, "too spaced out")) == [("spaced out", ["Spaced"])]
        (common, shared) = find_mentions(connection, "common, shared")
        assert (len(common.entities), len(common.names), common.more) == (MAX_ENTITIES, MAX_ENTITIES, True)
        assert (len(shared.entities), shared.more) == (MAX_ENTITIES, False)


def test_limit_after_filters(data_dir: Path) -> None:
    """Check that values in another language, or of a short name in another case, can't crowd out those that count."""
    settings = make_settings()
    values: list[Value] = [
        *((f"{EX}{n}", LABEL, "main", "fr") for n in range(MAX_ENTITIES + 1)),
        *((f"{EX}{n}", LABEL, "PH", None) for n in range(MAX_ENTITIES + 1)),
        (f"{EX}Z", LABEL, "main", "en"),
        (f"{EX}Z", LABEL, "pH", None),
    ]
    build(settings, values)
    with closing(connect(settings, 1)) as connection:
        mentions = find_mentions(connection, "main pH", language="en-GB")
        assert found("main pH", mentions) == [("main", ["Z"]), ("pH", ["Z"])]
        assert [(len(m.names), m.more) for m in mentions] == [(1, False), (1, False)]
        (both,) = find_mentions(connection, "main")
        assert both.more


def queries(connection: sqlite3.Connection, text: str, index: MentionIndex, language: str | None = None) -> int:
    """Return how many queries it takes to find the mentions in a text."""
    run: list[str] = []
    connection.set_trace_callback(run.append)
    try:
        find_with_index(connection, text, index, language=language)
    finally:
        connection.set_trace_callback(None)
    return len(run)


def test_terms_cached(built: sqlite3.Connection) -> None:
    """Check that what a term names is read once, also if that's nothing, and again for another index."""
    index = MentionIndex.read(built, make_settings())
    for text, language in (("a heart", None), ("HP:0001250", None), ("Ct", None), ("main", "en"), ("1234", None)):
        assert queries(built, text, index, language) > 0
        assert queries(built, f"{text}, {text}", index, language) == 0
    assert queries(built, "a heart", MentionIndex.read(built, make_settings())) > 0


def test_cached_apart(data_dir: Path) -> None:
    """Check that what's cached for one case, language or option isn't taken for another's."""
    settings = make_settings()
    values: list[Value] = [
        (f"{EX}Acid", LABEL, "pH", None),
        (f"{EX}Page", EXACT, "PH", None),
        (f"{EX}Hand", LABEL, "main", "fr"),
        (f"{EX}Palm", EXACT, "main", "fr"),
        (f"{EX}Chief", EXACT, "main", "en"),
        (f"{EX}Loose", RELATED, "main", None),
        (f"{EX}relation1", LABEL, "main", None),
        (f"{EX}With", LABEL, "with", None),
        (f"{EX}Old", LABEL, "old", None),
        (f"{EX}Disease", LABEL, "x", None),
        (f"{EX}disease", LABEL, "x", None),
    ]
    build(settings, values, deprecated=[f"{EX}Old"])
    calls: list[tuple[str, dict[str, Any]]] = [
        *((text, {}) for text in ("pH", "PH", "ph", "ex:Disease", "ex:disease", "ex:DISEASE")),
        *(("main", options) for options in ({}, {"language": "fr"}, {"language": "en"}, {"language": "de"})),
        *(("main", {"properties": properties}) for properties in ([LABEL], [EXACT], [RELATED], [])),
        ("main", {"types": [CLASS]}),
        ("main", {"include_low_confidence": True}),
        *(("with", {"stop_words": wanted}) for wanted in (True, False)),
        *(("old", {"deprecated": wanted}) for wanted in (True, False)),
    ]
    with closing(connect(settings, 1)) as connection:
        index = MentionIndex.read(connection, settings)
        apart = [
            find_with_index(connection, text, MentionIndex.read(connection, settings), **options)
            for text, options in calls
        ]
        for _ in range(2):
            assert [find_with_index(connection, text, index, **options) for text, options in calls] == apart
    given = [
        (text, *(entity.iri for mention in mentions for entity in mention.entities))
        for (text, _), mentions in zip(calls, apart, strict=True)
    ]
    assert len(set(given)) == len(calls)


def test_cache_bounded(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the cache keeps to its limit, and that languages no name can have add only one entry."""
    monkeypatch.setattr(browl.mentions, "TERM_CACHE_BYTES", 100_000)
    settings = make_settings()
    build(settings, [(f"{EX}{'x' * 500}{n}", LABEL, f"name{n}", None) for n in range(100)])
    with closing(connect(settings, 1)) as connection:
        index = MentionIndex.read(connection, settings)
        for n in range(1000):
            find_with_index(connection, "name1", index, language=f"{n}{'x' * 1000}-us")
        assert index.terms.cache_info().currsize == 1
        assert len(find_with_index(connection, " ".join(f"name{n}" for n in range(100)), index)) == 100
    assert index.terms.currbytes <= 100_000
    assert 10 < index.terms.cache_info().currsize < 100


def test_spellings_cached_briefly(data_dir: Path) -> None:
    """Check that an overlong spelling of an ID that several entities have isn't cached, but still found."""
    settings = make_settings()
    build(settings, [(f"{EX}{n}", OWN, "my ID:1", None) for n in range(2)])
    text = f"my{' ' * MAX_KEY_CHARS}ID:1"
    with closing(connect(settings, 1)) as connection:
        index = MentionIndex.read(connection, settings)
        assert found(text, find_with_index(connection, text, index)) == [(text, ["0", "1"])]
        assert index.terms.cache_info().currsize == 1
        find_with_index(connection, "my ID:1", index)
        assert index.terms.cache_info().currsize == 2


def test_limit(built: sqlite3.Connection) -> None:
    """Check that a lookup reads only so many terms that aren't cached, over all its texts, in their order.

    A match that it doesn't read still hides those within it, cached or not.
    """
    index = MentionIndex.read(built, make_settings())

    def limited(limit: int, *texts: str) -> list[list[str]]:
        lookup = MentionLookup(built, index, index.properties.keys() - index.low_confidence, limit=limit)
        return [[text[each.start : each.end] for each in lookup.find(text)] for text in texts]

    assert limited(1, "lung, lung", "lung, heart") == [["lung", "lung"], ["lung"]]
    assert limited(0, "lung", "a left lung, lung, heart") == [["lung"], ["lung"]]
    assert limited(1, "a left lung, lung, heart") == [["left lung", "lung"]]
    assert limited(0, "a left lung, lung, heart") == [["left lung", "lung"]]
    assert limited(1, "pH PH", "heart") == [["pH"], []]  # a name whose case matters counts once for each


def test_limit_spellings(data_dir: Path) -> None:
    """Check that each spelling of an ID that several entities have counts, and isn't given if it can't be settled."""
    settings = make_settings()
    build(settings, [(iri, LABEL, "x", None) for iri in (f"{EX}Disease", f"{EX}disease")])
    texts = ["ex:Disease", "ex:disease", "ex:Disease"]
    with closing(connect(settings, 1)) as connection:
        lookup = MentionLookup(connection, MentionIndex.read(connection, settings), [], limit=2)
        assert [[entity.iri for each in lookup.find(text) for entity in each.entities] for text in texts] == [
            [f"{EX}Disease"],
            [],
            [f"{EX}Disease"],
        ]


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
    await build_async(settings, VALUES, deprecated=[f"{EX}Crohn"])
    await build_async(settings, [(f"{EX}New", LABEL, "heart", None)], 2)
    reads = []
    read = MentionIndex.read

    def counted(connection: sqlite3.Connection, settings: Settings) -> MentionIndex:
        reads.append(connection)
        return read(connection, settings)

    monkeypatch.setattr(MentionIndex, "read", counted)
    reader = DerivedReader(settings.data_dir, build_keys(settings, HOOKS))
    finder = MentionFinder(reader, settings)
    try:
        for generation, expected in ((1, "Heart"), (1, "Heart"), (2, "New"), (2, "New")):
            assert found("heart", await finder.find(generation, "heart")) == [("heart", [expected])]
        assert len(reads) == 2
        with pytest.raises(NotCurrentError):
            await finder.find(3, "heart")
        assert await finder.find(1, "lung heart", {RELATED}) == []
        (longer,) = await finder.find(1, "lung heart", include_low_confidence=True)
        assert [name.confidence for name in longer.names] == [NameConfidence.LOW]
        text = "main CT"
        assert found(text, await finder.find(1, text)) == [("main", ["Hand"]), ("CT", ["Tomography"])]
        assert found(text, await finder.find(1, text, {EXACT})) == [("CT", ["Tomography"])]
        assert found(text, await finder.find(1, text, language="en")) == [("CT", ["Tomography"])]
        assert await finder.find(1, text, types={INDIVIDUAL}) == []
        assert await finder.find(1, "with the", stop_words=False) == []
        assert await finder.find(1, "Crohn's disease", deprecated=False) == []
        assert len(await finder.find(1, "Crohn's disease")) == 1
    finally:
        reader.close()

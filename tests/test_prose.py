"""Tests for the links to the entities that pages' prose mentions (P-89, `browl.prose`)."""

import html
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from typing import Any

import anyio
import httpx2
import pytest
from fastapi import FastAPI

import browl.mentions
import browl.overview
import browl.prose
from browl import owl
from browl.annotations import AnnotationValue, IRIValue, LiteralValue
from browl.enums import EntityKind, EntityType, JobStage
from browl.mentions import MAX_NAMES, Mention, MentionIndex, MentionLookup
from browl.pages import MAX_IRI_CHARS, MAX_LITERAL_CHARS, MAX_NAME_CHARS, VALUE_FOLD, isolate
from browl.precache.values import OBO_IN_OWL, PROSE_WORDS
from browl.prose import MARKUP_CHARS
from browl.rdf import DCTERMS, IRI, RDF, RDFS, XSD, XSD_ANY_URI, XSD_STRING
from browl.trie import MAX_KEY_CHARS
from tests.helpers import (
    Element,
    Elements,
    TestClient,
    connect,
    derived_stage,
    literals,
    make_app,
    make_settings,
    no_axioms,
    no_value_annotations,
    until,
)

pytestmark = pytest.mark.usefixtures("data_dir")

ONTOLOGY = "http://example.org/onto"
NS = f"{ONTOLOGY}#"
LABEL = f"{RDFS}label"
COMMENT = f"{RDFS}comment"
DESCRIPTION = f"{DCTERMS}description"
EXACT = f"{OBO_IN_OWL}hasExactSynonym"
RELATED = f"{OBO_IN_OWL}hasRelatedSynonym"
ID = f"{OBO_IN_OWL}id"
LONG = f"{NS}long"
"""A property classified as prose by its values alone."""

CLASS = EntityType.CLASS
PREFIXES = {"ex": NS}

type Value = tuple[str, str, str, str | None]  # entity's IRI, property, value, language

VALUES: Sequence[Value] = [
    (f"{NS}Heart_1", LABEL, "heart", "en"),
    (f"{NS}Lung", LABEL, "Lung", "en"),
    (f"{NS}LeftLung", LABEL, "left lung", "en"),
    (f"{NS}TCell", LABEL, "T cell", "en"),
    (f"{NS}TLymphocyte", EXACT, "T-cell", None),
    (f"{NS}Pun", LABEL, "punned", None),
    (f"{NS}Old", LABEL, "old lung", None),
    (f"{NS}Old", EXACT, "heart", None),
    (f"{NS}Older", LABEL, "old lung", None),
    (f"{NS}Main", LABEL, "main", "fr"),
    (f"{NS}Failure", RELATED, "broken heart", None),
    (f"{NS}With", LABEL, "with", None),
    (f"{NS}contains", LABEL, "contains the lung", None),
    (f"{NS}contains", ID, "contains", None),
    (f"{NS}Heart_1", LONG, " ".join(["word"] * PROSE_WORDS), None),
    (ONTOLOGY, LABEL, "The Onto", None),
    (ONTOLOGY, DESCRIPTION, "Short.", None),
]
ENTITIES = [
    *((iri, CLASS) for iri in dict.fromkeys(iri for iri, *_ in VALUES) if iri not in {ONTOLOGY, f"{NS}contains"}),
    (f"{NS}Pun", EntityType.NAMED_INDIVIDUAL),
    (f"{NS}contains", EntityType.OBJECT_PROPERTY),
    *((iri, EntityType.ANNOTATION_PROPERTY) for iri in (LONG, EXACT, DESCRIPTION)),
]
DEPRECATED = [f"{NS}Old", f"{NS}Older"]


class Site:
    """An app that serves `ENTITIES`, whose panels show the annotations a test gives."""

    def __init__(self, app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """Serve no annotations yet."""
        self.app, self.client, self._monkeypatch = app, client, monkeypatch

    def annotate(self, pairs: Sequence[tuple[IRI, AnnotationValue]]) -> None:
        """Make every annotations panel show these."""

        async def fetched(*args: object) -> list[tuple[IRI, AnnotationValue]]:
            return list(pairs)

        self._monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)

    def panel(self, name: str = "Subject") -> str:
        """Return the annotations panel of an entity's page; of the ontology's home page, for ""."""
        if name:
            response = self.client.get("/_browl/hash", params={"path": "/onto", "fragment": name})
        else:
            response = self.client.get("/onto")
        assert response.status_code == 200
        _, _, rest = response.text.partition('<section class="annotations panel"')
        return rest.partition("</section>")[0]

    def show(self, text: str, name: str = "Subject", property_: str = COMMENT, language: str | None = None) -> str:
        """Return the panel of a page with one value."""
        datatype = XSD_STRING if language is None else f"{RDF}langString"
        self.annotate([(IRI(property_), LiteralValue(lexical=text, datatype=IRI(datatype), language=language))])
        return self.panel(name)


@pytest.fixture
def settings() -> Mapping[str, object]:
    """Return the app's settings, which a test can parametrize."""
    return {}


@pytest.fixture
def site(settings: Mapping[str, object], monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """Yield a site with `VALUES` loaded; `Subject` is a class that no text mentions."""
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    app = make_app(settings=settings)
    with TestClient(app) as client:
        load(app, client, VALUES)
        yield Site(app, client, monkeypatch)


def load(
    app: FastAPI,
    client: TestClient,
    values: Sequence[Value],
    names: Mapping[str, tuple[str | None, str | None]] | None = None,
    sub_properties: Sequence[tuple[str, str]] = (),
) -> None:
    """Load a derived database of the values, and of `ENTITIES` and `Subject`."""
    listed = [*ENTITIES, (f"{NS}Subject", CLASS)]
    known = {ONTOLOGY, *(iri for iri, _ in listed)}
    listed += [(iri, CLASS) for iri in dict.fromkeys(iri for iri, *_ in values) if iri not in known]
    if names is None:
        names = {iri: (value, None) for iri, property_, value, _ in values if property_ == LABEL}
        names = {iri: (name, f"ex:{iri.removeprefix(NS)}") for iri, (name, _) in names.items() if iri != ONTOLOGY}
    stage = derived_stage(
        listed,
        ONTOLOGY,
        "The Onto",
        names=names,
        annotation_values=values,
        sub_properties=sub_properties,
        deprecated=DEPRECATED,
    )
    app.state.jobs.register(JobStage.PRE_CACHING, stage)
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)


def mentions(panel: str) -> list[tuple[str, str]]:
    """Return a panel's links in prose, as (text, the entity's local name), and choices, as (text, "?")."""
    found = []
    for each in Elements(panel).all:
        if in_value(each) and each.tag == "a":
            found.append((each.text, str(each.attrs["href"]).partition("#")[2]))
        elif in_value(each) and each.tag == "button":
            found.append((each.text, "?"))
    return found


def value_elements(panel: str) -> list[Element]:
    """Return the elements that hold a panel's literals."""
    return Elements(panel).tagged("bdi", class_="value")


def in_value(element: Element) -> bool:
    """Return whether an element is directly in a literal's text."""
    return element.parent is not None and element.parent.attrs.get("class") == "value"


def choices(panel: str) -> list[list[str]]:
    """Return the text of each item of each of a panel's lists of choices."""
    lists: list[list[str]] = []
    for each in Elements(panel).all:
        if each.attrs.get("class") == "mention-choices":
            lists.append([])
        elif each.tag == "li" and lists:  # the boxes come after the panel's own lists, its folds
            lists[-1].append(each.words)
    return lists


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The Heart_1 and lung.", [("Heart_1", "Heart_1"), ("lung", "Lung")]),
        (f"See {NS}Lung, ex:Lung", [(f"{NS}Lung", "Lung"), ("ex:Lung", "Lung")]),
        ("a left  lung", [("left  lung", "LeftLung")]),
        ("a t-cell", [("t-cell", "?")]),
        ("is punned", [("punned", "Pun")]),
        ("with", [("with", "With")]),
        ("it contains", [("contains", "contains")]),
        ("a broken heart", [("heart", "Heart_1")]),  # not the related synonym
        ("nothing", []),
    ],
)
def test_mentions_linked(site: Site, text: str, expected: list[tuple[str, str]]) -> None:
    """Check that IRIs, CURIEs, IDs, labels and exact synonyms link, on an entity's page and the home page.

    A punned IRI is one entity; a name through a low-confidence property isn't linked.
    """
    for name in ("Subject", ""):
        panel = site.show(text, name)
        assert mentions(panel) == expected
        (value,) = value_elements(panel)
        assert value.text == text


def test_tooltip(site: Site) -> None:
    """Check that a link's tooltip is the entity's name, isolated because it can hold bidirectional overrides, or none.

    There's none if the name is the text.
    """
    links = [each for each in Elements(site.show("Lung, lung, ex:Lung")).all if in_value(each)]
    assert [each.attrs.get("title") for each in links] == [None, isolate("Lung"), isolate("Lung")]


@pytest.mark.parametrize("name", ["Subject", ""])
def test_choice(site: Site, name: str) -> None:
    """Check an ambiguous mention: a button, whose name has the text, opens a list of the entities.

    Mentions of the same ones share it.
    """
    panel = site.show("A T cell is a T-cell.", name)
    page = Elements(panel)
    buttons = page.tagged("button", class_="mention")
    assert [each.attrs["aria-label"] for each in buttons] == ["T cell: choose an entity", "T-cell: choose an entity"]
    assert {each.attrs["popovertarget"] for each in buttons} == {"mention-1"}
    box = page.by_id("mention-1")
    assert "popover" in box.attrs
    assert box.parent is None  # in the panel itself, not in a value
    assert choices(panel) == [["T cell ex:TCell · Class", f"{NS}TLymphocyte {NS}TLymphocyte · Class"]]
    links = [each for each in page.tagged("a") if each.parent is not None and each.parent.tag == "li"]
    assert [each.attrs["href"] for each in links] == ["/onto#TCell", "/onto#TLymphocyte"]
    assert ["autofocus" in each.attrs for each in links] == [True, False]


def test_two_choices(site: Site) -> None:
    """Check that each button opens its own entities' list, on a page with several."""
    load(site.app, site.client, [*VALUES, (f"{NS}Lung", EXACT, "punned", None)])
    panel = site.show("punned, T cell, punned")
    page = Elements(panel)
    targets = [str(each.attrs["popovertarget"]) for each in page.tagged("button", class_="mention")]
    assert targets == ["mention-1", "mention-2", "mention-1"]
    assert len(choices(panel)) == 2
    assert ("ex:Pun" in page.by_id("mention-1").text, "ex:Pun" in page.by_id("mention-2").text) == (True, False)
    assert ("ex:TCell" in page.by_id("mention-1").text, "ex:TCell" in page.by_id("mention-2").text) == (False, True)


def test_choices_by_language(site: Site) -> None:
    """Check that the same word in two languages has two lists, if it names other entities."""
    banks = [("Rive", "fr"), ("Finance", "fr"), ("River", "en"), ("Money", "en")]
    load(site.app, site.client, [*VALUES, *((f"{NS}{id_}", LABEL, "bank", language) for id_, language in banks)])
    text = IRI(f"{RDF}langString")
    site.annotate([(IRI(COMMENT), LiteralValue(lexical="bank", datatype=text, language=tag)) for tag in ("en", "fr")])
    panel = site.panel()
    page = Elements(panel)
    lists = {
        value.attrs["lang"]: page.by_id(str(button.attrs["popovertarget"])).text
        for button in page.tagged("button", class_="mention")
        if (value := button.parent) is not None
    }
    assert {tag: {id_ for id_, _ in banks if f"ex:{id_} " in text} for tag, text in lists.items()} == {
        "en": {"River", "Money"},
        "fr": {"Rive", "Finance"},
    }


def test_own_entity(site: Site) -> None:
    """Check that the page's own entity isn't linked, nor a name within its name, and is "this page" in a choice."""
    assert mentions(site.show("The left lung, or lung", "LeftLung")) == [("lung", "Lung")]
    assert mentions(site.show("ex:Lung or Lung", "Lung")) == []
    panel = site.show("a T cell", "TCell")
    assert mentions(panel) == [("T cell", "?")]
    ((own, other),) = choices(panel)
    assert own == "T cell (this page) ex:TCell · Class"
    assert other.startswith(f"{NS}TLymphocyte")
    linked = [each for each in Elements(panel).tagged("a") if each.parent is not None and each.parent.tag == "li"]
    assert [("autofocus" in each.attrs, each.attrs["href"]) for each in linked] == [(True, "/onto#TLymphocyte")]


def test_pun_in_choice(site: Site) -> None:
    """Check that a punned IRI is one choice, with its types."""
    load(site.app, site.client, [*VALUES, (f"{NS}Lung", EXACT, "punned", None)])
    assert choices(site.show("punned")) == [["punned ex:Pun · Class, Named individual", "Lung ex:Lung · Class"]]


OLD_TEXT = f"heart, old lung, ex:Old, {NS}Old"


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, [("heart", "Heart_1")]),
        (
            {"LINK_DEPRECATED": True},
            [("heart", "Heart_1"), ("old lung", "?"), ("ex:Old", "Old"), (f"{NS}Old", "Old")],
        ),
    ],
    ids=["off", "on"],
)
def test_deprecated(site: Site, expected: list[tuple[str, str]]) -> None:
    """Check that a deprecated entity is left out if a current one is named too, and else linked only by a setting.

    A mention that names nothing that's linked still hides what's within it. The text isn't struck through.
    """
    panel = site.show(OLD_TEXT)
    assert mentions(panel) == expected
    if len(expected) > 1:
        assert choices(panel) == [
            ["old lung (deprecated) ex:Old · Class", "old lung (deprecated) ex:Older · Class"],
        ]
    assert not [each for each in Elements(panel).tagged("s") if each.parent is not None and in_value(each.parent)]
    # Left out, it leaves only the page's own.
    assert mentions(site.show("heart", "Heart_1")) == []


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, ["with", "ex:Lung", "Heart_1", f"{NS}Lung", "contains the lung"]),
        ({"LINK_NAMES": False}, ["ex:Lung", "Heart_1", f"{NS}Lung", "contains"]),
        ({"LINK_STOP_WORDS": False}, ["ex:Lung", "Heart_1", f"{NS}Lung", "contains the lung"]),
        (
            {"LINK_ENTITY_TYPES": ["class", "named_individual"]},
            ["with", "ex:Lung", "Heart_1", f"{NS}Lung", "lung"],
        ),
        ({"LINK_ENTITY_TYPES": []}, []),
    ],
    ids=["default", "no names", "no stop words", "no properties", "no types"],
)
def test_settings(site: Site, expected: list[str]) -> None:
    """Check what each setting leaves out; names of types left out don't hide others."""
    panel = site.show(f"with ex:Lung Heart_1 {NS}Lung contains the lung")
    assert [text for text, _ in mentions(panel)] == expected


@pytest.mark.parametrize("settings", [{"LINK_STOP_WORDS": False}])
def test_stop_words_hide_nothing(site: Site) -> None:
    """Check that a name of stop words that isn't linked doesn't keep one that overlaps it from being linked."""
    load(
        site.app, site.client, [*VALUES, (f"{NS}With", EXACT, "with the", None), (f"{NS}Lung", EXACT, "the lung", None)]
    )
    assert mentions(site.show("with the lung")) == [("the lung", "Lung")]


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, ["code", "acronym", "exact", "label"]),
        ({"LINK_NAME_PROPERTIES": ["oboInOwl:hasExactSynonym"]}, ["acronym", "exact"]),
        ({"LINK_NAME_PROPERTIES": [f"{NS}code", "oboInOwl:hasRelatedSynonym"]}, ["code", "related"]),
        ({"LINK_NAME_PROPERTIES": [f"{NS}none"]}, []),
        ({"BLOCKED_LINK_NAME_PROPERTIES": ["oboInOwl:hasExactSynonym"]}, ["code", "label"]),
        ({"BLOCKED_LINK_NAME_PROPERTIES": [f"{NS}acronym", f"{NS}none"]}, ["code", "exact", "label"]),
        (
            {
                "LINK_NAME_PROPERTIES": ["oboInOwl:hasExactSynonym", "rdfs:label"],
                "BLOCKED_LINK_NAME_PROPERTIES": [f"{NS}acronym"],
            },
            ["exact", "label"],
        ),
    ],
    ids=["guessed", "sub-property", "low confidence", "unknown", "blocked", "sub-property blocked", "both"],
)
def test_name_properties(
    site: Site, settings: Mapping[str, list[str]], expected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Check which properties' names are linked: the chosen ones, else the guessed; and never the blocked.

    A listed one, chosen or blocked, that has no names to link is logged, and kept. IDs are linked whatever is listed.
    """
    properties = {"code": f"{NS}code", "acronym": f"{NS}acronym", "exact": EXACT, "related": RELATED, "label": LABEL}
    values = [(f"{NS}Named_{name}", property_, name, None) for name, property_ in properties.items()]
    load(site.app, site.client, values, sub_properties=[(f"{NS}acronym", EXACT)])
    panel = site.show(f"{', '.join(properties)}, {NS}Named_code")
    assert [text for text, _ in mentions(panel)] == [*expected, f"{NS}Named_code"]
    unmatched = {
        setting: tuple(name for name in settings.get(setting, ()) if name == f"{NS}none")
        for setting in ("LINK_NAME_PROPERTIES", "BLOCKED_LINK_NAME_PROPERTIES")
    }
    warned = [each.args for each in caplog.records if each.name == browl.mentions.__name__]
    assert warned == [(setting, name) for setting, names in unmatched.items() for name in names]
    with closing(connect(make_settings(), 2)) as connection:  # the site's fixture loaded the first
        assert site.app.state.mentions.index(2, connection).unmatched == unmatched


@pytest.mark.parametrize(
    ("settings", "expected"),
    [({}, []), ({"LINK_ENTITY_TYPES": ["ontology"]}, [("The Onto", "")])],
    ids=["default", "on"],
)
def test_ontology(site: Site, expected: list[tuple[str, str]]) -> None:
    """Check that the ontology itself is linked only by a setting, and never on its own page."""
    assert mentions(site.show("The Onto", "Lung")) == expected
    assert mentions(site.show("The Onto", "")) == []


def test_language(site: Site) -> None:
    """Check that a name in another language than the value's isn't linked."""
    assert mentions(site.show("main", language="en")) == []
    assert mentions(site.show("main", language="fr")) == [("main", "Main")]
    assert mentions(site.show("main")) == [("main", "Main")]


def test_only_prose(site: Site) -> None:
    """Check that only prose properties' literals are linked: built in, or classified so, and folded values too."""
    assert mentions(site.show("lung", property_=EXACT)) == []
    assert mentions(site.show("lung", property_=LONG)) == [("lung", "Lung")]
    assert mentions(site.show("lung", property_=DESCRIPTION)) == [("lung", "Lung")]
    count = VALUE_FOLD.most + 1
    site.annotate(literals(COMMENT, (f"lung {n}" for n in range(count))))
    assert mentions(site.panel()) == [("lung", "Lung")] * count


def test_prose_properties(site: Site) -> None:
    """Check that properties are prose as classified, and a built-in one that wasn't classified too."""
    settings = make_settings()
    with closing(connect(settings, 1)) as connection:
        listed = {iri for (iri,) in connection.execute("SELECT iri FROM search_property")}
        prose = MentionIndex.read(connection, settings).prose
    assert DESCRIPTION in listed  # though only the ontology has it
    assert COMMENT not in listed
    assert {LONG, DESCRIPTION, COMMENT} <= prose
    assert prose.isdisjoint({LABEL, EXACT, f"{NS}unknown"})


def test_values_shown_as_iris(site: Site) -> None:
    """Check that a value shown as an IRI is left as it is."""
    site.annotate(
        [
            (IRI(COMMENT), IRIValue(iri=IRI(f"{NS}Lung"))),
            (IRI(COMMENT), LiteralValue(lexical=f"{NS}Heart_1", datatype=IRI(XSD_ANY_URI))),
        ]
    )
    panel = site.panel()
    assert mentions(panel) == []
    assert panel.count('href="/onto#') == 2


def test_axiom_annotations_unlinked(site: Site) -> None:
    """Check that prose in an axiom annotation isn't linked, while the value it's on is."""
    note = owl.Annotation(
        property=owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(COMMENT)),
        value=owl.Literal(lexical="the lung", datatype=IRI(XSD_STRING)),
    )
    site.annotate([(IRI(COMMENT), LiteralValue(lexical="a heart", datatype=IRI(XSD_STRING), annotations=(note,)))])
    panel = site.panel()
    assert mentions(panel) == [("heart", "Heart_1")]
    assert '<bdi class="value">the lung</bdi>' in panel


HOSTILE = '<b title="x">&amp;\'"'


def test_escaped(site: Site) -> None:
    """Check that the ontology's text is escaped: around links, in them, and in names, CURIEs and tooltips."""
    evil = f"{NS}Evil"
    values = [
        *VALUES,
        (evil, EXACT, "<i>x</i>", None),
        (evil, EXACT, "<u>both</u>", None),
        (f"{NS}Lung", EXACT, "<u>both</u>", None),
    ]
    names: dict[str, tuple[str | None, str | None]] = {evil: (HOSTILE, f"ex:{HOSTILE}")}
    load(site.app, site.client, values, names)
    text = '<script>alert("1")</script> <i>x</i> & <u>both</u>'
    panel = site.show(text)
    page = Elements(panel)
    assert not {"script", "b", "i", "u"} & {each.tag for each in page.all}
    (value,) = value_elements(panel)
    assert value.text == text
    (link,) = [each for each in page.tagged("a") if in_value(each)]
    assert (link.text, link.attrs["title"]) == ("<i>x</i>", isolate(HOSTILE))
    (button,) = page.tagged("button", class_="mention")
    assert button.attrs["aria-label"] == "<u>both</u>: choose an entity"
    escaped = str(html.escape(HOSTILE))
    assert escaped.replace("&#x27;", "&#39;").replace("&quot;", "&#34;") in panel
    ((evil_choice, _),) = choices(panel)
    # `visible_iri` shows a CURIE's spaces encoded.
    assert evil_choice == f"{HOSTILE} ex:{HOSTILE.replace(' ', '%20')} · Class"


def test_quote_escaped(site: Site) -> None:
    """Check that a quote in an ambiguous mention can't end its button's label."""
    text = 'a" onclick="x'
    load(site.app, site.client, [*VALUES, *((f"{NS}{id_}", EXACT, text, None) for id_ in ("Lung", "TCell"))])
    (button,) = Elements(site.show(text)).tagged("button", class_="mention")
    assert button.attrs["aria-label"] == f"{text}: choose an entity"
    assert "onclick" not in button.attrs


def test_long_curie_cut(site: Site) -> None:
    """Check that a huge CURIE is cut short in a choice."""
    names: dict[str, tuple[str | None, str | None]] = {f"{NS}TCell": ("T cell", f"ex:{'n' * MAX_IRI_CHARS}")}
    load(site.app, site.client, VALUES, names)
    codes = [each.text for each in Elements(site.show("T cell")).tagged("code") if each.text.startswith("ex:")]
    assert [len(code) for code in codes] == [MAX_IRI_CHARS]


def test_long_tooltip_cut(site: Site) -> None:
    """Check that a huge name is cut short in a tooltip."""
    load(site.app, site.client, VALUES, {f"{NS}Lung": ("n" * (MAX_NAME_CHARS + 1), None)})
    (link,) = [each for each in Elements(site.show("lung")).tagged("a") if in_value(each)]
    assert len(str(link.attrs["title"])) == len(isolate("n" * MAX_NAME_CHARS))


KEPT = MAX_LITERAL_CHARS - 1  # of a value cut short, before the "…"


@pytest.mark.parametrize(
    ("before", "text", "expected"),
    [
        (KEPT - 4, "lung", [("lung", "Lung")]),
        (KEPT - 3, "lung", []),
        (KEPT - 4, "lungs", []),  # the token goes on past the cut
        (KEPT - 4, "left lung", []),  # "left" is shown, "lung" isn't
        (KEPT - 4, "Lung heart", [("Lung", "Lung")]),
        (KEPT - 4, "ex:Lung", []),
    ],
)
def test_cut(site: Site, before: int, text: str, expected: list[tuple[str, str]]) -> None:
    """Check that a value cut short has only the links that are wholly shown."""
    lexical = "." * (before - 1) + " " + text + " " + "." * MAX_LITERAL_CHARS
    panel = site.show(lexical)
    assert mentions(panel) == expected
    (value,) = value_elements(panel)
    assert value.text == f"{lexical[:KEPT]}…"


def test_cut_longer_name(site: Site) -> None:
    """Check that a name isn't linked at the cut when it's the start of a longer one that isn't wholly shown."""
    load(site.app, site.client, [*VALUES, (f"{NS}Lobe", LABEL, "lung lobe", None)])
    before = "." * (KEPT - 5) + " "
    assert mentions(site.show(f"{before}lung lobe {before}")) == []
    assert mentions(site.show(f"{before}lung love {before}")) == [("lung", "Lung")]


def test_long_value_read_in_part(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that no more of a huge value is looked up than what's shown and the margin."""
    read: list[int] = []
    find = MentionLookup.find

    def recorded(self: MentionLookup, text: str, language: str | None = None) -> list[Mention]:
        read.append(len(text))
        return find(self, text, language)

    monkeypatch.setattr(MentionLookup, "find", recorded)
    site.show("lung " * 100_000)
    assert read == [KEPT + MAX_KEY_CHARS]


def test_page_limit(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that prose past the page's limit is shown whole, without links, in the page's order.

    Prose that fills the limit exactly is within it. Values that aren't prose don't count.
    """
    monkeypatch.setattr(browl.prose, "MAX_PROSE_CHARS", len("lung") + len("lung 1"))
    site.annotate(
        [*literals(EXACT, ["a long synonym, not prose"]), *literals(COMMENT, ["lung 1", "lung 2", "lung 3", "lung"])]
    )
    panel = site.panel()
    in_order = [each.text for each in value_elements(panel) if each.text.startswith("lung")]
    assert in_order == ["lung", "lung 1", "lung 2", "lung 3"]
    assert mentions(panel) == [("lung", "Lung")] * 2


def test_many_entities(site: Site) -> None:
    """Check that a mention of more entities than are listed has a choice of the first, and says that there are more."""
    many = [(f"{NS}Many{n}", LABEL, "many", None) for n in range(MAX_NAMES + 1)]
    load(site.app, site.client, [*VALUES, *many, *((iri, EXACT, "most", None) for iri, *_ in many[1:])])
    panel = site.show("many")
    assert mentions(panel) == [("many", "?")]
    assert [len(each) for each in choices(panel)] == [MAX_NAMES]
    assert "There are more" in panel
    panel = site.show("most")
    assert [len(each) for each in choices(panel)] == [MAX_NAMES]
    assert "There are more" not in panel


def test_one_of_many(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a mention that can name others too isn't a link, even if only one entity is listed."""
    monkeypatch.setattr(browl.mentions, "MAX_NAMES", 1)
    panel = site.show("T cell")
    assert mentions(panel) == [("T cell", "?")]
    assert [len(each) for each in choices(panel)] == [1]
    assert "There are more" in panel


@pytest.mark.parametrize("settings", [{}, {"LINK_DEPRECATED": True}], ids=["off", "on"])
def test_current_among_many_deprecated(site: Site) -> None:
    """Check that a current entity is linked however many deprecated ones share its name."""
    old = [(iri, EXACT, "lungs", None) for iri in DEPRECATED] * MAX_NAMES
    load(site.app, site.client, [*VALUES, *old, (f"{NS}Lung", EXACT, "lungs", None)])
    assert mentions(site.show("lungs")) == [("lungs", "Lung")]


def test_choices_order(site: Site) -> None:
    """Check that a choice lists first the entities with the text as their display name, then the others by name."""
    masses = [("A", "lung mass"), ("B", "Breast mass"), ("C", "Mass"), ("D", "mass effect")]
    values = [
        (f"{NS}{id_}", property_, value, None)
        for id_, name in masses
        for property_, value in ((LABEL, name), (EXACT, "mass"))
    ]
    load(site.app, site.client, [*VALUES, *values])
    ((*listed,),) = choices(site.show("a mass"))
    assert [each.partition(" ex:")[0] for each in listed] == ["Mass", "Breast mass", "lung mass", "mass effect"]


def cost(*entities: tuple[str, str]) -> int:
    """Return what links to entities, or a list of them, cost, given their URLs' ends and names."""
    return sum(MARKUP_CHARS + len(f"/onto#{end}") + len(name) for end, name in entities)


T_CELLS = cost(("TCell", "T cell"), ("TLymphocyte", f"{NS}TLymphocyte"))


@pytest.mark.parametrize(
    ("budget", "linked"),
    [
        (LUNG := cost(("Lung", "Lung")), 1),
        (LUNG + MARKUP_CHARS + T_CELLS - 1, 1),  # the list doesn't fit, so it isn't cut
        (LUNG + MARKUP_CHARS + T_CELLS, 2),
        (LUNG + 2 * MARKUP_CHARS + T_CELLS, 3),  # a repeated choice costs only its button
        (2 * LUNG + 2 * MARKUP_CHARS + T_CELLS, 4),
    ],
)
def test_link_budget(site: Site, monkeypatch: pytest.MonkeyPatch, budget: int, linked: int) -> None:
    """Check that a page's links and choices, over all its values, stop at the first that its budget doesn't cover.

    What's left is text, though a later one would fit.
    """
    monkeypatch.setattr(browl.prose, "MAX_LINK_CHARS", budget)
    texts = ["1 lung", "2 T cell", "3 T-cell", "4 lung"]
    site.annotate(literals(COMMENT, texts))
    panel = site.panel()
    assert [text for text, _ in mentions(panel)] == ["lung", "T cell", "T-cell", "lung"][:linked]
    assert [len(each) for each in choices(panel)] == [2] * (linked > 1)
    assert [each.text for each in value_elements(panel)] == texts


def test_link_reads_bounded(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that no more entities' links are read than about as many as the page's characters suffice for."""
    values = [(f"{NS}Many{n}_{entity}", EXACT, f"many{n}", None) for n in range(10) for entity in range(3)]
    load(site.app, site.client, [*VALUES, *values])
    monkeypatch.setattr(browl.prose, "MAX_LINK_CHARS", 7 * MARKUP_CHARS)
    read: list[int] = []
    links = browl.prose.read_entity_links

    def recorded(connection: Any, iris: Iterable[IRI], *args: Any) -> Any:
        wanted = list(iris)
        read.append(len(wanted))
        return links(connection, wanted, *args)

    monkeypatch.setattr(browl.prose, "read_entity_links", recorded)
    panel = site.show(" ".join(f"many{n}" for n in range(10)))
    assert read == [9]  # three choices' entities: the third exceeds it
    assert [len(each) for each in choices(panel)] == [3]


def test_page_size(site: Site) -> None:
    """Check that prose full of a short name with a huge IRI doesn't make a huge page."""
    iri = f"{NS}Q{'x' * 2000}"
    load(site.app, site.client, [*VALUES, (iri, EXACT, "q", None)])
    site.annotate(literals(COMMENT, (f"{'q ' * 490}{n}" for n in range(20))))
    panel = site.panel()
    assert 0 < len(mentions(panel)) < 100
    assert len(panel) < 1.5 * browl.prose.MAX_LINK_CHARS


def test_lookups_shared(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a common name in another case is read once, in however many values a page has it, and then never.

    Each reading goes through every one of its values.
    """
    load(site.app, site.client, [*VALUES, *((f"{NS}Aluminum{n}", LABEL, "al", None) for n in range(100))])
    read: list[int] = []
    values = MentionLookup._values

    def recorded(self: MentionLookup, term: int, *args: Any) -> Any:
        read.append(term)
        return values(self, term, *args)

    monkeypatch.setattr(MentionLookup, "_values", recorded)
    site.annotate(literals(COMMENT, (f"AL {n}" for n in range(500))))
    assert mentions(site.panel()) == []
    assert len(read) == 1
    site.panel()
    assert len(read) == 1


def test_lookup_limit(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page looks up only so many terms that aren't cached, over its values, so it has more links later.

    A mention that isn't looked up is text, and so are those within it.
    """
    monkeypatch.setattr(browl.prose, "MAX_LOOKUPS", 2)
    site.annotate(literals(COMMENT, ["1 heart, heart", "2 lung, lung", "3 left lung", "4 punned"]))
    everything = [("heart", "Heart_1")] * 2 + [("lung", "Lung")] * 2 + [("left lung", "LeftLung"), ("punned", "Pun")]
    assert mentions(site.panel()) == everything[:4]
    assert mentions(site.panel()) == everything
    load(site.app, site.client, VALUES)  # a new generation starts anew
    assert mentions(site.panel()) == everything[:4]


def test_api_unchanged(site: Site) -> None:
    """Check that the JSON API gives the values as they are, and lists no entity that only prose mentions."""
    text = "A T cell and a lung"
    site.annotate(literals(COMMENT, [text]))
    value = {"type": "literal", "lexical": text, "datatype": XSD_STRING, "language": None, "direction": None}
    for path in ("entity/annotations", "ontology"):
        response = site.client.get(f"/_browl/api/v1/{path}", params={"iri": f"{NS}Subject"})
        assert response.status_code == 200
        body = response.json()
        panel = body if "groups" in body else body["annotations"]
        assert panel["groups"] == [{"property": COMMENT, "values": [value | {"annotations": []}]}]
        assert not re.search(r"mention|segment|choice|#TCell|#Lung", response.text)


@pytest.mark.parametrize("texts", [["a lung"], ["a lung", "2 lungs"]], ids=["one value", "together"])
@pytest.mark.parametrize("long", [True, False])
def test_lookups_limited(site: Site, monkeypatch: pytest.MonkeyPatch, long: bool, texts: Sequence[str]) -> None:
    """Check that a page with long prose waits for its turn, without a thread, while other pages are served.

    One with little prose, all its values together, doesn't wait.
    """
    monkeypatch.setattr(browl.prose, "UNQUEUED_CHARS", sum(map(len, texts)) - long)
    site.annotate(literals(COMMENT, texts))
    limiter: anyio.CapacityLimiter = site.app.state.mention_lookups

    async def wait_then_serve() -> tuple[int, bool]:
        holders = [object() for _ in range(int(limiter.total_tokens))]
        for holder in holders:
            await limiter.acquire_on_behalf_of(holder)
        transport = httpx2.ASGITransport(app=site.app)
        async with httpx2.AsyncClient(transport=transport, base_url=str(site.client.base_url)) as client:
            async with anyio.create_task_group() as group:
                pages: list[httpx2.Response] = []

                async def get() -> None:
                    pages.append(await client.get("/_browl/hash", params={"path": "/onto", "fragment": "Subject"}))

                group.start_soon(get)
                await until(lambda: pages or limiter.statistics().tasks_waiting, "the page to be served or to wait")
                other = await client.get("/_browl/search")
                waited = not pages
                for holder in holders:
                    limiter.release_on_behalf_of(holder)
            return other.status_code, waited and pages[0].status_code == 200

    assert site.client.call(wait_then_serve) == (200, long)
    assert limiter.statistics().borrowed_tokens == 0


def test_no_datatype_limit(site: Site) -> None:
    """Check that a prose property's literal of another datatype, which pre-caching doesn't read, is linked too."""
    site.annotate([(IRI(COMMENT), LiteralValue(lexical="a lung", datatype=IRI(f"{RDF}HTML")))])
    assert mentions(site.panel()) == [("lung", "Lung")]
    site.annotate([(IRI(COMMENT), LiteralValue(lexical="1", datatype=IRI(f"{XSD}integer")))])
    assert mentions(site.panel()) == []

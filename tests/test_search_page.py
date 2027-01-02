"""Tests for the search route (P-20, U-10, DESIGN.md §2.13): the autocomplete fragment and the full results page."""

import html
import html.parser
import re
import sqlite3
import urllib.parse
from collections.abc import Iterator, Sequence
from dataclasses import replace
from typing import Any, NamedTuple

import httpx2
import pytest
from fastapi import FastAPI

from browl import search, search_page
from browl.derived import NotCurrentError
from browl.enums import EntityType, SearchMatchedBy
from browl.pager import page_count
from browl.rdf import IRI
from browl.search import (
    MAX_CHUNKS,
    MAX_QUERY_CHARS,
    SEARCH_LIMIT,
    SearchBusyError,
    SearchHit,
    SearchQuery,
    SearchResults,
    SearchTooLongError,
    SearchUnavailableError,
)
from browl.search_page import (
    COUNT_TO,
    LAST_PAGE,
    MAX_MATCH_CHARS,
    PAGE_SIZE,
    Marked,
    _split,
    marked_length,
    named_hit,
    value_offset,
)
from tests.helpers import Elements, TestClient, derived_stage, fail_with, make_app
from tests.test_trees import loaded

pytestmark = pytest.mark.usefixtures("data_dir")

EX = "http://example.org/"
LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
SYNONYM = "http://www.geneontology.org/formats/oboInOwl#hasExactSynonym"
XREF = "http://www.geneontology.org/formats/oboInOwl#hasDbXref"
DEFINITION = "http://purl.obolibrary.org/obo/IAO_0000115"
SUB_LABEL = f"{EX}subLabel"
SOURCE = f"{EX}source"
LOOSE = f"{EX}loose"
"""An annotation property that's used but not declared."""
SEARCH = "/_browl/search"
ANY_ORDER = ("match", "any-order")
"""The parameter that matches the query's words in any order."""
ENTAILED = ("sub_property_values", "true")
"""The parameter that counts values entailed through sub-properties, as the search page's switch submits it."""

MANY = PAGE_SIZE + 5
"""How many classes named "item …" there are: more than a page."""
LONG = "zebra " + "z" * MAX_MATCH_CHARS
"""A label longer than pages show."""


def ex(name: str) -> str:
    """Return the IRI of a name in `EX`."""
    return f"{EX}{name}"


def search_stage(deprecated: Sequence[str] = ()) -> object:
    """Return a stage with a few named entities, synonyms, an entailed label, a punned IRI, `MANY` items, and prose.

    `deprecated` gives the deprecated IRIs.
    """
    entities = [
        (ex("heart"), EntityType.CLASS),
        (ex("myoblast"), EntityType.CLASS),
        (ex("hasPart"), EntityType.OBJECT_PROPERTY),
        (ex("pun"), EntityType.CLASS),
        (ex("pun"), EntityType.ANNOTATION_PROPERTY),
        (ex("other"), EntityType.CLASS),
        (ex("long"), EntityType.CLASS),
        (ex("alice"), EntityType.NAMED_INDIVIDUAL),
        (ex("Alicia"), EntityType.CLASS),
        (SYNONYM, EntityType.ANNOTATION_PROPERTY),
        (SUB_LABEL, EntityType.ANNOTATION_PROPERTY),
        (XREF, EntityType.ANNOTATION_PROPERTY),
        (SOURCE, EntityType.ANNOTATION_PROPERTY),
        (LOOSE, EntityType.ANNOTATION_PROPERTY),
    ]
    entities += [(ex(f"item{n}"), EntityType.CLASS) for n in range(MANY)]
    values: list[tuple[str, str, str, str | None]] = [
        (ex("heart"), LABEL, "heart muscle", "en"),
        (ex("heart"), SYNONYM, "myocardium", "en"),
        (ex("heart"), SYNONYM, "cardiac muscle tissue", "en"),
        (ex("heart"), XREF, "FMA:7088", None),
        (ex("heart"), LOOSE, "ticker", None),
        (ex("heart"), DEFINITION, "A hollow organ that pumps blood through the circulatory system.", "en"),
        (ex("myoblast"), LABEL, "Myoblast", "en"),
        (ex("hasPart"), LABEL, "has part", "en"),
        (ex("pun"), LABEL, "punned", "en"),
        (ex("other"), SUB_LABEL, "other thing", "en"),
        (ex("long"), LABEL, LONG, "en"),
        (ex("alice"), LABEL, "Alice", "en"),
        (ex("Alicia"), LABEL, "Alicia", "en"),
        (SYNONYM, LABEL, "has exact synonym", "en"),
        (SUB_LABEL, LABEL, "sub-label", "en"),
        (XREF, LABEL, "database cross reference", "en"),
    ]
    values += [(ex(f"item{n}"), LABEL, f"item {n:03}", "en") for n in range(MANY)]
    values += [(ex(f"item{n}"), SOURCE, "RadLex", None) for n in range(3)]  # repeated, so not searched by default
    values.append((SOURCE, LABEL, "source", "en"))
    names: dict[str, tuple[str | None, str | None]] = {
        ex("heart"): ("heart muscle", "ex:heart"),
        ex("myoblast"): ("Myoblast", None),
        ex("hasPart"): ("has part", None),
        ex("pun"): ("punned", None),
        ex("other"): ("other thing", None),
        ex("long"): (LONG, None),
        ex("alice"): ("Alice", None),
        ex("Alicia"): ("Alicia", None),
        SYNONYM: ("has exact synonym", None),
        SUB_LABEL: ("sub-label", None),
        XREF: ("database cross reference", None),
        SOURCE: ("source", None),
        LOOSE: ("used, not declared", None),
    }
    names |= {ex(f"item{n}"): (f"item {n:03}", None) for n in range(MANY)}
    return derived_stage(
        entities,
        names=names,
        annotation_values=values,
        sub_properties=[(SUB_LABEL, LABEL)],
        deprecated=deprecated,
        undeclared=[LOOSE],
    )


@pytest.fixture
def app() -> FastAPI:
    """Return an app that searches labels, then exact synonyms."""
    return make_app(settings={"NAME_PROPERTIES": ["rdfs:label", SYNONYM]})


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, with `search_stage` loaded."""
    with loaded(app, search_stage()) as test_client:
        yield test_client


class Hit(NamedTuple):
    """A hit as shown.

    Attributes:
        term: The matched value; None if it isn't shown, as it's the name.
        name: The entity's name.
        types: Its types.
        href: Its link.
        id: Its CURIE, else IRI; None if it isn't shown.
        property: The label of the property the value is from; None if it isn't shown.
    """

    term: str | None
    name: str
    types: str
    href: str
    id: str | None = None
    property: str | None = None


class Hits(html.parser.HTMLParser):
    """A page's or fragment's hits, and its other links by text.

    Attributes:
        hits: The hits, in order.
        marks: The text of each `<mark>`.
        links: Every link's text and href.
        options: The listbox options' ids.
    """

    def __init__(self, page: str) -> None:
        """Parse a page, or a fragment."""
        super().__init__()
        self.hits: list[Hit] = []
        self.marks: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.options: list[str] = []
        self._field: str | None = None
        self._fields: dict[str, str] = {}
        self._href: str | None = None
        self._link_text: list[str] = []
        self._mark: list[str] | None = None
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Start a hit, one of its fields, a mark or a link."""
        at = dict(attrs)
        classes = (at.get("class") or "").split()
        if at.get("role") == "option":
            self.options.append(at.get("id") or "")
        if tag == "a":
            self._href = at.get("href") or ""
            self._link_text = []
            if "hit" in classes:
                self._fields = {"href": self._href}
        for field in ("hit-term", "hit-name", "hit-types", "hit-id", "hit-property"):
            if field in classes:
                self._field = field
                self._fields[field] = ""
        if tag == "mark":
            self._mark = []

    def handle_endtag(self, tag: str) -> None:
        """End a field, a mark, a link, or a hit: an option (`li`), or a row of the results' table (`tr`)."""
        if tag in ("bdi", "span", "code", "td") and self._field is not None:
            self._field = None
        elif tag == "mark" and self._mark is not None:
            self.marks.append("".join(self._mark))
            self._mark = None
        elif tag == "a" and self._href is not None:
            self.links.append((" ".join("".join(self._link_text).split()), self._href))
            self._href = None
        elif tag in ("li", "tr") and self._fields:
            f = self._fields
            hit = Hit(
                f.get("hit-term"), f["hit-name"], f["hit-types"], f["href"], f.get("hit-id"), f.get("hit-property")
            )
            self.hits.append(hit)
            self._fields = {}

    def handle_data(self, data: str) -> None:
        """Collect a field's, mark's and link's text."""
        if self._field is not None:
            self._fields[self._field] += data
        if self._mark is not None:
            self._mark.append(data)
        if self._href is not None:
            self._link_text.append(data)


def suggest(client: TestClient, text: str) -> Hits:
    """Return the autocomplete fragment's hits for a query, checking that it's served."""
    response = client.get(SEARCH, params={"q": text, "suggest": "1"})
    assert response.status_code == 200, response.text
    assert response.headers["x-robots-tag"] == "noindex"
    return Hits(response.text)


def fetch(client: TestClient, params: Sequence[tuple[str, str]], *, follow_redirects: bool = True) -> httpx2.Response:
    """Get the search page with these query parameters, in order and repeated as given."""
    return client.get(SEARCH, params=tuple(params), follow_redirects=follow_redirects)


def results(client: TestClient, params: Sequence[tuple[str, str]]) -> Hits:
    """Return the full results page's hits, checking that it's served."""
    response = fetch(client, params)
    assert response.status_code == 200, response.text
    assert '<meta name="robots" content="noindex">' in response.text
    return Hits(response.text)


def test_suggestions_show_term_then_name(client: TestClient) -> None:
    """Check that a hit shows the matched value, then the entity's name if it's different, and its types, but no id."""
    hits = suggest(client, "myo").hits
    assert hits == [
        Hit(None, "Myoblast", "Class", "/myoblast"),
        Hit("myocardium", "heart muscle", "Class", "/heart"),
    ]


def test_suggestion_marks_match(client: TestClient) -> None:
    """Check that the query's match is marked, in the value shown, whatever its case."""
    page = suggest(client, "myo")
    assert page.marks == ["Myo", "myo"]


def test_suggestion_marks_word(client: TestClient) -> None:
    """Check that a match from a later word marks that word, in the whole value shown (U-19)."""
    page = suggest(client, "MUS")
    assert page.hits == [Hit(None, "heart muscle", "Class", "/heart")]
    assert page.marks == ["mus"]


def test_suggestion_word_after_whole(client: TestClient) -> None:
    """Check that matches from a value's start come before matches from a later word."""
    page = suggest(client, "p")
    assert [hit.name for hit in page.hits] == ["punned", "has part"]
    assert page.marks == ["p", "p"]


def test_suggestion_marks_word_in_term(client: TestClient) -> None:
    """Check that a word match in a value that isn't the name marks that word in the value."""
    page = suggest(client, "tiss")
    assert page.hits == [Hit("cardiac muscle tissue", "heart muscle", "Class", "/heart")]
    assert page.marks == ["tiss"]


def test_results_mark_word(client: TestClient) -> None:
    """Check that the results page marks a word match as the autocomplete does."""
    page = results(client, [("q", "mus")])
    assert [hit.name for hit in page.hits] == ["heart muscle"]
    assert page.marks == ["mus"]


def test_long_value_cut_short(client: TestClient) -> None:
    """Check that a long value is cut short, and that its mark stops before the "…", however long the query."""
    page = suggest(client, LONG)
    shown = LONG[: MAX_MATCH_CHARS - 1]
    assert page.hits == [Hit(None, f"{shown}…", "Class", "/long")]
    assert page.marks == [shown]


def test_punned_one_hit(client: TestClient) -> None:
    """Check that a punned IRI is one hit, listing its types."""
    assert suggest(client, "pun").hits == [Hit(None, "punned", "Class, Annotation property", "/pun")]


def test_suggestions_end_with_all_results(client: TestClient) -> None:
    """Check that the options end with "All results…", which opens the full results page for the query."""
    page = suggest(client, "he")
    assert page.options[-1] == "search-option-all"
    text, link = page.links[-1]
    assert text == "All results…"
    assert urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query) == [("q", "he")]


def test_suggestions_limited(client: TestClient) -> None:
    """Check that the autocomplete shows at most ten hits."""
    assert len(suggest(client, "item").hits) == 10


def test_no_matches(client: TestClient) -> None:
    """Check that a query that matches nothing says so, in a disabled option, and still offers the full results page."""
    response = client.get(SEARCH, params={"q": "qqq", "suggest": "1"})
    page = Hits(response.text)
    assert page.hits == []
    assert page.options == ["search-option-none", "search-option-all"]
    assert 'id="search-option-none" class="option-none" aria-disabled="true"' in response.text


@pytest.mark.parametrize("text", ["", "   "])
def test_blank_fragment_empty(client: TestClient, text: str) -> None:
    """Check that a blank query's fragment is empty, which closes the list."""
    response = client.get(SEARCH, params={"q": text, "suggest": "1"})
    assert response.status_code == 200
    assert response.text.strip() == ""


def test_blank_query_not_searched(app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a blank query isn't searched for, and that its fragment reads nothing."""

    async def fail(*args: object) -> None:
        raise AssertionError("searched")

    monkeypatch.setattr(app.state.search, "search", fail)
    assert client.get(SEARCH, params={"q": " "}).status_code == 200
    monkeypatch.setattr(search_page, "read_derived", fail)
    assert client.get(SEARCH, params={"q": " ", "suggest": "1"}).text.strip() == ""


def test_fragment_reads_no_ids(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the autocomplete doesn't read the hits' CURIEs, which it doesn't show."""
    monkeypatch.setattr(search_page, "_id_texts", lambda *args: pytest.fail("read the ids"))
    assert len(suggest(client, "myo").hits) == 2


def test_blank_page_shows_form(client: TestClient) -> None:
    """Check that the results page with no query shows its filters, and the results' panel with a prompt, no hits."""
    response = client.get(SEARCH)
    assert response.status_code == 200
    assert 'name="property"' in response.text
    assert '<h2 id="results-heading">Results</h2>' in response.text
    assert "Type what to search for in the search box" in response.text
    assert Hits(response.text).hits == []
    assert "No matches." not in response.text


def test_page_shows_hits_with_ids(client: TestClient) -> None:
    """Check that the results page shows the hits as the autocomplete does, each with its CURIE, else IRI, and property.

    A property without a display name is labelled as `NAME_PROPERTIES` names it.
    """
    assert results(client, [("q", "myo")]).hits == [
        Hit(None, "Myoblast", "Class", "/myoblast", f"{EX}myoblast", "rdfs:label"),
        Hit("myocardium", "heart muscle", "Class", "/heart", "ex:heart", "has exact synonym"),
    ]


def test_type_filter(client: TestClient) -> None:
    """Check that the type filter keeps hits of the types checked, and that none checked means all (U-10)."""
    assert [hit.name for hit in results(client, [("q", "has")]).hits] == ["has part", "has exact synonym"]
    only = results(client, [("q", "has"), ("type", "object_property")]).hits
    assert [hit.name for hit in only] == ["has part"]


def test_individual_found(client: TestClient) -> None:
    """Check that the suggestions and the results page find a named individual, which the type filter picks (P-47)."""
    alice = Hit(None, "Alice", "Named individual", "/alice")
    assert suggest(client, "ali").hits == [alice, Hit(None, "Alicia", "Class", "/Alicia")]
    assert [hit.name for hit in results(client, [("q", "ali")]).hits] == ["Alice", "Alicia"]
    only = results(client, [("q", "ali"), ("type", "named_individual")]).hits
    assert [(hit.name, hit.types) for hit in only] == [("Alice", "Named individual")]
    form = client.get(SEARCH).text
    assert re.search(
        r'<input type="checkbox" name="type" value="named_individual"[^>]*>\s*<span>Named individual', form
    )


def test_property_filter(client: TestClient) -> None:
    """Check that the property filter searches only the name properties checked (U-10)."""
    assert [hit.name for hit in results(client, [("q", "myo"), ("property", LABEL)]).hits] == ["Myoblast"]
    assert [hit.name for hit in results(client, [("q", "myo"), ("property", SYNONYM)]).hits] == ["heart muscle"]


def test_entailed_filter(client: TestClient) -> None:
    """Check that values entailed through a sub-property are found only with `sub_property_values=true` (U-10).

    An older link's `values=direct` still means the same.
    """
    params = [("q", "oth"), ("property", LABEL)]
    assert [hit.name for hit in results(client, [*params, ENTAILED]).hits] == ["other thing"]
    assert results(client, params).hits == []
    assert results(client, [*params, ("values", "direct")]).hits == []


def test_property_choices(client: TestClient) -> None:
    """Check that the page offers the name-like properties with values, with their counts, in two groups.

    First the names, IDs and synonyms, which a search with none checked searches, name properties first, then the
    others; each group by display name. Prose isn't offered (U-47). A property's count says how many values its
    sub-properties add.
    """
    text = client.get(SEARCH, params={"q": "a"}).text
    assert "(none checked: names, IDs, and synonyms)" in text
    offered = re.findall(r'name="property" value="([^"]+)"', text)
    assert offered == [LABEL, SYNONYM, XREF, SUB_LABEL, LOOSE, SOURCE]
    groups = re.findall(
        r'<fieldset class="property-group[^"]*">\s*<legend>([^<]+)</legend>(.*?)</fieldset>', text, re.DOTALL
    )
    shown = {
        legend: re.findall(r"<bdi>([^<]+)</bdi>\s*<small class=\"note\">\(([^)]*)\)</small>", body)
        for legend, body in groups
    }
    assert shown == {
        "Names, IDs, and synonyms": [
            ("rdfs:label", f"{MANY + 12:,}, and 1 in sub-properties"),  # the punned IRI's label counts per type
            ("has exact synonym", "2"),
            ("database cross reference", "1"),  # its values are on one entity each
            ("sub-label", "1"),
            ("used, not declared", "1"),
        ],
        "Other properties": [("source", "3")],  # its value is on 3
    }
    assert "*" not in "".join(body for _, body in groups)
    classes = re.findall(r'<fieldset class="property-group([^"]*)">\s*<legend>([^<]+)</legend>', text)
    assert classes == [("", "Names, IDs, and synonyms"), (" other-properties", "Other properties")]  # muted


def test_default_properties(client: TestClient) -> None:
    """Check that a search with no property checked covers the names, IDs and synonyms, not repeated values (U-47)."""
    assert [hit.property for hit in results(client, [("q", "fma")]).hits] == ["database cross reference"]
    assert results(client, [("q", "radlex")]).hits == []
    assert suggest(client, "radlex").hits == []
    assert [hit.property for hit in results(client, [("q", "radlex"), ("property", SOURCE)]).hits] == ["source"] * 3


def test_prose_not_searchable(client: TestClient) -> None:
    """Check that a prose property's values aren't searched, and it can't be chosen (until P-46)."""
    assert results(client, [("q", "hollow")]).hits == []
    assert client.get(SEARCH, params=[("q", "hollow"), ("property", DEFINITION)]).status_code == 404


class Checked(html.parser.HTMLParser):
    """The navigation bar's form's checked inputs (`form="site-search"`), as (name, value).

    Attributes:
        checked: The checked inputs, in order.
    """

    def __init__(self, page: str) -> None:
        """Parse a page."""
        super().__init__()
        self.checked: list[tuple[str | None, str | None]] = []
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Note a checked input."""
        at = dict(attrs)
        if tag == "input" and "checked" in at and at.get("form") == "site-search":
            self.checked.append((at.get("name"), at.get("value")))


def test_filters_shown_checked(client: TestClient) -> None:
    """Check that the form shows the filters the URL asks for, each once, and labels name properties as it should."""
    params = [("q", "a"), ("type", "class"), ("type", "object_property"), ("type", "class")]
    params += [("property", SYNONYM), ("property", LABEL)]
    text = fetch(client, params).text
    assert Checked(text).checked == [
        ("type", "class"),
        ("type", "object_property"),
        ("property", LABEL),
        ("property", SYNONYM),
        ("deprecated", "any"),
    ]
    assert ENTAILED in Checked(fetch(client, [*params, ENTAILED]).text).checked
    assert "<bdi>has exact synonym</bdi>" in text  # the synonym property's display name
    assert "<bdi>rdfs:label</bdi>" in text  # undeclared: as set


def test_several_filters(client: TestClient) -> None:
    """Check that several types, or several name properties, checked find hits of any of them (U-10)."""
    both = [("type", "class"), ("type", "object_property")]
    assert [hit.name for hit in results(client, [("q", "has"), *both]).hits] == ["has part"]
    properties = [("property", LABEL), ("property", SYNONYM), ("property", LABEL)]
    assert [hit.name for hit in results(client, [("q", "myo"), *properties]).hits] == ["Myoblast", "heart muscle"]


def test_property_labelled_as_set() -> None:
    """Check that a name property without a display name is labelled as `NAME_PROPERTIES` names it.

    Its IRI is in two prefixes' namespaces, so a CURIE made from them could differ from the setting's.
    """
    app = make_app(
        settings={"NAME_PROPERTIES": ["rdfs:label", "exa:name"], "EXTRA_PREFIXES": {"ex": EX, "exa": f"{EX}a/"}}
    )
    stage = derived_stage([(ex("a"), EntityType.CLASS)], annotation_values=[(ex("a"), f"{EX}a/name", "a", None)])
    with loaded(app, stage) as client:
        text = client.get(SEARCH, params={"q": "a"}).text
    assert "<bdi>exa:name</bdi>" in text
    assert "ex:a/name" not in text


def test_paging(client: TestClient) -> None:
    """Check that the results page pages through the hits, keeping the query and filters in its links."""
    first = results(client, [("q", "item"), ("type", "class"), ENTAILED])
    assert len(first.hits) == PAGE_SIZE
    links = dict(first.links)
    assert "Previous page" not in links
    params = urllib.parse.parse_qsl(urllib.parse.urlsplit(links["Next page"]).query)
    assert params == [("q", "item"), ("type", "class"), ENTAILED, ("page", "2")]
    response = fetch(client, params)
    assert re.search(rf"Showing {PAGE_SIZE + 1}–{MANY} of\s+{MANY}<", response.text)
    second = Hits(response.text)
    assert [hit.name for hit in second.hits] == [f"item {n:03}" for n in range(PAGE_SIZE, MANY)]
    assert "Next page" not in dict(second.links)
    previous = urllib.parse.parse_qsl(urllib.parse.urlsplit(dict(second.links)["Previous page"]).query)
    assert previous == [("q", "item"), ("type", "class"), ENTAILED]


@pytest.mark.parametrize(
    ("text", "page", "note"), [("qqq", None, "No matches."), ("item", LAST_PAGE, "No more results.")]
)
def test_no_results_note(client: TestClient, text: str, page: int | None, note: str) -> None:
    """Check that a page with no results says there are none, or past the last page, no more, without a pager."""
    params = [("q", text)] + ([("page", str(page))] if page else [])
    response = fetch(client, params)
    assert Hits(response.text).hits == []
    assert f'<p class="note">{note}</p>' in response.text
    assert '<nav class="pager"' not in response.text


def test_filters_in_fixed_order(client: TestClient) -> None:
    """Check that the paging links give the filters in a fixed order, whatever the URL's, so a query has one URL."""
    params = [("q", "item"), ("property", SYNONYM), ("property", LABEL), ("type", "object_property"), ("type", "class")]
    links = dict(results(client, params).links)
    assert urllib.parse.parse_qsl(urllib.parse.urlsplit(links["Next page"]).query) == [
        ("q", "item"),
        ("type", "class"),
        ("type", "object_property"),
        ("property", LABEL),
        ("property", SYNONYM),
        ("page", "2"),
    ]


@pytest.mark.parametrize(
    ("params", "location"),
    [
        ([("type", "class"), ("page", "1"), ("q", "item")], f"{SEARCH}?q=item&type=class"),
        ([("page", "1")], SEARCH),  # the blank page's URL is without `q=`
        ([("q", ""), ("type", "class"), ("page", "1")], f"{SEARCH}?type=class"),
    ],
)
def test_first_page_redirected(client: TestClient, params: list[tuple[str, str]], location: str) -> None:
    """Check that `page=1` is redirected to the first page's URL, without it, so each page has one URL."""
    response = fetch(client, params, follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["Location"] == location


def test_pager(client: TestClient) -> None:
    """Check the results page's pager (`pager.html`): at the top of the results, without htmx.

    Its form keeps the query and filters. A results page with one page has none.
    """
    text = client.get(SEARCH, params=[("q", "item"), ("type", "class")]).text
    start = text.index('<nav class="pager" aria-label="Result pages">')
    nav = text[start : text.index("</nav>", start)]
    assert start < text.index('<table class="hits">')
    assert "hx-" not in nav
    assert f'action="{SEARCH}"' in nav
    hidden = re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', nav)
    assert hidden == [("q", "item"), ("type", "class")]
    assert re.search(r'max="2"\s+value="1" id="result-page" required\s+style="--digits: 1"> of 2</label>', nav)
    assert re.search(r'<span class="pager-arrow pager-off" role="link" aria-disabled="true"><svg[^>]*aria-hidden', nav)
    assert '<span class="visually-hidden">Previous page</span></span>' in nav
    assert 'rel="next nofollow"' in nav
    assert '<nav class="pager"' not in client.get(SEARCH, params=[("q", "myo")]).text  # one page: no pager


def test_paging_stops_at_last_page(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the pager stops at `LAST_PAGE`, though there are more results, which count as more than shown.

    A page past it is "not found".
    """
    monkeypatch.setattr(search_page, "LAST_PAGE", 2)
    monkeypatch.setattr(search_page, "COUNT_TO", PAGE_SIZE + 2)  # under MANY
    first = client.get(SEARCH, params=[("q", "item")]).text
    assert re.search(rf"Showing 1–{PAGE_SIZE} of\s+more than {PAGE_SIZE + 1}<", first)
    assert re.search(r"of 2\+</label>", first)
    last = client.get(SEARCH, params=[("q", "item"), ("page", "2")]).text
    assert len(Hits(last).hits) == MANY - PAGE_SIZE
    assert "Next page" not in dict(Hits(last).links)
    assert client.get(SEARCH, params=[("q", "item"), ("page", "3")]).status_code == 404


@pytest.mark.parametrize(
    ("count_to", "count", "pages"),
    [(MANY + 1, f"{MANY}", "2"), (MANY, f"more than {MANY - 1}", r"2\+")],
    ids=["exact under the cap", "more than at the cap"],
)
def test_count_at_cap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, count_to: int, count: str, pages: str
) -> None:
    """Check the count the results page shows either side of the cap: exact below `COUNT_TO`, else "more than"."""
    monkeypatch.setattr(search_page, "LAST_PAGE", 2)
    monkeypatch.setattr(search_page, "COUNT_TO", count_to)
    text = client.get(SEARCH, params=[("q", "item")]).text
    assert re.search(rf"Showing 1–{PAGE_SIZE} of\s+{count}<", text)
    assert re.search(rf"of {pages}</label>", text)


def test_count_past_cap_shown(app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the text with the real constants once the count reaches `COUNT_TO`: "more than 1,050" and "of 21+"."""
    real = app.state.search.search

    async def capped(generation: int, query: SearchQuery) -> SearchResults:
        return replace(await real(generation, query), count=COUNT_TO)

    monkeypatch.setattr(app.state.search, "search", capped)
    text = client.get(SEARCH, params=[("q", "item")]).text
    assert re.search(rf"Showing 1–{PAGE_SIZE} of\s+more than 1,050<", text)
    assert re.search(r"of 21\+</label>", text)


@pytest.mark.parametrize(("suggest", "count_to"), [(True, 0), (False, COUNT_TO)], ids=["autocomplete", "results"])
def test_only_results_page_counts(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch, suggest: bool, count_to: int
) -> None:
    """Check that the results page counts its results up to `COUNT_TO`, and the autocomplete counts none."""
    real = app.state.search.search
    queries: list[SearchQuery] = []

    async def spy(generation: int, query: SearchQuery) -> SearchResults:
        queries.append(query)
        return await real(generation, query)

    monkeypatch.setattr(app.state.search, "search", spy)
    params = [("q", "item")] + ([("suggest", "1")] if suggest else [])
    assert fetch(client, params).status_code == 200
    assert [query.count_to for query in queries] == [count_to]


@pytest.mark.parametrize(
    "params",
    [
        [("q", "a"), ("q", "b")],
        [("q", "a"), ENTAILED, ENTAILED],
        [("q", "a"), ("page", "2"), ("page", "2")],
        [("q", "a"), ("suggest", "1"), ("suggest", "1")],
        [("q", "a"), ("type", "individual")],
        [("q", "a"), ("property", f"{EX}notAName")],
        [("q", "a"), ("property", "http://www.w3.org/2004/02/skos/core#prefLabel")],  # a default, but without values
        [("q", "a"), ("sub_property_values", "yes")],
        [("q", "a"), ("deprecated", "yes")],
        [("q", "a"), ("match", "exact")],  # the JSON API's alone
        [("q", "a"), ("match", "all")],
        [("q", "a"), ANY_ORDER, ANY_ORDER],
        [("q", "a"), ("deprecated", "any"), ("deprecated", "any")],
        [("type", "class"), ("page", "99")],  # past a list's last page
        [("type", "ontology"), ("page", "2")],
        [("type", "class"), ("page", str(2**63))],
        [("q", "a"), ("page", "0")],
        [("q", "a"), ("page", "01")],
        [("q", "a"), ("page", "-5")],
        [("q", "a"), ("page", "+5")],
        [("q", "a"), ("page", "\u0665")],  # 5 in Arabic-Indic digits
        [("q", "a"), ("page", " 5")],
        [("q", "a"), ("page", str(LAST_PAGE + 1))],
        [("q", "a"), ("page", "1" * 5_000)],  # past int()'s digit limit
        [("q", "a"), ("suggest", "yes")],
        [("q", "a"), ("suggest", "1"), ("page", "2")],
        [("q", "a"), ("suggest", "1"), ("page", "1")],  # not redirected: the fragment isn't paged
        [("q", "a" * (MAX_QUERY_CHARS + 1))],
    ],
)
def test_not_found(client: TestClient, params: list[tuple[str, str]]) -> None:
    """Check that a repeated or invalid parameter gets the "not found" page."""
    assert fetch(client, params).status_code == 404


def test_not_current(app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a search while the derived database isn't current gets the "loading" page."""

    async def not_current(*args: object) -> None:
        raise NotCurrentError("rebuilding")

    monkeypatch.setattr(app.state.search, "search", not_current)
    assert client.get(SEARCH, params={"q": "myo"}).status_code == 503


def test_search_box_in_bar(client: TestClient) -> None:
    """Check that every page's navigation bar has the search box: a combobox that's also a plain form (U-17)."""
    text = client.get("/_browl/tree/classes").text
    assert f'action="{SEARCH}" method="get" role="search"' in text
    assert 'role="combobox"' in text
    assert f'hx-get="{SEARCH}?suggest=1"' in text


def test_under_root_path(app: FastAPI) -> None:
    """Check that links are under the app's root path."""
    with loaded(app, search_stage(), root_path="/root") as client:
        response = client.get(SEARCH, params={"q": "myo", "suggest": "1"})
        page = Hits(response.text)
        assert [hit.href for hit in page.hits] == ["/root/myoblast", "/root/heart"]
        assert page.links[-1][1].startswith(f"/root{SEARCH}?")
        redirect = client.get(SEARCH, params=[("q", "myo"), ("page", "1")], follow_redirects=False)
        assert (redirect.status_code, redirect.headers["Location"]) == (301, f"/root{SEARCH}?q=myo")


@pytest.mark.parametrize(
    ("value", "query", "length"),
    [
        ("Heart", "he", 2),
        ("  heart", "he", 4),
        ("Ångström", "an", 2),  # Å is one character, NFKD two
        ("Ángstrom", "a", 2),  # a combining accent goes with its letter
        ("Straße", "strass", 5),  # ß folds to ss
        ("abc", "", 0),
    ],
)
def test_marked_length(value: str, query: str, length: int) -> None:
    """Check how much of a value is marked as matching a normalized query."""
    assert marked_length(value, query) == length


@pytest.mark.parametrize(
    ("value", "offset", "start"),
    [
        ("T-cell", 2, 2),
        ("  T-cell", 2, 4),  # normalizing drops leading whitespace
        ("Ångström unit", 9, 9),
        ("A\u030angstro\u0308m unit", 9, 11),  # combining accents, which normalizing drops
        ("Straße unit", 7, 6),  # ß folds to ss
        ("x", 0, 0),
        ("  T-cell", 0, 2),
        ("½ cup", 2, 0),  # in a character normalizing expands: it starts there
    ],
)
def test_value_offset(value: str, offset: int, start: int) -> None:
    """Check where an offset in the normalized value falls in the value."""
    assert value_offset(value, offset) == start


@pytest.mark.parametrize(
    ("text", "query", "word_start", "split"),
    [
        ("T-cell", "cell", 2, ("T-", "cell", "")),
        ("  Heart", "he", 0, ("  ", "He", "art")),
        ("½ cup", "2", 2, ("", "½", " cup")),  # the character holding the word is marked
        ("Dose ⑴ low", "1", 6, ("Dose ", "⑴", " low")),
        ("x " * 60 + "target", "targ", 120, ("…", "targ", "et")),  # past the cut: shown from the word on
        ("x " * 45 + "target thing", "target", 90, ("x " * 45, "target", " th…")),  # shown, then cut
        ("x " * 2_000 + "target", "targ", 4_000, ("", "", f"{'x ' * 49}x…")),  # past `_WORD_SCAN`: unmarked
    ],
)
def test_split(text: str, query: str, word_start: int, split: tuple[str, str, str]) -> None:
    """Check how a hit's text is split around its match, from the match's normalized offset."""
    assert _split(text, [(word_start, query)]) == Marked(*split)


@pytest.mark.parametrize(
    ("text", "matches", "split"),
    [
        ("lobe of lung", [(0, "lobe"), (8, "lung")], Marked("", "lobe", " of ", (("lung", ""),))),
        ("½ cup", [(0, "1"), (2, "2"), (4, "cup")], Marked("", "½", " ", (("cup", ""),))),  # both in one character
        ("x " * 45 + "a thinglong", [(90, "a"), (92, "thinglong")], Marked("x " * 45, "a", " ", (("thinglo", "…"),))),
        ("a " + "x " * 60 + "b", [(0, "a"), (122, "b")], Marked("", "a", " " + "x " * 48 + "x…")),  # cut off
        ("x " * 60 + "a (½) b", [(120, "a"), (128, "b")], Marked("…", "a", " (½) ", (("b", ""),))),  # past the cut
        ("x " * 60 + "⑴ b", [(121, "1"), (124, "b")], Marked("…", "⑴", " ", (("b", ""),))),
    ],
)
def test_split_later(text: str, matches: list[tuple[int, str]], split: Marked) -> None:
    """Check how a hit's text is split around several matches, those of a search in any order."""
    found = _split(text, matches)
    assert found == split


def word_order(text: str) -> list[tuple[str, str, bool]]:
    """Return the results page's choices of word order, if any: each one's label, link, and whether it's chosen."""
    nav = re.search(r'<nav class="word-order".*?</nav>', text, re.DOTALL)
    links = re.findall(r'href="([^"]*)" rel="nofollow"( aria-current="true")?>([^<]*)</a>', nav[0]) if nav else []
    return [(label, html.unescape(href), bool(current)) for href, current, label in links]


def test_match_phrase(client: TestClient) -> None:
    """Check that `match=phrase` is the default, and isn't in the page's links."""
    page = fetch(client, [("q", "heart mus"), ("match", "phrase")]).text
    assert [hit.name for hit in Hits(page).hits] == ["heart muscle"]
    assert [(link, current) for _, link, current in word_order(page)] == [
        (f"{SEARCH}?q=heart%20mus", True),
        (f"{SEARCH}?q=heart%20mus&match=any-order", False),
    ]


def test_any_order_results(client: TestClient) -> None:
    """Check that the results page finds a query's words in any order, if asked, and marks each (U-65)."""
    assert results(client, [("q", "muscle heart")]).hits == []
    page = results(client, [("q", "Muscle  heart"), ANY_ORDER])
    assert [hit.name for hit in page.hits] == ["heart muscle"]
    assert page.marks == ["heart", "muscle"]


@pytest.mark.parametrize(
    ("value", "text", "marks"),
    [
        ("lung of the lung lobe", "lung  lobe", ["lung lobe"]),
        ("lung lobes of a lobe", "lung lobe", ["lung", "lobe"]),  # not a phrase of complete words
        ("lobe of the lung", "lung lobe", ["lobe", "lung"]),
    ],
    ids=["phrase", "start of a phrase", "words"],
)
def test_any_order_marks_phrase(value: str, text: str, marks: list[str]) -> None:
    """Check that a phrase is marked where the value has it, and else each word."""
    stage = derived_stage([(ex("x"), EntityType.CLASS)], annotation_values=[(ex("x"), LABEL, value, "en")])
    with loaded(make_app(), stage) as client:
        assert results(client, [("q", text), ANY_ORDER]).marks == marks


def test_any_order_marks_synonym(client: TestClient) -> None:
    """Check that a synonym's words are marked in the synonym, not in the name."""
    page = results(client, [("q", "tissue cardiac"), ANY_ORDER])
    assert [(hit.term, hit.name) for hit in page.hits] == [("cardiac muscle tissue", "heart muscle")]
    assert page.marks == ["cardiac", "tissue"]


def test_any_order_marks_id() -> None:
    """Check that a match by CURIE is marked as a whole, from where it starts, though its words are elsewhere too."""
    spaced = ex("wall-heart\u00a8wall")  # the character normalizes to a space
    stage = derived_stage([(spaced, EntityType.CLASS)], names={spaced: ("x", None)}, curies=True)
    with loaded(make_app(settings={"EXTRA_PREFIXES": {"ex": EX}}), stage) as client:
        page = results(client, [("q", "wall-heart wall"), ANY_ORDER])
    assert [hit.term for hit in page.hits] == ["ex:wall-heart\u00a8wall"]
    assert page.marks == ["wall-heart\u00a8wall"]


def test_any_order_switch(client: TestClient) -> None:
    """Check that the results of several words offer either word order, each link keeping the filters, not the page."""
    filters = [("type", "class"), ENTAILED]
    typed = fetch(client, [("q", "heart muscle"), *filters, ("page", "2")]).text
    any_order = fetch(client, [("q", "heart muscle"), *filters, ANY_ORDER]).text
    rest = urllib.parse.urlencode(filters)
    links = f"{SEARCH}?q=heart%20muscle&{rest}", f"{SEARCH}?q=heart%20muscle&match=any-order&{rest}"
    assert word_order(typed) == [("As typed", links[0], True), ("Any", links[1], False)]
    assert word_order(any_order) == [("As typed", links[0], False), ("Any", links[1], True)]
    kept = '<input type="hidden" name="match" value="any-order" form="site-search">'
    assert kept not in typed
    assert kept in any_order


@pytest.mark.parametrize("text", ["heart", "heart HEART", "", " ".join(f"w{n}" for n in range(MAX_CHUNKS + 1))])
def test_no_word_order_to_choose(client: TestClient, text: str) -> None:
    """Check that the word order isn't offered for one word, none, or too many."""
    assert word_order(fetch(client, [("q", text)]).text) == []
    if text:
        assert "search-option-word-order" not in suggest(client, text).options


def test_any_order_one_word(client: TestClient) -> None:
    """Check that any order changes nothing for one word, which may be partly typed, but stays on."""
    page = fetch(client, [("q", "musc"), ANY_ORDER]).text
    assert [hit.name for hit in Hits(page).hits] == ["heart muscle"]
    assert [current for _, _, current in word_order(page)] == [False, True]


def test_any_order_no_matches(client: TestClient) -> None:
    """Check what a search without matches suggests: any order, or if it was in any order, complete words."""
    page = results(client, [("q", "muscle heart"), ENTAILED])
    (link,) = [link for text, link in page.links if text == "Try the words in any order"]
    assert [hit.name for hit in Hits(client.get(link).text).hits] == ["heart muscle"]
    assert ENTAILED in urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query)
    assert "Try the words" not in fetch(client, [("q", "qqq")]).text
    any_order = fetch(client, [("q", "musc heart"), ANY_ORDER]).text
    assert "No matches. In any order, each word must be complete.</p>" in any_order
    assert "Try the words" not in any_order


def test_any_order_too_many_words(client: TestClient) -> None:
    """Check that too many words in any order get a note, and can be searched for as typed."""
    text = " ".join(f"w{n}" for n in range(MAX_CHUNKS + 1))
    page = fetch(client, [("q", text), ANY_ORDER])
    assert page.status_code == 200
    assert f"A search in any order takes at most {MAX_CHUNKS} different words." in page.text
    assert "No matches" not in page.text
    assert [label for label, _, _ in word_order(page.text)] == ["As typed", "Any"]


@pytest.mark.parametrize("error", [SearchBusyError, SearchTooLongError])
def test_any_order_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, error: type[SearchUnavailableError]
) -> None:
    """Check that a search that can't be answered now says so: the page with 503 and its form as asked."""
    monkeypatch.setattr(client.app.state.search, "search", fail_with(error()))
    chosen = [("q", "muscle heart"), ANY_ORDER, ("type", "class"), ("deprecated", "false")]
    page = fetch(client, chosen)
    assert (page.status_code, page.headers["Retry-After"], page.headers["Cache-Control"]) == (503, "5", "no-store")
    assert str(error()) in page.text and "No matches" not in page.text
    assert 'value="muscle heart"' in page.text and 'name="match" value="any-order"' in page.text
    assert re.search(r'name="type" value="class" form="site-search" checked', page.text)
    assert re.search(r'name="deprecated" value="false"[^>]* checked', page.text)
    suggestions = fetch(client, [*chosen, ("suggest", "1")])
    assert (suggestions.status_code, suggestions.headers["Cache-Control"]) == (200, "no-store")  # htmx shows only 200
    assert f'aria-disabled="true" aria-selected="false">{error()}</li>' in suggestions.text
    assert "All results…" in suggestions.text


def test_any_order_past_last_page(client: TestClient) -> None:
    """Check that a page past the last says that there are no more results, not that there are none."""
    page = fetch(client, [("q", "heart muscle"), ANY_ORDER, ("page", "2")]).text
    assert "No more results." in page and "No matches" not in page


def test_any_order_paged(client: TestClient) -> None:
    """Check that the pager keeps the word order."""
    page = fetch(client, [("q", "item 001"), ANY_ORDER, ("page", "1")], follow_redirects=False)
    assert page.headers["location"] == f"{SEARCH}?q=item%20001&match=any-order"


def suggest_any_order(client: TestClient, text: str) -> str:
    """Return the autocomplete fragment for a query's words in any order."""
    response = client.get(SEARCH, params=[("q", text), ANY_ORDER, ("suggest", "1")])
    assert response.status_code == 200
    return response.text


def test_suggestions_offer_word_order(client: TestClient) -> None:
    """Check that the suggestions for several words, matches or none, offer the word order after "All results…"."""
    last = ["search-option-all", "search-option-word-order"]
    assert suggest(client, "muscle heart").options == ["search-option-none", *last]
    assert suggest(client, "heart mus").options == ["search-option-0", *last]


def test_suggestions_any_order(client: TestClient) -> None:
    """Check that the suggestions are in any order if asked, as "All results…" then is."""
    text = suggest_any_order(client, "muscle heart")
    page = Hits(text)
    assert [hit.name for hit in page.hits] == ["heart muscle"]
    assert page.marks == ["heart", "muscle"]
    assert (
        '<span class="segment chosen" data-match="any-order">Any<span class="visually-hidden"> (chosen)</span></span>'
        in text
    )
    assert ANY_ORDER in urllib.parse.parse_qsl(urllib.parse.urlsplit(page.links[-1][1]).query)


def test_any_order_searched_once(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the results page doesn't repeat the suggestions' search in any order, and shows what it would."""
    params = [("q", "item item 001"), ANY_ORDER]
    searched: list[str] = []
    real = search.search

    def spy(connection: sqlite3.Connection, query: SearchQuery, fixed: search.Fixed | None = None) -> SearchResults:
        searched.append(query.text)
        return real(connection, query, fixed)

    monkeypatch.setattr(search, "search", spy)
    suggested = Hits(client.get(SEARCH, params=[*params, ("suggest", "1")]).text)
    page = Hits(client.get(suggested.links[-1][1]).text)
    assert searched == ["item item 001"]
    assert [hit.name for hit in page.hits] == [hit.name for hit in suggested.hits] == ["item 001"]


def test_suggestions_any_order_limited(app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that suggestions in any order show as many as others, though they search for a page of results."""
    hit = SearchHit(IRI.trusted(ex("heart")), (EntityType.CLASS,), "heart muscle", IRI.trusted(LABEL), None, False, 0)

    async def many(generation: int, query: SearchQuery) -> SearchResults:
        return SearchResults((hit,) * query.limit, more=True, count=query.count_to)

    monkeypatch.setattr(app.state.search, "search", many)
    assert len(Hits(suggest_any_order(client, "muscle heart")).hits) == SEARCH_LIMIT


def test_suggestions_any_order_notes(client: TestClient) -> None:
    """Check what the suggestions in any order say without matches, and for too many words; one word is as typed."""
    assert ">No matches. In any order, each word must be complete.</li>" in suggest_any_order(client, "heart mus")
    many = suggest_any_order(client, " ".join(f"w{n}" for n in range(MAX_CHUNKS + 1)))
    assert f">A search in any order takes at most {MAX_CHUNKS} different words.</li>" in many
    one = Hits(suggest_any_order(client, "mus"))
    assert one.options == ["search-option-0", "search-option-all", "search-option-word-order"]


def test_common_value_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the results page counts a common value in a note above the hits, rather than listing its entities."""
    monkeypatch.setattr(search, "COMMON_MIN", 5)
    entities = [(ex(f"c{n}"), EntityType.CLASS) for n in range(20)]
    values = [(ex(f"c{n}"), LABEL, f"class {n}", None) for n in range(20)]
    values += [(ex(f"c{n}"), XREF, "GC_ID:1", None) for n in range(15)]
    values.append((ex("c19"), XREF, "GC_ID:2", None))
    with loaded(make_app(), derived_stage(entities, annotation_values=values)) as client:
        response = client.get(SEARCH, params=[("q", "gc_id"), ("property", XREF)])
        default = client.get(SEARCH, params=[("q", "gc_id")])
        only_common = client.get(SEARCH, params=[("q", "gc_id:1"), ("property", XREF)])
        later = client.get(SEARCH, params=[("q", "gc_id"), ("property", XREF), ("page", "2")])
        any_order = client.get(SEARCH, params=[("q", "gc_id:1 gc_id"), ("property", XREF), ANY_ORDER])
    assert response.status_code == 200
    notes = re.findall(r'<ul class="common-values">(.*?)</ul>', response.text, re.DOTALL)
    assert [" ".join(re.sub("<[^>]+>", "", note).split()) for note in notes] == [
        "GC_ID:1 (oboInOwl:hasDbXref) is on 15 classes (75%): too common to list."  # undeclared, so by its CURIE
    ]
    assert [hit.term or hit.name for hit in Hits(response.text).hits] == ["GC_ID:2"]
    assert "common-values" not in default.text
    assert "No matches." in default.text
    assert "common-values" in only_common.text and "No matches." not in only_common.text  # it's found, if not listed
    assert "common-values" not in later.text  # with the first page only
    assert "common-values" in any_order.text and "No matches" not in any_order.text


def test_super_property_choice() -> None:
    """Check that a property with no values, but a sub-property with some, is offered, with its sub-property's count."""
    mapping, acronym = ex("mappingTerm"), ex("acronym")
    entities = [(ex("heart"), EntityType.CLASS), (mapping, EntityType.ANNOTATION_PROPERTY)]
    entities.append((acronym, EntityType.ANNOTATION_PROPERTY))
    values = [(ex("heart"), LABEL, "heart", "en"), (ex("heart"), acronym, "HT", None)]
    values += [(mapping, LABEL, "mapping term", "en"), (acronym, LABEL, "acronym", "en")]
    names: dict[str, tuple[str | None, str | None]] = {mapping: ("mapping term", None), acronym: ("acronym", None)}
    stage = derived_stage(entities, names=names, annotation_values=values, sub_properties=[(acronym, mapping)])
    with loaded(make_app(), stage) as client:
        text = client.get(SEARCH, params=[("q", "ht"), ("property", mapping), ENTAILED]).text
    assert re.search(r"<bdi>mapping term</bdi>\s*<small class=\"note\">\(0, and 1 in sub-properties\)</small>", text)
    assert re.search(rf'value="{re.escape(mapping)}" form="site-search" checked', text)
    assert [hit.property for hit in Hits(text).hits] == ["acronym"]


@pytest.mark.parametrize("text", ['say "hi"', "a<b>&c"])
def test_query_kept_in_box(client: TestClient, text: str) -> None:
    """Check that the page's query comes back in the box as typed, escaped."""
    page = Elements(client.get(SEARCH, params={"q": text}).text)
    assert page.by_id("site-search-box").attrs["value"] == text


def test_page_filters_belong_to_the_bar(client: TestClient) -> None:
    """Check that the search page's one box is the bar's, holding its query, and that its filters belong to its form.

    Its setting kept in the browser, "Press / to search", doesn't: it has no name, and no `form=`. Nor do the bar's
    theme switch's radios, named `theme`, which are kept in the browser too.
    """
    text = client.get(SEARCH, params=[("q", "myo"), ("property", LABEL)]).text
    page = Elements(text)
    assert not [each for each in page.all if each.attrs.get("id") == "search-text"]
    assert page.by_id("site-search-box").attrs["value"] == "myo"
    filters = [
        each
        for each in page.all
        if each.tag == "input"
        and each.attrs.get("type") in ("checkbox", "radio")
        and each.attrs.get("name") != "theme"
        and "name" in each.attrs
    ]
    assert filters
    assert all(each.attrs.get("form") == "site-search" for each in filters)
    shortcut = page.by_id("slash-shortcut")
    assert "name" not in shortcut.attrs
    assert "form" not in shortcut.attrs
    themes = [each for each in page.all if each.attrs.get("name") == "theme"]
    assert themes
    assert not [each for each in themes if "form" in each.attrs]
    (search,) = [each for each in page.buttons().values() if each.words == "Search"]
    assert (search.attrs["type"], search.attrs["form"], search.attrs["class"]) == (
        "submit",
        "site-search",
        "button primary",
    )


GO = "http://purl.obolibrary.org/obo/GO_"


def id_stage() -> object:
    """Return a stage whose entities have CURIEs, by `EXTRA_PREFIXES` (`ex`, `GO`) and the built-in `rdfs`."""
    entities = [
        (ex("heart"), EntityType.CLASS),
        (ex("heartwall"), EntityType.CLASS),
        (ex("notes"), EntityType.CLASS),
        (ex("pun"), EntityType.CLASS),
        (ex("pun"), EntityType.NAMED_INDIVIDUAL),
        (f"{GO}0008150", EntityType.CLASS),
        (LABEL, EntityType.ANNOTATION_PROPERTY),
    ]
    labels = {
        ex("heart"): "heart muscle",
        ex("heartwall"): "heart wall",
        ex("notes"): "ex:heart notes",
        ex("pun"): "punned",
        f"{GO}0008150": "biological_process",
    }
    values = [(iri, LABEL, label, "en") for iri, label in labels.items()]
    names: dict[str, tuple[str | None, str | None]] = {iri: (label, None) for iri, label in labels.items()}
    names[LABEL] = ("rdfs:label", None)  # its CURIE, as it has no label
    return derived_stage(entities, names=names, annotation_values=values, curies=True)


@pytest.fixture
def id_client() -> Iterator[TestClient]:
    """Yield a test client for an app with `id_stage` loaded."""
    app = make_app(settings={"EXTRA_PREFIXES": {"ex": EX, "GO": GO}})
    with loaded(app, id_stage()) as test_client:
        yield test_client


def test_suggestions_curie_first(id_client: TestClient) -> None:
    """Check that the autocomplete lists the entity a CURIE names first, then CURIEs it starts, then values (U-21)."""
    assert suggest(id_client, "ex:heart").hits == [
        Hit("ex:heart", "heart muscle", "Class", "/heart"),
        Hit("ex:heartwall", "heart wall", "Class", "/heartwall"),
        Hit(None, "ex:heart notes", "Class", "/notes"),
    ]
    assert suggest(id_client, "ex:heart").marks == ["ex:heart", "ex:heart", "ex:heart"]
    assert [(hit.name, hit.types) for hit in suggest(id_client, "rdfs:la").hits] == [
        ("rdfs:label", "Annotation property")
    ]


@pytest.mark.parametrize(
    ("text", "location"),
    [
        ("ex:heart", "/heart"),
        ("  ex:heart ", "/heart"),
        (ex("heart"), "/heart"),
        (
            "go:0008150",
            "/purl.obolibrary.org/obo/GO_0008150",
        ),  # one prefix matches, case ignored
        ("obo:GO_0008150", "/purl.obolibrary.org/obo/GO_0008150"),  # the built-in prefix
    ],
)
def test_exact_id_opens_page(id_client: TestClient, text: str, location: str) -> None:
    """Check that submitting an entity's CURIE or IRI opens its page, rather than the results page (U-21)."""
    response = id_client.get(SEARCH, params={"q": text}, follow_redirects=False)
    assert (response.status_code, response.headers["Location"]) == (303, location)


def test_built_in_curie_opens_page(id_client: TestClient) -> None:
    """Check that a built-in annotation property's CURIE, under a built-in prefix, opens its page."""
    response = id_client.get(SEARCH, params={"q": "rdfs:label"}, follow_redirects=False)
    assert response.status_code == 303
    assert id_client.get(response.headers["Location"]).status_code == 200


def test_punned_iri_listed(id_client: TestClient) -> None:
    """Check that a punned IRI's CURIE lists it first on the results page, unless a type filter leaves it one type."""
    hits = results(id_client, [("q", "ex:pun")]).hits
    assert hits == [Hit("ex:pun", "punned", "Class, Named individual", "/pun", "ex:pun", "CURIE")]
    response = id_client.get(SEARCH, params=[("q", "ex:pun"), ("type", "class")], follow_redirects=False)
    assert (response.status_code, response.headers["Location"]) == (303, "/pun")


@pytest.mark.parametrize(
    "params",
    [
        [("q", "ex:heart"), ("suggest", "1")],
        [("q", "ex:hear")],
        [("q", "heart")],
        [("q", "GO")],  # a prefix, without its colon
        [("q", "0008150")],  # a whole local part
        [("q", "heartwall")],
    ],
)
def test_no_redirect(id_client: TestClient, params: list[tuple[str, str]]) -> None:
    """Check that the autocomplete, a CURIE's start, its prefix or local part, and other text don't open a page."""
    assert fetch(id_client, params, follow_redirects=False).status_code == 200


def test_results_say_how_ids_matched(id_client: TestClient) -> None:
    """Check that the results page's Property column says a hit matched by CURIE or IRI, and the CURIEs complete."""
    assert results(id_client, [("q", "ex:hear")]).hits == [
        Hit("ex:heart", "heart muscle", "Class", "/heart", "ex:heart", "CURIE"),
        Hit("ex:heartwall", "heart wall", "Class", "/heartwall", "ex:heartwall", "CURIE"),
        Hit(None, "ex:heart notes", "Class", "/notes", "ex:notes", "rdfs:label"),
    ]
    assert results(id_client, [("q", ex("pun"))]).hits == [
        Hit(ex("pun"), "punned", "Class, Named individual", "/pun", "ex:pun", "IRI")
    ]


def test_suggestions_iri_first(id_client: TestClient) -> None:
    """Check that the autocomplete lists the entity an IRI names, with the IRI as its matched value, marked."""
    hits = suggest(id_client, ex("heart"))
    assert (hits.hits, hits.marks) == ([Hit(ex("heart"), "heart muscle", "Class", "/heart")], [ex("heart")])


GO_PAGE = "/purl.obolibrary.org/obo/GO_0008150"


@pytest.mark.parametrize(("text", "mark"), [("go", "GO"), ("G", "G"), ("0008", "0008"), ("GO:00", "GO:00")])
def test_suggestions_complete_curie_words(id_client: TestClient, text: str, mark: str) -> None:
    """Check that the autocomplete completes a CURIE from its prefix, without the colon, or its local part, marked."""
    hits = suggest(id_client, text)
    assert hits.hits == [Hit("GO:0008150", "biological_process", "Class", GO_PAGE)]
    assert hits.marks == [mark]


def test_suggestions_curie_words_after_values(id_client: TestClient) -> None:
    """Check that a prefix's CURIEs, without the colon, follow the values the text starts, and local parts' do too."""
    assert suggest(id_client, "ex").hits == [
        Hit(None, "ex:heart notes", "Class", "/notes"),
        Hit("ex:heart", "heart muscle", "Class", "/heart"),
        Hit("ex:heartwall", "heart wall", "Class", "/heartwall"),
        Hit("ex:pun", "punned", "Class, Named individual", "/pun"),
    ]
    hits = suggest(id_client, "heartw")
    assert (hits.hits, hits.marks) == ([Hit("ex:heartwall", "heart wall", "Class", "/heartwall")], ["heartw"])


def test_results_list_curie_words(id_client: TestClient) -> None:
    """Check that the results page lists a local part's match by CURIE."""
    assert results(id_client, [("q", "0008")]).hits == [
        Hit("GO:0008150", "biological_process", "Class", GO_PAGE, "GO:0008150", "CURIE")
    ]


def test_redirect_under_root_path() -> None:
    """Check that a CURIE that names one entity opens its page under the app's root path."""
    app = make_app(settings={"EXTRA_PREFIXES": {"ex": EX, "GO": GO}})
    with loaded(app, id_stage(), root_path="/root") as client:
        response = client.get(SEARCH, params={"q": "ex:heart"}, follow_redirects=False)
        assert (response.status_code, response.headers["Location"]) == (303, "/root/heart")


def test_redirect_reads_only_its_link(id_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that opening a named entity's page doesn't first read how the results page would show every hit."""
    monkeypatch.setattr(search_page, "shown_hits", None)
    response = id_client.get(SEARCH, params={"q": "ex:heart"}, follow_redirects=False)
    assert (response.status_code, response.headers["Location"]) == (303, "/heart")


@pytest.fixture
def edge_client() -> Iterator[TestClient]:
    """Yield a test client for an app with a hash IRI, an IRI outside the base URL, and a prefix for the ontology."""
    app = make_app(settings={"EXTRA_PREFIXES": {"ex": EX, "onto": ex("onto"), "oth": "http://other.org/"}})
    entities = [(ex("doc#part"), EntityType.CLASS), ("http://other.org/thing", EntityType.CLASS)]
    stage = derived_stage([*entities, (ex("ontoHeart"), EntityType.CLASS)], ontology_iri=ex("onto"), curies=True)
    with loaded(app, stage) as test_client:
        yield test_client


@pytest.mark.parametrize(("text", "location"), [("ex:doc#part", "/doc#part"), ("oth:thing", "/other.org/thing")])
def test_redirect_to_hash_or_fallback(edge_client: TestClient, text: str, location: str) -> None:
    """Check that a CURIE opens a hash IRI's page at its fragment, and a page outside the base URL at its path."""
    response = edge_client.get(SEARCH, params={"q": text}, follow_redirects=False)
    assert (response.status_code, response.headers["Location"]) == (303, location)


def test_empty_local_part_lists(edge_client: TestClient) -> None:
    """Check that a prefix and colon, the ontology's IRI, lists the prefix's CURIEs rather than open the ontology."""
    assert results(edge_client, [("q", "onto:")]).hits == [
        Hit("onto:Heart", ex("ontoHeart"), "Class", "/ontoHeart", "onto:Heart", "CURIE")
    ]


def id_hit(by: SearchMatchedBy, exact: bool = True, iri: str = "urn:a") -> SearchHit:
    """Return a hit of one type, by what it matched by."""
    return SearchHit(IRI(iri), (EntityType.CLASS,), "x", None, None, exact, 0, by)


@pytest.mark.parametrize(
    ("hits", "named"),
    [
        ([id_hit(SearchMatchedBy.CURIE), id_hit(SearchMatchedBy.VALUE, iri="urn:b")], 0),  # a label that's the CURIE
        ([id_hit(SearchMatchedBy.VALUE), id_hit(SearchMatchedBy.IRI, iri="urn:b")], 1),
        (
            [id_hit(SearchMatchedBy.IRI), id_hit(SearchMatchedBy.CURIE, iri="urn:b")],
            None,
        ),  # an IRI that's another's CURIE
        ([id_hit(SearchMatchedBy.CURIE, exact=False)], None),
    ],
)
def test_named_hit(hits: list[SearchHit], named: int | None) -> None:
    """Check that the one entity named exactly by CURIE or IRI is found, whatever values match exactly, and only one."""
    assert named_hit(hits) == named


@pytest.mark.parametrize("invisible", ["\u202e", "\u200b"])
def test_hit_id_invisible_encoded(app: FastAPI, invisible: str) -> None:
    """Check that a hit's IRI, shown as its id, has its invisible characters encoded (DESIGN.md §2.9)."""
    iri = ex(f"zwsp{invisible}thing")
    stage = derived_stage(
        [(iri, EntityType.CLASS)],
        names={iri: ("zwsp thing", None)},
        annotation_values=[(iri, LABEL, "zwsp thing", "en")],
    )
    with loaded(app, stage) as client:
        hits = results(client, [("q", "zwsp")]).hits
    assert [hit.id for hit in hits] == [ex(f"zwsp{urllib.parse.quote(invisible)}thing")]


def test_deprecated_struck_through(app: FastAPI) -> None:
    """Check that a deprecated entity's name is struck through in the results and suggestions, with a text equivalent.

    A hit for its other value shows that value as ever; the name after it is struck through (U-46).
    """
    struck = (
        '<bdi class="hit-name"><s><mark>Myo</mark>blast</s><span class="visually-hidden"> (deprecated)</span></bdi>'
    )
    with loaded(app, search_stage(deprecated=[ex("myoblast"), ex("heart")])) as client:
        results = client.get(SEARCH, params={"q": "myo"}).text
        suggestions = client.get(SEARCH, params={"q": "myo", "suggest": "1"}).text
        plain = client.get(SEARCH, params={"q": "has part"}).text
    for text in (results, suggestions):
        assert struck in text
        assert (
            '<bdi class="hit-name"><s>heart muscle</s><span class="visually-hidden"> (deprecated)</span></bdi>' in text
        )
    assert "(deprecated)" not in plain


API = "/_browl/api/v1"
OLD = [ex("myoblast"), ex("hasPart"), ex("pun"), ex("item3")]
"""The deprecated entities of `filtered`: classes, a property, and a class that's a property too."""


@pytest.fixture
def filtered(app: FastAPI) -> Iterator[TestClient]:
    """Yield a client for `search_stage` with `OLD` deprecated."""
    with loaded(app, search_stage(deprecated=OLD)) as test_client:
        yield test_client


def plain(hits: Sequence[Hit]) -> list[str]:
    """Return hits' names without the text equivalent of a deprecated one's strikethrough."""
    return [hit.name.removesuffix(" (deprecated)") for hit in hits]


def test_deprecated_filter(filtered: TestClient) -> None:
    """Check that the page, and its suggestions, keep only the entities the deprecation filter allows (U-57)."""
    names = {
        value: plain(results(filtered, [("q", "myo"), ("deprecated", value)]).hits)
        for value in ("any", "false", "true")
    }
    assert names == {"any": ["Myoblast", "heart muscle"], "false": ["heart muscle"], "true": ["Myoblast"]}
    for value, expected in names.items():
        response = filtered.get(SEARCH, params={"q": "myo", "suggest": "1", "deprecated": value})
        suggestions = Hits(response.text)
        assert plain(suggestions.hits) == expected
        kept = "" if value == "any" else f"&deprecated={value}"
        assert suggestions.links[-1] == ("All results…", f"{SEARCH}?q=myo{kept}")


def test_deprecated_filter_shown_checked(client: TestClient) -> None:
    """Check that the form shows the deprecation filter the URL asks for."""
    for value in ("true", "false"):
        assert ("deprecated", value) in Checked(fetch(client, [("q", "a"), ("deprecated", value)]).text).checked


def api_names(client: TestClient, **params: Any) -> tuple[list[str], int]:
    """Return the names and total of the JSON API's list of entities, whole."""
    page = client.get(f"{API}/entities", params={"page_size": 1000, **params}).json()
    return [each["name"] for each in page["items"]], page["total"]


def test_blank_lists_as_the_api_does(filtered: TestClient) -> None:
    """Check that filters without text list the entities `api/v1/entities` lists with them, by name, to the end."""
    cases: list[tuple[list[tuple[str, str]], dict[str, Any]]] = [
        ([("deprecated", "true")], {"deprecated": True}),
        ([("type", "class")], {"type": "class"}),
        ([("type", "class"), ("deprecated", "false")], {"type": "class", "deprecated": False}),
        ([("type", "class"), ("type", "object_property")], {"type": ["class", "object-property"]}),
    ]
    for params, asked in cases:
        expected, total = api_names(filtered, **asked)
        found: list[str] = []
        for page in range(1, page_count(total, PAGE_SIZE) + 1):
            text = fetch(filtered, [*params, *([("page", str(page))] if page > 1 else [])]).text
            shown = plain(Hits(text).hits)
            assert f"Showing {len(found) + 1}–{len(found) + len(shown)} of\n        {total}</p>" in text
            found += shown
        assert found == expected


def test_blank_list_rows(filtered: TestClient) -> None:
    """Check a listed entity's row: its name, unmarked, its id, and those of its types the filter allows."""
    text = fetch(filtered, [("deprecated", "true"), ("type", "class")]).text
    listed = Hits(text)
    assert listed.marks == []
    assert listed.hits[-1] == Hit(None, "punned (deprecated)", "Class", "/pun", ex("pun"))
    every = results(filtered, [("deprecated", "true")])
    assert every.hits[-1] == Hit(None, "punned (deprecated)", "Class, Annotation property", "/pun", ex("pun"))
    assert '<th scope="col">Property</th>' not in text


@pytest.mark.parametrize("text", ["", "  ", "\u0301"], ids=["empty", "spaces", "accent alone"])
def test_blank_text_lists(filtered: TestClient, text: str) -> None:
    """Check that text that's blank once normalized lists as no text does."""
    assert len(results(filtered, [("q", text), ("deprecated", "true")]).hits) == len(OLD)


def test_blank_list_reads_no_search(app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a list doesn't search, and that the autocomplete lists nothing for blank text, filters or not."""

    async def fail(*args: object) -> None:
        raise AssertionError("searched")

    monkeypatch.setattr(app.state.search, "search", fail)
    assert results(client, [("type", "class")]).hits
    blank = client.get(SEARCH, params={"q": "", "suggest": "1", "type": "class", "deprecated": "true"})
    assert blank.text.strip() == ""


NOT_APPLIED = "The filters by property and sub-property aren't applied"


@pytest.mark.parametrize("unused", [[("property", LABEL), ENTAILED], []], ids=["property", "direct"])
def test_unused_filters_noted(client: TestClient, unused: list[tuple[str, str]]) -> None:
    """Check that a list says that property and value filters aren't applied; a search applies them, so doesn't."""
    kept = [("type", "class"), *unused]
    noted = fetch(client, kept).text
    assert NOT_APPLIED in noted
    assert Hits(noted).hits == results(client, [("type", "class")]).hits
    assert NOT_APPLIED not in fetch(client, [("q", "myo"), *kept]).text
    assert NOT_APPLIED not in fetch(client, [("type", "class"), ENTAILED]).text
    alone = fetch(client, unused).text  # neither filters entities, so the page shows only its form
    assert "Type what to search for" in alone
    assert NOT_APPLIED not in alone


def test_blank_list_empty(client: TestClient) -> None:
    """Check that a list with no entities says so."""
    text = fetch(client, [("deprecated", "true")]).text
    assert "No entities." in text
    assert "No matches." not in text


@pytest.mark.parametrize("classes", [0, PAGE_SIZE - 1, PAGE_SIZE, PAGE_SIZE + 1])
def test_ontology_listed_first(classes: int) -> None:
    """Check that the ontology comes first in a list when its type is chosen, and that no entity is lost for it."""
    entities = [(ex(f"c{n:02}"), EntityType.CLASS) for n in range(classes)]
    params = [("type", "ontology"), ("type", "class")]
    with loaded(make_app(), derived_stage(entities, ex("onto"), "Onto")) as client:
        texts = [fetch(client, params).text]
        second = fetch(client, [*params, ("page", "2")])
        if classes > PAGE_SIZE:
            texts.append(second.text)
        else:  # the ontology, listed beside the first page's, makes no second page
            assert second.status_code == 404
            assert "Next page" not in dict(Hits(texts[0]).links)
        alone = results(client, [("type", "ontology")]).hits
        current = results(client, [("type", "ontology"), ("deprecated", "false")]).hits
        deprecated = results(client, [("type", "ontology"), ("deprecated", "true")]).hits
        unasked = fetch(client, [("deprecated", "false")]).text
    pages = [[hit.id for hit in Hits(text).hits] for text in texts]
    assert [iri for page in pages for iri in page] == [ex("onto"), *(iri for iri, _ in entities)]
    start = 1
    for text, page in zip(texts, pages, strict=True):
        assert re.search(rf"Showing {start}–{start + len(page) - 1} of\s+{classes + 1}<", text)
        start += len(page)
    assert [hit.types for hit in alone] == ["Ontology"]
    assert (current, deprecated) == (alone, [])
    assert "Ontology</td>" not in unasked


def test_list_paged_past_search_limit(app: FastAPI) -> None:
    """Check that a list pages to its end, past the last page of a search (`LAST_PAGE`)."""
    entities = [(ex(f"c{n:04}"), EntityType.CLASS) for n in range(LAST_PAGE * PAGE_SIZE + 1)]
    with loaded(app, derived_stage(entities)) as client:
        last = results(client, [("type", "class"), ("page", str(LAST_PAGE + 1))])
    assert [hit.id for hit in last.hits] == [entities[-1][0]]


def test_deprecated_empty(filtered: TestClient) -> None:
    """Check that an empty `deprecated=` filters nothing."""
    listed = [("type", "class")]
    assert results(filtered, [*listed, ("deprecated", "")]).hits == results(filtered, listed).hits != []


def test_ontology_also_a_class() -> None:
    """Check that an ontology whose IRI is a class too is listed once if both types are chosen."""
    with loaded(make_app(), derived_stage([(ex("onto"), EntityType.CLASS)], ex("onto"), "Onto")) as client:
        both = results(client, [("type", "ontology"), ("type", "class")]).hits
        ontology = results(client, [("type", "ontology")]).hits
    assert [(hit.id, hit.types) for hit in both] == [(ex("onto"), "Ontology, Class")]
    assert [hit.types for hit in ontology] == ["Ontology"]


def test_datatypes_not_listed(app: FastAPI) -> None:
    """Check that a list leaves out datatypes, which have no page, as search does."""
    stage = derived_stage([(ex("a"), EntityType.CLASS)], datatypes=[ex("size")])
    with loaded(app, stage) as client:
        assert [hit.id for hit in results(client, [("deprecated", "false")]).hits] == [ex("a")]


def test_blank_list_paged_with_filters(client: TestClient) -> None:
    """Check that a list's pager keeps its filters, and that page 1 has one URL."""
    listed = [("type", "class"), ENTAILED, ("deprecated", "false")]
    links = dict(results(client, listed).links)
    assert links["Next page"] == f"{SEARCH}?type=class&sub_property_values=true&deprecated=false&page=2"
    first = fetch(client, [*listed, ("page", "1")], follow_redirects=False)
    assert (first.status_code, first.headers["location"]) == (301, links["Next page"].removesuffix("&page=2"))

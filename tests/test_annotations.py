"""Tests for the Overview tab's annotations panel (`browl.annotations`, DESIGN.md §2.8).

They check which triples are annotations, their order, and their HTML.
"""

import logging
import re
import urllib.parse
from collections.abc import Iterable, Iterator
from pathlib import Path

import httpx2
import pytest
from pydantic import TypeAdapter, ValidationError

import browl.annotations
import browl.overview
from browl import owl
from browl.annotations import (
    AnnotationGroup,
    AnnotationValue,
    IRIValue,
    LiteralValue,
    TooManyAnnotationsError,
    axiom_uris,
    fetch_annotations,
    group_annotations,
    value_uris,
)
from browl.enums import EntityKind, EntityType, JobStage
from browl.fuseki import UNION_GRAPHS, FusekiClient, SparqlError
from browl.links import EntityLink, no_link
from browl.owl import prefixed_name
from browl.pages import MAX_IRI_CHARS, MAX_LANGUAGE_CHARS, MAX_LITERAL_CHARS, VALUE_FOLD, templates
from browl.prose import LinkedProse
from browl.rdf import IRI, OWL, RDF, RDFS, XSD, XSD_ANY_URI
from tests.helpers import (
    TestClient,
    derived_stage,
    fuseki_dataset,
    make_app,
    no_axioms,
    no_value_annotations,
    sent_query,
)

NS = "http://example.org/ann#"
SKOS = "http://www.w3.org/2004/02/skos/core#"
LANG_STRING = f"{RDF}langString"
A = f"{NS}A"
PANEL = {"path": "/ann", "fragment": "A", "panel": "1"}

TRIPLES = f"""\
<{A}> <{RDF}type> <{OWL}Class> .
<{NS}B> <{RDF}type> <{OWL}Class> .
<{NS}definition> <{RDF}type> <{OWL}AnnotationProperty> .
<{NS}related> <{RDF}type> <{OWL}AnnotationProperty> .
<{NS}weight> <{RDF}type> <{OWL}DatatypeProperty> .
<{NS}both> <{RDF}type> <{OWL}AnnotationProperty> .
<{NS}both> <{RDF}type> <{OWL}ObjectProperty> .
<{NS}objectOwn> <{RDF}type> <{OWL}ObjectProperty> .
<{NS}transitive> <{RDF}type> <{OWL}TransitiveProperty> .
<{A}> <{RDFS}label> "Heart"@en .
<{A}> <{RDFS}label> "c\\u0153ur" .
<{A}> <{RDFS}label> "Herz"@de .
<{A}> <{SKOS}prefLabel> "heart" .
<{A}> <{RDFS}comment> "A <b>comment</b>" .
<{A}> <{NS}definition> "A hollow muscular organ."@en .
<{A}> <{NS}related> <{NS}B> .
<{A}> <{NS}seeAlsoPage> <https://example.org/heart?a=1&b=2> .
<{A}> <{NS}code> <urn:example:1> .
<{A}> <{NS}code> "https://example.org/plain" .
<{A}> <{NS}seeAlsoPage> " https://example.org/lung\\n"^^<{XSD}anyURI> .
<{A}> <{NS}seeAlsoPage> "{NS}B"^^<{XSD}anyURI> .
<{A}> <{NS}code> <javascript:alert(1)> .
<{A}> <{NS}arabic> "\\u0645\\u0631\\u062D\\u0628\\u0627"@ar--rtl .
<{A}> <{OWL}deprecated> "true"^^<{XSD}boolean> .
<{A}> <{NS}weight> "5" .
<{A}> <{NS}partOf> <{NS}B> .
<{A}> <{RDFS}subClassOf> <{NS}B> .
<{A}> <{NS}note> _:b .
<{A}> <{RDFS}seeAlso> <{NS}B> .
<{A}> <{RDFS}isDefinedBy> <http://example.org/ann> .
<{A}> <{OWL}versionInfo> "1.0" .
<{A}> <{OWL}priorVersion> <http://example.org/ann/0.9> .
<{A}> <{OWL}backwardCompatibleWith> <http://example.org/ann/0.8> .
<{A}> <{OWL}incompatibleWith> <http://example.org/ann/0.1> .
<{A}> <{OWL}sameAs> <{NS}C> .
<{A}> <{NS}both> "kept" .
<{A}> <{NS}objectOwn> <{NS}B> .
<{A}> <{NS}transitive> <{NS}B> .
""".encode()

IMPORTED = f"<{NS}partOf> <{RDF}type> <{OWL}ObjectProperty> .\n".encode()
"""In an import's graph: a query that doesn't see the imports takes `partOf` for an undeclared annotation property."""

BUILT_INS = [
    *(f"{RDFS}{name}" for name in ("label", "comment", "seeAlso", "isDefinedBy")),
    *(f"{OWL}{name}" for name in ("deprecated", "versionInfo", "priorVersion", "backwardCompatibleWith")),
    f"{OWL}incompatibleWith",
]
"""The built-in annotation properties `TRIPLES` uses."""

ENTITIES = [
    (A, EntityType.CLASS),
    (f"{NS}B", EntityType.CLASS),
    (f"{NS}definition", EntityType.ANNOTATION_PROPERTY),
    (f"{NS}related", EntityType.ANNOTATION_PROPERTY),
    (f"{NS}weight", EntityType.DATA_PROPERTY),
    (f"{NS}both", EntityType.ANNOTATION_PROPERTY),
    (f"{NS}both", EntityType.OBJECT_PROPERTY),
    (f"{NS}objectOwn", EntityType.OBJECT_PROPERTY),
    *((iri, EntityType.ANNOTATION_PROPERTY) for iri in BUILT_INS),
    *((f"{NS}{name}", EntityType.ANNOTATION_PROPERTY) for name in ("arabic", "code", "seeAlsoPage")),
    (f"{SKOS}prefLabel", EntityType.ANNOTATION_PROPERTY),
]
"""The entities the entities hook finds in `TRIPLES`: the used annotation properties too, but not `partOf`, which the
import declares an object property, nor `transitive`, which its characteristic makes one."""

NAMES = {
    A: ("heart", None),
    f"{NS}B": ("Lung", None),
    f"{NS}definition": ("definition", None),
    f"{NS}related": ("related to", None),
    **{iri: (prefixed, prefixed) for iri in BUILT_INS if (prefixed := prefixed_name(iri))},
}


@pytest.fixture(scope="module")
def dataset(fuseki_url: str) -> Iterator[str]:
    """Yield the name of a dataset holding `TRIPLES`, and `IMPORTED` in an import's graph."""
    with fuseki_dataset(fuseki_url, {None: TRIPLES, "http://example.org/imported": IMPORTED}) as name:
        yield name


def literal(lexical: str, language: str | None = None) -> LiteralValue:
    """Return a plain or language-tagged string."""
    return LiteralValue(lexical=lexical, datatype=IRI(LANG_STRING if language else f"{XSD}string"), language=language)


@pytest.mark.anyio
@pytest.mark.parametrize(("graphs", "imported"), [((), True), (UNION_GRAPHS, False)], ids=["own", "with-imports"])
async def test_fetch(fuseki_url: str, dataset: str, graphs: tuple[IRI, ...], imported: bool) -> None:
    """Check which triples pass the annotations query's pre-filter.

    Each built-in annotation property's do, and a property's declared both an annotation and an object property, and
    an undeclared one's, even one a characteristic (`owl:TransitiveProperty`) makes an object property, which
    `browl.overview.annotation_properties_kept` drops; not logical ones (`owl:sameAs`), blank values, or declared
    object or data properties', in the ontology or (with the imports) in an import.
    """
    async with httpx2.AsyncClient(base_url=fuseki_url) as http:
        pairs = await fetch_annotations(FusekiClient(http), dataset, A, graphs)
    properties = {property_ for property_, _ in pairs}
    expected = {
        f"{RDFS}label",
        f"{SKOS}prefLabel",
        f"{RDFS}comment",
        f"{OWL}deprecated",
        *(f"{RDFS}{name}" for name in ("seeAlso", "isDefinedBy")),
        *(f"{OWL}{name}" for name in ("versionInfo", "priorVersion", "backwardCompatibleWith", "incompatibleWith")),
        *(f"{NS}{name}" for name in ("definition", "related", "seeAlsoPage", "code", "arabic", "both", "transitive")),
    }
    assert properties == expected | ({f"{NS}partOf"} if imported else set())
    assert (IRI(f"{NS}related"), IRIValue(iri=IRI(f"{NS}B"))) in pairs
    arabic = LiteralValue(lexical="مرحبا", datatype=IRI(f"{RDF}dirLangString"), language="ar", direction="rtl")
    assert (IRI(f"{NS}arabic"), arabic) in pairs


def test_page(data_dir: Path, fuseki_url: str, dataset: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the panel's HTML: name properties first, the rest by name; values one per line, escaped and linked.

    Only annotation properties in `entity` are shown, each linked to its page, built-ins too; the query's pre-filter
    keeps `transitive`'s and (as the job has no imports) `partOf`'s triples, which aren't.
    """
    monkeypatch.setattr(browl.overview, "dataset_name", lambda generation: dataset)
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    app = make_app(settings={"FUSEKI_URL": fuseki_url, "NAME_PROPERTIES": ["rdfs:label", "skos:prefLabel"]})
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage(ENTITIES, names=NAMES))
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        page = client.get("/_browl/hash", params=PANEL).text
        served = client.get("/_browl/api/v1/entity/annotations", params={"iri": A}).json()
    terms = re.findall(r"<dt[^>]*>(.*?)</dt>", page)
    code = '<code dir="ltr">{}</code>'.format

    def link(iri: str, name: str | None = None) -> str:
        path, _, fragment = iri.removeprefix("http://example.org").removeprefix("http:/").partition("#")
        return f'<a href="{path}#{fragment}"><bdi>{name or iri}</bdi></a>'

    assert terms == [
        link(f"{RDFS}label", "rdfs:label"),
        link(f"{SKOS}prefLabel"),
        link(f"{NS}definition", "definition"),
        *(link(f"{NS}{name}") for name in ("arabic", "both", "code", "seeAlsoPage")),
        *(link(f"{OWL}{name}", f"owl:{name}") for name in ("backwardCompatibleWith", "deprecated", "incompatibleWith")),
        *(link(f"{OWL}{name}", f"owl:{name}") for name in ("priorVersion", "versionInfo")),
        *(link(f"{RDFS}{name}", f"rdfs:{name}") for name in ("comment", "isDefinedBy", "seeAlso")),
        link(f"{NS}related", "related to"),
    ]
    assert code(f"{NS}partOf") not in page
    values = re.findall(r"<dd>(.*?)</dd>", page)
    assert values[:4] == [
        '<bdi class="value" lang="en">Heart</bdi> <small class="lang">en</small>',
        '<bdi class="value" lang="de">Herz</bdi> <small class="lang">de</small>',  # an unranked language, then untagged
        '<bdi class="value">cœur</bdi>',
        '<bdi class="value">heart</bdi>',
    ]
    assert '<dd><bdi class="value" lang="ar" dir="rtl">مرحبا</bdi> <small class="lang">ar</small></dd>' in page
    assert '<dd><bdi class="value">A &lt;b&gt;comment&lt;/b&gt;</bdi></dd>' in page
    assert '<dd><a href="/ann#B"><bdi>Lung</bdi></a></dd>' in page
    anchor = '<a href="https://example.org/heart?a=1&amp;b=2" rel="nofollow noreferrer">'
    assert f'<dd>{anchor}<code dir="ltr">https://example.org/heart?a=1&amp;b=2</code></a></dd>' in page
    anchor = '<a href="http://example.org/ann/0.9" rel="nofollow noreferrer">'  # http, not only https
    assert f'<dd>{anchor}<code dir="ltr">http://example.org/ann/0.9</code></a></dd>' in page
    assert f"<dd>{code('javascript:alert(1)')}</dd>" in page  # text, not a link
    assert f"<dd>{code('urn:example:1')}</dd>" in page
    assert '<dd><bdi class="value">true</bdi></dd>' in page
    anchor = '<a href="https://example.org/lung" rel="nofollow noreferrer">'  # an anyURI literal, stripped (P-58)
    assert f'<dd>{anchor}<code dir="ltr">https://example.org/lung</code></a></dd>' in page
    see_also_page = page.split('<a href="/ann#seeAlsoPage">')[1].split("<dt")[0]
    assert '<dd><a href="/ann#B"><bdi>Lung</bdi></a></dd>' in see_also_page  # an anyURI literal naming an entity
    assert '<dd><bdi class="value">https://example.org/plain</bdi></dd>' in page  # a string, not a link
    [see_also_values] = [group["values"] for group in served["groups"] if group["property"] == f"{NS}seeAlsoPage"]
    lung = {"type": "literal", "lexical": " https://example.org/lung\n", "datatype": f"{XSD}anyURI"}
    assert lung in [{key: value.get(key) for key in lung} for value in see_also_values]  # as stored, not stripped
    groups = served["groups"]
    iris = {each["iri"] for group in groups for each in group["values"] if each["type"] == "iri"}
    # A data value, not a reference to an entity, so no anyURI value's IRI is among the entities (P-58); but the
    # pre-filter's properties the panel drops (`annotation_properties_kept`) are.
    left_out = {f"{NS}partOf", f"{NS}transitive"}
    assert set(served["entities"]) == {group["property"] for group in groups} | iris | left_out
    assert "https://example.org/lung" not in served["entities"]
    assert "weight" not in page and "subClassOf" not in page and "#note" not in page and "objectOwn" not in page
    assert "transitive" not in page


def test_group_order() -> None:
    """Check the order of properties and values, and that a repeated value comes once.

    `first` comes in its order, the rest by shown name case-insensitively, then by IRI; literals by language, then IRIs.
    """
    label, alias, zeta, alpha, beta = (IRI(f"{NS}{name}") for name in ("label", "alias", "zeta", "Alpha", "a-beta"))
    same_1, same_2 = IRI(f"{NS}same1"), IRI(f"{NS}same2")
    shown: dict[str, str] = {
        zeta: "zeta",
        alpha: "alpha",
        beta: "Beta",
        label: "label",
        alias: "alias",
        same_1: "x",
        same_2: "x",
    }
    pairs: list[tuple[IRI, AnnotationValue]] = [
        (same_2, literal("2")),
        (same_1, literal("1")),
        (beta, literal("b")),
        (zeta, literal("z")),
        (alpha, IRIValue(iri=IRI(f"{NS}x"))),
        (alpha, literal("b", "fr")),
        (alpha, literal("c")),
        (alpha, literal("a", "en")),
        (alias, literal("x")),
        (label, literal("L")),
        (label, literal("L")),
    ]
    groups = group_annotations(pairs, [label, alias], lambda iri: shown.get(iri, iri), ["en", "none"])
    assert [group.property for group in groups] == [label, alias, alpha, beta, same_1, same_2, zeta]
    assert groups[0].values == (literal("L"),)
    assert groups[2].values == (literal("a", "en"), literal("b", "fr"), literal("c"), IRIValue(iri=IRI(f"{NS}x")))


def test_value_order() -> None:
    """Check a property's value order beyond language and text.

    A subtag falls back to its language's rank; literals that tie on language rank and text go by tag, datatype and
    direction, whatever order Fuseki sends them in; IRIs go by the name the page shows for them, then by IRI.
    """
    p = IRI(f"{NS}p")
    gb, fr, de, plain = literal("b", "en-gb"), literal("x", "fr"), literal("x", "de"), literal("c")
    typed = [LiteralValue(lexical="1", datatype=IRI(f"{XSD}{name}")) for name in ("string", "int")]
    rtl = LiteralValue(lexical="x", datatype=IRI(f"{RDF}dirLangString"), language="fr", direction="rtl")
    zebra, apple, apple_2 = (IRIValue(iri=IRI(f"{NS}{name}")) for name in ("1", "3", "2"))
    shown: dict[str, str] = {zebra.iri: "Zebra", apple.iri: "apple", apple_2.iri: "apple"}
    values: list[AnnotationValue] = [zebra, apple, apple_2, rtl, fr, de, plain, gb, *typed]
    expected = (gb, de, rtl, fr, *reversed(typed), plain, apple_2, apple, zebra)  # unlisted tags before untagged
    for pairs in ([(p, value) for value in values], [(p, value) for value in reversed(values)]):
        [group] = group_annotations(pairs, [], lambda iri: shown.get(iri, iri), ["en", "none"])
        assert group.values == expected


def test_json() -> None:
    """Check that annotations round-trip through JSON, each value by its type."""
    groups = [AnnotationGroup(property=IRI(A), values=(literal("a", "en"), IRIValue(iri=IRI(A))))]
    adapter = TypeAdapter(list[AnnotationGroup])
    assert adapter.validate_json(adapter.dump_json(groups)) == groups


def answer(body: str, queries: list[str] | None = None) -> FusekiClient:
    """Return a client whose stubbed Fuseki answers every query with this SELECT result, as TSV.

    Args:
        body: The result.
        queries: If given, each query is appended to it.
    """

    def fuseki(request: httpx2.Request) -> httpx2.Response:
        if queries is not None:
            queries.append(sent_query(request)[0])
        return httpx2.Response(200, text=body, headers={"Content-Type": "text/tab-separated-values"})

    return FusekiClient(httpx2.AsyncClient(transport=httpx2.MockTransport(fuseki), base_url="http://fuseki"))


@pytest.mark.anyio
async def test_too_many(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that more than `MAX_ANNOTATIONS` values raise, and that the query asks for one more than that."""
    monkeypatch.setattr(browl.annotations, "MAX_ANNOTATIONS", 1)
    row = f'<{RDFS}label>\t"x"\n'
    queries: list[str] = []
    with pytest.raises(TooManyAnnotationsError):
        await fetch_annotations(answer(f"?property\t?value\n{row}{row}", queries), "ds", A)
    [query] = queries
    assert query.rstrip().endswith("LIMIT 2")
    assert len(await fetch_annotations(answer(f"?property\t?value\n{row}"), "ds", A)) == 1


@pytest.mark.anyio
async def test_too_long(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that annotations longer in all than `MAX_ANNOTATIONS_CHARS` raise, as too many do (DESIGN.md §2.8)."""
    body = f'?property\t?value\n<{RDFS}comment>\t"{"x" * 100}"\n'
    monkeypatch.setattr(browl.annotations, "MAX_ANNOTATIONS_CHARS", len(body) - 1)
    with pytest.raises(TooManyAnnotationsError, match="longer than"):
        await fetch_annotations(answer(body), "ds", A)
    monkeypatch.setattr(browl.annotations, "MAX_ANNOTATIONS_CHARS", len(body))
    assert len(await fetch_annotations(answer(body), "ds", A)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("row", "error"),
    [(f"<{RDFS}label>\t_:b", "isn't an IRI or a literal"), ('_:p\t"x"', "isn't an IRI")],
    ids=["blank-value", "blank-property"],
)
async def test_unexpected_term(row: str, error: str) -> None:
    """Check that a blank value, which the query leaves out, or a blank property is an error if it comes anyway."""
    with pytest.raises(SparqlError, match=error):
        await fetch_annotations(answer(f"?property\t?value\n{row}\n"), "ds", A)


def test_too_many_page(data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that the panel says when there are too many annotations, and the log why, and the axioms still show."""

    async def too_many(*args: object) -> list[object]:
        raise TooManyAnnotationsError("the entity has more than 1000 annotation values")

    monkeypatch.setattr(browl.overview, "fetch_annotations", too_many)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    app = make_app()
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(A, EntityType.CLASS)]))
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        with caplog.at_level(logging.WARNING, logger="browl.overview"):
            page = client.get("/_browl/hash", params=PANEL).text
    assert "This entity has too many annotations to show here." in page
    assert '<p class="note">None.</p>' in page  # the axioms panel
    [record] = caplog.records
    assert record.getMessage() == f"Not showing the annotations of {A}: the entity has more than 1000 annotation values"


def rendered(value: IRIValue | LiteralValue, links: dict[IRI, EntityLink] | None = None) -> str:
    """Return a value's HTML, as the panel renders it."""
    template = templates.env.from_string(
        '{% from "annotations.html" import annotation_value %}{{ annotation_value(value, links) }}'
    )
    return template.render(value=value, links=links or {})


def test_long_iri_not_linked() -> None:
    """Check that a web IRI too long to show whole is text, as its cut text could hide where a link goes."""
    fits = f"https://example.org/{'a' * (MAX_IRI_CHARS - 20)}"
    assert len(fits) == MAX_IRI_CHARS
    assert (
        rendered(IRIValue(iri=IRI(fits)))
        == f'<a href="{fits}" rel="nofollow noreferrer"><code dir="ltr">{fits}</code></a>'
    )
    long = f"https://trusted.example.{'a' * MAX_IRI_CHARS}.evil.example/"
    assert rendered(IRIValue(iri=IRI(long))) == f'<code dir="ltr">{long[: MAX_IRI_CHARS - 1]}…</code>'


def test_long_language_tag() -> None:
    """Check that a language tag longer than `MAX_LANGUAGE_CHARS` isn't given as `lang`, and is shown cut short."""
    fits = "-".join(["en"] + ["abcdefgh"] * 3)  # 2 + 3 * 9 = 29 characters
    assert (
        rendered(literal("x", fits)) == f'<bdi class="value" lang="{fits}">x</bdi> <small class="lang">{fits}</small>'
    )
    long = "-".join(["en"] + ["abcdefgh"] * 500)
    shown = f"{long[: MAX_LANGUAGE_CHARS - 1]}…"
    assert rendered(literal("x", long)) == f'<bdi class="value">x</bdi> <small class="lang">{shown}</small>'


@pytest.mark.parametrize(
    "fields",
    [{"language": "EN"}, {"language": "en us"}, {"language": "en", "direction": "up"}],
    ids=["upper-case-tag", "not-a-tag", "not-a-direction"],
)
def test_literal_checked(fields: dict[str, str]) -> None:
    """Check that a literal value refuses a language tag that isn't a lowercase tag, and an unknown base direction."""
    with pytest.raises(ValidationError):
        LiteralValue.model_validate({"lexical": "x", "datatype": IRI(LANG_STRING), **fields})


def test_iri_values() -> None:
    """Check how IRI values show: an upper-case web scheme linked, one with no page linked to itself, others cut."""
    upper = "HTTPS://EXAMPLE.ORG/x"
    assert rendered(IRIValue(iri=IRI(upper))).startswith(f'<a href="{upper}" rel="nofollow noreferrer">')
    no_page = IRI(f"{NS}B")
    linked = rendered(IRIValue(iri=no_page), {no_page: EntityLink(no_page, "Lung", None)})
    assert linked == f'<a href="{no_page}" rel="nofollow noreferrer"><code dir="ltr">{no_page}</code></a>'
    urn = f"urn:example:{'a' * MAX_IRI_CHARS}"
    assert rendered(IRIValue(iri=IRI(urn))) == f'<code dir="ltr">{urn[: MAX_IRI_CHARS - 1]}…</code>'


def uri(lexical: str) -> LiteralValue:
    """Return an `xsd:anyURI` literal."""
    return LiteralValue(lexical=lexical, datatype=IRI(XSD_ANY_URI))


@pytest.mark.parametrize(
    ("lexical", "url"),
    [
        ("http://uberon.org", "http://uberon.org"),
        ("https://github.com/obophenotype/uberon/issues/", "https://github.com/obophenotype/uberon/issues/"),
        ("\t https://example.org/a\r\n", "https://example.org/a"),
        ("HTTPS://EXAMPLE.ORG/x", "HTTPS://EXAMPLE.ORG/x"),
    ],
    ids=["http", "https", "whitespace", "upper-case"],
)
def test_any_uri_linked(lexical: str, url: str) -> None:
    """Check that an `http` or `https` `xsd:anyURI` literal is a link, as an IRI value is, its whitespace stripped."""
    assert rendered(uri(lexical)) == rendered(IRIValue(iri=IRI(url)))
    assert rendered(uri(lexical)) == f'<a href="{url}" rel="nofollow noreferrer"><code dir="ltr">{url}</code></a>'


@pytest.mark.parametrize("looked_up", [False, True], ids=["unknown", "no-page"])
@pytest.mark.parametrize(
    "lexical",
    [
        "javascript:alert(1)",
        "mailto:someone@example.org",
        "urn:example:1",
        "uberon.org",
        "/relative/path",
        "https://example.org/a b",
        "https://example.org/a\tb",
        "",
        f"https://example.org/{'a' * MAX_IRI_CHARS}",
    ],
    ids=["javascript", "mailto", "urn", "relative", "path", "space", "tab", "empty", "too-long"],
)
def test_any_uri_text(lexical: str, looked_up: bool) -> None:
    """Check that an `xsd:anyURI` literal that isn't a whole `http` or `https` IRI stays text, as a literal.

    Whether or not its IRI was looked up and found to have no page (`browl.links.no_link`), as an IRI value's would be.
    """
    iri = uri(lexical).uri
    links: dict[IRI, EntityLink] = {iri: no_link(iri)} if looked_up and iri is not None else {}
    assert rendered(uri(lexical), links) == rendered(literal(lexical))


def test_string_url_text() -> None:
    """Check that a URL in a string, not an `xsd:anyURI` literal, stays text: only the datatype says it's a URL."""
    assert rendered(literal("https://example.org/a")) == '<bdi class="value">https://example.org/a</bdi>'


def test_any_uri_entity() -> None:
    """Check that an `xsd:anyURI` literal naming an entity with a page links to it, by name, as its IRI value would."""
    links = {IRI(f"{NS}B"): EntityLink(IRI(f"{NS}B"), "Lung", "/ann#B")}
    assert rendered(uri(f" {NS}B "), links) == '<a href="/ann#B"><bdi>Lung</bdi></a>'
    long = f"{NS}{'b' * MAX_IRI_CHARS}"  # too long to link to itself, but shown by its name
    links = {IRI(long): EntityLink(IRI(long), "Long", "/ann#long")}
    assert rendered(uri(long), links) == '<a href="/ann#long"><bdi>Long</bdi></a>'
    urn = "urn:example:entity"  # not a web IRI, but an entity's, so a link to its page
    links = {IRI(urn): EntityLink(IRI(urn), "An entity", "/_browl/entity/1")}
    assert rendered(uri(urn), links) == '<a href="/_browl/entity/1"><bdi>An entity</bdi></a>'


def test_any_uri_axiom_annotation() -> None:
    """Check that an `xsd:anyURI` literal in an axiom annotation, nested too, is a link, and its IRI is looked up.

    It's looked up apart from the IRIs the annotations mention (`value_uris`, `axiom_uris`), as it names no entity.
    """
    source_property = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{NS}source"))
    nested = owl.Annotation(property=source_property, value=owl.Literal(lexical=f"{NS}B", datatype=IRI(XSD_ANY_URI)))
    source = owl.Annotation(
        property=source_property,
        value=owl.Literal(lexical="https://example.org/paper", datatype=IRI(XSD_ANY_URI)),
        annotations=(nested,),
    )
    value = literal("a definition").model_copy(update={"annotations": (source,)})
    pairs = [(IRI(f"{NS}definition"), value), (IRI(f"{NS}page"), uri(f"{NS}C"))]
    assert value_uris(pairs) == [IRI("https://example.org/paper"), IRI(f"{NS}B"), IRI(f"{NS}C")]
    assert not {"https://example.org/paper", f"{NS}B", f"{NS}C"} & set(browl.overview.annotation_iris(pairs))
    axiom = owl.SubClassOf(
        sub=owl.Entity(kind=EntityKind.CLASS, iri=IRI(A)),
        super=owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{NS}C")),
        annotations=(source,),
    )
    assert axiom_uris([axiom]) == [IRI("https://example.org/paper"), IRI(f"{NS}B")]
    links = {IRI(f"{NS}B"): EntityLink(IRI(f"{NS}B"), "Lung", "/ann#B")}
    template = templates.env.from_string(
        '{% from "annotations.html" import axiom_annotations %}{{ axiom_annotations(annotations, links) }}'
    )
    html = template.render(annotations=(source,), links=links)
    assert '<a href="https://example.org/paper" rel="nofollow noreferrer">' in html
    assert '<a href="/ann#B"><bdi>Lung</bdi></a>' in html


def test_any_uri_kept_as_stored() -> None:
    """Check that an `xsd:anyURI` literal's IRI (`LiteralValue.uri`) isn't a field: the JSON API gives it as stored."""
    value = uri(" https://example.org/a ")
    assert value.uri == "https://example.org/a"
    assert value.model_dump() == uri(" https://example.org/a ").model_dump()
    assert "uri" not in value.model_dump_json() and "uri" not in LiteralValue.model_json_schema()["properties"]
    assert value == uri(" https://example.org/a ") and hash(value) == hash(uri(" https://example.org/a "))


def test_any_uri_order() -> None:
    """Check that an `xsd:anyURI` literal of an absolute IRI sorts with the IRI values, as its IRI would (P-58).

    By the name the page shows, then the IRI, after an IRI value of the same IRI; other literals still come first.
    """
    p = IRI(f"{NS}p")
    shown = {f"{NS}B": "a lung"}
    pairs: list[tuple[IRI, AnnotationValue]] = [
        (p, uri("https://example.org/b")),
        (p, uri("mailto:someone@example.org")),
        (p, IRIValue(iri=IRI("https://example.org/b"))),
        (p, uri(" https://example.org/b")),
        (p, uri(f"{NS}B")),
        (p, uri("relative")),
        (p, IRIValue(iri=IRI("https://example.org/c"))),
        (p, literal("text")),
    ]
    [group] = group_annotations(pairs, (), lambda iri: shown.get(iri, iri), ())
    assert group.values == (
        uri("relative"),
        literal("text"),
        uri(f"{NS}B"),
        IRIValue(iri=IRI("https://example.org/b")),
        uri(" https://example.org/b"),
        uri("https://example.org/b"),
        IRIValue(iri=IRI("https://example.org/c")),
        uri("mailto:someone@example.org"),
    )


def test_distinct_values() -> None:
    """Check that a property's values the page shows as the same IRI are shown once, the first, with all annotations.

    An IRI value and `xsd:anyURI` literals of its IRI, stripped or not, would be the same link (P-58). Literals shown
    as text, the same IRI's included, are each shown.
    """
    note = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{NS}note"))
    first, second = (owl.Annotation(property=note, value=owl.Literal(lexical=text, datatype=IRI(f"{XSD}string")))
                     for text in ("first", "second"))  # fmt: skip
    iri = IRIValue(iri=IRI("https://example.org/b"), annotations=(first,))
    entity = IRIValue(iri=IRI("urn:example:b"))
    values: list[AnnotationValue] = [
        iri,
        uri("https://example.org/b").model_copy(update={"annotations": (second,)}),
        uri(" https://example.org/b "),
        entity,
        uri("urn:example:b"),  # text, as it has no page
        uri("urn:example:b"),
    ]
    assert browl.overview.distinct_values(values, {}) == [
        iri.model_copy(update={"annotations": (first, second)}),
        entity,
        uri("urn:example:b"),
        uri("urn:example:b"),
    ]
    links = {IRI("urn:example:b"): EntityLink(IRI("urn:example:b"), "B", "/b")}
    assert browl.overview.distinct_values(values, links)[1:] == [entity]
    panel = browl.overview.AnnotationsPanel(groups=[AnnotationGroup(property=IRI(f"{NS}p"), values=tuple(values))])
    template = templates.env.from_string(
        '{% from "annotations.html" import annotation_list %}{{ annotation_list(panel, links, prose) }}'
    )
    html = template.render(panel=panel, links=links, prose=LinkedProse())
    assert html.count('<a href="https://example.org/b"') == 1 and html.count('<a href="/b">') == 1
    assert "first" in html and "second" in html


def test_long_literal_cut() -> None:
    """Check that a literal longer than `MAX_LITERAL_CHARS` is cut short."""
    lexical = "x" * (MAX_LITERAL_CHARS + 1)
    assert rendered(literal(lexical)) == f'<bdi class="value">{lexical[: MAX_LITERAL_CHARS - 1]}…</bdi>'


@pytest.mark.parametrize("invisible", ["\u202e", "\u200b", "\u00ad", "\ufeff"])
def test_invisible_encoded(invisible: str) -> None:
    """Check that an IRI's invisible characters are shown encoded, wherever an annotation shows it as text.

    As a value, linked or not, as an `xsd:anyURI` literal, and as a property's name; the `href` is unchanged. A
    bidirectional-text control, a zero-width space, a soft hyphen and a byte-order mark.
    """
    encoded = urllib.parse.quote(invisible)
    iri, shown = f"https://evil.example/{invisible}moc.elgoog", f"https://evil.example/{encoded}moc.elgoog"
    link = f'<a href="{iri}" rel="nofollow noreferrer"><code dir="ltr">{shown}</code></a>'
    assert rendered(IRIValue(iri=IRI(iri))) == link
    assert rendered(uri(iri)) == link
    assert rendered(IRIValue(iri=IRI(f"urn:a{invisible}b"))) == f'<code dir="ltr">urn:a{encoded}b</code>'
    template = templates.env.from_string('{% from "links.html" import named_iri %}{{ named_iri(iri, {}) }}')
    assert template.render(iri=iri) == f'<code dir="ltr">{shown}</code>'


def test_invisible_encoded_after_cut() -> None:
    """Check that an IRI is cut before it's encoded: one at `MAX_IRI_CHARS` isn't cut, no escape is split (§2.9)."""
    at_limit = "urn:" + "a" * (MAX_IRI_CHARS - 5) + "\u200b"
    assert rendered(IRIValue(iri=IRI(at_limit))) == f'<code dir="ltr">{at_limit[:-1]}%E2%80%8B</code>'
    longer = "urn:" + "a" * (MAX_IRI_CHARS - 6) + "\u200b" + "b" * 10
    assert rendered(IRIValue(iri=IRI(longer))) == f'<code dir="ltr">{longer[: MAX_IRI_CHARS - 2]}%E2%80%8B…</code>'


def group_html(values: Iterable[AnnotationValue]) -> str:
    """Return the HTML of an annotations panel with one property, of these values."""
    template = templates.env.from_string(
        '{% from "annotations.html" import annotation_list %}{{ annotation_list(panel, {}, prose) }}'
    )
    group = AnnotationGroup(property=IRI(f"{NS}note"), values=tuple(values))
    return template.render(panel=browl.overview.AnnotationsPanel(groups=[group]), prose=LinkedProse())


def panel_html(values: int) -> str:
    """Return the HTML of an annotations panel with one property, of this many values: "v0", "v1", ..."""
    return group_html(literal(f"v{i}") for i in range(values))


@pytest.mark.parametrize("values", [1, VALUE_FOLD.most, VALUE_FOLD.most + 1, 250])
def test_values_folded(values: int) -> None:
    """Check that a property's values past `VALUE_FOLD.most` are folded after the first few, all still in the page."""
    html = panel_html(values)
    assert re.findall(r'<bdi class="value">(v\d+)</bdi>', html) == [f"v{i}" for i in range(values)]
    folded = values > VALUE_FOLD.most
    assert ("<details" in html) is folded
    if folded:
        unfolded, rest = html.split('<details class="list-fold">')
        assert unfolded.count("<dd>") == VALUE_FOLD.shown + 1  # and the fold's own, last
        assert unfolded.endswith("<dd>")
        assert f"<summary>{values - VALUE_FOLD.shown:,} more values</summary>" in rest
        assert rest.count("<li>") == values - VALUE_FOLD.shown
    else:
        assert html.count("<dd>") == values


def test_folded_value_annotated() -> None:
    """Check that a folded value keeps its axiom annotations."""
    source = owl.Annotation(
        property=owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{NS}source")),
        value=owl.Literal(lexical="a source", datatype=IRI(f"{XSD}string")),
    )
    values = [literal(f"v{i}") for i in range(VALUE_FOLD.most)]
    values.append(literal("last").model_copy(update={"annotations": (source,)}))
    _, rest = group_html(values).split('<details class="list-fold">')
    assert re.search(r'<li><bdi class="value">last</bdi> <span class="axiom-annotations">.*a source', rest, re.DOTALL)


def test_values_folded_page(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an entity page folds a property's many values, and the JSON API still returns them all."""
    count = VALUE_FOLD.most + 1

    async def fetched(*args: object) -> list[tuple[IRI, LiteralValue]]:
        return [(IRI(f"{RDFS}comment"), literal(f"synonym {i}")) for i in range(count)]

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    app = make_app()
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(A, EntityType.CLASS)]))
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        page = client.get("/_browl/hash", params=PANEL).text
        served = client.get("/_browl/api/v1/entity/annotations", params={"iri": A}).json()
    assert f"<summary>{count - VALUE_FOLD.shown} more values</summary>" in page
    assert all(f">synonym {i}</bdi>" in page for i in range(count))
    [group] = served["groups"]
    assert len(group["values"]) == count

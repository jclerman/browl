"""Tests for entities' and the ontology's RDF (U-23): content negotiation, download links, and the formats."""

import contextlib
import dataclasses
import logging
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from rdflib import Graph, Literal, URIRef
from rdflib.compare import isomorphic

import browl.download
import browl.entity_rdf
import browl.imports
from browl import owlapi
from browl.axioms import Fragment, TooManyAxiomsError
from browl.download import CACHE_DIR
from browl.entity_rdf import file_name
from browl.enums import EntityType, JobStage
from browl.fuseki import SparqlError
from browl.jobs import JobState
from browl.rdf import OWL, RDFS
from browl.rdf import RDF as RDF_NS
from browl.rdf_formats import FORMAT_SPECS, RdfFormat, negotiate
from tests.helpers import Element, Elements, StaticServer, TestClient, derived_stage, make_app, parsed_rdf

pytestmark = pytest.mark.usefixtures("data_dir")

ONTOLOGY = "http://example.org/onto"
"""The ontology's IRI, native under the tests' `BASE_URL`, so at `/onto`."""

HEART = f"{ONTOLOGY}#Heart"
ORGAN = "http://example.org/Organ"
OTHER = "http://other.org/x"
SHARED = ["http://other.org/s", "https://other.org/s"]
ENTITIES = [
    (HEART, EntityType.CLASS),
    (ORGAN, EntityType.CLASS),
    (OTHER, EntityType.OBJECT_PROPERTY),
    *((iri, EntityType.CLASS) for iri in SHARED),
]

TRIPLES = (
    f"<{ORGAN}> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://www.w3.org/2002/07/owl#Class> .\n"
    f'<{ORGAN}> <http://www.w3.org/2000/01/rdf-schema#label> "organ"@en .\n'
    f"<{ORGAN}> <http://www.w3.org/2000/01/rdf-schema#subClassOf> _:b0 .\n"
    "_:b0 <http://www.w3.org/2002/07/owl#onProperty> <http://other.org/x> .\n"
    f"_:b0 <http://www.w3.org/2002/07/owl#someValuesFrom> <{HEART}> .\n"
).encode()
"""A fragment, as Fuseki sends it: a class, its label, and a restriction through a blank node. The stand-in Fuseki
(`tests.helpers.empty_fuseki`) writes it in each format with rdflib."""

BROWSER = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
"""A browser's usual `Accept` header for a page."""

RDF_ROUTE = "/_browl/rdf"


def rdf_href(iri: str, format_: RdfFormat) -> str:
    """Return the link to an entity's RDF in a format, as pages give it."""
    return f"{RDF_ROUTE}?iri={urllib.parse.quote(iri, safe='')}&format={format_}"


def varies(response: Any) -> list[str]:
    """Return the headers a response's `Vary` names."""
    return [name.strip() for name in response.headers.get("vary", "").split(",")]


def parsed(body: bytes | str, format_: RdfFormat) -> Graph:
    """Return RDF in a format, parsed with rdflib."""
    return parsed_rdf(body, FORMAT_SPECS[format_].media_type)


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make an entity's fragment `TRIPLES`, without Fuseki, recording the IRIs fetched."""
    calls = []

    async def fetch(sparql: object, dataset: str, iri: str, graphs: object, **options: Any) -> Fragment:
        assert options["whole"]
        calls.append(iri)
        return Fragment(TRIPLES)

    monkeypatch.setattr(browl.entity_rdf, "fetch_fragment", fetch)
    return calls


@pytest.fixture
def app() -> FastAPI:
    """Return an app with default settings."""
    return make_app()


@pytest.fixture
def client(app: FastAPI, fetched: list[str]) -> Iterator[TestClient]:
    """Yield a client of an app with the ontology and `ENTITIES` loaded, whose fragments are `TRIPLES`."""
    with TestClient(app, follow_redirects=False) as test_client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage(ENTITIES, ONTOLOGY, "Onto"))
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        yield test_client


@pytest.mark.parametrize(
    ("accept", "expected"),
    [
        (None, None),
        ("*/*", None),
        (BROWSER, None),
        ("text/*", None),  # a tie with Turtle: HTML
        ("Application/LD+JSON", RdfFormat.JSON_LD),
        ("application/*", RdfFormat.RDF_XML),  # the first application/ format
        ("application/rdf+xml, text/turtle", RdfFormat.TURTLE),  # a tie: the first in the table
        ("text/turtle;q=0.5, application/rdf+xml;q=0.9", RdfFormat.RDF_XML),
        ("text/turtle;q=0.9, text/html", None),
        ("text/html;q=0, */*", RdfFormat.TURTLE),
        ("text/turtle;q=0", None),
        ("text/turtle;q=x, application/n-triples;q=0.5", RdfFormat.N_TRIPLES),  # not a quality: ignored
        ("text/turtle;q=2", None),
        ('application/ld+json;profile="http://www.w3.org/ns/json-ld#expanded"', RdfFormat.JSON_LD),
        ("text/turtle, text/turtle;q=0", RdfFormat.TURTLE),  # the first of repeated ranges
        ("nonsense", None),
    ],
)
def test_negotiate(accept: str | None, expected: RdfFormat | None) -> None:
    """Check the format `Accept` chooses: by quality and specificity, HTML winning ties, then Turtle."""
    assert negotiate(accept) is expected


@pytest.mark.parametrize(
    ("iri", "name"),
    [
        (HEART, "Heart.ttl"),
        (ORGAN, "Organ.ttl"),
        ("http://example.org/onto/", "onto.ttl"),
        ("http://example.org/a%20b", "entity.ttl"),
        ("urn:isbn:123", "entity.ttl"),
        ("http://example.org/onto#", "onto.ttl"),
    ],
)
def test_file_name(iri: str, name: str) -> None:
    """Check an entity's RDF's file name: its fragment, else its last segment, if a plain name, else `entity`."""
    assert file_name(iri, RdfFormat.TURTLE) == name


@pytest.mark.parametrize("format_", list(RdfFormat))
@pytest.mark.parametrize("by_link", [False, True], ids=["url", "link"])
def test_rdf(client: TestClient, fetched: list[str], format_: RdfFormat, by_link: bool) -> None:
    """Check an entity's RDF in each format, by its URL's `Accept` and by its download link, a hash IRI's too.

    By its URL, it varies with `Accept`; by its link, it's a file to download, named for the IRI.
    """
    spec = FORMAT_SPECS[format_]
    path, headers = (rdf_href(HEART, format_), {}) if by_link else ("/Organ", {"Accept": spec.media_type})
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == spec.media_type
    assert response.headers["etag"] == f'W/"1-{format_}"'
    assert isomorphic(parsed(response.content, format_), Graph().parse(data=TRIPLES, format="nt"))
    disposition = f'attachment; filename="Heart{spec.suffix}"' if by_link else None
    assert response.headers.get("content-disposition") == disposition
    assert ("Accept" in varies(response)) is not by_link
    head = client.head(path, headers=headers)
    assert (head.status_code, head.content, head.headers["content-type"]) == (
        200,
        b"",
        response.headers["content-type"],
    )
    assert fetched == [HEART if by_link else ORGAN] * 2


@pytest.mark.parametrize("accept", [None, "*/*", BROWSER, "text/html, text/turtle;q=0.9"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_page_by_default(client: TestClient, fetched: list[str], accept: str | None, method: str) -> None:
    """Check that an entity's URL is its page for browsers and `*/*`, with `Vary` and the RDF's `Link` headers."""
    response = client.request(method, "/Organ", headers={} if accept is None else {"Accept": accept})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Accept" in varies(response)
    links = [
        f'<{rdf_href(ORGAN, format_)}>; rel="alternate"; type="{spec.media_type}"'
        for format_, spec in FORMAT_SPECS.items()
    ]
    assert response.headers["link"] == ", ".join(links)
    assert fetched == []


def alternates_of(text: str) -> list[tuple[str | None, str | None]]:
    """Return a page's `<link rel="alternate">` elements, as (type, href)."""
    return [(link.attrs["type"], link.attrs["href"]) for link in Elements(text).tagged("link", rel="alternate")]


def menu_of(text: str) -> list[tuple[str | None, str | None, str]]:
    """Return the links in a page's RDF menu, as (type, href, text)."""
    page = Elements(text)
    menus = page.tagged("details", class_="entity-rdf")
    links = [each for each in page.tagged("a") if any(menu in _ancestors(each) for menu in menus)]
    return [(link.attrs["type"], link.attrs["href"], link.words) for link in links]


def _ancestors(element: Element) -> list[Element]:
    """Return the elements an element is in, innermost first."""
    found, parent = [], element.parent
    while parent is not None:
        found.append(parent)
        parent = parent.parent
    return found


@pytest.mark.parametrize(("path", "iri"), [("/Organ", ORGAN), ("/_browl/hash?path=/onto&fragment=Heart", HEART)])
def test_page_links(client: TestClient, path: str, iri: str) -> None:
    """Check that an entity's page names its RDF in each format in its head, and in its RDF menu, Turtle first."""
    text = client.get(path).text
    expected = [(spec.media_type, rdf_href(iri, format_)) for format_, spec in FORMAT_SPECS.items()]
    assert alternates_of(text) == expected
    assert menu_of(text) == [
        (media_type, href, spec.label) for (media_type, href), spec in zip(expected, FORMAT_SPECS.values(), strict=True)
    ]


def test_download_link_default_format(client: TestClient) -> None:
    """Check that the RDF route without a format gives Turtle, and refuses an unknown one."""
    response = client.get(RDF_ROUTE, params={"iri": ORGAN})
    assert response.headers["content-type"].startswith("text/turtle")
    assert client.get(RDF_ROUTE, params={"iri": ORGAN, "format": "owl"}).status_code == 422


def test_not_modified(client: TestClient, fetched: list[str]) -> None:
    """Check that a matching `If-None-Match` gets 304 before anything is fetched, and a new load changes the tag."""
    first = client.get(rdf_href(ORGAN, RdfFormat.TURTLE))
    etag = first.headers["etag"]
    for path, headers in [(rdf_href(ORGAN, RdfFormat.TURTLE), {}), ("/Organ", {"Accept": "text/turtle"})]:
        response = client.get(path, headers={**headers, "If-None-Match": etag})
        assert response.status_code == 304
        assert response.headers["etag"] == etag
    assert fetched == [ORGAN]
    other = client.get(rdf_href(ORGAN, RdfFormat.N_TRIPLES), headers={"If-None-Match": etag})
    assert other.status_code == 200
    client.call(client.app.state.jobs.start)
    client.call(client.app.state.jobs.wait)
    assert client.get(rdf_href(ORGAN, RdfFormat.TURTLE), headers={"If-None-Match": etag}).status_code == 200


def test_not_found(client: TestClient, fetched: list[str]) -> None:
    """Check that the RDF route is 404 for an IRI with no entity, and an entity URL's path that has none, too."""
    response = client.get(RDF_ROUTE, params={"iri": "http://example.org/none"})
    assert response.status_code == 404
    assert response.json() == {"detail": "No entity has this IRI."}
    assert client.get("/none", headers={"Accept": "text/turtle"}).status_code == 404
    assert fetched == []


def test_shared_url(client: TestClient, fetched: list[str]) -> None:
    """Check that a URL several IRIs share is their disambiguation page, and each one's fallback URL negotiates."""
    page = client.get("/other.org/s", headers={"Accept": "text/turtle"})
    assert page.headers["content-type"].startswith("text/html")
    assert "Accept" in varies(page)
    assert "link" not in page.headers
    assert alternates_of(page.text) == []
    fallback = client.get("/_browl/iri", params={"iri": SHARED[1]}, headers={"Accept": "text/turtle"})
    assert fallback.headers["content-type"].startswith("text/turtle")
    assert "Accept" in varies(fallback)
    assert fetched == [SHARED[1]]


def test_too_large(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that an entity's RDF past its cap gets 500, naming the setting but not its value, and the whole ontology.

    The whole ontology's download, which holds the entity's triples, is in the detail and a `Link` header; the cap's
    value is only logged.
    """
    too_many_message = "the fragment comes to 9,000,000 bytes, more than 8,000,000"

    async def too_many(*args: object, **options: object) -> Fragment:
        raise TooManyAxiomsError(too_many_message)

    monkeypatch.setattr(browl.entity_rdf, "fetch_fragment", too_many)
    with caplog.at_level(logging.WARNING, logger="browl.entity_rdf"):
        response = client.get(rdf_href(ORGAN, RdfFormat.RDF_XML))
    whole = "/_browl/download/served?format=rdf"
    assert response.status_code == 500
    assert response.json() == {
        "detail": "This entity's RDF is larger than this server serves for one entity (RDF_MAX_BYTES). The whole"
        f" ontology, which holds it, can be downloaded from {whole}."
    }
    assert response.headers["link"] == f'<{whole}>; rel="alternate"; type="application/rdf+xml"'
    [message] = [record.getMessage() for record in caplog.records]
    assert message == f"Not serving the RDF of {ORGAN}: {too_many_message} (RDF_MAX_BYTES=8000000)"


def test_query_fails(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that an entity's RDF that can't be read gets 500, logged."""

    async def failed(*args: object, **options: object) -> Fragment:
        raise SparqlError("Fuseki failed")

    monkeypatch.setattr(browl.entity_rdf, "fetch_fragment", failed)
    with caplog.at_level(logging.ERROR, logger="browl.entity_rdf"):
        response = client.get("/Organ", headers={"Accept": "text/turtle"})
    assert response.status_code == 500
    assert response.json() == {"detail": "This entity's RDF couldn't be read."}
    assert "Accept" in varies(response)
    assert [record.getMessage() for record in caplog.records] == [f"Couldn't serve the RDF of {ORGAN}"]


def test_loading(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that while a load runs, an entity's RDF gets the "loading" page, by its URL and its link."""
    state: JobState = client.app.state.jobs.state
    running = dataclasses.replace(state, finished_at=None)

    async def current() -> JobState:
        return running

    monkeypatch.setattr(client.app.state.jobs, "current", current)
    for response in (
        client.get(rdf_href(ORGAN, RdfFormat.TURTLE)),
        client.get("/Organ", headers={"Accept": "text/turtle"}),
    ):
        assert response.status_code == 503
        assert response.headers["retry-after"]


@pytest.mark.parametrize("format_", list(RdfFormat))
def test_ontology_iri_redirects(client: TestClient, fetched: list[str], format_: RdfFormat) -> None:
    """Check that the ontology's IRI asked for RDF redirects to the whole ontology's download in the format."""
    location = f"/_browl/download/served?format={format_}"
    for response in (
        client.get("/onto", headers={"Accept": FORMAT_SPECS[format_].media_type}),
        client.head("/onto", headers={"Accept": FORMAT_SPECS[format_].media_type}),
        client.get(RDF_ROUTE, params={"iri": ONTOLOGY, "format": str(format_)}),
    ):
        assert response.status_code == 303
        assert response.headers["location"] == location
        assert response.headers["cache-control"] == "no-store"
    assert fetched == []


def test_home_page_links(client: TestClient) -> None:
    """Check that the home page names the whole ontology's formats, by `Link` headers and in its head, with `Vary`."""
    response = client.get("/onto")
    assert "Accept" in varies(response)
    expected = [
        (spec.media_type, f"/_browl/download/served?format={format_}") for format_, spec in FORMAT_SPECS.items()
    ]
    assert alternates_of(response.text) == expected
    assert response.headers["link"] == ", ".join(
        f'<{href}>; rel="alternate"; type="{media_type}"' for media_type, href in expected
    )
    assert menu_of(response.text) == []


EX = "http://example.org/"
UPLOAD = f"""@prefix : <{ONTOLOGY}#> .
@prefix ex: <{EX}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<{ONTOLOGY}> a owl:Ontology ; owl:imports <{{imported}}> ; rdfs:label "Onto" .
:Heart a owl:Class ; rdfs:label "heart"@en ; rdfs:subClassOf ex:Organ ,
    [ a owl:Restriction ; owl:onProperty :partOf ; owl:someValuesFrom ex:Body ] .
[] a owl:Axiom ; owl:annotatedSource :Heart ; owl:annotatedProperty rdfs:subClassOf ; owl:annotatedTarget ex:Organ ;
    rdfs:comment "a source" .
ex:Organ a owl:Class ; rdfs:label "organ" .
ex:Body a owl:Class .
:partOf a owl:ObjectProperty .
ex:Old a owl:Class ; owl:deprecated true .
"""
"""An ontology with a hash IRI's blank-node axiom and annotated axiom, a deprecated class, and an import."""


def ttl_graph(text: str) -> Graph:
    """Return Turtle, parsed."""
    return Graph().parse(data=text, format="turtle")


@contextlib.contextmanager
def loaded(upload: str, fuseki_url: str, fuseki_base: Path, jena_home: Path) -> Iterator[TestClient]:
    """Yield a client of an app with real stages, Fuseki and Jena, once Turtle uploaded to it is loaded."""
    settings = {"FUSEKI_URL": fuseki_url, "FUSEKI_BASE": str(fuseki_base), "JENA_HOME": str(jena_home)}
    app = make_app(real_stages=True, settings=settings)
    with TestClient(app, follow_redirects=False) as client:
        files = {"ontology": ("onto.ttl", upload.encode())}
        assert client.post("/_browl/admin/upload", data={"reasoner": "none"}, files=files).status_code == 303
        client.call(app.state.jobs.wait)
        assert app.state.jobs.state.stage == JobStage.READY, app.state.jobs.state.reason
        yield client


def test_end_to_end(
    data_dir: Path,
    fuseki_url: str,
    fuseki_base: Path,
    jena_home: Path,
    site: StaticServer,
    jvm: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check an uploaded ontology's RDF: each entity's by its URL and link, the ontology's whole, converted once.

    An entity's triples parse with the OWLAPI to its page's axioms, a blank-node one and an annotated one included; a
    deprecated entity's and an imported one's come from the store, the import's graph too.
    """
    monkeypatch.setattr(browl.imports, "is_public", lambda address: True)  # the import is on the local server
    imported = site.url + "/imported.ttl"
    imported_turtle = f'<{imported}> a <{OWL}Ontology> .\n<{EX}Imported> a <{OWL}Class> ; <{RDFS}label> "imported" .\n'
    site.page("/imported.ttl", imported_turtle)
    upload = UPLOAD.replace("{imported}", imported)
    with loaded(upload, fuseki_url, fuseki_base, jena_home) as client:
        heart = client.get(rdf_href(HEART, RdfFormat.N_TRIPLES))
        assert heart.status_code == 200
        heart_graph = Graph().parse(data=heart.content, format="nt")
        assert len(list(heart_graph.triples((None, URIRef(f"{OWL}annotatedSource"), URIRef(HEART))))) == 1
        assert (URIRef(f"{EX}Organ"), URIRef(f"{RDF_NS}type"), URIRef(f"{OWL}Class")) in heart_graph  # a type

        with owlapi.ntriples_ontology(heart.content) as fragment:
            heart_axioms = sorted(str(axiom) for axiom in fragment.getAxioms())
        assert f'SubClassOf(Annotation(rdfs:comment "a source"^^xsd:string) <{HEART}> <{EX}Organ>)' in heart_axioms
        assert f"SubClassOf(<{HEART}> ObjectSomeValuesFrom(<{ONTOLOGY}#partOf> <{EX}Body>))" in heart_axioms

        turtle = ttl_graph(client.get(rdf_href(HEART, RdfFormat.TURTLE)).text)
        assert ("ex", URIRef(EX)) in set(turtle.namespaces())  # the upload's prefixes, as the dataset keeps them
        assert isomorphic(turtle, heart_graph)

        old = client.get("/Old", headers={"Accept": "text/turtle"})
        assert (URIRef(f"{EX}Old"), URIRef(f"{OWL}deprecated"), Literal(True)) in ttl_graph(old.text)
        imported_rdf = client.get("/Imported", headers={"Accept": "application/n-triples"})
        label = (URIRef(f"{EX}Imported"), URIRef(f"{RDFS}label"), Literal("imported"))
        assert label in Graph().parse(data=imported_rdf.content, format="nt")

        whole = ttl_graph(upload)
        for format_ in RdfFormat:
            redirect = client.get("/onto", headers={"Accept": FORMAT_SPECS[format_].media_type})
            assert redirect.status_code == 303
            response = client.get(redirect.headers["location"], headers={"Accept-Encoding": "identity"})
            assert response.status_code == 200
            assert isomorphic(parsed(response.content, format_), whole), format_
        cache = data_dir / "uploads" / str(client.app.state.jobs.state.ready_generation) / CACHE_DIR
        assert sorted(path.name for path in cache.iterdir()) == [
            "ontology.ttl.jsonld.gz",
            "ontology.ttl.nt.gz",
            "ontology.ttl.rdf.gz",
        ]


def test_base_direction(fuseki_url: str, fuseki_base: Path, jena_home: Path) -> None:
    """Check that an RDF 1.2 literal with a base direction, which rdflib can't read, comes through in each format."""
    upload = f"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<{ONTOLOGY}> a owl:Ontology .
<{ORGAN}> a owl:Class ; rdfs:label "عضو"@ar--rtl .
"""
    with loaded(upload, fuseki_url, fuseki_base, jena_home) as client:
        bodies = {format_: client.get(rdf_href(ORGAN, format_)) for format_ in RdfFormat}
    assert {format_: response.status_code for format_, response in bodies.items()} == dict.fromkeys(RdfFormat, 200)
    assert '"عضو"@ar--rtl' in bodies[RdfFormat.TURTLE].text
    assert f'<{ORGAN}> <{RDFS}label> "عضو"@ar--rtl .' in bodies[RdfFormat.N_TRIPLES].text
    assert 'its:dir="rtl"' in bodies[RdfFormat.RDF_XML].text
    assert "i18n#ar_rtl" in bodies[RdfFormat.JSON_LD].text

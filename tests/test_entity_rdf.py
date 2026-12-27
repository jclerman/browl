"""Tests for entities' and the ontology's RDF (U-23): content negotiation, download links, and the formats."""

import contextlib
import dataclasses
import json
import logging
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from fastapi import FastAPI
from rdflib import Graph, Literal, URIRef
from rdflib.compare import isomorphic

import browl.download
import browl.entity_rdf
import browl.imports
from browl import axioms, owl
from browl.axioms import Fragment, TooManyAxiomsError
from browl.download import CACHE_DIR
from browl.entity_rdf import file_name
from browl.enums import EntityType, JobStage
from browl.fuseki import SparqlError
from browl.jobs import JobState
from browl.rdf import OWL, RDFS
from browl.rdf import RDF as RDF_NS
from browl.rdf_formats import FORMAT_SPECS, RdfFormat, negotiate
from browl.settings import Settings
from tests.helpers import (
    Element,
    Elements,
    StaticServer,
    TestClient,
    derived_stage,
    empty_fuseki,
    make_app,
    parsed_rdf,
    sent_query,
)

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


@contextlib.contextmanager
def serving(app: FastAPI, entities: list[tuple[str, EntityType]]) -> Iterator[TestClient]:
    """Yield a client of an app with the ontology and `entities` loaded."""
    with TestClient(app, follow_redirects=False) as test_client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage(entities, ONTOLOGY, "Onto"))
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        yield test_client


@pytest.fixture
def client(app: FastAPI, fetched: list[str]) -> Iterator[TestClient]:
    """Yield a client of an app with the ontology and `ENTITIES` loaded, whose fragments are `TRIPLES`."""
    with serving(app, ENTITIES) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("accept", "expected"),
    [
        ("", None),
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
        ("text/turtle;q=x, application/n-triples;q=0.5", RdfFormat.TURTLE),  # not a quality: 1, as mimeparse reads it
        ("text/turtle;q=2", RdfFormat.TURTLE),  # likewise
        ("text/turtle, */*", RdfFormat.TURTLE),  # the more specific range wins a tie
        ("text/turtle;charset=utf-8", RdfFormat.TURTLE),
        ('application/ld+json;profile="a,b"', None),  # a quoted comma: mimeparse can't parse it, so the page
        ('application/ld+json;profile="http://www.w3.org/ns/json-ld#expanded"', RdfFormat.JSON_LD),
        ("text/turtle, text/turtle;q=0", RdfFormat.TURTLE),  # the first of repeated ranges
        ("nonsense", None),
    ],
)
def test_negotiate(accept: str, expected: RdfFormat | None) -> None:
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
        ('http://example.org/a"b', "entity.ttl"),
        ("http://example.org/é", "entity.ttl"),
        ("http://example.org/.hidden", "entity.ttl"),
        ("http://example.org\u2100/x#Foo", "Foo.ttl"),  # a valid IRI whose host `urllib.parse.urlsplit` refuses
    ],
)
def test_file_name(iri: str, name: str) -> None:
    """Check an entity's RDF's file name: its fragment, else its last segment, if a plain name, else `entity`."""
    assert file_name(iri, RdfFormat.TURTLE) == name


@pytest.mark.parametrize("format_", list(RdfFormat))
@pytest.mark.parametrize("by_link", [False, True], ids=["url", "link"])
@pytest.mark.parametrize("gzipped", [False, True], ids=["plain", "gzipped"])
def test_rdf(client: TestClient, fetched: list[str], format_: RdfFormat, by_link: bool, gzipped: bool) -> None:
    """Check an entity's RDF in each format, by its URL's `Accept` and by its download link, a hash IRI's too.

    By its URL, it varies with `Accept`; by its link, it's a file to download, named for the IRI. Either way, it's
    gzipped for a client that accepts gzip, however small, and varies with `Accept-Encoding`.
    """
    spec = FORMAT_SPECS[format_]
    path, headers = (rdf_href(HEART, format_), {}) if by_link else ("/Organ", {"Accept": spec.media_type})
    headers["Accept-Encoding"] = "gzip" if gzipped else "identity"
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == spec.media_type
    assert response.headers.get("content-encoding") == ("gzip" if gzipped else None)  # the client decompresses it
    assert "Accept-Encoding" in varies(response)
    assert response.headers["etag"] == f'W/"1-{format_}{"+gzip" if gzipped else ""}"'
    assert isomorphic(parsed_rdf(response.content, format_), Graph().parse(data=TRIPLES, format="nt"))
    disposition = f'attachment; filename="Heart{spec.suffix}"' if by_link else None
    assert response.headers.get("content-disposition") == disposition
    assert ("Accept" in varies(response)) is not by_link
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox"
    head = client.head(path, headers=headers)
    assert (head.status_code, head.content, head.headers["content-type"]) == (
        200,
        b"",
        response.headers["content-type"],
    )
    assert fetched == [HEART if by_link else ORGAN] * 2


def test_query_named(fetched: list[str]) -> None:
    """Check that the query for an entity's RDF is sent with its name and the entity, and no prologue (#384).

    Fuseki would write a prologue's prefixes in the RDF.
    """
    queries: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/sparql"):
            queries.append(sent_query(request)[0])
        return empty_fuseki(request)

    with serving(make_app(httpx2.MockTransport(handler)), ENTITIES) as test_client:
        assert test_client.get(rdf_href(HEART, RdfFormat.TURTLE)).status_code == 200
    [query] = queries
    assert query.startswith(f"# entity-rdf <{HEART}>\n\nCONSTRUCT ")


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
    """Check that a matching `If-None-Match` gets 304 before anything is fetched, and a new load changes the tag.

    It matches weakly, so the tag without `W/` and `*` match too; at the entity's URL, it varies with `Accept`.
    """
    first = client.get(rdf_href(ORGAN, RdfFormat.TURTLE))
    etag = first.headers["etag"]
    for path, headers in [(rdf_href(ORGAN, RdfFormat.TURTLE), {}), ("/Organ", {"Accept": "text/turtle"})]:
        for condition in (etag, etag.removeprefix("W/"), "*"):
            response = client.get(path, headers={**headers, "If-None-Match": condition})
            assert response.status_code == 304
            assert response.headers["etag"] == etag
            assert ("Accept" in varies(response)) is (path == "/Organ")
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
    for path, params in [("/none", {}), ("/_browl/iri", {"iri": "urn:x:none"})]:
        response = client.get(path, params=params, headers={"Accept": "text/turtle"})
        assert response.status_code == 404
        assert "Accept" in varies(response)  # an entity URL's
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
    whole = "/_browl/download/served?format=rdfxml"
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
    """Check that while a load runs with none served, an entity's RDF gets "loading", by its URL and its link."""
    state: JobState = client.app.state.jobs.state
    running = dataclasses.replace(state, finished_at=None, served=None)

    async def current() -> JobState:
        return running

    monkeypatch.setattr(client.app.state.jobs, "current", current)
    for path, headers in [(rdf_href(ORGAN, RdfFormat.TURTLE), {}), ("/Organ", {"Accept": "text/turtle"})]:
        response = client.get(path, headers=headers)
        assert response.status_code == 503
        assert response.headers["retry-after"]
        assert ("Accept" in varies(response)) is (path == "/Organ")  # an entity URL's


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
        assert ("Accept" in varies(response)) is (response.request.url.path == "/onto")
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


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ([("Accept", "")], "text/html"),
        ([("Accept", "text/html;q=0.1"), ("Accept", "text/turtle")], "text/turtle"),  # every field read
        ([("Accept", "text/turtle;charset=utf-8")], "text/turtle"),
    ],
    ids=["empty", "two-fields", "parameter"],
)
def test_accept_fields(client: TestClient, fields: list[tuple[str, str]], expected: str) -> None:
    """Check that an empty `Accept` gets the page, and that every `Accept` field is read, with its parameters."""
    response = client.get("/Organ", headers=fields)
    assert response.headers["content-type"].split(";")[0] == expected


def test_serialization_fails(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an entity's RDF that Fuseki fails to write gets 500, as one it fails to read does."""

    async def failed(*args: object) -> bytes:
        raise SparqlError("Fuseki failed")

    monkeypatch.setattr(client.app.state.sparql, "construct_as", failed)
    response = client.get(rdf_href(ORGAN, RdfFormat.JSON_LD))
    assert (response.status_code, response.json()) == (500, {"detail": "This entity's RDF couldn't be read."})


HELD_S = 2
"""How long `test_busy` holds the serialization limit at most: well past the wait it sets, so a request that
waits for the limit gets 200, not 503, rather than hanging."""


def test_busy(client: TestClient, fetched: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that while another entity's RDF is served past the wait, a request gets 503 without fetching anything."""
    monkeypatch.setattr(browl.entity_rdf, "SERIALIZATION_WAIT_S", 0.05)
    limiter, holder = client.app.state.rdf_serializations, object()

    async def answered_event() -> anyio.Event:
        return anyio.Event()

    answered = client.call(answered_event)

    async def release() -> None:
        """Release the limit once the request is answered, or after `HELD_S`, so one that waits for it ends."""
        with anyio.move_on_after(HELD_S):
            await answered.wait()
        limiter.release_on_behalf_of(holder)

    client.call(limiter.acquire_on_behalf_of, holder)
    released = client.start_task_soon(release)
    try:
        response = client.get("/Organ", headers={"Accept": "text/turtle"})
    finally:
        client.call(answered.set)
        released.result()
    assert response.status_code == 503
    assert response.headers["retry-after"] == str(browl.entity_rdf.SERIALIZATION_WAIT_S)
    assert "Accept" in varies(response)
    assert fetched == []
    assert client.get("/Organ", headers={"Accept": "text/turtle"}).status_code == 200


HTTPS_ONTOLOGY = ONTOLOGY.replace("http:", "https:", 1)
"""A class's IRI that differs from the ontology's only in its scheme, so has its URL (DESIGN.md §2.3)."""


def test_shares_ontology_url(app: FastAPI, fetched: list[str]) -> None:
    """Check that an entity sharing its URL with the ontology's IRI has its own RDF, not the whole ontology's."""
    with serving(app, [*ENTITIES, (HTTPS_ONTOLOGY, EntityType.CLASS)]) as client:
        page = client.get("/_browl/iri", params={"iri": HTTPS_ONTOLOGY})
        expected = [(spec.media_type, rdf_href(HTTPS_ONTOLOGY, format_)) for format_, spec in FORMAT_SPECS.items()]
        assert alternates_of(page.text) == expected
        assert page.headers["link"] == ", ".join(
            f'<{href}>; rel="alternate"; type="{type_}"' for type_, href in expected
        )
        rdf = client.get("/_browl/iri", params={"iri": HTTPS_ONTOLOGY}, headers={"Accept": "text/turtle"})
        assert rdf.status_code == 200
        assert rdf.headers["content-type"].startswith("text/turtle")
    assert fetched == [HTTPS_ONTOLOGY]


def test_punned_ontology_iri(app: FastAPI, fetched: list[str]) -> None:
    """Check that an ontology IRI also declared a class redirects to the whole ontology, but downloads its own triples.

    The whole ontology holds the class's triples; its `rdf?iri=` link serves them alone.
    """
    with serving(app, [*ENTITIES, (ONTOLOGY, EntityType.CLASS)]) as client:
        redirect = client.get("/onto", headers={"Accept": "text/turtle"})
        assert (redirect.status_code, redirect.headers["location"]) == (303, "/_browl/download/served?format=ttl")
        assert client.get("/onto").headers["link"].startswith("</_browl/download/served?format=ttl>")
        own = client.get(rdf_href(ONTOLOGY, RdfFormat.TURTLE))
        assert own.status_code == 200
        assert own.headers["content-disposition"] == 'attachment; filename="onto.ttl"'
    assert fetched == [ONTOLOGY]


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
ex:Body a owl:Class ;
    rdfs:subClassOf [ a owl:Restriction ; owl:onProperty ex:near ; owl:someValuesFrom ex:Organ ] .
:partOf a owl:ObjectProperty .
ex:Old a owl:Class ; owl:deprecated true .
ex:heart1 a owl:NamedIndividual ; ex:near ex:heart2 .
ex:heart2 a owl:NamedIndividual .
"""
"""An ontology with a hash IRI's blank-node axiom and annotated axiom, a deprecated class, an import, and an assertion
of an undeclared object property (`ex:near`, one by its use in a restriction)."""


@contextlib.contextmanager
def loaded(upload: str, fuseki_url: str, fuseki_base: Path, jena_home: Path, **settings: str) -> Iterator[TestClient]:
    """Yield a client of an app with real stages, Fuseki and Jena, and any other settings, once an upload is loaded."""
    settings |= {"FUSEKI_URL": fuseki_url, "FUSEKI_BASE": str(fuseki_base), "JENA_HOME": str(jena_home)}
    app = make_app(real_stages=True, settings=settings)
    with TestClient(app, follow_redirects=False) as client:
        files = {"ontology": ("onto.ttl", upload.encode())}
        assert client.post("/_browl/admin/upload", data={"reasoner": "none"}, files=files).status_code == 303
        client.call(app.state.jobs.wait)
        assert app.state.jobs.state.stage == JobStage.READY, app.state.jobs.state.reason
        yield client


HEART_PAGE = "/_browl/hash?path=/onto&fragment=Heart"
"""The page of `HEART`, a hash IRI's, as its page's script fetches it."""


def ex_prefix(text: str, format_: RdfFormat) -> str | None:
    """Return the namespace RDF in a format names `ex:`, if it names one; N-Triples names none."""
    if format_ is RdfFormat.JSON_LD:
        return json.loads(text)["@context"].get("ex")
    namespace = dict(parsed_rdf(text, format_).namespaces()).get("ex")
    return None if namespace is None else str(namespace)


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

    An entity's triples, in each format as Fuseki writes it with the upload's prefixes, are one graph, which parses with
    the OWLAPI to the axioms its page renders, a blank-node one and an annotated one included, and with the
    declarations the page adds for undeclared properties; a deprecated entity's and an imported one's come from the
    store, the import's graph too.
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
        for format_ in RdfFormat:
            text = client.get(rdf_href(HEART, format_)).text
            assert isomorphic(parsed_rdf(text, format_), heart_graph), format_
            assert ex_prefix(text, format_) == (None if format_ is RdfFormat.N_TRIPLES else EX), format_

        heart_axioms = sorted(axiom.manchester for axiom in axioms.entity_axioms(heart.content, HEART))
        assert f"<{HEART}> SubClassOf <{ONTOLOGY}#partOf> some <{EX}Body>" in heart_axioms
        renderer = client.app.state.renderer
        rendered: list[str] = []

        async def recorded(key: object, ntriples: bytes, iri: str) -> list[owl.AnyAxiom]:
            found = await type(renderer).entity_axioms(renderer, key, ntriples, iri)
            rendered.extend(axiom.manchester for axiom in found)
            return found

        monkeypatch.setattr(renderer, "entity_axioms", recorded)
        assert client.get(HEART_PAGE).status_code == 200
        assert sorted(rendered) == heart_axioms
        assert any(axiom.annotations for axiom in axioms.entity_axioms(heart.content, HEART))

        near = client.get("/heart1", headers={"Accept": "application/n-triples"})
        assert f"<{EX}near> <{RDF_NS}type> <{OWL}ObjectProperty> .".encode() in near.content  # declared, as on its page
        assert [axiom.kind for axiom in axioms.entity_axioms(near.content, f"{EX}heart1")] == [
            "ObjectPropertyAssertion"
        ]

        old = client.get("/Old", headers={"Accept": "text/turtle"})
        assert (URIRef(f"{EX}Old"), URIRef(f"{OWL}deprecated"), Literal(True)) in parsed_rdf(old.text, RdfFormat.TURTLE)
        imported_rdf = client.get("/Imported", headers={"Accept": "application/n-triples"})
        label = (URIRef(f"{EX}Imported"), URIRef(f"{RDFS}label"), Literal("imported"))
        assert label in Graph().parse(data=imported_rdf.content, format="nt")

        whole = parsed_rdf(upload, RdfFormat.TURTLE)
        for format_ in RdfFormat:
            redirect = client.get("/onto", headers={"Accept": FORMAT_SPECS[format_].media_type})
            assert redirect.status_code == 303
            response = client.get(redirect.headers["location"], headers={"Accept-Encoding": "identity"})
            assert response.status_code == 200
            assert isomorphic(parsed_rdf(response.content, format_), whole), format_
        cache = data_dir / "uploads" / str(client.app.state.jobs.state.ready_generation) / CACHE_DIR
        assert sorted(path.name for path in cache.iterdir()) == [
            "ontology.ttl.jsonld.gz",
            "ontology.ttl.nt.gz",
            "ontology.ttl.rdf.gz",
        ]


def test_past_render_caps(fuseki_url: str, fuseki_base: Path, jena_home: Path, jvm: None) -> None:
    """Check that an entity whose axioms are too many to show still has its whole RDF, under `RDF_MAX_BYTES`.

    Past `RDF_MAX_BYTES`, it gets the 500 that says so.
    """
    upload = UPLOAD.replace(" ; owl:imports <{imported}>", "")
    with loaded(upload, fuseki_url, fuseki_base, jena_home, RENDER_MAX_BYTES="300") as client:
        assert "This entity has too many axioms to show here." in client.get(HEART_PAGE).text
        heart = client.get(rdf_href(HEART, RdfFormat.N_TRIPLES))
        assert heart.status_code == 200
        assert len(heart.content) > 300
        assert b'"a source"' in heart.content  # with its annotations
        settings: Settings = client.app.state.settings
        client.app.state.settings = settings.model_copy(update={"rdf_max_bytes": 300})
        too_large = client.get(rdf_href(HEART, RdfFormat.N_TRIPLES))
    assert too_large.status_code == 500
    assert "RDF_MAX_BYTES" in too_large.json()["detail"]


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

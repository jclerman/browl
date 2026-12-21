"""An entity's RDF (U-23), by content negotiation at its URL and from its download links (DESIGN.md §2.8, RDF).

An entity's RDF is the fragment its page's axioms are rendered from (`browl.axioms.fetch_fragment`): its own triples
with their blank-node closure, the axioms that list or mention it, symmetric axioms stated on other entities, their
axiom annotations, and the types of the IRIs they mention, with the declarations the page adds
(`browl.overview.declared`). It's fetched whole, annotations included, under a cap of its own (`RDF_MAX_BYTES`), and
serialized with rdflib in a format of `browl.rdf_formats`, with the site's prefixes. The ontology's own RDF is the whole
ontology, a download (`browl.download`).
"""

import logging
import sqlite3
from collections.abc import Iterable, Sequence
from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import urlsplit

import anyio
import anyio.to_thread
from fastapi import APIRouter, Query, Request, status
from fastapi.responses import JSONResponse, Response
from rdflib import Graph, Literal, URIRef

from browl.axioms import TooManyAxiomsError, fetch_fragment
from browl.derived import entities_with_iri
from browl.download import DownloadVersion, download_path, is_plain_name, not_modified
from browl.enums import EntityType
from browl.fuseki import SparqlError
from browl.jobs import JobState
from browl.loading import dataset_name
from browl.names import curie_prefixes
from browl.overview import declared
from browl.pages import href, read_derived
from browl.precache.core import logged_iri
from browl.rdf import RDFSyntaxError
from browl.rdf_formats import FORMAT_SPECS, Alternate, RdfFormat, alternates
from browl.settings import Settings
from browl.tabs import with_query
from browl.usages import ready_store

logger = logging.getLogger(__name__)

RDF_PATH = "rdf"
"""The path, under the reserved prefix, of an entity's RDF in a format: `rdf?iri=…&format=…`."""

RDF_THREADS = 2
"""How many threads may serialize entities' RDF at once (`app.state.rdf_threads`): each holds its triples as rdflib's
graph, about 30 times their N-Triples' size, up to `RDF_MAX_BYTES` of them."""

DEFAULT_STEM = "entity"
"""An entity's RDF's file name without its suffix when its IRI's last segment isn't a plain file name (`file_name`)."""

router = APIRouter(prefix=f"/{RDF_PATH}", tags=["Download"])
"""The route of entities' RDF, under the reserved prefix; public, and in the API's docs."""


def entity_alternates(request: Request, iri: str) -> list[Alternate]:
    """Return the links to an entity's RDF in each format, at the RDF route, which names any IRI, hash IRIs too."""
    prefix: str = request.app.state.settings.reserved_prefix
    return alternates(href(request, with_query(f"/{prefix}/{RDF_PATH}", [("iri", iri)])), "&")


def ontology_alternates(request: Request) -> list[Alternate]:
    """Return the links to the whole ontology, as served, in each format: the `served` download's."""
    prefix: str = request.app.state.settings.reserved_prefix
    return alternates(href(request, download_path(prefix, DownloadVersion.SERVED)))


def ontology_redirect(request: Request, format_: RdfFormat) -> Response:
    """Return a redirect (303 See Other) to the whole ontology, as served, in a format: what its IRI's RDF is.

    Not stored, as the next load can change what it serves.
    """
    location = next(link.href for link in ontology_alternates(request) if link.format is format_)
    return Response(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": location, "Cache-Control": "no-store"})


def file_name(iri: str, format_: RdfFormat) -> str:
    """Return the name an entity's RDF is downloaded as: its IRI's fragment or last path segment, and the suffix.

    A segment that isn't a plain file name (`browl.download.is_plain_name`) gives `DEFAULT_STEM`.

    Examples:
        >>> file_name("http://purl.obolibrary.org/obo/UBERON_0000948", RdfFormat.TURTLE)
        'UBERON_0000948.ttl'
        >>> file_name("http://example.org/onto#Foo", RdfFormat.JSON_LD), file_name("urn:x:a b", RdfFormat.RDF_XML)
        ('Foo.jsonld', 'entity.rdf')
    """
    parts = urlsplit(iri)
    segment = parts.fragment or PurePosixPath(parts.path).name
    return f"{segment if is_plain_name(segment) else DEFAULT_STEM}{FORMAT_SPECS[format_].suffix}"


async def entity_rdf(request: Request, state: JobState, iri: str, format_: RdfFormat, *, download: bool) -> Response:
    """Return an entity's RDF in a format; with `Content-Disposition: attachment` if it's a `download`.

    Its `ETag` is weak, from the generation and the format, so a client can revalidate it; 304 Not Modified for a
    matching `If-None-Match`, before anything is fetched. `HEAD` fetches and serializes it too, for its length.

    Args:
        request: The request.
        state: The job state the entity was found with, whose ready generation is read.
        iri: The entity's IRI.
        format_: The format.
        download: Whether it's downloaded from its link, rather than asked for at the entity's URL.
    """
    generation, graphs = ready_store(state)
    headers = {"ETag": f'W/"{generation}-{format_}"', "Cache-Control": "no-cache"}
    if (unchanged := not_modified(request, headers)) is not None:
        return unchanged
    settings: Settings = request.app.state.settings
    try:
        fragment = await fetch_fragment(
            request.app.state.sparql,
            dataset_name(generation),
            iri,
            graphs,
            max_bytes=settings.rdf_max_bytes,
            whole=True,
        )
        fragment = await declared(request, generation, fragment, iri)
    except TooManyAxiomsError as error:
        logger.warning("Not serving the RDF of %s: %s", logged_iri(iri), error)
        whole = ontology_alternates(request)[0].href
        detail = (
            f"This entity's RDF comes to more than {settings.rdf_max_bytes:,} bytes of N-Triples (RDF_MAX_BYTES), the"
            f" most this server serves for one entity. The whole ontology can be downloaded from {whole}."
        )
        return JSONResponse({"detail": detail}, status.HTTP_413_CONTENT_TOO_LARGE)
    except (SparqlError, RDFSyntaxError):
        logger.exception("Couldn't read the RDF of %s", logged_iri(iri))
        return JSONResponse({"detail": "This entity's RDF couldn't be read."}, status.HTTP_500_INTERNAL_SERVER_ERROR)
    prefixes = await read_derived(request, read_prefixes, state)
    try:
        body = await anyio.to_thread.run_sync(
            serialize, fragment.ntriples, format_, prefixes, limiter=request.app.state.rdf_threads
        )
    except Exception:  # rdflib raises many kinds, and some plain `Exception`s, on what it can't parse or write
        logger.exception("Couldn't serialize the RDF of %s", logged_iri(iri))
        return JSONResponse({"detail": "This entity's RDF couldn't be written."}, status.HTTP_500_INTERNAL_SERVER_ERROR)
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{file_name(iri, format_)}"'
    return Response(body, media_type=FORMAT_SPECS[format_].media_type, headers=headers)


def read_prefixes(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    """Return the site's CURIE prefixes, as (name, namespace), in the order `browl.names.curie_prefixes` gives them."""
    return curie_prefixes(dict(connection.execute("SELECT prefix, namespace FROM prefix")), {})


def serialize(ntriples: bytes, format_: RdfFormat, prefixes: Sequence[tuple[str, str]]) -> bytes:
    """Return N-Triples in an RDF format, with the prefixes, in order of preference, that cover their IRIs.

    Each IRI takes the longest namespace that's a proper prefix of it, as a CURIE does (`browl.names.curie`), and only
    the prefixes so taken are declared; JSON-LD's context leaves out the default (empty) prefix, which it can't name.
    """
    graph = Graph(bind_namespaces="none")
    graph.parse(data=ntriples.decode(), format="nt")
    used = used_prefixes(_iris(graph), prefixes)
    for name, namespace in used:
        graph.bind(name, namespace, override=True, replace=True)
    spec = FORMAT_SPECS[format_]
    options: dict[str, Any] = {}
    if format_ is RdfFormat.JSON_LD:
        options = {"context": {name: namespace for name, namespace in used if name}, "auto_compact": True}
    return graph.serialize(format=spec.rdflib_name, encoding="utf-8", **options)


def used_prefixes(iris: Iterable[str], prefixes: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return the prefixes that the IRIs take, each IRI the longest namespace that's a proper prefix of it.

    Of several names for a namespace, the first in `prefixes` is taken.

    >>> used_prefixes(["http://e.org/a/b", "http://x.org/y"], [("a", "http://e.org/a/"), ("e", "http://e.org/")])
    [('a', 'http://e.org/a/')]
    """
    names: dict[str, str] = {}
    for name, namespace in prefixes:
        names.setdefault(namespace, name)
    lengths = sorted({len(namespace) for namespace in names}, reverse=True)
    used: set[str] = set()
    for iri in iris:
        found = next((iri[:length] for length in lengths if length < len(iri) and iri[:length] in names), None)
        if found is not None:
            used.add(found)
    return [(names[namespace], namespace) for namespace in sorted(used)]


def _iris(graph: Graph) -> set[str]:
    """Return the IRIs a graph names: its subjects', predicates' and objects', and its literals' datatypes."""
    iris: set[str] = set()
    for triple in graph:
        for term in triple:
            if isinstance(term, URIRef):
                iris.add(str(term))
            elif isinstance(term, Literal) and term.datatype is not None:
                iris.add(str(term.datatype))
    return iris


@router.head("", include_in_schema=False)
@router.get(
    "",
    response_class=Response,
    responses={
        200: {"description": "The entity's RDF.", "content": {spec.media_type: {} for spec in FORMAT_SPECS.values()}},
        303: {"description": "The IRI is the ontology's: a redirect to the whole ontology's download, in the format."},
        304: {"description": "Not modified: the `If-None-Match` header matches; no body."},
        404: {"description": 'No entity has the IRI; `{"detail": …}` says so.'},
        413: {
            "description": "The entity's RDF is larger than the server serves for one entity (`RDF_MAX_BYTES`);"
            ' `{"detail": …}` says so.'
        },
        500: {"description": "The entity's RDF couldn't be read or written; `{\"detail\": …}` says so."},
        503: {
            "description": 'No ontology is loaded, or one is loading: the site\'s "loading" or "not available" page.'
        },
    },
    summary="Download an entity's RDF",
)
async def rdf(
    request: Request,
    iri: Annotated[str, Query(description="The entity's IRI.")],
    format_: Annotated[RdfFormat, Query(alias="format", description="The RDF format.")] = RdfFormat.TURTLE,
) -> Response:
    """Return an entity's RDF, the triples its page's axioms and annotations come from, as a file to download.

    They're its own triples, with the blank nodes they lead to; the axioms that list or mention it, such as
    `DisjointClasses`; symmetric axioms other entities state about it; the annotations of all these axioms; and the
    types of the IRIs they mention. Turtle, RDF/XML and JSON-LD use the site's prefixes. The response's
    `Content-Disposition` names the file from the IRI's fragment or last path segment. For the ontology's own IRI, the
    response redirects to the whole ontology's download in the format.

    The `ETag` is weak, and changes with each load. A request whose `If-None-Match` matches gets 304 Not Modified.
    """
    state = await request.app.state.jobs.current()
    entities = await read_derived(request, lambda connection: entities_with_iri(connection, iri), state)
    if not entities:
        return JSONResponse({"detail": "No entity has this IRI."}, status.HTTP_404_NOT_FOUND)
    if any(entity.type == EntityType.ONTOLOGY for entity in entities):
        return ontology_redirect(request, format_)
    return await entity_rdf(request, state, iri, format_, download=True)

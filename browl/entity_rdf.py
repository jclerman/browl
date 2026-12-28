"""An entity's RDF (U-23), by content negotiation at its URL and from its download links (DESIGN.md §2.8, RDF).

An entity's RDF is the fragment its page's axioms are rendered from (`browl.axioms.fetch_fragment`), fetched whole,
annotations included, under a cap of its own (`RDF_MAX_BYTES`), with the declarations the page adds
(`browl.overview.declared`). Fuseki writes it in the format asked for, with the dataset's prefixes, from a CONSTRUCT
query whose template is the fragment's checked N-Triples. The ontology's own RDF is the whole ontology, a download
(`browl.download`).
"""

import logging
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Annotated

import anyio
import anyio.to_thread
from fastapi import APIRouter, Query, Request, status
from fastapi.responses import JSONResponse, Response

from browl.axioms import TooManyAxiomsError, fetch_fragment
from browl.derived import Entity, entities_with_iri
from browl.download import (
    GZIP_ETAG_SUFFIX,
    SANDBOXED,
    DownloadVersion,
    accepts_gzip,
    disposition,
    download_path,
    gzip_bytes,
    is_plain_name,
    not_modified,
)
from browl.enums import EntityType
from browl.fuseki import NamedQuery, SparqlError
from browl.iris import path_and_fragment
from browl.jobs import JobState
from browl.loading import dataset_name
from browl.overview import declared
from browl.pages import href, read_derived
from browl.precache.core import logged_iri
from browl.rdf import IRI, RDFSyntaxError
from browl.rdf_formats import FORMAT_SPECS, FORMATS_DOC, Alternate, RdfFormat, alternate, alternates, link_header
from browl.settings import Settings
from browl.tabs import with_query
from browl.usages import ready_store

logger = logging.getLogger(__name__)

RDF_PATH = "rdf"
"""The path, under the reserved prefix, of an entity's RDF in a format: `rdf?iri=…&format=…`."""

DEFAULT_STEM = "entity"
"""An entity's RDF's file name without its suffix when its IRI's last segment isn't a plain file name (`file_name`)."""

SERIALIZATION_WAIT_S = 5
"""How long a request for an entity's RDF waits for another's to end (`entity_rdf`) before it gets 503, in seconds;
also the 503's `Retry-After`."""

router = APIRouter(prefix=f"/{RDF_PATH}", tags=["Download"])
"""The route of entities' RDF, under the reserved prefix; public, and in the API's docs."""


def entity_alternates(request: Request, iri: str) -> list[Alternate]:
    """Return the links to an entity's RDF in each format, at the RDF route, which names any IRI, hash IRIs too."""
    prefix: str = request.app.state.settings.reserved_prefix
    return alternates(href(request, with_query(f"/{prefix}/{RDF_PATH}", [("iri", iri)])))


def is_ontology(entities: Iterable[Entity]) -> bool:
    """Return whether one IRI's entities, as `entities_with_iri` reads them, are the ontology, punned or not."""
    return any(entity.type == EntityType.ONTOLOGY for entity in entities)


def _served(request: Request) -> str:
    """Return the link to the whole ontology, as served: the `served` download's."""
    return href(request, download_path(request.app.state.settings.reserved_prefix, DownloadVersion.SERVED))


def ontology_alternates(request: Request) -> list[Alternate]:
    """Return the links to the whole ontology, as served, in each format."""
    return alternates(_served(request))


def _ontology_link(request: Request, format_: RdfFormat) -> Alternate:
    """Return the link to the whole ontology, as served, in a format."""
    return alternate(_served(request), format_)


def ontology_redirect(request: Request, format_: RdfFormat) -> Response:
    """Return a redirect (303 See Other) to the whole ontology, as served, in a format: what its IRI's RDF is.

    Not stored, as the next load can change what it serves.
    """
    location = _ontology_link(request, format_).href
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
    path, fragment = path_and_fragment(iri)
    segment = fragment or PurePosixPath(path).name
    return f"{segment if is_plain_name(segment) else DEFAULT_STEM}{FORMAT_SPECS[format_].suffix}"


async def entity_rdf(request: Request, state: JobState, iri: str, format_: RdfFormat, *, download: bool) -> Response:
    """Return an entity's RDF in a format; with `Content-Disposition: attachment` if it's a `download`.

    Gzipped, with `Content-Encoding: gzip`, for a client that accepts gzip (`Accept-Encoding`), whatever its size, so
    that asking for gzip always gets it; `Vary: Accept-Encoding`. Its `ETag` is weak, from the generation and the
    format, and `+gzip` sent gzipped; 304 Not Modified for a matching `If-None-Match`, before anything is fetched.
    `HEAD` fetches and serializes it too, for its length. One request at a time in a process fetches and serializes
    (`app.state.rdf_serializations`), reading it whole before it's sent; another waits up to `SERIALIZATION_WAIT_S`,
    then gets 503 (DESIGN.md §2.8, An entity's RDF).

    Args:
        request: The request.
        state: The job state the entity was found with, whose ready generation is read.
        iri: The entity's IRI.
        format_: The format.
        download: Whether it's downloaded from its link, rather than asked for at the entity's URL.
    """
    generation, graphs = ready_store(state)
    gzipped = accepts_gzip(request.headers.get("Accept-Encoding"))
    etag = f'W/"{generation}-{format_}{GZIP_ETAG_SUFFIX if gzipped else ""}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if (unchanged := not_modified(request, headers)) is not None:
        return unchanged
    settings: Settings = request.app.state.settings
    sparql, dataset = request.app.state.sparql, dataset_name(generation)
    spec = FORMAT_SPECS[format_]
    limiter: anyio.CapacityLimiter = request.app.state.rdf_serializations
    try:
        with anyio.fail_after(SERIALIZATION_WAIT_S):
            await limiter.acquire()
    except TimeoutError:
        logger.warning("Refused the RDF of %s: another entity's is being served", logged_iri(iri))
        return JSONResponse(
            {"detail": "The server is busy serving other entities' RDF; try again shortly."},
            status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Retry-After": str(SERIALIZATION_WAIT_S)},
        )
    try:
        fragment = await fetch_fragment(sparql, dataset, iri, graphs, max_bytes=settings.rdf_max_bytes, whole=True)
        fragment = await declared(request, generation, fragment, iri)
        # The checked N-Triples are a valid template: Fuseki writes them as they are, blank nodes and all.
        template = f"CONSTRUCT {{\n{fragment.ntriples.decode()}\n}}\nWHERE {{}}\n"
        # No prologue: Fuseki would write its prefixes in the result.
        query = NamedQuery("entity-rdf", template, prologue="", entity=IRI(iri))
        body = await sparql.construct_as(dataset, query, spec.media_type)
    except TooManyAxiomsError as error:
        logger.warning(
            "Not serving the RDF of %s: %s (RDF_MAX_BYTES=%d)", logged_iri(iri), error, settings.rdf_max_bytes
        )
        whole = _ontology_link(request, format_)
        detail = (
            "This entity's RDF is larger than this server serves for one entity (RDF_MAX_BYTES). The whole ontology,"
            f" which holds it, can be downloaded from {whole.href}."
        )
        return JSONResponse(
            {"detail": detail}, status.HTTP_500_INTERNAL_SERVER_ERROR, headers={"Link": link_header([whole])}
        )
    except (SparqlError, RDFSyntaxError):
        logger.exception("Couldn't serve the RDF of %s", logged_iri(iri))
        return JSONResponse({"detail": "This entity's RDF couldn't be read."}, status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        limiter.release()
    headers["Content-Security-Policy"] = SANDBOXED
    if download:
        headers["Content-Disposition"] = disposition(file_name(iri, format_))
    if gzipped:
        headers["Content-Encoding"] = "gzip"
        body = await anyio.to_thread.run_sync(gzip_bytes, body)  # up to tens of milliseconds, for `RDF_MAX_BYTES`
    return Response(body, media_type=spec.media_type, headers=headers)


@router.head("", include_in_schema=False)
@router.get(
    "",
    response_class=Response,
    responses={
        200: {"description": "The entity's RDF, in the format's media type."},
        303: {"description": "The IRI is the ontology's: a redirect to the whole ontology's download, in the format."},
        304: {"description": "Not modified: the `If-None-Match` header matches; no body."},
        404: {"description": 'No entity has the IRI; `{"detail": …}` says so.'},
        500: {
            "description": "The entity's RDF couldn't be read, or is larger than the server serves for one entity"
            ' (`RDF_MAX_BYTES`); `{"detail": …}` says which. If it\'s too large, a `Link` header (`rel="alternate"`)'
            " names the whole ontology's download, which holds it."
        },
        503: {
            "description": 'There\'s no ontology to serve: the site\'s "loading" or "not available" page.'
            " Also when other entities' RDF is being served for longer than a few seconds:"
            ' `{"detail": …}` then says so, and `Retry-After` says when to try again.'
        },
    },
    summary="Download an entity's RDF",
)
async def rdf(
    request: Request,
    iri: Annotated[str, Query(description="The entity's IRI.")],
    format_: Annotated[
        RdfFormat, Query(alias="format", description=f"The RDF format: {FORMATS_DOC}.")
    ] = RdfFormat.TURTLE,
) -> Response:
    """Return an entity's RDF, the triples its page's axioms and annotations come from, as a file to download.

    They're its own triples, with the blank nodes they lead to; the axioms that list or mention it, such as
    `DisjointClasses`; symmetric axioms other entities state about it; the annotations of all these axioms; and the
    types of the IRIs they mention. Turtle, RDF/XML and JSON-LD use the ontology's prefixes. The response's
    `Content-Disposition` names the file from the IRI's fragment or last path segment. For the ontology's own IRI, the
    response redirects to the whole ontology's download in the format, unless the IRI is also another entity's.

    `format` alone chooses the format; `Accept` is ignored here (an entity's URL negotiates it). A client that accepts
    gzip (`Accept-Encoding`), as every browser does, gets the RDF gzipped, with `Content-Encoding: gzip`, which the
    client undoes; `Vary: Accept-Encoding` says the response depends on that header.

    The `ETag` is weak, followed by `+gzip` sent gzipped, and changes with each load. A request whose `If-None-Match`
    matches gets 304 Not Modified.
    """
    state = await request.app.state.jobs.current()
    entities = await read_derived(request, lambda connection: entities_with_iri(connection, iri), state)
    if not entities:
        return JSONResponse({"detail": "No entity has this IRI."}, status.HTTP_404_NOT_FOUND)
    if all(entity.type == EntityType.ONTOLOGY for entity in entities):  # punned, its own triples (DESIGN.md §2.8)
        return ontology_redirect(request, format_)
    return await entity_rdf(request, state, iri, format_, download=True)

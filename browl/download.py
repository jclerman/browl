"""Downloads of the served ontology (U-37, DESIGN.md §2.4, Downloads), from the files its load kept.

Routes under `/{RESERVED_PREFIX}/download/`, one per version (`DownloadVersion`): `served`, the ontology as served;
`uploaded`, the file as uploaded; `uploaded-turtle`, an OWL Functional Syntax upload converted to Turtle; and
`reasoned`, a reasoner's output. Each also has a gzipped form, its path ending in `.gz`; the plain form is sent gzipped,
with `Content-Encoding: gzip`, to a client that accepts it. Files are streamed from the jobs volume, never read into
memory whole, and named from the ontology's IRI (`download_name`). A plain file's gzipped form is written once, beside
it, by the first request that streams it (`_Transcoder`), and served from there after. Each file's SHA-256, computed
once by the load (`browl.jobs.JobContext.sha256`), gives its `ETag`, and a request whose `If-None-Match` or
`If-Modified-Since` matches gets 304 Not Modified, without the file being read. The routes are public, as the home page
is, and gated as it is: while a load runs, the site serves "loading" (U-16) in their place.
"""

import base64
import contextlib
import logging
import os
import string
import tempfile
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.utils import formatdate
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import IO, Any
from urllib.parse import urlsplit

import anyio
import anyio.to_thread
from fastapi import APIRouter, HTTPException, Request, status
from python_multipart.multipart import parse_options_header
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from browl.compressed import GZIP_SUFFIX, is_gzipped, open_file, plain_path
from browl.derived import Meta, read_meta
from browl.documented import Documented
from browl.imports import CONVERTED
from browl.jobs import JobState
from browl.jobtypes import Reasoner, StageError
from browl.pages import href, read_derived
from browl.process import free_bytes
from browl.robot import REASONED
from browl.settings import Settings
from browl.upload import (
    FORMATS,
    FREE_SPACE_MARGIN_BYTES,
    STORED_SUFFIXES,
    UPLOADS_DIR,
    Syntax,
    check_job_file,
    stored_suffix,
    upload_path,
)

logger = logging.getLogger(__name__)

DOWNLOAD_PATH = "download"
"""The downloads' path under the reserved prefix; each route adds its version (`DownloadVersion`)."""

MEDIA_TYPES = {
    Syntax.TURTLE: "text/turtle",
    Syntax.RDF_XML: "application/rdf+xml",
    Syntax.OFN: "text/owl-functional",
}
"""The media type of a file in each syntax served, as registered (Turtle, RDF/XML) or as OWL 2 names it (OFN)."""

GZIP_MEDIA_TYPE = "application/gzip"
"""The media type of a version's gzipped form (`.gz`)."""

CACHE_DIR = "downloads"
"""The directory, in a generation's uploads directory, that holds its plain files' gzipped forms, once written."""

COMPRESS_LEVEL = 6
"""gzip's level for a plain file's gzipped form: gzip's own default, the usual balance of size and time. It's fixed, as
a gzipped form's `ETag` is the plain file's hash and `+gzip` (`GZIP_ETAG_SUFFIX`): the same file must always compress to
the same bytes."""

GZIP_ETAG_SUFFIX = "+gzip"
"""What a plain file's gzipped form's `ETag` adds to the file's SHA-256, inside the quotes."""

NOT_MODIFIED_HEADERS = ("ETag", "Last-Modified", "Cache-Control", "Vary")
"""The headers a 304 Not Modified response repeats from the 200 it stands for."""

CHUNK_BYTES = 1 << 20
"""How much of a file is read at a time to compress or decompress it while it's streamed."""

DEFAULT_STEM = "ontology"
"""A download's name without its suffixes when the ontology's IRI doesn't give one (`download_name`)."""

REASONED_MARK = "-reasoned"
"""What a reasoned file's name adds to the ontology's, so it isn't saved over another version's."""

MAX_NAME_CHARS = 100
"""The longest IRI path segment a download's name is taken from (`download_name`)."""

_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "._-")
"""The characters of an IRI path segment a download's name is taken from: ones any file system takes, and that need
no escaping in `Content-Disposition`."""

_VERSIONS = ("uploaded", "uploaded-turtle", "reasoned")
"""The versions that name a file of their own, in the order the home page lists them."""

_GZIP_WBITS = 16 + zlib.MAX_WBITS
"""zlib's window bits for a gzip header and trailer. Its header has no file name, and a time of 0, so with a fixed
level (`COMPRESS_LEVEL`) the output is the same every time, and a streamed copy matches the one written beside the
file."""

_CONDITIONS = StaticFiles(check_dir=False)
"""Starlette's static files app, serving nothing, for its check of `If-None-Match` and `If-Modified-Since`
(`StaticFiles.is_not_modified`)."""


class DownloadVersion(Documented, StrEnum):
    """A version of the served ontology to download, its route's last path segment.

    Attributes:
        SERVED: The ontology as served: the reasoned one if a reasoner ran, else the file as uploaded.
        UPLOADED: The file as uploaded, in its syntax; its gzipped form is the upload itself if that was gzipped.
        UPLOADED_TURTLE: The file as uploaded, converted to Turtle, as loaded; only for an OWL Functional Syntax upload.
        REASONED: The reasoned ontology, in Turtle; only if a reasoner ran.
    """

    SERVED = "served"
    UPLOADED = "uploaded"
    UPLOADED_TURTLE = "uploaded-turtle"
    REASONED = "reasoned"


@dataclass(frozen=True)
class OntologyFile:
    """A file the ready generation's load kept, to download.

    Attributes:
        version: Which version it is; never `DownloadVersion.SERVED`, which names one of the others.
        path: Where it is, on the jobs volume, without symlinks.
        syntax: Its syntax.
        gzipped: Whether it's stored gzipped, as only an upload can be.
        stat: Its `os.stat` result, so a response's length is the size the home page showed.
        name: The name its plain form is downloaded as (`download_name`); its gzipped form's adds `.gz`.
        sha256: The SHA-256 of its plain form, in hex: of the file, or of a gzipped one's decompressed content; None if
            its load didn't record it, as one before hashes were recorded didn't.
        gzip_sha256: A gzipped file's SHA-256, of the file as stored; None for a plain file, or if not recorded.
    """

    version: DownloadVersion
    path: Path
    syntax: Syntax
    gzipped: bool
    stat: os.stat_result
    name: str
    sha256: str | None = None
    gzip_sha256: str | None = None


@dataclass(frozen=True)
class Download:
    """A version of the served ontology to download, as the home page offers it.

    Attributes:
        version: Which version it is: `uploaded`, `uploaded-turtle` or `reasoned`.
        served: Whether it's the ontology as served, at the `served` routes; the others are at their version's.
        href: Its plain form's root-relative link.
        gzip_href: Its gzipped form's root-relative link: `href` and `.gz`.
        name: The name its plain form is downloaded as; its gzipped form's adds `.gz`.
        syntax: Its syntax: "Turtle", "RDF/XML" or "OWL Functional Syntax".
        media_type: Its plain form's media type, e.g. `text/turtle`.
        gzipped: Whether it's stored gzipped, as only an upload can be. Its gzipped form is then the file as stored.
        size: Its size in bytes as stored: gzipped if `gzipped`.
        sha256: The SHA-256 of its plain form, in hex, as `shasum -a 256` gives it: of the file as `href` sends it,
            decompressed if `gzipped`, and after undoing any `Content-Encoding`. None if its load didn't record it.
        gzip_sha256: The SHA-256 of its gzipped form, at `gzip_href`, if `gzipped`: of the file as uploaded. None for a
            plain file, whose gzipped form is compressed by the server, or if its load didn't record it.
    """

    version: DownloadVersion
    served: bool
    href: str
    gzip_href: str
    name: str
    syntax: str
    media_type: str
    gzipped: bool
    size: int
    sha256: str | None
    gzip_sha256: str | None


class DownloadNotFoundError(Exception):
    """A version doesn't exist for the ready generation, or its file is gone; the message says which."""


router = APIRouter(prefix=f"/{DOWNLOAD_PATH}", tags=["Download"])
"""The download routes, under the reserved prefix; public, and in the API's docs."""


def download_name(ontology_iri: str | None, syntax: Syntax, version: DownloadVersion) -> str:
    """Return a version's download name, from the last path segment of the ontology's IRI, else `DEFAULT_STEM`.

    The upload keeps the segment's own suffix if it names the upload's syntax (`FORMATS`), as `.owl` does RDF/XML;
    else, and for the other versions, the syntax's stored suffix (`STORED_SUFFIXES`) takes its place. A reasoned
    file's name is marked (`REASONED_MARK`). A segment that isn't a plain file name (`_is_plain_name`) isn't used.

    Examples:
        >>> download_name("http://purl.obolibrary.org/obo/uberon.owl", Syntax.RDF_XML, DownloadVersion.UPLOADED)
        'uberon.owl'
        >>> download_name("http://www.co-ode.org/ontologies/pizza/pizza.owl", Syntax.TURTLE, DownloadVersion.REASONED)
        'pizza-reasoned.ttl'
        >>> download_name("http://example.org/onto/", Syntax.TURTLE, DownloadVersion.UPLOADED_TURTLE)
        'onto.ttl'
        >>> download_name("urn:uuid:1234", Syntax.OFN, DownloadVersion.UPLOADED)
        'ontology.ofn'
    """
    segment = PurePosixPath(urlsplit(ontology_iri or "").path).name
    if not _is_plain_name(segment):
        segment = DEFAULT_STEM
    if is_gzipped(segment):
        segment = segment[: -len(GZIP_SUFFIX)]
    path = PurePosixPath(segment)
    named = FORMATS.get(path.suffix.lower())
    stem = path.stem if named is not None and path.stem else segment
    own = named is syntax and version is DownloadVersion.UPLOADED
    suffix = path.suffix if own else STORED_SUFFIXES[syntax]
    return f"{stem}{REASONED_MARK if version is DownloadVersion.REASONED else ''}{suffix}"


def _is_plain_name(name: str) -> bool:
    """Return whether a name is at most `MAX_NAME_CHARS` of `_NAME_CHARS`, starting with a letter or digit."""
    return 0 < len(name) <= MAX_NAME_CHARS and set(name) <= _NAME_CHARS and name[0] not in "._-"


def served_version(meta: Meta) -> DownloadVersion:
    """Return the version the ontology as served is: the reasoned one if a reasoner ran, else the upload."""
    return DownloadVersion.REASONED if meta.reasoner is not Reasoner.NONE else DownloadVersion.UPLOADED


def find_file(
    data_dir: Path, meta: Meta, version: DownloadVersion, hashes: Mapping[str, str] | None = None
) -> OntologyFile:
    """Return a version's file of the ready generation's load, with its hashes, given its load's (`load_hashes`).

    The ontology as served is the reasoned one if the load ran a reasoner, never the upload in its place; else the
    upload, an OWL Functional Syntax one too, whose Turtle is the same ontology, written by the OWLAPI. A gzipped upload
    is looked for first: a plain file beside it is a copy the reasoning stage decompressed, left if the app stopped
    before deleting it. Like the stages, it follows no symlink off the jobs volume (`browl.upload.check_job_file`), as
    the sandbox can write there. It reads the file system, so run it in a thread.

    Raises:
        DownloadNotFoundError: The version doesn't exist for this load, or its file is gone.
    """
    if version is DownloadVersion.SERVED:
        version = served_version(meta)
    directory = data_dir / UPLOADS_DIR / str(meta.generation)
    if version is DownloadVersion.REASONED:
        if meta.reasoner is Reasoner.NONE:
            raise DownloadNotFoundError("This load ran no reasoner, so there's no reasoned ontology.")
        return _checked(data_dir, meta, version, directory / REASONED, Syntax.TURTLE, False, hashes)
    upload = _find_upload(data_dir, meta.generation)
    if upload is None:
        raise DownloadNotFoundError(f"The {version} version of this load is no longer on the server.")
    if version is DownloadVersion.UPLOADED:
        return _checked(data_dir, meta, version, *upload, hashes)
    if upload[1] is not Syntax.OFN:
        raise DownloadNotFoundError(
            f"Only an OWL Functional Syntax upload is converted to Turtle, and this one is {upload[1]}."
        )
    return _checked(data_dir, meta, version, directory / CONVERTED, Syntax.TURTLE, False, hashes)


def _find_upload(data_dir: Path, generation: int) -> tuple[Path, Syntax, bool] | None:
    """Return the generation's upload, its syntax, and whether it's gzipped; None if there's none."""
    for gzipped in (True, False):
        for syntax in STORED_SUFFIXES:
            path = upload_path(data_dir, generation, stored_suffix(syntax, gzipped))
            if path.is_file() or path.is_symlink():
                return path, syntax, gzipped
    return None


def _checked(
    data_dir: Path,
    meta: Meta,
    version: DownloadVersion,
    path: Path,
    syntax: Syntax,
    gzipped: bool,
    hashes: Mapping[str, str] | None,
) -> OntologyFile:
    """Return a file to download, once it's found to be a regular file on the jobs volume, with its recorded hashes.

    Raises:
        DownloadNotFoundError: It isn't, or it's gone.
    """
    gone = DownloadNotFoundError(f"The {version} version of this load is no longer on the server.")
    try:
        check_job_file(data_dir, path)
        resolved = path.resolve()
        stat = resolved.stat()
    except StageError:
        if path.is_symlink():
            logger.warning("Not serving %s, which isn't a regular file on the jobs volume", path)
        raise gone from None
    except FileNotFoundError:  # deleted since it was checked, as a new upload deletes it
        raise gone from None
    hashes = hashes or {}
    return OntologyFile(
        version,
        resolved,
        syntax,
        gzipped,
        stat,
        download_name(meta.ontology_iri, syntax, version),
        sha256=hashes.get(plain_path(path).name),
        gzip_sha256=hashes.get(path.name) if gzipped else None,
    )


def load_hashes(state: JobState, meta: Meta) -> Mapping[str, str]:
    """Return the SHA-256 of each file the ready generation's load kept, by name; empty if the job state isn't its."""
    return state.sha256 if state.generation == meta.generation else {}


def find_downloads(data_dir: Path, meta: Meta, hashes: Mapping[str, str] | None = None) -> list[OntologyFile]:
    """Return the versions the home page offers: the ontology as served first, then the other versions that exist.

    It reads the file system, so run it in a thread.
    """
    served = served_version(meta)
    found = []
    others = [DownloadVersion(other) for other in _VERSIONS if other != served]
    for version in (served, *others):
        with contextlib.suppress(DownloadNotFoundError):
            found.append(find_file(data_dir, meta, version, hashes))
    return found


async def read_downloads(request: Request, meta: Meta, state: JobState) -> tuple[Download, ...]:
    """Return the versions the home page offers (`find_downloads`), with their links and hashes, given the job state.

    The ontology as served links to the `served` routes, which keep their URL from load to load; the others link to
    their version's.
    """
    settings: Settings = request.app.state.settings
    found = await anyio.to_thread.run_sync(find_downloads, settings.data_dir, meta, load_hashes(state, meta))
    served = served_version(meta)
    downloads = []
    for file in found:
        route = DownloadVersion.SERVED if file.version is served else file.version
        link = href(request, download_path(settings.reserved_prefix, route))
        downloads.append(
            Download(
                version=file.version,
                served=file.version is served,
                href=link,
                gzip_href=link + GZIP_SUFFIX,
                name=file.name,
                syntax=str(file.syntax),
                media_type=MEDIA_TYPES[file.syntax],
                gzipped=file.gzipped,
                size=file.stat.st_size,
                sha256=file.sha256,
                gzip_sha256=file.gzip_sha256,
            )
        )
    return tuple(downloads)


def download_path(prefix: str, version: DownloadVersion, gzipped: bool = False) -> str:
    """Return a version's download path, from the app's root, given the reserved prefix.

    >>> download_path("_browl", DownloadVersion.UPLOADED, gzipped=True)
    '/_browl/download/uploaded.gz'
    """
    return f"/{prefix}/{DOWNLOAD_PATH}/{version}{GZIP_SUFFIX if gzipped else ''}"


def accepts_gzip(header: str | None) -> bool:
    """Return whether an `Accept-Encoding` header accepts gzip: names `gzip` or `x-gzip` with a quality above 0.

    `*` isn't taken to accept it: the plain file is then sent as it is, which every client takes.

    Examples:
        >>> accepts_gzip("gzip, deflate, br"), accepts_gzip("br;q=1.0, gzip;q=0"), accepts_gzip(None)
        (True, False, False)
    """
    for element in (header or "").split(","):
        coding, params = parse_options_header(element)
        if coding in {b"gzip", b"x-gzip"}:
            try:
                return float(params.get(b"q", b"1")) > 0
            except ValueError:
                return False
    return False


def _responses(media_types: list[str]) -> dict[int | str, dict[str, Any]]:
    """Return a download route's responses, for the API's docs, given its file's media types."""
    return {
        200: {"description": "The file, streamed.", "content": {media_type: {} for media_type in media_types}},
        304: {"description": "Not modified: the `If-None-Match` or `If-Modified-Since` header matches; no body."},
        404: {
            "description": "The version doesn't exist for the ontology loaded (e.g. no reasoner ran), or its file is"
            ' gone; `{"detail": …}` says which.'
        },
        503: {
            "description": 'No ontology is loaded, or one is loading: the site\'s "loading" or "not available" page.'
        },
    }


@router.head(f"/{{version}}{GZIP_SUFFIX}", include_in_schema=False)
@router.get(
    f"/{{version}}{GZIP_SUFFIX}",
    response_class=Response,
    responses=_responses([GZIP_MEDIA_TYPE]),
    summary="Download a version of the ontology, gzipped",
)
async def download_gzipped(request: Request, version: DownloadVersion) -> Response:
    """Return a version of the served ontology gzipped, as `application/gzip`, its file name ending in `.gz`.

    A gzipped upload is sent as it was uploaded. Range requests are answered, except while a plain file's gzipped form
    is first written, when it's compressed as it's sent, without a `Content-Length`. `HEAD` gets the headers alone.
    `ETag` is the SHA-256 of a gzipped upload, which `Repr-Digest` gives too, else of the plain file and `+gzip`;
    `If-None-Match` or `If-Modified-Since` gets 304 Not Modified if it matches.
    """
    file, meta = await _find(request, version)
    if file.gzipped:
        headers = _headers(meta, file, ".gz", file.gzip_sha256)
    else:
        headers = _headers(meta, file, ".gz", file.sha256, GZIP_ETAG_SUFFIX)
    if (not_modified := _not_modified(request, headers)) is not None:
        return not_modified
    headers["Content-Disposition"] = _disposition(file.name + GZIP_SUFFIX)
    if file.gzipped:
        return FileResponse(file.path, headers=headers, media_type=GZIP_MEDIA_TYPE, stat_result=file.stat)
    return await _compressed(request, file, headers, GZIP_MEDIA_TYPE)


@router.head("/{version}", include_in_schema=False)
@router.get(
    "/{version}",
    response_class=Response,
    responses=_responses(list(MEDIA_TYPES.values())),
    summary="Download a version of the ontology",
)
async def download(request: Request, version: DownloadVersion) -> Response:
    """Return a version of the served ontology, in its syntax's media type.

    A client that accepts gzip (`Accept-Encoding`) gets it gzipped, with `Content-Encoding: gzip`, which it undoes;
    else a gzipped upload is decompressed as it's sent, without a `Content-Length` or ranges. `Vary: Accept-Encoding`
    says the response depends on it. Range requests are answered otherwise, as for the gzipped form. `HEAD` gets the
    headers alone. `ETag` is the file's SHA-256 (decompressed, for a gzipped upload); sent gzipped, that of the bytes
    sent: a gzipped upload's, else the file's and `+gzip`. A bare hash is in `Repr-Digest` too. `If-None-Match` or
    `If-Modified-Since` gets 304 Not Modified if it matches. The `served` version is the reasoned one if a reasoner
    ran, else the file as uploaded.
    """
    file, meta = await _find(request, version)
    gzipped = accepts_gzip(request.headers.get("Accept-Encoding"))
    if not gzipped:
        headers = _headers(meta, file, "", file.sha256)
    elif file.gzipped:
        headers = _headers(meta, file, "+gzip", file.gzip_sha256)
    else:
        headers = _headers(meta, file, "+gzip", file.sha256, GZIP_ETAG_SUFFIX)
    headers["Vary"] = "Accept-Encoding"
    if (not_modified := _not_modified(request, headers)) is not None:
        return not_modified
    headers["Content-Disposition"] = _disposition(file.name)
    media_type = MEDIA_TYPES[file.syntax]
    if gzipped:
        headers["Content-Encoding"] = "gzip"
        if file.gzipped:
            return FileResponse(file.path, headers=headers, media_type=media_type, stat_result=file.stat)
        return await _compressed(request, file, headers, media_type)
    if file.gzipped:
        return _StreamedResponse(lambda: _Transcoder(file.path, compress=False), headers, media_type)
    return FileResponse(file.path, headers=headers, media_type=media_type, stat_result=file.stat)


async def _find(request: Request, version: DownloadVersion) -> tuple[OntologyFile, Meta]:
    """Return a version's file of the ready generation's load, and the generation's `meta` row.

    Raises:
        HTTPException: 404, the version doesn't exist for the load, or its file is gone.
        NotCurrentError: No generation is ready, or its derived database isn't current (`read_derived`).
    """
    state = await request.app.state.jobs.current()
    meta = await read_derived(request, read_meta, state)
    settings: Settings = request.app.state.settings
    try:
        file = await anyio.to_thread.run_sync(find_file, settings.data_dir, meta, version, load_hashes(state, meta))
    except DownloadNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from None
    return file, meta


def _headers(meta: Meta, file: OntologyFile, form: str, sha256: str | None, suffix: str = "") -> dict[str, str]:
    """Return a response's validators and caching.

    The `ETag` is the SHA-256 the load recorded of the file its bytes come from, and a `suffix` if they aren't that
    file's but are made from it (`+gzip`, compressed with a fixed level and header, so always the same bytes). So it
    changes exactly when the bytes do, and stays the same when a load keeps a file with the same bytes. If the bytes
    are the file's own, `Repr-Digest` (RFC 9530) gives its hash too. If the load recorded no hash, as one before hashes
    were recorded didn't, the `ETag` is the generation, its load's start, the version and `form`, as it then was: a
    generation's files never change, and a new load's are new files. `Last-Modified` is the load's start.
    `Cache-Control: no-cache` has a client check them before reusing a copy, as a new load can come at any time.
    """
    loaded = meta.loaded_at.timestamp()
    if sha256 is None:
        etag = f"{meta.generation}-{round(loaded * 1_000_000)}-{file.version}{form}"
    else:
        etag = sha256 + suffix
    headers = {
        "ETag": f'"{etag}"',
        "Last-Modified": formatdate(loaded, usegmt=True),
        "Cache-Control": "no-cache",
    }
    if sha256 is not None and not suffix:
        headers["Repr-Digest"] = f"sha-256=:{base64.b64encode(bytes.fromhex(sha256)).decode()}:"
    return headers


def _not_modified(request: Request, headers: dict[str, str]) -> Response | None:
    """Return 304 Not Modified, with the 200's validators, caching and `Vary`, if the request's conditions match it.

    Starlette's check (`StaticFiles.is_not_modified`) takes `If-None-Match` before `If-Modified-Since`, as RFC 9110
    says: `*` matches, as does any tag in the list, compared weakly (`W/` ignored). Several `If-None-Match` lines are
    one list. Nothing is opened or compressed.
    """
    conditions = {name: ", ".join(request.headers.getlist(name)) for name in ("If-None-Match", "If-Modified-Since")}
    present = Headers({name: value for name, value in conditions.items() if value})
    if not _CONDITIONS.is_not_modified(Headers(headers), present):
        return None
    kept = {name: headers[name] for name in NOT_MODIFIED_HEADERS if name in headers}
    return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=kept)


def _disposition(name: str) -> str:
    """Return `Content-Disposition` for a download name, which `download_name` keeps to characters needing no escape."""
    return f'attachment; filename="{name}"'


async def _compressed(request: Request, file: OntologyFile, headers: dict[str, str], media_type: str) -> Response:
    """Return a plain file gzipped: its gzipped form, if it has been written; else compressed as it's sent.

    The first request to stream it writes the gzipped form, a temporary file renamed into place once complete, if the
    jobs volume has room for a file as large as the plain one, less `FREE_SPACE_MARGIN_BYTES`.
    """
    cache = file.path.parent / CACHE_DIR / f"{file.path.name}{GZIP_SUFFIX}"
    data_dir = request.app.state.settings.data_dir

    def cached() -> os.stat_result | None:
        try:
            check_job_file(data_dir, cache)
        except StageError:
            return None
        return cache.stat()

    stat = await anyio.to_thread.run_sync(cached)
    if stat is not None:
        return FileResponse(cache, headers=headers, media_type=media_type, stat_result=stat)
    return _StreamedResponse(lambda: _Transcoder(file.path, compress=True, cache=cache), headers, media_type)


class _Transcoder:
    """A file read in chunks, each compressed or decompressed; a compressed one also written to a cache, if given.

    The cache is written to a temporary file beside it, renamed to it once complete; a failed write, e.g. a full disk,
    gives up the cache, not the stream. Several requests may each write one; the last rename wins, with the same bytes.

    Args:
        source: The file.
        compress: Whether to compress it; else it's gzipped, its name ending in `.gz`, and is decompressed.
        cache: Where to write the compressed file; None not to.
    """

    def __init__(self, source: Path, compress: bool, cache: Path | None = None) -> None:
        """Open the file, and the cache's temporary file if there's room for it."""
        self._file = open_file(source)  # decompressed if its name ends in `.gz`
        self._compressor = zlib.compressobj(COMPRESS_LEVEL, zlib.DEFLATED, _GZIP_WBITS) if compress else None
        self._done = False
        self._cache = cache
        self._temp: IO[bytes] | None = None
        self._temp_path: Path | None = None
        if compress and cache is not None:
            try:
                cache.parent.mkdir(exist_ok=True)
                if free_bytes(cache.parent) - FREE_SPACE_MARGIN_BYTES >= source.stat().st_size:
                    self._temp, self._temp_path = _temporary(cache)
                else:
                    logger.warning("Not keeping %s: the jobs volume is short of space", cache)
            except OSError:
                logger.exception("Couldn't start writing %s", cache)
                self._drop_cache()

    def read(self) -> bytes:
        """Return the next chunk of output; empty at the end, once the cache, if any, is in place."""
        while not self._done:
            data = self._file.read(CHUNK_BYTES)
            if self._compressor is None:
                self._done = not data
                return data
            if data:
                output = self._compressor.compress(data)
            else:
                output, self._done = self._compressor.flush(), True
            if output:
                self._write(output)
                if self._done:
                    self._finish()
                return output
        return b""

    def close(self) -> None:
        """Close the file, and remove the cache's temporary file unless it was renamed into place."""
        self._file.close()
        self._drop_cache()

    def _write(self, data: bytes) -> None:
        if self._temp is not None:
            try:
                self._temp.write(data)
            except OSError:
                logger.exception("Couldn't write %s", self._cache)
                self._drop_cache()

    def _finish(self) -> None:
        if self._temp is None or self._cache is None:
            return
        try:
            self._temp.flush()
            os.fsync(self._temp.fileno())
            self._temp.close()
            assert self._temp_path is not None  # set with `_temp`
            self._temp_path.replace(self._cache)
        except OSError:
            logger.exception("Couldn't put %s in place", self._cache)
            self._drop_cache()
            return
        logger.info("Wrote %s", self._cache)
        self._temp = self._temp_path = None

    def _drop_cache(self) -> None:
        if self._temp is not None:
            with contextlib.suppress(OSError):
                self._temp.close()
        if self._temp_path is not None:
            self._temp_path.unlink(missing_ok=True)
        self._temp = self._temp_path = None


def _temporary(path: Path) -> tuple[IO[bytes], Path]:
    """Open a new temporary file to write beside a path, hidden and named for it; return it and its path."""
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    return os.fdopen(descriptor, "wb"), Path(name)


class _StreamedResponse(Response):
    """A response whose body is a file transformed as it's sent (`_Transcoder`), without a length or ranges.

    A `HEAD` request gets the headers alone, and transforms nothing. If the client disconnects, the stream stops and
    any cache it was writing is removed.

    Args:
        open_stream: Opens the transformed file, in a thread.
        headers: The response's headers.
        media_type: Its media type.
    """

    def __init__(self, open_stream: Callable[[], _Transcoder], headers: dict[str, str], media_type: str) -> None:
        """Make the response; nothing is opened until it's sent."""
        self.status_code = status.HTTP_200_OK
        self.media_type = media_type
        self.background = None
        self.init_headers(headers)  # no body, so no `Content-Length`
        self._open = open_stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, stopping if the client disconnects."""
        if scope["method"].upper() == "HEAD":
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        stream = await anyio.to_thread.run_sync(self._open)
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            async with anyio.create_task_group() as group:

                async def body() -> None:
                    while chunk := await anyio.to_thread.run_sync(stream.read):
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    group.cancel_scope.cancel()

                group.start_soon(body)
                while (await receive())["type"] != "http.disconnect":
                    pass
                group.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(stream.close)

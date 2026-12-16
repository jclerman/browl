"""Downloads of the served ontology (U-37), from the files its load kept, as DESIGN.md §2.4 "Downloads" describes."""

import base64
import contextlib
import errno
import functools
import logging
import os
import string
import tempfile
import threading
import zlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from email.utils import formatdate
from enum import StrEnum
from pathlib import Path, PurePosixPath
from stat import S_ISDIR, S_ISREG
from typing import IO, Annotated, Any, Protocol
from urllib.parse import urlsplit

import anyio
import anyio.to_thread
from fastapi import APIRouter, HTTPException, Request, status
from fastapi import Path as PathParameter
from python_multipart.multipart import parse_options_header
from starlette.datastructures import Headers
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from browl.compressed import GZIP_SUFFIX, GZIP_WBITS, OPEN_FLAGS, is_gzipped, open_file, plain_path
from browl.derived import Meta, read_meta
from browl.documented import Documented
from browl.durable import replace_durably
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
"""gzip's level for a plain file's gzipped form: gzip's default. Fixed, so a file always compresses to the bytes its
`ETag` names (`GZIP_ETAG_SUFFIX`)."""

GZIP_ETAG_SUFFIX = "+gzip"
"""What a plain file's gzipped form's `ETag` adds to the file's SHA-256, inside the quotes."""

NOT_MODIFIED_HEADERS = ("ETag", "Last-Modified", "Cache-Control", "Vary")
"""The headers a 304 Not Modified response repeats from the 200 it stands for."""

CHUNK_BYTES = 1 << 20
"""How much of a file is read at a time to compress or decompress it while it's streamed."""

STREAM_THREADS = 4
"""How many threads may compress or decompress streamed downloads at once (`app.state.download_streams`); they don't
take anyio's default threads, which pages use."""

DEFAULT_STEM = "ontology"
"""A download's name without its suffixes when the ontology's IRI doesn't give one (`download_name`)."""

REASONED_MARK = "-reasoned"
"""What a reasoned file's name adds to the ontology's, so it isn't saved over another version's."""

MAX_NAME_CHARS = 100
"""The longest IRI path segment a download's name is taken from (`download_name`)."""

_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "._-")
"""The characters of an IRI path segment a download's name is taken from: ones any file system takes, and that need
no escaping in `Content-Disposition`."""

_CONDITIONS = StaticFiles(check_dir=False)
"""Starlette's static files app, serving nothing, for its check of `If-None-Match` and `If-Modified-Since`
(`StaticFiles.is_not_modified`)."""

_writing: set[Path] = set()
"""The gzipped copies a request in this process is writing (`_CachingCompressor`): one writer per copy."""

_writing_lock = threading.Lock()
"""Guards `_writing`, which the threads that open streams change."""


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
        single_gzip_member: Whether its load recorded it as gzipped in one member (`JobContext.single_gzip_member`),
            so it may be sent as stored with `Content-Encoding: gzip`.
    """

    version: DownloadVersion
    path: Path
    syntax: Syntax
    gzipped: bool
    stat: os.stat_result
    name: str
    sha256: str | None = None
    gzip_sha256: str | None = None
    single_gzip_member: bool = False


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


def find_file(data_dir: Path, meta: Meta, version: DownloadVersion, state: JobState | None = None) -> OntologyFile:
    """Return a version's file of the ready generation's load, with what the load recorded of it, given the job state.

    Like the stages, it refuses a symlink, or a file off the jobs volume (`browl.upload.check_job_file`), as defense in
    depth: only the app writes the jobs' directories. It reads the file system, so run it in a thread.

    Raises:
        DownloadNotFoundError: The version doesn't exist for this load, or its file is gone.
    """
    if version is DownloadVersion.SERVED:
        version = served_version(meta)
    upload = None if version is DownloadVersion.REASONED else _find_upload(data_dir, meta.generation)
    return _file(data_dir, meta, version, upload, _recorded(state, meta))


def find_downloads(data_dir: Path, meta: Meta, state: JobState | None = None) -> list[OntologyFile]:
    """Return the versions the home page offers: the ontology as served first, then the other versions that exist.

    It reads the file system, so run it in a thread.
    """
    served = served_version(meta)
    upload = _find_upload(data_dir, meta.generation)
    recorded = _recorded(state, meta)
    found = []
    others = [version for version in DownloadVersion if version not in {DownloadVersion.SERVED, served}]  # in order
    for version in (served, *others):
        with contextlib.suppress(DownloadNotFoundError):
            found.append(_file(data_dir, meta, version, upload, recorded))
    return found


def _recorded(state: JobState | None, meta: Meta) -> JobState | None:
    """Return the job state if it's the ready generation's load's, whose hashes it records; else None."""
    return state if state is not None and state.generation == meta.generation else None


def _file(
    data_dir: Path,
    meta: Meta,
    version: DownloadVersion,
    upload: tuple[Path, Syntax, bool] | None,
    recorded: JobState | None,
) -> OntologyFile:
    """Return a version's file, not `served`'s, given the load's upload (`_find_upload`) and its job state, if recorded.

    Raises:
        DownloadNotFoundError: The version doesn't exist for this load, or its file is gone.
    """
    directory = data_dir / UPLOADS_DIR / str(meta.generation)
    if version is DownloadVersion.REASONED:
        if meta.reasoner is Reasoner.NONE:
            raise DownloadNotFoundError("This load ran no reasoner, so there's no reasoned ontology.")
        return _checked(data_dir, meta, version, directory / REASONED, Syntax.TURTLE, False, recorded)
    if upload is None:
        raise DownloadNotFoundError(_gone(version))
    path, syntax, gzipped = upload
    if version is DownloadVersion.UPLOADED:
        return _checked(data_dir, meta, version, path, syntax, gzipped, recorded)
    if syntax is not Syntax.OFN:
        raise DownloadNotFoundError(
            f"Only an OWL Functional Syntax upload is converted to Turtle, and this one is {syntax}."
        )
    return _checked(data_dir, meta, version, directory / CONVERTED, Syntax.TURTLE, False, recorded)


def _find_upload(data_dir: Path, generation: int) -> tuple[Path, Syntax, bool] | None:
    """Return the generation's upload, its syntax, and whether it's gzipped; None if there's none.

    A gzipped upload comes first: a plain file beside it is the reasoning stage's decompressed copy, left if the app
    stopped before deleting it.
    """
    try:
        names = set(os.listdir(data_dir / UPLOADS_DIR / str(generation)))
    except (FileNotFoundError, NotADirectoryError):
        return None
    for gzipped in (True, False):
        for syntax in STORED_SUFFIXES:
            path = upload_path(data_dir, generation, stored_suffix(syntax, gzipped))
            if path.name in names:
                return path, syntax, gzipped
    return None


def _gone(version: DownloadVersion) -> str:
    """Return the 404's detail for a version whose file is gone."""
    return f"The {version} version of this load is no longer on the server."


def _checked(
    data_dir: Path,
    meta: Meta,
    version: DownloadVersion,
    path: Path,
    syntax: Syntax,
    gzipped: bool,
    recorded: JobState | None,
) -> OntologyFile:
    """Return a file to download, once it's found to be a regular file on the jobs volume, with what its load recorded.

    Raises:
        DownloadNotFoundError: It isn't, or it's gone.
    """
    try:
        check_job_file(data_dir, path)
        resolved = path.parent.resolve() / path.name  # following no symlink the file is swapped for since its check
        stat = resolved.lstat()
        if not S_ISREG(stat.st_mode):
            raise StageError(f"{path.name} isn't a regular file")
    except StageError:
        if path.is_symlink():
            logger.warning("Not serving %s, which isn't a regular file on the jobs volume", path)
        raise DownloadNotFoundError(_gone(version)) from None
    except FileNotFoundError:  # deleted since it was checked, as a new upload deletes it
        raise DownloadNotFoundError(_gone(version)) from None
    hashes = recorded.sha256 if recorded is not None else {}
    return OntologyFile(
        version,
        resolved,
        syntax,
        gzipped,
        stat,
        download_name(meta.ontology_iri, syntax, version),
        sha256=hashes.get(plain_path(path).name),
        gzip_sha256=hashes.get(path.name) if gzipped else None,
        single_gzip_member=gzipped and recorded is not None and recorded.single_gzip_member,
    )


async def read_downloads(request: Request, meta: Meta, state: JobState) -> tuple[Download, ...]:
    """Return the versions the home page offers (`find_downloads`), with their links and hashes, given the job state.

    The ontology as served links to the `served` routes, which keep their URL from load to load; the others link to
    their version's.
    """
    settings: Settings = request.app.state.settings
    found = await anyio.to_thread.run_sync(find_downloads, settings.data_dir, meta, state)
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

    `*` isn't taken to accept it: the plain file is then sent as it is, which every client takes. The first entry
    naming gzip decides, if there are several.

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
            "description": "The version isn't one, or doesn't exist for the ontology loaded (e.g. no reasoner ran), or"
            ' its file is gone; `{"detail": …}` says which.'
        },
        503: {
            "description": 'No ontology is loaded, or one is loading: the site\'s "loading" or "not available" page.'
        },
    }


VersionParameter = Annotated[
    str,
    PathParameter(
        description="The version: the ontology as served, the file as uploaded, an OWL Functional Syntax upload"
        " converted to Turtle, or the reasoned ontology. Another name is 404, as is a version the load doesn't have.",
        json_schema_extra={"enum": [str(version) for version in DownloadVersion]},
    ),
]
"""A download route's version: any string, so a name that isn't a version is 404, but documented as the versions."""


@router.head(f"/{{version}}{GZIP_SUFFIX}", include_in_schema=False)
@router.get(
    f"/{{version}}{GZIP_SUFFIX}",
    response_class=Response,
    responses=_responses([GZIP_MEDIA_TYPE]),
    summary="Download a version of the ontology, gzipped",
)
async def download_gzipped(request: Request, version: VersionParameter) -> Response:
    """Return a version of the served ontology gzipped, as `application/gzip`, its file name ending in `.gz`.

    A gzipped upload is sent as it was uploaded. Range requests are answered, except while a plain file's gzipped form
    is first written, when it's compressed as it's sent, without a `Content-Length`. `HEAD` gets the headers alone.
    `ETag` is the SHA-256 of a gzipped upload, which `Repr-Digest` gives too, else of the plain file and `+gzip`;
    `If-None-Match` or `If-Modified-Since` gets 304 Not Modified if it matches.
    """
    file, meta = await _find(request, version)
    headers = _gzip_headers(meta, file, as_stored=file.gzipped)
    if (not_modified := _not_modified(request, headers)) is not None:
        return not_modified
    headers["Content-Disposition"] = _disposition(file.name + GZIP_SUFFIX)
    return await _gzipped(request, file, file.gzipped, headers, GZIP_MEDIA_TYPE)


@router.head("/{version}", include_in_schema=False)
@router.get(
    "/{version}",
    response_class=Response,
    responses=_responses(list(MEDIA_TYPES.values())),
    summary="Download a version of the ontology",
)
async def download(request: Request, version: VersionParameter) -> Response:
    """Return a version of the served ontology, in its syntax's media type.

    A client that accepts gzip (`Accept-Encoding`) gets it gzipped, with `Content-Encoding: gzip`, which it undoes;
    else a gzipped upload is decompressed as it's sent, without a `Content-Length` or ranges. `Vary: Accept-Encoding`
    says the response depends on it. Range requests are answered otherwise, as for the gzipped form. `HEAD` gets the
    headers alone. `ETag` is the file's SHA-256 (decompressed, for a gzipped upload); sent gzipped, that of the bytes
    sent: a gzipped upload's if it's one gzip member, else the file's and `+gzip`. A bare hash is in `Repr-Digest` too.
    `If-None-Match` or `If-Modified-Since` gets 304 Not Modified if it matches. The `served` version is the reasoned
    one if a reasoner ran, else the file as uploaded.
    """
    file, meta = await _find(request, version)
    gzipped = accepts_gzip(request.headers.get("Accept-Encoding"))
    # Only a single member: many HTTP clients decode only the first, without an error.
    as_stored = file.single_gzip_member
    headers = _gzip_headers(meta, file, as_stored) if gzipped else _headers(meta, file.sha256)
    headers["Vary"] = "Accept-Encoding"
    if (not_modified := _not_modified(request, headers)) is not None:
        return not_modified
    headers["Content-Disposition"] = _disposition(file.name)
    media_type = MEDIA_TYPES[file.syntax]
    if gzipped:
        headers["Content-Encoding"] = "gzip"
        return await _gzipped(request, file, as_stored, headers, media_type)
    if file.gzipped:
        return _StreamedResponse(functools.partial(_Decompressor, file.path), _gone(file.version), headers, media_type)
    return _FileResponse(file.path, headers=headers, media_type=media_type, stat_result=file.stat)


async def _find(request: Request, name: str) -> tuple[OntologyFile, Meta]:
    """Return a version's file of the ready generation's load, and the generation's `meta` row.

    Raises:
        HTTPException: 404, the name isn't a version, or the version doesn't exist for the load, or its file is gone.
        NotCurrentError: No generation is ready, or its derived database isn't current (`read_derived`).
    """
    try:
        version = DownloadVersion(name)
    except ValueError:
        versions = ", ".join(DownloadVersion)
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"There's no such version; the versions are {versions}."
        ) from None
    state = await request.app.state.jobs.current()
    meta = await read_derived(request, read_meta, state)
    settings: Settings = request.app.state.settings
    try:
        file = await anyio.to_thread.run_sync(find_file, settings.data_dir, meta, version, state)
    except DownloadNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from None
    return file, meta


def _headers(meta: Meta, sha256: str | None, suffix: str = "") -> dict[str, str]:
    """Return a response's validators and caching, given the hash its bytes are, or are made from, with a `suffix`.

    With no hash, as a load before they were recorded has none, there's no `ETag`, and `Last-Modified` alone gives 304s.
    """
    loaded = meta.loaded_at.timestamp()
    headers = {"Last-Modified": formatdate(loaded, usegmt=True), "Cache-Control": "no-cache"}
    if sha256 is not None:
        headers["ETag"] = f'"{sha256}{suffix}"'
        if not suffix:
            headers["Repr-Digest"] = f"sha-256=:{base64.b64encode(bytes.fromhex(sha256)).decode()}:"
    return headers


def _gzip_headers(meta: Meta, file: OntologyFile, as_stored: bool) -> dict[str, str]:
    """Return the validators of a version sent gzipped: of a gzipped upload `as_stored`, else of browl's compression."""
    return _headers(meta, file.gzip_sha256) if as_stored else _headers(meta, file.sha256, GZIP_ETAG_SUFFIX)


def _not_modified(request: Request, headers: dict[str, str]) -> Response | None:
    """Return 304 Not Modified, with the 200's validators, caching and `Vary`, if the request's conditions match it."""
    conditions = {name: ", ".join(request.headers.getlist(name)) for name in ("If-None-Match", "If-Modified-Since")}
    present = Headers({name: value for name, value in conditions.items() if value})
    if "ETag" not in headers and present.get("If-None-Match", "*").strip() != "*":
        return None  # no tag to match, and `If-None-Match` takes precedence over `If-Modified-Since`
    if not _CONDITIONS.is_not_modified(Headers(headers), present):
        return None
    kept = {name: headers[name] for name in NOT_MODIFIED_HEADERS if name in headers}
    return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=kept)


def _disposition(name: str) -> str:
    """Return `Content-Disposition` for a download name, which `download_name` keeps to characters needing no escape."""
    return f'attachment; filename="{name}"'


async def _gzipped(
    request: Request, file: OntologyFile, as_stored: bool, headers: dict[str, str], media_type: str
) -> Response:
    """Return a version gzipped: the file `as_stored`; else its gzipped copy if written, or compressed as it's sent."""
    if as_stored:
        return _FileResponse(file.path, headers=headers, media_type=media_type, stat_result=file.stat)
    cache = file.path.parent / CACHE_DIR / f"{plain_path(file.path).name}{GZIP_SUFFIX}"
    data_dir = request.app.state.settings.data_dir

    def cached() -> os.stat_result | None:
        try:
            if not _is_directory(cache.parent):
                return None
            check_job_file(data_dir, cache)
            return cache.stat()
        except (StageError, FileNotFoundError):
            return None

    stat = await anyio.to_thread.run_sync(cached)
    if stat is not None:
        return _FileResponse(cache, headers=headers, media_type=media_type, stat_result=stat)
    opener = functools.partial(_CachingCompressor, file.path, cache)
    return _StreamedResponse(opener, _gone(file.version), headers, media_type)


class _Stream(Protocol):
    """A file transformed as it's read, in chunks."""

    def read(self) -> bytes:
        """Return the next chunk; empty at the end."""

    def close(self) -> None:
        """Close the file."""


class _Decompressor:
    """A gzipped file read in chunks, decompressed."""

    def __init__(self, source: Path) -> None:
        """Open the file."""
        self._file = open_file(source)

    def read(self) -> bytes:
        """Return the next chunk; empty at the end."""
        return self._file.read(CHUNK_BYTES)

    def close(self) -> None:
        """Close the file."""
        self._file.close()


class _CachingCompressor:
    """A file read in chunks, gzipped (decompressed first if its name ends in `.gz`), and kept as a copy if it can be.

    The copy is written to a temporary file beside it, renamed into place once complete, by one request at a time in a
    process (`_writing`); the others only compress. A failed write, e.g. a full disk, gives up the copy, not the stream.

    Args:
        source: The file.
        cache: Where to keep the copy.
    """

    def __init__(self, source: Path, cache: Path) -> None:
        """Open the file, and the copy's temporary file if no other request is writing it and there's room for it."""
        self._file = open_file(source)
        self._compressor = zlib.compressobj(COMPRESS_LEVEL, zlib.DEFLATED, GZIP_WBITS)
        self._done = False
        self._cache = cache
        self._temp: IO[bytes] | None = None
        self._temp_path: Path | None = None
        with _writing_lock:
            self._writer = cache not in _writing
            _writing.add(cache)
        if not self._writer:
            return
        try:
            cache.parent.mkdir(exist_ok=True)
            if not _is_directory(cache.parent):
                logger.warning("Not keeping %s: %s isn't a directory", cache, cache.parent)
                self._drop_cache()
            elif free_bytes(cache.parent) - FREE_SPACE_MARGIN_BYTES >= source.stat().st_size:
                self._temp, self._temp_path = _temporary(cache)
            else:
                logger.warning("Not keeping %s: the jobs volume is short of space", cache)
                self._drop_cache()
        except OSError:
            logger.exception("Couldn't start writing %s", cache)
            self._drop_cache()

    def read(self) -> bytes:
        """Return the next chunk; empty at the end, once the copy, if kept, is in place."""
        while not self._done:
            data = self._file.read(CHUNK_BYTES)
            if data:
                output = self._compressor.compress(data)
            else:
                output, self._done = self._compressor.flush(), True
            self._write(output)
            if self._done:
                self._finish()
            if output:
                return output
        return b""

    def close(self) -> None:
        """Close the file, and remove the copy's temporary file unless it was renamed into place."""
        self._file.close()
        self._drop_cache()

    def _write(self, data: bytes) -> None:
        if self._temp is not None and data:
            try:
                self._temp.write(data)
            except OSError:
                logger.exception("Couldn't write %s", self._cache)
                self._drop_cache()

    def _finish(self) -> None:
        if self._temp is None or self._temp_path is None:
            return
        try:
            self._temp.close()
            replace_durably(self._temp_path, self._cache)
        except OSError:
            logger.exception("Couldn't put %s in place", self._cache)
            self._drop_cache()
            return
        logger.info("Wrote %s", self._cache)
        self._temp = self._temp_path = None
        self._drop_cache()

    def _drop_cache(self) -> None:
        """Stop writing the copy, removing its temporary file, if any, and let another request write it."""
        if self._temp is not None:
            with contextlib.suppress(OSError):
                self._temp.close()
        if self._temp_path is not None:
            self._temp_path.unlink(missing_ok=True)
        self._temp = self._temp_path = None
        if self._writer:
            with _writing_lock:
                _writing.discard(self._cache)
            self._writer = False


def _is_directory(path: Path) -> bool:
    """Return whether a path is a directory, not a symlink to one."""
    try:
        return S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _open_no_follow(path: str, flags: int) -> int:
    """Open a file as `open()`'s opener, refusing a symlink (`browl.compressed.OPEN_FLAGS`)."""
    return os.open(path, flags | OPEN_FLAGS)


_PATHSEND = "http.response.pathsend"
"""The ASGI extension by which a server sends a file given its path, opening it itself."""


class _FileResponse(FileResponse):
    """Starlette's `FileResponse` without its own `ETag`, made from the file's time and size: only browl's, if any.

    It opens the file refusing a symlink, as `browl.compressed.open_file` does, so a file swapped for one since it was
    checked isn't followed; the error then ends the response, as for a file deleted since. For the same reason it never
    hands the path to the server to send (`_PATHSEND`).
    """

    def __init__(self, path: Path, headers: dict[str, str], media_type: str, stat_result: os.stat_result) -> None:
        """Make the response."""
        super().__init__(path, headers=headers, media_type=media_type, stat_result=stat_result)
        if "ETag" not in headers:
            del self.headers["etag"]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, without offering the server the path."""
        extensions = scope.get("extensions") or {}
        if _PATHSEND in extensions:
            scope = {**scope, "extensions": {name: value for name, value in extensions.items() if name != _PATHSEND}}
        await super().__call__(scope, receive, send)

    @contextlib.asynccontextmanager
    async def _open_file(self) -> AsyncIterator[anyio.AsyncFile[bytes]]:
        """Open the file as Starlette does, but refusing a symlink."""
        file = await anyio.open_file(self.path, "rb", opener=_open_no_follow)
        try:
            yield file
        finally:
            with anyio.CancelScope(shield=True):
                await file.aclose()

    def _should_use_range(self, http_if_range: str) -> bool:
        """Return whether `If-Range` matches, as Starlette's check does, but allowing for no `ETag`."""
        validators = (self.headers["last-modified"], self.headers.get("etag"))
        return not http_if_range.startswith("W/") and http_if_range in validators


def _temporary(path: Path) -> tuple[IO[bytes], Path]:
    """Open a new temporary file to write beside a path, hidden and named for it; return it and its path."""
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    return os.fdopen(descriptor, "wb"), Path(name)


class _StreamedResponse(Response):
    """A response whose body is a file transformed as it's sent (`_Stream`), without a length or ranges.

    Not Starlette's `StreamingResponse`, which sends the body for `HEAD` too, and doesn't close a sync iterator when
    the client disconnects. Here `HEAD` gets the headers alone, and a disconnect stops the stream, closing it. The
    stream's work runs in the threads of the app's `download_streams` limiter (`STREAM_THREADS`).

    Args:
        open_stream: Opens the stream, in a thread.
        gone: The 404's detail if the file is gone, or is a symlink, when it's opened.
        headers: The response's headers.
        media_type: Its media type.
    """

    def __init__(self, open_stream: Callable[[], _Stream], gone: str, headers: dict[str, str], media_type: str) -> None:
        """Make the response; nothing is opened until it's sent."""
        self.status_code = status.HTTP_200_OK
        self.media_type = media_type
        self.background = None
        self.init_headers(headers)  # no body, so no `Content-Length`
        self._open = open_stream
        self._gone = gone

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, stopping if the client disconnects."""
        if scope["method"].upper() == "HEAD":
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        limiter: anyio.CapacityLimiter = scope["app"].state.download_streams
        try:
            stream = await anyio.to_thread.run_sync(self._open, limiter=limiter)
        except OSError as error:
            if error.errno == errno.ELOOP:  # swapped for a symlink since it was found
                logger.warning("Not serving %s, which isn't a regular file on the jobs volume", error.filename)
            elif not isinstance(error, FileNotFoundError):  # else deleted since, as a new upload deletes it
                raise
            await JSONResponse({"detail": self._gone}, status.HTTP_404_NOT_FOUND)(scope, receive, send)
            return
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            async with anyio.create_task_group() as group:

                async def body() -> None:
                    while chunk := await anyio.to_thread.run_sync(stream.read, limiter=limiter):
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

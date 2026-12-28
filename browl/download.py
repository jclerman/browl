"""Downloads of the served ontology (U-37), from the files its load kept, as DESIGN.md §2.4 "Downloads" describes."""

import base64
import contextlib
import errno
import fcntl
import functools
import gzip
import hashlib
import logging
import os
import string
import sys
import tempfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from email.utils import formatdate
from enum import StrEnum
from pathlib import Path, PurePosixPath
from stat import S_ISDIR
from typing import IO, Annotated, Any, Protocol

import anyio
import anyio.to_thread
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi import Path as PathParameter
from pydantic import ConfigDict, NonNegativeInt, StringConstraints
from pydantic.dataclasses import dataclass as validated_dataclass
from python_multipart.multipart import parse_options_header
from starlette.datastructures import Headers
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from browl.compressed import (
    GZIP_SUFFIX,
    GZIP_WBITS,
    OPEN_FLAGS,
    Gunzip,
    GunzipError,
    is_gzipped,
    open_file,
    plain_path,
)
from browl.derived import Meta, NotCurrentError, read_meta, served_load
from browl.documented import Documented
from browl.durable import replace_durably
from browl.enums import FileSyntax, Reasoner
from browl.imports import CONVERTED, SYNTAX_NAMES
from browl.iris import path_and_fragment
from browl.jobs import JobRunner, ServedLoad
from browl.jobtypes import StageError
from browl.pages import RETRY_AFTER_S, href, read_derived
from browl.process import free_bytes, run_process
from browl.rdf_formats import FORMAT_SPECS, FORMATS_DOC, RdfFormat
from browl.robot import REASONED, jvm_limit_reason
from browl.settings import Settings
from browl.tasks import to_thread_shielded
from browl.upload import (
    FORMATS,
    FREE_SPACE_MARGIN_BYTES,
    STORED_SUFFIXES,
    UPLOADS_DIR,
    check_job_file,
    file_sha256,
    stored_suffix,
    upload_path,
)

logger = logging.getLogger(__name__)

DOWNLOAD_PATH = "download"
"""The downloads' path under the reserved prefix; each route adds its version (`DownloadVersion`)."""

MEDIA_TYPES = {
    **{spec.syntax: spec.media_type for spec in FORMAT_SPECS.values() if spec.syntax is not None},
    FileSyntax.OFN: "text/owl-functional",
}
"""The media type of a file in each syntax served, as registered (Turtle, RDF/XML) or as OWL 2 names it (OFN)."""

GZIP_MEDIA_TYPE = "application/gzip"
"""The media type of a version's gzipped form (`.gz`)."""

CACHE_DIR = "downloads"
"""The directory, in a generation's uploads directory, that holds its plain files' gzipped forms and its conversions
(`_convert`), once written."""

COMPRESS_LEVEL = 6
"""gzip's level for a plain file's gzipped form: gzip's default. Fixed, so a file always compresses to the bytes its
`ETag` names (`GZIP_ETAG_SUFFIX`)."""

GZIP_ETAG_SUFFIX = "+gzip"
"""What a plain file's gzipped form's `ETag` adds to the file's SHA-256, inside the quotes."""

NOT_MODIFIED_HEADERS = ("ETag", "Last-Modified", "Cache-Control", "Vary")
"""The headers a 304 Not Modified response repeats from the 200 it stands for."""

CHUNK_BYTES = 1 << 20
"""How much of a file is read at a time to write its gzipped copy (`_write_copy`), in one thread."""

STREAM_CHUNK_BYTES = 64 << 10
"""How much of a file is read at a time to compress or decompress it as it's sent: what a stream holds while its client
is slow to read. As Starlette's `FileResponse` reads a file; each read is a trip to a thread."""

STREAM_THREADS = 4
"""How many threads may compress or decompress downloads at once, writing copies or streaming
(`app.state.download_streams`); they don't take anyio's default threads, which pages use."""

STREAM_RETRY_AFTER_S = 30
"""The `Retry-After` of a download refused because `MAX_DOWNLOAD_STREAMS` are streamed already, in seconds."""

CONVERSION_RETRY_AFTER_S = 30
"""The `Retry-After` of a conversion refused because another is running (`_convert`), in seconds."""

SANDBOXED = "default-src 'none'; sandbox"
"""The `Content-Security-Policy` of a file served (downloads, `browl.entity_rdf`): a browser that shows one, such as
RDF/XML, runs nothing in it. Defense in depth, as the files are the ontology's text."""

PART_SUFFIX = ".part"
"""The suffix of a gzipped copy's or a conversion's temporary file, while it's written (`_open_part`)."""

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

_writes: dict[Path, "_Write"] = {}
"""The gzipped copies a request in this process is writing, by path (`_copy`): one writer per copy."""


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
        path: Where it is, on the jobs volume.
        syntax: Its syntax.
        gzipped: Whether it's stored gzipped, as only an upload or a conversion can be.
        stat: Its `os.stat` result, so a response's length is the size the home page showed.
        name: The name its plain form is downloaded as (`download_name`); its gzipped form's adds `.gz`.
        sha256: The SHA-256 of its plain form, in hex: of the file, or of a gzipped one's decompressed content; None if
            the job state given isn't its load's (`_recorded`), or has no hash for it (`browl.jobs._recover`).
        gzip_sha256: A gzipped file's SHA-256, of the file as stored; None for a plain file, or as for `sha256`.
        single_gzip_member: Whether its load recorded it as gzipped in one member (`JobContext.single_gzip_member`),
            so it may be sent as stored with `Content-Encoding: gzip`.
        format: The RDF format of a conversion (`_convert`): the version in a format its file isn't in, kept gzipped,
            in one member, in `downloads/`. Its `syntax` and `sha256` are its source's.
        source: A conversion's source: the version's file, or an OWL Functional Syntax upload's Turtle.
    """

    version: DownloadVersion
    path: Path
    syntax: FileSyntax
    gzipped: bool
    stat: os.stat_result
    name: str
    sha256: str | None = None
    gzip_sha256: str | None = None
    single_gzip_member: bool = False
    format: RdfFormat | None = None
    source: "OntologyFile | None" = None

    @property
    def media_type(self) -> str:
        """Its plain form's media type."""
        return MEDIA_TYPES[self.syntax] if self.format is None else FORMAT_SPECS[self.format].media_type


Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
"""A SHA-256 in lowercase hex, as `hashlib` and `shasum -a 256` give it."""


@validated_dataclass(frozen=True, config=ConfigDict(extra="forbid"))  # its bounds hold, as its schema says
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
            decompressed if `gzipped`, and after undoing any `Content-Encoding`. None if it isn't known: for a moment
            while the server records an older load's hashes at startup, or if the file couldn't be read then.
        gzip_sha256: The SHA-256 of its gzipped form, at `gzip_href`, if `gzipped`: of the file as uploaded. None for a
            plain file, whose gzipped form is compressed by the server, or as for `sha256`.
    """

    version: DownloadVersion
    served: bool
    href: str
    gzip_href: str
    name: str
    syntax: str
    media_type: str
    gzipped: bool
    size: NonNegativeInt
    sha256: Sha256Hex | None
    gzip_sha256: Sha256Hex | None


class DownloadNotFoundError(Exception):
    """A version doesn't exist for the ready generation, or its file is gone; the message says which."""


router = APIRouter(prefix=f"/{DOWNLOAD_PATH}", tags=["Download"])
"""The download routes, under the reserved prefix; public, and in the API's docs."""


def download_name(
    ontology_iri: str | None, syntax: FileSyntax, version: DownloadVersion, format_: RdfFormat | None = None
) -> str:
    """Return a version's download name, from the last path segment of the ontology's IRI, else `DEFAULT_STEM`.

    The upload keeps the segment's own suffix if it names the upload's syntax (`FORMATS`), as `.owl` does RDF/XML;
    else, and for the other versions, the syntax's stored suffix (`STORED_SUFFIXES`) takes its place, or the RDF
    format's, for a version converted to one. A reasoned file's name is marked (`REASONED_MARK`). A segment that isn't
    a plain file name (`is_plain_name`) isn't used.

    Examples:
        >>> download_name("http://purl.obolibrary.org/obo/uberon.owl", FileSyntax.RDF_XML, DownloadVersion.UPLOADED)
        'uberon.owl'
        >>> pizza = "http://www.co-ode.org/ontologies/pizza/pizza.owl"
        >>> download_name(pizza, FileSyntax.TURTLE, DownloadVersion.REASONED)
        'pizza-reasoned.ttl'
        >>> download_name("http://example.org/onto/", FileSyntax.TURTLE, DownloadVersion.UPLOADED_TURTLE)
        'onto.ttl'
        >>> download_name("urn:uuid:1234", FileSyntax.OFN, DownloadVersion.UPLOADED)
        'ontology.ofn'
        >>> download_name(pizza, FileSyntax.TURTLE, DownloadVersion.REASONED, RdfFormat.JSON_LD)
        'pizza-reasoned.jsonld'
    """
    segment = PurePosixPath(path_and_fragment(ontology_iri or "")[0]).name
    if not is_plain_name(segment):
        segment = DEFAULT_STEM
    if is_gzipped(segment):
        segment = segment[: -len(GZIP_SUFFIX)]
    path = PurePosixPath(segment)
    named = FORMATS.get(path.suffix.lower())
    stem = path.stem if named is not None and path.stem else segment
    if format_ is not None:
        suffix = FORMAT_SPECS[format_].suffix
    elif named is syntax and version is DownloadVersion.UPLOADED:
        suffix = path.suffix
    else:
        suffix = STORED_SUFFIXES[syntax]
    return f"{stem}{REASONED_MARK if version is DownloadVersion.REASONED else ''}{suffix}"


def is_plain_name(name: str) -> bool:
    """Return whether a name is at most `MAX_NAME_CHARS` of `_NAME_CHARS`, starting with a letter or digit."""
    return 0 < len(name) <= MAX_NAME_CHARS and set(name) <= _NAME_CHARS and name[0] not in "._-"


def served_version(meta: Meta) -> DownloadVersion:
    """Return the version the ontology as served is: the reasoned one if a reasoner ran, else the upload."""
    return DownloadVersion.REASONED if meta.reasoner is not Reasoner.NONE else DownloadVersion.UPLOADED


def find_file(data_dir: Path, meta: Meta, version: DownloadVersion, served: ServedLoad) -> OntologyFile:
    """Return a version's file of the ready generation's load, with what the load recorded of it.

    Like the stages, it refuses a symlink, or a file off the jobs volume (`browl.upload.check_job_file`), as defense in
    depth: only the app writes the jobs' directories. It reads the file system, so run it in a thread.

    Raises:
        DownloadNotFoundError: The version doesn't exist for this load, or its file is gone.
    """
    if version is DownloadVersion.SERVED:
        version = served_version(meta)
    upload = None if version is DownloadVersion.REASONED else _find_upload(data_dir, meta.generation)
    return _file(data_dir, meta, version, upload, served)


def find_downloads(data_dir: Path, meta: Meta, load: ServedLoad) -> list[OntologyFile]:
    """Return the versions the home page offers, given the load's record: the ontology as served first, then the others.

    It reads the file system, so run it in a thread.
    """
    served = served_version(meta)
    upload = _find_upload(data_dir, meta.generation)
    found = []
    others = [version for version in DownloadVersion if version not in {DownloadVersion.SERVED, served}]  # in order
    for version in (served, *others):
        with contextlib.suppress(DownloadNotFoundError):
            found.append(_file(data_dir, meta, version, upload, load))
    return found


def kept_hashes(data_dir: Path, load: ServedLoad) -> ServedLoad:
    """Return the load's record with the SHA-256 of each file it kept to download that the record lacks.

    At startup (`browl.jobs._recover`), for a load stored before they were recorded (`JobContext.sha256`), or whose
    file couldn't be read when it was: the upload, and a gzipped one's decompressed content under its name without
    `.gz`, read in one pass that also records whether it's one gzip member (`JobContext.single_gzip_member`); an OWL
    Functional Syntax upload's Turtle; and the reasoned ontology if a reasoner ran. A file that's gone, or isn't a
    regular file on the jobs volume, or can't be read, is left out. It reads the files whole, so run it in a thread.
    """
    directory = data_dir / UPLOADS_DIR / str(load.generation)
    paths = []
    if (upload := _find_upload(data_dir, load.generation)) is not None:
        path, syntax, _ = upload
        paths.append(path)
        if syntax is FileSyntax.OFN:
            paths.append(directory / CONVERTED)
    if load.reasoner is not Reasoner.NONE:
        paths.append(directory / REASONED)
    hashes = dict(load.sha256)
    single_gzip_member = load.single_gzip_member
    for path in paths:
        if {path.name, plain_path(path).name} <= hashes.keys():
            continue
        try:
            check_job_file(data_dir, path)
            if is_gzipped(path):
                stored, plain, single_gzip_member = _gzip_hashes(path)
                hashes |= {path.name: stored, plain_path(path).name: plain}
            else:
                hashes[path.name] = file_sha256(path)
        except StageError as error:
            if os.path.lexists(path):
                logger.warning("Not hashing %s: %s", path, error)
        except (OSError, GunzipError):
            logger.warning("Couldn't hash %s", path, exc_info=True)
    return replace(load, sha256=hashes, single_gzip_member=single_gzip_member)


def _gzip_hashes(path: Path) -> tuple[str, str, bool]:
    """Return a gzipped file's SHA-256 as stored and decompressed, in hex, and whether it's one gzip member.

    Raises:
        OSError: It can't be read, or is a symlink.
        GunzipError: It isn't valid gzip, or is cut short.
    """
    stored = hashlib.sha256()
    gunzip = Gunzip(sys.maxsize, digest=True)
    with open(os.open(path, OPEN_FLAGS), "rb") as file:
        while chunk := file.read(CHUNK_BYTES):
            stored.update(chunk)
            gunzip.feed(chunk)
    gunzip.finish()
    assert gunzip.sha256 is not None  # `digest`
    return stored.hexdigest(), gunzip.sha256.hexdigest(), gunzip.single_member


def _file(
    data_dir: Path,
    meta: Meta,
    version: DownloadVersion,
    upload: tuple[Path, FileSyntax, bool] | None,
    load: ServedLoad,
) -> OntologyFile:
    """Return a version's file, not `served`'s, given the load's upload (`_find_upload`) and its record.

    Raises:
        DownloadNotFoundError: The version doesn't exist for this load, or its file is gone.
    """
    directory = data_dir / UPLOADS_DIR / str(meta.generation)
    if version is DownloadVersion.REASONED:
        if meta.reasoner is Reasoner.NONE:
            raise DownloadNotFoundError("This load ran no reasoner, so there's no reasoned ontology.")
        return _checked(data_dir, meta, version, directory / REASONED, FileSyntax.TURTLE, False, load)
    if upload is None:
        raise DownloadNotFoundError(_gone(version))
    path, syntax, gzipped = upload
    if version is DownloadVersion.UPLOADED:
        return _checked(data_dir, meta, version, path, syntax, gzipped, load)
    if syntax is not FileSyntax.OFN:
        raise DownloadNotFoundError(
            f"Only an OWL Functional Syntax upload is converted to Turtle, and this one is {syntax}."
        )
    return _checked(data_dir, meta, version, directory / CONVERTED, FileSyntax.TURTLE, False, load)


def _find_upload(data_dir: Path, generation: int) -> tuple[Path, FileSyntax, bool] | None:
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
    syntax: FileSyntax,
    gzipped: bool,
    load: ServedLoad,
) -> OntologyFile:
    """Return a file to download, once it's found to be a regular file on the jobs volume, with what its load recorded.

    Raises:
        DownloadNotFoundError: It isn't, or it's gone.
    """
    try:
        stat = check_job_file(data_dir, path)
    except StageError:
        if path.is_symlink():
            logger.warning("Not serving %s, which isn't a regular file on the jobs volume", path)
        raise DownloadNotFoundError(_gone(version)) from None
    return OntologyFile(
        version,
        path,
        syntax,
        gzipped,
        stat,
        download_name(meta.ontology_iri, syntax, version),
        sha256=load.sha256.get(plain_path(path).name),
        gzip_sha256=load.sha256.get(path.name) if gzipped else None,
        single_gzip_member=gzipped and load.single_gzip_member,
    )


async def read_downloads(request: Request, meta: Meta, load: ServedLoad) -> tuple[Download, ...]:
    """Return the versions the home page offers (`find_downloads`), with links and hashes, given the load's record.

    The ontology as served links to the `served` routes, which keep their URL from load to load; the others link to
    their version's.
    """
    settings: Settings = request.app.state.settings
    found = await anyio.to_thread.run_sync(find_downloads, settings.data_dir, meta, load)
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
                media_type=file.media_type,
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


def gzip_bytes(data: bytes) -> bytes:
    """Return bytes gzipped, at `COMPRESS_LEVEL`, with no time in the header, so the same bytes always give the same.

    >>> import gzip
    >>> gzip.decompress(gzip_bytes(b"x")), gzip_bytes(b"x") == gzip_bytes(b"x")
    (b'x', True)
    """
    return gzip.compress(data, COMPRESS_LEVEL, mtime=0)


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


def _responses(file: str) -> dict[int | str, dict[str, Any]]:
    """Return a download route's responses, for the API's docs, given its 200's description of the file.

    The 200 lists no media types: Swagger UI would offer them as a choice of `Accept`, which the routes ignore.
    """
    return {
        200: {"description": file},
        304: {"description": "Not modified: the `If-None-Match` or `If-Modified-Since` header matches; no body."},
        404: {
            "description": "No such version, or the loaded ontology doesn't have it (e.g. no reasoner ran), or its file"
            ' is gone; `{"detail": …}` says which.'
        },
        500: {
            "description": "The version couldn't be converted to the format asked for, now or earlier in this load;"
            ' `{"detail": …}` says so.'
        },
        503: {
            "description": 'There\'s no ontology to serve: the site\'s "loading" or "not available" page.'
            " Also when too many downloads are being compressed or decompressed as they're sent"
            " (`MAX_DOWNLOAD_STREAMS`), or a version isn't converted yet and another conversion or a new load is"
            ' running, or the server has no room to convert it: `{"detail": …}` then says so, and `Retry-After`, if'
            " given, says when to try again."
        },
    }


VersionParameter = Annotated[
    str,
    PathParameter(
        description="The version: the ontology as served, the file as uploaded, an OWL Functional Syntax upload"
        " converted to Turtle, or the reasoned ontology.",
        json_schema_extra={"enum": [str(version) for version in DownloadVersion]},
    ),
]
"""A download route's version: any string, so a name that isn't a version is 404, but documented as the versions."""

FormatParameter = Annotated[
    RdfFormat | None,
    Query(
        alias="format",
        description="An RDF format to send the version in, if not its own syntax. The server converts it on the first"
        " request for that format, which may take a while for a large ontology, and keeps the result. The formats:"
        f" {FORMATS_DOC}.",
    ),
]
"""A download route's RDF format, if one is asked for: the version is then converted to it (`_convert`)."""


@router.head(f"/{{version}}{GZIP_SUFFIX}", include_in_schema=False)
@router.get(
    f"/{{version}}{GZIP_SUFFIX}",
    response_class=Response,
    responses=_responses(f"The file, gzipped, as `{GZIP_MEDIA_TYPE}`, streamed."),
    summary="Download a version of the ontology, gzipped",
)
async def download_gzipped(request: Request, version: VersionParameter, format_: FormatParameter = None) -> Response:
    """Return a version of the served ontology gzipped, as `application/gzip`, its file name ending in `.gz`.

    A gzipped upload is sent as it was uploaded. Any other file is sent as a gzipped copy that the server writes on the
    first request, which may take a few seconds. Range requests are answered, unless the server has no room for the
    copy; it then compresses the file as it's sent, without a `Content-Length`. `HEAD` gets the headers alone, without
    a `Content-Length` until the copy is written, but converts a version to `format`, as `GET` does.

    The `ETag` is a gzipped upload's SHA-256, which `Repr-Digest` also gives; for any other file, the file's SHA-256
    followed by `+gzip`. A request whose `If-None-Match` or `If-Modified-Since` matches gets 304 Not Modified.

    With `format`, the version is converted to that RDF format, unless it's in it already, as for the plain route.
    """
    found = await _find(request, version, format_)
    headers = _validators(found, gzipped=True, as_stored=found.format is not None or found.file.gzipped)
    if (unchanged := not_modified(request, headers)) is not None:
        return unchanged
    file = await _written(request, found)
    headers |= {"Content-Disposition": disposition(file.name + GZIP_SUFFIX), "Content-Security-Policy": SANDBOXED}
    return await _gzipped(request, file, file.gzipped, headers, GZIP_MEDIA_TYPE)


@router.head("/{version}", include_in_schema=False)
@router.get(
    "/{version}",
    response_class=Response,
    responses=_responses(
        "The file, streamed, in its syntax's media type ("
        + ", ".join(f"`{media_type}`" for media_type in MEDIA_TYPES.values())
        + "), or with `format`, the format's."
    ),
    summary="Download a version of the ontology",
)
async def download(request: Request, version: VersionParameter, format_: FormatParameter = None) -> Response:
    """Return a version of the served ontology, in its syntax's media type, or converted to an RDF format.

    The `served` version is the reasoned ontology if a reasoner ran, else the file as uploaded. A client that accepts
    gzip (`Accept-Encoding`) gets the file gzipped, as the `.gz` route sends it, with `Content-Encoding: gzip`, which
    the client undoes; `Vary: Accept-Encoding` says the response depends on that header. A client that doesn't accept
    gzip gets a gzipped upload decompressed as it's sent, without a `Content-Length` or ranges. Range requests are
    answered otherwise. `HEAD` gets the headers alone, converting a version to `format` first, as `GET` does.

    The `ETag` is the file's SHA-256 (of its decompressed content, for a gzipped upload). Sent gzipped, it's the
    SHA-256 of the bytes sent: a gzipped upload's own if the upload is one gzip member, else the file's SHA-256
    followed by `+gzip`. `Repr-Digest` gives the SHA-256 too, unless it's followed by `+gzip`. A request whose
    `If-None-Match` or `If-Modified-Since` matches gets 304 Not Modified.

    With `format` (Turtle, RDF/XML, N-Triples or JSON-LD), a version in another syntax is converted to it on the first
    request, which waits for it; the server keeps the result, gzipped, until the next load, or the failure, which later
    requests then get at once. While another version or format is converted, or a new ontology is loading, a request for
    one not yet converted gets 503, to retry. An OWL Functional Syntax upload is converted from its Turtle. Its `ETag`
    is weak, the SHA-256 of the file converted followed by `+` and the format, and `+gzip` sent gzipped, as it names the
    same triples, not the same bytes, from load to load. A version already in the format is sent as without it.
    """
    found = await _find(request, version, format_)
    gzipped = accepts_gzip(request.headers.get("Accept-Encoding"))
    # Only a single member: many HTTP clients decode only the first, without an error. A conversion is one.
    as_stored = found.format is not None or found.file.single_gzip_member
    headers = _validators(found, gzipped=gzipped, as_stored=as_stored)
    headers["Vary"] = "Accept-Encoding"
    if (unchanged := not_modified(request, headers)) is not None:
        return unchanged
    file = await _written(request, found)
    headers |= {"Content-Disposition": disposition(file.name), "Content-Security-Policy": SANDBOXED}
    media_type = file.media_type
    if gzipped:
        headers["Content-Encoding"] = "gzip"
        return await _gzipped(request, file, as_stored, headers, media_type)
    if file.gzipped:
        return _StreamedResponse(functools.partial(open_file, file.path), _gone(file.version), headers, media_type)
    return FileResponse(file.path, headers=headers, media_type=media_type, stat_result=file.stat)


@dataclass(frozen=True)
class _Found:
    """A version's file of the ready generation's load (`_find`), and the RDF format to convert it to, if any.

    Attributes:
        file: The file: the version's, or an OWL Functional Syntax upload's Turtle if it's to be converted.
        meta: The `meta` row.
        format: The format to convert the file to (`_written`); None if it's sent as it is.
    """

    file: OntologyFile
    meta: Meta
    format: RdfFormat | None = None


async def _find(request: Request, name: str, format_: RdfFormat | None = None) -> _Found:
    """Return a version's file of the ready generation's load, and whether it's to be converted to `format_`.

    A version in `format_` already is sent as it is; an OWL Functional Syntax upload is its Turtle (`uploaded-turtle`),
    converted if it's another format.

    Raises:
        HTTPException: 404, the name isn't a version, or the version doesn't exist for the load, or its file is gone.
        NotCurrentError: No generation is ready, or its derived database isn't current (`read_derived`); the app then
            serves "loading".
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
    load = served_load(state)
    try:
        file = await anyio.to_thread.run_sync(find_file, settings.data_dir, meta, version, load)
        if format_ is not None and file.syntax is FileSyntax.OFN:
            turtle = DownloadVersion.UPLOADED_TURTLE
            file = await anyio.to_thread.run_sync(find_file, settings.data_dir, meta, turtle, load)
    except DownloadNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from None
    if format_ is None or FORMAT_SPECS[format_].syntax is file.syntax:
        return _Found(file, meta)
    return _Found(file, meta, format_)


def _headers(meta: Meta, sha256: str | None, suffix: str = "", *, weak: bool = False) -> dict[str, str]:
    """Return a response's validators and caching, given the hash its bytes are, or are made from, with a `suffix`.

    Raises:
        NotCurrentError: There's no hash (`OntologyFile.sha256`): for a moment while another server worker records a
            load's hashes at startup; or if a file couldn't be read then, which each start retries. The app
            then serves "loading".
    """
    if sha256 is None:
        raise NotCurrentError("the job state has no hash of the ready generation's file")
    loaded = meta.loaded_at.timestamp()
    headers = {
        "Last-Modified": formatdate(loaded, usegmt=True),
        "Cache-Control": "no-cache",
        "ETag": f'{"W/" if weak else ""}"{sha256}{suffix}"',
    }
    if not suffix:
        headers["Repr-Digest"] = f"sha-256=:{base64.b64encode(bytes.fromhex(sha256)).decode()}:"
    return headers


def _validators(found: _Found, *, gzipped: bool, as_stored: bool) -> dict[str, str]:
    """Return the validators of a version, sent `gzipped` or not, and if gzipped, as stored or as browl compresses it.

    A conversion's are weak, from its source's SHA-256 and its format, as it names the same triples, not the same
    bytes, from load to load.
    """
    meta, file = found.meta, found.file
    if found.format is not None:
        return _headers(meta, file.sha256, f"+{found.format}{GZIP_ETAG_SUFFIX if gzipped else ''}", weak=True)
    if gzipped:
        return _headers(meta, file.gzip_sha256) if as_stored else _headers(meta, file.sha256, GZIP_ETAG_SUFFIX)
    return _headers(meta, file.sha256)


def not_modified(request: Request, headers: dict[str, str]) -> Response | None:
    """Return 304 Not Modified, with the 200's validators, caching and `Vary`, if the request's conditions match it."""
    conditions = {name: ", ".join(request.headers.getlist(name)) for name in ("If-None-Match", "If-Modified-Since")}
    present = Headers({name: value for name, value in conditions.items() if value})
    # Compared weakly, as Starlette takes `W/` off the request's tags, but not off the response's.
    validators = {**headers, "ETag": headers["ETag"].removeprefix("W/")} if "ETag" in headers else headers
    if not _CONDITIONS.is_not_modified(Headers(validators), present):
        return None
    kept = {name: headers[name] for name in NOT_MODIFIED_HEADERS if name in headers}
    return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=kept)


def disposition(name: str) -> str:
    """Return `Content-Disposition` for a download name, which `download_name` keeps to characters needing no escape."""
    return f'attachment; filename="{name}"'


async def _gzipped(
    request: Request, file: OntologyFile, as_stored: bool, headers: dict[str, str], media_type: str
) -> Response:
    """Return a version gzipped: the file `as_stored`; else its gzipped copy, written first if it isn't yet (`_copy`).

    If the copy isn't kept, as without room for it, the version is compressed as it's sent, as it is for `HEAD`, which
    writes no copy.
    """
    if as_stored:
        return FileResponse(file.path, headers=headers, media_type=media_type, stat_result=file.stat)
    cache = file.path.parent / CACHE_DIR / f"{plain_path(file.path).name}{GZIP_SUFFIX}"
    stat = await anyio.to_thread.run_sync(_cached, request.app.state.settings.data_dir, cache)
    if stat is None and request.method != "HEAD":
        try:
            stat = await _copy(request.app.state.download_streams, file, cache)
        except OSError as error:
            return _not_found(error, _gone(file.version))
    if stat is not None:
        return FileResponse(cache, headers=headers, media_type=media_type, stat_result=stat)
    return _StreamedResponse(functools.partial(_Compressor, file.path), _gone(file.version), headers, media_type)


async def _written(request: Request, found: _Found) -> OntologyFile:
    """Return the file to send: the version's, or its conversion (`OntologyFile.format`), converted if not yet written.

    A conversion is kept gzipped, in one member, in `downloads/`, named for its source and format. `HEAD` converts too,
    so its headers are `GET`'s.

    Raises:
        HTTPException: The conversion failed, or can't run now (`_convert`).
    """
    if found.format is None:
        return found.file
    source, format_ = found.file, found.format
    path = source.path.parent / CACHE_DIR / f"{plain_path(source.path).name}{FORMAT_SPECS[format_].suffix}{GZIP_SUFFIX}"
    return replace(
        source,
        path=path,
        gzipped=True,
        stat=await _convert(request, source, format_, path),
        name=download_name(found.meta.ontology_iri, source.syntax, source.version, format_),
        gzip_sha256=None,
        single_gzip_member=True,
        format=format_,
        source=source,
    )


@dataclass
class Conversions:
    """The conversions of this process (`app.state.conversions`, `_convert`): one at a time.

    Attributes:
        running: The path of the conversion running, and an event set once it's ended; None if none is.
        failed: Each failed conversion's detail, by path, for the ready generation: the path is in its directory, and
            an earlier generation's are dropped as a failure is added.
    """

    running: tuple[Path, anyio.Event] | None = None
    failed: dict[Path, str] = field(default_factory=dict)

    def fail(self, path: Path, detail: str) -> None:
        """Remember a conversion's failure, forgetting any of an earlier generation's (`UPLOADS_DIR`'s directories)."""
        generation = path.parent.parent
        self.failed = {each: kept for each, kept in self.failed.items() if each.parent.parent == generation}
        self.failed[path] = detail


async def _convert(request: Request, source: OntologyFile, format_: RdfFormat, path: Path) -> os.stat_result:
    """Return a file's conversion to a format's `stat` result, written to `path` first if it isn't yet.

    It's written with Jena's `riot`, gzipped, as a gzipped copy is (`_write_copy`).

    Conversions run one at a time in a process (`Conversions`): a request for the one running waits for it, and one
    for another gets 503 to retry. None starts while a load job runs, as its heap might not fit beside the reasoner's;
    one that's running when a load starts goes on, and is waited for as at other times. They have limits of their own
    (`CONVERSION_TIMEOUT_S`, `CONVERSION_MAX_HEAP`), and stop if the jobs volume runs short of space. A failure is
    logged, with the limits' values, and remembered until the next load, so later requests get it at once, unless a load
    was running, which may have caused it; the client's detail names the settings, not their values.

    Raises:
        HTTPException: It isn't kept: 404 if its generation's files are gone; 503 if another conversion or a load job
            is running, or the jobs volume hasn't room for it, or its directory is a symlink; else 500, as `riot` failed
            or hit a limit, now or earlier in this load, or the file couldn't be written.
    """
    settings: Settings = request.app.state.settings
    conversions: Conversions = request.app.state.conversions
    jobs: JobRunner = request.app.state.jobs
    while True:
        await jobs.current()  # brings `jobs.state` up to date with other server workers' jobs
        if (detail := conversions.failed.get(path)) is not None:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail)
        # Written already, or meanwhile by the request this one waited for, if that one succeeded.
        if (stat := await anyio.to_thread.run_sync(_cached, settings.data_dir, path)) is not None:
            return stat
        if conversions.running is None:
            if jobs.state.running:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "The server can't convert the ontology to another format while a new one is loading; try again"
                    " once it's loaded.",
                    headers={"Retry-After": str(RETRY_AFTER_S)},
                )
            break  # with no await before it's recorded as running, so no other starts
        running, ended = conversions.running
        if running != path:
            logger.warning("Refused to convert %s: %s is being converted", path, running)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The server is converting the ontology to another format; try again shortly.",
                headers={"Retry-After": str(CONVERSION_RETRY_AFTER_S)},
            )
        await ended.wait()
    ended = anyio.Event()
    conversions.running = (path, ended)
    try:
        return await _run_riot(settings, jobs, conversions, source, format_, path)
    finally:
        conversions.running = None
        ended.set()


async def _run_riot(
    settings: Settings,
    jobs: JobRunner,
    conversions: Conversions,
    source: OntologyFile,
    format_: RdfFormat,
    path: Path,
) -> os.stat_result:
    """Write a file's conversion to a format with `riot` (`_convert`), remembering a failure of `riot`'s.

    One during a load isn't remembered: it may be for lack of the memory or CPU the load takes.
    """
    spec = FORMAT_SPECS[format_]
    command = [
        str(settings.jena_home / "bin" / "riot"),
        f"--syntax={SYNTAX_NAMES[source.syntax]}",
        f"--output={spec.riot_name}",
        "--compress",
        str(source.path),
    ]
    try:
        part = await anyio.to_thread.run_sync(_open_part, path, source.stat.st_size)
        if part is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "The server hasn't room to convert the ontology just now."
            )
        try:
            # Written as it comes, on the event loop: `riot` compresses it, and the page cache takes it at once.
            completed = await run_process(
                command,
                timeout_s=settings.conversion_timeout_s,
                watch=[path.parent],
                on_stdout=part.write,
                env={"JVM_ARGS": f"-Xmx{settings.conversion_max_heap} -XX:+ExitOnOutOfMemoryError"},
                name="riot",
            )
            reason = jvm_limit_reason(
                completed,
                "converting",
                timeout="CONVERSION_TIMEOUT_S",
                heap="CONVERSION_MAX_HEAP",
                container="the app container's",
            )
            if reason is None and not completed.ok:
                logger.error("riot's output:\n%s", completed.output)
                reason = "Jena's riot failed"
            if reason is not None:
                logger.error(
                    "Couldn't convert %s to %s: %s (CONVERSION_TIMEOUT_S=%s, CONVERSION_MAX_HEAP=%s)",
                    source.path,
                    spec.label,
                    reason,
                    settings.conversion_timeout_s,
                    settings.conversion_max_heap,
                )
                detail = f"The ontology couldn't be converted to {spec.label}: {reason}."
                if not jobs.state.running:
                    conversions.fail(path, detail)
                raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail)
            return await anyio.to_thread.run_sync(_place, part, path)
        finally:
            await to_thread_shielded(_discard, part)  # even if cancelled, so its descriptor and lock go
    except OSError as error:
        if _is_gone(error):  # as when the next load deleted the generation's files
            raise HTTPException(status.HTTP_404_NOT_FOUND, _gone(source.version)) from None
        logger.exception("Couldn't write %s", path)
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "The server couldn't convert the ontology."
        ) from error


def _cached(data_dir: Path, cache: Path) -> os.stat_result | None:
    """Return a kept file's `lstat` result if it's written, in a `downloads/` directory that isn't a symlink."""
    try:
        return check_job_file(data_dir, cache) if _is_directory(cache.parent) else None
    except StageError:
        return None


@dataclass
class _Write:
    """A gzipped copy being written by a request (`_copy`).

    Attributes:
        done: Set once it's in place, or given up.
        stat: Its `stat` result once it's in place; None until then, or if it's given up.
    """

    done: anyio.Event = field(default_factory=anyio.Event)
    stat: os.stat_result | None = None


async def _copy(limiter: anyio.CapacityLimiter, file: OntologyFile, cache: Path) -> os.stat_result | None:
    """Write a file's gzipped copy (`_write_copy`), or wait for the request writing it; return its `stat` result.

    One request in a process writes a copy; others that come meanwhile wait for it. Each gets None if it isn't kept.

    Raises:
        OSError: The file couldn't be opened, as for `_write_copy`; requests that waited get None.
    """
    if (write := _writes.get(cache)) is not None:
        await write.done.wait()
        return write.stat
    write = _writes[cache] = _Write()
    try:
        write.stat = await anyio.to_thread.run_sync(_write_copy, file.path, file.stat.st_size, cache, limiter=limiter)
    finally:
        del _writes[cache]
        write.done.set()
    return write.stat


def _write_copy(source: Path, size: int, cache: Path) -> os.stat_result | None:
    """Write a file's gzipped copy, of `size` bytes as stored, to a temporary file renamed into place once complete.

    Return the copy's `stat` result, or None if it isn't kept: its directory is a symlink, the jobs volume hasn't room
    for a file of `size` besides the upload's margin, or writing it failed, as on a full disk. Each temporary file
    another writer left as it was killed is removed first (`_remove_stale`).

    Raises:
        OSError: The file couldn't be opened: e.g. it's gone, or is a symlink (`ELOOP`).
    """
    with contextlib.closing(_Compressor(source)) as stream:
        try:
            part = _open_part(cache, size)
            if part is None:
                return None
            try:
                while chunk := stream.read(CHUNK_BYTES):
                    part.write(chunk)
                return _place(part, cache)
            finally:
                _discard(part)
        except OSError:
            logger.exception("Couldn't write %s", cache)
            return None


def _open_part(cache: Path, size: int) -> IO[bytes] | None:
    """Open the temporary file of a file to keep in `downloads/`, locked, beside where it's kept (`_place`).

    Return None if it isn't kept, which is logged: its directory is a symlink, or the jobs volume hasn't room for
    `size` bytes besides the upload's margin. Each temporary file another writer left as it was killed is removed first
    (`_remove_stale`).

    Raises:
        OSError: The file couldn't be made.
    """
    cache.parent.mkdir(exist_ok=True)
    if not _is_directory(cache.parent):
        logger.warning("Not keeping %s: %s isn't a directory", cache, cache.parent)
        return None
    _remove_stale(cache.parent)
    if free_bytes(cache.parent) - FREE_SPACE_MARGIN_BYTES < size:
        logger.warning("Not keeping %s: the jobs volume is short of space", cache)
        return None
    part = tempfile.NamedTemporaryFile(  # noqa: SIM115 -- closed by `_discard`
        dir=cache.parent, prefix=f".{cache.name}.", suffix=PART_SUFFIX, delete=False
    )
    fcntl.flock(part, fcntl.LOCK_EX)  # held until it's closed (`_remove_stale`)
    return part


def _place(part: IO[bytes], cache: Path) -> os.stat_result:
    """Put a temporary file (`_open_part`) in place, synced, and return its `stat` result.

    Raises:
        OSError: It couldn't be written, as on a full disk.
    """
    part.flush()
    stat = os.fstat(part.fileno())
    replace_durably(Path(part.name), cache)
    logger.info("Wrote %s", cache)
    return stat


def _discard(part: IO[bytes]) -> None:
    """Close a temporary file (`_open_part`), and remove it unless it was put in place."""
    part.close()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(part.name)


def _remove_stale(directory: Path) -> None:
    """Remove each temporary file (`_open_part`) that no writer holds locked: one a writer left as it was killed."""
    for path in directory.glob(f".*{PART_SUFFIX}"):
        try:
            with open(os.open(path, OPEN_FLAGS), "rb") as file:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink()
        except BlockingIOError:
            continue  # being written
        except OSError:
            logger.warning("Couldn't remove %s", path, exc_info=True)
            continue
        logger.info("Removed %s, left by a writer that stopped", path)


def _not_found(error: OSError, gone: str) -> Response:
    """Return the 404 for a file that couldn't be opened as it's gone, or was swapped for a symlink, since it was found.

    Raises:
        OSError: The error, if it's another (`_is_gone`).
    """
    if not _is_gone(error):
        raise error
    return JSONResponse({"detail": gone}, status.HTTP_404_NOT_FOUND)


def _is_gone(error: OSError) -> bool:
    """Return whether a file is gone, as a new upload deletes it, or was swapped for a symlink, which is logged."""
    if error.errno == errno.ELOOP:
        logger.warning("Not serving %s, which isn't a regular file on the jobs volume", error.filename)
        return True
    return isinstance(error, FileNotFoundError)


class _Stream(Protocol):
    """A file transformed as it's read, in pieces."""

    def read(self, size: int, /) -> bytes:
        """Return the next piece, made from about `size` bytes of the file; empty at the end."""

    def close(self) -> None:
        """Close the file."""


class _Compressor:
    """A file read gzipped, decompressed first if its name ends in `.gz` (`browl.compressed.open_file`)."""

    def __init__(self, source: Path) -> None:
        """Open the file."""
        self._file = open_file(source)
        self._compressor = zlib.compressobj(COMPRESS_LEVEL, zlib.DEFLATED, GZIP_WBITS)
        self._done = False

    def read(self, size: int, /) -> bytes:
        """Return the next piece, compressed from `size` bytes of the file or more; empty at the end."""
        while not self._done:
            data = self._file.read(size)
            output = self._compressor.compress(data) if data else self._compressor.flush()
            self._done = not data
            if output:
                return output
        return b""

    def close(self) -> None:
        """Close the file."""
        self._file.close()


def _is_directory(path: Path) -> bool:
    """Return whether a path is a directory, not a symlink to one."""
    try:
        return S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


class _StreamedResponse(Response):
    """A response whose body is a file transformed as it's sent (`_Stream`), without a length or ranges.

    Not Starlette's `StreamingResponse`, which sends the body for `HEAD` too, and doesn't close a sync iterator when
    the client disconnects. Here `HEAD` gets the headers alone, and a disconnect stops the stream, closing it. The
    stream's work runs in the threads of the app's `download_streams` limiter (`STREAM_THREADS`). At most
    `MAX_DOWNLOAD_STREAMS` are sent at once (`app.state.open_streams`); past that, a request gets 503, to retry.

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
        open_streams: anyio.CapacityLimiter = scope["app"].state.open_streams
        try:
            open_streams.acquire_nowait()
        except anyio.WouldBlock:
            logger.warning(
                "Refused a download: %d are streamed already (MAX_DOWNLOAD_STREAMS)", open_streams.total_tokens
            )
            busy = JSONResponse(
                {"detail": "Too many downloads are being sent at once; try again shortly."},
                status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": str(STREAM_RETRY_AFTER_S)},
            )
            await busy(scope, receive, send)
            return
        try:
            await self._send(scope, receive, send)
        finally:
            open_streams.release()

    async def _send(self, scope: Scope, receive: Receive, send: Send) -> None:
        limiter: anyio.CapacityLimiter = scope["app"].state.download_streams
        try:
            stream = await anyio.to_thread.run_sync(self._open, limiter=limiter)
        except OSError as error:
            await _not_found(error, self._gone)(scope, receive, send)
            return
        read = functools.partial(stream.read, STREAM_CHUNK_BYTES)
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            async with anyio.create_task_group() as group:

                async def body() -> None:
                    while chunk := await anyio.to_thread.run_sync(read, limiter=limiter):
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

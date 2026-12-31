"""Tests for the downloads of the served ontology (U-37, `browl.download`)."""

import base64
import contextlib
import dataclasses
import errno
import fcntl
import gzip
import hashlib
import logging
import os
import shutil
import tempfile
import threading
import tracemalloc
import zlib
from collections.abc import Callable, Iterator, MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import anyio
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from rdflib import Graph
from rdflib.compare import isomorphic

import browl.download
from browl.compressed import GZIP_WBITS, Gunzip, plain_path
from browl.download import (
    CACHE_DIR,
    CONVERSION_RETRY_AFTER_S,
    SANDBOXED,
    Download,
    DownloadVersion,
    _Compressor,
    _write_copy,
    accepts_gzip,
    download_name,
    kept_hashes,
)
from browl.enums import FileSyntax, JobStage, Reasoner
from browl.jobs import JOB_LOCK, STATE_DB, JobContext, JobLock, JobState, JobStore, ServedLoad, StageFunction
from browl.jobtypes import ImportResult, StageError
from browl.pages import RETRY_AFTER_S
from browl.process import Completed
from browl.rdf_formats import FORMAT_SPECS, RdfFormat
from tests.helpers import (
    AUTH_ON,
    WAIT_S,
    TestClient,
    derived_stage,
    make_app,
    parsed_rdf,
    served_load,
    until_sync,
    with_served,
)

pytestmark = pytest.mark.usefixtures("data_dir")

IRI = "http://example.org/uberon.owl"
"""The ontology's IRI: its home page is at `PAGE`, and its downloads are named `uberon`."""

PAGE = "/uberon.owl"

DOWNLOAD = "/_browl/download"

TURTLE = b"@prefix ex: <http://example.org/> .\nex:A a <http://www.w3.org/2002/07/owl#Class> .\n" * 50
RDF_XML = b'<?xml version="1.0"?>\n<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/>\n'
OFN = b"Ontology(<http://example.org/uberon.owl>)\n"
REASONED = b"@prefix ex: <http://example.org/> .\nex:A a ex:Reasoned .\n"

IDENTITY = {"Accept-Encoding": "identity"}
"""Headers that ask for a version's plain form as it is: the test client otherwise accepts gzip, as browsers do."""

GZIP = {"Accept-Encoding": "gzip"}


def sha(data: bytes) -> str:
    """Return the SHA-256 of some bytes, in hex."""
    return hashlib.sha256(data).hexdigest()


def tag(data: bytes, suffix: str = "") -> str:
    """Return the `ETag` of a download made from these bytes: their SHA-256, quoted, with any suffix (`+gzip`)."""
    return f'"{sha(data)}{suffix}"'


def files_stage(files: dict[str, bytes], iri: str = IRI, hashed: bool = True) -> StageFunction:
    """Return a pre-caching stage that puts these files in the job's uploads directory, then builds its database.

    If `hashed`, it records their SHA-256, as the load's stages do (a gzipped one's decompressed content's too), and
    whether a gzipped one is a single gzip member; else none, as a load before they were recorded.
    """
    build = derived_stage([], iri, title="Uberon")

    async def stage(context: Any) -> None:
        directory = context.settings.data_dir / "uploads" / str(context.generation)
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (directory / name).write_bytes(content)
            if hashed:
                context.sha256[name] = sha(content)
                if name.endswith(".gz"):
                    context.sha256[plain_path(Path(name)).name] = sha(gzip.decompress(content))
                    gunzip = Gunzip(1 << 30)
                    gunzip.feed(content)
                    context.single_gzip_member = gunzip.single_member
        await build(context)

    return stage


@contextlib.contextmanager
def serving(
    files: dict[str, bytes],
    reasoner: Reasoner = Reasoner.NONE,
    iri: str = IRI,
    app: FastAPI | None = None,
    hashed: bool = True,
) -> Iterator[TestClient]:
    """Yield a client of an app that serves an ontology whose load ran this reasoner and kept these files.

    If `hashed`, the load recorded their hashes (`files_stage`).
    """
    app = app or make_app()
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, files_stage(files, iri, hashed))
        client.call(app.state.jobs.start, reasoner)
        client.call(app.state.jobs.wait)
        yield client


def uploads(client: TestClient) -> Path:
    """Return the ready generation's uploads directory."""
    state: JobState = client.app.state.jobs.state
    return client.app.state.settings.data_dir / "uploads" / str(state.ready_generation)


def downloads(client: TestClient) -> list[dict[str, Any]]:
    """Return the API's `ontology` route's downloads."""
    response = client.get("/_browl/api/v1/ontology")
    assert response.status_code == 200
    return response.json()["downloads"]


def raw(client: TestClient, path: str, headers: dict[str, str] | None = None) -> tuple[Any, bytes]:
    """Return a GET's response and its body as sent, without undoing a `Content-Encoding`."""
    with client.stream("GET", path, headers=headers) as response:
        return response, b"".join(response.iter_raw())


def squeezed(text: str) -> str:
    """Return text with each run of whitespace made one space, so a page's checks don't depend on its indentation."""
    return " ".join(text.split())


def check_validators(response: Any, etag: str) -> None:
    """Check a download's `ETag`, `Last-Modified` (the load's start) and `Cache-Control`."""
    assert response.headers["etag"] == etag
    assert response.headers["last-modified"] == "Tue, 17 Nov 2026 00:00:00 GMT"
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize(
    ("iri", "syntax", "version", "name"),
    [
        ("http://purl.obolibrary.org/obo/uberon.owl", FileSyntax.RDF_XML, DownloadVersion.UPLOADED, "uberon.owl"),
        ("http://purl.obolibrary.org/obo/uberon.owl", FileSyntax.TURTLE, DownloadVersion.UPLOADED, "uberon.ttl"),
        (
            "http://purl.obolibrary.org/obo/uberon.owl",
            FileSyntax.TURTLE,
            DownloadVersion.REASONED,
            "uberon-reasoned.ttl",
        ),
        ("http://purl.obolibrary.org/obo/uberon.owl", FileSyntax.TURTLE, DownloadVersion.UPLOADED_TURTLE, "uberon.ttl"),
        ("http://example.org/pizza.RDF", FileSyntax.RDF_XML, DownloadVersion.UPLOADED, "pizza.RDF"),
        ("http://example.org/go.owl.gz", FileSyntax.RDF_XML, DownloadVersion.UPLOADED, "go.owl"),
        ("http://example.org/onto#", FileSyntax.OFN, DownloadVersion.UPLOADED, "onto.ofn"),
        ("http://example.org/onto/", FileSyntax.TURTLE, DownloadVersion.UPLOADED, "onto.ttl"),
        ("http://example.org/v1.2", FileSyntax.TURTLE, DownloadVersion.UPLOADED, "v1.2.ttl"),
        ("http://example.org/", FileSyntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
        ("http://example.org/.owl", FileSyntax.RDF_XML, DownloadVersion.UPLOADED, "ontology.rdf"),
        ("http://example.org/a%20b.owl", FileSyntax.RDF_XML, DownloadVersion.UPLOADED, "ontology.rdf"),
        ('http://example.org/a"b', FileSyntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
        ("http://example.org/" + "a" * 101, FileSyntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
        ("http://example.org/ü.owl", FileSyntax.RDF_XML, DownloadVersion.UPLOADED, "ontology.rdf"),
        # A valid IRI whose host `urllib.parse.urlsplit` refuses.
        ("http://example.org\u2100/x.owl", FileSyntax.TURTLE, DownloadVersion.UPLOADED, "x.ttl"),
        ("urn:uuid:1234", FileSyntax.TURTLE, DownloadVersion.REASONED, "ontology-reasoned.ttl"),
        (None, FileSyntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
    ],
)
def test_download_name(iri: str | None, syntax: FileSyntax, version: DownloadVersion, name: str) -> None:
    """Check that a download is named from the IRI's last path segment, if it's a plain file name, else `ontology`."""
    assert download_name(iri, syntax, version) == name


@pytest.mark.parametrize(
    ("header", "accepted"),
    [
        (None, False),
        ("", False),
        ("identity", False),
        ("*", False),
        ("gzip", True),
        ("GZIP", True),
        ("x-gzip", True),
        ("deflate, gzip;q=0.5, br", True),
        ("gzip;q=0", False),
        ("gzip; q=0.000", False),
        ("gzip;q=nonsense", False),
        ("gzipped", False),
        ("x-gzip;q=0, gzip", False),  # the first that names gzip decides
        ("gzip, x-gzip;q=0", True),
        ("gzip;q=0, gzip", False),
    ],
)
def test_accepts_gzip(header: str | None, accepted: bool) -> None:
    """Check that `Accept-Encoding` accepts gzip only if it names it with a quality above 0."""
    assert accepts_gzip(header) is accepted


DOWNLOAD_FIELDS: dict[str, Any] = {
    "version": DownloadVersion.UPLOADED,
    "served": True,
    "href": "/_browl/download/uploaded",
    "gzip_href": "/_browl/download/uploaded.gz",
    "name": "o.ttl",
    "syntax": "Turtle",
    "media_type": "text/turtle",
    "gzipped": False,
    "size": 1,
    "sha256": "0" * 64,
    "gzip_sha256": None,
}
"""A valid `Download`'s fields."""


@pytest.mark.parametrize(
    "bad",
    [
        {"size": -1},
        {"sha256": "A" * 64},
        {"sha256": "0" * 63},
        {"gzip_sha256": "x"},
        {"version": "latest"},
        {"unknown": 1},
    ],
)
def test_download_refuses_bad_values(bad: dict[str, Any]) -> None:
    """Check that a `Download` refuses what its schema doesn't allow: a negative size, a hash not in lowercase hex."""
    assert Download(**DOWNLOAD_FIELDS).size == 1
    with pytest.raises(ValidationError):
        Download(**DOWNLOAD_FIELDS | bad)


def test_upload_served(caplog: pytest.LogCaptureFixture) -> None:
    """Check that without a reasoner, the upload is served, byte for byte, with its headers, and offered alone."""
    with serving({"ontology.rdf": RDF_XML}) as client:
        for path in ("served", "uploaded"):
            response = client.get(f"{DOWNLOAD}/{path}", headers=IDENTITY)
            assert response.status_code == 200
            assert response.content == RDF_XML
            assert response.headers["content-type"] == "application/rdf+xml"
            assert response.headers["content-disposition"] == 'attachment; filename="uberon.owl"'
            assert response.headers["content-length"] == str(len(RDF_XML))
            assert response.headers["accept-ranges"] == "bytes"
            assert "Accept-Encoding" in response.headers["vary"]
            assert "content-encoding" not in response.headers
            assert response.headers["content-security-policy"] == SANDBOXED  # not the pages' policy
            check_validators(response, tag(RDF_XML))
        assert downloads(client) == [
            {
                "version": "uploaded",
                "served": True,
                "href": f"{DOWNLOAD}/served",
                "gzip_href": f"{DOWNLOAD}/served.gz",
                "name": "uberon.owl",
                "syntax": "RDF/XML",
                "media_type": "application/rdf+xml",
                "gzipped": False,
                "size": len(RDF_XML),
                "sha256": sha(RDF_XML),
                "gzip_sha256": None,
            }
        ]
        text = squeezed(client.get(PAGE).text)
    assert (
        f'<dt>Download</dt> <dd><span class="item-name"><a href="{DOWNLOAD}/served">uberon.owl</a>:</span> RDF/XML, '
        in text
    )
    assert f'<span title="{len(RDF_XML)} bytes">{len(RDF_XML)} Bytes</span> <details class="digest">' in text
    summary = '<summary>SHA-256<span class="visually-hidden"> of uberon.owl</span></summary>'
    assert f"{summary} <code>{sha(RDF_XML)}</code> </details></dd>" in text
    assert "as uploaded" not in text
    assert "Without its imports" not in text


@pytest.mark.parametrize(
    ("version", "detail"),
    [
        ("reasoned", "This load ran no reasoner, so there's no reasoned ontology."),
        ("uploaded-turtle", "Only an OWL Functional Syntax upload is converted to Turtle, and this one is Turtle."),
    ],
)
@pytest.mark.parametrize("gzipped", [False, True])
def test_version_absent(version: str, detail: str, gzipped: bool) -> None:
    """Check that a version that doesn't exist for the load is 404, saying why; to `HEAD` too."""
    with serving({"ontology.ttl": TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/{version}{'.gz' if gzipped else ''}")
        head = client.head(f"{DOWNLOAD}/{version}{'.gz' if gzipped else ''}")
    assert response.status_code == head.status_code == 404
    assert response.json() == {"detail": detail}
    assert head.content == b""


def test_reasoned_served() -> None:
    """Check that with a reasoner, the reasoned ontology is served, and the upload offered too."""
    files = {"ontology.rdf": RDF_XML, "reasoned.ttl": REASONED}
    with serving(files, Reasoner.HERMIT) as client:
        for path in ("served", "reasoned"):
            response = client.get(f"{DOWNLOAD}/{path}", headers=IDENTITY)
            assert response.content == REASONED
            assert response.headers["content-type"] == "text/turtle; charset=utf-8"
            assert response.headers["content-disposition"] == 'attachment; filename="uberon-reasoned.ttl"'
            check_validators(response, tag(REASONED))
        assert client.get(f"{DOWNLOAD}/uploaded", headers=IDENTITY).content == RDF_XML
        assert [(each["version"], each["served"], each["href"], each["name"]) for each in downloads(client)] == [
            ("reasoned", True, f"{DOWNLOAD}/served", "uberon-reasoned.ttl"),
            ("uploaded", False, f"{DOWNLOAD}/uploaded", "uberon.owl"),
        ]
        text = client.get(PAGE).text
    reasoned = text.index(f'<a href="{DOWNLOAD}/served">uberon-reasoned.ttl</a>:</span> Turtle, reasoned with HermiT,')
    uploaded = text.index(f'<a href="{DOWNLOAD}/uploaded">uberon.owl</a>:</span> RDF/XML, as uploaded,')
    assert reasoned < uploaded


def test_ofn_upload() -> None:
    """Check that an OFN upload is served as uploaded, and its Turtle offered as the uploaded-turtle version."""
    with serving({"ontology.ofn": OFN, "converted.ttl": TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
        assert response.content == OFN
        assert response.headers["content-type"] == "text/owl-functional; charset=utf-8"
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.ofn"'
        response = client.get(f"{DOWNLOAD}/uploaded-turtle", headers=IDENTITY)
        assert response.content == TURTLE
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.ttl"'
        check_validators(response, tag(TURTLE))
        assert client.get(f"{DOWNLOAD}/reasoned").status_code == 404
        assert [(each["version"], each["served"], each["href"]) for each in downloads(client)] == [
            ("uploaded", True, f"{DOWNLOAD}/served"),
            ("uploaded-turtle", False, f"{DOWNLOAD}/uploaded-turtle"),
        ]
        text = client.get(PAGE).text
    label = "Turtle, as uploaded, converted from OWL Functional Syntax,"
    assert f'<a href="{DOWNLOAD}/uploaded-turtle">uberon.ttl</a>:</span> {label}' in text


def test_ofn_upload_reasoned() -> None:
    """Check that an OFN upload reasoned over offers all three versions, the reasoned one served."""
    files = {"ontology.ofn.gz": gzip.compress(OFN), "converted.ttl": TURTLE, "reasoned.ttl": REASONED}
    with serving(files, Reasoner.ELK) as client:
        assert [(each["version"], each["gzipped"]) for each in downloads(client)] == [
            ("reasoned", False),
            ("uploaded", True),
            ("uploaded-turtle", False),
        ]
        assert client.get(f"{DOWNLOAD}/uploaded", headers=IDENTITY).content == OFN
        assert client.get(f"{DOWNLOAD}/uploaded-turtle", headers=IDENTITY).content == TURTLE


def test_gzipped_upload() -> None:
    """Check a gzipped upload: as uploaded in its gzipped form, decompressed or with `Content-Encoding` in its plain."""
    stored = gzip.compress(TURTLE, mtime=0)
    with serving({"ontology.ttl.gz": stored}) as client:
        response, body = raw(client, f"{DOWNLOAD}/uploaded.gz")
        assert body == stored
        assert response.headers["content-type"] == "application/gzip"
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.ttl.gz"'
        assert response.headers["content-length"] == str(len(stored))
        assert "content-encoding" not in response.headers
        assert "Accept-Encoding" not in response.headers["vary"]  # only `Cookie`, as every response has
        check_validators(response, tag(stored))

        response, body = raw(client, f"{DOWNLOAD}/uploaded", GZIP)
        assert body == stored
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["content-type"] == "text/turtle; charset=utf-8"
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.ttl"'
        assert response.headers["content-length"] == str(len(stored))
        check_validators(response, tag(stored))  # the bytes sent, as the `.gz` form's

        response, body = raw(client, f"{DOWNLOAD}/uploaded", IDENTITY)
        assert body == TURTLE
        assert "content-encoding" not in response.headers
        assert "content-length" not in response.headers
        assert "accept-ranges" not in response.headers
        assert "Accept-Encoding" in response.headers["vary"]
        check_validators(response, tag(TURTLE))  # decompressed: the same as a plain upload of it

        assert [
            (each["name"], each["gzipped"], each["size"], each["sha256"], each["gzip_sha256"])
            for each in downloads(client)
        ] == [("uberon.ttl", True, len(stored), sha(TURTLE), sha(stored))]
        text = client.get(PAGE).text
    assert f'<a href="{DOWNLOAD}/served.gz">uberon.ttl.gz</a>:</span> Turtle, gzipped,' in text
    assert f"uberon.ttl.gz</span></summary> <code>{sha(stored)}</code>" in squeezed(text)  # the file it links to


def first_member(data: bytes) -> bytes:
    """Return what a gzip stream's first member decompresses to, as many HTTP clients decode `Content-Encoding`."""
    return zlib.decompressobj(GZIP_WBITS).decompress(data)


@pytest.mark.parametrize(
    "stored",
    [gzip.compress(TURTLE[:100], mtime=0) + gzip.compress(TURTLE[100:], mtime=0), gzip.compress(TURTLE) + bytes(64)],
    ids=["members", "padded"],
)
def test_gzipped_upload_recompressed(stored: bytes) -> None:
    """Check that a gzipped upload of several members, or padded, is recompressed for `Content-Encoding`, kept so.

    Many HTTP clients decode only a first member, so sent as stored, it would be cut short without an error. Its `.gz`
    form is still the file as uploaded.
    """
    with serving({"ontology.ttl.gz": stored}) as client:
        for _ in range(2):  # compressed as it's sent, then from the copy kept
            response, body = raw(client, f"{DOWNLOAD}/uploaded", GZIP)
            assert response.headers["content-encoding"] == "gzip"
            assert first_member(body) == TURTLE
            check_validators(response, tag(TURTLE, "+gzip"))
        assert (uploads(client) / CACHE_DIR / "ontology.ttl.gz").read_bytes() == body
        response, body = raw(client, f"{DOWNLOAD}/uploaded.gz")
    assert body == stored
    check_validators(response, tag(stored))


def test_plain_file_gzipped() -> None:
    """Check that a plain file's gzipped form is written beside it by its first request, then served from there.

    Each request so gets the copy, with its length and ranges.
    """
    with serving({"ontology.ttl": TURTLE}) as client:
        cache = uploads(client) / CACHE_DIR / "ontology.ttl.gz"
        first, streamed = raw(client, f"{DOWNLOAD}/served.gz")
        assert gzip.decompress(streamed) == TURTLE
        assert first.headers["content-length"] == str(len(streamed))
        assert first.headers["accept-ranges"] == "bytes"
        assert first.headers["content-type"] == "application/gzip"
        assert first.headers["content-disposition"] == 'attachment; filename="uberon.ttl.gz"'
        check_validators(first, tag(TURTLE, "+gzip"))
        assert cache.read_bytes() == streamed
        assert [path.name for path in cache.parent.iterdir()] == [cache.name]  # no temporary file left

        second, kept = raw(client, f"{DOWNLOAD}/uploaded.gz")
        assert kept == streamed
        assert second.headers["content-length"] == str(len(kept))
        assert second.headers["etag"] == first.headers["etag"]

        ranged = client.get(f"{DOWNLOAD}/uploaded.gz", headers={"Range": "bytes=0-9"})
        assert ranged.status_code == 206
        assert ranged.content == kept[:10]


def test_accept_encoding() -> None:
    """Check that a plain file's plain form is sent gzipped to a client that accepts it, with its own `ETag`."""
    with serving({"ontology.ttl": TURTLE}) as client:
        first, streamed = raw(client, f"{DOWNLOAD}/served", GZIP)
        second, kept = raw(client, f"{DOWNLOAD}/served", GZIP)
        identity = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
        gzipped = client.get(f"{DOWNLOAD}/served.gz")
        decoded = client.get(f"{DOWNLOAD}/served")  # the test client accepts gzip, and undoes it
    for response in (first, second):
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["content-type"] == "text/turtle; charset=utf-8"
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.ttl"'
        assert "Accept-Encoding" in response.headers["vary"]
        check_validators(response, tag(TURTLE, "+gzip"))
    assert first.headers["content-length"] == second.headers["content-length"] == str(len(kept))
    assert gzip.decompress(streamed) == TURTLE
    assert kept == streamed == gzipped.content
    assert decoded.content == TURTLE
    assert identity.headers["etag"] == tag(TURTLE)
    assert gzipped.headers["etag"] == first.headers["etag"]  # the same bytes, at another URL


@pytest.mark.parametrize(
    ("path", "headers", "length"),
    [
        ("served", IDENTITY, len(TURTLE)),
        ("served", GZIP, None),
        ("served.gz", {}, None),
    ],
)
def test_head(path: str, headers: dict[str, str], length: int | None) -> None:
    """Check that `HEAD` gets a GET's headers, without a body, and doesn't write a gzipped form.

    So until a GET writes it, `HEAD` of a plain file's gzipped form has no length.
    """
    with serving({"ontology.ttl": TURTLE}) as client:
        head = client.head(f"{DOWNLOAD}/{path}", headers=headers)
        assert not (uploads(client) / CACHE_DIR).exists()
        get, _ = raw(client, f"{DOWNLOAD}/{path}", headers)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers.get("content-length") == (None if length is None else str(length))
    for name in ("content-type", "content-disposition", "content-encoding", "etag", "last-modified", "vary"):
        assert head.headers.get(name) == get.headers.get(name), name


def test_head_gzipped_upload() -> None:
    """Check that `HEAD` of a gzipped upload's plain form, which is decompressed as it's sent, has no length."""
    with serving({"ontology.ttl.gz": gzip.compress(TURTLE)}) as client:
        head = client.head(f"{DOWNLOAD}/served", headers=IDENTITY)
    assert head.status_code == 200
    assert "content-length" not in head.headers
    assert head.headers["content-type"] == "text/turtle; charset=utf-8"


def test_ranges() -> None:
    """Check range requests, and `If-Range` with the `ETag`: the range if it matches, else the whole file."""
    with serving({"ontology.ttl": TURTLE}) as client:
        etag = client.head(f"{DOWNLOAD}/served", headers=IDENTITY).headers["etag"]
        ranged = client.get(f"{DOWNLOAD}/served", headers={**IDENTITY, "Range": "bytes=10-19", "If-Range": etag})
        stale = client.get(f"{DOWNLOAD}/served", headers={**IDENTITY, "Range": "bytes=10-19", "If-Range": '"0-0"'})
        gzipped = client.get(f"{DOWNLOAD}/served.gz", headers={"Range": "bytes=0-9"})
        copy = (uploads(client) / CACHE_DIR / "ontology.ttl.gz").read_bytes()
    assert ranged.status_code == 206
    assert ranged.content == TURTLE[10:20]
    assert ranged.headers["content-range"] == f"bytes 10-19/{len(TURTLE)}"
    assert stale.status_code == 200
    assert stale.content == TURTLE
    assert gzipped.status_code == 206  # the copy, written first
    assert gzipped.content == copy[:10]


def test_ranges_without_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a gzipped form compressed as it's sent, as without room for its copy, ignores a range: 200, whole."""
    monkeypatch.setattr(browl.download, "free_bytes", lambda path: 0)
    with serving({"ontology.ttl": TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/served.gz", headers={"Range": "bytes=0-9"})
    assert response.status_code == 200
    assert "content-length" not in response.headers
    assert gzip.decompress(response.content) == TURTLE


def test_files_gone() -> None:
    """Check that a version whose file is gone is 404, saying so, and isn't offered; the others still are."""
    with serving({"ontology.ttl": TURTLE}, Reasoner.ELK) as client:  # no reasoned.ttl
        for path in ("served", "reasoned", "reasoned.gz"):
            response = client.get(f"{DOWNLOAD}/{path}")
            assert response.status_code == 404
            assert response.json() == {"detail": "The reasoned version of this load is no longer on the server."}
        assert client.get(f"{DOWNLOAD}/uploaded", headers=IDENTITY).content == TURTLE
        assert [each["version"] for each in downloads(client)] == ["uploaded"]
        (uploads(client) / "ontology.ttl").unlink()
        response = client.get(f"{DOWNLOAD}/uploaded")
        assert response.status_code == 404
        assert response.json() == {"detail": "The uploaded version of this load is no longer on the server."}
        assert downloads(client) == []
        assert "<dt>Download</dt>" not in client.get(PAGE).text


def test_uploaded_turtle_gone() -> None:
    """Check that an OFN upload's Turtle, if it's gone, is 404."""
    with serving({"ontology.ofn": OFN}) as client:
        response = client.get(f"{DOWNLOAD}/uploaded-turtle")
    assert response.status_code == 404
    assert response.json() == {"detail": "The uploaded-turtle version of this load is no longer on the server."}


def test_symlink_not_followed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a symlink off the jobs volume, as the sandbox could plant, isn't served, and is logged."""
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"secret")
    with serving({"ontology.ttl": TURTLE}, Reasoner.ELK) as client:
        directory = uploads(client)
        (directory / "reasoned.ttl").symlink_to(secret)
        (directory / CACHE_DIR).mkdir()
        (directory / CACHE_DIR / "ontology.ttl.gz").symlink_to(secret)
        with caplog.at_level(logging.WARNING, logger="browl.download"):
            assert client.get(f"{DOWNLOAD}/reasoned").status_code == 404
        gzipped = client.get(f"{DOWNLOAD}/uploaded.gz")
    assert gzip.decompress(gzipped.content) == TURTLE  # compressed afresh, not the symlink's target
    assert [record.getMessage() for record in caplog.records] == [
        f"Not serving {directory / 'reasoned.ttl'}, which isn't a regular file on the jobs volume"
    ]


def test_no_room_for_gzipped_form(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a gzipped form isn't written if the jobs volume is short of space, but is still sent."""
    monkeypatch.setattr(browl.download, "free_bytes", lambda path: 0)
    with serving({"ontology.ttl": TURTLE}) as client:
        with caplog.at_level(logging.WARNING, logger="browl.download"):
            response = client.get(f"{DOWNLOAD}/served.gz")
        directory = uploads(client) / CACHE_DIR
    assert gzip.decompress(response.content) == TURTLE
    assert list(directory.iterdir()) == []
    assert [record.getMessage() for record in caplog.records] == [
        f"Not keeping {directory / 'ontology.ttl.gz'}: the jobs volume is short of space"
    ]


def test_failed_write(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a failed write of a gzipped form, e.g. a full disk, gives up the copy, not the response."""
    temporary = tempfile.NamedTemporaryFile

    def full(**kwargs: Any) -> Any:
        file = temporary(**kwargs)
        monkeypatch.setattr(file, "write", disk_full)
        return file

    monkeypatch.setattr(browl.download.tempfile, "NamedTemporaryFile", full)
    with serving({"ontology.ttl": TURTLE}) as client:
        with caplog.at_level(logging.ERROR, logger="browl.download"):
            response = client.get(f"{DOWNLOAD}/served.gz")
        directory = uploads(client) / CACHE_DIR
    assert gzip.decompress(response.content) == TURTLE
    assert list(directory.iterdir()) == []  # nor its temporary file
    assert [record.getMessage() for record in caplog.records] == [f"Couldn't write {directory / 'ontology.ttl.gz'}"]


def disk_full(*args: Any, **kwargs: Any) -> Any:
    """Fail, as a write to a full disk does."""
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize("path", ["other", "other.gz", "upload", "converted", "upload.gz", "SERVED"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_unknown_version(path: str, method: str) -> None:
    """Check that a version that isn't one, such as an old name, is 404, saying which there are."""
    with serving({"ontology.ttl": TURTLE}) as client:
        response = client.request(method, f"{DOWNLOAD}/{path}")
        assert response.status_code == 404
        if method == "GET":
            detail = "There's no such version; the versions are served, uploaded, uploaded-turtle, reasoned."
            assert response.json() == {"detail": detail}
        assert client.get(f"{DOWNLOAD}/").status_code == 404


def test_loading(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Check that with none served, a download gets "loading" while a load runs (U-16), else "not available"."""
    with serving({"ontology.ttl": TURTLE}) as client:
        state: JobState = client.app.state.jobs.state
        running = dataclasses.replace(state, finished_at=None, served=None)

        async def current() -> JobState:
            return running

        monkeypatch.setattr(client.app.state.jobs, "current", current)
        response = client.get(f"{DOWNLOAD}/served")
        assert response.status_code == 503
        assert response.headers["retry-after"]
        assert "text/html" in response.headers["content-type"]
    (tmp_path / "empty").mkdir()
    with TestClient(make_app(settings={"DATA_DIR": str(tmp_path / "empty")})) as client:
        response = client.get(f"{DOWNLOAD}/served")
    assert response.status_code == 503
    assert "retry-after" not in response.headers


async def _send_get(
    app: FastAPI, path: str, headers: dict[str, str], disconnect: bool = False
) -> tuple[int, dict[str, str], int]:
    """Send a GET straight to the app, as an ASGI server would, and return its status, headers and body's length.

    The body's chunks are counted and dropped, so the test holds none of it. With `disconnect`, the client disconnects
    once the first chunk arrives.
    """
    requested = False
    start: dict[str, Any] = {}
    length = 0
    started = anyio.Event()
    done = anyio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await (started if disconnect else done).wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        nonlocal length
        if message["type"] == "http.response.start":
            start.update(message)
        else:
            length += len(message.get("body", b""))
            if length:
                started.set()
            if not message.get("more_body", False):
                done.set()

    path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query.encode(),
        "headers": [
            (b"host", b"example.org"),
            *((name.lower().encode(), value.encode()) for name, value in headers.items()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("example.org", 80),
        "extensions": {},
    }
    await app(scope, receive, send)
    return start["status"], {name.decode(): value.decode() for name, value in start["headers"]}, length


LARGE_BYTES = 128 << 20
"""A large file's size: many times what streaming it may hold in memory (`MAX_HELD_BYTES`)."""

MAX_HELD_BYTES = 16 << 20
"""The most memory a large file's download may use at once, compressed as it's sent or not."""

CHUNK = 1 << 20
"""How much of a large gzipped file is written at a time."""


@pytest.mark.parametrize(
    ("name", "path", "headers", "room"),
    [
        ("ontology.ttl", "served", IDENTITY, True),
        ("ontology.ttl", "served", GZIP, True),
        ("ontology.ttl", "served.gz", {}, True),
        ("ontology.ttl", "served.gz", {}, False),
        ("ontology.ttl.gz", "served", IDENTITY, True),
    ],
    ids=["plain", "content-encoding", "copy", "compressed", "decompressed"],
)
def test_large_file_streamed(
    monkeypatch: pytest.MonkeyPatch, name: str, path: str, headers: dict[str, str], room: bool
) -> None:
    """Check that a large file is sent holding little of it: as it is, as its copy, or (de)compressed as it's sent."""
    if not room:
        monkeypatch.setattr(browl.download, "free_bytes", lambda path: 0)
    with serving({name: gzip.compress(b"") if name.endswith(".gz") else b""}) as client:
        if name.endswith(".gz"):
            with gzip.open(uploads(client) / name, "wb") as file:
                for _ in range(LARGE_BYTES // CHUNK):
                    file.write(bytes(CHUNK))
        else:
            with (uploads(client) / name).open("wb") as file:
                file.truncate(LARGE_BYTES)  # sparse: it takes no space
        tracemalloc.start()
        try:
            status, response_headers, length = client.call(_send_get, client.app, f"{DOWNLOAD}/{path}", headers)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert status == 200
    assert peak < MAX_HELD_BYTES
    if headers == IDENTITY:
        assert length == LARGE_BYTES
        assert response_headers.get("content-length") == (None if name.endswith(".gz") else str(LARGE_BYTES))
    else:
        assert 0 < length < LARGE_BYTES // 100  # zeros compress well


def test_disconnect_stops_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a client disconnecting from a stream stops it, freeing its place (`MAX_DOWNLOAD_STREAMS`)."""
    monkeypatch.setattr(browl.download, "free_bytes", lambda path: 0)
    monkeypatch.setattr(browl.download, "STREAM_CHUNK_BYTES", 16)
    random = os.urandom(1 << 20)  # doesn't compress, so its output comes in many chunks
    with serving({"ontology.ttl": random}) as client:
        status, _, length = client.call(_send_get, client.app, f"{DOWNLOAD}/served.gz", {}, True)
        directory = uploads(client) / CACHE_DIR
        assert client.app.state.open_streams.borrowed_tokens == 0
    assert status == 200
    assert 0 < length < len(random)
    assert list(directory.iterdir()) == []


def test_copy_written_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a plain file's gzipped copy is written whole before it's sent (C1).

    So a client that stops reading leaves it in place for later requests, and holds up none of them.
    """
    monkeypatch.setattr(browl.download, "STREAM_CHUNK_BYTES", 16)
    random = os.urandom(1 << 20)
    with serving({"ontology.ttl": random}) as client:
        status, _, length = client.call(_send_get, client.app, f"{DOWNLOAD}/served.gz", {}, True)
        cache = uploads(client) / CACHE_DIR / "ontology.ttl.gz"
        assert gzip.decompress(cache.read_bytes()) == random
        assert [path.name for path in cache.parent.iterdir()] == [cache.name]
        response = client.get(f"{DOWNLOAD}/served.gz")
    assert status == 200
    assert length > 0
    assert response.headers["content-length"] == str(cache.stat().st_size)


# Hashes, `ETag`s and 304 Not Modified

GZIPPED_TURTLE = gzip.compress(TURTLE, mtime=0)
"""A gzipped upload's bytes."""

REPRESENTATIONS = [
    # (files, path, request headers, the bytes the `ETag` is the hash of, its suffix)
    ({"ontology.ttl": TURTLE}, "served", IDENTITY, TURTLE, ""),
    ({"ontology.ttl": TURTLE}, "uploaded", GZIP, TURTLE, "+gzip"),
    ({"ontology.ttl": TURTLE}, "uploaded.gz", {}, TURTLE, "+gzip"),
    ({"ontology.ttl.gz": GZIPPED_TURTLE}, "uploaded", IDENTITY, TURTLE, ""),
    ({"ontology.ttl.gz": GZIPPED_TURTLE}, "uploaded", GZIP, GZIPPED_TURTLE, ""),
    ({"ontology.ttl.gz": GZIPPED_TURTLE}, "served.gz", {}, GZIPPED_TURTLE, ""),
    ({"ontology.ofn": OFN, "converted.ttl": TURTLE}, "uploaded-turtle", IDENTITY, TURTLE, ""),
    ({"ontology.ofn": OFN, "converted.ttl": TURTLE}, "uploaded-turtle", GZIP, TURTLE, "+gzip"),
    ({"ontology.ofn": OFN, "converted.ttl": TURTLE}, "uploaded-turtle.gz", {}, TURTLE, "+gzip"),
    ({"ontology.ttl": TURTLE, "reasoned.ttl": REASONED}, "reasoned", IDENTITY, REASONED, ""),
    ({"ontology.ttl": TURTLE, "reasoned.ttl": REASONED}, "reasoned", GZIP, REASONED, "+gzip"),
    ({"ontology.ttl": TURTLE, "reasoned.ttl": REASONED}, "reasoned.gz", {}, REASONED, "+gzip"),
]
"""Each version and form, as a load kept it, and the `ETag` it has."""


@pytest.mark.parametrize(("files", "path", "headers", "hashed", "suffix"), REPRESENTATIONS)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_not_modified(
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, bytes],
    path: str,
    headers: dict[str, str],
    hashed: bytes,
    suffix: str,
    method: str,
) -> None:
    """Check that each version and form has the `ETag` of its bytes, and that a match gets 304, a mismatch 200.

    A 304 has no body and repeats the 200's validators, caching and `Vary`; it opens no file and compresses nothing.
    """
    etag = tag(hashed, suffix)
    reasoner = Reasoner.ELK if "reasoned.ttl" in files else Reasoner.NONE
    with serving(files, reasoner) as client:
        full = client.request(method, f"{DOWNLOAD}/{path}", headers=headers)
        assert full.status_code == 200
        check_validators(full, etag)
        if not suffix:  # bytes as the file has them, or a gzipped upload decompressed
            digest = base64.b64encode(hashlib.sha256(hashed).digest()).decode()
            assert full.headers["repr-digest"] == f"sha-256=:{digest}:"
        else:
            assert "repr-digest" not in full.headers

        def refused(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("a 304 opened the file")

        cache = uploads(client) / CACHE_DIR
        kept = sorted(cache.iterdir()) if cache.exists() else None
        with monkeypatch.context() as patched:
            patched.setattr(browl.download, "FileResponse", refused)
            patched.setattr(browl.download, "open_file", refused)
            patched.setattr(browl.download, "_copy", refused)
            response = client.request(method, f"{DOWNLOAD}/{path}", headers={**headers, "If-None-Match": etag})
        assert (sorted(cache.iterdir()) if cache.exists() else None) == kept
        mismatch = client.request(method, f"{DOWNLOAD}/{path}", headers={**headers, "If-None-Match": '"other"'})
    assert response.status_code == 304
    assert response.content == b""
    assert "content-length" not in response.headers
    assert "content-encoding" not in response.headers
    for name in ("etag", "last-modified", "cache-control", "vary"):
        assert response.headers[name] == full.headers[name], name
    assert mismatch.status_code == 200
    assert mismatch.headers["etag"] == etag


def test_each_form_has_its_own_etag() -> None:
    """Check that the forms of a version, and each version, have distinct `ETag`s, but the same bytes the same."""
    files = {"ontology.ofn.gz": gzip.compress(OFN, mtime=0), "converted.ttl": TURTLE, "reasoned.ttl": REASONED}
    with serving(files, Reasoner.ELK) as client:
        tags = {
            (path, encoding): client.head(f"{DOWNLOAD}/{path}", headers={"Accept-Encoding": encoding}).headers["etag"]
            for path in ("uploaded", "uploaded.gz", "uploaded-turtle", "uploaded-turtle.gz", "reasoned", "reasoned.gz")
            for encoding in ("identity", "gzip")
        }
        served = client.head(f"{DOWNLOAD}/served", headers=IDENTITY).headers["etag"]
    assert served == tags["reasoned", "identity"]
    plain = {path: tags[path, "identity"] for path in ("uploaded", "uploaded-turtle", "reasoned")}
    gzipped = {path: tags[path, "gzip"] for path in ("uploaded", "uploaded-turtle", "reasoned")}
    assert len(set(plain.values()) | set(gzipped.values())) == 6
    for path in ("uploaded", "uploaded-turtle", "reasoned"):  # the `.gz` form is the bytes the plain form sends gzipped
        assert tags[f"{path}.gz", "identity"] == tags[f"{path}.gz", "gzip"] == gzipped[path]


@pytest.mark.parametrize(
    ("condition", "modified"),
    [
        ({"If-None-Match": "*"}, False),
        ({"If-None-Match": f'"other", {tag(TURTLE)}'}, False),
        ({"If-None-Match": f'"other",{tag(TURTLE)} , "more"'}, False),
        ({"If-None-Match": f"W/{tag(TURTLE)}"}, False),  # compared weakly
        ({"If-None-Match": f'W/"other", W/{tag(TURTLE)}'}, False),
        ({"If-None-Match": tag(TURTLE, "+gzip")}, True),  # another form's
        ({"If-None-Match": f'"{sha(TURTLE)}"x'}, True),
        ({"If-None-Match": sha(TURTLE)}, True),  # unquoted
        ({"If-None-Match": ""}, True),
        ({"If-None-Match": '""'}, True),  # an empty tag
        ({"If-Modified-Since": "Tue, 17 Nov 2026 00:00:00 GMT"}, False),
        ({"If-Modified-Since": "Wed, 18 Nov 2026 00:00:00 GMT"}, False),
        ({"If-Modified-Since": "Mon, 16 Nov 2026 23:59:59 GMT"}, True),
        ({"If-Modified-Since": "nonsense"}, True),
        ({"If-None-Match": '"other"', "If-Modified-Since": "Wed, 18 Nov 2026 00:00:00 GMT"}, True),  # takes precedence
        ({"If-None-Match": tag(TURTLE), "If-Modified-Since": "Mon, 16 Nov 2026 00:00:00 GMT"}, False),
    ],
)
def test_conditions(condition: dict[str, str], modified: bool) -> None:
    """Check `If-None-Match`, with `*`, lists and weak tags, and `If-Modified-Since`, which it takes precedence over."""
    with serving({"ontology.ttl": TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/served", headers={**IDENTITY, **condition})
    assert response.status_code == (200 if modified else 304)


def test_if_none_match_lines() -> None:
    """Check that several `If-None-Match` lines are one list."""
    with serving({"ontology.ttl": TURTLE}) as client:
        headers = [("Accept-Encoding", "identity"), ("If-None-Match", '"other"'), ("If-None-Match", tag(TURTLE))]
        response = client.get(f"{DOWNLOAD}/served", headers=headers)
    assert response.status_code == 304


def test_same_bytes_reloaded() -> None:
    """Check that a new load keeping the same bytes keeps their `ETag`s, so a client's copy is still current: 304."""
    files = {"ontology.ttl.gz": GZIPPED_TURTLE}
    with serving(files) as client:
        paths = [("served", IDENTITY), ("served", GZIP), ("served.gz", {})]
        before = [client.head(f"{DOWNLOAD}/{path}", headers=headers).headers["etag"] for path, headers in paths]
        client.call(client.app.state.jobs.start, Reasoner.NONE)
        client.call(client.app.state.jobs.wait)
        assert client.app.state.jobs.state.ready_generation == 2
        for (path, headers), etag in zip(paths, before, strict=True):
            response = client.get(f"{DOWNLOAD}/{path}", headers={**headers, "If-None-Match": etag})
            assert response.status_code == 304
            assert response.headers["etag"] == etag


def test_published_hashes() -> None:
    """Check that each hash the API publishes is the SHA-256 of the bytes its link downloads, decoded."""
    files = {"ontology.ofn.gz": gzip.compress(OFN, mtime=0), "converted.ttl": TURTLE, "reasoned.ttl": REASONED}
    with serving(files, Reasoner.HERMIT) as client:
        offered = downloads(client)
        for download in offered:
            for headers in (IDENTITY, GZIP):  # the client undoes `Content-Encoding`
                assert sha(client.get(download["href"], headers=headers).content) == download["sha256"]
            gzipped = raw(client, download["gzip_href"])[1]
            assert download["gzip_sha256"] == (sha(gzipped) if download["gzipped"] else None)
    assert [each["gzipped"] for each in offered] == [False, True, False]


def recorded(files: dict[str, bytes]) -> dict[str, str]:
    """Return the hashes a load that kept these files records (`files_stage`), a gzipped one's decompressed too."""
    hashes = {name: sha(content) for name, content in files.items()}
    hashes |= {
        plain_path(Path(name)).name: sha(gzip.decompress(content))
        for name, content in files.items()
        if name.endswith(".gz")
    }
    return hashes


@pytest.mark.parametrize(
    ("files", "reasoner", "served"),
    [
        ({"ontology.ttl": TURTLE}, Reasoner.NONE, TURTLE),
        ({"ontology.rdf.gz": gzip.compress(RDF_XML)}, Reasoner.NONE, RDF_XML),
        ({"ontology.ofn": OFN, "converted.ttl": TURTLE}, Reasoner.NONE, OFN),
        (
            {"ontology.ofn.gz": gzip.compress(OFN), "converted.ttl": TURTLE, "reasoned.ttl": REASONED},
            Reasoner.ELK,
            REASONED,
        ),
    ],
    ids=["turtle", "gzipped", "ofn", "reasoned"],
)
def test_restart_records_hashes(
    caplog: pytest.LogCaptureFixture, files: dict[str, bytes], reasoner: Reasoner, served: bytes
) -> None:
    """Check that a restart records the hashes of a load stored before they were, as the load would have, for downloads.

    Of a gzipped upload too whether it's one gzip member (C6), as `gzip.compress` writes it, so it's sent as stored.
    """
    with serving(files, reasoner, hashed=False) as client:
        assert client.app.state.jobs.state.served.sha256 == {}
    with caplog.at_level(logging.INFO, logger="browl.jobs"), TestClient(make_app()) as client:
        state: ServedLoad = client.app.state.jobs.state.served
        assert state.sha256 == recorded(files)
        assert state.single_gzip_member is any(name.endswith(".gz") for name in files)
        response = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
        assert response.content == served
        check_validators(response, tag(served))
        assert (
            response.headers["repr-digest"] == f"sha-256=:{base64.b64encode(hashlib.sha256(served).digest()).decode()}:"
        )
        offered = downloads(client)
        assert offered[0]["sha256"] == sha(served)
        assert {each["sha256"] for each in offered} <= set(recorded(files).values())
    names = ", ".join(sorted(recorded(files)))
    assert f"Recorded the SHA-256 of load job 1's {names}" in caplog.messages


def test_restart_records_hashes_of_files_left() -> None:
    """Check that a restart records the hashes of the load's files that are left; a missing one's download is 404."""
    with serving({"ontology.ttl": TURTLE, "reasoned.ttl": REASONED}, Reasoner.ELK, hashed=False) as client:
        (uploads(client) / "reasoned.ttl").unlink()
    with TestClient(make_app()) as client:
        assert client.app.state.jobs.state.served.sha256 == {"ontology.ttl": sha(TURTLE)}
        assert client.get(f"{DOWNLOAD}/served").status_code == 404
        assert client.get(f"{DOWNLOAD}/uploaded", headers=IDENTITY).headers["etag"] == tag(TURTLE)


def test_kept_hashes_unreadable(data_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a file that isn't a regular file, or can't be read whole, isn't hashed, and is logged."""
    directory = data_dir / "uploads" / "1"
    directory.mkdir(parents=True)
    (directory / "ontology.ttl.gz").write_bytes(GZIPPED_TURTLE[:-10])  # cut short
    (tmp_path / "secret.txt").write_bytes(b"secret")
    (directory / "reasoned.ttl").symlink_to(tmp_path / "secret.txt")
    with caplog.at_level(logging.WARNING, logger="browl.download"):
        assert kept_hashes(data_dir, dataclasses.replace(served_load(), reasoner=Reasoner.ELK)).sha256 == {}
    assert [record.getMessage() for record in caplog.records] == [
        f"Couldn't hash {directory / 'ontology.ttl.gz'}",
        f"Not hashing {directory / 'reasoned.ttl'}: reasoned.ttl is a symlink, not a regular file",
    ]


def test_restart_keeps_hashes() -> None:
    """Check that a restart leaves the hashes a load recorded, and records them only for one that recorded none."""
    with serving({"ontology.ttl": TURTLE}) as client:
        store = JobStore(client.app.state.settings.data_dir / STATE_DB)
        store.write(with_served(client.app.state.jobs.state, sha256={"ontology.ttl": sha(b"other")}))
    with TestClient(make_app()) as client:
        assert client.app.state.jobs.state.served.sha256 == {"ontology.ttl": sha(b"other")}
        store.write(with_served(client.app.state.jobs.state, sha256={}))
    with TestClient(make_app()) as client:
        assert client.app.state.jobs.state.served.sha256 == {"ontology.ttl": sha(TURTLE)}


def test_restart_records_missing_hash(caplog: pytest.LogCaptureFixture) -> None:
    """Check that a restart records a hash the served load lacks though it has others (S2), hashing only that file.

    As for a file that couldn't be read at the last start.
    """
    with serving({"ontology.ttl": TURTLE, "reasoned.ttl": REASONED}, Reasoner.ELK) as client:
        store = JobStore(client.app.state.settings.data_dir / STATE_DB)
        store.write(with_served(client.app.state.jobs.state, sha256={"ontology.ttl": sha(b"other")}))
    with caplog.at_level(logging.INFO, logger="browl.jobs"), TestClient(make_app()) as client:
        assert client.app.state.jobs.state.served.sha256 == {
            "ontology.ttl": sha(b"other"),
            "reasoned.ttl": sha(REASONED),
        }
        assert client.get(f"{DOWNLOAD}/served", headers=IDENTITY).headers["etag"] == tag(REASONED)
    assert "Recorded the SHA-256 of load job 1's reasoned.ttl" in caplog.messages


def test_restart_lock_held() -> None:
    """Check that a worker that can't take the job lock records no hashes; the next start that takes it does.

    Meanwhile its downloads are "loading", as while another worker records them.
    """
    with serving({"ontology.ttl": TURTLE}, hashed=False) as client:
        data_dir = client.app.state.settings.data_dir
    other = JobLock(data_dir / JOB_LOCK)
    assert other.acquire()
    try:
        with TestClient(make_app()) as client:
            assert client.app.state.jobs.state.served.sha256 == {}
            response = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
            assert response.status_code == 503
            assert "text/html" in response.headers["content-type"]
    finally:
        other.release()
    with TestClient(make_app()) as client:
        assert client.get(f"{DOWNLOAD}/served", headers=IDENTITY).headers["etag"] == tag(TURTLE)


@pytest.mark.parametrize("path", ["served", "served.gz"])
@pytest.mark.parametrize(
    "sha256",
    [{}, {"reasoned.ttl": sha(REASONED)}],
    ids=["unrecorded", "gap"],
)
def test_hashes_missing(monkeypatch: pytest.MonkeyPatch, path: str, sha256: dict[str, str]) -> None:
    """Check that a download is "loading" if the served load's record has no hash of its file (S2).

    The home page then offers the files without hashes. That happens for a moment while another server worker records
    a load's hashes at startup; or for good if a file couldn't be read then, until a start can.
    """
    with serving({"ontology.ttl": TURTLE}) as client:
        now = datetime.now(UTC)
        # The latest job's hashes, a later failed load's here, aren't the served load's.
        job = JobState(2, JobStage.LOADING, now, now, JobStage.LOADING, "x", sha256={"ontology.ttl": sha(b"x")})
        state = with_served(dataclasses.replace(job, served=client.app.state.jobs.state.served), sha256=sha256)

        async def current() -> JobState:
            return state

        monkeypatch.setattr(client.app.state.jobs, "current", current)
        response = client.get(f"{DOWNLOAD}/{path}", headers=IDENTITY)
        assert [(each["sha256"], each["gzip_sha256"]) for each in downloads(client)] == [(None, None)]
        assert "SHA-256" not in client.get(PAGE).text
    assert response.status_code == 503
    assert response.headers["retry-after"]
    assert "text/html" in response.headers["content-type"]
    assert "etag" not in response.headers


def test_ranges_with_hash_etag() -> None:
    """Check that `If-Range` with a hash `ETag` gets the range, of a plain file and of a gzipped upload's `.gz` form."""
    with serving({"ontology.ttl.gz": GZIPPED_TURTLE}) as client:
        ranged = client.get(f"{DOWNLOAD}/served.gz", headers={"Range": "bytes=0-9", "If-Range": tag(GZIPPED_TURTLE)})
        stale = client.get(f"{DOWNLOAD}/served.gz", headers={"Range": "bytes=0-9", "If-Range": tag(TURTLE)})
    assert ranged.status_code == 206
    assert ranged.content == GZIPPED_TURTLE[:10]
    assert ranged.headers["etag"] == tag(GZIPPED_TURTLE)
    assert stale.status_code == 200


def test_deterministic_gzip(tmp_path: Path) -> None:
    """Check that compressing a file always gives the same bytes: a header with no name and a time of 0."""
    source = tmp_path / "ontology.ttl"
    source.write_bytes(os.urandom(1 << 16) + TURTLE)

    def compress(size: int) -> bytes:
        stream = _Compressor(source)
        try:
            return b"".join(iter(lambda: stream.read(size), b""))
        finally:
            stream.close()

    first, second = compress(1000), compress(1 << 20)
    cache = tmp_path / CACHE_DIR / "ontology.ttl.gz"
    assert _write_copy(source, source.stat().st_size, cache) is not None
    assert first == second == cache.read_bytes()  # whatever the chunks, so a stream and the copy are the same bytes
    assert first[:4] == b"\x1f\x8b\x08\x00"  # gzip, deflate, no flags: no file name or comment
    assert first[4:8] == bytes(4)  # no modification time
    assert gzip.decompress(first) == source.read_bytes()


def test_gzipped_upload_found_first() -> None:
    """Check that a gzipped upload is served, not a plain copy beside it, as the reasoning stage may leave."""
    stale = b"@prefix ex: <http://example.org/> .\nex:Stale a ex:Copy .\n"
    with serving({"ontology.ttl": stale, "ontology.ttl.gz": GZIPPED_TURTLE}) as client:  # the upload's hashes last
        body = raw(client, f"{DOWNLOAD}/uploaded.gz")[1]
        plain = client.get(f"{DOWNLOAD}/uploaded", headers=IDENTITY).content
        offered = downloads(client)
    assert body == GZIPPED_TURTLE
    assert plain == TURTLE
    assert [(each["gzipped"], each["sha256"], each["gzip_sha256"]) for each in offered] == [
        (True, sha(TURTLE), sha(GZIPPED_TURTLE))
    ]


def test_imports_note() -> None:
    """Check that the note that a download is without its imports is shown next to the links, when there are some."""
    app = make_app()
    with TestClient(app) as client:
        stage = files_stage({"ontology.ttl": TURTLE})

        async def with_imports(context: Any) -> None:
            context.imports = [ImportResult("http://example.org/imported.owl", triples=3)]
            await stage(context)

        app.state.jobs.register(JobStage.PRE_CACHING, with_imports)
        client.call(app.state.jobs.start, Reasoner.NONE)
        client.call(app.state.jobs.wait)
        text = squeezed(client.get(PAGE).text)
    note = '<dd class="note">Without its imports, which it names, as the Imports panel lists them</dd>'
    assert f"</details></dd> {note} </dl>" in text


def test_new_bytes_reloaded() -> None:
    """Check that a new load with other bytes changes each form's `ETag`, so a client's old copy isn't current: 200.

    The job state then has only the new load's hashes.
    """
    paths = [("served", IDENTITY), ("served", GZIP), ("served.gz", {})]
    app = make_app()
    with serving({"ontology.ttl.gz": GZIPPED_TURTLE}, app=app) as client:
        before = [client.head(f"{DOWNLOAD}/{path}", headers=headers).headers["etag"] for path, headers in paths]
        app.state.jobs.register(JobStage.PRE_CACHING, files_stage({"ontology.ttl": REASONED}))
        client.call(app.state.jobs.start, Reasoner.NONE)
        client.call(app.state.jobs.wait)
        assert app.state.jobs.state.sha256 == {"ontology.ttl": sha(REASONED)}
        for (path, headers), etag in zip(paths, before, strict=True):
            response, body = raw(client, f"{DOWNLOAD}/{path}", {**headers, "If-None-Match": etag})
            assert response.status_code == 200
            assert response.headers["etag"] not in before
            assert (gzip.decompress(body) if path.endswith(".gz") or headers == GZIP else body) == REASONED


def test_concurrent_first_gzip_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that of two first requests for a gzipped form at once, one writes its copy, and the other waits for it.

    Both then send the copy.
    """
    write = browl.download._write_copy
    writing, release = threading.Event(), threading.Event()
    calls = []

    def held(*args: Any) -> Any:
        calls.append(args)
        writing.set()
        release.wait(WAIT_S)
        return write(*args)

    monkeypatch.setattr(browl.download, "_write_copy", held)
    with serving({"ontology.ttl": TURTLE}) as client:
        cache = uploads(client) / CACHE_DIR / "ontology.ttl.gz"
        first = client.start_task_soon(_send_get, client.app, f"{DOWNLOAD}/served.gz", {})
        until_sync(writing.is_set, "the first request to write the copy")
        second = client.start_task_soon(_send_get, client.app, f"{DOWNLOAD}/served.gz", {})
        until_sync(
            lambda: browl.download._writes[cache].done.statistics().tasks_waiting == 1, "the second request to wait"
        )
        release.set()
        results = [first.result(), second.result()]
        size = cache.stat().st_size
        assert browl.download._writes == {}
    assert len(calls) == 1
    assert [(status, headers["content-length"], length) for status, headers, length in results] == [
        (200, str(size), size)
    ] * 2


@pytest.mark.parametrize("step", ["start", "finish"])
def test_copy_not_kept(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str) -> None:
    """Check that a copy that can't be started, or put in place, is given up, leaving no file, but the response isn't.

    A later request can try again.
    """
    with serving({"ontology.ttl": TURTLE}) as client:
        directory = uploads(client) / CACHE_DIR
        with monkeypatch.context() as patched:
            if step == "start":
                patched.setattr(browl.download.tempfile, "NamedTemporaryFile", disk_full)
            else:
                patched.setattr(browl.download, "replace_durably", disk_full)
            with caplog.at_level(logging.ERROR, logger="browl.download"):
                response = client.get(f"{DOWNLOAD}/served.gz")
        assert gzip.decompress(response.content) == TURTLE
        assert list(directory.iterdir()) == []
        assert [record.getMessage() for record in caplog.records] == [f"Couldn't write {directory / 'ontology.ttl.gz'}"]
        client.get(f"{DOWNLOAD}/served.gz")
        assert [path.name for path in directory.iterdir()] == ["ontology.ttl.gz"]


@pytest.mark.parametrize(
    ("files", "path", "body"),
    [
        ({"ontology.ttl": TURTLE}, "served", lambda: gzip.compress(TURTLE, mtime=0)),  # from the copy kept
        ({"ontology.ttl.gz": GZIPPED_TURTLE}, "served", lambda: GZIPPED_TURTLE),  # the upload as stored
    ],
    ids=["copy", "upload"],
)
def test_ranges_with_content_encoding(files: dict[str, bytes], path: str, body: Any) -> None:
    """Check that a range of a body sent with `Content-Encoding: gzip` is of the gzipped bytes, once they're a file."""
    with serving(files) as client:
        whole, sent = raw(client, f"{DOWNLOAD}/{path}", GZIP)  # writes the copy of a plain file
        response, ranged = raw(client, f"{DOWNLOAD}/{path}", {**GZIP, "Range": "bytes=0-9"})
    assert response.status_code == 206
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["etag"] == whole.headers["etag"]
    assert ranged == sent[:10]
    assert gzip.decompress(sent) == TURTLE


@pytest.mark.parametrize("headers", [IDENTITY, GZIP], ids=["decompressed", "recompressed"])
def test_deleted_before_opened(monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]) -> None:
    """Check that a file deleted between being found and opened to stream, as a new upload deletes it, is 404.

    Not so for a file sent as it is, which Starlette's `FileResponse` opens once it has started the response.
    """
    found = browl.download.find_file

    def find_then_delete(*args: Any) -> Any:
        file = found(*args)
        file.path.unlink()
        return file

    with serving({"ontology.ttl.gz": gzip.compress(TURTLE[:100]) + gzip.compress(TURTLE[100:])}) as client:
        monkeypatch.setattr(browl.download, "find_file", find_then_delete)
        response = client.get(f"{DOWNLOAD}/served", headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "The uploaded version of this load is no longer on the server."}


def swap_for_symlink(path: Path) -> None:
    """Replace a file with a symlink to a secret beside it, as code with write access could between check and open."""
    secret = path.with_name("secret")
    secret.write_bytes(b"secret")
    path.unlink()
    path.symlink_to(secret)


@pytest.mark.parametrize(
    ("files", "path", "headers"),
    [
        ({"ontology.ttl.gz": gzip.compress(TURTLE)}, "served", IDENTITY),  # decompressed as it's sent
        ({"ontology.ttl": TURTLE}, "served", GZIP),  # compressed as it's sent
    ],
    ids=["decompressed", "compressed"],
)
def test_streamed_symlink_after_check(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, files: dict[str, bytes], path: str, headers: Any
) -> None:
    """Check that a file swapped for a symlink between its check and its open isn't followed (M1): 404, logged."""
    found = browl.download.find_file

    def find_then_swap(*args: Any) -> Any:
        file = found(*args)
        swap_for_symlink(file.path)
        return file

    with serving(files) as client:
        monkeypatch.setattr(browl.download, "find_file", find_then_swap)
        with caplog.at_level(logging.WARNING, logger="browl.download"):
            response = client.get(f"{DOWNLOAD}/{path}", headers=headers)
        name = uploads(client) / next(iter(files))
    assert response.status_code == 404
    assert response.json() == {"detail": "The uploaded version of this load is no longer on the server."}
    assert [record.getMessage() for record in caplog.records] == [
        f"Not serving {name}, which isn't a regular file on the jobs volume"
    ]


def test_symlinked_copies_directory(caplog: pytest.LogCaptureFixture) -> None:
    """Check that a `downloads/` directory that's a symlink is neither read nor written (S1, C4): compressed afresh."""
    with serving({"ontology.ttl": TURTLE}) as client:
        directory = uploads(client)
        elsewhere = directory.parent / "elsewhere"  # on the jobs volume, so only the directory's own check stops it
        elsewhere.mkdir()
        (elsewhere / "ontology.ttl.gz").write_bytes(gzip.compress(b"planted"))
        (directory / CACHE_DIR).symlink_to(elsewhere)
        with caplog.at_level(logging.WARNING, logger="browl.download"):
            response = client.get(f"{DOWNLOAD}/served.gz")
    assert gzip.decompress(response.content) == TURTLE
    assert [path.name for path in elsewhere.iterdir()] == ["ontology.ttl.gz"]  # nothing written there
    assert gzip.decompress((elsewhere / "ontology.ttl.gz").read_bytes()) == b"planted"
    assert [record.getMessage() for record in caplog.records] == [
        f"Not keeping {directory / CACHE_DIR / 'ontology.ttl.gz'}: {directory / CACHE_DIR} isn't a directory"
    ]


def test_stream_open_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a stream's file that can't be opened, other than being gone or a symlink, is an error, not 404."""

    def refused(path: Path) -> Any:
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    with serving({"ontology.ttl": TURTLE}) as client:
        monkeypatch.setattr(browl.download, "open_file", refused)
        with pytest.raises(PermissionError):
            client.get(f"{DOWNLOAD}/served", headers=GZIP)


def test_stale_temporary_files_removed(caplog: pytest.LogCaptureFixture) -> None:
    """Check that writing a copy removes temporary files a killed writer left, but not one another writer holds (C5).

    Nor a symlink, which it doesn't open, and logs.
    """
    with serving({"ontology.ttl": TURTLE}) as client:
        directory = uploads(client) / CACHE_DIR
        directory.mkdir()
        stale = directory / ".reasoned.ttl.gz.abc.part"
        stale.write_bytes(b"left")
        held = directory / ".ontology.ttl.gz.def.part"
        link = directory / ".ontology.ttl.gz.ghi.part"
        link.symlink_to(stale.with_name("elsewhere"))
        with held.open("wb") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            with caplog.at_level(logging.INFO, logger="browl.download"):
                response = client.get(f"{DOWNLOAD}/served.gz")
            assert sorted(path.name for path in directory.iterdir()) == [held.name, link.name, "ontology.ttl.gz"]
    assert gzip.decompress(response.content) == TURTLE
    assert f"Removed {stale}, left by a writer that stopped" in caplog.messages
    assert f"Couldn't remove {link}" in caplog.messages


def test_too_many_streams() -> None:
    """Check that a stream past `MAX_DOWNLOAD_STREAMS` is refused, 503 with `Retry-After`, until one ends (C2).

    A file sent from disk, or `HEAD`, which streams nothing, isn't.
    """
    app = make_app(settings={"MAX_DOWNLOAD_STREAMS": "1"})
    with serving({"ontology.ttl.gz": GZIPPED_TURTLE}, app=app) as client:
        open_streams: anyio.CapacityLimiter = app.state.open_streams
        other = object()

        client.call(open_streams.acquire_on_behalf_of, other)
        refused = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
        head = client.head(f"{DOWNLOAD}/served", headers=IDENTITY)
        stored = client.get(f"{DOWNLOAD}/served.gz")
        client.call(open_streams.release_on_behalf_of, other)
        sent = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
        assert open_streams.borrowed_tokens == 0
    assert refused.status_code == 503
    assert refused.headers["retry-after"] == "30"
    assert refused.json() == {"detail": "Too many downloads are being sent at once; try again shortly."}
    assert (head.status_code, stored.status_code, sent.status_code) == (200, 200, 200)
    assert sent.content == TURTLE


def test_public_with_authentication() -> None:
    """Check that with sign-in on, downloads and the API's `ontology` route that lists them need no sign-in or token."""
    with serving({"ontology.ttl": TURTLE}, app=make_app(settings=AUTH_ON)) as client:
        plain = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
        gzipped = client.get(f"{DOWNLOAD}/served.gz")
        offered = downloads(client)
    assert (plain.status_code, plain.content) == (200, TURTLE)
    assert (gzipped.status_code, gzip.decompress(gzipped.content)) == (200, TURTLE)
    assert [each["version"] for each in offered] == ["uploaded"]


def test_stream_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a gzipped copy is written, and a stream read, in the threads of `app.state.download_streams`."""
    opened = browl.download.open_file
    borrowed: list[int] = []
    app = make_app()

    class Recording:
        """A file that records, as it's read, how many of the limiter's threads are taken."""

        def __init__(self, path: Path) -> None:
            self._file = opened(path)

        def read(self, size: int) -> bytes:
            borrowed.append(app.state.download_streams.borrowed_tokens)
            return self._file.read(size)

        def close(self) -> None:
            self._file.close()

    monkeypatch.setattr(browl.download, "open_file", Recording)
    with serving({"ontology.ttl.gz": gzip.compress(TURTLE[:100]) + gzip.compress(TURTLE[100:])}, app=app) as client:
        app.state.download_streams = anyio.CapacityLimiter(1)
        streamed = client.get(f"{DOWNLOAD}/served", headers=IDENTITY)
        streamed_reads = len(borrowed)
        copied = client.get(f"{DOWNLOAD}/served", headers=GZIP)  # several members: written as a copy
    assert streamed.content == copied.content == TURTLE
    assert 0 < streamed_reads < len(borrowed)
    assert set(borrowed) == {1}


def test_generation_directory_gone() -> None:
    """Check that if the generation's directory is gone, each version is 404, saying so, and none is offered."""
    with serving({"ontology.ttl": TURTLE}) as client:
        shutil.rmtree(uploads(client))
        responses = {path: client.get(f"{DOWNLOAD}/{path}") for path in ("served", "uploaded", "uploaded.gz")}
        assert downloads(client) == []
        assert "<dt>Download</dt>" not in client.get(PAGE).text
    for response in responses.values():
        assert response.status_code == 404
        assert response.json() == {"detail": "The uploaded version of this load is no longer on the server."}


def test_range_of_decompressed_upload() -> None:
    """Check that a range of a gzipped upload's plain form, which is decompressed as it's sent, gets it whole: 200."""
    with serving({"ontology.ttl.gz": GZIPPED_TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/served", headers={**IDENTITY, "Range": "bytes=0-9"})
    assert response.status_code == 200
    assert response.content == TURTLE
    assert "content-range" not in response.headers


def test_kept_hashes_gzipped_upload_first(data_dir: Path) -> None:
    """Check that `kept_hashes` hashes a gzipped upload, not a plain copy the reasoning stage may leave beside it."""
    directory = data_dir / "uploads" / "1"
    directory.mkdir(parents=True)
    (directory / "ontology.ttl").write_bytes(b"@prefix ex: <http://example.org/> .\nex:Stale a ex:Copy .\n")
    (directory / "ontology.ttl.gz").write_bytes(GZIPPED_TURTLE)
    state = kept_hashes(data_dir, served_load())
    assert state.sha256 == {"ontology.ttl.gz": sha(GZIPPED_TURTLE), "ontology.ttl": sha(TURTLE)}
    assert state.single_gzip_member


def test_gzipped_upload_not_served_on_home_page() -> None:
    """Check the home page's link to a gzipped upload that isn't the ontology as served: its `.gz` form, and hash."""
    with serving({"ontology.ttl.gz": GZIPPED_TURTLE, "reasoned.ttl": REASONED}, Reasoner.ELK) as client:
        text = squeezed(client.get(PAGE).text)
    assert f'<a href="{DOWNLOAD}/uploaded.gz">uberon.ttl.gz</a>:</span> Turtle, gzipped, as uploaded, ' in text
    summary = '<summary>SHA-256<span class="visually-hidden"> of uberon.ttl.gz</span></summary>'
    assert f"{summary} <code>{sha(GZIPPED_TURTLE)}</code> </details></dd>" in text


ONTOLOGY_TURTLE = b"""@prefix ex: <http://example.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<http://example.org/uberon.owl> a owl:Ontology .
ex:A a owl:Class ; rdfs:label "a"@en ; rdfs:subClassOf [ owl:onProperty ex:p ; owl:someValuesFrom ex:B ] .
"""
"""An ontology with a blank node, which each format writes its own way."""


@pytest.fixture
def converting(jena_home: Path) -> FastAPI:
    """Return an app that converts versions with the tests' Jena tools."""
    return make_app(settings={"JENA_HOME": str(jena_home)})


def same_graph(data: bytes, format_: RdfFormat) -> bool:
    """Return whether RDF in a format is the same graph as `ONTOLOGY_TURTLE`, blank nodes aside."""
    expected = Graph().parse(data=ONTOLOGY_TURTLE, format="turtle")
    return isomorphic(parsed_rdf(data, format_), expected)


@pytest.mark.parametrize("format_", [RdfFormat.N_TRIPLES, RdfFormat.JSON_LD, RdfFormat.RDF_XML])
def test_converted(converting: FastAPI, monkeypatch: pytest.MonkeyPatch, format_: RdfFormat) -> None:
    """Check that a version in another format is converted by its first request, kept gzipped, and served from there.

    `HEAD` converts too, so it has the length; later requests, plain, gzipped or of the `.gz` form, are served from the
    copy kept.
    """
    media_type, suffix = FORMAT_SPECS[format_].media_type, FORMAT_SPECS[format_].suffix
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}, app=converting) as client:
        cache = uploads(client) / CACHE_DIR / f"ontology.ttl{suffix}.gz"
        head = client.head(f"{DOWNLOAD}/served", params={"format": format_}, headers=GZIP)
        assert (head.status_code, head.content) == (200, b"")
        assert head.headers["content-length"] == str(cache.stat().st_size)

        response = client.get(f"{DOWNLOAD}/served", params={"format": format_}, headers=IDENTITY)
        assert response.status_code == 200
        assert response.headers["content-type"].split(";")[0] == media_type
        assert response.headers["content-disposition"] == f'attachment; filename="uberon{suffix}"'
        assert "Accept-Encoding" in response.headers["vary"]
        assert "content-encoding" not in response.headers
        check_validators(response, f'W/"{sha(ONTOLOGY_TURTLE)}+{format_}"')
        assert "repr-digest" not in response.headers
        assert response.headers["content-security-policy"] == SANDBOXED
        assert same_graph(response.content, format_)
        assert same_graph(gzip.decompress(cache.read_bytes()), format_)
        assert [path.name for path in cache.parent.iterdir()] == [cache.name]  # no temporary file left

        async def refused(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("converted again")

        monkeypatch.setattr(browl.download, "run_process", refused)
        sent, body = raw(client, f"{DOWNLOAD}/served?format={format_}", GZIP)
        assert body == cache.read_bytes()
        assert (sent.headers["content-encoding"], sent.headers["content-length"]) == ("gzip", str(len(body)))
        assert sent.headers["etag"] == f'W/"{sha(ONTOLOGY_TURTLE)}+{format_}+gzip"'
        gzipped, stored = raw(client, f"{DOWNLOAD}/uploaded.gz?format={format_}")
        assert stored == body
        assert gzipped.headers["content-type"] == "application/gzip"
        assert gzipped.headers["content-disposition"] == f'attachment; filename="uberon{suffix}.gz"'
        assert gzipped.headers["etag"] == sent.headers["etag"]
        assert gzipped.headers["content-security-policy"] == SANDBOXED
        assert "Accept-Encoding" not in gzipped.headers.get("vary", "")
        unchanged = client.get(
            f"{DOWNLOAD}/served",
            params={"format": format_},
            headers={**IDENTITY, "If-None-Match": response.headers["etag"]},
        )
        assert unchanged.status_code == 304


def test_head_converts_gzipped(converting: FastAPI) -> None:
    """Check that `HEAD` of a conversion's `.gz` form, not yet written, converts it, so it has the length."""
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}, app=converting) as client:
        head = client.head(f"{DOWNLOAD}/uploaded.gz", params={"format": "nt"})
        cache = uploads(client) / CACHE_DIR / "ontology.ttl.nt.gz"
        assert (head.status_code, head.content, head.headers["content-type"]) == (200, b"", "application/gzip")
        assert head.headers["content-length"] == str(cache.stat().st_size)
        assert head.headers["content-security-policy"] == SANDBOXED


def test_format_already(converting: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a version in the format asked for is sent as it is, and an OFN upload's Turtle for Turtle."""

    async def refused(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("converted")

    monkeypatch.setattr(browl.download, "run_process", refused)
    with serving({"ontology.rdf": RDF_XML}, app=converting) as client:
        response = client.get(f"{DOWNLOAD}/served", params={"format": "rdfxml"}, headers=IDENTITY)
        assert response.content == RDF_XML
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.owl"'
        check_validators(response, tag(RDF_XML))
    with serving({"ontology.ofn": OFN, "converted.ttl": TURTLE}, app=converting) as client:
        response = client.get(f"{DOWNLOAD}/uploaded", params={"format": "ttl"}, headers=IDENTITY)
        assert response.content == TURTLE
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.ttl"'
        assert not (uploads(client) / CACHE_DIR).exists()


def test_converted_from_ofn_turtle_and_gzip(converting: FastAPI) -> None:
    """Check that an OFN upload is converted from its Turtle, and a gzipped upload from its gzip."""
    files = {"ontology.ofn": OFN, "converted.ttl": ONTOLOGY_TURTLE}
    with serving(files, app=converting) as client:
        response = client.get(f"{DOWNLOAD}/served", params={"format": "nt"}, headers=IDENTITY)
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.nt"'
        assert same_graph(response.content, RdfFormat.N_TRIPLES)
        assert (uploads(client) / CACHE_DIR / "converted.ttl.nt.gz").is_file()
    with serving({"ontology.ttl.gz": gzip.compress(ONTOLOGY_TURTLE)}, app=converting) as client:
        response = client.get(f"{DOWNLOAD}/served", params={"format": "jsonld"}, headers=IDENTITY)
        assert same_graph(response.content, RdfFormat.JSON_LD)
        assert (uploads(client) / CACHE_DIR / "ontology.ttl.jsonld.gz").is_file()


def test_conversion_after_new_load(converting: FastAPI) -> None:
    """Check that a new load's conversions are its own, in its generation's directory, not the earlier load's.

    The next upload deletes the earlier load's files (`browl.upload`), which this load, started directly, doesn't.
    """
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}, app=converting) as client:
        first = uploads(client) / CACHE_DIR / "ontology.ttl.nt.gz"
        client.get(f"{DOWNLOAD}/served", params={"format": "nt"})
        assert first.is_file()
        first.write_bytes(gzip.compress(b"stale"))
        client.call(client.app.state.jobs.start, Reasoner.NONE)
        client.call(client.app.state.jobs.wait)
        second = uploads(client) / CACHE_DIR / "ontology.ttl.nt.gz"
        assert second != first
        response = client.get(f"{DOWNLOAD}/served", params={"format": "nt"}, headers=IDENTITY)
        assert same_graph(response.content, RdfFormat.N_TRIPLES)
        assert second.is_file()


@pytest.mark.parametrize(
    ("completed", "reason"),
    [
        (Completed(1, tail=("parse error",)), "Jena's riot failed"),
        (Completed(None, timed_out=True), "time limit: converting took longer than CONVERSION_TIMEOUT_S"),
        (
            Completed(3, tail=("Terminating due to java.lang.OutOfMemoryError",)),
            "memory limit: converting needed more than CONVERSION_MAX_HEAP",
        ),
        (Completed(-9), "killed: converting most likely ran out of memory: the app container's or the host's"),
    ],
)
def test_conversion_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, completed: Completed, reason: str
) -> None:
    """Check that a failed conversion gets 500, saying why but not the limits' values, which are logged.

    It leaves nothing, and is remembered: later requests, `HEAD` too, get it without converting again, and the
    conversion's other forms (`.gz`) too; a new load tries again.
    """
    commands = []

    async def failing(command: list[str], **kwargs: Any) -> Completed:
        commands.append((command, kwargs["env"], kwargs["timeout_s"]))
        kwargs["on_stdout"](b"partial")
        return completed

    monkeypatch.setattr(browl.download, "run_process", failing)
    detail = {"detail": f"The ontology couldn't be converted to JSON-LD: {reason}."}
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        directory, source = uploads(client) / CACHE_DIR, uploads(client) / "ontology.ttl"
        with caplog.at_level(logging.ERROR, logger="browl.download"):
            response = client.get(f"{DOWNLOAD}/served", params={"format": "jsonld"})
        assert (response.status_code, response.json()) == (500, detail)
        assert list(directory.iterdir()) == []
        for again in (
            client.get(f"{DOWNLOAD}/served", params={"format": "jsonld"}),
            client.get(f"{DOWNLOAD}/uploaded.gz", params={"format": "jsonld"}),
        ):
            assert (again.status_code, again.json()) == (500, detail)
        assert client.head(f"{DOWNLOAD}/served", params={"format": "jsonld"}).status_code == 500
        [(command, env, timeout_s)] = commands
        client.call(client.app.state.jobs.start, Reasoner.NONE)
        client.call(client.app.state.jobs.wait)
        assert client.get(f"{DOWNLOAD}/served", params={"format": "jsonld"}).status_code == 500
        assert len(commands) == 2
        assert list(client.app.state.conversions.failed) == [uploads(client) / CACHE_DIR / "ontology.ttl.jsonld.gz"]
    assert command[1:] == ["--syntax=Turtle", "--output=jsonld", "--compress", str(source)]
    assert env == {"JVM_ARGS": "-Xmx6g -XX:+ExitOnOutOfMemoryError"}
    assert timeout_s == 600
    logged = f"Couldn't convert {source} to JSON-LD: {reason}"
    assert f"{logged} (CONVERSION_TIMEOUT_S=600, CONVERSION_MAX_HEAP=6g)" in caplog.messages


def test_conversion_no_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that without room for a conversion, it isn't started, and the client gets 503, not remembered."""
    monkeypatch.setattr(browl.download, "free_bytes", lambda path: 0)
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/served", params={"format": "nt"})
        assert response.status_code == 503
        assert response.json() == {"detail": "The server hasn't room to convert the ontology just now."}
        assert client.app.state.conversions.failed == {}


def test_conversion_directory_symlink(tmp_path: Path) -> None:
    """Check that a conversion isn't written through a `downloads/` that's a symlink: 503, and nothing written there."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        (uploads(client) / CACHE_DIR).symlink_to(elsewhere)
        response = client.get(f"{DOWNLOAD}/served", params={"format": "nt"})
    assert response.status_code == 503
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize(
    ("error", "status_code"),
    [(FileNotFoundError(errno.ENOENT, "gone"), 404), (OSError(errno.ENOSPC, "full"), 500)],
    ids=["gone", "full"],
)
def test_conversion_write_fails(monkeypatch: pytest.MonkeyPatch, error: OSError, status_code: int) -> None:
    """Check that a conversion that can't be written is 404 if its generation's files are gone, else 500.

    Neither is remembered, and the temporary file is removed.
    """

    async def converted(command: list[str], **kwargs: Any) -> Completed:
        kwargs["on_stdout"](gzip.compress(ONTOLOGY_TURTLE))
        return Completed(0)

    def failing(part: Any, cache: Path) -> os.stat_result:
        raise error

    monkeypatch.setattr(browl.download, "run_process", converted)
    monkeypatch.setattr(browl.download, "_place", failing)
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/served", params={"format": "nt"})
        assert response.status_code == status_code
        assert list((uploads(client) / CACHE_DIR).iterdir()) == []
        assert client.app.state.conversions.failed == {}
    expected = "The uploaded version of this load is no longer on the server."
    assert response.json()["detail"] == (
        expected if status_code == 404 else "The server couldn't convert the ontology."
    )


def _held_conversion(
    monkeypatch: pytest.MonkeyPatch, outcome: Callable[[], Completed] | None = None
) -> tuple[threading.Event, threading.Event, list[list[str]]]:
    """Make conversions wait for a release; return events for its start and release, and the commands run.

    The first conversion's `outcome` is called once released, if given; others, and it otherwise, succeed.
    """
    started, release = threading.Event(), threading.Event()
    calls: list[list[str]] = []

    async def held(command: list[str], **kwargs: Any) -> Completed:
        calls.append(command)
        started.set()
        await anyio.to_thread.run_sync(release.wait, WAIT_S)
        if outcome is not None and len(calls) == 1:
            return outcome()
        kwargs["on_stdout"](gzip.compress(ONTOLOGY_TURTLE))
        return Completed(0)

    monkeypatch.setattr(browl.download, "run_process", held)
    return started, release, calls


def _waiting(client: TestClient, waiting: int) -> bool:
    """Return whether `waiting` requests wait for the conversion running."""
    running = client.app.state.conversions.running
    return running is not None and running[1].statistics().tasks_waiting == waiting


def test_concurrent_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a request that waits for another's conversion of the same file gets it, without converting again.

    A request for another conversion meanwhile gets 503 to retry, `HEAD` too.
    """
    started, release, calls = _held_conversion(monkeypatch)
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        path = f"{DOWNLOAD}/served?format=nt"
        first = client.start_task_soon(_send_get, client.app, path, {})
        until_sync(started.is_set, "the first request to convert")
        second = client.start_task_soon(_send_get, client.app, path, {})
        until_sync(lambda: _waiting(client, 1), "the second request to wait")
        for busy in (
            client.get(f"{DOWNLOAD}/served", params={"format": "jsonld"}),
            client.head(f"{DOWNLOAD}/served", params={"format": "jsonld"}),
        ):
            assert busy.status_code == 503
            assert busy.headers["retry-after"] == str(CONVERSION_RETRY_AFTER_S)
        assert busy.request.method == "HEAD"
        release.set()
        results = [first.result()[0], second.result()[0]]
    assert results == [200, 200]
    assert len(calls) == 1


@contextlib.contextmanager
def _loading(client: TestClient) -> Iterator[None]:
    """Run a load job, which waits in its imports stage, then fails, leaving the load before it served."""
    started, release = threading.Event(), threading.Event()

    async def held(context: JobContext) -> None:
        started.set()
        await anyio.to_thread.run_sync(release.wait, WAIT_S)
        raise StageError("boom")

    jobs = client.app.state.jobs
    jobs.register(JobStage.IMPORTS, held)
    client.call(jobs.start, Reasoner.NONE)
    until_sync(started.is_set, "the load to start")
    try:
        yield
    finally:
        release.set()
        client.call(jobs.wait)


@pytest.mark.parametrize("elsewhere", [False, True], ids=["this worker's load", "another worker's"])
def test_no_new_conversion_during_a_load(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, elsewhere: bool
) -> None:
    """Check that a conversion isn't started while a load runs, but one kept already is sent, as is any other download.

    It's 503 to retry, `HEAD` too, and works once the load has ended.
    """
    _, release, calls = _held_conversion(monkeypatch)
    release.set()
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:

        def status_of(path: str, format_: str | None = None, method: str = "GET") -> int:
            params = {} if format_ is None else {"format": format_}
            code: int = client.request(method, f"{DOWNLOAD}/{path}", params=params).status_code
            return code

        assert status_of("served", "nt") == 200
        store = JobStore(data_dir / STATE_DB)
        ended = store.read()
        with contextlib.nullcontext() if elsewhere else _loading(client):
            if elsewhere:
                store.write(dataclasses.replace(ended, generation=2, stage=JobStage.REASONING, finished_at=None))
                until_sync(lambda: client.call(client.app.state.jobs.current).running, "the other's load to be seen")
            for path in ("served", "served.gz"):
                refused = client.get(f"{DOWNLOAD}/{path}", params={"format": "jsonld"})
                assert refused.status_code == 503
                assert refused.headers["Retry-After"] == str(RETRY_AFTER_S)
                assert "while a new one is loading" in refused.json()["detail"]
                assert status_of(path, "jsonld", "HEAD") == 503
                assert [status_of(path, format_) for format_ in ("nt", "ttl", None)] == [200, 200, 200]
            assert len(calls) == 1
        if elsewhere:
            store.write(ended)
            until_sync(lambda: not client.call(client.app.state.jobs.current).running, "the other's end to be seen")
        assert status_of("served", "jsonld") == 200
        assert len(calls) == 2


@pytest.mark.parametrize("fails", [False, True])
def test_load_starting_during_a_conversion(monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    """Check that a load leaves a running conversion to end: requests for it wait for it, and get it.

    If it fails, as for lack of the memory the load takes, that isn't remembered, so it's tried again after the load.
    """
    started, release, calls = _held_conversion(monkeypatch, (lambda: Completed(-9)) if fails else None)
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        path = f"{DOWNLOAD}/served?format=nt"
        first = client.start_task_soon(_send_get, client.app, path, {})
        until_sync(started.is_set, "the conversion to start")
        with _loading(client):
            second = client.start_task_soon(_send_get, client.app, path, {})
            until_sync(lambda: _waiting(client, 1), "the second request to wait")
            release.set()
            assert [first.result()[0], second.result()[0]] == ([500, 503] if fails else [200, 200])
        assert client.get(path).status_code == 200
    assert len(calls) == (2 if fails else 1)


def test_waiter_converts_after_unremembered_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a request that waited for a conversion that failed without a reason to remember converts it itself."""

    def broken() -> Completed:
        raise OSError(errno.EIO, "broken pipe")

    started, release, calls = _held_conversion(monkeypatch, broken)
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        path = f"{DOWNLOAD}/served?format=nt"
        first = client.start_task_soon(_send_get, client.app, path, {})
        until_sync(started.is_set, "the first request to convert")
        second = client.start_task_soon(_send_get, client.app, path, {})
        until_sync(lambda: _waiting(client, 1), "the second request to wait")
        release.set()
        results = [first.result()[0], second.result()[0]]
    assert results == [500, 200]
    assert len(calls) == 2


def test_cancelled_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a conversion cancelled mid-run, as when its client disconnects, closes and removes its temporary file.

    Closing it releases its lock (`_open_part`).
    """
    started = threading.Event()
    parts: list[IO[bytes]] = []

    async def endless(command: list[str], **kwargs: Any) -> Completed:
        kwargs["on_stdout"](b"partial")
        started.set()
        await anyio.sleep_forever()
        raise AssertionError("not cancelled")

    def opened(cache: Path, size: int) -> IO[bytes] | None:
        part = open_part(cache, size)
        assert part is not None
        parts.append(part)
        return part

    open_part = browl.download._open_part
    monkeypatch.setattr(browl.download, "run_process", endless)
    monkeypatch.setattr(browl.download, "_open_part", opened)
    with serving({"ontology.ttl": ONTOLOGY_TURTLE}) as client:
        directory = uploads(client) / CACHE_DIR
        request = client.start_task_soon(_send_get, client.app, f"{DOWNLOAD}/served?format=nt", {})
        until_sync(started.is_set, "the conversion to start")
        [part] = parts
        assert list(directory.iterdir()) == [Path(part.name)]
        request.cancel()
        until_sync(lambda: not list(directory.iterdir()), "the temporary file to be removed")
        assert part.closed


def test_unknown_format() -> None:
    """Check that a format that isn't one is refused."""
    with serving({"ontology.ttl": TURTLE}) as client:
        assert client.get(f"{DOWNLOAD}/served", params={"format": "ofn"}).status_code == 422

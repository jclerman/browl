"""Tests for the downloads of the served ontology (U-37, `browl.download`)."""

import contextlib
import dataclasses
import errno
import gzip
import io
import logging
import os
import tracemalloc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi import FastAPI

import browl.download
from browl.download import (
    CACHE_DIR,
    DownloadVersion,
    accepts_gzip,
    download_name,
)
from browl.jobs import JobState, Stage, StageFunction
from browl.jobtypes import Reasoner
from browl.upload import Syntax
from tests.helpers import LOADED_AT, TestClient, derived_stage, make_app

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


def files_stage(files: dict[str, bytes], iri: str = IRI) -> StageFunction:
    """Return a pre-caching stage that puts these files in the job's uploads directory, then builds its database."""
    build = derived_stage([], iri, title="Uberon")

    async def stage(context: Any) -> None:
        directory = context.settings.data_dir / "uploads" / str(context.generation)
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (directory / name).write_bytes(content)
        await build(context)

    return stage


@contextlib.contextmanager
def serving(
    files: dict[str, bytes], reasoner: Reasoner = Reasoner.NONE, iri: str = IRI, app: FastAPI | None = None
) -> Iterator[TestClient]:
    """Yield a client of an app that serves an ontology whose load ran this reasoner and kept these files."""
    app = app or make_app()
    with TestClient(app) as client:
        app.state.jobs.register(Stage.PRE_CACHING, files_stage(files, iri))
        client.portal.call(app.state.jobs.start, reasoner)
        client.portal.call(app.state.jobs.wait)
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


def check_validators(response: Any, version: str, form: str) -> None:
    """Check a download's `ETag`, `Last-Modified` and `Cache-Control`: the generation's and load's, and the form's."""
    assert response.headers["etag"] == f'"1-{int(LOADED_AT.timestamp() * 1_000_000)}-{version}{form}"'
    assert response.headers["last-modified"] == "Tue, 17 Nov 2026 00:00:00 GMT"
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize(
    ("iri", "syntax", "version", "name"),
    [
        ("http://purl.obolibrary.org/obo/uberon.owl", Syntax.RDF_XML, DownloadVersion.UPLOADED, "uberon.owl"),
        ("http://purl.obolibrary.org/obo/uberon.owl", Syntax.TURTLE, DownloadVersion.UPLOADED, "uberon.ttl"),
        ("http://purl.obolibrary.org/obo/uberon.owl", Syntax.TURTLE, DownloadVersion.REASONED, "uberon-reasoned.ttl"),
        ("http://purl.obolibrary.org/obo/uberon.owl", Syntax.TURTLE, DownloadVersion.UPLOADED_TURTLE, "uberon.ttl"),
        ("http://example.org/pizza.RDF", Syntax.RDF_XML, DownloadVersion.UPLOADED, "pizza.RDF"),
        ("http://example.org/go.owl.gz", Syntax.RDF_XML, DownloadVersion.UPLOADED, "go.owl"),
        ("http://example.org/onto#", Syntax.OFN, DownloadVersion.UPLOADED, "onto.ofn"),
        ("http://example.org/onto/", Syntax.TURTLE, DownloadVersion.UPLOADED, "onto.ttl"),
        ("http://example.org/v1.2", Syntax.TURTLE, DownloadVersion.UPLOADED, "v1.2.ttl"),
        ("http://example.org/", Syntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
        ("http://example.org/.owl", Syntax.RDF_XML, DownloadVersion.UPLOADED, "ontology.rdf"),
        ("http://example.org/a%20b.owl", Syntax.RDF_XML, DownloadVersion.UPLOADED, "ontology.rdf"),
        ('http://example.org/a"b', Syntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
        ("http://example.org/" + "a" * 101, Syntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
        ("http://example.org/ü.owl", Syntax.RDF_XML, DownloadVersion.UPLOADED, "ontology.rdf"),
        ("urn:uuid:1234", Syntax.TURTLE, DownloadVersion.REASONED, "ontology-reasoned.ttl"),
        (None, Syntax.TURTLE, DownloadVersion.UPLOADED, "ontology.ttl"),
    ],
)
def test_download_name(iri: str | None, syntax: Syntax, version: DownloadVersion, name: str) -> None:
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
    ],
)
def test_accepts_gzip(header: str | None, accepted: bool) -> None:
    """Check that `Accept-Encoding` accepts gzip only if it names it with a quality above 0."""
    assert accepts_gzip(header) is accepted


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
            assert "content-security-policy" not in response.headers  # not a page
            check_validators(response, "uploaded", "")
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
            }
        ]
        text = client.get(PAGE).text
    expected = f'<dt>Download</dt>\n    \n    <dd><a href="{DOWNLOAD}/served">uberon.owl</a>: RDF/XML,\n'
    assert expected in text
    assert f'<span title="{len(RDF_XML)} bytes">{len(RDF_XML)} Bytes</span></dd>' in text
    assert "as uploaded" not in text


@pytest.mark.parametrize(
    ("version", "detail"),
    [
        ("reasoned", "This load ran no reasoner, so there's no reasoned ontology."),
        ("uploaded-turtle", "Only an OWL Functional Syntax upload is converted to Turtle, and this one is Turtle."),
    ],
)
@pytest.mark.parametrize("gzipped", [False, True])
def test_version_absent(version: str, detail: str, gzipped: bool) -> None:
    """Check that a version that doesn't exist for the load is 404, saying why."""
    with serving({"ontology.ttl": TURTLE}) as client:
        response = client.get(f"{DOWNLOAD}/{version}{'.gz' if gzipped else ''}")
    assert response.status_code == 404
    assert response.json() == {"detail": detail}


def test_reasoned_served() -> None:
    """Check that with a reasoner, the reasoned ontology is served, and the upload offered too."""
    files = {"ontology.rdf": RDF_XML, "reasoned.ttl": REASONED}
    with serving(files, Reasoner.HERMIT) as client:
        for path in ("served", "reasoned"):
            response = client.get(f"{DOWNLOAD}/{path}", headers=IDENTITY)
            assert response.content == REASONED
            assert response.headers["content-type"] == "text/turtle; charset=utf-8"
            assert response.headers["content-disposition"] == 'attachment; filename="uberon-reasoned.ttl"'
            check_validators(response, "reasoned", "")
        assert client.get(f"{DOWNLOAD}/uploaded", headers=IDENTITY).content == RDF_XML
        assert [(each["version"], each["served"], each["href"], each["name"]) for each in downloads(client)] == [
            ("reasoned", True, f"{DOWNLOAD}/served", "uberon-reasoned.ttl"),
            ("uploaded", False, f"{DOWNLOAD}/uploaded", "uberon.owl"),
        ]
        text = client.get(PAGE).text
    reasoned = text.index(f'<a href="{DOWNLOAD}/served">uberon-reasoned.ttl</a>: Turtle, reasoned with HermiT,')
    uploaded = text.index(f'<a href="{DOWNLOAD}/uploaded">uberon.owl</a>: RDF/XML, as uploaded,')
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
        check_validators(response, "uploaded-turtle", "")
        assert client.get(f"{DOWNLOAD}/reasoned").status_code == 404
        assert [(each["version"], each["served"], each["href"]) for each in downloads(client)] == [
            ("uploaded", True, f"{DOWNLOAD}/served"),
            ("uploaded-turtle", False, f"{DOWNLOAD}/uploaded-turtle"),
        ]
        text = client.get(PAGE).text
    label = "Turtle, as uploaded, converted from OWL Functional Syntax,"
    assert f'<a href="{DOWNLOAD}/uploaded-turtle">uberon.ttl</a>: {label}' in text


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
        check_validators(response, "uploaded", ".gz")

        response, body = raw(client, f"{DOWNLOAD}/uploaded", GZIP)
        assert body == stored
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["content-type"] == "text/turtle; charset=utf-8"
        assert response.headers["content-disposition"] == 'attachment; filename="uberon.ttl"'
        assert response.headers["content-length"] == str(len(stored))
        check_validators(response, "uploaded", "+gzip")

        response, body = raw(client, f"{DOWNLOAD}/uploaded", IDENTITY)
        assert body == TURTLE
        assert "content-encoding" not in response.headers
        assert "content-length" not in response.headers
        assert "accept-ranges" not in response.headers
        assert "Accept-Encoding" in response.headers["vary"]
        check_validators(response, "uploaded", "")

        assert [(each["name"], each["gzipped"], each["size"]) for each in downloads(client)] == [
            ("uberon.ttl", True, len(stored))
        ]
        text = client.get(PAGE).text
    assert f'<a href="{DOWNLOAD}/served.gz">uberon.ttl.gz</a>: Turtle, gzipped,' in text


def test_plain_file_gzipped() -> None:
    """Check that a plain file's gzipped form is compressed as it's first sent, kept beside it, then served from there.

    The copy sent and the copy kept are the same bytes, so ranges of the kept one are of what the client has.
    """
    with serving({"ontology.ttl": TURTLE}) as client:
        cache = uploads(client) / CACHE_DIR / "ontology.ttl.gz"
        first, streamed = raw(client, f"{DOWNLOAD}/served.gz")
        assert gzip.decompress(streamed) == TURTLE
        assert "content-length" not in first.headers
        assert "accept-ranges" not in first.headers
        assert first.headers["content-type"] == "application/gzip"
        assert first.headers["content-disposition"] == 'attachment; filename="uberon.ttl.gz"'
        check_validators(first, "uploaded", ".gz")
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
        check_validators(response, "uploaded", "+gzip")
    assert "content-length" not in first.headers
    assert second.headers["content-length"] == str(len(kept))
    assert gzip.decompress(streamed) == TURTLE
    assert kept == streamed == gzipped.content
    assert decoded.content == TURTLE
    assert len({response.headers["etag"] for response in (first, identity, gzipped)}) == 3


@pytest.mark.parametrize(
    ("path", "headers", "length"),
    [
        ("served", IDENTITY, len(TURTLE)),
        ("served", GZIP, None),
        ("served.gz", {}, None),
    ],
)
def test_head(path: str, headers: dict[str, str], length: int | None) -> None:
    """Check that `HEAD` gets a GET's headers, without a body, and doesn't write a gzipped form."""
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
        streamed = client.get(f"{DOWNLOAD}/served.gz", headers={"Range": "bytes=0-9"})
    assert ranged.status_code == 206
    assert ranged.content == TURTLE[10:20]
    assert ranged.headers["content-range"] == f"bytes 10-19/{len(TURTLE)}"
    assert stale.status_code == 200
    assert stale.content == TURTLE
    assert streamed.status_code == 200  # compressed as it's sent: no ranges
    assert gzip.decompress(streamed.content) == TURTLE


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
    with serving({}, Reasoner.ELK) as client:
        directory = uploads(client)
        (directory / "ontology.ttl").write_bytes(TURTLE)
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
    temporary = browl.download._temporary

    def full(path: Path) -> tuple[Any, Path]:
        file, name = temporary(path)
        file.close()
        return FullFile(name, "wb"), name

    monkeypatch.setattr(browl.download, "_temporary", full)
    with serving({"ontology.ttl": TURTLE}) as client:
        with caplog.at_level(logging.ERROR, logger="browl.download"):
            response = client.get(f"{DOWNLOAD}/served.gz")
        directory = uploads(client) / CACHE_DIR
    assert gzip.decompress(response.content) == TURTLE
    assert list(directory.iterdir()) == []
    assert [record.getMessage() for record in caplog.records] == [f"Couldn't write {directory / 'ontology.ttl.gz'}"]


class FullFile(io.FileIO):
    """A file on a full disk."""

    def write(self, data: Any) -> int:
        """Fail, as the disk is full."""
        raise OSError(errno.ENOSPC, "No space left on device")


def test_unknown_version() -> None:
    """Check that a version that isn't one is refused."""
    with serving({"ontology.ttl": TURTLE}) as client:
        assert client.get(f"{DOWNLOAD}/other").status_code == 422
        assert client.get(f"{DOWNLOAD}/").status_code == 404


def test_loading(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Check that while a load runs, a download gets the "loading" page (U-16); with no ontology, "not available"."""
    with serving({"ontology.ttl": TURTLE}) as client:
        state: JobState = client.app.state.jobs.state
        running = dataclasses.replace(state, finished_at=None)

        async def current() -> JobState:
            return running

        monkeypatch.setattr(client.app.state.jobs, "current", current)
        response = client.get(f"{DOWNLOAD}/served")
        assert response.status_code == 503
        assert response.headers["retry-after"]
        assert "text/html" in response.headers["content-type"]
    (tmp_path / "empty").mkdir()
    with TestClient(make_app(DATA_DIR=str(tmp_path / "empty"))) as client:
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

    async def send(message: dict[str, Any]) -> None:
        nonlocal length
        if message["type"] == "http.response.start":
            start.update(message)
        else:
            length += len(message.get("body", b""))
            if length:
                started.set()
            if not message.get("more_body", False):
                done.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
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


@pytest.mark.parametrize(("path", "headers"), [("served", IDENTITY), ("served", GZIP), ("served.gz", {})])
def test_large_file_streamed(path: str, headers: dict[str, str]) -> None:
    """Check that a large file is streamed, as it is or compressed as it's sent, holding little of it in memory."""
    with serving({"ontology.ttl": b""}) as client:
        with (uploads(client) / "ontology.ttl").open("wb") as file:
            file.truncate(LARGE_BYTES)  # sparse: it takes no space
        tracemalloc.start()
        try:
            status, response_headers, length = client.portal.call(_send_get, client.app, f"{DOWNLOAD}/{path}", headers)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert status == 200
    assert peak < MAX_HELD_BYTES
    if path == "served" and headers == IDENTITY:
        assert length == LARGE_BYTES == int(response_headers["content-length"])
    else:
        assert 0 < length < LARGE_BYTES // 100  # zeros compress well


def test_disconnect_removes_partial_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a client disconnecting while a gzipped form is first sent stops it, removing its partial copy."""
    monkeypatch.setattr(browl.download, "CHUNK_BYTES", 16)
    random = os.urandom(1 << 20)  # doesn't compress, so its output comes in many chunks
    with serving({"ontology.ttl": random}) as client:
        status, _, length = client.portal.call(_send_get, client.app, f"{DOWNLOAD}/served.gz", {}, True)
        directory = uploads(client) / CACHE_DIR
    assert status == 200
    assert 0 < length < len(random)
    assert list(directory.iterdir()) == []

"""Tests for the upload page and the streaming upload (A-2, A-3, A-4)."""

import asyncio
import errno
import gzip
import hashlib
import io
import logging
import os
import random
import shutil
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any, TypedDict

import httpx2
import pytest
from fastapi import FastAPI
from jinja2.filters import do_filesizeformat
from markupsafe import escape
from starlette.requests import Request
from starlette.types import Message, Receive

import browl.jobs
import browl.upload
from browl import routes
from browl.enums import FileSyntax, JobStage, Reasoner
from browl.jobs import JobContext, JobRunner
from browl.jobtypes import StageError
from browl.outbox import OUTBOX_DIR, outbox_dir
from browl.page_cache import PageCache
from browl.upload import (
    SNIFF_BYTES,
    UPLOADS_DIR,
    UploadError,
    check_job_file,
    check_space,
    check_syntax,
    file_sha256,
    receive_upload,
    sniff_syntax,
    upload_path,
)
from tests.helpers import TestClient, make_app, make_settings, static_href, until

UPLOAD = routes.route_path("upload")
UPLOAD_WAIT = "A load is running; you can upload once it ends. You can leave this page meanwhile."
pytestmark = pytest.mark.anyio

TURTLE = b"@prefix ex: <http://example.org/> .\nex:a a ex:B .\n"
RDFXML = b'<?xml version="1.0"?>\n<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/>\n'
OFN = b"Prefix(:=<http://example.org/>)\nOntology(<http://example.org/onto>)\n"
LONG = TURTLE * (SNIFF_BYTES // len(TURTLE) + 1)
"""A Turtle file longer than the part checked before the job is claimed, so the job is claimed while it streams."""
FORM = "multipart/form-data; boundary=b"


def gz(data: bytes) -> bytes:
    """Return the data gzipped, the same each time (no timestamp), so test IDs are stable."""
    return gzip.compress(data, mtime=0)


NOISE = random.Random(0).randbytes(SNIFF_BYTES)
"""Data that doesn't compress: gzipped after a short start, it puts the rest past the part checked before the claim."""


STREAM_WRITE_BYTES = 1 << 16
"""The write size `test_streamed` sets, small so a test file spans many writes."""
FILE_START = (
    b'--b\r\nContent-Disposition: form-data; name="reasoner"\r\n\r\nelk\r\n'
    b'--b\r\nContent-Disposition: form-data; name="ontology"; filename="o.ttl"\r\n\r\n'
)


@pytest.fixture
def app(data_dir: Path) -> FastAPI:
    """Return an app with default settings."""
    return make_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client for the app, its lifespan running, with no job run yet."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def loading(app: FastAPI) -> threading.Event:
    """Register a loading stage that never ends; return an event set once it has started."""
    started = threading.Event()

    async def forever(context: JobContext) -> None:
        started.set()
        await asyncio.Event().wait()

    app.state.jobs.register(JobStage.LOADING, forever)
    return started


class Form(TypedDict, total=False):
    """Some of `post`'s fields, the rest left to its defaults."""

    filename: str
    content: bytes
    reasoner: str | None
    stop_serving: str | None


def post(
    client: TestClient,
    filename: str = "onto.ttl",
    content: bytes = TURTLE,
    reasoner: str | None = "none",
    stop_serving: str | None = None,
) -> httpx2.Response:
    """Post the upload form, its file last as a browser sends it, without following the redirect."""
    fields = {"reasoner": reasoner, "stop_serving": stop_serving}
    data = {name: value for name, value in fields.items() if value is not None}
    return client.post(UPLOAD, data=data, files={"ontology": (filename, content)}, follow_redirects=False)


def finish(client: TestClient, app: FastAPI) -> None:
    """Wait for the running job, if any, to end."""
    client.call(app.state.jobs.wait)


def test_upload_page(client: TestClient) -> None:
    """Check that the page has the form, its reasoner choice first, defaulting to none, and the status, with htmx."""
    response = client.get(UPLOAD)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    text = response.text
    assert 'enctype="multipart/form-data"' in text
    assert f'action="{UPLOAD}"' in text
    assert text.index('name="reasoner"') < text.index('name="stop_serving"') < text.index('name="ontology"')
    assert '<input type="checkbox" name="stop_serving" value="true" aria-labelledby="stop-serving-label"' in text
    assert '<input type="radio" name="reasoner" value="none" checked>' in text
    assert 'value="elk"' in text and 'value="hermit"' in text
    assert 'accept=".ofn,.owl,.rdf,.ttl,.gz"' in text
    assert 'id="job-status"' in text
    assert f'src="{static_href("htmx.min.js")}"' in text


@pytest.mark.parametrize(
    ("filename", "content", "suffix"),
    [
        ("onto.ttl", TURTLE, ".ttl"),
        ("onto.rdf", RDFXML, ".rdf"),
        ("uberon.OWL", RDFXML, ".rdf"),
        ("onto.ofn", OFN, ".ofn"),
        ("big.ttl", LONG, ".ttl"),
        ("commented.ofn", b"# a comment line\n" * 120 + OFN * 200, ".ofn"),  # the first 2 KB are comments
        ("onto.ttl.gz", gz(TURTLE), ".ttl.gz"),
        ("uberon.OWL.GZ", gz(RDFXML), ".rdf.gz"),
        ("onto.ofn.gz", gz(OFN), ".ofn.gz"),
        ("big.ttl.gz", gz(random.Random(0).randbytes(SNIFF_BYTES)), ".ttl.gz"),  # claimed while it streams
        ("members.ttl.gz", gz(LONG) + gz(TURTLE), ".ttl.gz"),  # as bgzip or cat may write
        ("empty-first.rdf.gz", gz(b"") + gz(RDFXML), ".rdf.gz"),  # its start is in the second member
        ("padded.ttl.gz", gz(TURTLE) + bytes(512), ".ttl.gz"),
    ],
)
def test_upload(client: TestClient, app: FastAPI, data_dir: Path, filename: str, content: bytes, suffix: str) -> None:
    """Check that an upload is stored with the suffix for its format, and starts a job that reaches ready.

    Its SHA-256 is recorded, as stored, and a gzipped one's decompressed content's too, under its name without `.gz`;
    and whether it's a single gzip member, with no padding.
    """
    response = post(client, filename, content)
    assert response.status_code == 303
    assert response.headers["location"] == UPLOAD
    finish(client, app)
    state = app.state.jobs.state
    assert (state.generation, state.stage, state.reasoner) == (1, JobStage.READY, Reasoner.NONE)
    assert upload_path(data_dir, 1, suffix).read_bytes() == content
    assert (state.upload_name, state.upload_bytes) == (filename, len(content))
    syntaxes = {".ttl": "Turtle", ".rdf": "RDF/XML", ".ofn": "OWL Functional Syntax"}
    assert state.upload_syntax == syntaxes[suffix.removesuffix(".gz")]
    hashes = {f"ontology{suffix}": hashlib.sha256(content).hexdigest()}
    if suffix.endswith(".gz"):
        decompressed = gzip.GzipFile(fileobj=io.BytesIO(content)).read()  # every member, and past the padding
        hashes[f"ontology{suffix.removesuffix('.gz')}"] = hashlib.sha256(decompressed).hexdigest()
    assert state.sha256 == hashes
    assert state.single_gzip_member is (filename in {"onto.ttl.gz", "uberon.OWL.GZ", "onto.ofn.gz", "big.ttl.gz"})


@pytest.mark.parametrize("gzipped", [False, True], ids=["plain", "gzipped"])
def test_upload_shown(client: TestClient, app: FastAPI, gzipped: bool) -> None:
    """Check that the status shows the file's name, without the directory a browser may send, syntax and size.

    A gzipped file's size is as sent, which its name shows.
    """
    name = "uberon.owl.gz" if gzipped else "uberon.owl"
    content = gz(RDFXML * 20) if gzipped else RDFXML * 20
    post(client, f"C:\\fakepath\\{name}", content)
    finish(client, app)
    text = " ".join(client.get(UPLOAD).text.split())
    size = len(content)
    assert f'File <code>{name}</code>, RDF/XML, <span title="{size:,} bytes">{do_filesizeformat(size)}</span>.' in text


def test_upload_name_cleaned(client: TestClient, app: FastAPI) -> None:
    """Check that the name recorded loses control characters and is cut short."""
    filename = b"a\x07b" + b"c" * 300 + b".ttl"
    body = FILE_START.replace(b'filename="o.ttl"', b'filename="' + filename + b'"') + TURTLE + b"\r\n--b--\r\n"
    assert client.post(UPLOAD, content=body, headers={"Content-Type": FORM}, follow_redirects=False).status_code == 303
    finish(client, app)
    name = app.state.jobs.state.upload_name
    assert name == ("ab" + "c" * 300)[: browl.upload.MAX_NAME_CHARS]


@pytest.mark.parametrize("filename", [b"dir/onto.ttl", b"dir\\onto.ttl", b"C:\\fakepath\\onto.ttl"])
def test_upload_name_without_directory(client: TestClient, app: FastAPI, filename: bytes) -> None:
    """Check that the name recorded loses any directory the browser sent, with either kind of slash."""
    body = FILE_START.replace(b'filename="o.ttl"', b'filename="' + filename + b'"') + TURTLE + b"\r\n--b--\r\n"
    assert client.post(UPLOAD, content=body, headers={"Content-Type": FORM}, follow_redirects=False).status_code == 303
    finish(client, app)
    assert app.state.jobs.state.upload_name == "onto.ttl"


@pytest.mark.parametrize("reasoner", list(Reasoner))
def test_upload_reasoner(client: TestClient, app: FastAPI, reasoner: Reasoner) -> None:
    """Check that the reasoner chosen reaches the job's stages and its stored state (A-3)."""
    seen: list[tuple[Reasoner, Path | None]] = []

    async def reasoning(context: JobContext) -> None:
        seen.append((context.reasoner, context.upload))

    app.state.jobs.register(JobStage.REASONING, reasoning)
    assert post(client, reasoner=reasoner).status_code == 303
    finish(client, app)
    assert seen == [(reasoner, upload_path(app.state.settings.data_dir, 1, ".ttl"))]
    assert app.state.jobs.state.reasoner == reasoner


@pytest.mark.parametrize(("value", "stops"), [(None, False), ("false", False), ("true", True)])
def test_upload_stop_serving(client: TestClient, app: FastAPI, value: str | None, stops: bool) -> None:
    """Check that the form's option to stop serving the current ontology is recorded with the job; off by default."""
    assert post(client, stop_serving=value).status_code == 303
    finish(client, app)
    assert app.state.jobs.state.stop_serving is stops


def test_upload_replaces(client: TestClient, app: FastAPI, data_dir: Path) -> None:
    """Check that each upload starts a new generation and removes the previous upload (A-4)."""
    post(client)
    finish(client, app)
    post(client, "onto.ofn", b"Ontology()")
    finish(client, app)
    assert app.state.jobs.state.generation == 2
    assert sorted(path.name for path in (data_dir / UPLOADS_DIR).iterdir()) == ["2", OUTBOX_DIR]
    assert upload_path(data_dir, 2, ".ofn").read_bytes() == b"Ontology()"


def test_upload_despite_leftovers(
    client: TestClient, app: FastAPI, data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that an earlier upload's file that can't be removed, as a download may be writing one, fails nothing.

    It's logged (C4), and the next upload removes it.
    """
    leftover = data_dir / UPLOADS_DIR / "7"
    (leftover / "downloads").mkdir(parents=True)
    remove = browl.upload.remove_entry

    def busy(path: Path) -> None:
        if path == leftover:
            raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))
        remove(path)

    monkeypatch.setattr(browl.upload, "remove_entry", busy)
    with caplog.at_level(logging.WARNING, logger="browl.upload"):
        post(client)
    finish(client, app)
    assert app.state.jobs.state.stage is JobStage.READY
    assert leftover.is_dir()
    assert f"Couldn't remove all of {leftover}; the next load tries again" in caplog.messages
    monkeypatch.setattr(browl.upload, "remove_entry", remove)
    post(client)
    finish(client, app)
    assert sorted(path.name for path in (data_dir / UPLOADS_DIR).iterdir()) == ["2", OUTBOX_DIR]


def test_upload_removes_symlinks(client: TestClient, app: FastAPI, data_dir: Path, tmp_path: Path) -> None:
    """Check that an upload removes a symlink left among the earlier jobs' files, not what it leads to."""
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "file").write_text("x")
    uploads = data_dir / UPLOADS_DIR
    uploads.mkdir()
    (uploads / "planted").symlink_to(tmp_path / "kept")
    post(client)
    finish(client, app)
    assert sorted(path.name for path in uploads.iterdir()) == ["1", OUTBOX_DIR]
    assert (tmp_path / "kept" / "file").read_text() == "x"


def test_upload_clears_the_outbox(client: TestClient, app: FastAPI, data_dir: Path, tmp_path: Path) -> None:
    """Check that an upload empties the outbox, without following a symlink in it, and keeps the directory itself.

    The sandbox mounts the directory, so one made anew would be one its mount doesn't hold (P-64). A directory whose
    mode stops its removal, as the sandbox can set, is removed too.
    """
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "file").write_text("x")
    outbox = outbox_dir(data_dir)
    outbox.mkdir(parents=True)
    (outbox / "left.ttl").write_text("x")
    (outbox / "dir.ttl").mkdir()
    (outbox / "dir.ttl" / "file").write_text("x")
    (outbox / "link.ttl").symlink_to(tmp_path / "kept")
    (outbox / "locked.ttl").mkdir()
    (outbox / "locked.ttl" / "file").write_text("x")
    (outbox / "locked.ttl").chmod(0o500)
    inode = outbox.stat().st_ino
    post(client)
    finish(client, app)
    assert list(outbox.iterdir()) == []
    assert outbox.stat().st_ino == inode
    assert (tmp_path / "kept" / "file").read_text() == "x"


def test_upload_makes_the_outbox(client: TestClient, app: FastAPI, data_dir: Path) -> None:
    """Check that an upload makes the outbox if it's missing, as without the sandbox, where nothing else makes it."""
    post(client)
    finish(client, app)
    assert outbox_dir(data_dir).is_dir()


def test_check_job_file(data_dir: Path, tmp_path: Path) -> None:
    """Check that only a regular file with one link, in a job's directory on the jobs volume, passes."""
    job = data_dir / UPLOADS_DIR / "1"
    job.mkdir(parents=True)
    (job / "ontology.ttl").write_text("x")
    assert check_job_file(data_dir, job / "ontology.ttl") == (job / "ontology.ttl").lstat()
    (tmp_path / "secret").write_text("x")
    (job / "inside.ttl").symlink_to(job / "ontology.ttl")
    (job / "outside.ttl").symlink_to(tmp_path / "secret")
    (job / "dir").symlink_to(tmp_path)
    (job / "linked.ttl").hardlink_to(job / "ontology.ttl")
    (job / "sub.ttl").mkdir()
    outbox = outbox_dir(data_dir)
    outbox.mkdir()
    (outbox / "out.ttl").write_text("x")
    (data_dir / UPLOADS_DIR / "root.ttl").write_text("x")
    for path, reason in [
        (job / "inside.ttl", "is a symlink, not a regular file"),
        (job / "outside.ttl", "is a symlink, not a regular file"),
        (job / "ontology.ttl", "has 2 links, not one"),
        (job / "sub.ttl", "isn't a regular file"),
        (job / "missing.ttl", "wasn't written"),
        (job / "dir" / "secret", "isn't in a job's directory on the jobs volume"),
        (outbox / "out.ttl", "isn't in a job's directory on the jobs volume"),
        (data_dir / UPLOADS_DIR / "root.ttl", "isn't in a job's directory on the jobs volume"),
    ]:
        with pytest.raises(StageError, match=f"^{path.name} {reason}$"):
            check_job_file(data_dir, path)


def test_file_sha256_refuses_symlink(tmp_path: Path) -> None:
    """Check that `file_sha256` opens a file as `open_file` does, so it hashes a regular file but not a symlink."""
    (tmp_path / "secret").write_bytes(b"secret")
    (tmp_path / "link").symlink_to(tmp_path / "secret")
    assert file_sha256(tmp_path / "secret") == hashlib.sha256(b"secret").hexdigest()
    with pytest.raises(OSError, match="Too many levels of symbolic links") as raised:
        file_sha256(tmp_path / "link")
    assert raised.value.errno == errno.ELOOP


def test_upload_large(client: TestClient, app: FastAPI, data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a file larger than the write buffer arrives whole, in several writes."""
    monkeypatch.setattr(browl.upload, "WRITE_BYTES", 1 << 16)
    content = TURTLE + os.urandom(3 << 20)
    assert post(client, content=content).status_code == 303
    finish(client, app)
    assert upload_path(data_dir, 1, ".ttl").read_bytes() == content


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"filename": "onto.owx"}, "unsupported file type '.owx'"),
        ({"filename": "onto"}, "unsupported file type '(none)'"),
        ({"reasoner": "pellet"}, "unknown reasoner 'pellet'"),
        ({"reasoner": "x" * 100}, "field is too long"),
        ({"reasoner": None}, "field must come before its file"),
        ({"stop_serving": "on"}, "the 'stop_serving' field must be true or false, not 'on'"),
        ({"stop_serving": "x" * 100}, "the 'stop_serving' field is too long"),
        ({"content": b""}, "the file is empty"),
        ({"filename": "onto.rdf"}, "the file's name says RDF/XML, but its content looks like Turtle"),
        ({"filename": "onto.ttl", "content": RDFXML}, "says Turtle, but its content looks like RDF/XML"),
        (
            {"filename": "onto.ofn", "content": b"Ontology"},
            "says OWL Functional Syntax, but its content isn't recognizable",
        ),
        ({"filename": "onto.owl", "content": b'<Ontology xmlns="http://www.w3.org/2002/07/owl#"/>'}, "OWL/XML"),
        ({"content": gz(TURTLE)}, "the file looks gzipped, but its name doesn't end in .gz (e.g. .ttl.gz)"),
        ({"content": b"PK\x03\x04"}, "looks compressed, but not with gzip; upload it uncompressed or gzipped"),
        ({"filename": "onto.zip"}, "unsupported compression '.zip'; compress the file with gzip"),
        ({"filename": "onto.ttl.bz2"}, "unsupported compression '.bz2'"),
        (
            {"filename": "onto.gz"},
            "unsupported file type '.gz'; accepted: .ofn, .owl, .rdf, .ttl, each optionally gzipped",
        ),
        ({"filename": "onto.txt.gz"}, "unsupported file type '.txt.gz'"),
        ({"filename": "onto.owx.gz"}, "unsupported file type '.owx.gz'"),
        ({"filename": "onto.ttl.gz"}, "the file's name ends in .gz, but it isn't gzipped"),
        ({"filename": "onto.ttl.gz", "content": b"\x1f\x8b\x07\x00\x00\x00\x00\x00\x00\x03junk"}, "isn't valid gzip"),
        ({"filename": "onto.ttl.gz", "content": gz(RDFXML)}, "says Turtle, but its content looks like RDF/XML"),
        ({"filename": "onto.rdf.gz", "content": gz(gz(RDFXML))}, "the file is compressed twice"),
        ({"filename": "", "content": b""}, "no file was chosen"),  # as a browser sends a form with no file chosen
        ({"filename": "onto.ttl", "content": RDFXML * 200}, "says Turtle, but its content looks like RDF/XML"),
    ],
)
def test_refused_before_claim(client: TestClient, app: FastAPI, kwargs: Form, reason: str) -> None:
    """Check that an invalid form is refused with its reason, and starts no job."""
    response = post(client, **kwargs)
    assert response.status_code == 400
    assert escape(reason) in response.text
    assert '<form class="upload"' in response.text
    assert app.state.jobs.state.generation is None


@pytest.mark.parametrize(
    ("accept", "json_wanted"),
    [
        ("application/json", True),
        ("text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", False),  # a browser's
        ("text/html, application/json", False),
        ("", False),
    ],
)
def test_refusal_as_json(client: TestClient, app: FastAPI, accept: str, json_wanted: bool) -> None:
    """Check that a client that accepts JSON and not HTML, such as the `browl` command, gets a refusal's reason so."""
    response = client.post(
        UPLOAD,
        data={"reasoner": "none"},
        files={"ontology": ("onto.zip", TURTLE)},
        headers={"Accept": accept} if accept else {},
        follow_redirects=False,
    )
    assert response.status_code == 400
    reason = "unsupported compression '.zip'; compress the file with gzip"
    if json_wanted:
        assert response.json()["detail"].startswith(reason)
        assert response.headers["Cache-Control"] == "no-store"
    else:
        assert response.headers["Content-Type"].startswith("text/html")
        assert escape(reason) in response.text
    assert app.state.jobs.state.generation is None


@pytest.mark.parametrize(
    ("headers", "body", "reason"),
    [
        ({"Content-Type": "application/x-www-form-urlencoded"}, b"reasoner=none", "isn't a multipart form"),
        ({"Content-Type": "multipart/form-data"}, b"", "isn't a multipart form"),
        (
            {"Content-Type": FORM},
            b'--b\r\nContent-Disposition: form-data; name="reasoner"\r\n\r\nnone\r\n--b--\r\n',
            "no file was chosen",
        ),
        (
            {"Content-Type": FORM},
            b'--b\r\nContent-Disposition: form-data; name="ontology"; filename="o.ttl"\r\n\r\n' + TURTLE + b"\r\n"
            b'--b\r\nContent-Disposition: form-data; name="reasoner"\r\n\r\nnone\r\n--b--\r\n',
            "field must come before its file",
        ),
        ({"Content-Type": FORM}, b"no boundary here", "the form is malformed"),
        (
            {"Content-Type": FORM},
            b'--b\r\nContent-Disposition: form-data; name="reasoner"\r\n\r\nnone\r\n'
            + FILE_START
            + TURTLE
            + b"\r\n--b--\r\n",
            "the form has more than one 'reasoner' field",
        ),
        (
            {"Content-Type": FORM},
            b'--b\r\nContent-Disposition: form-data; name="stop_serving"\r\n\r\ntrue\r\n'
            b'--b\r\nContent-Disposition: form-data; name="stop_serving"\r\n\r\nfalse\r\n'
            + FILE_START
            + TURTLE
            + b"\r\n--b--\r\n",
            "the form has more than one 'stop_serving' field",
        ),
        ({"Content-Type": FORM}, FILE_START + TURTLE, "the upload was cut short"),
    ],
)
def test_refused_request(client: TestClient, app: FastAPI, headers: dict[str, str], body: bytes, reason: str) -> None:
    """Check that a request that isn't a well-formed upload form is refused, and starts no job."""
    response = client.post(UPLOAD, content=body, headers=headers)
    assert response.status_code == 400
    assert escape(reason) in response.text
    assert app.state.jobs.state.generation is None


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            LONG
            + b'\r\n--b\r\nContent-Disposition: form-data; name="ontology"; filename="p.ttl"\r\n\r\n'
            + TURTLE
            + b"\r\n--b--\r\n",
            "more than one",
        ),
        (LONG, "the upload was cut short"),
        (
            LONG + b'\r\n--b\r\nContent-Disposition: form-data; name="reasoner"\r\n\r\nnone\r\n--b--\r\n',
            "the form has more than one 'reasoner' field",
        ),
        (  # not ignored, as the job has started as if it weren't given
            LONG + b'\r\n--b\r\nContent-Disposition: form-data; name="stop_serving"\r\n\r\ntrue\r\n--b--\r\n',
            "the form's 'stop_serving' field must come before its file",
        ),
    ],
)
def test_failed_after_claim(client: TestClient, app: FastAPI, data_dir: Path, body: bytes, reason: str) -> None:
    """Check that a form found invalid once its job is claimed fails the job in the uploading stage (A-6).

    The partial file is removed.
    """
    response = client.post(UPLOAD, content=FILE_START + body, headers={"Content-Type": FORM})
    assert response.status_code == 400
    assert escape(reason) in response.text
    state = app.state.jobs.state
    assert (state.generation, state.failed_stage, state.reasoner) == (1, JobStage.UPLOADING, Reasoner.ELK)
    assert reason in (state.reason or "")
    assert "<strong>Upload Failed</strong>" in response.text
    assert not upload_path(data_dir, 1, ".ttl").parent.exists()
    assert (state.upload_name, state.upload_syntax) == ("o.ttl", "Turtle")
    assert state.upload_bytes == len(LONG)
    assert "received before the failure" in response.text


def with_name(member: bytes, name_bytes: int) -> bytes:
    """Return a gzip member with a file name (FNAME) of `name_bytes` in its header."""
    return member[:3] + bytes([member[3] | 0x08]) + member[4:10] + b"n" * name_bytes + b"\0" + member[10:]


@pytest.mark.parametrize(
    ("content", "max_bytes", "status_code", "reason"),
    [
        (gz(TURTLE)[:-4], 100_000, 400, "the gzipped upload is refused: its gzip stream is cut short"),
        (
            gz(TURTLE + NOISE) + b"trailing junk",
            100_000,
            400,
            (
                "the gzipped upload is refused: it isn't valid gzip"
                " (Error -3 while decompressing data: incorrect header check)"
            ),
        ),
        (
            gz(TURTLE + NOISE + bytes(100_000)),
            100_000,
            413,
            "the gzipped upload is refused: it decompresses to more than 100,000 bytes (MAX_UPLOAD_BYTES)",
        ),
        (
            with_name(gz(TURTLE), 1 << 20),
            10_000_000,
            400,
            "the gzipped upload is refused: its gzip headers, empty members or padding are far larger than its content",
        ),
    ],
    ids=["cut-short", "trailing-junk", "too-large", "far-larger"],
)
def test_gzip_failed_after_claim(data_dir: Path, content: bytes, max_bytes: int, status_code: int, reason: str) -> None:
    """Check that a gzipped upload found invalid or too large once its job is claimed fails the job, leaving no file.

    It's cut short, isn't gzip past its start, decompresses to more than `MAX_UPLOAD_BYTES`, or is far larger than its
    content (`browl.compressed.INPUT_SLACK_BYTES`). Each passes the check of its start, before the claim.
    """
    app = make_app(settings={"MAX_UPLOAD_BYTES": max_bytes})
    with TestClient(app) as client:
        response = post(client, "onto.ttl.gz", content)
    assert response.status_code == status_code
    assert escape(reason) in response.text
    state = app.state.jobs.state
    assert (state.generation, state.failed_stage, state.reason) == (1, JobStage.UPLOADING, reason)
    assert not upload_path(data_dir, 1, ".ttl.gz").parent.exists()


async def test_gzip_bomb_stopped(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a gzipped file that decompresses past `MAX_UPLOAD_BYTES` fails its job once it does, leaving no file.

    Its first writes, within the limit, were stored.
    """
    monkeypatch.setattr(browl.upload, "WRITE_BYTES", 1 << 12)
    writes: list[int] = []
    write = browl.upload._write

    def counted(*args: Any) -> None:
        writes.append(len(args[1]))
        write(*args)

    monkeypatch.setattr(browl.upload, "_write", counted)
    content = gz(TURTLE + random.Random(1).randbytes(1 << 16) + bytes(10_000_000))
    body = FILE_START.replace(b'"o.ttl"', b'"o.ttl.gz"') + content + b"\r\n--b--\r\n"
    chunks = [body[i : i + 1000] for i in range(0, len(body), 1000)]

    async def receive() -> Message:
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    request = asgi_request(receive)
    request.app.state.settings = make_settings({"MAX_UPLOAD_BYTES": 1_000_000})
    runner = await JobRunner.open(request.app.state.settings)
    try:
        with pytest.raises(UploadError, match="it decompresses to more than 1,000,000 bytes") as raised:
            await receive_upload(request, runner)
    finally:
        await runner.close()
    assert raised.value.status_code == 413
    assert runner.state.failed_stage == JobStage.UPLOADING
    assert len(writes) > 3
    assert not upload_path(data_dir, 1, ".ttl.gz").parent.exists()


async def test_gzip_unsized_refused_too_large(data_dir: Path) -> None:
    """Check that a gzipped file larger than `MAX_UPLOAD_BYTES` / 5, sent whole without `Content-Length`, starts no job.

    The whole file arrives in one chunk, so its size is checked as its start is, before the claim.
    """
    content = gz(TURTLE + NOISE)
    body = FILE_START.replace(b'"o.ttl"', b'"o.ttl.gz"') + content + b"\r\n--b--\r\n"
    messages: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> Message:
        return messages.pop(0)

    request = asgi_request(receive)
    request.app.state.settings = make_settings({"MAX_UPLOAD_BYTES": 5 * (len(content) - 1)})
    runner = await JobRunner.open(request.app.state.settings)
    try:
        with pytest.raises(UploadError, match="the gzipped upload is larger than the limit") as raised:
            await receive_upload(request, runner)
    finally:
        await runner.close()
    assert raised.value.status_code == 413
    assert runner.state.generation is None
    assert not (data_dir / UPLOADS_DIR).exists()


def test_gzip_refused_too_large(data_dir: Path) -> None:
    """Check that a gzipped upload larger than `MAX_UPLOAD_BYTES` / 5, from `Content-Length`, starts no job.

    An uncompressed upload of that size is accepted.
    """
    content = os.urandom(500)
    app = make_app(settings={"MAX_UPLOAD_BYTES": 2000})
    with TestClient(app) as client:
        response = post(client, "onto.ttl.gz", gz(content))
        assert response.status_code == 413
        reason = "the gzipped upload is larger than the limit of 400 bytes (MAX_UPLOAD_BYTES / 5"
        assert escape(reason) in response.text
        assert app.state.jobs.state.generation is None
        assert post(client, "onto.ttl", TURTLE + content).status_code == 303


async def test_gzip_streamed_over_limit(data_dir: Path) -> None:
    """Check that a gzipped file sent without `Content-Length` fails once it's larger than `MAX_UPLOAD_BYTES` / 5.

    Its job was claimed by then.
    """
    start = FILE_START.replace(b'"o.ttl"', b'"o.ttl.gz"')
    content = gz(TURTLE + os.urandom(SNIFF_BYTES))
    messages: list[Message] = [
        {"type": "http.request", "body": start + content[:SNIFF_BYTES], "more_body": True},
        {"type": "http.request", "body": content[SNIFF_BYTES:] + b"\r\n--b--\r\n", "more_body": False},
    ]

    async def receive() -> Message:
        return messages.pop(0)

    request = asgi_request(receive)
    request.app.state.settings = make_settings({"MAX_UPLOAD_BYTES": 5 * (len(content) - 1)})
    runner = await JobRunner.open(request.app.state.settings)
    try:
        with pytest.raises(UploadError, match="the gzipped upload is larger than the limit") as raised:
            await receive_upload(request, runner)
    finally:
        await runner.close()
    assert raised.value.status_code == 413
    assert (runner.state.failed_stage, runner.state.reason) == (JobStage.UPLOADING, str(raised.value))
    assert not upload_path(data_dir, 1, ".ttl.gz").parent.exists()


@pytest.mark.parametrize(("code", "status_code"), [(errno.ENOSPC, 507), (errno.EDQUOT, 507), (errno.EIO, 500)])
def test_storage_error(
    client: TestClient, app: FastAPI, data_dir: Path, monkeypatch: pytest.MonkeyPatch, code: int, status_code: int
) -> None:
    """Check that a failed write, e.g. a full disk, fails the job saying why, and removes the partial file."""
    opened = browl.upload._open

    class Failing:
        def __init__(self, path: Path) -> None:
            self.file = opened(path)

        def write(self, data: bytes) -> int:
            raise OSError(code, os.strerror(code))

        def close(self) -> None:
            self.file.close()

    monkeypatch.setattr(browl.upload, "_open", Failing)
    response = post(client)
    assert response.status_code == status_code
    reason = f"couldn't store the uploaded file: {os.strerror(code)}"
    assert escape(reason) in response.text
    state = app.state.jobs.state
    assert (state.failed_stage, state.reason) == (JobStage.UPLOADING, reason)
    assert not upload_path(data_dir, 1, ".ttl").parent.exists()


def test_open_fails(client: TestClient, app: FastAPI, data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a file that can't be opened, its directory already made, fails the job and leaves no directory."""

    def failing(path: Path) -> IO[bytes]:
        path.parent.mkdir(parents=True)
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))

    monkeypatch.setattr(browl.upload, "_open", failing)
    assert post(client).status_code == 500
    assert app.state.jobs.state.failed_stage == JobStage.UPLOADING
    assert not upload_path(data_dir, 1, ".ttl").parent.exists()


async def test_cancelled_while_opening(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an upload cancelled while its file opens closes and removes the file once the open has finished."""
    entered, release = threading.Event(), threading.Event()
    opened: list[IO[bytes]] = []
    open_file = browl.upload._open

    def slow(path: Path) -> IO[bytes]:
        entered.set()
        release.wait(timeout=5)
        opened.append(open_file(path))
        return opened[-1]

    monkeypatch.setattr(browl.upload, "_open", slow)
    messages: list[Message] = [{"type": "http.request", "body": FILE_START + LONG, "more_body": True}]

    async def receive() -> Message:
        if not messages:
            await asyncio.Event().wait()
        return messages.pop(0)

    runner = await JobRunner.open(make_settings())
    try:
        task = asyncio.create_task(receive_upload(asgi_request(receive), runner))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        for _ in range(5):  # let the cancellation reach the upload before the open finishes
            await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await runner.close()
    assert opened[0].closed
    assert not upload_path(data_dir, 1, ".ttl").parent.exists()
    assert runner.state.failed_stage == JobStage.UPLOADING


@pytest.mark.parametrize(
    ("overrides", "free", "status_code", "reason"),
    [
        ({"MAX_UPLOAD_BYTES": 100}, 10**12, 413, "the upload is larger than the limit of 100 bytes (MAX_UPLOAD_BYTES)"),
        ({}, browl.upload.FREE_SPACE_MARGIN_BYTES + 100, 507, "the jobs volume has too little free space"),
    ],
)
def test_refused_too_large(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object],
    free: int,
    status_code: int,
    reason: str,
) -> None:
    """Check that an upload whose size, from `Content-Length`, is over the limit or the free space starts no job."""
    usage = shutil.disk_usage(data_dir)
    monkeypatch.setattr(browl.upload.shutil, "disk_usage", lambda path: usage._replace(free=free))
    app = make_app(settings=overrides)
    with TestClient(app) as client:
        response = post(client)
    assert response.status_code == status_code
    assert escape(reason) in response.text
    assert app.state.jobs.state.generation is None


@pytest.mark.parametrize("uploads", [True, False], ids=["uploads", "no-uploads"])
async def test_space_checked_on_uploads(data_dir: Path, monkeypatch: pytest.MonkeyPatch, uploads: bool) -> None:
    """Check that the free space checked is the uploads directory's (the jobs volume), or DATA_DIR's without it."""
    if uploads:
        (data_dir / UPLOADS_DIR).mkdir()
    checked: list[Path] = []
    usage = shutil.disk_usage(data_dir)

    def disk_usage(path: Path) -> shutil._ntuple_diskusage:
        checked.append(path)
        return usage._replace(free=10**12)

    monkeypatch.setattr(browl.upload.shutil, "disk_usage", disk_usage)
    await check_space(1, 100, data_dir)
    assert checked == [data_dir / UPLOADS_DIR if uploads else data_dir]


@pytest.mark.parametrize(("max_bytes", "claimed"), [(100, False), (len(LONG), True)], ids=["unclaimed", "claimed"])
async def test_streamed_over_limit(data_dir: Path, max_bytes: int, claimed: bool) -> None:
    """Check that a file sent without `Content-Length` is refused once it's larger than `MAX_UPLOAD_BYTES`.

    Found before the claim, it starts no job; after, its job fails.
    """
    messages: list[Message] = [
        {"type": "http.request", "body": FILE_START + LONG, "more_body": True},
        {"type": "http.request", "body": TURTLE, "more_body": False},
    ]

    async def receive() -> Message:
        return messages.pop(0)

    request = asgi_request(receive)
    request.app.state.settings = make_settings({"MAX_UPLOAD_BYTES": max_bytes})
    runner = await JobRunner.open(request.app.state.settings)
    try:
        with pytest.raises(UploadError, match="larger than the limit") as raised:
            await receive_upload(request, runner)
    finally:
        await runner.close()
    assert raised.value.status_code == 413
    assert runner.state.failed_stage == (JobStage.UPLOADING if claimed else None)
    assert not upload_path(data_dir, 1, ".ttl").parent.exists()


@pytest.mark.parametrize(("site", "status_code"), [("cross-site", 403), ("same-site", 403), ("same-origin", 303)])
def test_cross_site_refused(client: TestClient, app: FastAPI, site: str, status_code: int) -> None:
    """Check that an upload a browser sent from another site's page is refused before it's read (CSRF)."""
    response = client.post(
        UPLOAD,
        data={"reasoner": "none"},
        files={"ontology": ("onto.ttl", TURTLE)},
        headers={"Sec-Fetch-Site": site},
        follow_redirects=False,
    )
    assert response.status_code == status_code
    assert (app.state.jobs.state.generation is None) == (status_code == 403)


def test_refused_while_running(client: TestClient, app: FastAPI, data_dir: Path, loading: threading.Event) -> None:
    """Check that an upload while a job runs is refused with 409, leaving that job and its upload alone."""
    post(client)
    assert loading.wait(timeout=5)
    response = post(client, content=b"other")
    assert response.status_code == 409
    assert "already running" in response.text
    assert app.state.jobs.state.generation == 1
    assert upload_path(data_dir, 1, ".ttl").read_bytes() == TURTLE


def test_upload_page_while_running_polls(client: TestClient, loading: threading.Event) -> None:
    """Check that while a job runs, the status polls (or without JS, the page refreshes), and the site is loading."""
    post(client)
    assert loading.wait(timeout=5)
    text = client.get(UPLOAD).text
    assert 'hx-trigger="every' in text
    assert f'<noscript><meta http-equiv="refresh" content="2; url={UPLOAD}"></noscript>' in text
    response = client.get("/example.org/onto")
    assert response.status_code == 503
    assert "<h1>Loading the ontology</h1>" in response.text


def test_form_disabled_while_running(client: TestClient, loading: threading.Event) -> None:
    """Check that while a job runs, the form's controls are disabled, with a note saying why."""
    post(client)
    assert loading.wait(timeout=5)
    text = client.get(UPLOAD).text
    assert '<fieldset class="upload-controls" disabled aria-describedby="upload-wait">' in text
    assert "Load in progress</strong>" in text
    assert f'id="upload-wait">{UPLOAD_WAIT}</div>' in text


@pytest.mark.parametrize("ended", [False, True])
def test_form_enabled_unless_running(client: TestClient, app: FastAPI, ended: bool) -> None:
    """Check that with no job, or once it has ended, the form's controls are enabled, without the note."""
    if ended:
        post(client)
        finish(client, app)
    text = client.get(UPLOAD).text
    assert '<fieldset class="upload-controls">' in text
    assert "disabled" not in text
    assert UPLOAD_WAIT not in text


def asgi_request(receive: Receive, boundary: bytes = b"b") -> Request:
    """Return an upload request, its body read from `receive`, for an app with test settings."""
    app = FastAPI()
    app.state.settings = make_settings()
    app.state.page_cache = PageCache(0)
    content_type = b"multipart/form-data; boundary=" + boundary
    return Request(
        {"type": "http", "method": "POST", "headers": [(b"content-type", content_type)], "app": app}, receive
    )


@pytest.mark.parametrize("chunk_bytes", [1000, 10_000, 3 * STREAM_WRITE_BYTES])
async def test_streamed(data_dir: Path, monkeypatch: pytest.MonkeyPatch, chunk_bytes: int) -> None:
    """Check that the file is written as it arrives: between chunks, less than `WRITE_BYTES` of it is held in memory.

    The bound holds however the body is chunked, so it's checked as each chunk is asked for, with chunks smaller than
    a write and larger than one.
    """
    monkeypatch.setattr(browl.upload, "WRITE_BYTES", STREAM_WRITE_BYTES)
    content = TURTLE + os.urandom(1 << 20)
    body = FILE_START + content + b"\r\n--b--\r\n"
    chunks = [body[i : i + chunk_bytes] for i in range(0, len(body), chunk_bytes)]
    path = upload_path(data_dir, 1, ".ttl")
    sent = 0
    held: list[int] = []  # how much of the file had arrived but wasn't on disk, each time a chunk was asked for

    async def receive() -> Message:
        nonlocal sent
        arrived = min(max(sent - len(FILE_START), 0), len(content))
        held.append(arrived - (path.stat().st_size if path.exists() else 0))
        chunk = chunks.pop(0)
        sent += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    count = len(chunks)
    runner = await JobRunner.open(make_settings())
    try:
        await receive_upload(asgi_request(receive), runner)
        await runner.wait()
    finally:
        await runner.close()
    assert path.read_bytes() == content
    assert len(held) == count
    assert 0 <= max(held) < STREAM_WRITE_BYTES


async def test_small_chunks(data_dir: Path) -> None:
    """Check that a form fed a few bytes at a time, splitting headers and data across chunks, is stored whole."""
    content = TURTLE * (2 * SNIFF_BYTES // len(TURTLE))  # claimed mid-file, at the checked part's end
    body = (
        b'--boundary\r\nContent-Disposition: form-data; name="reasoner"\r\n\r\nhermit\r\n'
        b'--boundary\r\nContent-Disposition: form-data; name="ontology"; filename="o.ttl"\r\n'
        b"Content-Type: text/turtle\r\n\r\n" + content + b"\r\n--boundary--\r\n"
    )
    chunks = [body[i : i + 7] for i in range(0, len(body), 7)]

    async def receive() -> Message:
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    runner = await JobRunner.open(make_settings())
    try:
        context = await receive_upload(asgi_request(receive, b"boundary"), runner)
        await runner.wait()
    finally:
        await runner.close()
    assert context.reasoner == Reasoner.HERMIT
    assert context.upload == upload_path(data_dir, 1, ".ttl")
    assert context.upload.read_bytes() == content
    assert runner.state.upload_bytes == len(content)
    assert runner.state.stage == JobStage.READY


async def test_client_disconnect(data_dir: Path) -> None:
    """Check that a client disconnecting mid-file fails the job in the uploading stage, saying so."""
    messages: list[Message] = [
        {
            "type": "http.request",
            "body": FILE_START + LONG,
            "more_body": True,
        },
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        return messages.pop(0)

    runner = await JobRunner.open(make_settings())
    try:
        with pytest.raises(UploadError, match="client disconnected"):
            await receive_upload(asgi_request(receive), runner)
    finally:
        await runner.close()
    assert runner.state.failed_stage == JobStage.UPLOADING
    assert "client disconnected" in (runner.state.reason or "")
    assert not upload_path(data_dir, 1, ".ttl").parent.exists()


@pytest.mark.parametrize(("file", "claimed"), [(TURTLE, False), (LONG, True)], ids=["unclaimed", "claimed"])
async def test_stalled(data_dir: Path, monkeypatch: pytest.MonkeyPatch, file: bytes, claimed: bool) -> None:
    """Check that an upload that stops sending data fails and frees the runner; a claimed job fails saying why."""
    monkeypatch.setattr(browl.upload, "IDLE_S", 0.05)
    messages: list[Message] = [{"type": "http.request", "body": FILE_START + file, "more_body": True}]

    async def receive() -> Message:
        if not messages:
            await asyncio.Event().wait()
        return messages.pop(0)

    reason = "the upload stalled: no data arrived for 0.05 s"
    runner = await JobRunner.open(make_settings())
    try:
        with pytest.raises(UploadError) as raised:
            async with asyncio.timeout(5):  # so a stall that isn't caught fails the test rather than hanging it
                await receive_upload(asgi_request(receive), runner)
        assert str(raised.value) == reason
        if claimed:
            assert (runner.state.failed_stage, runner.state.reason) == (JobStage.UPLOADING, reason)
            assert not upload_path(data_dir, 1, ".ttl").parent.exists()
        else:
            assert runner.state.generation is None
        await runner.start()  # the runner is free
    finally:
        await runner.close()


async def test_other_timeout_unmapped(data_dir: Path) -> None:
    """Check that a `TimeoutError` from reading the request isn't reported as the upload stalling."""
    error = TimeoutError("from the server")

    async def receive() -> Message:
        raise error

    runner = await JobRunner.open(make_settings())
    try:
        with pytest.raises(TimeoutError) as raised:
            await receive_upload(asgi_request(receive), runner)
    finally:
        await runner.close()
    assert raised.value is error


@pytest.mark.parametrize("error", [ValueError("bad state"), PermissionError(errno.EACCES, "no access")])
async def test_other_errors_unmapped(data_dir: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    """Check that errors from outside the form's parsing and the file's storage aren't reported as either."""
    messages: list[Message] = [{"type": "http.request", "body": FILE_START + LONG, "more_body": False}]

    async def receive() -> Message:
        return messages.pop(0)

    def claim(*args: object) -> None:
        raise error

    runner = await JobRunner.open(make_settings())
    monkeypatch.setattr(runner._store, "claim", claim)
    try:
        with pytest.raises(type(error)) as raised:
            await receive_upload(asgi_request(receive), runner)
    finally:
        await runner.close()
    assert raised.value is error


async def test_upload_progress_streamed(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the size recorded while a file streams in follows each chunk, not just the claim and the end."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
    file_chunks = [LONG, TURTLE, TURTLE]
    messages = [FILE_START + file_chunks[0], *file_chunks[1:], b"\r\n--b--\r\n"]
    sent = 0
    runner = await JobRunner.open(make_settings())

    async def receive() -> Message:
        nonlocal sent
        if sent:  # the claim is made in the first chunk
            size = sum(map(len, file_chunks[:sent]))
            await until(lambda: runner.state.upload_bytes == size, f"the size recorded to reach {size}")
        sent += 1
        return {"type": "http.request", "body": messages.pop(0), "more_body": bool(messages)}

    try:
        await receive_upload(asgi_request(receive), runner)
        await runner.wait()
    finally:
        await runner.close()
    assert runner.state.upload_bytes == sum(map(len, file_chunks))


@pytest.mark.parametrize(
    ("sample", "syntax"),
    [
        (TURTLE, "Turtle"),
        (b"\xef\xbb\xbf# a comment\n\nPREFIX ex: <http://example.org/>\n", "Turtle"),
        (b"<http://example.org/a> a <http://example.org/B> .", "Turtle"),
        (b"ex:a a ex:B .", None),
        (RDFXML, "RDF/XML"),
        (b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">', "RDF/XML"),
        (
            (
                b'<?xml version="1.0"?>\n<!DOCTYPE rdf:RDF [\n<!ENTITY owl "http://www.w3.org/2002/07/owl#">\n]>\n'
                b"<!-- c -->\n<rdf:RDF"
            ),
            "RDF/XML",
        ),
        (b'<?xml version="1.0"?>\n<!DOCTYPE rdf:RDF [\n<!ENTITY owl "http://www.w3.org/2002/07/owl#">', "RDF/XML"),
        (b'<owl:Ontology rdf:about="http://example.org/onto"/>', "RDF/XML"),
        (b'<?xml version="1.0"?>\n<Ontology xmlns="http://www.w3.org/2002/07/owl#" ontologyIRI="x">', "OWL/XML"),
        (b'<owl:Ontology xmlns:owl="http://www.w3.org/2002/07/owl#" ontologyIRI="x">', "OWL/XML"),
        (OFN, "OWL Functional Syntax"),
        (b"# comment\nOntology (<http://example.org/onto>)", "OWL Functional Syntax"),
        (b'<!DOCTYPE Ontology SYSTEM "o.dtd">\n<Ontology ontologyIRI="[x]">', "OWL/XML"),
        (b'<!DOCTYPE rdf:RDF [<!ENTITY a "b">]>\n<?pi x?>\n<!-- c -->\n<Ontology>', "OWL/XML"),
        (b'<!DOCTYPE rdf:RDF [<!ENTITY a "b">]', "RDF/XML"),
        (b"<!-- unclosed", "RDF/XML"),
        (b"PK\x03\x04", "compressed"),
        (b"", None),
    ],
)
def test_sniff_syntax(sample: bytes, syntax: str | None) -> None:
    """Check the syntax the start of a file is taken to be."""
    assert sniff_syntax(sample) == syntax


@pytest.mark.parametrize(
    "sample",
    [
        b'<?xml version="1.0"?><!DOCTYPE' + b"[]" * 24,  # ~1 s with the old regex; more pairs would hang it, not fail
        b"<!--" * SNIFF_BYTES,
        b"<?" * SNIFF_BYTES,
        b"<!DOCTYPE" * SNIFF_BYTES,
        b"<!DOCTYPE[" + b"]" * SNIFF_BYTES,
        b"#\n" * SNIFF_BYTES,
        b"<" + b"a" * SNIFF_BYTES,
    ],
    ids=["doctype-subsets", "comments", "pis", "doctypes", "subset-ends", "comment-lines", "long-tag"],
)
def test_sniff_syntax_fast(sample: bytes) -> None:
    """Check that no sample makes the check slow: it runs on the event loop, before any job is claimed.

    A backtracking regex once took time exponential in the first sample's `[]` pairs, so a 100-byte upload froze the
    server.
    """
    started = time.perf_counter()
    sniff_syntax(sample[:SNIFF_BYTES])
    assert time.perf_counter() - started < 0.05


@pytest.mark.parametrize(
    ("sample", "syntax"), [(b"ex:a a ex:B .", FileSyntax.TURTLE), (RDFXML, FileSyntax.RDF_XML), (OFN, FileSyntax.OFN)]
)
def test_check_syntax_passes(sample: bytes, syntax: FileSyntax) -> None:
    """Check that a file passes when it looks like its name's syntax, or, as Turtle, isn't distinctive."""
    check_syntax(sample, syntax)


@pytest.mark.parametrize("syntax", [FileSyntax.RDF_XML, FileSyntax.OFN])
def test_check_syntax_indistinct(syntax: FileSyntax) -> None:
    """Check that an RDF/XML or OWL Functional Syntax file must start distinctively."""
    with pytest.raises(UploadError, match="isn't recognizable"):
        check_syntax(b"ex:a a ex:B .", syntax)


def test_upload_progress_shown(client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that while a file uploads, the status shows how much has arrived so far."""
    monkeypatch.setattr(browl.jobs, "PROGRESS_S", 0)
    with client.started_portal().wrap_async_context_manager(
        app.state.jobs.upload(Reasoner.NONE, "big.ttl", "Turtle")
    ) as context:
        context.upload_bytes = 2_500_000
        client.call(app.state.jobs.record_upload_progress, context)
        text = " ".join(client.get(UPLOAD).text.split())
    assert '<span title="2,500,000 bytes">2.5 MB</span> received so far.' in text
    assert "File <code>big.ttl</code>, Turtle" in text

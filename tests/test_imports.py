"""Tests for the imports stage: listing imports, fetching them only from public addresses, and the catalog (A-4)."""

import asyncio
import gzip
import hashlib
import ipaddress
import logging
import socket
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpcore2
import httpx2
import pytest
import rdflib

import browl.imports
from browl.admin import status_context
from browl.enums import FileSyntax, JobStage, Reasoner
from browl.imports import (
    OWL_IMPORTS,
    Fetched,
    FetchError,
    _ImportLines,
    _tags_breaking_turtle,
    catalog_names,
    empty_ontology,
    fetch,
    fetch_client,
    imports_stage,
    invalid_iris_reason,
    is_public,
    list_rdf_imports,
    log_found,
    unsupported_tags_reason,
    write_catalog,
)
from browl.jobs import STATE_DB, JobContext, JobState, JobStore
from browl.jobtypes import ImportResult, StageError, UnregisteredTags
from browl.ofn import FoundTags, InvalidIRIs
from browl.pages import templates
from browl.process import Completed
from browl.rdf import OWL, RDF, RDFS
from browl.robot import reasoning_stage
from browl.settings import Settings
from tests.conftest import find_robot_jar
from tests.helpers import StaticServer, TestClient, make_app, make_settings, served_load, turtle

pytestmark = pytest.mark.anyio

EX = "http://example.org/"


def gz(data: bytes) -> bytes:
    """Return the data gzipped, the same each time (no timestamp)."""
    return gzip.compress(data, mtime=0)


def allow_all(address: object) -> bool:
    """Allow every address, for fetching from the tests' local server."""
    return True


@pytest.fixture
def settings(data_dir: Path, jena_home: Path) -> Settings:
    """Return settings with the tests' Jena and robot.jar."""
    return make_settings({"JENA_HOME": str(jena_home), "ROBOT_JAR": str(find_robot_jar())})


def store_upload(data_dir: Path, content: str, suffix: str = ".ttl") -> Path:
    """Store an upload where the uploading stage would; gzipped if the suffix ends in `.gz`."""
    path = data_dir / "uploads" / "1" / f"ontology{suffix}"
    path.parent.mkdir(parents=True)
    path.write_bytes(gz(content.encode()) if suffix.endswith(".gz") else content.encode())
    return path


def catalog_map(path: Path) -> dict[str, str]:
    """Return a catalog's entries: each name and the file it maps to."""
    namespace = "{urn:oasis:names:tc:entity:xmlns:xml:catalog}"
    return {entry.get("name", ""): entry.get("uri", "") for entry in ET.parse(path).getroot().iter(f"{namespace}uri")}


@pytest.mark.parametrize("size", [1, 5, 100, 10_000])
def test_import_lines(size: int) -> None:
    """Check that `owl:imports` triples are found in N-Triples however it's split, and only as the predicate."""
    lines = [
        f"<{EX}o> <{OWL_IMPORTS}> <{EX}a> .",
        f"_:b0 <{OWL_IMPORTS}> <{EX}b> .",
        f"<{EX}x> <{EX}seeAlso> <{OWL_IMPORTS}> .",
        f'<{EX}o> <{OWL_IMPORTS}> "not an IRI" .',
        f"<{EX}o> <{OWL_IMPORTS}> <{EX}a> .",
    ]
    data = ("\n".join(lines) + "\n").encode()
    found: dict[str, None] = {}
    counts: list[int] = []
    collect = _ImportLines(found, counts.append)
    for start in range(0, len(data), size):
        collect(data[start : start + size])
    assert list(found) == [f"{EX}a", f"{EX}b"]
    assert collect.importers == {f"{EX}o"}
    assert collect.triples == counts[-1] == 5  # each line a triple, counted as it arrives
    assert counts == sorted(counts)


def test_import_lines_skip_long_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a line longer than `MAX_IMPORT_LINE_BYTES` is skipped, unheld, and the lines after it still read."""
    monkeypatch.setattr(browl.imports, "MAX_IMPORT_LINE_BYTES", 100)
    long_line = f"<{EX}o> <{OWL_IMPORTS}> <{EX}{'x' * 300}> .\n".encode()
    data = long_line + f"<{EX}o> <{OWL_IMPORTS}> <{EX}after> .\n".encode()
    found: dict[str, None] = {}
    collect = _ImportLines(found)
    for start in range(0, len(data), 64):
        collect(data[start : start + 64])
    assert list(found) == [f"{EX}after"]


def test_import_lines_declarations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the scan collects annotation properties' declarations too, and none past `MAX_DECLARED`."""
    declares = f"<{RDF}type> <{OWL}AnnotationProperty> ."
    lines = [
        f"<{EX}a> {declares}",
        f"_:b {declares}",
        f"<{EX}b> <{RDF}type> <{OWL}ObjectProperty> .",
        f"<{EX}c> {declares}",
    ]
    data = ("\n".join(lines) + "\n").encode()
    collect = _ImportLines({})
    for start in range(0, len(data), 7):
        collect(data[start : start + 7])
    assert collect.declared == {f"{EX}a", f"{EX}c"}
    monkeypatch.setattr(browl.imports, "MAX_DECLARED", 1)
    collect = _ImportLines({})
    collect(data)
    assert collect.declared is None


def test_import_lines_unicode_spaces() -> None:
    """Check that imports and declarations whose IRIs hold non-ASCII spaces or line separators are found."""
    iris = [f"{EX}a\u00a0b", f"{EX}a\u2028b"]
    lines = [f"<{EX}o> <{OWL_IMPORTS}> <{iri}> ." for iri in iris]
    lines += [f"<{iri}> <{RDF}type> <{OWL}AnnotationProperty> ." for iri in iris]
    found: dict[str, None] = {}
    collect = _ImportLines(found)
    collect(("\n".join(lines) + "\n").encode())
    assert list(found) == iris
    assert collect.declared == set(iris)
    assert collect.invalid_found is None


def ntriple(subject: str, obj: str = f"<{EX}o>") -> str:
    """Return a triple, as Jena writes it, of the subject (an IRI term as written) and object, with predicate ex:p."""
    return f"{subject} <{EX}p> {obj} ."


def check_lines(lines: list[str], size: int = 10_000) -> InvalidIRIs | None:
    """Return the invalid IRIs the scan finds in the lines, as N-Triples arriving in chunks of `size` bytes."""
    return scan_lines(lines, size).invalid_found


def scan_lines(lines: list[str], size: int = 10_000) -> _ImportLines:
    """Return the scan of the lines, as N-Triples arriving in chunks of `size` bytes."""
    data = ("\n".join(lines) + "\n").encode()
    collect = _ImportLines({})
    for start in range(0, len(data), size):
        collect(data[start : start + size])
    return collect


def test_import_lines_iris_clean() -> None:
    """Check that valid IRIs pass, as do strings that hold what looks like an IRI."""
    lines = [ntriple(f"<{EX}a>"), ntriple(f"<{EX}é>", '"plain"'), ntriple(f"<{EX}a>", f'"\\"<a b> \\\\"^^<{EX}d>')]
    assert check_lines(lines) is None


@pytest.mark.parametrize("char", [chr(code) for code in range(0x21)] + list('<>"{}|^`\\\x7f'))
def test_import_lines_iri_escaped(char: str) -> None:
    """Check that each character IRIs don't allow, escaped as Jena writes it, fails, as subject, object or datatype."""
    escaped = f"\\u{ord(char):04X}"
    lines = [
        ntriple(f"<{EX}s{escaped}>"),
        ntriple(f"<{EX}a>", f"<{EX}o{escaped}>"),
        ntriple(f"<{EX}a>", f'"v"^^<{EX}d{escaped}>'),
    ]
    assert check_lines(lines) == InvalidIRIs((f"{EX}s{char}", f"{EX}o{char}", f"{EX}d{char}"), 3)


@pytest.mark.parametrize(
    ("escaped", "found"),
    [
        pytest.param("\\U0000007C", f"{EX}a|b", id="long-escape"),
        pytest.param("\\uD800", f"{EX}a\\uD800b", id="surrogate"),
        pytest.param("\\U00110000", f"{EX}a\\U00110000b", id="past-unicode"),
    ],
)
def test_import_lines_iri_odd_escapes(escaped: str, found: str) -> None:
    r"""Check that a `\U` escape is unescaped and checked, and one that stands for no character fails, still escaped."""
    assert check_lines([ntriple(f"<{EX}a{escaped}b>")]) == InvalidIRIs((found,), 1)


@pytest.mark.parametrize("char", [chr(code) for code in range(0x14, 0x20)])
def test_import_lines_iri_raw_control(char: str) -> None:
    """Check that U+0014 to U+001F, which Jena writes unescaped in an IRI, fail."""
    assert check_lines([ntriple(f"<{EX}a{char}b>")]) == InvalidIRIs((f"{EX}a{char}b",), 1)


def test_import_lines_escaped_literal() -> None:
    """Check that escapes and control characters in literals aren't taken for IRIs'."""
    lines = [
        ntriple(f"<{EX}a>", '"C:\\\\users\\\\Ursula"'),  # `\u` and `\U`, escaped backslashes
        ntriple(f"<{EX}a>", '"x\x01y\x15z\\u0000|<b>"@en'),
        ntriple(f"<{EX}a>", f'"\\u007C"^^<{EX}d>'),
    ]
    assert check_lines(lines) is None


def test_import_lines_language_tag() -> None:
    """Check that a language tag, which Jena writes as RDF/XML gives it, isn't searched for IRIs; the next line is."""
    lines = [ntriple(f"<{EX}a>", '"x"@en <a b>'), ntriple(f"<{EX}a>", '"x"@en" <a b>')]
    assert check_lines(lines) is None
    assert check_lines([*lines, ntriple(f"<{EX}c|d>")]) == InvalidIRIs((f"{EX}c|d",), 1)


def test_import_lines_language_tag_long() -> None:
    """Check that a long tag of backslashes and quotes is scanned quickly, not in quadratic time."""
    line = ntriple(f"<{EX}a>", '"x"@en' + '\\"' * 100_000)
    assert len(line) < browl.imports.MAX_IMPORT_LINE_BYTES
    start = time.process_time()
    assert check_lines([line], 1 << 20) is None
    assert time.process_time() - start < 1


@pytest.mark.parametrize("size", [1, 3, 7, 64])
def test_import_lines_iri_across_chunks(size: int) -> None:
    """Check that a bad IRI is found however the N-Triples is split, an escape or a line across chunks, once each."""
    bad = f"<{EX}a\\u007Cb>"
    lines = [ntriple(f"<{EX}x>"), ntriple(bad), ntriple(f"<{EX}y>", bad), ntriple(f"<{EX}c\x1fd>")]
    assert check_lines(lines, size) == InvalidIRIs((f"{EX}a|b", f"{EX}c\x1fd"), 2)


def test_import_lines_iri_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that distinct bad IRIs are counted up to one more than `MAX_INVALID_COUNTED`, the first few kept."""
    monkeypatch.setattr(browl.imports, "MAX_INVALID_COUNTED", 3)
    lines = [ntriple(f"<{EX}{number}\\u007C>") for number in range(10)]
    assert check_lines(lines) == InvalidIRIs((f"{EX}0|", f"{EX}1|", f"{EX}2|"), 4)


def test_import_lines_long_iris_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that long bad IRIs are counted, each once, but none kept whole: a hostile import's could be huge (S1)."""
    monkeypatch.setattr(browl.imports, "MAX_INVALID_COUNTED", 5)
    long = [f"{EX}{number}{'x' * 1000}\\u007C" for number in range(4)]
    lines = [ntriple(f"<{iri}>") for iri in long + long]
    collect = _ImportLines({})
    collect(("\n".join(lines) + "\n").encode())
    found = collect.invalid_found
    assert found is not None and found.count == 4
    assert [len(example) for example in found.examples] == [browl.imports.SHOWN_CHARS + 1] * 4
    assert found.examples[0] == f"{EX}0{'x' * 1000}"[: browl.imports.SHOWN_CHARS + 1]
    assert collect._invalid._digests == {
        hashlib.sha256(f"{EX}{number}{'x' * 1000}|".encode()).digest() for number in range(4)
    }
    assert not any(len(iri) > browl.imports.MAX_CHECKED_BYTES for iri in collect._checked)
    assert f"<{EX}p>".encode() in collect._checked


@pytest.mark.parametrize(
    ("line", "found"),
    [
        pytest.param(ntriple(f"<{EX}a>", f'"{"x" * 300}"@en'), None, id="literal"),
        pytest.param(ntriple(f"<{EX}a>", f'"{"x\\u0001" * 60}"'), None, id="escaped-literal"),
        pytest.param(ntriple(f"<{EX}a>", f'"{"x>" * 150}" '), None, id="literal-ends-in-bracket"),
        pytest.param(ntriple(f"<{EX}a\\u007Cb>", f'"{"x" * 300}"@en'), InvalidIRIs((f"{EX}a|b",), 1), id="head"),
        pytest.param(ntriple(f"<{EX}a>", f'"{"<x>" * 100}"^^<{EX}d\\u005E>'), InvalidIRIs((f"{EX}d^",), 1), id="tail"),
        pytest.param(
            ntriple(f"<{EX}{'s' * 300}>"),
            InvalidIRIs(unchecked=f"an IRI longer than 60 bytes, in a line starting '<{EX}{'s' * 40}'"),
            id="long-subject",
        ),
        pytest.param(
            ntriple(f"<{EX}a>", f"<{EX}{'o' * 300}>"),
            InvalidIRIs(unchecked=f"an IRI longer than 60 bytes, in a line ending '{'o' * 57}> .'"),
            id="long-object",
        ),
        pytest.param(
            ntriple(f"<{EX}{'s' * 37}\\u0041{'s' * 300}>"),  # `A`, valid, so the line read whole passes
            InvalidIRIs(unchecked=f"an IRI longer than 60 bytes, in a line starting '<{EX}{'s' * 37}\\\\u0'"),
            id="cut-in-escape",
        ),
        pytest.param(
            f"_:{'b' * 300} <{EX}p> <{EX}o> .",
            InvalidIRIs(unchecked=f"a line that isn't an N-Triples triple browl can check, starting '_:{'b' * 58}'"),
            id="long-blank-node",
        ),
        pytest.param(
            f'<{EX}a> <{EX}p> <<( <{EX}s> <{EX}p> "{"x" * 300}" )>> .',
            InvalidIRIs(
                unchecked=f"a line that isn't an N-Triples triple browl can check, ending '{'x' * 53}\" )>> .'"
            ),
            id="triple-term",
        ),
    ],
)
def test_import_lines_iris_long_line(monkeypatch: pytest.MonkeyPatch, line: str, found: InvalidIRIs | None) -> None:
    """Check that a line too long to read has the IRIs at its ends checked, and one too long to keep fails the check.

    The lines after it are still checked. A long line that arrives whole, in one chunk, is checked whole.
    """
    monkeypatch.setattr(browl.imports, "MAX_IMPORT_LINE_BYTES", 150)
    monkeypatch.setattr(browl.imports, "KEPT_LINE_BYTES", 60)
    for size in (1, 7, 64):
        assert check_lines([ntriple(f"<{EX}x>"), line, ntriple(f"<{EX}z>")], size) == found
    whole = None if found is None or found.unchecked is not None else found
    assert check_lines([ntriple(f"<{EX}x>"), line, ntriple(f"<{EX}z>")], 10_000) == whole
    after = check_lines([line, ntriple(f"<{EX}y\\u0020>")], 64)
    assert after is not None and after.examples[-1] == f"{EX}y "


def test_import_lines_triple_term() -> None:
    """Check that the IRIs in an RDF 1.2 triple term are checked too."""
    line = f"<{EX}a> <{EX}p> <<( <{EX}s\\u0020> <{EX}p> <{EX}o> )>> ."
    assert check_lines([line]) == InvalidIRIs((f"{EX}s ",), 1)


@pytest.mark.parametrize("bad", ["x#b#c", "%zz", "[x]"])
def test_import_lines_iri_structure(bad: str) -> None:
    """Check that an IRI whose characters Turtle allows, but that isn't valid, fails."""
    assert check_lines([ntriple(f"<{EX}{bad}>")]) == InvalidIRIs((f"{EX}{bad}",), 1)


def test_import_lines_iris_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that IRIs past `MAX_CHECKED_KEPT` are still checked, and an invalid one seen again counted once."""
    monkeypatch.setattr(browl.imports, "MAX_CHECKED_KEPT", 3)
    lines = [ntriple(f"<{EX}{number % 5}|>") for number in range(20)]
    assert check_lines(lines, 50) == InvalidIRIs(tuple(f"{EX}{number}|" for number in range(5)), 5)


def test_import_lines_checked_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the IRIs remembered stay within `MAX_CHECKED_KEPT`, however many arrive."""
    monkeypatch.setattr(browl.imports, "MAX_CHECKED_KEPT", 5)
    collect = _ImportLines({})
    sizes = []
    for number in range(50):
        collect((ntriple(f"<{EX}s{number}>", f"<{EX}o{number}>") + "\n").encode())
        sizes.append(len(collect._checked))
    assert max(sizes) == 5  # so IRIs are remembered, too


def test_log_found(caplog: pytest.LogCaptureFixture) -> None:
    """Check that the log says whose the invalid IRIs are, and lists all the upload's, but only an import's first."""
    invalid = InvalidIRIs(tuple(f"{EX}{number}|" for number in range(12)), 12)
    assert "/11|" not in invalid_iris_reason(invalid, upload=True)
    log_found("Invalid IRIs", invalid, None)
    log_found("Invalid IRIs", invalid, f"{EX}import")
    upload, imported = (record.getMessage() for record in caplog.records)
    quoted = [f"'{iri}'" for iri in invalid.examples]
    assert upload == f"Invalid IRIs in the upload: {', '.join(quoted)}"
    assert imported == f"Invalid IRIs in import {EX}import: {', '.join(quoted[:10])}"


@pytest.mark.parametrize(
    ("invalid", "upload", "reason"),
    [
        (
            InvalidIRIs((f"{EX}a|b", f"{EX}c^d", f"{EX}{'x' * 200}"), 4),
            True,
            (
                "invalid IRIs: the uploaded file holds 4 IRIs not valid by RFC 3987: 'http://example.org/a|b',"
                f" 'http://example.org/c^d', 'http://example.org/{'x' * 81}…', and 1 more."
                " Correct the IRIs, and upload it again."
            ),
        ),
        (
            InvalidIRIs(tuple(f"{EX}{number}|" for number in range(12)), 12),
            True,
            (
                "invalid IRIs: the uploaded file holds 12 IRIs not valid by RFC 3987: "
                + ", ".join(f"'http://example.org/{number}|'" for number in range(10))
                + ", and 2 more. Correct the IRIs, and upload it again."
            ),
        ),
        (
            InvalidIRIs((f"{EX}a|b", f"{EX}c^d"), 2),
            False,
            "invalid IRIs: it holds 2 IRIs not valid by RFC 3987: 'http://example.org/a|b', and 1 more",
        ),
        (
            InvalidIRIs((f"{EX}a\x01",), 1001, "an IRI longer than 65,536 bytes, in a line starting '<…'"),
            False,
            (
                "invalid IRIs: it holds more than 1,000 IRIs not valid by RFC 3987: 'http://example.org/a\\x01',"
                " and more; and it holds an IRI longer than 65,536 bytes, in a line starting '<…', which"
                " browl can't check"
            ),
        ),
        (
            InvalidIRIs(count=0, unchecked="an IRI longer than 65,536 bytes, in a line ending '…>'"),
            True,
            (
                "invalid IRIs: the uploaded file holds an IRI longer than 65,536 bytes, in a line ending '…>', which"
                " browl can't check. Correct the IRIs, and upload it again."
            ),
        ),
    ],
)
def test_invalid_iris_reason(invalid: InvalidIRIs, upload: bool, reason: str) -> None:
    """Check the reasons a document with bad IRIs fails the load, or is dropped: how many, and the first few."""
    assert invalid_iris_reason(invalid, upload=upload) == reason


@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_import_lines_tags(size: int) -> None:
    """Check that tags are collected, without RDF 1.2's base directions and triple terms, and IRIs beside them found."""
    lines = [
        ntriple(f"<{EX}a>", '"x"@en'),
        ntriple(f"<{EX}a>", '"\\"@en_US"@zh-Hant-TW'),  # one in a string isn't a tag
        ntriple(f"<{EX}a>", '"x"@ar--rtl'),
        ntriple(f"<{EX}a>", f'<<( <{EX}s> <{EX}p> <<( <{EX}s> <{EX}p> "x"@fr )>> )>>'),
        ntriple(f"<{EX}a>", f'<<( <{EX}s> <{EX}p> "x"@he--rtl )>>'),
        ntriple(f"<{EX}a|b>", '"x"@en'),
    ]
    scan = scan_lines(lines, size)
    assert scan.tags == {"en", "zh-Hant-TW", "ar", "fr", "he"}
    assert scan.unsupported_found is None
    assert scan.invalid_found == InvalidIRIs((f"{EX}a|b",), 1)


@pytest.mark.parametrize(
    ("written", "tag"),
    [
        pytest.param("en_US", "en_US", id="underscore"),
        pytest.param("de-1996", "de-1996", id="variant"),
        pytest.param("a1--ltr", "a1", id="direction"),
        pytest.param("a1--rtl", "a1", id="right-to-left"),
        pytest.param("a1 )>>", "a1", id="triple term"),
        pytest.param("a1 )>> )>>", "a1", id="nested triple terms"),
        pytest.param(" en ", " en ", id="spaces"),
        pytest.param('e"n', 'e"n', id="quote"),
        pytest.param("en <a b>", "en <a b>", id="IRI"),
        pytest.param("en\n<a b>", "en\n<a b>", id="line break"),
        pytest.param("en\n\n<a b>\n", "en\n\n<a b>\n", id="line breaks"),
    ],
)
def test_import_lines_unsupported_tag(written: str, tag: str) -> None:
    """Check that an unsupported tag is found once, whole, whatever it holds, with no invalid IRI found in it."""
    scan = scan_lines([ntriple(f"<{EX}a>", f'"x"@{written}')] * 2 + [ntriple(f"<{EX}a>", '"x"@en')])
    assert scan.unsupported_found == FoundTags((tag,), 1)
    assert scan.invalid_found is None
    assert scan.tags == {"en"}


def test_import_lines_tags_long_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the tag at the end of a line too long to hold is checked."""
    monkeypatch.setattr(browl.imports, "MAX_IMPORT_LINE_BYTES", 100)
    monkeypatch.setattr(browl.imports, "KEPT_LINE_BYTES", 60)
    scan = scan_lines([ntriple(f"<{EX}a>", f'"{"x" * 300}"@{tag}') for tag in ("en", "en_US")], 50)
    assert scan.tags == {"en"}
    assert scan.unsupported_found == FoundTags(("en_US",), 1)


def test_import_lines_tags_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the limits on the supported tags kept, and on the unsupported ones counted and quoted."""
    monkeypatch.setattr(browl.imports, "MAX_TAGS_KEPT", 2)
    monkeypatch.setattr(browl.imports, "MAX_INVALID_COUNTED", 3)
    tags = ["en", "fr", "de", *(f"{number}{'x' * 200}" for number in range(6))]
    scan = scan_lines([ntriple(f"<{EX}a>", f'"x"@{tag}') for tag in tags])
    assert scan.tags == {"en", "fr"}
    assert scan.unsupported_found == FoundTags(tuple(f"{number}{'x' * 100}" for number in range(3)), 4)


def test_import_lines_tag_cut_off() -> None:
    """Check that a tag is shown as cut off at its line break, if the rest of it hasn't arrived with it."""
    scan = scan_lines([ntriple(f"<{EX}a>", '"x"@en\nb')], 1)
    assert scan.unsupported_found == FoundTags(("en\n",), 1)


@pytest.mark.parametrize("piece", [" )>>", " .x", "\n", "--ltr", '"', "a-", "<"])
def test_import_lines_tag_linear(piece: str) -> None:
    """Check that a long crafted tag is checked in linear time: quadratic would take minutes."""
    start = time.perf_counter()
    scan = scan_lines([ntriple(f"<{EX}a>", f'"x"@en{piece * 200_000}!')], 2**16)
    assert time.perf_counter() - start < 5
    assert scan.unsupported_found is not None


@pytest.mark.parametrize(
    ("found", "upload", "reason"),
    [
        pytest.param(
            FoundTags(("en_US",), 1),
            True,
            "unsupported language tags: the uploaded file holds a language tag browl doesn't support: 'en_US'. browl"
            " supports a language's code of 2 or 3 letters, which an extended language, a script and a region may"
            " follow, in that order, e.g. 'en', 'en-US', 'zh-yue' or 'zh-Hant-TW'. Correct the tags, and upload it"
            " again.",
            id="upload",
        ),
        pytest.param(
            FoundTags(("en_US", "a1"), 2),
            False,
            "unsupported language tags: it holds 2 language tags browl doesn't support: 'en_US', and 1 more",
            id="import",
        ),
    ],
)
def test_unsupported_tags_reason(found: FoundTags, upload: bool, reason: str) -> None:
    """Check the reasons an upload fails, and an import is dropped, for unsupported language tags."""
    assert unsupported_tags_reason(found, upload=upload) == reason


@pytest.mark.parametrize("syntax", ["N-Triples", "Turtle"])
def test_riot_iri_escapes(jena_home: Path, tmp_path: Path, syntax: str) -> None:
    """Pin which characters Jena's N-Triples writer escapes in an IRI, which `_NT_TERMS` relies on.

    Each ASCII character is read in an IRI as an escape, and a few that Turtle doesn't allow raw too, with a warning.
    """
    path = tmp_path / "chars.ttl"
    raw = "|^{}`" if syntax == "Turtle" else ""
    lines = [ntriple(f"<{EX}a\\u{code:04X}b>") for code in range(0x80)] + [ntriple(f"<{EX}raw{char}>") for char in raw]
    path.write_text("\n".join(lines) + "\n")
    riot = [str(jena_home / "bin" / "riot"), f"--syntax={syntax}", "--output=nt", str(path)]
    written = subprocess.run(riot, check=True, capture_output=True).stdout.decode().split("\n")[:-1]
    assert len(written) == len(lines)
    escaped = {chr(code) for code in range(0x80) if f"<{EX}a\\u{code:04X}b>" in written[code]}
    unescaped = {chr(code) for code in range(0x80) if f"<{EX}a{chr(code)}b>" in written[code]}
    assert escaped == {chr(code) for code in [*range(0x14), 0x20, 0x7F]} | set('"<>\\^`{|}')
    assert unescaped == {chr(code) for code in range(0x80)} - escaped
    assert written[0x80:] == [ntriple(f"<{EX}raw\\u{ord(char):04X}>") for char in raw]


async def test_rdf_imports(settings: Settings, tmp_path: Path) -> None:
    """Check that `riot` lists the imports of Turtle and RDF/XML, with relative IRIs resolved."""
    ttl = tmp_path / "o.ttl"
    ttl.write_text(turtle(f"{EX}o", f"{EX}a", "rel.owl"))
    listing = await list_rdf_imports(ttl, FileSyntax.TURTLE, settings)
    assert listing.imports == [f"{EX}a", (tmp_path / "rel.owl").as_uri()]
    assert listing.names == {f"{EX}o"}
    assert listing.declared == frozenset()
    rdf = tmp_path / "o.rdf"
    rdf.write_text(
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:owl="http://www.w3.org/2002/07/owl#">'
        f'<owl:Ontology rdf:about="{EX}o"><owl:imports rdf:resource="{EX}b"/></owl:Ontology></rdf:RDF>'
    )
    assert (await list_rdf_imports(rdf, FileSyntax.RDF_XML, settings)).imports == [f"{EX}b"]


async def test_rdf_imports_unicode_spaces(settings: Settings, tmp_path: Path) -> None:
    """Check that imports whose IRIs hold a non-ASCII space or line separator are listed, as `riot` writes them."""
    iris = [f"{EX}a\u00a0b", f"{EX}a\u2028b"]
    path = tmp_path / "o.ttl"
    path.write_text(turtle(f"{EX}o", *iris))
    listing = await list_rdf_imports(path, FileSyntax.TURTLE, settings)
    assert sorted(listing.imports) == iris
    assert listing.invalid_iris is None


def rdf_xml(*tags: str) -> str:
    """Return an RDF/XML document with a literal for each language tag, given as XML writes it."""
    literals = "".join(f'<ex:p xml:lang="{tag}">x{number}</ex:p>' for number, tag in enumerate(tags))
    return (
        f'<rdf:RDF xmlns:rdf="{RDF}" xmlns:ex="{EX}"><rdf:Description rdf:about="{EX}a">{literals}'
        "</rdf:Description></rdf:RDF>"
    )


@pytest.mark.parametrize(
    ("written", "tag"),
    [
        pytest.param("en_US", "en_US", id="underscore"),
        pytest.param("en &lt;a b&gt;", "en <a b>", id="IRI"),
        pytest.param("en&#10;&lt;a b&gt;", "en\n<a b>", id="line break"),
        pytest.param(f"en .&#10;&lt;{EX}s&gt; &lt;{EX}p&gt; &lt;{EX}o&gt;", "en .", id="triple"),
        pytest.param("en )&gt;&gt;", "en )>>", id="triple term"),
        pytest.param("en--ltr", "en--ltr", id="direction"),
        pytest.param("en-x-mine", "en-x-mine", id="private use"),
    ],
)
async def test_rdf_xml_unsupported_tag(settings: Settings, tmp_path: Path, written: str, tag: str) -> None:
    """Check that an unsupported RDF/XML tag, which `riot` writes as it is, is found, and not searched for IRIs.

    Some leave valid N-Triples, so only `riot`'s warning tells.
    """
    path = tmp_path / "o.rdf"
    path.write_text(rdf_xml("en-US", written))
    listing = await list_rdf_imports(path, FileSyntax.RDF_XML, settings)
    assert listing.unsupported_tags == FoundTags((tag,), 1)
    assert listing.invalid_iris is None


async def test_rdf_xml_cut_tag(settings: Settings, tmp_path: Path) -> None:
    """Check that a tag whose line break is followed by what looks like a triple's end is found, up to there."""
    path = tmp_path / "o.rdf"
    path.write_text(rdf_xml(f"en&#10;&lt;{EX}s&gt; .&#10;&lt;{EX}s&gt; &lt;{EX}p&gt; &quot;x&quot;@fr"))
    listing = await list_rdf_imports(path, FileSyntax.RDF_XML, settings)
    assert listing.unsupported_tags == FoundTags((f"en\n<{EX}s>",), 1)


def test_import_lines_warned_tag() -> None:
    """Check that a tag `riot` warned of is found if the N-Triples show none, and else left to what they show."""
    warning = "18:09:21 WARN  riot            :: [line: 1, col: 155] Language not valid: en ."
    scan = scan_lines([ntriple(f"<{EX}a>", '"x"@en')])
    scan.on_warning("18:09:21 WARN  riot            :: [line: 1, col: 155] Bad IRI: <en_US>")
    assert scan.unsupported_found is None
    scan.on_warning(warning)
    assert scan.unsupported_found == FoundTags(("en .",), 1)
    scan = scan_lines([ntriple(f"<{EX}a>", '"x"@en_US')])
    scan.on_warning(warning)
    assert scan.unsupported_found == FoundTags(("en_US",), 1)


async def test_rdf_xml_supported_tags(settings: Settings, tmp_path: Path) -> None:
    """Check that `riot` warns of none of the tags browl accepts, and that those not registered are listed."""
    path = tmp_path / "o.rdf"
    path.write_text(rdf_xml("en", "EN-us", "zh-yue-Hant-HK", "es-419", "qab", "en-Latm-YY", "jp", "en-yue"))
    listing = await list_rdf_imports(path, FileSyntax.RDF_XML, settings)
    assert listing.unsupported_tags is None
    assert listing.unregistered_tags == FoundTags(("en-yue", "jp"), 2)


async def test_upload_unsupported_tag(settings: Settings, data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that an RDF/XML upload with `xml:lang="en_US"` fails, quoting the tag, which is logged too."""
    context = JobContext(1, settings, upload=store_upload(data_dir, rdf_xml("en", "en_US", "de-1996"), ".rdf"))
    with pytest.raises(StageError, match=r"holds 2 language tags browl doesn't support: 'en_US', 'de-1996'\."):
        await imports_stage(context)
    assert "Unsupported language tags in the upload: 'en_US', 'de-1996'" in caplog.text


async def test_upload_invalid_iri_and_tag(settings: Settings, data_dir: Path) -> None:
    """Check that an upload with an invalid IRI and an unsupported tag fails with both reasons."""
    content = turtle(f"{EX}o", extra=f'<{EX}a#b#c> <{EX}p> "x"@de-1996 .')
    context = JobContext(1, settings, upload=store_upload(data_dir, content))
    with pytest.raises(StageError, match=r"^invalid IRIs: .* Also, unsupported language tags: .*'de-1996'"):
        await imports_stage(context)


async def test_import_invalid_iri_and_tag(site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that an import with an invalid IRI and an unsupported tag is dropped with both reasons."""
    bad = site.page("/bad.ttl", f'<{EX}a#b#c> <{EX}p> "x"@de-1996 .\n')
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", bad)))
    await imports_stage(context, allow_all)
    [result] = context.imports
    assert result.reason == (
        f"invalid IRIs: it holds an IRI not valid by RFC 3987: '{EX}a#b#c'; unsupported language tags: it holds a"
        " language tag browl doesn't support: 'de-1996'"
    )


async def test_unregistered_tags_limit(settings: Settings, data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a warning lists a document's first ten unregistered tags, with how many there are, and logs them."""
    tags = [f"en-yue-{region}" for region in ("AT", "BE", "CH", "DE", "ES", "FR", "GB", "HK", "IT", "JP", "KR", "LU")]
    content = turtle(f"{EX}o", extra="".join(f'<{EX}a> <{EX}p> "x"@{tag} . ' for tag in tags))
    context = JobContext(1, settings, upload=store_upload(data_dir, content))
    await imports_stage(context)
    assert context.unregistered_tags == [UnregisteredTags(None, tuple(tags[:10]), 12)]
    assert f"Unregistered language tags in the upload: {', '.join(map(repr, tags))}" in caplog.text


@pytest.mark.parametrize(
    ("tags", "found"),
    [
        pytest.param(("en_US",), ("en_US",), id="underscore"),
        pytest.param(("en-",), ("en-",), id="ends in a hyphen"),
        pytest.param(("a1",), ("a1",), id="digit in the language"),
        pytest.param(("en", "de-1996", "en_US", "en_US", "a1"), ("de-1996", "en_US", "a1"), id="all unsupported"),
    ],
)
@pytest.mark.parametrize("suffix", [".ttl", ".ttl.gz", ".ofn"])
async def test_upload_tag_turtle_forbids(
    java: None, settings: Settings, data_dir: Path, suffix: str, tags: tuple[str, ...], found: tuple[str, ...]
) -> None:
    """Check that a Turtle or OFN upload with a tag Turtle's grammar forbids fails with its unsupported tags quoted."""
    if suffix == ".ofn":
        # In order, as the OWLAPI sorts what it writes.
        labels = "\n".join(
            f'AnnotationAssertion(<{RDFS}label> <{EX}a{number}> "x"@{tag})' for number, tag in enumerate(tags)
        )
        content = f"Ontology(<{EX}o>\n{labels}\n)\n"
        found = tuple(tag.lower() for tag in found)  # as the OWLAPI reads them
    else:
        content = turtle(f"{EX}o", extra="".join(f'<{EX}a> <{EX}p> "x"@{tag} . ' for tag in tags))
    upload = store_upload(data_dir, content, suffix)
    with pytest.raises(StageError) as failed:
        await imports_stage(JobContext(1, settings, upload=upload))
    assert str(failed.value) == unsupported_tags_reason(FoundTags(found, len(found)), upload=True)


async def test_import_tag_turtle_forbids(site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that a Turtle import with a tag Turtle's grammar forbids is dropped for it."""
    bad = site.page("/bad.ttl", f'<{EX}a> <{EX}p> "x"@en_US .\n')
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", bad)))
    await imports_stage(context, allow_all)
    assert [result.reason for result in context.imports] == [
        "unsupported language tags: it holds a language tag browl doesn't support: 'en_US'"
    ]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param('<x:a> <x:p> "x"@de-1996 ; ; <y> .', id="tag Turtle allows"),
        pytest.param('<x:a> <x:p> \'x\'@en, """say "y"@en_US"""@ar--rtl.\n<x:a> <b', id="in a string"),
        pytest.param('# "x"@en_US\n<x:a> <http://e/"x"@en_US> <b', id="in a comment and an IRI"),
        pytest.param('@prefix x: <x:> . x:a x:p "unended .\n@prefix y_1: <y:> .', id="string with no end"),
    ],
)
async def test_turtle_parse_error_not_tags(settings: Settings, tmp_path: Path, content: str) -> None:
    """Check that a parse error that isn't due to a language tag is given as it is."""
    path = tmp_path / "o.ttl"
    path.write_text(content)
    with pytest.raises(StageError, match=r"^parse error: Jena couldn't read o\.ttl as Turtle"):
        await list_rdf_imports(path, FileSyntax.TURTLE, settings)


@pytest.mark.parametrize(
    "content",
    [b"\x1f\x8bnot gzip", gzip.compress(b'<x:a> <x:p> "x"@en_US .' * 99, mtime=0)[:-20]],
    ids=["not-gzip", "cut-short"],
)
def test_tags_breaking_turtle_corrupt(tmp_path: Path, content: bytes) -> None:
    """Check that a corrupt gzipped document, or one cut short, isn't searched for tags."""
    path = tmp_path / "o.ttl.gz"
    path.write_bytes(content)
    assert _tags_breaking_turtle(path) is None


def test_tags_breaking_turtle_strings(tmp_path: Path) -> None:
    """Check that tags are found after each kind of string Turtle has, and before each kind of token."""
    path = tmp_path / "o.ttl"
    path.write_text(
        """<x:a> <x:p> 'x'@a_1, "x\\"" @a_2;<x:p> \'\'\'it's\n\'\'\'@a_3], \"\"\"say "x"\n\"\"\"@a_4--ltr.\n"""
        """<x:b> <x:p> "x"@a_5#"x"@a_6\n, "x"@a_7. <x:c#"> <x:p> "x"@a_8"""
    )
    assert _tags_breaking_turtle(path) == FoundTags(tuple(f"a_{number}" for number in (1, 2, 3, 4, 5, 7, 8)), 7)


def test_tags_breaking_turtle_cut(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Check that a tag cut off where the search ends isn't taken as it is."""
    path = tmp_path / "o.ttl"
    path.write_text(start := '<x:a> <x:p> "x"@en-')
    assert _tags_breaking_turtle(path) == FoundTags(("en-",), 1)
    monkeypatch.setattr(browl.imports, "MAX_TURTLE_SCANNED", len(start))
    path.write_text(f"{start}US .")
    assert _tags_breaking_turtle(path) is None


@pytest.mark.parametrize("piece", ['"', "'", '"""', '\\"""', "'''", "<", "#", '"@', '"x"@', " ", '""@a\n', "\\"])
def test_tags_breaking_turtle_linear(tmp_path: Path, piece: str) -> None:
    """Check that crafted Turtle is searched in linear time: quadratic would take minutes."""
    path = tmp_path / "o.ttl"
    path.write_text('"""' + piece * 500_000)
    path_plain = tmp_path / "p.ttl"
    path_plain.write_text(piece * 500_000)
    start = time.perf_counter()
    _tags_breaking_turtle(path)
    _tags_breaking_turtle(path_plain)
    assert time.perf_counter() - start < 10


async def test_import_tags(site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that an unsupported tag drops an import, and an unregistered one is loaded, with a warning."""
    bad = site.page("/bad.rdf", rdf_xml("en_US"), "application/rdf+xml")
    odd = site.page("/odd.rdf", rdf_xml("jp"), "application/rdf+xml")
    fine = site.page("/fine.rdf", rdf_xml("en"), "application/rdf+xml")
    content = turtle(f"{EX}o", bad, odd, fine, extra=f'<{EX}a> <{EX}p> "x"@en-yue .')
    context = JobContext(1, settings, upload=store_upload(data_dir, content))
    await imports_stage(context, allow_all)
    reasons = {result.iri: result.reason for result in context.imports}
    assert reasons == {
        bad: "unsupported language tags: it holds a language tag browl doesn't support: 'en_US'",
        odd: None,
        fine: None,
    }
    assert context.unregistered_tags == [UnregisteredTags(None, ("en-yue",), 1), UnregisteredTags(odd, ("jp",), 1)]


async def test_ofn_tags(java: None, settings: Settings, data_dir: Path) -> None:
    """Check that an OFN upload's tags are checked, in the Turtle it's converted to."""
    labels = "\n".join(f'AnnotationAssertion(<{RDFS}label> <{EX}a> "x"@{tag})' for tag in ("en", "jp", "de-1996"))
    context = JobContext(1, settings, upload=store_upload(data_dir, f"Ontology(<{EX}o>\n{labels}\n)\n", ".ofn"))
    with pytest.raises(StageError, match="holds a language tag browl doesn't support: 'de-1996'"):
        await imports_stage(context)


async def test_ofn_unregistered_tag(java: None, settings: Settings, data_dir: Path) -> None:
    """Check that an OFN upload's unregistered tag is loaded, with a warning."""
    content = f'Ontology(<{EX}o>\nAnnotationAssertion(<{RDFS}label> <{EX}a> "x"@jp)\n)\n'
    context = JobContext(1, settings, upload=store_upload(data_dir, content, ".ofn"))
    await imports_stage(context)
    assert context.unregistered_tags == [UnregisteredTags(None, ("jp",), 1)]


async def test_rdf_parse_error(settings: Settings, tmp_path: Path) -> None:
    """Check that a document Jena can't parse fails, quoting Jena's error."""
    path = tmp_path / "o.ttl"
    path.write_text("<a> <b> .\n")
    with pytest.raises(StageError, match=r"^parse error: Jena couldn't read o.ttl as Turtle:\n(.|\n)*ERROR riot"):
        await list_rdf_imports(path, FileSyntax.TURTLE, settings)


@pytest.mark.parametrize(
    ("completed", "match"),
    [
        (Completed(None, timed_out=True), r"^time limit: listing imports \(riot\) took longer than 14400 s$"),
        (Completed(None, out_of_space=True), r"^disk space: .* while listing imports \(riot\) ran$"),
    ],
)
async def test_riot_limits(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completed: Completed, match: str
) -> None:
    """Check that `riot` stopped at a limit fails the stage, saying which."""

    async def run_process(*args: object, **kwargs: object) -> Completed:
        return completed

    monkeypatch.setattr(browl.imports, "run_process", run_process)
    with pytest.raises(StageError, match=match):
        await list_rdf_imports(tmp_path / "o.ttl", FileSyntax.TURTLE, settings)


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("8.8.8.8", True),
        ("2606:4700::1111", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("fe80::1", False),
        ("fc00::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:8.8.8.8", True),
        ("2002:7f00:1::", False),  # 6to4 for 127.0.0.1
        ("2002:0808:0808::", False),  # 6to4 isn't globally reachable, whatever it embeds
        ("64:ff9b::a9fe:a9fe", False),  # NAT64 for 169.254.169.254
        ("64:ff9b::808:808", True),
        ("::7f00:1", False),  # IPv4-compatible 127.0.0.1
        ("::808:808", True),
        ("::ffff:0:a9fe:a9fe", False),  # IPv4-translated 169.254.169.254
        ("::ffff:0:808:808", True),
        ("fec0::1", False),  # deprecated site-local
    ],
)
def test_is_public(address: str, public: bool) -> None:
    """Check which addresses imports may be fetched from."""
    assert is_public(ipaddress.ip_address(address)) is public


@pytest.mark.parametrize(
    ("iri", "names"),
    [
        (f"{EX}a", [f"{EX}a"]),
        ("file:///x/y.owl", ["file:///x/y.owl", "file:/x/y.owl", "file://localhost/x/y.owl"]),
        ("file:/x/y.owl", ["file:/x/y.owl", "file:///x/y.owl", "file://localhost/x/y.owl"]),
        ("y.owl", ["y.owl"]),
    ],
)
def test_catalog_names(iri: str, names: list[str]) -> None:
    """Check that a file IRI is listed in every spelling the OWLAPI or Jena may give it."""
    assert catalog_names(iri) == names


def test_catalog_skips_iri_xml_cant_hold(tmp_path: Path) -> None:
    """Check that an IRI with a control character is left out of the catalog, which stays readable."""
    catalog = tmp_path / "catalog.xml"
    write_catalog(catalog, {f"{EX}a\x01": tmp_path / "a.ttl", f"{EX}b": tmp_path / "b.ttl"})
    assert catalog_map(catalog) == {f"{EX}b": (tmp_path / "b.ttl").as_uri()}


def test_catalog_keeps_symlinks(tmp_path: Path) -> None:
    """Check that the catalog names a file by the path it's given, as `riot` resolves relative imports against it."""
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    catalog = tmp_path / "catalog.xml"
    write_catalog(catalog, {f"{EX}a": tmp_path / "link" / "a.ttl"})
    assert catalog_map(catalog) == {f"{EX}a": (tmp_path / "link" / "a.ttl").as_uri()}


def test_empty_ontology() -> None:
    """Check that a dropped import's empty ontology keeps its IRI, unless the IRI can't be written."""
    assert empty_ontology(f"{EX}a") == f"Ontology(<{EX}a>)\n"
    assert empty_ontology(f"{EX}a b") == "Ontology()\n"


async def test_fetch(site: StaticServer, tmp_path: Path, data_dir: Path) -> None:
    """Check that an import is fetched and its syntax found, from its content or else its content type."""
    settings = make_settings()
    async with fetch_client(allow_all) as client:
        url = site.page("/a", "<?xml version='1.0'?><rdf:RDF/>", "application/rdf+xml")
        assert await fetch(client, url, tmp_path / "a", settings) == Fetched(FileSyntax.RDF_XML, False, 31)
        assert (tmp_path / "a").read_text().startswith("<?xml")
        url = site.page("/b", "ex:a ex:b ex:c .", "text/turtle; charset=utf-8")
        assert (await fetch(client, url, tmp_path / "b", settings)).syntax == FileSyntax.TURTLE
        site.pages["/r"] = (302, {"Location": "/a"}, b"")
        assert (await fetch(client, site.url + "/r", tmp_path / "r", settings)).syntax == FileSyntax.RDF_XML
        large = b"<urn:a> <urn:b> <urn:c> .\n" * 120_000  # about 3 MB: written in several buffered writes
        url = site.page("/large", large, "text/turtle")
        assert (await fetch(client, url, tmp_path / "large", settings)).syntax == FileSyntax.TURTLE
        assert (tmp_path / "large").read_bytes() == large


@pytest.mark.parametrize(
    ("version", "agent"),
    [("0.1.0", "browl/0.1.0"), ("0.1.0.post2.dev0+g2b1c719.dirty", "browl/0.1.0.post2.dev0")],
)
async def test_fetch_client_user_agent(monkeypatch: pytest.MonkeyPatch, version: str, agent: str) -> None:
    """Check that fetches send browl's public version, without the commit and dirtiness of its local part."""
    monkeypatch.setattr(browl, "__version__", version)
    async with fetch_client(allow_all) as client:
        assert client.headers["User-Agent"] == agent


async def test_fetch_gzipped(site: StaticServer, tmp_path: Path, data_dir: Path) -> None:
    """Check that a gzipped import is stored gzipped, its syntax and size those of its content.

    Its content spans several gzip members, and several buffered writes.
    """
    plain = b"<urn:a> <urn:b> <urn:c> .\n" * 120_000
    compressed = gz(plain[:1000]) + gz(plain[1000:])
    async with fetch_client(allow_all) as client:
        url = site.page("/a.ttl.gz", compressed, "application/gzip")
        fetched = await fetch(client, url, tmp_path / "a", make_settings())
    assert fetched == Fetched(FileSyntax.TURTLE, True, len(plain))
    assert (tmp_path / "a").read_bytes() == compressed


async def test_fetch_gzipped_in_bytes(
    site: StaticServer, tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that a gzipped import is found gzipped when its magic bytes arrive in separate chunks."""
    aiter_bytes = httpx2.Response.aiter_bytes
    monkeypatch.setattr(httpx2.Response, "aiter_bytes", lambda self, chunk_size=None: aiter_bytes(self, 1))
    async with fetch_client(allow_all) as client:
        url = site.page("/a.ttl.gz", gz(b"<urn:a> <urn:b> <urn:c> .\n"), "application/gzip")
        fetched = await fetch(client, url, tmp_path / "a", make_settings())
    assert (fetched.syntax, fetched.gzipped) == (FileSyntax.TURTLE, True)


@pytest.mark.parametrize(
    ("path", "content_type", "turtle"),
    [
        ("/a.ttl.gz", "application/gzip", True),
        ("/a.NT.GZ", "application/x-gzip", True),
        ("/a.ttl.gz", "application/octet-stream", True),
        ("/a", "text/turtle", True),
        ("/a.gz", "application/gzip", False),
        ("/a.ttl.gz", "text/plain", False),
    ],
)
async def test_fetch_gzipped_indistinct(
    site: StaticServer, tmp_path: Path, data_dir: Path, path: str, content_type: str, turtle: bool
) -> None:
    """Check that a gzipped import whose start isn't distinctive is Turtle by its content type, or its URL's suffix.

    The suffix counts only if the content type doesn't give its syntax, as a gzip type doesn't.
    """
    async with fetch_client(allow_all) as client:
        url = site.page(path, gz(b"_:a <urn:b> <urn:c> .\n"), content_type)
        if turtle:
            fetched = await fetch(client, url, tmp_path / "a", make_settings())
            assert (fetched.syntax, fetched.gzipped) == (FileSyntax.TURTLE, True)
        else:
            with pytest.raises(FetchError, match=r"^not in a syntax browl reads .*: unknown$"):
                await fetch(client, url, tmp_path / "a", make_settings())


async def test_fetch_far_larger(site: StaticServer, tmp_path: Path, data_dir: Path) -> None:
    """Check that a gzipped import far larger than its content, by a huge header field, is refused, leaving no file."""
    member = gz(b"<urn:a> <urn:b> <urn:c> .\n")
    named = member[:3] + bytes([member[3] | 0x08]) + member[4:10] + b"n" * (2 << 20) + b"\0" + member[10:]
    async with fetch_client(allow_all) as client:
        url = site.page("/a.ttl.gz", named, "application/gzip")
        message = "^gzipped, but its gzip headers, empty members or padding are far larger than its content$"
        with pytest.raises(FetchError, match=message):
            await fetch(client, url, tmp_path / "a", make_settings())
    assert not (tmp_path / "a").exists()


@pytest.mark.parametrize(
    ("location", "match"),
    [("file:///etc/passwd", "^redirected to an unsupported scheme: "), ("/loop", "^more than 10 redirects$")],
)
async def test_redirect_refused(site: StaticServer, tmp_path: Path, data_dir: Path, location: str, match: str) -> None:
    """Check that a redirect to another scheme, or round in a loop, fails, leaving no file."""
    site.pages["/loop"] = (302, {"Location": location}, b"")
    async with fetch_client(allow_all) as client:
        with pytest.raises(FetchError, match=match):
            await fetch(client, site.url + "/loop", tmp_path / "f", make_settings())
    assert not (tmp_path / "f").exists()


@pytest.mark.parametrize(
    ("iri", "page", "match"),
    [
        ("file:///etc/passwd", None, "only http and https imports are fetched"),
        ("ftp://example.org/a", None, "only http and https imports are fetched"),
        ("https://exaémple..com/", None, "not a valid URL: Invalid IDNA hostname"),
        ("http://[::1/", None, "not a valid URL"),
        ("/missing", None, "HTTP 404 from"),
        ("/ofx", ("<Ontology ontologyIRI='x'/>", "application/owl+xml"), r"not in a syntax.*: OWL/XML"),
        ("/zip", (b"PK\x03\x04 compressed", "application/zip"), r"not in a syntax.*: compressed"),
        ("/gz", (b"\x1f\x8b\x08 not gzip", "application/gzip"), "^gzipped, but it isn't valid gzip"),
        ("/cut.gz", (gz(b"ex:a ex:b ex:c .")[:-4], "application/gzip"), "^gzipped, but .* cut short$"),
        (
            "/bomb.gz",
            (gz(b"#" * 1000), "application/gzip"),
            r"^larger decompressed than 50 bytes \(MAX_UPLOAD_BYTES\)$",
        ),
        ("/ofx.gz", (gz(b"<Ontology ontologyIRI='x'/>"), "application/gzip"), r"not in a .*: OWL/XML"),
        ("/twice.gz", (gz(gz(b"x")), "application/gzip"), ": compressed$"),
        ("/plain", ("format-version: 1.2", "text/plain"), r"not in a syntax.*: unknown"),
        ("/big", ("x" * 100, "text/turtle"), "larger than 50 bytes"),
    ],
)
async def test_fetch_refused(
    site: StaticServer, tmp_path: Path, data_dir: Path, iri: str, page: tuple[str | bytes, str] | None, match: str
) -> None:
    """Check that an import that isn't allowed, can't be fetched, or isn't readable fails, leaving no file."""
    if page is not None:
        site.page(iri, *page)
    if iri.startswith("/"):
        iri = site.url + iri
    async with fetch_client(allow_all) as client:
        with pytest.raises(FetchError, match=match):
            await fetch(client, iri, tmp_path / "f", make_settings({"MAX_UPLOAD_BYTES": 50}))
    assert not (tmp_path / "f").exists()


async def test_private_address_refused(site: StaticServer, tmp_path: Path, data_dir: Path) -> None:
    """Check that by default nothing is fetched from a loopback address: the check runs before connecting."""
    url = site.page("/a", "ex:a ex:b ex:c .")
    async with fetch_client() as client:
        with pytest.raises(FetchError, match=r"127\.0\.0\.1 has no public address"):
            await fetch(client, url, tmp_path / "a", make_settings())
    assert site.requested == []


async def test_bad_port_refused(tmp_path: Path, data_dir: Path) -> None:
    """Check that nothing is fetched from a port browsers block, such as SMTP's, whatever the address."""
    async with fetch_client(allow_all) as client:
        with pytest.raises(FetchError, match=r"^port 25 is blocked, as browsers block it$"):
            await fetch(client, "http://127.0.0.1:25/a", tmp_path / "a", make_settings())


@pytest.mark.parametrize(
    ("dribble", "idle_s", "timeout_s", "match"),
    [(True, 60.0, 0.3, r"^fetching took longer than 0.3 s$"), (False, 0.2, 60.0, r"^timed out \(ReadTimeout\)$")],
)
async def test_fetch_timeouts(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    dribble: bool,
    idle_s: float,
    timeout_s: float,
    match: str,
) -> None:
    """Check that a fetch fails, leaving no file, if it takes too long in all or waits too long for data."""
    writers: list[asyncio.StreamWriter] = []

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/turtle\r\nContent-Length: 1000000\r\n\r\n#")
        while not writer.is_closing():
            if dribble:
                writer.write(b"#")
            await asyncio.sleep(0.05)

    monkeypatch.setattr(browl.imports, "IDLE_S", idle_s)
    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    try:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/a"
        async with fetch_client(allow_all) as client:
            with pytest.raises(FetchError, match=match):
                await fetch(client, url, tmp_path / "a", make_settings(), timeout_s=timeout_s)
    finally:
        for writer in writers:
            writer.close()
        server.close()
    assert not (tmp_path / "a").exists()


async def test_fetch_low_space(
    site: StaticServer, tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that a fetch fails, leaving no file, if the jobs volume runs low on space."""
    url = site.page("/a", "ex:a ex:b ex:c .")
    monkeypatch.setattr(browl.imports, "free_bytes", lambda path: 0)
    async with fetch_client(allow_all) as client:
        with pytest.raises(FetchError, match=r"^the jobs volume is low on space$"):
            await fetch(client, url, tmp_path / "a", make_settings())
    assert not (tmp_path / "a").exists()


async def fake_dns(monkeypatch: pytest.MonkeyPatch, resolve: Callable[[str], Awaitable[list[str]]]) -> None:
    """Make the running loop resolve a host name to the addresses `resolve` returns."""

    async def getaddrinfo(host: str, port: int, **kwargs: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in await resolve(host)]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)


async def no_such_host(host: str) -> list[str]:
    """Fail to resolve the host, as when it doesn't exist."""
    raise socket.gaierror(socket.EAI_NONAME, "no such host")


async def slow_dns(host: str) -> list[str]:
    """Take longer to resolve the host than any test waits."""
    await asyncio.sleep(60)
    return []


@pytest.mark.parametrize(
    ("resolve", "match"),
    [
        (no_such_host, r"^couldn't resolve ontology\.test: .*no such host$"),
        (slow_dns, r"^couldn't resolve ontology\.test: $"),
    ],
)
async def test_dns_failure(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolve: Callable[[str], Awaitable[list[str]]],
    match: str,
) -> None:
    """Check that a host name that doesn't resolve, or not in time, fails the fetch, saying so."""
    await fake_dns(monkeypatch, resolve)
    monkeypatch.setattr(browl.imports, "CONNECT_TIMEOUT_S", 0.1)
    async with fetch_client(allow_all) as client:
        with pytest.raises(FetchError, match=match):
            await fetch(client, "http://ontology.test/a", tmp_path / "a", make_settings())


async def test_next_address_tried(
    site: StaticServer, tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that a fetch skips addresses that aren't allowed, and tries the next allowed one if connecting fails."""
    port = int(urlparse(site.url).port or 0)
    site.page("/a", "ex:a ex:b ex:c .")

    async def resolve(host: str) -> list[str]:
        return ["10.0.0.1", "192.0.2.1", "127.0.0.1"]

    await fake_dns(monkeypatch, resolve)
    tried: list[str] = []
    connect_tcp = httpcore2.AnyIOBackend.connect_tcp

    async def connect(self: httpcore2.AnyIOBackend, host: str, *args: Any) -> httpcore2.AsyncNetworkStream:
        tried.append(host)
        if host == "192.0.2.1":
            raise httpcore2.ConnectError("refused")
        return await connect_tcp(self, host, *args)

    monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", connect)
    async with fetch_client(lambda address: str(address) != "10.0.0.1") as client:
        fetched = await fetch(client, f"http://ontology.test:{port}/a", tmp_path / "a", make_settings())
        assert fetched.syntax == FileSyntax.TURTLE
    assert tried == ["192.0.2.1", "127.0.0.1"]


async def test_redirect_checked(
    site: StaticServer, tmp_path: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that each redirect's address is checked too, before connecting to it.

    The reason names the host, but not its addresses, which are only logged.
    """
    checked: list[str] = []

    def first_only(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        checked.append(str(address))
        return len(checked) == 1

    port = site.url.rpartition(":")[2]
    site.pages["/r"] = (302, {"Location": f"http://localhost:{port}/a"}, b"")
    site.page("/a", "ex:a ex:b ex:c .")
    async with fetch_client(first_only) as client:
        with pytest.raises(FetchError, match=r"^localhost has no public address$"):
            await fetch(client, site.url + "/r", tmp_path / "a", make_settings())
    assert site.requested == ["/r"]
    assert "Refused to connect to localhost, which resolved only to " in caplog.text
    assert "127.0.0.1" in caplog.text


async def test_stage(site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that imports are fetched recursively, the unfetchable dropped, and every one is in the catalog."""
    a, b = site.url + "/a.ttl", site.url + "/b.rdf"
    declares = "a <http://www.w3.org/2002/07/owl#AnnotationProperty> ."
    site.page("/a.ttl", turtle(a, b, "file:///etc/passwd", a, extra=f"<{EX}imported> {declares}"))
    site.page(
        "/b.rdf",
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:owl="http://www.w3.org/2002/07/owl#">'
        f'<owl:Ontology rdf:about="{b}"><owl:imports rdf:resource="{a}"/></owl:Ontology></rdf:RDF>',
        "application/rdf+xml",
    )
    missing = site.url + "/missing.ttl"
    upload = store_upload(data_dir, turtle(f"{EX}o", a, missing, extra=f"<{EX}note> {declares}"))
    reports: list[tuple[str, str | None]] = []
    context = JobContext(
        1, settings, upload=upload, on_progress=lambda detail, fraction, iri: reports.append((detail, iri))
    )
    await imports_stage(context, allow_all)
    assert context.imports == [
        ImportResult(a),
        ImportResult(missing, reason=f"HTTP 404 from {missing}"),
        ImportResult(b, a),
        ImportResult("file:///etc/passwd", a, "only http and https imports are fetched"),
    ]
    # The document being fetched or read, its IRI apart from the public detail, with the count so far; each read's
    # triples as they arrive.
    steps = [report for report in dict.fromkeys(reports) if " · " not in report[0]]
    assert steps == [
        ("Parsing the uploaded file", None),
        ("Fetching import 1", a),
        ("Fetching import 2", missing),
        ("Reading import 1 of 1 fetched so far", a),
        ("Fetching import 3", b),
        ("Fetching import 4", "file:///etc/passwd"),  # tried, and dropped
        ("Reading import 2 of 2 fetched so far", b),
    ]
    assert ("Reading import 2 of 2 fetched so far · 2 triples so far", b) in reports
    assert sorted(site.requested) == ["/a.ttl", "/b.rdf", "/missing.ttl"]
    imports_dir = upload.parent / "imports"
    assert context.import_files == {a: imports_dir / "1.ttl", b: imports_dir / "3.rdf"}
    assert context.triple_counts.keys() == {upload, imports_dir / "1.ttl", imports_dir / "3.rdf"}
    assert context.triple_counts[imports_dir / "3.rdf"] == 2  # its ontology, and its import
    assert context.declared_annotation_properties == {f"{EX}note", f"{EX}imported"}  # the upload's and an import's
    assert context.catalog == upload.parent / "catalog.xml"
    entries = catalog_map(context.catalog)
    assert entries[a] == (imports_dir / "1.ttl").resolve().as_uri()
    assert entries[b] == (imports_dir / "3.rdf").resolve().as_uri()
    for dropped in (missing, "file:///etc/passwd", "file:/etc/passwd", "file://localhost/etc/passwd"):
        assert Path(entries[dropped].removeprefix("file://")).read_text().startswith("Ontology(")


async def test_stage_cycle_to_upload(site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that an import of the upload's own IRI, through a cycle, isn't fetched: its published version isn't it."""
    own, a = site.url + "/o.ttl", site.url + "/a.ttl"
    site.page("/o.ttl", turtle(own, extra=f"<{EX}old> <{EX}p> <{EX}old> ."))
    site.page("/a.ttl", turtle(a, own))
    context = JobContext(1, settings, Reasoner.NONE, store_upload(data_dir, turtle(own, a)))
    await imports_stage(context, allow_all)
    assert site.requested == ["/a.ttl"]
    assert [result.iri for result in context.imports] == [a]
    assert list(context.import_files) == [a]


async def test_ofn_cycle_to_version(java: None, site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that an import of an OFN upload's own version IRI, through a cycle, isn't fetched either."""
    version, a = site.url + "/v.ttl", site.url + "/a.ttl"
    site.page("/v.ttl", turtle(version))
    site.page("/a.ttl", turtle(a, version))
    content = f"Ontology(<{EX}o> <{version}>\nImport(<{a}>)\n)\n"
    context = JobContext(1, settings, Reasoner.NONE, store_upload(data_dir, content, ".ofn"))
    await imports_stage(context, allow_all)
    assert site.requested == ["/a.ttl"]


async def test_stage_parse_error(settings: Settings, data_dir: Path) -> None:
    """Check that an upload that can't be parsed fails the stage."""
    context = JobContext(1, settings, upload=store_upload(data_dir, "<a> <b> .\n"))
    with pytest.raises(StageError, match=r"^parse error"):
        await imports_stage(context, allow_all)


async def test_stage_unreadable_import(
    site: StaticServer, settings: Settings, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that an import that can't be parsed is dropped, not loaded, and only its reason's first line logged."""
    bad = site.page("/bad.ttl", "<a> <b> .\n")
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", bad)))
    with caplog.at_level(logging.WARNING, "browl.imports"):
        await imports_stage(context, allow_all)
    [result] = context.imports
    assert result.dropped and result.reason is not None and result.reason.startswith("parse error")
    assert "\n" in result.reason  # riot's output, which may echo the import's text
    [logged] = [record.getMessage() for record in caplog.records if "dropped" in record.getMessage()]
    assert logged == f"Import {bad} dropped: {result.reason.partition('\n')[0]!r}"
    assert context.import_files == {}
    assert sorted(path.name for path in (data_dir / "uploads" / "1" / "imports").iterdir()) == ["empty-0.ofn"]


BAD_IRIS = f"<{EX}a|b> <{EX}p> <{EX}c^d> .\n<{EX}c^d> <{EX}p> <{EX}e> .\n"
"""Turtle with invalid IRIs, which Jena reads with a warning."""


async def test_stage_invalid_iris(settings: Settings, data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that an upload with invalid IRIs fails the stage, saying how many and quoting them, and logs them."""
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", extra=BAD_IRIS)))
    reason = (
        "invalid IRIs: the uploaded file holds 2 IRIs not valid by RFC 3987: 'http://example.org/a|b',"
        " 'http://example.org/c^d'. Correct the IRIs, and upload it again."
    )
    with caplog.at_level(logging.WARNING, "browl.imports"), pytest.raises(StageError) as raised:
        await imports_stage(context, allow_all)
    assert str(raised.value) == reason
    logged = "Invalid IRIs in the upload: 'http://example.org/a|b', 'http://example.org/c^d'"
    assert logged in [record.getMessage() for record in caplog.records]


async def test_stage_invalid_iris_rdf_xml(settings: Settings, data_dir: Path) -> None:
    """Check that an RDF/XML upload with an invalid IRI fails as Jena's parse error, before the check.

    Jena's RDF/XML parser refuses such IRIs itself (DESIGN.md §2.4, "IRIs").
    """
    rdf = (
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:owl="http://www.w3.org/2002/07/owl#">'
        f'<owl:Ontology rdf:about="{EX}o"/><owl:Class rdf:about="{EX}a|b"/></rdf:RDF>'
    )
    context = JobContext(1, settings, upload=store_upload(data_dir, rdf, ".rdf"))
    with pytest.raises(
        StageError,
        match=r"^parse error: Jena couldn't read ontology\.rdf as RDF/XML:\n.*Bad character in IRI path: '\|'",
    ):
        await imports_stage(context, allow_all)


async def test_stage_import_invalid_iris(
    site: StaticServer, settings: Settings, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that an import with invalid IRIs is dropped, its imports unread, the first IRI quoted and all logged."""
    nested = site.page("/n.ttl", turtle(site.url + "/n.ttl"))
    bad = site.page("/bad.ttl", turtle(site.url + "/bad.ttl", nested, extra=BAD_IRIS))
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", bad)))
    with caplog.at_level(logging.WARNING, "browl.imports"):
        await imports_stage(context, allow_all)
    assert context.imports == [
        ImportResult(
            bad, reason="invalid IRIs: it holds 2 IRIs not valid by RFC 3987: 'http://example.org/a|b', and 1 more"
        )
    ]
    logged = f"Invalid IRIs in import {bad}: 'http://example.org/a|b', 'http://example.org/c^d'"
    assert logged in [record.getMessage() for record in caplog.records]
    assert site.requested == ["/bad.ttl"]
    assert context.import_files == {}
    assert sorted(path.name for path in (data_dir / "uploads" / "1" / "imports").iterdir()) == ["empty-0.ofn"]


async def test_ofn_upload_invalid_iris(java: None, settings: Settings, data_dir: Path) -> None:
    """Check that an OFN upload with invalid IRIs, which the OWLAPI reads, fails the stage."""
    ofn = f"Ontology(<{EX}o>\nDeclaration(Class(<{EX}a|b>))\nSubClassOf(<{EX}a|b> <{EX}c^d>)\n)\n"
    context = JobContext(1, settings, upload=store_upload(data_dir, ofn, ".ofn"))
    with pytest.raises(
        StageError, match=r"^invalid IRIs: the uploaded file holds 2 IRIs .*: 'http://example.org/a\|b'"
    ):
        await imports_stage(context, allow_all)


async def test_ofn_import_invalid_iris(java: None, site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that an OFN import with an invalid IRI is dropped, and its file and Turtle deleted."""
    bad = site.page("/bad.ofn", f"Ontology(<{site.url}/bad.ofn>\nDeclaration(Class(<{EX}a|b>))\n)\n")
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", bad)))
    await imports_stage(context, allow_all)
    [result] = context.imports
    assert result.reason is not None
    assert result.reason.startswith("invalid IRIs: it holds an IRI not valid by RFC 3987")
    assert result.reason.endswith(": 'http://example.org/a|b'")
    assert sorted(path.name for path in (data_dir / "uploads" / "1" / "imports").iterdir()) == ["empty-0.ofn"]


async def test_stage_import_limit(
    site: StaticServer, settings: Settings, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that imports past `MAX_IMPORTS` attempts, failed ones too, are dropped without being fetched."""
    monkeypatch.setattr(browl.imports, "MAX_IMPORTS", 2)
    first, second = site.url + "/missing.ttl", site.page("/2.ttl", turtle("urn:2"))
    third = site.page("/3.ttl", turtle("urn:3"))
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", first, second, third)))
    await imports_stage(context, allow_all)
    reasons = [result.reason for result in context.imports]
    assert reasons[1:] == [None, "more than 2 imports"]
    assert reasons[0] is not None and reasons[0].startswith("HTTP 404")
    assert site.requested == ["/missing.ttl", "/2.ttl"]


async def test_stage_listed_limit(
    site: StaticServer, settings: Settings, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that a load whose documents list more than `MAX_LISTED` imports fails."""
    monkeypatch.setattr(browl.imports, "MAX_LISTED", 2)
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", "urn:a", "urn:b", "urn:c")))
    with pytest.raises(StageError, match=r"^the ontology and its imports list more than 2 imports$"):
        await imports_stage(context, allow_all)
    assert site.requested == []


@pytest.mark.parametrize("stored", ["plain", "gzipped", "padded"])
async def test_stage_byte_budget(site: StaticServer, data_dir: Path, jena_home: Path, stored: str) -> None:
    """Check that the imports together may be no larger than `MAX_UPLOAD_BYTES`.

    A gzipped import counts the larger of its sizes as stored and decompressed: decompressed, unless padding makes the
    stored file the larger.
    """
    content = turtle("urn:1", extra="# a comment that compresses well\n" * 20).encode()
    body = {"plain": content, "gzipped": gz(content), "padded": gz(content) + bytes(2 * len(content))}[stored]
    first = site.page("/1.ttl", body, "text/turtle")
    second = site.page("/2.ttl", turtle("urn:2"))
    size = max(len(content), len(body))
    settings = make_settings({"JENA_HOME": str(jena_home), "MAX_UPLOAD_BYTES": str(size + 20)})
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", first, second)))
    await imports_stage(context, allow_all)
    assert [result.reason for result in context.imports] == [
        None,
        "larger than the 20 bytes left of MAX_UPLOAD_BYTES for all imports together",
    ]


async def test_stage_deadline(
    site: StaticServer, settings: Settings, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that imports not fetched within `FETCH_ALL_TIMEOUT_S` are dropped."""
    monkeypatch.setattr(browl.imports, "FETCH_ALL_TIMEOUT_S", 0.0)
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", site.url + "/1.ttl")))
    await imports_stage(context, allow_all)
    assert [result.reason for result in context.imports] == ["fetching all imports took longer than 0 s"]
    assert site.requested == []


async def test_stage_no_upload(settings: Settings) -> None:
    """Check that a job with nothing uploaded has no imports."""
    context = JobContext(1, settings)
    await imports_stage(context)
    assert context.catalog is None


async def test_ofn_import_converted(java: None, site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that an import in OWL Functional Syntax is converted to Turtle, for the loader, and its imports listed."""
    nested = site.page("/n.ttl", turtle(site.url + "/n.ttl"))
    ofn = site.page("/o.ofn", f"Ontology(<{site.url}/o.ofn>\nImport(<{nested}>)\nDeclaration(Class(<{EX}A>))\n)\n")
    context = JobContext(1, settings, upload=store_upload(data_dir, turtle(f"{EX}o", ofn)))
    await imports_stage(context, allow_all)
    assert [result.iri for result in context.imports] == [ofn, nested]
    assert site.requested == ["/o.ofn", "/n.ttl"]
    converted = context.import_files[ofn]
    assert converted.suffix == ".ttl"
    assert f"<{EX}A>" in converted.read_text()


async def test_stage_gzipped(java: None, site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that a gzipped upload's imports are listed, and gzipped imports fetched, stored and read gzipped.

    A gzipped OFN import is converted to Turtle.
    """
    rdf = site.page("/r.rdf.gz", gz(turtle(site.url + "/r.rdf.gz").encode()), "application/gzip")
    ofn_iri = site.url + "/o.ofn.gz"
    ofn = site.page("/o.ofn.gz", gz(f"Ontology(<{ofn_iri}>\nDeclaration(Class(<{EX}A>)))\n".encode()))
    upload = store_upload(data_dir, turtle(f"{EX}o", rdf, ofn), ".ttl.gz")
    context = JobContext(1, settings, upload=upload)
    await imports_stage(context, allow_all)
    assert [result.reason for result in context.imports] == [None, None]
    imports_dir = upload.parent / "imports"
    assert context.import_files == {rdf: imports_dir / "1.ttl.gz", ofn: imports_dir / "2.ttl"}
    assert context.triple_counts == {upload: 3, imports_dir / "1.ttl.gz": 1, imports_dir / "2.ttl": 2}
    assert f"<{EX}A>" in (imports_dir / "2.ttl").read_text()


@pytest.mark.parametrize("suffix", [".ofn", ".ofn.gz"])
async def test_ofn_upload_converted(java: None, settings: Settings, data_dir: Path, suffix: str) -> None:
    """Check that an OFN upload, gzipped or not, is converted to Turtle, whose triples are counted for the loader."""
    upload = store_upload(data_dir, f"Ontology(<{EX}o>\nDeclaration(Class(<{EX}A>))\n)\n", suffix)
    context = JobContext(1, settings, upload=upload)
    await imports_stage(context)
    assert context.converted == upload.with_name(browl.imports.CONVERTED)
    assert f"<{EX}A>" in context.converted.read_text()
    assert context.triple_counts == {context.converted: 2}
    assert context.sha256 == {context.converted.name: hashlib.sha256(context.converted.read_bytes()).hexdigest()}


@pytest.mark.parametrize("reasoner", [Reasoner.ELK, Reasoner.NONE])
async def test_ofn_upload_resolves_no_import(
    java: None, site: StaticServer, settings: Settings, data_dir: Path, tmp_path: Path, reasoner: Reasoner
) -> None:
    """Check that neither the OFN conversion nor ROBOT, given the catalog, fetches an import or reads a local one.

    The local file imports a page of the local server, which would be requested if it were read. The relative import
    can't be fetched, and is left out of the converted Turtle, so ROBOT doesn't resolve it against the Turtle's base.
    """
    url, requested = site.url, site.requested
    secret = tmp_path / "secret.ttl"
    secret.write_text(turtle(f"{EX}secret", f"{url}/from-secret"))
    imports = "".join(f"Import(<{iri}>)\n" for iri in (f"{url}/a.owl", secret.as_uri(), "relative.owl"))
    upload = store_upload(data_dir, f"Ontology(<{EX}o>\n{imports}Declaration(Class(<{EX}A>))\n)\n", ".ofn")
    context = JobContext(1, settings, reasoner, upload)
    await imports_stage(context)  # the default check refuses the local server
    assert sorted(result.iri for result in context.imports) == sorted([f"{url}/a.owl", secret.as_uri(), "relative.owl"])
    assert all(result.dropped for result in context.imports)
    assert context.converted == upload.with_name(browl.imports.CONVERTED)
    assert "relative.owl" not in context.converted.read_text()
    await reasoning_stage(context)
    assert (context.reasoned is not None) == (reasoner is not Reasoner.NONE)
    assert context.ontology == (context.reasoned or context.converted)
    assert requested == []


SUBCLASS = "http://www.w3.org/2000/01/rdf-schema#subClassOf"


@pytest.mark.parametrize("gzipped", [False, True], ids=["plain", "gzipped"])
async def test_robot_reasons_with_fetched_import(
    java: None, site: StaticServer, settings: Settings, data_dir: Path, gzipped: bool
) -> None:
    """Check that ROBOT reasons with an import's content, from the fetched file, fetching nothing itself.

    The import defines `A ≡ p some D`, the upload says `C ⊑ p some D`: only with the import is `C ⊑ A` inferred.
    Gzipped, the upload and the import are read as they're stored, gzipped.
    """
    some_d = f"[ a <{OWL}Restriction> ; <{OWL}onProperty> <{EX}p> ; <{OWL}someValuesFrom> <{EX}D> ]"
    declared = f"<{EX}p> a <{OWL}ObjectProperty> . <{EX}A> a <{OWL}Class> . <{EX}C> a <{OWL}Class> . "
    content = turtle(site.url + "/a.ttl", extra=f"{declared}<{EX}A> <{OWL}equivalentClass> {some_d} .")
    imported = site.page("/a.ttl", gz(content.encode()) if gzipped else content)
    upload = store_upload(
        data_dir,
        turtle(f"{EX}o", imported, extra=f"{declared}<{EX}C> <{SUBCLASS}> {some_d} ."),
        ".ttl.gz" if gzipped else ".ttl",
    )
    context = JobContext(1, settings, Reasoner.ELK, upload)
    await imports_stage(context, allow_all)
    await reasoning_stage(context)
    assert context.reasoned is not None
    graph = rdflib.Graph().parse(context.reasoned)
    assert (rdflib.URIRef(f"{EX}C"), rdflib.URIRef(SUBCLASS), rdflib.URIRef(f"{EX}A")) in graph
    assert site.requested == ["/a.ttl"]


@pytest.mark.parametrize("suffix", [".ttl", ".rdf"])
async def test_rdf_upload_resolves_no_import(
    java: None, site: StaticServer, settings: Settings, data_dir: Path, tmp_path: Path, suffix: str
) -> None:
    """Check that ROBOT, reasoning over an RDF upload, reads neither a relative import nor a `file:` one.

    Both are dropped, and the catalog maps each, in the spelling ROBOT requests, to an empty ontology. The local file
    imports a page of the server, which would be requested if it were read.
    """
    secret = tmp_path / "secret.ttl"
    secret.write_text(turtle(f"{EX}secret", f"{site.url}/from-secret"))
    if suffix == ".ttl":
        content = turtle(f"{EX}o", "relative.owl", secret.as_uri())
    else:
        imports = "".join(f'<owl:imports rdf:resource="{iri}"/>' for iri in ("relative.owl", secret.as_uri()))
        content = (
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
            'xmlns:owl="http://www.w3.org/2002/07/owl#">'
            f'<owl:Ontology rdf:about="{EX}o">{imports}</owl:Ontology></rdf:RDF>'
        )
    context = JobContext(1, settings, Reasoner.ELK, store_upload(data_dir, content, suffix))
    await imports_stage(context)
    assert len(context.imports) == 2
    assert all(result.dropped for result in context.imports)
    await reasoning_stage(context)
    assert context.reasoned is not None
    assert site.requested == []


async def test_unreadable_ofn_import(java: None, site: StaticServer, settings: Settings, data_dir: Path) -> None:
    """Check that an OFN import the OWLAPI can't read is dropped, mapped to an empty ontology, and reasoning goes on."""
    bad = site.page("/bad.ofn", f"Ontology(<{site.url}/bad.ofn>\nSubClassOf(\n", "text/owl-functional")
    context = JobContext(1, settings, Reasoner.ELK, store_upload(data_dir, turtle(f"{EX}o", bad)))
    await imports_stage(context, allow_all)
    [result] = context.imports
    assert result.reason is not None
    assert result.reason.startswith("parse error: the OWLAPI couldn't read it as OWL Functional Syntax")
    assert context.import_files == {}
    assert context.catalog is not None
    target = Path(urlparse(catalog_map(context.catalog)[bad]).path)
    assert target.read_text() == f"Ontology(<{bad}>)\n"
    await reasoning_stage(context)
    assert context.reasoned is not None


def test_status_shows_unregistered_tags(data_dir: Path) -> None:
    """Check that the status warns of the unregistered tags of a load, stored with its state, and of none without."""
    now = datetime.now(UTC)
    tags = (UnregisteredTags(None, ("en-yue", "jp"), 1202), UnregisteredTags(f"{EX}<a>", ("jp",), 1))
    state = JobState(1, JobStage.READY, now, now, served=served_load(), unregistered_tags=tags)
    store = JobStore(data_dir / STATE_DB)
    store.write(state)
    assert store.read().unregistered_tags == tags
    with TestClient(make_app()) as client:
        page = " ".join(client.get("/_browl/admin/status").text.split())
    assert "Some language tags may be mistakes" in page
    assert "<li>The uploaded file: <code>en-yue</code>, <code>jp</code>, and 1,200 more</li>" in page
    assert f"<li><code>{EX}&lt;a&gt;</code>: <code>jp</code></li>" in page
    page = templates.get_template("admin/_job_status.html").render(
        status_context(JobState(1, JobStage.READY, now, now))
    )
    assert "language tags" not in page


def test_status_shows_dropped_imports(data_dir: Path) -> None:
    """Check that the status lists the imports, the dropped ones marked as failures, and the triples loaded."""
    state = JobState(
        generation=1,
        stage=JobStage.READY,
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        served=served_load(),
        imports=(ImportResult(f"{EX}a", triples=5), ImportResult("file:///x", f"{EX}a", "only http and https")),
        triples=1234,
    )
    JobStore(data_dir / STATE_DB).write(state)
    with TestClient(make_app()) as client:
        page = " ".join(client.get("/_browl/admin/status").text.split())
    assert "1,234 triples loaded, not counting imports." in page
    assert "1 of the ontology's 2 imports couldn't be loaded</strong>, so the site leaves out what it declares." in page
    assert '<details class="imports" id="imports-1" open> <summary>2 imports</summary>' in page
    assert f'<li class="failure"><code>file:///x</code> (imported by <code>{EX}a</code>):' in page
    assert "only http and https" in page
    assert "5 triples" in page


@pytest.mark.parametrize(
    ("imports", "triples", "present", "absent"),
    [
        pytest.param(
            (ImportResult(f"{EX}a", reason="x"), ImportResult(f"{EX}b", reason="y"), ImportResult(f"{EX}c", triples=1)),
            5,
            ["2 of the ontology's 3 imports couldn't be loaded</strong>, so the site leaves out what they declare."],
            [],
            id="plural",
        ),
        pytest.param((), 5, ["<p>5 triples loaded.</p>"], ['class="imports"', "couldn't be loaded"], id="no imports"),
        pytest.param(
            (ImportResult(f"{EX}a", triples=1),),
            5,
            ["5 triples loaded, not counting imports.", f"<code>{EX}a</code>: 1 triples"],
            ['role="alert"'],
            id="all loaded",
        ),
        pytest.param(
            (ImportResult(f"{EX}a"),), None, [f"<code>{EX}a</code>: fetched"], ["triples loaded"], id="no triples yet"
        ),
    ],
)
def test_status_import_states(
    imports: tuple[ImportResult, ...], triples: int | None, present: list[str], absent: list[str]
) -> None:
    """Check how the status shows imports and triples in each state: dropped, loaded, only fetched, or none."""
    now = datetime.now(UTC)
    state = JobState(1, JobStage.LOADING, now, now, JobStage.LOADING, "boom", imports=imports, triples=triples)
    page = templates.get_template("admin/_job_status.html").render(status_context(state))
    page = " ".join(page.split())
    for text in present:
        assert text in page
    for text in absent:
        assert text not in page

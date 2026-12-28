"""The imports stage (DESIGN.md §2.4): fetch the ontology's imports, recursively, and write ROBOT's catalog for them.

Neither the TDB2 loader nor browl's queries follow `owl:imports`, and ROBOT would follow them itself, reading local
files (`file:`) or sending requests from the app container. So browl lists every import, fetches only `http` and
`https` IRIs from public addresses (checked on each connection, so on each redirect too), within a size limit, and
writes a catalog mapping every import to its fetched file, or to an empty ontology if it was dropped. A dropped import
is a warning, not a failure (A-4). The flow is charted in docs/LOAD-FLOW.md.

Imports are listed by the parser that reads the document next. An RDF document's are listed by Jena's `riot`, which
streams it as N-Triples, from the whole file. An OWL Functional Syntax (OFN) document is read only by the OWLAPI, which
lists its imports and converts it to Turtle in one parse, with every other load refused (`browl.ofn`); from then on,
the Turtle stands in for it.

A relative import resolves against the local file, even in a fetched import, so it isn't fetched: ROBOT reads a fetched
import from the file the catalog names, and would resolve it the same way, not against the URL it came from.

The same pass checks every IRI and language tag, so that nothing past this stage meets an invalid IRI
(`browl.iris.is_iri`) or an unsupported tag (`browl.language_tags.is_language_tag`; DESIGN.md §2.4, "IRIs" and "Language
tags"): one in the upload fails the load, and an import holding one is dropped. An OFN document's Turtle is checked by
`riot` too.

Gzipped uploads and imports: DESIGN.md §2.4 "Gzipped files".
"""

import asyncio
import hashlib
import ipaddress
import logging
import re
import shutil
import socket
import xml.etree.ElementTree as ET
import zlib
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO

import httpcore2
import httpx2

import browl
from browl.compressed import GZIP_MAGIC, Gunzip, GunzipError, GunzipLimitError, open_file, plain_path
from browl.enums import FileSyntax
from browl.jobs import JobContext
from browl.jobtypes import ImportResult, StageError, UnregisteredTags
from browl.language_tags import LANGUAGE_TAG, is_language_tag, is_registered
from browl.ofn import MAX_DECLARED, FoundTags, InvalidIRIs, Listing, convert_ofn
from browl.pages import is_web_iri
from browl.process import free_bytes, run_process
from browl.rdf import OWL, RDF, RDFSyntaxError, invalid_iris, invalid_iris_at_end, invalid_iris_at_start
from browl.settings import Settings
from browl.upload import (
    FREE_SPACE_MARGIN_BYTES,
    IDLE_S,
    SNIFF_BYTES,
    STORED_SUFFIXES,
    file_sha256,
    sniff_syntax,
    stored_suffix,
    stored_syntax,
)

logger = logging.getLogger(__name__)

OWL_IMPORTS = "http://www.w3.org/2002/07/owl#imports"

IMPORTS_DIR = "imports"
"""The fetched imports' directory, beside the upload."""

CATALOG = "catalog.xml"
"""The catalog's file name, beside the upload."""

CONVERTED = "converted.ttl"
"""An OFN upload converted to Turtle, beside the upload."""

MAX_IMPORTS = 100
"""The most imports fetched for one ontology, directly or not, counting failed attempts; any more are dropped."""

MAX_LISTED = 1000
"""The most distinct imports one load's documents may list. More fails the load: each needs a catalog entry, and an
ontology with that many is crafted."""

WRITE_BYTES = 2**20
"""How much of a fetched import is gathered before each write, which runs in a thread."""

SPACE_CHECK_BYTES = 64 * 2**20
"""How often, in bytes fetched, free space is checked during a fetch."""

FETCH_ALL_TIMEOUT_S = 2 * 3600.0
"""The longest fetching all of one load's imports may take; imports not fetched by then are dropped."""

MAX_REDIRECTS = 10
CONNECT_TIMEOUT_S = 30.0
FETCH_TIMEOUT_S = 3600.0
"""The longest one import may take to fetch."""

SCAN_TIMEOUT_S = 4 * 3600.0
"""The longest listing one document's imports may take: `riot` parses NCBITaxon (2 GB of RDF/XML) in about 25 s."""

MAX_IMPORT_LINE_BYTES = 2**20
"""The longest N-Triples line read for an import; a longer one, e.g. a large literal, is skipped without being held."""

KEPT_LINE_BYTES = 2**16
"""How much of each end of a line longer than `MAX_IMPORT_LINE_BYTES` is kept, to check the IRIs and any language tag
there: its subject and predicate at its start, and its object, or its literal's datatype or language tag, at its end. A
line with an IRI longer than this fails the check, as it can't be checked."""

MAX_INVALID_COUNTED = 1000
"""The most distinct invalid IRIs, or unsupported language tags, counted in one document; the message says "more than"
past it."""

MAX_INVALID_SHOWN = 10
"""How many invalid IRIs, or unsupported language tags, the upload's error quotes, and the log for an import; the log
has up to `MAX_INVALID_COUNTED` of the upload's. It's also how many unregistered tags a warning lists for a document."""

MAX_TURTLE_SCANNED = 64 * 2**20
"""How much of a Turtle document `riot` couldn't read is searched for the language tags that may be why."""

MAX_TAGS_KEPT = 10_000
"""How many distinct supported language tags are looked up in the registry for one document; any more aren't."""

MAX_CHECKED_KEPT = 100_000
"""How many distinct IRIs and language tags the check remembers, so it checks each once; past it, it forgets them and
starts again."""

MAX_CHECKED_BYTES = 500
"""The longest IRI or tag the check remembers, so a hostile document's can't fill memory; a longer one is checked each
time."""

SHOWN_CHARS = 100
"""How much of an invalid IRI or an unsupported language tag an error, a dropped import's reason or the log quotes."""

ACCEPT = "text/turtle, application/rdf+xml;q=0.9, text/owl-functional;q=0.8, */*;q=0.1"

SYNTAX_NAMES = {FileSyntax.TURTLE: "Turtle", FileSyntax.RDF_XML: "RDF/XML"}
"""Jena's names for the RDF syntaxes `riot` reads."""

TURTLE_TYPES = frozenset({"text/turtle", "application/n-triples"})
"""Content types an import whose start isn't distinctive is read as Turtle by, as N-Triples is Turtle."""

UNTYPED_GZIP_TYPES = frozenset({"application/gzip", "application/x-gzip", "application/octet-stream", ""})
"""Content types that don't give a gzipped import's syntax, so its URL's suffix may (`TURTLE_GZIP_SUFFIXES`)."""

TURTLE_GZIP_SUFFIXES = (".ttl.gz", ".nt.gz")
"""The suffixes of a URL's path by which a gzipped import is Turtle, if its start isn't distinctive."""

_IRI = r"[^\x00-\x20<>\"{}|^`\\]*"  # not `\s`, as IRIs may hold non-ASCII spaces
_NT_IMPORT = re.compile(rf"^(?:<({_IRI})>|_:\S+) <{re.escape(OWL_IMPORTS)}> <({_IRI})> \.$")
_DECLARES_ANNOTATION_PROPERTY = f"> <{RDF}type> <{OWL}AnnotationProperty> ."
_NT_DECLARATION = re.compile(rf"^<({_IRI}){re.escape(_DECLARES_ANNOTATION_PROPERTY)}$")
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
"""A character XML 1.0 can't hold, even escaped, such as a control character."""
_NT_TERMS = re.compile(
    rb'"(?:[^"\\\n]++|\\.)*+"?+'  # a string
    rb"|(@[^\n]*+(?:(?<! \.)\n[^\n]*+)*+"  # a language tag, to the end of the triple
    rb"|<[^<>\n]*+>)"  # an IRI
)
"""The IRIs, and the language tags, each with the rest of its triple, in N-Triples as Jena writes them, as `findall`
gives them, with an empty match for each literal's string.

Jena escapes `<`, `>` and line breaks in an IRI (`tests/test_imports.py`, `test_riot_iri_escapes`), and quotes in a
string, so each IRI is found whole, a datatype or one in an RDF 1.2 triple term too, and none within a string. But it
writes RDF/XML's language tags as they are, whatever they hold, line breaks too, so all that follows one is taken with
it, to the first line that ends as a triple does: no IRI follows a tag. A string with no end is passed over too, so that
no quote is read from twice, which would take quadratic time."""
_NT_TAG = re.compile(rf"@({LANGUAGE_TAG})(?:--(?:ltr|rtl))?(?: \)>>)* \.", re.IGNORECASE | re.ASCII)
"""A language tag browl accepts, as `_NT_TERMS` finds it: with any base direction and ends of triple terms (RDF 1.2)."""
_TAG_WARNING = re.compile(r"\bWARN\s+riot\s+:: \[line: \d+, col: \d+\s*\] Language not valid: (.*)")
"""Jena's warning of a malformed language tag, cut off at the tag's first line break."""
_TURTLE_TOKENS = re.compile(
    rb"#[^\n]*+|<[^<>\n]*+"  # a comment; an IRI
    rb'|(?:"""(?:[^"\\]++|\\.|"(?!""))*+(?:""")?+'  # a string, of Turtle's four kinds
    rb"|'''(?:[^'\\]++|\\.|'(?!''))*+(?:''')?+"
    rb'|"(?:[^"\\\n]++|\\.)*+"?+'
    rb"|'(?:[^'\\\n]++|\\.)*+'?+)"
    rb"""(?:[ \t]*+@([^\s"'<>\#;,()\[\]{}|]*+))?+""",  # with any language tag
    re.DOTALL,
)
"""Turtle's strings, each with any language tag, and the comments and IRIs, which may hold quotes. One with no end is
taken as far as it can go, so that nothing is read from twice."""
_TURTLE_TAG = re.compile(r"[a-zA-Z]+(?:-[a-zA-Z0-9]+)*(?:--(?:ltr|rtl))?")
"""A language tag as Turtle's grammar allows it, with any base direction (RDF 1.2)."""


class _Distinct:
    """Distinct texts found in a document, which may be hostile, counted up to `MAX_INVALID_COUNTED` + 1.

    Each is known by its digest, and all but the last are kept, cut as quoted: they can be long, so none is kept whole.
    """

    def __init__(self) -> None:
        self._digests: set[bytes] = set()
        self._examples: list[str] = []

    @property
    def count(self) -> int:
        return len(self._digests)

    @property
    def examples(self) -> tuple[str, ...]:
        return tuple(self._examples)

    def add(self, texts: Iterable[str]) -> None:
        for text in texts:
            if self.count > MAX_INVALID_COUNTED:
                return
            digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
            if digest not in self._digests:
                self._digests.add(digest)
                if len(self._examples) < MAX_INVALID_COUNTED:
                    self._examples.append(text[: SHOWN_CHARS + 1])  # one more, so `_shown` still marks the cut


class _ImportLines:
    """Collect the `owl:imports` triples from N-Triples arriving in chunks, splitting only their lines out.

    It collects the annotation properties' declarations too, which the same pass finds for free
    (`browl.ofn.Listing.declared`), and checks every IRI (`browl.iris.is_iri`) and language tag
    (`browl.language_tags.is_language_tag`).

    Attributes:
        importers: The IRIs that import something (at most `MAX_LISTED`): the document's own ontology.
        declared: The IRIs declared annotation properties; None once there are more than `MAX_DECLARED`.
        triples: How many lines, so triples, have arrived.
        tags: The distinct language tags that passed the check, up to `MAX_TAGS_KEPT`.
    """

    _NEEDLE = f"<{OWL_IMPORTS}>".encode()
    _DECLARATION_NEEDLE = _DECLARES_ANNOTATION_PROPERTY.encode()

    def __init__(self, found: dict[str, None], on_count: Callable[[int], None] | None = None) -> None:
        self._found = found
        self._on_count = on_count
        self.importers: set[str] = set()
        self.declared: set[str] | None = set()
        self.triples = 0
        self._pending: list[bytes] = []  # the current line's start, until its end arrives
        self._pending_bytes = 0
        self._skipping = False  # whether the current line is too long to read
        self._start = b""  # a line too long to read: its start, and its end so far, each `KEPT_LINE_BYTES` at most
        self._end = b""
        self._checked: set[bytes] = set()  # the terms checked lately, as `_NT_TERMS` finds them
        self._invalid = _Distinct()
        self._unsupported = _Distinct()
        self._warned = _Distinct()  # the tags Jena warned of
        self.tags: set[str] = set()
        self._unchecked: str | None = None  # why part of the document couldn't be checked

    @property
    def invalid_found(self) -> InvalidIRIs | None:
        """The invalid IRIs found, or part that couldn't be checked; None if neither."""
        if not self._invalid.count and self._unchecked is None:
            return None
        return InvalidIRIs(self._invalid.examples, self._invalid.count, self._unchecked)

    @property
    def unsupported_found(self) -> FoundTags | None:
        """The language tags found that browl doesn't accept; None if none.

        A tag with a line break may read as the end of one triple and the whole of others, so if the N-Triples show no
        such tag, those Jena warned of are given.
        """
        found = self._unsupported if self._unsupported.count else self._warned
        return FoundTags(found.examples, found.count) if found.count else None

    def on_warning(self, line: str) -> None:
        """Note a line of `riot`'s stderr, if it warns of a language tag."""
        if match := _TAG_WARNING.search(line):
            self._warned.add([match[1]])

    def __call__(self, chunk: bytes) -> None:
        self.triples += chunk.count(b"\n")
        if self._on_count is not None:
            self._on_count(self.triples)
        end = chunk.rfind(b"\n") + 1
        if not end:
            self._hold(chunk)
            return
        first = chunk.find(b"\n") + 1
        if self._skipping:
            self._keep_end(chunk[: first - 1])  # the long line ends in this chunk
            self._check_long_line()
            data = chunk[first:end]
        else:
            data = b"".join([*self._pending, chunk[:end]])  # each byte is joined once, so this stays linear
        self._pending, self._pending_bytes, self._skipping = [], 0, False
        self._hold(chunk[end:])
        self._scan(data)

    def _hold(self, piece: bytes) -> None:
        if self._skipping:
            self._keep_end(piece)
            return
        if not piece:
            return
        self._pending.append(piece)
        self._pending_bytes += len(piece)
        if self._pending_bytes > MAX_IMPORT_LINE_BYTES:
            held = b"".join(self._pending)
            self._start, self._end = held[:KEPT_LINE_BYTES], held[-KEPT_LINE_BYTES:]
            self._pending, self._pending_bytes, self._skipping = [], 0, True

    def _keep_end(self, piece: bytes) -> None:
        self._end = (self._end + piece[-KEPT_LINE_BYTES:])[-KEPT_LINE_BYTES:]

    def _check_long_line(self) -> None:
        """Check the IRIs, and any language tag, at the ends of a line too long to read.

        Its kept start and end must hold each IRI whole.
        """
        start, end = self._start.decode("utf-8", "replace"), self._end.decode("utf-8", "replace")
        self._start, self._end = b"", b""
        for text, check, where in (
            (start, invalid_iris_at_start, f"starting {_shown(start)}"),
            (end, invalid_iris_at_end, f"ending {_shown(end, end=True)}"),
        ):
            try:
                found = check(text)
            except RDFSyntaxError:
                self._not_checked(f"a line that isn't an N-Triples triple browl can check, {where}")
                continue
            if found is None:
                self._not_checked(f"an IRI longer than {KEPT_LINE_BYTES:,} bytes, in a line {where}")
            else:
                self._invalid.add(found)
        after_string = end.rpartition('"')[2]
        if after_string.startswith("@"):
            self._check_tag(after_string)

    def _check(self, data: bytes) -> None:
        """Check the IRIs and language tags in whole lines, each once (`MAX_CHECKED_KEPT`)."""
        new = [term for term in dict.fromkeys(_NT_TERMS.findall(data)) if term and term not in self._checked]
        if len(self._checked) + len(new) > MAX_CHECKED_KEPT:
            self._checked.clear()
        self._checked.update(term for term in new if len(term) <= MAX_CHECKED_BYTES)
        self._invalid.add(invalid_iris(term[1:-1].decode("utf-8", "replace") for term in new if term.startswith(b"<")))
        for term in new:
            if term.startswith(b"@"):
                self._check_tag(term.decode("utf-8", "replace").removesuffix("\n"))

    def _check_tag(self, written: str) -> None:
        """Check a language tag, given from its `@` to the end of its triple."""
        if match := _NT_TAG.fullmatch(written):
            if len(self.tags) < MAX_TAGS_KEPT:
                self.tags.add(match[1])
            return
        tag = written[1:].removesuffix(" .")
        if tag.endswith(" )>>"):
            tag = tag.rstrip(" )>")
        self._unsupported.add([_with_line_break(tag.removesuffix("--ltr").removesuffix("--rtl"))])

    def _not_checked(self, reason: str) -> None:
        if self._unchecked is None:
            self._unchecked = reason

    def _scan(self, data: bytes) -> None:
        self._check(data)
        self._scan_declarations(data)
        end = len(data)
        start = data.find(self._NEEDLE)
        while start >= 0:
            line_start = data.rfind(b"\n", 0, start) + 1
            line_end = data.find(b"\n", start)
            if match := _NT_IMPORT.match(data[line_start:line_end].decode("utf-8", "replace")):
                if match[1] is not None and len(self.importers) < MAX_LISTED:
                    self.importers.add(match[1])
                self._found[match[2]] = None
                if len(self._found) > MAX_LISTED:  # enough to fail the load; keep no more
                    return
            start = data.find(self._NEEDLE, line_end, end)

    def _scan_declarations(self, data: bytes) -> None:
        start = data.find(self._DECLARATION_NEEDLE)
        while start >= 0 and self.declared is not None:
            line_start = data.rfind(b"\n", 0, start) + 1
            line_end = data.find(b"\n", start)
            if match := _NT_DECLARATION.match(data[line_start:line_end].decode("utf-8", "replace")):
                self.declared.add(match[1])
                if len(self.declared) > MAX_DECLARED:
                    self.declared = None
                    return
            start = data.find(self._DECLARATION_NEEDLE, line_end)


async def list_rdf_imports(
    path: Path, syntax: FileSyntax, settings: Settings, on_count: Callable[[int], None] | None = None
) -> Listing:
    """Return what an RDF document imports, each once, and how many triples it holds, parsing it with Jena's `riot`.

    `on_count`, if given, is called with the triples read so far, as they arrive. Every IRI and language tag is checked
    (`Listing.invalid_iris`, `unsupported_tags`, `unregistered_tags`). Of a Turtle document that holds tags Turtle's
    grammar forbids, only the unsupported tags are returned, as `riot` can't read it.

    Raises:
        StageError: `riot` couldn't parse it, for any other reason.
    """
    found: dict[str, None] = {}
    command = [str(settings.jena_home / "bin" / "riot"), f"--syntax={SYNTAX_NAMES[syntax]}", "--output=nt", str(path)]
    lines = _ImportLines(found, on_count)
    completed = await run_process(
        command, timeout_s=SCAN_TIMEOUT_S, on_line=lines.on_warning, on_stdout=lines, name="riot"
    )
    if reason := completed.limit_reason("listing imports (riot)", f"{SCAN_TIMEOUT_S:g} s"):
        raise StageError(reason)
    if not completed.ok:
        if syntax is FileSyntax.TURTLE and (tags := await asyncio.to_thread(_tags_breaking_turtle, path)) is not None:
            return Listing([], unsupported_tags=tags)
        raise StageError(f"parse error: Jena couldn't read {path.name} as {SYNTAX_NAMES[syntax]}:\n{completed.output}")
    declared = None if lines.declared is None else frozenset(lines.declared)
    return Listing(
        list(found),
        frozenset(lines.importers),
        lines.triples,
        declared,
        lines.invalid_found,
        lines.unsupported_found,
        await asyncio.to_thread(_unregistered, lines.tags),  # in a thread, as the first look-up reads a file
    )


def _tags_breaking_turtle(path: Path) -> FoundTags | None:
    """Return the unsupported language tags at the start of a Turtle document that `riot` couldn't read.

    None if Turtle's grammar allows all its tags, so they aren't why, or if it's gzipped and corrupt.
    `MAX_TURTLE_SCANNED` bounds what's read.
    """
    try:
        with open_file(path) as file:
            data = file.read(MAX_TURTLE_SCANNED)
    except (OSError, EOFError, zlib.error):  # gzip's errors: `BadGzipFile` (an `OSError`), cut short, corrupt
        return None
    found = _Distinct()
    forbidden = False
    for match in _TURTLE_TOKENS.finditer(data):
        if match[1] is None or match.end() == MAX_TURTLE_SCANNED:  # the last tag read may be cut off
            continue
        written = match[1].decode("utf-8", "replace").rstrip(".")  # a triple's end may follow with no space
        forbidden = forbidden or not _TURTLE_TAG.fullmatch(written)
        tag = written.removesuffix("--ltr").removesuffix("--rtl")
        if not is_language_tag(tag):
            found.add([tag])
    return FoundTags(found.examples, found.count) if forbidden else None


def _with_line_break(tag: str) -> str:
    """Return an unsupported tag as it is, or with a line break if it looks supported: it was cut off at one."""
    return f"{tag}\n" if is_language_tag(tag) else tag


def _unregistered(tags: Iterable[str]) -> FoundTags | None:
    """Return those of the tags whose language isn't registered; None if all are."""
    found = sorted(tag for tag in tags if not is_registered(tag))
    return FoundTags(tuple(found[:MAX_INVALID_COUNTED]), len(found)) if found else None


def _shown(text: str, *, end: bool = False) -> str:
    """Return an IRI, a tag or a line quoted for a message, shortened to `SHOWN_CHARS`, its end kept if `end`."""
    if len(text) > SHOWN_CHARS:
        text = "…" + text[-SHOWN_CHARS:] if end else text[:SHOWN_CHARS] + "…"
    return repr(text)


def log_found(what: str, found: InvalidIRIs | FoundTags, iri: str | None) -> None:
    """Log what the check found (`what`) in the upload, or the first few in the import `iri`, as messages quote fewer.

    An import's are third parties' content, and a load may fetch many, so they mustn't fill the log.
    """
    if not found.examples:
        return
    if iri is None:
        holder, listed = "the upload", found.examples
    else:
        holder, listed = f"import {iri}", found.examples[:MAX_INVALID_SHOWN]
    logger.warning("%s in %s: %s", what, holder, ", ".join(map(_shown, listed)))


def _counted(found: InvalidIRIs | FoundTags, one: str, many: str, *, upload: bool) -> tuple[str, str]:
    """Return how many were found, as `one` or a number of `many`, and the first few, quoted; an import's first only."""
    examples = found.examples[: MAX_INVALID_SHOWN if upload else 1]
    quoted = ", ".join(map(_shown, examples))
    if found.count > MAX_INVALID_COUNTED:
        return f"more than {MAX_INVALID_COUNTED:,} {many}", f"{quoted}, and more"
    if found.count > len(examples):
        quoted += f", and {found.count - len(examples)} more"
    return one if found.count == 1 else f"{found.count:,} {many}", quoted


def unsupported_tags_reason(found: FoundTags, *, upload: bool) -> str:
    """Return why a document with language tags browl doesn't accept fails the load, or is dropped.

    The arguments are as for `invalid_iris_reason`.
    """
    many, quoted = _counted(found, "a language tag", "language tags", upload=upload)
    if not upload:
        return f"unsupported language tags: it holds {many} browl doesn't support: {quoted}"
    return (
        f"unsupported language tags: the uploaded file holds {many} browl doesn't support: {quoted}. browl supports a"
        " language's code of 2 or 3 letters, which an extended language, a script and a region may follow, in that"
        " order, e.g. 'en', 'en-US', 'zh-yue' or 'zh-Hant-TW'. Correct the tags, and upload it again."
    )


def invalid_iris_reason(invalid: InvalidIRIs, *, upload: bool) -> str:
    """Return why a document with invalid IRIs fails the load, or is dropped.

    Args:
        invalid: What the check found.
        upload: Whether the document is the upload, which the message names and says to correct; else it's an import,
            whose reason the status shows beside its IRI, so only the first IRI is quoted.
    """
    holder = "the uploaded file" if upload else "it"
    parts = []
    if invalid.count:
        many, quoted = _counted(invalid, "an IRI", "IRIs", upload=upload)
        parts.append(f"{holder} holds {many} not valid by RFC 3987: {quoted}")
    if invalid.unchecked is not None:
        parts.append(f"{holder} holds {invalid.unchecked}, which browl can't check")
    reason = "invalid IRIs: " + "; and ".join(parts)
    return f"{reason}. Correct the IRIs, and upload it again." if upload else reason


_EMBEDS_IPV4_LAST = tuple(
    ipaddress.IPv6Network(network)
    for network in (
        "64:ff9b::/96",  # NAT64
        "::/96",  # IPv4-compatible (deprecated)
        "::ffff:0:0:0/96",  # IPv4-translated (SIIT)
    )
)
"""IPv6 networks whose addresses end in an IPv4 address that NAT64 or SIIT may route to, which `ipaddress` ignores."""


def is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return whether an address is on the public internet: not loopback, private, link-local, reserved or multicast.

    An IPv6 address that embeds an IPv4 one (mapped, 6to4, Teredo, NAT64, IPv4-compatible or -translated) is judged by
    both. Deprecated site-local IPv6 addresses (`fec0::/10`) aren't public.
    """
    if not address.is_global or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.is_site_local:
            return False
        embedded = [address.ipv4_mapped, address.sixtofour, *(address.teredo or ())]
        if any(address in network for network in _EMBEDS_IPV4_LAST):
            embedded.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        return all(is_public(inner) for inner in embedded if inner is not None)
    return True


BAD_PORTS = frozenset(
    {0, 1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79, 87, 95, 101, 102, 103, 104, 109}
    | {110, 111, 113, 115, 117, 119, 123, 135, 137, 139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530}
    | {531, 532, 540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723, 2049, 3659, 4045, 4190}
    | {5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}
)
"""The ports browsers never send HTTP to (the Fetch Standard's bad ports), e.g. mail's; imports aren't fetched from them
either. An allowlist (80, 443, …) would also drop imports served on other ports."""

AddressCheck = Callable[[ipaddress.IPv4Address | ipaddress.IPv6Address], bool]


class BlockedAddressError(httpcore2.ConnectError):
    """A host resolved to no address that imports may be fetched from, or its port is one of `BAD_PORTS`."""


class GuardedBackend(httpcore2.AsyncNetworkBackend):
    """A network backend that connects only to addresses the check allows, and ports not in `BAD_PORTS`.

    It connects to the very address it checked, so a host can't pass the check with one address and then be reached
    at another (DNS rebinding). TLS still checks the certificate against the host's name.

    Args:
        allowed: Whether an address may be connected to; `is_public` if not given.
    """

    def __init__(self, allowed: AddressCheck | None = None) -> None:
        """Wrap httpcore's own backend."""
        self._allowed = allowed or is_public
        self._backend = httpcore2.AnyIOBackend()

    async def connect_tcp(  # noqa: D102
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        if port in BAD_PORTS:
            raise BlockedAddressError(f"port {port} is blocked, as browsers block it")
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(timeout):
                infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, TimeoutError) as failed:
            raise httpcore2.ConnectError(f"couldn't resolve {host}: {failed}") from failed
        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
        allowed = [address for address in addresses if self._allowed(ipaddress.ip_address(address.partition("%")[0]))]
        if not allowed:
            # The addresses are logged, not given in the reason, which the status page shows: they can be internal.
            logger.warning("Refused to connect to %s, which resolved only to %s", host, ", ".join(addresses))
            raise BlockedAddressError(f"{host} has no public address")
        errors: list[httpcore2.ConnectError] = []
        for address in allowed:
            try:
                return await self._backend.connect_tcp(address, port, timeout, local_address, socket_options)
            except httpcore2.ConnectError as failed:
                errors.append(failed)
        raise errors[-1]

    async def connect_unix_socket(  # noqa: D102
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        raise httpcore2.ConnectError("imports aren't fetched over Unix sockets")

    async def sleep(self, seconds: float) -> None:  # noqa: D102
        await self._backend.sleep(seconds)


def fetch_client(allowed: AddressCheck | None = None) -> httpx2.AsyncClient:
    """Return an HTTP client for fetching imports, which connects only to addresses the check (`is_public`) allows.

    It ignores proxy settings in the environment, which would make the proxy, not the import's host, the address
    checked.
    """
    transport = httpx2.AsyncHTTPTransport(trust_env=False)
    # httpx2's transport takes no network backend, so its pool is replaced with one that uses the guarded backend.
    transport._pool = httpcore2.AsyncConnectionPool(
        ssl_context=httpx2.create_ssl_context(trust_env=False), network_backend=GuardedBackend(allowed)
    )
    return httpx2.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        timeout=httpx2.Timeout(CONNECT_TIMEOUT_S, read=IDLE_S),
        headers={"Accept": ACCEPT, "User-Agent": user_agent()},
    )


def user_agent() -> str:
    """Return the User-Agent for fetching imports: browl's public version, without the local part after a `+`.

    The local part names the commit and whether it had uncommitted changes, which other hosts needn't learn.
    """
    return f"browl/{browl.__version__.partition('+')[0]}"


class FetchError(Exception):
    """An import couldn't be fetched; the message says why, for the upload page."""


@dataclass(frozen=True)
class Fetched:
    """A fetched import's file.

    Attributes:
        syntax: Its syntax.
        gzipped: Whether it's gzipped, as it arrived.
        size: How much it counts against the limits: the larger of its size as stored and decompressed.
    """

    syntax: FileSyntax
    gzipped: bool
    size: int


async def fetch(
    client: httpx2.AsyncClient,
    iri: str,
    path: Path,
    settings: Settings,
    max_bytes: int | None = None,
    timeout_s: float = FETCH_TIMEOUT_S,
) -> Fetched:
    """Fetch an import into a file, returning its syntax and size; the file is removed if the fetch fails.

    A gzipped import (not just sent with `Content-Encoding: gzip`, which is undone as it arrives) is stored gzipped,
    its syntax that of its decompressed content, and both its sizes, as stored and decompressed, within `max_bytes`.

    Args:
        client: The client to fetch with (`fetch_client`).
        iri: The import's IRI.
        path: Where to write it.
        settings: The settings.
        max_bytes: The most it may be, as stored or decompressed: what's left of `MAX_UPLOAD_BYTES` for all imports;
            all of it if not given.
        timeout_s: The longest it may take.

    Raises:
        FetchError: It isn't an `http` or `https` IRI, its host isn't public, the request failed, it's too large, the
            jobs volume is low on space, it isn't in a syntax browl reads, or it's gzipped but not valid gzip or far
            larger than its content.
    """
    if not is_web_iri(iri):
        raise FetchError("only http and https imports are fetched")
    try:
        async with asyncio.timeout(timeout_s):
            return await _fetch(client, iri, path, settings, max_bytes)
    except TimeoutError as error:
        path.unlink(missing_ok=True)
        raise FetchError(f"fetching took longer than {timeout_s:g} s") from error
    except BaseException:
        path.unlink(missing_ok=True)
        raise


async def _fetch(
    client: httpx2.AsyncClient, iri: str, path: Path, settings: Settings, max_bytes: int | None
) -> Fetched:
    limit = settings.max_upload_bytes if max_bytes is None else max_bytes
    sample = b""
    gunzip: Gunzip | None = None
    size = 0
    checked_at = 0
    try:
        async with client.stream("GET", iri) as response:
            if not response.is_success:
                raise FetchError(f"HTTP {response.status_code} from {response.url}")
            content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            url_path = response.url.path
            file = await asyncio.to_thread(path.open, "wb")
            try:
                buffer = bytearray()
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise FetchError(_too_large(limit, settings))
                    if size - checked_at > SPACE_CHECK_BYTES or not checked_at:
                        checked_at = size
                        if await asyncio.to_thread(free_bytes, path.parent) < FREE_SPACE_MARGIN_BYTES:
                            raise FetchError("the jobs volume is low on space")
                    if len(sample) < SNIFF_BYTES:
                        sample += chunk[: SNIFF_BYTES - len(sample)]
                        if gunzip is None and sample.startswith(GZIP_MAGIC):
                            gunzip = Gunzip(limit, SNIFF_BYTES)
                    buffer += chunk
                    if len(buffer) >= WRITE_BYTES:
                        await asyncio.to_thread(_write, file, buffer, gunzip)
                        buffer.clear()
                await asyncio.to_thread(_write, file, buffer, gunzip)
                if gunzip is not None:
                    gunzip.finish()
            finally:
                await asyncio.to_thread(file.close)
    except GunzipLimitError as error:
        raise FetchError(_too_large(limit, settings, "decompressed")) from error
    except GunzipError as error:
        raise FetchError(f"gzipped, but {error}") from error
    except httpx2.TooManyRedirects as error:
        raise FetchError(f"more than {MAX_REDIRECTS} redirects") from error
    except httpx2.UnsupportedProtocol as error:
        raise FetchError(f"redirected to an unsupported scheme: {error}") from error
    except httpx2.TimeoutException as error:
        raise FetchError(f"timed out ({type(error).__name__})") from error
    except httpx2.HTTPError as error:
        raise FetchError(str(error) or type(error).__name__) from error
    except httpx2.InvalidURL as error:  # not an HTTPError: e.g. a host name that isn't valid IDNA
        raise FetchError(f"not a valid URL: {error}") from error
    syntax = sniff_syntax(sample if gunzip is None else gunzip.sample)
    if syntax is None and _turtle_by_name(content_type, url_path, gunzip is not None):
        syntax = FileSyntax.TURTLE
    if syntax not in STORED_SUFFIXES:
        found = syntax or "unknown"
        raise FetchError(
            f"not in a syntax browl reads (RDF/XML, Turtle, OWL Functional Syntax, each optionally gzipped): {found}"
        )
    return Fetched(syntax, gunzip is not None, size if gunzip is None else max(size, gunzip.size))


def _too_large(limit: int, settings: Settings, how: str = "") -> str:
    """Return the reason an import larger than `limit` is dropped; `how` says how it's measured, e.g. decompressed."""
    larger = f"larger {how} than" if how else "larger than"
    if limit == settings.max_upload_bytes:
        return f"{larger} {limit:,} bytes (MAX_UPLOAD_BYTES)"
    return f"{larger} the {limit:,} bytes left of MAX_UPLOAD_BYTES for all imports together"


def _turtle_by_name(content_type: str, url_path: str, gzipped: bool) -> bool:
    """Return whether an import whose start isn't distinctive is Turtle, by its content type or its URL's suffix.

    The suffix counts only for a gzipped import whose content type doesn't give its syntax (`UNTYPED_GZIP_TYPES`).
    """
    if content_type in TURTLE_TYPES:
        return True
    return gzipped and content_type in UNTYPED_GZIP_TYPES and url_path.lower().endswith(TURTLE_GZIP_SUFFIXES)


def _write(file: BinaryIO, data: bytearray, gunzip: Gunzip | None) -> None:
    """Write a piece of an import; a gzipped one's is decompressed first, only to count it.

    Raises:
        GunzipError: The gzipped import isn't valid gzip, or decompresses to more than its limit.
    """
    if gunzip is not None:
        gunzip.feed(data)
    file.write(data)


def catalog_names(iri: str) -> list[str]:
    """Return the names an import may be requested by, for the catalog: the IRI, and other spellings of it.

    The OWLAPI writes a file IRI as `file:/path`, Jena as `file:///path`; a relative import in RDF, resolved against
    the document's own file IRI, can come out either way.
    """
    if not iri.startswith("file:"):
        return [iri]
    path = re.sub(r"^file:(//(localhost)?)?", "", iri)
    return list(dict.fromkeys([iri, f"file:{path}", f"file://{path}", f"file://localhost{path}"]))


def write_catalog(path: Path, entries: dict[str, Path]) -> None:
    """Write an XML catalog that maps each import IRI to a file, as ROBOT's `--catalog` reads it.

    An IRI with a character XML can't hold is left out, rather than make the catalog unreadable: such an IRI can't be
    fetched, and a reasoning run that reaches it fails, naming it.
    """
    catalog = ET.Element("catalog", xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog", prefer="public")
    for iri, file in entries.items():
        if _NOT_XML.search(iri):
            logger.warning("Left the import %r out of the catalog: XML can't hold its IRI", iri)
            continue
        for name in catalog_names(iri):
            # Not `resolve()`d: `riot` resolves a relative import against the path as given, symlinks and all, and
            # the OWLAPI against the URI it reads the file from, which must then be the same.
            ET.SubElement(catalog, "uri", name=name, uri=file.absolute().as_uri())
    ET.ElementTree(catalog).write(path, encoding="utf-8", xml_declaration=True)


def empty_ontology(iri: str) -> str:
    """Return an empty ontology with the IRI, in OWL Functional Syntax, which a dropped import is mapped to."""
    return f"Ontology(<{iri}>)\n" if re.fullmatch(_IRI, iri) else "Ontology()\n"


@dataclass
class _Document:
    path: Path
    syntax: FileSyntax
    iri: str | None  # None for the upload


async def list_imports(
    document: _Document, settings: Settings, on_count: Callable[[int], None] | None = None
) -> Listing:
    """Return what a document imports; an OFN document is converted to Turtle, which then stands in for it.

    The triples are counted too, an OFN document's in its Turtle, and `on_count`, if given, called with the count so
    far. Every IRI and language tag is checked by `list_rdf_imports`, in an OFN document's Turtle too, which `riot`
    reads only for that and the count: the OWLAPI's listing is kept.

    Raises:
        StageError: It couldn't be parsed.
    """
    if document.syntax is not FileSyntax.OFN:
        return await list_rdf_imports(document.path, document.syntax, settings, on_count)
    converted = (
        document.path.with_name(CONVERTED) if document.iri is None else plain_path(document.path).with_suffix(".ttl")
    )
    found = await convert_ofn(document.path, converted, settings)
    document.path, document.syntax = converted, FileSyntax.TURTLE
    checked = await list_rdf_imports(converted, FileSyntax.TURTLE, settings, on_count)
    return replace(checked, imports=found.imports, names=found.names, declared=found.declared)


class _Closure:
    """A walk over an upload's import closure: each document listed in turn, each new import fetched, within limits."""

    def __init__(
        self,
        directory: Path,
        settings: Settings,
        client: httpx2.AsyncClient,
        report: Callable[[str, float | None, str | None], None] | None = None,
    ) -> None:
        self.directory = directory
        self.report = report or (lambda detail, fraction, iri: None)
        self.counts: dict[Path, int] = {}  # each document's triples, by its file (an OFN document's Turtle)
        self.read = 0  # the imports read so far
        self.settings = settings
        self.client = client
        self.results: dict[str, ImportResult] = {}
        self.unregistered_tags: list[UnregisteredTags] = []
        self.files: dict[str, _Document] = {}
        self.queue: deque[_Document] = deque()
        self.own: frozenset[str] = frozenset()  # the upload's own IRIs, which an import cycle may lead back to
        self.declared: set[str] | None = set()  # the annotation properties the documents read declare, if not too many
        self.attempts = 0
        self.budget = settings.max_upload_bytes  # left for all imports together
        self.deadline = asyncio.get_running_loop().time() + FETCH_ALL_TIMEOUT_S

    async def walk(self, upload: _Document) -> None:
        """List the upload's imports, fetch them, and so on for each one fetched.

        Raises:
            StageError: The upload couldn't be parsed, or holds an invalid IRI or an unsupported language tag,
                or the documents list more than `MAX_LISTED` imports.
        """
        self.queue.append(upload)
        while self.queue:
            document = self.queue.popleft()
            if document.iri is None:
                doing = "Parsing the uploaded file"
            else:
                self.read += 1
                doing = f"Reading import {self.read} of {len(self.files)} fetched so far"
            self.report(doing, None, document.iri)

            def on_count(triples: int, doing: str = doing, iri: str | None = document.iri) -> None:
                self.report(f"{doing} · {triples:,} triples so far", None, iri)

            source = document.path  # an OFN document's, which its Turtle then stands in for
            try:
                listing = await list_imports(document, self.settings, on_count)
                self._refuse_invalid(listing, document.iri)
            except StageError as error:
                if document.iri is None:
                    raise
                # Only the first line, quoted: the rest may be riot's output, echoing the import's text.
                logger.warning("Import %s dropped: %r", document.iri, str(error).partition("\n")[0])
                self._drop(document.iri, self.results[document.iri].imported_by, str(error))
                del self.files[document.iri]
                for path in {source, document.path}:
                    await asyncio.to_thread(path.unlink, missing_ok=True)
                continue
            if listing.triples is not None:
                self.counts[document.path] = listing.triples
            self._declare(listing.declared)
            if (tags := listing.unregistered_tags) is not None:
                log_found("Unregistered language tags", tags, document.iri)
                self.unregistered_tags.append(
                    UnregisteredTags(document.iri, tags.examples[:MAX_INVALID_SHOWN], tags.count)
                )
            if document.iri is None:
                self.own = listing.names
            for iri in listing.imports:
                if iri in self.own:  # the ontology itself, which ROBOT already holds, and the store mustn't load twice
                    logger.info("Not fetching %s, imported by %s: it's the ontology's own IRI", iri, document.iri)
                elif iri not in self.results:
                    await self._add(iri, document.iri)

    def _refuse_invalid(self, listing: Listing, iri: str | None) -> None:
        """Refuse the upload, or the import `iri`, if it holds an invalid IRI or an unsupported language tag.

        Raises:
            StageError: It does.
        """
        upload = iri is None
        reasons = []
        if listing.invalid_iris is not None:
            log_found("Invalid IRIs", listing.invalid_iris, iri)
            reasons.append(invalid_iris_reason(listing.invalid_iris, upload=upload))
        if listing.unsupported_tags is not None:
            log_found("Unsupported language tags", listing.unsupported_tags, iri)
            reasons.append(unsupported_tags_reason(listing.unsupported_tags, upload=upload))
        if reasons:
            raise StageError((" Also, " if upload else "; ").join(reasons))

    def _declare(self, declared: frozenset[str] | None) -> None:
        """Add a document's annotation-property declarations to the load's, unless they come to too many."""
        if self.declared is None:
            return
        if declared is None or len(self.declared | declared) > MAX_DECLARED:
            logger.warning(
                "The files declare more than %d annotation properties; the store's declarations will say which are"
                " undeclared",
                MAX_DECLARED,
            )
            self.declared = None
        else:
            self.declared |= declared

    async def _add(self, iri: str, imported_by: str | None) -> None:
        """Fetch a newly listed import, or drop it if it can't be, or is past a limit."""
        if len(self.results) >= MAX_LISTED:
            raise StageError(f"the ontology and its imports list more than {MAX_LISTED} imports")
        remaining_s = self.deadline - asyncio.get_running_loop().time()
        if self.attempts >= MAX_IMPORTS:
            self._drop(iri, imported_by, f"more than {MAX_IMPORTS} imports")
        elif remaining_s <= 0:
            self._drop(iri, imported_by, f"fetching all imports took longer than {FETCH_ALL_TIMEOUT_S:g} s")
        elif self.budget <= 0:
            self._drop(iri, imported_by, "the imports fetched already add up to MAX_UPLOAD_BYTES")
        else:
            self.attempts += 1
            path = self.directory / str(len(self.results) + 1)
            logger.info("Fetching import %s", iri)
            self.report(f"Fetching import {self.attempts}", None, iri)
            timeout_s = min(FETCH_TIMEOUT_S, remaining_s)
            try:
                fetched = await fetch(self.client, iri, path, self.settings, self.budget, timeout_s)
            except FetchError as error:
                logger.warning("Import %s dropped: %s", iri, error)
                self._drop(iri, imported_by, str(error))
                return
            suffix = stored_suffix(fetched.syntax, fetched.gzipped)
            stored = await asyncio.to_thread(path.rename, path.with_name(path.name + suffix))
            self.budget -= fetched.size
            self.results[iri] = ImportResult(iri, imported_by)
            self.files[iri] = _Document(stored, fetched.syntax, iri)
            self.queue.append(self.files[iri])

    def _drop(self, iri: str, imported_by: str | None, reason: str) -> None:
        self.results[iri] = ImportResult(iri, imported_by, reason)


async def imports_stage(context: JobContext, allowed: AddressCheck | None = None) -> None:
    """Fetch the upload's imports, recursively, and write the catalog that maps every one of them to a local file.

    Sets the context's `catalog`, `imports` and `import_files`, and `converted` for an OFN upload, and its SHA-256
    (`JobContext.sha256`), for its download; the triples in each RDF file read (`JobContext.triple_counts`), and the
    annotation properties the files declare (`JobContext.declared_annotation_properties`). An import that can't be
    fetched or read, holds an invalid IRI, or is past a limit, is dropped, and listed as such.
    Reports the document being fetched or read, and the count so far.

    Args:
        context: The job.
        allowed: Whether an address may be fetched from; `is_public` if not given.

    Raises:
        StageError: The upload couldn't be parsed, or holds an invalid IRI or an unsupported language tag, or
            the documents list more than `MAX_LISTED` imports.
    """
    if context.upload is None:
        return
    directory = context.upload.parent / IMPORTS_DIR
    await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)
    await asyncio.to_thread(directory.mkdir)
    upload = _Document(context.upload, stored_syntax(context.upload), None)
    async with fetch_client(allowed) as client:
        closure = _Closure(directory, context.settings, client, context.report)
        await closure.walk(upload)
    catalog = context.upload.with_name(CATALOG)
    entries = await asyncio.to_thread(_catalog_entries, directory, closure.results, closure.files)
    await asyncio.to_thread(write_catalog, catalog, entries)
    context.catalog = catalog
    context.converted = upload.path if upload.path != context.upload else None
    if context.converted is not None:
        context.report("Hashing the converted Turtle")
        context.sha256[context.converted.name] = await asyncio.to_thread(file_sha256, context.converted)
    context.imports = list(closure.results.values())
    context.unregistered_tags = closure.unregistered_tags
    context.import_files = {iri: document.path for iri, document in closure.files.items()}
    context.triple_counts = closure.counts
    context.declared_annotation_properties = None if closure.declared is None else frozenset(closure.declared)


def _catalog_entries(directory: Path, results: dict[str, ImportResult], files: dict[str, _Document]) -> dict[str, Path]:
    """Map each fetched import to its file, and each dropped one to an empty ontology of its own."""
    entries = {iri: document.path for iri, document in files.items()}
    for number, iri in enumerate(iri for iri in results if iri not in files):
        entries[iri] = _write_empty(directory, iri, number)
    return entries


def _write_empty(directory: Path, iri: str, number: int) -> Path:
    path = directory / f"empty-{number}.ofn"
    path.write_text(empty_ontology(iri), encoding="utf-8")
    return path

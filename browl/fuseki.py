"""Async SPARQL client for Fuseki: SELECT results read as TSV, DESCRIBE and CONSTRUCT results as N-Triples.

Every response is checked strictly, because a query that fails after Fuseki has sent HTTP 200 still ends normally,
with the error appended as text (DESIGN.md §2.14). A query fails, raising `SparqlError`, when Fuseki answers with any
status other than 2xx, when the connection fails or the body ends early, when it doesn't answer in time, and when the
result doesn't parse. A failed query never looks like a short result. A result that breaks off cleanly at a row
boundary, or fails with no error text appended, still looks whole to that parsing, so bulk queries go through
`FusekiClient.bulk_select`, which checks that the result reached its end (P-9).
"""

from __future__ import annotations

import asyncio
import codecs
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

import httpx2

from browl.rdf import (
    IRI,
    XSD_BOOLEAN,
    Literal,
    RDFSyntaxError,
    Term,
    check_ntriples_triple,
    parse_tsv_header,
    parse_tsv_row,
)

QUERY_TIMEOUT_S = 30.0
"""Time limit for a whole buffered query (`select`, `construct`): ample for a page's queries (2–4 ms each, S-4)."""

STREAM_READ_TIMEOUT_S = 600.0
"""Time limit for each wait for data while streaming, whose total time depends on the ontology's size."""

CONSTRUCT_MAX_BYTES = 64 * 2**20
"""Largest result `construct` holds by default, so a malformed or huge result can't grow without bound. The CONSTRUCTs
whose results a render worker parses are capped lower, at `RENDER_MAX_BYTES` (DESIGN.md §2.1)."""

MAX_LINE_CHARS = 16 * 2**20
"""Longest line accepted in any result, so a malformed one can't grow without bound."""

ADMIN_TIMEOUT_S = 120.0
"""Time limit for an admin protocol call: opening a store is quick, but removing one deletes its files."""

PING_TIMEOUT_S = 2.0
"""Time limit for the whole of a ping (`ping`)."""

PREFIXES = """PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
"""
"""The prologue of browl's queries (`NamedQuery.prologue`)."""

UNION_GRAPHS = (IRI("urn:x-arq:DefaultGraph"), IRI("urn:x-arq:UnionGraph"))
"""The default graphs of a query that sees the ontology and its imports, sent as the SPARQL Protocol's
`default-graph-uri`: the default graph merged with every named graph, as a set, so a triple both state counts once
(DESIGN.md §2.4)."""

END_VARIABLE = "browl_end"
"""The variable that marks a bulk result's last row (`FusekiClient.bulk_select`); bulk queries mustn't use it, which
`BulkSelectStream` checks in the result, not the query, whose IRIs may contain the name."""

TSV = "text/tab-separated-values"
NTRIPLES = "application/n-triples"
SPARQL_QUERY = "application/sparql-query"
_ERROR_TEXT_LIMIT = 1000  # characters of an error response kept in the exception
_HTTP_TIMEOUT = httpx2.Timeout(QUERY_TIMEOUT_S, read=STREAM_READ_TIMEOUT_S)
# Fuseki's datasets have plain names; anything else could reach other endpoints, such as the unauthenticated admin
# protocol's under "/$/".
_DATASET = re.compile(r"[A-Za-z0-9_-]+")
# `NamedQuery.name`: nothing that could end the comment it's sent in, nor that the pattern in
# docker/fuseki/log4j2.properties doesn't take, which would log the query's text.
_QUERY_NAME = re.compile(r"[a-z0-9-]+(?:\.rq)?")
_END = Literal("true", XSD_BOOLEAN)  # the value of `END_VARIABLE` in a bulk result's last row


class SparqlError(Exception):
    """A SPARQL query failed: Fuseki refused it or failed, the connection broke, or the result is malformed."""


class SparqlTimeoutError(SparqlError):
    """A SPARQL query didn't finish in time."""


class ResultTooLargeError(SparqlError):
    """A SPARQL query's result is larger than its caller's limit."""


@dataclass(frozen=True, slots=True)
class NamedQuery:
    """A SPARQL query with its name, which is sent with it, so Fuseki's log says which query ran (DESIGN.md §2.4).

    `FusekiClient` sends nothing else, so no query goes unnamed. A query in a file gets the file's name
    (`browl.precache.core.sparql_file`).

    Attributes:
        name: Its name: lowercase letters, digits and dashes, and a file's `.rq`.
        text: The query, without its prologue. It may be a template, for `for_entity` and `filled` to fill.
        prologue: Its `PREFIX` and `BASE` declarations: `PREFIXES`, unless it needs others or none.
        entity: The entity it's about, if it's about one, which is logged with its name.
    """

    name: str
    text: str
    prologue: str = PREFIXES
    entity: IRI | None = None

    def __post_init__(self) -> None:
        """Check the name and the entity, so neither can end the comment they're sent in (`sent`).

        Raises:
            ValueError: The name isn't one.
            RDFSyntaxError: The entity isn't an IRI; checked again, as `IRI.trusted` doesn't.
        """
        if not _QUERY_NAME.fullmatch(self.name):
            raise ValueError(f"not a query name: {self.name[:200]!r}")
        if self.entity is not None:
            IRI(self.entity)

    @property
    def sent(self) -> str:
        """Return the query as it's sent: a comment with its name and entity, its prologue, then its text.

        The Fuseki image's log keeps only the comment (`docker/fuseki/log4j2.properties`).
        """
        entity = "" if self.entity is None else f" <{self.entity}>"
        return f"# {self.name}{entity}\n{self.prologue}\n{self.text}"

    def for_entity(self, iri: str) -> NamedQuery:
        """Return the query about an entity, whose IRI replaces the placeholder `$entity`.

        Raises:
            ValueError: The query has no `$entity`.
            RDFSyntaxError: The IRI isn't valid.
        """
        entity = IRI(iri)
        return replace(self.filled({"$entity": f"<{entity}>"}), entity=entity)

    def filled(self, parts: dict[str, str]) -> NamedQuery:
        """Return the query with each of its placeholders replaced.

        The query files are valid SPARQL as they are, as `tests/test_sparql.py` checks: a placeholder is a variable,
        such as `$entity`, or an empty `VALUES` block. The dataset a query sees isn't in its text, but sent with it
        (`FusekiClient.select`'s `default_graphs`).

        Raises:
            ValueError: The query lacks a placeholder.
        """
        text = self.text
        for placeholder, value in parts.items():
            if placeholder not in text:
                raise ValueError(f"no {placeholder} in the query")
            text = text.replace(placeholder, value)
        return replace(self, text=text)

    def limited(self, limit: int) -> NamedQuery:
        """Return the query with a `LIMIT` at its end."""
        return replace(self, text=f"{self.text}LIMIT {limit}\n")


@dataclass(frozen=True, slots=True)
class SelectResult:
    """A SELECT query's whole result.

    Attributes:
        variables: The result's variables, without '?', in column order.
        rows: One tuple per solution, in column order; None for an unbound variable.
    """

    variables: tuple[str, ...]
    rows: list[tuple[Term | None, ...]]


class SelectStream:
    """A SELECT result read as it arrives: iterate it for the rows, each a tuple in column order.

    Attributes:
        variables: The result's variables, without '?', in column order.
    """

    def __init__(self, variables: tuple[str, ...], batches: AsyncIterator[list[str]]) -> None:
        """Wrap the batches of lines after the header line."""
        self.variables = variables
        self._batches = batches

    async def __aiter__(self) -> AsyncIterator[tuple[Term | None, ...]]:
        """Yield each row, parsed.

        Raises:
            SparqlError: The rest of the result fails or doesn't parse.
        """
        width = len(self.variables)
        async for batch in self._batches:
            for line in batch:
                try:
                    row = parse_tsv_row(line, width)
                except RDFSyntaxError as error:
                    raise SparqlError(f"malformed SELECT result: {error}") from error
                yield row


class BulkSelectStream:
    """A bulk SELECT result read as it arrives and checked to be whole: iterate it for the rows, in column order.

    The query's result ends in a marker row, which binds only `END_VARIABLE`; every other row leaves it unbound. The
    marker isn't yielded, and the column is left out of `variables` and the rows.

    Attributes:
        variables: The result's variables, without '?', in column order; the column order is Fuseki's, so look columns
            up by name.
    """

    def __init__(self, stream: SelectStream) -> None:
        """Wrap a stream whose query was wrapped by `bulk_select`.

        Raises:
            SparqlError: The result hasn't exactly one `END_VARIABLE` column.
        """
        if (columns := stream.variables.count(END_VARIABLE)) != 1:
            raise SparqlError(f"a bulk SELECT result has {columns} {END_VARIABLE} columns, not 1: {stream.variables}")
        self._end = stream.variables.index(END_VARIABLE)
        self.variables = stream.variables[: self._end] + stream.variables[self._end + 1 :]
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[tuple[Term | None, ...]]:
        """Yield each row but the end marker.

        Raises:
            SparqlError: The rest of the result fails or doesn't parse, it has no end marker, or rows follow it.
        """
        end = self._end
        last = end == len(self.variables)  # as Fuseki puts it, so the row needn't be put back together
        ended = False
        rows = 0
        async for row in self._stream:
            if ended:
                raise SparqlError("the result has rows after its end marker")
            marker = row[end]
            if marker is None:
                rows += 1
                yield row[:end] if last else row[:end] + row[end + 1 :]
            elif marker == _END and row.count(None) == len(row) - 1:
                ended = True
            else:
                raise SparqlError(f"the result binds {END_VARIABLE} on a row that isn't its end marker")
        if not ended:
            raise SparqlError(f"the result is incomplete: it broke off after {rows:,} rows without its end marker")


def dataset_graphs(has_imports: bool) -> tuple[IRI, ...]:
    """Return the default graphs for queries that should see the imports: `UNION_GRAPHS` if there are any, else none.

    No default graph named means the dataset's own, which holds the ontology without its imports.
    """
    return UNION_GRAPHS if has_imports else ()


async def ping(http: httpx2.AsyncClient, timeout_s: float = PING_TIMEOUT_S) -> bool:
    """Return whether Fuseki answers its ping (`/$/ping`) with success within `timeout_s`, over a client for Fuseki."""
    try:
        # httpx2's own timeout limits each phase (connect, write, read) separately, not the whole call.
        async with asyncio.timeout(timeout_s):
            response = await http.get("/$/ping")
    except (httpx2.HTTPError, TimeoutError):
        return False
    return response.is_success


class FusekiAdminError(Exception):
    """A call to Fuseki's admin protocol failed."""


class FusekiAdmin:
    """Registers and removes Fuseki's TDB2 datasets through its admin protocol (`/$/datasets`, DESIGN.md §2.4)."""

    def __init__(self, http: httpx2.AsyncClient) -> None:
        """Use an HTTP client whose base URL is Fuseki's (`FUSEKI_URL`)."""
        self._http = http

    async def datasets(self) -> list[str]:
        """Return the registered datasets' names.

        Raises:
            FusekiAdminError: The call failed, or its answer isn't a dataset list.
        """
        response = await self._call("GET", "/$/datasets")
        try:
            return [entry["ds.name"].removeprefix("/") for entry in response.json()["datasets"]]
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise FusekiAdminError(f"Fuseki's dataset list is malformed: {error!r}") from error

    async def add(self, name: str) -> None:
        """Register the TDB2 dataset whose store is at `{FUSEKI_BASE}/databases/{name}`, opening it.

        Raises:
            FusekiAdminError: The call failed.
        """
        await self._call("POST", "/$/datasets", data={"dbName": _checked(name), "dbType": "tdb2"})

    async def remove(self, name: str) -> None:
        """Remove a dataset, which deletes its store.

        Raises:
            FusekiAdminError: The call failed.
        """
        await self._call("DELETE", f"/$/datasets/{_checked(name)}")

    async def _call(self, method: str, path: str, data: dict[str, str] | None = None) -> httpx2.Response:
        try:
            async with asyncio.timeout(ADMIN_TIMEOUT_S):
                # The app's client has httpx's 5 s default, too short to delete or open a large store.
                response = await self._http.request(method, path, data=data, timeout=ADMIN_TIMEOUT_S)
        except TimeoutError as error:
            raise FusekiAdminError(
                f"Fuseki HTTP request {method} {path} timed out after {ADMIN_TIMEOUT_S:g} s"
            ) from error
        except httpx2.HTTPError as error:
            raise FusekiAdminError(f"Fuseki HTTP request {method} {path} failed: {error!r}") from error
        if not response.is_success:
            text = response.text[:_ERROR_TEXT_LIMIT].strip()
            raise FusekiAdminError(f"Fuseki HTTP request {method} {path} answered {response.status_code}: {text}")
        return response


def _checked(name: str) -> str:
    if not _DATASET.fullmatch(name):
        raise ValueError(f"not a dataset name: {name!r}")
    return name


def _checked_query(query: NamedQuery) -> NamedQuery:
    """Return a query, checked to be a `NamedQuery`: a plain string has no name, and mypy doesn't see every caller."""
    if not isinstance(query, NamedQuery):
        raise TypeError(f"a query must be a NamedQuery, which has a name, not a {type(query).__name__}")
    return query


class FusekiClient:
    """Sends SPARQL queries to Fuseki's datasets, over the app's HTTP client for Fuseki."""

    def __init__(self, http: httpx2.AsyncClient) -> None:
        """Use an HTTP client whose base URL is Fuseki's (`FUSEKI_URL`)."""
        self._http = http

    async def select(
        self,
        dataset: str,
        query: NamedQuery,
        timeout_s: float = QUERY_TIMEOUT_S,
        max_chars: int | None = None,
        *,
        default_graphs: tuple[IRI, ...] = (),
    ) -> SelectResult:
        """Run a SELECT query on a dataset, returning its whole result.

        Args:
            dataset: The dataset's name.
            query: The query.
            timeout_s: The longest the whole query may take.
            max_chars: The most characters its result's lines may hold in all; no limit if None.
            default_graphs: The graphs it sees as its default graph, merged (e.g. `dataset_graphs`); the dataset's own
                default graph if none.

        Raises:
            SparqlError: The query failed, or its result is malformed.
            SparqlTimeoutError: The query took longer than `timeout_s`.
            ResultTooLargeError: The result is longer than `max_chars`.
        """
        async with (
            _time_limit(timeout_s),
            self.select_stream(dataset, query, max_chars, default_graphs=default_graphs) as stream,
        ):
            return SelectResult(stream.variables, [row async for row in stream])

    async def construct(
        self,
        dataset: str,
        query: NamedQuery,
        timeout_s: float = QUERY_TIMEOUT_S,
        max_bytes: int = CONSTRUCT_MAX_BYTES,
        *,
        default_graphs: tuple[IRI, ...] = (),
    ) -> bytes:
        """Run a DESCRIBE or CONSTRUCT query on a dataset, returning its result as checked N-Triples.

        `default_graphs` are as `select`'s.

        Raises:
            SparqlError: The query failed, or its result isn't N-Triples.
            SparqlTimeoutError: The query took longer than `timeout_s`.
            ResultTooLargeError: The result is larger than `max_bytes`.
        """
        lines = []
        size = 0
        async with (
            _time_limit(timeout_s),
            self.construct_stream(dataset, query, default_graphs=default_graphs) as stream,
        ):
            async for line in stream:
                encoded = line.encode()
                size += len(encoded) + 1
                if size > max_bytes:
                    raise ResultTooLargeError(f"the result is larger than {max_bytes} bytes")
                lines.append(encoded)
        lines.append(b"")  # for the last line's end
        return b"\n".join(lines)

    @asynccontextmanager
    async def select_stream(
        self, dataset: str, query: NamedQuery, max_chars: int | None = None, *, default_graphs: tuple[IRI, ...] = ()
    ) -> AsyncIterator[SelectStream]:
        """Run a SELECT query on a dataset, reading its result as it arrives, for results too large to hold.

        Each wait for data has a time limit (`STREAM_READ_TIMEOUT_S`), but the whole query has none.

        Args:
            dataset: The dataset's name.
            query: The query.
            max_chars: The most characters its result's lines may hold in all; no limit if None.
            default_graphs: As `select`'s.

        Raises:
            SparqlError: The query failed, or its result is malformed (also while iterating).
            SparqlTimeoutError: Fuseki sent no data for `STREAM_READ_TIMEOUT_S` (also while iterating).
            ResultTooLargeError: The result is longer than `max_chars` (also while iterating).
        """
        async with self._response(dataset, query, TSV, default_graphs) as response:
            batches = _batches(response)
            if max_chars is not None:
                batches = _capped(batches, max_chars)
            first = await anext(batches, None)
            if first is None:
                raise SparqlError("empty SELECT result: no header line")
            header, *rows = first
            try:
                variables = parse_tsv_header(header)
            except RDFSyntaxError as error:
                raise SparqlError(f"malformed SELECT result: {error}") from error
            yield SelectStream(variables, _prepend(rows, batches))

    @asynccontextmanager
    async def bulk_select(
        self, dataset: str, query: NamedQuery, *, default_graphs: tuple[IRI, ...] = ()
    ) -> AsyncIterator[BulkSelectStream]:
        """Run a SELECT query on a dataset, reading its result as it arrives, and check that the result is whole.

        Use it for every bulk query: a result can break off cleanly at a row boundary, or fail with no error text
        appended, and still parse. The query becomes a subquery, followed by a marker row, which `BulkSelectStream`
        checks comes last (why that works and costs nothing: DESIGN.md §2.14, the truncated-result row):

            SELECT * WHERE { { {query} } UNION { BIND(true AS ?browl_end) } }

        Each wait for data has a time limit (`STREAM_READ_TIMEOUT_S`), but the whole query has none.

        Args:
            dataset: The dataset's name.
            query: A SELECT query, whose `text` has no prologue, which can't be in a subquery. Its solutions come in no
                particular order, and its columns in Fuseki's (`BulkSelectStream.variables`).
            default_graphs: As `select`'s.

        Raises:
            ValueError: The dataset's name isn't letters, digits, '_' and '-'.
            TypeError: The query isn't a `NamedQuery`.
            SparqlError: The query failed, or its result is malformed or incomplete (also while iterating).
            SparqlTimeoutError: Fuseki sent no data for `STREAM_READ_TIMEOUT_S` (also while iterating).
        """
        text = _checked_query(query).text
        wrapped = f"SELECT *\nWHERE {{\n{{\n{text}\n}}\nUNION\n{{ BIND(true AS ?{END_VARIABLE}) }}\n}}\n"
        async with self.select_stream(dataset, replace(query, text=wrapped), default_graphs=default_graphs) as stream:
            yield BulkSelectStream(stream)

    @asynccontextmanager
    async def construct_stream(
        self, dataset: str, query: NamedQuery, *, default_graphs: tuple[IRI, ...] = ()
    ) -> AsyncIterator[AsyncIterator[str]]:
        """Run a DESCRIBE or CONSTRUCT query on a dataset, yielding its N-Triples lines, each checked, as they arrive.

        `default_graphs` are as `select`'s. The query is sent raw (`_response`): one with many IRIs, such as an entity's
        RDF's types query (`browl.axioms.fetch_fragment`), may be past Fuseki's limit on a form's size.

        Each wait for data has a time limit (`STREAM_READ_TIMEOUT_S`), but the whole query has none.

        Raises:
            SparqlError: The query failed, or its result isn't N-Triples (also while iterating).
            SparqlTimeoutError: Fuseki sent no data for `STREAM_READ_TIMEOUT_S` (also while iterating).
        """

        async def checked(batches: AsyncIterator[list[str]]) -> AsyncIterator[str]:
            async for batch in batches:
                for line in batch:
                    try:
                        check_ntriples_triple(line)
                    except RDFSyntaxError as error:
                        raise SparqlError(f"malformed N-Triples result: {error}") from error
                    yield line

        async with self._response(dataset, query, NTRIPLES, default_graphs, raw=True) as response:
            yield checked(_batches(response))

    async def construct_as(
        self, dataset: str, query: NamedQuery, media_type: str, timeout_s: float = QUERY_TIMEOUT_S
    ) -> bytes:
        """Run a CONSTRUCT query on a dataset, returning its result as Fuseki writes it in an RDF media type.

        Fuseki writes Turtle, RDF/XML and JSON-LD with the dataset's prefixes. The result isn't checked or capped: the
        query's size bounds it, as for the template of checked N-Triples an entity's RDF sends (`browl.entity_rdf`).
        The query is sent raw (`_response`).

        Raises:
            SparqlError: The query failed, or the result broke off.
            SparqlTimeoutError: The query took longer than `timeout_s`.
        """
        async with _time_limit(timeout_s), self._response(dataset, query, media_type, raw=True) as response:
            try:
                return await response.aread()
            except httpx2.TimeoutException as error:
                raise SparqlTimeoutError(f"Fuseki stopped sending the result: {error!r}") from error
            except httpx2.HTTPError as error:
                raise SparqlError(f"the result broke off: {error!r}") from error

    @asynccontextmanager
    async def _response(
        self, dataset: str, query: NamedQuery, accept: str, default_graphs: tuple[IRI, ...] = (), *, raw: bool = False
    ) -> AsyncIterator[httpx2.Response]:
        """Send a query and yield the streamed response, once its status and content type are checked.

        The query is POSTed as a form, or if `raw`, as the body itself (`application/sparql-query`; SPARQL 1.1
        Protocol §2.1.2, §2.1.3), so Fuseki's limit on a form's size (25 MiB) doesn't apply, and its bytes aren't
        percent-encoded. The default graphs go as the protocol's `default-graph-uri` parameters, in the form or else the
        URL, not `FROM` clauses, so the query's text isn't edited. Every query is sent here, with its
        name (`NamedQuery.sent`).

        Raises:
            ValueError: The dataset's name isn't letters, digits, '_' and '-'.
            TypeError: The query isn't a `NamedQuery`, or `default_graphs` isn't a tuple of `IRI`s.
        """
        text = _checked_query(query).sent
        if not _DATASET.fullmatch(dataset):
            raise ValueError(f"not a dataset name: {dataset!r}")
        # A string would be sent a character at a time, or not at all if empty, so a wrong argument fails here.
        if not isinstance(default_graphs, tuple) or not all(isinstance(graph, IRI) for graph in default_graphs):
            raise TypeError(f"default graphs must be a tuple of IRIs, not {default_graphs!r}")
        graphs = list(default_graphs)
        request = self._http.build_request(
            "POST",
            f"/{dataset}/sparql",
            params={"default-graph-uri": graphs} if raw and graphs else None,  # no bare "?" if none
            content=text.encode() if raw else None,
            data=None if raw else {"query": text, "default-graph-uri": graphs},
            headers={"Accept": accept, "Content-Type": SPARQL_QUERY} if raw else {"Accept": accept},
            timeout=_HTTP_TIMEOUT,
        )
        try:
            response = await self._http.send(request, stream=True)
        except httpx2.TimeoutException as error:
            raise SparqlTimeoutError(f"Fuseki didn't answer in time: {error!r}") from error
        except httpx2.HTTPError as error:
            raise SparqlError(f"couldn't reach Fuseki: {error!r}") from error
        try:
            if not response.is_success:
                raise SparqlError(f"Fuseki answered {response.status_code}: {await _error_text(response)}")
            content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if content_type != accept:
                raise SparqlError(f"Fuseki sent {content_type or 'no content type'}, not {accept}")
            yield response
        finally:
            await response.aclose()


@asynccontextmanager
async def _time_limit(timeout_s: float) -> AsyncIterator[None]:
    """Limit the whole of a block's time, not each phase of an HTTP call as httpx2's timeouts do."""
    try:
        async with asyncio.timeout(timeout_s):
            yield
    except TimeoutError as error:
        raise SparqlTimeoutError(f"query took longer than {timeout_s} s") from error


async def _batches(response: httpx2.Response) -> AsyncIterator[list[str]]:
    """Yield the body's lines as they arrive, decoded as UTF-8, without their line ends: each chunk's complete lines.

    Lines end only at LF (or CRLF): unlike `aiter_lines`, no other character counts as a line end, so a literal with a
    raw U+2028 stays on its line. Yielding a chunk's lines together, never an empty list, halves the async generator
    steps per line, which bulk results of millions of lines notice.

    Raises:
        SparqlError: The body ends early, the connection breaks, the body isn't UTF-8, or a line is longer than
            `MAX_LINE_CHARS`.
        SparqlTimeoutError: Fuseki sent no data for the read time limit.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    unfinished: list[str] = []  # the pieces of the line that the chunks so far end in, joined once it ends
    unfinished_chars = 0
    try:
        async for chunk in response.aiter_bytes():
            *lines, rest = decoder.decode(chunk).split("\n")
            if lines:
                unfinished.append(lines[0])
                lines[0] = "".join(unfinished)
                unfinished = []
                unfinished_chars = 0
            if lines:
                if max(map(len, lines)) > MAX_LINE_CHARS:
                    raise _line_too_long()
                yield [line.removesuffix("\r") for line in lines]
            unfinished.append(rest)
            unfinished_chars += len(rest)
            if unfinished_chars > MAX_LINE_CHARS:
                raise _line_too_long()
        unfinished.append(decoder.decode(b"", final=True))
    except httpx2.TimeoutException as error:
        raise SparqlTimeoutError(f"Fuseki stopped sending the result: {error!r}") from error
    except httpx2.HTTPError as error:  # e.g. the body ended before its last chunk: Fuseki exited or restarted
        raise SparqlError(f"the result broke off: {error!r}") from error
    except UnicodeDecodeError as error:
        raise SparqlError(f"the result isn't UTF-8: {error}") from error
    if last := "".join(unfinished):
        yield [last.removesuffix("\r")]


async def _capped(batches: AsyncIterator[list[str]], max_chars: int) -> AsyncIterator[list[str]]:
    """Yield the batches of lines, until their lines, each with its line end, hold more than `max_chars` characters.

    Raises:
        ResultTooLargeError: They do.
    """
    size = 0
    async for batch in batches:
        size += sum(map(len, batch)) + len(batch)
        if size > max_chars:
            raise ResultTooLargeError(f"the result is longer than {max_chars} characters")
        yield batch


async def _prepend(batch: list[str], batches: AsyncIterator[list[str]]) -> AsyncIterator[list[str]]:
    """Yield a batch, then the rest."""
    yield batch
    async for rest in batches:
        yield rest


def _line_too_long() -> SparqlError:
    return SparqlError(f"the result has a line longer than {MAX_LINE_CHARS} characters")


async def _error_text(response: httpx2.Response) -> str:
    """Return the start of an error response's body, or a note that it couldn't be read."""
    try:
        body = await response.aread()
    except httpx2.HTTPError as error:
        return f"(error body not read: {error!r})"
    return body.decode("utf-8", errors="replace")[:_ERROR_TEXT_LIMIT].strip()

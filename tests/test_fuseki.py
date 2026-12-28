"""Tests for the Fuseki client, against a stubbed endpoint, and a real Fuseki for results it cuts off."""

import asyncio
import urllib.parse
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx2
import pytest

from browl import fuseki
from browl.fuseki import (
    END_VARIABLE,
    NTRIPLES,
    SPARQL_QUERY,
    TSV,
    UNION_GRAPHS,
    FusekiClient,
    NamedQuery,
    ResultTooLargeError,
    SelectResult,
    SparqlError,
    SparqlTimeoutError,
)
from browl.rdf import IRI, RDF_LANG_STRING, XSD, Literal, RDFSyntaxError
from tests.helpers import fuseki_dataset, named, sent_query

pytestmark = pytest.mark.anyio

A = "<http://example.org/a>"
P = "<http://example.org/p>"
TRIPLE = f'{A} {P} "x" .'
TIMEOUT_TEXT = "## Query cancelled due to timeout during execution ##"


Handler = Callable[[httpx2.Request], Coroutine[Any, Any, httpx2.Response]]


def stub(handler: Handler) -> FusekiClient:
    """Return a client whose requests go to a stubbed Fuseki."""
    return FusekiClient(httpx2.AsyncClient(base_url="http://fuseki:3030", transport=httpx2.MockTransport(handler)))


def answer(
    body: bytes | str | list[bytes], content_type: str = TSV, status: int = 200, error: Exception | None = None
) -> FusekiClient:
    """Return a client whose stubbed Fuseki answers every query with this body, sent in chunks if it's a list.

    Args:
        body: The body, or its chunks.
        content_type: The Content-Type header; charset added.
        status: The HTTP status.
        error: Raised after the last chunk, as when the connection breaks mid-response.
    """
    chunks = body if isinstance(body, list) else [body.encode() if isinstance(body, str) else body]

    async def stream() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk
        if error:
            raise error

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, headers={"Content-Type": f"{content_type}; charset=utf-8"}, content=stream())

    return stub(handler)


async def test_select_request() -> None:
    """Check that a SELECT query is POSTed to the dataset's SPARQL endpoint as a form, asking for TSV."""
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, headers={"Content-Type": TSV}, content=b"?s\n")

    await stub(handler).select("gen-3", named("SELECT ?s WHERE { ?s ?p ?o }"))
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == "http://fuseki:3030/gen-3/sparql"
    assert request.headers["Accept"] == TSV
    assert urllib.parse.parse_qs(request.content.decode()) == {"query": ["# test\n\nSELECT ?s WHERE { ?s ?p ?o }"]}


METHODS = pytest.mark.parametrize(
    ("method", "arguments", "raw"),
    [
        ("select", (), False),
        ("select_stream", (), False),
        ("bulk_select", (), False),
        ("construct", (), True),
        ("construct_stream", (), True),
        ("construct_as", ("text/turtle",), True),
    ],
)
"""Each method that sends a query, its further arguments, and whether it sends the query raw, not as a form."""


async def send(client: FusekiClient, method: str, query: object, *arguments: str) -> None:
    """Send a query with a method of the client, reading none of a stream."""
    call = getattr(client, method)("ds", query, *arguments)
    if isinstance(call, AbstractAsyncContextManager):
        async with call:
            pass
    else:
        await call


@METHODS
@pytest.mark.parametrize(
    ("entity", "comment"), [(None, "# q-1.rq\n"), (IRI("http://example.org/é"), "# q-1.rq <http://example.org/é>\n")]
)
async def test_name_sent(method: str, arguments: tuple[str, ...], raw: bool, entity: IRI | None, comment: str) -> None:
    """Check that the bytes each method sends start with the query's name, and its entity, before the prologue."""
    bodies: list[bytes] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(request.content)
        content = f"?{END_VARIABLE}\ntrue\n" if request.headers["Accept"] == TSV else ""
        return httpx2.Response(200, headers={"Content-Type": request.headers["Accept"]}, content=content)

    await send(stub(handler), method, NamedQuery("q-1.rq", "QUERY", "PREFIX : <x:>", entity), *arguments)
    [body] = bodies
    start = f"{comment}PREFIX : <x:>\n"
    assert body.startswith(start.encode() if raw else f"query={urllib.parse.quote_plus(start)}".encode())


@METHODS
async def test_plain_string_refused(method: str, arguments: tuple[str, ...], raw: bool) -> None:
    """Check that no method sends a query that's a plain string, which has no name."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("a query was sent")

    with pytest.raises(TypeError, match="must be a NamedQuery, which has a name, not a str"):
        await send(stub(handler), method, "# q.rq\nSELECT * { ?s ?p ?o }", *arguments)


@pytest.mark.parametrize(
    "name",
    [
        *("", "a\nDROP ALL #", "a\r", "a\n", "a b", "a <x:y>", "a\\u000A", "a\u2028", "A", "../a.rq", "a.rq.rq", "é"),
        "a_b",  # Fuseki's log would hold the query's text: its pattern (docker/fuseki/log4j2.properties) has no "_"
    ],
)
def test_query_name_checked(name: str) -> None:
    """Check that a name that could end its comment, or be read as more than a name, is refused."""
    with pytest.raises(ValueError, match="not a query name"):
        NamedQuery(name, "SELECT")


@pytest.mark.parametrize("iri", ["x:a\n", "x:a\nDROP ALL #", "x:a\rb", "x:a> b", "x:a b", "x:\\u000A", "a", ""])
def test_query_entity_checked(iri: str) -> None:
    """Check that an entity that isn't an IRI, so could end the comment, is refused, even one made unchecked."""
    for make in (
        lambda: NamedQuery("q", "SELECT", entity=IRI.trusted(iri)),
        lambda: NamedQuery("q", "SELECT * { $entity ?p ?o }").for_entity(iri),
    ):
        with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
            make()


def test_for_entity() -> None:
    """Check that a query about an entity has its IRI in its text and its comment, which `limited` keeps."""
    query = NamedQuery("q", "SELECT * { $entity ?p ?o }\n", prologue="").for_entity("http://example.org/a").limited(5)
    assert query.sent == f"# q {A}\n\nSELECT * {{ {A} ?p ?o }}\nLIMIT 5\n"


@pytest.mark.parametrize("graphs", [(), UNION_GRAPHS], ids=["none", "union"])
@pytest.mark.parametrize("method", ["select", "construct"])
async def test_default_graphs(method: str, graphs: tuple[IRI, ...]) -> None:
    """Check that a query's default graphs are sent as the protocol's `default-graph-uri`, in order, its text as is.

    A SELECT is a form; a CONSTRUCT is sent raw, its graphs in the URL.
    """
    requests: list[httpx2.Request] = []
    content_type, body = (TSV, "?s\n") if method == "select" else (NTRIPLES, "")

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, headers={"Content-Type": content_type}, content=body)

    query = "SELECT ?s WHERE { ?s ?p ?o }" if method == "select" else "CONSTRUCT WHERE { ?s ?p ?o }"
    await getattr(stub(handler), method)("ds", named(query), default_graphs=graphs)
    [request] = requests
    assert sent_query(request) == (f"# test\n\n{query}", graphs)
    assert (request.headers["Content-Type"] == SPARQL_QUERY) is (method == "construct")
    if method == "construct" and not graphs:
        assert str(request.url) == "http://fuseki:3030/ds/sparql"  # no bare "?"


@pytest.mark.parametrize("graphs", ["", "x:g", ("x:g",), (IRI("x:g"), "x:h")])
@pytest.mark.parametrize("method", ["select", "construct"])
async def test_default_graphs_type(method: str, graphs: object) -> None:
    """Check that default graphs other than a tuple of `IRI`s fail before a query is sent, not as other graphs.

    A string would otherwise be sent a character at a time, or, if empty, as no graph at all.
    """

    async def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("a query was sent")

    with pytest.raises(TypeError, match="tuple of IRIs"):
        await getattr(stub(handler), method)("ds", named("SELECT ?s WHERE { ?s ?p ?o }"), default_graphs=graphs)


async def test_select() -> None:
    """Check that a SELECT result's header and rows are parsed, with CRLF line ends and unbound values."""
    result = await answer(f'?s\t?label\r\n{A}\t"x"@en\r\n{A}\t\r\n').select("ds", named("SELECT"))
    a = IRI("http://example.org/a")
    assert result == SelectResult(("s", "label"), [(a, Literal("x", RDF_LANG_STRING, "en")), (a, None)])


async def test_select_no_rows() -> None:
    """Check that a result with only its header has no rows."""
    assert await answer("?s\n").select("ds", named("SELECT")) == SelectResult(("s",), [])


async def test_select_chunks_split_lines_and_characters() -> None:
    """Check that rows split across chunks, even inside a UTF-8 character, are put back together."""
    body = '?s\n"café \u2028"\n'.encode()
    split = body.index(b"\xc3") + 1  # inside é
    result = await answer([body[:5], body[5:split], body[split:]]).select("ds", named("SELECT"))
    assert result.rows == [(Literal("café \u2028"),)]


async def test_long_line_in_many_chunks() -> None:
    """Check that a line sent in many chunks, with CRLF split across two, is put back together."""
    value = "é" * 100_000
    body = f'?s\r\n"{value}"\r\n'.encode()
    chunks = [body[start : min(start + 1000, len(body) - 1)] for start in range(0, len(body) - 1, 1000)]
    chunks.append(body[-1:])  # the LF of the last CRLF
    assert await answer(chunks).select("ds", named("SELECT")) == SelectResult(("s",), [(Literal(value),)])


@pytest.mark.parametrize("chunk_size", [10, 10_000], ids=["many-chunks", "one-chunk"])
async def test_line_too_long(chunk_size: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a line longer than the limit fails, whether it arrives in pieces or whole."""
    monkeypatch.setattr(fuseki, "MAX_LINE_CHARS", 1000)
    body = f'?s\n"{"x" * 1999}"\n'.encode()
    chunks = [body[start : start + chunk_size] for start in range(0, len(body), chunk_size)]
    with pytest.raises(SparqlError, match="line longer than 1000 characters"):
        await answer(chunks).select("ds", named("SELECT"))
    assert await answer(f'?s\n"{"x" * 998}"\n').select("ds", named("SELECT"))  # exactly at the limit


async def test_select_stream() -> None:
    """Check that a streamed SELECT result gives its variables, then its rows as they arrive."""
    async with answer([b"?s\n", f"{A}\n".encode(), f"{A}\n".encode()]).select_stream("ds", named("SELECT")) as stream:
        assert stream.variables == ("s",)
        assert [row async for row in stream] == [(IRI("http://example.org/a"),)] * 2


async def test_select_size_limit() -> None:
    """Check that a SELECT result longer than the limit fails, one just within it doesn't, and none means no limit."""
    chunks = [b"?s\n", f"{A}\n".encode(), f"{A}\n".encode()]
    size = sum(map(len, chunks))
    rows = [(IRI("http://example.org/a"),)] * 2
    assert (await answer(chunks).select("ds", named("SELECT"), max_chars=size)).rows == rows
    assert (await answer(chunks).select("ds", named("SELECT"))).rows == rows
    with pytest.raises(ResultTooLargeError, match=f"longer than {size - 1} characters"):
        await answer(chunks).select("ds", named("SELECT"), max_chars=size - 1)


async def test_construct() -> None:
    """Check that a DESCRIBE or CONSTRUCT result comes back as checked N-Triples."""
    body = f"{TRIPLE}\n{TRIPLE}"
    assert await answer(body, NTRIPLES).construct("ds", named("DESCRIBE")) == f"{TRIPLE}\n{TRIPLE}\n".encode()


async def test_construct_size_limit() -> None:
    """Check that a DESCRIBE or CONSTRUCT result larger than the limit fails, and one just within it doesn't."""
    body = f"{TRIPLE}\n{TRIPLE}\n"
    size = len(body.encode())
    assert await answer(body, NTRIPLES).construct("ds", named("DESCRIBE"), max_bytes=size) == body.encode()
    with pytest.raises(ResultTooLargeError, match=f"larger than {size - 1} bytes"):
        await answer(body, NTRIPLES).construct("ds", named("DESCRIBE"), max_bytes=size - 1)


async def test_construct_empty() -> None:
    """Check that an empty DESCRIBE or CONSTRUCT result is empty N-Triples."""
    assert await answer("", NTRIPLES).construct("ds", named("DESCRIBE")) == b""


async def test_construct_stream() -> None:
    """Check that a streamed DESCRIBE or CONSTRUCT result gives its lines as they arrive."""
    async with answer([f"{TRIPLE}\n{TRIPLE[:10]}".encode(), f"{TRIPLE[10:]}\n".encode()], NTRIPLES).construct_stream(
        "ds", named("CONSTRUCT")
    ) as lines:
        assert [line async for line in lines] == [TRIPLE, TRIPLE]


@pytest.mark.parametrize(
    "body",
    [
        f"?s\n{A}\n{TIMEOUT_TEXT}\n",  # S-6: the text Fuseki appends after a timeout
        f"?s\n{A}\n<http://example.org/b\n\n{TIMEOUT_TEXT}\n",  # cut inside a term
        f"?s\t?o\n{A}\t{A}\nError 500: Java heap space\n",
        f"{TIMEOUT_TEXT}\n",  # no header
        "",
    ],
    ids=["appended", "cut-term", "two-columns", "no-header", "empty"],
)
async def test_select_truncated(body: str) -> None:
    """Check that a 200 result cut short, with Fuseki's error text appended, fails instead of looking short."""
    with pytest.raises(SparqlError, match=r"(malformed|empty) SELECT result"):
        await answer(body).select("ds", named("SELECT"))


@pytest.mark.parametrize(
    "body",
    [f"?s\n{A}\n{TIMEOUT_TEXT}\n", [f"?s\n{A}\n".encode(), f"{TIMEOUT_TEXT}\n".encode()]],
    ids=["one-chunk", "later-chunk"],
)
async def test_select_stream_truncated(body: str | list[bytes]) -> None:
    """Check that a streamed result fails at the appended error text, after the rows before it, in any chunk."""
    rows = []
    with pytest.raises(SparqlError, match="malformed SELECT result"):
        async with answer(body).select_stream("ds", named("SELECT")) as stream:
            async for row in stream:
                rows.append(row)
    assert rows == [(IRI("http://example.org/a"),)]


async def test_select_stream_later_chunks() -> None:
    """Check that each chunk's rows parse, as the first's do, even with an invalid IRI, such as one with two '#'s."""
    chunks = [f"?s\n{A}\n".encode(), b"<http://example.org/a#b#c>\n", f"{A}\n".encode()]
    async with answer(chunks).select_stream("ds", named("SELECT")) as stream:
        rows = [row async for row in stream]
    a, odd = IRI("http://example.org/a"), IRI.trusted("http://example.org/a#b#c")
    assert rows == [(a,), (odd,), (a,)]


@pytest.mark.parametrize(
    "body",
    [f"{TRIPLE}\n{TIMEOUT_TEXT}\n", f"{TRIPLE}\n{TRIPLE[:20]}", "Error 500: Server Error\n"],
    ids=["appended", "cut", "error-only"],
)
async def test_construct_truncated(body: str) -> None:
    """Check that an N-Triples result with error text appended, or cut short, fails."""
    with pytest.raises(SparqlError, match="malformed N-Triples result"):
        await answer(body, NTRIPLES).construct("ds", named("DESCRIBE"))


QUERY_KINDS = pytest.mark.parametrize(
    ("method", "content_type", "body"),
    [("select", TSV, f"?s\n{A}\n"), ("construct", NTRIPLES, f"{TRIPLE}\n")],
    ids=["select", "construct"],
)
"""Each buffered query method, with the content type and a valid body of its results."""


@QUERY_KINDS
async def test_body_ends_early(method: str, content_type: str, body: str) -> None:
    """Check that the HTTP client's error for a body that ends early (Fuseki exiting mid-response) isn't discarded."""
    error = httpx2.RemoteProtocolError("peer closed connection without sending complete message body")
    client = answer(body, content_type, error=error)
    with pytest.raises(SparqlError, match="the result broke off") as raised:
        await getattr(client, method)("ds", named("QUERY"))
    assert raised.value.__cause__ is error


async def test_construct_as_request() -> None:
    """Check that `construct_as` POSTs its query as the raw body, unencoded, asking for the media type."""
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, headers={"Content-Type": "text/turtle"}, content=b"")

    query = 'CONSTRUCT {\n<http://example.org/é> <http://example.org/p> "a b&c=d" .\n}\nWHERE {}\n'
    await stub(handler).construct_as("gen-3", named(query), "text/turtle")
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == "http://fuseki:3030/gen-3/sparql"
    assert request.headers["Accept"] == "text/turtle"
    assert request.headers["Content-Type"] == SPARQL_QUERY
    assert request.content == f"# test\n\n{query}".encode()


async def test_construct_as() -> None:
    """Check that a CONSTRUCT's result in a media type is returned as Fuseki sends it, and one in another type fails."""
    turtle = f"PREFIX ex: <http://example.org/>\n{TRIPLE}\n"
    assert await answer(turtle, "text/turtle").construct_as("ds", named("QUERY"), "text/turtle") == turtle.encode()
    with pytest.raises(SparqlError, match="not text/turtle"):
        await answer(turtle, NTRIPLES).construct_as("ds", named("QUERY"), "text/turtle")
    error = httpx2.RemoteProtocolError("peer closed connection without sending complete message body")
    with pytest.raises(SparqlError, match="the result broke off"):
        await answer(turtle, "text/turtle", error=error).construct_as("ds", named("QUERY"), "text/turtle")


@pytest.mark.parametrize("dataset", ["../$/compact/ds#", "$/datasets", "ds/sparql?x=", "", "ds\n"])
async def test_dataset_name_checked(dataset: str) -> None:
    """Check that a dataset name other than letters, digits, '_' and '-' is refused before anything is sent."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"sent {request.url}")

    with pytest.raises(ValueError, match="not a dataset name"):
        await stub(handler).select(dataset, named("SELECT"))


async def test_not_utf8() -> None:
    """Check that a body that isn't UTF-8 fails."""
    with pytest.raises(SparqlError, match="isn't UTF-8"):
        await answer(b"?s\n\xff\n").select("ds", named("SELECT"))


@pytest.mark.parametrize(
    ("status", "body"),
    [(400, "Parse error: Encountered <VAR1> at line 1"), (404, "Not Found"), (500, "Server Error"), (301, "")],
)
async def test_status(status: int, body: str) -> None:
    """Check that any status other than 2xx fails, with Fuseki's error text in the message."""
    with pytest.raises(SparqlError, match=f"Fuseki answered {status}") as raised:
        await answer(body, "text/plain", status).select("ds", named("SELECT"))
    assert body in str(raised.value)


async def test_no_content_type() -> None:
    """Check that a success with no content type, such as 204, fails."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(204)

    with pytest.raises(SparqlError, match="no content type"):
        await stub(handler).select("ds", named("SELECT"))


async def test_error_body_broken() -> None:
    """Check that an error status still fails clearly when its body can't be read."""
    client = answer("partial", "text/plain", 500, error=httpx2.RemoteProtocolError("closed"))
    with pytest.raises(SparqlError, match="Fuseki answered 500: \\(error body not read"):
        await client.select("ds", named("SELECT"))


async def test_error_body_shortened() -> None:
    """Check that a long error body is shortened in the message."""
    with pytest.raises(SparqlError) as raised:
        await answer("x" * 10_000, "text/plain", 500).select("ds", named("SELECT"))
    assert len(str(raised.value)) < 1100


async def test_wrong_content_type() -> None:
    """Check that a result in another format than the one asked for fails."""
    with pytest.raises(SparqlError, match="Fuseki sent text/html, not text/tab-separated-values"):
        await answer("<html></html>", "text/html").select("ds", named("SELECT"))


async def test_unreachable() -> None:
    """Check that a connection failure is a SparqlError."""
    client = FusekiClient(httpx2.AsyncClient(base_url="http://127.0.0.1:1"))
    with pytest.raises(SparqlError, match="couldn't reach Fuseki"):
        await client.select("ds", named("SELECT"))


async def test_connect_timeout() -> None:
    """Check that an httpx2 timeout while connecting is a SparqlTimeoutError."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("timed out")

    with pytest.raises(SparqlTimeoutError, match="didn't answer in time"):
        await stub(handler).select("ds", named("SELECT"))


async def test_read_timeout_while_streaming() -> None:
    """Check that an httpx2 read timeout mid-result is a SparqlTimeoutError."""
    with pytest.raises(SparqlTimeoutError, match="stopped sending"):
        await answer("?s\n", error=httpx2.ReadTimeout("timed out")).select("ds", named("SELECT"))


@QUERY_KINDS
async def test_whole_query_time_limit(method: str, content_type: str, body: str) -> None:
    """Check that the time limit covers the whole query, including a body that trickles in."""

    async def trickle() -> AsyncIterator[bytes]:
        yield body.encode()
        await asyncio.sleep(1)
        yield b""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"Content-Type": content_type}, content=trickle())

    with pytest.raises(SparqlTimeoutError, match=r"longer than 0\.05 s"):
        await getattr(stub(handler), method)("ds", named("QUERY"), timeout_s=0.05)


async def bulk_rows(client: FusekiClient, variables: tuple[str, ...] = ("s",)) -> list[tuple[object, ...]]:
    """Run a bulk query, returning its rows, after checking its variables."""
    async with client.bulk_select("ds", named("SELECT ?s WHERE { ?s ?p ?o }")) as stream:
        assert stream.variables == variables
        return [row async for row in stream]


async def test_bulk_select_request() -> None:
    """Check that a bulk query is sent as a subquery with its prologue, then the end marker, with its default graphs."""
    forms: list[dict[str, list[str]]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        forms.append(urllib.parse.parse_qs(request.content.decode()))
        return httpx2.Response(200, headers={"Content-Type": TSV}, content=f"?s\t?{END_VARIABLE}\n\ttrue\n")

    client = stub(handler)
    async with client.bulk_select(
        "ds", named("SELECT ?s { ?s ?p ?o }", "PREFIX : <x:>"), default_graphs=(IRI("x:g"), IRI("x:h"))
    ) as stream:
        assert [row async for row in stream] == []
    [form] = forms
    assert form.keys() == {"query", "default-graph-uri"}
    assert form["default-graph-uri"] == ["x:g", "x:h"]
    assert form["query"] == [
        (
            f"# test\nPREFIX : <x:>\nSELECT *\nWHERE {{\n{{\nSELECT ?s {{ ?s ?p ?o }}\n}}\nUNION\n"
            f"{{ BIND(true AS ?{END_VARIABLE}) }}\n}}\n"
        )
    ]


async def test_bulk_select() -> None:
    """Check that a bulk result's rows come without the marker column, wherever Fuseki puts it: first, inside, last."""
    client = answer([f"?{END_VARIABLE}\t?s\n".encode(), f"\t{A}\n\t{A}\n".encode(), b"true\t\n"])
    assert await bulk_rows(client) == [(IRI("http://example.org/a"),)] * 2
    client = answer(f"?s\t?{END_VARIABLE}\t?o\n{A}\t\t1\n\ttrue\t\n")
    assert await bulk_rows(client, ("s", "o")) == [(IRI("http://example.org/a"), Literal("1", f"{XSD}integer"))]
    client = answer(f"?s\t?{END_VARIABLE}\n{A}\t\n\ttrue\n")
    assert await bulk_rows(client) == [(IRI("http://example.org/a"),)]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (f"?s\t?{END_VARIABLE}\n{A}\t\n{A}\t\n", "incomplete: it broke off after 2 rows without its end marker"),
        (f"?s\t?{END_VARIABLE}\n", "incomplete: it broke off after 0 rows"),
        (f"?s\t?{END_VARIABLE}\n{A}\t\n\t", "incomplete"),  # the marker row cut after its first cell
        (f"?s\t?{END_VARIABLE}\n\ttrue\n{A}\t\n", "rows after its end marker"),
        (f"?s\t?{END_VARIABLE}\n{A}\ttrue\n", "isn't its end marker"),
        (f"?s\t?{END_VARIABLE}\n\tfalse\n", "isn't its end marker"),
        (f'?s\t?{END_VARIABLE}\n\t"true"\n', "isn't its end marker"),
        (f"?s\n{A}\n", "has 0 browl_end columns, not 1"),
        (f"?{END_VARIABLE}\t?s\t?{END_VARIABLE}\n\t{A}\t\n", "has 2 browl_end columns, not 1"),
    ],
    ids=[
        "row-boundary",
        "no-rows",
        "cut-marker",
        "after-marker",
        "marker-with-row",
        "wrong-marker",
        "string-marker",
        "no-column",
        "two-columns",
    ],
)
async def test_bulk_select_incomplete(body: str, match: str) -> None:
    """Check that a bulk result that ends cleanly but short, as at a row boundary, fails instead of looking whole."""
    with pytest.raises(SparqlError, match=match):
        await bulk_rows(answer(body))


async def test_bulk_select_iri_named_as_marker() -> None:
    """Check that a bulk query may name an ontology's IRI that contains the marker's name (#374)."""
    iri = f"http://example.org/?{END_VARIABLE}"
    client = answer(f"?s\t?{END_VARIABLE}\n<{iri}>\t\n\ttrue\n")
    async with client.bulk_select("ds", named(f"SELECT ?s WHERE {{ VALUES ?s {{ <{iri}> }} }}")) as stream:
        assert [row async for row in stream] == [(IRI(iri),)]


ENDLESS = "SELECT ?a ?b ?c WHERE { ?a ?p ?x . ?b ?q ?y . ?c ?r ?z }"
"""A SELECT whose result streams at once and doesn't end in any test's time: a billion rows over `ENDLESS_TRIPLES`."""

ENDLESS_TRIPLES = "".join(f"<http://example.org/s{i}> {P} <http://example.org/o{i}> .\n" for i in range(1000))


@pytest.mark.parametrize("method", ["select_stream", "bulk_select"])
async def test_truncated_on_real_fuseki(fuseki_url: str, method: str) -> None:
    """Check that a result a real Fuseki cuts off after HTTP 200, when the query times out, fails after its first rows.

    Fuseki's `timeout` parameter (seconds) cancels the query mid-result; Fuseki has sent 200 and rows by then, so it
    appends its error text and ends the response normally (DESIGN.md §2.14). A failure before any rows, as an error
    status, wouldn't show that, so the test checks rows came first.
    """
    with fuseki_dataset(fuseki_url, {None: ENDLESS_TRIPLES.encode()}) as dataset:
        async with httpx2.AsyncClient(base_url=fuseki_url, params={"timeout": "1"}) as http:
            rows = 0
            with pytest.raises(SparqlError, match="malformed SELECT result") as raised:
                async with getattr(FusekiClient(http), method)(dataset, named(ENDLESS)) as stream:
                    async for _ in stream:
                        rows += 1
    assert rows > 0, raised.value

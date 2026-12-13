"""Tests for RDF terms' checks, and strict parsing of SPARQL TSV results and N-Triples."""

import copy
import pickle

import pyoxigraph
import pytest
from pydantic import BaseModel, ValidationError

from browl.rdf import (
    IRI,
    RDF_DIR_LANG_STRING,
    RDF_LANG_STRING,
    XSD,
    XSD_STRING,
    BlankNode,
    Literal,
    RDFSyntaxError,
    check_ntriples_triple,
    ntriples_iris,
    ntriples_terms,
    parse_tsv_header,
    parse_tsv_row,
    parse_tsv_rows,
    parse_tsv_term,
)

TERMS = [
    ("<http://example.org/a>", IRI("http://example.org/a")),
    ("<http://example.org/\\u00e9>", IRI("http://example.org/é")),
    ("_:b0", BlankNode("b0")),
    ("_:node1.x-y", BlankNode("node1.x-y")),
    ('"plain"', Literal("plain")),
    ('""', Literal("")),
    ('"chat"@FR', Literal("chat", RDF_LANG_STRING, "fr")),
    ('"hi"@en-GB', Literal("hi", RDF_LANG_STRING, "en-gb")),
    ('"hi"@en--ltr', Literal("hi", RDF_DIR_LANG_STRING, "en", "ltr")),
    ('"hi"@AR-EG--rtl', Literal("hi", RDF_DIR_LANG_STRING, "ar-eg", "rtl")),
    ('"5"^^<http://www.w3.org/2001/XMLSchema#int>', Literal("5", f"{XSD}int")),
    ('"a\\tb\\nc\\"d\\\\e\\u00e9\\U0001F600"', Literal('a\tb\nc"d\\eé😀')),
    ('"raw é and \u2028 stay"', Literal("raw é and \u2028 stay")),
    ("42", Literal("42", f"{XSD}integer")),
    ("-7", Literal("-7", f"{XSD}integer")),
    ("1.5", Literal("1.5", f"{XSD}decimal")),
    (".5", Literal(".5", f"{XSD}decimal")),
    ("1e3", Literal("1e3", f"{XSD}double")),
    ("1.5E-3", Literal("1.5E-3", f"{XSD}double")),
    ("true", Literal("true", f"{XSD}boolean")),
    ("", None),
]
"""Cells of each kind of term in SPARQL TSV's Turtle syntax, including escapes and abbreviations, and their terms."""

JENA_LAX_TERMS = [
    ("<http://example.org/a#b#c>", IRI("http://example.org/a#b#c")),
    ("<http://example.org/a%zz>", IRI("http://example.org/a%zz")),
    ("<http://example.org/a\\u007F>", IRI("http://example.org/a\x7f")),
    ('"x"@en-1', Literal("x", RDF_LANG_STRING, "en-1")),
    ('"x"@abcdefghi', Literal("x", RDF_LANG_STRING, "abcdefghi")),
]
"""Cells that Jena loads, with a warning, and returns, but pyoxigraph rejects: IRIs that break RFC 3987, and language
tags that break BCP 47."""

NOT_TERMS = [
    "## Query cancelled due to timeout during execution ##",
    "Error 500: Server Error",
    "http://example.org/a",
    "<http://example.org/a",
    "<http://example.org/a b>",
    '"unterminated',
    '"bad escape \\q"',
    '"too big \\UFFFFFFFF"',
    '"too big \\U00110000"',
    '"lone surrogate \\uD800"',
    '"lone surrogate \\uDFFF"',
    '"surrogate pair \\uD83D\\uDE00"',
    '"long-form surrogate \\U0000DC00"',
    "<http://example.org/\\uD800>",
    '"x"@',
    '"x"@en--',
    '"x"@en--up',
    '"x"@en--LTR',
    '"x"@en---ltr',
    '"x"@--ltr',
    '"x"@en--ltr^^<http://www.w3.org/2001/XMLSchema#string>',
    "<<( <http://example.org/a> <http://example.org/p> <http://example.org/b> )>>",
    '"x"^^xsd:int',
    "1.",
    "TRUE",
    "_:",
    "ex:prefixed",
]
"""Cells that aren't terms, such as error text Fuseki appends to a result."""


@pytest.mark.parametrize(("cell", "term"), TERMS)
def test_parse_tsv_term(cell: str, term: object) -> None:
    """Check that each kind of term in SPARQL TSV's Turtle syntax parses, including escapes and abbreviations."""
    assert parse_tsv_term(cell) == term


def test_literal_default_datatype() -> None:
    """Check that a plain literal equals the same literal typed as xsd:string."""
    assert parse_tsv_term('"x"') == parse_tsv_term(f'"x"^^<{XSD_STRING}>')


@pytest.mark.parametrize("cell", NOT_TERMS)
def test_parse_tsv_term_rejects(cell: str) -> None:
    """Check that text that isn't a term, such as error text Fuseki appends to a result, is rejected."""
    with pytest.raises(RDFSyntaxError):
        parse_tsv_term(cell)


def test_parse_tsv_header() -> None:
    """Check that a header line gives the variable names, and that an empty one means no variables."""
    assert parse_tsv_header("?s\t?label\t?n_1") == ("s", "label", "n_1")
    assert parse_tsv_header("") == ()


@pytest.mark.parametrize("line", ["s\tp", "?s\t", "?s ?p", "## Query cancelled ##"])
def test_parse_tsv_header_rejects(line: str) -> None:
    """Check that a header line that isn't a list of variables is rejected."""
    with pytest.raises(RDFSyntaxError):
        parse_tsv_header(line)


def test_parse_tsv_row() -> None:
    """Check that a row parses cell by cell, with empty cells unbound."""
    assert parse_tsv_row('<http://example.org/a>\t\t"x"', 3) == (IRI("http://example.org/a"), None, Literal("x"))
    assert parse_tsv_row("", 1) == (None,)
    assert parse_tsv_row("", 0) == ()


@pytest.mark.parametrize(
    ("line", "width"),
    [
        ("<http://example.org/a>", 2),
        ("<http://example.org/a>\t<http://example.org/b>", 1),
        ("## Query cancelled due to timeout during execution ##", 1),
        ("<http://example.org/a>\tError", 2),
        ("x", 0),
    ],
)
def test_parse_tsv_row_rejects(line: str, width: int) -> None:
    """Check that a row with the wrong number of cells, or a cell that isn't a term, is rejected."""
    with pytest.raises(RDFSyntaxError):
        parse_tsv_row(line, width)


@pytest.mark.parametrize(("cell", "term"), TERMS)
def test_parse_tsv_rows_converts_pyoxigraph_terms(cell: str, term: object, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that pyoxigraph's terms become the ones browl's own parser makes, of the same types, without it."""

    def unused(line: str, width: int) -> None:
        raise AssertionError(f"parsed by browl's parser: {line!r}")

    monkeypatch.setattr("browl.rdf.parse_tsv_row", unused)
    [(parsed,)] = parse_tsv_rows(("x",), [cell])
    assert parsed == term
    assert type(parsed) is type(term)


@pytest.mark.parametrize(("cell", "term"), JENA_LAX_TERMS)
def test_parse_tsv_rows_falls_back(cell: str, term: object) -> None:
    """Check that terms pyoxigraph rejects but Jena returns, and browl's parser accepts, parse, with the rest."""
    with pytest.raises(SyntaxError):
        list(pyoxigraph.parse_query_results(f"?x\n{cell}\n", pyoxigraph.QueryResultsFormat.TSV))
    assert list(parse_tsv_rows(("x", "y"), [f"{cell}\t_:b0", "\t"])) == [(term, BlankNode("b0")), (None, None)]


@pytest.mark.parametrize(
    "cell",
    [
        *NOT_TERMS,
        "_:a\u200db",  # pyoxigraph allows ZWJ in blank nodes' labels; `BlankNode` doesn't
        f'"x"^^<{RDF_LANG_STRING}>',  # pyoxigraph allows a langString without a tag
    ],
)
def test_parse_tsv_rows_rejects(cell: str) -> None:
    """Check that a cell that isn't a term, as browl's parser and `Literal` see it, is rejected."""
    with pytest.raises(RDFSyntaxError):
        list(parse_tsv_rows(("x",), ["<http://example.org/a>", cell]))


def test_parse_tsv_rows() -> None:
    """Check rows' unbound cells, rows of a result without variables, and no rows."""
    a = IRI("http://example.org/a")
    rows = ["<http://example.org/a>\t\t1", "\t\t", "\t_:b1\t"]
    assert list(parse_tsv_rows(("s", "p", "o"), rows)) == [
        (a, None, Literal("1", f"{XSD}integer")),
        (None, None, None),
        (None, BlankNode("b1"), None),
    ]
    assert list(parse_tsv_rows(("s",), ["", ""])) == [(None,), (None,)]
    assert list(parse_tsv_rows((), ["", ""])) == [(), ()]
    assert list(parse_tsv_rows(("s",), [])) == []
    assert list(parse_tsv_rows((), [])) == []


@pytest.mark.parametrize(
    ("lines", "width"),
    [
        (["<http://example.org/a>"], 2),
        (["<http://example.org/a>\t<http://example.org/b>"], 1),
        (["<http://example.org/a>", "<http://example.org/a>\tError"], 1),
        (["x"], 0),
    ],
)
def test_parse_tsv_rows_rejects_widths(lines: list[str], width: int) -> None:
    """Check that a row with the wrong number of cells is rejected."""
    with pytest.raises(RDFSyntaxError, match="cells"):
        list(parse_tsv_rows(tuple(f"v{n}" for n in range(width)), lines))


def test_parse_tsv_rows_yields_rows_before_an_error() -> None:
    """Check that the rows before a malformed one are yielded before it fails, as a stream gives them."""
    rows = parse_tsv_rows(("s",), ["<http://example.org/a>", "Error 500: Server Error"])
    assert next(rows) == (IRI("http://example.org/a"),)
    with pytest.raises(RDFSyntaxError, match="not an RDF term"):
        next(rows)


def test_parse_tsv_rows_checks_row_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that if pyoxigraph gave fewer rows than lines without failing, browl's parser parses them instead."""
    parse = pyoxigraph.parse_query_results

    def first_row_only(text: str, format: pyoxigraph.QueryResultsFormat) -> object:
        return parse("\n".join(text.split("\n")[:2]), format)

    monkeypatch.setattr("pyoxigraph.parse_query_results", first_row_only)
    assert list(parse_tsv_rows(("s",), ["1", "2"])) == [
        (Literal("1", f"{XSD}integer"),),
        (Literal("2", f"{XSD}integer"),),
    ]


@pytest.mark.parametrize(
    "line",
    [
        "<http://example.org/a> <http://example.org/p> <http://example.org/b> .",
        '_:b0 <http://example.org/p> "x"@en .',
        '_:b0 <http://example.org/p> "x"@en-GB--rtl .',
        '<http://example.org/a> <http://example.org/p> "1"^^<http://www.w3.org/2001/XMLSchema#int> .',
        '<http://example.org/a>\t<http://example.org/p>\t"raw é \u2028"\t.\t',
    ],
)
def test_check_ntriples_triple(line: str) -> None:
    """Check that triples pass, with spaces or tabs between terms and raw non-ASCII characters."""
    check_ntriples_triple(line)


@pytest.mark.parametrize(
    "line",
    [
        "Error 500: Server Error",
        "## Query cancelled due to timeout during execution ##",
        "",
        "<http://example.org/a> <http://example.org/p> <http://example.org/b> . # comment",
        "<http://example.org/a> <http://example.org/p> <http://example.org/b>",
        "<http://example.org/a> <http://example.org/p> 12 .",
        '"x" <http://example.org/p> <http://example.org/b> .',
        "<http://example.org/a> _:p <http://example.org/b> .",
        "<http://example.org/a> <http://example.org/p> <http://example.org/b> . extra",
        "<http://example.org/a> <http://example.org/p> <http://exa",
        "<a> <http://example.org/p> <http://example.org/b> .",
        "<http://example.org/a> <p> <http://example.org/b> .",
        "<http://example.org/a> <http://example.org/p> <b> .",
        "<http://example.org/a\\u0020b> <http://example.org/p> <http://example.org/b> .",
        '<http://example.org/a> <http://example.org/p> "x"^^<int> .',
        '<http://example.org/a> <http://example.org/p> "x"^^<http://www.w3.org/1999/02/22-rdf-syntax-ns#langString> .',
        '<http://example.org/a> <http://example.org/p> "\\uD800" .',
        '<http://example.org/a> <http://example.org/p> "x"@en--up .',
        "<http://example.org/a> <http://example.org/p> <<( <http://example.org/a> <http://example.org/p> _:b )>> .",
    ],
)
def test_check_ntriples_triple_rejects(line: str) -> None:
    """Check that lines other than one triple, such as truncated ones, error text and comments, are rejected.

    Terms' values are checked as in TSV results: IRIs absolute, a langString tagged, escapes valid.
    """
    with pytest.raises(RDFSyntaxError):
        check_ntriples_triple(line)


@pytest.mark.parametrize(
    ("line", "terms"),
    [
        ("<x:a> <x:p> <x:b> .", ("<x:a>", "<x:p>", "<x:b>")),
        ('_:b0\t<x:p>  "a b . c"@en-GB--rtl\t. ', ("_:b0", "<x:p>", '"a b . c"@en-GB--rtl')),
        ('<x:a> <x:p> "1"^^<x:int> .', ("<x:a>", "<x:p>", '"1"^^<x:int>')),
    ],
)
def test_ntriples_terms(line: str, terms: tuple[str, str, str]) -> None:
    """Check that a triple's terms come as written, whatever spaces or tabs separate them."""
    assert ntriples_terms(line) == terms


def test_ntriples_terms_rejects() -> None:
    """Check that a line that isn't a triple is rejected, as `check_ntriples_triple` rejects it."""
    with pytest.raises(RDFSyntaxError):
        ntriples_terms("# Error 500: Server Error")


@pytest.mark.parametrize(
    "value",
    ["", "example.org/a", "http://example.org/a b", "http://example.org/<a>", 'http://example.org/"a"', "1http://a"],
)
def test_iri_rejects(value: str) -> None:
    """Check that an IRI must be absolute, with only characters IRIs allow."""
    with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
        IRI(value)


@pytest.mark.parametrize("value", ["", "b 0", "-b0", "b0.", "_:b0"])
def test_blank_node_rejects(value: str) -> None:
    """Check that a blank node label must be a valid label (without the '_:')."""
    with pytest.raises(RDFSyntaxError, match="not a valid BlankNode"):
        BlankNode(value)


@pytest.mark.parametrize(
    ("datatype", "language", "direction", "message"),
    [
        ("not an IRI", None, None, "not a valid IRI"),
        (RDF_LANG_STRING, "EN", None, "not a lowercase language tag"),
        (RDF_LANG_STRING, "en_GB", None, "not a lowercase language tag"),
        (RDF_LANG_STRING, None, None, "language tag if and only if"),
        (XSD_STRING, "en", None, "language tag if and only if"),
        (RDF_DIR_LANG_STRING, None, "ltr", "language tag if and only if"),
        (RDF_DIR_LANG_STRING, "en", None, "base direction if and only if"),
        (RDF_LANG_STRING, "en", "ltr", "base direction if and only if"),
        (RDF_DIR_LANG_STRING, "en", "LTR", "not a base direction"),
    ],
)
def test_literal_rejects(datatype: str, language: str | None, direction: str | None, message: str) -> None:
    """Check a literal's datatype, its lowercase tag (just for (dir)langStrings) and its direction (dirLangStrings)."""
    with pytest.raises(RDFSyntaxError, match=message):
        Literal("x", datatype, language, direction)


@pytest.mark.parametrize("cell", ["<http://example.org/a\\u0020b>", '"x"^^<http://example.org/\\u003c>'])
def test_parse_tsv_term_checks_unescaped_values(cell: str) -> None:
    """Check that a term whose syntax is valid but whose unescaped value isn't, such as an IRI with a space, fails."""
    with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
        parse_tsv_term(cell)


class Holder(BaseModel):
    """A pydantic model with term fields."""

    iri: IRI
    blank_node: BlankNode
    literal: Literal


def test_pydantic_fields() -> None:
    """Check that pydantic models' term fields make the term types, with the same checks."""
    holder = Holder.model_validate(
        {
            "iri": "http://example.org/a",
            "blank_node": "b0",
            "literal": {"value": "x", "language": "en", "datatype": RDF_LANG_STRING},
        }
    )
    assert type(holder.iri) is IRI
    assert type(holder.blank_node) is BlankNode
    assert holder.literal == Literal("x", RDF_LANG_STRING, "en")
    with pytest.raises(ValidationError, match="not a valid IRI"):
        Holder.model_validate({"iri": "not an IRI", "blank_node": "b0", "literal": {"value": "x"}})
    with pytest.raises(ValidationError, match="if and only if"):
        Holder.model_validate(
            {"iri": "http://example.org/a", "blank_node": "b0", "literal": {"value": "x", "language": "en"}}
        )


def test_terms_copy_and_pickle() -> None:
    """Check that terms keep their type when copied or pickled."""
    for term in (IRI("http://example.org/a"), BlankNode("b0"), Literal("x")):
        assert copy.copy(term) == term
        assert type(pickle.loads(pickle.dumps(term))) is type(term)


def test_ntriples_iris() -> None:
    """Check that the IRIs of N-Triples' subjects, predicates and objects are found, unescaped, but not datatypes'."""
    ntriples = (
        b"<http://example.org/s> <http://example.org/p> <http://example.org/\\u00e9> .\n"
        b'_:b <http://example.org/q> "<http://example.org/in-literal>"^^<http://example.org/type> .\n'
    )
    assert ntriples_iris(ntriples) == {
        "http://example.org/s",
        "http://example.org/p",
        "http://example.org/\u00e9",
        "http://example.org/q",
    }


@pytest.mark.parametrize(
    "line",
    [
        b"# comment",
        b"<http://example.org/s> <rel> <http://example.org/o> .",
        b"<http://example.org/s> <http://example.org/p> <http://example.org/a\\u0020b> .",  # an escaped space
        b'<http://example.org/s> <http://example.org/p> "\xff" .',  # not UTF-8
    ],
    ids=["comment", "relative", "escaped-space", "not-utf-8"],
)
def test_ntriples_iris_rejects(line: bytes) -> None:
    """Check that a line that isn't a triple, an IRI that isn't valid, or bytes that aren't UTF-8, are refused."""
    with pytest.raises(RDFSyntaxError):
        ntriples_iris(line + b"\n")

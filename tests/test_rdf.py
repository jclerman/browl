"""Tests for RDF terms' checks, and strict parsing of SPARQL TSV results and N-Triples."""

import copy
import pickle

import pytest
import regress
from pydantic import BaseModel, TypeAdapter, ValidationError

from browl.iris import IRI_EXAMPLES, is_iri
from browl.language_tags import is_language_tag
from browl.rdf import (
    IRI,
    RDF_DIR_LANG_STRING,
    RDF_LANG_STRING,
    XSD,
    XSD_STRING,
    BlankNode,
    Curie,
    CurieOrIRI,
    LanguageTag,
    Literal,
    RDFSyntaxError,
    check_ntriples_triple,
    ntriples_iris,
    ntriples_terms,
    parse_tsv_header,
    parse_tsv_row,
    parse_tsv_term,
)


@pytest.mark.parametrize(
    ("cell", "term"),
    [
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
    ],
)
def test_parse_tsv_term(cell: str, term: object) -> None:
    """Check that each kind of term in SPARQL TSV's Turtle syntax parses, including escapes and abbreviations."""
    parsed = parse_tsv_term(cell)
    assert parsed == term
    assert type(parsed) is type(term)


def test_literal_default_datatype() -> None:
    """Check that a plain literal equals the same literal typed as xsd:string."""
    assert parse_tsv_term('"x"') == parse_tsv_term(f'"x"^^<{XSD_STRING}>')


@pytest.mark.parametrize(
    "cell",
    [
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
    ],
)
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
    [
        "",
        "example.org/a",
        "http://example.org/a b",
        "http://example.org/<a>",
        'http://example.org/"a"',
        "1http://a",
        "http://example.org/x#b#c",
        "http://example.org/%zz",
        "http://[bad/x",
    ],
)
def test_iri_rejects(value: str) -> None:
    """Check that an IRI must be valid (`tests/test_iris.py` has the grammar's cases)."""
    with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
        IRI(value)


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        *((value, True) for value in ("rdfs:label", ":x", "_p:x", "ex:a/b#c", "ex:é", "ex:a:b", "ex:b#c#d")),
        *((value, False) for value in ("rdfs", "ex:", ":", "", "1x:a", "é:a", "ex:a b", "ex:<a>", "ex:a\n")),
    ],
)
def test_curie(value: str, valid: bool) -> None:
    """Check that a CURIE has a prefix name, which may be empty, then a colon and the rest of an IRI.

    The rest is checked only for its characters, not by RFC 3987.
    """
    adapter = TypeAdapter(Curie)
    schema = adapter.json_schema()
    assert (regress.Regex(schema["pattern"], "u").find(value) is not None) == valid
    if valid:
        assert adapter.validate_python(value) == value
    else:
        with pytest.raises(ValidationError, match="not a CURIE: "):
            adapter.validate_python(value)


@pytest.mark.parametrize(
    "value",
    [
        *("rdfs:label", "obo:BFO_0000050", ":x", "_p:x", "ex:a/b#c", "ex:é"),
        *("http://www.w3.org/2004/02/skos/core#prefLabel", "urn:x:y"),
    ],
)
def test_curie_or_iri(value: str) -> None:
    """Check that IRIs are accepted, and CURIEs, whether or not their prefix could be a scheme."""
    assert TypeAdapter(CurieOrIRI).validate_python(value) == value


@pytest.mark.parametrize(
    "value",
    [
        *("rdfs", "a b:c", "http://e.org/x#b#c", "http://e.org/%zz", "http://[bad/x"),
        *("ex:a#b#c", "ex:[x]", "ex:%4"),
    ],
)
def test_curie_or_iri_rejects(value: str) -> None:
    """Check that what follows the colon must be valid in an IRI."""
    with pytest.raises(ValidationError, match="not an IRI or a CURIE: "):
        TypeAdapter(CurieOrIRI).validate_python(value)


def test_iri_json_schema() -> None:
    """Check that the JSON Schema gives an IRI's format, not a pattern, and examples that are IRIs."""
    schema = TypeAdapter(IRI).json_schema()
    assert schema == {"type": "string", "format": "iri", "examples": list(IRI_EXAMPLES)}
    assert all(map(is_iri, IRI_EXAMPLES))


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"])
def test_ntriples_iris_line_separators(separator: str) -> None:
    """Check that only a line feed ends a triple, not the other separators, which a literal may hold unescaped."""
    ntriples = f'<x:a> <x:p> "b{separator}c" .\n<x:d> <x:p> <x:e> .\n'
    assert ntriples_iris(ntriples.encode()) == {"x:a", "x:p", "x:d", "x:e"}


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


def test_literal_invalid_stored_datatype() -> None:
    """Check that a datatype IRI is checked in full when a literal is made directly, but not when it's parsed."""
    datatype = "http://e.org/d#e#f"
    (literal,) = parse_tsv_row(f'"l"^^<{datatype}>', 1)
    assert isinstance(literal, Literal)
    assert (literal.value, literal.datatype) == ("l", datatype)
    check_ntriples_triple(f'<x:a> <x:p> "l"^^<{datatype}> .')
    with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
        Literal("l", datatype)


@pytest.mark.parametrize("tag", ["de-1996", "en-x-mine", "en-abcdefghij"])
def test_literal_unsupported_stored_tag(tag: str) -> None:
    """Check that a stored language tag a load now refuses is read, as a store from before that check may hold one."""
    assert not is_language_tag(tag)
    assert parse_tsv_row(f'"x"@{tag}', 1) == (Literal("x", RDF_LANG_STRING, tag),)
    check_ntriples_triple(f'<x:a> <x:p> "x"@{tag} .')
    assert TypeAdapter(LanguageTag).validate_python(tag) == tag  # as the API's responses give it


@pytest.mark.parametrize("cell", ["<http://example.org/a\\u0020b>", '"x"^^<http://example.org/\\u003c>'])
def test_parse_tsv_term_checks_unescaped_values(cell: str) -> None:
    """Check that a term whose syntax is valid but whose unescaped value isn't, such as an IRI with a space, fails."""
    with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
        parse_tsv_term(cell)


IRI_CELLS = [
    ("<http://example.org/a?b=c#d>", "http://example.org/a?b=c#d"),
    ("<HTTP://EXAMPLE.ORG/A>", "HTTP://EXAMPLE.ORG/A"),
    ("<Urn:X-a.b+c:d>", "Urn:X-a.b+c:d"),
    ("<a:>", "a:"),
    ("<a1:b>", "a1:b"),
    ("<http://example.org/\\u0041\\U0001F600>", "http://example.org/A\U0001f600"),
    ("<\\u0068ttp://example.org/>", "http://example.org/"),
]
"""IRI terms, escaped or not, with their values."""

NOT_IRI_CELLS = [
    "<a>",
    "<#a>",
    "</a>",
    "<>",
    "<a/b:c>",
    "<#a:b>",
    "<?a=b:c>",
    "<:a>",
    "<1a:b>",
    "<1http://example.org/>",
    "<-a:b>",
    "<\\u0031a:b>",
    "<\\u003Aa>",
    "<a\\u0020b:c>",
    "<http://example.org/\\u0020>",
    "<http://example.org/\\u003C>",
    "<http://example.org/\\u003E>",
    "<http://example.org/\\u0022>",
    "<http://example.org/\\u007B>",
    "<http://example.org/\\u007C>",
    "<http://example.org/\\u005C>",
]
"""IRI terms that match the term's syntax but aren't absolute IRIs: relative, or with escapes of characters IRIs don't
allow."""


@pytest.mark.parametrize(("cell", "value"), IRI_CELLS)
def test_parse_tsv_term_iri(cell: str, value: str) -> None:
    """Check that an absolute IRI, escaped or not, parses as an `IRI` of its unescaped value."""
    parsed = parse_tsv_term(cell)
    assert type(parsed) is IRI
    assert parsed == value


@pytest.mark.parametrize("cell", NOT_IRI_CELLS)
def test_parse_tsv_term_rejects_iri(cell: str) -> None:
    """Check that a relative IRI, or one whose escapes stand for characters IRIs don't allow, is rejected."""
    with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
        parse_tsv_term(cell)


@pytest.mark.parametrize(("cell", "value"), IRI_CELLS)
def test_ntriples_iri(cell: str, value: str) -> None:
    """Check that N-Triples accept the IRIs TSV cells do, in each position, as `IRI`s of their values."""
    line = f"{cell} {cell} {cell} ."
    check_ntriples_triple(line)
    (found,) = ntriples_iris(line.encode())
    assert type(found) is IRI
    assert found == value


@pytest.mark.parametrize("position", range(3))
@pytest.mark.parametrize("cell", NOT_IRI_CELLS)
def test_ntriples_rejects_iri(cell: str, position: int) -> None:
    """Check that N-Triples reject, as subject, predicate or object, the IRIs TSV cells reject."""
    terms = ["<x:s>", "<x:p>", "<x:o>"]
    terms[position] = cell
    line = f"{' '.join(terms)} ."
    for check in (check_ntriples_triple, lambda line: ntriples_iris(line.encode())):
        with pytest.raises(RDFSyntaxError, match="not a valid IRI"):
            check(line)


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

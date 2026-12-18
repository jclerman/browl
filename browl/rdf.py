"""RDF terms, and strict parsing of the SPARQL TSV results and N-Triples that Fuseki sends.

Parsing is strict so that a truncated response can't pass as a short result: when a query fails after Fuseki has sent
HTTP 200, it appends the error as plain text and ends the response normally (DESIGN.md §2.14). That text doesn't parse
as RDF terms or N-Triples.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Self

from pydantic import AfterValidator, GetCoreSchemaHandler, GetJsonSchemaHandler, WithJsonSchema
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, core_schema

# Namespaces, and the IRIs of datatypes browl handles by name.
XSD = "http://www.w3.org/2001/XMLSchema#"
XSD_STRING = f"{XSD}string"
XSD_BOOLEAN = f"{XSD}boolean"
XSD_ANY_URI = f"{XSD}anyURI"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
OWL = "http://www.w3.org/2002/07/owl#"
DC = "http://purl.org/dc/elements/1.1/"
DCTERMS = "http://purl.org/dc/terms/"
FOAF = "http://xmlns.com/foaf/0.1/"
RDF_LANG_STRING = f"{RDF}langString"
RDF_DIR_LANG_STRING = f"{RDF}dirLangString"
RDF_PLAIN_LITERAL = f"{RDF}PlainLiteral"
DIRECTIONS = frozenset({"ltr", "rtl"})
"""RDF 1.2's base directions for language-tagged strings."""


# Patterns from the Turtle and N-Triples grammars (https://www.w3.org/TR/turtle/#sec-grammar-grammar). The pieces
# first; then the term classes' checks of values, and the parsers' checks of terms' syntax in TSV and N-Triples.
# `_IRI_CHAR` and `_SCHEME` are also ECMA-262 (`u` flag), as `_IRI_VALUE`, built from them, is the pattern of `IRI`'s
# JSON Schema: no possessive quantifiers, and in a class, `"` unescaped and `{`, `}` and `|` escaped.
_IRI_CHAR = r'[^\x00-\x20<>"\{\}\|^`\\]'
_WRITTEN_IRI_CHAR = r'[^\x00-\x13\x20<>"\{\}\|^`\\]'  # as Jena writes IRIs: U+0014–U+001F unescaped
_SCHEME = r"[A-Za-z][A-Za-z0-9+.\-]*:"  # an absolute IRI's scheme, with its colon
_BLANK_NODE_LABEL = r"[\w](?:[\w.\-\u00b7\u0300-\u036f\u203f\u2040]*[\w\-\u00b7\u0300-\u036f\u203f\u2040])?"
_LANGUAGE_TAG = r"[a-zA-Z]+(?:-[a-zA-Z0-9]+)*"
_UCHAR = r"\\u[0-9A-Fa-f]{4}|\\U[0-9A-Fa-f]{8}"
# Runs of plain characters are matched possessively (`++`, `*+`): they never need to give characters back, and a long
# IRI or string is then matched in runs instead of a character at a time, with no backtracking when it fails.
_STRING = rf"(?:[^\"\\\n\r]++|\\[tbnrf\"'\\]|{_UCHAR})*+"  # between the quotes


# The terms' patterns are built by functions, so that each copy of one in a pattern has groups of its own names, and
# code reads groups by name: Python's `re` doesn't allow a name twice in a pattern.
def _iri_pattern(name: str, iri_char: str = _IRI_CHAR) -> str:
    """Return the pattern of an IRI term, whose escaped value is group `name`, its characters matching `iri_char`."""
    return rf"<(?P<{name}>(?:{iri_char}++|{_UCHAR})*+)>"


def _blank_node_pattern(name: str) -> str:
    """Return the pattern of a blank node, whose label is group `name`."""
    return rf"_:(?P<{name}>{_BLANK_NODE_LABEL})"


def _literal_pattern(prefix: str, iri_char: str = _IRI_CHAR) -> str:
    """Return the pattern of a literal, whose parts are groups named `prefix` then `value`, `language`, … (`_literal`).

    RDF 1.2 adds a base direction after the language tag. The datatype IRI's characters match `iri_char`.
    """
    return (
        rf"\"(?P<{prefix}value>{_STRING})\""
        rf"(?:@(?P<{prefix}language>{_LANGUAGE_TAG})(?:--(?P<{prefix}direction>ltr|rtl))?"
        rf"|\^\^{_iri_pattern(f'{prefix}datatype', iri_char)})?"
    )


PREFIX_NAME = re.compile(r"([A-Za-z_][A-Za-z0-9._-]*)?")
"""A CURIE prefix name browl accepts, in configuration or from an ontology: ASCII, and empty for the default prefix."""

_CURIE_OR_IRI = re.compile(rf"(?:{_SCHEME}|{PREFIX_NAME.pattern}:){_IRI_CHAR}*")


def _matching(pattern: re.Pattern[str], what: str) -> Any:
    """Return pydantic metadata that requires a string to match a pattern, as `what`, and gives it in the JSON Schema.

    The patterns given are ECMA-262 too, as JSON Schema needs (see `_IRI_CHAR`).
    """

    def check(value: str) -> str:
        if not pattern.fullmatch(value):
            raise ValueError(f"not {what}: {value[:200]!r}")
        return value

    return (AfterValidator(check), WithJsonSchema({"type": "string", "pattern": f"^{pattern.pattern}$"}))


PrefixName = Annotated[str, *_matching(PREFIX_NAME, "a prefix name")]
"""A CURIE prefix name (`PREFIX_NAME`), for settings and the API."""
CurieOrIRI = Annotated[str, *_matching(_CURIE_OR_IRI, "an IRI or a CURIE")]
"""An absolute IRI (`IRI`), or a CURIE: a prefix name (`PREFIX_NAME`) and a colon, then characters IRIs allow.

Only its syntax is checked: whether its prefix is known depends on the prefixes it's expanded with."""

# Not possessive, to be ECMA-262 too; with `fullmatch` it backtracks only linearly, as a scheme has no colon.
_IRI_VALUE = re.compile(rf"{_SCHEME}{_IRI_CHAR}*")
_BLANK_NODE_VALUE = re.compile(_BLANK_NODE_LABEL)
_LOWERCASE_LANGUAGE_TAG = re.compile(r"[a-z]+(?:-[a-z0-9]+)*")
LanguageTag = Annotated[str, *_matching(_LOWERCASE_LANGUAGE_TAG, "a lowercase language tag")]
"""A language tag as browl keeps one: lowercased, as RDF compares tags case-insensitively (P-2)."""

_IRI_TERM = re.compile(_iri_pattern("iri"))
IRI_SCHEME = re.compile(_SCHEME)
"""An absolute IRI's scheme, with its colon, as `match` finds it at a string's start."""
_BLANK_NODE_TERM = re.compile(_blank_node_pattern("label"))
_LITERAL_TERM = re.compile(_literal_pattern(""))
# Turtle's abbreviated literals, which SPARQL TSV may use.
_ABBREVIATED = {
    f"{XSD}integer": re.compile(r"[+-]?[0-9]+"),
    f"{XSD}decimal": re.compile(r"[+-]?[0-9]*\.[0-9]+"),
    f"{XSD}double": re.compile(r"[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+|[0-9]+)[eE][+-]?[0-9]+"),
    XSD_BOOLEAN: re.compile(r"true|false"),
}
_XSD_DECIMAL = r"[+-]?+(?:[0-9]++(?:\.[0-9]*+)?+|\.[0-9]++)"
XSD_LEXICAL_FORMS = {
    f"{XSD}integer": _ABBREVIATED[f"{XSD}integer"],
    f"{XSD}decimal": re.compile(_XSD_DECIMAL),
    f"{XSD}float": re.compile(rf"{_XSD_DECIMAL}(?:[eE][+-]?+[0-9]++)?+|[+-]?+INF|NaN"),
    XSD_BOOLEAN: re.compile(r"true|false|1|0"),
}
"""XSD 1.1's lexical forms for the datatypes OWLAPI 4's Manchester renderer writes unquoted (`browl.axioms`)."""


def _nt_head_pattern(iri_char: str = _IRI_CHAR) -> str:
    """Return the pattern of an N-Triples triple's start, its subject and predicate, with IRIs of `iri_char`."""
    subject = rf"(?P<subject>{_iri_pattern('subject_iri', iri_char)}|{_blank_node_pattern('subject_label')})"
    return rf"[ \t]*{subject}[ \t]*(?P<predicate>{_iri_pattern('predicate_iri', iri_char)})"


def _nt_triple_pattern(iri_char: str = _IRI_CHAR) -> str:
    """Return the pattern of an N-Triples triple, with IRIs of `iri_char`."""
    object_ = (
        rf"(?P<object>{_iri_pattern('object_iri', iri_char)}|{_blank_node_pattern('object_label')}"
        rf"|{_literal_pattern('object_', iri_char)})"
    )
    return rf"{_nt_head_pattern(iri_char)}[ \t]*{object_}[ \t]*\.[ \t]*"


_NT_TRIPLE = re.compile(_nt_triple_pattern())
# N-Triples as Jena writes them, whose IRIs may hold what IRIs don't allow (`invalid_iris`).
_NT_WRITTEN_TRIPLE = re.compile(_nt_triple_pattern(_WRITTEN_IRI_CHAR))
_NT_WRITTEN_HEAD = re.compile(_nt_head_pattern(_WRITTEN_IRI_CHAR))
_NT_WRITTEN_TAIL = re.compile(rf"{_iri_pattern('object_iri', _WRITTEN_IRI_CHAR)}[ \t]*\.[ \t]*\Z")
# An IRI cut off where a long line's kept start or end stops: its start, maybe within an escape, or its end.
_CUT_IRI_START = rf"<(?:{_WRITTEN_IRI_CHAR}++|{_UCHAR})*+(?:\\(?:u[0-9A-Fa-f]{{0,3}}|U[0-9A-Fa-f]{{0,7}})?)?+"
_NT_WRITTEN_CUT_HEAD = re.compile(
    rf"[ \t]*(?:{_CUT_IRI_START}|(?:{_iri_pattern('subject_iri', _WRITTEN_IRI_CHAR)}|{_blank_node_pattern('label')})"
    rf"[ \t]*{_CUT_IRI_START})"
)
_NT_WRITTEN_CUT_TAIL = re.compile(rf"(?:{_WRITTEN_IRI_CHAR}++|{_UCHAR})*+>[ \t]*\.[ \t]*")
_NT_TRIPLE_IRIS = ("subject_iri", "predicate_iri", "object_iri", "object_datatype")

_ESCAPE = re.compile(r"\\(?:([tbnrf\"'\\])|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8}))")
_ESCAPED_CHARS = {"t": "\t", "b": "\b", "n": "\n", "r": "\r", "f": "\f", '"': '"', "'": "'", "\\": "\\"}
_KNOWN_DATATYPES = frozenset({XSD_STRING, RDF_LANG_STRING, RDF_DIR_LANG_STRING, *_ABBREVIATED})
"""Datatypes known to be IRIs, which a literal needn't check again."""
_VARIABLE = re.compile(r"\?([A-Za-z0-9_\u00b7\u00c0-\uffff]+)")


class RDFSyntaxError(ValueError):
    """Text isn't valid SPARQL TSV or N-Triples, or a value isn't a valid RDF term."""


class _CheckedStr(str):
    """A string that must match a pattern, checked whenever one is made, inside pydantic models or not.

    A `str` subclass, not an `Annotated[str, StringConstraints(pattern=...)]` alias, because most are made outside
    pydantic, by the SPARQL and N-Triples parsers, and code tells the kinds of term apart by type (`Term`,
    `isinstance(value, IRI)`); an alias is a plain `str` at runtime, with no check on construction and no type of its
    own. `__get_pydantic_core_schema__`, pydantic's hook for custom types, gives models' fields the same check.
    """

    __slots__ = ()
    _pattern: ClassVar[re.Pattern[str]]

    def __new__(cls, value: str) -> Self:
        """Check the value.

        Raises:
            RDFSyntaxError: The value doesn't match the pattern.
        """
        if not cls._pattern.fullmatch(value):
            raise RDFSyntaxError(f"not a valid {cls.__name__}: {value[:200]!r}")
        return super().__new__(cls, value)

    @classmethod
    def trusted(cls, value: str) -> Self:
        """Make one without the check, from a value browl itself already checked.

        browl checks IRIs once, on the way in: the parsers, and the load-time check of every loaded document. Use this
        only for values that passed one of those: read back from browl's own databases, or matched by browl's own
        patterns. Never use it for input from a request, a setting or a file; construct those with the check.
        """
        return str.__new__(cls, value)

    @classmethod
    def trusted_or_none(cls, value: str | None) -> Self | None:
        """Make one without the check, as `trusted`, or None from None, as a nullable column gives it."""
        return None if value is None else cls.trusted(value)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        """Make one of these from a string, so pydantic models' fields get the same check; take one as it is."""
        from_str = core_schema.no_info_after_validator_function(cls, core_schema.str_schema())

        def checked(value: Any, handler: core_schema.ValidatorFunctionWrapHandler) -> Any:
            return value if isinstance(value, cls) else handler(value)

        return core_schema.no_info_wrap_validator_function(checked, from_str)


class IRI(_CheckedStr):
    """An absolute IRI: a scheme, then characters that IRIs allow (no spaces, '<', '>', '"', …)."""

    __slots__ = ()
    _pattern = _IRI_VALUE

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        r"""Give the JSON Schema the pattern the check uses, which is ECMA-262 too; see `_IRI_CHAR`.

        Only `IRI` has one: `BlankNode`'s pattern uses `\w`, which ECMA-262 limits to ASCII.
        """
        json_schema = handler(schema)
        json_schema["pattern"] = f"^{cls._pattern.pattern}$"
        return json_schema


class BlankNode(_CheckedStr):
    """A blank node, by its label in one result; labels mean nothing across results."""

    __slots__ = ()
    _pattern = _BLANK_NODE_VALUE


@dataclass(frozen=True, slots=True)
class Literal:
    """An RDF literal, checked when made as RDF 1.2 defines it.

    Its datatype is an IRI; it has a language tag just when it's a langString or a dirLangString, and a base direction
    just when it's a dirLangString.

    Attributes:
        value: The lexical form.
        datatype: The datatype IRI; `RDF_LANG_STRING` for a language-tagged string, `RDF_DIR_LANG_STRING` for one with
            a base direction.
        language: The language tag, lowercased, for a language-tagged string; otherwise None.
        direction: The base direction, "ltr" or "rtl", for a dirLangString; otherwise None.
    """

    value: str
    datatype: str = XSD_STRING
    language: str | None = None
    direction: str | None = None

    def __post_init__(self) -> None:
        """Check the datatype, language tag and base direction.

        Raises:
            RDFSyntaxError: The datatype isn't an IRI, the language tag isn't a lowercase tag, the direction isn't
                one of `DIRECTIONS`, or the tag and direction don't match the datatype.
        """
        if self.datatype not in _KNOWN_DATATYPES:
            IRI(self.datatype)
        if self.language is not None and not _LOWERCASE_LANGUAGE_TAG.fullmatch(self.language):
            raise RDFSyntaxError(f"not a lowercase language tag: {self.language[:200]!r}")
        if self.direction is not None and self.direction not in DIRECTIONS:
            raise RDFSyntaxError(f"not a base direction: {self.direction[:200]!r}")
        if (self.language is not None) != (self.datatype in (RDF_LANG_STRING, RDF_DIR_LANG_STRING)):
            raise RDFSyntaxError(
                "a literal has a language tag if and only if its datatype is rdf:langString or rdf:dirLangString"
            )
        if (self.direction is not None) != (self.datatype == RDF_DIR_LANG_STRING):
            raise RDFSyntaxError("a literal has a base direction if and only if its datatype is rdf:dirLangString")


Term = IRI | BlankNode | Literal


def literal_digest(literal: Literal) -> str:
    """Return a literal's digest, as a SPARQL query computes it, so a query can match a literal without holding it.

    That's the SHA-256 of its lexical form, language tag and datatype, separated by spaces, in lowercase hex:
    `SHA256(CONCAT(STR(?v), " ", LCASE(LANG(?v)), " ", STR(DATATYPE(?v))))` (`sparql/usage-annotations.rq`).
    """
    return hashlib.sha256(f"{literal.value} {literal.language or ''} {literal.datatype}".encode()).hexdigest()


def _unescape(text: str) -> str:
    if "\\" not in text:
        return text

    def replace(match: re.Match[str]) -> str:
        escaped, short_hex, long_hex = match.groups()
        if escaped is not None:
            return _ESCAPED_CHARS[escaped]
        code_point = int(short_hex or long_hex, 16)
        # Beyond U+10FFFF, or a UTF-16 surrogate, which isn't a character on its own.
        if code_point > 0x10FFFF or 0xD800 <= code_point <= 0xDFFF:
            raise RDFSyntaxError(f"invalid escape {match.group()}")
        return chr(code_point)

    return _ESCAPE.sub(replace, text)


def _literal(match: re.Match[str], prefix: str = "") -> Literal:
    """Make a literal from the escaped parts of its Turtle or N-Triples syntax (`_literal_pattern(prefix)`'s groups)."""
    value, language, direction, datatype = (
        match[f"{prefix}{part}"] for part in ("value", "language", "direction", "datatype")
    )
    if language is not None:  # with or without a direction
        string_type = RDF_LANG_STRING if direction is None else RDF_DIR_LANG_STRING
        return Literal(_unescape(value), string_type, language.lower(), direction)
    return Literal(_unescape(value), XSD_STRING if datatype is None else _unescape(datatype))


def _iri(value: str) -> IRI:
    """Make an IRI from an IRI term's escaped value, once the term's pattern has matched it.

    Without escapes, the match already shows that IRIs allow every character, so only the scheme is left to check. An
    escape can stand for any character, so then the unescaped value is checked.
    """
    if "\\" not in value and IRI_SCHEME.match(value):
        return IRI.trusted(value)
    return IRI(_unescape(value))


def parse_tsv_term(text: str) -> Term | None:
    """Parse one cell of a SPARQL TSV result: an RDF term in Turtle syntax, or empty for an unbound variable.

    Raises:
        RDFSyntaxError: The cell isn't a term.
    """
    if not text:
        return None
    match text[0]:
        case "<":
            if match := _IRI_TERM.fullmatch(text):
                return _iri(match["iri"])
        case "_":
            if match := _BLANK_NODE_TERM.fullmatch(text):
                return BlankNode.trusted(match["label"])  # matched by BlankNode's own pattern
        case '"':
            if match := _LITERAL_TERM.fullmatch(text):
                return _literal(match)
        case _:
            for datatype, pattern in _ABBREVIATED.items():
                if pattern.fullmatch(text):
                    return Literal(text, datatype)
    raise RDFSyntaxError(f"not an RDF term: {text[:200]!r}")


def parse_tsv_header(line: str) -> tuple[str, ...]:
    """Parse the header line of a SPARQL TSV result into its variable names, without the '?'.

    Raises:
        RDFSyntaxError: The line isn't a list of variables.
    """
    if not line:  # a query with no variables
        return ()
    variables = []
    for cell in line.split("\t"):
        match = _VARIABLE.fullmatch(cell)
        if match is None:
            raise RDFSyntaxError(f"not a SPARQL TSV header: {line[:200]!r}")
        variables.append(match.group(1))
    return tuple(variables)


def parse_tsv_row(line: str, width: int) -> tuple[Term | None, ...]:
    """Parse a row of a SPARQL TSV result, which must have `width` cells.

    Raises:
        RDFSyntaxError: The row has the wrong number of cells, or a cell isn't a term.
    """
    cells = line.split("\t") if line or width else []  # a query with no variables has empty rows
    if len(cells) != width:
        raise RDFSyntaxError(f"expected {width} cells, got {len(cells)}: {line[:200]!r}")
    return tuple(map(parse_tsv_term, cells))


def _triple_match(line: str) -> re.Match[str]:
    """Return a line's match as an N-Triples triple (`_NT_TRIPLE`).

    Raises:
        RDFSyntaxError: The line isn't a triple.
    """
    match = _NT_TRIPLE.fullmatch(line)
    if match is None:
        raise RDFSyntaxError(f"not an N-Triples triple: {line[:200]!r}")
    return match


def _ntriples_triple(line: str) -> tuple[list[IRI], re.Match[str]]:
    """Return a triple's subject, predicate and object IRIs, unescaped and checked, and the line's match.

    Raises:
        RDFSyntaxError: The line isn't a triple, or an IRI isn't valid.
    """
    match = _triple_match(line)
    iris = match.group("subject_iri", "predicate_iri", "object_iri")
    return [_iri(value) for value in iris if value is not None], match


def check_ntriples_triple(line: str) -> None:
    """Check that a line is one N-Triples triple, whose terms' values are valid as the term classes check them.

    Jena writes N-Triples one triple per line, without comments or blank lines, so anything else is rejected: notably
    the text Fuseki appends to a result that fails partway, which can start with '#' (S-6).

    Raises:
        RDFSyntaxError: The line isn't a triple, or a term's value isn't valid (e.g. a relative IRI).
    """
    _, match = _ntriples_triple(line)
    if match["object_value"] is not None:
        _literal(match, "object_")


def ntriples_terms(line: str) -> tuple[str, str, str]:
    """Return an N-Triples triple's subject, predicate and object, each in N-Triples syntax as the line writes it.

    The terms' syntax is checked, as `check_ntriples_triple` checks it, but not their values, which aren't unescaped.

    Raises:
        RDFSyntaxError: The line isn't a triple.
    """
    subject, predicate, object_ = _triple_match(line).group("subject", "predicate", "object")
    return subject, predicate, object_


def ntriples_term(term: IRI | Literal) -> str:
    r"""Return an IRI or a literal in N-Triples syntax.

    Examples:
        >>> ntriples_term(Literal('say "hi"\n', RDF_LANG_STRING, "en"))
        '"say \\"hi\\"\\n"@en'
        >>> ntriples_term(Literal("1", f"{XSD}integer"))
        '"1"^^<http://www.w3.org/2001/XMLSchema#integer>'
    """
    if isinstance(term, IRI):
        return f"<{term}>"
    # JSON escapes '"', '\\' and control characters, line breaks among them, as N-Triples may.
    text = json.dumps(term.value, ensure_ascii=False)
    if term.language is None:
        return f"{text}^^<{term.datatype}>"
    return f"{text}@{term.language}" + ("" if term.direction is None else f"--{term.direction}")


def ntriples_iris(ntriples: bytes) -> set[IRI]:
    """Return the IRIs that N-Triples name as a subject, predicate or object (not as a datatype), unescaped.

    Raises:
        RDFSyntaxError: The N-Triples aren't UTF-8, a line isn't a triple, or an IRI isn't valid
            (`check_ntriples_triple`).
    """
    try:
        text = ntriples.decode()
    except UnicodeDecodeError as error:
        raise RDFSyntaxError(f"N-Triples that aren't UTF-8: {error}") from error
    found: set[IRI] = set()
    for line in text.splitlines():
        if line:
            found.update(_ntriples_triple(line)[0])
    return found


def invalid_iris(line: str) -> list[str]:
    """Return the IRIs of an N-Triples triple, as Jena writes it, that `IRI` refuses, unescaped, in order.

    Jena's N-Triples writer escapes most characters that IRIs don't allow, but writes U+0014 to U+001F as they are, so
    the line is matched allowing those in IRIs, and then each IRI is checked. A datatype IRI is checked too.

    Raises:
        RDFSyntaxError: The line isn't a triple.
    """
    match = _NT_WRITTEN_TRIPLE.fullmatch(line)
    if match is None:
        raise RDFSyntaxError(f"not an N-Triples triple: {line[:200]!r}")
    return _refused(match)


def invalid_iris_at_start(start: str) -> list[str] | None:
    """Return the IRIs of the subject and predicate at an N-Triples line's start that `IRI` refuses (`invalid_iris`).

    For a line too long to hold: None if `start` doesn't hold both whole, as an IRI is longer than it.

    Raises:
        RDFSyntaxError: `start` isn't a triple's start, nor one cut off within an IRI.
    """
    if match := _NT_WRITTEN_HEAD.match(start):
        return _refused(match)
    if _NT_WRITTEN_CUT_HEAD.fullmatch(start):
        return None
    raise RDFSyntaxError(f"not an N-Triples triple's start: {start[:200]!r}")


def invalid_iris_at_end(end: str) -> list[str] | None:
    """Return the IRI at an N-Triples line's end, its object or its literal's datatype, if `IRI` refuses it.

    For a line too long to hold: empty if the line ends in no IRI (a blank node, or a literal without a datatype); None
    if it does but `end` doesn't hold it whole.

    Raises:
        RDFSyntaxError: `end` ends in `>`, but neither in an IRI nor in one cut off, e.g. in an RDF 1.2 triple term.
    """
    if not end.rstrip(" \t").removesuffix(".").rstrip(" \t").endswith(">"):
        return []
    if match := _NT_WRITTEN_TAIL.search(end):
        return _refused(match)
    if _NT_WRITTEN_CUT_TAIL.fullmatch(end):
        return None
    raise RDFSyntaxError(f"not an N-Triples triple's end: {end[-200:]!r}")


def _refused(match: re.Match[str]) -> list[str]:
    """Return the IRIs of a triple's match, or part of one, that `IRI` refuses, unescaped."""
    refused = []
    for name, value in match.groupdict().items():
        if name not in _NT_TRIPLE_IRIS or value is None:
            continue
        try:
            unescaped = _unescape(value)
        except RDFSyntaxError:  # an escape that stands for no character
            refused.append(value)
            continue
        if not _IRI_VALUE.fullmatch(unescaped):
            refused.append(unescaped)
    return refused

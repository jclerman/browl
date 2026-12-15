"""OWL 2 axioms and expressions as a typed tree, rendered in Manchester syntax with full IRIs (DESIGN.md §2.8).

Node types follow the OWL 2 structural specification's names (`SubClassOf`, `ObjectSomeValuesFrom`, …), and an
axiom's fields name its roles (`SubClassOf.sub`, `ClassAssertion.individual`). Each node is a frozen Pydantic model with
a `type` field that discriminates the unions of nodes (`ClassExpression`, `AnyAxiom`, …), so nodes round-trip through
JSON (U-42), those `browl.axioms` makes at least, which nest at most `browl.nesting.MAX_DEPTH` deep. A field holding
axioms is typed `AnyAxiom`: Pydantic serializes by the declared type, so `Axiom` would drop the subclass's fields.

A node renders in Manchester syntax as a stream of typed tokens (`Node.manchester_tokens`): keywords, IRIs, literals
and punctuation. An axiom's Manchester text (`Axiom.manchester`) is those tokens joined; templates render the same
tokens as HTML, so neither parses text, and links, literals and keywords come from the tree. A concrete node class
declares its fields and its keyword or Manchester layout; the base classes do the rendering, the parentheses and the
walks over fields. The tree itself follows OWL 2's structure, not any syntax; only the `manchester` names render.

The text matches the OWLAPI's Manchester renderer (OWLAPI 4, the one Protégé uses), parentheses included, but for
the differences by design that DESIGN.md §2.8 lists and `tests/test_axioms.py` checks.

Example:
    >>> heart = Entity(kind=EntityKind.CLASS, iri="http://example.org/Heart")
    >>> part_of = Entity(kind=EntityKind.OBJECT_PROPERTY, iri="http://example.org/partOf")
    >>> body = Entity(kind=EntityKind.CLASS, iri="http://example.org/Body")
    >>> axiom = SubClassOf(sub=heart, super=ObjectSomeValuesFrom(property=part_of, filler=body))
    >>> axiom.manchester
    '<http://example.org/Heart> SubClassOf <http://example.org/partOf> some <http://example.org/Body>'
    >>> [(token.kind.value, token.text) for token in axiom.manchester_tokens()][1:3]
    [('keyword', 'SubClassOf'), ('iri', '<http://example.org/partOf>')]
    >>> axiom.iris()
    ('http://example.org/Heart', 'http://example.org/partOf', 'http://example.org/Body')
"""

from __future__ import annotations

import functools
import typing
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Annotated, Any, ClassVar, TypeGuard, override

from pydantic import BaseModel, ConfigDict, Field, GetCoreSchemaHandler, NonNegativeInt, computed_field, model_validator
from pydantic_core import CoreSchema

from browl.documented import Documented
from browl.names import BUILTIN_PREFIXES
from browl.rdf import IRI, RDF, RDF_PLAIN_LITERAL, XSD, XSD_LEXICAL_FORMS, XSD_STRING

STANDARD_PREFIXES = {BUILTIN_PREFIXES[prefix]: prefix for prefix in ("xsd", "rdf", "rdfs", "owl")}
"""The standard vocabularies' namespaces, and the prefix each IRI in them is shown with."""

_LOCAL_NAME_START = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_LOCAL_NAME_CHARS = _LOCAL_NAME_START | frozenset("0123456789-")
_CONTAINERS = frozenset({"list", "tuple", "set", "frozenset", "dict"})  # pydantic-core's schemas that take fail_fast


def prefixed_name(iri: str) -> str | None:
    """Return an IRI's prefixed name if it's in a standard vocabulary (`STANDARD_PREFIXES`), else None."""
    for namespace, prefix in STANDARD_PREFIXES.items():
        local = iri.removeprefix(namespace)
        if local != iri and local[:1] in _LOCAL_NAME_START and _LOCAL_NAME_CHARS.issuperset(local):
            return f"{prefix}:{local}"
    return None


class TokenKind(StrEnum):
    """What a token is.

    `KEYWORD` is an axiom's keyword (`SubClassOf`), `CONSTRUCTOR` an expression's (`some`, `and`, `o`); `TEXT` a
    number or a facet; `FUNCTIONAL` an axiom in functional syntax (`OtherAxiom`).
    """

    KEYWORD = "keyword"
    CONSTRUCTOR = "constructor"
    IRI = "iri"
    LITERAL = "literal"
    BLANK_NODE = "blank_node"
    PUNCTUATION = "punctuation"
    TEXT = "text"
    FUNCTIONAL = "functional"


@dataclass(frozen=True, slots=True)
class Token:
    """A piece of Manchester syntax.

    Attributes:
        kind: What it is.
        text: Its text: a keyword with its colon if it has one (`SubPropertyOf:`), an IRI in angle brackets, a literal
            with its quotes and language tag; a number, such as a cardinality, or a facet (`>=`), is `TEXT`.
        iri: An `IRI` token's IRI, else None.
        space: Whether a space comes before it.
    """

    kind: TokenKind
    text: str
    iri: IRI | None = None
    space: bool = False


def _keyword(text: str) -> Token:
    return Token(TokenKind.KEYWORD, text)


def _constructor(text: str) -> Token:
    return Token(TokenKind.CONSTRUCTOR, text)


def _punctuation(text: str) -> Token:
    return Token(TokenKind.PUNCTUATION, text)


def _iri_token(iri: IRI) -> Token:
    return Token(TokenKind.IRI, f"<{iri}>", iri)


_OPEN, _CLOSE, _COMMA = _punctuation("("), _punctuation(")"), _punctuation(",")
_NO_SPACE_AFTER = frozenset({"(", "{", "[", "^^"})
_NO_SPACE_BEFORE = frozenset({")", "}", "]", ",", "[", "^^"})


def _manchester_spaced(tokens: Iterable[Token]) -> list[Token]:
    """Return tokens with their spacing: one space between tokens, but none inside brackets or before a comma."""
    result: list[Token] = []
    for token in tokens:
        previous = result[-1] if result else None
        space = not (
            previous is None
            or (previous.kind == TokenKind.PUNCTUATION and previous.text in _NO_SPACE_AFTER)
            or (token.kind == TokenKind.PUNCTUATION and token.text in _NO_SPACE_BEFORE)
        )
        result.append(replace(token, space=space) if space != token.space else token)
    return result


def manchester_list(nodes: Iterable[Node], chain: bool = False, spaced: bool = False) -> tuple[Token, ...]:
    """Return nodes in Manchester syntax, as tokens with their spacing, separated as an axiom's operands are.

    Args:
        nodes: The nodes, each written as an axiom's operand is: without parentheses.
        chain: Whether they're a property chain, separated by `o`; else they're separated by commas.
        spaced: Whether they're separated by spaces only, as a property and its value are (`p v`).
    """
    separator = _constructor("o") if chain else _COMMA
    tokens: list[Token] = []
    for index, node in enumerate(nodes):
        if index and not spaced:
            tokens.append(separator)
        tokens.extend(node.unspaced_manchester_tokens())
    return tuple(_manchester_spaced(tokens))


def manchester_text(tokens: Iterable[Token]) -> str:
    """Return spaced tokens (`Node.manchester_tokens`) as Manchester text."""
    return "".join(f" {token.text}" if token.space else token.text for token in tokens)


@dataclass(frozen=True, slots=True)
class Line:
    """A line of an axiom broken across lines by its structure (`manchester_lines`, DESIGN.md §2.8).

    Attributes:
        depth: How many steps it's indented.
        tokens: Its tokens, with their spacing; none before the first.
    """

    depth: int
    tokens: tuple[Token, ...]


@dataclass(frozen=True, slots=True)
class _Bracketed:
    """Tokens in brackets: `(…)`, `{…}` or `[…]`; `close` is None if the tokens end before it."""

    open: Token
    items: tuple[Token | _Bracketed, ...]
    close: Token | None

    def tokens(self) -> Iterator[Token]:
        yield self.open
        yield from _flat(self.items)
        if self.close is not None:
            yield self.close


type _Item = Token | _Bracketed

_BRACKETS = {"(": ")", "{": "}", "[": "]"}
"""Each opening bracket, and the one that closes it."""
_LEADING_OPERATORS = frozenset({"and", "or", "o"})
"""The constructors a broken run of operands puts first on their lines."""


def _bracketed(tokens: Sequence[Token]) -> tuple[_Item, ...]:
    """Return tokens with each bracketed run of them grouped, as a tree."""
    root: list[_Item] = []
    stack: list[tuple[Token, list[_Item]]] = []
    for token in tokens:
        items = stack[-1][1] if stack else root
        if token.kind == TokenKind.PUNCTUATION and token.text in _BRACKETS:
            stack.append((token, []))
        elif stack and token.kind == TokenKind.PUNCTUATION and token.text == _BRACKETS[stack[-1][0].text]:
            opened, inside = stack.pop()
            (stack[-1][1] if stack else root).append(_Bracketed(opened, tuple(inside), token))
        else:
            items.append(token)
    while stack:
        opened, inside = stack.pop()
        (stack[-1][1] if stack else root).append(_Bracketed(opened, tuple(inside), None))
    return tuple(root)


def _flat(items: Iterable[_Item]) -> Iterator[Token]:
    for item in items:
        if isinstance(item, Token):
            yield item
        else:
            yield from item.tokens()


def _parentheses(items: Iterable[_Item]) -> int:
    """Return how many sets of parentheses the items hold, but those around one token (`inverse (p)`, `not (A)`)."""
    count = 0
    for item in items:
        if isinstance(item, _Bracketed):
            count += (item.open.text == "(" and len(item.items) > 1) + _parentheses(item.items)
    return count


@dataclass(slots=True)
class _OpenLine:
    depth: int
    tokens: list[Token]


def _split(items: Sequence[_Item], test: typing.Callable[[Token], bool], *, before: bool) -> list[list[_Item]]:
    """Return the items split before (or after) each token that passes the test."""
    pieces: list[list[_Item]] = [[]]
    for item in items:
        hit = isinstance(item, Token) and test(item)
        if hit and before and pieces[-1]:
            pieces.append([])
        pieces[-1].append(item)
        if hit and not before:
            pieces.append([])
    return [piece for piece in pieces if piece]


def _is_keyword(item: _Item) -> TypeGuard[Token]:
    return isinstance(item, Token) and item.kind == TokenKind.KEYWORD


_SPLITS: tuple[tuple[typing.Callable[[Token], bool], bool], ...] = (
    (lambda token: token.kind == TokenKind.PUNCTUATION and token.text == ",", False),
    (lambda token: token.kind == TokenKind.CONSTRUCTOR and token.text in _LEADING_OPERATORS, True),
)
"""Where a run of operands that needs breaking breaks, the first that splits it winning: each test, and whether the
break comes before the token that passes it."""


def _broken(items: Sequence[_Item], depth: int) -> list[_OpenLine]:
    """Return the items, all at one level of parentheses, as lines, broken if they hold more than one set."""
    if _parentheses(items) <= 1:
        return [_OpenLine(depth, list(_flat(items)))]
    pieces = _split(items, _is_keyword, before=True)
    if len(pieces) > 1 or _is_keyword(items[0]):
        return _broken_axiom(pieces, depth)
    for test, before in _SPLITS:
        pieces = _split(items, test, before=before)
        if len(pieces) > 1:
            return [line for piece in pieces for line in _broken(piece, depth)]
    # A restriction, complement or the like: only parentheses that need breaking break.
    lines = [_OpenLine(depth, [])]
    for item in items:
        if isinstance(item, Token) or item.open.text != "(" or _parentheses((item,)) <= 1:
            lines[-1].tokens.extend(_flat((item,)))
            continue
        lines[-1].tokens.append(item.open)
        lines.extend(_broken(item.items, depth + 1))
        if item.close is not None:
            lines[-1].tokens.append(item.close)
    return lines


def _broken_axiom(pieces: Sequence[Sequence[_Item]], depth: int) -> list[_OpenLine]:
    """Return an axiom, split before its keywords, as lines."""
    lines: list[_OpenLine] = []
    one_line = False
    for piece in pieces:
        if not _is_keyword(piece[0]):
            piece_lines = _broken(piece, depth)
            lines.extend(piece_lines)
            one_line = len(piece_lines) == 1
            continue
        keyword, rest = piece[0], piece[1:]
        if _parentheses(rest) <= 1:
            lines.append(_OpenLine(depth, list(_flat(piece))))
            one_line = True
            continue
        if one_line:
            lines[-1].tokens.append(keyword)
        else:
            lines.append(_OpenLine(depth, [keyword]))
        lines.extend(_broken(rest, depth + 1))
        one_line = False
    return lines


def manchester_lines(tokens: Sequence[Token]) -> tuple[Line, ...]:
    """Return spaced tokens as lines: one if they hold at most one set of parentheses, else broken by their structure.

    The rules are in DESIGN.md §2.8, Axiom layout.

    Example:
        >>> a, b, c = (Entity(kind=EntityKind.CLASS, iri=f"urn:{name}") for name in "ABC")
        >>> p = Entity(kind=EntityKind.OBJECT_PROPERTY, iri="urn:p")
        >>> expression = ObjectSomeValuesFrom(
        ...     property=p, filler=ObjectIntersectionOf(operands=(a, ObjectSomeValuesFrom(property=p, filler=b), c))
        ... )
        >>> [(line.depth, manchester_text(line.tokens)) for line in manchester_lines(
        ...     ObjectUnionOf(operands=(expression, c)).manchester_tokens()
        ... )]
        [(0, '('), (1, '<urn:p> some ('), (2, '<urn:A> and (<urn:p> some <urn:B>) and <urn:C>))'), (0, 'or <urn:C>')]
    """
    items = _bracketed(tokens)
    if _parentheses(items) <= 1:
        return (Line(0, tuple(tokens)),)
    return tuple(
        Line(line.depth, (replace(line.tokens[0], space=False), *line.tokens[1:])) for line in _broken(items, 0)
    )


@dataclass(frozen=True, slots=True)
class SubjectSplit:
    """An axiom's Manchester tokens split after its subject and its keyword (`Axiom.subject_split`).

    Attributes:
        subject: The subject, an IRI token.
        keyword: The keyword after it (`SubClassOf`), or an assertion's property, with its spacing.
        rest: The rest of the axiom, with its spacing; no space before its first token.
    """

    subject: Token
    keyword: tuple[Token, ...]
    rest: tuple[Token, ...]


@dataclass(frozen=True, slots=True)
class Slot:
    """A field in a node's Manchester layout (`Node.manchester_layout`).

    Attributes:
        name: The field's name.
        separator: The token between the items of a field that holds several.
        nested: Whether an item gets parentheses unless it's an entity, as the OWLAPI gives them.
    """

    name: str
    separator: Token | None = None
    nested: bool = False


type LayoutItem = Token | Slot | Node


class NodeType(StrEnum):
    """A node's type: its class's name, but for `IRIReference`'s; it tells the unions' members apart."""

    ENTITY = "Entity"
    IRI = "IRI"
    ANONYMOUS_INDIVIDUAL = "AnonymousIndividual"
    LITERAL = "Literal"
    OBJECT_INVERSE_OF = "ObjectInverseOf"
    OBJECT_INTERSECTION_OF = "ObjectIntersectionOf"
    OBJECT_UNION_OF = "ObjectUnionOf"
    DATA_INTERSECTION_OF = "DataIntersectionOf"
    DATA_UNION_OF = "DataUnionOf"
    OBJECT_COMPLEMENT_OF = "ObjectComplementOf"
    DATA_COMPLEMENT_OF = "DataComplementOf"
    OBJECT_ONE_OF = "ObjectOneOf"
    DATA_ONE_OF = "DataOneOf"
    OBJECT_SOME_VALUES_FROM = "ObjectSomeValuesFrom"
    OBJECT_ALL_VALUES_FROM = "ObjectAllValuesFrom"
    OBJECT_HAS_VALUE = "ObjectHasValue"
    DATA_SOME_VALUES_FROM = "DataSomeValuesFrom"
    DATA_ALL_VALUES_FROM = "DataAllValuesFrom"
    DATA_HAS_VALUE = "DataHasValue"
    OBJECT_HAS_SELF = "ObjectHasSelf"
    OBJECT_MIN_CARDINALITY = "ObjectMinCardinality"
    OBJECT_MAX_CARDINALITY = "ObjectMaxCardinality"
    OBJECT_EXACT_CARDINALITY = "ObjectExactCardinality"
    DATA_MIN_CARDINALITY = "DataMinCardinality"
    DATA_MAX_CARDINALITY = "DataMaxCardinality"
    DATA_EXACT_CARDINALITY = "DataExactCardinality"
    FACET_RESTRICTION = "FacetRestriction"
    DATATYPE_RESTRICTION = "DatatypeRestriction"
    SUB_CLASS_OF = "SubClassOf"
    EQUIVALENT_CLASSES = "EquivalentClasses"
    DISJOINT_CLASSES = "DisjointClasses"
    DISJOINT_UNION = "DisjointUnion"
    HAS_KEY = "HasKey"
    SUB_OBJECT_PROPERTY_OF = "SubObjectPropertyOf"
    SUB_DATA_PROPERTY_OF = "SubDataPropertyOf"
    SUB_ANNOTATION_PROPERTY_OF = "SubAnnotationPropertyOf"
    SUB_PROPERTY_CHAIN_OF = "SubPropertyChainOf"
    EQUIVALENT_OBJECT_PROPERTIES = "EquivalentObjectProperties"
    EQUIVALENT_DATA_PROPERTIES = "EquivalentDataProperties"
    DISJOINT_OBJECT_PROPERTIES = "DisjointObjectProperties"
    DISJOINT_DATA_PROPERTIES = "DisjointDataProperties"
    INVERSE_OBJECT_PROPERTIES = "InverseObjectProperties"
    OBJECT_PROPERTY_DOMAIN = "ObjectPropertyDomain"
    OBJECT_PROPERTY_RANGE = "ObjectPropertyRange"
    DATA_PROPERTY_DOMAIN = "DataPropertyDomain"
    DATA_PROPERTY_RANGE = "DataPropertyRange"
    ANNOTATION_PROPERTY_DOMAIN = "AnnotationPropertyDomain"
    ANNOTATION_PROPERTY_RANGE = "AnnotationPropertyRange"
    FUNCTIONAL_OBJECT_PROPERTY = "FunctionalObjectProperty"
    INVERSE_FUNCTIONAL_OBJECT_PROPERTY = "InverseFunctionalObjectProperty"
    REFLEXIVE_OBJECT_PROPERTY = "ReflexiveObjectProperty"
    IRREFLEXIVE_OBJECT_PROPERTY = "IrreflexiveObjectProperty"
    SYMMETRIC_OBJECT_PROPERTY = "SymmetricObjectProperty"
    ASYMMETRIC_OBJECT_PROPERTY = "AsymmetricObjectProperty"
    TRANSITIVE_OBJECT_PROPERTY = "TransitiveObjectProperty"
    FUNCTIONAL_DATA_PROPERTY = "FunctionalDataProperty"
    DATATYPE_DEFINITION = "DatatypeDefinition"
    CLASS_ASSERTION = "ClassAssertion"
    OBJECT_PROPERTY_ASSERTION = "ObjectPropertyAssertion"
    NEGATIVE_OBJECT_PROPERTY_ASSERTION = "NegativeObjectPropertyAssertion"
    DATA_PROPERTY_ASSERTION = "DataPropertyAssertion"
    NEGATIVE_DATA_PROPERTY_ASSERTION = "NegativeDataPropertyAssertion"
    SAME_INDIVIDUAL = "SameIndividual"
    DIFFERENT_INDIVIDUALS = "DifferentIndividuals"
    ANNOTATION_ASSERTION = "AnnotationAssertion"
    ANNOTATION = "Annotation"
    OTHER_AXIOM = "OtherAxiom"


def _is_concrete(node_type: type[Node]) -> bool:
    """Return whether a node class is concrete: it has its own `NodeType`, as its `type` field's default."""
    return isinstance(node_type.model_fields["type"].default, NodeType)


class FirstErrorOnly:
    """A mixin for a Pydantic model whose validation stops at the first error in each of its lists, tuples and dicts.

    Pydantic otherwise reports every item that isn't valid, at a few hundred bytes each: a 10 MB reply from a render
    worker (`browl.render`) that isn't valid took 1.9 GB to validate. Mixed in before `BaseModel`, so its hook is the
    one Pydantic calls; each model needs it itself, as Pydantic reuses a nested model's own validator.
    """

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        """Return the model's core schema, as Pydantic builds it, with `fail_fast` on its containers."""
        return _fail_fast(handler(source))


def _fail_fast(schema: Any) -> Any:
    """Set `fail_fast` on every container in a core schema, in place, and return it."""
    if isinstance(schema, dict):
        if isinstance(kind := schema.get("type"), str) and kind in _CONTAINERS:  # else a field named "type"
            schema["fail_fast"] = True
        for value in schema.values():
            _fail_fast(value)
    elif isinstance(schema, list):
        for value in schema:
            _fail_fast(value)
    return schema


class Node(Documented, FirstErrorOnly, BaseModel):
    """A node of the tree: an axiom, an expression, an entity or a literal.

    A node renders as Manchester syntax tokens (`manchester_tokens`), built from its Manchester layout: a sequence of
    items, each one of these:

    - a `Token`, written as it is: a keyword such as `SubClassOf`, or punctuation such as `(`;
    - a `Slot`, which names one of the node's fields: the field's value is rendered in turn (a node by its own layout,
      a number as text), with the slot's separator between the items of a tuple, and in parentheses if the slot is
      nested and the item isn't an entity;
    - a `Node`, rendered as it is, for a layout built per node (`_Nary`, `HasKey`).

    A class whose layout is the same for every node sets `manchester_layout`, or has it built once, when the class is
    made, from class variables such as its keyword (`_class_manchester_layout`); one whose layout depends on its values
    overrides `_manchester_layout` instead. Leaves (`Entity`, `Literal`, …) have no layout: they override
    `unspaced_manchester_tokens`.

    Only a concrete node class, one with its own `NodeType`, can be instantiated or validated; `Node`, `Axiom` and the
    intermediate bases (`_Boolean`, `_Nary`, …) raise `TypeError`, as an abstract class does.

    Attributes:
        manchester_layout: The class's Manchester layout (above), when all its nodes share one; else
            `_manchester_layout` builds it.
        type: The node's type, which tells the kinds of node apart: OWL 2's name for it, where it has one, as in
            `SubClassOf`.
    """

    model_config = ConfigDict(frozen=True, validate_by_name=True, validate_by_alias=True, serialize_by_alias=True)

    manchester_layout: ClassVar[tuple[LayoutItem, ...]] = ()
    _concrete: ClassVar[bool] = False

    type: NodeType

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """Note whether a new class is concrete, and if it is, build its layout (`_class_manchester_layout`)."""
        super().__pydantic_init_subclass__(**kwargs)
        cls._concrete = _is_concrete(cls)
        if cls._concrete:
            cls.manchester_layout = cls._class_manchester_layout()

    @classmethod
    def _class_manchester_layout(cls) -> tuple[LayoutItem, ...]:
        return cls.manchester_layout

    @model_validator(mode="before")
    @classmethod
    def _concrete_only(cls, data: Any) -> Any:
        """Refuse to make a node of a base class; runs for construction and validation, not `model_construct`."""
        if not cls._concrete:
            raise TypeError(f"{cls.__name__} is a base class; make a node of one of its subclasses")
        return data

    def _manchester_layout(self) -> Sequence[LayoutItem]:
        return self.manchester_layout

    def unspaced_manchester_tokens(self) -> Iterator[Token]:
        """Yield the node's Manchester tokens, without spacing; a node calls this on the nodes in its fields."""
        for item in self._manchester_layout():
            yield from self._item_tokens(item)

    def _item_tokens(self, item: LayoutItem) -> Iterator[Token]:
        """Yield the unspaced Manchester tokens of an item of the node's layout."""
        if isinstance(item, Token):
            yield item
        elif isinstance(item, Node):
            yield from item.unspaced_manchester_tokens()
        else:
            value = getattr(self, item.name)
            for index, each in enumerate(value if isinstance(value, tuple) else (value,)):
                if index and item.separator is not None:
                    yield item.separator
                yield from _child_manchester_tokens(each, item.nested)

    def _item_value(self, item: LayoutItem) -> Any:
        """Return what an item of the node's layout holds: a node, or a slot's field's value; None for a token."""
        if isinstance(item, Token):
            return None
        return item if isinstance(item, Node) else getattr(self, item.name)

    def _replaced(self, **changes: Any) -> typing.Self:
        """Return a copy of the node with some fields changed, rendered afresh (`model_copy` keeps cached tokens)."""
        return type(self)(**{name: getattr(self, name) for name in type(self).model_fields} | changes)

    def manchester_tokens(self) -> tuple[Token, ...]:
        """Return the node in Manchester syntax, as tokens with their spacing."""
        return self._manchester_tokens

    @functools.cached_property
    def _manchester_tokens(self) -> tuple[Token, ...]:
        """The tokens, made once per node, as a page sorts axioms by their text and then renders them."""
        return tuple(_manchester_spaced(self.unspaced_manchester_tokens()))

    def iri_mentions(self) -> Iterator[str]:
        """Yield each IRI the node mentions, repeats included, in its fields' order; `iris` drops the repeats."""
        for name in type(self).model_fields:
            value = getattr(self, name)
            for each in value if isinstance(value, tuple) else (value,):
                if isinstance(each, Node):
                    yield from each.iri_mentions()

    def iris(self) -> tuple[str, ...]:
        """Return the IRIs the node mentions, each once, in its fields' order: entities' and literals' datatypes."""
        return tuple(dict.fromkeys(self.iri_mentions()))


def _child_manchester_tokens(value: Node | int, nested: bool) -> Iterator[Token]:
    if isinstance(value, int):
        yield Token(TokenKind.TEXT, str(value))
        return
    wrap = nested and not isinstance(value, Entity)
    if wrap:
        yield _OPEN
    yield from value.unspaced_manchester_tokens()
    if wrap:
        yield _CLOSE


# Leaves.


class EntityKind(StrEnum):
    """An entity's kind, by its OWL 2 name."""

    CLASS = "Class"
    DATATYPE = "Datatype"
    OBJECT_PROPERTY = "ObjectProperty"
    DATA_PROPERTY = "DataProperty"
    ANNOTATION_PROPERTY = "AnnotationProperty"
    NAMED_INDIVIDUAL = "NamedIndividual"


class _Named(Node):
    """A node that is an IRI, written as `<…>`.

    Attributes:
        iri: The IRI.
    """

    iri: IRI

    @override
    def unspaced_manchester_tokens(self) -> Iterator[Token]:
        yield _iri_token(self.iri)

    @override
    def iri_mentions(self) -> Iterator[str]:
        yield self.iri


def _is_named(node: object, iri: str) -> TypeGuard[_Named]:
    """Return whether a node is the IRI itself, not an expression that mentions it."""
    return isinstance(node, _Named) and node.iri == iri


class Entity(_Named):
    """A named entity: a class, datatype, property or named individual.

    Attributes:
        kind: Its kind.
        iri: Its IRI.
    """

    type: typing.Literal[NodeType.ENTITY] = NodeType.ENTITY
    kind: EntityKind


class IRIReference(_Named):
    """An IRI that isn't an entity: an annotation property's domain or range, or an annotation's subject or value.

    Attributes:
        iri: The IRI.
    """

    type: typing.Literal[NodeType.IRI] = NodeType.IRI


class AnonymousIndividual(Node):
    """An anonymous individual (a blank node).

    Attributes:
        id: Its node ID, as the OWLAPI writes it (`_:genid1`).
    """

    type: typing.Literal[NodeType.ANONYMOUS_INDIVIDUAL] = NodeType.ANONYMOUS_INDIVIDUAL
    id: str

    @override
    def unspaced_manchester_tokens(self) -> Iterator[Token]:
        yield Token(TokenKind.BLANK_NODE, self.id)


_PLAIN = frozenset({XSD_STRING, RDF_PLAIN_LITERAL})
"""Datatypes whose literals are written quoted, without a datatype."""
_FLOAT = f"{XSD}float"


class Literal(Node):
    r"""A literal.

    Examples:
        >>> manchester_text(Literal(lexical="42", datatype=f"{XSD}integer").manchester_tokens())
        '42'
        >>> ill_typed = Literal(lexical="forty-two", datatype=f"{XSD}integer")
        >>> manchester_text(ill_typed.manchester_tokens())
        '"forty-two"^^<http://www.w3.org/2001/XMLSchema#integer>'
        >>> tagged = Literal(lexical='say "cœur"', datatype=f"{RDF}langString", language="fr")
        >>> print(manchester_text(tagged.manchester_tokens()))
        "say \"cœur\""@fr

    Attributes:
        lexical: Its lexical form.
        datatype: Its datatype's IRI.
        language: Its language tag, if it has one.
    """

    type: typing.Literal[NodeType.LITERAL] = NodeType.LITERAL
    lexical: str
    datatype: IRI
    language: str | None = None

    @override
    def unspaced_manchester_tokens(self) -> Iterator[Token]:
        """Yield the literal as the OWLAPI writes it, but quoted whenever its lexical form isn't valid.

        The OWLAPI writes a number or boolean unquoted (`XSD_LEXICAL_FORMS`), else quotes it, with its language tag or
        datatype; it writes an ill-typed number unquoted too, which could pass for IRIs and keywords.
        """
        if self.language:
            yield Token(TokenKind.LITERAL, f"{self.quoted}@{self.language}")
            return
        pattern = XSD_LEXICAL_FORMS.get(self.datatype)
        if pattern is not None and pattern.fullmatch(self.lexical):
            yield Token(TokenKind.LITERAL, f"{self.lexical}f" if self.datatype == _FLOAT else self.lexical)
            return
        yield Token(TokenKind.LITERAL, self.quoted)
        if self.datatype not in _PLAIN:
            yield _punctuation("^^")
            yield _iri_token(self.datatype)

    @property
    def quoted(self) -> str:
        """Return the lexical form in quotes, with its quotes and backslashes escaped."""
        escaped = self.lexical.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    @override
    def iri_mentions(self) -> Iterator[str]:
        yield self.datatype


# Property expressions.


class ObjectInverseOf(Node):
    """The inverse of an object property.

    Attributes:
        property: The object property.
    """

    manchester_layout = (_constructor("inverse"), _OPEN, Slot("property"), _CLOSE)

    type: typing.Literal[NodeType.OBJECT_INVERSE_OF] = NodeType.OBJECT_INVERSE_OF
    property: Entity


# Class expressions and data ranges.


class _Boolean(Node):
    """An intersection or union: its operands joined by its keyword."""

    keyword: ClassVar[str]

    @classmethod
    def _class_manchester_layout(cls) -> tuple[LayoutItem, ...]:
        return (Slot("operands", _constructor(cls.keyword), nested=True),)


class _ObjectBoolean(_Boolean):
    """An intersection or union of class expressions.

    Attributes:
        operands: The class expressions.
    """

    operands: tuple[ClassExpression, ...]


class _DataBoolean(_Boolean):
    """A data range's intersection or union, which the OWLAPI writes in parentheses wherever it is.

    Attributes:
        operands: The data ranges.
    """

    operands: tuple[DataRange, ...]

    @classmethod
    def _class_manchester_layout(cls) -> tuple[LayoutItem, ...]:
        return _OPEN, Slot("operands", _constructor(cls.keyword)), _CLOSE


class ObjectIntersectionOf(_ObjectBoolean):
    """An intersection of class expressions (`and`).

    Example:
        >>> a, b = (Entity(kind=EntityKind.CLASS, iri=f"http://example.org/{name}") for name in "ab")
        >>> manchester_text(ObjectIntersectionOf(operands=(a, ObjectComplementOf(operand=b))).manchester_tokens())
        '<http://example.org/a> and (not (<http://example.org/b>))'

    Attributes:
        operands: The class expressions.
    """

    keyword = "and"

    type: typing.Literal[NodeType.OBJECT_INTERSECTION_OF] = NodeType.OBJECT_INTERSECTION_OF


class ObjectUnionOf(_ObjectBoolean):
    """A union of class expressions (`or`).

    Attributes:
        operands: The class expressions.
    """

    keyword = "or"

    type: typing.Literal[NodeType.OBJECT_UNION_OF] = NodeType.OBJECT_UNION_OF


class DataIntersectionOf(_DataBoolean):
    """An intersection of data ranges (`and`).

    Attributes:
        operands: The data ranges.
    """

    keyword = "and"

    type: typing.Literal[NodeType.DATA_INTERSECTION_OF] = NodeType.DATA_INTERSECTION_OF


class DataUnionOf(_DataBoolean):
    """A union of data ranges (`or`).

    Attributes:
        operands: The data ranges.
    """

    keyword = "or"

    type: typing.Literal[NodeType.DATA_UNION_OF] = NodeType.DATA_UNION_OF


class ObjectComplementOf(Node):
    """A class expression's complement (`not`), its operand in parentheses, as the OWLAPI writes it.

    Attributes:
        operand: The class expression.
    """

    manchester_layout = (_constructor("not"), _OPEN, Slot("operand"), _CLOSE)

    type: typing.Literal[NodeType.OBJECT_COMPLEMENT_OF] = NodeType.OBJECT_COMPLEMENT_OF
    operand: ClassExpression


class DataComplementOf(Node):
    """A data range's complement (`not`).

    Attributes:
        operand: The data range.
    """

    manchester_layout = (_constructor("not"), Slot("operand", nested=True))

    type: typing.Literal[NodeType.DATA_COMPLEMENT_OF] = NodeType.DATA_COMPLEMENT_OF
    operand: DataRange


class _OneOf(Node):
    """An enumeration: its items in braces, separated by commas."""

    manchester_layout = (_punctuation("{"), Slot("items", _COMMA), _punctuation("}"))


class ObjectOneOf(_OneOf):
    """An enumeration of individuals.

    Attributes:
        items: The individuals.
    """

    type: typing.Literal[NodeType.OBJECT_ONE_OF] = NodeType.OBJECT_ONE_OF
    items: tuple[Individual, ...]


class DataOneOf(_OneOf):
    """An enumeration of literals.

    Attributes:
        items: The literals.
    """

    type: typing.Literal[NodeType.DATA_ONE_OF] = NodeType.DATA_ONE_OF
    items: tuple[Literal, ...]


class _Restriction(Node):
    """A restriction on a property: the property, the keyword, and the filler, in parentheses if nested.

    Attributes:
        keyword: The keyword between the property and the filler.
        nested: Whether the filler gets parentheses unless it's an entity; the OWLAPI never gives a data range, an
            individual or a literal any here.
    """

    keyword: ClassVar[str]
    nested: ClassVar[bool] = True

    @classmethod
    def _class_manchester_layout(cls) -> tuple[LayoutItem, ...]:
        return Slot("property"), _constructor(cls.keyword), Slot("filler", nested=cls.nested)


class _ObjectRestriction(_Restriction):
    """An existential or universal restriction on an object property.

    Attributes:
        property: The object property expression.
        filler: The class expression.
    """

    property: ObjectPropertyExpression
    filler: ClassExpression


class _DataRestriction(_Restriction):
    """An existential or universal restriction on a data property.

    Attributes:
        property: The data property.
        filler: The data range.
    """

    nested = False

    property: Entity
    filler: DataRange


class ObjectSomeValuesFrom(_ObjectRestriction):
    """An existential restriction on an object property (`some`).

    Attributes:
        property: The object property expression.
        filler: The class expression.
    """

    keyword = "some"

    type: typing.Literal[NodeType.OBJECT_SOME_VALUES_FROM] = NodeType.OBJECT_SOME_VALUES_FROM


class ObjectAllValuesFrom(_ObjectRestriction):
    """A universal restriction on an object property (`only`).

    Attributes:
        property: The object property expression.
        filler: The class expression.
    """

    keyword = "only"

    type: typing.Literal[NodeType.OBJECT_ALL_VALUES_FROM] = NodeType.OBJECT_ALL_VALUES_FROM


class ObjectHasValue(_Restriction):
    """A value restriction on an object property (`value`).

    Attributes:
        property: The object property expression.
        filler: The individual.
    """

    keyword = "value"
    nested = False

    type: typing.Literal[NodeType.OBJECT_HAS_VALUE] = NodeType.OBJECT_HAS_VALUE
    property: ObjectPropertyExpression
    filler: Individual


class DataSomeValuesFrom(_DataRestriction):
    """An existential restriction on a data property (`some`).

    Attributes:
        property: The data property.
        filler: The data range.
    """

    keyword = "some"

    type: typing.Literal[NodeType.DATA_SOME_VALUES_FROM] = NodeType.DATA_SOME_VALUES_FROM


class DataAllValuesFrom(_DataRestriction):
    """A universal restriction on a data property (`only`).

    Attributes:
        property: The data property.
        filler: The data range.
    """

    keyword = "only"

    type: typing.Literal[NodeType.DATA_ALL_VALUES_FROM] = NodeType.DATA_ALL_VALUES_FROM


class DataHasValue(_Restriction):
    """A value restriction on a data property (`value`).

    Attributes:
        property: The data property.
        filler: The literal.
    """

    keyword = "value"
    nested = False

    type: typing.Literal[NodeType.DATA_HAS_VALUE] = NodeType.DATA_HAS_VALUE
    property: Entity
    filler: Literal


class ObjectHasSelf(Node):
    """A self-restriction on an object property (`Self`).

    Attributes:
        property: The object property expression.
    """

    manchester_layout = (Slot("property"), _constructor("Self"))

    type: typing.Literal[NodeType.OBJECT_HAS_SELF] = NodeType.OBJECT_HAS_SELF
    property: ObjectPropertyExpression


class _Cardinality(_Restriction):
    """A cardinality restriction: the property, the keyword, the number, and the filler, in parentheses if nested.

    The OWLAPI gives a restriction without a filler `owl:Thing`'s, or `rdfs:Literal`'s, so every one has a filler.
    """

    cardinality: NonNegativeInt

    @classmethod
    def _class_manchester_layout(cls) -> tuple[LayoutItem, ...]:
        return Slot("property"), _constructor(cls.keyword), Slot("cardinality"), Slot("filler", nested=cls.nested)


class _ObjectCardinality(_Cardinality):
    """A cardinality restriction on an object property.

    Attributes:
        property: The object property expression.
        filler: The class expression.
    """

    property: ObjectPropertyExpression
    filler: ClassExpression


class ObjectMinCardinality(_ObjectCardinality):
    """A minimum cardinality restriction on an object property (`min`).

    Attributes:
        property: The object property expression.
        cardinality: The number.
        filler: The class expression.
    """

    keyword = "min"

    type: typing.Literal[NodeType.OBJECT_MIN_CARDINALITY] = NodeType.OBJECT_MIN_CARDINALITY


class ObjectMaxCardinality(_ObjectCardinality):
    """A maximum cardinality restriction on an object property (`max`).

    Attributes:
        property: The object property expression.
        cardinality: The number.
        filler: The class expression.
    """

    keyword = "max"

    type: typing.Literal[NodeType.OBJECT_MAX_CARDINALITY] = NodeType.OBJECT_MAX_CARDINALITY


class ObjectExactCardinality(_ObjectCardinality):
    """An exact cardinality restriction on an object property (`exactly`).

    Attributes:
        property: The object property expression.
        cardinality: The number.
        filler: The class expression.
    """

    keyword = "exactly"

    type: typing.Literal[NodeType.OBJECT_EXACT_CARDINALITY] = NodeType.OBJECT_EXACT_CARDINALITY


class _DataCardinality(_Cardinality):
    """A cardinality restriction on a data property.

    Attributes:
        property: The data property.
        filler: The data range.
    """

    nested = False

    property: Entity
    filler: DataRange


class DataMinCardinality(_DataCardinality):
    """A minimum cardinality restriction on a data property (`min`).

    Attributes:
        property: The data property.
        cardinality: The number.
        filler: The data range.
    """

    keyword = "min"

    type: typing.Literal[NodeType.DATA_MIN_CARDINALITY] = NodeType.DATA_MIN_CARDINALITY


class DataMaxCardinality(_DataCardinality):
    """A maximum cardinality restriction on a data property (`max`).

    Attributes:
        property: The data property.
        cardinality: The number.
        filler: The data range.
    """

    keyword = "max"

    type: typing.Literal[NodeType.DATA_MAX_CARDINALITY] = NodeType.DATA_MAX_CARDINALITY


class DataExactCardinality(_DataCardinality):
    """An exact cardinality restriction on a data property (`exactly`).

    Attributes:
        property: The data property.
        cardinality: The number.
        filler: The data range.
    """

    keyword = "exactly"

    type: typing.Literal[NodeType.DATA_EXACT_CARDINALITY] = NodeType.DATA_EXACT_CARDINALITY


FACETS = {
    f"{XSD}length": "length",
    f"{XSD}minLength": "minLength",
    f"{XSD}maxLength": "maxLength",
    f"{XSD}pattern": "pattern",
    f"{XSD}minInclusive": ">=",
    f"{XSD}minExclusive": ">",
    f"{XSD}maxInclusive": "<=",
    f"{XSD}maxExclusive": "<",
    f"{XSD}totalDigits": "totalDigits",
    f"{XSD}fractionDigits": "fractionDigits",
    f"{RDF}langRange": "langRange",
}
"""Each facet's IRI, and its symbol in Manchester syntax; a test checks them against the OWLAPI's (`OWLFacet`)."""


class FacetRestriction(Node):
    """A constraining facet and its value, in a datatype restriction.

    Attributes:
        facet: The facet's IRI, such as `xsd:minInclusive`'s; Manchester syntax writes those OWL 2 names as
            symbols (`browl.owl.FACETS`).
        value: The value.
    """

    type: typing.Literal[NodeType.FACET_RESTRICTION] = NodeType.FACET_RESTRICTION
    facet: IRI
    value: Literal

    @override
    def unspaced_manchester_tokens(self) -> Iterator[Token]:
        symbol = FACETS.get(self.facet)
        yield Token(TokenKind.TEXT, symbol) if symbol else _iri_token(self.facet)
        yield from self.value.unspaced_manchester_tokens()

    @override
    def iri_mentions(self) -> Iterator[str]:
        if self.facet not in FACETS:
            yield self.facet
        yield from self.value.iri_mentions()


class DatatypeRestriction(Node):
    """A datatype restricted by facets (`xsd:integer[>= 0]`).

    Attributes:
        datatype: The datatype.
        restrictions: The facets and their values.
    """

    manchester_layout = (Slot("datatype"), _punctuation("["), Slot("restrictions", _COMMA), _punctuation("]"))

    type: typing.Literal[NodeType.DATATYPE_RESTRICTION] = NodeType.DATATYPE_RESTRICTION
    datatype: Entity
    restrictions: tuple[FacetRestriction, ...]


class Annotation(Node):
    """An annotation of an axiom, or of another annotation, written `property value` (DESIGN.md §2.8, Usage).

    Attributes:
        property: The annotation property.
        value: The value.
        annotations: The annotation's own annotations, nested on it.
    """

    manchester_layout = (Slot("property"), Slot("value"))

    type: typing.Literal[NodeType.ANNOTATION] = NodeType.ANNOTATION
    property: Entity
    value: AnnotationValue
    annotations: tuple[Annotation, ...] = ()


# Axioms.


class Axiom(Node):
    """An axiom: what a page shows of it (DESIGN.md §2.8, Panel data apart from its HTML).

    Its Manchester syntax leaves its annotations out: a page shows them after it, on its line, as boxes (DESIGN.md §2.8,
    Axiom annotations).

    Attributes:
        annotations: The axiom's annotations, but those left out: those nested deeper than
            `browl.nesting.MAX_ANNOTATION_DEPTH` (49), and all of them when they're too many to show or can't be read,
            as a page notes (and a response's `annotations_left_out`).
        manchester: The axiom in Manchester syntax, on one line, every entity in it written as its full IRI, `<…>`; its
            annotations are left out.
    """

    annotations: tuple[Annotation, ...] = ()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def manchester(self) -> str:
        """Return the axiom in Manchester syntax, on one line, every entity in it written as its full IRI, `<…>`."""
        return manchester_text(self.manchester_tokens())

    @property
    def kind(self) -> str:
        """Return the axiom's kind, by its OWL 2 functional-syntax name, as `type` does; but see `OtherAxiom`."""
        return self.type

    def without_annotations(self) -> typing.Self:
        """Return the axiom without its annotations: itself if it has none."""
        return self.model_copy(update={"annotations": ()}) if self.annotations else self

    def with_first(self, iri: str) -> typing.Self:
        """Return the axiom written with the entity `iri` first, if it's a symmetric axiom between two; else itself.

        Only the order it's written in changes, not its meaning: `A DisjointWith B` is `B DisjointWith A`.

        Example:
            >>> a, b = (Entity(kind=EntityKind.CLASS, iri=f"http://example.org/{name}") for name in "ab")
            >>> DisjointClasses(members=(a, b)).with_first(b.iri).manchester
            '<http://example.org/b> DisjointWith <http://example.org/a>'
        """
        return self

    def subject_split(self, iri: str) -> SubjectSplit | None:
        """Return the axiom's tokens split after its subject and keyword, if it starts with the entity `iri`, then one.

        The keyword is a keyword token (`SubClassOf`, `Type`), or the named property of an assertion
        (`alice knows bob`, `Heart rdfs:label "heart"`); the axiom must have something after it. Else, such as for a
        property chain, a characteristic (`Functional: p`) or an `OtherAxiom`, None: a page shows the axiom whole.

        Example:
            >>> heart = Entity(kind=EntityKind.CLASS, iri="http://example.org/Heart")
            >>> organ = Entity(kind=EntityKind.CLASS, iri="http://example.org/Organ")
            >>> split = SubClassOf(sub=heart, super=organ).subject_split(heart.iri)
            >>> split.subject.text, manchester_text(split.keyword), manchester_text(split.rest)
            ('<http://example.org/Heart>', 'SubClassOf', '<http://example.org/Organ>')
            >>> SubClassOf(sub=heart, super=organ).subject_split(organ.iri) is None
            True
        """
        layout = self._manchester_layout()
        if len(layout) < 3:
            return None
        first, keyword, *rest = layout
        subject = self._item_value(first)
        if not _is_named(subject, iri):
            return None
        if isinstance(keyword, Token) and keyword.kind != TokenKind.KEYWORD:
            return None
        if not isinstance(keyword, Token) and not isinstance(self._item_value(keyword), Entity):
            return None
        return SubjectSplit(
            subject=_iri_token(subject.iri),
            keyword=tuple(_manchester_spaced(self._item_tokens(keyword))),
            rest=tuple(_manchester_spaced(token for item in rest for token in self._item_tokens(item))),
        )


class SubClassOf(Axiom):
    """A subclass axiom.

    Attributes:
        sub: The subclass.
        super: The superclass.
    """

    manchester_layout = (Slot("sub"), _keyword("SubClassOf"), Slot("super"))

    type: typing.Literal[NodeType.SUB_CLASS_OF] = NodeType.SUB_CLASS_OF
    sub: ClassExpression
    super: ClassExpression


class _Nary(Axiom):
    """An n-ary axiom: with two members, `a keyword b`; else a keyword and the members, separated by commas.

    The OWLAPI writes the members sorted, and so does `browl.axioms`.

    Attributes:
        members: The members.
        pair: The keyword between two members; None to write two members as a list too.
        listed: The keyword before a list of members.
    """

    members: tuple[Node, ...]

    pair: ClassVar[str | None]
    listed: ClassVar[str]

    def _manchester_layout(self) -> Sequence[LayoutItem]:
        if len(self.members) == 2 and self.pair is not None:
            return self.members[0], _keyword(self.pair), self.members[1]
        return _keyword(self.listed), Slot("members", _COMMA)

    @override
    def with_first(self, iri: str) -> typing.Self:
        if len(self.members) == 2 and self.pair is not None and _is_named(self.members[1], iri):
            return self._replaced(members=self.members[::-1])
        return self


class EquivalentClasses(_Nary):
    """An equivalent-classes axiom.

    Attributes:
        members: The class expressions.
    """

    pair, listed = "EquivalentTo", "EquivalentClasses:"

    type: typing.Literal[NodeType.EQUIVALENT_CLASSES] = NodeType.EQUIVALENT_CLASSES
    members: tuple[ClassExpression, ...]


class DisjointClasses(_Nary):
    """A disjoint-classes axiom.

    Examples:
        >>> a, b, c = (Entity(kind=EntityKind.CLASS, iri=f"http://example.org/{name}") for name in "abc")
        >>> DisjointClasses(members=(a, b)).manchester
        '<http://example.org/a> DisjointWith <http://example.org/b>'
        >>> DisjointClasses(members=(a, b, c)).manchester
        'DisjointClasses: <http://example.org/a>, <http://example.org/b>, <http://example.org/c>'

    Attributes:
        members: The class expressions.
    """

    pair, listed = "DisjointWith", "DisjointClasses:"

    type: typing.Literal[NodeType.DISJOINT_CLASSES] = NodeType.DISJOINT_CLASSES
    members: tuple[ClassExpression, ...]


class DisjointUnion(Axiom):
    """A disjoint-union axiom: a class is the disjoint union of class expressions.

    Attributes:
        class_: The class.
        members: The class expressions.
    """

    manchester_layout = (Slot("class_"), _keyword("DisjointUnionOf"), Slot("members", _COMMA))

    type: typing.Literal[NodeType.DISJOINT_UNION] = NodeType.DISJOINT_UNION
    class_: Entity = Field(alias="class")
    members: tuple[ClassExpression, ...]


class HasKey(Axiom):
    """A key axiom: individuals of a class are identified by the values of properties.

    Its properties are separated by commas, where the OWLAPI writes nothing between them.

    Example:
        >>> person = Entity(kind=EntityKind.CLASS, iri="http://example.org/Person")
        >>> ssn = Entity(kind=EntityKind.DATA_PROPERTY, iri="http://example.org/ssn")
        >>> HasKey(class_=person, object_properties=(), data_properties=(ssn,)).manchester
        '<http://example.org/Person> HasKey <http://example.org/ssn>'

    Attributes:
        class_: The class expression.
        object_properties: The object property expressions.
        data_properties: The data properties.
    """

    type: typing.Literal[NodeType.HAS_KEY] = NodeType.HAS_KEY
    class_: ClassExpression = Field(alias="class")
    object_properties: tuple[ObjectPropertyExpression, ...]
    data_properties: tuple[Entity, ...]

    def _manchester_layout(self) -> Sequence[LayoutItem]:
        items: list[LayoutItem] = [Slot("class_"), _keyword("HasKey")]
        for index, each in enumerate((*self.object_properties, *self.data_properties)):
            items += (_COMMA, each) if index else (each,)
        return items


class _SubPropertyOf(Axiom):
    """A subproperty axiom."""

    manchester_layout = (Slot("sub"), _keyword("SubPropertyOf:"), Slot("super"))


class SubObjectPropertyOf(_SubPropertyOf):
    """A subproperty axiom between object property expressions.

    Attributes:
        sub: The subproperty.
        super: The superproperty.
    """

    type: typing.Literal[NodeType.SUB_OBJECT_PROPERTY_OF] = NodeType.SUB_OBJECT_PROPERTY_OF
    sub: ObjectPropertyExpression
    super: ObjectPropertyExpression


class SubDataPropertyOf(_SubPropertyOf):
    """A subproperty axiom between data properties.

    Attributes:
        sub: The subproperty.
        super: The superproperty.
    """

    type: typing.Literal[NodeType.SUB_DATA_PROPERTY_OF] = NodeType.SUB_DATA_PROPERTY_OF
    sub: Entity
    super: Entity


class SubAnnotationPropertyOf(_SubPropertyOf):
    """A subproperty axiom between annotation properties.

    Attributes:
        sub: The subproperty.
        super: The superproperty.
    """

    type: typing.Literal[NodeType.SUB_ANNOTATION_PROPERTY_OF] = NodeType.SUB_ANNOTATION_PROPERTY_OF
    sub: Entity
    super: Entity


class SubPropertyChainOf(Axiom):
    """A property chain that implies an object property.

    OWL 2 writes it `SubObjectPropertyOf(ObjectPropertyChain(…) …)`; the OWLAPI, and browl, as its own kind of axiom
    (P-16).

    Attributes:
        chain: The object property expressions, in order.
        super: The object property expression.
    """

    manchester_layout = (Slot("chain", _constructor("o")), _keyword("SubPropertyOf:"), Slot("super"))

    type: typing.Literal[NodeType.SUB_PROPERTY_CHAIN_OF] = NodeType.SUB_PROPERTY_CHAIN_OF
    chain: tuple[ObjectPropertyExpression, ...]
    super: ObjectPropertyExpression


class EquivalentObjectProperties(_Nary):
    """An equivalent-properties axiom between object property expressions.

    Attributes:
        members: The object property expressions.
    """

    pair, listed = "EquivalentTo", "EquivalentProperties:"

    type: typing.Literal[NodeType.EQUIVALENT_OBJECT_PROPERTIES] = NodeType.EQUIVALENT_OBJECT_PROPERTIES
    members: tuple[ObjectPropertyExpression, ...]


class EquivalentDataProperties(_Nary):
    """An equivalent-properties axiom between data properties, which the OWLAPI always writes as a list.

    Attributes:
        members: The data properties.
    """

    pair, listed = None, "EquivalentProperties:"

    type: typing.Literal[NodeType.EQUIVALENT_DATA_PROPERTIES] = NodeType.EQUIVALENT_DATA_PROPERTIES
    members: tuple[Entity, ...]


class DisjointObjectProperties(_Nary):
    """A disjoint-properties axiom between object property expressions.

    Attributes:
        members: The object property expressions.
    """

    pair, listed = "DisjointWith", "DisjointProperties:"

    type: typing.Literal[NodeType.DISJOINT_OBJECT_PROPERTIES] = NodeType.DISJOINT_OBJECT_PROPERTIES
    members: tuple[ObjectPropertyExpression, ...]


class DisjointDataProperties(_Nary):
    """A disjoint-properties axiom between data properties.

    Attributes:
        members: The data properties.
    """

    pair, listed = "DisjointWith", "DisjointProperties:"

    type: typing.Literal[NodeType.DISJOINT_DATA_PROPERTIES] = NodeType.DISJOINT_DATA_PROPERTIES
    members: tuple[Entity, ...]


class InverseObjectProperties(Axiom):
    """An inverse-properties axiom.

    Attributes:
        first: One object property expression.
        second: Its inverse.
    """

    manchester_layout = (Slot("first"), _keyword("InverseOf"), Slot("second"))

    type: typing.Literal[NodeType.INVERSE_OBJECT_PROPERTIES] = NodeType.INVERSE_OBJECT_PROPERTIES
    first: ObjectPropertyExpression
    second: ObjectPropertyExpression

    @override
    def with_first(self, iri: str) -> typing.Self:
        if _is_named(self.second, iri):
            return self._replaced(first=self.second, second=self.first)
        return self


class _Domain(Axiom):
    """A property's domain."""

    manchester_layout = (Slot("property"), _keyword("Domain"), Slot("domain"))


class _Range(Axiom):
    """A property's range."""

    manchester_layout = (Slot("property"), _keyword("Range"), Slot("range"))


class ObjectPropertyDomain(_Domain):
    """An object property's domain.

    Attributes:
        property: The object property expression.
        domain: The class expression.
    """

    type: typing.Literal[NodeType.OBJECT_PROPERTY_DOMAIN] = NodeType.OBJECT_PROPERTY_DOMAIN
    property: ObjectPropertyExpression
    domain: ClassExpression


class ObjectPropertyRange(_Range):
    """An object property's range.

    Attributes:
        property: The object property expression.
        range: The class expression.
    """

    type: typing.Literal[NodeType.OBJECT_PROPERTY_RANGE] = NodeType.OBJECT_PROPERTY_RANGE
    property: ObjectPropertyExpression
    range: ClassExpression


class DataPropertyDomain(_Domain):
    """A data property's domain.

    Attributes:
        property: The data property.
        domain: The class expression.
    """

    type: typing.Literal[NodeType.DATA_PROPERTY_DOMAIN] = NodeType.DATA_PROPERTY_DOMAIN
    property: Entity
    domain: ClassExpression


class DataPropertyRange(_Range):
    """A data property's range, which the OWLAPI writes `Range:`, with a colon.

    Attributes:
        property: The data property.
        range: The data range.
    """

    manchester_layout = (Slot("property"), _keyword("Range:"), Slot("range"))

    type: typing.Literal[NodeType.DATA_PROPERTY_RANGE] = NodeType.DATA_PROPERTY_RANGE
    property: Entity
    range: DataRange


class AnnotationPropertyDomain(_Domain):
    """An annotation property's domain.

    Attributes:
        property: The annotation property.
        domain: The IRI.
    """

    type: typing.Literal[NodeType.ANNOTATION_PROPERTY_DOMAIN] = NodeType.ANNOTATION_PROPERTY_DOMAIN
    property: Entity
    domain: IRIReference


class AnnotationPropertyRange(_Range):
    """An annotation property's range.

    Attributes:
        property: The annotation property.
        range: The IRI.
    """

    type: typing.Literal[NodeType.ANNOTATION_PROPERTY_RANGE] = NodeType.ANNOTATION_PROPERTY_RANGE
    property: Entity
    range: IRIReference


class _Characteristic(Axiom):
    """A property characteristic: its keyword, then the property."""

    keyword: ClassVar[str]

    @classmethod
    def _class_manchester_layout(cls) -> tuple[LayoutItem, ...]:
        return _keyword(cls.keyword), Slot("property")


class _ObjectCharacteristic(_Characteristic):
    """An object property characteristic.

    Attributes:
        property: The object property expression.
    """

    property: ObjectPropertyExpression


class FunctionalObjectProperty(_ObjectCharacteristic):
    """An object property is functional.

    Attributes:
        property: The object property expression.
    """

    keyword = "Functional:"

    type: typing.Literal[NodeType.FUNCTIONAL_OBJECT_PROPERTY] = NodeType.FUNCTIONAL_OBJECT_PROPERTY


class InverseFunctionalObjectProperty(_ObjectCharacteristic):
    """An object property is inverse-functional.

    Attributes:
        property: The object property expression.
    """

    keyword = "InverseFunctional:"

    type: typing.Literal[NodeType.INVERSE_FUNCTIONAL_OBJECT_PROPERTY] = NodeType.INVERSE_FUNCTIONAL_OBJECT_PROPERTY


class ReflexiveObjectProperty(_ObjectCharacteristic):
    """An object property is reflexive.

    Attributes:
        property: The object property expression.
    """

    keyword = "Reflexive:"

    type: typing.Literal[NodeType.REFLEXIVE_OBJECT_PROPERTY] = NodeType.REFLEXIVE_OBJECT_PROPERTY


class IrreflexiveObjectProperty(_ObjectCharacteristic):
    """An object property is irreflexive.

    Attributes:
        property: The object property expression.
    """

    keyword = "Irreflexive:"

    type: typing.Literal[NodeType.IRREFLEXIVE_OBJECT_PROPERTY] = NodeType.IRREFLEXIVE_OBJECT_PROPERTY


class SymmetricObjectProperty(_ObjectCharacteristic):
    """An object property is symmetric.

    Attributes:
        property: The object property expression.
    """

    keyword = "Symmetric:"

    type: typing.Literal[NodeType.SYMMETRIC_OBJECT_PROPERTY] = NodeType.SYMMETRIC_OBJECT_PROPERTY


class AsymmetricObjectProperty(_ObjectCharacteristic):
    """An object property is asymmetric.

    Attributes:
        property: The object property expression.
    """

    keyword = "Asymmetric:"

    type: typing.Literal[NodeType.ASYMMETRIC_OBJECT_PROPERTY] = NodeType.ASYMMETRIC_OBJECT_PROPERTY


class TransitiveObjectProperty(_ObjectCharacteristic):
    """An object property is transitive.

    Attributes:
        property: The object property expression.
    """

    keyword = "Transitive:"

    type: typing.Literal[NodeType.TRANSITIVE_OBJECT_PROPERTY] = NodeType.TRANSITIVE_OBJECT_PROPERTY


class FunctionalDataProperty(_Characteristic):
    """A data property is functional.

    Attributes:
        property: The data property.
    """

    keyword = "Functional:"

    type: typing.Literal[NodeType.FUNCTIONAL_DATA_PROPERTY] = NodeType.FUNCTIONAL_DATA_PROPERTY
    property: Entity


class DatatypeDefinition(Axiom):
    """A datatype defined as a data range.

    Written with `EquivalentTo`, as in a Manchester syntax frame; the OWLAPI renders it as nothing.

    Attributes:
        datatype: The datatype.
        range: The data range.
    """

    manchester_layout = (Slot("datatype"), _keyword("EquivalentTo"), Slot("range"))

    type: typing.Literal[NodeType.DATATYPE_DEFINITION] = NodeType.DATATYPE_DEFINITION
    datatype: Entity
    range: DataRange


class ClassAssertion(Axiom):
    """An individual is an instance of a class expression.

    Attributes:
        individual: The individual.
        class_: The class expression.
    """

    manchester_layout = (Slot("individual"), _keyword("Type"), Slot("class_"))

    type: typing.Literal[NodeType.CLASS_ASSERTION] = NodeType.CLASS_ASSERTION
    individual: Individual
    class_: ClassExpression = Field(alias="class")


class _PropertyAssertion(Axiom):
    """A property assertion: subject, property, object; a negative one in parentheses after `not`."""

    negative: ClassVar[bool] = False

    @classmethod
    def _class_manchester_layout(cls) -> tuple[LayoutItem, ...]:
        triple = (Slot("subject"), Slot("property"), Slot("object"))
        return (_constructor("not"), _OPEN, *triple, _CLOSE) if cls.negative else triple


class _ObjectPropertyAssertion(_PropertyAssertion):
    """An object property assertion, positive or negative.

    Attributes:
        subject: The subject.
        property: The object property expression.
        object: The object.
    """

    subject: Individual
    property: ObjectPropertyExpression
    object: Individual


class _DataPropertyAssertion(_PropertyAssertion):
    """A data property assertion, positive or negative.

    Attributes:
        subject: The subject.
        property: The data property.
        object: The literal.
    """

    subject: Individual
    property: Entity
    object: Literal


class ObjectPropertyAssertion(_ObjectPropertyAssertion):
    """An object property assertion.

    Attributes:
        subject: The subject.
        property: The object property expression.
        object: The object.
    """

    type: typing.Literal[NodeType.OBJECT_PROPERTY_ASSERTION] = NodeType.OBJECT_PROPERTY_ASSERTION


class NegativeObjectPropertyAssertion(_ObjectPropertyAssertion):
    """A negative object property assertion.

    Attributes:
        subject: The subject.
        property: The object property expression.
        object: The object.
    """

    negative = True

    type: typing.Literal[NodeType.NEGATIVE_OBJECT_PROPERTY_ASSERTION] = NodeType.NEGATIVE_OBJECT_PROPERTY_ASSERTION


class DataPropertyAssertion(_DataPropertyAssertion):
    """A data property assertion.

    Attributes:
        subject: The subject.
        property: The data property.
        object: The literal.
    """

    type: typing.Literal[NodeType.DATA_PROPERTY_ASSERTION] = NodeType.DATA_PROPERTY_ASSERTION


class NegativeDataPropertyAssertion(_DataPropertyAssertion):
    """A negative data property assertion.

    Attributes:
        subject: The subject.
        property: The data property.
        object: The literal.
    """

    negative = True

    type: typing.Literal[NodeType.NEGATIVE_DATA_PROPERTY_ASSERTION] = NodeType.NEGATIVE_DATA_PROPERTY_ASSERTION


class SameIndividual(_Nary):
    """Individuals are the same.

    Attributes:
        members: The individuals.
    """

    pair, listed = "SameAs", "SameIndividual:"

    type: typing.Literal[NodeType.SAME_INDIVIDUAL] = NodeType.SAME_INDIVIDUAL
    members: tuple[Individual, ...]


class DifferentIndividuals(_Nary):
    """Individuals are different.

    Attributes:
        members: The individuals.
    """

    pair, listed = "DifferentFrom", "DifferentIndividuals:"

    type: typing.Literal[NodeType.DIFFERENT_INDIVIDUALS] = NodeType.DIFFERENT_INDIVIDUALS
    members: tuple[Individual, ...]


class AnnotationAssertion(Axiom):
    """An annotation assertion, written `subject property value`, as a property assertion is.

    Attributes:
        subject: The subject: an IRI, or an anonymous individual.
        property: The annotation property.
        value: The value.
    """

    manchester_layout = (Slot("subject"), Slot("property"), Slot("value"))

    type: typing.Literal[NodeType.ANNOTATION_ASSERTION] = NodeType.ANNOTATION_ASSERTION
    subject: AnnotationSubject
    property: Entity
    value: AnnotationValue


class OtherAxiom(Axiom):
    """An axiom of a kind no other node type covers, such as a SWRL rule, as plain text in functional syntax.

    Attributes:
        axiom_type: Its kind, as the OWLAPI names it (`AxiomType`).
        functional: The axiom in functional syntax, as the OWLAPI writes it, without its annotations, which are in
            `annotations` where a page shows them.
    """

    type: typing.Literal[NodeType.OTHER_AXIOM] = NodeType.OTHER_AXIOM
    axiom_type: str
    functional: str

    @override
    def unspaced_manchester_tokens(self) -> Iterator[Token]:
        yield Token(TokenKind.FUNCTIONAL, self.functional)

    @property
    def kind(self) -> str:
        """Return the axiom's kind, as the OWLAPI names it."""
        return self.axiom_type


Individual = Annotated[Entity | AnonymousIndividual, Field(discriminator="type")]
AnnotationSubject = Annotated[IRIReference | AnonymousIndividual, Field(discriminator="type")]
AnnotationValue = Annotated[IRIReference | AnonymousIndividual | Literal, Field(discriminator="type")]
ObjectPropertyExpression = Annotated[Entity | ObjectInverseOf, Field(discriminator="type")]
ClassExpression = Annotated[
    Entity
    | ObjectIntersectionOf
    | ObjectUnionOf
    | ObjectComplementOf
    | ObjectOneOf
    | ObjectSomeValuesFrom
    | ObjectAllValuesFrom
    | ObjectHasValue
    | ObjectHasSelf
    | ObjectMinCardinality
    | ObjectMaxCardinality
    | ObjectExactCardinality
    | DataSomeValuesFrom
    | DataAllValuesFrom
    | DataHasValue
    | DataMinCardinality
    | DataMaxCardinality
    | DataExactCardinality,
    Field(discriminator="type"),
]
DataRange = Annotated[
    Entity | DataIntersectionOf | DataUnionOf | DataComplementOf | DataOneOf | DatatypeRestriction,
    Field(discriminator="type"),
]
AnyAxiom = Annotated[
    SubClassOf
    | EquivalentClasses
    | DisjointClasses
    | DisjointUnion
    | HasKey
    | SubObjectPropertyOf
    | SubPropertyChainOf
    | EquivalentObjectProperties
    | DisjointObjectProperties
    | InverseObjectProperties
    | ObjectPropertyDomain
    | ObjectPropertyRange
    | FunctionalObjectProperty
    | InverseFunctionalObjectProperty
    | ReflexiveObjectProperty
    | IrreflexiveObjectProperty
    | SymmetricObjectProperty
    | AsymmetricObjectProperty
    | TransitiveObjectProperty
    | SubDataPropertyOf
    | EquivalentDataProperties
    | DisjointDataProperties
    | DataPropertyDomain
    | DataPropertyRange
    | FunctionalDataProperty
    | DatatypeDefinition
    | ClassAssertion
    | ObjectPropertyAssertion
    | NegativeObjectPropertyAssertion
    | DataPropertyAssertion
    | NegativeDataPropertyAssertion
    | SameIndividual
    | DifferentIndividuals
    | SubAnnotationPropertyOf
    | AnnotationPropertyDomain
    | AnnotationPropertyRange
    | AnnotationAssertion
    | OtherAxiom,
    Field(discriminator="type"),
]
"""Any axiom: what a JSON axiom is read as (`pydantic.TypeAdapter(AnyAxiom)`)."""


def _concrete(base: type[Node]) -> Iterator[type[Node]]:
    for each in base.__subclasses__():
        if _is_concrete(each):
            yield each
        yield from _concrete(each)


NODE_TYPES = tuple(_concrete(Node))
"""Every concrete node class."""

for _node_type in NODE_TYPES:
    _node_type.model_rebuild()

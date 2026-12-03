"""Tests for JSON schemas described from docstrings (`browl.documented`)."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, Field, TypeAdapter

from browl import owl
from browl.documented import Described, Documented, public_text


class _Base(Documented, BaseModel):
    """A base, which no schema shows.

    Attributes:
        shared: The base's wording.
        inherited: Declared by the base, described by it alone.
    """

    shared: int
    inherited: int


class Concrete(_Base):
    """A concrete model, with a `browl.nowhere.LIMIT` (7) and a reference (DESIGN.md §1.2).

    More about it, over
    two lines (U-1).

    Example:
        >>> Concrete(shared=1, inherited=2, explicit=3, alias=4).shared
        1

    Attributes:
        shared: The concrete class's wording, past `browl.nowhere.LIMIT` (7).
        explicit: Not used: the field's own description wins.
        aliased: Described by its name, keyed by its alias.
    """

    explicit: int = Field(description="Given explicitly.")
    aliased: int = Field(alias="alias")


class Color(Documented, StrEnum):
    """A color (`browl.nowhere.Color`)."""

    RED = "red"


@dataclass(frozen=True)
class Point:
    """A point, a class mixing nothing in.

    Attributes:
        x: Its x (`browl.nowhere.X`).
    """

    x: int


def schema_of(annotation: Any) -> dict[str, Any]:
    """Return a type's JSON schema, by alias, its own definition if it's a reference to one."""
    schema: dict[str, Any] = TypeAdapter(annotation).json_schema(by_alias=True)
    if "$ref" in schema:
        return schema["$defs"][schema["$ref"].rsplit("/", 1)[1]]
    return schema


def test_model() -> None:
    """Check a model's summary and its fields' descriptions: inherited, the nearest class's words, explicit, aliased."""
    schema = schema_of(Concrete)
    assert schema["description"] == "A concrete model, with a 7 and a reference.\n\nMore about it, over two lines."
    properties = schema["properties"]
    assert properties["shared"]["description"] == "The concrete class's wording, past 7."
    assert properties["inherited"]["description"] == "Declared by the base, described by it alone."
    assert properties["explicit"]["description"] == "Given explicitly."
    assert properties["alias"]["description"] == "Described by its name, keyed by its alias."
    assert "Attributes:" in (Concrete.__doc__ or "")  # the docstring stays as written


def test_owl_private_base() -> None:
    """Check that a node's field declared on a private base is described, in the concrete class's words."""
    properties = schema_of(owl.ObjectSomeValuesFrom)["properties"]
    assert properties["filler"]["description"] == "The class expression."
    assert properties["type"]["description"].startswith("The node's type")


def test_enum_and_foreign_class() -> None:
    """Check an enum mixing `Documented` in, and a class described through `Described`."""
    assert schema_of(Color)["description"] == "A color."
    schema = schema_of(Annotated[Point, Described(Point)])
    assert schema["description"] == "A point, a class mixing nothing in."
    assert schema["properties"]["x"]["description"] == "Its x."


def test_undocumented() -> None:
    """Check that a class without a docstring takes its base's summary, and one with none at all has no description."""

    class Bare(Concrete):
        pass

    class Plain(Documented, StrEnum):
        ONE = "one"

    Plain.__doc__ = None
    assert schema_of(Bare)["description"].startswith("A concrete model")
    assert "description" not in schema_of(Plain)


def test_public_text_keeps_user_text() -> None:
    """Check that what an API user can follow stays: keywords, CURIEs, values and plain parentheses."""
    text = "An intersection (`and`), as in `xsd:integer[>= 0]` (OWL 2), in `SubClassOf` (RDF 1.2)."
    assert public_text(text) == text

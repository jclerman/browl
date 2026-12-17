"""JSON schemas described from docstrings: a class's summary, and each field's description from `Attributes:`.

A class that appears in the JSON API's OpenAPI schema mixes in `Documented`, or is annotated with `Described` where
it's used: a Pydantic model (`browl.owl.Node`, the API's models), a dataclass, or an enum. Its schema's description is
its docstring's summary, without the sections (`Attributes:`, `Example:`, …), and each of its properties is described
by the docstring entry of the same name under `Attributes:`, looked up along the class's bases, nearest first, so a
field a private base declares (such as `_ObjectRestriction.filler`) is described, in a concrete class's own words if it
has them. A description given explicitly (`Field(description=…)`) is kept. The descriptions are set as the schema is
generated, so nothing is rebuilt when a class is made, and `__doc__` stays as written, for `help()` and the doctests.

The text is for the API's users, so references meant for browl's developers are taken out (`public_text`): a Python
name in backticks, in parentheses, as in "(`browl.axioms.MAX_AXIOMS`)", or followed by its value in parentheses, as in
"`browl.usage_tab.PAGE_USAGES` (50)", which leaves "50"; and a reference to DESIGN.md's sections or an issue, as in
"(DESIGN.md §2.8, Usage)" or "(A-4)".
"""

import re
from dataclasses import dataclass
from typing import Any

from docstring_parser import Docstring, DocstringStyle, parse
from pydantic import GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from browl import caches

_NAME = r"`(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*`|`_?[A-Z][A-Z0-9]*_[A-Z0-9_]*`"
"""A Python name in backticks that only browl's developers can follow: a dotted name, or a constant's."""
_NAMES = rf"(?:{_NAME})(?:,\s*(?:{_NAME}|`\w+`))*"
_DEVELOPER_ONLY = (
    (re.compile(rf"(?:{_NAME})\s+\(([^()`]+)\)"), r"\1"),  # "`browl.usage_tab.PAGE_USAGES` (50)" → "50"
    (re.compile(rf"\s*\({_NAMES}\)"), ""),  # " (`browl.axioms.MAX_AXIOMS`)"
    (re.compile(r"\s*\((?:DESIGN\.md\s*)?§[^()]*\)"), ""),  # " (DESIGN.md §2.8, Usage)", " (§2.6)"
    (re.compile(r"\s*\([A-Z]-\d+(?:,\s*[A-Z]-\d+)*\)"), ""),  # " (A-4)", " (P-17)"
)
"""What `public_text` takes out, each a pattern and what replaces it, in this order."""
_LINE_BREAK = re.compile(r"(?<!\n)\n(?![\n-])")
"""A line break within a paragraph, not before a list item."""


def public_text(text: str) -> str:
    r"""Return a docstring's text for the API's users: its references for browl's developers out, its lines unwrapped.

    Example:
        >>> public_text("Its first `browl.usage_tab.PAGE_USAGES` (50)\naxioms.")
        'Its first 50 axioms.'
        >>> public_text("Too many to show (`browl.axioms.MAX_AXIOMS`), as asked (DESIGN.md §2.8, Usage) (A-4).")
        'Too many to show, as asked.'
    """
    for pattern, replacement in _DEVELOPER_ONLY:
        text = pattern.sub(replacement, text)
    return _LINE_BREAK.sub(" ", text).strip()


@caches.lru_cache(maxsize=512)  # browl's documented classes and their bases: about 130
def _docstring(cls: type) -> Docstring | None:
    """Return a class's own docstring, parsed, if it has one."""
    doc = cls.__dict__.get("__doc__")
    return parse(doc, DocstringStyle.GOOGLE) if doc else None


def summary(cls: type) -> str | None:
    """Return the summary of a class's docstring, or else its nearest documented base's, for the API's users.

    The summary is the docstring but its sections, such as `Attributes:` and `Example:`. A class without a docstring
    of its own, such as a parametrized generic model (`Page[Individual]`), takes its base's.
    """
    for base in _documented_bases(cls):
        parsed = _docstring(base)
        if parsed is not None and parsed.short_description:
            parts = (parsed.short_description, parsed.long_description)
            return public_text("\n\n".join(part for part in parts if part))
    return None


def attribute_descriptions(cls: type) -> dict[str, str]:
    """Return the descriptions of a class's attributes, by name, from its docstring and its bases', nearest first."""
    found: dict[str, str] = {}
    for base in _documented_bases(cls):
        parsed = _docstring(base)
        for param in parsed.params if parsed is not None else ():
            if param.args[0] == "attribute" and param.description:
                found.setdefault(param.arg_name, public_text(param.description))
    return found


def _documented_bases(cls: type) -> list[type]:
    """Return the class, and its bases that mix in `Documented`, nearest first."""
    return [base for base in cls.__mro__ if base is cls or (issubclass(base, Documented) and base is not Documented)]


def describe(cls: type, json_schema: JsonSchemaValue) -> None:
    """Describe a class's JSON schema, and its properties, from its docstrings (see the module's), in place."""
    description = summary(cls)
    if description:
        json_schema["description"] = description
    else:
        json_schema.pop("description", None)
    attributes = attribute_descriptions(cls)
    names = _field_names(cls)
    for key, prop in json_schema.get("properties", {}).items():
        name = names.get(key, key)
        if name in attributes and not _explicit(cls, name):
            prop["description"] = attributes[name]
        elif "description" in prop:
            prop["description"] = public_text(prop["description"])


def _field_names(cls: type) -> dict[str, str]:
    """Return a model's or Pydantic dataclass's field names by their aliases, as its schema's properties are keyed."""
    fields: dict[str, Any] = {
        **getattr(cls, "__pydantic_fields__", {}),
        **getattr(cls, "__pydantic_computed_fields__", {}),
    }
    return {
        getattr(field, "serialization_alias", None) or getattr(field, "alias", None) or name: name
        for name, field in fields.items()
    }


def _explicit(cls: type, name: str) -> bool:
    """Return whether a field has a description given explicitly, as `Field(description=…)`."""
    field = getattr(cls, "__pydantic_fields__", {}).get(name)
    return field is not None and field.description is not None


class Documented:
    """A mixin for a class whose JSON schema, a model's, a dataclass's or an enum's, is described from its docstrings.

    Mixed in before the class's other bases, as in `class Section(Documented, StrEnum)`, so its hook is the one Pydantic
    calls.
    """

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        """Return the class's JSON schema, as Pydantic writes it, described from its docstrings (`describe`)."""
        json_schema = handler(core_schema)
        describe(cls, handler.resolve_ref_schema(json_schema))
        return json_schema


@dataclass(frozen=True)
class Described:
    """Annotation metadata that describes a class's JSON schema from its docstrings, for a class that can't be changed.

    For example, `Annotated[browl.derived.Meta, Described(browl.derived.Meta)]`: mixing `Documented` into a class the
    derived database's build keys cover would change them (`browl.precache.keys`), though its docstrings don't.

    Attributes:
        cls: The class.
    """

    cls: type

    def __get_pydantic_json_schema__(self, core_schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        """Return the class's JSON schema, as Pydantic writes it, described from its docstrings (`describe`)."""
        json_schema = handler(core_schema)
        describe(self.cls, handler.resolve_ref_schema(json_schema))
        return json_schema

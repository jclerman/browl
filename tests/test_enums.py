"""Tests for `browl.enums`: it imports only the standard library, and holds every enum that modules share.

Its enums that the API's schema shows have docstrings written for the API's users.
"""

import ast
import enum
import inspect
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from browl import enums
from browl.documented import public_text

PACKAGE = Path(enums.__file__).parent
"""The `browl` package's directory."""
OPENAPI_SNAPSHOT = Path(__file__).parent / "data" / "api-openapi.json"
"""The API's OpenAPI schema, as `tests/test_api.py::test_openapi_snapshot` keeps it."""


def test_imports_only_the_standard_library() -> None:
    """Check, in a fresh process, that importing `browl.enums` loads only the standard library and itself."""
    code = "import json, sys; old = {*sys.modules}; import browl.enums; print(json.dumps(sorted({*sys.modules} - old)))"
    imported = json.loads(subprocess.run([sys.executable, "-c", code], check=True, capture_output=True).stdout)
    assert {name for name in imported if name.split(".")[0] == "browl"} == {"browl", "browl.enums"}
    assert {name.split(".")[0] for name in imported} - {*sys.stdlib_module_names, "browl"} == set()


def _module(path: Path) -> str:
    return ".".join(path.relative_to(PACKAGE.parent).with_suffix("").parts)


def _is_enum(node: ast.ClassDef) -> bool:
    names = {ast.unparse(base).rsplit(".", 1)[-1] for base in node.bases}
    return bool(names & {"Enum", "StrEnum", "IntEnum", "Flag", "IntFlag"})


def _documented(node: ast.ClassDef) -> bool:
    return any(ast.unparse(base).rsplit(".", 1)[-1] == "Documented" for base in node.bases)


def _shared_enums_elsewhere() -> Iterator[str]:
    """Yield `module.Enum` for each enum outside `browl.enums`, not `Documented`, that another browl module uses."""
    trees = {_module(path): ast.parse(path.read_text(encoding="utf-8")) for path in PACKAGE.rglob("*.py")}
    defined = {
        (module, node.name)
        for module, tree in trees.items()
        if module != enums.__name__
        for node in tree.body
        if isinstance(node, ast.ClassDef) and _is_enum(node) and not _documented(node)
    }
    used = set()
    for module, tree in trees.items():
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update({alias.asname or alias.name: alias.name for alias in node.names})
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    used.add((module, node.module, alias.name))
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and (source := aliases.get(ast.unparse(node.value))):
                used.add((module, source, node.attr))
    for source, name in sorted(defined):
        if any(user != source and (source, name) == (from_module, imported) for user, from_module, imported in used):
            yield f"{source}.{name}"


def test_shared_enums_are_here() -> None:
    """Check that every enum more than one browl module uses is in `browl.enums`, but those that are `Documented`."""
    assert list(_shared_enums_elsewhere()) == []


def _schema_enums() -> Iterator[tuple[type[enum.Enum], str]]:
    """Yield each enum of `browl.enums` that the API's schema shows, with its description there."""
    schemas = json.loads(OPENAPI_SNAPSHOT.read_text(encoding="utf-8"))["components"]["schemas"]
    for name, cls in inspect.getmembers(enums, inspect.isclass):
        if issubclass(cls, enum.Enum) and cls.__module__ == enums.__name__ and name in schemas:
            schema = schemas[name]
            if schema.get("enum") == [member.value for member in cls]:
                yield cls, schema["description"]


def test_some_enums_are_in_the_schema() -> None:
    """Check that the schema shows some of `browl.enums`, so that `test_schema_docstrings_are_public` checks some."""
    assert {cls.__name__ for cls, _ in _schema_enums()} >= {"EntityKind", "Reasoner"}


@pytest.mark.parametrize(
    ("cls", "description"), list(_schema_enums()), ids=lambda value: getattr(value, "__name__", "")
)
def test_schema_docstrings_are_public(cls: type[enum.Enum], description: str) -> None:
    """Check that an enum the API's schema shows has a docstring for the API's users, as pydantic gives it as it is.

    One with references for browl's developers, which `Documented` would take out, should be annotated with
    `browl.documented.Described` where the API uses it, or have its docstring rewritten.
    """
    assert public_text(description) == description

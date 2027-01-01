"""The public page that documents the MCP endpoint's tools, as MCP has no equivalent of Swagger UI (U-61).

It's made from what the server gives clients (`tools/list`), so the two can't disagree, and only the examples come from
`browl.mcp_tools.TOOLS`. Like the API access page, it's served even while no ontology is ready.
"""

import json
from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from mcp.types import Tool

from browl.api_tokens import tokens_needed
from browl.mcp_endpoint import ToolServer
from browl.mcp_tools import TOOLS
from browl.pages import MCP_TOOLS_PATH, mcp_url, route_href, templates
from browl.settings import Settings

router = APIRouter()
"""The tools page's route."""

_TOOLS = {tool.name: tool for tool in TOOLS}


class Argument(NamedTuple):
    """A tool's argument, as the page shows it.

    Attributes:
        name: Its name.
        type: What it takes, e.g. `string` or `list of string`.
        choices: The values it takes, if it takes only some.
        required: Whether it must be given.
        default: Its default, in JSON; None if it's required, or has none.
        description: What it's for.
    """

    name: str
    type: str
    choices: list[str]
    required: bool
    default: str | None
    description: str


class ResultField(NamedTuple):
    """A field of a tool's result, as the page shows it.

    Attributes:
        name: Its name.
        type: What it holds, e.g. `integer or null` or `list of object`.
        choices: The values it holds, if it holds only some, or its keys, if it's `keyed`.
        keyed: Whether it's an object with a value for each of some keys, rather than with fields.
        description: What it means.
        fields: The fields of the object, or of each object in the list, that it holds.
    """

    name: str
    type: str
    choices: list[str]
    keyed: bool
    description: str
    fields: list["ResultField"]


class ToolDocs(NamedTuple):
    """A tool, as the page shows it.

    Attributes:
        name: Its name.
        title: Its name for people.
        paragraphs: Its description's paragraphs.
        arguments: Its arguments.
        result: What its result is.
        fields: Its result's fields.
        example: The arguments of an example call, in JSON.
        open: Whether it needs no access.
    """

    name: str
    title: str
    paragraphs: list[str]
    arguments: list[Argument]
    result: str
    fields: list[ResultField]
    example: str
    open: bool


def _variants(schema: Mapping[str, Any], definitions: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Yield the schemas of the values that a schema takes, with its references followed, without `null`."""
    if "$ref" in schema:
        yield from _variants(definitions[schema["$ref"].removeprefix("#/$defs/")], definitions)
    elif "anyOf" in schema:
        for each in schema["anyOf"]:
            yield from _variants(each, definitions)
    elif schema.get("type") != "null":
        yield schema


def _type(schema: Mapping[str, Any], definitions: Mapping[str, Any]) -> tuple[str, list[str]]:
    """Return what a schema takes, in words, and the values it's limited to, if it is; none if only a part of it is."""
    names: dict[str, None] = {}
    limits: list[list[str]] = []
    for each in _variants(schema, definitions):
        name = each.get("type", "any")
        choices = [str(value) for value in each.get("enum", [each["const"]] if "const" in each else [])]
        if name == "array":
            item, choices = _type(each.get("items", {}), definitions)
            name = f"list of {item}"
        elif isinstance(values := each.get("additionalProperties"), Mapping):
            name = f"object of {_type(values, definitions)[0]}"
            choices = _type(each.get("propertyNames", {}), definitions)[1]
        names[name] = None
        limits.append(choices)
    return " or ".join(names), [value for choices in limits for value in choices] if all(limits) else []


def _result_fields(schema: Mapping[str, Any], definitions: Mapping[str, Any]) -> Iterator[ResultField]:
    """Yield the fields of the objects that a schema describes, or that its lists hold, with those objects' own."""
    for variant in _variants(schema, definitions):
        if variant.get("type") == "array":
            yield from _result_fields(variant.get("items", {}), definitions)
        for name, each in variant.get("properties", {}).items():
            type_, choices = _type(each, definitions)
            if {"type": "null"} in each.get("anyOf", ()):
                type_ += " or null"
            keyed = "additionalProperties" in each
            fields = list(_result_fields(each, definitions))
            yield ResultField(name, type_, choices, keyed, each.get("description", ""), fields)


def tool_docs(tool: Tool) -> ToolDocs:
    """Return what the page shows of a tool, as `tools/list` gives it."""
    schema = tool.input_schema
    definitions = schema.get("$defs", {})
    required = frozenset(schema.get("required", ()))
    arguments = []
    for name, each in schema.get("properties", {}).items():
        type_, choices = _type(each, definitions)
        default = None if each.get("default") is None else json.dumps(each["default"], ensure_ascii=False)
        arguments.append(Argument(name, type_, choices, name in required, default, each.get("description", "")))
    definition = _TOOLS[tool.name]
    paragraphs = [" ".join(each.split()) for each in (tool.description or "").split("\n\n")]
    example = json.dumps(definition.example, ensure_ascii=False)
    result = tool.output_schema or {}
    return ToolDocs(
        name=tool.name,
        title=tool.title or tool.name,
        paragraphs=paragraphs,
        arguments=arguments,
        result=result.get("description", ""),
        fields=list(_result_fields(result, result.get("$defs", {}))),
        example=example,
        open=definition.open,
    )


@router.api_route(f"/{MCP_TOOLS_PATH}", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def mcp_tools_page(request: Request) -> HTMLResponse:
    """Document the tools that AI assistants can use through the MCP endpoint."""
    settings: Settings = request.app.state.settings
    server: ToolServer = request.app.state.mcp
    return templates.TemplateResponse(
        request,
        "mcp_tools.html",
        {
            "tools": [tool_docs(tool) for tool in await server.list_tools()],
            "mcp_url": mcp_url(request.app),
            "api_access": route_href(request, "api_access_page"),
            "access_needed": tokens_needed(settings),
        },
        headers={"Cache-Control": "no-store"},  # its frame depends on the viewer
    )

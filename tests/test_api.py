"""Tests for the JSON API (P-33, U-42; DESIGN.md §2.13, JSON API) and its tokens (§2.11)."""

import contextlib
import dataclasses
import html
import json
import logging
import math
import os
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, get_args

import pytest
import regress
from fastapi import FastAPI
from pydantic import BaseModel, ValidationError

import browl
import browl.api
import browl.api_reads
import browl.api_tokens
import browl.app
import browl.axioms
import browl.entity_lists
import browl.enums
import browl.frames
import browl.hierarchy
import browl.links
import browl.overview
from browl import enums, owl
from browl.accounts import AccountStore
from browl.annotations import IRIValue, LiteralValue
from browl.api_models import (
    BAD_PARAMETER,
    NAMED_UNIONS,
    AxiomCountKind,
    EntityHeader,
    Hierarchy,
    LeftOut,
    ListedEntity,
    ListedIndividual,
    MentionedEntity,
    OWLEntityType,
    SearchResult,
    Section,
    named_unions,
)
from browl.api_models import EntityType as ApiEntityType
from browl.api_models import MatchedBy as ApiMatchedBy
from browl.api_models import MentionMatchedBy as ApiMentionMatchedBy
from browl.api_models import NameConfidence as ApiNameConfidence
from browl.api_reads import LIST_PAGE, MAX_LIST_PAGE, MAX_PAGE
from browl.api_tokens import MAX_TOKENS, TokenStore, is_token, new_token
from browl.database_file import DatabaseFile
from browl.entity_lists import EntityList, match_count
from browl.enums import (
    AnnotationsLeftOut,
    EntityKind,
    EntityType,
    JobStage,
    RenderPanel,
    Role,
    SearchMatchedBy,
    TokenType,
)
from browl.hierarchy_column import IndividualTypes
from browl.individuals import MAX_MEMBER_TYPES
from browl.jobs import STATE_DB, JobState, StageFunction
from browl.language_tags import LANGUAGE_TAG_EXAMPLES
from browl.links import LOOKUP_BATCH
from browl.overview import ReadAxioms
from browl.owned_access import LAST_USED_STEP, TOKEN_PREFIX, digest
from browl.page_cache import MAX_CACHED_PAGE_BYTES
from browl.pager import PageNotFoundError
from browl.pages import CONTENT_SECURITY_POLICY, MAX_NAME_CHARS, RETRY_AFTER_S, TREES, cut_name
from browl.precache.values import IAO, OBO_IN_OWL
from browl.rdf import IRI, RDFS
from browl.render import FailureKey
from browl.search import (
    MAX_CHUNKS,
    MAX_OFFSET,
    MAX_QUERY_CHARS,
    CommonValue,
    SearchBusyError,
    SearchQuery,
    SearchResults,
    SearchTooLongError,
    SearchUnavailableError,
)
from browl.swagger_ui import SWAGGER_UI_URL
from browl.usage_tab import PAGE_USAGES, POLL_S, UsageGroup, UsageTab
from browl.usages import OneSubject
from tests.helpers import (
    AUTH_ON,
    TestClient,
    derived_stage,
    fail_with,
    make_app,
    no_value_annotations,
    sign_in_as,
    state_at_version,
    tokens_of,
)

pytestmark = pytest.mark.usefixtures("data_dir")

API = "/_browl/api/v1"
TOKENS = "/_browl/admin/tokens"
SEED = "seed@example.org"
SAME_SITE = {"Sec-Fetch-Site": "same-origin"}
EX = "http://example.org/"
SUB_CLASS = f"{RDFS}subClassOf"
EQUIVALENT = "http://www.w3.org/2002/07/owl#equivalentClass"
LABEL = IRI(f"{RDFS}label")
OPENAPI_SNAPSHOT = Path(__file__).parent / "data" / "api-openapi.json"
"""The API's OpenAPI schema as `api/v1/openapi.json` serves it, but its version; `test_openapi_snapshot` checks it."""
UPDATE_SNAPSHOT = "UPDATE_API_SNAPSHOT"
"""Set to 1 to have `test_openapi_snapshot` write the served schema to `OPENAPI_SNAPSHOT` rather than check it."""
HASH = IRI(f"{EX}vocab#H")
"""A hash IRI, at /vocab#H."""
SHARED = ("http://other.org/y", "https://other.org/y")
"""The `http` and `https` forms of an IRI, which share the URL /other.org/y."""
PUN = f"{EX}pun"
"""A class and an object property."""
CLASS, OBJECT_PROPERTY, INDIVIDUAL = EntityType.CLASS, EntityType.OBJECT_PROPERTY, EntityType.NAMED_INDIVIDUAL
DATA_PROPERTY, ANNOTATION_PROPERTY = EntityType.DATA_PROPERTY, EntityType.ANNOTATION_PROPERTY


API_ENUMS: dict[type[StrEnum], type[StrEnum]] = {
    ApiEntityType: EntityType,
    OWLEntityType: EntityKind,
    Section: browl.frames.Section,
    LeftOut: browl.enums.AnnotationsLeftOut,
    AxiomCountKind: enums.AxiomCountKind,
    ApiMatchedBy: SearchMatchedBy,
    ApiMentionMatchedBy: enums.MentionMatchedBy,
    ApiNameConfidence: enums.NameConfidence,
}
"""Each API enum (`browl.api_models`), with the enum whose values it spells (`kebab`), member for member."""


def kebab(name: str) -> str:
    """Return an enum's value as the API spells it: in lower case, its words joined by dashes.

    Examples:
        >>> kebab("ObjectProperty"), kebab("sub_class_of"), kebab("class")
        ('object-property', 'sub-class-of', 'class')
    """
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", name).replace("_", "-").lower()


def ex(name: str) -> IRI:
    """Return the IRI of a name in `EX`."""
    return IRI(f"{EX}{name}")


ENTITIES = [
    *[(ex(name), CLASS) for name in ("Top", "Left", "Right", "Bottom", "Same", "Alias", "Alias2", "Sub")],
    (HASH, CLASS),
    *[(iri, CLASS) for iri in SHARED],
    (PUN, CLASS),
    (PUN, OBJECT_PROPERTY),
    (ex("p"), OBJECT_PROPERTY),
    *[(ex(name), DATA_PROPERTY) for name in ("d", "d2")],
    *[(ex(name), ANNOTATION_PROPERTY) for name in ("note", "subnote", "short")],
    *[(ex(name), INDIVIDUAL) for name in ("rex", "fido", "zed")],
]
EDGES = [
    (ex("Left"), SUB_CLASS, ex("Top")),
    (ex("Right"), SUB_CLASS, ex("Top")),
    (ex("Bottom"), SUB_CLASS, ex("Left")),
    (ex("Bottom"), SUB_CLASS, ex("Right")),
    (ex("Same"), SUB_CLASS, ex("Left")),
    (ex("Same"), EQUIVALENT, ex("Alias")),  # Alias, Alias2 and Same are one node, Alias its representative
    (ex("Alias2"), EQUIVALENT, ex("Same")),
    (ex("Sub"), SUB_CLASS, ex("Same")),
    (HASH, SUB_CLASS, ex("Top")),
    (PUN, SUB_CLASS, ex("Top")),
    (PUN, f"{RDFS}subPropertyOf", ex("p")),
    (ex("d2"), f"{RDFS}subPropertyOf", ex("d")),
    (ex("subnote"), f"{RDFS}subPropertyOf", ex("note")),
]
NAMES: dict[str, tuple[str | None, str | None]] = {
    ex("Top"): ("Heart", "ex:Top"),
    ex("Left"): ("Heart wall", None),
    ex("Right"): ("Right", None),
    ex("Bottom"): ("Bottom", None),
    ex("Same"): ("same", None),
    ex("Alias"): ("Alias", None),
    ex("Alias2"): ("Alias2", None),
    HASH: ("Hash", None),
    ex("rex"): ("Rex", None),
    ex("fido"): ("fido", None),
    ex("zed"): ("Zed", None),
}
VALUES = [
    (ex("Top"), LABEL, "Heart", "en"),
    (ex("Left"), LABEL, "Heart wall", "en"),
    (HASH, LABEL, "Hash", None),
    (ex("Right"), ex("short"), "Pump", None),  # a sub-property of rdfs:label's value (`SUB_PROPERTIES`)
]
SUB_PROPERTIES = [(ex("short"), LABEL)]
TYPES = [(ex("rex"), ex("Top")), (ex("fido"), ex("Top")), (ex("rex"), HASH)]


def load(client: TestClient, app: FastAPI, deprecated: Sequence[str] = ()) -> None:
    """Run a load job whose derived database holds the test ontology, with these IRIs deprecated."""
    stage = derived_stage(ENTITIES, ex("onto"), "Onto", names=NAMES, edges=EDGES, annotation_values=VALUES, types=TYPES,
                           sub_properties=SUB_PROPERTIES, deprecated=deprecated)  # fmt: skip
    app.state.jobs.register(JobStage.PRE_CACHING, stage)
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)


@pytest.fixture
def app() -> FastAPI:
    """Return an app with authentication off."""
    return make_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a test client of the app, with the test ontology loaded."""
    with TestClient(app) as test_client:
        load(test_client, app)
        yield test_client


@pytest.fixture
def secured(data_dir: Path) -> Iterator[TestClient]:
    """Yield a client of an app with authentication on and the ontology loaded; it doesn't follow redirects."""
    app = make_app(settings=AUTH_ON)
    with TestClient(app, follow_redirects=False) as test_client:
        load(test_client, app)
        yield test_client


def get(client: TestClient, route: str, **params: Any) -> Any:
    """Return a route's JSON, checking it succeeded."""
    response = client.get(f"{API}/{route}", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def error(client: TestClient, route: str, status: int, **params: Any) -> Any:
    """Return a route's JSON error's detail, checking its status."""
    response = client.get(f"{API}/{route}", params=params)
    assert response.status_code == status, response.text
    assert response.headers["Content-Type"] == "application/json"
    return response.json()["detail"]


# Public routes and docs.


def test_info(app: FastAPI) -> None:
    """Check that `info` gives browl's name and version, even with no ontology loaded."""
    with TestClient(app) as client:
        assert get(client, "info") == {"name": "browl", "version": browl.__version__}


def test_ontology(client: TestClient) -> None:
    """Check that `ontology` gives the home page's data, its counts by the API's spellings; no datatypes, no key."""
    home = get(client, "ontology")
    assert home["meta"]["ontology_iri"] == ex("onto")
    assert home["meta"]["title"] == "Onto"
    assert home["entity_counts"] == {
        "class": 12,
        "object-property": 2,
        "data-property": 2,
        "annotation-property": 3,
        "named-individual": 3,
    }
    assert set(home["axiom_counts"]) <= {kind.value for kind in AxiomCountKind}
    assert home["annotations"]["entities"] == {}  # the annotations' IRIs, which the test ontology has none of


@pytest.mark.parametrize(("api", "source"), API_ENUMS.items())
def test_api_enums(api: type[StrEnum], source: type[StrEnum]) -> None:
    """Check that each API enum spells its source's values in lower case, words joined by dashes, member for member."""
    assert {member.name: member.value for member in api} == {member.name: kebab(member.value) for member in source}
    assert all(re.fullmatch(r"[a-z]+(-[a-z]+)*", member.value) for member in api)


def test_ontology_without_iri(app: FastAPI) -> None:
    """Check that an ontology without an IRI has its metadata, without annotations, which need one."""
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(ex("A"), CLASS)]))
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        home = get(client, "ontology")
    assert home["meta"]["ontology_iri"] is None
    assert home["annotations"]["groups"] == []


def test_openapi_bad_parameter_is_400(client: TestClient) -> None:
    """Check that the schemas give the API's answer to a bad parameter, 400 in either shape, not FastAPI's 422.

    The downloads, outside the API, keep FastAPI's 422, which they answer with.
    """
    for schema in (get(client, "openapi.json"), client.get("/_browl/admin/openapi.json").json()):
        for path, operations in schema["paths"].items():
            for operation in operations.values():
                responses = operation["responses"]
                if path.startswith(f"{API}/"):
                    assert "422" not in responses, path
                elif path.startswith("/_browl/download/"):
                    assert "400" not in responses and "422" in responses, path
        assert schema["paths"][f"{API}/entity"]["get"]["responses"]["400"] == BAD_PARAMETER
    assert client.get(f"{API}/entity").status_code == 400  # a validation error: a list of errors
    assert isinstance(error(client, "entity", 400), list)
    assert isinstance(error(client, "entity/parents", 400, iri=PUN), str)  # the route's own message


def test_openapi(client: TestClient) -> None:
    """Check that the API's schema has its routes and the downloads alone, every axiom kind's model, and bearer auth."""
    schema = get(client, "openapi.json")
    assert sorted(schema["paths"]) == sorted(
        [
            "/_browl/download/{version}",
            "/_browl/download/{version}.gz",
            "/_browl/rdf",
            *(
                f"/_browl/api/v1/{path}"
                for path in (
                    "info",
                    "ontology",
                    "entity",
                    "entity/annotations",
                    "entity/axioms",
                    "entity/parents",
                    "entity/children",
                    "tree/{hierarchy}/roots",
                    "entity/usage",
                    "entity/usage/subject",
                    "class/individuals",
                    "entities",
                    "classes",
                    "object-properties",
                    "data-properties",
                    "annotation-properties",
                    "datatypes",
                    "individuals",
                    "individual/types",
                    "search",
                    "search/properties",
                    "mentions",
                    "caches",
                    "users",
                    "users/tokens",
                )
            ),
        ]
    )
    assert [tag["name"] for tag in schema["tags"]] == ["Download", "Public", "Ontology", "Admin"]
    models = schema["components"]["schemas"]
    kinds = [axiom.__name__ for axiom in get_args(get_args(owl.AnyAxiom)[0])]
    assert len(kinds) == 38
    assert set(kinds) <= set(models)
    assert models["SubClassOf"]["properties"]["type"]["const"] == "SubClassOf"
    assert "manchester" in models["SubClassOf"]["properties"]
    assert "axiom_type" in models["OtherAxiom"]["properties"]
    assert {"class", "object-property"} <= set(models["EntityType"]["enum"])
    kinds_of_cache = {models[name]["properties"]["kind"]["const"] for name in ("FunctionCacheStats", "PageCacheStats")}
    assert kinds_of_cache == {"function", "page"}
    api_enums = [models[api.__name__]["enum"] for api in API_ENUMS]
    assert all(re.fullmatch(r"[a-z]+(-[a-z]+)*", value) for values in api_enums for value in values), api_enums
    assert schema["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"


def test_openapi_snapshot(client: TestClient) -> None:
    """Check the API's schema against the one committed, so that a change to it, `browl.owl`'s included, is deliberate.

    `UPDATE_API_SNAPSHOT=1 poetry run pytest tests/test_api.py -k openapi_snapshot` writes it afresh.
    """
    schema = get(client, "openapi.json")
    schema["info"]["version"] = "VERSION"  # changes at each commit
    served = json.dumps(schema, indent=2, sort_keys=True) + "\n"  # as pre-commit formats it
    if os.environ.get(UPDATE_SNAPSHOT) == "1":
        OPENAPI_SNAPSHOT.write_text(served, encoding="utf-8")
    committed = OPENAPI_SNAPSHOT.read_text(encoding="utf-8") if OPENAPI_SNAPSHOT.exists() else None
    assert served == committed, (
        f"The API's OpenAPI schema differs from {OPENAPI_SNAPSHOT.name}. If the change is deliberate, write it afresh"
        f" with `{UPDATE_SNAPSHOT}=1 poetry run pytest tests/test_api.py -k openapi_snapshot`, and commit it."
    )


def schema_patterns(schema: Any) -> Iterator[str]:
    """Yield every `pattern` in a JSON Schema, however deep."""
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "pattern" and isinstance(value, str):
                yield value
            else:
                yield from schema_patterns(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from schema_patterns(value)


def test_schema_patterns_are_ecma_262(client: TestClient) -> None:
    """Check that every pattern in the API's schema compiles as ECMA-262 (`u` flag), the regex dialect JSON Schema uses.

    Python's `re` accepts patterns that ECMA-262 refuses, or reads otherwise, such as possessive quantifiers.
    """
    patterns = set(schema_patterns(get(client, "openapi.json")))
    assert len(patterns) > 1
    for pattern in patterns:
        regress.Regex(pattern, "u")


UNDESCRIBED = {"HTTPValidationError", "ValidationError"}
"""The schemas whose properties may have no description: FastAPI's own, for its 422 responses."""

DEVELOPER_ONLY = re.compile(r"Attributes:|DESIGN\.md|§|`browl\.")
"""What no description in the API's schema may hold: a docstring's `Attributes:` section, or a reference for browl's
developers (`browl.documented.public_text`)."""


def properties(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a schema's properties' schemas."""
    return list(schema.get("properties", {}).values())


def test_openapi_language_tags(client: TestClient) -> None:
    """Check that every language tag the API gives has realistic examples in the schema."""
    schemas = get(client, "openapi.json")["components"]["schemas"]
    properties = {name: schema.get("properties", {}) for name, schema in schemas.items()}
    fields = {name: each["language"] for name, each in properties.items() if "language" in each}
    assert {"Literal", "LiteralValue"} <= fields.keys()
    for name, field in fields.items():
        given = [each["examples"] for each in (field, *field.get("anyOf", ())) if "examples" in each]
        assert given == [list(LANGUAGE_TAG_EXAMPLES)], name


def test_openapi_descriptions(client: TestClient) -> None:
    """Check that every property of the API's schemas is described, and that no description is for developers only."""
    schemas = get(client, "openapi.json")["components"]["schemas"]
    undescribed = [
        f"{name}.{key}"
        for name, schema in schemas.items()
        if name not in UNDESCRIBED
        for key, prop in schema.get("properties", {}).items()
        if not prop.get("description", "").strip()
    ]
    assert not undescribed
    assert {name for name in UNDESCRIBED if schemas[name].get("properties")} == UNDESCRIBED
    descriptions = [
        (name, description)
        for name, schema in schemas.items()
        for description in (
            schema.get("description"),
            *(p.get("description") for p in schema.get("properties", {}).values()),
        )
        if description
    ]
    assert not [each for each in descriptions if DEVELOPER_ONLY.search(each[1])]
    assert schemas["UsageGroup"]["properties"]["usages"]["description"].endswith(
        f"its first {PAGE_USAGES}, so they may be fewer."
    )


def test_openapi_root_path(app: FastAPI) -> None:
    """Check that, under a root path, the schema names it as its server, so "Try it out" calls the right paths."""
    with TestClient(app, root_path="/browl") as client:
        schema = client.get(f"/browl{API}/openapi.json").json()
    assert schema["servers"][0] == {"url": "/browl"}


def test_admin_docs_document_api(client: TestClient) -> None:
    """Check that the admin docs still document every route, the API's included."""
    schema = client.get("/_browl/admin/openapi.json").json()
    assert f"{API}/entity" in schema["paths"]


MAX_INLINED = 10_000
"""The most schemas an operation's responses may inline to, cutting each chain where a schema repeats in it.

Swagger UI inlines an operation's schemas so when it's opened: with class expressions referring to each other
directly, `entity/usage` inlined to more than ten million, and froze the browser. Named unions (`named_unions`) make it
some 2,000.
"""


def _inlined(node: Any, schemas: dict[str, Any]) -> int:
    """Return how many schemas a node inlines to, cutting chains where a schema repeats: `MAX_INLINED + 1` at most."""
    count = 0

    def walk(node: Any, chain: frozenset[str]) -> None:
        nonlocal count
        if isinstance(node, list):
            for each in node:
                walk(each, chain)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key == "$ref" and (name := value.rsplit("/", 1)[1]) not in chain:
                    count += 1
                    if count > MAX_INLINED:
                        raise OverflowError
                    walk(schemas[name], chain | {name})
                elif key != "discriminator":  # its mapping repeats `oneOf`
                    walk(value, chain)

    with contextlib.suppress(OverflowError):
        walk(node, frozenset())
    return count


@pytest.mark.parametrize("path", [f"{API}/openapi.json", "/_browl/admin/openapi.json"])
def test_openapi_inlines_small(client: TestClient, path: str) -> None:
    """Check that each operation's responses inline to few schemas, so Swagger UI can open it, on both docs pages."""
    schema = client.get(path).json()
    schemas = schema["components"]["schemas"]
    sizes = {
        route: _inlined(operation["responses"], schemas)
        for route, operations in schema["paths"].items()
        for operation in operations.values()
    }
    assert max(sizes.values()) <= MAX_INLINED, {route: size for route, size in sizes.items() if size > MAX_INLINED}
    assert sizes[f"{API}/entity/usage"] > 100  # it does count the axioms


def test_named_unions(client: TestClient) -> None:
    """Check that the schema names each union of `NAMED_UNIONS`, with every member, and writes none out in full."""
    schema = get(client, "openapi.json")
    schemas = schema["components"]["schemas"]
    for name, union in NAMED_UNIONS.items():
        members = [model.__name__ for model in get_args(get_args(union)[0])]
        assert [ref["$ref"].rsplit("/", 1)[1] for ref in schemas[name]["oneOf"]] == members
        assert set(schemas[name]["discriminator"]["mapping"]) == set(members)
        assert json.dumps(schema).count(f'"#/components/schemas/{name}"') > 1  # used, by reference
    assert schemas["ObjectSomeValuesFrom"]["properties"]["filler"] == {
        "$ref": "#/components/schemas/ClassExpression",
        "title": "Filler",
        "description": "The class expression.",
    }
    assert named_unions(schema) == schema  # none left to name


def test_docs(secured: TestClient) -> None:
    """Check that the API's docs are public, load Swagger UI from the pinned CDN, and have no policy to block it."""
    response = secured.get(f"{API}/docs")
    assert response.status_code == 200
    assert f"{SWAGGER_UI_URL}/swagger-ui-bundle.js" in response.text
    assert f"{API}/openapi.json" in response.text
    assert "Content-Security-Policy" not in response.headers
    assert secured.get(f"{API}/openapi.json").status_code == 200


def test_json_has_no_policy(client: TestClient) -> None:
    """Check that JSON gets the security headers, but not the pages' policy."""
    response = client.get(f"{API}/entity", params={"iri": HASH})
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "Content-Security-Policy" not in response.headers
    assert client.get("/_browl/search").headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY


# Availability.


@pytest.mark.parametrize("route", ["ontology", "entity?iri=x", "search?q=x", "search/properties", "nowhere"])
def test_not_available(app: FastAPI, route: str) -> None:
    """Check that with no ontology loaded, the API answers 503 in JSON, without `Retry-After`."""
    with TestClient(app) as client:
        response = client.get(f"{API}/{route}")
    assert response.status_code == 503
    assert response.json() == {"detail": "No ontology is available."}
    assert "Retry-After" not in response.headers
    assert response.headers["Cache-Control"] == "no-store"


def test_loading(client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that while a load runs with none served, the API answers 503 with `Retry-After`, but for some routes."""
    running = JobState(generation=2, stage=JobStage.LOADING, started_at=datetime.now(UTC))
    assert running.running

    async def current() -> JobState:
        return running

    monkeypatch.setattr(app.state.jobs, "current", current)
    response = client.get(f"{API}/entity", params={"iri": HASH})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == str(RETRY_AFTER_S)
    assert "loading" in response.json()["detail"]
    for route in ("info", "docs", "openapi.json"):
        assert client.get(f"{API}/{route}").status_code == 200


def test_derived_not_current(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a derived database that isn't current yet gets 503 in JSON, not the "loading" page."""
    client.app.state.derived.close()
    monkeypatch.setattr(client.app.state.derived, "keys", {"other": "keys"})
    response = client.get(f"{API}/entity", params={"iri": HASH})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == str(RETRY_AFTER_S)


# Errors and CORS.


def test_unknown_iri(client: TestClient) -> None:
    """Check that an IRI no entity has gets 404 in JSON, on every entity route."""
    for route in ("entity", "entity/annotations", "entity/axioms", "entity/parents", "entity/children",
                  "entity/usage", "entity/usage/subject", "class/individuals", "individual/types"):  # fmt: skip
        assert "No entity has the IRI" in error(client, route, 404, iri=ex("nothing"))


def test_bad_parameters(client: TestClient) -> None:
    """Check that a missing or invalid parameter gets 400 with FastAPI's errors, in JSON."""
    assert error(client, "entity", 400)[0]["loc"] == ["query", "iri"]
    # Malformed, so not looked up: else a 404, "No entity has the IRI".
    for iri in ("http://x/a b", "http://x/a#b#c", "", "a|b"):
        assert error(client, "entity", 400, iri=iri)[0]["loc"] == ["query", "iri"]
    assert error(client, "tree/classes/roots", 400, page=0)[0]["loc"] == ["query", "page"]
    assert error(client, "search", 400, q="x", match="some")[0]["loc"] == ["query", "match"]
    assert error(client, "search", 400, q="x", type="thing")[0]["loc"] == ["query", "type", 0]


def test_unknown_route(client: TestClient) -> None:
    """Check that a path no route serves gets 404 in JSON."""
    assert error(client, "nowhere", 404) == "Not Found"


def test_other_validation_unchanged(client: TestClient) -> None:
    """Check that outside the API, an invalid form still gets FastAPI's 422."""
    response = client.post(f"{TOKENS}/revoke", data={"id": "x"}, headers=SAME_SITE)
    assert response.status_code == 422


ORIGIN = {"Origin": "https://elsewhere.example"}
PREFLIGHT = ORIGIN | {"Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}


def test_cors(secured: TestClient) -> None:
    """Check that API responses, refusals included, allow any origin without credentials, and preflights pass."""
    origin = ORIGIN
    for route in ("info", "entity?iri=x"):
        response = secured.get(f"{API}/{route}", headers=origin)
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert "Access-Control-Allow-Credentials" not in response.headers
    preflight = secured.options(f"{API}/entity", headers=PREFLIGHT)
    assert preflight.status_code == 200
    assert preflight.headers["Access-Control-Allow-Origin"] == "*"
    assert "authorization" in preflight.headers["Access-Control-Allow-Headers"].lower()
    assert "Access-Control-Allow-Origin" not in secured.get("/_browl/search", headers=origin).headers


def test_no_cors_with_auth_off(client: TestClient) -> None:
    """Check that with authentication off, when the API needs no token, it allows no other origin, nor preflights."""
    for route in ("info", f"entity?iri={HASH}", "entity?iri=x"):
        assert "Access-Control-Allow-Origin" not in client.get(f"{API}/{route}", headers=ORIGIN).headers
    preflight = client.options(f"{API}/entity", headers=PREFLIGHT)
    assert preflight.status_code != 200
    assert not any(name.lower().startswith("access-control-") for name in preflight.headers)


def test_cors_gate_and_root_path(data_dir: Path) -> None:
    """Check that the gate's 503 has the CORS header, and that under a root path, errors are JSON with it too."""
    origin = ORIGIN
    app = make_app(settings=AUTH_ON)
    with TestClient(app) as client:
        sign_in_as(client, data_dir, "seed@example.org")
        response = client.get(f"{API}/entity", params={"iri": HASH}, headers=origin)
        assert (response.status_code, response.headers["Access-Control-Allow-Origin"]) == (503, "*")
        load(client, app)
    with TestClient(app, root_path="/browl") as client:
        sign_in_as(client, data_dir, "seed@example.org")
        response = client.get(f"/browl{API}/entity", params={"iri": ex("nothing")}, headers=origin)
        assert (response.status_code, response.headers["Access-Control-Allow-Origin"]) == (404, "*")
        assert "No entity has the IRI" in response.json()["detail"]
        response = client.get(f"/browl{API}/entity", headers=origin)
        assert (response.status_code, response.json()["detail"][0]["loc"]) == (400, ["query", "iri"])


# Access and tokens.


def token_store(data_dir: Path) -> TokenStore:
    """Return the store of the app's tokens, with `AUTH_ON`'s seed admin."""
    return TokenStore(AccountStore(data_dir / STATE_DB, [SEED]))


def create(client: TestClient, label: str = "laptop", access: TokenType = TokenType.READ_ONLY) -> str:
    """Create a token on the tokens page, returning it as the page shows it."""
    response = client.post(TOKENS, data={"label": label, "choice": access}, headers=SAME_SITE)
    assert response.status_code == 200, response.text
    token = response.text.split('<code class="token" dir="ltr">', 1)[1].split("<", 1)[0]
    assert is_token(token)
    return token


def with_token(client: TestClient, token: str, route: str = "entity") -> int:
    """Return the status of an API request with a token and no session."""
    client.cookies.clear()
    response = client.get(f"{API}/{route}", params={"iri": HASH}, headers={"Authorization": f"Bearer {token}"})
    return response.status_code


def test_refused_without_access(secured: TestClient) -> None:
    """Check that the non-public routes need a token or a session: 401 in JSON, saying how to authenticate."""
    response = secured.get(f"{API}/entity", params={"iri": HASH})
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert "API token" in response.json()["detail"]
    assert secured.get(f"{API}/ontology").status_code == 200  # public
    assert with_token(secured, "browl_not-a-token") == 401
    assert with_token(secured, new_token()) == 401  # well formed, but unknown
    response = secured.get(f"{API}/entity", params={"iri": HASH}, headers={"Authorization": "Basic eDp5"})
    assert response.status_code == 401


def test_session(secured: TestClient, data_dir: Path) -> None:
    """Check that an admin's session is let through, as for Swagger UI's "Try it out", but not one of no role."""
    sign_in_as(secured, data_dir, SEED)
    assert secured.get(f"{API}/entity", params={"iri": HASH}).status_code == 200
    sign_in_as(secured, data_dir, "someone@example.org")
    response = secured.get(f"{API}/entity", params={"iri": HASH})
    assert (response.status_code, response.json()["detail"]) == (
        403,
        "The account signed in has no access to the API. How to get access: http://example.org/_browl/api-access",
    )


def test_token_lifecycle(secured: TestClient, data_dir: Path) -> None:
    """Check that a token is shown once, stored only as its digest, works, records its use, and stops once revoked."""
    sign_in_as(secured, data_dir, SEED)
    token = create(secured)
    page = secured.get(TOKENS).text
    assert token not in page
    assert "laptop" in page
    assert "Never" in page
    with contextlib.closing(sqlite3.connect(data_dir / STATE_DB)) as connection, connection:
        rows = connection.execute("SELECT digest, owner, label FROM api_token").fetchall()
    assert rows == [(digest(token), SEED, "laptop")]
    assert token not in (data_dir / STATE_DB).read_bytes().decode("latin-1")
    assert with_token(secured, token) == 200
    [row] = tokens_of(token_store(data_dir), SEED)
    assert row.last_used_at is not None
    sign_in_as(secured, data_dir, SEED)
    response = secured.post(f"{TOKENS}/revoke", data={"id": str(row.id)}, headers=SAME_SITE)
    assert (response.status_code, response.headers["Location"]) == (303, TOKENS)
    assert tokens_of(token_store(data_dir), SEED) == []
    assert with_token(secured, token) == 401


def test_owner_no_longer_admin(secured: TestClient, data_dir: Path) -> None:
    """Check that removing an admin deletes their tokens, so one doesn't work again if they're added back."""
    sign_in_as(secured, data_dir, SEED)
    added = secured.post("/_browl/admin/users", data={"email": "New@example.org"}, headers=SAME_SITE)
    assert added.status_code == 303
    sign_in_as(secured, data_dir, "new@example.org")
    token = create(secured)
    assert with_token(secured, token) == 200
    sign_in_as(secured, data_dir, SEED)
    secured.post("/_browl/admin/users/remove", data={"email": "new@example.org"}, headers=SAME_SITE)
    assert with_token(secured, token) == 401
    assert token_store(data_dir).find(token) is None
    sign_in_as(secured, data_dir, SEED)
    secured.post("/_browl/admin/users", data={"email": "new@example.org"}, headers=SAME_SITE)
    assert with_token(secured, token) == 401


def test_former_seed_admin_tokens(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that startup brings former seed admins' tokens in line with the role they have now (§2.11).

    With no role, they're deleted; one the table makes a user keeps theirs, all read-only. Service tokens stay, though
    their issuer has gone.
    """
    with TestClient(make_app(settings=AUTH_ON)):  # creates the database
        pass
    now = datetime.now(UTC)
    table = AccountStore(data_dir / STATE_DB, [SEED])
    table.add("admin@example.org", Role.ADMIN, SEED, now)
    table.add("user@example.org", Role.USER, SEED, now)
    owners = [SEED.upper(), "former@example.org", "admin@example.org", "user@example.org"]
    before = TokenStore(AccountStore(data_dir / STATE_DB, owners))  # when all were seed admins
    for owner in owners:
        for access in TokenType:
            before.create(owner, access, access, now)
    service, _ = before.issue("former@example.org", "indexer", now)
    with caplog.at_level(logging.INFO), TestClient(make_app(settings=AUTH_ON)):
        pass
    both = {TokenType.READ_ONLY, TokenType.READ_WRITE}
    assert [{token.type for token in tokens_of(before, owner)} for owner in owners] == [
        both,
        set(),
        both,
        {TokenType.READ_ONLY},
    ]
    assert len(tokens_of(before, "user@example.org")) == 2
    assert "Deleted or limited 3 tokens and connections" in caplog.text
    found = token_store(data_dir).find(service)
    assert found is not None and found[1] is Role.USER


def test_startup_corrects_migrated_tokens(data_dir: Path) -> None:
    """Check that the first start after the upgrade to API users deletes a former admin's tokens, keeping an admin's.

    The migration makes every token read/write, but only admins may have one (§2.11).
    """
    path = state_at_version(
        data_dir,
        12,
        "INSERT INTO api_token (digest, owner, label, created_at) VALUES"
        f" ('d1', '{SEED}', 'ci', '2026-01-02T00:00:00+00:00'),"
        " ('d2', 'former@example.org', 'ci', '2026-01-02T00:00:00+00:00');",
    )
    with TestClient(make_app(settings=AUTH_ON)):
        pass
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT owner, type FROM api_token").fetchall() == [(SEED, "read-write")]


def test_former_admin_tokens_unreadable(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that startup goes on if the tokens of former admins can't be deleted, as each request refuses them."""
    with TestClient(make_app(settings=AUTH_ON)):  # creates the database
        pass
    former = TokenStore(AccountStore(data_dir / STATE_DB, ["former@example.org"]))  # when they were a seed admin
    token, _ = former.create("former@example.org", "ci", TokenType.READ_WRITE, datetime.now(UTC))

    def broken(*args: object) -> int:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(AccountStore, "settle", broken)
    with TestClient(make_app(settings=AUTH_ON)) as client:
        assert client.get(f"{API}/info").status_code == 200
        assert len(tokens_of(former, "former@example.org")) == 1
        response = client.get(TOKENS, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401  # a valid token gets 403 from a page (`page_sign_in_required`)


def test_tokens_kept_with_sign_in_off(data_dir: Path) -> None:
    """Check that a start with `AUTH_DISABLED`, which may lack `SEED_ADMINS`, leaves the seed admins' tokens (#351)."""
    with TestClient(make_app(settings=AUTH_ON)) as client:
        client.app.state.api_tokens.create(SEED, "ci", TokenType.READ_WRITE, datetime.now(UTC))
    before = tokens_of(token_store(data_dir), SEED)
    with TestClient(make_app()) as client:
        assert client.app.state.settings.seed_admins == []
    assert tokens_of(token_store(data_dir), SEED) == before != []


@pytest.mark.parametrize("token_id", ["0", str(2**63)])
def test_revoke_out_of_range(secured: TestClient, data_dir: Path, token_id: str) -> None:
    """Check that a token number no token can have is refused as invalid, not a server error."""
    sign_in_as(secured, data_dir, SEED)
    assert secured.post(f"{TOKENS}/revoke", data={"id": token_id}, headers=SAME_SITE).status_code == 422


def test_bad_token_with_session(secured: TestClient, data_dir: Path) -> None:
    """Check that a bad token is refused though an admin's session comes with it: a token given is what counts."""
    sign_in_as(secured, data_dir, SEED)
    response = secured.get(f"{API}/entity", params={"iri": HASH}, headers={"Authorization": f"Bearer {new_token()}"})
    assert response.status_code == 401


@pytest.mark.parametrize("action", ["list", "create", "revoke"])
def test_tokens_page_database_error(
    secured: TestClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Check that the tokens page says so, with 500, when its tokens can't be read, created or revoked."""

    def broken(*args: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    sign_in_as(secured, data_dir, SEED)
    monkeypatch.setattr(TokenStore, {"list": "visible_to", "create": "create", "revoke": "revoke"}[action], broken)
    if action == "list":
        response = secured.get(TOKENS)
    elif action == "create":
        response = secured.post(TOKENS, data={"label": "x", "choice": "read-only"}, headers=SAME_SITE)
    else:
        response = secured.post(f"{TOKENS}/revoke", data={"id": "1"}, headers=SAME_SITE)
    assert response.status_code == 500
    message = {
        "list": "The tokens couldn't be read.",
        "create": "Couldn't create the token",
        "revoke": "Couldn't revoke",
    }
    assert message[action] in html.unescape(response.text)


def test_revoke_only_own(secured: TestClient, data_dir: Path) -> None:
    """Check that an admin sees another admin's token listed, but can't revoke it, and is told why (A-16)."""
    store = token_store(data_dir)
    store.accounts.add("other@example.org", Role.ADMIN, SEED, datetime.now(UTC))
    token, row = store.create("other@example.org", "theirs", TokenType.READ_ONLY, datetime.now(UTC))
    sign_in_as(secured, data_dir, SEED)
    assert "<td>theirs</td>" in secured.get(TOKENS).text
    response = secured.post(f"{TOKENS}/revoke", data={"id": str(row.id)}, headers=SAME_SITE)
    assert response.status_code == 403
    assert "other@example.org's, who is an admin, so only they can revoke it" in html.unescape(response.text)
    assert store.find(token) is not None


@pytest.mark.parametrize("label", ["", "   ", "x" * 101, "a\nb"])
def test_bad_label(secured: TestClient, data_dir: Path, label: str) -> None:
    """Check that an empty, overlong or control-character label is refused, and no token made."""
    sign_in_as(secured, data_dir, SEED)
    response = secured.post(TOKENS, data={"label": label, "choice": "read-only"}, headers=SAME_SITE)
    assert response.status_code == 422
    assert TOKEN_PREFIX not in response.text
    assert tokens_of(token_store(data_dir), SEED) == []


def test_too_many_tokens(secured: TestClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an admin holding `MAX_TOKENS` can't create another."""
    monkeypatch.setattr(browl.api_tokens, "MAX_TOKENS", 1)
    sign_in_as(secured, data_dir, SEED)
    create(secured)
    response = secured.post(TOKENS, data={"label": "two", "choice": "read-only"}, headers=SAME_SITE)
    assert response.status_code == 409
    assert "the most allowed" in response.text
    assert MAX_TOKENS == 100


def test_tokens_page_needs_sign_in(secured: TestClient, data_dir: Path) -> None:
    """Check that the tokens page needs a user signed in, and refuses another site's posts."""
    assert secured.get(TOKENS).status_code == 303  # to sign in
    sign_in_as(secured, data_dir, SEED)
    form = {"label": "x", "choice": "read-only"}
    assert secured.post(TOKENS, data=form, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert secured.get(TOKENS).status_code == 200


def test_auth_disabled(client: TestClient) -> None:
    """Check that with `AUTH_DISABLED`, the API needs no token, and the page makes none, as it would have no owner."""
    assert client.get(f"{API}/entity", params={"iri": HASH}).status_code == 200
    page = client.get(TOKENS)
    assert "the API needs no token" in page.text
    assert client.post(TOKENS, data={"label": "x", "choice": "read-only"}, headers=SAME_SITE).status_code == 409
    assert client.post(f"{TOKENS}/revoke", data={"id": "1"}, headers=SAME_SITE).status_code == 404


def test_last_used_step(data_dir: Path) -> None:
    """Check that a token's last use is recorded at most once per `LAST_USED_STEP`."""
    with TestClient(make_app()):  # creates the database
        pass
    store = token_store(data_dir)
    now = datetime.now(UTC)
    _, row = store.create(SEED, "x", TokenType.READ_ONLY, now)
    store.used(row, now)
    [used] = tokens_of(store, SEED)
    assert used.last_used_at == now
    store.used(used, now + LAST_USED_STEP / 2)
    assert tokens_of(store, SEED) == [used]
    store.used(used, now + LAST_USED_STEP + timedelta(seconds=1))
    [again] = tokens_of(store, SEED)
    assert again.last_used_at == now + LAST_USED_STEP + timedelta(seconds=1)


def test_database_error(secured: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a token that can't be checked gets 500 in JSON, not a pass."""

    def broken(*args: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(TokenStore, "find", broken)
    assert with_token(secured, new_token()) == 500
    assert with_token(secured, "browl_x") == 401  # not a token's form, so not looked up


def test_last_use_unrecorded(secured: TestClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch,
                             caplog: pytest.LogCaptureFixture) -> None:  # fmt: skip
    """Check that a token's use that can't be recorded, e.g. with the database locked, doesn't fail the request."""
    sign_in_as(secured, data_dir, SEED)
    token = create(secured)

    def locked(*args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(TokenStore, "used", locked)
    assert with_token(secured, token) == 200
    assert "Couldn't record the use of API token" in caplog.text


@pytest.mark.parametrize(("overrides", "cors"), [(AUTH_ON, "*"), ({}, None)], ids=["auth on", "auth off"])
def test_server_error(overrides: dict[str, object], cors: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an unexpected error is 500 in JSON on the API, without its details; elsewhere text.

    It has the CORS header as the API's other responses do: only with authentication on.
    """

    def broken(*args: object) -> None:
        raise sqlite3.OperationalError("secret detail")

    monkeypatch.setattr(browl.api_reads, "read_home", broken)
    monkeypatch.setattr(browl.app, "ping", broken)
    app = make_app(settings=overrides)
    with TestClient(app, raise_server_exceptions=False) as client:
        load(client, app)
        response = client.get(f"{API}/ontology", headers=ORIGIN)
        assert response.status_code == 500
        assert response.json() == {"detail": "Internal server error."}
        assert response.headers.get("Access-Control-Allow-Origin") == cors
        page = client.get("/_browl/health")
    assert (page.status_code, page.headers["Content-Type"], page.text) == (
        500,
        "text/plain; charset=utf-8",
        "Internal Server Error",
    )


# Entities.


def test_entity_hash_iri(client: TestClient) -> None:
    """Check a hash IRI's header: its name, link with its fragment, and type."""
    header = get(client, "entity", iri=HASH)
    assert header == {
        "iri": HASH,
        "curie": None,
        "name": "Hash",
        "href": "/vocab#H",
        "deprecated": False,
        "types": ["class"],
        "undeclared": False,
        "equivalents": [],
        "more_equivalents": False,
    }


def test_entity_shared_url(client: TestClient) -> None:
    """Check that each of the IRIs that share a URL is its own entity, linked at its fallback URL."""
    for iri in SHARED:
        header = get(client, "entity", iri=iri)
        assert header["iri"] == iri
        assert header["href"].startswith("/_browl/iri?iri=")


def test_entity_punned(client: TestClient) -> None:
    """Check that a punned IRI's header has each of its types."""
    assert get(client, "entity", iri=PUN)["types"] == ["class", "object-property"]


def test_entity_equivalents(client: TestClient) -> None:
    """Check that a class's header lists the other members of its equivalence group, by name, with the CURIE."""
    header = get(client, "entity", iri=ex("Same"))
    assert [each["iri"] for each in header["equivalents"]] == [ex("Alias"), ex("Alias2")]
    assert get(client, "entity", iri=ex("Top"))["curie"] == "ex:Top"


def test_undeclared_annotation_properties(app: FastAPI) -> None:
    """Check that an undeclared annotation property is marked so, in its header and as a node, and isn't counted.

    A built-in one used, such as `rdfs:comment`, isn't marked, and is counted (U-55).
    """
    comment = f"{RDFS}comment"
    entities = [(ex(name), ANNOTATION_PROPERTY) for name in ("note", "loose")] + [(comment, ANNOTATION_PROPERTY)]
    names = {comment: ("rdfs:comment", "rdfs:comment")}
    edges = [(ex("loose"), f"{RDFS}subPropertyOf", ex("note"))]
    stage = derived_stage(entities, ex("onto"), "Onto", names=names, edges=edges, undeclared=[ex("loose")])
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, stage)
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        assert get(client, "entity", iri=ex("loose"))["undeclared"] is True
        header = get(client, "entity", iri=comment)
        assert (header["name"], header["curie"], header["undeclared"]) == ("rdfs:comment", "rdfs:comment", False)
        [child] = get(client, "entity/children", iri=ex("note"))["items"]
        assert (child["iri"], child["undeclared"]) == (ex("loose"), True)
        roots = get(client, "tree/annotation-properties/roots")["items"]
        assert [(root["iri"], root["undeclared"]) for root in roots] == [(ex("note"), False), (comment, False)]
        assert get(client, "ontology")["entity_counts"] == {"annotation-property": 2}


def test_deprecated(app: FastAPI, overview: None) -> None:
    """Check that the API marks deprecated entities (U-46).

    In a header, a class's individuals and their types, a search hit, and an `entities` map.
    """
    with TestClient(app) as client:
        load(client, app, deprecated=[ex("Top"), ex("rex"), HASH])
        assert get(client, "entity", iri=ex("Top"))["deprecated"] is True
        assert get(client, "entity", iri=ex("Left"))["deprecated"] is False
        fido, rex = get(client, "class/individuals", iri=ex("Top"))["items"]
        assert (fido["deprecated"], rex["deprecated"]) == (False, True)
        assert [(each["iri"], each["deprecated"]) for each in rex["types"]] == [(HASH, True)]
        [hit] = get(client, "search", q="heart")["items"]
        assert (hit["iri"], hit["deprecated"]) == (ex("Top"), True)
        entities = get(client, "entity/axioms", iri=HASH)["entities"]
        assert (entities[ex("Top")]["deprecated"], entities[ex("p")]["deprecated"]) == (True, False)


def test_more_equivalents(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that equivalents past `MAX_EQUIVALENTS` are left out, in the header and the axioms, and each says so."""

    async def none(*args: object) -> ReadAxioms:
        return ReadAxioms([])

    monkeypatch.setattr(browl.overview, "MAX_EQUIVALENTS", 1)
    monkeypatch.setattr(browl.overview, "_read_axioms", none)
    header = get(client, "entity", iri=ex("Same"))
    assert (len(header["equivalents"]), header["more_equivalents"]) == (1, True)
    panel = get(client, "entity/axioms", iri=ex("Same"))
    assert (len(panel["sections"][0]["implied_equivalents"]), panel["more_equivalents"]) == (1, True)
    assert get(client, "entity", iri=HASH)["more_equivalents"] is False


@pytest.fixture
def overview(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the overview's reads find a label, and a SubClassOf with an annotation, without Fuseki or the OWLAPI."""

    async def annotations(*args: object) -> list[object]:
        return [(IRI(LABEL), LiteralValue(lexical="Hash", datatype=IRI(f"{RDF_LANG}"), language="en"))]

    async def axioms(*args: object) -> ReadAxioms:
        hash_, top = (owl.Entity(kind=EntityKind.CLASS, iri=iri) for iri in (HASH, ex("Top")))
        part = owl.Entity(kind=EntityKind.OBJECT_PROPERTY, iri=ex("p"))
        note = owl.Annotation(
            property=owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{RDFS}comment")),
            value=owl.Literal(lexical="why", datatype=XSD_STRING),
        )
        return ReadAxioms(
            [
                owl.SubClassOf(sub=hash_, super=top, annotations=(note,)),
                owl.SubClassOf(sub=hash_, super=owl.ObjectSomeValuesFrom(property=part, filler=top)),
                owl.OtherAxiom(axiom_type="SWRLRule", functional="DLSafeRule(Body() Head())"),
            ]
        )

    monkeypatch.setattr(browl.overview, "fetch_annotations", annotations)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", axioms)


RDF_LANG = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"
XSD_STRING = IRI("http://www.w3.org/2001/XMLSchema#string")


def test_annotations(client: TestClient, overview: None) -> None:
    """Check the annotations panel: by property, with the property's link."""
    panel = get(client, "entity/annotations", iri=HASH)
    home = get(client, "ontology")["annotations"]
    assert set(panel) == set(home)  # one shape on both routes
    assert panel["groups"] == [
        {
            "property": LABEL,
            "values": [
                {
                    "type": "literal",
                    "lexical": "Hash",
                    "datatype": RDF_LANG,
                    "language": "en",
                    "direction": None,
                    "annotations": [],
                }
            ],
        }
    ]
    assert panel["entities"] == {LABEL: {"name": "rdfs:label", "href": None, "deprecated": False}}
    assert (panel["too_many"], panel["annotations_left_out"]) == (False, None)


def test_axioms(client: TestClient, overview: None) -> None:
    """Check the axioms panel: by section, each axiom `browl.owl`'s whole, and the IRIs they mention by name."""
    panel = get(client, "entity/axioms", iri=HASH)
    sub, other = panel["sections"]
    assert (sub["section"], sub["label"], sub["entity_kind"]) == ("sub-class-of", "SubClass Of", "class")
    assert sub["implied_equivalents"] == []
    named, restriction = sub["axioms"]
    hash_, top = ({"type": "Entity", "kind": "Class", "iri": iri} for iri in (HASH, ex("Top")))
    assert named == {
        "type": "SubClassOf",
        "sub": hash_,
        "super": top,
        "annotations": [
            {
                "type": "Annotation",
                "property": {"type": "Entity", "kind": "AnnotationProperty", "iri": f"{RDFS}comment"},
                "value": {"type": "Literal", "lexical": "why", "datatype": XSD_STRING, "language": None},
                "annotations": [],
            }
        ],
        "manchester": f"<{HASH}> SubClassOf <{ex('Top')}>",
    }
    assert restriction["super"]["type"] == "ObjectSomeValuesFrom"
    assert restriction["manchester"] == f"<{HASH}> SubClassOf <{ex('p')}> some <{ex('Top')}>"
    assert other["section"] == "other"
    assert other["axioms"][0]["type"] == "OtherAxiom"
    assert other["axioms"][0]["axiom_type"] == "SWRLRule"
    assert other["axioms"][0]["functional"] == "DLSafeRule(Body() Head())"
    assert panel["entities"] == {
        HASH: {"name": "Hash", "href": "/vocab#H", "deprecated": False},
        ex("Top"): {"name": "Heart", "href": "/Top", "deprecated": False},
        f"{RDFS}comment": {"name": "rdfs:comment", "href": None, "deprecated": False},
        XSD_STRING: {"name": "xsd:string", "href": None, "deprecated": False},
        ex("p"): {"name": "http://example.org/p", "href": "/p", "deprecated": False},
    }


@pytest.mark.parametrize("iri", [*SHARED, PUN])
def test_shared_and_punned_panels(client: TestClient, overview: None, iri: str) -> None:
    """Check that IRIs that share a URL, and a punned IRI, have their panels, as any other."""
    assert get(client, "entity/annotations", iri=iri)["groups"] is not None
    assert get(client, "entity/axioms", iri=iri)["sections"] is not None
    hierarchy = {"hierarchy": "classes"} if iri == PUN else {}
    assert get(client, "entity/children", iri=iri, **hierarchy)["items"] == []
    assert get(client, "entity/parents", iri=iri, **hierarchy)["iri"] == iri


def test_annotations_iri_value(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an IRI-valued annotation is given by its IRI, which `entities` names."""

    async def annotations(*args: object) -> list[object]:
        return [(IRI(f"{RDFS}seeAlso"), IRIValue(iri=ex("Top")))]

    monkeypatch.setattr(browl.overview, "fetch_annotations", annotations)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    panel = get(client, "entity/annotations", iri=HASH)
    assert panel["groups"] == [
        {"property": f"{RDFS}seeAlso", "values": [{"type": "iri", "iri": ex("Top"), "annotations": []}]}
    ]
    assert panel["entities"][ex("Top")] == {"name": "Heart", "href": "/Top", "deprecated": False}


def test_axioms_individual(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check an individual's axioms: its Types, even with none, and its property assertions, by property."""
    rex, fido = (owl.Entity(kind=EntityKind.NAMED_INDIVIDUAL, iri=ex(name)) for name in ("rex", "fido"))
    part = owl.Entity(kind=EntityKind.OBJECT_PROPERTY, iri=ex("p"))
    read: list[owl.AnyAxiom] = []

    async def axioms(*args: object) -> ReadAxioms:
        return ReadAxioms(read)

    monkeypatch.setattr(browl.overview, "_read_axioms", axioms)
    [types] = get(client, "entity/axioms", iri=ex("rex"))["sections"]
    assert (types["section"], types["entity_kind"], types["axioms"]) == ("types", "named-individual", [])
    read.append(owl.ObjectPropertyAssertion(property=part, subject=rex, object=fido))
    types, assertions = get(client, "entity/axioms", iri=ex("rex"))["sections"]
    assert assertions["section"] == "object-assertions"
    assert assertions["property"] == {"iri": ex("p"), "name": "http://example.org/p", "href": "/p", "deprecated": False}
    assert [axiom["type"] for axiom in assertions["axioms"]] == ["ObjectPropertyAssertion"]


def test_axioms_implied(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an equivalent class only the group implies is in the section's implied equivalents, by IRI."""

    async def none(*args: object) -> ReadAxioms:
        return ReadAxioms([])

    monkeypatch.setattr(browl.overview, "_read_axioms", none)
    panel = get(client, "entity/axioms", iri=ex("Same"))
    [section] = panel["sections"]
    assert (section["section"], section["axioms"]) == ("equivalent-to", [])
    assert section["implied_equivalents"] == [ex("Alias"), ex("Alias2")]
    assert set(panel["entities"]) == {ex("Alias"), ex("Alias2")}


def test_axioms_nary_once(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an axiom the frame shows on several lines is in its section once, with its annotations."""
    hash_, top, other = (owl.Entity(kind=EntityKind.CLASS, iri=iri) for iri in (HASH, ex("Top"), ex("Other")))
    note = owl.Annotation(
        property=owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{RDFS}comment")),
        value=owl.Literal(lexical="why", datatype=XSD_STRING),
    )
    axiom = owl.EquivalentClasses(members=(hash_, top, other), annotations=(note,))

    async def nary(*args: object) -> ReadAxioms:
        return ReadAxioms([axiom])

    monkeypatch.setattr(browl.overview, "_read_axioms", nary)
    [section] = get(client, "entity/axioms", iri=HASH)["sections"]
    [served] = section["axioms"]
    assert section["section"] == "equivalent-to"
    assert served["manchester"] == axiom.manchester
    assert [annotation["value"]["lexical"] for annotation in served["annotations"]] == ["why"]


def note(text: str) -> owl.Annotation:
    """Return an `rdfs:comment` annotation."""
    return owl.Annotation(
        property=owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{RDFS}comment")),
        value=owl.Literal(lexical=text, datatype=XSD_STRING),
    )


def test_axioms_as_stated(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a section gives each stated axiom once, with exactly its own annotations, as the frame doesn't.

    The frame shows `EquivalentClasses(H T)` and `EquivalentClasses(H T O)` on one line for T, with both's annotations,
    and two axioms that differ only in annotations as one line.
    """
    hash_, top, other = (owl.Entity(kind=EntityKind.CLASS, iri=iri) for iri in (HASH, ex("Top"), ex("Other")))
    pair = owl.EquivalentClasses(members=(hash_, top), annotations=(note("pair"),))
    triple = owl.EquivalentClasses(members=(hash_, top, other), annotations=(note("triple"),))
    sub = [owl.SubClassOf(sub=hash_, super=top, annotations=(note(text),)) for text in ("one", "two")]

    async def stated(*args: object) -> ReadAxioms:
        return ReadAxioms([pair, triple, *sub])

    monkeypatch.setattr(browl.overview, "_read_axioms", stated)
    equivalent, sub_class = get(client, "entity/axioms", iri=HASH)["sections"]

    def served(section: dict[str, Any]) -> list[tuple[str, list[str]]]:
        return [
            (axiom["manchester"], [each["value"]["lexical"] for each in axiom["annotations"]])
            for axiom in section["axioms"]
        ]

    assert served(equivalent) == [(pair.manchester, ["pair"]), (triple.manchester, ["triple"])]
    assert served(sub_class) == [(sub[0].manchester, ["one"]), (sub[1].manchester, ["two"])]


def test_axioms_unreadable(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that axioms too many to show give no sections, and say so."""

    async def too_many(*args: object) -> ReadAxioms:
        return ReadAxioms(None, too_many=True)

    monkeypatch.setattr(browl.overview, "_read_axioms", too_many)
    panel = get(client, "entity/axioms", iri=HASH)
    assert (panel["sections"], panel["too_many"], panel["entities"]) == (None, True, {})


# Hierarchies.


def names(nodes: list[dict[str, Any]]) -> list[str]:
    """Return nodes' names."""
    return [node["name"] for node in nodes]


def test_parents(client: TestClient) -> None:
    """Check an entity's direct parents, by name, with their counts; a hash IRI's included."""
    parents = get(client, "entity/parents", iri=ex("Bottom"))
    assert parents["hierarchy"] == "classes"
    assert names(parents["parents"]) == ["Heart wall", "Right"]
    assert parents["parents"][0]["children"] == 2
    assert names(get(client, "entity/parents", iri=HASH)["parents"]) == ["Heart"]
    assert get(client, "entity/parents", iri=ex("Top"))["parents"] == []


def test_parents_capped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that parents past `MAX_ANCESTORS` are left out, and `more` says so."""
    monkeypatch.setattr(browl.api_reads, "MAX_ANCESTORS", 1)
    parents = get(client, "entity/parents", iri=ex("Bottom"))
    assert (len(parents["parents"]), parents["more"]) == (1, True)


def test_group_lists_all_members(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an equivalence group's node lists every other member, not just those a tree's label names."""
    monkeypatch.setattr(browl.hierarchy, "MAX_GROUP_NAMES", 1)
    [node] = get(client, "entity/parents", iri=ex("Sub"))["parents"]
    assert node["iri"] == ex("Alias")
    assert names(node["equivalents"]) == ["Alias2", "same"]


def test_group_members_capped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a node lists at most `MAX_NODE_EQUIVALENTS` other members of its group, and counts them all."""
    [node] = get(client, "entity/parents", iri=ex("Sub"))["parents"]
    assert (node["equivalent_count"], node["more_equivalents"]) == (2, False)
    monkeypatch.setattr(browl.api_reads, "_GROUP_NAMES", 2)  # the representative, and one other member
    [node] = get(client, "entity/parents", iri=ex("Sub"))["parents"]
    assert (names(node["equivalents"]), node["equivalent_count"], node["more_equivalents"]) == (["Alias2"], 2, True)
    assert browl.api_reads.MAX_NODE_EQUIVALENTS == 100


def test_children(client: TestClient) -> None:
    """Check a page of children, by name, in the page envelope; a group's children under any member."""
    page = get(client, "entity/children", iri=ex("Top"))
    assert (page["page"], page["page_size"], page["total"], page["total_exact"]) == (1, 500, 4, True)
    assert names(page["items"]) == ["Hash", "Heart wall", "http://example.org/pun", "Right"]
    assert names(get(client, "entity/children", iri=ex("Alias2"))["items"]) == ["http://example.org/Sub"]
    second = get(client, "entity/children", iri=ex("Top"), page=2, page_size=3)
    assert (second["total"], names(second["items"])) == (4, ["Right"])


def test_children_paging_limits(client: TestClient) -> None:
    """Check that a page size over the maximum is refused, not cut, and a page past the last is 404."""
    assert error(client, "entity/children", 400, iri=ex("Top"), page_size=1001)[0]["loc"] == ["query", "page_size"]
    assert get(client, "entity/children", iri=ex("Top"), page_size=1000)["page_size"] == 1000
    assert "past the last" in error(client, "entity/children", 404, iri=ex("Top"), page=3, page_size=2)
    assert get(client, "entity/children", iri=ex("Bottom"))["items"] == []  # page 1 of none
    assert error(client, "entity/children", 404, iri=ex("Bottom"), page=2) == "Page 2 is past the last."


def test_punned_hierarchy(client: TestClient) -> None:
    """Check that a punned IRI in two hierarchies must choose one, listing them, and gets the one it chooses."""
    detail = error(client, "entity/parents", 400, iri=PUN)
    assert "classes, object-properties" in detail
    assert names(get(client, "entity/parents", iri=PUN, hierarchy="classes")["parents"]) == ["Heart"]
    parents = get(client, "entity/parents", iri=PUN, hierarchy="object-properties")
    assert (parents["hierarchy"], [node["iri"] for node in parents["parents"]]) == ("object-properties", [ex("p")])


def test_hierarchy_errors(client: TestClient) -> None:
    """Check that an unknown hierarchy, a bad parameter, or one the IRI isn't in, or none for an individual, is 400."""
    for route in ("entity/children", "entity/parents"):
        [detail] = error(client, route, 400, iri=HASH, hierarchy="nope")
        assert (detail["loc"], detail["type"]) == (["query", "hierarchy"], "enum")
    assert "isn't in the data-properties" in error(
        client, "entity/children", 400, iri=HASH, hierarchy="data-properties"
    )
    assert "individual/types" in error(client, "entity/parents", 400, iri=ex("rex"))


def test_property_hierarchies(client: TestClient) -> None:
    """Check the data and annotation property hierarchies: their roots, and a property's children and parents."""
    assert names(get(client, "tree/data-properties/roots")["items"]) == ["http://example.org/d"]
    assert names(get(client, "entity/children", iri=ex("d"))["items"]) == ["http://example.org/d2"]
    roots = [node["iri"] for node in get(client, "tree/annotation-properties/roots")["items"]]
    assert ex("note") in roots and ex("subnote") not in roots
    parents = get(client, "entity/parents", iri=ex("subnote"))
    assert (parents["hierarchy"], [node["iri"] for node in parents["parents"]]) == (
        "annotation-properties",
        [ex("note")],
    )


def test_no_node(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an entity of a hierarchy's type with no node in it is 400 on its parents and children."""
    monkeypatch.setattr(browl.api_reads, "node_ids", lambda *args: {})
    for route in ("entity/parents", "entity/children"):
        assert error(client, route, 400, iri=HASH) == "The entity isn't in the classes hierarchy."


def test_page_upper_bound(client: TestClient) -> None:
    """Check that a page past `MAX_PAGE` is refused, on every paged route."""
    paged: list[tuple[str, dict[str, str]]] = [
        ("entity/children", {"iri": ex("Top")}), ("tree/classes/roots", {}),
        *[(route, {}) for route in ("entities", *LISTS)],
        ("class/individuals", {"iri": ex("Top")}), ("entity/usage", {"iri": HASH}),
        ("entity/usage/subject", {"iri": HASH}), ("search", {"q": "x"}),
    ]  # fmt: skip
    for route, params in paged:
        assert error(client, route, 400, page=MAX_PAGE + 1, **params)[0]["loc"] == ["query", "page"]
    assert "past the last" in error(client, "tree/classes/roots", 404, page=MAX_PAGE)


def test_roots(client: TestClient) -> None:
    """Check a page of a hierarchy's roots; an unknown hierarchy is a bad parameter, 400."""
    page = get(client, "tree/classes/roots")
    assert names(page["items"]) == ["Heart", "http://other.org/y", "https://other.org/y"]
    assert page["total"] == len(page["items"])
    assert get(client, "tree/object-properties/roots")["items"][0]["iri"] == ex("p")
    [detail] = error(client, "tree/nope/roots", 400)
    assert (detail["loc"], detail["type"]) == (["path", "hierarchy"], "enum")


def test_hierarchies_are_the_tree_pages() -> None:
    """Check that the API's hierarchies are the tree pages', by slug, so each names one and none is missing."""
    assert [each.value for each in Hierarchy] == [tree.slug for tree in TREES]


def test_hierarchy_schema(client: TestClient) -> None:
    """Check that the schema lists the hierarchies, where they're taken and given, so a client can tell them ahead."""
    schema = get(client, "openapi.json")
    assert schema["components"]["schemas"]["Hierarchy"]["enum"] == [tree.slug for tree in TREES]
    for path in ("entity/parents", "entity/children", "tree/{hierarchy}/roots"):
        [parameter] = [
            each for each in schema["paths"][f"{API}/{path}"]["get"]["parameters"] if each["name"] == "hierarchy"
        ]
        assert "Hierarchy" in json.dumps(parameter["schema"]), path
    parents = schema["components"]["schemas"]["Parents"]["properties"]["hierarchy"]
    assert parents["$ref"] == "#/components/schemas/Hierarchy"


# Usage.


@pytest.fixture
def usage(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Make the Usage tab's read give `HASH` as used by Top's SubClassOf, recording each call's arguments."""
    calls: list[Any] = []

    async def read(
        request: object, state: object, iri: str, page: int, page_size: int, per_subject: int | None, only: object
    ) -> UsageTab:
        calls.append((iri, page, page_size, per_subject, only))
        if page > 1:
            raise PageNotFoundError(page)
        top, hash_ = (owl.Entity(kind=EntityKind.CLASS, iri=each) for each in (ex("Top"), HASH))
        axiom = owl.SubClassOf(sub=top, super=hash_)
        group = UsageGroup(subject=ex("Top"), axioms=[axiom], usages=60)
        links: dict[IRI, browl.links.EntityLink] = {ex("Top"): browl.links.EntityLink(ex("Top"), "Heart", "/Top")}
        return UsageTab(count=61, page=page, pages=1, groups=[group], subjects=2, links=links)

    monkeypatch.setattr(browl.api_reads, "read_usage_tab", read)
    return calls


def test_usage(client: TestClient, usage: list[Any]) -> None:
    """Check a page of usages: by subject, which the page's size and total count, each axiom whole."""
    page = get(client, "entity/usage", iri=HASH, page_size=100)
    assert (page["page"], page["page_size"], page["total"], page["usages"]) == (1, 100, 2, 61)
    [group] = page["items"]
    assert group["subject"] == {"iri": ex("Top"), "name": "Heart", "href": "/Top", "deprecated": False}
    assert (group["usages"], group["more"]) == (60, True)
    [axiom] = group["axioms"]
    assert (axiom["type"], axiom["manchester"]) == ("SubClassOf", f"<{ex('Top')}> SubClassOf <{HASH}>")
    assert page["entities"] == {
        ex("Top"): {"name": "Heart", "href": "/Top", "deprecated": False},
        HASH: {"name": HASH, "href": None, "deprecated": False},
    }
    assert usage == [(HASH, 1, 100, PAGE_USAGES, None)]
    assert get(client, "entity/usage", iri=HASH)["page_size"] == 25
    assert error(client, "entity/usage", 400, iri=HASH, page_size=101)[0]["loc"] == ["query", "page_size"]
    assert "past the last" in error(client, "entity/usage", 404, iri=HASH, page=2)


@pytest.mark.parametrize(("usages", "more"), [(PAGE_USAGES, False), (PAGE_USAGES + 1, True)])
def test_usage_more(client: TestClient, monkeypatch: pytest.MonkeyPatch, usages: int, more: bool) -> None:
    """Check that `more` is true just when a subject has more usages than those whose axioms are given."""

    async def read(*args: object) -> UsageTab:
        group = UsageGroup(subject=ex("Top"), axioms=[], usages=usages)
        return UsageTab(count=usages, page=1, pages=1, groups=[group], subjects=1)

    monkeypatch.setattr(browl.api_reads, "read_usage_tab", read)
    [group] = get(client, "entity/usage", iri=HASH)["items"]
    assert (group["usages"], group["more"]) == (usages, more)


def test_subject_usage(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check a page of one subject's usages: what it asks for, and each of its fields."""
    calls: list[Any] = []

    async def read(request: object, state: object, *args: object) -> UsageTab:
        calls.append(args)
        top, hash_ = (owl.Entity(kind=EntityKind.CLASS, iri=each) for each in (ex("Top"), HASH))
        group = UsageGroup(subject=ex("Top"), axioms=[owl.SubClassOf(sub=top, super=hash_)])
        links: dict[IRI, browl.links.EntityLink] = {ex("Top"): browl.links.EntityLink(ex("Top"), "Heart", "/Top")}
        too_many = AnnotationsLeftOut.TOO_MANY
        return UsageTab(
            count=61, page=2, pages=60, groups=[group], listed=60, links=links, annotations_left_out=too_many
        )

    monkeypatch.setattr(browl.api_reads, "read_usage_tab", read)
    page = get(client, "entity/usage/subject", iri=HASH, subject=ex("Top"), page=2, page_size=1)
    assert calls == [(HASH, 2, 1, None, OneSubject(ex("Top")))]
    assert (page["page"], page["page_size"], page["total"], page["total_exact"]) == (2, 1, 60, True)
    assert page["subject"] == {"iri": ex("Top"), "name": "Heart", "href": "/Top", "deprecated": False}
    assert [axiom["manchester"] for axiom in page["items"]] == [f"<{ex('Top')}> SubClassOf <{HASH}>"]
    assert page["annotations_left_out"] == "too-many"
    assert page["entities"].keys() == {ex("Top"), HASH}


def test_subject_usage_parameters(client: TestClient) -> None:
    """Check that one subject's usages refuse a parameter they don't have, a malformed subject and too large a page."""
    route = "entity/usage/subject"
    for name, value in (("subjct", ex("Top")), ("subject", "a b"), ("subject", ""), ("page_size", "501")):
        assert error(client, route, 400, iri=HASH, **{name: value})[0]["loc"][:2] == ["query", name]


@pytest.mark.parametrize("route", ["entity/usage", "entity/usage/subject"])
@pytest.mark.parametrize(
    ("tab", "status"),
    [
        (UsageTab(count=99, page=1, pages=2, groups=None, preparing=True), 503),
        (UsageTab(count=99, page=1, pages=2, groups=None, too_many=True), 500),
        (UsageTab(count=None, page=1, pages=None, groups=None), 500),
    ],
)
def test_usage_unshown(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tab: UsageTab, status: int, route: str
) -> None:
    """Check that usages being prepared are 503 with `Retry-After`, and those that can't be read 500."""

    async def read(*args: object, **kwargs: object) -> UsageTab:
        return tab

    monkeypatch.setattr(browl.api_reads, "read_usage_tab", read)
    response = client.get(f"{API}/{route}", params={"iri": HASH})
    assert response.status_code == status
    assert ("Retry-After" in response.headers) == (status == 503)
    if status == 503:
        assert response.headers["Retry-After"] == str(POLL_S)


# Entity lists.


LISTS = {
    "classes": "class",
    "object-properties": "object-property",
    "data-properties": "data-property",
    "annotation-properties": "annotation-property",
    "datatypes": "datatype",
    "individuals": "named-individual",
}
"""Each list route of one type, with the type."""
AGE, OLD = ex("Age"), ex("Old")
"""Two datatypes, the second deprecated. `HASH`, a class, is a third."""


def load_stage(client: TestClient, app: FastAPI, stage: StageFunction) -> None:
    """Run a load job with this pre-caching stage."""
    app.state.jobs.register(JobStage.PRE_CACHING, stage)
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)


@pytest.fixture
def lists(app: FastAPI) -> Iterator[TestClient]:
    """Yield a client of the test ontology with three datatypes, an undeclared property and three deprecated entities.

    One datatype is also a class, and one is deprecated.
    """
    stage = derived_stage([*ENTITIES, (ex("rex"), CLASS)], ex("onto"), "Onto",
                          names=NAMES | {AGE: ("Age", "ex:Age"), OLD: ("Old age", None)}, types=TYPES,
                          undeclared=[ex("note")], deprecated=[ex("Left"), ex("zed"), OLD],
                          datatypes=[AGE, HASH, OLD])  # fmt: skip
    with TestClient(app) as test_client:
        load_stage(test_client, app, stage)
        yield test_client


@pytest.mark.parametrize("params", [{}, {"q": "h"}, {"deprecated": "true"}, {"q": "h", "deprecated": "false"}])
@pytest.mark.parametrize(("route", "type_"), LISTS.items())
def test_list_aliases(lists: TestClient, route: str, type_: str, params: dict[str, str]) -> None:
    """Check that each type's route answers as `entities` does with the type, and lists only it."""
    page = get(lists, route, **params)
    assert page == get(lists, "entities", type=type_, **params)
    assert all(type_ in item["types"] for item in page["items"])
    few = params.get("deprecated") == "true" or ("q" in params and route == "individuals")  # some of these are empty
    assert few or page["items"]


def test_entities_of_every_type(lists: TestClient) -> None:
    """Check that `entities` lists each entity once, in name order, but not the ontology, and counts them."""
    page = get(lists, "entities")
    iris = [item["iri"] for item in page["items"]]
    assert sorted(iris) == sorted({iri for iri, _ in ENTITIES} | {AGE, OLD})
    assert page["items"] == sorted(page["items"], key=lambda item: (item["name"].casefold(), item["iri"]))
    assert (page["page"], page["page_size"]) == (1, LIST_PAGE)
    assert (page["total"], page["total_exact"]) == (len(iris), True)
    several = get(lists, "entities", type=["datatype", "data-property"])
    assert names(several["items"]) == ["Age", "Hash", ex("d"), ex("d2"), "Old age"]


def test_listed_individual_classes(lists: TestClient) -> None:
    """Check that an individual has its class types on every route that lists it, and that nothing else has any."""
    items = {item["iri"]: item for item in get(lists, "entities")["items"]}
    rex, zed = items[ex("rex")], items[ex("zed")]
    assert rex["types"] == ["class", "named-individual"]  # punned
    assert ([each["iri"] for each in rex["class_types"]], rex["more_class_types"]) == ([HASH, ex("Top")], 0)
    assert rex["class_types"][0] == {"iri": HASH, "name": "Hash", "href": "/vocab#H", "deprecated": False}
    assert (zed["class_types"], zed["more_class_types"]) == ([], 0)  # no named class
    for item in items.values():  # the fields themselves are only an individual's
        given = item.keys() & {"class_types", "more_class_types"}
        assert len(given) == (2 if "named-individual" in item["types"] else 0), item["iri"]
    for route in ("classes", "individuals"):
        assert rex in get(lists, route)["items"], route


def test_listed_fields(lists: TestClient) -> None:
    """Check datatypes' items, with a page only as another type, an undeclared property's, and deprecated ones'."""
    age = {
        "iri": AGE,
        "name": "Age",
        "name_truncated": False,
        "href": None,
        "curie": "ex:Age",
        "types": ["datatype"],
        "deprecated": False,
        "undeclared": False,
    }
    hash_ = age | {"iri": HASH, "name": "Hash", "href": "/vocab#H", "curie": None, "types": ["class", "datatype"]}
    old = age | {"iri": OLD, "name": "Old age", "curie": None, "deprecated": True}
    assert get(lists, "datatypes")["items"] == [age, hash_, old]
    assert hash_ in get(lists, "classes")["items"]
    undeclared = {item["iri"]: item["undeclared"] for item in get(lists, "annotation-properties")["items"]}
    assert undeclared == {ex("note"): True, ex("short"): False, ex("subnote"): False}
    deprecated = get(lists, "entities", deprecated=True)
    assert [(item["iri"], item["deprecated"]) for item in deprecated["items"]] == [
        (ex("Left"), True),
        (OLD, True),
        (ex("zed"), True),
    ]
    assert deprecated["total"] == 3


def test_many_individuals(app: FastAPI) -> None:
    """Check a page of more individuals than one query reads the classes of, the last with more than an item lists."""
    individuals = [ex(f"i{n:03}") for n in range(LOOKUP_BATCH + 1)]
    classes = [ex(f"C{n}") for n in range(MAX_MEMBER_TYPES + 3)]
    entities = [*[(iri, INDIVIDUAL) for iri in individuals], *[(iri, CLASS) for iri in classes]]
    types = [(individuals[0], classes[0]), *[(individuals[-1], class_) for class_ in classes]]
    with TestClient(app) as client:
        load_stage(client, app, derived_stage(entities, types=types))
        items = get(client, "individuals", page_size=MAX_LIST_PAGE)["items"]
    assert [item["iri"] for item in items] == individuals
    given = [([each["iri"] for each in item["class_types"]], item["more_class_types"]) for item in items]
    assert given == [(classes[:1], 0), *[([], 0)] * (LOOKUP_BATCH - 1), (classes[:MAX_MEMBER_TYPES], 3)]


@pytest.mark.parametrize(("route", "type_"), [("classes", "class"), ("datatypes", "datatype")])
def test_ontology_iri_listed(app: FastAPI, route: str, type_: str) -> None:
    """Check that an IRI that's the ontology's and an entity's is listed once, as the entity, linked to its page."""
    onto = ex("onto")
    declared = {"entities": [(onto, CLASS)]} if type_ == "class" else {"datatypes": [onto]}
    with TestClient(app) as client:
        load_stage(client, app, derived_stage(**declared, ontology_iri=onto, title="Onto"))
        page = get(client, "entities")
        assert [(item["iri"], item["types"], item["href"]) for item in page["items"]] == [(onto, [type_], "/onto")]
        assert page["total"] == 1
        assert get(client, route) == page
        assert get(client, "ontology")["entity_counts"] == {type_: 1}


def test_list_long_names(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a list cuts a name only past the limit, says so, and still finds it by a word that was cut.

    Names are cut as they're read, but for one with a NUL.
    """
    limit = MAX_NAME_CHARS
    read: set[str] = set()

    def cut(name: str) -> str:
        read.add(name)
        return cut_name(name)

    monkeypatch.setattr(browl.links, "cut_name", cut)
    cases = {
        ex("whole"): ("a" * limit, "a" * limit),
        ex("over"): ("b" * (limit + 1), "b" * (limit - 1) + "…"),
        ex("long"): ("c" * limit + " tail", "c" * (limit - 1) + "…"),
        ex("whole-wide"): ("d" + "\U0001f600" * (limit - 1), "d" + "\U0001f600" * (limit - 1)),
        ex("over-wide"): ("e" + "é" * limit, "e" + "é" * (limit - 2) + "…"),
        ex("nul"): ("f\0" + "é" * limit, "f\0" + "é" * (limit - 3) + "…"),
        ex("nul-whole"): ("g\0g", "g\0g"),
    }
    data = [(ex("data"), ("h" * limit + " tail", None))]
    named: dict[str, tuple[str | None, str | None]] = {iri: (name, None) for iri, (name, _) in cases.items()}
    stage = derived_stage([(iri, CLASS) for iri in cases], names=named | dict(data), datatypes=[ex("data")])
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, stage)
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        items = get(client, "classes")["items"]
        assert [(item["iri"], item["name"], item["name_truncated"]) for item in items] == [
            (iri, shown, shown != name) for iri, (name, shown) in cases.items()
        ]
        (datatype,) = get(client, "datatypes")["items"]
        assert (datatype["name"], datatype["name_truncated"]) == ("h" * (limit - 1) + "…", True)
        assert get(client, "entities", q="tail")["items"] == [items[2], datatype]
    assert {len(name) for name in read if "\0" not in name and len(name) > limit} == {limit + 1}


def test_list_query(lists: TestClient) -> None:
    """Check that `q` finds names, and later words in them, that start with it, in name order."""
    assert names(get(lists, "entities", q="HEA")["items"]) == ["Heart", "Heart wall"]
    assert names(get(lists, "entities", q="wàll")["items"]) == ["Heart wall"]
    assert names(get(lists, "entities", q="heart w", deprecated=False)["items"]) == []
    assert names(get(lists, "entities", q="heart ")["items"]) == ["Heart wall"]  # a space at the end counts
    assert get(lists, "entities", q="eart")["items"] == []


@pytest.mark.parametrize("q", [None, "h", "heart", "wall", "zzz"])
@pytest.mark.parametrize("deprecated", [None, True, False])
@pytest.mark.parametrize("types", [[], ["class"], ["named-individual"], ["class", "named-individual"], ["datatype"]])
def test_list_totals(lists: TestClient, types: list[str], deprecated: bool | None, q: str | None) -> None:
    """Check each combination of filters: the whole list's entities that pass them all, and exactly their number."""
    wanted = [
        item["iri"]
        for item in get(lists, "entities")["items"]
        if (not types or set(types) & set(item["types"]))
        and deprecated in (None, item["deprecated"])
        and (q is None or f" {q}" in f" {item['name'].casefold()}")
    ]
    params = {"type": types, "deprecated": deprecated, "q": q}
    page = get(lists, "entities", **{name: value for name, value in params.items() if value is not None})
    assert [item["iri"] for item in page["items"]] == wanted
    assert (page["total"], page["total_exact"]) == (len(wanted), True)


def test_list_total_counted_once(app: FastAPI, lists: TestClient) -> None:
    """Check that a search's matches are counted once for all its pages, and again for another search or load."""
    match_count.cache_clear()
    first = get(lists, "entities", q="h", page_size=1)
    second = get(lists, "entities", q="h", page_size=1, page=2)
    assert get(lists, "entities", q="H")["total"] == first["total"]  # normalized alike
    assert match_count.cache_info()[:2] == (2, 1)  # hits, misses
    assert first["total"] == second["total"] > 1
    assert first["items"] != second["items"]
    assert get(lists, "entities", q="h", type="datatype")["total"] == 1
    app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(HASH, CLASS)], names={HASH: ("Hash", None)}))
    lists.call(app.state.jobs.start)
    lists.call(app.state.jobs.wait)
    assert get(lists, "entities", q="h")["total"] == 1


def test_list_too_many_words(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that text with more words than any name isn't searched for, and that a page of nothing isn't read."""
    searched: list[str] = []

    def count(file: DatabaseFile, listed: EntityList) -> int:
        assert listed.text is not None
        searched.append(listed.text)
        return match_count(file, listed)

    monkeypatch.setattr(browl.entity_lists, "match_count", count)
    longest = "sp. sp. sp-a"  # four words
    named: dict[str, tuple[str | None, str | None]] = {ex("a"): (longest, None), ex("b"): ("sp.", None)}
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(iri, CLASS) for iri in named], names=named))
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        assert names(get(client, "classes", q=longest)["items"]) == [longest]
        monkeypatch.setattr(browl.entity_lists, "_PAGE", "not SQL")
        assert get(client, "classes", q="sp. sp. sp. sp.")["total"] == 0
        assert searched == [longest, "sp. sp. sp. sp."]
        page = get(client, "classes", q="sp. " * 5)
        assert (page["total"], page["total_exact"], page["items"]) == (0, True, [])
        assert "past the last" in error(client, "classes", 404, q="sp. " * 5, page=2)
        assert len(searched) == 2


def test_list_total_deleted_file(lists: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a search is still counted once its database's file is deleted, as a newer load's end does."""
    expected = get(lists, "entities", q="h")["total"]

    def missing(path: Path) -> DatabaseFile:
        raise FileNotFoundError(path)

    monkeypatch.setattr(DatabaseFile, "at", missing)
    assert get(lists, "entities", q="h")["total"] == expected


@pytest.mark.parametrize("page_size", [1, 2, 5])
@pytest.mark.parametrize(
    ("params", "punned"),
    [
        ({}, {PUN, ex("rex")}),
        ({"type": ["class", "object-property", "named-individual"]}, {PUN, ex("rex")}),
        ({"type": "class", "deprecated": "false"}, {PUN, ex("rex")}),
        ({"q": "h"}, set()),
    ],
)
def test_list_paging(lists: TestClient, params: dict[str, Any], punned: set[str], page_size: int) -> None:
    """Check that paging to the end gives each entity once, a punned one too, in order, then a 404."""
    whole = get(lists, "entities", **params)
    count = math.ceil(whole["total"] / page_size)
    assert count > 1
    pages = [get(lists, "entities", **params, page=n + 1, page_size=page_size) for n in range(count)]
    items = [item for page in pages for item in page["items"]]
    iris = [item["iri"] for item in items]
    assert items == whole["items"]
    assert len(set(iris)) == len(iris) == whole["total"]
    assert punned <= set(iris)
    assert all(len(page["items"]) == page_size for page in pages[:-1])
    assert [(page["page"], page["page_size"], page["total"]) for page in pages] == [
        (n + 1, page_size, whole["total"]) for n in range(count)
    ]
    detail = error(lists, "entities", 404, **params, page=count + 1, page_size=page_size)
    assert detail == f"Page {count + 1} is past the last."


def test_entity_counts(lists: TestClient) -> None:
    """Check that `ontology` counts each type as its list does, datatypes too, but for undeclared properties."""
    counts = get(lists, "ontology")["entity_counts"]
    totals = {type_: get(lists, route)["total"] for route, type_ in LISTS.items()}
    assert counts["datatype"] == 3
    assert counts.pop("annotation-property") == totals.pop("annotation-property") - 1  # ex:note
    assert counts == totals


def test_empty_list(lists: TestClient) -> None:
    """Check that a list of nothing has an empty first page, and no other."""
    page = get(lists, "classes", q="zzz", page=1)
    assert page == {"page": 1, "page_size": LIST_PAGE, "total": 0, "total_exact": True, "items": []}
    assert "past the last" in error(lists, "classes", 404, q="zzz", page=2)


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"q": ""}, "q"),
        ({"q": " \u0301"}, "q"),  # normalizes to nothing
        ({"q": "x" * 201}, "q"),
        ({"type": "ontology"}, "type"),  # no OWL entity
        ({"deprecated": "maybe"}, "deprecated"),
        ({"page": 0}, "page"),
        ({"page": -1}, "page"),
        ({"page": "two"}, "page"),
        ({"page": 1.5}, "page"),
        ({"page_size": 0}, "page_size"),
        ({"page_size": MAX_LIST_PAGE + 1}, "page_size"),
        ({"hierarchy": "classes"}, "hierarchy"),  # no parameter of these routes
    ],
)
def test_list_bad_parameters(lists: TestClient, params: dict[str, str], field: str) -> None:
    """Check that a bad parameter, or one the lists don't have, is refused, not ignored."""
    assert error(lists, "entities", 400, **params)[0]["loc"][:2] == ["query", field]


def test_list_type_fixed(lists: TestClient) -> None:
    """Check that a type's own route takes no `type`."""
    assert error(lists, "classes", 400, type="datatype")[0]["loc"] == ["query", "type"]


# Individuals.


def test_class_individuals(client: TestClient) -> None:
    """Check a page of a class's individuals, by name, each with its other types."""
    page = get(client, "class/individuals", iri=ex("Top"))
    assert (page["total"], page["page_size"]) == (2, 50)
    fido, rex = page["items"]
    assert (fido["name"], fido["types"], fido["more_types"]) == ("fido", [], 0)
    assert (rex["name"], [each["iri"] for each in rex["types"]]) == ("Rex", [HASH])
    second = get(client, "class/individuals", iri=ex("Top"), page=2, page_size=1)
    assert names(second["items"]) == ["Rex"]
    assert "isn't a class" in error(client, "class/individuals", 400, iri=ex("rex"))
    assert "past the last" in error(client, "class/individuals", 404, iri=ex("Top"), page=3, page_size=1)
    assert error(client, "class/individuals", 400, iri=ex("Top"), page_size=501)[0]["loc"] == ["query", "page_size"]


def test_no_individuals(app: FastAPI) -> None:
    """Check that an ontology with no individuals gives an empty first page."""
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(ex("A"), CLASS)]))
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        page = get(client, "individuals")
    assert (page["total"], page["items"]) == (0, [])


def test_individual_types(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check an individual's named types, as its column reads them; another entity is 400."""

    async def fetched(sparql: object, dataset: str, iri: str, clause: str) -> IndividualTypes:
        assert iri == ex("rex")
        return IndividualTypes((ex("Top"), HASH), more=True)

    monkeypatch.setattr(browl.api, "fetch_types", fetched)
    types = get(client, "individual/types", iri=ex("rex"))
    assert [each["name"] for each in types["types"]] == ["Heart", "Hash"]
    assert types["more"] is True
    assert "isn't a named individual" in error(client, "individual/types", 400, iri=HASH)


def test_individual_types_fail(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that types that can't be read are 500 in JSON."""

    async def failed(*args: object) -> IndividualTypes:
        raise browl.api.SparqlError("down")

    monkeypatch.setattr(browl.api, "fetch_types", failed)
    assert "couldn't be read" in error(client, "individual/types", 500, iri=ex("rex"))


# Search.


def test_search_exact_by_default(client: TestClient) -> None:
    """Check that search finds whole values by default, ignoring case, and reports the property matched through."""
    page = get(client, "search", q="HEART")
    assert (page["total"], page["total_exact"]) == (1, True)
    [result] = page["items"]
    assert result == {
        "iri": ex("Top"),
        "name": "Heart",
        "href": "/Top",
        "deprecated": False,
        "curie": "ex:Top",
        "types": ["class"],
        "undeclared": False,
        "value": "Heart",
        "language": "en",
        "property": {"iri": LABEL, "name": "rdfs:label"},  # as the web search labels it
        "matched_by": "value",
        "exact": True,
    }


@pytest.mark.parametrize("match", ["phrase", "all"])
def test_search_phrase(client: TestClient, match: str) -> None:
    """Check that `match=phrase`, or its deprecated name, adds prefix matches, after the exact ones."""
    page = get(client, "search", q="heart", match=match)
    assert [(each["name"], each["exact"]) for each in page["items"]] == [("Heart", True), ("Heart wall", False)]


def test_search_any_order(client: TestClient) -> None:
    """Check that `match=any-order` finds the words in another order, and that too many words are 400."""
    assert get(client, "search", q="wall heart", match="phrase")["items"] == []
    [result] = get(client, "search", q="wall heart", match="any-order")["items"]
    assert (result["value"], result["exact"]) == ("Heart wall", False)
    assert get(client, "search", q="wal heart", match="any-order")["items"] == []
    words = " ".join(f"w{n}" for n in range(MAX_CHUNKS + 1))
    assert f"at most {MAX_CHUNKS} different words" in error(client, "search", 400, q=words, match="any-order")


@pytest.mark.parametrize("unavailable", [SearchBusyError(), SearchTooLongError()])
def test_search_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, unavailable: SearchUnavailableError
) -> None:
    """Check that a search that can't be answered now gets 503, with when to try again."""
    monkeypatch.setattr(client.app.state.search, "search", fail_with(unavailable))
    response = client.get(f"{API}/search", params={"q": "wall heart", "match": "any-order"})
    assert (response.status_code, response.headers["Retry-After"]) == (503, "5")
    assert response.json() == {"detail": str(unavailable)}


def test_search_too_long_not_split(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that too long a query in any order is refused as that, before it's split into words, which takes time."""
    split: list[str] = []

    def spy(text: str) -> list[str]:
        split.append(text)
        return []

    monkeypatch.setattr("browl.api_reads.chunks", spy)
    assert "too long" in error(client, "search", 400, q="w " * MAX_QUERY_CHARS, match="any-order")
    assert split == []


def test_search_filters(client: TestClient) -> None:
    """Check the type and property filters, and that an unknown property is 400."""
    assert get(client, "search", q="heart", type="object-property")["items"] == []
    assert get(client, "search", q="heart", type=["object-property", "class"])["total"] == 1
    assert error(client, "search", 400, q="heart", type="object_property")[0]["loc"] == ["query", "type", 0]
    assert get(client, "search", q="heart", property=LABEL)["total"] == 1
    assert "no such property" in error(client, "search", 400, q="heart", property=ex("nope"))


def test_search_deprecated(client: TestClient, app: FastAPI) -> None:
    """Check that `deprecated=true` and `false` split a search's results between them, by value and by IRI (U-57)."""
    load(client, app, deprecated=[ex("Top")])

    def found(**params: Any) -> list[str]:
        page = get(client, "search", **params)
        assert page["total"] == len(page["items"])
        return names(page["items"])

    assert found(q="heart", match="all") == ["Heart", "Heart wall"]
    assert found(q="heart", match="all", deprecated=True) == ["Heart"]
    assert found(q="heart", match="all", deprecated=False) == ["Heart wall"]
    assert found(q=ex("Top"), deprecated=True) == ["Heart"]
    assert found(q=ex("Top"), deprecated=False) == []
    assert error(client, "search", 400, q="heart", deprecated="any")[0]["loc"] == ["query", "deprecated"]


def test_search_unknown_parameter(client: TestClient) -> None:
    """Check that a parameter `search` doesn't have, such as a misspelled filter, is 400, and so is a missing `q`."""
    assert error(client, "search", 400, q="heart", depracated=True)[0]["loc"] == ["query", "depracated"]
    assert error(client, "search", 400, deprecated=True)[0]["loc"] == ["query", "q"]


def test_search_result_undeclared() -> None:
    """Check that a result says if it's an undeclared annotation property, and has no CURIE if no prefix covers it."""
    loose = ex("loose")
    stage = derived_stage([(loose, ANNOTATION_PROPERTY)], annotation_values=[(loose, LABEL, "loose", None)],
                          undeclared=[loose])  # fmt: skip
    app = make_app()
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, stage)
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        [result] = get(client, "search", q="loose")["items"]
    assert (result["curie"], result["undeclared"]) == (None, True)


def test_search_properties(client: TestClient) -> None:
    """Check that the route gives the searchable properties, name properties first, named as `search` names them."""
    assert get(client, "search/properties") == [
        {"iri": LABEL, "name": "rdfs:label", "by_default": True, "values": 3, "sub_values": 1},
        {"iri": ex("short"), "name": ex("short"), "by_default": True, "values": 1, "sub_values": 0},
    ]


def test_search_properties_filters(client: TestClient, app: FastAPI) -> None:
    """Check that `by_default` and `include_empty` choose the properties listed, together too, and others are 400."""
    source = ex("source")
    values = [*VALUES, *[(ex(name), source, "atlas", None) for name in ("Top", "Left", "Right")]]
    entities = [*ENTITIES, (source, ANNOTATION_PROPERTY)]
    stage = derived_stage(entities, ex("onto"), "Onto", names=NAMES, annotation_values=values)
    app.state.jobs.register(JobStage.PRE_CACHING, stage)
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)

    def listed(**params: bool) -> list[str]:
        return [each["iri"] for each in get(client, "search/properties", **params)]

    empty = [ex("note"), ex("subnote")]  # declared, but with no values; the unused built-in synonyms aren't listed
    assert listed() == [LABEL, ex("short"), source]
    assert listed(include_empty=True) == [LABEL, ex("short"), source, *empty]
    assert listed(by_default=True) == listed(by_default=True, include_empty=True) == [LABEL, ex("short")]
    assert listed(by_default=False) == [source]
    assert listed(by_default=False, include_empty=True) == [source, *empty]
    assert error(client, "search/properties", 400, by_defualt=True)[0]["loc"] == ["query", "by_defualt"]


def test_search_properties_access(secured: TestClient, data_dir: Path) -> None:
    """Check that the route needs the same access as `search`."""
    assert secured.get(f"{API}/search/properties").status_code == 401
    sign_in_as(secured, data_dir, SEED)
    token = create(secured)
    secured.cookies.clear()
    response = secured.get(f"{API}/search/properties", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200


def searchable(
    app: FastAPI, client: TestClient, properties: Sequence[str], values: Sequence[tuple[str, str]] = (), **stage: Any
) -> dict[str, tuple[int, int]]:
    """Load an ontology with a class and these annotation properties; return the searchable ones' value counts, by IRI.

    `values` gives the class's, as (property, text); `stage`, more of `derived_stage`'s arguments. Each property comes
    once, the empty ones too, and `search` accepts exactly those listed.
    """
    entities = [(ex("Top"), CLASS), *[(iri, ANNOTATION_PROPERTY) for iri in properties]]
    rows = [(ex("Top"), prop, text, None) for prop, text in values]
    app.state.jobs.register(JobStage.PRE_CACHING, derived_stage(entities, annotation_values=rows, **stage))
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)
    listed = get(client, "search/properties", include_empty=True)
    found = {each["iri"]: (each["values"], each["sub_values"]) for each in listed}
    assert len(found) == len(listed)
    for iri in properties:
        response = client.get(f"{API}/search", params={"q": "x", "property": iri})
        assert response.status_code == (200 if iri in found else 400), iri
    return found


RELATED, EXACT = f"{OBO_IN_OWL}hasRelatedSynonym", f"{OBO_IN_OWL}hasExactSynonym"
COMMENT = f"{RDFS}comment"
PROSE = "This text has more than eight words, so its property is prose."


@pytest.mark.parametrize(
    ("parent", "child", "values", "expected"),
    [
        (ex("parent"), ex("child"), ["cor"], {ex("parent"): (0, 1), ex("child"): (1, 0)}),
        (ex("parent"), ex("child"), [PROSE], {}),  # both are prose
        (RELATED, EXACT, [], {RELATED: (0, 0), EXACT: (0, 0)}),
        (RELATED, COMMENT, ["cor"], {RELATED: (0, 0)}),  # the child is prose, so its value isn't searched
    ],
    ids=["value below", "prose below", "nothing below", "built-in prose below"],
)
def test_search_properties_with_sub_property(
    client: TestClient,
    app: FastAPI,
    parent: str,
    child: str,
    values: list[str],
    expected: dict[str, tuple[int, int]],
) -> None:
    """Check that a property without values of its own is empty only if search finds none under it either."""
    rows = [(child, text) for text in values]
    assert searchable(app, client, [parent, child], rows, sub_properties=[(child, parent)]) == expected


def test_search_properties_undeclared(client: TestClient, app: FastAPI) -> None:
    """Check that properties used but not declared are listed, and are empty only if they have no text (#374)."""
    used, linking = ex("used"), ex("linking")
    found = searchable(app, client, [used, linking], [(used, "cor")], undeclared=[used, linking])
    assert found == {used: (1, 0), linking: (0, 0)}
    assert get(client, "search", q="cor", property=used)["total"] == 1


def test_search_properties_empty_names(client: TestClient, app: FastAPI) -> None:
    """Check that the empty properties are in order of name, ignoring case, and named as others are."""
    long = "z" * (MAX_NAME_CHARS + 50)
    names = {
        ex("a1"): ("Banana", None),
        ex("c2"): (None, "ex:c2"),
        ex("z1"): ("apple", None),
        ex("m1"): ("cherry", None),
        ex("b1"): (long, None),
    }
    searchable(app, client, list(names), names=names)
    listed = [each["name"] for each in get(client, "search/properties", include_empty=True)]
    assert listed == ["apple", "Banana", "cherry", "ex:c2", cut_name(long)]


def test_search_properties_empty_name_property(data_dir: Path) -> None:
    """Check that an empty name property is listed, by its name in `NAME_PROPERTIES`, though a built-in prose one."""
    app = make_app(settings={"NAME_PROPERTIES": ["rdfs:label", "rdfs:comment"]})
    with TestClient(app) as client:
        assert searchable(app, client, [COMMENT]) == {COMMENT: (0, 0)}
        [listed] = get(client, "search/properties", include_empty=True)
    assert (listed["name"], listed["by_default"]) == ("rdfs:comment", True)


def test_search_malformed_property(client: TestClient) -> None:
    """Check that a property that isn't an IRI gets FastAPI's errors, not a message that search doesn't have it."""
    assert error(client, "search", 400, q="x", property=[ex("note"), "a b"])[0]["loc"] == ["query", "property", 1]


def test_openapi_curies(client: TestClient) -> None:
    """Check that each `curie` in the schema has a CURIE's pattern, and examples that match it."""
    schemas = get(client, "openapi.json")["components"]["schemas"]
    curies = {
        name: schema["properties"]["curie"]
        for name, schema in schemas.items()
        if "curie" in schema.get("properties", {})
    }
    assert set(curies) == {"EntityHeader", "ListedEntity", "ListedIndividual", "MentionedEntity", "SearchResult"}
    for curie in curies.values():
        string, null = curie["anyOf"]
        assert null == {"type": "null"}
        assert string["examples"]
        assert all(re.search(string["pattern"], example) for example in string["examples"])


def test_search_empty_property_finds_ids(client: TestClient) -> None:
    """Check that a search of an empty property still finds an entity by its IRI, and unknown properties are named."""
    [result] = get(client, "search", q=ex("Top"), property=ex("note"))["items"]
    assert (result["iri"], result["matched_by"]) == (ex("Top"), "iri")
    detail = error(client, "search", 400, q="x", property=[ex("z"), ex("note"), ex("a")])
    assert detail == f"Search has no such property: {ex('a')}, {ex('z')}."


def test_search_accepts_properties_listed(client: TestClient, app: FastAPI) -> None:
    """Check that `search` accepts exactly the properties listed, and by default searches those marked so.

    The next ontology loaded has other properties, and the route gives those at once, but the schema stays the same.
    """
    schema = get(client, "openapi.json")
    assert [each["iri"] for each in get(client, "search/properties")] == [LABEL, ex("short")]  # kept for this load
    synonym, definition = IRI(f"{OBO_IN_OWL}hasExactSynonym"), IRI(f"{IAO}0000115")
    related, comment = IRI(f"{OBO_IN_OWL}hasRelatedSynonym"), IRI(f"{RDFS}comment")
    source, empty = ex("source"), ex("empty")
    values = [
        (ex("Top"), synonym, "cor", None),
        (ex("Top"), definition, "A hollow organ", None),  # prose
        *[(ex(name), source, "atlas", None) for name in ("Top", "Left", "Right")],  # repeated, so not by default
    ]
    entities = [*ENTITIES, *[(iri, ANNOTATION_PROPERTY) for iri in (source, empty, related, comment, definition)]]
    stage = derived_stage(entities, ex("onto"), "Onto", names=NAMES, annotation_values=values)
    app.state.jobs.register(JobStage.PRE_CACHING, stage)
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)

    listed = {each["iri"]: each["by_default"] for each in get(client, "search/properties")}
    assert listed == {synonym: True, source: False}  # not `LABEL`: searched by default, but it has no values
    for iri, text in ((synonym, "cor"), (source, "atlas")):
        assert get(client, "search", q=text, property=iri)["total"] > 0
        assert (get(client, "search", q=text)["total"] > 0) == listed[iri]
    every = {each["iri"]: each for each in get(client, "search/properties", include_empty=True)}
    assert set(every) - set(listed) == {related, *(ex(name) for name in ("empty", "note", "subnote", "short"))}
    assert (every[empty]["by_default"], every[empty]["values"], every[empty]["sub_values"]) == (False, 0, 0)
    assert every[related]["by_default"]  # a built-in synonym property, listed as the ontology declares it
    assert all(get(client, "search", q="cor", property=iri)["total"] == (iri == synonym) for iri in every)
    for iri in (LABEL, definition, comment, ex("nope")):  # not in the ontology, or prose, with values or without
        assert iri not in every
        assert "no such property" in error(client, "search", 400, q="cor", property=[synonym, empty, iri])
    assert get(client, "openapi.json") == schema


def test_search_values_direct(client: TestClient) -> None:
    """Check that `values=direct` leaves out values entailed through a sub-property, which the default counts."""
    found = get(client, "search", q="pump", property=LABEL)
    assert [(each["iri"], each["property"]["iri"]) for each in found["items"]] == [(ex("Right"), ex("short"))]
    assert get(client, "search", q="pump", property=LABEL, values="direct")["items"] == []
    assert error(client, "search", 400, q="pump", values="some")[0]["loc"] == ["query", "values"]


def test_search_common(client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a common value that matches is counted, by entity type, on the first page alone."""
    backend = app.state.search
    search = backend.search

    async def with_common(generation: int, query: SearchQuery) -> SearchResults:
        found = await search(generation, query)
        common = CommonValue("Heart", LABEL, ((EntityType.OBJECT_PROPERTY, 7, 9),), exact=True)
        return dataclasses.replace(found, common=(common,) if query.offset == 0 else ())

    monkeypatch.setattr(backend, "search", with_common)
    page = get(client, "search", q="heart")
    assert page["common"] == [
        {
            "value": "Heart",
            "property": {"iri": LABEL, "name": "rdfs:label"},
            "type_counts": {"object-property": 7},
            "exact": True,
        }
    ]
    assert page["total"] == 1
    assert get(client, "search", q="heart", match="all", page=2, page_size=1)["common"] == []


def test_search_paging(client: TestClient) -> None:
    """Check search's page size limit, its depth limit, and a later page."""
    assert error(client, "search", 400, q="x", page_size=101)[0]["loc"] == ["query", "page_size"]
    assert "can't page past" in error(client, "search", 400, q="x", page=MAX_OFFSET // 50 + 2)
    page = get(client, "search", q="heart", match="all", page=2, page_size=1)
    assert (page["total"], names(page["items"])) == (2, ["Heart wall"])
    assert get(client, "search", q="  ")["total"] == 0


def test_search_past_last(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page past the last result is 404, unless the total isn't exact, and page 1 always exists."""
    assert error(client, "search", 404, q="heart", page=2) == "Page 2 is past the last."
    assert get(client, "search", q="nothing")["items"] == []
    monkeypatch.setattr(browl.api_reads, "MAX_COUNT", 1)
    page = get(client, "search", q="heart", match="all", page=3, page_size=1)
    assert (page["total"], page["total_exact"], page["items"]) == (1, False, [])


def test_search_total_inexact(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a count that reaches `MAX_COUNT` isn't exact."""
    monkeypatch.setattr(browl.api_reads, "MAX_COUNT", 1)
    page = get(client, "search", q="heart", match="all", page_size=1)
    assert (page["total"], page["total_exact"]) == (1, False)


def test_search_properties_capped(client: TestClient) -> None:
    """Check that a search with more than `MAX_SEARCH_PROPERTIES` `property=` values is 400."""
    properties = [LABEL] * (browl.api_reads.MAX_SEARCH_PROPERTIES + 1)
    assert error(client, "search", 400, q="heart", property=properties)[0]["loc"] == ["query", "property"]
    assert get(client, "search", q="heart", property=properties[1:])["total"] == 1


def test_search_bad_query(client: TestClient) -> None:
    """Check that a query that's too long is 400."""
    assert "isn't valid" in error(client, "search", 400, q="x" * 1001)


def test_clear_caches(secured: TestClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an admin, by session from this site or by token, clears the page cache and the failure record."""
    cleared: list[None] = []
    monkeypatch.setattr(browl.api, "clear_page_cache", lambda _: cleared.append(None))
    failures = secured.app.state.renderer.failures
    key = FailureKey(1, HASH, RenderPanel.OVERVIEW)

    def clear(headers: dict[str, str] | None = None) -> int:
        failures.strike(key, out_of_heap=True)
        response = secured.delete(f"{API}/caches", headers=headers)
        assert failures.failed(key) == (response.status_code != 204)
        return response.status_code

    assert clear() == 401
    sign_in_as(secured, data_dir, "someone@example.org")
    assert clear(SAME_SITE) == 403
    sign_in_as(secured, data_dir, SEED)
    assert clear({"Sec-Fetch-Site": "cross-site"}) == 403
    assert clear(SAME_SITE) == 204
    token, read_only = create(secured, access=TokenType.READ_WRITE), create(secured, "read-only")
    secured.cookies.clear()
    assert clear({"Authorization": f"Bearer {read_only}"}) == 403
    assert clear({"Authorization": f"Bearer {token}", "Sec-Fetch-Site": "cross-site"}) == 204
    assert clear({"Authorization": f"Bearer {new_token()}"}) == 401
    assert len(cleared) == 2
    assert secured.post(f"{API}/caches", headers={"Authorization": f"Bearer {token}"}).status_code == 405


def test_cache_stats(secured: TestClient, data_dir: Path) -> None:
    """Check that an admin gets the caches' statistics: the page cache first, then the registered functions by name."""
    assert secured.get(f"{API}/caches").status_code == 401
    sign_in_as(secured, data_dir, "someone@example.org")
    assert secured.get(f"{API}/caches", headers=SAME_SITE).status_code == 403
    sign_in_as(secured, data_dir, SEED)
    response = secured.get(f"{API}/caches", headers=SAME_SITE)
    assert response.status_code == 200
    stats = response.json()
    page = {
        "kind": "page",
        "name": "page",
        "hits": 0,
        "misses": 0,
        "maxsize": 0,
        "size": 0,
        "bytes": 0,
        "maxbytes": 64 * 1024 * 1024,
        "maxentrybytes": MAX_CACHED_PAGE_BYTES,
        "rejected": 0,
        "largest": None,
    }
    assert stats[0] == page  # off in tests
    function = {"kind", "name", "hits", "misses", "maxsize", "size"}
    assert {each["kind"] for each in stats[1:]} == {"function"}
    assert all(each.keys() == function for each in stats[1:])  # no page cache fields, not even null
    names = [each["name"] for each in stats[1:]]
    assert names == sorted(names)
    # Static files are hashed on startup, and pages link them.
    digest = next(each for each in stats if each["name"] == "browl.static._digest")
    assert digest["maxsize"] == 256 and digest["size"] > 0
    assert next(each for each in stats if each["name"] == "browl.precache.keys.schema_key")["maxsize"] == 1
    assert {"browl.urls._normalize_host", "browl.documented._docstring", "browl.precache.keys.code_key"} <= set(names)
    assert not {name for name in names if name.startswith(("browl.owlapi.", "browl.axioms."))}  # render workers'


def test_clear_caches_token(secured: TestClient, data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check that an admin's token records its use, and is logged by number and owner; a read-only one is refused."""
    sign_in_as(secured, data_dir, SEED)
    read_only, token = create(secured, "read-only"), create(secured, access=TokenType.READ_WRITE)
    secured.cookies.clear()
    with caplog.at_level(logging.INFO, logger="browl.api"):
        assert secured.delete(f"{API}/caches", headers={"Authorization": f"Bearer {token}"}).status_code == 204
    row, _ = tokens_of(token_store(data_dir), SEED)
    assert row.last_used_at is not None
    assert f"for API token {row.id} ({row.label!r}) of {SEED}" in caplog.text
    response = secured.delete(f"{API}/caches", headers={"Authorization": f"Bearer {read_only}"})
    assert response.status_code == 403
    assert "read/write" in response.json()["detail"]


def test_clear_caches_auth_disabled(client: TestClient) -> None:
    """Check that with `AUTH_DISABLED` everyone is an admin, even with a token that isn't valid."""
    assert client.delete(f"{API}/caches", headers={"Authorization": f"Bearer {new_token()}"}).status_code == 204
    assert client.delete(f"{API}/caches", headers=SAME_SITE).status_code == 204


def test_clear_caches_database_error(secured: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a token that can't be checked, as the database can't be read, is a 500."""

    def broken(*args: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(TokenStore, "find", broken)
    response = secured.delete(f"{API}/caches", headers={"Authorization": f"Bearer {new_token()}"})
    assert response.status_code == 500
    assert response.json()["detail"] == "Couldn't check the request's access."


@pytest.mark.parametrize("model", [EntityHeader, ListedEntity, ListedIndividual, MentionedEntity, SearchResult])
def test_curie_checked(model: type[BaseModel]) -> None:
    """Check that each model with a `curie` refuses one that isn't a CURIE."""
    with pytest.raises(ValidationError) as raised:
        model.model_validate({"curie": "a b"})
    [message] = [each["msg"] for each in raised.value.errors() if each["loc"] == ("curie",)]
    assert message == "Value error, not a CURIE: 'a b'"


@pytest.mark.parametrize("prefix", ["ex", ""])
def test_curies_expand(data_dir: Path, prefix: str) -> None:
    """Check that `ontology`'s prefixes expand each CURIE to its IRI, even one that isn't valid by RFC 3987."""
    iris = {ex("Top"), ex("a:b"), f"{EX}x#b#c"}
    app = make_app(settings={"EXTRA_PREFIXES": {prefix: EX}})
    with TestClient(app) as client:
        load_stage(client, app, derived_stage([(iri, CLASS) for iri in iris], ex("onto"), "Onto", curies=True))
        prefixes = get(client, "ontology")["prefixes"]
        curies = {item["iri"]: item["curie"] for item in get(client, "classes")["items"]}
    assert set(curies) == iris
    for iri, curie in curies.items():
        name, _, rest = curie.partition(":")
        assert (name, prefixes[name] + rest) == (prefix, iri)


def test_search_by_curie(data_dir: Path) -> None:
    """Check that search finds an entity by its CURIE first, saying so, without a property; by its start with `all`."""
    app = make_app(settings={"EXTRA_PREFIXES": {"ex": EX}})
    stage = derived_stage(ENTITIES, ex("onto"), "Onto", names=NAMES, annotation_values=VALUES, curies=True)
    with TestClient(app) as client:
        app.state.jobs.register(JobStage.PRE_CACHING, stage)
        client.call(app.state.jobs.start)
        client.call(app.state.jobs.wait)
        [result] = get(client, "search", q="ex:Top")["items"]
        assert result | {"name": None} == {
            "iri": ex("Top"),
            "name": None,
            "href": "/Top",
            "deprecated": False,
            "curie": "ex:Top",
            "types": ["class"],
            "undeclared": False,
            "value": "ex:Top",
            "language": None,
            "property": None,
            "matched_by": "curie",
            "exact": True,
        }
        assert get(client, "search", q=ex("Top"))["items"][0]["matched_by"] == "iri"
        assert get(client, "search", q="ex:To")["items"] == []
        completed = get(client, "search", q="ex:To", match="all")["items"]
        assert [(item["value"], item["exact"]) for item in completed][:1] == [("ex:Top", False)]

"""The JSON API (U-42; DESIGN.md §2.13, JSON API): routes under `/{RESERVED_PREFIX}/api/v1/`.

Each read-only route returns, as JSON, the data an HTML page shows, from the functions that page uses. `info`,
`ontology` and the docs are public; the rest need an API token, or the session of a user or admin
(`browl.api_tokens.require_api_access`), and `caches`, `users` and `users/tokens` an admin's (`require_admin_access`).
An entity is named by its IRI in the query string. `mentions` is a POST, though it only reads, as a text can be too long
for a query string. Errors are JSON, `{"detail": …}`: an unknown IRI is 404, a bad parameter 400 (`validation_error`),
an unexpected error 500 (`server_error`). While no ontology is ready, the site gate answers every route but `info`, the
docs and `users` with 503 (`browl.pages.unavailable_json`). Responses carry
`Access-Control-Allow-Origin: *`, without credentials (`ApiCors`), unless `AUTH_DISABLED`, when the API needs no token.
"""

import asyncio
import itertools
import logging
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.routing import iter_route_contexts
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

import browl
from browl import caches, enums
from browl.accounts import AccountStore, AlreadyListedError, NotAllowedError, NotAUserError, SeedAdminError
from browl.admin import with_root_server
from browl.api_mentions import read_mentions
from browl.api_models import (
    API_TITLE,
    BAD_PARAMETER_FIELDS,
    MAX_BAD_PARAMETERS,
    AnnotationsPanel,
    AnyListedEntity,
    AxiomCountKind,
    CacheStats,
    CommonMatch,
    CreatedToken,
    EmailAddress,
    EntityAxioms,
    EntityHeader,
    EntityType,
    ErrorMessage,
    FunctionCacheStats,
    Hierarchy,
    HierarchyNode,
    Individual,
    IndividualTypes,
    Info,
    ListedIndividual,
    MatchedBy,
    Mentions,
    MentionsRequest,
    NewToken,
    NewUser,
    Ontology,
    OWLEntityType,
    Page,
    PageCacheStats,
    Parents,
    PropertyRef,
    SearchableProperty,
    SearchPage,
    SearchResult,
    SubjectUsagePage,
    UsageGroup,
    UsagePage,
    User,
    UserToken,
    annotations_panel,
    api_value,
    axiom_iris,
    axiom_sections,
    bad_parameters_as_400,
    entity_list_page,
    entity_refs,
    hierarchy_node,
    left_out,
    linked,
    named_unions,
)
from browl.api_tokens import (
    MAX_TOKEN_ID,
    MAX_TOKENS,
    ONLY_ADMINS,
    DuplicateLabelError,
    TokenStore,
    TooManyTokensError,
    acting_account,
    forbidden,
    requester,
    require_admin_access,
    require_api_access,
)
from browl.derived import Entity, entities_with_iri, read_meta, ready_generation
from browl.download import DOWNLOAD_PATH
from browl.entity_lists import EntityList, list_total, read_list_page
from browl.entity_rdf import RDF_PATH
from browl.fuseki import SparqlError
from browl.hierarchy import (
    CHILD_PAGE,
    MAX_ANCESTORS,
    node_ids,
    read_ancestors_of,
    read_children,
    read_node,
    read_nodes,
)
from browl.hierarchy_column import fetch_types
from browl.home import read_home
from browl.individuals import PAGE_MEMBERS, member_count, read_member_page
from browl.jobs import JobState
from browl.links import EntityLink, entity_name, read_entity_links
from browl.loading import dataset_name
from browl.names import name_properties, normalize
from browl.overview import read_annotations_panel, read_axioms_panel, read_equivalents
from browl.page_cache import PageCache, clear_page_cache
from browl.pager import PageNotFoundError, page_count
from browl.pages import (
    API_PATH,
    TREES,
    TreePage,
    api_access_url,
    app_path,
    is_api,
    is_under_any,
    links_root,
    read_derived,
)
from browl.rdf import IRI, RDFSyntaxError
from browl.render import Renderer
from browl.routes import router_path
from browl.search import MAX_COUNT, MAX_LIMIT, MAX_OFFSET, SearchBackend, SearchQuery, encodable
from browl.search_page import PAGE_SIZE as SEARCH_PAGE
from browl.search_page import PropertyChoice, empty_choices, property_choices, read_ids
from browl.settings import Settings
from browl.swagger_ui import swagger_ui_html
from browl.usage_tab import PAGE_USAGES, POLL_S, UsageTab, read_usage_tab
from browl.usages import OneSubject, ready_store

logger = logging.getLogger(__name__)

VERSION_PATH = f"{API_PATH}/v1"
"""The API's path under the reserved prefix: its version 1."""

MAX_CHILD_PAGE = 1_000
"""The largest `page_size` of a page of children or roots."""

USAGE_PAGE = 25
"""The default `page_size` of a page of usages, which counts subjects."""

MAX_USAGE_PAGE = 100
"""The largest `page_size` of a page of usages, which counts subjects; each lists at most `PAGE_USAGES` usages."""

MAX_SUBJECT_USAGE_PAGE = 500
"""The largest `page_size` of a page of one subject's usages; the default is `PAGE_USAGES`, as `entity/usage` lists."""

MAX_MEMBER_PAGE = 500
"""The largest `page_size` of a page of a class's individuals; `individuals`, an entity list, has `MAX_LIST_PAGE`."""

LIST_PAGE = 100
"""The default `page_size` of a page of entities."""

MAX_LIST_PAGE = 1_000
"""The largest `page_size` of a page of entities."""

MAX_LIST_QUERY_CHARS = 200
"""The longest `q` of a list of entities. What limits a search's cost is its words (`browl.entity_lists.list_total`)."""

MAX_NODE_EQUIVALENTS = 100
"""The most other members of its equivalence group a hierarchy node lists; it counts them all."""

MAX_SEARCH_PROPERTIES = 100
"""The most `property=` values a search takes."""

MAX_PAGE = 1_000_000_000
"""The largest `page` any paged route takes: far past any ontology's last, but small enough to keep offsets in range."""

MAX_BODY_BYTES = 4096
"""The largest request body the admin routes accept: an email address and a label, with room to spare."""

MENTIONS_PATH = f"{VERSION_PATH}/mentions"
"""The route that finds the entities a text mentions, under the reserved prefix."""

MAX_ESCAPED_CHAR_BYTES = 12
"""The most bytes a character takes in JSON: escaped as two UTF-16 code units, as in `\\ud83d\\ude00`."""

MENTIONS_OPTIONS_BYTES = 64 * 1024
"""The most bytes a request for a text's mentions may take besides the text, such as the properties' IRIs."""

PAGE_CACHE: Final = "page"
"""The page cache's name in the caches' statistics (`cache_stats`)."""

UNGATED_PATHS = ("info", "docs", "openapi.json", "users")
"""The routes under `VERSION_PATH`, with those below each, that the site gate lets through while no ontology is ready.

Managing users needs no ontology, as on the admin pages.
"""

TAG_ORDER = ("Download", "Public", "Ontology", "Admin")
"""The order of the API docs' sections: the public downloads first, as what most visitors look for."""

_API_DESCRIPTION = """\
Use this API to read the ontology that this site serves. You can search it, list its entities, and get the details of \
any entity, such as its annotations, axioms, parents and usages. Responses are in JSON.

You can also download the whole ontology, or the RDF of a single entity, in several formats.

**Access:** The routes under "Public" and "Download" are open to everyone. For the others, sign in to this site in \
your browser, or send an API token with each request, in the header `Authorization: Bearer <your token>`. You can \
create a token on the API tokens page. An admin can also create one for you. [API access]({api_access}) says how to \
get access.

**Admin routes:** The routes under "Admin" are only for admins. They manage users and API tokens, and report on and \
clear browl's caches. To use them with a token, it must be a read/write token.
"""
"""What the API docs say first, in Markdown, but for the API access page's URL, `{api_access}`: an absolute one, as
clients may keep the schema. It names the sections as `TAG_ORDER` does."""

_PREFLIGHT_MAX_AGE_S = 600
"""How long a browser may keep a preflight request's answer."""

_GROUP_NAMES = MAX_NODE_EQUIVALENTS + 1
"""The `group_names` of the hierarchy's reads (`browl.hierarchy.read_nodes`), which count the representative."""

_TREES = {Hierarchy(tree.slug): tree for tree in TREES}
"""Each hierarchy's tree page, by its slug as the API names it."""


public = APIRouter(prefix=f"/{VERSION_PATH}", tags=["Public"])
"""The routes anyone may use."""

router = APIRouter(prefix=f"/{VERSION_PATH}", tags=["Ontology"], dependencies=[Depends(require_api_access)])
"""The routes that need an API token, or the session of a user or admin."""

_LIST_ROUTES = (
    ("classes", OWLEntityType.CLASS, "classes", ""),
    ("object-properties", OWLEntityType.OBJECT_PROPERTY, "object properties", ""),
    ("data-properties", OWLEntityType.DATA_PROPERTY, "data properties", ""),
    (
        "annotation-properties",
        OWLEntityType.ANNOTATION_PROPERTY,
        "annotation properties",
        (
            " Those it uses but doesn't declare are listed and counted too. All but OWL's built-in ones, such as"
            " `rdfs:label`, are marked `undeclared`, and `ontology` leaves them out of its `entity_counts`."
        ),
    ),
    (
        "datatypes",
        OWLEntityType.DATATYPE,
        "declared datatypes",
        (
            " They're those declared in the ontology as served: a reasoning run, or an upload in functional syntax,"
            " also declares those the ontology only uses, such as `xsd:date`. A datatype has no page, so its `href` is"
            " null unless its IRI has one as another type."
        ),
    ),
    (
        "individuals",
        OWLEntityType.NAMED_INDIVIDUAL,
        "named individuals",
        " Each has the first few classes it's an instance of in `class_types`; `individual/types` gives them all.",
    ),
)
"""Each OWL entity type's own list route: its path, the type, and for its docs, what it lists, and a note."""

# An `IRI`, so a malformed one is a bad parameter (400, `validation_error`), and the schema gives its format; one that
# names no entity is a 404.
IRIParam = Annotated[IRI, Query(description="The entity's IRI.")]
PageParam = Annotated[int, Query(ge=1, le=MAX_PAGE, description="The page's number, from 1.")]
ChildPageSize = Annotated[int, Query(ge=1, le=MAX_CHILD_PAGE, description="How many nodes a page holds.")]
DeprecatedParam = Annotated[
    bool | None,
    Field(description="`true`: only deprecated entities; `false`: only those that aren't. Both if left out."),
]
MemberPageSize = Annotated[int, Query(ge=1, le=MAX_MEMBER_PAGE, description="How many individuals a page holds.")]
HierarchyParam = Annotated[
    Hierarchy | None,
    Query(
        description="The hierarchy. Left out, the hierarchy of the entity's type; an IRI with types in several"
        " (punning) must choose."
    ),
]


def _list_text(text: str | None) -> str | None:
    """Return a list's `q`, normalized.

    Raises:
        ValueError: It isn't valid Unicode, or nothing is left of it, so it would filter nothing.
    """
    if text is None:
        return None
    normalized = normalize(encodable(text))
    if not normalized:
        raise ValueError("the text is blank; leave q out to list every entity")
    return normalized


class ListParams(BaseModel):
    """The parameters of every entity list. Any other is refused, such as a misspelled filter, not ignored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    q: Annotated[
        str | None,
        Field(
            max_length=MAX_LIST_QUERY_CHARS,
            description="List only entities whose name, or a word in it, starts with this text, ignoring case and"
            " accents. They're still in name order, not by how well they match.",
        ),
        AfterValidator(_list_text),
    ] = None
    deprecated: DeprecatedParam = None
    page: PageParam = 1
    page_size: Annotated[int, Field(ge=1, le=MAX_LIST_PAGE, description="How many entities a page holds.")] = LIST_PAGE


class EntitiesParams(ListParams):
    """The parameters of the list of entities of any type."""

    type: list[OWLEntityType] | None = Field(
        default=None, description="The entity types to list, e.g. `class` or `object-property`; all if none."
    )


class SubjectUsageParams(BaseModel):
    """The parameters of a page of one subject's usages.

    Any other is refused: `subject` misspelled would otherwise get the usages with no single subject.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    iri: IRI = Field(description="The IRI of the entity that's used.")
    subject: IRI | None = Field(
        default=None,
        description="The IRI of the subject whose usages to give, as `entity/usage` has it. Leave it out for the"
        " usages with no single subject, whose `subject` is null there.",
    )
    page: PageParam = 1
    page_size: Annotated[int, Field(ge=1, le=MAX_SUBJECT_USAGE_PAGE, description="How many usages a page holds.")] = (
        PAGE_USAGES
    )


@public.get("/info")
async def info() -> Info:
    """Return browl's name and version."""
    return Info(name="browl", version=browl.__version__)


@public.get(router_path("ontology", public.prefix))
async def ontology(request: Request) -> Ontology:
    """Return the served ontology's metadata, counts, prefixes, imports and annotations, as its home page shows them.

    Its `entity_counts` also count the declared datatypes, which the home page doesn't: those `datatypes` lists.
    """
    state = await request.app.state.jobs.current()
    datatypes = EntityList(frozenset([enums.EntityKind.DATATYPE]))
    meta, datatype_count = await read_derived(
        request, lambda connection: (read_meta(connection), list_total(connection, datatypes)), state
    )
    home = await read_home(request, state, meta)
    entity_counts = {api_value(OWLEntityType, kind): count for kind, count in home.entity_counts.items()}
    if datatype_count:
        entity_counts[OWLEntityType.DATATYPE] = datatype_count
    return Ontology(
        meta=home.meta,
        entity_counts=entity_counts,
        axiom_counts={api_value(AxiomCountKind, kind): count for kind, count in home.axiom_counts.items()},
        prefixes=home.prefixes,
        prefix_count=home.prefix_count,
        triples=home.triples,
        imports=None if home.imports is None else list(home.imports),
        annotations=annotations_panel(home.annotations, home.links),
        downloads=list(home.downloads),
    )


@public.get("/openapi.json", include_in_schema=False)
async def api_openapi(request: Request) -> JSONResponse:
    """Return the OpenAPI schema of the API's routes alone."""
    schema: dict[str, Any] | None = getattr(request.app.state, "api_openapi", None)
    if schema is None:
        reserved = request.app.state.settings.reserved_prefix
        prefixes = [f"/{reserved}/{VERSION_PATH}", f"/{reserved}/{DOWNLOAD_PATH}", f"/{reserved}/{RDF_PATH}"]
        routes = [
            context
            for context in iter_route_contexts(request.app.routes)
            if context.path_format is not None and is_under_any(context.path_format, prefixes)
        ]
        schema = request.app.state.api_openapi = bad_parameters_as_400(
            named_unions(
                get_openapi(
                    title=API_TITLE,
                    version=browl.__version__,
                    description=_API_DESCRIPTION.format(api_access=api_access_url(request.app)),
                    routes=routes,
                    tags=[{"name": name} for name in TAG_ORDER],
                )
            ),
            f"/{reserved}/{API_PATH}",  # as `is_api` has it
        )
    return JSONResponse(with_root_server(schema, request))


@public.get("/docs", include_in_schema=False)
async def api_swagger_ui(request: Request) -> HTMLResponse:
    """Show the API's docs in Swagger UI."""
    return swagger_ui_html(request, openapi_url=request.url_for("api_openapi").path, title=f"{API_TITLE} - Swagger UI")


def _not_found(iri: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"No entity has the IRI {iri!r}.")


def _bad(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, detail)


def _unreadable(what: str) -> HTTPException:
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"The {what} couldn't be read just now.")


def _page_past(page: int) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"Page {page} is past the last.")


async def _entities(request: Request, state: JobState, iri: str) -> list[Entity]:
    """Return an IRI's entities, one per type.

    Raises:
        HTTPException: 404, there are none.
    """
    entities = await read_derived(request, lambda connection: entities_with_iri(connection, iri), state)
    if not entities:
        raise _not_found(iri)
    return entities


def _trees_of(entities: Sequence[Entity]) -> list[TreePage]:
    types = {entity.type for entity in entities}
    return [tree for tree in TREES if tree.hierarchy in types]


def _slugs(trees: Sequence[TreePage]) -> str:
    return ", ".join(tree.slug for tree in trees)


def choose_hierarchy(entities: Sequence[Entity], hierarchy: Hierarchy | None) -> TreePage:
    """Return the hierarchy a request asks for, given its IRI's entities, else the one its type is in.

    Raises:
        HTTPException: 400, the IRI isn't in the hierarchy asked for; or none is asked for, and the IRI is in none, or
            in several (punning).
    """
    trees = _trees_of(entities)
    if hierarchy is None:
        if len(trees) == 1:
            return trees[0]
        if not trees:
            raise _bad("The entity is in no hierarchy. An individual's types are at individual/types.")
        raise _bad(f"The entity is in several hierarchies; choose one with hierarchy=: {_slugs(trees)}.")
    tree = _TREES[hierarchy]
    if tree not in trees:
        raise _bad(f"The entity isn't in the {hierarchy} hierarchy; it's in: {_slugs(trees) or 'none'}.")
    return tree


@router.get("/entity")
async def entity(request: Request, iri: IRIParam) -> EntityHeader:
    """Return an entity's page header: IRI, CURIE, name, types and equivalent entities."""
    state = await request.app.state.jobs.current()
    entities = await _entities(request, state, iri)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> EntityHeader:
        equivalents, more = read_equivalents(connection, iri)
        links = read_entity_links(connection, [iri, *equivalents], prefix, root)
        first = entities[0]
        return EntityHeader(
            iri=iri,
            curie=first.curie,
            name=entity_name(first),
            href=links[iri].href,
            deprecated=first.deprecated,
            types=[api_value(EntityType, entity.type) for entity in entities],
            undeclared=any(entity.undeclared for entity in entities),
            equivalents=linked(sorted(equivalents, key=lambda each: links[each].name.casefold()), links),
            more_equivalents=more,
        )

    return await read_derived(request, read, state)


@router.get("/entity/annotations")
async def entity_annotations(request: Request, iri: IRIParam) -> AnnotationsPanel:
    """Return an entity's annotations panel: its annotations by property, with their axiom annotations."""
    state = await request.app.state.jobs.current()
    await _entities(request, state, iri)
    return annotations_panel(*await read_annotations_panel(request, state, iri))


@router.get("/entity/axioms")
async def entity_axioms(request: Request, iri: IRIParam) -> EntityAxioms:
    """Return an entity's logical-axioms panel, by section (SubClass Of, Equivalent To, …), each axiom whole.

    An individual's property assertions are in its sections, by property.
    """
    state = await request.app.state.jobs.current()
    entities = await _entities(request, state, iri)
    individual = any(entity.type == enums.EntityType.NAMED_INDIVIDUAL for entity in entities)
    panel, links = await read_axioms_panel(request, state, iri, individual=individual)
    sections, refs = (None, {}) if panel.groups is None else axiom_sections(panel.groups, links)
    return EntityAxioms(
        iri=iri,
        sections=sections,
        too_many=panel.too_many,
        more_equivalents=panel.more_equivalents,
        annotations_left_out=left_out(panel.annotations_left_out),
        entities=refs,
    )


@router.get("/entity/parents")
async def entity_parents(request: Request, iri: IRIParam, hierarchy: HierarchyParam = None) -> Parents:
    """Return an entity's direct parents in a hierarchy, with their child and descendant counts, unpaged.

    At most `MAX_ANCESTORS`; `more` says if there are others.
    """
    state = await request.app.state.jobs.current()
    tree = choose_hierarchy(await _entities(request, state, iri), hierarchy)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> Parents | None:
        node = node_ids(connection, tree.hierarchy, [iri]).get(iri)
        if node is None:
            return None
        # The node, then its parents, first in the walk: one more than the cap tells whether there are more.
        parents = read_ancestors_of(connection, tree.hierarchy, [node], MAX_ANCESTORS + 2).get(node, [])
        nodes = read_nodes(connection, tree.hierarchy, parents[:MAX_ANCESTORS], prefix, root, _GROUP_NAMES)
        return Parents(
            iri=iri,
            hierarchy=Hierarchy(tree.slug),
            parents=[hierarchy_node(each) for each in nodes],
            more=len(parents) > MAX_ANCESTORS,
        )

    found = await read_derived(request, read, state)
    if found is None:
        raise _bad(f"The entity isn't in the {tree.slug} hierarchy.")
    return found


def _child_page(page: int, page_size: int, total: int, nodes: list[HierarchyNode]) -> Page[HierarchyNode]:
    if page > page_count(total, page_size):
        raise _page_past(page)
    return Page[HierarchyNode](page=page, page_size=page_size, total=total, items=nodes)


@router.get("/entity/children")
async def entity_children(
    request: Request,
    iri: IRIParam,
    hierarchy: HierarchyParam = None,
    page: PageParam = 1,
    page_size: ChildPageSize = CHILD_PAGE,
) -> Page[HierarchyNode]:
    """Return a page of an entity's direct children in a hierarchy, by name, with their counts.

    A class's children are its subclasses; its members are at class/individuals.
    """
    state = await request.app.state.jobs.current()
    tree = choose_hierarchy(await _entities(request, state, iri), hierarchy)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> tuple[int, list[HierarchyNode]] | None:
        node_id = node_ids(connection, tree.hierarchy, [iri]).get(iri)
        node = None if node_id is None else read_node(connection, tree.hierarchy, node_id, prefix, root)
        if node is None:
            return None
        offset = (page - 1) * page_size
        children = read_children(connection, tree.hierarchy, node, prefix, root, offset, page_size, _GROUP_NAMES)
        return children.total, [hierarchy_node(each) for each in children.nodes]

    found = await read_derived(request, read, state)
    if found is None:
        raise _bad(f"The entity isn't in the {tree.slug} hierarchy.")
    return _child_page(page, page_size, *found)


@router.get("/tree/{hierarchy}/roots")
async def tree_roots(
    request: Request, hierarchy: Hierarchy, page: PageParam = 1, page_size: ChildPageSize = CHILD_PAGE
) -> Page[HierarchyNode]:
    """Return a page of a hierarchy's roots, by name, with their counts."""
    tree = _TREES[hierarchy]
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> tuple[int, list[HierarchyNode]]:
        offset = (page - 1) * page_size
        roots = read_children(connection, tree.hierarchy, None, prefix, root, offset, page_size, _GROUP_NAMES)
        return roots.total, [hierarchy_node(each) for each in roots.nodes]

    return _child_page(page, page_size, *await read_derived(request, read))


async def _usage_tab(
    request: Request,
    iri: IRI,
    page: int,
    page_size: int,
    per_subject: int | None = None,
    only: OneSubject | None = None,
) -> UsageTab:
    """Return a page of an entity's usages (`browl.usage_tab.read_usage_tab`), whose `groups` and `count` aren't None.

    Raises:
        HTTPException: 404, no entity has the IRI, or the page is past the last; 503, the usages wait for the usage
            table; 500, they can't be given.
    """
    state = await request.app.state.jobs.current()
    await _entities(request, state, iri)
    try:
        usage = await read_usage_tab(request, state, iri, page, page_size, per_subject, only)
    except PageNotFoundError as error:
        raise _page_past(page) from error
    if usage.preparing:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The entity's usages are being prepared. Try again shortly.",
            headers={"Retry-After": str(POLL_S)},
        )
    if usage.too_many:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "The page's usages are too large to give.")
    if usage.table_failed:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "The entity has too many usages to list without the usage table, which isn't available.",
        )
    if usage.groups is None or usage.count is None:
        raise _unreadable("usages")
    return usage


def _subject_link(subject: IRI | None, links: Mapping[IRI, EntityLink]) -> EntityLink | None:
    return None if subject is None else linked([subject], links)[0]


@router.get("/entity/usage")
async def entity_usage(
    request: Request,
    iri: IRIParam,
    page: PageParam = 1,
    page_size: Annotated[
        int, Query(ge=1, le=MAX_USAGE_PAGE, description="How many subjects a page holds, each with its usages.")
    ] = USAGE_PAGE,
) -> UsagePage:
    """Return a page of an entity's Usage tab: the axioms of other entities that mention it, by subject.

    A page holds `page_size` subjects, by name, those with no single subject as one, each with how many usages it has
    and the axioms of its first `PAGE_USAGES`; `more` says if it has others, which `entity/usage/subject` gives. An
    entity with very many usages may wait for the usage table's build after a load: 503, with `Retry-After`. If there's
    no table to wait for, they can't be listed: 500.
    """
    usage = await _usage_tab(request, iri, page, page_size, per_subject=PAGE_USAGES)
    assert usage.groups is not None and usage.count is not None and usage.subjects is not None  # read by subject
    links = usage.links
    groups = []
    for group in usage.groups:
        assert group.usages is not None  # each has it, read by subject
        groups.append(
            UsageGroup(
                subject=_subject_link(group.subject, links),
                usages=group.usages,
                more=group.usages > PAGE_USAGES,
                axioms=list(group.axioms),
            )
        )
    return UsagePage(
        page=page,
        page_size=page_size,
        total=usage.subjects,
        items=groups,
        usages=usage.count,
        annotations_left_out=left_out(usage.annotations_left_out),
        entities=entity_refs(axiom_iris(axiom for group in groups for axiom in group.axioms), links),
    )


@router.get("/entity/usage/subject")
async def entity_usage_subject(request: Request, params: Annotated[SubjectUsageParams, Query()]) -> SubjectUsagePage:
    """Return a page of one subject's usages of an entity: the subject's axioms that mention it.

    Use it for a subject whose `more` is true in `entity/usage`. The usages are in the same order, so with the default
    `page_size` the first page has the axioms given there, and the next pages have the rest. Within a page, the axioms
    are sorted by kind and text.

    Use `total` to tell which page is the last, not the number of `items`. Usages that state the same axiom, each with
    blank nodes of its own, are one item on a page, so any page may have fewer items than `page_size`.

    Without `subject`, they're the usages with no single subject. A subject that doesn't use the entity has none: an
    empty page, whose `total` is 0. An entity with very many usages may wait for the usage table's build after a load:
    503, with `Retry-After`.
    """
    only = OneSubject(params.subject)
    usage = await _usage_tab(request, params.iri, params.page, params.page_size, only=only)
    assert usage.groups is not None and usage.listed is not None  # read by usage
    axioms = [axiom for group in usage.groups for axiom in group.axioms]
    return SubjectUsagePage(
        page=params.page,
        page_size=params.page_size,
        total=usage.listed,
        items=axioms,
        subject=_subject_link(params.subject, usage.links),
        annotations_left_out=left_out(usage.annotations_left_out),
        entities=entity_refs(axiom_iris(axioms), usage.links),
    )


@router.get("/class/individuals")
async def class_individuals(
    request: Request, iri: IRIParam, page: PageParam = 1, page_size: MemberPageSize = PAGE_MEMBERS
) -> Page[Individual]:
    """Return a page of a class's Individuals tab: its named individuals, by name, each with some other types."""
    state = await request.app.state.jobs.current()
    entities = await _entities(request, state, iri)
    class_ = next((each for each in entities if each.type == enums.EntityType.CLASS), None)
    if class_ is None:
        raise _bad("The entity isn't a class.")
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> Page[Individual]:
        count = member_count(connection, class_.id)
        members = read_member_page(connection, class_.id, page, prefix, root, count, page_size)
        links = members.links
        items = [
            Individual(
                iri=member.iri,
                name=links[member.iri].name,
                href=links[member.iri].href,
                deprecated=links[member.iri].deprecated,
                types=linked(member.types, links),
                more_types=member.more_types,
            )
            for member in members.members
        ]
        return Page[Individual](page=page, page_size=page_size, total=count, items=items)

    try:
        return await read_derived(request, read, state)
    except PageNotFoundError as error:
        raise _page_past(page) from error


async def _entity_list(request: Request, params: ListParams, types: Collection[OWLEntityType]) -> Page[AnyListedEntity]:
    """Return a page of the entities of these types: what every list route does.

    Raises:
        HTTPException: 404, the page is past the last.
    """
    listed = EntityList(frozenset(enums.EntityKind[each.name] for each in types), params.q, params.deprecated)
    prefix, root = links_root(request)
    try:
        found = await read_derived(
            request, lambda connection: read_list_page(connection, listed, params.page, params.page_size, prefix, root)
        )
    except PageNotFoundError as error:
        raise _page_past(params.page) from error
    return entity_list_page(found, params.page, params.page_size)


@router.get("/entities")
async def entities(request: Request, params: Annotated[EntitiesParams, Query()]) -> Page[AnyListedEntity]:
    """Return a page of the ontology's entities of any type, or of the types given, by name.

    `total` is the exact number of entities in the whole list, with or without `q` and `deprecated`. A page past the
    last is a 404. Each type has a route of its own too: `classes`, `object-properties`, `data-properties`,
    `annotation-properties`, `datatypes` and `individuals`.

    Listed are the declared entities, and the annotation properties used without a declaration. An entity of several
    types is listed, and counted, once. For the best matches of some text, in any annotation, use `search`.
    """
    return await _entity_list(request, params, params.type or tuple(OWLEntityType))


def _add_list_route(path: str, type_: OWLEntityType, what: str, note: str = "") -> None:
    """Add a type's own list route: `entities` with its type fixed."""

    async def entities_of_type(request: Request, params: Annotated[ListParams, Query()]) -> Page[AnyListedEntity]:
        return await _entity_list(request, params, [type_])

    individuals = type_ is OWLEntityType.NAMED_INDIVIDUAL
    page: Any = Page[ListedIndividual] if individuals else Page[AnyListedEntity]
    router.add_api_route(
        f"/{path}",
        entities_of_type,
        methods=["GET"],
        name=path.replace("-", "_"),
        response_model=page,
        description=f"Return a page of the ontology's {what}, by name: the same as `entities` with `type={type_}`."
        f"{note}\n\n`total` is the exact number in the whole list, with or without `q` and `deprecated`. A page past"
        " the last is a 404.",
    )


for _path, _type, _what, _note in _LIST_ROUTES:
    _add_list_route(_path, _type, _what, _note)


@router.get("/individual/types")
async def individual_types(request: Request, iri: IRIParam) -> IndividualTypes:
    """Return an individual's direct named types, as its hierarchy column reads them; at most `MAX_ANCESTORS`."""
    state = await request.app.state.jobs.current()
    entities = await _entities(request, state, iri)
    if not any(each.type == enums.EntityType.NAMED_INDIVIDUAL for each in entities):
        raise _bad("The entity isn't a named individual.")
    generation, graphs = ready_store(state)
    try:
        types = await fetch_types(request.app.state.sparql, dataset_name(generation), iri, graphs)
    except (SparqlError, RDFSyntaxError) as error:
        raise _unreadable("types") from error
    prefix, root = links_root(request)
    links = await read_derived(
        request, lambda connection: read_entity_links(connection, types.iris, prefix, root), state
    )
    return IndividualTypes(iri=iri, types=linked(types.iris, links), more=types.more)


class SearchablePropertiesParams(BaseModel):
    """The parameters of the list of searchable properties. Any other is refused, such as a misspelled one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    by_default: bool | None = Field(
        default=None,
        description="`true`: only the properties `search` searches when it's given no `property=`; `false`: only"
        " the others. Both if left out.",
    )
    include_empty: bool = Field(
        default=False,
        description="Whether to also list, last, the ontology's annotation properties that have no text on any"
        " entity. `search` accepts them, but finds no values of them. They may still be used: their values may be"
        " IRIs or dates, or be on axioms.",
    )


async def _searchable(
    request: Request, state: JobState, names: Mapping[str, str], include_empty: bool
) -> list[PropertyChoice]:
    """Return the properties `search` finds values of, as the web search offers them, and then the empty ones if asked.

    `search` accepts them all.
    """
    backend: SearchBackend = request.app.state.search
    known = await backend.properties(ready_generation(state), list(names))
    choices = property_choices(known, names, ())
    if include_empty:
        choices += await read_derived(request, lambda connection: empty_choices(connection, known, names), state)
    return choices


class SearchParams(BaseModel):
    """The parameters of a search. Any other is refused, such as a misspelled filter, not ignored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    q: str = Field(description="The text to find. To list entities without one, use `entities`.")
    match: Literal["exact", "all"] = Field(
        default="exact",
        description="`exact`: values that are the whole text, ignoring case and accents; `all` adds values, or"
        " their later words, that start with it, as the web search shows.",
    )
    type: list[EntityType] | None = Field(
        default=None, description="The entity types to find, e.g. `class` or `object-property`; all if none."
    )
    property: Annotated[
        list[IRI] | None,
        Field(
            description="The properties to search, by IRI, from those that `search/properties` lists. If none is given,"
            " those it marks `by_default` are searched.",
            max_length=MAX_SEARCH_PROPERTIES,
        ),
    ] = None
    values: Literal["all", "direct"] = Field(
        default="all", description="`direct`: without values entailed by sub-properties."
    )
    deprecated: DeprecatedParam = None
    page: PageParam = 1
    page_size: Annotated[int, Field(ge=1, le=MAX_LIMIT, description="How many results a page holds.")] = SEARCH_PAGE


@router.get("/search")
async def search(request: Request, params: Annotated[SearchParams, Query()]) -> SearchPage:
    """Return a page of search results, best first, each with the value and property it matched through.

    An entity whose IRI or CURIE the query is comes first. With `match=all`, the entities whose CURIEs start with it
    follow the exact matches; after the value matches come those whose CURIE's local part starts with it, then, for a
    query without a colon, those whose CURIE's prefix does.

    A search needs text: `entities`, and each type's own route, list entities without any, such as every deprecated
    one, in name order.

    The total counts at most `MAX_COUNT` results, and paging stops `MAX_OFFSET` results deep.
    """
    offset = (params.page - 1) * params.page_size
    if offset > MAX_OFFSET:
        raise _bad(f"Search can't page past its first {MAX_OFFSET} results.")
    settings: Settings = request.app.state.settings
    names = name_properties(settings)
    chosen = frozenset(params.property or ())
    try:
        query = SearchQuery(
            params.q,
            types=frozenset(api_value(enums.EntityType, each) for each in params.type or ()) or None,
            properties=chosen or None,
            order=tuple(names),
            entailed=params.values == "all",
            deprecated=params.deprecated,
            exact=params.match == "exact",
            limit=params.page_size,
            offset=offset,
            count_to=MAX_COUNT,
        )
    except ValidationError as error:
        raise _bad("The query isn't valid: too long, or not valid Unicode.") from error
    state = await request.app.state.jobs.current()
    generation = ready_generation(state)
    backend: SearchBackend = request.app.state.search
    labels = {each.iri: each.label for each in await _searchable(request, state, names, include_empty=bool(chosen))}
    if unknown := sorted(chosen - set(labels)):
        raise _bad(f"Search has no such property: {', '.join(unknown)}.")
    results = await backend.search(generation, query)
    count = 0 if results.count is None or not normalize(params.q) else results.count
    exact = count < MAX_COUNT
    if exact and params.page > page_count(count, params.page_size):
        raise _page_past(params.page)
    prefix, root = links_root(request)
    iris = [hit.iri for hit in results.hits]
    links, ids = await read_derived(
        request,
        lambda connection: (read_entity_links(connection, iris, prefix, root), read_ids(connection, iris)),
        state,
    )

    def ref(iri: IRI) -> PropertyRef:
        return PropertyRef(iri=iri, name=labels.get(iri, iri))

    items = [
        SearchResult(
            iri=hit.iri,
            name=links[hit.iri].name,
            href=links[hit.iri].href,
            deprecated=links[hit.iri].deprecated,
            curie=ids[hit.iri].curie,
            types=[api_value(EntityType, each) for each in hit.types],
            undeclared=ids[hit.iri].undeclared,
            value=hit.value,
            language=hit.language,
            property=None if hit.property is None else ref(hit.property),
            matched_by=api_value(MatchedBy, hit.by),
            exact=hit.exact,
        )
        for hit in results.hits
    ]
    common = [
        CommonMatch(
            value=found.value,
            property=ref(found.property),
            type_counts={api_value(EntityType, kind): count for kind, count, _ in found.counts},
            exact=found.exact,
        )
        for found in results.common
    ]
    return SearchPage(
        page=params.page, page_size=params.page_size, total=count, total_exact=exact, items=items, common=common
    )


@router.get("/search/properties")
async def searchable_properties(
    request: Request, params: Annotated[SearchablePropertiesParams, Query()]
) -> list[SearchableProperty]:
    """Return the properties that `search` can search in this ontology, whose IRIs its `property=` takes.

    They're the annotation properties with short text, such as names, synonyms and IDs, and any other property that
    entities' names come from. They're in the order the Advanced search page lists them.

    `search` also accepts annotation properties that have no text on any entity, though it finds no values of them. Add
    `include_empty=true` to list those too. It refuses any other property, including those with long text, such as
    definitions and comments, which it can't search yet.
    """
    state = await request.app.state.jobs.current()
    names = name_properties(request.app.state.settings)
    return [
        SearchableProperty(
            iri=choice.iri,
            name=choice.label,
            by_default=choice.by_default,
            values=choice.values,
            sub_values=choice.sub_values,
        )
        for choice in await _searchable(request, state, names, params.include_empty)
        if params.by_default in (None, choice.by_default)
    ]


def mentions_router(max_chars: int) -> APIRouter:
    """Return the router of the route that finds a text's mentions, whose body limit depends on a setting.

    As for `admin`, FastAPI reads a body before it checks access, so the limit bounds what anyone can make it read.

    Args:
        max_chars: The longest text accepted (`MENTIONS_MAX_CHARS`). Every one fits in the body, however it's escaped.
    """
    limited = APIRouter(
        tags=["Ontology"],
        dependencies=[Depends(require_api_access)],
        max_body_size=max_chars * MAX_ESCAPED_CHAR_BYTES + MENTIONS_OPTIONS_BYTES,
    )

    @limited.post(
        f"/{MENTIONS_PATH}",
        response_model=Mentions,
        responses={
            status.HTTP_413_CONTENT_TOO_LARGE: {
                "model": ErrorMessage,
                "description": "The text is too long. For a request far over the limit, the answer is in plain text",
            },
            status.HTTP_503_SERVICE_UNAVAILABLE: {
                "model": ErrorMessage,
                "description": "No ontology is ready, or the server is busy with other long texts",
            },
        },
    )
    async def mentions(query: MentionsRequest, request: Request) -> Response:
        """Find the entities that a text mentions, by IRI, CURIE, ID or name. It changes nothing on the site.

        Each mention says where it is in the text as sent, so you can turn each into a link without searching the text
        again. They're found by the same rules as the links in definitions on this site's pages: whole words, ignoring
        accents, and case but for short names. Names match by their words alone, not by the text's meaning, so some
        matches are wrong. Each name's `confidence` and `stop_word` help you decide which to use.

        Unlike the pages' links by default, it finds deprecated entities too, where a mention names no current one,
        unless `deprecated` is false.
        """
        if len(query.text) > max_chars:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"The text has {len(query.text):,} characters; the most this site accepts is {max_chars:,}.",
            )
        return Response(await read_mentions(request, query), media_type="application/json")

    return limited


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


admin = APIRouter(
    prefix=f"/{VERSION_PATH}",
    tags=["Admin"],
    dependencies=[Depends(require_admin_access), Depends(_no_store)],
    max_body_size=MAX_BODY_BYTES,
)
"""The routes only admins may use: users, their tokens, and the caches (§2.13), whose answers aren't cached.

FastAPI reads a body before the dependencies run, so the cap bounds what anyone can make it read: over it, 413.
"""


@admin.get("/caches")
async def cache_stats(request: Request) -> list[CacheStats]:
    """Return the statistics of the app's in-process caches: the page cache, then cached functions by name. Admins only.

    Only the app process's caches are listed, not its render workers' (DESIGN.md §2.10). The page cache's statistics
    are reset when it's cleared, by a load or by `DELETE caches`, so a benchmark can start from zero. Each cache's
    `kind` says which statistics it has: a field its kind lacks is left out, and null means a limit isn't set.
    """
    page_cache: PageCache = request.app.state.page_cache
    stats = page_cache.cache_info()
    assert page_cache.maxentrybytes is not None  # set by `page_cache`
    page = PageCacheStats(
        name=PAGE_CACHE,
        hits=stats.hits,
        misses=stats.misses,
        maxsize=page_cache.maxsize,
        size=stats.currsize,
        bytes=page_cache.currbytes,
        maxbytes=page_cache.maxbytes,
        maxentrybytes=page_cache.maxentrybytes,
        rejected=page_cache.rejected,
        largest=page_cache.largest,
    )
    functions = [
        FunctionCacheStats(name=name, hits=info.hits, misses=info.misses, maxsize=info.maxsize, size=info.currsize)
        for name, cache in caches.registered().items()
        for info in [cache.cache_info()]
    ]
    return [page, *functions]


@admin.delete("/caches", status_code=status.HTTP_204_NO_CONTENT)
async def clear_caches(request: Request) -> None:
    """Clear the page cache, and the record of panels whose rendering failed, so they're rendered afresh. Admins only.

    In case a page is ever cached in a bad state, or a panel's rendering failed for a reason since fixed (DESIGN.md
    §2.10). A load clears both anyway.
    """
    clear_page_cache(request.app)
    renderer: Renderer = request.app.state.renderer
    renderer.failures.clear()
    logger.info("Cleared the page cache and the render failure record, for %s", requester(request))


def _needs_sign_in(request: Request) -> None:
    """Refuse a request about tokens while sign-in is off: none are used, made or revoked.

    Raises:
        HTTPException: 409, with `AUTH_DISABLED`.
    """
    settings: Settings = request.app.state.settings
    if settings.auth_disabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "Sign-in is off (AUTH_DISABLED), so the API uses no tokens.")


@contextmanager
def _refusals(request: Request) -> Iterator[None]:
    """Answer what the stores refuse in the block: 403, 404 or 409, saying why.

    An admin's address gets the answer that one with no role gets, but where it's to be added.

    Raises:
        HTTPException: The store refused.
    """
    try:
        yield
    except NotAllowedError as error:  # no longer an admin, though they were when the request's access was checked
        raise forbidden(request, ONLY_ADMINS, error.role) from error
    except NotAUserError as error:
        detail = f"{error.email} isn't a user's address. The API doesn't manage admins or their tokens."
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail) from error
    except (AlreadyListedError, SeedAdminError) as error:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{error.email} has access already.") from error
    except DuplicateLabelError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, "The user has a token with that label already.") from error
    except TooManyTokensError as error:
        detail = f"The user holds {MAX_TOKENS} tokens, the most allowed: revoke one first."
        raise HTTPException(status.HTTP_409_CONFLICT, detail) from error


def _errors(reasons: Mapping[int, str] = {}) -> dict[int | str, dict[str, Any]]:
    """Return the OpenAPI responses of an admin route's errors: 401 and 403, and its own reasons by status."""
    descriptions = {
        status.HTTP_401_UNAUTHORIZED: "No API token or session, or a token that isn't valid",
        status.HTTP_403_FORBIDDEN: "Not an admin's read/write token or session, or a session's request from another"
        " site",
        **reasons,
    }
    return {code: {"model": ErrorMessage, "description": text} for code, text in descriptions.items()}


_NOT_A_USER = "The address isn't a user's: it has no access, or it's an admin's"
_SIGN_IN_OFF = "Sign-in is off (`AUTH_DISABLED`), so there are no tokens"

# In the query string, not the path, as an IRI is: an address may hold a "/", which a path can't, even escaped.
EmailParam = Annotated[EmailAddress, Query(description="The user's email address, with any `+` written `%2B`.")]


@admin.get("/users", responses=_errors())
async def users(request: Request) -> list[User]:
    """Return the users who aren't admins, by email address. Admins only.

    Admins aren't listed: the API can't add, change or remove one.
    """
    accounts: AccountStore = request.app.state.accounts
    listed = await asyncio.to_thread(accounts.users)
    return [User(email=account.email, added_at=account.added_at) for account in listed]


@admin.post(
    "/users",
    status_code=status.HTTP_201_CREATED,
    responses=_errors({409: "The address has access already, as a user or an admin"}),
)
async def add_api_user(request: Request, new: NewUser) -> User:
    """Add a user by the email address of their Google account. Admins only.

    They can read the API at once: by signing in and creating a token, or with one created for them here.
    """
    accounts: AccountStore = request.app.state.accounts
    now = datetime.now(UTC)
    with _refusals(request):
        await asyncio.to_thread(accounts.add_user, new.email, acting_account(request), now)
    logger.info("User added: %s, as user, by %s", new.email, requester(request))
    return User(email=new.email, added_at=now)


@admin.delete(
    "/users",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_errors({404: _NOT_A_USER}),
)
async def remove_api_user(request: Request, email: EmailParam) -> None:
    """Remove a user, whose access ends at once, and delete their API tokens. Admins only."""
    accounts: AccountStore = request.app.state.accounts
    with _refusals(request):
        await asyncio.to_thread(accounts.remove_user, email, acting_account(request))
    logger.info("User removed: %s, by %s", email, requester(request))


@admin.get(
    "/users/tokens",
    dependencies=[Depends(_needs_sign_in)],
    responses=_errors({404: _NOT_A_USER, 409: _SIGN_IN_OFF}),
)
async def user_tokens(request: Request, email: EmailParam) -> list[UserToken]:
    """Return a user's API tokens, newest first, without the tokens themselves. Admins only."""
    tokens: TokenStore = request.app.state.api_tokens
    with _refusals(request):
        rows = await asyncio.to_thread(tokens.users_tokens, email)
    return [UserToken.model_validate(row) for row in rows]


@admin.post(
    "/users/tokens",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_needs_sign_in)],
    responses=_errors(
        {
            404: _NOT_A_USER,
            409: f"The user has a token with that label, or holds {MAX_TOKENS}, the most allowed; or sign-in is off"
            " (`AUTH_DISABLED`)",
        }
    ),
)
async def create_user_token(request: Request, new: NewToken) -> CreatedToken:
    """Create a read-only API token for a user, and return it, this once. Admins only.

    The token is the user's: they see it on their API tokens page and can revoke it, and it's deleted when they're
    removed.
    """
    tokens: TokenStore = request.app.state.api_tokens
    issuer = acting_account(request)
    assert issuer is not None  # sign-in is on, so an admin's session or token let the request in
    with _refusals(request):
        token, row = await asyncio.to_thread(tokens.create_for, new.email, issuer, new.label, datetime.now(UTC))
    logger.info("%s created by %s: %s", row, requester(request), row.type)
    return CreatedToken(**UserToken.model_validate(row).model_dump(), token=token)


@admin.delete(
    "/users/tokens",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(_needs_sign_in)],
    responses=_errors({404: "No user has a token with that number; an admin or a service may", 409: _SIGN_IN_OFF}),
)
async def revoke_user_token(
    request: Request,
    token_id: Annotated[int, Query(alias="id", ge=1, le=MAX_TOKEN_ID, description="The token's number.")],
) -> None:
    """Revoke a user's API token, which stops working at once. Admins only."""
    tokens: TokenStore = request.app.state.api_tokens
    actor = acting_account(request)
    assert actor is not None  # as for `create_user_token`
    with _refusals(request):
        revoked = await asyncio.to_thread(tokens.revoke_users_token, actor, token_id)
    if revoked is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No user has a token with the number {token_id}.")
    logger.info("%s revoked by %s", revoked, requester(request))


async def validation_error(request: Request, error: Exception) -> Response:
    """Answer a request with invalid parameters: the API's with 400 and the first errors; others as FastAPI does."""
    assert isinstance(error, RequestValidationError)
    if is_api(request.scope):
        first = itertools.islice(error.errors(), MAX_BAD_PARAMETERS)
        errors = [{field: each[field] for field in BAD_PARAMETER_FIELDS} for each in first]
        return JSONResponse({"detail": errors}, status_code=status.HTTP_400_BAD_REQUEST)
    return await request_validation_exception_handler(request, error)


async def server_error(request: Request, error: Exception) -> Response:
    """Answer an unexpected error: the API's with 500 in JSON, without the error's details; others as Starlette does.

    Starlette calls it from its outermost layer, outside `ApiCors`, so the API's answer gets its CORS header here, as
    `ApiCors` would give it, for a client on another site to read it. Starlette then raises the error again, for the
    server to log.
    """
    if is_api(request.scope):
        settings: Settings = request.app.state.settings
        return JSONResponse(
            {"detail": "Internal server error."},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            headers={} if settings.auth_disabled else {"Access-Control-Allow-Origin": "*"},
        )
    return PlainTextResponse("Internal Server Error", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ApiCors:
    """Give the API's responses `Access-Control-Allow-Origin: *`, without credentials, and answer its preflights.

    Only the API's paths: the rest of the site is same-origin. A session cookie is never sent cross-origin, so another
    site's page can use the public routes, and the others with a token. With authentication off, no route needs a
    token, so it adds nothing: another site's page could otherwise read the whole API.

    Another site's script can read `Retry-After`, besides the headers that browsers always let it.

    Preflights approve only `GET`, and for `MENTIONS_PATH`, which only reads, only `POST`. So another site's page can't
    change anything, even with a token.

    Args:
        app: The application it wraps.
        auth_disabled: Whether authentication is off (`AUTH_DISABLED`).
    """

    def __init__(self, app: ASGIApp, *, auth_disabled: bool) -> None:
        """Wrap the app."""
        self.app = app
        self.enabled = not auth_disabled
        self.reads, self.mentions = (
            CORSMiddleware(
                app,
                allow_origins=["*"],
                allow_methods=[method],
                allow_headers=["Authorization"],  # and `Content-Type`, which the middleware always allows
                allow_credentials=False,
                expose_headers=["Retry-After"],
                max_age=_PREFLIGHT_MAX_AGE_S,
            )
            for method in ("GET", "POST")
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, through CORS if it's the API's."""
        if self.enabled and scope["type"] == "http" and is_api(scope):
            reserved = scope["app"].state.settings.reserved_prefix
            cors = self.mentions if app_path(scope) == f"/{reserved}/{MENTIONS_PATH}" else self.reads
            await cors(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def ungated_paths(reserved: str) -> list[str]:
    """Return the API's paths the site gate lets through, given `/{RESERVED_PREFIX}`."""
    return [f"{reserved}/{VERSION_PATH}/{path}" for path in UNGATED_PATHS]

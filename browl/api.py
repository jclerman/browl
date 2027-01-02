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
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.routing import iter_route_contexts
from pydantic import BaseModel, ConfigDict, Field
from pydantic_core import to_json
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

import browl
from browl import caches, enums
from browl.accounts import AccountStore, AlreadyListedError, NotAllowedError, NotAUserError, SeedAdminError
from browl.admin import with_root_server
from browl.api_mentions import max_body_bytes, read_mentions
from browl.api_models import (
    API_TITLE,
    BAD_PARAMETER_FIELDS,
    MAX_BAD_PARAMETERS,
    AnnotationsPanel,
    AnyListedEntity,
    CacheStats,
    CreatedToken,
    EmailAddress,
    EntityAxioms,
    EntityHeader,
    ErrorMessage,
    FunctionCacheStats,
    Hierarchy,
    HierarchyNode,
    Individual,
    IndividualTypes,
    Info,
    ListedIndividual,
    Mentions,
    MentionsRequest,
    NewToken,
    NewUser,
    Ontology,
    OWLEntityType,
    Page,
    PageCacheStats,
    Parents,
    SearchableProperty,
    SearchPage,
    SubjectUsagePage,
    UsagePage,
    User,
    UserToken,
    bad_parameters_as_400,
    linked,
    named_unions,
)
from browl.api_reads import (
    ListParams,
    PageParam,
    SearchParams,
    bad,
    known_entities,
    read_child_page,
    read_entity_annotations,
    read_entity_axioms,
    read_entity_list,
    read_header,
    read_members,
    read_ontology,
    read_parents,
    read_root_page,
    read_search,
    read_searchable,
    read_subject_usage_page,
    read_usage_page,
    unreadable,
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
from browl.download import DOWNLOAD_PATH
from browl.entity_rdf import RDF_PATH
from browl.fuseki import SparqlError
from browl.hierarchy import (
    CHILD_PAGE,
)
from browl.hierarchy_column import fetch_types
from browl.individuals import PAGE_MEMBERS
from browl.links import read_entity_links
from browl.loading import dataset_name
from browl.names import name_properties
from browl.page_cache import PageCache, clear_page_cache
from browl.pages import (
    API_PATH,
    TOKENS_LABEL,
    absolute_url,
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
from browl.settings import Settings
from browl.swagger_ui import swagger_ui_html
from browl.usage_tab import PAGE_USAGES
from browl.usages import ready_store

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


MAX_BODY_BYTES = 4096
"""The largest request body the admin routes accept: an email address and a label, with room to spare."""

MENTIONS_PATH = f"{VERSION_PATH}/mentions"
"""The route that finds the entities a text mentions, under the reserved prefix."""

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
create a token on the {tokens} page. An admin can also create one for you. [API access]({api_access}) says how to \
get access.

**AI assistants:** They can use the ontology through this site's MCP server instead. [MCP tools]({mcp_tools}) \
describes it.

**Admin routes:** The routes under "Admin" are only for admins. They manage users and API tokens, and report on and \
clear browl's caches. To use them with a token, it must be a read/write token.
"""
"""What the API docs say first, in Markdown, but for the tokens page's name, `{tokens}`, and the URLs of the API
access page, `{api_access}`, and of the MCP tools page, `{mcp_tools}`: absolute ones, as clients may keep the schema. It
names the sections as `TAG_ORDER` does."""

_PREFLIGHT_MAX_AGE_S = 600
"""How long a browser may keep a preflight request's answer."""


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
ChildPageSize = Annotated[int, Query(ge=1, le=MAX_CHILD_PAGE, description="How many nodes a page holds.")]
MemberPageSize = Annotated[int, Query(ge=1, le=MAX_MEMBER_PAGE, description="How many individuals a page holds.")]
HierarchyParam = Annotated[
    Hierarchy | None,
    Query(
        description="The hierarchy. Left out, the hierarchy of the entity's type; an IRI with types in several"
        " (punning) must choose."
    ),
]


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
    return await read_ontology(request, await request.app.state.jobs.current())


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
                    description=_API_DESCRIPTION.format(
                        tokens=TOKENS_LABEL,
                        api_access=api_access_url(request.app),
                        mcp_tools=absolute_url(request.app, request.app.url_path_for("mcp_tools_page")),
                    ),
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


@router.get("/entity")
async def entity(request: Request, iri: IRIParam) -> EntityHeader:
    """Return an entity's page header: IRI, CURIE, name, types and equivalent entities."""
    return await read_header(request, await request.app.state.jobs.current(), iri)


@router.get("/entity/annotations")
async def entity_annotations(request: Request, iri: IRIParam) -> AnnotationsPanel:
    """Return an entity's annotations panel: its annotations by property, with their axiom annotations."""
    return await read_entity_annotations(request, await request.app.state.jobs.current(), iri)


@router.get("/entity/axioms")
async def entity_axioms(request: Request, iri: IRIParam) -> EntityAxioms:
    """Return an entity's logical-axioms panel, by section (SubClass Of, Equivalent To, …), each axiom whole.

    An individual's property assertions are in its sections, by property.
    """
    return await read_entity_axioms(request, await request.app.state.jobs.current(), iri)


@router.get("/entity/parents")
async def entity_parents(request: Request, iri: IRIParam, hierarchy: HierarchyParam = None) -> Parents:
    """Return an entity's direct parents in a hierarchy, with their child and descendant counts, unpaged.

    At most `MAX_ANCESTORS`; `more` says if there are others.
    """
    return await read_parents(request, await request.app.state.jobs.current(), iri, hierarchy)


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
    return await read_child_page(request, await request.app.state.jobs.current(), iri, hierarchy, page, page_size)


@router.get("/tree/{hierarchy}/roots")
async def tree_roots(
    request: Request, hierarchy: Hierarchy, page: PageParam = 1, page_size: ChildPageSize = CHILD_PAGE
) -> Page[HierarchyNode]:
    """Return a page of a hierarchy's roots, by name, with their counts."""
    return await read_root_page(request, await request.app.state.jobs.current(), hierarchy, page, page_size)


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
    state = await request.app.state.jobs.current()
    return await read_usage_page(request, state, iri, page, page_size, per_subject=PAGE_USAGES)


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
    state = await request.app.state.jobs.current()
    return await read_subject_usage_page(request, state, params.iri, params.subject, params.page, params.page_size)


@router.get("/class/individuals")
async def class_individuals(
    request: Request, iri: IRIParam, page: PageParam = 1, page_size: MemberPageSize = PAGE_MEMBERS
) -> Page[Individual]:
    """Return a page of a class's Individuals tab: its named individuals, by name, each with some other types."""
    return await read_members(request, await request.app.state.jobs.current(), iri, page, page_size)


@router.get("/entities")
async def entities(request: Request, params: Annotated[EntitiesParams, Query()]) -> Page[AnyListedEntity]:
    """Return a page of the ontology's entities of any type, or of the types given, by name.

    `total` is the exact number of entities in the whole list, with or without `q` and `deprecated`. A page past the
    last is a 404. Each type has a route of its own too: `classes`, `object-properties`, `data-properties`,
    `annotation-properties`, `datatypes` and `individuals`.

    Listed are the declared entities, and the annotation properties used without a declaration. An entity of several
    types is listed, and counted, once. For the best matches of some text, in any annotation, use `search`.
    """
    return await read_entity_list(
        request, await request.app.state.jobs.current(), params, params.type or tuple(OWLEntityType)
    )


def _add_list_route(path: str, type_: OWLEntityType, what: str, note: str = "") -> None:
    """Add a type's own list route: `entities` with its type fixed."""

    async def entities_of_type(request: Request, params: Annotated[ListParams, Query()]) -> Page[AnyListedEntity]:
        return await read_entity_list(request, await request.app.state.jobs.current(), params, [type_])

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
    entities = await known_entities(request, state, iri)
    if not any(each.type == enums.EntityType.NAMED_INDIVIDUAL for each in entities):
        raise bad("The entity isn't a named individual.")
    generation, graphs = ready_store(state)
    try:
        types = await fetch_types(request.app.state.sparql, dataset_name(generation), iri, graphs)
    except (SparqlError, RDFSyntaxError) as error:
        raise unreadable("types") from error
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


@router.get(
    "/search",
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ErrorMessage,
            "description": "No ontology is ready, the server is busy with other searches in any order, or the search"
            " took too long",
        }
    },
)
async def search(request: Request, params: Annotated[SearchParams, Query()]) -> SearchPage:
    """Return a page of search results, best first, each with the value and property it matched through.

    An entity whose IRI or CURIE the query is comes first. With `match=phrase`, the entities whose CURIEs start with it
    follow the exact matches; after the value matches come those whose CURIE's local part starts with it, then, for a
    query without a colon, those whose CURIE's prefix does. With `match=any-order`, the values that have the query's
    words as a phrase come before those that have them in another order, and shorter values before longer ones.

    A search needs text: `entities`, and each type's own route, list entities without any, such as every deprecated
    one, in name order.

    The total counts at most `MAX_COUNT` results, and paging stops `MAX_OFFSET` results deep.

    Searches of several words with `match=any-order` may have to wait for others to finish. If one has to wait too long,
    or takes too long itself, the answer is 503, with `Retry-After`.
    """
    return await read_search(request, await request.app.state.jobs.current(), params)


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
        for choice in await read_searchable(request, state, names, params.include_empty)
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
        max_body_size=max_body_bytes(max_chars),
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
        return Response(await read_mentions(request, query, to_json), media_type="application/json")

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

    The token is the user's: they see it on their Tokens & Connections page and can revoke it, and it's deleted
    when they're removed.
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

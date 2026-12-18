"""The JSON API (U-42; DESIGN.md §2.13, JSON API): routes under `/{RESERVED_PREFIX}/api/v1/`.

Each read-only route returns, as JSON, the data an HTML page shows, from the functions that page uses. `info`,
`ontology` and the docs are public; the rest need an API token or an admin's session
(`browl.api_tokens.require_api_access`). One admin route, `caches`, changes state (`require_admin_access`). An entity
is named by its IRI in the query string. Errors are JSON, `{"detail": …}`: an unknown IRI is 404, a bad parameter 400
(`validation_error`), an unexpected error 500 (`server_error`). While no ontology is ready, the site gate answers
every route but `info` and the docs with 503 (`browl.pages.unavailable_json`). Responses carry
`Access-Control-Allow-Origin: *`, without credentials (`ApiCors`), unless `AUTH_DISABLED`, when the API needs no token.
"""

import logging
import sqlite3
from collections.abc import Sequence
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.routing import iter_route_contexts
from pydantic import ValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

import browl
from browl import caches, enums
from browl.admin import with_root_server
from browl.api_models import (
    API_TITLE,
    AnnotationsPanel,
    AxiomCountKind,
    CacheStats,
    CommonMatch,
    EntityAxioms,
    EntityHeader,
    EntityType,
    FunctionCacheStats,
    HierarchyNode,
    Individual,
    IndividualTypes,
    Info,
    MatchedBy,
    Ontology,
    Page,
    PageCacheStats,
    Parents,
    PropertyRef,
    SearchPage,
    SearchResult,
    UsageGroup,
    UsagePage,
    annotations_panel,
    api_value,
    axiom_iris,
    axiom_sections,
    entity_refs,
    hierarchy_node,
    left_out,
    linked,
    named_unions,
)
from browl.api_tokens import requester, require_admin_access, require_api_access
from browl.derived import ALL_INDIVIDUALS, Entity, entities_with_iri, read_meta, ready_generation
from browl.download import DOWNLOAD_PATH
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
from browl.individuals import PageNotFoundError as MembersPageNotFoundError
from browl.jobs import JobState
from browl.links import entity_name, read_entity_links
from browl.loading import dataset_name
from browl.names import name_properties, normalize
from browl.overview import read_annotations_panel, read_axioms_panel, read_equivalents
from browl.page_cache import PageCache, clear_page_cache
from browl.pager import page_count
from browl.pages import (
    API_PATH,
    TREES,
    TreePage,
    is_api,
    is_under_any,
    links_root,
    read_derived,
)
from browl.rdf import IRI, RDFSyntaxError
from browl.render import Renderer
from browl.routes import router_path
from browl.search import MAX_COUNT, MAX_LIMIT, MAX_OFFSET, SearchBackend, SearchQuery
from browl.search_page import PAGE_SIZE as SEARCH_PAGE
from browl.search_page import property_choices
from browl.settings import Settings
from browl.swagger_ui import swagger_ui_html
from browl.usage_tab import PAGE_USAGES, POLL_S, PageNotFoundError, read_usage_tab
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

MAX_MEMBER_PAGE = 500
"""The largest `page_size` of a page of individuals."""

MAX_NODE_EQUIVALENTS = 100
"""The most other members of its equivalence group a hierarchy node lists; it counts them all."""

MAX_SEARCH_PROPERTIES = 100
"""The most `property=` values a search takes."""

MAX_PAGE = 1_000_000_000
"""The largest `page` any paged route takes: far past any ontology's last, but small enough to keep offsets in range."""

PAGE_CACHE: Final = "page"
"""The page cache's name in the caches' statistics (`cache_stats`)."""

UNGATED_PATHS = ("info", "docs", "openapi.json")
"""The routes under `VERSION_PATH` the site gate lets through while no ontology is ready."""

TAG_ORDER = ("Download", "Public", "Ontology", "Admin")
"""The order of the API docs' sections: the public downloads first, as what most visitors look for."""

_PREFLIGHT_MAX_AGE_S = 600
"""How long a browser may keep a preflight request's answer."""

_GROUP_NAMES = MAX_NODE_EQUIVALENTS + 1
"""The `group_names` of the hierarchy's reads (`browl.hierarchy.read_nodes`), which count the representative."""

public = APIRouter(prefix=f"/{VERSION_PATH}", tags=["Public"])
"""The routes anyone may use."""

router = APIRouter(prefix=f"/{VERSION_PATH}", tags=["Ontology"], dependencies=[Depends(require_api_access)])
"""The routes that need an API token, or an admin's session."""

# An `IRI`, so a malformed one is a 422, and the schema gives its pattern; one that names no entity is a 404.
IRIParam = Annotated[IRI, Query(description="The entity's IRI.")]
PageParam = Annotated[int, Query(ge=1, le=MAX_PAGE, description="The page's number, from 1.")]
ChildPageSize = Annotated[int, Query(ge=1, le=MAX_CHILD_PAGE, description="How many nodes a page holds.")]
MemberPageSize = Annotated[int, Query(ge=1, le=MAX_MEMBER_PAGE, description="How many individuals a page holds.")]
HierarchyParam = Annotated[
    str | None,
    Query(
        description="The hierarchy, by its tree page's slug: `classes`, `object-properties`, `data-properties` or"
        " `annotation-properties`. Left out, the hierarchy of the entity's type; an IRI with types in several (punning)"
        " must choose."
    ),
]


@public.get("/info")
async def info() -> Info:
    """Return browl's name and version."""
    return Info(name="browl", version=browl.__version__)


@public.get(router_path("ontology", public.prefix))
async def ontology(request: Request) -> Ontology:
    """Return the served ontology's metadata, counts, prefixes, imports and annotations, as its home page shows them."""
    state = await request.app.state.jobs.current()
    meta = await read_derived(request, read_meta, state)
    home = await read_home(request, state, meta)
    return Ontology(
        meta=home.meta,
        entity_counts={api_value(EntityType, kind): count for kind, count in home.entity_counts.items()},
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
        prefixes = [f"/{reserved}/{VERSION_PATH}", f"/{reserved}/{DOWNLOAD_PATH}"]
        routes = [
            context
            for context in iter_route_contexts(request.app.routes)
            if context.path_format is not None and is_under_any(context.path_format, prefixes)
        ]
        schema = request.app.state.api_openapi = named_unions(
            get_openapi(
                title=API_TITLE,
                version=browl.__version__,
                description="Read-only JSON of what browl's pages show, one admin route that clears caches, and the"
                " public downloads of the ontology's files. Routes but the public ones need an API token, which an"
                " admin creates on the admin pages' API tokens page, sent as `Authorization: Bearer …`.",
                routes=routes,
                tags=[{"name": name} for name in TAG_ORDER],
            )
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


def _tree(slug: str) -> TreePage | None:
    """Return the hierarchy a slug names; None if none."""
    return next((tree for tree in TREES if tree.slug == slug), None)


def choose_hierarchy(entities: Sequence[Entity], slug: str | None) -> TreePage:
    """Return the hierarchy a request asks for, given its IRI's entities, else the one its type is in.

    Raises:
        HTTPException: 400, the slug names no hierarchy, or one the IRI isn't in; or there's none, and the IRI is in
            none, or in several (punning).
    """
    trees = _trees_of(entities)
    if slug is None:
        if len(trees) == 1:
            return trees[0]
        if not trees:
            raise _bad("The entity is in no hierarchy. An individual's types are at individual/types.")
        raise _bad(f"The entity is in several hierarchies; choose one with hierarchy=: {_slugs(trees)}.")
    tree = _tree(slug)
    if tree is None:
        raise _bad(f"No hierarchy is called {slug!r}; there are: {_slugs(TREES)}.")
    if tree not in trees:
        raise _bad(f"The entity isn't in the {slug} hierarchy; it's in: {_slugs(trees) or 'none'}.")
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
            hierarchy=tree.slug,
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
    request: Request, hierarchy: str, page: PageParam = 1, page_size: ChildPageSize = CHILD_PAGE
) -> Page[HierarchyNode]:
    """Return a page of a hierarchy's roots, by name, with their counts.

    The hierarchy is its tree page's slug: `classes`, `object-properties`, `data-properties` or
    `annotation-properties`.
    """
    tree = _tree(hierarchy)
    if tree is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No hierarchy is called {hierarchy!r}.")
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> tuple[int, list[HierarchyNode]]:
        offset = (page - 1) * page_size
        roots = read_children(connection, tree.hierarchy, None, prefix, root, offset, page_size, _GROUP_NAMES)
        return roots.total, [hierarchy_node(each) for each in roots.nodes]

    return _child_page(page, page_size, *await read_derived(request, read))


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
    and the axioms of its first `PAGE_USAGES`. An entity with very many usages may wait for the usage table's build
    after a load: 503, with `Retry-After`.
    """
    state = await request.app.state.jobs.current()
    await _entities(request, state, iri)
    try:
        usage = await read_usage_tab(request, state, iri, page, page_size, per_subject=PAGE_USAGES)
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
            "The entity has too many usages to list without the usage table, whose build failed.",
        )
    if usage.groups is None or usage.count is None or usage.subjects is None:
        raise _unreadable("usages")
    links = usage.links
    groups = []
    for group in usage.groups:
        assert group.usages is not None  # each has it, read by subject
        subject = None if group.subject is None else linked([group.subject], links)[0]
        groups.append(UsageGroup(subject=subject, usages=group.usages, axioms=list(group.axioms)))
    return UsagePage(
        page=page,
        page_size=page_size,
        total=usage.subjects,
        items=groups,
        usages=usage.count,
        annotations_left_out=left_out(usage.annotations_left_out),
        entities=entity_refs(axiom_iris(axiom for group in groups for axiom in group.axioms), links),
    )


async def _members(request: Request, state: JobState, class_id: int, page: int, page_size: int) -> Page[Individual]:
    """Return a page of a class's members, or with `ALL_INDIVIDUALS`, of every named individual."""
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> Page[Individual]:
        count = member_count(connection, class_id)
        members = read_member_page(connection, class_id, page, prefix, root, count, page_size)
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
    except MembersPageNotFoundError as error:
        raise _page_past(page) from error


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
    return await _members(request, state, class_.id, page, page_size)


@router.get("/individuals")
async def individuals(
    request: Request, page: PageParam = 1, page_size: MemberPageSize = PAGE_MEMBERS
) -> Page[Individual]:
    """Return a page of the list of every named individual, by name; an empty page if there are none."""
    state = await request.app.state.jobs.current()
    return await _members(request, state, ALL_INDIVIDUALS, page, page_size)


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


@router.get("/search")
async def search(
    request: Request,
    q: Annotated[str, Query(description="The text to find.")],
    match: Annotated[
        Literal["exact", "all"],
        Query(
            description="`exact`: values that are the whole text, ignoring case and accents; `all` adds values, or"
            " their later words, that start with it, as the web search shows.",
        ),
    ] = "exact",
    type: Annotated[
        list[EntityType] | None,
        Query(description="The entity types to find, e.g. `class` or `object-property`; all if none."),
    ] = None,
    property: Annotated[
        list[str] | None,
        Query(
            description="The properties to search, by IRI; those the web search does if none.",
            max_length=MAX_SEARCH_PROPERTIES,
        ),
    ] = None,
    values: Annotated[
        Literal["all", "direct"], Query(description="`direct`: without values entailed by sub-properties.")
    ] = "all",
    page: PageParam = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_LIMIT, description="How many results a page holds.")] = SEARCH_PAGE,
) -> SearchPage:
    """Return a page of search results, best first, each with the value and property it matched through.

    An entity whose IRI or CURIE the query is comes first. With `match=all`, the entities whose CURIEs start with it
    follow the exact matches; after the value matches come those whose CURIE's local part starts with it, then, for a
    query without a colon, those whose CURIE's prefix does.

    The total counts at most `MAX_COUNT` results, and paging stops `MAX_OFFSET` results deep.
    """
    offset = (page - 1) * page_size
    if offset > MAX_OFFSET:
        raise _bad(f"Search can't page past its first {MAX_OFFSET} results.")
    settings: Settings = request.app.state.settings
    names = name_properties(settings)
    try:
        query = SearchQuery(
            q,
            types=frozenset(enums.EntityType[each.name] for each in type or ()) or None,
            properties=frozenset(property or ()) or None,
            order=tuple(names),
            entailed=values == "all",
            exact=match == "exact",
            limit=page_size,
            offset=offset,
            count_to=MAX_COUNT,
        )
    except ValidationError as error:
        raise _bad("The query isn't valid: too long, or not valid Unicode.") from error
    state = await request.app.state.jobs.current()
    generation = ready_generation(state)
    backend: SearchBackend = request.app.state.search
    choices = property_choices(await backend.properties(generation, list(names)), names, property or ())
    labels = {choice.iri: choice.label for choice in choices}
    if unknown := sorted(set(property or ()) - set(labels)):
        raise _bad(f"Search has no such property: {', '.join(unknown)}.")
    results = await backend.search(generation, query)
    count = 0 if results.count is None or not normalize(q) else results.count
    exact = count < MAX_COUNT
    if exact and page > page_count(count, page_size):
        raise _page_past(page)
    prefix, root = links_root(request)
    iris = [hit.iri for hit in results.hits]
    links = await read_derived(request, lambda connection: read_entity_links(connection, iris, prefix, root), state)

    def ref(iri: IRI) -> PropertyRef:
        return PropertyRef(iri=iri, name=labels.get(iri, iri))

    items = [
        SearchResult(
            iri=hit.iri,
            name=links[hit.iri].name,
            href=links[hit.iri].href,
            deprecated=links[hit.iri].deprecated,
            types=[api_value(EntityType, each) for each in hit.types],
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
    return SearchPage(page=page, page_size=page_size, total=count, total_exact=exact, items=items, common=common)


admin = APIRouter(prefix=f"/{VERSION_PATH}", tags=["Admin"], dependencies=[Depends(require_admin_access)])
"""The routes only admins may use: those that change state, and the caches' statistics (§2.13)."""


@admin.get("/caches")
async def cache_stats(request: Request, response: Response) -> list[CacheStats]:
    """Return the statistics of the app's in-process caches: the page cache, then cached functions by name. Admins only.

    Only the app process's caches are listed, not its render workers' (DESIGN.md §2.10). The page cache's statistics
    are reset when it's cleared, by a load or by `DELETE caches`, so a benchmark can start from zero. Each cache's
    `kind` says which statistics it has: a field its kind lacks is left out, and null means a limit isn't set.
    """
    response.headers["Cache-Control"] = "no-store"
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


async def validation_error(request: Request, error: Exception) -> Response:
    """Answer a request with invalid parameters: the API's with 400 and the errors; others as FastAPI does."""
    assert isinstance(error, RequestValidationError)
    if is_api(request.scope):
        return JSONResponse({"detail": jsonable_encoder(error.errors())}, status_code=status.HTTP_400_BAD_REQUEST)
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

    Args:
        app: The application it wraps.
        auth_disabled: Whether authentication is off (`AUTH_DISABLED`).
    """

    def __init__(self, app: ASGIApp, *, auth_disabled: bool) -> None:
        """Wrap the app."""
        self.app = app
        self.enabled = not auth_disabled
        self.cors = CORSMiddleware(
            app,
            allow_origins=["*"],
            allow_methods=["GET"],
            allow_headers=["Authorization"],
            allow_credentials=False,
            max_age=_PREFLIGHT_MAX_AGE_S,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, through CORS if it's the API's."""
        if self.enabled and scope["type"] == "http" and is_api(scope):
            await self.cors(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def ungated_paths(reserved: str) -> list[str]:
    """Return the API's paths the site gate lets through, given `/{RESERVED_PREFIX}`."""
    return [f"{reserved}/{VERSION_PATH}/{path}" for path in UNGATED_PATHS]

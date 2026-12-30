"""Routing of entity URLs (DESIGN.md §2.3, Lookup): the home page, entity pages, disambiguation, hash IRIs, 404.

Entity URLs come from IRIs, not from a route pattern, so a catch-all route, included after every other, looks each path
up in the derived database. Two routes under the reserved prefix serve what a path can't: `iri?iri=…`, an entity named
by its IRI (fallback URLs, and each of the IRIs that share a URL), and `hash?path=…&fragment=…`, which the hash-IRI
script (`static/hash.js`) fetches for the entity named by the URL's fragment, which the server never sees.

Entity pages have tabs (`browl.tabs`): the Overview tab (`browl.overview`), and the Usage tab (`browl.usage_tab`), paged
by `page=…`, whose label's count a third route serves, `usage-count?iri=…`, once the page has rendered; and on a class
page with members, the Individuals tab (`browl.individuals`), paged alike. The ontology's own page is the home page
(`browl.home`), without tabs; the site's root `/` redirects to it, unless an entity's URL is `/`.
"""

import dataclasses
import html
import logging
import sqlite3
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.routing import APIRoute
from starlette.routing import Match
from starlette.types import Scope

from browl.admin import REASONER_LABELS
from browl.derived import (
    PROPERTY_TYPES,
    TYPE_LABELS,
    Entity,
    Meta,
    entities_at,
    entities_with_iri,
    is_hash_prefix,
    read_meta,
)
from browl.entity_rdf import entity_alternates, entity_rdf, is_ontology, ontology_alternates, ontology_redirect
from browl.enums import EntityType
from browl.fuseki import SparqlError, SparqlTimeoutError
from browl.hierarchy_column import IndividualTypes, counted_nodes, fetch_types, read_column
from browl.home import read_home
from browl.individuals import MemberPage, individuals_label, member_count, read_member_page
from browl.jobs import JobState
from browl.links import EntityLink, entity_name
from browl.loading import dataset_name
from browl.overview import read_overview
from browl.page_cache import cached_page, not_cached
from browl.pager import PAGE_PARAM, PageNotFoundError, Pager, first_page_redirect, make_pager, page_params, read_page
from browl.pages import (
    INDIVIDUALS_LABEL,
    PANEL_HEADERS,
    TREES,
    app_path,
    cut_name,
    home_href,
    href,
    is_under,
    link_root,
    not_found,
    read_derived,
    templates,
    tree_href,
)
from browl.precache.core import logged_iri
from browl.property_usages import read_property_usages, table_state
from browl.prose import read_prose
from browl.rdf import IRI, RDFSyntaxError
from browl.rdf_formats import Alternate, link_header, negotiate
from browl.tabs import (
    PANEL_PARAM,
    TAB_PARAM,
    Tab,
    TabLink,
    TabNotFoundError,
    TabQuery,
    choose_tab,
    read_tab_query,
    tab_links,
    with_query,
)
from browl.tasks import task_group
from browl.urls import FALLBACK_PATH, fallback_path, uri_fragment, uri_path
from browl.usage_tab import (
    POLL_S,
    USAGE_LABEL,
    UsageTab,
    read_count,
    read_usage_tab,
    remaining_text,
    usage_label,
)
from browl.usage_tables import TableState
from browl.usages import ready_store

logger = logging.getLogger(__name__)

HASH_PATH = "hash"
"""The hash-IRI script's lookup route's path under the reserved prefix."""

USAGE_COUNT_PATH = "usage-count"
"""The route's path under the reserved prefix that serves an entity's Usage tab label, with its count."""

OVERVIEW = "overview"
"""The Overview tab's slug."""

USAGE = "usage"
"""The Usage tab's slug."""

INDIVIDUALS = "individuals"
"""The Individuals tab's slug."""

ENTITY_TABS = (Tab(OVERVIEW, "Overview"), Tab(USAGE, USAGE_LABEL))
"""An entity page's tabs (U-28); the first is shown by default. A class with members has the Individuals tab too, last
(`_tabs`)."""

PAGED_TABS = frozenset({USAGE, INDIVIDUALS})
"""The tabs paged by `page=`, which a redirect to an entity's own URL keeps."""

POLL_ID = "usage-preparing"
"""The id of the Usage tab's "Preparing…", which polls (`usage.html`), and which htmx sends as `HX-Trigger`."""


class _EntityRoute(APIRoute):
    """The catch-all route, which matches no path under the reserved prefix, percent-decoded as the router decodes it.

    Such a path is never an entity URL (O-3), so one no other route matched gets the router's 404, or 405 for a method
    another route lacks, and never reaches a lookup.
    """

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        """Return no match for a path under the reserved prefix, else what `APIRoute` returns."""
        if scope["type"] == "http" and is_under(app_path(scope), f"/{scope['app'].state.settings.reserved_prefix}"):
            return Match.NONE, {}
        return super().matches(scope)


reserved_router = APIRouter()
"""The lookup routes under the reserved prefix."""

catch_all_router = APIRouter(route_class=_EntityRoute)
"""The catch-all route for entity URLs; included after every other route."""


@dataclass(frozen=True)
class _Found:
    """What a URL leads to.

    Attributes:
        entities: The entities with that URL, by IRI then type.
        hash_prefix: Whether hash entities have URLs with that path; always False when a fragment was looked up.
        meta: What the derived database was built from, if the ontology is among the entities; else None.
        class_id: The `entity.id` of the class whose page it is, for its Individuals tab; None if there's none, or
            the URL is several IRIs'.
        members: How many members that class has; 0 if there's none.
    """

    entities: list[Entity]
    hash_prefix: bool
    meta: Meta | None
    class_id: int | None = None
    members: int = 0


def _found(connection: sqlite3.Connection, entities: list[Entity], hash_prefix: bool, own: list[Entity]) -> _Found:
    """Return what a URL leads to, reading the meta only for the home page, and the member count only for a class.

    The class is among `own`, the entities of the IRI whose page it is.
    """
    meta = read_meta(connection) if any(entity.type == EntityType.ONTOLOGY for entity in entities) else None
    class_ = _class_of(own)
    if class_ is None:
        return _Found(entities, hash_prefix, meta)
    return _Found(entities, hash_prefix, meta, class_.id, member_count(connection, class_.id))


def _class_of(entities: list[Entity]) -> Entity | None:
    """Return the class among one IRI's entities; None if there's none, or they're several IRIs'."""
    if len({entity.iri for entity in entities}) != 1:
        return None
    return next((entity for entity in entities if entity.type == EntityType.CLASS), None)


def _tabs(members: int) -> tuple[Tab, ...]:
    """Return an entity page's tabs: with the Individuals tab, labeled with the count, if its class has members."""
    return (*ENTITY_TABS, Tab(INDIVIDUALS, individuals_label(members))) if members else ENTITY_TABS


def _alternates(request: Request, found: _Found) -> list[Alternate] | None:
    """Return the links to the RDF of what a URL leads to, if it's one IRI's: the whole ontology's for its own IRI.

    The ontology's IRI is told by its own entities' types, not by `found.meta`, which another IRI sharing the URL sets.
    """
    if len({entity.iri for entity in found.entities}) != 1:
        return None
    if is_ontology(found.entities):
        return ontology_alternates(request)
    return entity_alternates(request, found.entities[0].iri)


async def _negotiated(
    request: Request, state: JobState, found: _Found, page: Callable[[], Awaitable[Response]]
) -> Response:
    """Return an entity URL's response: its RDF if `Accept` prefers an RDF format to HTML, else its `page` (U-23).

    The ontology's IRI redirects to the whole ontology in the format (`browl.entity_rdf.ontology_redirect`). A page
    names its RDF's links in `Link` headers, as its `<link rel="alternate">` elements do. A URL several IRIs share is
    always the disambiguation page. The caller adds `Vary: Accept` (`_varied`).
    """
    links = _alternates(request, found)
    format_ = None if links is None else negotiate(", ".join(request.headers.getlist("Accept")))
    if format_ is None:
        response = await page()
        if links is not None and response.status_code == 200:
            response.headers["Link"] = link_header(links)
        return response
    if is_ontology(found.entities):
        return ontology_redirect(request, format_)
    return await entity_rdf(request, state, found.entities[0].iri, format_, download=False)


def _varied(response: Response) -> Response:
    """Return an entity URL's response with `Vary: Accept`, as every one has, 404s too (U-23)."""
    response.headers.add_vary_header("Accept")
    return response


def _find(connection: sqlite3.Connection, path: str, fragment: str | None) -> _Found:
    """Return what a URL's path and fragment lead to."""
    hash_prefix = fragment is None and is_hash_prefix(connection, path)
    entities = entities_at(connection, path, fragment)
    return _found(connection, entities, hash_prefix, entities)


def _find_iri(connection: sqlite3.Connection, iri: str) -> _Found:
    """Return what the URL of the entity with an IRI leads to: its own entities and any others that share its URL.

    The member count is its own class's, whether or not other IRIs share its URL, as its fallback URL shows its page.
    """
    own = entities_with_iri(connection, iri)
    return _found(connection, entities_at(connection, own[0].path, own[0].fragment) if own else [], False, own)


def request_path(request: Request) -> str:
    """Return a request's path from the app's root, in URI form, as the `entity` table stores paths.

    That's the raw path (`raw_path`, which Uvicorn and Starlette's test client always send), not Starlette's
    percent-decoded one, less the root path. Uvicorn prepends the root path to the raw path, as to the decoded one, and
    a client may send it too; it's removed only when the raw path decodes to the whole decoded path, so a raw path a
    server didn't prepend it to is kept whole. The rest is then put in the stored form (`uri_path`), as browsers differ
    in what they escape (#229).
    """
    scope = request.scope
    root = link_root(scope)
    text = scope["raw_path"].decode("latin-1")
    if root and text.startswith(root) and urllib.parse.unquote(text) == scope["path"]:
        text = text[len(root) :]
    return uri_path(text.encode("latin-1"))


@dataclass(frozen=True)
class _TabUrls:
    """Where a page is served, for its tabs' links.

    Attributes:
        page: The page's URL, from the app's root, without `tab` or a fragment.
        fragment: The page's fragment, in URI form, if it has one.
        panel: The URL its tab panels are fetched from, from the app's root, without `tab` or `panel`; None if the
            page's own.
    """

    page: str
    fragment: str | None = None
    panel: str | None = None


@dataclass(frozen=True)
class _Poll:
    """How the Usage tab's "Preparing…" asks for its panel again, until the usage table is ready.

    Attributes:
        url: The panel's URL, root-relative.
        every_s: How often, in seconds.
        remaining: About how long the table's build has left, as the page says it; None if unknown.
    """

    url: str
    every_s: float
    remaining: str | None


def _pager(request: Request, at: _TabUrls, usage: UsageTab) -> Pager | None:
    """Return the Usage tab's pager, if it has more than one page."""
    if usage.pages is None:
        return None
    params = [(TAB_PARAM, USAGE)]
    return make_pager(
        request, "Usage", usage.page, usage.pages, at.page, params, fragment=at.fragment, htmx=True, panel=at.panel
    )


def _usage_label(request: Request, links: list[TabLink], iri: str, count: int | None) -> list[TabLink]:
    """Return tab links with the Usage tab's count: in its label if it's known, else fetched once the page renders."""
    changes: dict[str, Any]  # TabLink's fields
    if count is not None:
        changes = {"tab": Tab(USAGE, usage_label(count))}
    else:
        prefix: str = request.app.state.settings.reserved_prefix
        changes = {"label_url": href(request, with_query(f"/{prefix}/{USAGE_COUNT_PATH}", [("iri", iri)]))}
    return [dataclasses.replace(link, **changes) if link.tab.slug == USAGE else link for link in links]


async def _page(
    request: Request,
    state: JobState,
    prefix: str,
    found: _Found,
    query: TabQuery,
    at: _TabUrls,
    hash_path: str | None = None,
    noindex: bool = False,
    lenient: bool = False,
) -> Response:
    """Return the page for the entities at a URL: one IRI's page, or the disambiguation page for several (U-15).

    An entity page shows the tab the query asks for, or only its panel (`browl.tabs`). The page is served from the page
    cache if it's there (`browl.page_cache`), keyed by what it shows, so a query's other parameters make no entries.

    Args:
        request: The request.
        state: The job state the entities were read with, whose ready generation the page shows.
        prefix: The reserved prefix.
        found: What the URL leads to: at least one entity.
        query: What the request's query asks of the page's tabs.
        at: Where the page is served: with the other arguments, what names the page in its cache key.
        hash_path: The URL's path, when hash entities share it, so the page includes the hash-IRI script. Such a page
            shows a paged tab's first page rather than 404 a page it lacks or a malformed one, as its fragment's
            entity may have it.
        noindex: Whether to ask search engines not to index the page, which is also at another URL.
        lenient: Whether to show the first tab rather than 404 a tab the page lacks (`choose_tab`); always so with
            `hash_path`.
    """
    names: dict[IRI, str] = {}  # each IRI's name, in order
    for entity in found.entities:
        names.setdefault(entity.iri, entity_name(entity))
    is_home = any(entity.type == EntityType.ONTOLOGY for entity in found.entities)
    tabs = _tabs(found.members) if len(names) == 1 and not is_home else ()
    try:
        tab = choose_tab(tabs, query, lenient=lenient or hash_path is not None)
    except TabNotFoundError:
        return not_found(request)
    page = None
    # The tab asked for: a lenient page may show another, but `page=1` is redirected all the same.
    if tab is not None and query.tab is not None and query.tab in PAGED_TABS:
        page = read_page(request)
        if (redirect := _first_page_redirect(request, query, at, query.tab, page)) is not None:
            return redirect
        if page is None and hash_path is None and tab.slug == query.tab:
            return not_found(request)
    shown_page = (page or 1) if tab is not None and tab.slug == query.tab and tab.slug in PAGED_TABS else None
    # Whether a property's page's column has usage counts, so once their table is ready, the page is rendered afresh.
    usages_state = None
    if not query.panel and any(entity.type in PROPERTY_TYPES for entity in found.entities):
        usages_state = table_state(request, state)
    key = (
        state.ready_generation,
        at,
        hash_path,
        noindex,
        None if tab is None else tab.slug,
        shown_page,
        query.panel,
        usages_state,
    )
    return await cached_page(
        request,
        key,
        lambda: _render_page(
            request, state, prefix, found, query, at, names, tabs, tab, page, hash_path, noindex, usages_state
        ),
    )


async def _render_page(
    request: Request,
    state: JobState,
    prefix: str,
    found: _Found,
    query: TabQuery,
    at: _TabUrls,
    names: dict[IRI, str],
    tabs: tuple[Tab, ...],
    tab: Tab | None,
    page: int | None,
    hash_path: str | None,
    noindex: bool,
    usages_state: TableState | None,
) -> Response:
    """Render the page `_page` serves, given its IRIs' names, its tabs, the one shown, and a paged tab's page asked.

    `usages_state` is the usage table's state in its cache key, None for a page whose column has no usage counts. A page
    that shows another, as the table became ready meanwhile, or couldn't be read, isn't kept.
    """
    entities, meta = found.entities, found.meta
    hash_script = None if hash_path is None else _hash_script(request, prefix, hash_path, prefix_only=False)
    common = {"hash_script": hash_script, "noindex": noindex, "alternates": _alternates(request, found) or []}
    if len(names) > 1:
        deprecated = {entity.iri for entity in entities if entity.deprecated}
        choices = [
            EntityLink(iri, name, href(request, fallback_path(prefix, iri)), iri in deprecated)
            for iri, name in names.items()
        ]
        return templates.TemplateResponse(request, "choose.html", {"choices": choices} | common)
    if tab is None:  # the home page, the only one with one IRI and no tabs
        assert meta is not None  # read for the home page (`_found`)
        name = cut_name(meta.title or meta.ontology_iri or "")
        home = await read_home(request, state, meta)
        trees = [(tree_href(request, tree), tree) for tree in TREES]
        prose = await read_prose(request, state, home.annotations, home.page_links, meta.ontology_iri)
        home_context = {"home": home, "prose": prose, "name": name, "trees": trees, "reasoners": REASONER_LABELS}
        return templates.TemplateResponse(request, "home.html", home_context | common)
    links = tab_links(tabs, tab, href(request, at.page), at.fragment, href(request, at.panel or at.page))
    entity = entities[0]
    undeclared = {each.type: each.undeclared and each.type == EntityType.ANNOTATION_PROPERTY for each in entities}
    # Each type's label, and whether an undeclared annotation property's mark follows it (U-55); as text, its title.
    types = [(TYPE_LABELS[each], undeclared[each]) for each in EntityType if each in undeclared]
    type_title = " · ".join(f"{label} (undeclared)" if flagged else label for label, flagged in types)
    if entity.deprecated:  # every pun of an IRI shares it (U-46)
        type_title += " · Deprecated"
    context: dict[str, object] = {
        "entity": entity,
        "name": names[entity.iri],
        "types": types,
        "type_title": type_title,
        "tab": tab,
    }
    individual = next((each for each in entities if each.type == EntityType.NAMED_INDIVIDUAL), None)
    async with task_group() as group:
        # Its types are read while its tab is, for the page's column, not a panel's (below).
        types_task = None
        if individual is not None and not query.panel:
            types_task = group.create_task(_individual_types(request, state, individual))
        count = None
        if tab.slug == OVERVIEW:
            is_individual = individual is not None
            overview = await read_overview(request, state, entity.iri, individual=is_individual)
            context["overview"] = overview
            context["prose"] = await read_prose(request, state, overview.annotations, overview.page_links, entity.iri)
        elif tab.slug == USAGE:
            try:
                usage = await read_usage_tab(request, state, entity.iri, page or 1)
            except PageNotFoundError:
                # A poll's page can be past those listed once the table is ready: htmx doesn't swap a 404, so it'd
                # poll on.
                if hash_path is None and request.headers.get("HX-Trigger") != POLL_ID:
                    return not_found(request)
                not_cached()  # the key doesn't tell a poll from a request that 404s
                usage = await read_usage_tab(request, state, entity.iri, 1)
            context["usage"] = usage
            context["pager"] = _pager(request, at, usage)
            context["poll"] = None
            if usage.preparing:
                params = [(TAB_PARAM, USAGE), *page_params(usage.page)]
                url = href(request, with_query(at.panel or at.page, [*params, (PANEL_PARAM, "1")]))
                context["poll"] = _Poll(url, POLL_S, remaining_text(usage.remaining_s))
            count = usage.count
        elif tab.slug == INDIVIDUALS:
            members = await _member_page(request, state, found, page or 1, lenient=hash_path is not None)
            if members is None:
                return not_found(request)
            context["members"] = members
            params = [(TAB_PARAM, INDIVIDUALS)]
            context["pager"] = make_pager(
                request,
                INDIVIDUALS_LABEL,
                members.page,
                members.pages,
                at.page,
                params,
                fragment=at.fragment,
                htmx=True,
                panel=at.panel,
            )
    context["tabs"] = _usage_label(request, links, entity.iri, count)
    if query.panel:
        return templates.TemplateResponse(request, "entity_panel.html", context, headers=PANEL_HEADERS)
    # Not in a panel alone, as the tabs keep the page's column.
    individual_types = None if types_task is None else types_task.result()
    column = await read_derived(
        request, lambda connection: read_column(request, connection, entities, individual_types), state
    )
    context["column"], context["usages"] = column, None
    if usages_state is not None:
        usages = context["usages"] = await read_property_usages(request, state, counted_nodes(column))
        if usages.state != usages_state:
            not_cached()
    return templates.TemplateResponse(request, "entity.html", context | common)


def _first_page_redirect(
    request: Request, query: TabQuery, at: _TabUrls, slug: str, page: int | None
) -> Response | None:
    """Return a redirect from a paged tab's `page=1` to its URL without `page`, for a whole page at its own URL.

    A fragment is kept by the browser.
    """
    if query.panel or at.panel is not None:
        return None
    return first_page_redirect(request, page, href(request, with_query(at.page, [(TAB_PARAM, slug)]), at.fragment))


async def _member_page(request: Request, state: JobState, found: _Found, page: int, lenient: bool) -> MemberPage | None:
    """Return a page of a class's Individuals tab; None if it's past the last, unless `lenient`, when it's the first."""
    assert found.class_id is not None  # it has the tab
    class_id, count = found.class_id, found.members
    prefix: str = request.app.state.settings.reserved_prefix
    root = link_root(request.scope)

    def read(connection: sqlite3.Connection) -> MemberPage | None:
        try:
            return read_member_page(connection, class_id, page, prefix, root, count)
        except PageNotFoundError:
            if not lenient:
                return None
            not_cached()  # the key has the page asked for, so each past the last would make an entry
            return read_member_page(connection, class_id, 1, prefix, root, count)

    return await read_derived(request, read, state)


async def _individual_types(request: Request, state: JobState, individual: Entity) -> IndividualTypes | None:
    """Return an individual's named types, for its column; None if they can't be read, which is logged.

    The column then has no tree for them.
    """
    generation, graphs = ready_store(state)
    try:
        return await fetch_types(request.app.state.sparql, dataset_name(generation), individual.iri, graphs)
    except SparqlTimeoutError as error:  # not a fault in browl: no traceback
        logger.error("Couldn't read the types of %s for its hierarchy column: %s", logged_iri(individual.iri), error)
    except (SparqlError, RDFSyntaxError):
        logger.exception("Couldn't read the types of %s for its hierarchy column", logged_iri(individual.iri))
    not_cached()
    return None


def _hash_script(
    request: Request, prefix: str, path: str, prefix_only: bool, home: str | None = None
) -> dict[str, str]:
    """Return the hash-IRI script's attributes: its lookup route, the URL's path, if no entity has it, and any home."""
    return {
        "lookup": href(request, f"/{prefix}/{HASH_PATH}"),
        "path": path,
        "prefix_only": "true" if prefix_only else "false",
        "home": home or "",
    }


@reserved_router.api_route(f"/{FALLBACK_PATH}", methods=["GET", "HEAD"], include_in_schema=False)
async def entity_by_iri(request: Request, iri: str = "") -> Response:
    """Serve the page of the entity with IRI `iri`, if its URL is a fallback URL or shared by several IRIs.

    Any other entity is redirected to its own URL, so its page has one URL.
    """
    return _varied(await _entity_by_iri(request, iri))


async def _entity_by_iri(request: Request, iri: str) -> Response:
    prefix: str = request.app.state.settings.reserved_prefix
    query = read_tab_query(request)
    if query is None:
        return not_found(request)
    state = await request.app.state.jobs.current()
    found = await read_derived(request, lambda connection: _find_iri(connection, iri), state)
    own = [entity for entity in found.entities if entity.iri == iri]
    if not own:
        return not_found(request)
    entity = own[0]
    if entity.path == fallback_path(prefix, iri) or len(own) < len(found.entities):
        own_found = dataclasses.replace(found, entities=own)
        at = _TabUrls(fallback_path(prefix, iri))
        return await _negotiated(request, state, own_found, lambda: _page(request, state, prefix, own_found, query, at))
    # Not a RedirectResponse, which escapes its URL: stored URLs are in URI form already. A known tab is kept.
    known = query.tab in {tab.slug for tab in _tabs(found.members)}
    params = [(TAB_PARAM, query.tab)] if known and query.tab is not None else []
    if query.tab in PAGED_TABS:
        params += [(PAGE_PARAM, page) for page in request.query_params.getlist(PAGE_PARAM)]
    location = with_query(entity.path, params)
    return Response(status_code=302, headers={"Location": href(request, location, entity.fragment)})


@reserved_router.api_route(f"/{USAGE_COUNT_PATH}", methods=["GET", "HEAD"], include_in_schema=False)
async def usage_count(request: Request, iri: str = "") -> Response:
    """Serve the Usage tab's label of the entity with IRI `iri`, with its count ("Usage (128)"), which its page fetches.

    It's "Usage" if the count fails (`browl.usage_tab.read_count`).
    """
    state = await request.app.state.jobs.current()
    if not await read_derived(request, lambda connection: entities_with_iri(connection, iri), state):
        return not_found(request)
    count = await read_count(request, state, iri)
    return HTMLResponse(html.escape(usage_label(count)), headers=PANEL_HEADERS)


@reserved_router.api_route(f"/{HASH_PATH}", methods=["GET", "HEAD"], include_in_schema=False)
async def hash_entity(request: Request, path: str = "", fragment: str = "") -> Response:
    """Serve the page for a hash URL, given its path and fragment in URI form, for the hash-IRI script (U-13).

    The script shows the page's main content in place of its own page's. Other query parameters, such as the tab, are
    the hash URL's own. The path and fragment are put in the form the `entity` table stores (`uri_path`,
    `uri_fragment`), as browsers differ in what they escape (#229).
    """
    query = read_tab_query(request)
    if not path or not fragment or query is None:
        return not_found(request)
    path, fragment = uri_path(path), uri_fragment(fragment)
    state = await request.app.state.jobs.current()
    found = await read_derived(request, lambda connection: _find(connection, path, fragment), state)
    if not found.entities:
        return not_found(request)
    prefix: str = request.app.state.settings.reserved_prefix
    panel = with_query(f"/{prefix}/{HASH_PATH}", [("path", path), ("fragment", fragment)])
    # Lenient, as the page with the script is: one query serves every fragment on the path.
    at = _TabUrls(path, fragment, panel)
    return await _page(request, state, prefix, found, query, at, noindex=True, lenient=True)


@catch_all_router.api_route("/{_:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def entity_page(request: Request) -> Response:
    """Serve the page an entity URL's path leads to (DESIGN.md §2.3, Lookup); never one under the reserved prefix."""
    return _varied(await _entity_page(request))


async def _entity_page(request: Request) -> Response:
    prefix: str = request.app.state.settings.reserved_prefix
    path = request_path(request)
    query = read_tab_query(request)
    if query is None:
        return not_found(request)
    state = await request.app.state.jobs.current()
    found = await read_derived(request, lambda connection: _find(connection, path, None), state)
    if found.entities:
        hash_path = path if found.hash_prefix else None
        return await _negotiated(
            request, state, found, lambda: _page(request, state, prefix, found, query, _TabUrls(path), hash_path)
        )
    # `/` with no entity of its own goes to the home page (#259).
    root_target = home_href(request) if path == "/" and not query.panel else None
    if found.hash_prefix and not query.panel:
        context = {"hash_script": _hash_script(request, prefix, path, prefix_only=True, home=root_target)}
        return templates.TemplateResponse(request, "hash.html", context)
    if root_target is not None:
        # Temporary and not stored, as the next load can move the home page. Not a RedirectResponse, which escapes its
        # URL: stored URLs are in URI form already.
        return Response(status_code=302, headers={"Location": root_target, "Cache-Control": "no-store"})
    return not_found(request)

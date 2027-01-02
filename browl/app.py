"""The FastAPI application. Run it with one worker: `uvicorn browl.app:create_app --factory --workers 1`."""

import asyncio
import functools
import logging
import sqlite3
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Literal

import anyio
import httpx2
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect
from starlette.routing import Route

import browl
from browl import (
    admin,
    api,
    api_access,
    api_mentions,
    api_tokens,
    auth,
    derived,
    download,
    entity_rdf,
    hierarchy,
    imports,
    individuals,
    loading,
    logs,
    lookup,
    mcp_endpoint,
    mcp_page,
    oauth,
    pages,
    prose,
    robot,
    search,
    search_page,
    trees,
    users_page,
)
from browl.accounts import AccountStore
from browl.connections import ConnectionStore
from browl.derived import DerivedReader, NotCurrentError
from browl.enums import JobStage
from browl.fuseki import FusekiClient, dataset_graphs, ping
from browl.generations import Generations
from browl.jobs import STATE_DB, JobContext, JobRunner, JobState, StageFunction
from browl.mentions import MentionFinder
from browl.oauth_clients import Clients
from browl.page_cache import clear_page_cache, page_cache
from browl.pages import (
    ADMIN_PATH,
    API_ACCESS_PATH,
    API_PATH,
    LOAD_PROGRESS_PATH,
    MCP_PATH,
    MCP_TOOLS_PATH,
    PageFrame,
    SiteGate,
    SiteScheme,
    derived_not_current,
)
from browl.prctl import forbid_inspection
from browl.precache import keys as precache_keys
from browl.precache import stage as precache_stage
from browl.precache.core import has_loaded_imports
from browl.rate_limit import RateLimit
from browl.render import Renderer, RenderPool
from browl.requests_in_progress import RequestsInProgress, TrackRequests, client_gone
from browl.search_pool import SearchPool
from browl.settings import Settings, load_settings
from browl.static import VersionedStaticFiles
from browl.tasks import task_group
from browl.usage_tables import UsageTables
from browl.usages import UsageCounts, ready_store

logger = logging.getLogger(__name__)

FUSEKI_TIMEOUT_S = 2.0
"""Time limit for the health check's whole call to Fuseki, well under the container health check's own."""

LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
"""The hosts, besides `BASE_URL`'s, that `allowed_hosts` has."""


class Health(BaseModel):
    """Response of the health route.

    Attributes:
        status: Always "ok": the app is up, whatever Fuseki's state.
        fuseki: Whether Fuseki answered its ping.
    """

    status: Literal["ok"] = "ok"
    fuseki: Literal["up", "down"]


router = APIRouter()


@router.get("/health")
async def health(request: Request) -> Health:
    """Report that the app is up, and whether Fuseki answers.

    A Fuseki outage doesn't fail the check: the app stays up to serve its "not available" page (U-16), and Fuseki's
    container has its own health check.
    """
    client: httpx2.AsyncClient = request.app.state.fuseki_http
    return Health(fuseki="up" if await ping(client, FUSEKI_TIMEOUT_S) else "down")


async def _warm_up_hierarchies(data_dir: Path, generation: int, keys: Mapping[str, str]) -> None:
    """Work out what tree pages need of a generation's whole hierarchies (`browl.hierarchy.warm_up`).

    A failure is only logged, unless the generation's derived database isn't current, as before a rebuild. It has a
    connection of its own, so that the first page still finds whether the database is current.
    """

    def warm_up() -> None:
        with closing(derived.connect(data_dir, generation, keys)) as connection:
            hierarchy.warm_up(connection)

    try:
        await asyncio.to_thread(warm_up)
    except NotCurrentError:
        return
    except Exception:
        logger.exception("Couldn't work out the hierarchies' statistics of generation %d", generation)


async def _start_usage_table(tables: UsageTables, state: JobState, settings: Settings, keys: Mapping[str, str]) -> None:
    """Build the ready generation's usage table, if it isn't current, once its derived database is."""
    if state.served is None or not state.served.usable:
        return  # a job's, or a rebuild's, end starts it
    try:
        generation, graphs = ready_store(state)
    except NotCurrentError:
        return
    if await asyncio.to_thread(derived.is_current, settings.data_dir, generation, keys):
        await tables.start(generation, graphs)


async def _settle_access(accounts: AccountStore) -> None:
    """Bring API tokens and connected AI assistants in line with their owners' roles; a failure is only logged."""
    try:
        changed = await asyncio.to_thread(accounts.settle)
    except sqlite3.Error:
        logger.exception(
            "Couldn't bring the tokens and connections in %s in line with their owners' roles", accounts.path
        )
        return
    if changed:
        logger.info("Deleted or limited %d tokens and connections whose owners' roles ended or changed", changed)


def allowed_hosts(settings: Settings) -> list[str]:
    """Return the hosts that the MCP endpoint, and an app with authentication off, answer to, on any port.

    They're `BASE_URL`'s and `LOCAL_HOSTS`: only these name this machine for certain. With authentication off, a page
    from another name for it would be an admin (§2.11). `localhost` serves the container's health check, and `127.0.0.1`
    `browl demo`'s upload, and a proxy on the same host that doesn't pass on the `Host` header.
    """
    return [host for host in (settings.base_url.host, *LOCAL_HOSTS) if host]


def create_app(
    settings: Settings | None = None,
    fuseki_transport: httpx2.AsyncBaseTransport | None = None,
    oidc_transport: httpx2.AsyncBaseTransport | None = None,
    renderer: Renderer | None = None,
    stages: Mapping[JobStage, StageFunction] | None = None,
    usage_tables: bool | None = None,
    search_workers: bool = True,
) -> FastAPI:
    """Build the application, loading the settings from the environment, and setting up logging, unless they're given.

    On startup the app makes its process undumpable on Linux (`browl.prctl.forbid_inspection`), starts its render
    workers (`app.state.renderer`, a `browl.render.RenderPool`; DESIGN.md §2.1) and its search workers
    (`browl.search_pool.SearchPool`; §2.6, Any order), and waits until they're ready; it opens
    its Fuseki client, the load job runner (`app.state.jobs`) and the derived database's reader (`app.state.derived`,
    read through `browl.pages.read_derived`), and ends or limits the access of API tokens and connected AI assistants
    whose owners have lost their role (`browl.accounts.AccountStore.settle`), unless `AUTH_DISABLED`. If the ready
    generation's derived database isn't current (`browl.precache.keys`), e.g. after an upgrade changed the code that
    builds it, it's rebuilt in the background (`JobRunner.rebuild`, §2.4). Its usage table (`app.state.usage_tables`) is
    built in the background once it's current, if it isn't already. What tree pages need of the whole hierarchies is
    worked out at startup, and at each load's end (§2.5, Whole-ontology statistics). On shutdown a running usage table
    build, load job or rebuild is cancelled, the workers stopped, and the readers' connections closed. Pages are
    gated on the job state (`SiteGate`, §2.13). The MCP endpoint's server (`app.state.mcp`, `browl.mcp_endpoint`) runs
    from startup to shutdown. Admin routes need an admin signed in (§2.11), unless `AUTH_DISABLED`, when the app answers
    only to the hosts of `allowed_hosts`.

    Args:
        settings: The settings; loaded from the environment if not given.
        fuseki_transport: The transport for the Fuseki client, which tests replace; httpx2's default if not given.
        oidc_transport: The transport for sign-in's calls to Google, which tests replace; httpx2's default if not
            given.
        renderer: What renders panels' axioms, which tests replace; a `RenderPool` as the settings say if not given.
        stages: The load job's background stages; tests replace them. If not given: imports, reasoning, loading
            and pre-caching, and the derived database is rebuilt at startup if needed; if given, it never is. Either
            way, what no load needs any longer is deleted (`browl.generations`).
        usage_tables: Whether to build the usage tables in the background (`browl.usage_tables`): after each job
            that reaches ready, and at startup if the ready generation's isn't current. If not given, only when
            `stages` isn't.
        search_workers: Whether searches in any order run in worker processes, as the settings say; if not, in the
            thread pool, as tests have them, since starting workers takes time.

    Raises:
        pydantic.ValidationError: A setting is missing or invalid.
    """
    if settings is None:
        logs.configure()  # run by uvicorn, which leaves that to the app; tests give settings
        settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        forbid_inspection()  # before any worker starts, so none can read this process's secrets (DESIGN.md §2.1)
        app.state.download_streams = anyio.CapacityLimiter(download.STREAM_THREADS)
        app.state.conversions = download.Conversions()  # one at a time (`browl.download._convert`)
        # One entity at a time: Fuseki builds its RDF in its heap (`browl.entity_rdf.entity_rdf`).
        app.state.rdf_serializations = anyio.CapacityLimiter(1)
        app.state.mention_lookups = anyio.CapacityLimiter(prose.LOOKUP_THREADS)
        app.state.api_mention_lookups = anyio.CapacityLimiter(api_mentions.LOOKUP_THREADS)
        app.state.requests = RequestsInProgress()
        app.state.open_streams = anyio.CapacityLimiter(settings.max_download_streams)
        keys = precache_keys.build_keys(settings, precache_stage.HOOKS)
        app.state.renderer = renderer or RenderPool.from_settings(settings)
        pool = SearchPool.from_settings(settings, keys) if search_workers else None
        try:
            async with task_group() as starting:
                starting.create_task(app.state.renderer.start())
                if pool is not None:
                    starting.create_task(pool.start())
            async with serve(app, keys, pool):
                yield
        finally:
            try:
                await app.state.renderer.close()
            finally:
                if pool is not None:
                    await pool.close()

    @asynccontextmanager
    async def serve(app: FastAPI, keys: Mapping[str, str], pool: SearchPool | None) -> AsyncIterator[None]:
        async with httpx2.AsyncClient(base_url=str(settings.fuseki_url), transport=fuseki_transport) as client:
            app.state.fuseki_http = client
            app.state.sparql = FusekiClient(client)
            app.state.usage_counts = UsageCounts()
            if stages is None:
                functions: Mapping[JobStage, StageFunction] = {
                    JobStage.IMPORTS: imports.imports_stage,
                    JobStage.REASONING: robot.reasoning_stage,
                    JobStage.LOADING: functools.partial(loading.loading_stage, http=client),
                    JobStage.PRE_CACHING: functools.partial(precache_stage.pre_caching_stage, http=client),
                }
            else:
                functions = stages
            tables = app.state.usage_tables = UsageTables(settings.data_dir, app.state.sparql, keys)
            build_tables = stages is None if usage_tables is None else usage_tables
            app.state.derived = DerivedReader(settings.data_dir, keys)
            app.state.mentions = MentionFinder(app.state.derived, settings)
            generations = Generations(settings, client, app.state.derived, tables, app.state.requests)

            async def on_ready(context: JobContext) -> None:
                await _warm_up_hierarchies(settings.data_dir, context.generation, keys)
                if build_tables:
                    try:
                        await tables.start(context.generation, dataset_graphs(has_loaded_imports(context.imports)))
                    except Exception:
                        logger.exception("Couldn't start the usage table build of generation %d", context.generation)

            app.state.jobs = await JobRunner.open(
                settings,
                functions,
                on_ready=on_ready,
                kept_hashes=download.kept_hashes,
                on_switch=functools.partial(clear_page_cache, app),
                remove_unserved=generations.remove_unserved,
            )
            if not settings.auth_disabled:  # else no token is used, and `SEED_ADMINS` may be unset only for now
                await _settle_access(app.state.accounts)
            app.state.search = search.BACKEND(app.state.derived, pool)
            app.state.mcp = mcp_endpoint.tool_server(app)
            mcp_endpoint.start_transport(app.state.mcp, settings, allowed_hosts(settings))
            try:
                rebuilding = False
                if stages is None:
                    rebuilding = await app.state.jobs.rebuild(
                        functools.partial(precache_stage.rebuild, http=client),
                        functools.partial(derived.is_current, settings.data_dir, keys=keys),
                    )
                if not rebuilding and (ready := app.state.jobs.state.ready_generation) is not None:
                    await _warm_up_hierarchies(settings.data_dir, ready, keys)
                if build_tables and not rebuilding:  # else the rebuild's end starts it
                    await _start_usage_table(tables, app.state.jobs.state, settings, keys)
                async with app.state.mcp.session_manager.run():
                    yield
            finally:
                try:
                    try:
                        await app.state.jobs.close()  # first, as a job reaching ready starts a build
                    finally:
                        await tables.close()
                finally:
                    app.state.derived.close()

    reserved = f"/{settings.reserved_prefix}"
    # The API docs are admin routes (admin.py), not at FastAPI's default root paths, which would shadow entities.
    app = FastAPI(
        title=browl.DESCRIPTIVE_TITLE,
        version=browl.__version__,
        lifespan=lifespan,
        openapi_url=None,
        # Swagger UI's name for untagged routes (the pages and admin forms), kept first, then the API's sections.
        openapi_tags=[{"name": name} for name in ("default", *api.TAG_ORDER)],
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.oidc = auth.oidc_client(settings, oidc_transport)
    # The job runner creates and migrates its database.
    app.state.accounts = AccountStore(settings.data_dir / STATE_DB, settings.seed_admins, settings.auth_disabled)
    app.state.api_tokens = api_tokens.TokenStore(app.state.accounts)
    app.state.connections = ConnectionStore(app.state.accounts)
    app.state.oauth_clients = Clients()
    app.state.exchange_limit = RateLimit(auth.TOKEN_EXCHANGES_PER_MINUTE)
    app.state.page_cache = page_cache(settings)
    app.include_router(router, prefix=reserved)
    app.include_router(auth.router, prefix=reserved)
    app.include_router(admin.router, prefix=reserved)
    app.include_router(users_page.router, prefix=reserved)
    for section in (pages.API_SECTION, pages.ADMIN_SECTION):
        app.include_router(api_tokens.section_router(section), prefix=reserved)
    app.include_router(api_access.router, prefix=reserved)
    app.include_router(mcp_page.router, prefix=reserved)
    app.router.routes.append(Route(f"{reserved}/{MCP_PATH}", mcp_endpoint.Endpoint(), name="mcp_endpoint"))
    metadata_paths = oauth.add_routes(app)
    app.include_router(api.public, prefix=reserved)
    app.include_router(api.router, prefix=reserved)
    app.include_router(api.mentions_router(settings.mentions_max_chars), prefix=reserved)
    app.include_router(api.admin, prefix=reserved)
    app.include_router(lookup.reserved_router, prefix=reserved)
    app.include_router(trees.router, prefix=reserved)
    app.include_router(search_page.router, prefix=reserved)
    app.include_router(individuals.router, prefix=reserved)
    app.include_router(pages.router, prefix=reserved)
    app.include_router(download.router, prefix=reserved)
    app.include_router(entity_rdf.router, prefix=reserved)
    app.mount(f"{reserved}/static", VersionedStaticFiles(), name="static")
    app.include_router(lookup.catch_all_router)  # last, so every other route comes first (§2.3, Lookup)
    no_pages = [f"{reserved}/health", f"{reserved}/static", f"{reserved}/{oauth.TOKEN_PATH}", *metadata_paths]
    ungated = [
        f"{reserved}/{ADMIN_PATH}",
        f"{reserved}/{API_ACCESS_PATH}",
        f"{reserved}/{MCP_PATH}",
        f"{reserved}/{MCP_TOOLS_PATH}",
        f"{reserved}/{oauth.OAUTH_PATH}",
        f"{reserved}/{LOAD_PROGRESS_PATH}",
        *api.ungated_paths(reserved),
    ]
    app.add_middleware(TrackRequests)  # inside the gate, so its own pages, which read no load, aren't counted
    app.add_middleware(SiteGate, exempt=[*no_pages, *ungated])
    # Outside the gate, so its "loading" and "not available" pages have the frame too. The API's JSON needs no link.
    app.add_middleware(
        PageFrame,
        passthrough=[
            *no_pages,
            f"{reserved}/{API_PATH}",
            f"{reserved}/{download.DOWNLOAD_PATH}",
            f"{reserved}/{entity_rdf.RDF_PATH}",
        ],
        csp_exempt=[f"{reserved}/{ADMIN_PATH}/docs", f"{reserved}/{api.VERSION_PATH}/docs"],
    )
    # The MCP endpoint takes only tokens, so who's signed in isn't looked up for it.
    app.add_middleware(auth.RoleMark, passthrough=[*no_pages, f"{reserved}/{MCP_PATH}"])
    # Outside the gate and the admin check, so their refusals, and preflights, get the API's CORS headers.
    app.add_middleware(api.ApiCors, auth_disabled=settings.auth_disabled)
    # Outside all of those, so each can read the session. Lax, so the session comes back with
    # Google's redirect.
    app.add_middleware(
        SessionMiddleware,
        secret_key=auth.session_key(settings.data_dir),
        session_cookie=auth.SESSION_COOKIE,
        max_age=auth.SESSION_MAX_AGE_S,
        same_site="lax",
        https_only=settings.base_url.scheme == "https",
    )
    app.add_middleware(SiteScheme, scheme=settings.base_url.scheme, host=settings.base_url.host or "")
    if settings.auth_disabled:
        # Outermost, so a refused request reaches nothing else. With authentication off everyone is an admin, so
        # another site's domain resolved to this machine (DNS rebinding) must not get its pages as same-origin.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts(settings), www_redirect=False)
    app.add_exception_handler(NotCurrentError, derived_not_current)
    app.add_exception_handler(ClientDisconnect, client_gone)
    app.add_exception_handler(auth.SignInRequiredError, api_tokens.page_sign_in_required)
    app.add_exception_handler(auth.RoleNeededError, auth.role_needed)
    app.add_exception_handler(RequestValidationError, api.validation_error)
    app.add_exception_handler(Exception, api.server_error)
    return app

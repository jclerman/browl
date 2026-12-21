"""The FastAPI application. Run it with one worker: `uvicorn browl.app:create_app --factory --workers 1`."""

import asyncio
import functools
import logging
import sqlite3
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Literal

import anyio
import httpx2
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

import browl
from browl import (
    admin,
    admins_page,
    api,
    api_tokens,
    auth,
    derived,
    download,
    entity_rdf,
    imports,
    individuals,
    loading,
    lookup,
    pages,
    robot,
    search,
    search_page,
    trees,
)
from browl.admins import AdminStore
from browl.derived import DerivedReader, NotCurrentError
from browl.enums import JobStage
from browl.fuseki import FusekiClient, dataset_graphs, ping
from browl.jobs import STATE_DB, JobContext, JobRunner, JobState, StageFunction
from browl.page_cache import page_cache
from browl.pages import API_PATH, LOAD_PROGRESS_PATH, PageFrame, SiteGate, derived_not_current
from browl.prctl import forbid_inspection
from browl.precache import keys as precache_keys
from browl.precache import stage as precache_stage
from browl.precache.core import has_loaded_imports
from browl.render import Renderer, RenderPool
from browl.settings import Settings, load_settings
from browl.static import VersionedStaticFiles
from browl.usage_tables import UsageTables
from browl.usages import UsageCounts, ready_store

logger = logging.getLogger(__name__)

FUSEKI_TIMEOUT_S = 2.0
"""Time limit for the health check's whole call to Fuseki, well under the container health check's own."""

LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
"""The hosts, besides `BASE_URL`'s, that an app with authentication off answers to (`allowed_hosts`)."""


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


async def _start_usage_table(tables: UsageTables, state: JobState, settings: Settings, keys: Mapping[str, str]) -> None:
    """Build the ready generation's usage table, if it isn't current, once its derived database is."""
    if state.running:
        return  # a job's, or a rebuild's, end starts it
    try:
        generation, graphs = ready_store(state)
    except NotCurrentError:
        return
    if await asyncio.to_thread(derived.is_current, settings.data_dir, generation, keys):
        await tables.start(generation, graphs)


async def _remove_orphan_tokens(tokens: api_tokens.TokenStore, settings: Settings) -> None:
    """Delete the API tokens of owners no longer admins (`TokenStore.remove_orphans`); a failure is only logged."""
    try:
        removed = await asyncio.to_thread(tokens.remove_orphans, settings.seed_admins)
    except sqlite3.Error:
        logger.exception("Couldn't delete the API tokens of former admins from %s", tokens.path)
        return
    if removed:
        logger.info("Deleted %d API tokens of owners who are no longer admins", removed)


def allowed_hosts(settings: Settings) -> list[str]:
    """Return the hosts an app with authentication off answers to: `BASE_URL`'s and `LOCAL_HOSTS`, any port.

    Only these name this machine for certain; with authentication off, a page from another name for it would be an
    admin (§2.11). `localhost` serves the container's health check, and `127.0.0.1` `browl demo`'s upload.
    """
    return [host for host in (settings.base_url.host, *LOCAL_HOSTS) if host]


def create_app(
    settings: Settings | None = None,
    fuseki_transport: httpx2.AsyncBaseTransport | None = None,
    oidc_transport: httpx2.AsyncBaseTransport | None = None,
    renderer: Renderer | None = None,
    stages: Mapping[JobStage, StageFunction] | None = None,
    usage_tables: bool | None = None,
) -> FastAPI:
    """Build the application, loading the settings from the environment unless given.

    On startup the app makes its process undumpable on Linux (`browl.prctl.forbid_inspection`), starts its render
    workers (`app.state.renderer`, a `browl.render.RenderPool`; DESIGN.md §2.1), and waits until they're ready; it
    opens its Fuseki client, the load job runner (`app.state.jobs`) and the derived database's reader
    (`app.state.derived`, read through `browl.pages.read_derived`), and deletes the API tokens of owners who are no
    longer admins (`browl.api_tokens.TokenStore.remove_orphans`). If the ready generation's derived database isn't
    current (`browl.precache.keys`), e.g. after an upgrade changed the code that builds it, it's rebuilt in the
    background (`JobRunner.rebuild`, §2.4). Its usage table (`app.state.usage_tables`) is built in the background once
    it's current, if it isn't already. On shutdown a running usage table build, load job or rebuild is cancelled, the
    render workers stopped, and the readers' connections closed. Pages are gated on the job state (`SiteGate`, §2.13).
    Admin routes need an admin signed in (§2.11), unless `AUTH_DISABLED`, when the app answers only to the hosts of
    `allowed_hosts`.

    Args:
        settings: The settings; loaded from the environment if not given.
        fuseki_transport: The transport for the Fuseki client, which tests replace; httpx2's default if not given.
        oidc_transport: The transport for sign-in's calls to Google, which tests replace; httpx2's default if not
            given.
        renderer: What renders panels' axioms, which tests replace; a `RenderPool` as the settings say if not given.
        stages: The load job's background stages; tests replace them. If not given: imports, reasoning, loading
            and pre-caching, and the derived database is rebuilt at startup if needed; if given, it never is. Either
            way, each job that reaches ready deletes the previous derived databases.
        usage_tables: Whether to build the usage tables in the background (`browl.usage_tables`): after each job
            that reaches ready, and at startup if the ready generation's isn't current. If not given, only when
            `stages` isn't.

    Raises:
        pydantic.ValidationError: A setting is missing or invalid.
    """
    if settings is None:
        settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        forbid_inspection()  # before any worker starts, so none can read this process's secrets (DESIGN.md §2.1)
        app.state.download_streams = anyio.CapacityLimiter(download.STREAM_THREADS)
        # One at a time each: the ontology's conversions (`browl.download._convert`), and Fuseki's serializations of
        # entities' RDF, which it builds in its heap (`browl.entity_rdf.entity_rdf`).
        app.state.conversions = anyio.CapacityLimiter(1)
        app.state.rdf_serializations = anyio.CapacityLimiter(1)
        app.state.open_streams = anyio.CapacityLimiter(settings.max_download_streams)
        app.state.renderer = renderer or RenderPool.from_settings(settings)
        await app.state.renderer.start()
        try:
            async with serve(app):
                yield
        finally:
            await app.state.renderer.close()

    @asynccontextmanager
    async def serve(app: FastAPI) -> AsyncIterator[None]:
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
            keys = precache_keys.build_keys(settings, precache_stage.HOOKS)
            tables = app.state.usage_tables = UsageTables(settings.data_dir, app.state.sparql, keys)
            build_tables = stages is None if usage_tables is None else usage_tables

            async def on_ready(context: JobContext) -> None:
                if build_tables:  # first, as it cancels an older generation's build, which reads its derived file
                    try:
                        await tables.start(context.generation, dataset_graphs(has_loaded_imports(context.imports)))
                    except Exception:
                        logger.exception("Couldn't start the usage table build of generation %d", context.generation)
                await precache_stage.remove_previous(context)

            app.state.jobs = await JobRunner.open(
                settings, functions, on_ready=on_ready, kept_hashes=download.kept_hashes
            )
            await _remove_orphan_tokens(app.state.api_tokens, settings)
            app.state.derived = DerivedReader(settings.data_dir, keys)
            app.state.search = search.BACKEND(app.state.derived)
            try:
                rebuilding = False
                if stages is None:
                    rebuilding = await app.state.jobs.rebuild(
                        functools.partial(precache_stage.rebuild, http=client),
                        functools.partial(derived.is_current, settings.data_dir, keys=keys),
                    )
                if build_tables and not rebuilding:  # else the rebuild's end starts it
                    await _start_usage_table(tables, app.state.jobs.state, settings, keys)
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
    app.state.admins = AdminStore(settings.data_dir / STATE_DB)  # the job runner creates and migrates it
    app.state.api_tokens = api_tokens.TokenStore(settings.data_dir / STATE_DB)  # likewise
    app.state.exchange_limit = auth.ExchangeLimit()
    app.state.page_cache = page_cache(settings)
    app.include_router(router, prefix=reserved)
    app.include_router(auth.router, prefix=reserved)
    app.include_router(admin.router, prefix=reserved)
    app.include_router(admins_page.router, prefix=reserved)
    app.include_router(api_tokens.router, prefix=reserved)
    app.include_router(api.public, prefix=reserved)
    app.include_router(api.router, prefix=reserved)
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
    no_pages = [f"{reserved}/health", f"{reserved}/static"]
    ungated = [f"{reserved}/admin", f"{reserved}/{LOAD_PROGRESS_PATH}", *api.ungated_paths(reserved)]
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
        csp_exempt=[f"{reserved}/admin/docs", f"{reserved}/{api.VERSION_PATH}/docs"],
    )
    app.add_middleware(auth.AdminMark, passthrough=no_pages)
    # Outside the gate and the admin check, so their refusals, and preflights, get the API's CORS headers.
    app.add_middleware(api.ApiCors, auth_disabled=settings.auth_disabled)
    # Outermost but the host check, so every layer within can read the session. Lax, so the session comes back with
    # Google's redirect.
    app.add_middleware(
        SessionMiddleware,
        secret_key=auth.session_key(settings.data_dir),
        session_cookie=auth.SESSION_COOKIE,
        max_age=auth.SESSION_MAX_AGE_S,
        same_site="lax",
        https_only=settings.base_url.scheme == "https",
    )
    if settings.auth_disabled:
        # Outermost, so a refused request reaches nothing else. With authentication off everyone is an admin, so
        # another site's domain resolved to this machine (DNS rebinding) must not get its pages as same-origin.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts(settings), www_redirect=False)
    app.add_exception_handler(NotCurrentError, derived_not_current)
    app.add_exception_handler(auth.SignInRequiredError, auth.sign_in_required)
    app.add_exception_handler(auth.NotAdminError, auth.not_admin)
    app.add_exception_handler(RequestValidationError, api.validation_error)
    app.add_exception_handler(Exception, api.server_error)
    return app

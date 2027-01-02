"""Admin routes, under `/{RESERVED_PREFIX}/admin` (DESIGN.md §2.13): only admins may use them (§2.11).

Signing in and out, under the same prefix but open to everyone, is in `browl.auth`.
"""

import logging
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Request, Response, status
from fastapi.openapi.docs import get_swagger_ui_oauth2_redirect_html
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from browl.api_models import bad_parameters_as_400, named_unions
from browl.auth import require_admin
from browl.compressed import GZIP_SUFFIX
from browl.enums import Cancellable, Reasoner, SiteState, Work
from browl.job_view import (
    Activity,
    CancelOffer,
    job_cancel_offer,
    progress_context,
    usage_table_activity,
    usage_table_cancel_offer,
)
from browl.jobs import (
    AN_ADMIN,
    JobCancelledError,
    JobFinishingError,
    JobRunner,
    JobRunningError,
    JobState,
    NotCancelledError,
)
from browl.pages import ADMIN_PATH, API_PATH, FORM_LIMITS, is_htmx, link_root, route_href, same_origin, templates
from browl.routes import router_path
from browl.swagger_ui import swagger_ui_html
from browl.upload import FORMATS, StorageError, UploadError, receive_upload
from browl.usage_tables import UsageTables
from browl.usages import MAX_STREAMED_USAGES

logger = logging.getLogger(__name__)

STATUS_POLL_S = 2
"""How often the status fragment polls itself while a job runs or finishes, or background work runs."""

BACKGROUND_POLL = "background"
"""The query parameter of the status fragment's polls while only background work runs (`job_status`)."""

UPLOADING_POLL = "uploading"
"""The query parameter of the status fragment's polls while the upload page sends its form (`job_status`)."""

router = APIRouter(prefix=f"/{ADMIN_PATH}", dependencies=[Depends(require_admin)])
"""The admin routes; every one needs an admin signed in."""


@router.get(router_path("status", router.prefix), response_class=HTMLResponse)
async def job_status(request: Request) -> Response:
    """Show the load job's stage, start time, and failed stage and reason (A-5, A-6).

    An htmx request gets just the status fragment, which polls this route while a job runs, and then until uploads can
    start again (`JobRunner.finishing`); any other request gets a page. A poll that finds that over gets `HX-Redirect`
    to a fresh GET of its page, so the header shows the new ontology (#101); a reload would re-send a refused upload's
    POST. The fresh page's fragment doesn't poll so, so there's no loop. The upload page doesn't follow the redirect,
    but updates itself in place, which keeps the file chosen (`static/upload.js`).

    After that, the fragment polls while background work runs, such as the usage table's build (P-27c), with
    `?background`, so such a poll swaps in the fragment rather than redirecting; the polling stops once the work ends.

    While the upload page sends its form, its polls have `?uploading`: the fragment goes on polling so, whether the job
    hasn't started yet or has ended, and never redirects, which would lose the upload's own result (`static/upload.js`).

    A client that accepts JSON and not HTML, such as the `browl` command, gets the state as JSON (`status_json`).
    """
    htmx = is_htmx(request)
    job = await request.app.state.jobs.current()
    headers = {"Cache-Control": "no-store"}
    if wants_json(request):
        return JSONResponse(status_json(job), headers=headers)
    context = _status_context(request, job)
    if htmx and not context["uploads_wait"] and not {BACKGROUND_POLL, UPLOADING_POLL} & request.query_params.keys():
        headers["HX-Redirect"] = _polling_page(request)
    return templates.TemplateResponse(
        request,
        "admin/_job_status.html" if htmx else "admin/status.html",
        context,
        headers=headers,
    )


def wants_json(request: Request) -> bool:
    """Return whether the client accepts JSON and not HTML, as the `browl` command does and browsers don't."""
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


def status_json(job: JobState) -> dict[str, Any]:
    """Return the latest load job's outcome so far, and which load the site serves, for `browl.cli.wait_for_load`.

    `served_generation` is None while the site can't serve one, as during a rebuild of its derived data.
    """
    return {
        "generation": job.generation,
        "stage": job.stage,
        "running": job.running,
        "failed_stage": job.failed_stage,
        "reason": job.reason,
        "served_generation": job.ready_generation if job.site is SiteState.AVAILABLE else None,
    }


def status_context(
    job: JobState,
    tables: UsageTables | None = None,
    finishing: Work | None = None,
    cancelling: bool = False,
    while_uploading: bool = False,
) -> dict[str, Any]:
    """Return what the status fragment (`admin/_job_status.html`) renders.

    That's the job, its progress, with the IRI a stage is working on (`progress_context`), the background work, and what
    can be canceled: the job, or once it's over with, the background work. And the load that's served, if it's another
    than the job's (`served`): its job, and its progress.

    Args:
        job: The job state.
        tables: The usage tables, whose build of the ready generation's table shows once no job is running.
        finishing: What the ended job still holds up uploads for (`JobRunner.finishing`), if anything.
        cancelling: Whether the job has been canceled, but hasn't stopped yet (`JobRunner.cancelling`).
        while_uploading: Whether it's for the upload page while that sends its form (`UPLOADING_POLL`).
    """
    background: Activity | None = None
    background_cancel: CancelOffer | None = None
    background_failed = background_cancelled = False
    if tables is not None and not job.running and job.ready_generation is not None:
        if (progress := tables.progress(job.ready_generation)) is not None:
            background = usage_table_activity(progress)
            background_cancel = None if finishing else usage_table_cancel_offer(job.ready_generation)
        background_failed = tables.failed(job.ready_generation)
        background_cancelled = tables.cancelled(job.ready_generation)
    served = None
    if job.site is SiteState.AVAILABLE and job.served is not None and job.served.generation != job.generation:
        served = {"job": job.served.job, **progress_context(job.served.job)}
    return {
        "job": job,
        **progress_context(job, with_iri=True),
        "served": served,
        "finishing": finishing,
        "uploads_wait": job.running or finishing is not None,
        "cancel": None if cancelling else job_cancel_offer(job),
        "canceling": cancelling,
        "cancel_refused": None,
        "background": background,
        "background_cancel": background_cancel,
        "most_without_table": MAX_STREAMED_USAGES,
        "background_failed": background_failed,
        "background_cancelled": background_cancelled,
        "background_poll": BACKGROUND_POLL,
        "while_uploading": while_uploading,
        "uploading_poll": UPLOADING_POLL,
        "poll_s": STATUS_POLL_S,
    }


def _status_context(request: Request, job: JobState) -> dict[str, Any]:
    """Return `status_context` for the app that got the request."""
    state = request.app.state
    while_uploading = is_htmx(request) and UPLOADING_POLL in request.query_params
    tables = getattr(state, "usage_tables", None)
    return status_context(job, tables, state.jobs.finishing, state.jobs.cancelling, while_uploading)


def _polling_page(request: Request) -> str:
    """Return the path of the admin page an htmx poll came from (`HX-Current-URL`), or else the status page's.

    Only the path is compared, so another origin's URL with the upload page's path passes; that's harmless, as the
    result is always one of the two pages' own paths.
    """
    status_path = request.url_for("job_status").path
    current = urlsplit(request.headers.get("HX-Current-URL", "")).path
    return current if current in {status_path, request.url_for("upload_page").path} else status_path


@router.post(
    "/cancel",
    response_class=HTMLResponse,
    dependencies=[Depends(same_origin)],
    **FORM_LIMITS,
)
async def cancel(
    request: Request,
    kind: Annotated[Cancellable, Form()],
    generation: Annotated[int, Form()],
    stays_available: Annotated[bool, Form()],
) -> Response:
    """Cancel the running load or rebuild, or the usage table's build (A-10), as the status's Cancel form asks.

    Only what the form was shown for is canceled, and only if the site still goes on serving an ontology, if the form
    said so; else the status says why not. A job stops in its own time, which the status shows. The log says who
    canceled what.

    An htmx request gets the status fragment, and the reason if refused, for the page it's on; any other request is
    redirected to the status page, or gets it, as a 409, with the reason.
    """
    state = request.app.state
    jobs: JobRunner = state.jobs
    tables: UsageTables = state.usage_tables
    # Not whom an old session names, with authentication off
    by: str = (None if state.settings.auth_disabled else request.state.user) or AN_ADMIN
    refused: str | None = None
    await jobs.current()  # another server worker's job, too
    try:
        if kind is Cancellable.USAGE_TABLE:
            cancelled = await tables.cancel_build(generation)
        else:
            cancelled = jobs.cancel(kind, generation, stays_available=stays_available, by=by)
    except NotCancelledError as error:
        refused = str(error)
    else:
        if cancelled:
            logger.info("%s canceled: generation %d, by %s", kind.capitalize(), generation, by)
    htmx = is_htmx(request)
    if refused is None and not htmx:
        return RedirectResponse(route_href(request, "job_status"), status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request,
        "admin/_cancel_response.html" if htmx else "admin/status.html",
        {**_status_context(request, await jobs.current()), "cancel_refused": refused},
        status.HTTP_200_OK if htmx else status.HTTP_409_CONFLICT,  # htmx swaps in no error's response
        headers={"Cache-Control": "no-store"},
    )


REASONER_LABELS = {Reasoner.NONE: "None", Reasoner.ELK: "ELK", Reasoner.HERMIT: "HermiT"}
"""The upload form's reasoner choices (A-3), the first the default."""


async def _upload_page(
    request: Request, error: str | None = None, status_code: int = status.HTTP_200_OK
) -> HTMLResponse:
    job = await request.app.state.jobs.current()
    return templates.TemplateResponse(
        request,
        "admin/upload.html",
        {
            **_status_context(request, job),
            "reasoners": list(REASONER_LABELS.items()),
            "accept": ",".join([*sorted(FORMATS), GZIP_SUFFIX]),  # browsers match only a file's last suffix
            "error": error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


async def refusal(request: Request, reason: str, status_code: int) -> Response:
    """Return a refused upload's response: the upload page with the reason, or `{"detail": reason}` (`wants_json`).

    The JSON is as the API's errors have it.
    """
    if wants_json(request):
        return JSONResponse({"detail": reason}, status_code, headers={"Cache-Control": "no-store"})
    return await _upload_page(request, reason, status_code)


@router.get(router_path("upload", router.prefix), response_class=HTMLResponse)
async def upload_page(request: Request) -> HTMLResponse:
    """Show the upload form (A-2, A-3) and the load job's status (A-5, A-6)."""
    return await _upload_page(request)


@router.post(router_path("upload", router.prefix), response_class=HTMLResponse, dependencies=[Depends(same_origin)])
async def upload(request: Request) -> Response:
    """Start a load job that replaces the ontology with the uploaded file, streamed to the jobs volume (A-2, A-4).

    The body is a multipart form: a `reasoner` field (`none`, `elk` or `hermit`), optionally a `stop_serving` field,
    then an `ontology` file (`.ttl`, `.rdf`, `.owl` as RDF/XML, or `.ofn`, each optionally gzipped, e.g. `.ttl.gz`).
    The current ontology is served until the new one is ready, and still is if the load fails; with `stop_serving` as
    `true`, it's deleted once the new one's triples are about to be stored, to save space. The form is read as it
    streams in, so FastAPI can't describe it.

    On success, redirects to the upload page, which shows the job's progress; for a client that asks for JSON
    (`wants_json`), the redirect's body has the job's `generation`, by which to follow it in the status route's JSON. A
    refused upload gets the page with the reason: 400 if the request was invalid, 403 if it came from another site's
    page, 409 if a job was already running, or what the last one no longer needs was still being removed, or an admin
    canceled this one as the file arrived, 413 if it's
    larger than `MAX_UPLOAD_BYTES` (a gzipped file, than a fifth of it as sent, or than all of it decompressed), 507 if
    the jobs volume is full or would be, 500 if the file couldn't be stored for another reason. Or the reason as JSON,
    for a client that asks for it (`refusal`).
    """
    # A refusal before the body has been read (e.g. a bad suffix, or 409) responds while the browser may still be
    # sending a large file. Some browsers might then show a connection reset instead of the page (review C3); curl and
    # a client that sends the whole body first both got the page from uvicorn, so it's unconfirmed. If it shows up,
    # read and discard the rest of the body, up to a cap, before responding.
    try:
        context = await receive_upload(request, request.app.state.jobs)
    except UploadError as error:
        return await refusal(request, str(error), error.status_code)
    except StorageError as error:
        code = status.HTTP_507_INSUFFICIENT_STORAGE if error.no_space else status.HTTP_500_INTERNAL_SERVER_ERROR
        return await refusal(request, str(error), code)
    except (JobCancelledError, JobFinishingError) as error:
        return await refusal(request, str(error), status.HTTP_409_CONFLICT)
    except JobRunningError:
        return await refusal(request, "a load job is already running", status.HTTP_409_CONFLICT)
    page = request.url_for("upload_page").path
    if wants_json(request):
        return JSONResponse({"generation": context.generation}, status.HTTP_303_SEE_OTHER, headers={"Location": page})
    return RedirectResponse(page, status.HTTP_303_SEE_OTHER)


@router.get("/openapi.json", include_in_schema=False)
async def openapi(request: Request) -> JSONResponse:
    """Return the OpenAPI schema of the app's API, with the root path as its server, as FastAPI's own route does.

    Without it, Swagger UI's "Try it out" would call paths missing the root path when the app is served under one. Its
    unions of axioms and class expressions are named (`browl.api_models.named_unions`), else Swagger UI freezes.
    """
    schema: dict[str, Any] | None = getattr(request.app.state, "admin_openapi", None)
    if schema is None:
        api_root = f"/{request.app.state.settings.reserved_prefix}/{API_PATH}"  # as `is_api` has it
        schema = request.app.state.admin_openapi = bad_parameters_as_400(named_unions(request.app.openapi()), api_root)
    return JSONResponse(with_root_server(schema, request))


def with_root_server(schema: dict[str, Any], request: Request) -> dict[str, Any]:
    """Return an OpenAPI schema with the app's root path as its first server, if it's served under one."""
    root_path = link_root(request.scope)
    servers = schema.get("servers", [])
    if root_path and root_path not in {server.get("url") for server in servers}:
        schema = {**schema, "servers": [{"url": root_path}, *servers]}
    return schema


@router.get("/docs", include_in_schema=False)
async def swagger_ui(request: Request) -> HTMLResponse:
    """Show the API docs in Swagger UI."""
    return swagger_ui_html(
        request,
        openapi_url=request.url_for("openapi").path,
        title=f"{request.app.title} - Swagger UI",
        oauth2_redirect_url=request.url_for("swagger_ui_redirect").path,
    )


@router.get("/docs/oauth2-redirect", include_in_schema=False)
async def swagger_ui_redirect() -> HTMLResponse:
    """Serve Swagger UI's OAuth2 redirect page."""
    return get_swagger_ui_oauth2_redirect_html()

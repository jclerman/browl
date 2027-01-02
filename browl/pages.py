"""Templates, the page frame, the "loading" and "not available" pages (U-16), and derived reads.

The gate and the frame are plain ASGI middleware, not route dependencies, so they also cover paths no route matches,
and they leave request bodies alone, so admin uploads stream through them untouched.

Pages read whole-ontology data only from the derived database (N-4), through `read_derived`.
"""

import logging
import re
import sqlite3
import urllib.parse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any, NamedTuple, TypedDict

import idna.core
import jinja2
import regex
from fastapi import APIRouter, HTTPException, status
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.templating import Jinja2Templates
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from browl.derived import DerivedReader, NotCurrentError, entities_with_iri, read_meta, ready_generation
from browl.enums import EntityType, Role, SiteState
from browl.job_view import progress_context
from browl.jobs import JobState
from browl.owl import manchester_lines
from browl.search import MAX_QUERY_CHARS
from browl.settings import Settings
from browl.static import static_url
from browl.tabs import with_query
from browl.urls import FALLBACK_PATH

logger = logging.getLogger(__name__)


class _FormParts(TypedDict, total=False):
    """The parts allowed in a form, with the types of FastAPI's own `_FormLimits`, which is private."""

    max_fields: int
    max_files: int
    max_part_size: int


class FormLimits(TypedDict):
    """FastAPI's limits on a request's body, as a router or a route takes them (`FORM_LIMITS`)."""

    max_body_size: int
    form_limits: _FormParts


FORM_LIMITS = FormLimits(max_body_size=4096, form_limits={"max_files": 0})
"""The limits of the admin pages' small forms, with room to spare: a larger body gets 413, and a file part 400.

FastAPI parses a `Form()` body before the dependencies run, so before `require_admin` and `same_origin`; the limits
bound what anyone, signed in or not, can make it read."""


class SectionTab(NamedTuple):
    """A tab of a section of browl's own pages.

    Attributes:
        route: The name of its page's route.
        label: Its link text.
    """

    route: str
    label: str


class SiteSection(NamedTuple):
    """A section of browl's own pages, which the navigation bar links, with tabs (`_section_tabs.html`).

    Attributes:
        path: Its path under the reserved prefix, which its tabs' pages are at or under.
        name: The navigation bar's link to it, and its tabs' accessible name.
        tabs: Its tabs, in order; each section has a Tokens & Connections one (`tokens_route`).
    """

    path: str
    name: str
    tabs: tuple[SectionTab, ...]

    @property
    def tokens_route(self) -> str:
        """The name of the route of its Tokens & Connections tab (`browl.api_tokens`)."""
        return next(tab.route for tab in self.tabs if tab.label == TOKENS_LABEL)


class TreePage(NamedTuple):
    """A hierarchy's tree page.

    Attributes:
        slug: Its path segment under `tree/`.
        label: Its link text.
        hierarchy: Its hierarchy.
    """

    slug: str
    label: str
    hierarchy: EntityType


@dataclass(frozen=True)
class Fold:
    """Where a long list is folded (U-58): its first items shown, the rest in a disclosure, if they're more than a few.

    Attributes:
        shown: How many items are shown above the fold.
        most: How many items a list may have unfolded; a longer one is folded after `shown`. At least `shown` + 2, so
            a disclosure never hides just one or two.
    """

    shown: int
    most: int

    def split[T](self, items: Sequence[T]) -> tuple[Sequence[T], Sequence[T]]:
        """Return the items shown, and those folded: none, if they're no more than `most`.

        >>> Fold(shown=2, most=3).split("abc"), Fold(shown=2, most=3).split("abcd")
        (('abc', ''), ('ab', 'cd'))
        """
        if len(items) <= self.most:
            return items, items[:0]
        return items[: self.shown], items[self.shown :]


PACKAGE_DIR = Path(__file__).parent
RETRY_AFTER_S = 10
"""How soon a client should retry while a load runs: the loading page's `Retry-After` and its refresh interval."""


MAX_NAME_CHARS = 300
"""The longest name pages and the JSON API give; a longer one is cut short (`cut_name`, DESIGN.md §2.9). It's about
twice the longest seen in a real ontology: 153, in NCBITaxon."""

MAX_IRI_CHARS = 200
"""The longest IRI a page shows as text; a longer one is cut short (`cut_text`, DESIGN.md §2.8), and isn't a link to
itself, which could hide where it goes."""

MAX_LITERAL_CHARS = 1_000
"""The longest literal an axiom shows, or other text between its IRIs and keywords; a longer one is cut short."""

MAX_LANGUAGE_CHARS = 35
"""The longest language tag a page gives as an element's `lang`, BCP 47's practical limit (RFC 5646 §4.4.1); a longer
one is shown cut short, and not given."""

VALUE_FOLD = Fold(shown=5, most=7)
"""Where an annotations panel folds a property's values (U-58): Uberon's ontology has dozens of contributors."""

LIST_FOLD = Fold(shown=12, most=15)
"""Where the home page folds its prefixes and its imports (U-58)."""

SITE_NAME = "browl"
"""browl's name, which page titles end with when the ontology has no title."""

PROJECT_URL = "https://github.com/jclerman/browl"
"""Where the navigation bar's "hosted with browl" credit links: the repository, until browl has a documentation site."""

TREES = (
    TreePage("classes", "Classes", EntityType.CLASS),
    TreePage("object-properties", "Object properties", EntityType.OBJECT_PROPERTY),
    TreePage("data-properties", "Data properties", EntityType.DATA_PROPERTY),
    TreePage("annotation-properties", "Annotation properties", EntityType.ANNOTATION_PROPERTY),
)
"""Each hierarchy's tree page (DESIGN.md §2.13), in the navigation bar's order."""

INDIVIDUALS_PATH = "individuals"
"""The path under the reserved prefix of the list of every named individual (`browl.individuals`), which the navigation
bar links after the tree pages."""

INDIVIDUALS_LABEL = "Individuals"
"""The navigation bar's link to that list, and its title; the Individuals tab's label, before its count."""

API_PATH = "api"
"""The JSON API's path under the reserved prefix (DESIGN.md §2.13), above its versions, such as `api/v1`
(`browl.api`); its responses are JSON, the gate's included."""

SEARCH_PATH = "search"
"""The search route's path under the reserved prefix (`browl.search_page`), which the navigation bar's box opens."""

API_ACCESS_PATH = "api-access"
"""The path under the reserved prefix of the page that says how to get API access (`browl.api_access`), which the
navigation bar links, and the API's refusals name."""

ADMIN_PATH = "admin"
"""The path under the reserved prefix that the admin pages are under, and signing in and out (`browl.auth`)."""

TOKENS_LABEL = "Tokens & Connections"
"""The tab of a user's API tokens and connected AI assistants, in both sections, and the pages' links to it."""

API_SECTION = SiteSection(
    API_ACCESS_PATH,
    "API",
    (SectionTab("api_access_page", "Overview"), SectionTab("api_tokens_page", TOKENS_LABEL)),
)
"""The API section, for everyone; its tabs are for those with a role."""

ADMIN_SECTION = SiteSection(
    ADMIN_PATH,
    "Admin",
    (
        SectionTab("upload_page", "Upload"),
        SectionTab("job_status", "Status"),
        SectionTab("users_page", "Users"),
        SectionTab("admin_tokens_page", TOKENS_LABEL),
    ),
)
"""The admin section, for admins only."""

MCP_PATH = "mcp"
"""The MCP endpoint's path under the reserved prefix (`browl.mcp_endpoint`), which AI assistants connect to."""

MCP_TOOLS_PATH = "mcp-tools"
"""The path under the reserved prefix of the page that documents the MCP endpoint's tools (`browl.mcp_page`)."""

SUGGEST_PARAM = "suggest"
"""The query parameter that asks for the autocomplete fragment, as `suggest=1`, rather than the search page."""

SUB_PROPERTY_VALUES_PARAM = "sub_property_values"
"""The query parameter that, as `sub_property_values=true`, has a search count values entailed through sub-properties.

Without it only direct values count, as the search page's switch submits nothing when it's off."""

SEARCH_DEFAULTS = ((SUB_PROPERTY_VALUES_PARAM, "true"),)
"""The filters of a search from any page but the search page, and those that page opens with: (parameter, value) pairs.

Filters saved in the browser replace them (`static/search.js`)."""

LOAD_PROGRESS_PATH = "load-progress"
"""The path under the reserved prefix of the "loading" page's progress (`load_progress`), which the gate passes."""

POLICY_WITHOUT_FORM_ACTION = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none';"
    " frame-ancestors 'none'"
)
"""The `Content-Security-Policy` of a page whose form's answer redirects to another site (`browl.oauth.authorize`).

Browsers apply `form-action` to such redirects too."""

CONTENT_SECURITY_POLICY = f"{POLICY_WITHOUT_FORM_ACTION}; form-action 'self'"
"""The `Content-Security-Policy` of browl's own pages (DESIGN.md §2.9)."""

SECURITY_HEADERS = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
"""Headers every response gets, including those the policy exempts."""

PANEL_HEADERS = {"X-Robots-Tag": "noindex"}
"""The headers of a tab panel served alone, which isn't a page."""

POSITIVE_INTEGER = re.compile(r"[1-9][0-9]{0,8}")
"""A positive integer without a sign or leading zeros, as a paged URL's `offset=` or `page=` gives it, so each page has
one URL."""

_INVISIBLE = regex.compile(r"[\p{Default_Ignorable_Code_Point}\p{Cc}\p{Cf}\p{Z}\p{Co}\p{Cn}\p{Cs}]")
"""The characters `visible_iri` encodes, joiners in context aside."""

_JOINERS = "\u200c\u200d"
"""Zero-width non-joiner and joiner, shown as they are where IDNA2008 allows them (`visible_iri`)."""

_JOINER_CONTEXT = 32
"""How many characters either side of a joiner IDNA2008's rule is checked over; a joiner further from its letters is
encoded."""


@dataclass(frozen=True)
class OntologyLink:
    """The served ontology's name and home page, and its load, for the navigation bar.

    Attributes:
        name: Its display name, else its IRI, cut short (`cut_name`); None if it has neither.
        path: The home page's path, from the app's root; None if the ontology has no page.
        fragment: The home page's fragment, if its IRI is a hash IRI.
        title: Its display name, cut short; None if it has none. Page titles end with it.
        load: When its load started (`browl.derived.Meta.loaded_at`), in microseconds since the epoch, which the
            search box's saved filters are tied to (DESIGN.md §2.9, Search); None if no ontology is served.
    """

    name: str | None = None
    path: str | None = None
    fragment: str | None = None
    title: str | None = None
    load: int | None = None


NO_LINK = OntologyLink()


def kept_chars(text: str, limit: int) -> int:
    """Return how many of a text's characters `cut_text` keeps, not counting the `…` it adds."""
    return len(text) if len(text) <= limit else limit - 1


def cut_text(text: str, limit: int) -> str:
    """Return text cut to `limit` characters, ending with `…` if it was longer."""
    kept = kept_chars(text, limit)
    return text if kept == len(text) else f"{text[:kept]}…"


def cut_name(name: str) -> str:
    """Return a name cut to `MAX_NAME_CHARS`, ending with `…` if it was longer: labels can be huge (DESIGN.md §2.9)."""
    return cut_text(name, MAX_NAME_CHARS)


def name_sql(column: str) -> str:
    """Return SQL for a column of names, each read only as far as `cut_name` needs: one character past its limit.

    `cut_name` gives the same for it as for the whole name. A name with a NUL, where `substr` would stop, is whole.
    """
    return f"iif(instr({column}, char(0)), {column}, substr({column}, 1, {MAX_NAME_CHARS + 1}))"


def read_ontology_link(connection: sqlite3.Connection) -> OntologyLink:
    """Return the served ontology's name and home page from its derived database."""
    meta = read_meta(connection)
    title = cut_name(meta.title) if meta.title else None
    name = title or (cut_name(meta.ontology_iri) if meta.ontology_iri else None)
    entities = entities_with_iri(connection, meta.ontology_iri) if meta.ontology_iri is not None else []
    page = next((entity for entity in entities if entity.type == EntityType.ONTOLOGY), None)
    load = round(meta.loaded_at.timestamp() * 1_000_000)
    if page is None:
        return OntologyLink(name, title=title, load=load)
    return OntologyLink(name, page.path, page.fragment, title, load)


def is_web_iri(iri: str) -> bool:
    """Return whether an IRI is an `http` or `https` one, which a page may link to (DESIGN.md §2.9).

    Examples:
        >>> is_web_iri("HTTPS://example.org/a"), is_web_iri("javascript:alert(1)")
        (True, False)
    """
    return iri.lower().startswith(("http://", "https://"))


def is_linkable_web_iri(iri: str) -> bool:
    """Return whether a page links an IRI with no page here to itself (DESIGN.md §2.9).

    It must be an `http` or `https` one (`is_web_iri`), short enough to show whole (`MAX_IRI_CHARS`), as a cut one could
    hide where it goes.
    """
    return is_web_iri(iri) and len(iri) <= MAX_IRI_CHARS


def visible_iri(iri: str) -> str:
    """Return an IRI, or a CURIE, with its invisible characters percent-encoded, so it reads as what it is.

    These are Unicode's default-ignorable code points, which render as nothing, and controls, format characters,
    separators, private-use, unassigned and surrogate code points (DESIGN.md §2.9). Zero-width joiners and non-joiners
    are left as they are where IDNA2008's CONTEXTJ rule (RFC 5892) allows them, as in Indic and Persian words. A
    browser encodes bidirectional-text controls in an `href` too.

    Examples:
        >>> visible_iri("https://evil.example/\u202emoc.elgoog")
        'https://evil.example/%E2%80%AEmoc.elgoog'
        >>> visible_iri("http://a\u200b.example/")
        'http://a%E2%80%8B.example/'
        >>> visible_iri("http://fa.example/\u0645\u06cc\u200c\u062e") == "http://fa.example/\u0645\u06cc\u200c\u062e"
        True
    """
    return _INVISIBLE.sub(_shown, iri)


def _shown(match: regex.Match[str]) -> str:
    """Return an invisible character as `visible_iri` shows it: encoded, unless it's a joiner IDNA2008 allows."""
    char, pos = match.group(), match.start()
    if char in _JOINERS:
        start = max(0, pos - _JOINER_CONTEXT)
        context = match.string[start : pos + _JOINER_CONTEXT + 1]
        try:
            if idna.core.valid_contextj(context, pos - start):
                return char
        except ValueError:  # a neighbor unassigned in idna's Unicode version: encode
            pass
    return urllib.parse.quote(char, errors="surrogatepass")


def isolate(text: str) -> str:
    """Return text wrapped in U+2068 … U+2069, isolating it from the text around it (DESIGN.md §2.9).

    For plain text, such as `<title>`, which can't hold `<bdi>`.
    """
    return f"\u2068{text}\u2069"


def join_link(root: str, path: str, fragment: str | None = None) -> str:
    """Return a link to a path from the app's root, given what links start with (`link_base`), and a fragment if any."""
    return f"{root}{path}" if fragment is None else f"{root}{path}#{fragment}"


def href(request: Request, path: str, fragment: str | None = None) -> str:
    """Return a link to a path from the app's root (`link_base`), with a fragment if given."""
    return join_link(link_base(request), path, fragment)


def return_path(request: Request) -> str | None:
    """Return the path, from the app's root, that a refused request's links to sign in return to; None if none is set.

    The tokens page's routes set it (`request.state.return_path`), as some are only for forms, with no page to return
    to.
    """
    path: str | None = getattr(request.state, "return_path", None)
    return path


def route_href(request: Request, name: str, query: Mapping[str, str] | None = None) -> str:
    """Return a link (`href`) to a named route, with query parameters if given."""
    link = href(request, request.app.url_path_for(name))
    return f"{link}?{urllib.parse.urlencode(query)}" if query else link


def sign_in_href(request: Request, next_path: str | None = None) -> str:
    """Return the link to sign in, then to return to a path relative to the app's root, if given."""
    return route_href(request, "sign_in", {"next": next_path} if next_path else None)


def absolute_url(app: Starlette, path: str) -> str:
    """Return the absolute URL of a path from the app's root, by `BASE_URL`, not the request, which a proxy may change.

    For links used outside browl's pages, such as in the API's responses and by Google.
    """
    settings: Settings = app.state.settings
    return f"{str(settings.base_url).rstrip('/')}{path}"


def api_access_url(app: Starlette) -> str:
    """Return the absolute URL of the page that says how to get API access (`browl.api_access`)."""
    return absolute_url(app, app.url_path_for("api_access_page"))


def mcp_url(app: Starlette) -> str:
    """Return the absolute URL of the MCP endpoint, as a client's settings take it (`browl.mcp_endpoint`)."""
    return absolute_url(app, app.url_path_for("mcp_endpoint"))


def is_htmx(request: Request) -> bool:
    """Return whether htmx sent a request (`HX-Request`), which then gets a fragment or an htmx header, not a page."""
    return request.headers.get("HX-Request") == "true"


def same_origin(request: Request) -> None:
    """Refuse a request a browser sent from another site's page, e.g. one submitting the upload form (CSRF).

    Browsers say where a request came from in `Sec-Fetch-Site`; a request without it, e.g. from curl, passes. It's
    checked before the body is read, so it suits the streaming upload; but FastAPI parses a `Form()` body first.

    Raises:
        HTTPException: 403, the request came from another site.
    """
    if request.headers.get("Sec-Fetch-Site", "none") not in {"same-origin", "none"}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "requests from other sites are refused")


def single_params(request: Request, names: Iterable[str]) -> dict[str, str | None] | None:
    """Return the values of parameters that may be given once, each None if it's absent; None if one is repeated."""
    single: dict[str, str | None] = {}
    for name in names:
        values = request.query_params.getlist(name)
        if len(values) > 1:
            return None
        single[name] = values[0] if values else None
    return single


def read_offset(value: str | None) -> int | None:
    """Return a paged URL's offset: 0 if it's absent; None if it isn't valid (`POSITIVE_INTEGER`).

    Examples:
        >>> read_offset(None), read_offset("50"), read_offset("050"), read_offset("+5")
        (0, 50, None, None)
    """
    if value is None:
        return 0
    return int(value) if POSITIVE_INTEGER.fullmatch(value) else None


def not_found(request: Request) -> Response:
    """Return the "not found" page (U-14), with status 404."""
    return templates.TemplateResponse(request, "not_found.html", {}, status_code=404)


def tree_path(prefix: str, tree: TreePage) -> str:
    """Return a hierarchy's tree page's path, from the app's root, given the reserved prefix."""
    return f"/{prefix}/tree/{tree.slug}"


def tree_href(request: Request, tree: TreePage) -> str:
    """Return the `href` of a hierarchy's tree page."""
    return href(request, tree_path(request.app.state.settings.reserved_prefix, tree))


def home_href(request: Request) -> str | None:
    """Return the home page's link, with its fragment if any (`request.state.ontology_link`).

    None if the ontology has no page, and also while its link can't be read (`PageFrame`).
    """
    link: OntologyLink = getattr(request.state, "ontology_link", NO_LINK)
    return None if link.path is None else href(request, link.path, link.fragment)


def front_href(request: Request) -> str:
    """Return the home page's link, or the search page's if the ontology has none (`home_href`)."""
    return home_href(request) or route_href(request, "search_page")


class FrameRole(NamedTuple):
    """The frame's only per-user part, so the page cache keys on it (`browl.page_cache`).

    Attributes:
        signed_in: Whether a user is signed in.
        role: Their role; None if they have none. With `AUTH_DISABLED`, everyone is an admin, signed in or not.
    """

    signed_in: bool
    role: Role | None


def frame_role(request: Request) -> FrameRole:
    """Return the frame's per-user part, from `browl.auth` (`request.state.user` and `request.state.role`)."""
    return FrameRole(bool(getattr(request.state, "user", None)), getattr(request.state, "role", None))


def _own_links(request: Request, role: Role | None) -> list[tuple[str, str, bool]]:
    """Return the links of browl's own pages, each its URL, its label, and whether the page shown is one of its pages.

    "API", for everyone, is for the API section and the MCP tools page; "Admin", for an admin, for the admin one. For
    a user who isn't an admin, "API" is also marked at `admin/tokens`, which shows them the API section's tokens page.
    """
    path = app_path(request.scope)
    api_pages = [str(request.app.url_path_for(name)) for name in ("api_access_page", "mcp_tools_page")]
    if role is Role.USER:
        api_pages.append(str(request.app.url_path_for(ADMIN_SECTION.tokens_route)))
    links = [(route_href(request, "api_access_page"), API_SECTION.name, is_under_any(path, api_pages))]
    if role is Role.ADMIN:
        admin_pages = f"/{request.app.state.settings.reserved_prefix}/{ADMIN_SECTION.path}"
        links.append((route_href(request, "upload_page"), ADMIN_SECTION.name, is_under(path, admin_pages)))
    return links


def frame_context(request: Request) -> dict[str, object]:
    """Return what the base template's frame needs: the navigation bar's links, the title's end, and the user's role.

    Page titles end with the ontology's title, isolated, else `SITE_NAME` (`site_name`).

    The ontology's link comes from `PageFrame`; the user's role from `frame_role`, as the page cache keys on it, so
    nothing else per user may go in the frame.
    A tree page sets `request.state.current_browse` to its slug, and the individuals list to `INDIVIDUALS_PATH`, so the
    bar marks its link.
    """
    reserved = f"/{request.app.state.settings.reserved_prefix}"
    link: OntologyLink = getattr(request.state, "ontology_link", NO_LINK)
    role = frame_role(request)
    current = getattr(request.state, "current_browse", None)
    browse = [
        *((tree_href(request, tree), tree.label, tree.slug == current) for tree in TREES),
        (href(request, f"{reserved}/{INDIVIDUALS_PATH}"), INDIVIDUALS_LABEL, current == INDIVIDUALS_PATH),
    ]
    own_links = _own_links(request, role.role)
    return {
        "frame": {
            "name": link.name,
            "home": home_href(request),
            "browse": browse,
            "current_browse": next((label for _, label, is_current in [*browse, *own_links] if is_current), None),
            "search": href(request, f"{reserved}/{SEARCH_PATH}"),
            "search_defaults": SEARCH_DEFAULTS,
            "advanced_search": href(request, with_query(f"{reserved}/{SEARCH_PATH}", SEARCH_DEFAULTS)),
            "suggest": href(request, f"{reserved}/{SEARCH_PATH}?{SUGGEST_PARAM}=1"),
            "max_query_chars": MAX_QUERY_CHARS,
            "own_links": own_links,
            "is_admin": role.role is Role.ADMIN,
            "signed_in": role.signed_in,
            "sign_in": sign_in_href(request, return_path(request)),
            "sign_out": route_href(request, "sign_out"),
            "title_end": isolate(link.title) if link.title is not None else SITE_NAME,
            "load": link.load,
            "site_name": SITE_NAME,
            "project": PROJECT_URL,
        }
    }


templates = Jinja2Templates(
    env=jinja2.Environment(
        loader=jinja2.FileSystemLoader(PACKAGE_DIR / "templates"),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
    ),
    context_processors=[frame_context],
)
templates.env.filters["isolate"] = isolate
templates.env.filters["cut_text"] = cut_text
templates.env.filters["visible_iri"] = visible_iri
templates.env.tests["linkable_web_iri"] = is_linkable_web_iri
templates.env.globals.update(
    static_url=static_url,
    API_SECTION=API_SECTION,
    ADMIN_SECTION=ADMIN_SECTION,
    TOKENS_LABEL=TOKENS_LABEL,
    manchester_lines=manchester_lines,
    MAX_IRI_CHARS=MAX_IRI_CHARS,
    MAX_LITERAL_CHARS=MAX_LITERAL_CHARS,
    MAX_LANGUAGE_CHARS=MAX_LANGUAGE_CHARS,
    VALUE_FOLD=VALUE_FOLD,
    LIST_FOLD=LIST_FOLD,
)


router = APIRouter()
"""The "loading" page's progress route (`load_progress`)."""


def loading_context(job: JobState) -> dict[str, Any]:
    """Return what the "loading" page's progress (`_loading_progress.html`) renders.

    While a job runs, that's its progress, as the admin status shows it, but not the job itself, so not the file,
    imports (nor the IRI a stage is working on) or reasons: the page is public.
    """
    return {"refresh_s": RETRY_AFTER_S, "running": job.running, **progress_context(job)}


def unavailable_page(request: Request, site: SiteState, job: JobState) -> Response:
    """Return the "loading" or "not available" page, as the gate serves it."""
    headers = {"Cache-Control": "no-store"}
    if is_entity_url(request.scope):
        headers["Vary"] = "Accept"  # as every response of an entity URL has (U-23)
    if site == SiteState.LOADING:
        headers["Retry-After"] = str(RETRY_AFTER_S)
        template, context = "loading.html", loading_context(job)
    else:
        template, context = "not_available.html", {}
    return templates.TemplateResponse(request, template, context, status_code=503, headers=headers)


async def serves_loading(request: Request, job: JobState) -> bool:
    """Return whether the site serves "loading" in place of a page, in a job state.

    It does while a job runs with no load to serve (`SiteGate`), and while the served load's derived database isn't
    current (`derived_not_current`).
    """
    if job.site != SiteState.AVAILABLE:
        return job.site == SiteState.LOADING
    try:
        await read_derived(request, lambda _: None, job)
    except NotCurrentError:
        return True
    return False


@router.api_route(f"/{LOAD_PROGRESS_PATH}", methods=["GET", "HEAD"], include_in_schema=False)
async def load_progress(request: Request) -> Response:
    """Serve the "loading" page's progress, which the page polls with htmx in place of refreshing itself (U-16).

    A poll gets `HX-Refresh` once the site would no longer serve "loading" (`serves_loading`), so the page reloads,
    showing the ontology or "not available"; `static/job-status.js` makes that a GET, and stops the polls. If the job
    state can't be read, it shows no progress, and the polls go on.
    """
    headers = {"Cache-Control": "no-store", **PANEL_HEADERS}
    try:
        job = await request.app.state.jobs.current()
    except (sqlite3.Error, OSError):
        logger.warning("Couldn't read the job state, for the loading page's progress", exc_info=True)
        job = JobState()
    else:
        if not await serves_loading(request, job):
            headers["HX-Refresh"] = "true"
    return templates.TemplateResponse(request, "_loading_progress.html", loading_context(job), headers=headers)


def is_api(scope: Scope) -> bool:
    """Return whether a request is for the JSON API (`API_PATH`), which answers in JSON, refusals included."""
    return is_under(app_path(scope), f"/{scope['app'].state.settings.reserved_prefix}/{API_PATH}")


def unavailable_detail(site: SiteState) -> str:
    """Return why no ontology can be served, for the JSON API and the MCP endpoint."""
    return "The ontology is loading. Try again shortly." if site == SiteState.LOADING else "No ontology is available."


def unavailable_json(site: SiteState) -> Response:
    """Return the JSON API's answer while none can be served: 503, with `Retry-After` while a load runs."""
    headers = {"Cache-Control": "no-store"}
    if site == SiteState.LOADING:
        headers["Retry-After"] = str(RETRY_AFTER_S)
    return JSONResponse({"detail": unavailable_detail(site)}, status_code=503, headers=headers)


async def read_derived[T](
    request: Request, function: Callable[[sqlite3.Connection], T], state: JobState | None = None
) -> T:
    """Call a function with a connection to the ready generation's derived database, in the thread pool.

    Args:
        request: The request.
        function: The function.
        state: The job state whose ready generation to read, so that a page's reads all see one generation; else the
            current one.

    Raises:
        NotCurrentError: No generation is ready, or its derived database isn't current, which the app serves as
            "loading" (`derived_not_current`).
    """
    if state is None:
        state = await request.app.state.jobs.current()
    generation = ready_generation(state)
    reader: DerivedReader = request.app.state.derived
    return await reader.read(generation, function)


async def derived_not_current(request: Request, error: Exception) -> Response:
    """Serve "loading" for a request the gate let through while the derived database wasn't current.

    That happens in a server worker that last read the job state before another worker started rebuilding it after a
    restart (DESIGN.md §2.4), until it next reads the state. If the state can't be read, the page shows no progress.
    """
    logger.warning("Serving the loading page for %s: %s", request.url.path, error)
    if is_api(request.scope):
        return unavailable_json(SiteState.LOADING)
    try:
        job = await request.app.state.jobs.current()
    except (sqlite3.Error, OSError):
        logger.warning("Couldn't read the job state, for the loading page's progress", exc_info=True)
        job = JobState()
    return unavailable_page(request, SiteState.LOADING, job)


def link_root(scope: Scope) -> str:
    """Return the app's root path, for links: empty, or `/` and more, without a trailing `/`.

    Raises:
        ValueError: The root path is set but doesn't start with `/`, or starts with `//`, which would make links go
            to another host.
    """
    root: str = scope.get("root_path", "")
    if root and (not root.startswith("/") or root.startswith("//")):
        raise ValueError(f"The root path must be empty or start with a single /, not {root!r}")
    return root.rstrip("/")


def link_base(request: Request) -> str:
    """Return what links in a request's response start with: the app's root path, unless they're to be absolute.

    Then it's the app's root URL (`make_links_absolute`).
    """
    base: str | None = getattr(request.state, "link_base", None)
    return link_root(request.scope) if base is None else base


def make_links_absolute(request: Request) -> None:
    """Have the links in a request's response be absolute (`absolute_url`), for a client that isn't a browser."""
    request.state.link_base = absolute_url(request.app, "")


def links_root(request: Request) -> tuple[str, str]:
    """Return the reserved prefix and what links start with (`link_base`), which links are built from."""
    return request.app.state.settings.reserved_prefix, link_base(request)


def app_path(scope: Scope) -> str:
    """Return a request's percent-decoded path relative to the app's root, as routes match it."""
    path: str = scope["path"]
    root = link_root(scope)
    return path[len(root) :] if root and is_under(path, root) else path


def is_under_any(path: str, prefixes: Iterable[str]) -> bool:
    """Return whether a path is under any of the prefixes (`is_under`)."""
    return any(is_under(path, prefix) for prefix in prefixes)


def is_entity_url(scope: Scope) -> bool:
    """Return whether a request is for an entity URL, a path outside the reserved prefix or a fallback URL (§2.3).

    Their responses depend on `Accept` (U-23, `browl.lookup`).
    """
    path, prefix = app_path(scope), f"/{scope['app'].state.settings.reserved_prefix}"
    return not is_under(path, prefix) or path == f"{prefix}/{FALLBACK_PATH}"


def is_under(path: str, prefix: str) -> bool:
    """Return whether a path is a prefix, such as `/_browl`, or under it: whole path segments only."""
    return path == prefix or path.startswith(f"{prefix}/")


class SiteScheme:
    """Give each request to `BASE_URL`'s host `BASE_URL`'s scheme.

    A proxy that serves the site over HTTPS calls the app over HTTP. FastAPI builds its own redirects, of a path with a
    slash too many or too few at its end (`redirect_slashes`), from the request. By the request's own scheme, they would
    have a client send the request again, with its API token, unencrypted.

    A request to another host keeps its own scheme. It came straight to the app, by HTTP, or from a proxy that doesn't
    pass on `Host`: nginx then corrects the redirect itself, but only if it has the scheme that nginx calls the app by.

    Args:
        app: The application it wraps.
        scheme: `BASE_URL`'s scheme.
        host: `BASE_URL`'s host, without a port.
    """

    def __init__(self, app: ASGIApp, scheme: str, host: str) -> None:
        """Wrap the app."""
        self.app = app
        self.scheme = scheme
        self.host = host

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, by the site's scheme if it's to the site's host, on any port."""
        if scope["type"] == "http" and f"{Headers(scope=scope).get('host', '').lower()}:".startswith(f"{self.host}:"):
            scope["scheme"] = self.scheme
        await self.app(scope, receive, send)


class SiteGate:
    """Serve the "loading" or "not available" page in place of every page but the exempt ones (U-16, DESIGN.md §2.13).

    The JSON API's routes get JSON instead (`unavailable_json`).

    Args:
        app: The application it wraps.
        exempt: Path prefixes always passed through, each a whole path or a path followed by `/`.
    """

    def __init__(self, app: ASGIApp, exempt: list[str]) -> None:
        """Wrap the app."""
        self.app = app
        self.exempt = exempt

    def is_exempt(self, path: str) -> bool:
        """Return whether a path, relative to the app's root, is passed through whatever the job state."""
        return is_under_any(path, self.exempt)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, or the page for the site's state."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        job = await request.app.state.jobs.current()
        if job.site == SiteState.AVAILABLE or self.is_exempt(app_path(scope)):
            await self.app(scope, receive, send)
            return
        response = unavailable_json(job.site) if is_api(scope) else unavailable_page(request, job.site, job)
        await response(scope, receive, send)


class PageFrame:
    """Give each request the ontology's link (`request.state.ontology_link`), and each response the security headers.

    The link is read once per load served, and again once its rebuild after a restart ends (#153,
    `browl.jobs.ServedLoad.version`); while it can't be read, the navigation bar shows only browl's name, and it's
    tried again after `RETRY_AFTER_S`. HTML responses also get `CONTENT_SECURITY_POLICY`.

    Args:
        app: The application it wraps.
        passthrough: Path prefixes that serve no pages, e.g. static files, so need no link.
        csp_exempt: Path prefixes whose pages get no policy: pages browl doesn't build, such as the API docs.
    """

    def __init__(self, app: ASGIApp, passthrough: list[str], csp_exempt: list[str]) -> None:
        """Wrap the app."""
        self.app = app
        self.passthrough = passthrough
        self.csp_exempt = csp_exempt
        # What was served when it was read, the link or None if reading failed, and when to retry.
        self._cached: tuple[tuple[int, datetime], OntologyLink | None, float] | None = None

    async def ontology_link(self, request: Request) -> OntologyLink:
        """Return the served load's ontology link, or `NO_LINK` if there's none or it can't be read."""
        job: JobState = await request.app.state.jobs.current()
        if job.served is None:
            return NO_LINK
        key = job.served.version
        cached = self._cached
        if cached is not None and cached[0] == key and (cached[1] is not None or monotonic() < cached[2]):
            return cached[1] or NO_LINK
        reader: DerivedReader = request.app.state.derived
        link: OntologyLink | None = None
        try:
            link = await reader.read(job.served.generation, read_ontology_link)
        except NotCurrentError:
            pass
        except Exception:
            # The name is decoration: failing to read it mustn't fail the page, such as the admin's upload page.
            logger.exception("Couldn't read the ontology's name and home page for the navigation bar")
        self._cached = (key, link, monotonic() + RETRY_AFTER_S)
        return link or NO_LINK

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, with the ontology's link in its state, adding the security headers."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = app_path(scope)
        if not is_under_any(path, self.passthrough):
            request = Request(scope)
            request.state.ontology_link = await self.ontology_link(request)
        policy = not is_under_any(path, self.csp_exempt)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if policy and headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
            await send(message)

        await self.app(scope, receive, send_with_headers)

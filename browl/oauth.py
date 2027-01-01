"""Signing in to browl from an AI assistant, with OAuth, to use the MCP endpoint (U-63; DESIGN.md §2.11).

It follows MCP's authorization standard (protocol version 2026-07-28). The steps, and what serves each:

1. The assistant finds out how to sign in, from two metadata documents at addresses that it can work out from the MCP
   endpoint's (`add_routes`). The endpoint's 401 points to them too (`challenge`).
2. It opens `authorize` in the user's browser. That shows which one is asking, and grants nothing until the user
   approves. A user who isn't signed in goes to browl's own sign-in first, and comes back.
3. The browser takes an authorization code back to the assistant, which exchanges it for tokens (`token`).
4. The assistant sends the access token with each request to the MCP endpoint (`checked_connection`), and now and then
   gets new ones from `token`, with its refresh token.

Authlib implements OAuth's rules, such as what a valid request is. What's here connects it to browl's pages, accounts
and database. Authlib isn't async, so what reads or writes the database runs in a thread.

This module knows only who is signed in (`request.state.user` and `request.state.role`), not how they did so, nor what
kind of identity it is, so a new way to sign in needs no change here.
"""

import asyncio
import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from authlib.common.security import is_secure_transport
from authlib.oauth2 import OAuth2Error
from authlib.oauth2.rfc6749 import (
    AuthorizationCodeMixin,
    AuthorizationServer,
    ClientMixin,
    InvalidGrantError,
    OAuth2Payload,
    OAuth2Request,
    TokenMixin,
)
from authlib.oauth2.rfc6749.grants import AuthorizationCodeGrant, RefreshTokenGrant
from authlib.oauth2.rfc7636 import CodeChallenge
from authlib.oauth2.rfc8414 import get_well_known_url as server_metadata_url
from authlib.oauth2.rfc9207 import IssuerParameter
from authlib.oauth2.rfc9728 import get_well_known_url as resource_metadata_url
from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import HttpUrl, ValidationError
from starlette.datastructures import ImmutableMultiDict
from starlette.routing import Route

from browl.accounts import AccountStore, NotAllowedError
from browl.api_tokens import refused, tokens_needed
from browl.auth import SignInRequiredError, requested_path, sign_in_again_href
from browl.connections import (
    ACCESS_TOKEN_LIFETIME,
    Connection,
    ConnectionStore,
    Grant,
    InvalidTokenError,
    Tokens,
)
from browl.oauth_clients import LOOPBACK_HOSTS, ClientDocument, ClientError, Clients, host_of
from browl.pages import (
    FORM_LIMITS,
    POLICY_WITHOUT_FORM_ACTION,
    SITE_NAME,
    absolute_url,
    api_access_url,
    mcp_url,
    route_href,
    same_origin,
    templates,
)
from browl.settings import Settings

logger = logging.getLogger(__name__)

OAUTH_PATH = "oauth"
"""The path under the reserved prefix of the approval page and the token route."""

TOKEN_PATH = f"{OAUTH_PATH}/token"
"""The path under the reserved prefix of the route that gives tokens, which takes no session."""

SCOPE = "ontology:read"
"""The one scope, which every connection has, whatever it asks for: reading the ontology."""

MAX_REQUEST_CHARS = 2000
"""The longest query string `authorize` takes. Signing in keeps it in the session cookie, and a browser drops a cookie
over 4 KB. Claude's are about 500 characters."""

CHALLENGE_METHOD = "S256"
"""The one way that PKCE's challenge may be made from its secret: as its SHA-256 hash."""

CLIENT_AUTH_METHOD = "none"
"""How assistants prove who they are at the token route: they don't, as they have no secret that browl could know."""

METADATA_HEADERS = {"Cache-Control": "public, max-age=300"}
"""The headers of the metadata documents. They change only with the settings."""


def offers_sign_in(settings: Settings) -> bool:
    """Return whether assistants can connect by signing in.

    Not if no token is needed. Nor if the site is served over plain HTTP, except on `localhost`: OAuth forbids sending
    tokens unencrypted.
    """
    return tokens_needed(settings) and is_secure_transport(str(settings.base_url))


def challenge(app: FastAPI, description: str) -> str:
    """Return the `WWW-Authenticate` header of the MCP endpoint's 401, which has an assistant start sign-in.

    Args:
        app: The app.
        description: Why the request was refused, in ASCII, without quotes.
    """
    if not offers_sign_in(app.state.settings):
        return "Bearer"
    metadata = resource_metadata_url(mcp_url(app), external=True)
    return (
        f'Bearer error="invalid_token", error_description="{description}", resource_metadata="{metadata}",'
        f' scope="{SCOPE}"'
    )


async def checked_connection(request: Request, access_token: str) -> Connection:
    """Return the connection whose access token a request to the MCP endpoint gave, and record its use.

    Failing to record it is logged, but doesn't fail the request.

    Raises:
        HTTPException: 401, the token isn't valid; 500, the database couldn't be read.
    """
    store: ConnectionStore = request.app.state.connections
    now = datetime.now(UTC)
    try:
        found = await asyncio.to_thread(store.find, access_token, mcp_url(request.app), now)
    except sqlite3.Error as error:
        logger.exception("Couldn't check an AI assistant's access in %s", store.path)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Couldn't check the request's access.") from error
    if found is None:
        raise refused(request, "The access token isn't valid: it expired, or the assistant was disconnected.")
    try:
        await asyncio.to_thread(store.used, found, access_token, now)
    except sqlite3.Error as error:
        logger.warning("Couldn't record the use of %s in %s: %s", found, store.path, error)
    return found


# What Authlib needs to know of a request, an assistant, a code and a refresh token.


class _Payload(OAuth2Payload):
    """The parameters of a request, without `scope`: every connection gets the one there is (`SCOPE`), whatever's asked.

    Given it, Authlib would refuse to refresh the tokens of an assistant that names another, such as `offline_access`.
    """

    def __init__(self, parameters: ImmutableMultiDict[str, Any]) -> None:
        self._parameters = {
            name: [str(each) for each in parameters.getlist(name)] for name in parameters if name != "scope"
        }

    @property
    def data(self) -> dict[str, str]:
        return {name: values[0] for name, values in self._parameters.items()}

    @property
    def datalist(self) -> dict[str, list[str]]:
        return self._parameters


class _Request(OAuth2Request["_Client", str]):
    """A request to `authorize` or `token`, with the parameters from its query string or its form."""

    def __init__(self, request: Request, parameters: ImmutableMultiDict[str, Any]) -> None:
        url = absolute_url(request.app, request.url.path)  # by `BASE_URL`, as a proxy may call browl over HTTP
        super().__init__(request.method, url, headers=request.headers)
        self.payload: _Payload = _Payload(parameters)

    @property
    def form(self) -> Mapping[str, str]:
        return self.payload.data


class _Client(ClientMixin):
    """An assistant. It has no secret: PKCE shows that whoever exchanges a code is who asked for it.

    Args:
        client_id: Its `client_id`.
        document: Its document; None at the token route, which goes by what was approved instead.
    """

    def __init__(self, client_id: str, document: ClientDocument | None) -> None:
        self.client_id = client_id
        self.document = document

    def get_client_id(self) -> str:
        return self.client_id

    def get_default_redirect_uri(self) -> None:
        return None  # a request must give it

    def get_allowed_scope(self, scope: str | None) -> str:
        return SCOPE

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        return self.document is not None and self.document.allows(redirect_uri)

    def check_client_secret(self, client_secret: str) -> bool:
        return False

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        return method == CLIENT_AUTH_METHOD

    def check_response_type(self, response_type: str) -> bool:
        return response_type == "code"

    def check_grant_type(self, grant_type: str) -> bool:
        return True


class _Code(AuthorizationCodeMixin):
    """An authorization code that can still be exchanged."""

    code_challenge_method = CHALLENGE_METHOD

    def __init__(self, grant: Grant) -> None:
        self.grant = grant
        self.code_challenge = grant.code_challenge

    def get_redirect_uri(self) -> str:
        return self.grant.redirect_uri

    def get_scope(self) -> str:
        return SCOPE


class _RefreshToken(TokenMixin):
    """A refresh token that can still be used."""

    def __init__(self, connection: Connection) -> None:
        self.connection = connection

    def check_client(self, client: _Client) -> bool:
        return self.connection.client_id == client.client_id

    def get_scope(self) -> str:
        return SCOPE


# The rules that Authlib applies.


class _InvalidTargetError(OAuth2Error):
    """A request asks for a token for another server (RFC 8707)."""

    error = "invalid_target"


class _Resource:
    """Accepts only requests for a token for the MCP endpoint, or that don't say what it's for.

    URLs are compared as parsed, as MCP has a server accept an uppercase scheme or host.
    """

    def __init__(self, url: str) -> None:
        self._url = HttpUrl(url)

    def __call__(self, grant: Any) -> None:
        if isinstance(grant, AuthorizationCodeGrant):
            grant.register_hook(self.check, after=grant.validate_authorization_request_payload)
        grant.register_hook(self.check, after=grant.validate_token_request)

    def check(self, grant: Any, *_: object) -> None:
        for asked in grant.request.payload.datalist.get("resource", []):
            if not self._is_endpoint(asked):
                raise _InvalidTargetError("The token would be for another server, not this one.")

    def _is_endpoint(self, asked: str) -> bool:
        try:
            return HttpUrl(asked) == self._url
        except ValidationError:
            return False


class _Pkce(CodeChallenge):
    """Requires PKCE, with a SHA-256 hash: the alternative sends the secret itself."""

    SUPPORTED_CODE_CHALLENGE_METHOD = [CHALLENGE_METHOD]  # noqa: RUF012  (as Authlib declares it)

    def is_code_challenge_required(self, request: OAuth2Request[Any, Any]) -> bool:
        return True


class _Issuer(IssuerParameter):
    """Adds `iss` to what the browser takes back, so that the assistant can tell which site answered."""

    def __init__(self, issuer: str) -> None:
        self._issuer = issuer

    def get_issuer(self) -> str:
        return self._issuer


class _CodeGrant(AuthorizationCodeGrant[_Client, str, _Code]):
    """Gives a code once the user approves, and exchanges it for tokens."""

    TOKEN_ENDPOINT_AUTH_METHODS = [CLIENT_AUTH_METHOD]  # noqa: RUF012  (as Authlib declares it)
    server: "_Server"

    def save_authorization_code(self, code: str, request: OAuth2Request[_Client, str]) -> None:
        pass  # `generate_authorization_code` stores it

    def generate_authorization_code(self) -> str:
        data = self.request.payload.data
        grant = Grant(
            owner=self.request.user,
            client_id=self.request.client.client_id,
            redirect_uri=data["redirect_uri"],
            code_challenge=data["code_challenge"],
            resource=self.server.resource,
        )
        return self.server.store.add_code(grant, datetime.now(UTC))

    def query_authorization_code(self, code: str, client: _Client) -> _Code | None:
        grant = self.server.store.grant(code, datetime.now(UTC))
        return _Code(grant) if grant is not None and grant.client_id == client.client_id else None

    def revoke_authorization_code_tokens(self, code: str, client: _Client) -> None:
        self.server.end_reused(code)

    def delete_authorization_code(self, authorization_code: _Code) -> None:
        pass  # `_Server.save_token` did

    def authenticate_user(self, authorization_code: _Code) -> str:
        return authorization_code.grant.owner


class _RefreshGrant(RefreshTokenGrant[_Client, str, _RefreshToken]):
    """Exchanges a refresh token for new tokens."""

    TOKEN_ENDPOINT_AUTH_METHODS = [CLIENT_AUTH_METHOD]  # noqa: RUF012  (as Authlib declares it)
    INCLUDE_NEW_REFRESH_TOKEN = True
    server: "_Server"

    def authenticate_refresh_token(self, refresh_token: str) -> _RefreshToken | None:
        connection = self.server.store.refreshable(refresh_token, datetime.now(UTC))
        return None if connection is None else _RefreshToken(connection)

    def revoke_refresh_token_tokens(self, refresh_token: str, client: _Client) -> None:
        self.server.end_reused(refresh_token)

    def authenticate_user(self, refresh_token: _RefreshToken) -> str:
        return refresh_token.connection.owner

    def revoke_old_credential(self, refresh_token: _RefreshToken) -> None:
        pass  # `_Server.save_token` did


class _Server(AuthorizationServer[_Client, str, Response]):
    """Authlib's authorization server, for one request.

    Args:
        app: The app.
        document: The document of the assistant asking; None at the token route.
    """

    def __init__(self, app: FastAPI, document: ClientDocument | None = None) -> None:
        super().__init__()
        self.store: ConnectionStore = app.state.connections
        self.resource = mcp_url(app)
        self._document = document
        check_resource = _Resource(self.resource)
        self.register_grant(_CodeGrant, [_Pkce(), check_resource])
        self.register_grant(_RefreshGrant, [check_resource])
        self.register_extension(_Issuer(issuer(app)))
        self.register_token_generator("default", self._new_tokens)

    def query_client(self, client_id: str) -> _Client:
        return _Client(client_id, self._document)

    @staticmethod
    def _new_tokens(*, grant_type: str, request: OAuth2Request[_Client, str], **_: object) -> dict[str, Any]:
        """Return the token route's answer, with new tokens (Authlib's token generator)."""
        refreshing = grant_type == _RefreshGrant.GRANT_TYPE
        tokens = Tokens.new(replacing=request.form["refresh_token"] if refreshing else None)
        return {
            "access_token": tokens.access,
            "token_type": "Bearer",
            "expires_in": int(ACCESS_TOKEN_LIFETIME.total_seconds()),
            "refresh_token": tokens.refresh,
            "scope": SCOPE,
        }

    def save_token(self, token: dict[str, Any], request: OAuth2Request[_Client, str]) -> None:
        """Store new tokens, using up the code or refresh token that they're given for, in one transaction."""
        tokens = Tokens(token["access_token"], token["refresh_token"])
        now = datetime.now(UTC)
        refreshing = request.payload.grant_type == _RefreshGrant.GRANT_TYPE
        given = request.form["refresh_token" if refreshing else "code"]
        try:
            if refreshing:
                self.store.refresh(given, tokens, now)
            else:
                logger.info("Connected an AI assistant: %s", self.store.connect(given, tokens, now))
        except InvalidTokenError as error:  # another request just used it
            self.end_reused(given)
            raise InvalidGrantError from error

    def end_reused(self, token: str) -> None:
        """End the connection that a code or refresh token was already used for, if any."""
        ended = self.store.end_reused(token)
        if ended is not None:
            logger.warning("Ended %s: a code or refresh token of it was used twice", ended)

    def send_signal(self, name: str, *args: Any, **kwargs: Any) -> None:
        """Do nothing: browl has no use for Authlib's signals."""

    def create_oauth2_request(self, request: _Request) -> _Request:
        return request

    def handle_response(
        self, status: int | None, body: dict[str, Any] | str | None, headers: list[tuple[str, str]]
    ) -> Response:
        all_headers = {"Cache-Control": "no-store"} | dict(headers)
        if isinstance(body, dict):
            return JSONResponse(body, status or 200, headers=all_headers)
        return Response(body, status or 200, headers=all_headers)


# The routes.


def issuer(app: FastAPI) -> str:
    """Return what names this site as the one that gives the tokens: `BASE_URL`, without a slash at its end."""
    return absolute_url(app, "")


class _MetadataRoute(Route):
    """Serves a metadata document at one path, percent-decoded, as requests' paths are.

    The path holds `BASE_URL`'s, which may have braces. Starlette would take those for a parameter, and has no way to
    escape them, so the path isn't given to it.
    """

    def __init__(self, path: str, document: dict[str, Any]) -> None:
        async def serve(request: Request) -> JSONResponse:
            return JSONResponse(document, headers=METADATA_HEADERS)

        super().__init__("/", serve, include_in_schema=False)
        self.path = self.path_format = path
        self.path_regex = re.compile(rf"{re.escape(path)}\Z")


router = APIRouter(prefix=f"/{OAUTH_PATH}", include_in_schema=False, **FORM_LIMITS)
"""The approval page and the token route, under `/{RESERVED_PREFIX}`."""


def add_routes(app: FastAPI) -> list[str]:
    """Add the routes to an app that has the MCP endpoint, if it offers sign-in, and return the metadata's paths.

    Those, percent-decoded, are outside the reserved prefix, as OAuth fixes them: `/.well-known/`, then the document's
    name, then the path of what it describes, if any. The endpoint's document is also at the address without that path,
    where some assistants look.
    """
    settings: Settings = app.state.settings
    if not offers_sign_in(settings):
        return []
    app.include_router(router, prefix=f"/{settings.reserved_prefix}")
    endpoint, site = mcp_url(app), issuer(app)
    docs = api_access_url(app)
    resource_metadata = {
        "resource": endpoint,
        "authorization_servers": [site],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": f"{SITE_NAME} at {settings.base_url.host}",
        "resource_documentation": docs,
    }
    server_metadata = {
        "issuer": site,
        "authorization_endpoint": absolute_url(app, app.url_path_for("authorize")),
        "token_endpoint": absolute_url(app, app.url_path_for("token")),
        "scopes_supported": [SCOPE],
        "response_types_supported": ["code"],
        "grant_types_supported": [_CodeGrant.GRANT_TYPE, _RefreshGrant.GRANT_TYPE],
        "token_endpoint_auth_methods_supported": _CodeGrant.TOKEN_ENDPOINT_AUTH_METHODS,
        "code_challenge_methods_supported": _Pkce.SUPPORTED_CODE_CHALLENGE_METHOD,
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
        "service_documentation": docs,
    }
    routes = [
        _MetadataRoute(unquote(path), document)
        for path, document in (
            (resource_metadata_url(endpoint), resource_metadata),
            (resource_metadata_url(""), resource_metadata),
            (server_metadata_url(site), server_metadata),
        )
    ]
    app.router.routes.extend(routes)
    return [route.path for route in routes]


def _refusal(
    request: Request, message: str, status_code: int = status.HTTP_400_BAD_REQUEST, back: str | None = None
) -> HTMLResponse:
    """Return the page that says why an assistant can't be connected.

    Args:
        request: The request.
        message: Why.
        status_code: The response's status.
        back: The link that tells the assistant so, if it can be told. The browser isn't sent there at once, as anyone
            can make a link to this page that leads to an address of theirs.
    """
    no_access = status_code == status.HTTP_403_FORBIDDEN
    return templates.TemplateResponse(
        request,
        "oauth_refused.html",
        {
            "message": message,
            "back": back,
            "back_host": None if back is None else host_of(back),
            "api_access": route_href(request, "api_access_page") if no_access else None,
            "switch": sign_in_again_href(request, requested_path(request)) if no_access else None,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _no_access(request: Request) -> HTMLResponse:
    """Return the page for someone whose account has no role. They get no token."""
    message = f"You're signed in as {request.state.user}, which hasn't been given access to this site's ontology tools."
    return _refusal(request, message, status.HTTP_403_FORBIDDEN)


@dataclass(frozen=True)
class _Asked:
    """An assistant's valid request to connect, from a user with a role.

    Attributes:
        user: The user.
        document: The assistant's document.
        server: The server that answers it.
        request: The request, for the server.
        grant: The grant that the server found for it.
    """

    user: str
    document: ClientDocument
    server: _Server
    request: _Request
    grant: Any


async def _asked(request: Request) -> _Asked | Response:
    """Return an assistant's request to connect, from the query string, or the page that refuses it.

    Only someone with a role gets as far as having browl fetch the assistant's document.

    Raises:
        SignInRequiredError: No one is signed in, so browl has them sign in, then return to the approval page.
    """
    if len(request.url.query) > MAX_REQUEST_CHARS:
        return _refusal(request, "The assistant's request is too long.")
    user: str | None = request.state.user
    if user is None:
        raise SignInRequiredError(reopen=True)
    if request.state.role is None:
        return _no_access(request)
    clients: Clients = request.app.state.oauth_clients
    try:
        document = await clients.get(request.query_params.get("client_id", ""), AccountStore.key(user))
    except ClientError as error:
        return _refusal(request, str(error))
    server, asked = _Server(request.app, document), _Request(request, request.query_params)
    try:
        grant = server.get_consent_grant(asked, end_user=user)
    except OAuth2Error as error:
        back = server.handle_error_response(asked, error).headers["Location"] if error.redirect_uri else None
        return _refusal(request, f"The assistant's request isn't valid. {error.description}", back=back)
    return _Asked(user, document, server, asked, grant)


def _approval_page(request: Request, asked: _Asked) -> HTMLResponse:
    """Return the page that asks the user whether to connect an assistant."""
    host = host_of(asked.request.payload.data["redirect_uri"])
    return templates.TemplateResponse(
        request,
        "oauth_approve.html",
        {
            "client_host": host_of(asked.document.client_id),
            "client_id": asked.document.client_id,
            "return_host": host,
            "on_this_computer": host in LOOPBACK_HOSTS,
            "account": asked.user,
            "switch": sign_in_again_href(request, requested_path(request)),
        },
        headers={"Cache-Control": "no-store", "Content-Security-Policy": POLICY_WITHOUT_FORM_ACTION},
    )


@router.get("/authorize", name="authorize", response_class=HTMLResponse)
async def authorize(request: Request) -> Response:
    """Ask the user whether to connect an assistant. This grants nothing, whatever the request holds."""
    asked = await _asked(request)
    return asked if isinstance(asked, Response) else _approval_page(request, asked)


@router.post("/authorize", name="decide", dependencies=[Depends(same_origin)])
async def decide(
    request: Request,
    decision: Annotated[Literal["approve", "cancel"] | None, Form()] = None,
    account: Annotated[str | None, Form()] = None,
) -> Response:
    """Send the browser back to the assistant with what the user decided: a code, if they approved.

    The approval page's form posts to the page's own URL, so the assistant's request is in the query string here too,
    and is checked again in full.

    Args:
        request: The request.
        decision: What the user decided.
        account: The account that the page named. If another is signed in by now, the page asks again.
    """
    asked = await _asked(request)
    if isinstance(asked, Response):
        return asked
    if decision is None or account != asked.user:
        return _approval_page(request, asked)
    user = asked.user if decision == "approve" else None
    try:
        return await asyncio.to_thread(asked.server.create_authorization_response, asked.request, user, asked.grant)
    except NotAllowedError:  # removed since the request arrived
        return _no_access(request)
    except sqlite3.Error:
        logger.exception("Couldn't store an AI assistant's code in %s", asked.server.store.path)
        message = "The database couldn't be written. Try again later."
        return _refusal(request, message, status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.post("/token", name="token")
async def token(request: Request) -> Response:
    """Give an assistant tokens, for an authorization code or a refresh token (RFC 6749 §3.2)."""
    form = await request.form(**FORM_LIMITS["form_limits"])
    server = _Server(request.app)
    try:
        return await asyncio.to_thread(server.create_token_response, _Request(request, form))
    except sqlite3.Error:
        logger.exception("Couldn't give an AI assistant tokens from %s", server.store.path)
        error = {"error": "server_error", "error_description": "The database couldn't be read or written."}
        return server.handle_response(status.HTTP_500_INTERNAL_SERVER_ERROR, error, [])

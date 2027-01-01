"""How an AI assistant says who it is when it asks to connect: its Client ID Metadata Document (DESIGN.md §2.11).

An assistant doesn't register with browl. Its `client_id` is the `https` URL of a small JSON document that it publishes,
which lists the addresses that a user's browser may be sent back to (`redirect_uris`). Whoever controls the URL's host
controls the document, so the host is what identifies the assistant, and the name it gives itself isn't used.

So browl fetches a URL that someone else chose, which could be used to reach servers that only browl's can (server-side
request forgery). `fetch_document` therefore connects only to public addresses (`PublicBackend`), follows no redirects,
and limits the time and the size; `Clients` limits the rate, and keeps each document for a few minutes.
"""

import asyncio
import ipaddress
import logging
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from time import monotonic
from typing import Any

import anyio
import httpcore2
from httpcore2 import SOCKET_OPTION, AsyncNetworkBackend, AsyncNetworkStream
from pydantic import HttpUrl, ValidationError
from pydantic_core import from_json

from browl.rate_limit import RateLimit

logger = logging.getLogger(__name__)

MAX_DOCUMENT_BYTES = 10_000
"""The largest document read. Claude's and ChatGPT's are under 1 KB; the draft standard recommends allowing 5 KB."""

FETCH_TIMEOUT_S = 5.0
"""The time limit for fetching a document, name lookup included. Someone is waiting for the page."""

FETCHES_PER_MINUTE = 30
"""How many documents may be fetched in any minute, app-wide."""

CACHE_SECONDS = 300.0
"""How long a document is kept, whatever its headers say. Claude's and ChatGPT's ask for this long."""

MAX_CACHED = 100
"""The most documents kept."""

MAX_URL_CHARS = 500
"""The longest `client_id` taken."""

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
"""The hosts that mean the user's own computer, where a program such as Claude Code waits for the browser."""

_PUBLIC_IPV6 = ipaddress.ip_network("2000::/3")
"""The IPv6 addresses in public use. Outside it are those that stand for an IPv4 address, which could be private."""

_IPV6_TUNNEL = ipaddress.ip_network("2002::/16")
"""6to4 addresses, which also stand for an IPv4 address."""


class ClientError(Exception):
    """An assistant can't be identified. The message says why, for the user."""


def parse_url(text: str) -> HttpUrl | None:
    r"""Return a URL, if it's an `http` or `https` one written in the normalized form; None for any other text.

    In that form, two URLs are the same only if their texts are, and browsers and browl agree on which part is the host.
    It has no user name, which could pass for the host, and no fragment.

    Examples:
        >>> str(parse_url("https://claude.ai/callback"))
        'https://claude.ai/callback'
        >>> parse_url("https://claude.ai@evil.example/"), parse_url("https:\\\\claude.ai/"), parse_url("cursor://x/")
        (None, None, None)
    """
    try:
        url = HttpUrl(text)
    except ValidationError:
        return None
    if str(url) != text or url.username is not None or url.password is not None or url.fragment is not None:
        return None
    return url


def _matches(asked: HttpUrl, listed: HttpUrl) -> bool:
    """Return whether an address asked for is one that the document lists.

    It must be the same, except that the port of an `http` address on the user's own computer may be any: a program
    there takes whichever is free (RFC 8252 §7.3).
    """
    if asked == listed:
        return True
    return (
        asked.scheme == listed.scheme == "http"
        and asked.host in LOOPBACK_HOSTS
        and (asked.host, asked.path, asked.query) == (listed.host, listed.path, listed.query)
    )


def is_safe_redirect(url: HttpUrl) -> bool:
    """Return whether a code may be sent to an address: over `https`, or to the user's own computer."""
    return url.scheme == "https" or url.host in LOOPBACK_HOSTS


@dataclass(frozen=True)
class ClientDocument:
    """What browl uses of an assistant's document.

    Attributes:
        client_id: Its URL.
        redirect_uris: The addresses that the browser may be sent back to.
    """

    client_id: str
    redirect_uris: tuple[HttpUrl, ...]

    def allows(self, redirect_uri: str) -> bool:
        """Return whether the browser may be sent back to an address."""
        asked = parse_url(redirect_uri)
        return asked is not None and any(_matches(asked, listed) for listed in self.redirect_uris)


def host_of(url: str) -> str:
    """Return the host of a URL that was checked (`parse_url`), which is what a user is shown of it."""
    return HttpUrl(url).host or ""


def check_client_id(client_id: str) -> None:
    """Check that a `client_id` can be the URL of a document, before anything is fetched.

    Raises:
        ClientError: It can't.
    """
    url = parse_url(client_id) if len(client_id) <= MAX_URL_CHARS else None
    if url is None or url.scheme != "https" or url.port != 443 or url.path in (None, "/"):
        raise ClientError("The assistant didn't identify itself by an https URL, as it must to connect to this site.")


def parse_document(client_id: str, body: bytes) -> ClientDocument:
    """Return the document that a `client_id` gave.

    Raises:
        ClientError: It isn't a document for that `client_id`, or only for clients that have a secret.
    """
    try:
        document: Any = from_json(body)  # which limits nesting itself, where `json` relies on the stack
    except ValueError:
        document = None
    if not isinstance(document, dict) or document.get("client_id") != client_id:
        raise ClientError(f"What {host_of(client_id)} says about the assistant isn't valid.")
    # The list is newer, and wins: ChatGPT's document names its preference alone in the older field.
    methods = document.get(
        "token_endpoint_auth_methods_supported", [document.get("token_endpoint_auth_method", "none")]
    )
    if not isinstance(methods, list) or "none" not in methods:
        raise ClientError("The assistant needs a kind of sign-in that this site doesn't offer.")
    listed = document.get("redirect_uris")
    urls = [parse_url(each) for each in listed if isinstance(each, str)] if isinstance(listed, list) else []
    return ClientDocument(client_id, tuple(url for url in urls if url is not None and is_safe_redirect(url)))


def is_public(address: str) -> bool:
    """Return whether an IP address is a public one, which anyone on the internet could reach.

    Examples:
        >>> is_public("8.8.8.8"), is_public("10.0.0.1"), is_public("169.254.169.254"), is_public("::ffff:127.0.0.1")
        (True, False, False, False)
    """
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and (ip not in _PUBLIC_IPV6 or ip in _IPV6_TUNNEL):
        return False
    return ip.is_global and not ip.is_multicast


async def _resolve(host: str, port: int) -> list[str]:
    """Return the IP addresses of a host."""
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(address[0]) for *_, address in found))


class PublicBackend(AsyncNetworkBackend):
    """Opens connections for the HTTP client, to public addresses only.

    It looks the host's name up once, and connects to an address that it checked, not to the name. So a name that gives
    a public address when it's checked and a private one afterwards (DNS rebinding) gains nothing. TLS still checks the
    certificate against the name.
    """

    def __init__(
        self, connect: AsyncNetworkBackend, resolve: Callable[[str, int], Awaitable[list[str]]] = _resolve
    ) -> None:
        """Connect through another backend, once an address is checked."""
        self._connect = connect
        self._resolve = resolve

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        """Connect to the first of the host's public addresses that answers.

        Raises:
            httpcore2.ConnectError: It has none, or none answers.
        """
        try:
            addresses = await self._resolve(host, port)
        except OSError as error:
            raise httpcore2.ConnectError(str(error)) from error
        failure = httpcore2.ConnectError(f"{host} has no public address")
        for address in filter(is_public, addresses):
            try:
                return await self._connect.connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout) as error:
                failure = httpcore2.ConnectError(str(error))
        raise failure

    async def sleep(self, seconds: float) -> None:
        """Wait, as the HTTP client does between its tries."""
        await self._connect.sleep(seconds)


async def fetch_document(client_id: str, backend: AsyncNetworkBackend, context: ssl.SSLContext | None = None) -> bytes:
    """Return the body of the document at a `client_id`.

    Args:
        client_id: The URL, checked (`check_client_id`).
        backend: What opens the connection: a `PublicBackend`.
        context: What checks the server's certificate; the system's usual checks if not given.

    Raises:
        ClientError: It couldn't be fetched in time, isn't there, or is too large.
    """
    refusal = ClientError(f"Couldn't read what {host_of(client_id)} says about the assistant. Try again later.")
    body = bytearray()
    headers = [("Host", host_of(client_id)), ("Accept", "application/json"), ("User-Agent", "browl")]
    try:
        with anyio.fail_after(FETCH_TIMEOUT_S):
            async with (
                httpcore2.AsyncConnectionPool(
                    ssl_context=context or ssl.create_default_context(), network_backend=backend
                ) as pool,
                pool.stream("GET", client_id, headers=headers) as response,
            ):
                if response.status != 200:  # a redirect too, which could lead anywhere
                    raise refusal
                async for chunk in response.aiter_stream():
                    body += chunk
                    if len(body) > MAX_DOCUMENT_BYTES:
                        raise refusal
    except (
        httpcore2.NetworkError,
        httpcore2.ProtocolError,
        httpcore2.TimeoutException,
        httpcore2.UnsupportedProtocol,
        OSError,
        ValueError,
    ) as error:  # OSError: TimeoutError and SSLError too; ValueError: a name that can't be looked up
        logger.warning("Couldn't fetch the client metadata document %r: %r", client_id, error)
        raise refusal from error
    return bytes(body)


async def _fetch(client_id: str) -> bytes:
    return await fetch_document(client_id, PublicBackend(httpcore2.AnyIOBackend()))


class Clients:
    """The documents of the assistants that asked to connect lately.

    Args:
        fetch: Returns the body of a document, which tests replace.
    """

    def __init__(self, fetch: Callable[[str], Awaitable[bytes]] = _fetch) -> None:
        """Start with none."""
        self._fetch = fetch
        self._limit = RateLimit(FETCHES_PER_MINUTE)
        self._kept: dict[str, tuple[float, ClientDocument]] = {}

    async def get(self, client_id: str) -> ClientDocument:
        """Return an assistant's document, fetching it unless it was lately. Failures aren't kept.

        Raises:
            ClientError: The assistant can't be identified.
        """
        check_client_id(client_id)
        kept = self._kept.get(client_id)
        if kept is not None and monotonic() < kept[0]:
            return kept[1]
        if not self._limit.allow():
            logger.warning("Refused to fetch a client metadata document: over %d a minute", self._limit.per_minute)
            raise ClientError("More assistants are connecting than this site allows right now. Try again in a minute.")
        document = parse_document(client_id, await self._fetch(client_id))
        self._kept.pop(client_id, None)
        self._kept[client_id] = (monotonic() + CACHE_SECONDS, document)
        if len(self._kept) > MAX_CACHED:
            del self._kept[next(iter(self._kept))]  # the one fetched longest ago
        return document

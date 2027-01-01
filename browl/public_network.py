"""Connecting only to public addresses, to fetch a URL that someone else chose.

Such a URL could otherwise be used to reach servers that only browl's can (server-side request forgery). An ontology's
imports (`browl.imports`) and AI assistants' documents (`browl.oauth_clients`) are fetched through `GuardedBackend`.
"""

import asyncio
import functools
import ipaddress
import logging
import socket
from collections.abc import Callable, Iterable
from concurrent.futures import Executor

import httpcore2

logger = logging.getLogger(__name__)

AddressCheck = Callable[[ipaddress.IPv4Address | ipaddress.IPv6Address], bool]

BAD_PORTS = frozenset(
    {0, 1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79, 87, 95, 101, 102, 103, 104, 109}
    | {110, 111, 113, 115, 117, 119, 123, 135, 137, 139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530}
    | {531, 532, 540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723, 2049, 3659, 4045, 4190}
    | {5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}
)
"""The ports browsers never send HTTP to (the Fetch Standard's bad ports), e.g. mail's; nothing is fetched from them
either. An allowlist (80, 443, …) would also drop imports served on other ports."""

_EMBEDS_IPV4_LAST = tuple(
    ipaddress.IPv6Network(network)
    for network in (
        "64:ff9b::/96",  # NAT64
        "::/96",  # IPv4-compatible (deprecated)
        "::ffff:0:0:0/96",  # IPv4-translated (SIIT)
    )
)
"""IPv6 networks whose addresses end in an IPv4 address that NAT64 or SIIT may route to, which `ipaddress` ignores."""


def is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return whether an address is on the public internet: not loopback, private, link-local, reserved or multicast.

    An IPv6 address that embeds an IPv4 one (mapped, 6to4, Teredo, NAT64, IPv4-compatible or -translated) is judged by
    both. Deprecated site-local IPv6 addresses (`fec0::/10`) aren't public.
    """
    if not address.is_global or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.is_site_local:
            return False
        embedded = [address.ipv4_mapped, address.sixtofour, *(address.teredo or ())]
        if any(address in network for network in _EMBEDS_IPV4_LAST):
            embedded.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        return all(is_public(inner) for inner in embedded if inner is not None)
    return True


class BlockedAddressError(httpcore2.ConnectError):
    """A host resolved to no address that may be connected to, or its port is one of `BAD_PORTS`."""


class GuardedBackend(httpcore2.AsyncNetworkBackend):
    """A network backend that connects only to addresses the check allows, and ports not in `BAD_PORTS`.

    It connects to the very address it checked, so a host can't pass the check with one address and then be reached
    at another (DNS rebinding). TLS still checks the certificate against the host's name.

    Args:
        allowed: Whether an address may be connected to.
        lookups: The threads that look names up; asyncio's default ones, which `asyncio.to_thread` shares, if not given.
            A lookup can't be stopped, so one that a slow name server holds up keeps its thread after its time limit.
        address_timeout_s: The longest that connecting to one address may take, before the next is tried; the HTTP
            client's own limit if not given.
    """

    def __init__(
        self,
        allowed: AddressCheck = is_public,
        lookups: Executor | None = None,
        address_timeout_s: float | None = None,
    ) -> None:
        """Wrap httpcore's own backend."""
        self._allowed = allowed
        self._lookups = lookups
        self._address_timeout_s = address_timeout_s
        self._backend = httpcore2.AnyIOBackend()

    async def _look_up(self, host: str, port: int) -> list[str]:
        """Return the IP addresses of a host, each once."""
        loop = asyncio.get_running_loop()
        if self._lookups is None:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        else:
            look_up = functools.partial(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
            infos = await loop.run_in_executor(self._lookups, look_up)
        return list(dict.fromkeys(str(info[4][0]) for info in infos))

    async def connect_tcp(  # noqa: D102
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        if port in BAD_PORTS:
            raise BlockedAddressError(f"port {port} is blocked, as browsers block it")
        try:
            async with asyncio.timeout(timeout):
                addresses = await self._look_up(host, port)
        except (OSError, TimeoutError) as failed:
            raise httpcore2.ConnectError(f"couldn't resolve {host}: {failed}") from failed
        allowed = [address for address in addresses if self._allowed(ipaddress.ip_address(address.partition("%")[0]))]
        if not allowed:
            # The addresses are logged, not given in the reason, which a page may show: they can be internal.
            logger.warning("Refused to connect to %s, which resolved only to %s", host, ", ".join(addresses))
            raise BlockedAddressError(f"{host} has no public address")
        limits = [limit for limit in (timeout, self._address_timeout_s) if limit is not None]
        errors: list[httpcore2.ConnectError | httpcore2.ConnectTimeout] = []
        for address in allowed:
            try:
                return await self._backend.connect_tcp(
                    address, port, min(limits, default=None), local_address, socket_options
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout) as failed:
                errors.append(failed)
        raise errors[-1]

    async def connect_unix_socket(  # noqa: D102
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        raise httpcore2.ConnectError("nothing is fetched over Unix sockets")

    async def sleep(self, seconds: float) -> None:  # noqa: D102
        await self._backend.sleep(seconds)

"""Tests for connecting only to public addresses (`browl.public_network`).

`tests/test_imports.py` and `tests/test_oauth.py` test the guard as each of its users sets it up.
"""

import ipaddress
import socket
from typing import Any

import anyio
import httpcore2
import pytest

from browl.public_network import GuardedBackend, is_public
from tests.helpers import WAIT_S

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("8.8.8.8", True),
        ("2606:4700::1111", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("255.255.255.255", False),
        ("::1", False),
        ("::", False),
        ("fe80::1", False),
        ("ff02::1", False),
        ("fc00::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:8.8.8.8", True),
        ("2002:7f00:1::", False),  # 6to4 for 127.0.0.1
        ("2002:0808:0808::", False),  # 6to4 isn't globally reachable, whatever it embeds
        ("2001:0:a00:1::", False),  # Teredo, by the server at 10.0.0.1
        ("64:ff9b::a9fe:a9fe", False),  # NAT64 for 169.254.169.254
        ("64:ff9b::808:808", True),
        ("::7f00:1", False),  # IPv4-compatible 127.0.0.1
        ("::808:808", True),
        ("::ffff:0:a9fe:a9fe", False),  # IPv4-translated 169.254.169.254
        ("::ffff:0:808:808", True),
        ("fec0::1", False),  # deprecated site-local
    ],
)
def test_is_public(address: str, public: bool) -> None:
    """Check which addresses are public, those that stand for an IPv4 address included."""
    assert is_public(ipaddress.ip_address(address)) is public


@pytest.mark.parametrize("address_timeout_s", [None, 0.01])
async def test_silent_address_skipped(monkeypatch: pytest.MonkeyPatch, address_timeout_s: float | None) -> None:
    """Check that an address that never answers is given up on, by the client's limit or a shorter one of its own."""
    answers = httpcore2.AsyncMockStream([])
    tried: list[str] = []

    def look_up(host: str, port: int, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
        return [(0, 0, 0, "", (address, port)) for address in ("2606:4700::1111", "8.8.8.8")]

    async def connect(host: str, port: int, timeout: float | None, *args: Any) -> httpcore2.AsyncNetworkStream:
        tried.append(host)
        if host == "8.8.8.8":
            return answers
        with anyio.move_on_after(timeout):
            await anyio.sleep_forever()
        raise httpcore2.ConnectTimeout

    monkeypatch.setattr(socket, "getaddrinfo", look_up)
    monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", staticmethod(connect))
    backend = GuardedBackend(address_timeout_s=address_timeout_s)
    client_timeout = 0.5 if address_timeout_s is None else 10 * WAIT_S
    with anyio.fail_after(WAIT_S):
        assert await backend.connect_tcp("assistant.example", 443, client_timeout) is answers
    assert tried == ["2606:4700::1111", "8.8.8.8"]

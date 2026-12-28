"""The egress proxy (``sandbox-image/egress-proxy/proxy.py``) run in-process on 127.0.0.1: no Docker needed."""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from .test_network import HOST_CASES, PORT_CASES

PROXY_FILE = Path(__file__).resolve().parents[3] / "sandbox-image" / "egress-proxy" / "proxy.py"


def load_proxy() -> Any:
    spec = importlib.util.spec_from_file_location("cf_egress_proxy", PROXY_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


proxy: Any = load_proxy()


@pytest.mark.parametrize(("host", "allow", "expected"), HOST_CASES)
def test_matcher_agrees_with_the_sandbox_package(host: str, allow: list[str], expected: bool) -> None:
    assert proxy.Allowlist(allow).allows(host) is expected
    assert proxy.Allowlist(",".join(allow)).allows(host) is expected


@pytest.mark.parametrize(("host", "port", "allow", "expected"), PORT_CASES)
def test_ports_agree_with_the_sandbox_package(host: str, port: int, allow: list[str], expected: bool) -> None:
    assert proxy.Allowlist(allow).allows(host, port) is expected


def test_split_authority() -> None:
    assert proxy.split_authority("example.com:8443", 443) == ("example.com", 8443)
    assert proxy.split_authority("example.com", 443) == ("example.com", 443)
    assert proxy.split_authority("[::1]:80", 443) == ("::1", 80)
    assert proxy.split_authority("example.com:99999", 443) is None
    assert proxy.split_authority(":80", 443) is None


@dataclass
class Target:
    """A tiny HTTP server that records the raw request heads it receives."""

    port: int = 0
    heads: list[str] = field(default_factory=lambda: [])


@pytest.fixture
async def target() -> AsyncIterator[Target]:
    found = Target()

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        found.heads.append(head.decode("latin-1"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(on_client, "127.0.0.1", 0)
    found.port = server.sockets[0].getsockname()[1]
    async with server:
        yield found


@pytest.fixture
async def proxy_port(target: Target) -> AsyncIterator[int]:
    server = await proxy.serve("127.0.0.1", 0, proxy.Allowlist(f"127.0.0.1:{target.port},*.example.test"))
    async with server:
        yield server.sockets[0].getsockname()[1]


async def raw(port: int, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(65536), 5)
    finally:
        writer.close()


async def test_plain_http_to_an_allowed_host(target: Target, proxy_port: int) -> None:
    async with httpx.AsyncClient(proxy=f"http://127.0.0.1:{proxy_port}") as client:
        response = await client.get(
            f"http://127.0.0.1:{target.port}/simple/pkg/?q=1", headers={"Proxy-Authorization": "Basic eA=="}
        )
    assert response.status_code == 200 and response.text == "hello"
    head = target.heads[0]
    assert head.startswith("GET /simple/pkg/?q=1 HTTP/1.1\r\n")  # origin form upstream
    assert "proxy-authorization" not in head.lower()
    assert "Connection: close" in head


async def test_connect_tunnel_to_an_allowed_host(target: Target, proxy_port: int) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    try:
        writer.write(f"CONNECT 127.0.0.1:{target.port} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        await writer.drain()
        established = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        assert established.startswith(b"HTTP/1.1 200")
        writer.write(b"GET /through HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        answer = await asyncio.wait_for(reader.read(65536), 5)
        assert answer.endswith(b"hello")
        assert target.heads[0].startswith("GET /through ")
    finally:
        writer.close()


async def test_denied_hosts_get_403_and_no_connection(target: Target, proxy_port: int) -> None:
    connect = await raw(proxy_port, f"CONNECT localhost:{target.port} HTTP/1.1\r\n\r\n".encode())
    assert connect.startswith(b"HTTP/1.1 403")
    plain = await raw(proxy_port, f"GET http://localhost:{target.port}/ HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    assert plain.startswith(b"HTTP/1.1 403")
    apex = await raw(proxy_port, b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
    assert apex.startswith(b"HTTP/1.1 403")  # *.example.test does not cover the apex
    assert target.heads == []


async def test_another_port_of_an_allowed_host_is_refused(target: Target, proxy_port: int) -> None:
    """The model proxy's host also runs the API, the bridges and the database."""
    other = await raw(proxy_port, f"CONNECT 127.0.0.1:{target.port + 1} HTTP/1.1\r\n\r\n".encode())
    assert other.startswith(b"HTTP/1.1 403")
    assert (await raw(proxy_port, b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 403")


async def test_a_bare_name_on_a_private_address_is_refused(target: Target, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever runs an allowed domain (or a subdomain of ``*.domain``) could point it into the server's network."""
    addresses = {"in.example.test": ["127.0.0.1"], "both.example.test": ["10.0.0.1", "127.0.0.1"]}

    async def resolve(host: str, port: int) -> list[str]:
        return addresses[host]

    monkeypatch.setattr(proxy, "resolve", resolve)
    monkeypatch.setattr(proxy, "WEB_PORTS", (80, 443, target.port))
    allow = proxy.Allowlist(f"*.example.test,named.example.test:{target.port}")
    addresses["named.example.test"] = ["127.0.0.1"]
    async with await proxy.serve("127.0.0.1", 0, allow) as server:
        port = server.sockets[0].getsockname()[1]
        for host in ("in.example.test", "both.example.test"):
            answer = await raw(port, f"CONNECT {host}:{target.port} HTTP/1.1\r\n\r\n".encode())
            assert answer.startswith(b"HTTP/1.1 403") and b"private address" in answer
        named = await raw(port, f"GET http://named.example.test:{target.port}/ HTTP/1.1\r\n\r\n".encode())
        assert named.startswith(b"HTTP/1.1 200")
    assert len(target.heads) == 1


@pytest.mark.parametrize(
    ("address", "public"),
    [("140.82.112.3", True), ("10.1.2.3", False), ("169.254.169.254", False), ("100.64.0.1", False),
     ("127.0.0.1", False), ("::1", False), ("fd00::1", False), ("fe80::1%eth0", False), ("::ffff:10.0.0.1", False),
     ("224.0.0.1", False), ("2606:4700::1111", True), ("0.0.0.0", False)],  # noqa: S104 - an address, not a bind
)  # fmt: skip
def test_public_addresses(address: str, public: bool) -> None:
    assert proxy.is_public(address) is public


async def test_bad_requests_get_400(proxy_port: int) -> None:
    assert (await raw(proxy_port, b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")).startswith(b"HTTP/1.1 400")
    assert (await raw(proxy_port, b"GET https://127.0.0.1/ HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 400")
    assert (await raw(proxy_port, b"NONSENSE\r\n\r\n")).startswith(b"HTTP/1.1 400")


async def test_unreachable_allowed_host_gets_502() -> None:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()  # nothing listens there now
    async with await proxy.serve("127.0.0.1", 0, proxy.Allowlist(f"127.0.0.1:{port}")) as egress:
        listening = egress.sockets[0].getsockname()[1]
        answer = await raw(listening, f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
    assert answer.startswith(b"HTTP/1.1 502")

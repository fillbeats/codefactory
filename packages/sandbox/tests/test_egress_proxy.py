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

from .test_network import HOST_CASES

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
async def proxy_port() -> AsyncIterator[int]:
    server = await proxy.serve("127.0.0.1", 0, proxy.Allowlist("127.0.0.1,*.example.test"))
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


async def test_bad_requests_get_400(proxy_port: int) -> None:
    assert (await raw(proxy_port, b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")).startswith(b"HTTP/1.1 400")
    assert (await raw(proxy_port, b"GET https://127.0.0.1/ HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 400")
    assert (await raw(proxy_port, b"NONSENSE\r\n\r\n")).startswith(b"HTTP/1.1 400")


async def test_unreachable_allowed_host_gets_502(proxy_port: int) -> None:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()  # nothing listens there now
    answer = await raw(proxy_port, f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
    assert answer.startswith(b"HTTP/1.1 502")

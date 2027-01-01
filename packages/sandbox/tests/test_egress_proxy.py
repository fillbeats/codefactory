"""The egress proxy (``sandbox-image/egress-proxy/proxy.py``) run in-process on 127.0.0.1: no Docker needed."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import logging
import socket
import ssl
import sys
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
    sys.modules[spec.name] = module  # dataclasses look their module up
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
     ("224.0.0.1", False), ("64:ff9b::a9fe:a9fe", False), ("64:ff9b::8c52:7003", True), ("2002:a00:1::", False),
     ("2606:4700::1111", True), ("0.0.0.0", False)],  # noqa: S104 - an address, not a bind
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


# ------------------------------------------------------------------------------------- the same address, another name


def hello(name: str | None) -> bytes:
    """What Python's own TLS sends first, for a server of this name."""
    context = ssl.create_default_context()
    context.check_hostname = False
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = context.wrap_bio(incoming, outgoing, server_hostname=name)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return outgoing.read()


@pytest.fixture
async def by_name(target: Target, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    """A proxy for ``*.example.test``, whose names all lead to the target, whatever the port."""

    async def resolve(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    connect = proxy.connect

    async def there(addresses: list[str], port: int) -> Any:
        return await connect(addresses, target.port)

    monkeypatch.setattr(proxy, "resolve", resolve)
    monkeypatch.setattr(proxy, "is_public", lambda address: True)  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setattr(proxy, "connect", there)
    async with await proxy.serve("127.0.0.1", 0, proxy.Allowlist("*.example.test")) as server:
        yield server.sockets[0].getsockname()[1]


async def through(port: int, authority: str, data: bytes) -> bytes:
    """What comes back through a tunnel after ``data``."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"CONNECT {authority} HTTP/1.1\r\n\r\n".encode())
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        writer.write(data)
        return await asyncio.wait_for(reader.read(65536), 5)
    finally:
        writer.close()


async def test_plain_requests_are_for_the_host_that_was_checked(target: Target, by_name: int) -> None:
    request = b"GET http://a.example.test/x\xc3\xa9?y HTTP/1.1\r\nHost: other.test\r\nX: 1\r\nhost: third.test\r\n\r\n"
    assert (await raw(by_name, request)).startswith(b"HTTP/1.1 200")
    tunnel = await through(by_name, "b.example.test:80", b"GET /y HTTP/1.1\r\nHost: other.test\r\n\r\n")
    assert tunnel.startswith(b"HTTP/1.1 200")
    first, second = target.heads
    assert first == "GET /x%C3%A9?y HTTP/1.1\r\nHost: a.example.test\r\nX: 1\r\nConnection: close\r\n\r\n"
    assert second == "GET /y HTTP/1.1\r\nHost: b.example.test\r\nConnection: close\r\n\r\n"


async def test_tls_through_a_name_must_ask_for_an_allowed_name(
    by_name: int, target: Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At a CDN the address of an allowed name is also the address of whoever wants to receive the user's code."""
    got: list[bytes] = []
    answered = asyncio.Event()

    async def tls(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        got.append(await reader.read(65536))
        writer.write(b"server hello")
        writer.close()
        answered.set()

    async with await asyncio.start_server(tls, "127.0.0.1", 0) as server:
        monkeypatch.setattr(target, "port", server.sockets[0].getsockname()[1])
        for name in ("evil.test", "example.test", None):
            assert await through(by_name, "a.example.test:443", hello(name)) == b""
        assert await through(by_name, "a.example.test:443", b"SSH-2.0-OpenSSH_9.9\r\n") == b""
        assert all(not data for data in got)
        got.clear()
        for name in ("a.example.test", "B.example.test"):
            asked = hello(name)
            assert await through(by_name, "a.example.test:443", asked) == b"server hello"
            assert got.pop() == asked


async def test_a_handshake_in_pieces_is_put_together(by_name: int) -> None:
    whole = hello("a.example.test")
    record, message = whole[:3], whole[5:]
    pieces = [message[i : i + 40] for i in range(0, len(message), 40)]
    split = b"".join(record + len(piece).to_bytes(2) + piece for piece in pieces)
    reader = asyncio.StreamReader()
    reader.feed_data(split + b"more")
    assert await proxy.read_hello(reader) == (split, "a.example.test")
    for cut in range(6, len(whole) - 5):  # a message that says it is whole and is not
        short = message[:cut]
        wrong = short[:1] + (len(short) - 4).to_bytes(3) + short[4:] if len(short) >= 4 else short
        assert proxy.server_name(wrong) is None


@pytest.mark.parametrize(
    "request_",
    [
        b"GET http://[/ HTTP/1.1\r\n\r\n",
        b"GET http://a.example.test:99999/ HTTP/1.1\r\n\r\n",
        b"CONNECT a.example.test:\xb2 HTTP/1.1\r\n\r\n",
        b"CONNECT a.example.test:" + b"9" * 9000 + b" HTTP/1.1\r\n\r\n",
        b"CONNECT a\x1b[31m\nallow.example.test:443 HTTP/1.1\r\n\r\n",
        b"X\nallow a.example.test:443 HTTP/1.1\r\n\r\n",
        b"GET http://a.example.test/ HTTP/1.1\r\nA: 1\nHost: evil.test\r\n\r\n",
        b"GET http://a.example.test/ HTTP/1.1\r\nHost : evil.test\r\n\r\n",
        b"GET http://a.example.test/ HTTP/1.1\r\nA: 1\r\n Host: evil.test\r\n\r\n",
        b"GET http://a.example.test/ HTTP/3\r\n\r\n",
        b"POST http://a.example.test/ HTTP/1.1\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"POST http://a.example.test/ HTTP/1.1\r\nTransfer-Encoding: chunked, x\r\n\r\n",
        b"POST http://a.example.test/ HTTP/1.1\r\nContent-Length: +5\r\n\r\n",
    ],
)
async def test_what_a_server_could_read_differently_is_refused(
    target: Target, by_name: int, request_: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    assert (await raw(by_name, request_)).startswith(b"HTTP/1.1 400")
    assert target.heads == [] and caplog.records == []


async def test_a_name_that_cannot_exist_is_not_an_error(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    async with await proxy.serve("127.0.0.1", 0, proxy.Allowlist("*.example.test")) as server:
        port = server.sockets[0].getsockname()[1]
        answer = await raw(port, b"CONNECT " + b"a" * 80 + b".example.test:443 HTTP/1.1\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 502")
    assert [r.getMessage()[:14] for r in caplog.records] == ["fail CONNECT a"]


# ------------------------------------------------------------------------------------- one sandbox and the others


def test_places_are_counted_per_address_and_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "CONNECTIONS_EACH", 2)
    clients = proxy.Clients(3)
    first = [clients.enter("10.0.0.1") for _ in range(3)]
    assert first[0] is first[1] is not None and first[2] is None
    other = clients.enter("10.0.0.2")
    assert other is not None and clients.enter("10.0.0.3") is None  # all places are taken
    clients.leave(first[0])
    assert clients.enter("10.0.0.3") is not None


async def test_a_sandbox_with_too_many_connections_is_told_and_gets_them_back(
    target: Target, proxy_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proxy, "CONNECTIONS_EACH", 3)
    held = [await asyncio.open_connection("127.0.0.1", proxy_port) for _ in range(3)]
    await asyncio.sleep(0.05)
    request = f"GET http://127.0.0.1:{target.port}/ HTTP/1.1\r\n\r\n".encode()
    assert (await raw(proxy_port, request)).startswith(b"HTTP/1.1 503")
    held[0][1].close()
    await asyncio.sleep(0.05)
    assert (await raw(proxy_port, request)).startswith(b"HTTP/1.1 200")
    for _, writer in held[1:]:
        writer.close()


def test_its_log_lines_are_limited(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    caplog.set_level(logging.INFO)
    now = 600.0
    monkeypatch.setattr(proxy.time, "monotonic", lambda: now)
    client = proxy.Clients(1).enter("10.0.0.1")
    for _ in range(proxy.LINES_EACH + 50):
        client.say("deny %s", "x")
    assert len(caplog.records) == proxy.LINES_EACH
    now = 660.0
    client.say("deny %s", "y")
    assert [r.getMessage() for r in caplog.records[-2:]] == [
        "... 50 more lines about 10.0.0.1 left out",
        "deny y from 10.0.0.1",
    ]


async def test_a_long_head_is_refused(proxy_port: int) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    writer.write(b"GET http://x/ HTTP/1.1\r\nA: " + b"a" * (proxy.MAX_HEAD_BYTES + 1))
    assert (await asyncio.wait_for(reader.read(100), 5)).startswith(b"HTTP/1.1 431")
    writer.close()


async def test_one_quiet_direction_does_not_end_the_other(monkeypatch: pytest.MonkeyPatch) -> None:
    """A download longer than the idle limit: the client says nothing all that time."""
    monkeypatch.setattr(proxy, "IDLE_TIMEOUT_S", 1.0)  # 4 x the gap between writes: a slow machine is not idle
    ended: list[float] = []

    async def slow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        started = asyncio.get_running_loop().time()
        waiting = asyncio.create_task(reader.read())
        for _ in range(8):
            writer.write(b"x")
            await asyncio.sleep(0.25)
            assert not waiting.done(), "half closed in the middle of the download"
        await waiting  # then nothing moves: the proxy ends it
        ended.append(asyncio.get_running_loop().time() - started)
        writer.close()

    async with await asyncio.start_server(slow, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with await proxy.serve("127.0.0.1", 0, proxy.Allowlist(f"127.0.0.1:{port}")) as egress:
            reader, writer = await asyncio.open_connection("127.0.0.1", egress.sockets[0].getsockname()[1])
            writer.write(f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\n\r\n".encode())
            assert await asyncio.wait_for(reader.read(), 15) == b"x" * 8
            writer.close()
            await asyncio.sleep(0.05)
    assert ended and 2.5 < ended[0] < 8, ended


async def test_a_client_that_does_not_read_is_ended_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "IDLE_TIMEOUT_S", 0.3)
    monkeypatch.setattr(proxy, "CLOSE_TIMEOUT_S", 0.1)
    gone = asyncio.Event()

    async def endless(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while True:
                writer.write(b"x" * 65536)
                await writer.drain()
        gone.set()

    async with await asyncio.start_server(endless, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with await proxy.serve("127.0.0.1", 0, proxy.Allowlist(f"127.0.0.1:{port}")) as egress:
            with socket.socket() as client:  # nothing reads from it
                client.setblocking(False)
                await asyncio.get_running_loop().sock_connect(client, egress.sockets[0].getsockname())
                client.send(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
                await asyncio.wait_for(gone.wait(), 5)

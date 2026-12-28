"""The app behind a live link is code an agent wrote: it may hang, flood or answer nonsense. Its own link may suffer
from that, never the gateway or another user's app."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from starlette.types import Receive, Scope, Send
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection
from websockets.asyncio.server import serve as serve_websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.typing import Origin

from codefactory.contracts import LiveApp, LiveState, LocalRepoSource, TaskSpec
from codefactory.core import Settings, new_id
from codefactory.core.testing import FakeClock
from codefactory.live import app as live_app
from codefactory.live import create_app
from codefactory.store import MemoryTaskStore

START = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
ONE = "a" * 24
TWO = "b" * 24
Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@contextlib.asynccontextmanager
async def raw_app(handler: Handler) -> AsyncGenerator[int]:
    """An app that answers with exactly the bytes ``handler`` writes."""

    async def guarded(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            await handler(reader, writer)
        with contextlib.suppress(Exception):
            writer.close()

    server = await asyncio.start_server(guarded, "127.0.0.1", 0)
    try:
        yield int(server.sockets[0].getsockname()[1])
    finally:
        server.close()


@contextlib.asynccontextmanager
async def gateway(**apps: int) -> AsyncGenerator[int]:
    """The gateway in front of an app per token."""
    from .test_gateway import serve

    clock = FakeClock(START)
    store = MemoryTaskStore(clock=clock)
    for token, port in apps.items():
        spec = TaskSpec(id=new_id(), prompt="Build it", repo=LocalRepoSource(path="/tmp/repo"))  # noqa: S108
        record = await store.create_task(spec, owner=token, title="App")
        await store.set_live(
            record.id,
            LiveState(
                token=token,
                app=LiveApp(port=3000, title="App", sandbox_id=token, upstream_url=f"http://127.0.0.1:{port}"),
                started_at=START,
                expires_at=START + timedelta(hours=1),
                ends_at=START + timedelta(hours=3),
            ),
        )
    app = create_app(Settings(live_url_template="http://{token}.live.localhost:8781/"), store, clock=clock)
    broke: list[Exception] = []

    async def watched(scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await app(scope, receive, send)
        except Exception as error:
            broke.append(error)
            raise

    async with serve(watched) as port:
        yield port
    assert broke == [], "nothing a visitor or an app does is an error of the gateway"
    assert app._shares == {}, "what is over counts no more"  # pyright: ignore[reportPrivateUsage]


def visitor(port: int, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"host": f"{token}.live.localhost"},
        trust_env=False,
        limits=httpx.Limits(max_connections=None),
        timeout=10,
    )


async def read_request(reader: asyncio.StreamReader) -> bytes:
    return await reader.readuntil(b"\r\n\r\n")


async def hello(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await read_request(reader)
    writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 5\r\nconnection: close\r\n\r\nhello")
    await writer.drain()


async def test_an_app_that_never_answers_does_not_stop_the_others() -> None:
    async def hang(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()

    async with (
        raw_app(hang) as bad,
        raw_app(hello) as good,
        gateway(**{ONE: bad, TWO: good}) as port,
        visitor(port, ONE) as one,
        visitor(port, TWO) as two,
    ):
        stuck = [asyncio.create_task(one.get(f"/{i}")) for i in range(150)]
        await asyncio.sleep(1)
        assert (await two.get("/")).text == "hello"
        for request in stuck:
            request.cancel()
        await asyncio.gather(*stuck, return_exceptions=True)


async def test_when_the_visitor_leaves_the_app_is_left_too() -> None:
    """Else each closed tab leaves a connection behind: one for a page that hangs, one for an endless stream."""
    open_now = 0

    async def endless(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal open_now
        request = await read_request(reader)
        open_now += 1
        try:
            if b"/stream" in request:
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n")
                while not writer.is_closing():
                    writer.write(b"data: tick\n\n")
                    await writer.drain()
                    await asyncio.sleep(0.02)
            else:
                await reader.read()
        finally:
            open_now -= 1

    async with raw_app(endless) as app, gateway(**{ONE: app}) as port, visitor(port, ONE) as client:

        async def watch() -> None:
            async with client.stream("GET", "/stream") as response:
                async for _ in response.aiter_raw():
                    pass

        async def wait() -> None:
            await client.get("/hang")

        visits = [asyncio.create_task(wait()), asyncio.create_task(watch())]
        await asyncio.sleep(0.5)
        assert open_now == 2
        for visit in visits:
            visit.cancel()
        await asyncio.gather(*visits, return_exceptions=True)
        for _ in range(60):
            if open_now == 0:
                break
            await asyncio.sleep(0.05)
        assert open_now == 0


async def test_text_beyond_latin_in_headers_passes_both_ways() -> None:
    """A page may set such a cookie, and a server may name a file so: neither may break every later request."""
    seen: list[bytes] = []
    name = "日本.pdf".encode()

    async def app(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await read_request(reader))
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\ncontent-disposition: attachment; filename="
            + name
            + b"\r\nset-cookie: city="
            + "Köln".encode()
            + b"; Domain=example.com\r\nconnection: close\r\n\r\nok"
        )
        await writer.drain()

    async with raw_app(app) as port, gateway(**{ONE: port}) as gate:
        reader, writer = await asyncio.open_connection("127.0.0.1", gate)
        writer.write(
            f"GET / HTTP/1.1\r\nhost: {ONE}.live.localhost\r\n".encode()
            + "cookie: city=München\r\nconnection: close\r\n\r\n".encode()
        )
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
    assert answer.startswith(b"HTTP/1.1 200"), answer[:200]
    assert name in answer and "city=Köln".encode() in answer and b"example.com" not in answer
    assert "city=München".encode() in seen[0]


async def test_an_address_with_more_than_a_port_is_no_live_app() -> None:
    """The Host becomes part of the links the gateway writes (redirects), so nothing else may be in it."""

    async def redirect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 302 Found\r\nlocation: http://localhost:3000/next\r\ncontent-length: 0\r\n\r\n")
        await writer.drain()

    async with raw_app(redirect) as app, gateway(**{ONE: app}) as port, visitor(port, ONE) as client:
        good = await client.get("/")
        assert good.headers["location"] == f"http://{ONE}.live.localhost/next"
        for more in (":80@evil.example", ":@evil.example", ":80:80", ":80/x", ":port"):
            answer = await client.get("/", headers={"host": f"{ONE}.live.localhost{more}"})
            assert answer.status_code in (400, 404) and "evil" not in answer.headers.get("location", ""), more


async def test_one_huge_websocket_message_is_not_collected() -> None:
    async def flood(ws: ServerConnection) -> None:
        with contextlib.suppress(ConnectionClosed):
            await ws.send(b"x" * ((16 << 20) + 1))
            await ws.wait_closed()

    async with serve_websockets(flood, "127.0.0.1", 0, max_size=None, compression=None) as server:
        app = int(next(iter(server.sockets)).getsockname()[1])
        async with gateway(**{ONE: app}) as port:
            url = f"ws://{ONE}.live.localhost/"
            async with connect(url, host="127.0.0.1", port=port, proxy=None, max_size=None) as ws:
                with pytest.raises(ConnectionClosed):
                    await asyncio.wait_for(ws.recv(), 10)
                assert ws.close_code == 1009


async def test_more_websockets_than_an_app_may_have_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_app, "WEBSOCKETS_PER_APP", 2)

    async def quiet(ws: ServerConnection) -> None:
        await ws.wait_closed()

    async with serve_websockets(quiet, "127.0.0.1", 0) as server:
        app = int(next(iter(server.sockets)).getsockname()[1])
        async with gateway(**{ONE: app, TWO: app}) as port:

            def visit(token: str) -> connect:
                return connect(f"ws://{token}.live.localhost/", host="127.0.0.1", port=port, proxy=None)

            async with visit(ONE), visit(ONE), visit(TWO):
                with pytest.raises(InvalidStatus):
                    await visit(ONE)
            async with visit(ONE):  # those that ended count no more
                pass


async def test_more_requests_than_an_app_can_have_waiting_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_app, "REQUESTS_PER_APP", 2)
    monkeypatch.setattr(live_app, "WAITING_PER_APP", 3)
    going = asyncio.Event()

    async def slow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await read_request(reader)
        await going.wait()
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok")
        await writer.drain()

    async with raw_app(slow) as app, gateway(**{ONE: app}) as port, visitor(port, ONE) as client:
        waiting = [asyncio.create_task(client.get(f"/{i}")) for i in range(5)]
        await asyncio.sleep(0.5)
        refused = await client.get("/one-too-many")
        assert refused.status_code == 503 and "busy" in refused.text
        going.set()
        assert [r.status_code for r in await asyncio.gather(*waiting)] == [200] * 5, "those that waited got their turn"


@pytest.mark.parametrize("target", ["/#x", "/a b", "/%zz", "/\xe9?q=\xe9"])
async def test_odd_websocket_addresses_end_one_connection_quietly(target: str) -> None:
    async def quiet(ws: ServerConnection) -> None:
        await ws.wait_closed()

    async with serve_websockets(quiet, "127.0.0.1", 0) as server:
        app = int(next(iter(server.sockets)).getsockname()[1])
        async with gateway(**{ONE: app}) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                f"GET {target} HTTP/1.1\r\nhost: {ONE}.live.localhost\r\nupgrade: websocket\r\nconnection: Upgrade\r\n"
                "sec-websocket-version: 13\r\nsec-websocket-key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode("latin-1")
            )
            await asyncio.wait_for(reader.read(100), 10)
            writer.close()
            async with connect(
                f"ws://{ONE}.live.localhost/",
                host="127.0.0.1",
                port=port,
                proxy=None,
                origin=Origin("http://x.example"),
            ):
                pass


async def test_a_websocket_redirect_is_not_followed_to_another_server() -> None:
    reached: list[bytes] = []

    async def inside(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        reached.append(await read_request(reader))

    async with raw_app(inside) as secret:

        async def redirect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await read_request(reader)
            writer.write(
                f"HTTP/1.1 302 Found\r\nlocation: ws://127.0.0.1:{secret}/\r\ncontent-length: 0\r\n\r\n".encode()
            )
            await writer.drain()

        async with raw_app(redirect) as app, gateway(**{ONE: app}) as port:
            with pytest.raises(InvalidStatus):
                await connect(f"ws://{ONE}.live.localhost/", host="127.0.0.1", port=port, proxy=None)
    assert reached == []


async def test_an_upload_the_visitor_breaks_off_ends_quietly() -> None:
    ended = asyncio.Event()

    async def takes(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await read_request(reader)
        with contextlib.suppress(ConnectionError):
            while await reader.read(65536):
                pass
        ended.set()

    async with raw_app(takes) as app, gateway(**{ONE: app}) as port:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"POST /up HTTP/1.1\r\nhost: {ONE}.live.localhost\r\ncontent-length: 1000000\r\n\r\nhalf".encode())
        await writer.drain()
        await asyncio.sleep(0.3)
        writer.close()
        await asyncio.wait_for(ended.wait(), 5)


async def test_without_the_database_visitors_get_a_page() -> None:
    from .test_gateway import serve

    class Away(MemoryTaskStore):
        async def get_task_by_live_token(self, token: str) -> None:
            raise ConnectionError("postgres is away")

    settings = Settings(live_url_template="http://{token}.live.localhost:8781/")
    async with serve(create_app(settings, Away())) as port, visitor(port, ONE) as client:
        answer = await client.get("/")
        assert answer.status_code == 503 and "postgres" not in answer.text
        with pytest.raises(InvalidStatus):
            await connect(f"ws://{ONE}.live.localhost/", host="127.0.0.1", port=port, proxy=None)

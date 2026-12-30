"""``limited_http``: connections that ask for nothing cannot fill a server up. Real uvicorn, real sockets."""

from __future__ import annotations

import asyncio
import gc
import resource
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
import uvicorn
from starlette.requests import ClientDisconnect
from starlette.responses import PlainTextResponse
from websockets.asyncio.client import connect

from codefactory.core import Settings, configure_logging, servers
from codefactory.core.servers import LimitedHTTP, limited_http
from codefactory.core.websockets import LimitedServerWebSocket

HALF = b"GET / HTTP/1.1\r\nHost: x\r\nX-Half: "
WHOLE = b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"
Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(servers, "LOOK_S", 0.05)
    monkeypatch.setattr(servers, "HEADERS_S", 0.4)
    monkeypatch.setattr(servers, "BODY_S", 0.4)
    monkeypatch.setattr(servers, "BODY_RATE", 10_000)
    monkeypatch.setattr(servers, "STALLED_S", 0.6)


async def app(scope: Any, receive: Callable[[], Awaitable[Any]], send: Callable[[Any], Awaitable[None]]) -> None:
    """GET / answers; /slow takes 1.5 s; POST answers with the body's length; /big sends 50 MB; WebSockets echo."""
    if scope["type"] == "websocket":
        await receive()
        await send({"type": "websocket.accept"})
        while (message := await receive())["type"] == "websocket.receive":
            await send({"type": "websocket.send", "text": message["text"]})
        return
    if scope["type"] != "http":
        return
    if scope["path"] == "/late":
        await asyncio.sleep(0.1)
    if scope["path"] in ("/early", "/late"):
        await PlainTextResponse("no", 404)(scope, receive, send)
        return
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect" and scope["method"] == "POST" and size:
            raise ClientDisconnect
        if message["type"] == "http.disconnect":
            return
        size += len(message.get("body", b""))
        if not message.get("more_body"):
            break
    if scope["path"] == "/slow":
        await asyncio.sleep(1.5)
    body = b"x" * 1_000_000 if scope["path"] == "/big" else str(size).encode()
    await send({"type": "http.response.start", "status": 200, "headers": [(b"connection", b"keep-alive")]})
    for _ in range(50 if scope["path"] == "/big" else 1):
        await send({"type": "http.response.body", "body": body, "more_body": True})
    await send({"type": "http.response.body", "body": b""})


@asynccontextmanager
async def serving(**limits: Any) -> AsyncGenerator[tuple[int, type[LimitedHTTP]]]:
    http = limited_http(**limits)
    config = uvicorn.Config(
        app, port=0, http=http, ws=LimitedServerWebSocket, log_config=None, lifespan="off", timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - uvicorn has no event for it
        await asyncio.sleep(0.01)
    try:
        yield server.servers[0].sockets[0].getsockname()[1], http
    finally:
        server.should_exit = True
        await task


async def opened(port: int, sent: bytes) -> Streams:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(sent)
    await writer.drain()
    return reader, writer


async def rest(streams: Streams, within: float = 3) -> bytes:
    """What still comes until the server closes the connection."""
    async with asyncio.timeout(within):
        try:
            return await streams[0].read()
        except ConnectionResetError:
            return b""


async def answer(streams: Streams) -> bytes:
    async with asyncio.timeout(3):
        return await streams[0].readuntil(b"\r\n")


@pytest.mark.parametrize("sent", [b"", b"G", HALF, WHOLE + HALF], ids=["nothing", "a letter", "half", "a second half"])
async def test_a_connection_that_asks_for_nothing_is_ended(sent: bytes) -> None:
    async with serving() as (port, http):
        said = await rest(await opened(port, sent))
        assert said.count(b"HTTP/1.1") == sent.startswith(WHOLE)  # what was asked for is answered, no more
        assert not http.places.waiting


async def test_headers_that_drip_do_not_buy_time() -> None:
    async with serving() as (port, _):
        streams = await opened(port, HALF)

        async def drip() -> None:
            while True:
                await asyncio.sleep(0.05)
                streams[1].write(b"a")

        dripping = asyncio.create_task(drip())
        assert await rest(streams, 1.5) == b""
        dripping.cancel()


async def test_a_body_may_be_long_but_not_slow() -> None:
    head = b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 40000\r\n\r\n"
    async with serving() as (port, _):
        slow, steady = await opened(port, head + b"a"), await opened(port, head)
        for _ in range(40):  # 1.2 s at 33,000 bytes a second
            steady[1].write(b"a" * 1000)
            await asyncio.sleep(0.03)
        assert b"200" in await answer(steady)
        assert await rest(slow) == b""


async def test_an_answer_may_take_as_long_as_it_likes() -> None:
    async with serving() as (port, _):
        assert b"200" in await answer(await opened(port, WHOLE.replace(b"/ ", b"/slow ", 1)))


async def test_an_answer_nobody_reads_is_given_up() -> None:
    async with serving() as (port, http):
        streams = await opened(port, WHOLE.replace(b"/ ", b"/big ", 1))
        streams[0]._transport.pause_reading()  # type: ignore[attr-defined]
        await asyncio.sleep(0.3)
        assert http.places.of
        await asyncio.sleep(1)
        assert not http.places.of


async def test_a_full_server_makes_room_by_ending_the_one_that_waits_longest() -> None:
    async with serving(most=5) as (port, _):
        idle = [await opened(port, HALF) for _ in range(5)]
        for _ in range(3):
            assert b"200" in await answer(await opened(port, WHOLE))
        assert await rest(idle[0], 0.2) == b""


async def test_a_busy_connection_is_never_ended_for_another_one() -> None:
    async with serving(most=3) as (port, _):
        busy = [await opened(port, WHOLE.replace(b"/ ", b"/slow ", 1)) for _ in range(3)]
        await asyncio.sleep(0.1)
        assert b"503" in await answer(await opened(port, WHOLE))
        for streams in busy:
            assert b"200" in await answer(streams)


async def test_one_address_cannot_take_all_places() -> None:
    async with serving(each=4) as (port, http):
        held = [await opened(port, HALF) for _ in range(20)]
        await asyncio.sleep(0.1)
        assert len(http.places.waiting) == 4
        assert b"200" in await answer(await opened(port, WHOLE))
        assert await rest(held[-4], 0.3) == b""  # the first of the four made room for it


async def test_a_flood_is_one_line_in_the_log(capsys: pytest.CaptureFixture[str]) -> None:
    async with serving(most=5) as (port, _):
        held = [await opened(port, HALF) for _ in range(200)]
        assert b"200" in await answer(await opened(port, WHOLE))
        assert len(held) == 200
    said = capsys.readouterr()
    assert (said.out + said.err).count("connections_ended") == 1


@pytest.mark.parametrize(
    "sent",
    [
        [b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\nabc"],
        [b"POST /early HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n", b"ZZ\r\nabc\r\n"],
        [b"POST /late HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n", b"ZZ\r\nabc\r\n"],
        [b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", b"\0\1\r\n\r\n"],
        [b"HEAD / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\nZZ\r\n"],
        [b"CONNECT x:1 HTTP/1.1\r\nHost: x\r\n\r\n\x16\x03\x01 not http\r\n\r\n"],
        [b"CONNECT x:1 HTTP/1.1\r\nHost: x\r\n\r\n", b"abc"],
    ],
    ids=[
        "breaks off",
        "invalid after its answer",
        "invalid before its answer",
        "goes on after the end",
        "invalid, and its answer has no body",
        "a tunnel",
        "a tunnel, and later something in it",
    ],
)
async def test_a_broken_request_is_no_error_of_ours(sent: list[bytes], capsys: pytest.CaptureFixture[str]) -> None:
    """Each of them wrote a traceback: anyone could fill the log with what looked like crashes."""
    configure_logging(Settings(_env_file=None))  # pyright: ignore[reportCallIssue]
    async with serving() as (port, _):
        streams = await opened(port, b"")
        for piece in sent:
            streams[1].write(piece)
            await asyncio.sleep(0.05)
        streams[1].close()
        await asyncio.sleep(0.15)
        assert b"200" in await answer(await opened(port, WHOLE))
    said = capsys.readouterr()
    assert "Traceback" not in said.err + said.out and "error" not in (said.err + said.out).replace("uvicorn.error", "")


async def test_a_websocket_is_left_alone_and_does_not_count_as_waiting() -> None:
    async with serving(most=5) as (port, http), connect(f"ws://127.0.0.1:{port}/") as ws:
        held = [await opened(port, HALF) for _ in range(10)]
        await asyncio.sleep(1.2)
        await ws.send("still here")
        assert await ws.recv() == "still here"
        assert len(held) == 10
        assert not http.places.waiting


async def test_nothing_of_a_websocket_stays_when_it_has_ended(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each was kept for two minutes, and then noted as one whose rest nobody had read."""
    monkeypatch.setattr(servers, "STALLED_S", 60)
    configure_logging(Settings(_env_file=None))  # pyright: ignore[reportCallIssue]

    async def closed(uri: str) -> None:
        async with connect(uri) as ws:
            await ws.send("x")
            await ws.recv()

    async def broken_off(uri: str) -> None:
        ws = await connect(uri)
        ws.transport.abort()

    async with serving() as (port, http):
        for how in (closed, broken_off):
            await asyncio.gather(*(how(f"ws://127.0.0.1:{port}/") for _ in range(10)))
        await asyncio.sleep(0.3)
        gc.collect()
        assert [one for one in gc.get_objects() if isinstance(one, http)] == []
        monkeypatch.setattr(servers, "STALLED_S", 0)
        await asyncio.sleep(0.2)
    assert "connections_ended" not in capsys.readouterr().err


async def test_requests_one_after_the_other_on_one_connection() -> None:
    async with serving() as (port, http):
        streams = await opened(port, b"")
        for _ in range(5):
            streams[1].write(WHOLE)
            assert b"200" in await answer(streams)
            await streams[0].readuntil(b"0\r\n\r\n")
            await asyncio.sleep(0.2)
            assert len(http.places.waiting) == 1
        streams[1].write(WHOLE * 3)  # and three at once
        for _ in range(3):
            assert b"200" in await answer(streams)
            await streams[0].readuntil(b"0\r\n\r\n")


def test_the_limit_on_open_files_is_raised_as_far_as_it_may() -> None:
    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, before[1]))
        files = servers.open_files()
        assert files > 256
        assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == files
        assert limited_http().places.most == min(servers.CONNECTIONS_MAX, files // 2 - 64)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, before)

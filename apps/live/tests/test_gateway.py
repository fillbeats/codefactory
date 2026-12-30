"""The live gateway end to end: a fake app on 127.0.0.1 (the sandbox's live port) and the gateway in front of it, both
served by uvicorn on free ports, so HTTP streaming and WebSockets go through real sockets. No Docker, no model."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import socket
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.typing import Origin, Subprotocol
from websockets.utils import accept_key

from codefactory.contracts import LiveApp, LiveState, LocalRepoSource, TaskSpec
from codefactory.core import Settings, new_id
from codefactory.core.testing import FakeClock
from codefactory.core.websockets import LEDGER
from codefactory.live import create_app, parse_live_host
from codefactory.live.app import (
    TOUCH_EVERY_S,
    VisitorWebSocket,
    _for_websockets,  # pyright: ignore[reportPrivateUsage]
)
from codefactory.store import MemoryTaskStore

APP_PORT = 5173  # the app's port inside the sandbox, as the agent named it
TOKEN = "a1b2c3d4e5f6a7b8c9d0e1f2"  # noqa: S105 - a fake test token
START = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
IDLE_S = 1800


# ------------------------------------------------------------------------------------------------ the fake app


async def echo(request: Request) -> Response:
    return JSONResponse(
        {
            "method": request.method,
            "path": request.url.path,
            "query": request.url.query,
            "body": (await request.body()).decode(),
            "headers": [[k, v] for k, v in request.headers.items()],
        }
    )


async def zipped(_: Request) -> Response:
    body = gzip.compress(b"hello " * 200)
    return Response(body, headers={"content-encoding": "gzip", "content-type": "text/plain"})


async def redirect(_: Request) -> Response:
    return Response(status_code=302, headers={"location": f"http://localhost:{APP_PORT}/next?x=1"})


async def redirect_elsewhere(_: Request) -> Response:
    return Response(status_code=302, headers={"location": "https://example.com/login"})


async def cookies(_: Request) -> Response:
    answer = Response("ok")
    for value in ("sid=1; Domain=example.com; Path=/; HttpOnly", "theme=dark;DOMAIN=.example.com", "domain=x; Secure"):
        answer.headers.append("set-cookie", value)
    return answer


async def hop(_: Request) -> Response:
    return Response(
        "hop",
        headers={"proxy-authenticate": "Basic", "x-private": "secret", "connection": "x-private", "x-kept": "yes"},
    )


async def ws_echo(ws: WebSocket) -> None:
    wanted: list[str] = list(ws.scope.get("subprotocols") or [])
    await ws.accept(subprotocol="vite-hmr" if "vite-hmr" in wanted else None)
    await ws.send_json({"host": ws.headers.get("host"), "origin": ws.headers.get("origin")})
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
        if message.get("text") is not None:
            await ws.send_text("echo:" + message["text"])
        elif message.get("bytes") is not None:
            await ws.send_bytes(b"echo:" + message["bytes"])


fake_app = Starlette(
    routes=[
        Route("/echo", echo, methods=["GET", "POST", "PUT"]),
        Route("/gzip", zipped),
        Route("/redirect", redirect),
        Route("/elsewhere", redirect_elsewhere),
        Route("/hop", hop),
        Route("/cookies", cookies),
        WebSocketRoute("/hmr", ws_echo),
    ]
)


# ------------------------------------------------------------------------------------------------ servers


@contextlib.asynccontextmanager
async def serve(app: ASGIApp) -> AsyncGenerator[int]:
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", ws=VisitorWebSocket)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(500):
        if server.started:
            break
        await asyncio.sleep(0.01)
    assert server.started, "the server did not start"
    port = int(server.servers[0].sockets[0].getsockname()[1])
    try:
        yield port
    finally:
        server.should_exit = True
        await task


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class Live:
    store: MemoryTaskStore
    clock: FakeClock
    task_id: str
    gateway_port: int

    @property
    def host(self) -> str:
        return f"{TOKEN}.live.localhost:{self.gateway_port}"

    def client(self, host: str | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.gateway_port}", headers={"host": host or self.host}, trust_env=False
        )

    async def state(self) -> LiveState:
        record = await self.store.get_task(self.task_id)
        assert record is not None and record.live is not None
        return record.live

    async def change(self, **update: Any) -> None:
        await self.store.set_live(self.task_id, (await self.state()).model_copy(update=update))


async def _setup(upstream_url: str) -> tuple[MemoryTaskStore, FakeClock, str]:
    clock = FakeClock(START)
    store = MemoryTaskStore(clock=clock)
    spec = TaskSpec(id=new_id(), prompt="Build a portfolio", repo=LocalRepoSource(path="/tmp/repo"))  # noqa: S108
    record = await store.create_task(spec, owner="user-1", title="Build a portfolio")
    live = LiveState(
        token=TOKEN,
        app=LiveApp(port=APP_PORT, title="Portfolio", sandbox_id="sbx-1", upstream_url=upstream_url),
        started_at=START,
        expires_at=START + timedelta(seconds=IDLE_S),
        ends_at=START + timedelta(hours=3),
    )
    await store.set_live(record.id, live)
    return store, clock, record.id


def _settings() -> Settings:
    return Settings(live_url_template="http://{token}.live.localhost:8781/", live_idle_s=IDLE_S)


@pytest.fixture
async def live() -> AsyncIterator[Live]:
    async with serve(fake_app) as app_port:
        store, clock, task_id = await _setup(f"http://127.0.0.1:{app_port}")
        gateway = create_app(_settings(), store, clock=clock)
        async with serve(gateway) as gateway_port:
            yield Live(store, clock, task_id, gateway_port)


# ------------------------------------------------------------------------------------------------ HTTP


async def test_get_and_post_reach_the_app_with_path_query_and_body(live: Live) -> None:
    async with live.client() as client:
        got = (await client.get("/echo?a=1&b=two%20words")).json()
        assert (got["method"], got["path"], got["query"]) == ("GET", "/echo", "a=1&b=two%20words")
        posted = await client.post("/echo", content=b'{"name": "x"}', headers={"content-type": "application/json"})
    assert posted.status_code == 200
    assert posted.json()["body"] == '{"name": "x"}'
    assert posted.headers["x-robots-tag"] == "noindex"


async def test_the_app_sees_itself_at_localhost_its_port(live: Live) -> None:
    public = f"http://{live.host}"
    async with live.client() as client:
        got = (await client.get("/echo", headers={"origin": public, "referer": public + "/about?x=1"})).json()
    headers = dict(got["headers"])
    assert headers["host"] == f"localhost:{APP_PORT}"
    assert headers["origin"] == f"http://localhost:{APP_PORT}"
    assert headers["referer"] == f"http://localhost:{APP_PORT}/about?x=1"
    assert headers["x-forwarded-proto"] == "http"
    assert headers["x-forwarded-host"] == live.host
    assert headers["x-forwarded-for"] == "127.0.0.1"


async def test_a_visitor_cannot_tell_the_app_who_asks_or_where_it_is_served(live: Live) -> None:
    forged = {
        "forwarded": "host=evil.example;proto=https",
        "x-forwarded-host": "evil.example",
        "x_forwarded_host": "evil.example",
        "x-forwarded-proto": "https",
        "x-forwarded-port": "1",
        "x-forwarded-prefix": "//evil.example",
        "x-forwarded-server": "evil.example",
        "x-real-ip": "10.0.0.1",
    }
    async with live.client() as client:
        got = (await client.get("/echo", headers=forged)).json()
    assert "evil.example" not in str(got["headers"])
    ours = sorted((k, v) for k, v in got["headers"] if "forwarded" in k or k == "x-real-ip")
    assert ours == [("x-forwarded-for", "127.0.0.1"), ("x-forwarded-host", live.host), ("x-forwarded-proto", "http")]


async def test_hop_by_hop_headers_never_pass_either_way(live: Live) -> None:
    async with live.client() as client:
        got = (
            await client.get(
                "/echo",
                headers={"proxy-authorization": "Basic x", "te": "trailers", "connection": "x-drop", "x-drop": "1"},
            )
        ).json()
        names = {k for k, _ in got["headers"]}
        assert not names & {"proxy-authorization", "te", "x-drop"}
        response = await client.get("/hop")
    assert response.text == "hop"
    assert "proxy-authenticate" not in response.headers
    assert "x-private" not in response.headers  # named by the app's Connection header
    assert response.headers["x-kept"] == "yes"


async def raw_request(port: int, target: str, host: str, method: str = "GET") -> tuple[int, bytes]:
    """A request line as an attacker writes it: no client library cleans the target up."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"{method} {target} HTTP/1.1\r\nhost: {host}\r\nconnection: close\r\n\r\n".encode("latin-1"))
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return int(answer.split(b" ", 2)[1]), answer


@pytest.mark.parametrize(
    "target",
    [
        "@127.0.0.1:{other}/secret",
        "@localhost:{other}/secret",
        ":pw@127.0.0.1:{other}/secret",
        "http://127.0.0.1:{other}/secret",
        "//127.0.0.1:{other}/secret",
        "/\\\\127.0.0.1:{other}/secret",
        "/..@127.0.0.1:{other}/secret",
        "0/../../@127.0.0.1:{other}/secret",
        "*",
    ],
)
async def test_a_request_never_leaves_for_another_server(live: Live, target: str) -> None:
    """The link's holder chooses the path, never the host: anything else on the gateway's network (a cloud's metadata
    service, Code Factory's own API) must stay out of reach."""
    reached: list[str] = []

    async def other(request: Request) -> Response:
        reached.append(str(request.url))
        return Response("internal secret")

    async with serve(Starlette(routes=[Route("/{path:path}", other)])) as port:
        status, answer = await raw_request(live.gateway_port, target.format(other=port), live.host)
    assert reached == [] and b"internal secret" not in answer
    assert status in (400, 404), answer[:200]


async def test_odd_but_honest_paths_reach_the_app_as_they_are(live: Live) -> None:
    async with live.client() as client:
        for path in ("/echo?next=http://other.example/@x", "/echo?a=1&a=2&b=%2F%20", "/%65cho"):
            assert (await client.get(path)).status_code == 200, path
    status, answer = await raw_request(live.gateway_port, "/echo?q=a@b:80/c", live.host)
    assert status == 200 and b'"query":"q=a@b:80/c"' in answer


async def test_an_app_cannot_set_cookies_for_other_sites(live: Live) -> None:
    """``Domain=`` would reach every other live app, and Superfill itself when it shares the parent domain."""
    async with live.client() as client:
        answer = await client.get("/cookies")
    assert answer.headers.get_list("set-cookie") == ["sid=1; Path=/; HttpOnly", "theme=dark", "domain=x; Secure"]


async def test_compressed_bodies_pass_through_untouched(live: Live) -> None:
    async with live.client() as client, client.stream("GET", "/gzip", headers={"accept-encoding": "gzip"}) as r:
        raw = b"".join([chunk async for chunk in r.aiter_raw()])
        assert r.headers["content-encoding"] == "gzip"
    assert gzip.decompress(raw) == b"hello " * 200


async def test_redirects_to_the_app_itself_point_at_the_public_link(live: Live) -> None:
    async with live.client() as client:
        own = await client.get("/redirect")
        other = await client.get("/elsewhere")
    assert own.status_code == 302
    assert own.headers["location"] == f"http://{live.host}/next?x=1"
    assert other.headers["location"] == "https://example.com/login"


@pytest.mark.parametrize("method", ["CONNECT", "TRACE"])
async def test_no_tunnel_and_no_echo_of_the_cookies(live: Live, method: str) -> None:
    """A CONNECT the app said yes to broke the server's connection. TRACE shows a page the cookies it may not read."""
    status, answer = await raw_request(live.gateway_port, "/echo", live.host, method)
    assert status == 405 and b"does not take requests of this kind" in answer


async def test_a_redirect_to_a_port_that_is_none_stays_as_it_is(live: Live) -> None:
    for port in ("9" * 5_000, "99999", "123456"):
        there = f"http://localhost:{port}/next"
        async with _saying(f"HTTP/1.1 302 Found\r\nLocation: {there}\r\nContent-Length: 0\r\n\r\n".encode()) as app:
            upstream = f"http://127.0.0.1:{app}"
            await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": upstream}))
            status, answer = await raw_request(live.gateway_port, "/", live.host)
        assert status == 302 and f"location: {there}\r\n".encode() in answer.lower()


async def test_healthz_on_a_host_without_a_live_app(live: Live) -> None:
    async with live.client(host="127.0.0.1:8781") as client:
        response = await client.get("/healthz")
    assert (response.status_code, response.text) == (200, "ok")


@pytest.mark.parametrize(
    "host",
    [
        "example.com",
        f"{TOKEN}.other.localhost:8781",
        "short.live.localhost:8781",
        "not_a-token-but-long-enough-xx.live.localhost",
        f"x.{TOKEN}.live.localhost",
        "ffffffffffffffffffffffff.live.localhost:8781",  # the right shape, but no such app
    ],
)
async def test_no_live_app_is_a_404_page(live: Live, host: str) -> None:
    async with live.client(host=host) as client:
        response = await client.get("/")
    assert response.status_code == 404
    assert "No live app here" in response.text
    assert "127.0.0.1" not in response.text


async def test_the_token_is_found_in_any_case(live: Live) -> None:
    async with live.client(host=live.host.upper()) as client:
        assert (await client.get("/echo")).status_code == 200


async def test_a_stopped_or_expired_app_is_a_410_page(live: Live) -> None:
    async with live.client() as client:
        live.clock.advance(IDLE_S + 1)
        expired = await client.get("/echo")
    assert expired.status_code == 410
    assert "has stopped" in expired.text and "Superfill" in expired.text
    await live.change(expires_at=START + timedelta(hours=2), stopped_at=START + timedelta(seconds=IDLE_S))
    async with live.client() as client:
        stopped = await client.get("/echo")
    assert stopped.status_code == 410


async def test_an_app_that_does_not_answer_is_a_502_page() -> None:
    store, clock, _ = await _setup(f"http://127.0.0.1:{free_port()}")
    async with (
        serve(create_app(_settings(), store, clock=clock)) as port,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers={"host": f"{TOKEN}.live.localhost"}, trust_env=False
        ) as client,
    ):
        response = await client.get("/")
    assert response.status_code == 502
    assert "not answering" in response.text
    assert "127.0.0.1" not in response.text


# ------------------------------------------------------------------------------------------------ keeping it alive


async def test_use_keeps_it_alive_written_at_most_once_a_minute(live: Live) -> None:
    async with live.client() as client:
        live.clock.advance(100)
        await client.get("/echo")
        assert (await live.state()).expires_at == START + timedelta(seconds=100 + IDLE_S)
        live.clock.advance(TOUCH_EVERY_S - 1)
        await client.get("/echo")
        assert (await live.state()).expires_at == START + timedelta(seconds=100 + IDLE_S), "throttled"
        live.clock.advance(2)
        await client.get("/echo")
    assert (await live.state()).expires_at == START + timedelta(seconds=100 + TOUCH_EVERY_S + 1 + IDLE_S)


async def test_use_keeps_it_alive_for_the_owners_own_idle_time(live: Live) -> None:
    """D-38: the owner chose 10 minutes on the plugin page; using the app extends it by that, not the server's."""
    await live.store.put_user_settings("user-1", {"live_idle_minutes": 10})
    await live.change(expires_at=START + timedelta(minutes=10))  # as the worker records it for this user
    async with live.client() as client:
        live.clock.advance(100)
        await client.get("/echo")
    assert (await live.state()).expires_at == START + timedelta(seconds=100 + 600)


async def test_use_never_keeps_it_past_its_end(live: Live) -> None:
    await live.change(ends_at=START + timedelta(seconds=IDLE_S + 300))
    async with live.client() as client:
        live.clock.advance(1000)
        await client.get("/echo")
    assert (await live.state()).expires_at == START + timedelta(seconds=IDLE_S + 300)


async def test_use_never_revives_an_app_the_worker_stopped_meanwhile(live: Live) -> None:
    keep = live.store.keep_live

    async def stopped_between(token: str, until: datetime) -> bool:
        await live.change(stopped_at=live.clock.now())
        return await keep(token, until)

    live.store.keep_live = stopped_between  # type: ignore[method-assign]
    async with live.client() as client:
        live.clock.advance(100)
        await client.get("/echo")
    state = await live.state()
    assert state.stopped_at is not None
    assert state.expires_at == START + timedelta(seconds=IDLE_S), "the stop was not undone"


# ------------------------------------------------------------------------------------------------ WebSockets


async def test_websockets_pass_both_ways_with_the_subprotocol(live: Live) -> None:
    async with connect(
        f"ws://{live.host}/hmr?token=abc",
        host="127.0.0.1",
        port=live.gateway_port,
        origin=None,
        subprotocols=[Subprotocol("vite-hmr")],
        proxy=None,
    ) as ws:
        assert ws.subprotocol == "vite-hmr"
        first = await asyncio.wait_for(ws.recv(), 5)
        assert f'"host":"localhost:{APP_PORT}"' in str(first).replace(" ", "")
        await ws.send("ping")
        assert await asyncio.wait_for(ws.recv(), 5) == "echo:ping"
        await ws.send(b"\x00\x01")
        assert await asyncio.wait_for(ws.recv(), 5) == b"echo:\x00\x01"


async def test_websocket_origin_is_rewritten(live: Live) -> None:
    async with connect(
        f"ws://{live.host}/hmr",
        host="127.0.0.1",
        port=live.gateway_port,
        origin=Origin(f"http://{live.host}"),
        proxy=None,
    ) as ws:
        first = str(await asyncio.wait_for(ws.recv(), 5)).replace(" ", "")
    assert f'"origin":"http://localhost:{APP_PORT}"' in first


async def test_another_sites_page_is_not_passed_off_as_the_apps_own(live: Live) -> None:
    async with connect(
        f"ws://{live.host}/hmr",
        host="127.0.0.1",
        port=live.gateway_port,
        origin=Origin("https://evil.example"),
        proxy=None,
    ) as ws:
        assert json.loads(await ws.recv())["origin"] == "https://evil.example", "the app decides, knowing who asks"


@pytest.mark.parametrize("target", ["@127.0.0.1/hmr", "http://127.0.0.1/hmr"])
async def test_a_websocket_target_must_be_a_path(live: Live, target: str) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", live.gateway_port)
    writer.write(
        f"GET {target} HTTP/1.1\r\nhost: {live.host}\r\nupgrade: websocket\r\nconnection: Upgrade\r\n"
        "sec-websocket-version: 13\r\nsec-websocket-key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
    )
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(1000), 10)
    writer.close()
    assert b" 101 " not in answer.split(b"\r\n")[0]


async def test_a_websocket_to_no_live_app_is_refused(live: Live) -> None:
    from websockets.exceptions import InvalidStatus

    with pytest.raises(InvalidStatus):
        async with connect("ws://example.com/hmr", host="127.0.0.1", port=live.gateway_port, proxy=None):
            pass


# ------------------------------------------------------------------------------------------------ the host


def test_parse_live_host() -> None:
    assert parse_live_host(f"{TOKEN}.live.localhost:8781", "live.localhost") == TOKEN
    assert parse_live_host(f"{TOKEN.upper()}.LIVE.example.com", "live.example.com") == TOKEN
    assert parse_live_host(f"{TOKEN}.live.example.com.evil.com", "live.example.com") is None
    assert parse_live_host("live.localhost", "live.localhost") is None
    assert parse_live_host(None, "live.localhost") is None
    assert parse_live_host("[::1]:8781", "live.localhost") is None


# ------------------------------------------------------------------------------------------------ one visitor each


async def _remember(request: Request) -> Response:
    answer = JSONResponse({"cookie": request.headers.get("cookie"), "headers": sorted(request.headers.keys())})
    if request.url.path == "/login":
        answer.set_cookie("sid", "the-session-of-visitor-a", httponly=True)
    return answer


async def test_no_visitor_ever_gets_the_session_of_another(live: Live) -> None:
    """The gateway once reached the apps with an HTTP client, which remembers cookies: whoever opened a link after its
    owner had signed in was the owner, and the session went to every other app at the same address too."""
    app = Starlette(routes=[Route("/{path:path}", _remember)])
    async with serve(app) as port:
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": f"http://127.0.0.1:{port}"}))
        async with live.client() as a:
            assert (await a.get("/login")).cookies.get("sid") == "the-session-of-visitor-a"
        async with live.client() as b:
            assert (await b.get("/")).json()["cookie"] is None
        async with live.client() as c:
            assert (await c.get("/", headers={"cookie": "sid=own"})).json()["cookie"] == "sid=own"


async def test_the_app_gets_the_headers_the_visitor_sent_and_no_others(live: Live) -> None:
    """A client library adds its own: an app that is told "gzip" by it compresses for a visitor who cannot read that."""
    app = Starlette(routes=[Route("/{path:path}", _remember)])
    async with serve(app) as port:
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": f"http://127.0.0.1:{port}"}))
        reader, writer = await asyncio.open_connection("127.0.0.1", live.gateway_port)
        writer.write(f"GET / HTTP/1.1\r\nHost: {live.host}\r\nConnection: close\r\n\r\n".encode())
        answer = (await asyncio.wait_for(reader.read(), 10)).decode()
        writer.close()
    names = json.loads(answer.split("\r\n\r\n")[1])["headers"]
    assert [n for n in names if not n.startswith("x-forwarded-")] == ["host"]


@contextlib.asynccontextmanager
async def _saying(answer: bytes) -> AsyncGenerator[int]:
    async def reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(answer)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(reply, "127.0.0.1", 0)
    async with server:
        yield int(server.sockets[0].getsockname()[1])


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\nConnection: upgrade\r\n\r\nhello",
        b"HTTP/1.1 999 Odd\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 000 Odd\r\nContent-Length: 0\r\n\r\n",
        b"not http at all",
        b"",
    ],
)
async def test_an_app_that_does_not_answer_properly_gets_the_page_that_says_so(live: Live, answer: bytes) -> None:
    async with _saying(answer) as port:
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": f"http://127.0.0.1:{port}"}))
        async with live.client() as visitor:
            got = await visitor.get("/")
        assert (got.status_code, "not answering" in got.text) == (502, True)
        with pytest.raises((InvalidHandshake, ConnectionClosed)):
            async with connect(f"ws://{live.host}/hmr", host="127.0.0.1", port=live.gateway_port):
                pass


async def test_a_cookie_with_an_emoji_does_not_keep_a_visitor_from_the_websocket(live: Live) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", live.gateway_port)
    writer.write(
        (
            f"GET /hmr HTTP/1.1\r\nHost: {live.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\n"
            "Cookie: a=1; mood=\U0001f389; b=caf\u00e9\r\n\r\n"
        ).encode()
    )
    answer = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
    writer.close()
    assert answer.startswith(b"HTTP/1.1 101")


def test_what_a_websocket_header_can_carry() -> None:
    sent = "a=1; mood=\U0001f389; b=caf\u00e9".encode().decode("latin-1")
    assert _for_websockets("cookie", sent) == "a=1; b=caf\u00e9"
    assert _for_websockets("x-name", "\U0001f389".encode().decode("latin-1")) is None
    assert _for_websockets("x-name", "plain") == "plain"


FLOODS = {"pings": b"\x89\x00", "pongs": b"\x8a\x00", "empty texts": b"\x81\x00", "empty pieces": b"\x00\x00"}


@pytest.mark.parametrize("kind", FLOODS)
async def test_an_app_that_floods_its_websocket_holds_up_no_other_link(live: Live, kind: str) -> None:
    async def flooding(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            key = next(x.split(": ")[1] for x in head.split("\r\n") if x.lower().startswith("sec-websocket-key"))
            writer.write(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n".encode()
            )
            writer.write(b"\x01\x01x" if kind == "empty pieces" else b"")
            while True:
                writer.write(FLOODS[kind] * 50_000)
                await writer.drain()
        writer.close()

    server = await asyncio.start_server(flooding, "127.0.0.1", 0)
    async with server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": url}))
        async with connect(f"ws://{live.host}/", host="127.0.0.1", port=live.gateway_port) as ws:
            began = asyncio.get_running_loop().time()
            async with live.client("healthz.invalid") as other:
                assert (await other.get("/healthz")).status_code == 200
            assert asyncio.get_running_loop().time() - began < 1.0
            with contextlib.suppress(ConnectionClosed):
                async with asyncio.timeout(10):
                    async for _ in ws:
                        pass
            assert ws.close_code is not None  # ended by the gateway, not by the clock


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nhalf a script",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n64\r\nhalf a script",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nd\r\nhalf a script\r\nnot a size\r\n",
    ],
)
async def test_an_answer_that_breaks_off_is_never_shown_as_complete(live: Live, answer: bytes) -> None:
    """The visitor's browser must see that the rest is missing, at once: it waited for it without end, or took half a
    script for all of it."""
    async with _saying(answer) as port:
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": f"http://127.0.0.1:{port}"}))
        async with live.client() as visitor:
            with pytest.raises(httpx.RemoteProtocolError):
                await asyncio.wait_for(visitor.get("/"), 3)


async def test_nothing_is_written_to_a_visitor_who_has_left(live: Live, caplog: pytest.LogCaptureFixture) -> None:
    """An app may have thousands of messages waiting when its visitor leaves: each was still written to the dead
    connection, with a line in the log for each, and nobody else had a turn meanwhile."""
    visitor: list[asyncio.StreamWriter] = []

    async def talkative(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            key = next(x.split(": ")[1] for x in head.split("\r\n") if x.lower().startswith("sec-websocket-key"))
            writer.write(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n".encode()
            )
            await asyncio.sleep(0.2)
            visitor[0].transport.abort()
            for _ in range(20):
                writer.write(b"\x81\x01x" * 400)
                await writer.drain()
                await asyncio.sleep(0)
            await reader.read()
        writer.close()

    server = await asyncio.start_server(talkative, "127.0.0.1", 0)
    async with server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": url}))
        reader, writer = await asyncio.open_connection("127.0.0.1", live.gateway_port)
        visitor.append(writer)
        writer.write(
            f"GET / HTTP/1.1\r\nHost: {live.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
        )
        await reader.readuntil(b"\r\n\r\n")
        await asyncio.sleep(1.0)
    assert [r.message for r in caplog.records if "socket.send" in r.getMessage()] == []


async def test_a_message_in_chunks_never_carries_a_length_as_well(live: Live) -> None:
    """Two servers that believe different ones of the two read different messages (request smuggling)."""
    answer = b"HTTP/1.1 200 OK\r\nContent-Length: 99999\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
    async with _saying(answer) as port:
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": f"http://127.0.0.1:{port}"}))
        async with live.client() as visitor:
            got = await asyncio.wait_for(visitor.get("/"), 3)
    assert (got.status_code, got.text, "content-length" in got.headers) == (200, "hello", False)


async def test_a_request_in_chunks_reaches_the_app_without_a_length(live: Live) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", live.gateway_port)
    writer.write(
        f"POST /echo HTTP/1.1\r\nHost: {live.host}\r\nContent-Length: 3\r\nTransfer-Encoding: chunked\r\n"
        "Connection: close\r\n\r\n5\r\nhello\r\n0\r\n\r\n".encode()
    )
    answer = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    seen = json.loads(answer.split(b"\r\n\r\n", 1)[1].split(b"\r\n")[0 if answer.count(b"content-length") else 1])
    assert seen["body"] == "hello"
    assert "content-length" not in [name for name, _ in seen["headers"]]


async def test_visitors_cannot_choose_whose_memory_they_use(live: Live) -> None:
    """The group was the ``Host`` header, whose port may be any: one app's visitors were many groups, and another app's
    were the largest."""
    writers: list[asyncio.StreamWriter] = []
    for port in range(3):
        reader, writer = await asyncio.open_connection("127.0.0.1", live.gateway_port)
        writer.write(
            f"GET /hmr HTTP/1.1\r\nHost: {live.host.partition(':')[0]}:{1000 + port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
        )
        assert b" 101 " in await reader.readuntil(b"\r\n\r\n")
        writers.append(writer)
    groups = [holder.group for holder in LEDGER._held]  # pyright: ignore[reportPrivateUsage]
    assert groups.count(TOKEN) == 6, "both sides of each"
    assert set(groups) <= {TOKEN, "address 127.0.0.1"}, "the app in this process has no gateway to say whose it is"
    for writer in writers:
        writer.close()


async def test_an_app_cannot_make_the_gateway_hold_its_messages_without_end(
    live: Live, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Large messages for visitors who do not read: each connection kept up to 16 of them, of up to 16 MB."""
    monkeypatch.setattr(LEDGER, "limit", 4 << 20)
    sent = [0]

    async def hoarding(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            key = next(x.split(": ")[1] for x in head.split("\r\n") if x.lower().startswith("sec-websocket-key"))
            writer.write(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n".encode()
            )
            for _ in range(40):
                writer.write(b"\x82\x7f" + (1 << 20).to_bytes(8, "big") + bytes(1 << 20))
                await writer.drain()
                sent[0] += 1
        writer.close()

    async def visitor(host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection("127.0.0.1", live.gateway_port)
        writer.write(
            f"GET /hmr HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
        )
        await reader.readuntil(b"\r\n\r\n")
        return reader, writer

    server = await asyncio.start_server(hoarding, "127.0.0.1", 0, limit=1 << 20)
    async with server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        await live.change(app=(await live.state()).app.model_copy(update={"upstream_url": url}))
        visitors = [await visitor(live.host) for _ in range(6)]
        for _, writer in visitors:
            cast(asyncio.Transport, writer.transport).pause_reading()
        await asyncio.sleep(1.5)
        assert LEDGER.total <= 4 << 20
        assert sent[0] < 60  # of 240
        for _, writer in visitors:
            writer.close()
        await asyncio.sleep(0.3)
    assert LEDGER.total == 0

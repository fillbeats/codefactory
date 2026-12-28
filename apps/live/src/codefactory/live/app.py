"""``create_app(settings, store)``: the live gateway, an ASGI app (contracts 1.9.0).

Every request's ``Host`` is ``<token>.<live domain>[:port]``; the live domain is the host part of
``Settings.live_url_template`` after ``{token}.``. The token finds the task (``TaskStore.get_task_by_live_token``),
and the request goes to ``LiveState.app.upstream_url``, the sandbox's live port as the worker's host reaches it.

- The app sees itself served at ``localhost:<its port>``: ``Host``, ``Origin`` and ``Referer`` are rewritten,
  because dev servers (Vite, Next) refuse hosts and origins they do not know. An absolute redirect back to
  ``localhost:<port>`` is rewritten to the public link.
- Bodies stream both ways, untouched (compressed responses pass through as they are, server-sent events work).
- WebSockets are proxied too, so a dev server's live reload works through the link.
- Using an app keeps it alive: ``expires_at`` moves to ``now + live_idle_s`` (never past ``ends_at``), written at most
  once a minute per app.
- A host without a live app gets a 404 page, a stopped or expired app a 410 page, an app that does not answer a 502
  page. None of them says anything about the sandbox or where it runs.
- The app is code an agent wrote, and it may be hostile. It gets a share of the gateway (``REQUESTS_PER_APP``,
  ``WEBSOCKETS_PER_APP``, ``WS_MESSAGE_MAX``), so one that hangs or floods hurts only its own link, and what a visitor
  opened ends when the visitor leaves.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from starlette.requests import ClientDisconnect, Request
from starlette.types import Message, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI
from websockets.typing import Origin, Subprotocol

from codefactory.contracts import LIVE_TOKEN_PATTERN, LiveState, TaskRecord
from codefactory.core import Clock, Settings, SystemClock, get_logger, user_settings
from codefactory.store import TaskStore

_log = get_logger("codefactory.live")

# Using an app writes its new expiry at most this often (seconds, per app).
TOUCH_EVERY_S: Final = 60.0

# One app's share. A page may ask for hundreds of modules at once (Vite), so more than REQUESTS_PER_APP wait for their
# turn; only past WAITING_PER_APP more are they refused.
REQUESTS_PER_APP = 100
WAITING_PER_APP = 400
WEBSOCKETS_PER_APP = 100
# The largest WebSocket message from an app: the gateway holds it whole (uvicorn has the same limit for visitors).
WS_MESSAGE_MAX = 16 << 20

_TOKEN = re.compile(LIVE_TOKEN_PATTERN)
# RFC 9110 §7.6.1, plus the proxy headers: never forwarded in either direction.
_HOP_BY_HOP: Final = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
# Set by the gateway itself, never taken from the client.
_REPLACED: Final = frozenset({"host", "forwarded", "x-real-ip"})


def _names_the_visit(name: str) -> bool:
    """Headers by which a proxy tells an app who asks and under which address. An app believes them, so the gateway
    writes its own and passes on none a visitor sent, in either spelling (many apps read ``_`` as ``-``)."""
    low = name.lower().replace("_", "-")
    return low in _REPLACED or low.startswith("x-forwarded-")


_LOOPBACK_URL = re.compile(r"^https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::(\d+))?(/[^\s]*)?$", re.I)
# A cookie's Domain attribute (never its name and value, which come first): with it an app could set cookies for every
# other live app, and for Superfill when both are below one domain. Without it a cookie stays with the app's own host.
_COOKIE_DOMAIN = re.compile(r"(?<=[^;])\s*;\s*domain\s*=[^;]*", re.I)
_TIMEOUT = httpx.Timeout(connect=5.0, read=None, write=None, pool=5.0)
# No common ceiling: with one, an app that never answers would use up every other app's connections. See _Share.
_LIMITS = httpx.Limits(max_connections=None, max_keepalive_connections=100)


# ------------------------------------------------------------------------------------------------------- the host


def live_domain(template: str) -> str:
    """``http://{token}.live.localhost:8781/`` → ``live.localhost``."""
    host = urlsplit(template.replace("{token}", "token")).hostname or ""
    return host.split(".", 1)[1].lower() if "." in host else ""


def parse_live_host(host: str | None, domain: str) -> str | None:
    """The token in ``<token>.<domain>[:port]`` (any case), or None when the host is not a live app's."""
    if not host or not domain:
        return None
    name = host.strip().lower()
    if name.startswith("["):  # an IPv6 literal is never a live host
        return None
    name, colon, port = name.partition(":")
    if colon and not (port.isascii() and port.isdigit()):  # it goes into the redirects the gateway writes
        return None
    token, _, rest = name.partition(".")
    if rest != domain or not _TOKEN.fullmatch(token):
        return None
    return token


# ------------------------------------------------------------------------------------------------------- pages


def _page(title: str, text: str) -> bytes:
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<meta name=robots content=noindex><title>{title}</title>"
        "<style>body{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:15vh auto;padding:0 1.5rem;"
        "color:#222}h1{font-size:1.25rem}</style></head>"
        f"<body><h1>{title}</h1><p>{text}</p></body></html>"
    ).encode()


NOT_FOUND = _page("No live app here", "This link does not lead to a live app.")
STOPPED = _page(
    "This live app has stopped",
    "This live app has stopped. Ask Code Factory in Superfill to run the task again to get a new one.",
)
BAD_REQUEST = _page("This request cannot be read", "The address of this request is not a page of the app.")
BUSY = _page("This app is busy", "Too many requests are waiting for this app. Try again in a moment.")
UNAVAILABLE = _page("Not available right now", "This link cannot be opened right now. Try again in a moment.")
NOT_ANSWERING = _page(
    "The app is not answering", "The app is not answering right now (it may be restarting). Try again in a moment."
)


async def _send_page(send: Send, status: int, body: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                (b"x-robots-tag", b"noindex"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


# ------------------------------------------------------------------------------------------------------- headers


def _text(headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[str, str]]:
    """Header bytes as text that turns back into the same bytes: apps and browsers send more than ASCII."""
    return [(name.decode("latin-1"), value.decode("latin-1")) for name, value in headers]


def _dropped(headers: Iterable[tuple[str, str]]) -> set[str]:
    """Hop-by-hop headers, including any the ``Connection`` header names."""
    names = set(_HOP_BY_HOP)
    for name, value in headers:
        if name.lower() == "connection":
            names.update(part.strip().lower() for part in value.split(",") if part.strip())
    return names


@dataclass(frozen=True)
class _Target:
    """Where one request goes, and how the app is told it is served."""

    record: TaskRecord
    live: LiveState
    public_origin: str  # e.g. https://<token>.live.example.com
    scheme: str  # the public scheme (from the template: TLS ends before the gateway)

    @property
    def local_origin(self) -> str:
        return f"http://localhost:{self.live.app.port}"

    @property
    def local_host(self) -> str:
        return f"localhost:{self.live.app.port}"


def upstream_headers(headers: list[tuple[str, str]], target: _Target, *, client: str | None) -> list[tuple[str, str]]:
    """The request headers the app gets: hop-by-hop dropped, served at ``localhost:<port>``, forwarded-for added."""
    dropped = _dropped(headers)
    out: list[tuple[str, str]] = [("host", target.local_host)]
    public_host = target.public_origin.split("://", 1)[1]
    for name, value in headers:
        low = name.lower()
        if low in dropped or _names_the_visit(low):
            continue
        if low == "origin":
            value = target.local_origin if value.rstrip("/") == target.public_origin else value
        elif low == "referer" and value.startswith(target.public_origin):
            value = target.local_origin + value[len(target.public_origin) :]
        out.append((low, value))
    forwarded_for = [v for n, v in headers if n.lower() == "x-forwarded-for"]
    chain = ", ".join([*forwarded_for, client] if client else forwarded_for)
    out += [("x-forwarded-proto", target.scheme), ("x-forwarded-host", public_host)]
    if chain:
        out.append(("x-forwarded-for", chain))
    return out


def _path(scope: Scope) -> str | None:
    """The request's path as it was sent, or None when its target is anything else than a path."""
    raw = scope.get("raw_path") or str(scope.get("path") or "").encode()
    path = raw.decode("latin-1") if isinstance(raw, bytes) else str(raw)
    return path if path.startswith("/") else None


def upstream_url(base: str, scope: Scope) -> httpx.URL | None:
    """The app's address with the request's path and query, or None for a request that is not for a path. HTTP lets a
    client send anything as the target: appended to the address, ``@169.254.169.254/`` turned the app's address into a
    user name and went to that host instead. The path is set on its own, and the host checked to be the app's."""
    path = _path(scope)
    if path is None:
        return None
    query: bytes = scope.get("query_string") or b""
    app = httpx.URL(base)
    try:
        url = app.copy_with(raw_path=path.encode("latin-1") + (b"?" + query if query else b""))
    except (httpx.InvalidURL, ValueError):
        return None
    return url if (url.scheme, url.host, url.port, url.userinfo) == (app.scheme, app.host, app.port, b"") else None


def rewrite_location(value: str, target: _Target) -> str:
    """An absolute redirect to the app's own ``localhost:<port>`` (or no port) points at the public link instead."""
    found = _LOOPBACK_URL.match(value.strip())
    if not found:
        return value
    port = found.group(1)
    if port is not None and int(port) != target.live.app.port:
        return value
    return target.public_origin + (found.group(2) or "/")


def downstream_headers(headers: Iterable[tuple[str, str]], target: _Target) -> list[tuple[bytes, bytes]]:
    """The response headers the browser gets: hop-by-hop dropped, redirects rewritten, never indexed."""
    pairs = list(headers)
    dropped = _dropped(pairs)
    out: list[tuple[bytes, bytes]] = []
    for name, value in pairs:
        low = name.lower()
        if low in dropped or low == "x-robots-tag":
            continue
        if low == "location":
            value = rewrite_location(value, target)
        elif low == "set-cookie":
            value = _COOKIE_DOMAIN.sub("", value)
        out.append((low.encode("latin-1"), value.encode("latin-1")))
    out.append((b"x-robots-tag", b"noindex"))
    return out


# ------------------------------------------------------------------------------------------------------- the gateway


@dataclass
class _Share:
    """What one app uses of the gateway now."""

    turns: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(REQUESTS_PER_APP))
    requests: int = 0  # answered now, or waiting for their turn
    websockets: int = 0


class LiveGateway:
    """The ASGI app. ``transport`` replaces the network for HTTP in tests; the caller owns ``store``."""

    def __init__(
        self,
        settings: Settings,
        store: TaskStore,
        *,
        clock: Clock | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._clock: Clock = clock or SystemClock()
        self._domain = live_domain(settings.live_url_template)
        self._scheme = urlsplit(settings.live_url_template).scheme or "http"
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._touched: dict[str, float] = {}
        self._shares: dict[str, _Share] = {}
        self._touch_lock = asyncio.Lock()

    # ----------------------------------------------------------------------------------------------- ASGI

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self._lifespan(receive, send)
        elif kind == "http":
            await self._http(Request(scope, receive), send)
        elif kind == "websocket":
            await self._websocket(WebSocket(scope, receive, send))

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await self.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            # trust_env=False: a proxy in the gateway's environment must never sit between it and a sandbox.
            self._client = httpx.AsyncClient(
                transport=self._transport, timeout=_TIMEOUT, limits=_LIMITS, follow_redirects=False, trust_env=False
            )
        return self._client

    # ----------------------------------------------------------------------------------------------- lookup

    async def _target(self, host: str | None) -> tuple[_Target | None, int]:
        """The live app for this host, or the status to answer with (404 no such app, 410 stopped)."""
        token = parse_live_host(host, self._domain)
        if token is None:
            return None, 404
        record = await self._store.get_task_by_live_token(token)
        live = record.live if record is not None else None
        if record is None or live is None or live.token != token:
            return None, 404
        if not live.active(self._clock.now()):
            return None, 410
        public = f"{self._scheme}://{(host or '').strip().lower()}"
        await self._touch(record, live)
        return _Target(record=record, live=live, public_origin=public, scheme=self._scheme), 200

    async def _touch(self, record: TaskRecord, live: LiveState) -> None:
        """Being used keeps the app alive: a later ``expires_at``, written at most once a minute per app."""
        now_mono = self._clock.monotonic()
        last = self._touched.get(live.token)
        if last is not None and now_mono - last < TOUCH_EVERY_S:
            return
        async with self._touch_lock:
            last = self._touched.get(live.token)
            if last is not None and now_mono - last < TOUCH_EVERY_S:
                return
            self._touched[live.token] = now_mono
            now = self._clock.now()
            idle_s = float(self._settings.live_idle_s)
            try:  # the owner's own idle time (D-38), when they chose one
                stored, _ = await self._store.get_user_settings(record.owner)
                _, idle_s = user_settings.live_choice(stored, default_idle_s=idle_s)
            except Exception as error:
                _log.warning("live.user_settings_not_read", error=type(error).__name__)
            expires = min(now + timedelta(seconds=idle_s), live.ends_at)
            if expires <= live.expires_at:
                return
            try:
                # Read again just before writing: the worker may have stopped it meanwhile; never undo that.
                fresh = await self._store.get_task_by_live_token(live.token)
                current = fresh.live if fresh is not None else None
                if current is None or current.stopped_at is not None or expires <= current.expires_at:
                    return
                await self._store.set_live(record.id, current.model_copy(update={"expires_at": expires}))
            except Exception as error:  # an expiry that could not be moved must never break the page
                _log.warning("live.touch_failed", error=type(error).__name__)

    # ----------------------------------------------------------------------------------------------- shares

    def _share(self, token: str) -> _Share:
        return self._shares.setdefault(token, _Share())

    def _returned(self, token: str) -> None:
        share = self._shares.get(token)
        if share is not None and share.requests == 0 and share.websockets == 0:
            del self._shares[token]

    @contextlib.asynccontextmanager
    async def _turn(self, token: str) -> AsyncGenerator[bool]:
        """One of the app's request slots, once there is one; False when too many wait already."""
        share = self._share(token)
        if share.requests >= REQUESTS_PER_APP + WAITING_PER_APP:
            yield False
            return
        share.requests += 1
        try:
            async with share.turns:
                yield True
        finally:
            share.requests -= 1
            self._returned(token)

    # ----------------------------------------------------------------------------------------------- HTTP

    async def _http(self, request: Request, send: Send) -> None:
        host = request.headers.get("host")
        try:
            target, status = await self._target(host)
        except Exception as error:  # the database is away
            _log.warning("live.lookup_failed", error=type(error).__name__)
            await _send_page(send, 503, UNAVAILABLE)
            return
        if target is None:
            if status == 404 and request.url.path == "/healthz" and parse_live_host(host, self._domain) is None:
                body = b"ok"
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"text/plain"), (b"content-length", b"2")],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            await _send_page(send, status, STOPPED if status == 410 else NOT_FOUND)
            return
        url = upstream_url(target.live.app.upstream_url, request.scope)
        if url is None:
            _log.warning("live.bad_target", task_id=target.record.id)
            await _send_page(send, 400, BAD_REQUEST)
            return
        body_read = asyncio.Event()  # until then the messages are the body's
        relay = asyncio.create_task(self._relay(request, send, target, url, body_read))
        gone = asyncio.create_task(_visitor_gone(request, body_read))
        try:
            await asyncio.wait({relay, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not relay.done():  # the visitor left, or the answer was just complete
                await asyncio.wait({relay}, timeout=0.5)
        finally:
            for task in (relay, gone):
                task.cancel()
            results = await asyncio.gather(relay, gone, return_exceptions=True)
        for error in results:
            if isinstance(error, Exception) and not isinstance(error, ClientDisconnect):
                raise error

    async def _relay(
        self, request: Request, send: Send, target: _Target, url: httpx.URL, body_read: asyncio.Event
    ) -> None:
        """The request to the app and its answer to the visitor."""
        has_body = request.method not in ("GET", "HEAD", "OPTIONS") or "content-length" in request.headers
        if not has_body:
            body_read.set()

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in request.stream():
                    yield chunk
            finally:
                body_read.set()

        client = request.client.host if request.client else None
        headers = upstream_headers(_text(request.headers.raw), target, client=client)
        async with self._turn(target.live.token) as mine:
            if not mine:
                _log.warning("live.too_many_requests", task_id=target.record.id)
                await _send_page(send, 503, BUSY)
                return
            upstream_request = self.client.build_request(
                request.method,
                url,
                headers=[(name.encode("latin-1"), value.encode("latin-1")) for name, value in headers],
                content=body() if has_body else None,
            )
            try:
                response = await self.client.send(upstream_request, stream=True)
            except httpx.HTTPError as error:
                _log.info("live.upstream_unreachable", task_id=target.record.id, error=type(error).__name__)
                await _send_page(send, 502, NOT_ANSWERING)
                return
            try:
                await send(
                    {
                        "type": "http.response.start",
                        "status": response.status_code,
                        "headers": downstream_headers(_text(response.headers.raw), target),
                    }
                )
                if request.method != "HEAD":
                    async for chunk in response.aiter_raw():
                        if chunk:
                            await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            except httpx.HTTPError as error:  # the app went away mid-response: end it; the browser sees a cut body
                _log.info("live.upstream_broke", task_id=target.record.id, error=type(error).__name__)
                with contextlib.suppress(Exception):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
            finally:
                await response.aclose()

    # ----------------------------------------------------------------------------------------------- WebSocket

    async def _websocket(self, ws: WebSocket) -> None:
        try:
            target, _status = await self._target(ws.headers.get("host"))
        except Exception as error:  # the database is away
            _log.warning("live.lookup_failed", error=type(error).__name__)
            await ws.close(code=1011)
            return
        if target is None:
            await ws.close(code=1008)
            return
        share = self._share(target.live.token)
        if share.websockets >= WEBSOCKETS_PER_APP:
            _log.warning("live.too_many_websockets", task_id=target.record.id)
            await ws.close(code=1013)
            return
        share.websockets += 1
        try:
            await self._relay_websocket(ws, target)
        finally:
            share.websockets -= 1
            self._returned(target.live.token)

    async def _relay_websocket(self, ws: WebSocket, target: _Target) -> None:
        upstream = urlsplit(target.live.app.upstream_url)
        path = _path(ws.scope)
        if path is None:
            _log.warning("live.bad_target", task_id=target.record.id)
            await ws.close(code=1008)
            return
        query = bytes(ws.scope.get("query_string") or b"").decode("latin-1")
        # The URI names localhost:<app port> (the Host the app expects); the TCP connection goes to the upstream.
        uri = f"ws://{target.local_host}{path}{'?' + query if query else ''}"
        requested: list[str] = list(ws.scope.get("subprotocols") or [])
        extra = [
            (name, _utf8(value))
            for name, value in upstream_headers(
                list(ws.headers.items()), target, client=ws.client.host if ws.client else None
            )
            if name not in ("host", "origin") and not name.startswith("sec-websocket-")
        ]
        # The app's own page is at the public link, which the app knows as localhost. Another site's page keeps its
        # name: dev servers and frameworks refuse a foreign origin, and must see that it is one.
        origin = ws.headers.get("origin")
        if origin is not None and origin.rstrip("/").lower() == target.public_origin:
            origin = target.local_origin
        try:
            conn = await connect(
                uri,
                host=upstream.hostname,
                port=upstream.port,
                origin=Origin(origin) if origin else None,
                subprotocols=[Subprotocol(p) for p in requested] or None,
                additional_headers=extra,
                open_timeout=10,
                max_size=WS_MESSAGE_MAX,
                compression=None,
                proxy=None,
            )
        # ValueError: an app that answers with a redirect to another server, which is not followed.
        except (OSError, InvalidHandshake, InvalidURI, TimeoutError, ValueError) as error:
            _log.info("live.ws_upstream_unreachable", task_id=target.record.id, error=type(error).__name__)
            await ws.close(code=1011)
            return
        try:
            await ws.accept(subprotocol=conn.subprotocol)
            await _pump(ws, conn)
        finally:
            await conn.close()


async def _visitor_gone(request: Request, body_read: asyncio.Event) -> None:
    """Returns when the visitor's connection has ended (or the answer is complete)."""
    await body_read.wait()
    while (await request.receive())["type"] != "http.disconnect":
        pass


def _utf8(value: str) -> str:
    """For websockets, which writes headers as UTF-8: the text whose UTF-8 is what the visitor sent."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except UnicodeDecodeError:
        return value


async def _pump(ws: WebSocket, conn: ClientConnection) -> None:
    """Messages both ways until either side closes; then the other side is closed too."""
    close: list[tuple[int, str]] = []

    async def from_browser() -> None:
        while True:
            message: Message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                close.append((int(message.get("code", 1000)), ""))
                return
            text: Any = message.get("text")
            data: Any = message.get("bytes")
            if text is not None:
                await conn.send(str(text))
            elif data is not None:
                await conn.send(bytes(data))

    async def from_app() -> None:
        try:
            async for message in conn:
                if isinstance(message, str):
                    await ws.send_text(message)
                else:
                    await ws.send_bytes(message)
        except ConnectionClosed:
            pass
        sent = conn.protocol.close_sent  # why the gateway itself ended it: a message over WS_MESSAGE_MAX
        code = 1009 if sent is not None and sent.code == 1009 else conn.close_code or 1000
        close.append((code if code not in (1005, 1006) else 1000, conn.close_reason or ""))

    tasks = [asyncio.create_task(from_browser()), asyncio.create_task(from_app())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in done:
            error = task.exception()
            if error is not None and not isinstance(error, WebSocketDisconnect | ConnectionClosed):
                _log.info("live.ws_pump_failed", error=type(error).__name__)
    finally:
        code, reason = close[0] if close else (1000, "")
        with contextlib.suppress(Exception):
            await ws.close(code=code, reason=reason)


def create_app(
    settings: Settings,
    store: TaskStore,
    *,
    clock: Clock | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LiveGateway:
    """The live gateway for ``settings.live_url_template``. The caller owns ``store`` (never closed here)."""
    return LiveGateway(settings, store, clock=clock, transport=transport)

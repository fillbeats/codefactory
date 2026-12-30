"""An HTTP server nobody can fill up with connections that ask for nothing.

uvicorn keeps a connection for as long as the other side likes, unless it has answered a request on it. Somebody who
opens connections and sends half a request, or nothing, or a body one byte a minute, keeps them all: with the usual
limit of 1,024 open files, 1,000 such connections ended the API for everybody until they went away. No request ever
reached our code, so no limit there could help. And a sandbox can open them to its worker's model proxy, with nothing
in between.

``limited_http()`` gives uvicorn a protocol that ends such connections in time, and that makes room for a new one by
ending the one that has asked for nothing the longest. A connection with a request being answered is never ended for
another one: when all are busy, the new one gets a 503.

    uvicorn.Config(app, http=limited_http(), ...)

Import this module only where uvicorn is installed; nothing in core needs it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import resource
import time
from collections.abc import Sequence
from functools import partial
from typing import Any, ClassVar, cast

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

from codefactory.core.logging import get_logger

log = get_logger(__name__)

HEADERS_S = 20.0
"""For a request's first line and headers, from the moment the connection could send them."""
BODY_S = 30.0
"""For a request's body, and one second more for every ``BODY_RATE`` bytes that came."""
BODY_RATE = 512
STALLED_S = 120.0
"""How long the other side may leave what it was sent unread."""
LOOK_S = 5.0
"""How often each connection is looked at: the limits above are exact to this."""
CONNECTIONS_MAX = 10_000
OPEN_FILES_MAX = 65_536
NOTE_EVERY_S = 10.0

_FULL = (
    b"HTTP/1.1 503 Service Unavailable\r\ncontent-type: text/plain; charset=utf-8\r\ncontent-length: 19\r\n"
    b"retry-after: 10\r\nconnection: close\r\n\r\nService Unavailable"
)


def open_files() -> int:
    """Raises this process's limit on open files as far as it may, and returns it. The low limit most systems start a
    process with is there for old programs that cannot handle more (``man systemd.exec``)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = OPEN_FILES_MAX if hard == resource.RLIM_INFINITY else min(hard, OPEN_FILES_MAX)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        with contextlib.suppress(ValueError, OSError):  # macOS has a lower limit that it does not tell
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    return OPEN_FILES_MAX if soft == resource.RLIM_INFINITY else soft


class Places:
    """The connections of one server that speak HTTP: how many each address has, and which ask for nothing (a dict
    keeps its order: the one that has waited longest is first)."""

    def __init__(self, most: int, each: int | None) -> None:
        self.most = most
        self.each = each
        self.waiting: dict[LimitedHTTP, None] = {}
        self.of: dict[str, dict[LimitedHTTP, None]] = {}
        self._ended: dict[str, int] = {}
        self._noted = 0.0

    def enter(self, one: LimitedHTTP) -> None:
        self.waiting[one] = None
        self.of.setdefault(one.address, {})[one] = None

    def leave(self, one: LimitedHTTP) -> None:
        self.waiting.pop(one, None)
        theirs = self.of.get(one.address)
        if theirs is not None:
            theirs.pop(one, None)
            if not theirs:
                del self.of[one.address]

    def asks(self, one: LimitedHTTP) -> None:
        self.waiting.pop(one, None)

    def waits(self, one: LimitedHTTP) -> None:
        self.waiting.pop(one, None)
        if one in self.of.get(one.address, {}):
            self.waiting[one] = None

    def room_for(self, new: LimitedHTTP, connections: int) -> bool:
        """Ends another connection when there are too many. False: all of them are busy."""
        theirs = self.of.get(new.address, {})
        if self.each is not None and len(theirs) > self.each:
            old = next((one for one in theirs if one in self.waiting and one is not new), None)
        elif connections > self.most:
            old = next((one for one in self.waiting if one is not new), None)
        else:
            return True
        if old is None:
            self.note("refused", new.address)
            return False
        old.end("made room")
        return True

    def note(self, why: str, address: str) -> None:
        """One line for all of them in ``NOTE_EVERY_S``: a flood must not fill the log as well."""
        self._ended[why] = self._ended.get(why, 0) + 1
        now = time.monotonic()
        if now - self._noted >= NOTE_EVERY_S:
            log.warning("connections_ended", last_address=address, most=self.most, **self._ended)
            self._noted, self._ended = now, {}


async def _without_tunnels(app: Any, scope: Any, receive: Any, send: Any) -> None:
    """``CONNECT`` asks for a tunnel, which none of our servers is. An application that answers it as any other request
    has said that the tunnel is open, and what it sends then is an error for the library."""
    if scope["type"] == "http" and scope["method"] == "CONNECT":
        await send({"type": "http.response.start", "status": 405, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})
        return
    await app(scope, receive, send)


class LimitedHTTP(H11Protocol):
    """uvicorn's protocol with a time for everything the other side has to do. Made by ``limited_http``."""

    places: ClassVar[Places]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.app = partial(_without_tunnels, self.app)
        self.address = ""
        self._timer: asyncio.TimerHandle | None = None
        self._waits_since = 0.0
        self._asked: object = None  # the request whose body is on its way
        self._asked_at = 0.0
        self._received = 0
        self._unread_since: float | None = None
        self._closing_since: float | None = None

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        self.address = self.client[0] if self.client else ""
        self._waits_since = self.loop.time()
        self.places.enter(self)
        if self.places.room_for(self, len(self.connections)):
            self._timer = self.loop.call_later(LOOK_S, self._look)
            return
        self.places.leave(self)
        transport.write(_FULL)
        transport.close()

    def connection_lost(self, exc: Exception | None) -> None:
        self._stop()
        self.places.leave(self)
        super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        if self.transport.is_closing():  # refused, or ended a moment ago
            return
        self._received += len(data)
        super().data_received(data)
        self._place()

    def on_response_complete(self) -> None:
        self._waits_since = self.loop.time()
        super().on_response_complete()  # and begins with the next request, if that has arrived
        self._place()

    def send_400_response(self, msg: str) -> None:
        if self.conn.our_state in (h11.IDLE, h11.SEND_RESPONSE):
            if self._busy:  # the application is still at it: its own answer would meet a connection that has ended
                self.cycle.disconnected = True
                self.cycle.message_event.set()
            try:
                super().send_400_response(msg)
            except h11.LocalProtocolError:  # HEAD: what was sent is all of the answer, a text may not follow
                self.transport.close()
        else:  # it has its answer (a 404, before all of the request was here): there is nothing more to say
            self.transport.close()

    def handle_websocket_upgrade(self, event: h11.Request) -> None:
        self.places.leave(self)  # the timer stays: it ends a WebSocket too that is closed and whose rest nobody reads
        super().handle_websocket_upgrade(event)
        websocket = cast(Any, self.transport.get_protocol())
        if websocket is self:
            return

        def connection_lost(exc: Exception | None) -> None:
            """Only the new protocol is told of the end. The timer took two minutes to notice, and kept all of the
            connection until then: 300 short ones a second were 36,000 that nobody had any more."""
            self._stop()
            del websocket.connection_lost
            websocket.connection_lost(exc)

        websocket.connection_lost = connection_lost

    def pause_writing(self) -> None:
        self._unread_since = self.loop.time()
        super().pause_writing()

    def resume_writing(self) -> None:
        self._unread_since = None
        super().resume_writing()

    def end(self, why: str) -> None:
        self._stop()
        self.places.leave(self)
        self.places.note(why, self.address)
        self.transport.abort()

    # ------------------------------------------------------------------------------------------------

    @property
    def _busy(self) -> bool:
        return self.cycle is not None and not self.cycle.response_complete  # pyright: ignore[reportUnnecessaryComparison]

    def _place(self) -> None:
        if self._busy:
            self.places.asks(self)
        else:
            self.places.waits(self)

    def _stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _look(self) -> None:
        why = self._overdue(self.loop.time())
        if why is None:
            self._timer = self.loop.call_later(LOOK_S, self._look)
        else:
            self.end(why)

    def _overdue(self, now: float) -> str | None:
        if self.transport.is_closing():
            self._closing_since = self._closing_since or now
            return "unread" if now - self._closing_since > STALLED_S else None
        if self.transport.get_protocol() is not self:  # a WebSocket now: its pings find out whether anybody is there
            return None
        if self._unread_since is not None and now - self._unread_since > STALLED_S:
            return "unread"
        if not self._busy:
            return "no request" if now - self._waits_since > HEADERS_S else None
        if self.cycle is not self._asked:
            self._asked, self._asked_at, self._received = self.cycle, now, 0
        elif self.flow.read_paused or self.conn.they_are_waiting_for_100_continue:
            self._asked_at += LOOK_S  # it is the application that has not taken what came
        elif self.cycle.more_body and now - self._asked_at > BODY_S + self._received / BODY_RATE:
            return "slow body"
        return None


class _Expected(logging.Filter):
    """Leaves out what uvicorn logs as its own error although the other side did it (a request whose body never came to
    its end: starlette's ``ClientDisconnect``), or we did on purpose."""

    def __init__(self, lines: frozenset[str]) -> None:
        super().__init__()
        self._lines = lines

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if record.exc_info else None
        return record.msg not in self._lines and type(error).__name__ != "ClientDisconnect"


def limited_http(
    *, most: int = CONNECTIONS_MAX, each: int | None = None, expected: Sequence[str] = ()
) -> type[LimitedHTTP]:
    """The protocol for one server: at most ``most`` connections, WebSockets included, and at most ``each`` HTTP
    connections of one address. Leave ``each`` out behind a proxy, where all come from one address. ``expected``:
    lines of uvicorn that are no news from this server."""
    logging.getLogger("uvicorn.error").addFilter(
        _Expected(frozenset(["Invalid UTF-8 sequence received from client.", *expected]))
    )
    # Half of the files: a visitor of the live gateway takes two, one to the app.
    room = max(open_files() // 2 - 64, 32)
    return type("LimitedHTTP", (LimitedHTTP,), {"places": Places(min(most, room), each)})

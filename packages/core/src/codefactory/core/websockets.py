"""WebSocket connections that cannot hold up everybody else's (for the machine gateway and the live gateway).

A limit on messages does not see everything a peer can send: pings, pongs and the empty pieces of a message that never
ends are no messages. uvicorn and websockets handle them at once, all that arrived together in one go, and answer
every ping whether or not the peer reads the answers. Three connections full of them kept the machine gateway from
answering anybody for 1.7 s, and it grew by 170 MB. The classes here count frames, and end the connection of a peer
that sends too many.

They also count what is held for each connection: large messages that nobody takes. Four connections of one app whose
visitors did not read made the live gateway hold 780 MB. When all connections together hold more than ``HELD_MAX``,
one is ended: the largest of the group that holds the most. A group is what one user is answerable for (their machines,
their app), and only the gateway knows it: it says so with ``belongs_to`` once it has found out. Nothing that the peer
sends decides it. With the ``Host`` header as the group, all machines were one, and one user who began 100 messages of
0.6 MB and sent no more of them had everybody else's uploads ended.

Import this module only where uvicorn and websockets are installed (the two gateways); nothing in core needs it.
"""

from __future__ import annotations

import time
from collections import Counter, deque
from collections.abc import MutableMapping
from typing import Any, Protocol, cast

from uvicorn._types import ASGIReceiveEvent, ASGISendEvent
from uvicorn.protocols.utils import ClientDisconnected
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
from websockets.asyncio.client import ClientConnection
from websockets.frames import DATA_OPCODES, Frame
from websockets.http11 import Request
from websockets.typing import Data

from codefactory.core.logging import get_logger

log = get_logger(__name__)

SLICE_BYTES = 4096
"""What is handed on in one go: at most about 700 frames, so a connection over its limit is ended soon."""
WINDOW_S = 10.0
CONTROL_FRAMES = 200
"""Pings and pongs in a window; a peer that keeps a connection open needs one or two."""


class FrameLimit:
    """Frames of one connection in the current window."""

    def __init__(self, data_frames: int) -> None:
        self._limits = (data_frames, CONTROL_FRAMES)
        self._counts = [0, 0]
        self._since = time.monotonic()
        self.exceeded = False

    def allow(self, *, control: bool, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        if moment - self._since >= WINDOW_S:
            self._since, self._counts = moment, [0, 0]
        self._counts[control] += 1
        self.exceeded = self.exceeded or self._counts[control] > self._limits[control]
        return not self.exceeded


HELD_MAX = 64 << 20
"""Bytes held for all connections of the process. In memory they take up to five times that (text is decoded, and
copied on its way), and the gateways are given 1 GB."""


class _Holder(Protocol):
    @property
    def group(self) -> str: ...

    def held_bytes(self) -> int: ...

    def end_for_memory(self, held: int) -> None: ...


class Ledger:
    """What is held for each connection now, and who has to go when it is too much."""

    def __init__(self, limit: int = HELD_MAX) -> None:
        self.limit = limit
        self.total = 0
        self._held: dict[_Holder, int] = {}

    def update(self, holder: _Holder) -> None:
        self._set(holder, holder.held_bytes())
        if self.total <= self.limit:
            return
        for each in list(self._held):  # some have got rid of theirs since they were last counted
            self._set(each, each.held_bytes())
        while self.total > self.limit:
            groups: Counter[str] = Counter()
            for each, count in self._held.items():
                groups[each.group] += count
            most = groups.most_common(1)[0][0]
            largest = max((each for each in self._held if each.group == most), key=self._held.__getitem__)
            held = self._held[largest]
            self.remove(largest)
            largest.end_for_memory(held)

    def _set(self, holder: _Holder, held: int) -> None:
        self.total += held - self._held.get(holder, 0)
        self._held[holder] = held

    def remove(self, holder: _Holder) -> None:
        self.total -= self._held.pop(holder, 0)


LEDGER = Ledger()


class _Messages:
    """The bytes of a connection's messages that arrived and were not dealt with yet."""

    def __init__(self) -> None:
        self.held = 0
        self._unfinished = 0
        self._waiting: deque[int] = deque()
        self._handed_out = 0

    def arrived(self, frame: Frame) -> None:
        self.held += len(frame.data)
        self._unfinished += len(frame.data)
        if frame.fin:
            self._waiting.append(self._unfinished)
            self._unfinished = 0

    def handed_out(self) -> None:
        self._handed_out = self._waiting.popleft() if self._waiting else 0

    def next_wanted(self) -> None:
        """Whoever asks for the next message is done with the one before."""
        self.held -= self._handed_out
        self._handed_out = 0


_BELONGS_TO = "codefactory.belongs_to"


def belongs_to(scope: MutableMapping[str, Any], group: str, *, known: bool = True) -> None:
    """The connection of this ASGI scope counts as ``group``'s from now on. ``known`` False: that is only where it comes
    from, and it may hold no more than ``held_while_unknown``. Does nothing without ``LimitedServerWebSocket``."""
    tell = scope.get("extensions", {}).get(_BELONGS_TO)
    if tell is not None:
        tell["call"](group, known)


class LimitedServerWebSocket(WebSocketsSansIOProtocol):
    """uvicorn's WebSocket (``ws=`` of its config), with a limit on frames. Subclass it to change ``data_frames``."""

    data_frames = 4_000
    held_while_unknown: int | None = None
    """The most one may hold until the gateway knows whose it is; None: no limit of its own."""
    ledger = LEDGER

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._limit = FrameLimit(self.data_frames)
        self._messages = _Messages()
        self._group: str | None = None
        self._known = False

    def handle_connect(self, event: Request) -> None:
        super().handle_connect(event)
        if self.handshake_complete:
            return  # refused
        extensions = cast(dict[str, Any], self.scope.setdefault("extensions", {}))
        extensions[_BELONGS_TO] = {"call": self._belongs_to}

    def _belongs_to(self, group: str, known: bool) -> None:
        self._group, self._known = group, known

    def data_received(self, data: bytes) -> None:
        for at in range(0, len(data), SLICE_BYTES):
            if self._limit.exceeded or self.transport.is_closing():
                return
            super().data_received(data[at : at + SLICE_BYTES])
            self._count()

    def connection_lost(self, exc: Exception | None) -> None:
        self.ledger.remove(self)
        self._limit.exceeded = True
        super().connection_lost(exc)

    @property
    def group(self) -> str:
        return self._group if self._group is not None else f"address {self.client[0] if self.client else ''}"

    def held_bytes(self) -> int:
        return len(self.conn.reader.buffer) + self._messages.held + self.transport.get_write_buffer_size()

    def end_for_memory(self, held: int) -> None:
        self._limit.exceeded = True
        log.warning("websocket_memory", client=self.client[0] if self.client else None, held=held)
        self.transport.abort()

    def _count(self) -> None:
        if self._limit.exceeded:
            return
        if not self._known and self.held_while_unknown is not None and self.held_bytes() > self.held_while_unknown:
            held = self.held_bytes()
            self.ledger.remove(self)
            self.end_for_memory(held)
            return
        self.ledger.update(self)

    async def receive(self) -> ASGIReceiveEvent:
        self._messages.next_wanted()
        message = await super().receive()
        if message["type"] == "websocket.receive":
            self._messages.handed_out()
        return message

    async def send(self, message: ASGISendEvent) -> None:
        # uvicorn only knows that a peer is gone when it gets to run again. An app with many messages to send does not
        # let it: each was written to the dead connection, with a line in the log for each.
        if self.transport.is_closing():
            raise ClientDisconnected
        await super().send(message)
        self._count()

    def _allowed(self, *, control: bool = False) -> bool:
        before = self._limit.exceeded
        if self._limit.allow(control=control):
            return True
        if not before:
            log.warning("websocket_flood", client=self.client[0] if self.client else None, control=control)
            self.transport.abort()
        return False

    def _arrived(self, frame: Frame) -> None:
        if not self.close_sent:  # after that uvicorn drops them
            self._messages.arrived(frame)

    def handle_ping(self) -> None:
        if self._allowed(control=True):
            super().handle_ping()

    def handle_pong(self, event: Frame) -> None:
        if self._allowed(control=True):
            super().handle_pong(event)

    def handle_text(self, event: Frame) -> None:
        if self._allowed():
            self._arrived(event)
            super().handle_text(event)

    def handle_bytes(self, event: Frame) -> None:
        if self._allowed():
            self._arrived(event)
            super().handle_bytes(event)

    def handle_cont(self, event: Frame) -> None:
        if self._allowed():
            self._arrived(event)
            super().handle_cont(event)


class LimitedClientConnection(ClientConnection):
    """websockets' client connection (``create_connection=`` of ``connect``), with the same limit on what the server
    sends: the app behind a live link is as little trusted as its visitors."""

    data_frames = 10_000
    ledger = LEDGER

    def __init__(self, *args: Any, group: str = "", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.group = group
        self._limit = FrameLimit(self.data_frames)
        self._messages = _Messages()

    def data_received(self, data: bytes) -> None:
        for at in range(0, len(data), SLICE_BYTES):
            if self._limit.exceeded or self.transport.is_closing():
                return
            super().data_received(data[at : at + SLICE_BYTES])
            self._count()

    def connection_lost(self, exc: Exception | None) -> None:
        self.ledger.remove(self)
        self._limit.exceeded = True
        super().connection_lost(exc)

    def held_bytes(self) -> int:
        return len(self.protocol.reader.buffer) + self._messages.held + self.transport.get_write_buffer_size()

    def end_for_memory(self, held: int) -> None:
        self._limit.exceeded = True
        log.warning("websocket_memory", client="app", held=held)
        self.transport.abort()

    def _count(self) -> None:
        if not self._limit.exceeded:
            self.ledger.update(self)

    def send_data(self) -> None:
        super().send_data()
        self._count()

    async def recv(self, decode: bool | None = None) -> Data:  # pyright: ignore[reportIncompatibleMethodOverride]
        self._messages.next_wanted()
        message = await super().recv(decode)
        self._messages.handed_out()
        return message

    def process_event(self, event: Any) -> None:
        if isinstance(event, Frame) and not self._limit.allow(control=event.opcode not in DATA_OPCODES):
            if not self.transport.is_closing():
                log.warning("websocket_flood", client="app", control=event.opcode not in DATA_OPCODES)
                self.transport.abort()
            return
        if isinstance(event, Frame) and event.opcode in DATA_OPCODES:
            self._messages.arrived(event)
        super().process_event(event)

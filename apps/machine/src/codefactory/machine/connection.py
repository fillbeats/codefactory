"""The machine's WebSocket connection to Code Factory's machine gateway (D-44).

Connecting proves the machine holds its key: the gateway sends a one-time challenge naming its own public address;
the machine checks that address is the one it was approved for, signs the challenge, and only then is it in. TLS is
required except to this computer (or the Docker host, for local testing). The connection sends no ``Origin`` and no
cookies; the private key never leaves this process.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import urlunsplit

import websockets
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from websockets.asyncio.client import ClientConnection

from codefactory.contracts.machines import (
    CONNECT_PATH,
    MAX_MESSAGE_BYTES,
    RUN_ID_PATTERN,
    TASK_ID_PATTERN,
    Auth,
    Bye,
    Call,
    CancelJob,
    Challenge,
    MachineMode,
    Ping,
    Pong,
    Reply,
    RunJob,
    ServerMessage,
    Welcome,
    auth_message,
)
from codefactory.core import get_logger, split_url
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import LOOPBACK_HOSTS, MachineConfig
from codefactory.machine.login import check_server_url
from codefactory.machine.reasons import plain_reason

log = get_logger(__name__)

_SERVER_MESSAGE: TypeAdapter[ServerMessage] = TypeAdapter(ServerMessage)
OPEN_TIMEOUT_S = 20.0
HANDSHAKE_TIMEOUT_S = 20.0
CALL_TIMEOUT_S = 120.0


PASSING_BYES = frozenset({"shutdown", "too_many_connections"})
"""Why the gateway turns a machine away for the moment only."""


class ConnectError(Exception):
    """Could not connect, or the gateway refused this machine. ``permanent``: trying again will not help."""

    def __init__(self, message: str, *, permanent: bool = False, code: str = "connect_failed") -> None:
        super().__init__(message)
        self.message = message
        self.permanent = permanent
        self.code = code


class CallFailed(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def ws_url(gateway_url: str) -> str:
    """``https://host`` → ``wss://host/v1/machines/connect`` (``http`` → ``ws``)."""
    parts = split_url(gateway_url.rstrip("/"))
    scheme = {"https": "wss", "http": "ws"}[parts.scheme]
    return urlunsplit((scheme, parts.netloc, parts.path + CONNECT_PATH, "", ""))


class UnreadableMessage(ConnectError):
    """A message this version does not understand: the server is newer, or something else answers there."""

    def __init__(self, raw: str | bytes) -> None:
        super().__init__("Code Factory sent an invalid message.", permanent=True)
        self.raw = raw

    def run(self) -> tuple[str, str] | None:
        """The task and run ids when it was a task to run, so it can be handed back."""
        try:
            found = _RunIds.model_validate_json(self.raw)
        except ValidationError:
            return None
        return found.task_id, found.run_id


class _RunIds(BaseModel):
    type: Literal["run"]
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    run_id: str = Field(pattern=RUN_ID_PATTERN)


OnRun = Callable[[RunJob], Awaitable[None]]
OnUnreadable = Callable[[str, str], Awaitable[None]]
OnCancel = Callable[[CancelJob], Awaitable[None]]


class GatewayConnection:
    def __init__(
        self,
        config: MachineConfig,
        key: MachineKey,
        *,
        role: str,
        version: str,
        platform: str,
        mode: MachineMode | None = None,
        slots: int | None = None,
        only_task: str | None = None,
        connect_url: str | None = None,
        on_run: OnRun | None = None,
        on_cancel: OnCancel | None = None,
        on_unreadable: OnUnreadable | None = None,
    ) -> None:
        """``connect_url``: reach the gateway at another address than the approved one (a container reaching this
        computer); the gateway must still present the approved address. Only to this computer or the Docker host.
        ``on_unreadable``: a task of a newer server this version cannot read (its task id and run id)."""
        self._config = config
        self._key = key
        self._role = role
        self._version = version
        self._platform = platform
        self._mode: MachineMode | None = mode
        self._slots = slots
        self._only_task = only_task
        if connect_url:
            host = (split_url(connect_url).hostname or "").lower()
            if host not in LOOPBACK_HOSTS and not host.endswith(".localhost"):
                raise ConnectError("--gateway may only point at this computer or the Docker host.", permanent=True)
        self._url = ws_url(check_server_url(connect_url or config.gateway_url, what="The gateway address"))
        self._on_run = on_run
        self._on_cancel = on_cancel
        self._on_unreadable = on_unreadable
        self._ws: ClientConnection | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Reply]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self.closed = asyncio.Event()
        self.bye: Bye | None = None
        self.welcome: Welcome | None = None

    async def __aenter__(self) -> GatewayConnection:
        await self.open()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def open(self) -> Welcome:
        try:
            self._ws = await websockets.connect(
                self._url,
                max_size=MAX_MESSAGE_BYTES,
                open_timeout=OPEN_TIMEOUT_S,
                ping_interval=20,
                ping_timeout=40,
                user_agent_header=f"codefactory/{self._version}",
                compression=None,
                close_timeout=3,  # how long a server that says nothing any more is waited for when this one leaves
            )
        except (OSError, TimeoutError, websockets.exceptions.WebSocketException) as error:
            where = self._url.replace("ws", "http", 1).removesuffix(CONNECT_PATH)
            raise ConnectError(f"Could not reach Code Factory at {where}: {plain_reason(error)}.") from None
        try:
            welcome = await asyncio.wait_for(self._handshake(), timeout=HANDSHAKE_TIMEOUT_S)
        except TimeoutError:
            await self._ws.close()
            raise ConnectError("Code Factory did not answer the login in time.") from None
        except BaseException:
            await self._ws.close()
            raise
        self.welcome = welcome
        self._reader = asyncio.create_task(self._read(), name="codefactory-gateway-reader")
        return welcome

    async def _handshake(self) -> Welcome:
        challenge = await self._next()
        if not isinstance(challenge, Challenge):
            raise ConnectError("Code Factory sent something unexpected.", permanent=True)
        expected = self._config.gateway_url.rstrip("/")
        if challenge.server_url.rstrip("/") != expected:
            raise ConnectError(
                f"The server says it is {challenge.server_url}, but this machine was approved for {expected}. "
                "Not signing in.",
                permanent=True,
            )
        signature = self._key.sign(
            auth_message(server_url=challenge.server_url, machine_id=self._config.machine_id, nonce=challenge.nonce)
        )
        await self.send(
            Auth(
                machine_id=self._config.machine_id,
                signature=signature,
                role="runner" if self._role == "runner" else "client",
                version=self._version[:40],
                platform=self._platform,
                mode=self._mode,
                slots=self._slots,
                only_task=self._only_task,
            )
        )
        answer = await self._next()
        if isinstance(answer, Bye):
            raise ConnectError(answer.message, permanent=answer.code not in PASSING_BYES, code=answer.code)
        if not isinstance(answer, Welcome):
            raise ConnectError("Code Factory sent something unexpected.", permanent=True)
        return answer

    async def _next(self) -> ServerMessage:
        if self._ws is None:
            raise ConnectError("Not connected.")
        try:
            raw = await self._ws.recv()
        except websockets.exceptions.ConnectionClosed:
            raise ConnectError("Code Factory closed the connection.") from None
        try:
            return _SERVER_MESSAGE.validate_json(raw, extra="ignore")  # a newer server's optional fields
        except ValidationError:
            raise UnreadableMessage(raw) from None

    async def send(self, message: BaseModel) -> None:
        if self._ws is None:
            raise ConnectError("Not connected.")
        async with self._send_lock:
            try:
                await self._ws.send(message.model_dump_json())
            except websockets.exceptions.ConnectionClosed:
                raise ConnectError("The connection to Code Factory closed.") from None

    async def call(
        self, method: str, params: dict[str, Any] | None = None, *, wait_s: float = CALL_TIMEOUT_S
    ) -> dict[str, Any]:
        """Ask the gateway; its answer's data, or ``CallFailed``."""
        if self.closed.is_set():
            raise ConnectError("The connection to Code Factory closed.")
        call_id = next(self._ids)
        future: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = future
        try:
            await self.send(Call.model_validate({"id": call_id, "method": method, "params": params or {}}))
            reply = await asyncio.wait_for(future, timeout=wait_s)
        except TimeoutError:
            raise CallFailed("timeout", f"Code Factory did not answer ({method}).") from None
        finally:
            self._pending.pop(call_id, None)
        if not reply.ok:
            error = reply.error
            raise CallFailed(error.code if error else "failed", error.message if error else "The request failed.")
        return reply.data

    async def wait_closed(self) -> None:
        await self.closed.wait()

    async def close(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
        self._finish()

    def _finish(self) -> None:
        self.closed.set()
        for future in self._pending.values():
            if not future.done():
                bye = self.bye  # why, when the gateway said so
                future.set_exception(
                    ConnectError(bye.message, code=bye.code)
                    if bye is not None
                    else ConnectError("The connection to Code Factory closed.")
                )
        self._pending.clear()

    async def _read(self) -> None:
        try:
            while True:
                try:
                    message = await self._next()
                except UnreadableMessage as error:
                    # From a newer server. Closing would only bring it again after the next connect.
                    run = error.run()
                    log.warning("gateway_message_not_understood", task_id=run[0] if run else None)
                    if run is not None and self._on_unreadable is not None:
                        self._spawn(self._on_unreadable(*run))
                    continue
                if isinstance(message, Reply):
                    future = self._pending.get(message.id)
                    if future is not None and not future.done():
                        future.set_result(message)
                elif isinstance(message, RunJob):
                    if self._on_run is not None:
                        self._spawn(self._on_run(message))
                elif isinstance(message, CancelJob):
                    if self._on_cancel is not None:
                        self._spawn(self._on_cancel(message))
                elif isinstance(message, Ping):
                    await self.send(Pong())
                elif isinstance(message, Bye):
                    self.bye = message
                    log.info("gateway_bye", code=message.code, message=message.message)
                    return
        except ConnectError as error:
            log.info("gateway_connection_closed", reason=error.message)
        finally:
            self._finish()

    def _spawn(self, work: Awaitable[None]) -> None:
        async def run() -> None:
            await work

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

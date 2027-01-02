"""Running the proxy inside a worker (or ``cf run``) process: ``ModelProxyServer`` and the ``ModelProxy`` service.

``ModelProxy`` is what the runner's ``ModelAccess`` port gets: ``grant`` starts the server on first use, ``revoke``
stops it again when the last grant ends (unless the caller started it explicitly with ``start``/``async with``, as a
long-running worker would).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Generator
from types import TracebackType
from typing import Protocol

import httpx
import uvicorn
from pydantic import SecretStr
from starlette.applications import Starlette

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError, Settings, get_logger
from codefactory.core.servers import limited_http
from codefactory.modelproxy.app import DEFAULT_MAX_REQUEST_BYTES, ModelProxyApp
from codefactory.modelproxy.grants import Grant, ModelGrants, UpstreamResolver
from codefactory.modelproxy.upstream import upstream_from_env

log = get_logger(__name__)

START_TIMEOUT_S = 10.0
STOP_TIMEOUT_S = 10.0
CONNECTIONS_PER_SANDBOX = 256
"""From one address. An agent needs a few; sandboxes can share an address (Docker Desktop, the allow-list's proxy)."""


def parse_bind(bind: str) -> tuple[str, int]:
    """``host:port`` (``Settings.model_proxy_bind``) → ``(host, port)``. IPv6 hosts go in brackets."""
    host, sep, port = bind.rpartition(":")
    if not sep or not port.isdigit() or not host:
        raise ConfigError("model_proxy_bind_invalid", f"CF_MODEL_PROXY_BIND must be host:port, not {bind!r}.")
    return host.strip("[]"), int(port)


class _Asgi(Protocol):
    @property
    def asgi(self) -> Starlette: ...


class _EmbeddedServer(uvicorn.Server):
    """uvicorn without its signal handlers: the host process (worker, ``cf run``) owns Ctrl-C and SIGTERM."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


class ModelProxyServer:
    """uvicorn serving an ASGI app on an asyncio task in the current loop. ``start`` returns once it listens."""

    def __init__(self, app: _Asgi, *, host: str, port: int) -> None:
        self._app = app
        self._host = host
        self._port = port
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def port(self) -> int:
        """The port it listens on (the real one when started with port 0)."""
        server = self._server
        if server is not None:
            for listener in server.servers:
                for sock in listener.sockets:
                    return int(sock.getsockname()[1])
        return self._port

    async def start(self) -> None:
        if self.running:
            return
        config = uvicorn.Config(
            self._app.asgi,
            host=self._host,
            port=self._port,
            http=limited_http(each=CONNECTIONS_PER_SANDBOX),
            log_config=None,  # our structlog setup; uvicorn's access log would not add anything safe to keep
            access_log=False,
            lifespan="off",  # the upstream client belongs to ModelProxyApp, which outlives restarts
            server_header=False,
        )
        server = _EmbeddedServer(config)
        task = asyncio.create_task(server.serve(), name="codefactory-model-proxy")
        deadline = asyncio.get_running_loop().time() + START_TIMEOUT_S
        while not server.started:
            if task.done():
                await task  # raises what uvicorn raised
                raise ConfigError("model_proxy_start_failed", "The model proxy did not start (is the port in use?).")
            if asyncio.get_running_loop().time() > deadline:
                server.should_exit = True
                raise ConfigError("model_proxy_start_failed", "The model proxy did not start in time.")
            await asyncio.sleep(0.02)
        self._server, self._task = server, task
        log.info("model_proxy_started", host=self._host, port=self.port)

    async def stop(self) -> None:
        server, task = self._server, self._task
        self._server, self._task = None, None
        if server is None or task is None:
            return
        server.should_exit = True
        try:
            await asyncio.wait_for(asyncio.shield(task), STOP_TIMEOUT_S)
        except TimeoutError:
            server.force_exit = True
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        log.info("model_proxy_stopped")


UserKey = Callable[[str, ModelRef], Awaitable[SecretStr | None]]
"""For a task id and its model: the key its user saved for it, None for the server's (D-101)."""


class ModelProxy:
    """Grants plus a server, as one object that satisfies the runner's ``ModelAccess`` port."""

    def __init__(
        self,
        *,
        public_base_url: str,
        host: str = "127.0.0.1",
        port: int = 8790,
        upstream_for: UpstreamResolver = upstream_from_env,
        transport: httpx.AsyncBaseTransport | None = None,
        max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
        user_key: UserKey | None = None,
    ) -> None:
        self._user_key = user_key
        self.grants = ModelGrants(public_base_url=public_base_url, upstream_for=upstream_for)
        self.app = ModelProxyApp(self.grants, transport=transport, max_request_bytes=max_request_bytes)
        self.server = ModelProxyServer(self.app, host=host, port=port)
        self._lock = asyncio.Lock()
        self._pinned = False  # started explicitly: keep running when grants drop to zero

    @classmethod
    def from_settings(cls, settings: Settings, *, bind: str, user_key: UserKey | None = None) -> ModelProxy:
        """``bind``: where to listen when ``model_proxy_bind`` does not say (``codefactory.sandbox.proxy_bind``)."""
        host, port = parse_bind(settings.model_proxy_bind or bind)
        return cls(public_base_url=settings.model_proxy_url, host=host, port=port, user_key=user_key)

    async def start(self) -> None:
        """Start and keep running until ``close``."""
        async with self._lock:
            self._pinned = True
            await self.server.start()

    async def close(self) -> None:
        """Stop the server, end every grant and release the upstream client."""
        async with self._lock:
            self._pinned = False
            self.grants.revoke_all()
            await self.server.stop()
        await self.app.aclose()

    async def __aenter__(self) -> ModelProxy:
        await self.start()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.close()

    # --------------------------------------------------------------------------------- ModelAccess (runner port)

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> Grant:
        user_key = await self._user_key(task_id, model) if self._user_key is not None else None
        async with self._lock:
            granted = self.grants.grant(
                task_id=task_id, owner=owner, model=model, budget_usd=budget_usd, user_key=user_key
            )
            try:
                await self.server.start()
            except BaseException:
                self.grants.revoke(task_id)
                raise
            return granted

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        async with self._lock:
            self.grants.revoke(task_id, token=api_key)
            if not self._pinned and len(self.grants) == 0:
                await self.server.stop()
                await self.app.aclose()

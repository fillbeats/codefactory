"""The machine gateway's HTTP side (D-44): the WebSocket machines connect to, the installer, and model access.

Routes:

- ``GET /v1/machines/connect`` (WebSocket): challenge → ``auth`` (Ed25519 signature) → ``welcome``, then the session.
  Browsers are turned away (a request with an ``Origin`` header): only the ``codefactory`` command connects.
- ``GET /install.sh`` and ``GET /dist/simple/...`` (a PEP 503 index) with ``/dist/files/...``: the installer and the
  command's wheels, when ``machine_dist_dir`` is set.
- ``/model/v1/...``: the model proxy, for machines running a task on Code Factory's own model (per-task tokens only).
- ``GET /healthz``.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncGenerator

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from codefactory.contracts.machines import (
    CONNECT_PATH,
    PROTOCOL_VERSION,
    Auth,
    Bye,
    Challenge,
    Machine,
    Welcome,
    auth_message,
)
from codefactory.core import get_logger
from codefactory.core.machine_keys import verify
from codefactory.modelproxy.app import ModelProxyApp
from codefactory.worker.machines.deps import AUTH_TIMEOUT_S, AuthLimiter, GatewayDeps
from codefactory.worker.machines.installer import PackageIndex, install_script
from codefactory.worker.machines.session import MachineSession

log = get_logger(__name__)


class MachineHub:
    """The runner connections that are open, one per machine: a machine connecting again replaces the old one."""

    def __init__(self) -> None:
        self._runners: dict[str, MachineSession] = {}
        self._all: set[MachineSession] = set()

    def online(self, machine_id: str) -> bool:
        return machine_id in self._runners

    async def attach(self, session: MachineSession) -> None:
        self._all.add(session)
        if session.role != "runner":
            return
        old = self._runners.get(session.machine.id)
        self._runners[session.machine.id] = session
        if old is not None:
            await old.close("replaced", "This machine connected again from somewhere else.")

    def detach(self, session: MachineSession) -> None:
        self._all.discard(session)
        if self._runners.get(session.machine.id) is session:
            del self._runners[session.machine.id]

    async def close_all(self) -> None:
        """The gateway is stopping: every machine is told, and its running tasks go back to the queue."""
        sessions = list(self._all)
        await asyncio.gather(
            *(s.close("shutdown", "Code Factory is restarting; reconnecting.") for s in sessions),
            return_exceptions=True,
        )


class Gateway:
    def __init__(self, deps: GatewayDeps, *, model_app: ModelProxyApp, limiter: AuthLimiter | None = None) -> None:
        self.deps = deps
        self.hub = MachineHub()
        self.limiter = limiter or AuthLimiter()
        self._model_app = model_app
        folder = deps.settings.machine_dist_dir
        self._dist = PackageIndex(folder) if folder is not None else None
        self.app = Starlette(
            routes=[
                Route("/healthz", self._healthz, methods=["GET"]),
                Route("/install.sh", self._install, methods=["GET"]),
                Route("/dist/simple/", self._dist_projects, methods=["GET"]),
                Route("/dist/simple/{project}/", self._dist_project, methods=["GET"]),
                Route("/dist/files/{name}", self._dist_file, methods=["GET"]),
                Route("/dist/constraints.txt", self._dist_constraints, methods=["GET"]),
                WebSocketRoute(CONNECT_PATH, self._connect),
                Mount("/model", app=model_app.asgi),
            ],
            lifespan=self._lifespan,
        )

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app: Starlette) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await self.hub.close_all()
            await self._model_app.aclose()

    # ------------------------------------------------------------------------------------------------ websocket

    async def _connect(self, ws: WebSocket) -> None:
        address = _client_address(ws, trust_forwarded=self.deps.settings.machine_trust_forwarded)
        if "origin" in ws.headers:
            # A browser page: the command line never sends Origin. Refused before the upgrade (HTTP 403).
            await ws.close(code=1008)
            return
        if self.limiter.blocked(address):
            await ws.close(code=1008)
            log.warning("machine_connect_blocked", address=address)
            return
        await ws.accept()
        found = await self._authenticate(ws, address)
        if found is None:
            return
        machine, auth = found
        session = MachineSession(ws=ws, deps=self.deps, machine=machine, auth=auth, on_close=self.hub.detach)
        await self.hub.attach(session)
        try:
            await self.deps.store.touch_machine(
                machine.id, platform=auth.platform, mode=auth.mode, version=auth.version, slots=auth.slots
            )
            await session.send(
                Welcome(
                    machine_id=machine.id,
                    name=machine.name,
                    heartbeat_s=self.deps.settings.machine_heartbeat_s,
                    server_version=self.deps.server_version,
                    sandbox_image=self.deps.settings.sandbox_image,
                )
            )
        except Exception:
            self.hub.detach(session)
            with contextlib.suppress(Exception):
                await ws.close(code=1011)
            return
        await session.serve()

    async def _authenticate(self, ws: WebSocket, address: str) -> tuple[Machine, Auth] | None:
        nonce = secrets.token_urlsafe(32)
        await ws.send_text(Challenge(nonce=nonce, server_url=self.deps.public_url).model_dump_json())
        try:
            text = await asyncio.wait_for(ws.receive_text(), timeout=AUTH_TIMEOUT_S)
            auth = Auth.model_validate_json(text)
        except (TimeoutError, WebSocketDisconnect, ValidationError, RuntimeError, KeyError):
            return await self._refuse(ws, address, "The machine did not authenticate.", reason="no_auth")
        if auth.protocol != PROTOCOL_VERSION:
            return await self._refuse(
                ws, address, "This codefactory version is not supported here: update it.", reason="protocol"
            )
        machine = await self.deps.store.get_machine(auth.machine_id)
        message = auth_message(server_url=self.deps.public_url, machine_id=auth.machine_id, nonce=nonce)
        if machine is None or not verify(machine.public_key, message, auth.signature):
            return await self._refuse(ws, address, "This machine is not known: run codefactory login.", reason="key")
        if machine.revoked:
            return await self._refuse(
                ws, address, "This machine was removed: run codefactory login to add it again.", reason="revoked"
            )
        if auth.role == "runner" and auth.mode is None:
            return await self._refuse(ws, address, "A runner must say how it runs tasks.", reason="no_mode")
        log.info("machine_authenticated", machine_id=machine.id, role=auth.role, version=auth.version)
        return machine, auth

    async def _refuse(self, ws: WebSocket, address: str, message: str, *, reason: str) -> None:
        self.limiter.failed(address)
        log.warning("machine_auth_failed", reason=reason, address=address)
        with contextlib.suppress(Exception):
            await ws.send_text(Bye(code="auth_failed", message=message).model_dump_json())
            await ws.close(code=4401)
        return None

    # ------------------------------------------------------------------------------------------------ http

    async def _healthz(self, _request: Request) -> Response:
        return PlainTextResponse("ok")

    async def _install(self, _request: Request) -> Response:
        if self._dist is None:
            return PlainTextResponse("The installer is not served here.\n", status_code=404)
        return PlainTextResponse(
            install_script(self.deps.public_url),
            media_type="text/x-shellscript",
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    async def _dist_projects(self, _request: Request) -> Response:
        if self._dist is None:
            return PlainTextResponse("Not found\n", status_code=404)
        return HTMLResponse(self._dist.projects_page(), headers={"Cache-Control": "no-cache"})

    async def _dist_project(self, request: Request) -> Response:
        page = self._dist.project_page(str(request.path_params["project"])) if self._dist else None
        if page is None:
            return PlainTextResponse("Not found\n", status_code=404)
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    async def _dist_constraints(self, _request: Request) -> Response:
        path = self._dist.constraints() if self._dist else None
        if path is None:
            return PlainTextResponse("Not found\n", status_code=404)
        return FileResponse(path, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-cache"})

    async def _dist_file(self, request: Request) -> Response:
        path = self._dist.file(str(request.path_params["name"])) if self._dist else None
        if path is None:
            return PlainTextResponse("Not found\n", status_code=404)
        return FileResponse(path, media_type="application/octet-stream")


def _client_address(ws: WebSocket, *, trust_forwarded: bool) -> str:
    if trust_forwarded:
        forwarded = ws.headers.get("x-forwarded-for", "")
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return ws.client.host if ws.client else "unknown"

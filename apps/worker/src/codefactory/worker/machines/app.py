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
import ipaddress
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
from codefactory.core.websockets import LimitedServerWebSocket, belongs_to
from codefactory.modelproxy.app import ModelProxyApp
from codefactory.worker.machines.deps import (
    ALIVE_WAIT_S,
    AUTH_TIMEOUT_S,
    HANDSHAKE_TIMEOUT_S,
    MAX_CLIENT_CONNECTIONS,
    GatewayDeps,
    Handshake,
    HandshakeGate,
)
from codefactory.worker.machines.installer import PackageIndex, install_script
from codefactory.worker.machines.session import MachineSession

log = get_logger(__name__)

RESTARTING = "Code Factory is restarting; reconnecting."


class MachineWebSocket(LimitedServerWebSocket):
    """A machine's connection: until it has signed in, it holds one short message at most."""

    held_while_unknown = 64 * 1024


class MachineHub:
    """The runner connections that are open, one per machine."""

    def __init__(self) -> None:
        self._runners: dict[str, MachineSession] = {}
        self._all: set[MachineSession] = set()
        self._locks: dict[str, asyncio.Lock] = {}  # one per machine ever seen; never removed (a waiter may hold it)
        self.stopping = False

    def online(self, machine_id: str) -> bool:
        return machine_id in self._runners

    def clients(self, machine_id: str) -> int:
        """Command connections (not the runner) the machine has open."""
        return sum(1 for s in self._all if s.machine.id == machine_id and s.role != "runner")

    async def attach(self, session: MachineSession) -> bool:
        """Add the connection. False when it is a second runner of a machine whose first one still answers: two
        copies of a machine would otherwise throw each other out forever, putting their tasks back each time (and a
        stolen key could push the real machine out). A connection that is dead is replaced."""
        if session.role != "runner":
            self._all.add(session)
            return True
        machine_id = session.machine.id
        lock = self._locks.setdefault(machine_id, asyncio.Lock())
        if lock.locked():
            return False  # another connection of this machine is being decided: never a line of waiting sockets
        async with lock:
            old = self._runners.get(machine_id)
            if old is not None and await old.alive(within_s=ALIVE_WAIT_S):
                return False
            # Also none that was replaced and is still putting its tasks back.
            others = any(s.role == "runner" and s.machine.id == machine_id for s in self._all)
            self._all.add(session)
            self._runners[machine_id] = session
            if not others:
                # No other connection of this machine: a job it still holds is from a gateway that crashed. Start it
                # again now instead of after its lease ran out.
                with contextlib.suppress(Exception):
                    for task_id in await session.deps.store.release_machine_jobs(machine_id):
                        log.warning("machine_job_recovered", machine_id=machine_id, task_id=task_id)
        if old is not None:  # it did not answer just now: the new one does not wait until it was told
            old.begin_close("replaced", "This machine connected again from somewhere else.")
        return True

    def sessions_of(self, machine_id: str) -> list[MachineSession]:
        return [s for s in self._all if s.machine.id == machine_id]

    def detach(self, session: MachineSession) -> None:
        self._all.discard(session)
        if self._runners.get(session.machine.id) is session:
            del self._runners[session.machine.id]

    async def close_all(self) -> None:
        """The gateway is stopping: every machine is told, and its running tasks go back to the queue. One that
        connects from now on is told the same."""
        self.stopping = True
        sessions = list(self._all)
        await asyncio.gather(
            *(s.close("shutdown", RESTARTING) for s in sessions),
            return_exceptions=True,
        )


class Gateway:
    def __init__(self, deps: GatewayDeps, *, model_app: ModelProxyApp, gate: HandshakeGate | None = None) -> None:
        self.deps = deps
        self.hub = MachineHub()
        self.gate = gate or HandshakeGate()
        self._forwarded_noted = False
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
                Route("/dist/build.txt", self._dist_build, methods=["GET"]),
                WebSocketRoute(CONNECT_PATH, self._connect),
                Mount("/model", app=model_app.asgi),
            ],
            lifespan=self._lifespan,
        )

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app: Starlette) -> AsyncGenerator[None]:
        stop = asyncio.Event()
        watcher = asyncio.create_task(self.deps.store.watch_revocations(self._revoked, stop))
        try:
            yield
        finally:
            stop.set()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(watcher, timeout=10)
            await self.hub.close_all()
            await self._model_app.aclose()

    def _revoked(self, machine_id: str) -> None:
        """A machine was revoked (by any process): its connections end now, not at their next heartbeat."""
        for session in self.hub.sessions_of(machine_id):
            log.info("machine_revoked_now", machine_id=machine_id)
            session.begin_close("revoked", "This machine was removed. Run codefactory login to add it again.")

    # ------------------------------------------------------------------------------------------------ websocket

    async def _connect(self, ws: WebSocket) -> None:
        address = _client_address(ws, trust_forwarded=self.deps.settings.machine_trust_forwarded)
        if "origin" in ws.headers:
            # A browser page: the command line never sends Origin. Refused before the upgrade (HTTP 403).
            await ws.close(code=1008)
            return
        belongs_to(ws.scope, f"address {address}", known=False)
        self._note_forwarded(ws)
        limit = asyncio.timeout(HANDSHAKE_TIMEOUT_S)
        place = self.gate.admit(address, lambda: limit.reschedule(asyncio.get_running_loop().time()))
        if place is None:
            await ws.close(code=1013)  # try again later; refused before the upgrade (HTTP 403)
            log.warning("machine_connect_refused", address=address, reason="too_many_pending")
            return
        try:
            async with limit:
                await ws.accept()
                found = await self._authenticate(ws, place)
        except Exception as error:  # the database briefly unreachable, the socket gone: end this one cleanly
            log.warning("machine_handshake_failed", address=address, error=type(error).__name__)
            with contextlib.suppress(Exception):
                await ws.close(code=1011)
            return
        finally:
            self.gate.release(place)
        if found is None:
            return
        machine, auth = found
        belongs_to(ws.scope, f"user {machine.owner}")
        if auth.role != "runner" and self.hub.clients(machine.id) >= MAX_CLIENT_CONNECTIONS:
            with contextlib.suppress(Exception):
                await ws.send_text(
                    Bye(code="too_many_connections", message="Too many codefactory commands at once.").model_dump_json()
                )
                await ws.close(code=4429)
            return
        session = MachineSession(ws=ws, deps=self.deps, machine=machine, auth=auth, on_close=self.hub.detach)
        if not await self.hub.attach(session):
            log.warning("machine_already_connected", machine_id=machine.id, address=address)
            await session.close(
                "already_connected",
                "This machine is already running codefactory somewhere else. Stop that one first; if it is not yours, "
                "remove the machine on the plugin page and log in again.",
            )
            return
        try:
            await session.record_here()
            await session.send(
                Welcome(
                    machine_id=machine.id,
                    name=machine.name,
                    heartbeat_s=self.deps.settings.machine_heartbeat_s,
                    server_version=self.deps.server_version,
                    sandbox_image=self.deps.settings.machine_sandbox_image or self.deps.settings.sandbox_image,
                    git_url=self.deps.settings.github_git_url,
                )
            )
        except Exception:
            session.closed.set()
            self.hub.detach(session)
            with contextlib.suppress(Exception):
                await ws.close(code=1011)
            return
        if self.hub.stopping:  # it came in while the others were told: they were all, and it is not one of them
            session.begin_close("shutdown", RESTARTING)
        await session.serve()

    def _note_forwarded(self, ws: WebSocket) -> None:
        if self._forwarded_noted or self.deps.settings.machine_trust_forwarded or "x-forwarded-for" not in ws.headers:
            return
        self._forwarded_noted = True
        log.warning(
            "machine_proxy_not_trusted",
            hint="a proxy stands before this gateway: with CF_MACHINE_TRUST_FORWARDED=true the limits on connections "
            "count each machine's own address, not the proxy's for all of them",
        )

    async def _authenticate(self, ws: WebSocket, place: Handshake) -> tuple[Machine, Auth] | None:
        nonce = secrets.token_urlsafe(32)
        await ws.send_text(Challenge(nonce=nonce, server_url=self.deps.public_url).model_dump_json())
        try:
            text = await asyncio.wait_for(ws.receive_text(), timeout=AUTH_TIMEOUT_S)
        except (TimeoutError, WebSocketDisconnect, RuntimeError, KeyError):
            return await self._refuse(ws, place, "The machine did not authenticate.", reason="no_auth")
        place.answered = True
        try:
            auth = Auth.model_validate_json(text)
        except ValidationError:
            auth = None  # another version's message, or not a machine at all: the same answer helps the first
        if auth is None or auth.protocol != PROTOCOL_VERSION:
            return await self._refuse(
                ws,
                place,
                f"This codefactory is too old or too new for the server. Install its version: {self._install_hint()}",
                reason="protocol",
            )
        machine = await self.deps.store.get_machine(auth.machine_id)
        message = auth_message(server_url=self.deps.public_url, machine_id=auth.machine_id, nonce=nonce)
        if machine is None or not verify(machine.public_key, message, auth.signature):
            return await self._refuse(ws, place, "This machine is not known: run codefactory login.", reason="key")
        if machine.revoked:
            return await self._refuse(
                ws, place, "This machine was removed: run codefactory login to add it again.", reason="revoked"
            )
        if auth.role == "runner" and auth.mode is None:
            return await self._refuse(ws, place, "A runner must say how it runs tasks.", reason="no_mode")
        log.info("machine_authenticated", machine_id=machine.id, role=auth.role, version=auth.version)
        return machine, auth

    def _install_hint(self) -> str:
        return f"curl -fsSL {self.deps.public_url}/install.sh | sh"

    async def _refuse(self, ws: WebSocket, place: Handshake, message: str, *, reason: str) -> None:
        address = place.address
        self.gate.failed(address)
        log.warning("machine_auth_failed", reason=reason, address=address)
        place.answered = False  # from here on it only waits: any other connection may have its place
        await asyncio.sleep(self.gate.delay(address))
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
            install_script(self.deps.public_url, self._dist.projects()),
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

    async def _dist_build(self, _request: Request) -> Response:
        path = self._dist.build() if self._dist else None
        if path is None:
            return PlainTextResponse("Not found\n", status_code=404)
        return FileResponse(path, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-cache"})

    async def _dist_file(self, request: Request) -> Response:
        path = self._dist.file(str(request.path_params["name"])) if self._dist else None
        if path is None:
            return PlainTextResponse("Not found\n", status_code=404)
        return FileResponse(path, media_type="application/octet-stream")


def _client_address(ws: WebSocket, *, trust_forwarded: bool) -> str:
    """Who is connecting, for the handshake limits. Behind a trusted proxy: the address it added, the rightmost one
    (anything left of it was sent by the client and proves nothing). IPv6 counts per /64: one host has many."""
    address = ws.client.host if ws.client else "unknown"
    if trust_forwarded:
        hops = [h.strip() for h in ws.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if hops:
            address = hops[-1]
    return address_key(address)


def address_key(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address[:64]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        if not ip.is_loopback:
            return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)

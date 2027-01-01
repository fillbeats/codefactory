"""A machine gateway for tests: a real WebSocket server on a free port with a memory store, and connections to it."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import uvicorn
from pydantic import SecretStr

from codefactory.contracts import TaskEvent, TaskEventKind, TaskStatus
from codefactory.contracts.machines import (
    MAX_MESSAGE_BYTES,
    CancelJob,
    Machine,
    RunJob,
    fingerprint,
)
from codefactory.core import Settings, SystemClock, new_id
from codefactory.core.machine_keys import MachineKey
from codefactory.core.servers import limited_http
from codefactory.machine.config import MachineConfig
from codefactory.machine.connection import GatewayConnection
from codefactory.modelproxy.app import ModelProxyApp
from codefactory.modelproxy.grants import ModelGrants
from codefactory.modelproxy.upstream import Upstream
from codefactory.repo import GitToken
from codefactory.runner import LocalArtifactStore, ProfileStore
from codefactory.store import MemoryTaskStore
from codefactory.store.user_tokens import UserTokens
from codefactory.worker.machines import Gateway, GatewayDeps
from codefactory.worker.machines.app import MachineWebSocket

from .fakes import github_spec

PROFILE = """\
name: default
model:
  model: test-model
  base_url_env: CF_TEST_MODEL_URL
  api_key_env: CF_TEST_MODEL_KEY
tools: [terminal, file_editor]
limits:
  max_iterations: 50
  max_budget_usd: 1.5
  max_wall_seconds: 600
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class FakeBroker:
    calls: list[dict[str, str]] = field(default_factory=lambda: [])

    async def repo_token(self, *, user_id: str, connection_id: str, repository: str, access: str) -> GitToken:
        self.calls.append({"user": user_id, "connection": connection_id, "repository": repository, "access": access})
        return GitToken(token=SecretStr("ghs_repo_token"), expires_at=datetime.now(UTC) + timedelta(hours=1))


@dataclass
class Env:
    url: str
    store: MemoryTaskStore
    deps: GatewayDeps
    broker: FakeBroker
    grants: ModelGrants
    gateway: Gateway

    async def machine(self, owner: str = "u1", *, name: str = "laptop") -> tuple[MachineConfig, MachineKey, Machine]:
        key = MachineKey.generate()
        machine = await self.store.create_machine(
            Machine(
                id=new_id(),
                owner=owner,
                name=name,
                platform="linux",
                public_key=key.public_key,
                fingerprint=fingerprint(key.public_key),
                created_at=datetime.now(UTC),
            )
        )
        config = MachineConfig(
            server="http://localhost:3000",
            gateway_url=self.url,
            machine_id=machine.id,
            machine_name=machine.name,
            fingerprint=machine.fingerprint,
        )
        return config, key, machine

    async def task(self, owner: str = "u1", *, runs_on: str | None = None) -> str:
        spec = github_spec(new_id()).model_copy(update={"runs_on": runs_on})
        if owner != "u1":
            spec = spec.model_copy(update={"repo": spec.repo.model_copy(update={"user_id": owner})})
        record = await self.store.create_task(spec, owner=owner, title="Dark mode")
        return record.id


@contextlib.asynccontextmanager
async def open_env(tmp_path: Path, *, user_tokens: UserTokens | None = None) -> AsyncGenerator[Env]:
    """A gateway on a real port, with a memory store."""
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.yaml").write_text(PROFILE)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "codefactory_machine-0.1.0-py3-none-any.whl").write_bytes(b"wheel bytes")
    (dist / "constraints.txt").write_text("httpx==0.28.1\n")
    (dist / "build.txt").write_text("codefactory-machine 0\n")
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        machine_public_url=url,
        machine_heartbeat_s=1,
        profiles_dir=profiles,
        artifacts_dir=tmp_path / "artifacts",
        machine_dist_dir=dist,
        sandbox_image="codefactory-sandbox:test",
    )
    store = MemoryTaskStore()
    grants = ModelGrants(
        public_base_url=f"{url}/model",
        upstream_for=lambda _m: Upstream(base_url="http://upstream.invalid", api_key=SecretStr("real-key")),
    )
    broker = FakeBroker()
    deps = GatewayDeps(
        settings=settings,
        store=store,
        profiles=ProfileStore(profiles),
        artifacts=LocalArtifactStore(tmp_path / "artifacts"),
        uploads_dir=tmp_path / "artifacts" / ".machine-uploads",
        broker=broker,  # pyright: ignore[reportArgumentType]
        grants=grants,
        clock=SystemClock(),
        public_url=url,
        server_version="test",
        user_tokens=user_tokens,
    )
    gateway = Gateway(deps, model_app=ModelProxyApp(grants))
    server = uvicorn.Server(
        uvicorn.Config(
            gateway.app,
            host="127.0.0.1",
            port=port,
            http=limited_http(),
            ws=MachineWebSocket,
            ws_max_size=MAX_MESSAGE_BYTES,
            ws_per_message_deflate=False,  # as the real one: compressed, a slow reader would not be slow
            log_config=None,
            lifespan="on",
        )
    )
    serving = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    try:
        yield Env(url=url, store=store, deps=deps, broker=broker, grants=grants, gateway=gateway)
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=30)


async def eventually(check: Callable[[], Awaitable[bool]], *, within: float = 15) -> None:
    deadline = asyncio.get_running_loop().time() + within
    while not await check():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


def client(config: MachineConfig, key: MachineKey) -> GatewayConnection:
    return GatewayConnection(config, key, role="client", version="test", platform="linux")


def runner(
    config: MachineConfig,
    key: MachineKey,
    on_run: Callable[[RunJob], Awaitable[None]],
    *,
    only_task: str | None = None,
    cancels: list[str] | None = None,
    mode: Literal["docker", "host"] = "docker",
) -> GatewayConnection:
    async def on_cancel(message: CancelJob) -> None:
        if cancels is not None:
            cancels.append(message.task_id)

    return GatewayConnection(
        config,
        key,
        role="runner",
        version="test",
        platform="linux",
        mode=mode,
        slots=1,
        only_task=only_task,
        on_run=on_run,
        on_cancel=on_cancel,
    )


def event(task_id: str, seq: int, status: TaskStatus) -> TaskEvent:
    return TaskEvent(
        task_id=task_id,
        seq=seq,
        at=datetime.now(UTC),
        kind=TaskEventKind.status,
        summary=status.value,
        data={"status": status.value, "note": "token ghp_" + "a" * 36},
    )


async def status_of(env: Env, task_id: str) -> TaskStatus:
    record = await env.store.get_task(task_id)
    assert record is not None
    return record.status


async def has_status(env: Env, task_id: str, status: TaskStatus) -> bool:
    return await status_of(env, task_id) is status

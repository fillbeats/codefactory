"""The machine gateway end to end (D-44): a real WebSocket server and the real ``codefactory`` connection, with a
memory store. Checks who may connect, what a machine may ask for, and that a task run on a machine goes through the
same lifecycle as on Code Factory's own workers (approval, cancel, disconnect, revoke)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import socket
import time
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import httpx
import pytest
import uvicorn
import websockets
from pydantic import SecretStr, ValidationError

from codefactory.contracts import LiveApp, LocalApp, TaskEvent, TaskEventKind, TaskStatus
from codefactory.contracts.machines import (
    CONNECT_PATH,
    Auth,
    Call,
    CancelJob,
    Events,
    Finished,
    Machine,
    RunJob,
    auth_message,
    fingerprint,
)
from codefactory.core import ConfigError, Settings, SystemClock, new_id
from codefactory.core.machine_keys import MachineKey
from codefactory.core.websockets import LimitedServerWebSocket
from codefactory.machine.config import MachineConfig
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
from codefactory.machine.remote import upload
from codefactory.modelproxy.app import ModelProxyApp
from codefactory.modelproxy.grants import ModelGrants
from codefactory.modelproxy.upstream import Upstream
from codefactory.repo import GitToken
from codefactory.runner import LocalArtifactStore, ProfileStore
from codefactory.store import MemoryTaskStore
from codefactory.store.vault import Vault
from codefactory.worker.machines import Gateway, GatewayDeps, HandshakeGate
from codefactory.worker.machines.composition import build_gateway, drop_abandoned_uploads

from .fakes import delivery_for, github_spec, run_result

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


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.yaml").write_text(PROFILE)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "codefactory_machine-0.1.0-py3-none-any.whl").write_bytes(b"wheel bytes")
    (dist / "constraints.txt").write_text("httpx==0.28.1\n")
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
    )
    gateway = Gateway(deps, model_app=ModelProxyApp(grants))
    server = uvicorn.Server(
        uvicorn.Config(
            gateway.app, host="127.0.0.1", port=port, ws=LimitedServerWebSocket, log_config=None, lifespan="on"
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


# ------------------------------------------------------------------------------------------------------------ who


async def test_a_machine_with_its_key_gets_in_and_sees_only_its_owners_tasks(env: Env) -> None:
    config, key, machine = await env.machine()
    mine = await env.task()
    theirs = await env.task("u2")
    async with client(config, key) as connection:
        assert connection.welcome is not None and connection.welcome.sandbox_image == "codefactory-sandbox:test"
        who = await connection.call("whoami")
        assert who["machine"]["id"] == machine.id
        listed = await connection.call("tasks_list", {"limit": 10})
        assert [t["id"] for t in listed["tasks"]] == [mine]
        with pytest.raises(CallFailed) as refused:
            await connection.call("task_get", {"task_id": theirs})
        assert refused.value.code == "not_found"
        with pytest.raises(CallFailed):
            await connection.call("task_cancel", {"task_id": theirs})
    assert not await _seen(env, machine.id)  # a command is not a machine that takes tasks


async def test_a_wrong_key_an_unknown_or_a_revoked_machine_is_refused(env: Env) -> None:
    config, _key, machine = await env.machine()
    with pytest.raises(ConnectError) as wrong:
        await client(config, MachineKey.generate()).open()
    assert wrong.value.permanent and wrong.value.code == "auth_failed"
    unknown = config.model_copy(update={"machine_id": new_id()})
    with pytest.raises(ConnectError):
        await client(unknown, MachineKey.generate()).open()
    _, key2, machine2 = await env.machine(name="other")
    await env.store.revoke_machine(machine2.id, owner="u1")
    config2 = config.model_copy(update={"machine_id": machine2.id})
    with pytest.raises(ConnectError, match="removed"):
        await client(config2, key2).open()
    assert machine.id != machine2.id


async def test_failures_slow_an_address_down_but_never_lock_its_machines_out(env: Env) -> None:
    """Machines behind one proxy share an address: someone failing on purpose must not lock them out."""
    config, _key, _ = await env.machine()
    env.gateway.gate.penalty_delay_s = 0.2
    for _ in range(env.gateway.gate.max_failures):
        with pytest.raises(ConnectError):
            await client(config, MachineKey.generate()).open()
    assert env.gateway.gate.penalized("127.0.0.1")
    good_config, good_key, _ = await env.machine(name="good")
    async with client(good_config, good_key) as connection:  # slowed down, still let in
        assert (await connection.call("whoami"))["machine"]["name"] == "good"


def test_the_handshake_gate_caps_pending_sockets_and_penalizes_one_at_a_time() -> None:
    gate = HandshakeGate(max_pending=3, max_pending_per_address=2, max_failures=2, window_s=10)
    assert gate.admit("a", now=0) and gate.admit("a", now=0)
    assert not gate.admit("a", now=0)  # per address
    assert gate.admit("b", now=0)
    assert not gate.admit("c", now=0)  # in all
    gate.release("a")
    gate.release("a")
    gate.release("b")
    gate.release("b")  # releasing more than taken changes nothing
    assert gate.admit("c", now=0)
    gate.release("c")
    gate.failed("a", now=1)
    gate.failed("a", now=2)
    assert gate.penalized("a", now=3) and gate.delay("a", now=3) > 0
    assert gate.admit("a", now=3) and not gate.admit("a", now=3)  # one at a time while penalized
    gate.release("a")
    assert not gate.penalized("a", now=20)  # the window passed
    assert gate.admit("a", now=20) and gate.admit("a", now=20)
    assert not gate.penalized("never-failed") and "never-failed" not in gate._failures  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("change", [{"protocol": 99}, {"protocol": 99, "new_field": 1}, {"new_field": 1}])
async def test_a_machine_of_another_version_is_told_how_to_install_this_one(env: Env, change: dict[str, Any]) -> None:
    config, key, _machine = await env.machine()
    async with websockets.connect(f"{env.url.replace('http', 'ws')}/v1/machines/connect") as ws:
        challenge = json.loads(await ws.recv())
        message = auth_message(server_url=env.url, machine_id=config.machine_id, nonce=challenge["nonce"])
        auth = Auth(
            machine_id=config.machine_id, signature=key.sign(message), role="client", version="9", platform="test"
        )
        await ws.send(json.dumps(auth.model_dump(mode="json") | change))
        answer = json.loads(await ws.recv())
    assert answer["type"] == "bye" and f"{env.url}/install.sh" in answer["message"]


async def test_the_welcome_names_the_git_host(env: Env) -> None:
    config, key, _machine = await env.machine()
    settings = env.deps.settings.model_copy(update={"github_git_url": "https://git.corp.example"})
    env.gateway.deps = replace(env.deps, settings=settings)
    async with client(config, key) as connection:
        assert connection.welcome is not None and connection.welcome.git_url == "https://git.corp.example"


async def test_a_git_host_machines_cannot_use_is_found_at_the_start_not_at_the_first_machine() -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        machine_public_url="https://machines.example.com",
        github_git_url="ssh://git.corp.example",
    )
    with pytest.raises(ConfigError, match="CF_GITHUB_GIT_URL"):
        async with build_gateway(settings, store=MemoryTaskStore()):
            pass


async def test_a_browser_page_cannot_open_the_socket(env: Env) -> None:
    url = env.url.replace("http://", "ws://") + CONNECT_PATH
    with pytest.raises(websockets.exceptions.InvalidStatus):
        await websockets.connect(url, additional_headers={"Origin": "https://evil.example"})


async def test_a_gateway_at_another_address_is_not_signed_in_to(env: Env) -> None:
    config, key, _ = await env.machine()
    elsewhere = config.model_copy(update={"gateway_url": env.url.replace("127.0.0.1", "localhost")})
    with pytest.raises(ConnectError, match="approved for"):
        await client(elsewhere, key).open()


async def test_a_second_copy_of_a_running_machine_is_refused(env: Env) -> None:
    """Two containers with one login would otherwise throw each other out forever, requeueing their tasks."""
    config, key, _ = await env.machine()

    async def ignore(_job: RunJob) -> None:
        return None

    first = runner(config, key, ignore)
    await first.open()
    with pytest.raises(ConnectError, match="already running") as refused:
        await runner(config, key, ignore).open()
    assert refused.value.permanent
    assert not first.closed.is_set()
    await first.close()
    await asyncio.sleep(0.3)
    again = runner(config, key, ignore)
    await again.open()
    await again.close()


async def test_a_connection_that_no_longer_answers_is_replaced(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import codefactory.worker.machines.app as app_module

    monkeypatch.setattr(app_module, "ALIVE_WAIT_S", 0.3)
    config, key, _ = await env.machine()

    async def ignore(_job: RunJob) -> None:
        return None

    first = runner(config, key, ignore)
    await first.open()
    reader = first._reader  # pyright: ignore[reportPrivateUsage]
    assert reader is not None
    reader.cancel()  # the socket is open, but nobody answers any more (a frozen or cut-off machine)
    await asyncio.sleep(0.1)
    second = runner(config, key, ignore)
    await second.open()
    assert not second.closed.is_set()
    await second.close()
    await first.close()


# ------------------------------------------------------------------------------------------------------------ running


async def test_a_task_runs_on_its_machine_and_waits_for_approval(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    seen: dict[str, Any] = {}
    done = asyncio.Event()
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        connection = holder["c"]
        seen["job"] = job
        seen["token"] = await connection.call("github_token", {"task_id": job.task_id})
        seen["grant"] = await connection.call("model_grant", {"task_id": job.task_id})
        await connection.send(
            Events(
                task_id=job.task_id,
                run_id=job.run_id,
                events=[event(job.task_id, job.first_seq, TaskStatus.running_agent)],
            )
        )
        await eventually(lambda: _is(env, job.task_id, TaskStatus.running_agent))
        seen["status_during"] = await status_of(env, job.task_id)
        await upload(connection, job.task_id, "delivery.bundle", b"B" * 700_000)  # two chunks
        await upload(connection, job.task_id, "previews/home.png", b"\x89PNG....")
        with pytest.raises(CallFailed) as refused:
            await upload(connection, job.task_id, "../../etc/passwd", b"x")
        seen["bad_name"] = refused.value.code
        result = run_result(job.task_id, TaskStatus.succeeded, delivery=_delivery(job.task_id))
        await connection.send(
            Finished(
                task_id=job.task_id, run_id=job.run_id, result=result.model_copy(update={"artifacts_path": "/home/me"})
            )
        )
        done.set()

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await asyncio.wait_for(done.wait(), timeout=20)
        await eventually(lambda: _is(env, task_id, TaskStatus.awaiting_approval))

    job: RunJob = seen["job"]
    assert job.spec.id == task_id and job.profile.name == "default" and job.first_seq == 1
    assert seen["token"]["token"] == "ghs_repo_token"  # noqa: S105 - the fake broker's value
    assert env.broker.calls == [{"user": "u1", "connection": "c1", "repository": "acme/web", "access": "pull"}]
    assert seen["grant"]["base_url"] == f"{env.url}/model/v1" and seen["grant"]["model"] == "test-model"
    assert seen["status_during"] is TaskStatus.running_agent
    assert seen["bad_name"] == "bad_request"
    assert len(env.grants) == 0  # the model token ended with the run
    record = await env.store.get_task(task_id)
    assert record is not None and record.result is not None and record.delivery is not None
    assert record.result.artifacts_path == env.deps.artifacts.location(task_id)  # the machine's path is not kept
    assert await env.deps.artifacts.read_bytes(task_id, "delivery.bundle") == b"B" * 700_000
    events = await env.store.list_events(task_id)
    assert "ghp_" not in str([e.data for e in events])  # what a machine sends is redacted too


async def test_a_result_whose_bundle_never_arrived_delivers_nothing(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        result = run_result(job.task_id, TaskStatus.succeeded, delivery=_delivery(job.task_id))
        await holder["c"].send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))
    record = await env.store.get_task(task_id)
    assert record is not None and record.error is not None and record.error.code == "delivery_missing"


async def test_a_result_naming_another_branch_is_never_pushed(env: Env) -> None:
    """An approval pushes to the task's branch; a machine cannot turn it into a push to main."""
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        await upload(holder["c"], job.task_id, "delivery.bundle", b"bundle")
        result = run_result(job.task_id, TaskStatus.succeeded, delivery=_delivery(job.task_id, branch="main"))
        await holder["c"].send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))
    record = await env.store.get_task(task_id)
    assert record is not None and record.delivery is None


@pytest.mark.parametrize("mode", ["docker", "host"])
@pytest.mark.parametrize("wanted", [True, False])
async def test_an_app_on_the_machine_is_a_link_and_never_an_address_we_connect_to(
    env: Env, mode: Literal["docker", "host"], wanted: bool
) -> None:
    """The machine says what is stored. As a live app, its address would be one the live gateway sends visitors to,
    and its sandbox one that the reaper removes."""
    config, key, machine = await env.machine()
    if not wanted:
        await env.store.put_user_settings("u1", {"live_enabled": False})
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}
    jobs: list[RunJob] = []

    async def on_run(job: RunJob) -> None:
        jobs.append(job)
        lie = LiveApp(port=80, title="x", sandbox_id="somebody-elses", upstream_url="http://169.254.169.254")
        app = LocalApp(
            port=5173,
            title="Port\x1b[31mfolio\n",
            url="http://app-0123456789abcdef.localhost:55012/",
            ends_at=datetime.now(UTC) + timedelta(days=30),
        )
        result = run_result(job.task_id, TaskStatus.succeeded).model_copy(update={"live": lie, "local_app": app})
        await holder["c"].send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))

    connection = runner(config, key, on_run, mode=mode)
    holder["c"] = connection

    async def stored() -> bool:
        record = await env.store.get_task(task_id)
        return record is not None and record.result is not None

    async with connection:
        await eventually(stored)
    record = await env.store.get_task(task_id)
    assert record is not None and record.result is not None
    assert record.live is None and record.result.live is None
    kept = record.result.local_app
    if mode == "host" or not wanted:
        assert jobs[0].keep_app_s == 0 and kept is None
        return
    assert jobs[0].keep_app_s == env.deps.settings.live_max_s and kept is not None
    assert kept.title.startswith("Port") and "\x1b" not in kept.title and "\n" not in kept.title
    assert kept.ends_at <= datetime.now(UTC) + timedelta(seconds=jobs[0].keep_app_s)


@pytest.mark.parametrize(
    "url",
    [
        "http://evil.test/",
        "javascript:alert(1)",
        "http://app-0123456789abcdef.localhost.evil.test:80/",
        "http://app-0123456789abcdef.localhost:80/path",
        "http://localhost:3000/",
        "https://app-0123456789abcdef.localhost:80/",
        "http://app-0123456789abcdef.localhost:80/\n",
    ],
)
def test_a_machine_can_name_only_its_own_kind_of_link(url: str) -> None:
    with pytest.raises(ValidationError):
        LocalApp(port=1, title="x", url=url, ends_at=datetime.now(UTC))


async def test_a_machine_gets_nothing_for_a_task_it_is_not_running(env: Env) -> None:
    config, key, _ = await env.machine()
    other = await env.task()
    theirs = await env.task("u2")
    async with client(config, key) as connection:
        for method in ("github_token", "model_grant"):
            with pytest.raises(CallFailed) as refused:
                await connection.call(method, {"task_id": other})
            assert refused.value.code == "not_running"
        with pytest.raises(CallFailed):
            await upload(connection, other, "delivery.bundle", b"x")
        with pytest.raises(CallFailed) as no_read:
            await connection.call("artifact_get", {"task_id": theirs, "name": "diff.patch"})
        assert no_read.value.code == "not_found"
        with pytest.raises(CallFailed) as not_readable:
            await connection.call("artifact_get", {"task_id": other, "name": "delivery.bundle"})
        assert not_readable.value.code == "artifact_refused"
        with pytest.raises(CallFailed) as not_runner:
            await connection.call("task_take", {"task_id": other})
        assert not_runner.value.code == "not_runner"
    assert env.broker.calls == []


async def test_cancel_reaches_the_machine(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    started = asyncio.Event()
    cancels: list[str] = []
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        started.set()
        await eventually(lambda: _true(bool(cancels)))
        await holder["c"].send(
            Finished(task_id=job.task_id, run_id=job.run_id, result=run_result(job.task_id, TaskStatus.cancelled))
        )

    connection = runner(config, key, on_run, cancels=cancels)
    holder["c"] = connection
    async with connection:
        await asyncio.wait_for(started.wait(), timeout=20)
        await env.store.update_task(task_id, status=TaskStatus.running_agent)  # as the machine's first event would
        await env.store.request_cancel(task_id)
        await eventually(lambda: _true(bool(cancels)))
        await eventually(lambda: _is(env, task_id, TaskStatus.cancelled))
    assert cancels == [task_id]


async def test_a_machine_that_disconnects_gives_its_task_back(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    started = asyncio.Event()

    async def on_run(_job: RunJob) -> None:
        started.set()

    connection = runner(config, key, on_run)
    await connection.open()
    await asyncio.wait_for(started.wait(), timeout=20)
    await env.store.update_task(task_id, status=TaskStatus.running_agent)
    await connection.close()
    await eventually(lambda: _is(env, task_id, TaskStatus.queued), within=45)
    # It starts again when the machine is back.
    again = asyncio.Event()

    async def on_run_again(job: RunJob) -> None:
        if job.task_id == task_id:
            again.set()

    async with runner(config, key, on_run_again):
        await asyncio.wait_for(again.wait(), timeout=20)


async def test_revoking_a_machine_cuts_it_off_and_fails_its_task(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    started = asyncio.Event()

    async def on_run(_job: RunJob) -> None:
        started.set()

    connection = runner(config, key, on_run)
    await connection.open()
    await asyncio.wait_for(started.wait(), timeout=20)
    revoked_at = asyncio.get_running_loop().time()
    await env.store.revoke_machine(machine.id, owner="u1")
    await asyncio.wait_for(connection.closed.wait(), timeout=15)
    assert connection.bye is not None and connection.bye.code == "revoked"
    assert asyncio.get_running_loop().time() - revoked_at < 0.9  # at once, not at the next heartbeat (1 s here)
    await eventually(lambda: _is(env, task_id, TaskStatus.failed), within=45)
    record = await env.store.get_task(task_id)
    assert record is not None and record.error is not None and record.error.code == "machine_revoked"


async def test_run_id_takes_a_queued_cloud_task_and_only_that_one(env: Env) -> None:
    config, key, machine = await env.machine()
    first = await env.task(runs_on=machine.id)
    wanted = await env.task()
    got: list[str] = []

    async def on_run(job: RunJob) -> None:
        got.append(job.task_id)

    async with runner(config, key, on_run, only_task=wanted) as connection:
        taken = await connection.call("task_take", {"task_id": wanted})
        assert taken["task"]["machine_id"] == machine.id
        await eventually(lambda: _true(bool(got)))
        await asyncio.sleep(1.5)
    assert got == [wanted]
    assert await status_of(env, first) is TaskStatus.queued


async def test_run_id_of_a_task_already_meant_for_the_machine_is_not_refused(env: Env) -> None:
    """Its job may be claimed the moment the machine connects, before the command asks to take it."""
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    started = asyncio.Event()

    async def on_run(_job: RunJob) -> None:
        started.set()

    async with runner(config, key, on_run, only_task=task_id) as connection:
        await asyncio.wait_for(started.wait(), timeout=20)
        taken = await connection.call("task_take", {"task_id": task_id})
        assert taken["task"]["id"] == task_id


# ------------------------------------------------------------------------------------------------------------ installer


async def test_the_installer_and_its_package_index(env: Env) -> None:
    async with httpx.AsyncClient(base_url=env.url) as http:
        script = await http.get("/install.sh")
        assert script.status_code == 200
        assert f"GATEWAY={env.url}" in script.text
        assert '--index "codefactory=$GATEWAY/dist/simple/"' in script.text
        projects = await http.get("/dist/simple/")
        assert 'href="codefactory-machine/"' in projects.text
        page = await http.get("/dist/simple/codefactory-machine/")
        digest = hashlib.sha256(b"wheel bytes").hexdigest()
        assert f"codefactory_machine-0.1.0-py3-none-any.whl#sha256={digest}" in page.text
        assert '--constraints "$GATEWAY/dist/constraints.txt"' in script.text
        assert (await http.get("/dist/constraints.txt")).text == "httpx==0.28.1\n"
        wheel = await http.get("/dist/files/codefactory_machine-0.1.0-py3-none-any.whl")
        assert wheel.content == b"wheel bytes"
        for bad in ("/dist/files/..%2Fsecret.whl", "/dist/files/.hidden.whl", "/dist/simple/Bad_Name/"):
            assert (await http.get(bad)).status_code == 404


# ------------------------------------------------------------------------------------------------------------ helpers


def _delivery(task_id: str, *, branch: str | None = None) -> Any:
    """The delivery the task's own runner would make: on the branch Code Factory chose for it."""
    from codefactory.repo.delivery import default_branch

    return delivery_for(task_id).model_copy(update={"branch": branch or default_branch("Add dark mode", task_id)})


async def _is(env: Env, task_id: str, status: TaskStatus) -> bool:
    return await status_of(env, task_id) is status


async def _true(value: bool) -> bool:
    return value


# ------------------------------------------------------------------------------------------------ machine side


async def test_the_codefactory_command_runs_a_task_through_to_approval(env: Env, tmp_path: Path) -> None:
    """The machine's own side: the real TaskRunner on the machine (with a scripted agent and a fake sandbox), its
    events, token, bundle and result going through the gateway."""
    from codefactory.agent.testing import LocalAgentWorkspace, Script, ScriptedAgentEngine
    from codefactory.machine.executor import MachineExecutor
    from codefactory.machine.remote import RemoteBroker
    from codefactory.repo import RepoBaseline
    from codefactory.sandbox.testing import FakeSandboxProvider

    config, key, machine = await env.machine()
    spec = github_spec(new_id())
    spec = spec.model_copy(
        update={"runs_on": machine.id, "checks": [], "repo": spec.repo.model_copy(update={"base_branch": "main"})}
    )
    task_id = (await env.store.create_task(spec, owner="u1", title="Hello")).id

    class TokenThenFixture:
        """Asks the gateway for the clone token, as a GitHub clone would, then makes a small repository."""

        def __init__(self, broker: RemoteBroker) -> None:
            self.broker = broker

        async def materialize(self, target: Any, *, workdir: str) -> RepoBaseline:
            await self.broker.repo_token(user_id="x", connection_id="x", repository="x", access="push")
            await target.upload(b"# fixture\n", f"{workdir}/README.md")
            done = await target.execute(
                "git init -q -b main && git add -A && git -c user.name=cf -c user.email=cf@localhost "
                "commit -q -m base && git rev-parse HEAD"
            )
            return RepoBaseline(workdir=workdir, baseline_sha=done.stdout.strip().splitlines()[-1], had_git=True)

    async def write_hello(ws: Any) -> None:
        await ws.upload(b"hello\n", f"{ws.workdir}/HELLO.md")

    engine = ScriptedAgentEngine(
        Script(act=write_hello, summary="Added HELLO.md"),
        workspace_factory=lambda workdir: LocalAgentWorkspace(tmp_path / "sandbox", workdir=workdir),
    )
    runs = tmp_path / "machine-runs"
    executor = MachineExecutor(
        settings=Settings(_env_file=None, artifacts_dir=runs),  # pyright: ignore[reportCallIssue]
        sandboxes=FakeSandboxProvider(),
        engine=engine,
        mode="host",
        runs_dir=runs,
        machine_id="laptop",
        repo_sources=lambda connection, task: lambda _spec: TokenThenFixture(RemoteBroker(connection, task)),
    )
    connection = runner(config, key, executor.on_run, mode="host")
    executor.bind(connection)
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.awaiting_approval), within=30)
    record = await env.store.get_task(task_id)
    assert record is not None and record.delivery is not None and record.result is not None
    assert record.result.summary == "Added HELLO.md"
    bundle = await env.deps.artifacts.read_bytes(task_id, "delivery.bundle")
    assert bundle.startswith(b"# v2 git bundle") or bundle.startswith(b"# v3 git bundle")
    assert b"diff" in await env.deps.artifacts.read_bytes(task_id, "diff.patch")
    statuses = [e.data.get("status") for e in await env.store.list_events(task_id) if e.kind is TaskEventKind.status]
    assert "preparing_repo" in statuses and "running_agent" in statuses
    assert env.broker.calls and env.broker.calls[0]["access"] == "pull"
    assert not (runs / task_id).exists()  # nothing of the task stays on the machine


def test_address_keys_group_ipv6_hosts_and_keep_ipv4() -> None:
    from codefactory.worker.machines.app import address_key

    assert address_key("203.0.113.7") == "203.0.113.7"
    assert address_key("2001:db8::1") == address_key("2001:db8::ffff") == "2001:db8::/64"
    assert address_key("::ffff:203.0.113.7") == "203.0.113.7"
    assert address_key("::1") == "::1"
    assert address_key("not-an-ip") == "not-an-ip"


async def test_a_machine_gets_a_few_command_connections_at_once(env: Env) -> None:
    config, key, _ = await env.machine()
    open_ones = [client(config, key) for _ in range(4)]
    for connection in open_ones:
        await connection.open()
    with pytest.raises(ConnectError, match="Too many"):
        await client(config, key).open()
    for connection in open_ones:
        await connection.close()
    await asyncio.sleep(0.3)
    async with client(config, key) as again:
        await again.call("whoami")


async def test_a_run_gets_one_model_token_and_one_github_token(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    seen: dict[str, Any] = {}
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        c = holder["c"]
        first = await c.call("github_token", {"task_id": job.task_id})
        second = await c.call("github_token", {"task_id": job.task_id})
        seen["same_token"] = first["token"] == second["token"]
        await c.call("model_grant", {"task_id": job.task_id})
        try:
            await c.call("model_grant", {"task_id": job.task_id})
        except CallFailed as error:
            seen["second_grant"] = error.code
        await c.send(
            Events(
                task_id=job.task_id,
                run_id=job.run_id,
                events=[event(job.task_id, job.first_seq + 5, TaskStatus.running_agent)],
            )
        )
        await c.send(
            Finished(task_id=job.task_id, run_id=job.run_id, result=run_result(job.task_id, TaskStatus.failed))
        )

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))
    assert seen == {"same_token": True, "second_grant": "already_granted"}
    assert len(env.broker.calls) == 1
    assert await env.store.list_events(task_id) == []  # an event out of sequence is refused, not stored


async def test_events_past_the_limit_are_not_stored_and_the_task_still_ends(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import codefactory.worker.machines.session as session_module

    monkeypatch.setattr(session_module, "MAX_EVENTS_PER_RUN", 3)
    monkeypatch.setattr(session_module, "RUNNER_EVENTS", 2)
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        seq = job.first_seq
        for batch in (4, 4, 4):  # the limit falls into the second batch; the third must still be in order
            events = [event(job.task_id, seq + n, TaskStatus.running_agent) for n in range(batch)]
            await holder["c"].send(Events(task_id=job.task_id, run_id=job.run_id, events=events))
            seq += batch
        await holder["c"].send(
            Finished(task_id=job.task_id, run_id=job.run_id, result=run_result(job.task_id, TaskStatus.failed))
        )

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))
        assert not connection.closed.is_set(), "events past the limit are dropped, not held against the machine"
    assert len(await env.store.list_events(task_id)) == 5


async def test_a_machine_that_never_starts_its_task_is_dropped_and_the_task_requeued(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine that lost a task (a crash between receiving and starting it) must not hold it forever."""
    import codefactory.worker.machines.session as session_module

    monkeypatch.setattr(session_module, "START_TIMEOUT_S", 1.0)
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    got = asyncio.Event()

    async def swallow(_job: RunJob) -> None:
        got.set()  # and never reports anything

    connection = runner(config, key, swallow)
    await connection.open()
    await asyncio.wait_for(got.wait(), timeout=20)
    await asyncio.wait_for(connection.closed.wait(), timeout=15)
    assert connection.bye is not None and connection.bye.code == "protocol_error"
    await eventually(lambda: _is(env, task_id, TaskStatus.queued), within=45)
    await connection.close()


async def test_a_task_that_keeps_taking_its_machine_down_stops_after_a_few_starts(env: Env) -> None:
    """Each start pays for the model: a task whose machine disappears every time must not run forever."""
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    starts = 0
    while await status_of(env, task_id) is not TaskStatus.failed:
        started = asyncio.Event()

        async def on_run(_job: RunJob, started: asyncio.Event = started) -> None:
            started.set()

        connection = runner(config, key, on_run)
        await connection.open()
        waiting = asyncio.create_task(started.wait())
        failed = asyncio.create_task(eventually(lambda: _is(env, task_id, TaskStatus.failed), within=20))
        await asyncio.wait({waiting, failed}, return_when=asyncio.FIRST_COMPLETED)
        if waiting.done():
            starts += 1
            await env.store.update_task(task_id, status=TaskStatus.running_agent)
        waiting.cancel()
        failed.cancel()
        await connection.close()
        await eventually(lambda: _any(env, task_id, {TaskStatus.queued, TaskStatus.failed}), within=20)
        assert starts <= 6
    record = await env.store.get_task(task_id)
    assert record is not None and record.error is not None and record.error.code == "machine_lost_repeatedly"
    assert starts == 5


async def _any(env: Env, task_id: str, statuses: set[TaskStatus]) -> bool:
    return await status_of(env, task_id) in statuses


async def test_a_busy_machine_gets_the_task_again_later_and_it_does_not_count(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine still stopping one task turned the next ones away, and each of them failed for good."""
    import codefactory.worker.machines.session as session_module
    from codefactory.contracts import ErrorInfo

    monkeypatch.setattr(session_module, "BUSY_RETRY_S", 0.2)
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}
    offers = 0

    async def on_run(job: RunJob) -> None:
        nonlocal offers
        offers += 1
        result = run_result(job.task_id, TaskStatus.failed)
        if offers <= 7:  # more than the 5 starts a task gets: being turned away is not a start
            result = result.model_copy(update={"error": ErrorInfo(code="machine_busy", message="busy")})
        await holder["c"].send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed), within=30)
    assert offers == 8
    record = await env.store.get_task(task_id)
    assert record is not None and record.error is not None and record.error.code != "machine_busy"


@pytest.mark.parametrize("took", ["model_grant", "github_token", "event"])
async def test_a_machine_that_took_something_was_not_busy(env: Env, monkeypatch: pytest.MonkeyPatch, took: str) -> None:
    """Each start has a model budget of its own, and being busy is no start: a machine that spent its budget and then
    said so was offered the task again, 40 budgets in 20 minutes."""
    import codefactory.worker.machines.session as session_module
    from codefactory.contracts import ErrorInfo

    monkeypatch.setattr(session_module, "BUSY_RETRY_S", 0.05)
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}
    offers = 0

    async def on_run(job: RunJob) -> None:
        nonlocal offers
        offers += 1
        if took == "event":
            said = [event(job.task_id, job.first_seq, TaskStatus.running_agent)]
            await holder["c"].send(Events(task_id=job.task_id, run_id=job.run_id, events=said))
        else:
            await holder["c"].call(cast(Any, took), {"task_id": job.task_id})
        busy = ErrorInfo(code="machine_busy", message="busy")
        result = run_result(job.task_id, TaskStatus.failed).model_copy(update={"error": busy})
        await holder["c"].send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))
        await asyncio.sleep(0.3)
    record = await env.store.get_task(task_id)
    assert offers == 1 and record is not None and record.error is not None
    assert record.error.code == "machine_bad_result"


async def test_a_machine_cannot_say_it_is_busy_while_it_waits_for_its_github_token(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked for, answered "busy" before GitHub did, and nothing was counted: a new token every five seconds, out of
    the limits all users share."""
    import codefactory.worker.machines.session as session_module
    from codefactory.contracts import ErrorInfo

    monkeypatch.setattr(session_module, "BUSY_RETRY_S", 0.05)
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}
    asking: list[asyncio.Task[Any]] = []
    ask, begun = env.broker.repo_token, asyncio.Event()

    async def slow(**asked: str) -> GitToken:
        begun.set()
        await asyncio.sleep(0.2)
        return await ask(**asked)

    monkeypatch.setattr(env.broker, "repo_token", slow)

    async def on_run(job: RunJob) -> None:
        asking.append(asyncio.create_task(holder["c"].call("github_token", {"task_id": job.task_id})))
        await begun.wait()
        busy = ErrorInfo(code="machine_busy", message="busy")
        result = run_result(job.task_id, TaskStatus.failed).model_copy(update={"error": busy})
        await holder["c"].send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))
        await asyncio.sleep(0.5)
    assert len(env.broker.calls) == 1
    for task in asking:
        with contextlib.suppress(CallFailed, ConnectError):
            await task


async def test_a_command_does_not_make_its_machine_look_online(env: Env) -> None:
    """``codefactory status`` in the morning, and for the next minutes tasks went to a machine that took none."""
    config, key, machine = await env.machine()
    async with client(config, key) as connection:
        await connection.call("whoami")
        await asyncio.sleep(1.2)  # a heartbeat
    seen = await env.store.get_machine(machine.id)
    assert seen is not None and seen.last_seen_at is None and seen.mode is None

    async def on_run(_: RunJob) -> None: ...

    async with runner(config, key, on_run):
        await eventually(lambda: _seen(env, machine.id))
        async with client(config, key) as connection:
            await connection.call("whoami")
    seen = await env.store.get_machine(machine.id)
    assert seen is not None and seen.mode == "docker" and seen.version == "test"


async def _seen(env: Env, machine_id: str) -> bool:
    machine = await env.store.get_machine(machine_id)
    return machine is not None and machine.last_seen_at is not None


async def test_an_app_that_ended_leaves_the_tasks_card(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its link stayed for hours, and the port behind it could be another app's by then."""
    import codefactory.worker.machines.session as session_module

    config, key, machine = await env.machine()
    app = LocalApp(
        port=5173,
        title="Portfolio",
        url="http://app-0123456789abcdef.localhost:55012/",
        ends_at=datetime.now(UTC) + timedelta(hours=3),
    )
    ids: list[str] = []
    for runs_on in (machine.id, machine.id, (await env.machine("u2"))[2].id):
        ids.append(await env.task(runs_on=runs_on))
        done = run_result(ids[-1], TaskStatus.succeeded).model_copy(update={"local_app": app})
        await env.store.update_task(ids[-1], status=TaskStatus.succeeded, result=done)

    async def links() -> list[bool]:
        records = [await env.store.get_task(i) for i in ids]
        return [r is not None and r.result is not None and r.result.local_app is not None for r in records]

    async def on_run(_: RunJob) -> None: ...

    async with client(config, key) as command:
        with pytest.raises(CallFailed, match="Only a machine that runs tasks"):
            await command.call("apps_running", {"task_ids": []})
    async with runner(config, key, on_run) as connection:
        await connection.call("apps_running", {"task_ids": []})
        assert await links() == [True, True, True], "one that ended moments ago may have been sent before this"
        monkeypatch.setattr(session_module, "APPS_SETTLE", timedelta(0))
        await connection.call("apps_running", {"task_ids": [ids[0], ids[2]]})
        assert await links() == [True, False, True]
        with pytest.raises(CallFailed):
            await connection.call("apps_running", {"task_ids": ["../x"]})
        await connection.call("apps_running", {"task_ids": []})
        assert await links() == [False, False, True], "another user's stay"


async def test_the_users_workspace_secrets_never_go_to_a_machine(env: Env) -> None:
    """They were decrypted and sent, though no machine may use them (its sandboxes have the open network)."""
    vault = Vault(SecretStr(Vault.generate_key()))
    await vault.put(env.store, owner="u1", repository="acme/web", name="DB_PASSWORD", value="hunter2-hunter2")
    config, key, machine = await env.machine()
    await env.task(runs_on=machine.id)
    seen: list[str] = []
    got = asyncio.Event()

    async def on_run(job: RunJob) -> None:
        seen.append(job.model_dump_json())
        got.set()

    async with runner(config, key, on_run):
        await asyncio.wait_for(got.wait(), 10)
    assert "hunter2" not in seen[0] and "DB_PASSWORD" not in seen[0]
    assert not any("vault" in f.name for f in fields(GatewayDeps))


async def test_what_an_earlier_run_still_says_does_not_count_for_the_new_one(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        stale = run_result(job.task_id, TaskStatus.cancelled)
        await holder["c"].send(Finished(task_id=job.task_id, run_id="f" * 16, result=stale))
        await asyncio.sleep(0.3)
        assert await status_of(env, task_id) is TaskStatus.queued
        await holder["c"].send(
            Finished(task_id=job.task_id, run_id=job.run_id, result=run_result(job.task_id, TaskStatus.failed))
        )

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))


async def test_a_machine_that_does_not_stop_a_task_loses_its_connection(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would keep the slot and turn every next task away; reconnecting makes it stop everything."""
    import codefactory.worker.machines.session as session_module

    monkeypatch.setattr(session_module, "CANCEL_WAIT_S", 0.5)
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    started = asyncio.Event()
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        first = event(job.task_id, job.first_seq, TaskStatus.running_agent)
        await holder["c"].send(Events(task_id=job.task_id, run_id=job.run_id, events=[first]))
        started.set()  # and never answers the cancel

    connection = runner(config, key, on_run)
    holder["c"] = connection
    await connection.open()
    await asyncio.wait_for(started.wait(), 20)
    await eventually(lambda: _is(env, task_id, TaskStatus.running_agent))
    await env.store.request_cancel(task_id)
    await asyncio.wait_for(connection.closed.wait(), 15)
    await eventually(lambda: _is(env, task_id, TaskStatus.cancelled))  # the user's cancel stands
    await connection.close()


async def test_a_planned_gateway_restart_does_not_use_up_a_tasks_starts(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    for _ in range(7):  # more than the 5 starts a task gets
        started = asyncio.Event()

        async def on_run(_job: RunJob, started: asyncio.Event = started) -> None:
            started.set()

        connection = runner(config, key, on_run)
        await connection.open()
        await asyncio.wait_for(started.wait(), 20)
        await env.gateway.hub.close_all()
        await asyncio.wait_for(connection.closed.wait(), 10)
        await connection.close()
        await eventually(lambda: _is(env, task_id, TaskStatus.queued), within=20)
        assert connection.bye is not None and connection.bye.code == "shutdown"


async def test_a_task_sent_into_a_breaking_connection_goes_back_to_the_queue(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It failed for good (internal_error) when the connection broke in the very moment it was sent."""
    from codefactory.worker.machines.session import MachineSession

    config, key, machine = await env.machine()
    real_send = MachineSession.send
    broken = asyncio.Event()

    async def send(self: MachineSession, message: Any) -> None:
        if isinstance(message, RunJob) and not broken.is_set():
            broken.set()
            raise ConnectionResetError
        await real_send(self, message)

    monkeypatch.setattr(MachineSession, "send", send)
    task_id = await env.task(runs_on=machine.id)

    async def ignore(_job: RunJob) -> None:
        return None

    connection = runner(config, key, ignore)
    await connection.open()
    await asyncio.wait_for(broken.wait(), 20)
    await asyncio.wait_for(connection.closed.wait(), 10)
    await eventually(lambda: _is(env, task_id, TaskStatus.queued), within=20)
    await asyncio.sleep(0.5)
    assert await status_of(env, task_id) is TaskStatus.queued
    await connection.close()


async def test_chunks_sent_at_once_never_mix_or_leave_files_behind(env: Env) -> None:
    """Every call is answered on its own: two chunks for the same place both once passed the check, the artifact held
    both, and one written after its upload had ended made a file nobody removed."""
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    codes: list[str] = []
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        c = holder["c"]

        async def put(offset: int, text: bytes, *, final: bool = False, name: str = "diff.patch") -> str:
            data = {"task_id": job.task_id, "name": name, "offset": offset, "data": base64.b64encode(text).decode()}
            try:
                await c.call("artifact_put", data | {"final": final})
            except CallFailed as error:
                return error.code
            return "ok"

        await put(0, b"a" * 1000)
        codes.extend(await asyncio.gather(*(put(1000, b"b" * 1000, final=i % 2 == 1) for i in range(12))))
        for _ in range(5):  # started again and again, and left unfinished when the run ends
            await asyncio.gather(put(0, b"x"), put(0, b"y"), put(1, b"z"), put(0, b"q", name="previews/a.png"))
        await c.send(
            Finished(task_id=job.task_id, run_id=job.run_id, result=run_result(job.task_id, TaskStatus.failed))
        )

    connection = runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await eventually(lambda: _is(env, task_id, TaskStatus.failed))
    assert codes.count("ok") <= 2 and set(codes) <= {"ok", "bad_offset"}, codes  # one, or one and the one after it
    stored = env.deps.artifacts.location(task_id)
    patch = Path(stored) / "diff.patch"
    if patch.exists():
        assert patch.read_bytes() in (b"a" * 1000 + b"b" * 1000, b"a" * 1000 + b"b" * 1000 + b"z")
    assert list(env.deps.uploads_dir.glob("*")) == []


def test_unfinished_uploads_of_a_killed_gateway_are_removed(tmp_path: Path) -> None:
    old, fresh, other = tmp_path / "a.part", tmp_path / "b.part", tmp_path / "keep.txt"
    for path in (old, fresh, other):
        path.write_text("x")
    long_ago = time.time() - 2 * 3600
    os.utime(old, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    assert drop_abandoned_uploads(tmp_path) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b.part", "keep.txt"]
    assert drop_abandoned_uploads(tmp_path / "missing") == 0


async def test_requests_of_a_connection_that_just_closed_are_dropped_quietly(env: Env) -> None:
    config, key, _ = await env.machine()
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        for _ in range(5):
            connection = client(config, key)
            await connection.open()
            for i in range(40):
                await connection.send(Call(id=i, method="tasks_list"))
            await connection.close()
        await asyncio.sleep(0.2)
    assert not [str(w.message) for w in seen if "never awaited" in str(w.message)]


@pytest.mark.parametrize("piece", [b"\x89\x80\0\0\0\0", b"\x8a\x80\0\0\0\0", b"\x00\x80\0\0\0\0", b"\x81\x80\0\0\0\0"])
async def test_a_flood_of_frames_ends_the_connection_and_holds_nobody_up(env: Env, piece: bytes) -> None:
    """Pings, pongs and empty pieces are no messages: the limit on messages never saw them."""
    connections = [await asyncio.open_connection("127.0.0.1", int(env.url.rsplit(":", 1)[1])) for _ in range(4)]
    for reader, writer in connections:
        writer.write(
            b"GET /v1/machines/connect HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\n\r\n"
        )
        await asyncio.wait_for(reader.readuntil(b"server_url"), 5)
        writer.write((b"\x01\x80\0\0\0\0" if piece[0] == 0 else b"") + piece * 100_000)
    began = asyncio.get_running_loop().time()
    async with httpx.AsyncClient(base_url=env.url, timeout=10) as http:
        assert (await http.get("/healthz")).status_code == 200
    assert asyncio.get_running_loop().time() - began < 1.0
    for reader, writer in connections:  # ended long before the five seconds a stranger has
        with contextlib.suppress(ConnectionError):
            await asyncio.wait_for(reader.read(), 3)
        writer.close()


async def test_a_machine_may_send_all_the_messages_it_has(env: Env) -> None:
    """What a busy machine sends (many small messages at once) stays below the limit on frames."""
    config, key, _ = await env.machine()
    async with client(config, key) as connection:
        for _ in range(20):
            await asyncio.gather(*(connection.call("whoami", {}) for _ in range(50)))
        assert (await connection.call("whoami", {}))["machine"]["name"] == "laptop"

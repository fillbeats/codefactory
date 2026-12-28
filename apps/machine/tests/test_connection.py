"""A machine and a server of another version (D-44): what is new is ignored, what cannot be read is handed back."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from codefactory.contracts import AgentProfile, GitHubRepoSource, ModelRef, TaskSpec
from codefactory.contracts.machines import Challenge, Reply, RunJob, Welcome
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import MachineConfig
from codefactory.machine.connection import GatewayConnection
from codefactory.machine.executor import OUTDATED, failed_result

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"
RUN = "0123456789abcdef"


def run_job() -> dict[str, Any]:
    spec = TaskSpec(id=TASK, prompt="x", repo=GitHubRepoSource(repository="acme/web", user_id="u", connection_id="c"))
    profile = AgentProfile(name="p", model=ModelRef(model="m"))
    return RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec, profile=profile).model_dump(mode="json")


class NewerServer:
    """A gateway one version ahead: every message carries fields this version does not know."""

    def __init__(self) -> None:
        self.url = ""
        self.to_send: list[dict[str, Any] | str] = []
        self.received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def handle(self, ws: ServerConnection) -> None:
        challenge = Challenge(nonce="n" * 40, server_url=self.url).model_dump(mode="json")
        await ws.send(json.dumps(challenge | {"region": "new"}))
        await ws.recv()
        welcome = Welcome(machine_id="m", name="laptop", heartbeat_s=5, server_version="99", sandbox_image="i:1")
        await ws.send(json.dumps(welcome.model_dump(mode="json") | {"features": ["x"]}))
        for message in self.to_send:
            await ws.send(message if isinstance(message, str) else json.dumps(message))
        async for text in ws:
            message = json.loads(text)
            await self.received.put(message)
            if message["type"] == "call":
                await ws.send(Reply(id=message["id"], ok=True, data={"fine": True}).model_dump_json())


@pytest.fixture
async def server() -> AsyncIterator[NewerServer]:
    found = NewerServer()
    async with serve(found.handle, "127.0.0.1", 0) as listening:
        port = next(iter(listening.sockets)).getsockname()[1]
        found.url = f"http://127.0.0.1:{port}"
        yield found


def connection(server: NewerServer, **handlers: Any) -> GatewayConnection:
    config = MachineConfig(
        server="http://localhost:3000", gateway_url=server.url, machine_id="m-1", machine_name="l", fingerprint="f"
    )
    return GatewayConnection(
        config, MachineKey.generate(), role="runner", version="1", platform="test", mode="docker", slots=1, **handlers
    )


async def test_new_optional_fields_of_a_newer_server_are_ignored(server: NewerServer) -> None:
    job = run_job()
    job["priority"] = "high"
    job["spec"]["new_option"] = True
    job["profile"]["model"]["new_price"] = 1
    server.to_send = [job]
    got: asyncio.Queue[RunJob] = asyncio.Queue()
    async with connection(server, on_run=got.put) as machine:
        assert machine.welcome is not None and machine.welcome.git_url == "https://github.com"
        assert (await asyncio.wait_for(got.get(), 5)).task_id == TASK


async def test_a_task_it_cannot_read_is_handed_back_and_the_connection_stays(server: NewerServer) -> None:
    job = run_job()
    job["spec"]["repo"] = {"kind": "gitlab", "project": "acme/web"}
    server.to_send = [job, {"type": "a-new-kind-of-message"}, "not json"]
    refused: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    async def on_unreadable(task_id: str, run_id: str) -> None:
        await refused.put((task_id, run_id))

    async with connection(server, on_unreadable=on_unreadable) as machine:
        assert await asyncio.wait_for(refused.get(), 5) == (TASK, RUN)
        assert await machine.call("whoami") == {"fine": True}
        assert not machine.closed.is_set() and refused.empty()


async def test_ignoring_fields_never_loosens_what_a_machine_runs(server: NewerServer) -> None:
    """The machine's own rules hold for a message with extra fields: a local folder is still refused."""
    job = run_job()
    job["spec"]["repo"] = {"kind": "local", "path": "/Users/me/.ssh", "extra": 1}
    path_like = run_job() | {"task_id": "../../home"}
    server.to_send = [job, path_like]
    ran: list[RunJob] = []
    refused: list[str] = []

    async def on_run(found: RunJob) -> None:
        ran.append(found)

    async def on_unreadable(task_id: str, _run_id: str) -> None:
        refused.append(task_id)

    async with connection(server, on_run=on_run, on_unreadable=on_unreadable) as machine:
        await machine.call("whoami")
        await asyncio.sleep(0.05)
    assert ran == [] and refused == [TASK]


def test_the_outdated_answer_tells_the_user_what_to_do() -> None:
    result = failed_result(TASK, OUTDATED, "")
    assert result.error is not None and "Update it" in result.error.message

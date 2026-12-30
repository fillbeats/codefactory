"""``codefactory logs --follow``: it goes on when the connection to Code Factory comes back."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from codefactory.contracts import ErrorInfo
from codefactory.contracts.machines import Bye, Challenge, Reply, Welcome
from codefactory.core.machine_keys import MachineKey
from codefactory.machine import cli
from codefactory.machine.config import MachineConfig, MachineHome
from codefactory.machine.connection import CallFailed, ConnectError

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"


class Gateway:
    """Answers ``task_get`` from ``steps``: each entry is one answer, or how this connection ends."""

    def __init__(self, steps: list[Any]) -> None:
        self.url, self.steps, self.asked, self.connects = "", steps, list[int](), 0

    async def handle(self, ws: ServerConnection) -> None:
        self.connects += 1
        await ws.send(Challenge(nonce="n" * 40, server_url=self.url).model_dump_json())
        await ws.recv()
        if self.steps and isinstance(self.steps[0], Bye):
            await ws.send(self.steps.pop(0).model_dump_json())
            return
        welcome = Welcome(machine_id="m", name="laptop", heartbeat_s=5, server_version="1", sandbox_image="i:1")
        await ws.send(welcome.model_dump_json())
        async for text in ws:
            call = json.loads(text)
            self.asked.append(call["params"]["after_seq"])
            step = self.steps.pop(0)
            if step == "gone":
                return
            if isinstance(step, ErrorInfo):
                await ws.send(Reply(id=call["id"], ok=False, error=step).model_dump_json())
                continue
            status, numbers = step
            events = [
                {"seq": n, "at": "2026-12-30T05:00:00Z", "kind": "command", "summary": f"step {n}"} for n in numbers
            ]
            data = {"task": {"status": status, "pr_url": None}, "events": events}
            await ws.send(Reply(id=call["id"], ok=True, data=data).model_dump_json())


@pytest.fixture
async def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Gateway]:
    found = Gateway([])
    real = asyncio.sleep

    async def soon(seconds: float) -> None:
        await real(min(seconds, 0.01))

    monkeypatch.setattr(asyncio, "sleep", soon)
    monkeypatch.setenv("CODEFACTORY_HOME", str(tmp_path))
    monkeypatch.delenv("CODEFACTORY_GATEWAY", raising=False)
    async with serve(found.handle, "127.0.0.1", 0) as listening:
        port = next(iter(listening.sockets)).getsockname()[1]
        found.url = f"http://127.0.0.1:{port}"
        config = MachineConfig(
            server="http://localhost:3000", gateway_url=found.url, machine_id="m-1", machine_name="l", fingerprint="f"
        )
        MachineHome.default().save(config, MachineKey.generate())
        yield found


async def test_following_goes_on_after_the_last_step_shown(
    gateway: Gateway, capsys: pytest.CaptureFixture[str]
) -> None:
    away = ErrorInfo(code="internal_error", message="The gateway failed.")
    gateway.steps += [("running", [1, 2]), "gone", ("running", [3]), away, "gone", ("succeeded", [4])]
    assert await cli._logs(TASK, True) == 0  # pyright: ignore[reportPrivateUsage]
    shown = capsys.readouterr()
    steps = [line.split()[-1] for line in shown.out.splitlines() if "step" in line]
    assert steps == ["1", "2", "3", "4"], "each once"
    assert gateway.asked == [0, 2, 2, 3, 3, 3] and "Status: succeeded" in shown.out
    assert shown.err.count("Trying again") == 2 and shown.err.count("Connected again.") == 2


async def test_a_removed_machine_does_not_try_again(gateway: Gateway) -> None:
    gateway.steps += [("running", [1]), "gone", Bye(code="revoked", message="This machine was removed.")]
    with pytest.raises(ConnectError, match="removed"):
        await cli._logs(TASK, True)  # pyright: ignore[reportPrivateUsage]
    assert gateway.connects == 2


@pytest.mark.parametrize("follow", [True, False])
async def test_the_first_look_fails_at_once(gateway: Gateway, follow: bool) -> None:
    gateway.steps += [ErrorInfo(code="not_found", message="No such task.")]
    with pytest.raises(CallFailed, match="No such task"):
        await cli._logs(TASK, follow)  # pyright: ignore[reportPrivateUsage]
    gateway.steps += ["gone"]
    with pytest.raises(ConnectError):
        await cli._logs(TASK, follow)  # pyright: ignore[reportPrivateUsage]
    assert gateway.connects == 2

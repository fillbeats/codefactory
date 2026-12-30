"""How a machine runs its tasks (Docker or not), what it removes when it starts, and network errors in plain words."""

from __future__ import annotations

import os
import socket
import ssl
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import websockets

from codefactory.contracts.machines import sandbox_owner
from codefactory.core import ConfigError
from codefactory.machine import runtime
from codefactory.machine.reasons import plain_reason
from codefactory.sandbox import DockerSandboxProvider, SandboxInfo

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"


def refused_with(status: int) -> Exception:
    return websockets.exceptions.InvalidStatus(cast(Any, SimpleNamespace(status_code=status)))


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (TimeoutError(), "no answer in time"),
        (ConnectionRefusedError(), "nothing answers there"),
        (socket.gaierror(8, "nodename nor servname provided"), "the address is not known"),
        (ssl.SSLError(1, "bad"), "the secure connection failed"),
        (refused_with(429), "it is too busy right now"),
        (refused_with(503), "it is too busy right now"),
        (refused_with(404), "it answered HTTP 404"),
        (httpx.ReadTimeout("x"), "no answer in time"),
        (httpx.ConnectError("[Errno 61] Connection refused"), "nothing answers there"),
        (httpx.ConnectError("All connection attempts failed"), "nothing answers there"),
        (httpx.ConnectError("[Errno 8] nodename nor servname provided"), "the address is not known"),
        (httpx.ConnectError("Temporary failure in name resolution"), "the address is not known"),
        (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"), "the secure connection"),
        (OSError(51, "Network is unreachable"), "network is unreachable"),
        (RuntimeError("secret detail"), "RuntimeError"),
    ],
)
def test_why_a_connection_failed_is_said_in_plain_words(error: Exception, said: str) -> None:
    assert plain_reason(error).startswith(said)


@pytest.mark.parametrize(
    ("asked", "docker", "in_image", "mode"),
    [
        (None, True, False, "docker"),
        (None, True, True, "host"),
        (None, False, True, "host"),
        (None, False, False, "no_mode"),
        ("docker", True, False, "docker"),
        ("docker", False, False, "docker_unavailable"),
        ("host", True, False, "host"),
    ],
)
async def test_where_tasks_run(
    monkeypatch: pytest.MonkeyPatch, asked: Any, docker: bool, in_image: bool, mode: str
) -> None:
    """Never on the computer itself unless that was asked for."""

    def connect() -> Any:
        if not docker:
            raise ConnectionRefusedError
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(runtime, "connect", connect)
    monkeypatch.setenv(runtime.ISOLATED_ENV, "1" if in_image else "")
    if mode in ("docker", "host"):
        assert await runtime.pick_mode(asked) == mode
        return
    with pytest.raises(ConfigError) as caught:
        await runtime.pick_mode(asked)
    assert caught.value.code == mode


@pytest.mark.parametrize("error", [FileNotFoundError("/bin/sh"), subprocess.TimeoutExpired("sh", 60)])
def test_a_firewall_that_cannot_be_set_stops_the_start(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def run(*_a: Any, **_k: Any) -> Any:
        raise error

    monkeypatch.setattr(runtime, "_private_network_blocked", False)
    monkeypatch.setattr("codefactory.machine.runtime.subprocess.run", run)
    for _ in range(2):  # and it stays so: a failure is not remembered as done
        with pytest.raises(ConfigError) as caught:
            runtime.block_private_network([])
        assert caught.value.code == "private_network_open"


async def test_docker_is_tidied_of_old_caches_and_helpers_of_a_killed_command() -> None:
    """Only Code Factory's own computers did it. On a user's each repository's package cache stayed for good."""
    now = datetime.now(UTC)
    did: list[str] = []

    class Docker(DockerSandboxProvider):
        def __init__(self) -> None: ...

        async def list(self, *, owner: str | None = None) -> Any:
            def one(name: str, owner: str | None, minutes: int | None) -> SandboxInfo:
                ends = None if minutes is None else now + timedelta(minutes=minutes)
                return SandboxInfo(name, "docker", "created", "i:1", owner, None, None, None, ends, {})

            return [one("left", None, -1), one("busy", None, 5), one("task", "machine-m1", -1), one("odd", None, None)]

        async def destroy(self, sandbox_id: str) -> None:
            did.append(sandbox_id)

        async def drop_old_caches(self) -> list[str]:
            did.append("caches")
            return []

    here = runtime.MachineRuntime(mode="docker", settings=cast(Any, None), sandboxes=Docker(), engine=cast(Any, None))
    await runtime.tidy_docker(here)
    assert did == ["left", "caches"]


async def test_what_an_earlier_run_left_is_removed_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs, outside = tmp_path / "runs", tmp_path / "mine"
    for folder in (runs / TASK, runs / ".notes", outside):
        folder.mkdir(parents=True)
        (folder / "a.txt").write_text("x")
    linked = "01a2be15-0000-72f1-9734-b0f3bbe01729"
    os.symlink(outside, runs / linked)
    destroyed: list[str] = []
    asked: list[str] = []

    class Docker(DockerSandboxProvider):
        def __init__(self) -> None: ...

        async def list(self, *, owner: str | None = None) -> Any:
            asked.append(str(owner))
            return [SimpleNamespace(id="s1"), SimpleNamespace(id="s2")]

        async def destroy(self, sandbox_id: str) -> None:
            destroyed.append(sandbox_id)

    here = runtime.MachineRuntime(mode="docker", settings=cast(Any, None), sandboxes=Docker(), engine=cast(Any, None))
    owner = sandbox_owner("m1")
    await runtime.sweep_leftovers(here, owner=owner, runs_dir=runs)
    assert asked == [owner] and destroyed == ["s1", "s2"]
    assert not (runs / TASK).exists() and (runs / ".notes" / "a.txt").exists()
    assert (outside / "a.txt").exists(), "a link in the folder led out of it"

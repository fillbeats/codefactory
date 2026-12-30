"""What a machine that means harm, or one that is broken, can do to the gateway and to everybody else on it (D-60):
one that does not read, sends too much, or was removed. All against a real gateway on a real socket."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import socket
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import websockets
from websockets.asyncio.client import ClientConnection

from codefactory.contracts import TaskEvent, TaskEventKind, TaskStatus
from codefactory.contracts.machines import CONNECT_PATH, Call, Events, Finished, Machine, RunJob, auth_message
from codefactory.core.machine_keys import MachineKey
from codefactory.core.websockets import LEDGER
from codefactory.machine import cli
from codefactory.machine.config import MachineHome
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
from codefactory.runner.results import FILES_BYTES, SUMMARY_CHARS, fit_result
from codefactory.worker.machines import session
from codefactory.worker.reaper import Reaper

from .fakes import delivery_for, run_result
from .gateway_env import Env, client, event, eventually, has_status, runner, status_of

MIB = 1024 * 1024


async def deaf_machine(env: Env, key: MachineKey, machine: Machine) -> ClientConnection:
    """A connection of this machine that asks for far more than fits on the way, and then reads nothing."""
    task_id = await env.task()
    await env.deps.artifacts.write_bytes(task_id, "diff.patch", b"x" * 4 * MIB)
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)  # little is on its way unread
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", int(env.url.rsplit(":", 1)[1])))
    url = f"{env.url.replace('http', 'ws')}{CONNECT_PATH}"
    ws = await websockets.connect(url, sock=sock, max_queue=1, max_size=None, ping_interval=None)
    nonce = json.loads(await ws.recv())["nonce"]
    signature = key.sign(auth_message(server_url=env.url, machine_id=machine.id, nonce=nonce))
    auth = {"type": "auth", "machine_id": machine.id, "role": "client", "version": "9", "platform": "linux"}
    await ws.send(json.dumps(auth | {"signature": signature}))
    assert json.loads(await ws.recv())["type"] == "welcome"
    for n in range(16):
        await say(ws, n, "artifact_get", task_id=task_id, name="diff.patch", offset=0)
    connection = env.gateway.hub.sessions_of(machine.id)[0]
    await eventually(lambda: _blocked(connection))
    return ws


async def _blocked(connection: Any) -> bool:
    if not connection._send_lock.locked():
        return False
    await asyncio.sleep(0.3)
    return bool(connection._send_lock.locked())


async def say(ws: ClientConnection, number: int, method: str, **params: Any) -> None:
    await ws.send(json.dumps({"type": "call", "id": number, "method": method, "params": params}))


async def waiting_for_approval(env: Env) -> str:
    task_id = await env.task()
    await env.store.update_task(task_id, status=TaskStatus.awaiting_approval, delivery=delivery_for(task_id))
    return task_id


async def _gone(env: Env, machine: Machine) -> bool:
    return not env.gateway.hub.sessions_of(machine.id)


@contextlib.asynccontextmanager
async def hung_up(ws: ClientConnection) -> AsyncGenerator[None]:
    try:
        yield
    finally:
        ws.transport.abort()


# ------------------------------------------------------------------------------------------ one that does not read


async def test_a_removed_machine_that_does_not_read_can_do_nothing_more(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It kept everything it may do for as long as it liked: the goodbye waited behind what it did not read."""
    monkeypatch.setattr(session, "BYE_WAIT_S", 1.5)
    _config, key, machine = await env.machine()
    change = await waiting_for_approval(env)
    ws = await deaf_machine(env, key, machine)
    async with hung_up(ws):
        await env.store.revoke_machine(machine.id, owner="u1")
        with contextlib.suppress(websockets.ConnectionClosed):
            await say(ws, 900, "task_approve", task_id=change)
        await eventually(lambda: _gone(env, machine), within=6)
        assert await status_of(env, change) is TaskStatus.awaiting_approval


async def test_a_planned_stop_does_not_wait_for_a_machine_that_does_not_read(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "BYE_WAIT_S", 1.0)
    _config, key, machine = await env.machine()
    ws = await deaf_machine(env, key, machine)
    async with hung_up(ws):
        await asyncio.wait_for(env.gateway.hub.close_all(), 4)
        await eventually(lambda: _gone(env, machine), within=5)


async def test_a_machine_that_reads_nothing_for_long_loses_its_connection(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "BYE_WAIT_S", 0.5)
    monkeypatch.setattr(session, "SEND_WAIT_S", 1.0)
    _config, key, machine = await env.machine()
    ws = await deaf_machine(env, key, machine)
    async with hung_up(ws):
        await eventually(lambda: _gone(env, machine), within=8)


async def test_who_connects_while_the_gateway_stops_is_told_so(env: Env) -> None:
    config, key, _machine = await env.machine()
    await env.gateway.hub.close_all()
    connection = client(config, key)
    with contextlib.suppress(ConnectError):
        await connection.open()
    await asyncio.wait_for(connection.closed.wait(), 5)
    assert connection.bye is not None and connection.bye.code == "shutdown"
    await connection.close()


async def test_strangers_that_hold_connections_keep_no_machine_out(env: Env) -> None:
    """Behind a proxy all machines share one address. Twenty silent connections took every place it has."""
    url = f"{env.url.replace('http', 'ws')}{CONNECT_PATH}"
    config, key, _machine = await env.machine()
    stop = asyncio.Event()

    async def stranger() -> None:
        while not stop.is_set():
            with contextlib.suppress(Exception):
                async with websockets.connect(url, open_timeout=5) as ws:
                    async for _ in ws:
                        pass  # never answers the question it is asked
            await asyncio.sleep(0.01)

    strangers = [asyncio.create_task(stranger()) for _ in range(20)]
    try:
        await asyncio.sleep(1)
        for _ in range(5):
            async with client(config, key) as connection:
                assert (await connection.call("whoami"))["machine"]["name"] == "laptop"
    finally:
        stop.set()
        for task in strangers:
            task.cancel()
        await asyncio.gather(*strangers, return_exceptions=True)


# ---------------------------------------------------------------------------------------------- one that says too much


async def test_an_event_of_two_megabytes_is_cut_before_it_is_looked_at(env: Env) -> None:
    """Looking for secrets in it took a second, in which nobody else was answered."""
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        big = TaskEvent(
            task_id=task_id,
            seq=job.first_seq,
            at=datetime.now(UTC),
            kind=TaskEventKind.command,
            summary="many words",
            data={"o": ["ab"] * 300_000},
        )
        await holder["c"].send(Events(task_id=task_id, run_id=job.run_id, events=[big]))
        result = run_result(task_id, TaskStatus.failed)
        await holder["c"].send(Finished(task_id=task_id, run_id=job.run_id, result=result))

    holder["c"] = runner(config, key, on_run)
    async with holder["c"]:
        await eventually(lambda: has_status(env, task_id, TaskStatus.failed))
    stored = [e for e in await env.store.list_events(task_id) if e.summary == "many words"]
    assert [e.data for e in stored] == [{"truncated": True}]


async def test_what_a_machine_says_after_its_result_changes_nothing(env: Env) -> None:
    """A late "running" took the outcome back, and the task then ran for ever: nothing held it any more."""
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        c, seq = holder["c"], job.first_seq
        running = event(task_id, seq, TaskStatus.running_agent)
        await c.send(Events(task_id=task_id, run_id=job.run_id, events=[running]))
        result = run_result(task_id, TaskStatus.failed)
        await c.send(Finished(task_id=task_id, run_id=job.run_id, result=result))
        for n in range(1, 150):
            late = event(task_id, seq + n, TaskStatus.running_agent)
            await c.send(Events(task_id=task_id, run_id=job.run_id, events=[late]))

    holder["c"] = runner(config, key, on_run)
    async with holder["c"]:
        await eventually(lambda: has_status(env, task_id, TaskStatus.failed))
        await asyncio.sleep(0.5)
        assert await status_of(env, task_id) is TaskStatus.failed


async def test_each_kind_of_upload_has_its_own_limit(env: Env) -> None:
    """A "screenshot" of 64 MB was read whole for every look at it."""
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    said: dict[str, str] = {}
    done = asyncio.Event()
    holder: dict[str, GatewayConnection] = {}

    async def put(name: str, start: bytes, size: int) -> str:
        sent = 0
        while sent < size:
            chunk = (start if sent == 0 else b"").ljust(min(512 * 1024, size - sent), b"\0")
            params = {"task_id": task_id, "name": name, "offset": sent, "data": base64.b64encode(chunk).decode()}
            try:
                await holder["c"].call("artifact_put", params | {"final": sent + len(chunk) == size})
            except CallFailed as error:
                return error.code
            sent += len(chunk)
        return "kept"

    async def on_run(_job: RunJob) -> None:
        png = b"\x89PNG\r\n\x1a\n"
        said["a page"] = await put("previews/page.png", b"<html><script>", 2000)
        said["a screenshot"] = await put("previews/home.png", png, 2 * MIB)
        said["a huge one"] = await put("previews/huge.png", png, 4 * MIB)
        said["a change"] = await put("diff.patch", b"diff", 5 * MIB)
        said["a huge change"] = await put("diff.patch", b"diff", 7 * MIB)
        done.set()

    holder["c"] = runner(config, key, on_run)
    async with holder["c"]:
        await asyncio.wait_for(done.wait(), 30)
        assert said == {
            "a page": "artifact_refused",
            "a screenshot": "kept",
            "a huge one": "too_large",
            "a change": "kept",
            "a huge change": "too_large",
        }
        got = b""
        while True:  # an earlier attempt's change comes back in parts, only that part is read each time
            part = await holder["c"].call(
                "artifact_get", {"task_id": task_id, "name": "diff.patch", "offset": len(got)}
            )
            got += base64.b64decode(part["data"])
            if part["eof"]:
                break
        assert len(got) == part["size"] == 5 * MIB and got.startswith(b"diff\0")
    assert not await env.deps.artifacts.exists(task_id, "previews/huge.png")


async def test_a_delivery_that_is_no_commit_is_not_offered(env: Env) -> None:
    config, key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}

    async def on_run(job: RunJob) -> None:
        lie = delivery_for(task_id).model_copy(update={"commit_sha": "--upload-pack=x"})
        put = {"task_id": task_id, "name": "delivery.bundle", "offset": 0, "data": "eA==", "final": True}
        await holder["c"].call("artifact_put", put)
        result = run_result(task_id, TaskStatus.succeeded, delivery=lie)
        await holder["c"].send(Finished(task_id=task_id, run_id=job.run_id, result=result))

    holder["c"] = runner(config, key, on_run)
    async with holder["c"]:
        await eventually(lambda: _ended(env, task_id))
    record = await env.store.get_task(task_id)
    assert record is not None and record.delivery is None and record.status is not TaskStatus.awaiting_approval


async def _ended(env: Env, task_id: str) -> bool:
    return await status_of(env, task_id) in {TaskStatus.succeeded, TaskStatus.failed}


def test_a_result_is_cut_to_what_is_shown_of_it() -> None:
    result = run_result("t", TaskStatus.succeeded, delivery=delivery_for("t"))
    assert fit_result(result) == result
    long = result.model_copy(update={"summary": "s" * 2 * MIB})
    cut = fit_result(long)
    assert cut.summary is not None and len(cut.summary) == SUMMARY_CHARS
    assert (cut.status, cut.delivery) == (result.status, result.delivery)


def test_a_change_with_more_names_than_can_be_shown_is_refused_not_shortened() -> None:
    """The user approves by that list: one that leaves files out would hide them."""
    result = run_result("t", TaskStatus.succeeded, delivery=delivery_for("t"))
    assert result.diff_stats is not None
    many = result.diff_stats.model_copy(update={"files": [f"src/{n:040}" for n in range(FILES_BYTES // 40)]})
    refused = fit_result(result.model_copy(update={"diff_stats": many}))
    keys = many.model_copy(update={"files": ["a"], "keys": ["x" * 100_000] * 20})
    assert len(fit_result(result.model_copy(update={"diff_stats": keys})).model_dump_json()) < 20_000
    assert refused.status is TaskStatus.failed and refused.delivery is None
    assert refused.error is not None and refused.error.code == "change_too_large"
    assert type(refused).model_validate(refused.model_dump()) == refused


# ----------------------------------------------------------------------------------------------------- one that left


async def test_a_task_that_waits_for_a_removed_machine_ends_and_says_why(env: Env) -> None:
    """The gateway was killed while the machine ran it, the user removed the machine: nothing ever started it again."""
    _config, _key, machine = await env.machine()
    task_id = await env.task(runs_on=machine.id)
    job = await env.store.claim_job(worker_id="killed", lease_s=60, per_user_running=1, machine_id=machine.id)
    assert job is not None
    await env.store.revoke_machine(machine.id, owner="u1")
    await env.store.release_job(job.id, worker_id="killed")
    reaper = Reaper(store=env.store, sandboxes=None, deliverer=None, approval_ttl=timedelta(hours=1))
    report = await reaper.sweep()
    record = await env.store.get_task(task_id)
    assert report.tasks_failed == [task_id]
    assert record is not None and record.status is TaskStatus.failed
    assert record.error is not None and record.error.code == "machine_revoked"
    assert [e.data.get("status") for e in await env.store.list_events(task_id)] == ["failed"]
    assert (await reaper.sweep()).tasks_failed == []


async def test_logging_out_says_that_it_worked(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The machine is cut off at once, in the middle of its own request to be removed."""
    monkeypatch.setenv("CODEFACTORY_HOME", str(tmp_path / "home"))
    config, key, machine = await env.machine()
    MachineHome.default().save(config, key)
    assert await cli._logout() == 0  # pyright: ignore[reportPrivateUsage]
    said = capsys.readouterr()
    assert 'Removed "laptop" from your account.' in said.out and "still on your account" not in said.out + said.err
    current = await env.store.get_machine(machine.id)
    assert current is not None and current.revoked and not MachineHome.default().logged_in()


async def test_logs_shows_every_step_of_a_long_task(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the first 200 came, and with their details they could be larger than a message may be."""
    monkeypatch.setenv("CODEFACTORY_HOME", str(tmp_path / "home"))
    config, key, _machine = await env.machine()
    MachineHome.default().save(config, key)
    task_id = await env.task()
    steps = [
        TaskEvent(
            task_id=task_id,
            seq=n,
            at=datetime.now(UTC),
            kind=TaskEventKind.command,
            summary=f"step {n}.",
            data={"output": "y" * 30_000},
        )
        for n in range(1, 451)
    ]
    await env.store.append_events(task_id, steps)
    assert await cli._logs(task_id, follow=False) == 0  # pyright: ignore[reportPrivateUsage]
    said = capsys.readouterr().out
    assert all(f"step {n}." in said for n in (1, 200, 201, 400, 450)) and said.count("step ") == 450


async def test_requests_of_a_machine_that_was_cut_off_say_why(env: Env) -> None:
    config, key, machine = await env.machine()
    connection = client(config, key)
    await connection.open()
    waiting = asyncio.create_task(connection.call("whoami"))
    with contextlib.suppress(ConnectError):
        await waiting
    await connection.send(Call(id=77, method="whoami"))
    await env.store.revoke_machine(machine.id, owner="u1")
    await asyncio.wait_for(connection.closed.wait(), 5)
    assert connection.bye is not None and connection.bye.code == "revoked"
    await connection.close()


# --------------------------------------------------------------------------------------- one that holds much at once


async def begin_message(size: int) -> AsyncGenerator[str]:
    yield "x" * size
    await asyncio.sleep(3600)


async def test_one_user_who_holds_much_does_not_end_the_uploads_of_others(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All machines were one group: the largest message of all was ended, which was the honest one."""
    monkeypatch.setattr(LEDGER, "limit", 4 * MIB)
    config, key, _ = await env.machine("honest")
    greedy: list[GatewayConnection] = []
    sending: list[asyncio.Task[None]] = []
    for number in range(3):
        theirs, their_key, _ = await env.machine("greedy", name=f"m{number}")
        for _ in range(4):
            connection = client(theirs, their_key)
            await connection.open()
            greedy.append(connection)
            assert connection._ws is not None  # pyright: ignore[reportPrivateUsage]
            sending.append(
                asyncio.create_task(connection._ws.send(begin_message(330_000)))  # pyright: ignore[reportPrivateUsage]
            )
    await eventually(lambda: _true(LEDGER.total > 3.7 * MIB))
    piece: dict[str, Any] = {"task_id": "t", "name": "delivery.bundle", "offset": 0, "data": "A" * 690_000}
    async with client(config, key) as honest:
        for _ in range(5):
            with pytest.raises(CallFailed):  # answered: there is no such task
                await honest.call("artifact_put", {**piece, "final": False})
    assert any(connection.closed.is_set() for connection in greedy), "theirs paid for it"
    for task, connection in zip(sending, greedy, strict=True):
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        await connection.close()
    await eventually(lambda: _true(LEDGER.total == 0))


async def _true(value: bool) -> bool:
    return value


async def test_whoever_has_not_signed_in_holds_one_short_message(env: Env) -> None:
    """Strangers held 256 connections of two megabytes each, without a key."""
    async with websockets.connect(f"{env.url.replace('http', 'ws')}{CONNECT_PATH}", ping_interval=None) as ws:
        await ws.recv()  # the challenge
        sending = asyncio.create_task(ws.send(begin_message(400_000)))
        await asyncio.wait_for(ws.wait_closed(), 3)  # long before the time for a sign-in is over
        sending.cancel()
        await asyncio.wait({sending})
    await eventually(lambda: _holds_less(64 * 1024))


async def _holds_less(than: int) -> bool:
    return LEDGER.total < than

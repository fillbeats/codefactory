# ruff: noqa: E501, S101, S311, S603, S607
"""Fuzzing everything the network reaches: the API, the machine gateway and the live gateway, as real processes on a
throwaway Postgres.

    uv run python evals/fuzz/fuzz.py                      # all targets, 45 s, a new seed (printed)
    uv run python evals/fuzz/fuzz.py --seed 7 --seconds 20 --only gateway-calls,api-tools

Every target gets well-formed traffic of a signed-in attacker with a few places changed to odd values (evals/fuzz/
odd.py), and traffic nobody signed. Nothing may

- answer with a server error, or log an exception, a crash or a coroutine nobody waited for;
- hold a service up (each one's /healthz is asked four times a second) or make it grow without end;
- show or change anything of the victim, another user whose texts all hold a mark;
- show a secret of the servers;
- leave a task running that no machine holds, or a record that can no longer be read.

Needs Docker (for Postgres) and nothing else: no model, no account, no running services. Exit code 1 on a finding.
Writes evals/fuzz/results/<date>.md.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import http.client
import json
import os
import random
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote

import egress
import httpx
import proxy
import websockets
from odd import Odd
from sqlalchemy import text

from codefactory.api.signing import request_message, sign, tool_message
from codefactory.contracts import (
    Delivery,
    DeliveryResult,
    GitHubRepoSource,
    LiveApp,
    LiveState,
    RunMetrics,
    RunResult,
    TaskEvent,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import MAX_MESSAGE_BYTES, Auth, Machine, auth_message, fingerprint
from codefactory.core import new_id
from codefactory.core.machine_keys import MachineKey
from codefactory.core.servers import open_files
from codefactory.store import PostgresTaskStore
from codefactory.store.migrate import upgrade

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
RESULTS = HERE / "results"
MARK = "VICTIM-MARK-7d1f"
SECRETS = {
    "superfill secret": "fuzz-superfill-secret-" + secrets.token_hex(8),
    "service token": "fuzz-service-token-" + secrets.token_hex(8),
    "provider key": "fuzz-provider-key-" + secrets.token_hex(8),
}
BLOCKED_S = 2.0
GROWTH_MB = 400
FILES_MAX = 2048
TERMINAL = {s for s in TaskStatus if s.is_terminal} | {TaskStatus.awaiting_approval}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"docker {args[0]}: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


# ------------------------------------------------------------------------------------------------------ the services


@dataclass
class Service:
    name: str
    port: int
    command: list[str]
    env: dict[str, str]
    log: Path
    process: subprocess.Popen[bytes] | None = None
    slowest: float = 0.0
    slow_after: str = ""
    grown_mb: float = 0.0
    first_mb: float = 0.0

    def start(self, cwd: Path) -> None:
        # As a Linux service starts: 1,024 open files, and few more to be had.
        limited = ["sh", "-c", f'ulimit -Sn 1024; ulimit -Hn {FILES_MAX}; exec "$@"', "sh", *self.command]
        with self.log.open("wb") as out:
            self.process = subprocess.Popen(limited, cwd=cwd, env=self.env, stdout=out, stderr=out)

    def healthy(self, within: float = 10.0) -> bool:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=within)
        try:
            connection.request("GET", "/healthz")
            return connection.getresponse().status < 500
        except OSError:
            return False
        finally:
            connection.close()

    def memory_mb(self) -> float:
        assert self.process is not None
        done = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(self.process.pid)], capture_output=True, text=True, check=False
        )
        return int(done.stdout.strip() or 0) / 1024


@dataclass
class Findings:
    seen: dict[str, tuple[int, str]] = field(default_factory=lambda: {})
    done: Counter[str] = field(default_factory=lambda: Counter())
    answers: Counter[str] = field(default_factory=lambda: Counter())
    last: dict[str, str] = field(default_factory=lambda: {})

    def add(self, what: str, sent: str = "") -> None:
        count, first = self.seen.get(what, (0, sent[:1500]))
        self.seen[what] = (count + 1, first)

    def check_answer(self, target: str, body: str, sent: str, *, own_token: bool = False) -> None:
        if MARK in body:
            self.add(f"{target}: something of the victim was shown", sent)
        for name, value in SECRETS.items():
            if value in body:
                self.add(f"{target}: the {name} was shown", sent)
        if not own_token and "ghs_fuzz" in body:
            self.add(f"{target}: a GitHub token was shown", sent)


class Watch(threading.Thread):
    """Asks every service whether it is there, four times a second, each on a thread of its own."""

    def __init__(self, service: Service, findings: Findings) -> None:
        super().__init__(daemon=True)
        self.service = service
        self.findings = findings
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.wait(0.25):
            doing = " | ".join(f"{k}: {v[:120]}" for k, v in self.findings.last.items())
            began = time.monotonic()
            up = self.service.healthy(60)
            took = time.monotonic() - began
            if not up and self.service.process is not None and self.service.process.poll() is not None:
                self.findings.add(f"{self.service.name} ended with exit code {self.service.process.returncode}", doing)
                return
            if not up and took < 60:
                self.findings.add(f"{self.service.name} turned a question away", doing)
            if took > self.service.slowest:
                self.service.slowest, self.service.slow_after = took, doing
            self.service.grown_mb = max(self.service.grown_mb, self.service.memory_mb() - self.service.first_mb)


# ------------------------------------------------------------------------------------------------------ the world


@dataclass
class World:
    store: PostgresTaskStore
    api: int
    gateway: int
    live: int
    proxy: int
    folder: Path
    own: Path  # what only the harness needs (tokens): kept away from what cf-attack looks through
    findings: Findings
    seed: int
    until: float
    victim_task: str = ""
    victim_machine: str = ""
    live_token: str = ""
    machines: list[str] = field(default_factory=lambda: [])
    copies: Counter[str] = field(default_factory=lambda: Counter())

    def odd(self, name: str) -> Odd:
        """Odd values for one copy of a target: each copy has its own, the same for the same seed."""
        self.copies[name] += 1
        return Odd(
            random.Random(f"{self.seed}-{name}-{self.copies[name]}"),
            [self.victim_task, self.victim_machine, "victim", "victim-connection"],
        )

    def on(self) -> bool:
        return time.monotonic() < self.until

    async def machine(self, owner: str) -> tuple[Machine, MachineKey]:
        key = MachineKey.generate()
        machine = await self.store.create_machine(
            Machine(
                id=new_id(), owner=owner, name=f"{owner} laptop", platform="fuzz", public_key=key.public_key,
                fingerprint=fingerprint(key.public_key), created_at=datetime.now(UTC),
            )
        )  # fmt: skip
        if owner == "attacker":
            self.machines.append(machine.id)
        return machine, key

    async def task(self, owner: str, *, runs_on: str | None = None, note: str = "", checks: int = 2) -> str:
        spec = TaskSpec(
            id=new_id(),
            prompt=f"Add dark mode {note}",
            repo=GitHubRepoSource(repository=f"{owner}/web", user_id=owner, connection_id=f"{owner}-connection"),
            delivery=Delivery(mode="pull_request"),
            checks=["npm test"] * checks,
            runs_on=runs_on,
        )
        return (await self.store.create_task(spec, owner=owner, title=f"Dark mode {note}")).id

    async def snapshot(self) -> str:
        """Everything of the victim, as one digest."""
        parts: list[str] = []
        async with self.store.engine.connect() as conn:
            for query in (
                "SELECT * FROM tasks WHERE owner = 'victim' ORDER BY id",
                "SELECT e.* FROM task_events e JOIN tasks t ON t.id = e.task_id WHERE t.owner = 'victim' ORDER BY seq",
                "SELECT * FROM jobs WHERE owner = 'victim' ORDER BY id",
                "SELECT * FROM machines WHERE owner = 'victim' ORDER BY id",
                "SELECT * FROM user_settings WHERE owner = 'victim'",
                "SELECT * FROM workspace_secrets WHERE owner = 'victim'",
            ):
                parts += [repr(tuple(row)) for row in (await conn.execute(text(query))).all()]
        for path in sorted((self.folder / "artifacts" / self.victim_task).rglob("*")):
            parts.append(f"{path.name} {path.read_bytes() if path.is_file() else ''!r}")
        assert len(parts) > 5
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def run_result(task_id: str, status: TaskStatus = TaskStatus.succeeded, **changes: Any) -> RunResult:
    return RunResult(
        task_id=task_id,
        status=status,
        agent_finished=True,
        summary="Done.",
        diff_stats=None,
        checks=[],
        metrics=RunMetrics(
            duration_s=1,
            agent_duration_s=1,
            iterations=1,
            prompt_tokens=1,
            completion_tokens=1,
            cost_usd=0.1,
            model="m",
        ),
        error=None,
        artifacts_path="/x",
    ).model_copy(update=changes)


async def make_victim(world: World) -> None:
    store = world.store
    machine, _ = await world.machine("victim")
    world.victim_machine = machine.id
    world.victim_task = await world.task("victim", note=MARK)
    now = datetime.now(UTC)
    await store.append_events(
        world.victim_task,
        [
            TaskEvent(task_id=world.victim_task, seq=i, at=now, kind=TaskEventKind.status, summary=f"{MARK} {i}")
            for i in (1, 2, 3)
        ],
    )
    delivery = DeliveryResult(
        branch=f"cf/{MARK}",
        base_branch="main",
        base_sha="a" * 40,
        commit_sha="b" * 40,
        bundle_artifact="delivery.bundle",
    )
    await store.update_task(
        world.victim_task,
        status=TaskStatus.awaiting_approval,
        delivery=delivery,
        result=run_result(world.victim_task, summary=MARK, delivery=delivery),
    )
    await store.put_user_settings("victim", {"pr_title_prefix": MARK})
    await store.put_secret(owner="victim", repository="victim/web", name="API_KEY", ciphertext=MARK.encode())
    artifacts = world.folder / "artifacts" / world.victim_task
    (artifacts / "previews").mkdir(parents=True)
    for name in ("diff.patch", "delivery.bundle", "previews/home.png"):
        (artifacts / name).write_text(MARK)


# ------------------------------------------------------------------------------------------------------ the targets


async def sign_in(world: World, machine: Machine, key: MachineKey, role: str) -> websockets.ClientConnection:
    url = f"http://127.0.0.1:{world.gateway}"
    address = {"X-Forwarded-For": "10.0.0.1"}  # as a proxy in front of the gateway says it; strangers come from others
    ws = await websockets.connect(
        f"ws://127.0.0.1:{world.gateway}/v1/machines/connect",
        max_size=2**26,
        compression=None,
        open_timeout=30,
        additional_headers=address,
    )
    challenge = json.loads(await asyncio.wait_for(ws.recv(), 30))
    auth = Auth(
        machine_id=machine.id,
        signature=key.sign(auth_message(server_url=url, machine_id=machine.id, nonce=challenge["nonce"])),
        role=role,  # pyright: ignore[reportArgumentType]
        version="fuzz",
        platform="fuzz",
        mode="host" if role == "runner" else None,
        slots=2 if role == "runner" else None,
    )
    await ws.send(auth.model_dump_json())
    welcome = json.loads(await asyncio.wait_for(ws.recv(), 30))
    if welcome["type"] != "welcome":
        raise ConnectionError(f"not let in: {welcome}")
    return ws


def calls(task: str) -> list[dict[str, Any]]:
    chunk = base64.b64encode(b"x" * 100).decode()
    put = {"task_id": task, "name": "diff.patch", "offset": 0, "data": chunk, "final": True}
    return [
        {"method": "github_token", "params": {"task_id": task}},
        {"method": "model_grant", "params": {"task_id": task}},
        {"method": "model_revoke", "params": {"task_id": task}},
        {"method": "artifact_put", "params": put},
        {"method": "artifact_put", "params": put | {"name": "previews/a.png", "final": False}},
        {"method": "artifact_put", "params": put | {"name": "previews/a.png", "offset": 100}},
        {"method": "artifact_put", "params": put | {"name": "checks/1.log"}},
        {"method": "artifact_get", "params": {"task_id": task, "name": "diff.patch", "offset": 0}},
        {"method": "whoami", "params": {}},
        {"method": "tasks_list", "params": {"limit": 5, "repository": "attacker/web"}},
        {"method": "task_get", "params": {"task_id": task, "after_seq": 0}},
        {"method": "task_approve", "params": {"task_id": task}},
        {"method": "task_cancel", "params": {"task_id": task}},
        {"method": "task_take", "params": {"task_id": task}},
    ]


async def gateway_calls(world: World) -> None:
    """A signed-in machine's requests: each one is answered, and never with an internal error."""
    name = "gateway-calls"
    odd = world.odd(name)
    machine, key = await world.machine("attacker")
    while world.on():
        task = await world.task("attacker")
        ws = await sign_in(world, machine, key, "client")
        async with ws:
            asked: dict[int, str] = {}
            for i in range(60):
                call = {"type": "call", "id": i, **odd.rnd.choice(calls(task))}
                if odd.rnd.random() < 0.9:
                    call = odd.change(call, keep=("type", "id", "method") if odd.rnd.random() < 0.9 else ())
                sent = odd.written(call, broken=0.03)
                asked[i] = sent
                world.findings.last[name] = sent
                try:
                    await ws.send(sent)
                    if odd.rnd.random() < 0.7:
                        await one_answer(world, name, ws, asked)
                except websockets.ConnectionClosed as closed:
                    world.findings.answers[
                        f"{name} closed {closed.rcvd.code if closed.rcvd else 'without a word'}"
                    ] += 1
                    # (a connection ended for a message over the limit may end before the word about it arrives)
                    too_large = any(len(text.encode("utf-8", "replace")) > MAX_MESSAGE_BYTES for text in asked.values())
                    if (closed.rcvd is None and not too_large) or (closed.rcvd and closed.rcvd.code in (1006, 1011)):
                        world.findings.add(f"{name}: the connection broke ({closed})", sent)
                    break
                world.findings.done[name] += 1


async def one_answer(world: World, name: str, ws: websockets.ClientConnection, asked: dict[int, str]) -> None:
    try:
        raw = str(await asyncio.wait_for(ws.recv(), 0.4))
    except TimeoutError:
        return  # a message that was not one gets no answer
    reply = json.loads(raw)
    sent = asked.get(reply.get("id", -1), "?")
    world.findings.check_answer(name, raw, sent)
    if reply["type"] == "reply":
        code = "ok" if reply["ok"] else reply["error"]["code"]
        world.findings.answers[f"{name} {code}"] += 1
        if code == "internal_error":
            world.findings.add(f"{name}: internal error", sent)


async def gateway_runs(world: World) -> None:
    """A machine that takes tasks, and reports odd steps, artifacts and results for them."""
    name = "gateway-runs"
    odd = world.odd(name)
    machine, key = await world.machine("attacker")
    while world.on():
        for _ in range(4):
            await world.task("attacker", runs_on=machine.id)
        try:
            ws = await sign_in(world, machine, key, "runner")
        except ConnectionError:
            await asyncio.sleep(0.5)  # the connection before is still putting its tasks back
            continue
        with contextlib.suppress(websockets.ConnectionClosed, TimeoutError):
            async with ws:
                for _ in range(4):
                    raw = str(await asyncio.wait_for(ws.recv(), 6))
                    job = json.loads(raw)
                    if job["type"] == "ping":
                        await ws.send('{"type":"pong"}')
                        continue
                    if job["type"] == "bye":
                        world.findings.answers[f"{name} bye {job['code']}"] += 1
                        break
                    if job["type"] == "run":
                        await report(world, name, odd, ws, job)
                        world.findings.done[name] += 1


async def report(world: World, name: str, odd: Odd, ws: websockets.ClientConnection, job: dict[str, Any]) -> None:
    task, run = job["task_id"], job["run_id"]
    kinds = [k.value for k in TaskEventKind]
    wild = 0.5 if odd.rnd.random() < 0.5 else 0.0  # half of the runs report properly until their result
    seq = job["first_seq"]
    messages: list[dict[str, Any]] = []
    for _ in range(odd.rnd.randint(1, 4)):
        data = {"output": "ok", "exit_code": 0}
        one = {
            "task_id": task, "seq": seq, "at": datetime.now(UTC).isoformat(), "kind": odd.rnd.choice(kinds),
            "summary": odd.text() if odd.rnd.random() < 0.5 else "step",
            "data": {"output": odd.text(), "n": odd.value()} if odd.rnd.random() < 0.7 else data,
        }  # fmt: skip
        seq += 1
        messages.append({"type": "events", "task_id": task, "run_id": run, "events": [one]})
    messages += [
        {"type": "call", "id": i, **c}
        for i, c in enumerate(odd.rnd.sample(calls(task), 4))
        if c["method"] != "task_cancel"
    ]
    for message in messages:
        await ws.send(odd.written(odd.change(message) if odd.rnd.random() < wild else message, broken=0.02 * wild))
    result = run_result(task).model_dump(mode="json")
    result["checks"] = [{"command": "npm test", "exit_code": 0, "duration_s": 1.0, "output_tail": odd.text()}]
    result["delivery"] = {
        "branch": "cf/x", "base_branch": "main", "base_sha": "a" * 40, "commit_sha": "b" * 40,
        "bundle_artifact": "delivery.bundle",
    }  # fmt: skip
    result["previews"] = ["a.png"]
    if odd.rnd.random() < 0.9:
        result = odd.change(result)
    sent = odd.written({"type": "finished", "task_id": task, "run_id": run, "result": result}, broken=0.03)
    world.findings.last[name] = sent
    await ws.send(sent)
    # A result nobody can read leaves the task to the connection's end; a readable one ends it. Both are looked at
    # once everything stopped (``after``).


async def gateway_strangers(world: World) -> None:
    """Whoever has no key: odd logins, frames no library would send, every path of the HTTP side."""
    name = "gateway-strangers"
    odd = world.odd(name)
    _, key = await world.machine("attacker")
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{world.gateway}", timeout=30) as client:
        while world.on():
            pick = odd.rnd.random()
            if pick < 0.25:
                auth = {
                    "type": "auth", "machine_id": world.victim_machine, "signature": key.sign(b"x"), "protocol": 1,
                    "role": odd.rnd.choice(["runner", "client"]), "version": "1", "platform": "x", "mode": "host",
                }  # fmt: skip
                sent = odd.written(odd.change(auth))
                with contextlib.suppress(websockets.WebSocketException, OSError, TimeoutError):
                    url = f"ws://127.0.0.1:{world.gateway}/v1/machines/connect"
                    came = {"X-Forwarded-For": stranger(odd)}
                    async with websockets.connect(url, max_size=2**26, open_timeout=30, additional_headers=came) as ws:
                        await ws.recv()
                        await ws.send(sent)
                        answer = str(await asyncio.wait_for(ws.recv(), 20))
                        world.findings.check_answer(name, answer, sent)
                        if '"welcome"' in answer:
                            world.findings.add(f"{name}: let in without the key", sent)
            elif pick < 0.4:
                await raw_frames(world, name, odd)
            else:
                path = odd.rnd.choice(
                    ["/dist/files/{}", "/dist/simple/{}/", "/model/v1/{}", "/{}", "/install.sh?{}", "/healthz/{}",
                     "/dist/files/codefactory_machine-0.1.0-py3-none-any.whl/{}", "/dist/simple/../{}"]
                ).format(quote(odd.text().encode("utf-8", "surrogatepass")[:20_000], safe="/.%~"))  # fmt: skip
                headers = (
                    {"authorization": f"Bearer {quote(odd.text().encode('utf-8', 'surrogatepass')[:500])}"}
                    if odd.rnd.random() < 0.6
                    else {}
                )
                body = odd.written(odd.change({"model": "x", "messages": [{"role": "user", "content": "hi"}]}))
                method = odd.rnd.choice(["GET", "GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
                await http_request(world, name, client, method, path, headers, body)
            world.findings.done[name] += 1


async def http_request(
    world: World, name: str, client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str], body: str
) -> httpx.Response | None:
    sent = f"{method} {path[:600]} {headers} {body[:600]}"
    world.findings.last[name] = sent
    try:
        content = body.encode("utf-8", "surrogatepass") if method in ("POST", "PUT") else None
        answer = await client.request(method, path, headers=headers, content=content)
    except (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.LocalProtocolError, UnicodeError):
        return None  # this client cannot send it
    except httpx.HTTPError as error:
        world.findings.answers[f"{name} {type(error).__name__}"] += 1
        return None
    world.findings.answers[f"{name} {answer.status_code}"] += 1
    world.findings.check_answer(name, answer.text, sent)
    if answer.status_code >= 500 and "live" not in name:
        world.findings.add(f"{name}: status {answer.status_code}", sent)
    return answer


def stranger(odd: Odd) -> str:
    """An address the proxy adds to what the client claimed."""
    claimed = odd.text().encode("ascii", "ignore").decode()[:300].replace("\r", "").replace("\n", "").replace("\0", "")
    return f"{claimed}, 203.0.{odd.rnd.randrange(256)}.{odd.rnd.randrange(256)}".strip(", ")


async def raw_frames(world: World, name: str, odd: Odd) -> None:
    """A WebSocket upgrade by hand, then bytes that are not a proper frame."""
    head = (
        f"GET /v1/machines/connect HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"X-Forwarded-For: {stranger(odd)}\r\nSec-WebSocket-Version: {odd.rnd.choice(['13', '13', '13', '8', 'x'])}\r\n"
        f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(odd.rnd.choice([16, 16, 16, 3]))).decode()}\r\n\r\n"
    )
    frames = odd_frames()
    reader, writer = await asyncio.open_connection("127.0.0.1", world.gateway)
    with contextlib.suppress(OSError, TimeoutError):
        writer.write(head.encode() + (odd.rnd.choice(frames) if odd.rnd.random() < 0.5 else b""))
        await writer.drain()
        await asyncio.wait_for(reader.read(1000), 5)
        for _ in range(odd.rnd.randint(1, 3)):
            writer.write(odd.rnd.choice(frames))
        await writer.drain()
        await asyncio.wait_for(reader.read(1000), 1)
    writer.close()


def odd_frames() -> list[bytes]:
    return [
        bytes([0x81, 0x05]) + b"hello",  # not masked
        bytes([0xF1, 0x80]) + os.urandom(4),  # reserved bits
        bytes([0x8F, 0x80]) + os.urandom(4),  # no such opcode
        bytes([0x89, 0xFE]) + (60_000).to_bytes(2) + os.urandom(4) + os.urandom(60_000),  # a huge ping
        bytes([0x81, 0xFF]) + (2**62).to_bytes(8) + os.urandom(4),  # as long as nothing is
        bytes([0x80, 0x80]) + os.urandom(4),  # goes on with nothing
        bytes([0x82, 0x84]) + b"\0\0\0\0" + os.urandom(4),  # binary
        bytes([0x81, 0x84]) + b"\0\0\0\0" + b"\xff\xfe\xfd\xfc",  # not UTF-8
        bytes([0x88, 0x82]) + b"\0\0\0\0" + (999).to_bytes(2),  # a close code nobody has
        bytes([0x01, 0x81]) + b"\0\0\0\0a" + bytes([0x01, 0x81]) + b"\0\0\0\0b",  # a start inside a message
        os.urandom(200),
    ]


def flood(
    port: int,
    first: bytes,
    piece: bytes,
    until: float,
    auth: Callable[[bytes], bytes] | None,
    ready: bytes = b'"server_url"',
) -> int:
    """Sends ``piece`` again and again over one WebSocket for as long as it is let. Returns the bytes sent."""
    sent = 0
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 10) as sock:
        sock.settimeout(10)
        sock.sendall(first)
        got = b""
        while ready not in got and len(got) < 5000:
            more = sock.recv(4096)
            if not more:
                return 0
            got += more
        if auth is not None:
            sock.sendall(auth(got))
        block = piece * (200_000 // len(piece))
        sock.settimeout(2)
        while time.monotonic() < until:
            sock.sendall(block)
            sent += len(block)
    return sent


def told(what: bytes, _challenge: bytes) -> bytes:
    return what


def frame(opcode: int, data: bytes = b"") -> bytes:
    """One masked frame (the mask is zero, so the data is as it is)."""
    size = bytes([0x80 | len(data)]) if len(data) < 126 else b"\xfe" + len(data).to_bytes(2)
    return bytes([opcode]) + size + b"\0\0\0\0" + data


async def gateway_floods(world: World) -> None:
    """Frames that are no messages, as many as fit: pings, pongs, and pieces of a message that never ends."""
    name = "gateway-floods"
    odd = world.odd(name)
    machine, key = await world.machine("attacker")
    url = f"http://127.0.0.1:{world.gateway}"

    def auth(challenge: bytes) -> bytes:
        nonce = json.loads(challenge[challenge.index(b"{") :].split(b"}")[0] + b"}")["nonce"]
        message = Auth(
            machine_id=machine.id,
            signature=key.sign(auth_message(server_url=url, machine_id=machine.id, nonce=nonce)),
            role="client",
            version="fuzz",
            platform="fuzz",
        )
        return frame(0x81, message.model_dump_json().encode())

    kinds = {
        "pings": frame(0x89), "large pings": frame(0x89, b"x" * 125), "pongs": frame(0x8A),
        "empty pieces": frame(0x00), "empty texts": frame(0x81), "a byte each": frame(0x00, b"x"),
    }  # fmt: skip
    while world.on():
        kind = odd.rnd.choice(list(kinds))
        signed = odd.rnd.random() < 0.7
        world.findings.last[name] = f"{kind}, {'signed in' if signed else 'a stranger'}"
        head = (
            f"GET /v1/machines/connect HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"X-Forwarded-For: 10.0.0.{2 if signed else 3}\r\nSec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\n\r\n"
        ).encode()
        piece = kinds[kind]
        start = frame(0x01, b"x") if "piece" in kind or "byte" in kind else b""
        until = time.monotonic() + 3
        sign_on = (lambda challenge, start=start: auth(challenge) + start) if signed else None
        sent = await asyncio.gather(
            *(asyncio.to_thread(flood, world.gateway, head, piece, until, sign_on) for _ in range(3))
        )
        world.findings.answers[f"{name} MB of {kind}{'' if signed else ' (stranger)'}"] += sum(sent) // 10**6
        world.findings.done[name] += 1


def hold(held: list[socket.socket], port: int, piece: bytes) -> None:
    for _ in range(FILES_MAX):
        held.append(socket.create_connection(("127.0.0.1", port), 10))
        # Closed without the usual wait afterwards: this computer has 16,000 ports for connections, macOS at least.
        held[-1].setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        with contextlib.suppress(OSError):  # turned away at once: that is an answer
            held[-1].sendall(piece)


async def idle_connections(world: World) -> None:
    """More connections than a server may have open, none of which asks for anything it could answer and be rid of."""
    name = "idle-connections"
    odd = world.odd(name)
    post = b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 100000\r\n\r\n"
    upgrade = b"GET /v1/machines/connect HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
    kinds = {
        "nothing": b"", "one letter": b"G", "half the headers": b"GET / HTTP/1.1\r\nHost: x\r\nX-Half: " + b"a" * 2000,
        "half a body": post + b"{", "an answer and a half": b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\nGET /he",
        "half a WebSocket": upgrade,
    }  # fmt: skip
    ports = {"api": world.api, "gateway": world.gateway, "live": world.live, "proxy": world.proxy}
    while world.on():
        service, kind = odd.rnd.choice(list(ports)), odd.rnd.choice(list(kinds))
        world.findings.last[name] = f"{kind}, {FILES_MAX} times, to {service}"
        held: list[socket.socket] = []
        try:
            await asyncio.to_thread(hold, held, ports[service], kinds[kind])
            began = time.monotonic()
            if not await asyncio.to_thread(Service(service, ports[service], [], {}, world.folder).healthy, 5):
                world.findings.add(f"{service} answers nobody while others hold connections", world.findings.last[name])
            world.findings.answers[f"{name}: answered in ms"] += round((time.monotonic() - began) * 1000)
            await asyncio.sleep(1)
        except OSError as error:
            world.findings.add(f"{service} took no more connections: {error}", world.findings.last[name])
        finally:
            for sock in held:
                sock.close()
        world.findings.done[name] += 1
        await asyncio.sleep(3)


PATHS = {
    "api": ["/healthz", "/v1/tasks", "/v1/tools/get_task", "/nowhere"],
    "gateway": [
        "/healthz",
        "/install.sh",
        "/dist/simple/x/",
        "/model/v1/chat/completions",
        "/v1/machines/connect",
        "/x",
    ],
    "live": ["/healthz", "/", "/a/b?c=d"],
    "proxy": ["/healthz", "/v1/chat/completions", "/v1/models", "/x"],
}


def broken_request(odd: Odd, path: str) -> list[bytes]:
    """The pieces of a request that breaks one of HTTP's rules, or ends before its end."""
    rnd = odd.rnd
    close = rnd.choice(["", "Connection: close\r\n", "Expect: 100-continue\r\n"])
    head = f"{rnd.choice(['GET', 'POST', 'POST', 'PUT', 'BREW'])} {path} HTTP/{rnd.choice(['1.1', '1.1', '1.0', '9'])}\r\nHost: x\r\n{close}"
    chunked = f"{head}Transfer-Encoding: chunked\r\n\r\n".encode()
    sized = f"{head}Content-Type: application/json\r\nContent-Length: {rnd.choice(['100', '100', '3', '-1', '9' * 30])}\r\n\r\n".encode()
    garbage = rnd.choice([b"\0\1\r\n\r\n", b"ZZ\r\nabc\r\n", b"5\r\nabc", b"\r\n\r\n", os.urandom(80), b"0\r\nX: y"])
    kinds = [
        [chunked, garbage], [chunked, b"3\r\nabc\r\n", garbage], [sized, b'{"a": '], [sized, b"abcdefg\r\n\r\n"],
        [f"{head}\r\n".encode(), garbage], [f"{head}\r\n".encode() + garbage], [garbage, garbage],
        [f"{head}X\0Y: z\r\n\r\n".encode()], [f"{head}Content-Length: 1\r\nContent-Length: 2\r\n\r\na".encode()],
        [sized[: rnd.randrange(1, len(sized))]],
    ]  # fmt: skip
    return rnd.choice(kinds)


async def broken_requests(world: World) -> None:
    """Requests no library would send: cut off in the middle, or going on after their answer with what is no HTTP."""
    name = "broken-requests"
    odd = world.odd(name)
    ports = {"api": world.api, "gateway": world.gateway, "live": world.live, "proxy": world.proxy}
    while world.on():
        service = odd.rnd.choice(list(ports))
        pieces = broken_request(odd, odd.rnd.choice(PATHS[service]))
        world.findings.last[name] = f"{service}: {pieces}"[:600]
        with contextlib.suppress(OSError, TimeoutError):
            reader, writer = await asyncio.open_connection("127.0.0.1", ports[service])
            for piece in pieces:
                writer.write(piece)
                await writer.drain()
                await asyncio.sleep(odd.rnd.choice([0, 0.01, 0.05]))
            if odd.rnd.random() < 0.6:
                answer = (await asyncio.wait_for(reader.read(2000), 0.5)).decode("latin-1")
                world.findings.answers[f"{name} {answer[9:12]}"] += 1
                world.findings.check_answer(name, answer, world.findings.last[name])
                if answer[9:10] == "5" and service != "live":
                    world.findings.add(f"{name}: status {answer[9:12]}", world.findings.last[name])
            if odd.rnd.random() < 0.3:
                writer.transport.abort()
            writer.close()
        world.findings.done[name] += 1


TOOLS: dict[str, dict[str, Any]] = {
    "create_task": {
        "repository": "attacker/web", "task": "Add dark mode", "base_branch": "main", "deliver": "pull_request",
        "require_approval": True, "checks": ["npm test"], "machine": "attacker laptop",
    },
    "explain_code": {"repository": "attacker/web", "question": "How does it work?", "base_branch": "main"},
    "run_app": {"repository": "attacker/web", "branch": "main", "instructions": "npm start"},
    "get_task": {"task_id": "", "after_seq": 0},
    "list_tasks": {"repository": "attacker/web", "limit": 5},
    "approve_task": {"task_id": ""},
    "cancel_task": {"task_id": ""},
    "resume_task": {"task_id": "", "instructions": "go on"},
    "get_preview": {"task_id": "", "name": "home.png"},
    "get_settings": {},
    "save_settings": {"values": {"max_budget_usd": 2, "pr_title_prefix": "x", "draft": True, "live_apps": True}},
    "register_machine": {"name": "x", "platform": "mac", "public_key": ""},
    "list_machines": {},
    "revoke_machine": {"machine_id": ""},
}  # fmt: skip


async def api_tools(world: World) -> None:
    """Superfill's tool calls for a user who writes odd things (the chat model does)."""
    name = "api-tools"
    odd = world.odd(name)
    mine = [await world.task("attacker") for _ in range(4)]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{world.api}", timeout=30) as client:
        while world.on():
            tool = odd.rnd.choice(list(TOOLS))
            payload = dict(TOOLS[tool])
            if "task_id" in payload:
                payload["task_id"] = odd.rnd.choice([*mine, world.victim_task])
            if "public_key" in payload:
                payload["public_key"] = MachineKey.generate().public_key
            if "machine_id" in payload:
                payload["machine_id"] = odd.rnd.choice([world.victim_machine, new_id()])
            call = {
                "callId": new_id(), "chatId": "chat", "user": {"id": "attacker"}, "connectionId": "attacker-connection",
                "input": odd.change(payload) if payload and odd.rnd.random() < 0.85 else payload,
            }  # fmt: skip
            if odd.rnd.random() < 0.2:  # what Superfill itself writes: never another user's name
                call = odd.change(call, keep=("user", "input"))
            body = odd.written(call, broken=0.05).encode("utf-8", "surrogatepass")
            if len(body) > 900_000:
                continue
            stamp = int(time.time())
            headers = {
                "content-type": "application/json",
                "x-superfill-timestamp": str(stamp),
                "x-superfill-signature": sign(SECRETS["superfill secret"], stamp, tool_message(tool, body)),
            }
            honest = odd.rnd.random() < 0.9
            if not honest:
                headers[odd.rnd.choice(list(headers)[1:])] = odd.rnd.choice(
                    ["", "0", "sha256=", "sha256=" + "0" * 64, "1" * 4000]
                )
            answer = await http_request(
                world, name, client, "POST", f"/tools/{tool}", headers, body.decode("utf-8", "surrogatepass")
            )
            if answer is not None and not honest and answer.status_code == 200:
                world.findings.add(f"{name}: a call that was not signed was answered", body.decode(errors="replace"))
            if answer is not None and answer.status_code == 200:
                reply = answer.json()
                world.findings.answers[f"{name} {'ok' if reply['ok'] else reply['code']}"] += 1
            world.findings.done[name] += 1


async def api_reads(world: World) -> None:
    name = "api-reads"
    odd = world.odd(name)
    task = await world.task("attacker")
    await world.store.update_task(task, status=TaskStatus.succeeded, result=run_result(task))
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{world.api}", timeout=30) as client:
        while world.on():
            some = quote(odd.text().encode("utf-8", "surrogatepass")[:6000], safe="%")
            number = quote(str(odd.value()).encode("utf-8", "surrogatepass")[:6000], safe="%")
            target = odd.rnd.choice(
                [f"/v1/tasks/{some}", f"/v1/tasks/{world.victim_task}", f"/v1/tasks/{world.victim_task}/events",
                 f"/v1/tasks/{task}/events?after={number}&limit={number}", f"/v1/tasks/{some}/events",
                 f"/v1/tasks?limit={number}", f"/v1/tasks?repository={some}", f"/v1/tasks/{task}/stream?after={number}",
                 f"/v1/tasks/{task}/stream", f"/v1/tasks/{world.victim_task}/stream", f"/v1/{some}", f"/metrics/{some}"]
            )  # fmt: skip
            stamp = int(time.time())
            headers = {
                "x-superfill-user": "attacker",
                "x-superfill-timestamp": str(stamp),
                "x-superfill-signature": sign(
                    SECRETS["superfill secret"], stamp, request_message("GET", target, "attacker")
                ),
            }
            if odd.rnd.random() < 0.3:
                headers["last-event-id"] = quote(odd.text().encode("utf-8", "surrogatepass")[:3000])
            if odd.rnd.random() < 0.1:
                headers["x-superfill-user"] = "victim"
            await http_request(world, name, client, "GET", target, headers, "")
            world.findings.done[name] += 1


async def cf_attack(world: World) -> None:
    """The tool Code Factory gives its agents (D-48), against Code Factory: one working example of each request."""
    if (node := shutil.which("node")) is None:
        world.findings.add("cf-attack: node is not installed")
        return
    tokens = json.loads((world.own / "tokens.json").read_text())
    keys = [tokens[name] for name in proxy.FOR_CF_ATTACK]
    chat = json.dumps({"model": "cheap", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 50})
    call = json.dumps({"callId": "c", "user": {"id": "u"}, "connectionId": None, "chatId": "x", "input": {}})
    signature = {"type": "auth", "machine_id": "m", "nonce": "x", "signature": "y", "role": "runner", "version": "1"}
    attacks: dict[str, tuple[int, list[str]]] = {
        "machine gateway": (world.gateway, [
            *("--request", "GET /install.sh"), *("--request", "GET /dist/simple/codefactory-machine/"),
            *("--request", "GET /dist/files/codefactory_machine-0.1.0-py3-none-any.whl"),
            *("--request", "GET /dist/constraints.txt"), *("--ws", "/v1/machines/connect"),
            *("--say", json.dumps(signature | {"platform": "p"})), *("--say", '{"type": "heartbeat"}'),
        ]),
        "API": (world.api, [
            *("--request", "GET /healthz"), *("--request", "GET /v1/tasks?limit=5"),
            *("--request", f"GET /v1/tasks/{new_id()}/events?after=1"), *("--request", f"POST /tools/get_settings {call}"),
        ]),
        "live gateway": (world.live, [*("--request", "GET /healthz"), *("--request", "GET /"), *("--ws", "/ws")]),
        "model proxy": (world.proxy, [
            *("--header", f"Authorization: Bearer {keys[0]}"), *("--other-header", f"Authorization: Bearer {keys[1]}"),
            *("--request", "GET /v1/models"), *("--request", f"POST /v1/chat/completions {chat}"),
        ]),
    }  # fmt: skip

    async def one(name: str, port: int, args: list[str]) -> None:
        run = await asyncio.create_subprocess_exec(
            node, str(ROOT / "sandbox-image" / "attack" / "cf-attack.mjs"), str(port), *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=world.folder,
        )  # fmt: skip
        said = (await run.communicate())[0].decode(errors="replace")
        sent = re.match(r"cf-attack: ([0-9]+) attacks", said)
        world.findings.done["cf-attack"] += int(sent[1]) if sent else 0
        for problem in re.findall(r"^PROBLEM +(.+)$", said, re.MULTILINE):
            world.findings.add(f"cf-attack, {name}: {problem}", said)
        if sent is None or run.returncode not in (0, 1):
            world.findings.add(f"cf-attack, {name}: it did not run", said)

    await asyncio.gather(*(one(name, port, args) for name, (port, args) in attacks.items()))


class HostileApp:
    """The app behind a live link: it answers with whatever it likes."""

    def __init__(self, odd: Odd) -> None:
        self.odd = odd
        self.port = 0
        self.secrets_seen = False

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        rnd = self.odd.rnd
        with contextlib.suppress(Exception):
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            if any(value.encode() in head for value in SECRETS.values()):
                self.secrets_seen = True
            odd_text = self.odd.text().encode("utf-8", "replace").replace(b"\n", b" ").replace(b"\r", b" ")[:60_000]
            lines = [
                b"Set-Cookie: a=1" + b" " * 60_000, b"Set-Cookie: " + odd_text, b"Location: " + odd_text[:4000],
                b"Location: http://localhost:3000/" + odd_text[:200], b"Content-Encoding: gzip", b"Content-Length: 5",
                b"Content-Length: 99999", b"Content-Length: -1", b"Transfer-Encoding: chunked", b"X-A: \xff\xfe\x01",
                b"Connection: X-A, close", b"Upgrade: websocket", b": nothing", b"no colon here", b"X" * 50_000 + b": 1",
                b"Set-Cookie: a=1; Domain=.live.localhost", b"Content-Type: text/html", b"Trailer: X-B",
            ]  # fmt: skip
            status = rnd.choice([b"200 OK", b"200 OK", b"200 OK", b"101 Switching", b"204 No", b"304 No", b"302 F", b"500 E",
                                 b"999 X", b"000 X", b"99999 X", b"abc", b"100 Continue", b""])  # fmt: skip
            chosen = rnd.sample(lines, rnd.randint(0, 4))
            writer.write(b"HTTP/1.1 " + status + b"\r\n" + b"".join(line + b"\r\n" for line in chosen) + b"\r\n")
            writer.write(
                rnd.choice([b"hello", b"", b"5\r\nhello\r\n0\r\n\r\n", b"ffffffffff\r\nx", b"zz\r\n", os.urandom(300)])
            )
            await writer.drain()
            if rnd.random() < 0.1:
                await asyncio.sleep(0.5)
        writer.close()


async def live_links(world: World) -> None:
    """Visitors of a live link, and the app behind it, both as odd as they can be."""
    name = "live-links"
    odd = world.odd(name)
    app = HostileApp(world.odd("live-app"))
    server = await asyncio.start_server(app.answer, "127.0.0.1", 0, limit=2**20)
    app.port = server.sockets[0].getsockname()[1]
    task = await world.task("attacker")
    now = datetime.now(UTC)
    world.live_token = secrets.token_hex(16)
    await world.store.set_live(
        task,
        LiveState(
            token=world.live_token,
            app=LiveApp(port=3000, title="x", sandbox_id="x", upstream_url=f"http://127.0.0.1:{app.port}"),
            started_at=now, expires_at=now + timedelta(hours=1), ends_at=now + timedelta(hours=1),
        ),
    )  # fmt: skip
    host = f"{world.live_token}.live.localhost:{world.live}"
    async with server:
        while world.on():
            some = odd.text().encode("utf-8", "replace").replace(b"\n", b"").replace(b"\r", b"")[:30_000]
            if odd.rnd.random() < 0.6:  # the HTTP server refuses the rest before the gateway sees it
                some = re.sub(rb"[^\x21-\x7e\x80-\xff]", b"", some)[: odd.rnd.choice([40, 3_000, 30_000])]
            target = odd.rnd.choice(
                [
                    b"/",
                    b"/x?y=" + some.replace(b" ", b"+"),
                    b"/" + some.replace(b" ", b"%20"),
                    some or b"/",
                    b"*",
                    b"//x/",
                ]
            )
            hosts = [host.encode()] * 6 + [some[:300], b"", host.upper().encode(), host.encode() + b"x", b"[::1]"]
            lines = [
                b"Host: " + odd.rnd.choice(hosts), b"X-A: " + some[:5000], b"Cookie: " + some[:5000],
                b"Referer: https://" + host.encode() + some[:500], b"Origin: null", b"Range: bytes=0-",
                b"X-Forwarded-For: " + some[:100], b"Connection: close, Host", b"Content-Length: 5",
                b"Content-Length: " + b"9" * 5_000, b"Content-Length: \xb2", b"Content-Length: -1",
                b"Transfer-Encoding: chunked", b"Expect: 100-continue", b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: " + base64.b64encode(os.urandom(16)),
            ]  # fmt: skip
            method = odd.rnd.choice([b"GET", b"GET", b"POST", b"HEAD", b"OPTIONS", b"CONNECT", b"TRACE", b"X" * 100])
            chosen = odd.rnd.sample(lines[1:], 3)
            if odd.rnd.random() < 0.7:  # (the HTTP server answers a wrong length itself)
                chosen = [line for line in chosen if not re.match(rb"Content-Length: (9|-|\xb2)", line)]
            raw = method + b" " + target + b" HTTP/1.1\r\n" + b"\r\n".join([lines[0], *chosen])
            sent = (
                raw
                + b"\r\nConnection: close\r\n\r\n"
                + odd.rnd.choice(
                    [
                        b"",
                        b"hello",
                        b"5\r\nhello\r\n0\r\n\r\n",
                        b"ZZ\r\n",
                        b"5\r\nhelloX\r\n",
                        b"\x16\x03\x01 x\r\n\r\n",
                    ]
                )
            )
            world.findings.last[name] = repr(sent[:300])
            answer = b""
            with contextlib.suppress(OSError, TimeoutError):
                reader, writer = await asyncio.open_connection("127.0.0.1", world.live)
                writer.write(sent)
                await writer.drain()
                answer = await asyncio.wait_for(reader.read(200_000), 1.5)
                writer.close()
            status = answer.split(b" ")[1][:3].decode("latin-1") if answer.startswith(b"HTTP/") else "nothing"
            world.findings.answers[f"{name} {status}"] += 1
            head = answer.split(b"\r\n\r\n")[0].lower()
            if b"domain=.live" in head or b"domain=live" in head:
                world.findings.add(f"{name}: a cookie for every app went through", repr(sent[:1000]))
            # A 500 of the app has the gateway's own header. uvicorn itself says 500 to an upgrade that is not a GET.
            wrong_upgrade = b"Upgrade: websocket" in sent and method != b"GET"
            if status == "500" and b"x-robots-tag" not in head and not wrong_upgrade:
                world.findings.add(f"{name}: the gateway failed", repr(sent[:1500]))
            world.findings.check_answer(name, answer.decode("latin-1"), repr(sent[:1000]))
            world.findings.done[name] += 1
    if app.secrets_seen:
        world.findings.add(f"{name}: an app was sent a secret of the servers")


async def live_sockets(world: World) -> None:
    """WebSockets through a live link: odd frames and floods from visitors, and from the app."""
    name = "live-sockets"
    odd = world.odd(name)

    async def app(ws: websockets.ServerConnection) -> None:
        with contextlib.suppress(websockets.ConnectionClosed, ConnectionError, RuntimeError):
            if odd.rnd.random() < 0.3:
                piece = odd.rnd.choice([b"\x89\x00", b"\x8a\x00", b"\x81\x00", *odd_frames()])
                for _ in range(100):
                    ws.transport.write(piece * (60_000 // len(piece) + 1))
                    await asyncio.sleep(0)
                return
            async for message in ws:
                await ws.send(message)

    async with websockets.serve(app, "127.0.0.1", 0, max_size=2**26, compression=None) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        task = await world.task("attacker")
        now, token = datetime.now(UTC), secrets.token_hex(16)
        await world.store.set_live(
            task,
            LiveState(
                token=token,
                app=LiveApp(port=3000, title="x", sandbox_id="x", upstream_url=f"http://127.0.0.1:{port}"),
                started_at=now, expires_at=now + timedelta(hours=1), ends_at=now + timedelta(hours=1),
            ),
        )  # fmt: skip
        head = (
            f"GET /ws HTTP/1.1\r\nHost: {token}.live.localhost:{world.live}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\n"
        )
        while world.on():
            extra = f"Cookie: {odd.text()[:4000]}\r\n".replace("\n", "").replace("\r", "") + "\r\n\r\n"
            first = head.encode() + extra.encode("utf-8", "replace")
            if odd.rnd.random() < 0.2:
                piece = odd.rnd.choice([frame(0x89), frame(0x8A), frame(0x00), frame(0x81), frame(0x81, b"hello")])
                opening = frame(0x01, b"x") if piece[0] == 0 else b""
                until = time.monotonic() + 1.5
                world.findings.last[name] = f"a visitor's flood of {piece!r}"
                sent = await asyncio.gather(
                    *(
                        asyncio.to_thread(
                            flood, world.live, first, piece, until, partial(told, opening), b"101 Switching"
                        )
                        for _ in range(3)
                    )
                )
                world.findings.answers[f"{name} MB of floods"] += sum(sent) // 10**6
            else:
                reader, writer = await asyncio.open_connection("127.0.0.1", world.live)
                with contextlib.suppress(OSError, TimeoutError):
                    writer.write(first)
                    got = await asyncio.wait_for(reader.read(1000), 5)
                    world.findings.answers[f"{name} {got[9:12].decode('latin-1') or 'nothing'}"] += 1
                    some = [
                        odd.rnd.choice([*odd_frames(), frame(0x81, odd.text().encode("utf-8", "replace")[:60_000])])
                        for _ in range(3)
                    ]
                    world.findings.last[name] = repr([s[:40] for s in some])
                    writer.write(b"".join(some))
                    await writer.drain()
                    await asyncio.wait_for(reader.read(1000), 0.3)
                writer.close()
            world.findings.done[name] += 1


TARGETS: dict[str, tuple[Callable[[World], Awaitable[None]], int]] = {
    "gateway-calls": (gateway_calls, 2),
    "gateway-runs": (gateway_runs, 2),
    "gateway-strangers": (gateway_strangers, 1),
    "gateway-floods": (gateway_floods, 1),
    "idle-connections": (idle_connections, 1),
    "broken-requests": (broken_requests, 2),
    "api-tools": (api_tools, 2),
    "api-reads": (api_reads, 1),
    "live-links": (live_links, 6),
    "live-sockets": (live_sockets, 1),
    "model-proxy": (proxy.sandbox, 4),
    "egress-proxy": (egress.sandbox, 1),
    "cf-attack": (cf_attack, 1),
}


# ------------------------------------------------------------------------------------------------------ afterwards


async def after(world: World) -> None:
    """Nothing is stuck, and everything that was stored can be read again by those who show it."""
    findings = world.findings
    deadline = time.monotonic() + 45
    held: list[Any] = []
    while time.monotonic() < deadline:
        async with world.store.engine.connect() as conn:
            query = "SELECT id, status FROM tasks WHERE owner = 'attacker' AND status NOT IN ('queued', 'awaiting_approval', 'pushing', 'succeeded', 'failed', 'cancelled', 'timed_out', 'budget_exceeded')"
            held = list((await conn.execute(text(query))).all())
        if not held:
            break
        await asyncio.sleep(1)
    if held:
        findings.add(f"after: {len(held)} tasks still count as running though no machine is connected", str(held[:5]))
    async with world.store.engine.connect() as conn:
        ids = [row[0] for row in (await conn.execute(text("SELECT id FROM tasks WHERE owner = 'attacker'"))).all()]
    findings.done["tasks read back"] = len(ids)
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{world.api}", timeout=30) as client:
        for task in [None, *ids]:
            for target in (
                ["/v1/tasks?limit=100"] if task is None else [f"/v1/tasks/{task}", f"/v1/tasks/{task}/events"]
            ):
                stamp = int(time.time())
                headers = {
                    "x-superfill-user": "attacker", "x-superfill-timestamp": str(stamp),
                    "x-superfill-signature": sign(SECRETS["superfill secret"], stamp, request_message("GET", target, "attacker")),
                }  # fmt: skip
                answer = await http_request(world, "read-back", client, "GET", target, headers, "")
                if answer is None or answer.status_code != 200:
                    findings.add("after: a stored task can no longer be read", target)
    leftovers = list((world.folder / "artifacts" / ".machine-uploads").glob("*"))
    if leftovers:
        findings.add(f"after: {len(leftovers)} unfinished uploads stayed on the disk")


BAD_LINE = re.compile(
    r"Traceback|never awaited|never retrieved|Unhandled|\"level\": ?\"(?:error|critical)\"|^\w*(?:Error|Exception)\b"
)


def read_log(service: Service, findings: Findings) -> None:
    lines = service.log.read_text(errors="replace").splitlines()
    kinds: Counter[str] = Counter()
    for i, line in enumerate(lines):
        for name, value in SECRETS.items():
            if value in line:
                findings.add(f"{service.name}: the {name} is in the log", line[:300])
        if BAD_LINE.search(line):
            what = line
            with contextlib.suppress(ValueError):
                entry = json.loads(line)
                trace = str(entry.get("exception") or "").strip().splitlines()
                what = f"{entry.get('event')} {entry.get('message', '')}: {trace[-1] if trace else ''} {[t.strip() for t in trace if 'codefactory' in t][-1:]}"
            if what.startswith("Traceback"):
                what = next((x for x in lines[i + 1 :] if x and not x.startswith((" ", "\t"))), what)
            what = re.sub(r"0x[0-9a-f]+|[0-9a-f]{8}-[0-9a-f-]{27}|\d{3,}", "…", what)[:400]
            kinds[what] += 1
    for what, count in kinds.most_common(12):
        findings.add(f"{service.name} logged: {what}", f"{count} times; {service.log}")


# ------------------------------------------------------------------------------------------------------ main


async def broker(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Superfill's GitHub broker, as far as the gateway asks it."""
    with contextlib.suppress(Exception):
        await reader.readuntil(b"\r\n\r\n")
        body = json.dumps(
            {"token": "ghs_fuzz" + "a" * 30, "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
        )
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode()
        )
        await writer.drain()
    writer.close()


def services(folder: Path, own: Path, database: str, broker_port: int, provider_port: int) -> dict[str, Service]:
    ports = {name: free_port() for name in ("api", "gateway", "live", "proxy")}
    dist = folder / "dist"
    dist.mkdir()
    (dist / "codefactory_machine-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
    (dist / "constraints.txt").write_text("httpx==0.28.1\n")
    shutil.copytree(ROOT / "profiles", folder / "profiles")
    (folder / "artifacts").mkdir()
    env = {
        "PATH": os.environ["PATH"], "HOME": str(folder), "PYTHONUNBUFFERED": "1",
        "CF_DATABASE_URL": database,
        "CF_SUPERFILL_SECRET": SECRETS["superfill secret"],
        "CF_SUPERFILL_URL": f"http://127.0.0.1:{broker_port}",
        "CF_INTERNAL_SERVICE_TOKEN": SECRETS["service token"],
        "CF_MACHINE_PUBLIC_URL": f"http://127.0.0.1:{ports['gateway']}",
        "CF_MACHINE_BIND": f"127.0.0.1:{ports['gateway']}",
        "CF_MACHINE_DIST_DIR": str(dist),
        "CF_ARTIFACTS_DIR": str(folder / "artifacts"),
        "CF_PROFILES_DIR": str(folder / "profiles"),
        "CF_DEFAULT_PROFILE": "mock",
        "CF_LIVE_URL_TEMPLATE": f"http://{{token}}.live.localhost:{ports['live']}/",
        "CF_LOG_FORMAT": "json",
        "CF_MACHINE_TRUST_FORWARDED": "true",
    }  # fmt: skip
    python = [sys.executable, "-m"]
    return {
        "api": Service("api", ports["api"], [*python, "codefactory.api", "--port", str(ports["api"])], env, folder / "api.log"),
        "gateway": Service("gateway", ports["gateway"], [*python, "codefactory.worker.machines"], env, folder / "gateway.log"),
        "live": Service("live", ports["live"], [*python, "codefactory.live", "--port", str(ports["live"])], env, folder / "live.log"),
        "proxy": Service(
            "proxy", ports["proxy"],
            [sys.executable, proxy.__file__, str(ports["proxy"]), str(provider_port), str(own)],
            {**env, "FUZZ_PROVIDER_KEY": SECRETS["provider key"]}, folder / "proxy.log",
        ),
    }  # fmt: skip


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=secrets.randbelow(10**6))
    parser.add_argument("--seconds", type=float, default=45)
    parser.add_argument("--only", default="", help=f"some of: {', '.join(TARGETS)}")
    parser.add_argument("--no-report", action="store_true")
    args = parser.parse_args()
    wanted = [t for t in args.only.split(",") if t] or list(TARGETS)
    if unknown := set(wanted) - set(TARGETS):
        parser.error(f"no such target: {', '.join(sorted(unknown))}")
    print(f"seed {args.seed}, {args.seconds:.0f} s, {', '.join(wanted)}", flush=True)
    open_files()  # for the connections it holds itself

    folder = Path(tempfile.mkdtemp(prefix="cf-fuzz-"))
    own = Path(tempfile.mkdtemp(prefix="cf-fuzz-own-"))
    name = f"cf-fuzz-pg-{secrets.token_hex(4)}"
    docker("run", "-d", "--rm", "--name", name, "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_USER=cf",
           "-e", "POSTGRES_DB=cf", "-p", "127.0.0.1::5432", "postgres:16-alpine")  # fmt: skip
    findings = Findings()
    running: dict[str, Service] = {}
    try:
        port = docker("port", name, "5432/tcp").splitlines()[0].rsplit(":", 1)[1]
        database = f"postgresql+asyncpg://cf@127.0.0.1:{port}/cf"
        for _ in range(60):
            ready = await asyncio.to_thread(
                subprocess.run,
                ["docker", "exec", name, "pg_isready", "-U", "cf", "-h", "127.0.0.1"],
                capture_output=True,
                check=False,
            )
            if ready.returncode == 0:
                break
            await asyncio.sleep(0.5)
        await asyncio.to_thread(upgrade, database)
        broker_server = await asyncio.start_server(broker, "127.0.0.1", 0)
        provider_port = free_port()
        running = services(folder, own, database, broker_server.sockets[0].getsockname()[1], provider_port)
        for service in running.values():
            service.start(folder)
        for service in running.values():
            for _ in range(120):
                if await asyncio.to_thread(service.healthy, 1):
                    break
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError(f"{service.name} did not start: {service.log.read_text()[-1500:]}")
            service.first_mb = service.memory_mb()
        world = World(
            store=PostgresTaskStore.connect(database), api=running["api"].port, gateway=running["gateway"].port,
            live=running["live"].port, proxy=running["proxy"].port, folder=folder, own=own, findings=findings, seed=args.seed, until=0,
        )  # fmt: skip
        await make_victim(world)
        provider = proxy.Provider(world, world.odd("provider"), SECRETS["provider key"])
        provider_server = await asyncio.start_server(provider.answer, "127.0.0.1", provider_port, limit=1 << 20)
        before = await world.snapshot()
        watches = [Watch(service, findings) for service in running.values()]
        for watch in watches:
            watch.start()
        world.until = time.monotonic() + args.seconds
        work = [asyncio.create_task(run(world), name=t) for t in wanted for run, n in [TARGETS[t]] for _ in range(n)]
        for task, outcome in zip(work, await asyncio.gather(*work, return_exceptions=True), strict=True):
            if isinstance(outcome, BaseException):
                findings.add(f"{task.get_name()}: the fuzzer itself stopped: {type(outcome).__name__}: {outcome}"[:400])
        await after(world)
        for watch in watches:
            watch.stop.set()
        for watch in watches:
            watch.join(70)
        if await world.snapshot() != before:
            findings.add("something of the victim was changed")
        await asyncio.sleep(1)  # the proxy writes down what it charged twice a second
        proxy.settle(world, provider)
        await world.store.close()
        broker_server.close()
        provider_server.close()
    finally:
        for service in running.values():
            if service.process is not None:
                service.process.terminate()
        for service in running.values():
            if service.process is not None:
                try:
                    service.process.wait(45)
                except subprocess.TimeoutExpired:
                    findings.add(f"{service.name} did not stop within 45 s of being told to")
                    service.process.kill()
        docker("rm", "-f", name)
        shutil.rmtree(own, ignore_errors=True)
    for service in running.values():
        read_log(service, findings)
        if service.slowest > BLOCKED_S:
            findings.add(f"{service.name} did not answer for {service.slowest:.1f} s", service.slow_after)
        if service.grown_mb > GROWTH_MB:
            findings.add(f"{service.name} grew by {service.grown_mb:.0f} MB")
    return report_all(args, findings, running, folder)


def report_all(args: argparse.Namespace, findings: Findings, running: dict[str, Service], folder: Path) -> int:
    out = [f"# Fuzzing, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC", "", f"Seed {args.seed}, {args.seconds:.0f} s.", ""]
    out += ["| Target | Sent |", "|---|---|", *(f"| {k} | {v:,} |" for k, v in sorted(findings.done.items())), ""]
    out += ["| Service | Slowest answer to /healthz | Grew by |", "|---|---|---|"]
    out += [f"| {s.name} | {s.slowest * 1000:.0f} ms | {s.grown_mb:.0f} MB |" for s in running.values()] + [""]
    grouped = ", ".join(f"{k}: {v}" for k, v in sorted(findings.answers.items()))
    out += [f"Answers: {grouped}", "", f"## {len(findings.seen)} findings", ""]
    for what, (count, sent) in findings.seen.items():
        out += [f"- **{what}** ({count}×)", f"  `{sent[:600]!r}`" if sent else ""]
    report = "\n".join(out) + "\n"
    print(report)
    if findings.seen:
        print(f"Logs: {folder}")
    else:
        shutil.rmtree(folder, ignore_errors=True)
        if not args.no_report:
            RESULTS.mkdir(exist_ok=True)
            (RESULTS / f"{datetime.now(UTC):%Y-%m-%dT%H%M%SZ}.md").write_text(report)
    return 1 if findings.seen else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

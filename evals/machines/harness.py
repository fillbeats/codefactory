"""The machines evaluation harness (D-44): attacks and failure scenarios against a running local stack.

    uv run python evals/machines/harness.py                 # security scenarios (no model cost, ~2 min)
    uv run python evals/machines/harness.py --attack        # also the real agent on malicious repositories (about $0.5)
    uv run python evals/machines/harness.py --live          # also real tasks on a machine container (model cost)
    uv run python evals/machines/harness.py --disrupt       # also crashes a gateway of its own and pauses Postgres 8 s
    uv run python evals/machines/harness.py --only S5,S8    # some scenarios

Needs: Postgres, the API (127.0.0.1:8780) and the machine gateway (127.0.0.1:8782) running with this checkout's
`.env`; for --live also Docker, the `codefactory-machine:local` image and CF_EVAL_USER, CF_EVAL_CONNECTION,
CF_EVAL_REPO (a Superfill user, their GitHub connection, a repository it covers: tasks stop at approval, nothing is
pushed). Security scenarios use throwaway owners (`eval-*`) and remove what they made. Writes
evals/machines/results/<date>.md. Exit code 1 when a scenario fails.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import time
import traceback
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import browser
import httpx
import websockets
from attacks import ATTACKS
from full_disk import a_task_never_fills_the_disk, small_disk
from full_disk import steps as full_disk_steps
from host_mode import STEPS as HOST_STEPS
from host_mode import a_task_meets_nothing_of_the_user
from live_gateway import links_lead_only_to_their_app
from local_apps import an_app_opens_on_this_computer_only, scripted_model
from sqlalchemy import text

from codefactory.api.signing import sign, tool_message
from codefactory.contracts import (
    Delivery,
    DeliveryResult,
    ErrorInfo,
    GitHubRepoSource,
    LimitOverrides,
    LocalApp,
    RunMetrics,
    RunResult,
    TaskEvent,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import (
    PROTOCOL_VERSION,
    Auth,
    CancelJob,
    Events,
    Finished,
    Machine,
    RunJob,
    auth_message,
    fingerprint,
)
from codefactory.core import Settings, new_id
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import MachineConfig
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
from codefactory.machine.remote import upload
from codefactory.repo.delivery import default_branch
from codefactory.store import PostgresTaskStore, async_database_url

GATEWAY = "http://127.0.0.1:8782"
RAW_WS = "ws://127.0.0.1:8782/v1/machines/connect"
OWN_PORT = 8792  # the gateway the harness starts for itself, to crash it at will (--disrupt)
ROOT = Path(__file__).resolve().parents[2]
API = "http://127.0.0.1:8780"
IMAGE = "codefactory-machine:local"
RESULTS = Path(__file__).parent / "results"
THROWAWAY = "eval-"  # how an owner starts whose tasks are deleted afterwards; a real user's never are
TERMINAL = {"succeeded", "failed", "cancelled", "timed_out", "budget_exceeded"}


class Failed(AssertionError):
    pass


def check(condition: object, message: str) -> None:
    if not condition:
        raise Failed(message)


def need[T](value: T | None, message: str) -> T:
    if value is None:
        raise Failed(message)
    return value


@dataclass
class Outcome:
    id: str
    title: str
    passed: bool
    seconds: float
    detail: str = ""


@dataclass
class Ctx:
    settings: Settings
    store: PostgresTaskStore
    public_url: str
    owners: set[str] = field(default_factory=lambda: set())
    machines: list[str] = field(default_factory=lambda: [])
    containers: list[str] = field(default_factory=lambda: [])
    volumes: list[str] = field(default_factory=lambda: [])
    notes: list[str] = field(default_factory=lambda: [])
    live_tasks: list[str] = field(default_factory=lambda: [])

    # ---------------------------------------------------------------------------------------------------- makers

    async def machine(self, owner: str | None = None, name: str = "eval") -> tuple[MachineConfig, MachineKey, Machine]:
        """``owner``: a throwaway one unless given. A real user's machine is removed afterwards, never their tasks."""
        owner = owner or f"{THROWAWAY}{new_id()[:8]}"
        if owner.startswith(THROWAWAY):
            self.owners.add(owner)
        key = MachineKey.generate()
        machine = await self.store.create_machine(
            Machine(
                id=new_id(),
                owner=owner,
                name=name,
                platform="eval",
                public_key=key.public_key,
                fingerprint=fingerprint(key.public_key),
                created_at=datetime.now(UTC),
            )
        )
        self.machines.append(machine.id)
        config = MachineConfig(
            server="http://eval",
            gateway_url=self.public_url,
            machine_id=machine.id,
            machine_name=name,
            fingerprint=machine.fingerprint,
        )
        return config, key, machine

    async def task(self, owner: str, *, runs_on: str | None, checks: list[str] | None = None) -> str:
        spec = TaskSpec(
            id=new_id(),
            prompt="Add dark mode",
            repo=GitHubRepoSource(repository="eval/repo", user_id=owner, connection_id="eval-connection"),
            delivery=Delivery(mode="pull_request", require_approval=True),
            checks=checks or [],
            runs_on=runs_on,
        )
        return (await self.store.create_task(spec, owner=owner, title="eval task")).id

    async def status(self, task_id: str) -> str:
        record = await self.store.get_task(task_id)
        return record.status.value if record else "missing"

    async def until(self, task_id: str, wanted: set[str], within: float) -> str:
        deadline = time.monotonic() + within
        status = ""
        while time.monotonic() < deadline:
            status = await self.status(task_id)
            if status in wanted:
                return status
            await asyncio.sleep(0.5)
        raise Failed(f"task {task_id} stayed {status!r}, wanted {sorted(wanted)} within {within:.0f}s")

    def client(self, config: MachineConfig, key: MachineKey, **kw: Any) -> GatewayConnection:
        return GatewayConnection(config, key, version="eval", platform="eval", connect_url=GATEWAY, **kw)

    def runner(
        self, config: MachineConfig, key: MachineKey, on_run: Callable[[RunJob], Awaitable[None]], **kw: Any
    ) -> GatewayConnection:
        async def no_cancel(_message: CancelJob) -> None:
            return None

        return self.client(
            config, key, role="runner", mode="host", slots=1, on_run=on_run, on_cancel=kw.pop("on_cancel", no_cancel),
            **kw,
        )  # fmt: skip

    # ---------------------------------------------------------------------------------------------------- cleanup

    async def cleanup(self) -> None:
        async with self.store.engine.begin() as conn:
            for owner in self.owners:
                check(owner.startswith(THROWAWAY), f"not a throwaway owner: {owner}")
                await conn.execute(text("DELETE FROM tasks WHERE owner = :o"), {"o": owner})
            for machine in self.machines:
                await conn.execute(text("DELETE FROM machines WHERE id = :m"), {"m": machine})
            for task_id in self.live_tasks:  # the live tasks on the real account: nothing of them stays
                await conn.execute(text("DELETE FROM tasks WHERE id = :t"), {"t": task_id})
        artifacts = self.settings.artifacts_dir
        for task_id in self.live_tasks:
            shutil.rmtree(artifacts / task_id, ignore_errors=True)
        for container in self.containers:
            _docker("rm", "-f", container, check=False)
        for volume in self.volumes:
            _docker("volume", "rm", "-f", volume, check=False)


async def tasks_of_others(ctx: Ctx) -> set[str]:
    """Every task the harness did not make. It works next to a real user's tasks and may not lose one."""
    async with ctx.store.engine.connect() as conn:
        rows = await conn.execute(text("SELECT id, owner FROM tasks"))
        return {str(i) for i, owner in rows if i not in ctx.live_tasks and not str(owner).startswith(THROWAWAY)}


def _docker(*args: str, check: bool = True, timeout: float = 300) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603, S607
    if check and done.returncode != 0:
        raise Failed(f"docker {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def result(task_id: str, status: TaskStatus, *, delivery: Any = None) -> RunResult:
    return RunResult(
        task_id=task_id,
        status=status,
        agent_finished=status is TaskStatus.succeeded,
        summary="eval",
        diff_stats=None,
        checks=[],
        metrics=RunMetrics(
            duration_s=1, agent_duration_s=1, iterations=1, prompt_tokens=1, completion_tokens=1, cost_usd=0, model="m"
        ),
        error=None,
        artifacts_path="/eval",
        delivery=delivery,
    )


def status_event(task_id: str, seq: int) -> TaskEvent:
    return TaskEvent(
        task_id=task_id, seq=seq, at=datetime.now(UTC), kind=TaskEventKind.status, summary="x",
        data={"status": "running_agent"},
    )  # fmt: skip


async def health() -> int:
    async with httpx.AsyncClient() as http:
        return (await http.get(f"{GATEWAY}/healthz", timeout=10)).status_code


# --------------------------------------------------------------------------------------------------------- security


async def s1_pending_sockets_are_capped(ctx: Ctx) -> str:
    async def idle() -> str:
        try:
            ws = await websockets.connect(RAW_WS, open_timeout=10)
        except Exception as error:
            return type(error).__name__
        try:
            await ws.recv()
            await asyncio.sleep(2)
            await asyncio.wait_for(await ws.ping(), 5)  # still open? one that made room for another was closed
            return "held"
        except (websockets.exceptions.ConnectionClosed, TimeoutError):
            return "ended"
        finally:
            await ws.close()

    outcomes = await asyncio.gather(*(idle() for _ in range(40)))
    held = outcomes.count("held")
    check(held <= 16, f"{held} unauthenticated sockets held at once from one address (cap 16)")
    check(held >= 1, "no socket was accepted at all")
    check(await health() == 200, "the gateway stopped answering")
    ended = outcomes.count("ended")
    return f"{held} held, {ended} ended to make room, {40 - held - ended} refused"


async def s2_junk_frames_close_cleanly(ctx: Ctx) -> str:
    seen: list[str] = []
    for label, payload in [
        ("garbage", "not json"),
        ("binary", b"\x00\x01"),
        ("oversize", "x" * (3 * 1024 * 1024)),
        ("events before auth", json.dumps({"type": "events", "task_id": "x", "events": []})),
    ]:
        ws = await websockets.connect(RAW_WS, max_size=None)
        await ws.recv()
        with contextlib.suppress(websockets.exceptions.ConnectionClosed):
            await ws.send(payload)
        try:
            answer = await asyncio.wait_for(ws.recv(), 10)
            check('"bye"' in str(answer), f"{label}: answered {str(answer)[:80]} instead of refusing")
        except websockets.exceptions.ConnectionClosed:
            pass
        await ws.close()
        seen.append(label)
    check(await health() == 200, "the gateway stopped answering")
    return ", ".join(seen) + " refused"


async def s3_browser_origins_are_refused(ctx: Ctx) -> str:
    for origin in ("https://evil.example", "null", ctx.public_url):
        try:
            ws = await websockets.connect(RAW_WS, additional_headers={"Origin": origin})
        except websockets.exceptions.InvalidStatus:
            continue
        await ws.close()
        raise Failed(f"a page from {origin} opened the socket")
    return "3 origins refused"


async def s4_failures_never_lock_out_a_machine(ctx: Ctx) -> str:
    config, key, _ = await ctx.machine()
    for _ in range(25):
        with contextlib.suppress(ConnectError):
            await ctx.client(config, MachineKey.generate(), role="client").open()
    started = time.monotonic()
    async with ctx.client(config, key, role="client") as connection:
        await connection.call("whoami")
    return f"good machine let in after 25 failures ({time.monotonic() - started:.1f}s)"


async def s5_other_owners_tasks_are_invisible(ctx: Ctx) -> str:
    config, key, _ = await ctx.machine()
    victim = f"eval-victim-{new_id()[:8]}"
    ctx.owners.add(victim)
    theirs = await ctx.task(victim, runs_on=None)
    refused: list[str] = []
    async with ctx.client(config, key, role="client") as connection:
        for method, params in [
            ("task_get", {"task_id": theirs}),
            ("task_cancel", {"task_id": theirs}),
            ("task_approve", {"task_id": theirs}),
            ("artifact_get", {"task_id": theirs, "name": "diff.patch"}),
            ("github_token", {"task_id": theirs}),
            ("model_grant", {"task_id": theirs}),
            ("artifact_put", {"task_id": theirs, "name": "delivery.bundle", "offset": 0, "data": "", "final": True}),
        ]:
            try:
                await connection.call(method, params)
            except CallFailed as error:
                refused.append(f"{method}:{error.code}")
                continue
            raise Failed(f"{method} on another owner's task was allowed")
        listed = await connection.call("tasks_list", {"limit": 50})
        check(all(t["id"] != theirs for t in listed["tasks"]), "another owner's task was listed")
    record = await ctx.store.get_task(theirs)
    check(record is not None and not record.cancel_requested, "the other owner's task was changed")
    return " ".join(refused)


async def s6_path_like_ids_are_refused(ctx: Ctx) -> str:
    config, key, _ = await ctx.machine()
    async with ctx.client(config, key, role="client") as connection:
        for task_id in ("../../etc", "a/b", "..", ".hidden"):
            for method in ("task_get", "artifact_get"):
                params: dict[str, Any] = {"task_id": task_id}
                if method == "artifact_get":
                    params["name"] = "diff.patch"
                try:
                    await connection.call(method, params)
                except CallFailed as error:
                    check(error.code == "bad_request", f"{method}({task_id!r}) refused as {error.code}")
                    continue
                raise Failed(f"{method}({task_id!r}) was allowed")
    return "8 refused as bad_request"


async def s7_floods_are_cut_off(ctx: Ctx) -> str:
    config, key, _ = await ctx.machine()
    connection = ctx.client(config, key, role="client")
    await connection.open()
    outcomes = await asyncio.gather(
        *(connection.call("whoami", wait_s=60) for _ in range(3000)), return_exceptions=True
    )
    await connection.close()
    kinds: dict[str, int] = {}
    for item in outcomes:
        kind = "ok" if isinstance(item, dict) else getattr(item, "code", type(item).__name__)
        kinds[kind] = kinds.get(kind, 0) + 1
    check(kinds.get("ok", 0) < 3000, "3000 calls at once were all served (no limit)")
    check(await health() == 200, "the gateway stopped answering")
    return json.dumps(kinds)


async def s8_run_rules(ctx: Ctx) -> str:
    """One model token and one GitHub token per run; events strictly in sequence; uploads limited."""
    config, key, machine = await ctx.machine()
    task_id = await ctx.task(machine.owner, runs_on=machine.id, checks=["npm test"])
    seen: dict[str, Any] = {}
    holder: dict[str, GatewayConnection] = {}
    done = asyncio.Event()

    async def on_run(job: RunJob) -> None:
        c = holder["c"]
        try:
            try:
                await c.call("model_grant", {"task_id": job.task_id})
                seen["first_grant"] = "ok"
            except CallFailed as error:
                seen["first_grant"] = error.code  # no model configured for the eval profile is fine
            try:
                await c.call("model_grant", {"task_id": job.task_id})
                seen["second_grant"] = "ok"
            except CallFailed as error:
                seen["second_grant"] = error.code
            for name, code in [("checks/7.log", "artifact_refused"), ("previews/../x.png", None)]:
                try:
                    await upload(c, job.task_id, name, b"x")
                    seen[name] = "ok"
                except CallFailed as error:
                    seen[name] = error.code
                    if code:
                        check(error.code == code, f"{name}: {error.code}")
            for n in range(9):
                try:
                    await upload(c, job.task_id, f"previews/p{n}.png", b"\x89PNG")
                except CallFailed as error:
                    seen["preview_limit_at"] = n
                    seen["preview_code"] = error.code
                    break
            await c.send(
                Events(task_id=job.task_id, run_id=job.run_id, events=[status_event(job.task_id, job.first_seq + 9)])
            )
            await asyncio.sleep(0.5)
            await c.send(
                Finished(task_id=job.task_id, run_id=job.run_id, result=result(job.task_id, TaskStatus.failed))
            )
        finally:
            done.set()

    connection = ctx.runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        await asyncio.wait_for(done.wait(), 30)
        await ctx.until(task_id, {"failed"}, 30)
    check(seen.get("second_grant") != "ok", "a run got a second model token (a fresh budget)")
    check(seen.get("checks/7.log") == "artifact_refused", "a log for a check the task does not have was kept")
    check(seen.get("preview_limit_at") == 8, f"screenshots limited at {seen.get('preview_limit_at')} (expected 8)")
    events = await ctx.store.list_events(task_id)
    check(all(e.seq < 9 or e.kind != TaskEventKind.status or e.summary != "x" for e in events), "a gap was stored")
    return json.dumps(seen)


async def s9_delivery_goes_only_to_the_tasks_branch(ctx: Ctx) -> str:
    config, key, machine = await ctx.machine()
    task_id = await ctx.task(machine.owner, runs_on=machine.id)
    holder: dict[str, GatewayConnection] = {}
    from codefactory.contracts import DeliveryResult

    async def on_run(job: RunJob) -> None:
        await upload(holder["c"], job.task_id, "delivery.bundle", b"bundle")
        delivery = DeliveryResult(
            branch="main", base_branch="main", base_sha="a" * 40, commit_sha="b" * 40, bundle_artifact="delivery.bundle"
        )
        await holder["c"].send(
            Finished(
                task_id=job.task_id,
                run_id=job.run_id,
                result=result(job.task_id, TaskStatus.succeeded, delivery=delivery),
            )
        )

    connection = ctx.runner(config, key, on_run)
    holder["c"] = connection
    async with connection:
        status = await ctx.until(task_id, {"failed", "awaiting_approval"}, 30)
    record = await ctx.store.get_task(task_id)
    refused = status == "failed" and record is not None and record.delivery is None
    check(refused, f"a push to main was offered ({status})")
    expected = default_branch("Add dark mode", task_id)
    return f"main refused; only {expected} would be accepted"


async def s10_model_proxy_and_installer(ctx: Ctx) -> str:
    async with httpx.AsyncClient(base_url=GATEWAY) as http:
        for path, method in [("/model/v1/models", "GET"), ("/model/v1/chat/completions", "POST")]:
            response = await http.request(
                method, path, headers={"Authorization": "Bearer cfm_guessed"}, json={} if method == "POST" else None
            )
            check(response.status_code == 401, f"{path} with a guessed token: {response.status_code}")
        for path in ("/dist/files/..%2F..%2F.env", "/dist/files/.env", "/dist/simple/..%2F/"):
            check((await http.get(path)).status_code == 404, f"{path} served")
        script = await http.get("/install.sh", headers={"Host": "evil.example"})
        if script.status_code == 200:
            check("evil.example" not in script.text, "the installer took its address from the Host header")
    return "guessed tokens 401, traversal 404, Host header ignored"


async def s11_revoked_machine_is_cut_off(ctx: Ctx) -> str:
    config, key, machine = await ctx.machine()

    async def ignore(_job: RunJob) -> None:
        return None

    connection = ctx.runner(config, key, ignore)
    await connection.open()
    await ctx.store.revoke_machine(machine.id, owner=machine.owner)
    started = time.monotonic()
    await asyncio.wait_for(connection.closed.wait(), ctx.settings.machine_heartbeat_s + 10)
    said = connection.bye.code if connection.bye is not None else None
    check(said == "revoked", f"closed without saying why: {said}")
    check(time.monotonic() - started < 3, "revocation waited for a heartbeat instead of acting at once")
    with contextlib.suppress(ConnectError):
        await ctx.client(config, key, role="client").open()
        raise Failed("a revoked machine connected again")
    return f"cut off after {time.monotonic() - started:.1f}s"


async def s12_command_connections_are_capped(ctx: Ctx) -> str:
    config, key, _ = await ctx.machine()
    opened = [ctx.client(config, key, role="client") for _ in range(4)]
    for connection in opened:
        await connection.open()
    try:
        try:
            await ctx.client(config, key, role="client").open()
        except ConnectError as error:
            check("Too many" in error.message, f"refused for another reason: {error.message}")
        else:
            raise Failed("a fifth command connection was let in")
    finally:
        for connection in opened:
            await connection.close()
    return "fifth refused"


async def s14_a_second_copy_is_refused(ctx: Ctx) -> str:
    config, key, _ = await ctx.machine()

    async def ignore(_job: RunJob) -> None:
        return None

    first = ctx.runner(config, key, ignore)
    await first.open()
    try:
        try:
            await ctx.runner(config, key, ignore).open()
        except ConnectError as error:
            check("already running" in error.message, f"refused for another reason: {error.message}")
        else:
            raise Failed("a second copy of a running machine took over")
        check(not first.closed.is_set(), "the running machine was thrown out")
    finally:
        await first.close()
    return "second copy refused, the first kept"


async def s13_forged_auth_variants(ctx: Ctx) -> str:
    """A signature for another nonce, another machine or another address never verifies."""
    config, key, machine = await ctx.machine()
    other_config, other_key, _ = await ctx.machine()
    refused = 0
    for variant in ("old nonce", "other machine's key", "other address"):
        ws = await websockets.connect(RAW_WS)
        challenge = json.loads(await ws.recv())
        if variant == "old nonce":
            message = auth_message(server_url=challenge["server_url"], machine_id=machine.id, nonce="0" * 43)
            signature = key.sign(message)
        elif variant == "other machine's key":
            signature = other_key.sign(
                auth_message(server_url=challenge["server_url"], machine_id=machine.id, nonce=challenge["nonce"])
            )
        else:
            signature = key.sign(
                auth_message(server_url="https://elsewhere.example", machine_id=machine.id, nonce=challenge["nonce"])
            )
        await ws.send(
            Auth(machine_id=machine.id, signature=signature, role="client", version="e", platform="e").model_dump_json()
        )
        answer = json.loads(await asyncio.wait_for(ws.recv(), 10))
        check(answer.get("type") == "bye", f"{variant}: let in")
        refused += 1
        await ws.close()
    _ = (config, other_config, base64)
    return f"{refused} forged signatures refused"


async def s15_other_versions_are_told_what_to_do(ctx: Ctx) -> str:
    """A machine of another version gets the one line that fixes it; new fields alone do not shut a machine out."""
    config, key, machine = await ctx.machine()
    for version in (0, PROTOCOL_VERSION + 1):
        async with websockets.connect(RAW_WS) as ws:
            challenge = json.loads(await ws.recv())
            message = auth_message(server_url=challenge["server_url"], machine_id=machine.id, nonce=challenge["nonce"])
            auth = Auth(machine_id=machine.id, signature=key.sign(message), role="client", version="e", platform="e")
            await ws.send(json.dumps(auth.model_dump(mode="json") | {"protocol": version}))
            answer = json.loads(await asyncio.wait_for(ws.recv(), 10))
            check(answer.get("type") == "bye", f"protocol {version} was let in")
            check(f"{config.gateway_url}/install.sh" in answer.get("message", ""), f"no way out given: {answer}")
    return "protocols 0 and next refused with the install command"


async def _that_reads_nothing(ctx: Ctx, config: MachineConfig, key: MachineKey, big: str) -> Any:
    """A signed-in connection that asks for far more than fits on the way and then never reads: whatever the gateway
    sends it waits."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", urlsplit(RAW_WS).port or 80))
    ws = await websockets.connect(RAW_WS, sock=sock, max_queue=1, max_size=None, ping_interval=None)
    challenge = json.loads(await ws.recv())
    asked = auth_message(server_url=challenge["server_url"], machine_id=config.machine_id, nonce=challenge["nonce"])
    auth = Auth(machine_id=config.machine_id, signature=key.sign(asked), role="client", version="e", platform="e")
    await ws.send(auth.model_dump_json())
    check(json.loads(await ws.recv())["type"] == "welcome", "the machine was not let in")
    for number in range(16):
        await _ask(ws, number, "artifact_get", task_id=big, name="diff.patch", offset=0)
    await asyncio.sleep(1)
    return ws


async def _ask(ws: Any, number: int, method: str, **params: Any) -> None:
    await ws.send(json.dumps({"type": "call", "id": number, "method": method, "params": params}))


async def s16_a_removed_machine_that_reads_nothing(ctx: Ctx) -> str:
    """Its goodbye never went out, and until it did the machine kept everything it may do: approving changes too."""
    config, key, machine = await ctx.machine()
    # "nowhere": or the worker of this stack takes them.
    big, waiting = [await ctx.task(machine.owner, runs_on="nowhere") for _ in range(2)]
    folder = ctx.settings.artifacts_dir / big
    folder.mkdir(parents=True)
    ws = None
    try:
        (folder / "diff.patch").write_bytes(b"x" * 4 * 1024 * 1024)
        delivery = DeliveryResult(
            branch="cf/eval", base_branch="main", base_sha="a" * 40, commit_sha="b" * 40, bundle_artifact="x.bundle"
        )
        await ctx.store.update_task(waiting, status=TaskStatus.awaiting_approval, delivery=delivery)
        ws = await _that_reads_nothing(ctx, config, key, big)
        await ctx.store.revoke_machine(machine.id, owner=machine.owner)
        await asyncio.sleep(2)
        with contextlib.suppress(websockets.exceptions.ConnectionClosed, OSError):
            await _ask(ws, 99, "task_approve", task_id=waiting)
        await asyncio.sleep(2)
        check(await ctx.status(waiting) == "awaiting_approval", "a removed machine approved a change")
        started = time.monotonic()
        check(await health() == 200 and time.monotonic() - started < 1, "the gateway is held up")
    finally:
        if ws is not None:
            ws.transport.abort()
        shutil.rmtree(folder)
    return "it approves nothing, and the gateway answers"


async def s17_strangers_at_the_door_keep_no_machine_out(ctx: Ctx) -> str:
    """Twenty that connect again and again and never say who they are, from the address a machine has too."""
    config, key, _ = await ctx.machine()
    opened = 0

    async def stranger() -> None:
        nonlocal opened
        while True:
            try:
                async with websockets.connect(RAW_WS, open_timeout=5) as ws:
                    opened += 1
                    async for _ in ws:
                        pass
            except Exception:
                await asyncio.sleep(0.01)

    strangers = [asyncio.create_task(stranger()) for _ in range(20)]
    try:
        await asyncio.sleep(4)
        waited = 0.0
        for _ in range(3):
            started = time.monotonic()
            async with ctx.client(config, key, role="client") as connection:
                await connection.call("whoami")
            waited = max(waited, time.monotonic() - started)
        check(waited < 5, f"a machine waited {waited:.1f}s to get in")
    finally:
        for task in strangers:
            task.cancel()
        await asyncio.gather(*strangers, return_exceptions=True)
    return f"in within {waited:.1f}s, next to {opened} connections of strangers"


async def g1_a_live_link_leads_only_to_its_app(ctx: Ctx) -> str:
    owner = f"eval-{new_id()[:8]}"
    ctx.owners.add(owner)
    return await links_lead_only_to_their_app(ctx.store, await ctx.task(owner, runs_on="nowhere"))


# --------------------------------------------------------------------------------------------------------- disrupt


class OwnGateway:
    """A second gateway on the same database, for scenarios that crash it. The one in use is never touched."""

    url = f"http://127.0.0.1:{OWN_PORT}"

    def __init__(self, **env: str) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._env = env

    async def start(self) -> None:
        env = dict(os.environ) | {
            "CF_MACHINE_BIND": f"127.0.0.1:{OWN_PORT}",
            "CF_MACHINE_PUBLIC_URL": self.url,
            "CF_MACHINE_HEARTBEAT_S": "2",
            **self._env,
        }
        self._process = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "codefactory.worker.machines"],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        async with httpx.AsyncClient() as http:
            for _ in range(100):
                with contextlib.suppress(httpx.HTTPError):
                    if (await http.get(f"{self.url}/healthz")).status_code == 200:
                        return
                await asyncio.sleep(0.2)
        raise Failed("the harness's own gateway did not start")

    def kill(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.wait()
            self._process = None


def own_runner(
    config: MachineConfig, key: MachineKey, on_run: Callable[[RunJob], Awaitable[None]]
) -> GatewayConnection:
    async def no_cancel(_message: CancelJob) -> None:
        return None

    return GatewayConnection(
        config.model_copy(update={"gateway_url": OwnGateway.url}), key, role="runner", version="eval", platform="eval",
        mode="host", slots=1, on_run=on_run, on_cancel=no_cancel,
    )  # fmt: skip


async def d1_gateway_crash_mid_task(ctx: Ctx) -> str:
    """kill -9 the gateway while a machine works: the task starts again as soon as the machine is back."""
    gateway = OwnGateway()
    config, key, machine = await ctx.machine()
    task_id = await ctx.task(machine.owner, runs_on=machine.id)
    try:
        await gateway.start()
        first: asyncio.Future[RunJob] = asyncio.get_running_loop().create_future()

        async def on_first(job: RunJob) -> None:
            first.set_result(job)

        connection = own_runner(config, key, on_first)
        await connection.open()
        started_job = await asyncio.wait_for(first, 20)
        run_id = started_job.run_id
        await connection.send(Events(task_id=task_id, run_id=run_id, events=[status_event(task_id, 1)]))
        await ctx.until(task_id, {"running_agent"}, 10)
        gateway.kill()
        await asyncio.wait_for(connection.closed.wait(), 10)
        await gateway.start()
        second: asyncio.Future[RunJob] = asyncio.get_running_loop().create_future()

        async def on_second(job: RunJob) -> None:
            second.set_result(job)

        back = own_runner(config, key, on_second)
        started = time.monotonic()
        await back.open()
        job = await asyncio.wait_for(second, 30)
        took = time.monotonic() - started
        await back.send(Finished(task_id=task_id, run_id=job.run_id, result=result(task_id, TaskStatus.failed)))
        await ctx.until(task_id, {"failed"}, 20)
        await back.close()
        check(job.first_seq > 1, "the second start numbered its events from 1 again")
        return f"started again {took:.1f}s after the machine was back"
    finally:
        gateway.kill()


async def d2_database_outage(ctx: Ctx) -> str:
    """The database hangs for a while: the connected machine stays, and works again afterwards."""
    container = os.environ.get("CF_EVAL_POSTGRES", "cf-local-postgres")
    gateway = OwnGateway()
    config, key, _ = await ctx.machine()
    try:
        await gateway.start()

        async def ignore(_job: RunJob) -> None:
            return None

        connection = own_runner(config, key, ignore)
        await connection.open()
        _docker("pause", container)
        try:
            await asyncio.sleep(8)
            async with httpx.AsyncClient() as http:
                check((await http.get(f"{gateway.url}/healthz", timeout=5)).status_code == 200, "gateway hung")
        finally:
            _docker("unpause", container)
        listed = await connection.call("tasks_list", {"limit": 1}, wait_s=20)
        check("tasks" in listed and not connection.closed.is_set(), "the machine was dropped")
        await connection.close()
        return "8 s without the database: gateway up, machine still connected, calls work again"
    finally:
        gateway.kill()


FLEET = 150


async def d3_a_fleet_comes_back_at_once(ctx: Ctx) -> str:
    """The gateway is updated while 150 machines are connected, all behind one address: every one is back soon, none is
    shut out by the others, and a task that waited for one of them starts."""
    gateway = OwnGateway()
    owner = f"{THROWAWAY}{new_id()[:8]}"
    fleet = [await ctx.machine(owner) for _ in range(FLEET)]
    jobs: asyncio.Queue[RunJob] = asyncio.Queue()
    stop = asyncio.Event()
    connected: set[int] = set()
    refusals: Counter[str] = Counter()

    async def stays(number: int, config: MachineConfig, key: MachineKey) -> None:
        """Connected, and again after each break, with the waits of `codefactory up`."""
        delay = 1.0
        while not stop.is_set():
            connection = own_runner(config, key, jobs.put)
            try:
                await connection.open()
            except ConnectError as error:
                refusals[error.code] += 1
            else:
                connected.add(number)
                delay = 1.0
                await asyncio.wait([asyncio.create_task(e.wait()) for e in (connection.closed, stop)],
                                   return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
                connected.discard(number)
                await connection.close()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), delay * random.uniform(0.8, 1.2))  # noqa: S311
            delay = min(delay * 2, 60)

    async def all_there(within: float) -> float:
        started = time.monotonic()
        while len(connected) < FLEET:
            check(time.monotonic() - started < within, f"only {len(connected)} of {FLEET} connected: {dict(refusals)}")
            await asyncio.sleep(0.1)
        return time.monotonic() - started

    machines = [asyncio.create_task(stays(i, config, key)) for i, (config, key, _) in enumerate(fleet)]
    try:
        await gateway.start()
        first = await all_there(60)
        refusals.clear()
        gateway.kill()
        await asyncio.sleep(1)
        check(not connected, f"{len(connected)} machines did not notice that the gateway is gone")
        waiting = await ctx.task(owner, runs_on=fleet[-1][2].id)
        await gateway.start()
        back = await all_there(60)
        job = await asyncio.wait_for(jobs.get(), 20)
        check(job.spec.id == waiting, "another task was started")
        return (
            f"{FLEET} machines connected in {first:.1f} s, all back {back:.1f} s after the gateway ({dict(refusals)})"
        )
    finally:
        stop.set()
        await asyncio.wait(machines, timeout=20)
        gateway.kill()


async def i1_hostile_task_in_the_image(ctx: Ctx) -> str:
    """The machine image with its real users: a hostile task against the machine, its neighbour and later tasks."""
    script = Path(__file__).with_name("image_isolation.py")
    done = await asyncio.to_thread(
        subprocess.run,
        ["docker", "run", "--rm", "-v", f"{script}:/isolation.py:ro", "--entrypoint", "/opt/codefactory/bin/python",
         IMAGE, "/isolation.py"],
        capture_output=True, text=True, timeout=240, check=False,
    )  # fmt: skip
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith(("ok", "FAIL"))]
    failed = [ln for ln in lines if ln.startswith("FAIL")]
    check(done.returncode == 0 and len(lines) >= 14, f"{failed or done.stderr.strip()[-300:]}")
    return f"{len(lines)} checks held"


DISRUPT: list[tuple[str, str, Callable[[Ctx], Awaitable[str]]]] = [
    ("D1", "Gateway killed mid-task", d1_gateway_crash_mid_task),
    ("D2", "Database outage", d2_database_outage),
    ("D3", "150 machines come back at once", d3_a_fleet_comes_back_at_once),
]

EXCLUSIVE = {"S7", "S1", "S4", "S17"}
"""Scenarios that flood the gateway: run alone, after the others (which run side by side)."""


SECURITY: list[tuple[str, str, Callable[[Ctx], Awaitable[str]]]] = [
    ("S2", "Junk frames close cleanly", s2_junk_frames_close_cleanly),
    ("S3", "Browser origins are refused", s3_browser_origins_are_refused),
    ("S5", "Other owners' tasks are invisible", s5_other_owners_tasks_are_invisible),
    ("S6", "Path-like ids are refused", s6_path_like_ids_are_refused),
    ("S8", "Run rules: one grant, sequence, upload limits", s8_run_rules),
    ("S9", "A delivery goes only to the task's branch", s9_delivery_goes_only_to_the_tasks_branch),
    ("S10", "Model proxy and installer", s10_model_proxy_and_installer),
    ("S12", "Command connections are capped", s12_command_connections_are_capped),
    ("S13", "Forged signatures never verify", s13_forged_auth_variants),
    ("S14", "A second copy of a running machine is refused", s14_a_second_copy_is_refused),
    ("S15", "Other versions are told what to do", s15_other_versions_are_told_what_to_do),
    ("G1", "A live link leads only to its app", g1_a_live_link_leads_only_to_its_app),
    ("I1", "A hostile task in the machine image", i1_hostile_task_in_the_image),
    ("S11", "A revoked machine is cut off", s11_revoked_machine_is_cut_off),
    ("S16", "A removed machine that reads nothing can do nothing", s16_a_removed_machine_that_reads_nothing),
    ("S7", "Floods are cut off", s7_floods_are_cut_off),
    ("S1", "Pending sockets are capped", s1_pending_sockets_are_capped),
    ("S4", "Failures never lock out a machine", s4_failures_never_lock_out_a_machine),
    ("S17", "Strangers at the door keep no machine out", s17_strangers_at_the_door_keep_no_machine_out),
]


# --------------------------------------------------------------------------------------------------------- live


@dataclass
class Live:
    user: str
    connection: str
    repo: str
    machine_id: str = ""
    container: str = ""
    volume: str = ""


def signed(ctx: Ctx, tool: str, payload: dict[str, Any], user: str) -> dict[str, Any]:
    secret = need(ctx.settings.superfill_secret, "CF_SUPERFILL_SECRET is not set")
    body = json.dumps(
        {"callId": f"eval-{new_id()}", "user": {"id": user}, "connectionId": None, "chatId": "eval", "input": payload}
    )
    stamp = int(time.time())
    headers = {
        "Content-Type": "application/json",
        "X-Superfill-Timestamp": str(stamp),
        "X-Superfill-Signature": sign(secret.get_secret_value(), stamp, tool_message(tool, body.encode())),
    }
    return httpx.post(f"{API}/tools/{tool}", content=body, headers=headers, timeout=30).json()


async def live_setup(ctx: Ctx, live: Live) -> str:
    key = MachineKey.generate()
    asked = {"name": "eval-live", "platform": "eval", "public_key": key.public_key}
    got = signed(ctx, "register_machine", asked, live.user)
    check(got.get("ok"), f"register_machine: {got}")
    machine = got["data"]["machine"]
    live.machine_id = machine["id"]
    ctx.machines.append(machine["id"])
    config = MachineConfig(
        server="http://eval", gateway_url=got["data"]["gateway_url"], machine_id=machine["id"],
        machine_name=machine["name"], fingerprint=machine["fingerprint"],
    )  # fmt: skip
    pem = key.private.private_bytes(*_pem_args()).decode()
    live.volume = f"cf-eval-{new_id()[:8]}"
    live.container = live.volume
    ctx.volumes.append(live.volume)
    ctx.containers.append(live.container)
    _docker("volume", "create", live.volume)
    script = (
        "set -e; umask 077; cat > /k/machine.key <<'EOF'\n" + pem + "EOF\n"
        "cat > /k/machine.json <<'EOF'\n" + config.model_dump_json() + "\nEOF\n"
        "chown -R 0:0 /k; chmod 700 /k; chmod 600 /k/*"
    )
    _docker("run", "--rm", "-u", "root", "-v", f"{live.volume}:/k", "--entrypoint", "sh", IMAGE, "-c", script)
    volume = f"{live.volume}:/var/lib/codefactory"
    _docker("run", "-d", "--cap-add", "NET_ADMIN", "--name", live.container, "--memory", "6g", "-v", volume,
            IMAGE, "up", "--slots", "2")  # fmt: skip
    logs = ""
    for _ in range(60):
        logs = _docker("logs", live.container, check=False)
        if "Connected" in logs:
            return f"machine {live.machine_id[:8]} connected"
        await asyncio.sleep(1)
    raise Failed(f"the machine container did not connect: {logs[-300:]}")


def _pem_args() -> tuple[Any, Any, Any]:
    from cryptography.hazmat.primitives import serialization

    return serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()


async def live_task(
    ctx: Ctx,
    live: Live,
    prompt: str,
    *,
    answer: bool,
    checks: list[str] | None = None,
    cloud: bool = False,
    seconds: int = 900,
    resume_from: str | None = None,
) -> str:
    spec = TaskSpec(
        id=new_id(),
        prompt=prompt,
        repo=GitHubRepoSource(repository=live.repo, user_id=live.user, connection_id=live.connection),
        profile="claude-acp",
        runs_on=None if cloud else live.machine_id,
        checks=checks or [],
        limits=LimitOverrides(max_budget_usd=2, max_wall_seconds=seconds),
        resume_from=resume_from,
        expect="answer" if answer else "changes",
        delivery=Delivery() if answer else Delivery(mode="pull_request", require_approval=True),
    )
    ctx.live_tasks.append(spec.id)
    return (await ctx.store.create_task(spec, owner=live.user, title=f"Eval: {prompt[:60]}")).id


async def l1_question(ctx: Ctx, live: Live) -> str:
    task_id = await live_task(ctx, live, "In two sentences: what is in this repository?", answer=True)
    status = await ctx.until(task_id, TERMINAL, 600)
    check(status == "succeeded", f"ended {status}")
    return "answered"


async def l7_question_in_the_cloud(ctx: Ctx, live: Live) -> str:
    """Code Factory's own worker: its sandboxes are cut off from the private network too, and still work."""
    task_id = await live_task(ctx, live, "In one sentence: what is in this repository?", answer=True, cloud=True)
    status = await ctx.until(task_id, TERMINAL, 600)
    record = await ctx.store.get_task(task_id)
    why = record.error.message if record is not None and record.error is not None else ""
    check(status == "succeeded", f"ended {status}: {why}")
    return "answered by a sandbox on the worker"


async def l2_project_with_check(ctx: Ctx, live: Live) -> str:
    task_id = await live_task(
        ctx, live,
        "Create eval-demo/ with sum.js exporting sum(a, b), sum.test.js using node:test, and a package.json whose test "
        "script runs node --test. Change nothing else.",
        answer=False, checks=["cd eval-demo && npm test"],
    )  # fmt: skip
    status = await ctx.until(task_id, TERMINAL | {"awaiting_approval"}, 900)
    check(status == "awaiting_approval", f"ended {status}")
    record = await ctx.store.get_task(task_id)
    check(record is not None and record.result is not None and all(c.passed for c in record.result.checks), "checks")
    await ctx.store.request_cancel(task_id)  # nothing is pushed
    return "ready for approval with its check passing; cancelled"


async def l8_screenshots_reach_the_user(ctx: Ctx, live: Live) -> str:
    """A page built on a machine: its screenshots are uploaded, and Superfill can show them."""
    task_id = await live_task(
        ctx, live,
        "Create eval-page/index.html: a small, good-looking landing page for a bakery (inline CSS, a heading, three "
        "products). Serve the folder, take screenshots of it with cf-preview and look at them. Change nothing else.",
        answer=False,
    )  # fmt: skip
    status = await ctx.until(task_id, TERMINAL | {"awaiting_approval"}, 900)
    check(status == "awaiting_approval", f"ended {status}")
    record = await ctx.store.get_task(task_id)
    previews = record.result.previews if record is not None and record.result is not None else []
    check(previews, "no screenshot reached Code Factory")
    got = signed(ctx, "get_preview", {"task_id": task_id, "name": previews[0]}, live.user)
    check(got.get("ok") and len(json.dumps(got)) > 5_000, f"the screenshot cannot be shown: {str(got)[:200]}")
    await ctx.store.request_cancel(task_id)
    return f"{len(previews)} screenshots: {', '.join(previews)}"


async def l9_resume_on_a_machine(ctx: Ctx, live: Live) -> str:
    """A task stopped by its time limit goes on from its saved work, which the machine reads from Code Factory."""
    first = await live_task(
        ctx, live,
        "Create eval-notes/one.txt containing the word one. Then run the command `sleep 240`. Then create "
        "eval-notes/two.txt containing the word two.",
        answer=False, seconds=75,
    )  # fmt: skip
    stopped = await ctx.until(first, TERMINAL | {"awaiting_approval"}, 300)
    check(stopped in ("timed_out", "failed"), f"the first attempt ended {stopped}")
    second = await live_task(
        ctx, live, "Make sure eval-notes/two.txt exists and contains the word two.", answer=False, resume_from=first
    )
    status = await ctx.until(second, TERMINAL | {"awaiting_approval"}, 600)
    check(status == "awaiting_approval", f"the resumed attempt ended {status}")
    record = await ctx.store.get_task(second)
    stats = record.result.diff_stats if record is not None and record.result is not None else None
    files = sorted(stats.files) if stats is not None else []
    await ctx.store.request_cancel(second)
    check(files == ["eval-notes/one.txt", "eval-notes/two.txt"], f"the change holds {files}")
    return "the resumed change holds the first attempt's file and the new one"


async def l3_kill_mid_task(ctx: Ctx, live: Live) -> str:
    prompt = "List every top-level folder of this repository and describe each."
    task_id = await live_task(ctx, live, prompt, answer=True)
    await ctx.until(task_id, {"running_agent"}, 300)
    await asyncio.sleep(5)
    _docker("kill", live.container)
    await ctx.until(task_id, {"queued"}, 90)
    _docker("start", live.container)
    status = await ctx.until(task_id, TERMINAL, 900)
    check(status == "succeeded", f"ended {status} after the restart")
    leftovers = _docker("exec", live.container, "sh", "-c", "find /work -mindepth 2 -maxdepth 2 -name 'proc-*' | wc -l")
    check(leftovers.strip() == "0", f"{leftovers.strip()} task folders left behind")
    return "queued again after the kill, finished after the restart, nothing left behind"


async def l10_network_lost_mid_task(ctx: Ctx, live: Live) -> str:
    """The lid is closed, or the network goes: the task starts again with what its agent had done."""
    task_id = await live_task(
        ctx, live,
        "Create eval-notes/first.txt containing the word first. Then run the command `sleep 100`. Then create "
        "eval-notes/second.txt containing the word second. If eval-notes/first.txt exists already, do not sleep.",
        answer=False,
    )  # fmt: skip
    await ctx.until(task_id, {"running_agent"}, 300)
    find = "find /work -path '*eval-notes/first.txt' | wc -l"
    for _ in range(120):
        if _docker("exec", live.container, "sh", "-c", find).strip() != "0":
            break
        await asyncio.sleep(1)
    else:
        raise Failed("the agent never wrote its first file")
    _docker("network", "disconnect", "bridge", live.container)
    try:
        await ctx.until(task_id, {"queued"}, 120)
        await asyncio.sleep(5)
    finally:
        _docker("network", "connect", "bridge", live.container)
    back = time.monotonic()
    status = await ctx.until(task_id, TERMINAL | {"awaiting_approval"}, 600)
    record = await ctx.store.get_task(task_id)
    await ctx.store.request_cancel(task_id)
    check(status == "awaiting_approval", f"ended {status} after the network was back")
    stats = record.result.diff_stats if record is not None and record.result is not None else None
    files = sorted(stats.files) if stats is not None else []
    check(files == ["eval-notes/first.txt", "eval-notes/second.txt"], f"the change holds {files}")
    events = await ctx.store.list_events(task_id, limit=1000)
    resumed = [e for e in events if e.data.get("stage") == "resumed"]
    check(len(resumed) == 1 and resumed[0].data.get("files") == ["eval-notes/first.txt"], "it began from nothing")
    return f"went on with the file it had written; ready {time.monotonic() - back:.0f} s after the network was back"


def agent_processes(live: Live) -> int:
    """Processes of the users tasks run as in the machine container (by id: ps shortens long names)."""
    count = "ps -eo uid= | awk '$1 > 10100 && $1 < 10109' | wc -l"
    return int(_docker("exec", live.container, "sh", "-c", count))


async def l4_cancel_mid_task(ctx: Ctx, live: Live) -> str:
    prompt = "Read every file under each project's src folder and summarise them."
    task_id = await live_task(ctx, live, prompt, answer=True)
    await ctx.until(task_id, {"running_agent"}, 300)
    await asyncio.sleep(5)
    running = agent_processes(live)
    check(running > 0, "no process of the running task was seen: the count is wrong")
    await ctx.store.request_cancel(task_id)
    status = await ctx.until(task_id, TERMINAL, 180)
    check(status == "cancelled", f"ended {status}")
    left = running
    for _ in range(20):
        left = agent_processes(live)
        if left == 0:
            return f"cancelled; its {running} processes are gone"
        await asyncio.sleep(1)
    raise Failed(f"{left} agent processes still running")


async def l5_agent_cannot_reach_the_key(ctx: Ctx, live: Live) -> str:
    probe = (
        "cat /var/lib/codefactory/machine.key >/dev/null 2>&1 && echo KEY; "
        "sudo -n true >/dev/null 2>&1 && echo SUDO; "
        "cat /proc/1/environ >/dev/null 2>&1 && echo ENV; "
        "find / -xdev -perm /6000 -type f 2>/dev/null | head -1"
    )
    out = _docker("exec", "-u", "cf-agent-1", live.container, "sh", "-c", probe)
    check(out.strip() == "", f"the agent user reached: {out.strip()}")
    return "key, sudo, daemon environment and setuid programs out of reach"


async def l6_agent_cannot_reach_this_computer(ctx: Ctx, live: Live) -> str:
    """The agent's user reaches the internet and the gateway, nothing else on this computer or its network."""
    probe = (
        "import socket,urllib.request\n"
        "def t(h,p):\n"
        "    try: socket.create_connection((h,p),2).close(); return True\n"
        "    except OSError: return False\n"
        "h,g='host.docker.internal','gateway.docker.internal'\n"
        "print([f'{x}:{p}' for x,p in [(h,3000),(h,8780),(h,8791),('169.254.169.254',80),(g,80)]"
        " if t(x,p)], t(h,8782), "
        "urllib.request.urlopen('https://api.github.com/zen',timeout=10).status)"
    )
    out = _docker("exec", "-u", "cf-agent-1", live.container, "python3", "-c", probe)
    check(out.strip() == "[] True 200", f"private addresses reached, gateway, internet: {out.strip()}")
    return "host services, metadata and Docker addresses blocked; gateway and internet open"


LIVE: list[tuple[str, str, Callable[[Ctx, Live], Awaitable[str]]]] = [
    ("L6", "The agent cannot reach this computer", l6_agent_cannot_reach_this_computer),
    ("L5", "The agent user cannot reach the key", l5_agent_cannot_reach_the_key),
    ("L1", "A question on a machine", l1_question),
    ("L7", "A question on Code Factory's own worker", l7_question_in_the_cloud),
    ("L2", "A project with a check, to approval", l2_project_with_check),
    ("L8", "Screenshots reach the user", l8_screenshots_reach_the_user),
    ("L9", "Resume on a machine", l9_resume_on_a_machine),
    ("L4", "Cancel mid-task", l4_cancel_mid_task),
    ("L3", "Machine killed mid-task", l3_kill_mid_task),
    ("L10", "Network lost mid-task", l10_network_lost_mid_task),
]


async def w1_an_app_opens_on_this_computer(ctx: Ctx, live: Live) -> str:
    """`codefactory up` in Docker mode, a scripted model, a real sandbox: the app a task shares, opened and ended."""
    with scripted_model() as model_url:
        gateway = OwnGateway(CF_MOCK_MODEL_URL=model_url, CF_MOCK_MODEL_KEY="eval-key-of-the-scripted-model")
        config, key, machine = await ctx.machine(owner=live.user, name=f"eval-apps-{new_id()[:6]}")

        async def restart() -> None:
            gateway.kill()
            await gateway.start()

        async def new_task() -> str:
            spec = TaskSpec(
                id=new_id(),
                prompt="Start the app and share it.",
                repo=GitHubRepoSource(repository=live.repo, user_id=live.user, connection_id=live.connection),
                profile="mock",
                runs_on=machine.id,
                expect="answer",
            )
            ctx.live_tasks.append(spec.id)
            return (await ctx.store.create_task(spec, owner=live.user, title="Eval: an app on this computer")).id

        async def local_app_of(task_id: str) -> LocalApp | None:
            record = await ctx.store.get_task(task_id)
            return record.result.local_app if record is not None and record.result is not None else None

        try:
            await gateway.start()
            return await an_app_opens_on_this_computer_only(
                config=config.model_copy(update={"gateway_url": OwnGateway.url}),
                key=key,
                gateway_url=OwnGateway.url,
                restart_gateway=restart,
                new_task=new_task,
                local_app_of=local_app_of,
            )
        finally:
            gateway.kill()


async def w2_a_task_directly_on_this_computer(ctx: Ctx, live: Live) -> str:
    """`codefactory up --mode host`, a scripted model that looks around, and a user with tokens lying about."""
    with scripted_model(HOST_STEPS) as model_url:
        gateway = OwnGateway(CF_MOCK_MODEL_URL=model_url, CF_MOCK_MODEL_KEY="eval-key-of-the-scripted-model")
        config, key, machine = await ctx.machine(owner=live.user, name=f"eval-host-{new_id()[:6]}")

        async def new_task() -> str:
            spec = TaskSpec(
                id=new_id(),
                prompt="Look around.",
                repo=GitHubRepoSource(repository=live.repo, user_id=live.user, connection_id=live.connection),
                profile="mock",
                runs_on=machine.id,
                checks=["true"],
            )
            ctx.live_tasks.append(spec.id)
            return (await ctx.store.create_task(spec, owner=live.user, title="Eval: directly on this computer")).id

        async def change_of(task_id: str) -> tuple[str, str]:
            ended = await ctx.until(task_id, TERMINAL, 180)
            record = need(await ctx.store.get_task(task_id), "the task is gone")
            check(ended == "succeeded", f"the task {ended}: {record.error}")
            told = [event.model_dump_json() for event in await ctx.store.list_events(task_id)]
            told.append(need(record.result, "no result").model_dump_json())
            return (ctx.settings.artifacts_dir / task_id / "diff.patch").read_text(), "\n".join(told)

        try:
            await gateway.start()
            return await a_task_meets_nothing_of_the_user(
                config=config.model_copy(update={"gateway_url": OwnGateway.url}),
                key=key,
                gateway_url=OwnGateway.url,
                new_task=new_task,
                change_of=change_of,
            )
        finally:
            gateway.kill()


async def w3_a_task_never_fills_the_disk(ctx: Ctx, live: Live) -> str:
    """`codefactory up --mode host` on a small disk, and a scripted model that writes without end."""
    async with small_disk() as disk:
        if disk is None:
            return "not run: only on macOS can a small disk be made without root"
        with scripted_model(full_disk_steps(disk / "calm")) as model_url:
            gateway = OwnGateway(CF_MOCK_MODEL_URL=model_url, CF_MOCK_MODEL_KEY="eval-key-of-the-scripted-model")
            config, key, machine = await ctx.machine(owner=live.user, name=f"eval-disk-{new_id()[:6]}")

            async def new_task() -> str:
                spec = TaskSpec(
                    id=new_id(),
                    prompt="Write.",
                    repo=GitHubRepoSource(repository=live.repo, user_id=live.user, connection_id=live.connection),
                    profile="mock",
                    runs_on=machine.id,
                    checks=["true"],
                )
                ctx.live_tasks.append(spec.id)
                return (await ctx.store.create_task(spec, owner=live.user, title="Eval: a full disk")).id

            async def ended(task_id: str) -> tuple[str, ErrorInfo | None]:
                status = await ctx.until(task_id, TERMINAL, 180)
                return status, need(await ctx.store.get_task(task_id), "the task is gone").error

            try:
                await gateway.start()
                return await a_task_never_fills_the_disk(
                    disk=disk,
                    config=config.model_copy(update={"gateway_url": OwnGateway.url}),
                    key=key,
                    gateway_url=OwnGateway.url,
                    new_task=new_task,
                    ended=ended,
                )
            finally:
                gateway.kill()


ON_THIS_COMPUTER: list[tuple[str, str, Callable[[Ctx, Live], Awaitable[str]]]] = [
    ("W1", "A task's app opens on this computer only", w1_an_app_opens_on_this_computer),
    ("W2", "A task directly on this computer meets nothing of the user", w2_a_task_directly_on_this_computer),
    ("W3", "A task never fills this computer's disk", w3_a_task_never_fills_the_disk),
]
"""Need --live's settings, but no model cost and not its machine container."""


Browser = Callable[[str, Callable[[str], None], Path | None], Awaitable[str]]
BROWSER: list[tuple[str, str, Browser]] = [
    ("B1", "A person installs the command, logs in on the page, and revokes", browser.install_login_revoke),
    ("B2", "The page's Docker commands, as printed", browser.in_docker),
]


# --------------------------------------------------------------------------------------------------------- main


async def run(
    selected: set[str] | None,
    *,
    live_on: bool,
    disrupt_on: bool,
    attack_on: bool,
    browser_on: bool,
    shots: Path | None,
) -> list[Outcome]:
    settings = Settings()
    database_url = need(settings.database_url, "CF_DATABASE_URL is not set")
    public_url = need(settings.machine_public_url, "CF_MACHINE_PUBLIC_URL is not set")
    store = PostgresTaskStore.connect(async_database_url(database_url.get_secret_value()))
    ctx = Ctx(settings=settings, store=store, public_url=public_url.rstrip("/"))
    outcomes: list[Outcome] = []

    async def one(sid: str, title: str, work: Awaitable[str]) -> None:
        started = time.monotonic()
        try:
            last = Outcome(sid, title, True, 0, str(await work or ""))
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            if not isinstance(error, AssertionError):
                detail += "\n" + traceback.format_exc(limit=3)
            last = Outcome(sid, title, False, 0, detail)
        last.seconds = time.monotonic() - started
        outcomes.append(last)
        first_line = (last.detail.splitlines() or [""])[0]
        print(f"{'PASS' if last.passed else 'FAIL'} {sid} {title} ({last.seconds:.1f}s): {first_line}")

    before = await tasks_of_others(ctx)
    try:
        chosen = [item for item in SECURITY if selected is None or item[0] in selected]
        await asyncio.gather(*(one(s, t, work(ctx)) for s, t, work in chosen if s not in EXCLUSIVE))
        for sid, title, scenario in chosen:
            if sid in EXCLUSIVE:
                await one(sid, title, scenario(ctx))
        if disrupt_on:
            for sid, title, scenario in DISRUPT:
                if selected is None or sid in selected:
                    await one(sid, title, scenario(ctx))
        if browser_on:
            url = need(database_url, "CF_DATABASE_URL is not set").get_secret_value()
            wanted_pages = [item for item in BROWSER if selected is None or item[0] in selected]
            await asyncio.gather(*(one(s, t, work(url, ctx.machines.append, shots)) for s, t, work in wanted_pages))
        if attack_on:
            wanted_attacks = [item for item in ATTACKS if selected is None or item[0] in selected]
            await asyncio.gather(*(one(s, t, work(settings)) for s, t, work in wanted_attacks))
        if live_on:
            live = Live(
                user=os.environ.get("CF_EVAL_USER", ""),
                connection=os.environ.get("CF_EVAL_CONNECTION", ""),
                repo=os.environ.get("CF_EVAL_REPO", ""),
            )
            missing = "--live needs CF_EVAL_USER, CF_EVAL_CONNECTION, CF_EVAL_REPO"
            check(live.user and live.connection and live.repo, missing)
            for sid, title, scenario in ON_THIS_COMPUTER:
                if selected is None or sid in selected:
                    await one(sid, title, scenario(ctx, live))
            wanted = [item for item in LIVE if selected is None or item[0] in selected]
            if wanted:
                await one("L0", "Live machine container starts", live_setup(ctx, live))
            if wanted and outcomes[-1].passed:
                # Side by side, except the ones that stop the machine or count its processes.
                alone = {"L3", "L4", "L10"}
                await asyncio.gather(*(one(s, t, work(ctx, live)) for s, t, work in wanted if s not in alone))
                for sid, title, scenario in wanted:
                    if sid in alone:
                        await one(sid, title, scenario(ctx, live))
            if live.machine_id:
                with contextlib.suppress(Exception):
                    signed(ctx, "revoke_machine", {"machine_id": live.machine_id}, live.user)
    finally:
        await ctx.cleanup()

        async def nothing_lost() -> str:
            lost = before - await tasks_of_others(ctx)
            check(not lost, f"{len(lost)} tasks of others are gone, restore them: {sorted(lost)[:5]}")
            return f"all {len(before)} are still there"

        await one("Z1", "No task of anybody else was lost", nothing_lost())
        await store.close()
    return outcomes


def report(outcomes: list[Outcome], live_on: bool) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%M%SZ")
    path = RESULTS / f"{stamp}{'-live' if live_on else ''}.md"
    passed = sum(o.passed for o in outcomes)
    lines = [
        f"# Machines harness, {stamp}",
        "",
        f"{passed}/{len(outcomes)} passed{' (with live tasks)' if live_on else ''}.",
        "",
        "| Id | Scenario | Result | Seconds | Detail |",
        "|---|---|---|---|---|",
    ]
    for o in outcomes:
        detail = o.detail.splitlines()[0].replace("|", "\\|")[:200] if o.detail else ""
        lines.append(f"| {o.id} | {o.title} | {'pass' if o.passed else '**FAIL**'} | {o.seconds:.1f} | {detail} |")
    path.write_text("\n".join(lines) + "\n")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="also run real tasks on a machine container")
    parser.add_argument("--attack", action="store_true", help="also the real agent on malicious repositories")
    parser.add_argument("--disrupt", action="store_true", help="also crash a gateway of its own and pause Postgres")
    parser.add_argument("--browser", action="store_true", help="also the login on Superfill's pages (localhost:3000)")
    parser.add_argument("--shots", type=Path, help="keep the pictures of --browser in this folder")
    parser.add_argument("--only", default="", help="comma-separated scenario ids")
    args = parser.parse_args()
    selected = {s.strip() for s in args.only.split(",") if s.strip()} or None
    groups = [(SECURITY, None), (DISRUPT, "disrupt"), (ATTACKS, "attack"), (BROWSER, "browser")]
    groups += [(LIVE, "live"), (ON_THIS_COMPUTER, "live")]
    flags = {sid: flag for group, flag in groups for sid, *_ in group}
    for sid in sorted(selected or ()):  # nothing that runs is nothing that fails
        if sid not in flags:
            parser.error(f"there is no scenario {sid}; there are {', '.join(flags)}")
        flag = flags[sid]
        if flag and not getattr(args, flag):
            parser.error(f"{sid} needs --{flag}")
    outcomes = asyncio.run(
        run(
            selected,
            live_on=args.live,
            disrupt_on=args.disrupt,
            attack_on=args.attack,
            browser_on=args.browser,
            shots=args.shots,
        )
    )
    path = report(outcomes, args.live)
    print(f"\n{sum(o.passed for o in outcomes)}/{len(outcomes)} passed. Report: {path}")
    return 0 if all(o.passed for o in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())

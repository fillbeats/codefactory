"""The first thing a user does (D-44): copy the commands from Superfill's page, install, log in, approve it on the
page, look at the machine there, revoke it; on a computer (B1) and with the machine image (B2). All of it real: the
commands as the page prints them, in a clean Linux container or in Docker, Superfill's pages in a Chromium, the machine
gateway. Only the account is made for this, and removed again.

It needs Superfill at http://localhost:3000, on the same Postgres (CF_EVAL_SUPERFILL_DB, default "superfill").
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from codefactory.store import async_database_url

HERE = Path(__file__).resolve().parent
IMAGE = "codefactory-sandbox:local"
"""It has curl, git and Chromium, and nothing of the command."""
FORWARD = (
    "const net=require('net');net.createServer(a=>{const b=net.connect(3000,'host.docker.internal');"
    "a.pipe(b).pipe(a);a.on('error',()=>b.destroy());b.on('error',()=>a.destroy())}).listen(3000,'127.0.0.1')"
)
"""Superfill is at localhost for a user of this computer, and so it must be for the command and the browser in there."""
ODD_NAME = '<img src=x onerror="cfRan()">'


def check(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


@dataclass
class Person:
    """A user of Superfill who exists only for this."""

    engine: AsyncEngine
    id: str = ""
    token: str = ""

    async def arrive(self) -> None:
        email = f"cf-eval-{secrets.token_hex(6)}@test.invalid"
        async with self.engine.begin() as conn:
            made = await conn.execute(
                text(
                    "INSERT INTO users (email, name, email_verified_at, access_status, approved_at)"
                    " VALUES (:e, 'Eval', now(), 'approved', now()) RETURNING id"
                ),
                {"e": email},
            )
            self.id = str(made.scalar_one())
            await conn.execute(
                text("INSERT INTO plugin_installs (user_id, plugin_id) VALUES (CAST(:u AS uuid), 'code-factory')"),
                {"u": self.id},
            )
        self.token = await self.signs_in(minutes_ago=0)

    async def signs_in(self, *, minutes_ago: int) -> str:
        token = secrets.token_urlsafe(32)
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO sessions (id, user_id, mfa_passed, created_at, expires_at) VALUES"
                    " (:i, CAST(:u AS uuid), true, now() - make_interval(mins => :m), now() + interval '1 hour')"
                ),
                {"i": hashlib.sha256(token.encode()).hexdigest(), "u": self.id, "m": minutes_ago},
            )
        return token

    async def leave(self) -> None:
        if self.id:
            async with self.engine.begin() as conn:  # their sessions, plugins and logins go with them
                await conn.execute(text("DELETE FROM users WHERE id = CAST(:u AS uuid)"), {"u": self.id})


@dataclass
class Laptop:
    """A computer nobody prepared, with a terminal and a browser."""

    name: str

    def start(self) -> None:
        self._docker(
            "run", "-d", "--name", self.name, "--memory", "2g", "--shm-size", "512m",
            "-v", f"{HERE / 'browser.mjs'}:/browser.mjs:ro", "--entrypoint", "node", IMAGE, "-e", FORWARD,
        )  # fmt: skip
        self.sh("mkdir -p /tmp/shots")

    @staticmethod
    def _docker(*args: str, timeout: float = 180) -> tuple[int, str]:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603, S607
        return done.returncode, done.stdout + done.stderr

    def sh(self, command: str) -> tuple[int, str]:
        return self._docker("exec", self.name, "bash", "-lc", f'export PATH="$HOME/.local/bin:$PATH"; {command}')

    async def starts(self, command: str, log: str) -> None:
        """A command that goes on: what it says, and how it ends, is in this file."""
        goes_on = shlex.quote(f"{command} > /tmp/{log} 2>&1; echo exit $? >> /tmp/{log}")
        await asyncio.to_thread(self.sh, f"nohup bash -c {goes_on} > /dev/null 2>&1 &")

    async def reads(self, log: str, words: str, within: float = 60) -> str:
        deadline = time.monotonic() + within
        while True:
            said = (await asyncio.to_thread(self.sh, f"cat /tmp/{log} 2>/dev/null"))[1]
            if words in said:
                return said
            check(time.monotonic() < deadline, f"{log} never said {words!r}: {said[-500:]}")
            await asyncio.sleep(0.5)

    async def browser(self, what: str, token: str, word: str = "", shot: str = "") -> str:
        """Does it on the page, and gives what the page says. A page with an error, or wider than the screen, fails."""
        args = ("exec", self.name, "node", "/browser.mjs", what, token, word, shot)
        _, out = await asyncio.to_thread(self._docker, *args)
        line = next((line for line in out.splitlines() if line.startswith('{"said"')), "")
        check(line, f"the browser said nothing: {out[-400:]}")
        got: dict[str, Any] = json.loads(line)
        check(not got["said"].startswith("NOT DONE"), f"{what}: {got['said']}")
        check(not got["ran"], f"{what}: a machine's name ran as code")
        check(not got["errors"], f"{what}: errors in the browser: {got['errors']}")
        check(not got["wide"], f"{what}: the page is wider than the screen")
        return got["said"]

    def end(self, shots: Path | None) -> None:
        if shots:
            shots.mkdir(parents=True, exist_ok=True)
            self._docker("cp", f"{self.name}:/tmp/shots/.", str(shots))
        self._docker("rm", "-f", self.name)


@asynccontextmanager
async def person(database_url: str) -> AsyncGenerator[Person]:
    engine = create_async_engine(
        make_url(async_database_url(database_url)).set(database=os.environ.get("CF_EVAL_SUPERFILL_DB", "superfill"))
    )
    someone = Person(engine)
    try:
        await someone.arrive()
        yield someone
    finally:
        await someone.leave()
        await engine.dispose()


def shown(said: str) -> tuple[str, str]:
    """The code and the key's fingerprint, as the terminal shows them."""
    code, key = re.search(r"enter the code:\s+([A-Z-]{9})", said), re.search(r"computer's key: (\S+)", said)
    if not code or not key:
        raise AssertionError(f"no code or key: {said}")
    return code[1], key[1]


def machine_id(said: str) -> str:
    """From `codefactory status`, which must find Code Factory."""
    found = re.search(r"\(([0-9a-f-]{36})\)", said)
    if not found or "Status:   connected" not in said:
        raise AssertionError(f"status: {said}")
    return found[1]


async def printed(laptop: Laptop, user: Person) -> tuple[list[str], list[str]]:
    """The commands the page shows: on a computer, and in Docker."""
    blocks: list[list[str]] = json.loads(await laptop.browser("commands", user.token))
    check([len(block) for block in blocks] == [3, 2], f"the page shows other commands: {blocks}")
    return blocks[0], blocks[1]


async def install_login_revoke(database_url: str, forget: Callable[[str], None], shots: Path | None) -> str:
    """``forget``: is given the id of each machine that is made, to remove it."""
    laptop = Laptop(f"cf-eval-laptop-{secrets.token_hex(4)}")
    async with person(database_url) as user:
        try:
            await asyncio.to_thread(laptop.start)
            (install, login, up), _ = await printed(laptop, user)
            login += " --no-browser --name"
            status, said = await asyncio.to_thread(laptop.sh, f"{install} && codefactory --version")
            check(status == 0, f"the install script failed: {said[-600:]}")
            status, said = await asyncio.to_thread(laptop.sh, "codefactory status")
            check(status != 0 and "codefactory login" in said, f"without a login it says: {said}")

            await laptop.starts(f"{login} ada-laptop", "login.log")
            code, key = shown(await laptop.reads("login.log", "Waiting for approval"))
            seen = await laptop.browser("look", "", code, "1-not-signed-in")
            check(key not in seen and "ada-laptop" not in seen, f"somebody not signed in sees the request: {seen}")
            old = await user.signs_in(minutes_ago=30)
            seen = await laptop.browser("look-signed-in-long-ago", user.token, code, "2-approve")
            for part in (code, key, "ada-laptop", "linux"):
                check(part in seen, f"the page does not show {part!r} as the terminal does: {seen}")
            await laptop.browser("look-on-a-phone", user.token, code, "2-approve-phone")
            await stale_sign_in(laptop, old, code)
            await laptop.browser("approve", user.token, code, "3-approved")
            said = await laptop.reads("login.log", "exit ")
            check("exit 0" in said and "Connected to Code Factory" in said, f"the login did not finish: {said}")
            _, said = await asyncio.to_thread(laptop.sh, "codefactory status")
            forget(machine_id(said))
            _, keys = await asyncio.to_thread(laptop.sh, "find ~ -name machine.key -printf '%m '")
            check(keys.strip() == "600", f"the key can be read by others: {keys}")

            row = await laptop.browser("machines", user.token, "ada-laptop", "4-added")
            check("online" not in row.lower(), f"it is not up, but shown as online: {row}")
            await laptop.starts(f"{up} --mode host --yes", "up.log")  # there is no Docker in there
            await laptop.reads("up.log", "Connected")
            row = await laptop.browser("machines", user.token, "ada-laptop", "5-online")
            check("online" in row.lower(), f"it runs, but the page says: {row}")
            await laptop.browser("machines-on-a-phone", user.token, "ada-laptop", "5-online-phone")
            row = await laptop.browser("do-not-revoke-on-a-phone", user.token, "ada-laptop", "5-still-online-phone")
            check("online" in row.lower(), f"it was not revoked, but the page says: {row}")

            # A second login, whose name is markup, and which is refused.
            await laptop.starts(f"CODEFACTORY_HOME=/tmp/other {login} {shlex.quote(ODD_NAME)}", "odd.log")
            odd, _ = shown(await laptop.reads("odd.log", "Waiting for approval"))
            await laptop.browser("look", user.token, odd, "6-odd-name")
            await laptop.browser("deny", user.token, odd, "7-denied")
            said = await laptop.reads("odd.log", "exit ")
            check("exit 0" not in said and "Traceback" not in said, f"a refused login: {said}")

            await laptop.browser("revoke", user.token, "ada-laptop", "8-revoked")
            said = await laptop.reads("up.log", "exit ", within=30)
            check("exit 0" not in said and "Traceback" not in said, f"up after the revocation: {said}")
            status, after = await asyncio.to_thread(laptop.sh, "codefactory status")
            check(status != 0 and "connected" not in after, f"status after the revocation: {after}")
            last = said.strip().splitlines()[-2][:90]
            return f"installed, code and key match, one denied, one revoked; `up` ended with: {last}"
        finally:
            await asyncio.to_thread(laptop.end, shots)


async def in_docker(database_url: str, forget: Callable[[str], None], shots: Path | None) -> str:
    """The two Docker commands of the page, only with a name and a volume of their own."""
    name = f"cf-eval-machine-{secrets.token_hex(4)}"
    laptop = Laptop(f"{name}-browser")
    docker = Laptop._docker  # pyright: ignore[reportPrivateUsage]

    def own(line: str, container: str) -> list[str]:
        words = shlex.split(line)
        check(
            words[:2] == ["docker", "run"] and "codefactory:/var/lib/codefactory" in words, f"another command: {line}"
        )
        words = [f"{name}:/var/lib/codefactory" if w == "codefactory:/var/lib/codefactory" else w for w in words[2:]]
        return ["run", "--name", container, *(w for w in words if w != "-it")]  # there is no terminal here

    async def says(container: str, words: str, times: int = 1, within: float = 60) -> str:
        deadline = time.monotonic() + within
        while True:
            said = (await asyncio.to_thread(docker, "logs", container))[1]
            if said.count(words) >= times:
                return said
            check(time.monotonic() < deadline, f"{container} never said {words!r}: {said[-500:]}")
            await asyncio.sleep(0.5)

    async with person(database_url) as user:
        try:
            await asyncio.to_thread(laptop.start)
            _, (login, up) = await printed(laptop, user)
            # The wrong way round first: it waits, instead of being started again and again by Docker.
            status, said = await asyncio.to_thread(docker, *own(up, name))
            check(status == 0, f"docker run … up: {said}")
            await says(name, "Waiting for a login")
            words = own(login, f"{name}-login")
            words.remove("--rm")  # its last words are read below
            asked = asyncio.create_task(asyncio.to_thread(docker, *words, "--name", "docker-box"))
            await asyncio.sleep(1)
            code, key = shown(await says(f"{name}-login", "Waiting for approval"))
            seen = await laptop.browser("look", user.token, code)
            check(key in seen and "docker" in seen, f"the page does not show the container's key: {seen}")
            await laptop.browser("approve", user.token, code)
            status, said = await asked
            check(status == 0 and "Connected to Code Factory" in said, f"docker run … login: {said}")
            await says(name, "Waiting for tasks")
            _, said = await asyncio.to_thread(docker, "exec", name, "codefactory", "status")
            forget(machine_id(said))
            row = await laptop.browser("machines", user.token, "docker-box", "9-in-docker")
            check("online" in row.lower() and "docker" in row, f"it runs, but the page says: {row}")

            await laptop.browser("revoke", user.token, "docker-box")
            said = await says(name, "Waiting for a login", times=2, within=30)
            check("This machine was removed" in said and "Traceback" not in said, f"after the revocation: {said}")
            state = "{{.RestartCount}} {{.State.Status}}"
            _, said = await asyncio.to_thread(docker, "inspect", "-f", state, name)
            check(said.strip() == "0 running", f"Docker had to start it again: {said}")
            began = time.monotonic()
            await asyncio.to_thread(docker, "stop", "-t", "20", name)
            took = time.monotonic() - began
            check(took < 10, f"docker stop took {took:.0f} s")
            return "as printed; up before login waits for it, and so does a removed one, without a restart"
        finally:
            for container in (name, f"{name}-login"):
                await asyncio.to_thread(docker, "rm", "-f", container)
            await asyncio.to_thread(docker, "volume", "rm", "-f", name)
            await asyncio.to_thread(laptop.end, shots)


async def stale_sign_in(laptop: Laptop, token: str, code: str) -> None:
    """A session cookie that is not fresh cannot add a machine: neither by the page nor by asking its API."""
    seen = await laptop.browser("look", token, code, "2-sign-in-again")
    check("sign in again" in seen.lower(), f"an old session is not asked to sign in again: {seen}")
    body = json.dumps({"code": code, "decision": "approve"})
    ask = (
        f"curl -s -w ' %{{http_code}}' -H 'Content-Type: application/json' -H 'Origin: http://localhost:3000'"
        f" -b sf_session={token} -d '{body}' http://localhost:3000/api/cli/device/decision"
    )
    _, said = await asyncio.to_thread(laptop.sh, ask)
    check("reauth_required" in said and said.endswith("403"), f"an old session may approve: {said}")

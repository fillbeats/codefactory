"""A web app that a task leaves running on the user's own computer (D-59), with everything real but the model.

A gateway of the harness's own, `codefactory up` in Docker mode as a user starts it, a real sandbox, and `cf-live`
called by a scripted model (free). The app is then asked for as a browser on this computer would, and as somebody else
on the network could.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from codefactory.agent import mock_model
from codefactory.contracts import LocalApp
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import MachineConfig, MachineHome

ROOT = Path(__file__).resolve().parents[2]
PAGE = "<h1>Hello from this computer</h1>"
STEPS = [
    f"mkdir -p /tmp/site && echo '{PAGE}' > /tmp/site/index.html",
    'cf-live 3000 --title "Hello" --cwd /tmp/site -- python3 -m http.server 3000 --bind 127.0.0.1',
]


def check(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


@contextlib.contextmanager
def scripted_model(steps: list[str] = STEPS) -> Generator[str]:
    """A model that runs these commands, one after the other, and is done."""

    def plan(_script: str, step: int, tools: list[dict[str, Any]], _msgs: Any = None) -> dict[str, Any]:
        if step < len(steps):
            call = mock_model.call(mock_model.tool_name(tools, "terminal"), {"command": steps[step], "timeout": 60})
            return {"role": "assistant", "content": f"Step {step}.", "tool_calls": [call]}
        call = mock_model.call(mock_model.tool_name(tools, "finish"), {"message": "Done."})
        return {"role": "assistant", "content": None, "tool_calls": [call]}

    before = mock_model.plan
    mock_model.plan = plan
    server, port = mock_model.start()
    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.shutdown()
        mock_model.plan = before


@dataclass
class Command:
    """`codefactory up` as a user runs it, with a login of its own."""

    home: Path
    gateway: str
    log: Path = field(init=False)
    process: subprocess.Popen[bytes] | None = None
    terminal: int | None = None  # our end of its terminal, when it has one
    mode: list[str] = field(default_factory=lambda: ["--mode", "docker"])
    env: dict[str, str] = field(default_factory=lambda: {})  # the user's own, beside this computer's

    def __post_init__(self) -> None:
        self.log = self.home / "up.log"

    def start(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CF_")} | self.env
        env |= {"CODEFACTORY_HOME": str(self.home)}
        with self.log.open("ab") as out:
            self.process = subprocess.Popen(  # noqa: S603
                [sys.executable, "-c", "from codefactory.machine.cli import main; main()", "up", *self.mode,
                 "--gateway", self.gateway],
                cwd=self.home, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            )  # fmt: skip

    def start_in_a_terminal(self) -> None:
        """The same, in a terminal window of its own, which can be closed."""
        self.terminal, theirs = os.openpty()
        env = {k: v for k, v in os.environ.items() if not k.startswith("CF_")} | {"CODEFACTORY_HOME": str(self.home)}
        code = f"import os; os.login_tty({theirs}); from codefactory.machine.cli import main; main()"
        self.process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", code, "up", "--mode", "docker", "--gateway", self.gateway],
            cwd=self.home, env=env, pass_fds=(theirs,),
        )  # fmt: skip
        os.close(theirs)
        threading.Thread(target=self._shown, args=(self.terminal,), daemon=True).start()

    def _shown(self, terminal: int) -> None:
        with contextlib.suppress(OSError), self.log.open("ab", buffering=0) as out:
            while self.terminal == terminal:
                if select.select([terminal], [], [], 0.2)[0]:
                    out.write(os.read(terminal, 65536))
        os.close(terminal)  # the system hangs up on whoever still runs in it

    async def close_the_terminal(self) -> None:
        """What closing its window does: a hang-up, and nowhere left to write to."""
        check(self.terminal is not None, "it has no terminal")
        self.terminal = None
        if self.process is not None:
            await asyncio.to_thread(self.process.wait, 60)
        self.process = None

    def said(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    async def says(self, words: str, *, times: int = 1, within: float = 60) -> None:
        deadline = time.monotonic() + within
        while self.said().count(words) < times:
            check(self.process is None or self.process.poll() is None, f"codefactory ended: {self.said()[-400:]}")
            check(time.monotonic() < deadline, f"codefactory never said {words!r}: {self.said()[-400:]}")
            await asyncio.sleep(0.2)

    async def end(self, how: signal.Signals) -> int:
        if self.process is None:
            return 0
        self.process.send_signal(how)
        code = await asyncio.to_thread(self.process.wait, 60)
        self.process = None
        return code


@contextlib.asynccontextmanager
async def command(
    config: MachineConfig, key: MachineKey, gateway: str, *, on: Path | None = None
) -> AsyncGenerator[Command]:
    """``on``: the folder its home is made in, else among the temporary files."""
    with tempfile.TemporaryDirectory(prefix="cf-eval-home-", dir=on) as folder:
        MachineHome(Path(folder)).save(config, key)
        running = Command(Path(folder), gateway)
        try:
            yield running
        finally:
            if running.process is not None:
                await running.end(signal.SIGTERM)


async def ask(host: str, port: int, name: str) -> str:
    """The whole answer to one request, or "" when nobody listens there."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
    except (OSError, TimeoutError):
        return ""
    try:
        writer.write(f"GET / HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        return (await asyncio.wait_for(reader.read(-1), 10)).decode(errors="replace")
    except (OSError, TimeoutError):
        return ""
    finally:
        writer.close()


def lan_address() -> str | None:
    """This computer's address on its network (no packet is sent)."""
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        address = str(probe.getsockname()[0])
        return None if address.startswith("127.") else address
    return None


def _docker(*args: str) -> str:
    """Its output, also when it failed: a container that goes while it is looked at is no error."""
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, check=False).stdout  # noqa: S603, S607


def ports_of(container: dict[str, Any]) -> list[tuple[str, int]]:
    """Where a container's ports are open on this computer: (address, port)."""
    published: dict[str, list[dict[str, str]] | None] = container["NetworkSettings"]["Ports"] or {}
    return [(b["HostIp"], int(b["HostPort"])) for bindings in published.values() for b in bindings or []]


def sandboxes(machine_id: str) -> list[dict[str, Any]]:
    """This machine's sandbox containers, as Docker describes them."""
    ids = _docker("ps", "-aq", "--no-trunc").split()
    if not ids:
        return []
    shown: list[dict[str, Any]] = json.loads(_docker("inspect", *ids) or "[]")
    return [c for c in shown if machine_id in json.dumps(c["Config"].get("Labels") or {})]


async def an_app_opens_on_this_computer_only(
    *,
    config: MachineConfig,
    key: MachineKey,
    gateway_url: str,
    restart_gateway: Callable[[], Awaitable[None]],
    new_task: Callable[[], Awaitable[str]],
    local_app_of: Callable[[str], Awaitable[LocalApp | None]],
) -> str:
    async def shared(up: Command, nth: int) -> LocalApp:
        task_id = await new_task()
        await up.says('"Hello" is running on this computer', times=nth, within=180)
        for _ in range(50):
            if (app := await local_app_of(task_id)) is not None:
                return app
            await asyncio.sleep(0.2)
        raise AssertionError(f"the task's result has no local app: {up.said()[-400:]}")

    async with command(config, key, gateway_url) as up:
        up.start()
        await up.says("Connected to Code Factory")
        started = time.monotonic()
        app = await shared(up, 1)
        took = time.monotonic() - started
        link = urlsplit(app.url)
        name, port = str(link.hostname), int(link.port or 0)
        check(PAGE in await ask("127.0.0.1", port, link.netloc), "the link does not show the app")
        check(app.url in up.said(), "the command did not print the link")

        bound = [where for container in sandboxes(config.machine_id) for where in ports_of(container)]
        check(("127.0.0.1", port) in bound, f"the app's port is not on 127.0.0.1: {bound}")
        check({ip for ip, _ in bound} == {"127.0.0.1"}, f"ports open beyond this computer: {bound}")
        lan = lan_address()
        if lan is not None:
            check(await ask(lan, port, link.netloc) == "", f"the app answers on the network ({lan})")

        await restart_gateway()
        await up.says("Connected to Code Factory", times=2)
        check(PAGE in await ask("127.0.0.1", port, link.netloc), "the app did not outlive the connection")

        check(await up.end(signal.SIGINT) == 0, "Ctrl-C did not end the command cleanly")
        check(await ask("127.0.0.1", port, link.netloc) == "", "the app outlived the command")
        check(not sandboxes(config.machine_id), "a sandbox outlived the command")

        # Killed, it cannot clean up: the next start does.
        up.start()
        await up.says("Connected to Code Factory", times=3)
        second = await shared(up, 2)
        check(urlsplit(second.url).hostname != name, "two apps share a name, so also their cookies")
        await up.end(signal.SIGKILL)
        check(sandboxes(config.machine_id), "nothing was left to clean up: the scenario proves nothing")
        up.start()
        await up.says("Removed what an earlier run left behind")
        check(not sandboxes(config.machine_id), "the next start left the old sandbox")
        await up.end(signal.SIGTERM)

        # Its window closed, it has nowhere to write to and must clean up all the same.
        up.start_in_a_terminal()
        await up.says("Connected to Code Factory", times=5)
        await shared(up, 3)
        await up.close_the_terminal()
        check(not sandboxes(config.machine_id), "a sandbox outlived the closed terminal")
    seen = ", not on its network address" if lan else ""
    how = f"open {took:.0f} s after the task was asked for, on 127.0.0.1 only{seen}"
    return f"{how}; gone with Ctrl-C, with its window and after kill -9"

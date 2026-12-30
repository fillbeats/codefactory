"""The ``codefactory`` command when something is wrong: a sentence the user can act on, an exit code, no traceback."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import time
from pathlib import Path
from typing import Any, cast

import pytest
import typer
from typer.testing import CliRunner, Result
from websockets.asyncio.server import ServerConnection, serve

from codefactory.contracts.machines import Bye, Challenge, MachineMode, Welcome
from codefactory.core import ConfigError, SandboxError
from codefactory.core.machine_keys import MachineKey
from codefactory.machine import cli
from codefactory.machine.config import MachineConfig, MachineHome
from codefactory.machine.connection import ConnectError, GatewayConnection
from codefactory.machine.room import GB, Room
from codefactory.machine.runtime import ISOLATED_ENV


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MachineHome:
    monkeypatch.setenv("CODEFACTORY_HOME", str(tmp_path / "home"))
    for name in ("CODEFACTORY_GATEWAY", "CODEFACTORY_SERVER", "CODEFACTORY_DEBUG", "CODEFACTORY_AGENT_USERS"):
        monkeypatch.delenv(name, raising=False)
    return MachineHome(tmp_path / "home")


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def saved(home: MachineHome, gateway: str | None = None, *, machine_id: str = "m-1") -> MachineConfig:
    config = MachineConfig(
        server="http://localhost:3000",
        gateway_url=gateway or f"http://127.0.0.1:{closed_port()}",
        machine_id=machine_id,
        machine_name="laptop",
        fingerprint="SHA256:x",
    )
    home.save(config, MachineKey.generate())
    return config


def codefactory(*args: str) -> Result:
    result = CliRunner().invoke(cli.app, list(args))
    assert "Traceback" not in result.output
    return result


@pytest.mark.parametrize("command", [["up"], ["run", "--id", "t"], ["tasks"], ["logs", "--id", "t"], ["status"]])
def test_without_a_login_every_command_says_to_log_in(home: MachineHome, command: list[str]) -> None:
    result = codefactory(*command)
    assert result.exit_code == 2 and "codefactory login" in result.output


def test_a_damaged_login_is_explained(home: MachineHome) -> None:
    saved(home)
    home.key_path.write_text("not a key")
    result = codefactory("status")
    assert result.exit_code == 2 and "codefactory login again" in result.output
    home.config_path.write_text("{broken")
    result = codefactory("status")
    assert result.exit_code == 2 and "is damaged" in result.output


def test_code_factory_out_of_reach_is_said_in_words(home: MachineHome) -> None:
    config = saved(home)
    result = codefactory("status")
    assert result.exit_code == 1
    assert f"{config.gateway_url}: nothing answers there" in result.output
    assert "ConnectionRefusedError" not in result.output and "ws://" not in result.output


def test_logout_always_deletes_the_key_and_says_what_is_left_to_do(home: MachineHome) -> None:
    saved(home)
    result = codefactory("logout")
    assert result.exit_code == 0 and not home.logged_in()
    assert "remove it on the Code Factory plugin page" in result.output
    saved(home)
    home.key_path.write_text("damaged")
    assert codefactory("logout").exit_code == 0 and not home.logged_in()


@pytest.mark.parametrize(
    ("server", "said"),
    [("http://example.com", "must be an https"), ("not a url", "must be an https"), ("ftp://x.example", "https")],
)
def test_login_only_to_a_secure_address(home: MachineHome, server: str, said: str) -> None:
    result = codefactory("login", "--server", server, "--no-browser")
    assert result.exit_code == 2 and said in result.output
    assert not home.logged_in()


def test_login_to_a_server_that_is_down(home: MachineHome) -> None:
    result = codefactory("login", "--server", f"http://127.0.0.1:{closed_port()}", "--no-browser")
    assert result.exit_code == 1 and "nothing answers there" in result.output


def test_login_checks_it_can_save_before_it_asks_for_an_approval(home: MachineHome) -> None:
    """An approval whose key cannot be saved leaves a machine on the account that nobody can use."""
    home.root.parent.mkdir(exist_ok=True)
    home.root.write_text("a file where the folder should be")
    result = codefactory("login", "--server", f"http://127.0.0.1:{closed_port()}", "--no-browser")
    assert result.exit_code == 2 and "Cannot write to" in result.output


def test_an_error_nobody_expected_is_one_sentence(home: MachineHome, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken() -> int:
        raise KeyError("surprise")

    monkeypatch.setattr(cli, "_status", broken)
    result = codefactory("status")
    assert result.exit_code == 1 and "did not expect" in result.output and "CODEFACTORY_DEBUG=1" in result.output


# ------------------------------------------------------------------------------------------------- logging in again


@pytest.mark.parametrize("server", ["http://superfill.example.com", "down"])
def test_a_login_that_fails_leaves_the_earlier_one_as_it_was(
    home: MachineHome, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    config = saved(home)

    async def removed(*_: Any) -> None:
        raise AssertionError("the earlier login still works and stays")

    monkeypatch.setattr(cli, "_remove_from_account", removed)
    address = f"http://127.0.0.1:{closed_port()}" if server == "down" else server
    assert codefactory("login", "--server", address, "--no-browser").exit_code in (1, 2)
    assert home.load()[0] == config


def test_the_earlier_login_goes_once_the_new_one_is_saved(home: MachineHome, monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = saved(home)
    new = earlier.model_copy(update={"machine_id": "m-2", "machine_name": "laptop-2"})
    removed: list[str] = []

    class Device:
        server = "http://localhost:3000"

        def __init__(self, _server: str) -> None: ...

        async def start(self, **_: Any) -> Any:
            class Code:
                verification_uri = verification_uri_complete = "http://localhost:3000/activate"
                user_code, fingerprint = "ABCD-EFGH", "SHA256:x"

            return Code()

        async def wait(self, _code: Any) -> dict[str, Any]:
            return {}

    async def remove(config: MachineConfig, _key: MachineKey) -> None:
        assert home.load()[0] == new, "the new login is saved first"
        removed.append(config.machine_id)

    def approved(*_: Any) -> MachineConfig:
        return new

    monkeypatch.setattr(cli, "DeviceLogin", Device)
    monkeypatch.setattr(cli, "config_from_approval", approved)
    monkeypatch.setattr(cli, "_remove_from_account", remove)
    result = codefactory("login", "--no-browser")
    assert result.exit_code == 0 and removed == ["m-1"] and home.load()[0] == new
    assert 'Its earlier login ("laptop") was removed' in result.output


# -------------------------------------------------------------------------------------------------------- questions


def test_leaving_at_a_question_is_no_error(home: MachineHome, monkeypatch: pytest.MonkeyPatch) -> None:
    saved(home)

    def leaves(*_: Any) -> None:
        raise typer.Abort

    monkeypatch.setattr(cli, "_confirm_host", leaves)
    result = codefactory("up", "--mode", "host")
    assert result.exit_code == 130 and "Interrupted." in result.output


def test_a_task_runs_directly_here_only_after_a_yes(home: MachineHome, monkeypatch: pytest.MonkeyPatch) -> None:
    saved(home)
    ran: list[tuple[str, str]] = []

    async def run_one(task_id: str, *, mode: str, **_: Any) -> int:
        ran.append((task_id, mode))
        return 0

    monkeypatch.setattr(cli, "_run_one", run_one)
    monkeypatch.setattr(cli, "in_isolated_container", lambda: False)
    result = codefactory("run", "--id", "t1", "--mode", "host")
    assert result.exit_code == 2 and "--yes" in result.output and ran == []
    assert codefactory("run", "--id", "t1", "--mode", "host", "--yes").exit_code == 0
    assert ran == [("t1", "host")]


@pytest.mark.parametrize("command", [["run", "--mode", "host", "--yes"], ["logs"], ["approve"], ["cancel"]])
def test_what_is_no_task_id_is_not_sent(home: MachineHome, command: list[str]) -> None:
    saved(home)
    result = codefactory(*command, "--id", "../my task")
    assert result.exit_code == 2 and "That is no task id" in result.output


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_file_that_cannot_be_read_is_named(home: MachineHome) -> None:
    saved(home)
    home.config_path.chmod(0)
    result = codefactory("status")
    home.config_path.chmod(0o600)
    assert result.exit_code in (1, 2) and str(home.config_path) in result.output
    assert "did not expect" not in result.output


# ------------------------------------------------------------------------------------------------ the connection


class Turns:
    """A gateway that answers each login with the next of ``answers``: let in and cut off, or a goodbye."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.url = ""

    async def handle(self, ws: ServerConnection) -> None:
        await ws.send(Challenge(nonce="n" * 40, server_url=self.url).model_dump_json())
        await ws.recv()
        answer = self.answers.pop(0)
        if answer == "in":
            welcome = Welcome(machine_id="m", name="laptop", heartbeat_s=5, server_version="1", sandbox_image="i:1")
            await ws.send(welcome.model_dump_json())
            await asyncio.sleep(0.1)
            ws.transport.abort()
        else:
            await ws.send(Bye(code=cast(Any, answer), message=f"said {answer}").model_dump_json())


async def take_tasks(
    home: MachineHome, turns: Turns, mode: MachineMode = "host", *, room: Room | None = None
) -> ConnectError:
    async with serve(turns.handle, "127.0.0.1", 0) as listening:
        turns.url = f"http://127.0.0.1:{next(iter(listening.sockets)).getsockname()[1]}"
        config = saved(home, turns.url)
        key = home.load()[1]
        with pytest.raises(ConnectError) as ended:
            await asyncio.wait_for(
                cli._take_tasks(  # pyright: ignore[reportPrivateUsage]
                    home,
                    config,
                    key,
                    mode,
                    slots=1,
                    gateway=None,
                    share=False,
                    private=False,
                    passed={},
                    apps=None,
                    room=room or Room(()),
                ),
                20,
            )
    return ended.value


async def test_a_command_that_was_connected_waits_until_its_broken_connection_is_noticed(
    home: MachineHome, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The network went away and came back: Code Factory still held the old connection, and the command ended with
    "already running somewhere else", for good."""

    def soon(*_: float) -> float:
        return 0.01

    monkeypatch.setattr("codefactory.machine.cli.random.uniform", soon)
    turns = Turns("in", "already_connected", "shutdown", "already_connected", "in", "revoked")
    assert (await take_tasks(home, turns)).code == "revoked" and turns.answers == []
    output = capsys.readouterr()
    assert output.err.count("has not noticed yet") == 2 and output.out.count("Connected to Code Factory") == 2


async def test_a_change_that_waits_here_goes_only_when_the_machine_is_removed(
    home: MachineHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    def soon(*_: float) -> float:
        return 0.01

    monkeypatch.setattr("codefactory.machine.cli.random.uniform", soon)
    waits = home.runs_dir / "01a2be15-0846-72f1-9734-b0f3bbe01729" / "diff.patch"
    waits.parent.mkdir(parents=True)
    waits.write_text("diff --git a/a b/a")
    assert (await take_tasks(home, Turns("in", "in", "auth_failed"))).code == "auth_failed" and waits.exists()
    assert (await take_tasks(home, Turns("in", "revoked"))).code == "revoked"
    assert not waits.parent.exists()


async def test_docker_that_restarts_does_not_end_the_command(
    home: MachineHome, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Docker Desktop updates itself, or wakes up later than this command: the command ended, and nobody was there to
    start it again."""
    told: list[str] = []

    def soon(*_: float) -> float:
        return 0.01

    async def docker(_mode: str) -> str:
        told.append("asked")
        if len(told) in (1, 2):
            raise ConfigError("docker_unavailable", "Docker is not reachable.")
        return "docker"

    async def image(_name: str) -> bool:
        if len(told) == 3:
            raise SandboxError("docker_unavailable", "Docker went away again.")
        return True

    async def nothing(*_: object, **__: object) -> None: ...

    monkeypatch.setattr("codefactory.machine.cli.random.uniform", soon)
    monkeypatch.setattr(cli, "pick_mode", docker)
    monkeypatch.setattr(cli, "has_image", image)
    monkeypatch.setattr(cli, "_get_image", nothing)
    turns = Turns("in", "in", "in", "revoked")
    assert (await take_tasks(home, turns, "docker")).code == "revoked" and turns.answers == []
    output = capsys.readouterr()
    assert output.err.count("Docker is not reachable.") == 2 and output.err.count("Docker went away again.") == 1
    assert output.out.count("Connected to Code Factory") == 2, "not while Docker was away: a task would be lost"


async def test_a_disk_that_fills_up_ends_the_connection_and_not_the_command(
    home: MachineHome, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Connected, it would be sent tasks that it only gives back."""
    free = [40, 2, 2, 40, 40]  # when it starts, then before each time it connects again

    def soon(*_: float) -> float:
        return 0.01

    def left(_room: Room) -> int:
        return free.pop(0) * GB

    monkeypatch.setattr("codefactory.machine.cli.random.uniform", soon)
    monkeypatch.setattr(Room, "free", left)
    turns = Turns("in", "in", "revoked")
    assert (await take_tasks(home, turns)).code == "revoked" and turns.answers == [] and free == []
    output = capsys.readouterr()
    assert output.err.count("has only 2 GB left") == 2 and output.out.count("Connected to Code Factory") == 2


async def test_without_room_the_command_ends_and_in_the_machine_image_it_waits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    free = [1, 1, 1, 40]

    def left(_room: Room) -> int:
        return free.pop(0) * GB

    monkeypatch.setattr(Room, "free", left)
    monkeypatch.setattr(cli, "ROOM_POLL_S", 0.01)
    stop = asyncio.Event()
    with pytest.raises(ConfigError, match="1 GB left"):
        await cli._wait_for_room(Room(()), stop)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setenv(ISOLATED_ENV, "1")
    assert await asyncio.wait_for(cli._wait_for_room(Room(()), stop), 5)  # pyright: ignore[reportPrivateUsage]
    assert free == [] and capsys.readouterr().err.count("1 GB left") == 1, "said once"
    stop.set()
    assert not await cli._wait_for_room(Room(()), stop)  # pyright: ignore[reportPrivateUsage]


async def test_a_second_command_of_a_machine_ends_at_once(home: MachineHome) -> None:
    turns = Turns("already_connected", "in")
    assert (await take_tasks(home, turns)).code == "already_connected" and turns.answers == ["in"]


async def test_in_the_machine_image_up_waits_for_a_login_instead_of_ending(
    home: MachineHome, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Docker starts that container again whenever it ends: without a login it did so for ever, up to once a second,
    and one whose machine was removed knocked on Code Factory each time."""
    monkeypatch.setenv(ISOLATED_ENV, "1")
    monkeypatch.setattr(cli, "LOGIN_POLL_S", 0.01)
    ends: list[int | Exception] = [
        cli.EXIT_CONFIG,  # told in the middle of it: this machine was removed
        ConnectError("removed", permanent=True, code="revoked"),
        ConnectError("another version", permanent=True, code="auth_failed"),
        0,  # stopped by the user
    ]
    seen: list[str] = []

    async def work(mode: str) -> int:
        assert mode == "host"
        seen.append(home.load()[0].machine_id)
        end = ends.pop(0)
        if isinstance(end, Exception):
            raise end
        return end

    async def log_in(machine_id: str) -> None:
        waiting = capsys.readouterr().out.count("Waiting for a login")
        while not waiting:
            await asyncio.sleep(0.01)
            waiting = capsys.readouterr().out.count("Waiting for a login")
        await asyncio.sleep(0.1)
        saved(home, machine_id=machine_id)

    up = asyncio.create_task(cli._up_and_stay(None, work))  # pyright: ignore[reportPrivateUsage]
    for number in range(4):
        await asyncio.wait_for(log_in(f"m-{number}"), 5)
        assert len(seen) <= number + 1, "the login that was refused was tried again"
    assert await asyncio.wait_for(up, 5) == 0
    assert seen == ["m-0", "m-1", "m-2", "m-3"]


async def test_what_docker_should_start_again_still_ends(home: MachineHome, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ISOLATED_ENV, "1")
    saved(home)

    async def work(_mode: str) -> int:
        raise ConnectError("already running somewhere else", permanent=True, code="already_connected")

    with pytest.raises(ConnectError):
        await asyncio.wait_for(cli._up_and_stay(None, work), 5)  # pyright: ignore[reportPrivateUsage]


async def test_a_container_without_a_login_can_be_stopped(home: MachineHome, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ISOLATED_ENV, "1")

    async def work(_mode: str) -> int:
        raise AssertionError("there is no login")

    asyncio.get_running_loop().call_later(0.2, os.kill, os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(cli._up_and_stay(None, work), 5) == 0  # pyright: ignore[reportPrivateUsage]


async def test_a_server_that_says_nothing_does_not_hold_up_a_stop(home: MachineHome) -> None:
    async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(30)
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    config = saved(home, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    connection = GatewayConnection(config, home.load()[1], role="client", version="1", platform="test")
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, stop.set)
    began = time.monotonic()
    assert await cli._open(connection, stop) is None  # pyright: ignore[reportPrivateUsage]
    assert time.monotonic() - began < 5
    server.close()


def test_a_socks_proxy_of_the_user_is_used_or_named(home: MachineHome, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without python-socks every command failed with an error about a missing library."""
    saved(home, "https://machines.example.com")
    for name in ("ALL_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SOCKS_PROXY", f"socks5://127.0.0.1:{closed_port()}")
    result = codefactory("status")
    assert result.exit_code == 1 and "proxy" in result.output and "python-socks" not in result.output

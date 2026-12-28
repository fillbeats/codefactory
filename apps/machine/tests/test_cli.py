"""The ``codefactory`` command when something is wrong: a sentence the user can act on, an exit code, no traceback."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from codefactory.core.machine_keys import MachineKey
from codefactory.machine import cli
from codefactory.machine.config import MachineConfig, MachineHome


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


def saved(home: MachineHome, gateway: str | None = None) -> MachineConfig:
    config = MachineConfig(
        server="http://localhost:3000",
        gateway_url=gateway or f"http://127.0.0.1:{closed_port()}",
        machine_id="m-1",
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

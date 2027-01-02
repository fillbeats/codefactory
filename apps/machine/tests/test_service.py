"""``codefactory up`` as a service (D-105): what is written, what is asked of the system, and what never is written."""

from __future__ import annotations

import plistlib
from collections.abc import Sequence
from pathlib import Path

import pytest

from codefactory.core import ConfigError
from codefactory.machine.cli import service_command
from codefactory.machine.service import Service, environment

SHELL = {
    "PATH": "/usr/bin:/opt/bin",
    "DOCKER_HOST": "unix:///d.sock",
    "ANTHROPIC_API_KEY": "sk-ant-secret",
    "CLAUDE_CODE_OAUTH_TOKEN": "oauth-secret",
    "NPM_TOKEN": "npm-secret",
    "HTTPS_PROXY": "http://user:password@proxy",
}


class System:
    def __init__(self, *failing: str) -> None:
        self.asked: list[list[str]] = []
        self.failing = failing

    async def __call__(self, command: Sequence[str]) -> tuple[int, str]:
        self.asked.append(list(command))
        return (1, "no") if set(command) & set(self.failing) else (0, "state = running")


def test_no_secret_of_the_shell_goes_into_the_service() -> None:
    assert environment(SHELL) == {"PATH": SHELL["PATH"], "DOCKER_HOST": SHELL["DOCKER_HOST"], "PYTHONUNBUFFERED": "1"}


def test_what_the_service_runs() -> None:
    command = service_command("/b/codefactory", mode="docker", slots=2, share=True, claude_login=False, private=False)
    assert command == ["/b/codefactory", "up", "--mode", "docker", "--slots", "2", "--yes", "--share-cli-logins"]


async def test_on_a_mac_it_is_a_launch_agent_that_is_kept_alive(tmp_path: Path) -> None:
    service, system = Service("darwin", tmp_path, 501), System()
    await service.install(["/b/codefactory", "up"], environment(SHELL), system)
    written = plistlib.loads(service.path.read_bytes())
    assert written["ProgramArguments"] == ["/b/codefactory", "up"]
    assert written["RunAtLoad"] is True and written["KeepAlive"] is True
    assert b"secret" not in service.path.read_bytes() and service.path.stat().st_mode & 0o777 == 0o600
    assert system.asked == [["launchctl", "bootstrap", "gui/501", str(service.path)]]
    assert await service.running(system)
    await service.install(["/b/codefactory", "up"], {}, system)  # again: the old one is stopped first
    assert system.asked[-2] == ["launchctl", "bootout", "gui/501/com.codefactory.up"]
    assert await service.uninstall(system) and not service.installed()
    assert not await service.uninstall(system)


async def test_on_linux_it_is_a_user_unit(tmp_path: Path) -> None:
    service, system = Service("linux", tmp_path, 1000), System()
    await service.install(["/h/my bin/codefactory", "up"], {"PATH": "/a%b:$HOME"}, system)
    unit = service.path.read_text()
    assert 'ExecStart="/h/my bin/codefactory" "up"' in unit
    assert 'Environment="PATH=/a%%b:$HOME"' in unit and "Restart=always" in unit
    assert system.asked == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "codefactory.service"],
    ]
    await service.restart(system)
    assert system.asked[-1] == ["systemctl", "--user", "restart", "codefactory.service"]


def test_a_line_break_cannot_add_a_setting(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        Service("linux", tmp_path, 1).definition(["codefactory"], {"PATH": "/a\nExecStartPre=/bin/x"})


async def test_what_the_system_refuses_is_said(tmp_path: Path) -> None:
    service = Service("linux", tmp_path, 1)
    with pytest.raises(ConfigError) as refused:
        await service.install(["codefactory"], {}, System("enable"))
    assert refused.value.code == "service_failed"
    with pytest.raises(ConfigError):
        await Service("darwin", tmp_path / "other", 1).restart(System())


def test_a_dollar_is_doubled_in_the_command_only(tmp_path: Path) -> None:
    unit = Service("linux", tmp_path, 501).definition(["/bin/a$b"], {"PATH": "/opt/c$d"}).decode()
    assert 'ExecStart="/bin/a$$b"' in unit and 'Environment="PATH=/opt/c$d"' in unit

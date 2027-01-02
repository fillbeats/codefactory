"""``codefactory up`` as a service of the user's own account (D-105): started again after a reboot and after a crash.

macOS: a LaunchAgent, which starts when the user logs in. Linux: a systemd user unit, which starts at login, or at boot
once lingering is on. Neither needs root, and no key, token or passed variable is ever written into either file: the
service is given where to find programs and nothing else of the shell's.
"""

from __future__ import annotations

import asyncio
import os
import plistlib
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from codefactory.core import ConfigError

LABEL = "com.codefactory.up"
UNIT = "codefactory.service"
RESTART_AFTER_S = 30
# Of the shell's variables: where programs and Docker are, and where this computer's login is. None holds a secret.
KEPT = ("PATH", "CODEFACTORY_HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")

Run = Callable[[Sequence[str]], Awaitable[tuple[int, str]]]


async def run_command(command: Sequence[str]) -> tuple[int, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except OSError:
        return 127, f"{command[0]} was not found."
    out, _ = await process.communicate()
    return process.returncode or 0, out.decode("utf-8", "replace").strip()


def environment(environ: Mapping[str, str]) -> dict[str, str]:
    kept = {name: environ[name] for name in KEPT if environ.get(name)}
    return {**kept, "PYTHONUNBUFFERED": "1"}  # else what it says reaches the log file much later


def _systemd_quoted(text: str, *, command: bool = True) -> str:
    """One word of a unit file: ``%`` is systemd's own, ``$`` too in a command (not in ``Environment=``), and a line
    break would start another setting."""
    if "\n" in text or "\r" in text:
        raise ConfigError("service_invalid_value", "A value for the service holds a line break.")
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if command:
        escaped = escaped.replace("$", "$$")
    return f'"{escaped}"'


@dataclass(frozen=True, slots=True)
class Service:
    """Where this account's service is described, and how it is started."""

    platform: str
    home: Path
    uid: int

    @classmethod
    def here(cls) -> Service:
        if sys.platform not in ("darwin", "linux"):
            raise ConfigError("service_unsupported", "codefactory service works on macOS and Linux.")
        return cls(sys.platform, Path.home(), os.getuid())

    @property
    def mac(self) -> bool:
        return self.platform == "darwin"

    @property
    def path(self) -> Path:
        if self.mac:
            return self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        return self.home / ".config" / "systemd" / "user" / UNIT

    @property
    def log(self) -> str:
        return str(self.home / "Library" / "Logs" / "codefactory.log") if self.mac else f"journalctl --user -u {UNIT}"

    def installed(self) -> bool:
        return self.path.is_file()

    def definition(self, command: Sequence[str], env: Mapping[str, str]) -> bytes:
        if self.mac:
            return plistlib.dumps(
                {
                    "Label": LABEL,
                    "ProgramArguments": list(command),
                    "EnvironmentVariables": dict(env),
                    "RunAtLoad": True,
                    "KeepAlive": True,
                    "ThrottleInterval": RESTART_AFTER_S,
                    "ExitTimeOut": 60,  # running tasks go back to the queue first
                    "StandardOutPath": self.log,
                    "StandardErrorPath": self.log,
                }
            )
        words = " ".join(_systemd_quoted(word) for word in command)
        variables = "".join(f"Environment={_systemd_quoted(f'{k}={v}', command=False)}\n" for k, v in env.items())
        return (
            "[Unit]\nDescription=Code Factory: run my tasks on this computer\n"
            "StartLimitIntervalSec=0\n\n"  # Docker may take long to be there after a boot
            f"[Service]\nExecStart={words}\n{variables}"
            f"Restart=always\nRestartSec={RESTART_AFTER_S}\nKillSignal=SIGINT\nTimeoutStopSec=60\n\n"
            "[Install]\nWantedBy=default.target\n"
        ).encode()

    async def install(self, command: Sequence[str], env: Mapping[str, str], run: Run = run_command) -> None:
        """Describe it and start it; one that was there is replaced."""
        definition = self.definition(command, env)
        if self.installed():
            await self._stop(run)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.mac:
            Path(self.log).parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(definition)
        self.path.chmod(0o600)
        await self._start(run)

    async def uninstall(self, run: Run = run_command) -> bool:
        if not self.installed():
            return False
        await self._stop(run)
        self.path.unlink(missing_ok=True)
        if not self.mac:
            await run(["systemctl", "--user", "daemon-reload"])
        return True

    async def restart(self, run: Run = run_command) -> None:
        if not self.installed():
            raise ConfigError("service_missing", "There is no service: codefactory service install makes one.")
        if self.mac:
            await self._must(run, ["launchctl", "kickstart", "-k", f"gui/{self.uid}/{LABEL}"])
        else:
            await self._must(run, ["systemctl", "--user", "restart", UNIT])

    async def running(self, run: Run = run_command) -> bool:
        if self.mac:
            code, said = await run(["launchctl", "print", f"gui/{self.uid}/{LABEL}"])
            return code == 0 and "state = running" in said
        code, _ = await run(["systemctl", "--user", "is-active", "--quiet", UNIT])
        return code == 0

    async def _start(self, run: Run) -> None:
        if not self.mac:
            await self._must(run, ["systemctl", "--user", "daemon-reload"])
            await self._must(run, ["systemctl", "--user", "enable", "--now", UNIT])
            return
        command = ["launchctl", "bootstrap", f"gui/{self.uid}", str(self.path)]
        for _ in range(10):  # the one just stopped may not be gone yet
            code, _said = await run(command)
            if code == 0:
                return
            await asyncio.sleep(1)
        await self._must(run, command)

    async def _stop(self, run: Run) -> None:
        if self.mac:
            await run(["launchctl", "bootout", f"gui/{self.uid}/{LABEL}"])  # fails when it was not loaded: fine
        else:
            await run(["systemctl", "--user", "disable", "--now", UNIT])

    async def _must(self, run: Run, command: Sequence[str]) -> None:
        code, said = await run(command)
        if code != 0:
            raise ConfigError(
                "service_failed", f"{' '.join(command[:3])} failed ({code}): {said[-300:] or 'no message'}"
            )


__all__ = ["KEPT", "LABEL", "UNIT", "Service", "environment", "run_command"]

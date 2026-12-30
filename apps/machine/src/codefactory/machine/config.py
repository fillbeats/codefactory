"""Where a machine keeps what ``codefactory login`` made: ``~/.codefactory`` (or ``CODEFACTORY_HOME``).

``machine.json`` (who this machine is: no secret in it) and ``machine.key`` (its private key), both readable by
the user only, in a folder only the user can open.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from codefactory.core import ConfigError, write_all
from codefactory.core.machine_keys import MachineKey

DEFAULT_SERVER = "https://superfill.fillbeats.com"
HOME_ENV = "CODEFACTORY_HOME"
SERVER_ENV = "CODEFACTORY_SERVER"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "host.docker.internal"})
"""Hosts plain http/ws is allowed to (this computer, or the Docker host from a container); anything else needs TLS."""


class MachineConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    server: str = Field(description="Superfill, where the machine was approved.")
    gateway_url: str = Field(description="Code Factory's machine gateway (http(s) base URL).")
    machine_id: str
    machine_name: str
    fingerprint: str


@dataclass(frozen=True, slots=True)
class MachineHome:
    root: Path

    @classmethod
    def default(cls) -> MachineHome:
        configured = os.environ.get(HOME_ENV)
        return cls(Path(configured).expanduser() if configured else Path.home() / ".codefactory")

    @property
    def config_path(self) -> Path:
        return self.root / "machine.json"

    @property
    def key_path(self) -> Path:
        return self.root / "machine.key"

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    @property
    def sandboxes_dir(self) -> Path:
        return self.root / "sandboxes"

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)

    def check_writable(self) -> None:
        """Before a login is asked for: an approval whose key cannot be saved would leave a machine nobody can use."""
        try:
            self.ensure()
            probe = self.root / ".write-check"
            probe.write_text("")
            probe.unlink()
        except OSError as error:
            raise ConfigError(
                "machine_home_not_writable",
                f"Cannot write to {self.root} ({error.strerror or type(error).__name__}). Fix that, or choose another "
                f"folder with {HOME_ENV}.",
            ) from None

    def logged_in(self) -> bool:
        return self.config_path.is_file() and self.key_path.is_file()

    def mark(self) -> bytes:
        """Another one for each login; empty without one."""
        try:
            return self.config_path.read_bytes() if self.logged_in() else b""
        except OSError:
            return b""

    def load(self) -> tuple[MachineConfig, MachineKey]:
        if not self.logged_in():
            raise ConfigError("machine_not_logged_in", "This computer is not logged in: run codefactory login.")
        try:
            config = MachineConfig.model_validate_json(self.config_path.read_text())
        except ValueError as error:
            raise ConfigError(
                "machine_config_invalid", f"{self.config_path} is damaged: run codefactory login."
            ) from error
        return config, MachineKey.load(self.key_path)

    def save(self, config: MachineConfig, key: MachineKey) -> None:
        self.ensure()
        key.save(self.key_path)
        tmp = self.config_path.with_name("machine.json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            write_all(fd, json.dumps(config.model_dump(), indent=2).encode() + b"\n")
        finally:
            os.close(fd)
        os.replace(tmp, self.config_path)

    def forget(self) -> None:
        """Delete the login (key and config) and every leftover task folder."""
        for path in (self.key_path, self.config_path):
            path.unlink(missing_ok=True)
        for folder in (self.sandboxes_dir, self.runs_dir):
            shutil.rmtree(folder, ignore_errors=True)

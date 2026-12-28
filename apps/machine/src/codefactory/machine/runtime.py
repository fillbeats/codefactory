"""How this machine runs tasks: its mode, sandboxes, engine and runner settings (D-44)."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path

from codefactory.agent import AgentEngine
from codefactory.contracts.machines import MachineMode
from codefactory.core import ConfigError, Settings
from codefactory.runner import SandboxProvider
from codefactory.runner.composition import build_engine
from codefactory.sandbox import DockerSandboxProvider
from codefactory.sandbox.connection import connect
from codefactory.sandbox.process_provider import AgentUser, ProcessSandboxProvider

ISOLATED_ENV = "CODEFACTORY_ISOLATED"
"""Set to 1 by the Code Factory machine image: this process already runs in a container of its own, so host mode
runs tasks inside that container, not on the user's computer."""


AGENT_SERVER_ENV = "CODEFACTORY_AGENT_SERVER"
"""The agent-server a host-mode machine starts per task. The machine image names its own (the same build as Code
Factory's sandboxes); otherwise the one installed with this command (``python -m openhands.agent_server``)."""


AGENT_USER_ENV = "CODEFACTORY_AGENT_USER"
"""The unprivileged user tasks run as when ``codefactory`` itself runs as root (the machine image: ``openhands``)."""
WORK_DIR_ENV = "CODEFACTORY_WORK_DIR"
"""Where host-mode task folders go when they must be outside ``CODEFACTORY_HOME`` (a root-only folder)."""


def agent_user() -> AgentUser | None:
    """Who host-mode tasks run as: as this process's user normally; as ``CODEFACTORY_AGENT_USER`` when this process is
    root. Never as root: an agent running as root could read the machine's key."""
    name = os.environ.get(AGENT_USER_ENV)
    if os.name != "posix" or os.geteuid() != 0:
        if name:
            raise ConfigError("agent_user_needs_root", f"{AGENT_USER_ENV} works only when codefactory runs as root.")
        return None
    if not name:
        raise ConfigError(
            "agent_as_root",
            f"codefactory runs as root: set {AGENT_USER_ENV} to the unprivileged user that runs tasks, or use Docker "
            "mode. Tasks never run as root.",
        )
    import pwd

    try:
        entry = pwd.getpwnam(name)
    except KeyError:
        raise ConfigError("agent_user_unknown", f"There is no user {name!r} on this machine.") from None
    if entry.pw_uid == 0:
        raise ConfigError("agent_as_root", "Tasks never run as root.")
    return AgentUser(uid=entry.pw_uid, gid=entry.pw_gid, home=entry.pw_dir)


def in_isolated_container() -> bool:
    return os.environ.get(ISOLATED_ENV) == "1"


def docker_available() -> bool:
    try:
        connect().close()
    except Exception:
        return False
    return True


async def pick_mode(requested: MachineMode | None) -> MachineMode:
    """The mode asked for, else Docker when it is reachable, else host (inside the machine image only)."""
    if requested == "docker":
        if not await asyncio.to_thread(docker_available):
            raise ConfigError("docker_unavailable", "Docker is not reachable. Start Docker, or use --mode host.")
        return "docker"
    if requested == "host":
        return "host"
    if in_isolated_container():
        return "host"
    if await asyncio.to_thread(docker_available):
        return "docker"
    raise ConfigError(
        "no_mode",
        "Docker is not running here. Start Docker (each task then runs in a container), or run tasks directly on "
        "this computer with: codefactory up --mode host",
    )


@dataclass(frozen=True, slots=True)
class MachineRuntime:
    mode: MachineMode
    settings: Settings
    sandboxes: SandboxProvider
    engine: AgentEngine


def build_runtime(
    *, mode: MachineMode, sandbox_image: str, runs_dir: Path, sandboxes_dir: Path, native_logins: bool = False
) -> MachineRuntime:
    """The runner's settings for this machine: its own CLI logins only when the user shares them (--share-cli-logins),
    no live links (the user opens their app on the machine), the open network (the machine's own)."""
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue] - pydantic-settings' constructor option
        sandbox_image=sandbox_image,
        artifacts_dir=runs_dir,
        native_logins=native_logins,
        model_proxy=False,
        live_enabled=False,
        sandbox_network="open",
        package_cache=mode == "docker",
        superfill_url=None,
        internal_service_token=None,
    )
    sandboxes: SandboxProvider
    if mode == "docker":
        sandboxes = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    else:
        server = os.environ.get(AGENT_SERVER_ENV)
        work = Path(os.environ[WORK_DIR_ENV]) if os.environ.get(WORK_DIR_ENV) else sandboxes_dir
        sandboxes = ProcessSandboxProvider(work, command=[server] if server else None, run_as=agent_user())
    return MachineRuntime(mode=mode, settings=settings, sandboxes=sandboxes, engine=build_engine(settings))


async def sweep_leftovers(runtime: MachineRuntime, *, owner: str) -> int:
    """Remove what an earlier run of this machine left when it stopped abruptly: its sandbox containers (Docker
    mode) or its task folders (host mode). Returns how many."""
    sandboxes = runtime.sandboxes
    if isinstance(sandboxes, ProcessSandboxProvider):
        return len(await asyncio.to_thread(sandboxes.sweep_stale))
    if isinstance(sandboxes, DockerSandboxProvider):
        removed = 0
        for info in await sandboxes.list(owner=owner):
            await sandboxes.destroy(info.id)
            removed += 1
        return removed
    return 0

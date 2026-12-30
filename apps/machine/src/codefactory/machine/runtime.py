"""How this machine runs tasks: its mode, sandboxes, engine and runner settings (D-44)."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from codefactory.agent import AgentEngine
from codefactory.contracts.machines import MachineMode
from codefactory.core import ConfigError, Settings
from codefactory.machine.executor import TASK_ID, keep_unfinished, remove_run_folder
from codefactory.machine.local_apps import LocalApps
from codefactory.machine.remote import sandbox_side_url
from codefactory.machine.room import Room
from codefactory.runner import SandboxProvider
from codefactory.runner.composition import build_engine
from codefactory.runner.safety import host_port
from codefactory.sandbox import DockerSandboxProvider
from codefactory.sandbox.connection import connect
from codefactory.sandbox.firewall import UNPRIVILEGED, firewall_args, own_addresses
from codefactory.sandbox.process_provider import AgentUser, ProcessSandboxProvider

ISOLATED_ENV = "CODEFACTORY_ISOLATED"
"""Set to 1 by the Code Factory machine image: this process already runs in a container of its own, so host mode
runs tasks inside that container, not on the user's computer."""


AGENT_SERVER_ENV = "CODEFACTORY_AGENT_SERVER"
"""The agent-server a host-mode machine starts per task. The machine image names its own (the same build as Code
Factory's sandboxes); otherwise the one installed with this command (``codefactory.sandbox.host_agent_server``)."""


AGENT_USERS_ENV = "CODEFACTORY_AGENT_USERS"
"""The unprivileged users tasks run as when ``codefactory`` itself runs as root, separated by commas: one per running
task (the machine image: ``cf-agent-1`` to ``cf-agent-8``)."""
WORK_DIR_ENV = "CODEFACTORY_WORK_DIR"
"""Where host-mode task folders go when they must be outside ``CODEFACTORY_HOME`` (a root-only folder)."""


def agent_users() -> tuple[AgentUser, ...]:
    """Who host-mode tasks run as: this process's user normally (none); ``CODEFACTORY_AGENT_USERS`` when this process
    is root. Never root: an agent running as root could read the machine's key."""
    names = [n.strip() for n in os.environ.get(AGENT_USERS_ENV, "").split(",") if n.strip()]
    if os.name != "posix" or os.geteuid() != 0:
        if names:
            raise ConfigError("agent_user_needs_root", f"{AGENT_USERS_ENV} works only when codefactory runs as root.")
        return ()
    if not names:
        raise ConfigError(
            "agent_as_root",
            f"codefactory runs as root: set {AGENT_USERS_ENV} to unprivileged users that run tasks, or use Docker "
            "mode. Tasks never run as root.",
        )
    import pwd

    users: dict[int, AgentUser] = {}
    for name in names:
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            raise ConfigError("agent_user_unknown", f"There is no user {name!r} on this machine.") from None
        if entry.pw_uid == 0:
            raise ConfigError("agent_as_root", "Tasks never run as root.")
        users[entry.pw_uid] = AgentUser(uid=entry.pw_uid, gid=entry.pw_gid, name=name)
    return tuple(users.values())


_private_network_blocked = False


def block_private_network(targets: list[str]) -> None:
    """In the machine image: tasks reach the internet, not the user's computer or its network (D-45). The rules are for
    every user but root, in this container's network; setting them needs ``--cap-add NET_ADMIN``, which this (root)
    process has and no task does. Refuses to go on without. Once per process, before the first task: a reconnect
    never touches them."""
    global _private_network_blocked
    if _private_network_blocked:
        return
    try:
        done = subprocess.run(  # noqa: S603 - fixed script, checked arguments
            ["/bin/sh", *firewall_args(targets, who=UNPRIVILEGED, block=own_addresses())],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        ok, detail = done.returncode == 0, done.stderr.strip().splitlines()[-1:] or [""]
    except (OSError, subprocess.SubprocessError) as error:
        ok, detail = False, [type(error).__name__]
    if not ok:
        raise ConfigError(
            "private_network_open",
            "Tasks could reach this computer and its network, so none were started. Add --cap-add NET_ADMIN to docker "
            "run (codefactory then blocks private addresses for the agent), or pass --allow-private-network to run "
            f"without that protection. ({detail[0][:200]})",
        )
    _private_network_blocked = True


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
    *,
    mode: MachineMode,
    sandbox_image: str,
    runs_dir: Path,
    sandboxes_dir: Path,
    gateway_url: str,
    slots: int = 1,
    native_logins: bool = False,
    allow_private_network: bool = False,
) -> MachineRuntime:
    """The runner's settings for this machine: its own CLI logins only when the user shares them (--share-cli-logins),
    no live links (the user opens their app on this computer: ``LocalApps``), the open network (the machine's own)."""
    target = host_port(sandbox_side_url(gateway_url))
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue] - pydantic-settings' constructor option
        sandbox_image=sandbox_image,
        artifacts_dir=runs_dir,
        native_logins=native_logins,
        model_proxy=False,
        live_enabled=False,
        sandbox_network="open",
        # The sandbox reaches the internet, not this computer or its network (D-45): only the gateway, where the
        # task's model calls go (a public address in production, where this changes nothing).
        sandbox_private_network="open" if allow_private_network else "blocked",
        sandbox_private_allow=[target] if target else [],
        package_cache=mode == "docker",
        superfill_url=None,
        internal_service_token=None,
    )
    sandboxes: SandboxProvider
    if mode == "docker":
        sandboxes = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    else:
        users = agent_users()
        if users and slots > len(users):
            raise ConfigError("too_many_slots", f"--slots {slots}: this image runs at most {len(users)} tasks at once.")
        if users and not allow_private_network:
            block_private_network([target] if target else [])
        server = os.environ.get(AGENT_SERVER_ENV)
        work = Path(os.environ[WORK_DIR_ENV]) if os.environ.get(WORK_DIR_ENV) else sandboxes_dir
        sandboxes = ProcessSandboxProvider(work, command=[server] if server else None, run_as=users)
    return MachineRuntime(mode=mode, settings=settings, sandboxes=sandboxes, engine=build_engine(settings))


def local_apps(
    mode: MachineMode, *, owner: str, say: Callable[[str], None], room: Room, keeps: bool = True
) -> LocalApps | None:
    """What keeps the apps that tasks leave running (``keeps``), and removes sandboxes they leave behind. None in host
    mode: there everything ends with its task."""
    if mode != "docker":
        return None
    limit = Settings(_env_file=None).sandbox_disk_mb * 1024 * 1024  # pyright: ignore[reportCallIssue]
    return LocalApps(DockerSandboxProvider, owner=owner, disk_limit=limit, keeps=keeps, say=say, no_room=room.runs_out)


def disk_folders(home: Path) -> tuple[Path, ...]:
    """Where this command and its host-mode tasks write."""
    work = os.environ.get(WORK_DIR_ENV)
    return (home, Path(work)) if work else (home,)


async def sweep_leftovers(runtime: MachineRuntime, *, owner: str, runs_dir: Path) -> int:
    """Remove what an earlier run of this machine left when it stopped abruptly: what its tasks wrote down (their
    steps, screenshots and logs; the change of a task that will start again stays), its sandbox containers (Docker mode)
    or its task folders (host mode). Returns how many. Only once Code Factory has let this command in, which it does for
    one at a time."""
    removed = await asyncio.to_thread(_tidy_runs, runs_dir)
    sandboxes = runtime.sandboxes
    if isinstance(sandboxes, ProcessSandboxProvider):
        removed += len(await asyncio.to_thread(sandboxes.sweep_stale))
    elif isinstance(sandboxes, DockerSandboxProvider):
        for info in await sandboxes.list(owner=owner):
            await sandboxes.destroy(info.id)
            removed += 1
    return removed


TIDY_S = 30.0


async def tidy_docker(runtime: MachineRuntime) -> None:
    """Whenever this computer connects: old package caches, and helpers of a command that was killed. On Code Factory's
    own computers the reaper does it; here nobody did, and each repository's cache stayed for good."""
    sandboxes = runtime.sandboxes
    if not isinstance(sandboxes, DockerSandboxProvider):
        return
    now = datetime.now(UTC)
    async with asyncio.timeout(TIDY_S):  # a task may be waiting already
        for info in await sandboxes.list():
            if info.owner is None and info.is_expired(now):
                await sandboxes.destroy(info.id)
        await sandboxes.drop_old_caches()


def _runs(runs_dir: Path) -> list[str]:
    return [path.name for path in runs_dir.glob("*") if path.is_dir() and TASK_ID.fullmatch(path.name)]


def _tidy_runs(runs_dir: Path) -> int:
    return sum(not keep_unfinished(runs_dir, task_id) for task_id in _runs(runs_dir))


def remove_runs(runs_dir: Path) -> None:
    """All that tasks wrote down here, the changes that wait for a next start included."""
    for task_id in _runs(runs_dir):
        remove_run_folder(runs_dir, task_id)

"""``ProcessSandboxProvider``: a sandbox that is a folder and an agent-server process on this computer (D-44).

A machine in host mode runs each task this way: no container, the agent's commands run in
``<base>/<process>/<sandbox id>/workspace`` (the repository in ``workspace/project``, the same layout as a container's
``/workspace``). On a bare computer that is as the user, who chose to let the agent work directly on it (``codefactory
up --mode host`` asks first). In the Code Factory machine image ``codefactory`` is root and every running task has an
unprivileged user of its own (``run_as``): its home, temporary files and work are closed to other tasks, root owns the
folders around them (so no task can swap one for a link while root works there), and when the task ends every process
of its user is killed, detached ones included, before the user is given to another task.

What it always keeps: the agent-server listens on 127.0.0.1 only, on a port picked per sandbox, and accepts only the
sandbox's session key (it gets the key's hash, never the key). The process gets a small, fixed environment, not the
machine's: nothing in the user's shell (tokens, cloud keys) is passed on unless named in ``pass_env``. Every task has a
home folder of its own: the agent's shell would otherwise read the user's ``~/.bashrc``, where many people keep their
tokens, and git their ``~/.gitconfig`` (``_own_home`` for programs that look elsewhere). That keeps them out of what the
task runs by itself. It is no wall: on a bare
computer the agent is the user, and can read what they can. ``destroy`` ends what the task started and deletes the
folder.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import fcntl
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from codefactory.contracts import SandboxHandle, SandboxSpec
from codefactory.core import SandboxError, get_logger, redact_text
from codefactory.sandbox.base import DiskUse, SandboxInfo, StoppedBy
from codefactory.sandbox.docker_provider import DEFAULT_ENV, PROBE_TIMEOUT_S, Probe, http_status, session_key_hash

log = get_logger(__name__)

PROVIDER_NAME = "process"
BIND_HOST = "127.0.0.1"
STOP_GRACE_S = 5.0
READY_POLL_S = 0.2
DU_TIMEOUT_S = 60
CLOCK_S = 2.0
"""How far the age of a process may be off: ``ps`` counts whole seconds."""
_AGE = re.compile(r"(?:(?P<days>\d{1,9})-)?(?:(?P<hours>\d{1,9}):)?(?P<minutes>-?\d{1,9}):(?P<seconds>-?\d{1,9})")
APPLICATIONS = ("/Applications/", "/System/Applications/", "/System/Library/CoreServices/", "~/Applications/")
"""Where a Mac's applications are. Xcode's hold the developer tools too (git, python3), which are none."""
_BUNDLE = re.compile(r".{0,1000}?\.app/")
_BY_THE_SYSTEM = re.compile(r"\.(?:appex|xpc)/|/Contents/Library/")
HOLD_TERMINALS = ("screen", "tmux")
"""What a user starts to keep terminals open. A Mac does not show the environment of its own ``screen``."""
BEGAN_NAME = "began"
"""In a process's own folder: when it began, for whoever tidies up after it."""
LOG_TAIL_BYTES = 256 * 1024
MARKER = "CF_SANDBOX_ROOT"
"""In the environment of everything a task starts: its work folder."""

PASS_ENV_DEFAULT: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "TERM",
    "TMPDIR",
    "TZ",
    # Toolchains the user installed for themselves (version managers, SDKs, the Code Factory image's tools).
    "NVM_DIR",
    "NODE_PATH",
    "COREPACK_HOME",
    "PNPM_HOME",
    "JAVA_HOME",
    "ANDROID_HOME",
    "ANDROID_SDK_ROOT",
    "GOPATH",
    "GOROOT",
    "RUSTUP_HOME",
    "PYENV_ROOT",
    "VIRTUAL_ENV",
    "LD_PRELOAD",
    "PLAYWRIGHT_BROWSERS_PATH",
)
"""Variables of the machine's own environment a host sandbox gets. Anything else (API keys, cloud credentials,
GitHub tokens in the user's shell) stays out."""

TOOL_FOLDERS: Mapping[str, tuple[str, ...]] = {
    "NVM_DIR": (".nvm",),
    "RUSTUP_HOME": (".rustup",),
    "PYENV_ROOT": (".pyenv",),
    "RBENV_ROOT": (".rbenv",),
    "ASDF_DATA_DIR": (".asdf",),
    "VOLTA_HOME": (".volta",),
    "PLAYWRIGHT_BROWSERS_PATH": ("Library/Caches/ms-playwright", ".cache/ms-playwright"),
}
"""Where version managers look in the user's home when their variable is not set. A task has another home, and would
not find the tools that its ``PATH`` names: the variable is set for it. Only folders that hold programs, no logins."""

ON_USERS_COMPUTER = "CF_ON_USERS_COMPUTER"
"""Tells our tools that they do not run in a container of their own."""

TOOLS = Path(__file__).parent / "tools"
"""The same files as in ``sandbox-image/`` (``tests/test_process_provider.py`` compares them)."""

GIT_CONFIG = """\
[user]
\tname = Code Factory
\temail = codefactory@localhost
[init]
\tdefaultBranch = main
"""
"""A task's own git settings, as the sandbox image has them."""


def free_port(host: str = BIND_HOST) -> int:
    """A port nothing listens on right now (another process could still take it before the agent-server does; then
    ``wait_ready`` fails and the task reports it)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


@dataclass(frozen=True, slots=True)
class AgentUser:
    """An unprivileged user for one running task, when the machine's own process is root (the machine image)."""

    uid: int
    gid: int
    name: str


def _steady() -> float:
    """Seconds that nobody can set, and that go on while the computer sleeps."""
    name = "CLOCK_BOOTTIME" if hasattr(time, "CLOCK_BOOTTIME") else "CLOCK_MONOTONIC_RAW"
    return time.clock_gettime(getattr(time, name))


@dataclass(frozen=True, slots=True)
class Moment:
    """A time that is still right after somebody has set the clock."""

    wall: float
    steady: float | None = None

    @classmethod
    def now(cls) -> Moment:
        return cls(time.time(), _steady())

    def as_processes_say(self) -> float:
        """This moment on the scale of ``Process.began``. Linux counts from the start of the computer, so what it says
        moves with the clock. A Mac keeps the time that was shown: a process begun after the clock was set back seems
        older than it is, and one from before it does not change."""
        if self.steady is None:
            return self.wall
        moved = (time.time() - self.wall) - (_steady() - self.steady)
        return self.wall + (moved if sys.platform == "linux" else min(0.0, moved))


@dataclass(slots=True)
class _Running:
    handle: SandboxHandle
    folder: Path
    process: asyncio.subprocess.Process
    owner: str
    task_id: str
    log: Path
    user: AgentUser | None = None
    labels: dict[str, str] = field(default_factory=lambda: {})
    began: Moment = field(default_factory=lambda: Moment.now())
    """Before its first process: nothing older is ever ended with it."""


class ProcessSandboxProvider:
    """Sandboxes as agent-server processes in folders under ``base_dir``. Satisfies ``SandboxProvider``."""

    name = PROVIDER_NAME

    def __init__(
        self,
        base_dir: Path,
        *,
        command: Sequence[str] | None = None,
        pass_env: Sequence[str] = PASS_ENV_DEFAULT,
        probe: Probe = http_status,
        environ: Mapping[str, str] | None = None,
        run_as: Sequence[AgentUser] = (),
    ) -> None:
        """``command``: how to start an agent-server (``--host``/``--port`` are added). Default: the one this Python has
        (``host_agent_server``), which the ``codefactory`` package installs. ``run_as``: the users tasks run as, one per
        running task; needs root. None: tasks run as this process's user."""
        self._base = base_dir
        self._command = list(command) if command else [sys.executable, "-m", "codefactory.sandbox.host_agent_server"]
        self._pass_env = tuple(pass_env)
        self._probe = probe
        self._environ = os.environ if environ is None else environ
        self._users = tuple(run_as)
        self._unusable: set[int] = set()  # users whose processes could not all be ended
        self._taken: set[int] = set()  # users of tasks that are starting, running or being cleaned up
        self._preparing = asyncio.Lock()
        self._ending: dict[str, asyncio.Task[None]] = {}
        self._starting = 0  # sandboxes on their way into ``_running``, which already use this provider's folder
        # One folder per process: a process that died (killed, power cut) leaves its tasks' folders behind, and the
        # next one removes them (they can hold a task's staged login or secrets for its checks).
        self._instance = self._base / f"{os.getpid()}-{secrets.token_hex(4)}"
        self._swept = False
        self._lock: int | None = None  # held while this process uses its folder (``hold``)
        self._running: dict[str, _Running] = {}

    # ------------------------------------------------------------------------------------------------ protocol

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        sandbox_id = f"proc-{secrets.token_hex(6)}"
        user = self._take_user()
        self._starting += 1
        try:
            return await self._start(spec, sandbox_id, user, owner=owner, task_id=task_id)
        except BaseException:
            if sandbox_id not in self._running:
                self._give_back(user)
            raise
        finally:
            self._starting -= 1

    async def _start(
        self, spec: SandboxSpec, sandbox_id: str, user: AgentUser | None, *, owner: str, task_id: str
    ) -> SandboxHandle:
        async with self._preparing:
            await asyncio.to_thread(self._prepare)
        if user is not None and not await asyncio.to_thread(end_user, user):
            self._unusable.add(user.uid)
            raise SandboxError(
                "sandbox_create_failed", "An earlier task's processes could not be ended.", retryable=True
            )
        folder = self._instance / sandbox_id
        log_path = self._instance / "logs" / f"{sandbox_id}.log"
        await asyncio.to_thread(self._make_folders, folder, user)
        root = folder / "workspace"
        port = free_port()
        session_key = secrets.token_urlsafe(32)
        env = self._env(spec, folder, session_key, user)
        if user is None and env.get("PATH"):
            await asyncio.to_thread(write_profile, folder / "home", env["PATH"])
        began = Moment.now()
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command,
                "--host",
                BIND_HOST,
                "--port",
                str(port),
                cwd=folder,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=fd,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,  # its own process group: destroy ends everything it started
                **_identity(user),
            )
        except OSError as error:
            shutil.rmtree(folder, ignore_errors=True)
            raise SandboxError("sandbox_create_failed", f"Could not start the agent-server: {error}") from error
        finally:
            os.close(fd)
        now = datetime.now(UTC)
        handle = SandboxHandle(
            id=sandbox_id,
            provider=PROVIDER_NAME,
            url=f"http://{BIND_HOST}:{port}",
            session_key=SecretStr(session_key),
            created_at=now,
            expires_at=now + timedelta(seconds=spec.ttl_seconds),
            root=str(root),
        )
        self._running[sandbox_id] = _Running(
            handle, folder, process, owner, task_id, log_path, user, dict(spec.labels), began
        )
        log.info("sandbox_created", sandbox_id=sandbox_id, provider=PROVIDER_NAME, port=port)
        return handle

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        running = self._running.get(handle.id)
        if running is None:
            raise SandboxError("sandbox_not_found", "The sandbox is gone.")
        deadline = time.monotonic() + timeout_s
        while True:
            if running.process.returncode is not None:
                await self._fail(handle, "The agent-server stopped before it was ready.")
            if await asyncio.to_thread(self._probe, f"{handle.url}/ready") == 200:
                break
            if time.monotonic() > deadline:
                await self._fail(handle, f"The agent-server was not ready after {timeout_s:.0f}s.")
            await asyncio.sleep(READY_POLL_S)
        log.info("sandbox_ready", sandbox_id=handle.id)

    async def destroy(self, sandbox_id: str) -> None:
        """Begun once and never cut off: whoever waits for it may be cancelled (a task that is over its limit is removed
        by the runner's watch, which ends with the run), and half of it would leave files and processes for good."""
        ending = self._ending.get(sandbox_id)
        if ending is None:
            running = self._running.get(sandbox_id)
            if running is None:
                return
            ending = asyncio.create_task(self._end(sandbox_id, running), name=f"codefactory-end-{sandbox_id}")
            self._ending[sandbox_id] = ending
            ending.add_done_callback(lambda _task: self._ending.pop(sandbox_id, None))
        await asyncio.shield(ending)

    async def _end(self, sandbox_id: str, running: _Running) -> None:
        try:
            # Everything at once and without asking: nothing of it is needed any more, and a command that fills the disk
            # would go on while the agent-server takes its time to end.
            if running.user is not None:
                if not await asyncio.to_thread(end_user, running.user):
                    self._unusable.add(running.user.uid)
                await asyncio.to_thread(remove_user_files, running.user)
            else:  # while they still run: what they started is told by whose session it is in
                since = running.began.as_processes_say()
                # The number of a server that has ended may be another program's by now.
                server = running.process.pid if running.process.returncode is None else None
                sessions = await asyncio.to_thread(task_sessions, running.folder, server, since=since)
                await asyncio.to_thread(end_task_processes, running.folder, sessions, since=since)
            await _stop_group(running.process)
            await asyncio.to_thread(_remove_folder, self._instance, running.folder)
            running.log.unlink(missing_ok=True)
        finally:
            self._running.pop(sandbox_id, None)
            self._give_back(running.user)  # last: only now can another task have it
        log.info("sandbox_destroyed", sandbox_id=sandbox_id, provider=PROVIDER_NAME)

    async def list(self, *, owner: str | None = None) -> list[SandboxInfo]:
        return [
            SandboxInfo(
                id=r.handle.id,
                provider=PROVIDER_NAME,
                status="running" if r.process.returncode is None else "exited",
                image="",
                owner=r.owner,
                task_id=r.task_id,
                url=r.handle.url,
                created_at=r.handle.created_at,
                expires_at=r.handle.expires_at,
                labels=r.labels,
            )
            for r in self._running.values()
            if owner is None or r.owner == owner
        ]

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        running = self._running.get(sandbox_id)
        if running is None:
            return ""
        try:
            text = await asyncio.to_thread(read_tail, running.log)
        except OSError:
            return ""
        return redact_text("\n".join(text.splitlines()[-tail:]))

    async def live_url(self, sandbox_id: str) -> str | None:
        """None: a machine's app is not shared through Code Factory's live links (the user opens it on the machine)."""
        return None

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None:
        """What is in the task's folder. Only when the caches are asked for too, which are in it (its home): counting
        the files of a big project takes seconds. None in between."""
        running = self._running.get(sandbox_id)
        if running is None or not with_cache:
            return None
        written = await asyncio.to_thread(folder_bytes, running.folder)
        return None if written is None else DiskUse(written)

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None:
        """Never a limit: a task directly on the machine has none of its own."""
        running = self._running.get(sandbox_id)
        if running is None:
            return "gone"
        return None if running.process.returncode is None else "other"

    async def drop_cache(self, volume: str) -> bool:
        """False: there are no cache volumes here."""
        return False

    async def drop_old_caches(self) -> builtins.list[str]:
        return []

    async def close(self) -> None:
        """Destroy every sandbox this provider still has (the machine is shutting down), and its own folder."""
        for sandbox_id in list(self._running):
            await self.destroy(sandbox_id)
        async with self._preparing:
            if self._swept and not self._running and not self._starting:
                await asyncio.to_thread(_remove_folder, self._base, self._instance)
                self._swept = False  # another sandbox makes it again
                if self._lock is not None:
                    os.close(self._lock)
                    self._lock = None

    # ------------------------------------------------------------------------------------------------ helpers

    def _take_user(self) -> AgentUser | None:
        """A user no other task has, taken at once: two tasks starting together never get the same one."""
        if not self._users:
            return None
        for user in self._users:
            if user.uid not in self._taken and user.uid not in self._unusable:
                self._taken.add(user.uid)
                return user
        raise SandboxError("sandbox_create_failed", "No free user to run another task as.", retryable=True)

    def _give_back(self, user: AgentUser | None) -> None:
        if user is not None:
            self._taken.discard(user.uid)

    def _prepare(self) -> None:
        """Create this process's folder, after removing what processes that are gone left behind."""
        if self._swept:
            return
        # With users of their own, tasks must pass through the folders around theirs, and only root may change them.
        mode = 0o711 if self._users else 0o700
        self._base.mkdir(parents=True, exist_ok=True, mode=mode)
        os.chmod(self._base, mode)
        self.sweep_stale()
        self._instance.mkdir(mode=mode)
        os.chmod(self._instance, mode)  # whatever the umask
        self._lock = hold(self._instance)
        began = Moment.now()
        (self._instance / BEGAN_NAME).write_text(f"{began.wall} {began.steady}")
        (self._instance / "logs").mkdir(mode=0o700)
        self._swept = True

    def _make_folders(self, folder: Path, user: AgentUser | None) -> None:
        """The task's folders. Its user owns what is inside (``workspace``, ``home``, ``tmp``), never the folder that
        holds them, and none of its processes runs yet: nobody can put a link where root is about to write."""
        folder.mkdir(mode=0o700)
        for name in ("workspace", "workspace/project", "home", "tmp"):
            (folder / name).mkdir(mode=0o700)
        if user is None:
            (folder / "home" / ".gitconfig").write_text(GIT_CONFIG)
            add_tools(folder / "tools", self._environ)
            return
        corepack = self._environ.get("COREPACK_HOME")
        if corepack:
            link_tools(Path(corepack), folder / "home" / ".corepack")
        for path in sorted((folder / "home").rglob("*"), reverse=True):
            os.chown(path, user.uid, user.gid, follow_symlinks=False)
        for name in ("workspace/project", "workspace", "home", "tmp"):
            os.chown(folder / name, user.uid, user.gid, follow_symlinks=False)
        os.chmod(folder, 0o711)  # noqa: S103 - passable, not readable: its user goes through it to its own

    def sweep_stale(self) -> list[str]:
        """End and remove what processes that are no longer running left (and an older layout). Returns their names."""
        removed: list[str] = []
        for user in self._users:
            if user.uid not in self._taken:
                end_user(user)
                remove_user_files(user)
        if not self._base.is_dir():
            return removed
        for child in self._base.iterdir():
            if child == self._instance or child.is_symlink() or not child.is_dir():
                continue
            match = _INSTANCE.fullmatch(child.name)
            stale = child.name.startswith("proc-") or (match is not None and not in_use(child, int(match["pid"])))
            if stale:
                if not self._users:
                    # An agent-server, or a dev server it started, that outlived its machine: with everything in the
                    # sessions of those that can still be told, while they can.
                    since = _began(child).as_processes_say()
                    end_task_processes(child, task_sessions(child, since=since), since=since)
                _remove_folder(self._base, child)
                removed.append(child.name)
        if removed:
            log.info("sandbox_folders_swept", count=len(removed))
        return removed

    def _env(self, spec: SandboxSpec, folder: Path, session_key: str, user: AgentUser | None) -> dict[str, str]:
        env = {name: self._environ[name] for name in self._pass_env if self._environ.get(name)}
        home = folder / "home"
        if user is None:
            for name, places in TOOL_FOLDERS.items():
                found = next((p for p in places if (Path(env.get("HOME", "/")) / p).is_dir()), None)
                if found is not None and name not in env:
                    env[name] = str(Path(env["HOME"]) / found)
            env["HOME"] = str(home)
            env |= _own_home(home)
            if (folder / "tools").is_dir():
                env["PATH"] = f"{folder / 'tools'}{os.pathsep}{env.get('PATH') or os.defpath}"
        else:
            env |= {
                "HOME": str(home),
                "USER": user.name,
                "LOGNAME": user.name,
                "TMPDIR": str(folder / "tmp"),
            }
            if "COREPACK_HOME" in env:
                env["COREPACK_HOME"] = str(home / ".corepack")
        env |= DEFAULT_ENV
        env |= {k: v for k, v in spec.env.items() if not k.startswith(("SESSION_API_KEY", "OH_SESSION_API_KEY"))}
        workspace = folder / "workspace"
        env |= {
            "OH_SESSION_API_KEY_HASHES_0": session_key_hash(session_key),
            "OH_CONVERSATION_WORKTREE_ROOT": str(workspace / ".worktrees"),
            "OPENHANDS_SUPPRESS_BANNER": "1",
            "PYTHONUNBUFFERED": "1",
            MARKER: str(workspace),
            # cf-preview and cf-live (the Code Factory image's tools) keep their files under this task's root.
            "CF_PREVIEWS_DIR": str(workspace / ".cf-previews"),
            "CF_LIVE_DIR": str(workspace / ".cf-live"),
        }
        if user is None:
            # Dev servers open their page in the user's browser, and what is on a port here may be the user's own.
            env |= {"BROWSER": "none", ON_USERS_COMPUTER: "1"}
        return env

    async def _fail(self, handle: SandboxHandle, reason: str) -> None:
        tail = await self.logs(handle.id, tail=30)
        await self.destroy(handle.id)
        detail = f" Last output:\n{tail}" if tail.strip() else ""
        raise SandboxError("sandbox_not_ready", f"{reason}{detail}")


def _own_home(home: Path) -> dict[str, str]:
    """For programs that ask the system where the user's home is, and not ``HOME``: Java's build tools would read the
    passwords in ``~/.m2/settings.xml`` and ``~/.gradle/gradle.properties``, and git over ssh would log in with the
    user's own keys."""
    env = {
        "GRADLE_USER_HOME": str(home / ".gradle"),
        "MAVEN_USER_HOME": str(home / ".m2"),
        "GIT_SSH_COMMAND": "ssh -F /dev/null -o IdentityFile=none -o IdentityAgent=none"
        f" -o UserKnownHostsFile={shlex.quote(str(home / '.ssh' / 'known_hosts'))}",
    }
    if not re.search(r"\s", str(home)):  # Maven splits it at spaces, whatever the quotes
        env["MAVEN_OPTS"] = f"-Duser.home={home}"
    return env


async def _stop_group(process: asyncio.subprocess.Process) -> None:
    """SIGTERM the process group, then SIGKILL whatever is left after ``STOP_GRACE_S``."""
    if process.returncode is not None:
        # Its children may outlive the server, and keep its number from being given to another. When a process has that
        # number, none of them is left, and the group is a stranger's.
        if process.pid not in await asyncio.to_thread(processes):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=STOP_GRACE_S)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=STOP_GRACE_S)


def _identity(user: AgentUser | None) -> dict[str, Any]:
    return {} if user is None else {"user": user.uid, "group": user.gid, "extra_groups": []}


def read_tail(path: Path) -> str:
    """The end of a log file, never more: a regular file only, no link, no pipe that would block."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            return ""
        f.seek(max(0, info.st_size - LOG_TAIL_BYTES))
        return f.read(LOG_TAIL_BYTES).decode("utf-8", "replace")


def folder_bytes(folder: Path) -> int | None:
    """What the files in a folder take on the disk; None when it cannot be told in time. ``du`` says a number also
    when it could not read everything (a file that has just gone)."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed command, our own folder
            ["/usr/bin/du", "-skx", str(folder)],
            capture_output=True,
            text=True,
            timeout=DU_TIMEOUT_S,
            check=False,
        )
        return int(done.stdout.split("\t", 1)[0]) * 1024
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def add_tools(folder: Path, environ: Mapping[str, str]) -> None:
    """Commands for a task on a computer that has not our image: cf-attack (D-48), which needs nothing but Node, so that
    a server built here is attacked before it is done, as one built in a container is. And on a Mac an ``open`` that
    gives an application the user's surroundings, not the task's: its home is gone when the task is over."""
    path = environ.get("PATH")
    commands: dict[str, str] = {}
    if shutil.which("cf-attack", path=path) is None and shutil.which("node", path=path) is not None:
        commands["cf-attack"] = f'exec node {shlex.quote(str(TOOLS / "cf-attack.mjs"))} "$@"'
    if sys.platform == "darwin":
        theirs = {
            name: environ[name] for name in ("HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG") if environ.get(name)
        }
        theirs["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"  # what the Finder gives them
        settings = " ".join(f"{name}={shlex.quote(value)}" for name, value in theirs.items())
        commands["open"] = f'exec /usr/bin/env -i {settings} /usr/bin/open "$@"'
    if commands:
        folder.mkdir(mode=0o700)
    for name, does in commands.items():
        (folder / name).write_text(f"#!/bin/sh\n{does}\n")
        (folder / name).chmod(0o700)


def write_profile(home: Path, path: str) -> None:
    """A login shell (``bash -lc``) begins with the system's own ``PATH``: a Mac puts ``/usr/bin`` first again, Debian
    replaces all of it. The task's tools and the user's version managers would be lost, and ``open`` be the system's."""
    (home / ".profile").write_text(f"export PATH={shlex.quote(path)}\n")
    for name in (".bash_profile", ".zprofile"):
        (home / name).write_text('. "$HOME/.profile"\n')


def link_tools(source: Path, target: Path) -> None:
    """The package managers the image has (corepack's ``v1/<name>/<version>``), linked into a task's own folder: the
    task can add the version its project asks for, and never change the shared ones."""
    target.mkdir(mode=0o700)
    for item in source.glob("*.json"):
        shutil.copyfile(item, target / item.name)
    for version in source.glob("v1/*/*"):
        link = target / version.relative_to(source)
        link.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        link.symlink_to(version)


def end_user(user: AgentUser) -> bool:
    """Kill every process of ``user``, whatever session or group it moved to. True when none is left. Only as root and
    for a user made for tasks: as somebody who also works here, it would end everything they have open."""
    if os.geteuid() != 0 or user.uid in (0, os.getuid()):
        log.error("agent_user_not_ended", user=user.name)
        return False
    for _ in range(20):
        # As the user, "kill everything I may signal": the kernel does it in one go, so a process that keeps forking
        # does not get away.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["/bin/sh", "-c", "kill -9 -1"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, check=False, cwd="/", env={}, **_identity(user),
            )  # fmt: skip
        if not user_processes(user.uid):
            return True
        time.sleep(0.1)
    log.error("agent_processes_left", user=user.name, count=len(user_processes(user.uid)))
    return False


def user_processes(uid: int, proc: Path = Path("/proc")) -> list[int]:
    """The live processes of ``uid`` (zombies are gone in all but name)."""
    found: list[int] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            status = (entry / "status").read_text()
        except OSError:
            continue
        lines = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
        if str(uid) in lines.get("Uid", "").split() and not lines.get("State", "").strip().startswith("Z"):
            found.append(int(entry.name))
    return found


def remove_user_files(user: AgentUser) -> None:
    """What a task left in the folders everyone may write to. Its processes are gone by now."""
    folders = [d for d in ("/tmp", "/var/tmp", "/dev/shm", "/run/lock") if os.path.isdir(d)]  # noqa: S108
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(  # noqa: S603
            ["/usr/bin/find", *folders, "-xdev", "-mindepth", "1", "-user", str(user.uid), "-delete"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=60, check=False, cwd="/",
        )  # fmt: skip


@dataclass(frozen=True, slots=True)
class Process:
    parent: int
    session: int
    began: float
    """When, in seconds since 1970."""
    program: str = ""
    """On a Mac: where its file is."""


def processes(proc: Path = Path("/proc")) -> dict[int, Process]:
    """Every live process: its parent, its session (a terminal, or what a program started for itself) and its age."""
    found: dict[int, tuple[int, str, float, str]] = {}
    now = time.time()
    if (proc / "self" / "stat").exists():
        up, tick = float((proc / "uptime").read_text().split()[0]), os.sysconf("SC_CLK_TCK")
        for entry in proc.iterdir():
            if entry.name.isdigit():
                with contextlib.suppress(OSError, ValueError, IndexError):
                    # "<pid> (<name>) <state> <parent> …": the name may hold spaces and brackets itself
                    words = (entry / "stat").read_text(errors="replace").rpartition(")")[2].split()
                    found[int(entry.name)] = (int(words[1]), words[0], now - up + int(words[19]) / tick, "")
    else:
        for line in _listed(["/bin/ps", "-axo", "pid=,ppid=,stat=,etime=,comm="]):
            words = os.fsdecode(line).split(None, 4)
            with contextlib.suppress(ValueError, IndexError):
                program = words[4].strip() if len(words) > 4 else ""
                found[int(words[0])] = (int(words[1]), words[2], now - elapsed(words[3]), program)
    table: dict[int, Process] = {}
    for pid, (parent, state, began, program) in found.items():
        if not state.startswith("Z"):
            with contextlib.suppress(OSError):
                table[pid] = Process(parent, os.getsid(pid), began, program)
    return table


def elapsed(text: str) -> int:
    """``ps``' ``[[days-]hours:]minutes:seconds``. Below zero (``-66:-35``) when the clock was set back since."""
    age = _AGE.fullmatch(text)
    if age is None:
        raise ValueError(f"not an age: {text[:40]!r}")
    days, hours, minutes, seconds = (int(part or 0) for part in age.group("days", "hours", "minutes", "seconds"))
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _listed(command: Sequence[str]) -> list[bytes]:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return subprocess.run(command, capture_output=True, timeout=20, check=False).stdout.splitlines()  # noqa: S603
    return []


def marked(folder: Path) -> set[int]:
    """The processes that were started with this task folder in their environment (``MARKER``), or one inside it. Not
    all of them on macOS: it hides the environment of the programs that come with it (``/bin/sh``, ``/bin/sleep``)."""
    needle = f"{MARKER}={str(folder).rstrip('/')}/".encode()
    proc = Path("/proc")
    if not (proc / "self" / "environ").exists():
        return {
            int(ln.split(None, 1)[0]) for ln in _listed(["/bin/ps", "-axEww", "-o", "pid=,command="]) if needle in ln
        }
    pids: set[int] = set()
    for entry in proc.iterdir():
        if entry.name.isdigit():
            with contextlib.suppress(OSError):
                if needle in (entry / "environ").read_bytes():
                    pids.add(int(entry.name))
    return pids


def started_elsewhere(folder: Path) -> set[int]:
    """The processes that show their environment, and it is not that of this task: the user's own, wherever they work.
    One without even a ``PATH`` or ``HOME`` shows nothing."""
    needle = f"{MARKER}={str(folder).rstrip('/')}/".encode()
    known = re.compile(rb"(?:^|[ \0])(?:PATH|HOME)=")
    proc = Path("/proc")
    if (proc / "self" / "environ").exists():
        shown: dict[int, bytes] = {}
        for entry in proc.iterdir():
            if entry.name.isdigit():
                with contextlib.suppress(OSError):
                    shown[int(entry.name)] = (entry / "environ").read_bytes()
    else:
        plain, whole = (
            {int(ln.split(None, 1)[0]): ln for ln in _listed(["/bin/ps", options, "-o", "pid=,command="])}
            for options in ("-axww", "-axEww")
        )
        shown = {pid: ln[len(plain[pid]) :] for pid, ln in whole.items() if pid in plain and ln.startswith(plain[pid])}
    return {pid for pid, env in shown.items() if known.search(env) and needle not in env}


def working_in(folder: Path) -> set[int]:
    """The user's processes whose current folder is ``folder`` or inside it."""
    place = os.path.realpath(folder)
    found: dict[int, str] = {}
    proc = Path("/proc")
    if (proc / "self" / "cwd").exists():
        for entry in proc.iterdir():
            if entry.name.isdigit():
                with contextlib.suppress(OSError):
                    found[int(entry.name)] = os.readlink(entry / "cwd").removesuffix(" (deleted)")
    else:
        pid = 0
        for line in _listed(["/usr/sbin/lsof", "-w", "-n", "-P", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpn"]):
            if line.startswith(b"p"):
                pid = int(line[1:])
            elif line.startswith(b"n"):
                found[pid] = os.fsdecode(line[1:])
    return {pid for pid, cwd in found.items() if cwd == place or cwd.startswith(place + "/")}


def _with_children(roots: set[int], table: Mapping[int, Process]) -> set[int]:
    found = set(roots)
    while more := {pid for pid, p in table.items() if p.parent in found} - found:
        found |= more
    return found


def of_the_task(
    table: Mapping[int, Process], *, since: float, marked: set[int], sessions: set[int], left: set[int]
) -> set[int]:
    """Which processes are a task's own, on a computer where the user's programs run too. ``marked``: they have the
    task's environment. ``sessions``: those the task made. ``left``: they work in its folder.

    None of these is enough. A Mac gives an application that is opened (``open -a …``, a link, a dev server that shows
    its page) the environment of whoever opens it, and runs all the user's applications in one session, 1. So never a
    process of that session, nor what belongs to one (``_of_applications``), nor one that was there before the task
    (``since``), nor this process and those it was started by."""
    spared = _of_applications(table, sessions) | _ourselves(table)
    roots = marked | left | {pid for pid, p in table.items() if p.session in sessions - {0, 1}}
    return {
        pid
        for pid in _with_children(roots, table) - spared
        if pid > 1 and pid in table and table[pid].session > 1 and table[pid].began >= since - CLOCK_S
    }


def _of_applications(table: Mapping[int, Process], sessions: set[int]) -> set[int]:
    """What the user's applications run: everything below one that is not below this process too (an editor's helpers, a
    shell in a terminal, whoever has opened that), what is in a session with it (put in the background there), and an
    application's helper that has left it, unless it is in one of the task's ``sessions``. Only by where it comes from:
    ``ps`` does not show the environment of the applications that come with macOS. A program out of an application that
    is not open (Postgres.app's ``postgres``) is no helper of it."""
    us = os.getpid()
    opened = {_bundle(p.program) for p in table.values() if p.session <= 1 or _is_itself(p.program)} - {""}
    found: set[int] = set()
    for pid in table:
        way: list[int] = []
        at = pid
        while at > 1 and at != us and at in table and at not in way:
            way.append(at)
            one = table[at]
            left_it = one.parent <= 1 and one.session not in sessions and _is_helper(one.program, opened)
            if at in found or one.session <= 1 or left_it:
                found.update(way)
                break
            at = one.parent
    theirs = {table[pid].session for pid in found} - {0, 1}
    return found | {pid for pid, p in table.items() if p.session in theirs}


def _bundle(program: str) -> str:
    """The application whose file this is: ``/Applications/Postgres.app/``."""
    if not program.startswith(tuple(map(os.path.expanduser, APPLICATIONS))) or "/Contents/Developer/" in program:
        return ""
    bundle = _BUNDLE.match(program)
    return bundle[0] if bundle else program


def _is_helper(program: str, opened: set[str]) -> bool:
    """Of an application that is open, or one that the system starts for it (an extension, a service)."""
    bundle = _bundle(program)
    return bundle in opened or (
        bool(bundle) and (program.startswith("/System/") or _BY_THE_SYSTEM.search(program) is not None)
    )


def _is_itself(program: str) -> bool:
    """The application, not one of the programs it brings along."""
    bundle = _bundle(program)
    return bool(bundle) and program.startswith(f"{bundle}Contents/MacOS/")


def task_sessions(folder: Path, server: int | None = None, *, since: float) -> set[int]:
    """The sessions of everything the task runs now (the agent-server, each terminal of its agent). A program that is
    left behind keeps its session when the shell that started it is gone."""
    table = processes()
    roots = marked(folder) | ({server} if server is not None else set())
    task = of_the_task(table, since=since, marked=roots, sessions=set(), left=set())
    return {table[pid].session for pid in task} - {os.getsid(0), 0, 1}


def end_task_processes(folder: Path, sessions: set[int] | None = None, *, since: float) -> int:
    """On a bare computer tasks run as the user. Ends what a task left running since it began (``of_the_task``), told
    by its environment, by the ``sessions`` it had, or by where it works: in the task's folder, with nobody left who
    started it (a terminal the user opened there has a parent, and stays), and nothing that says it is the user's: an
    environment that is not the task's, or that it keeps terminals open. Returns how many."""
    ended: set[int] = set()
    for turn in range(5):  # one that is just being started is seen the next time
        table = processes()

        def own(left: set[int], table: dict[int, Process] = table) -> set[int]:
            return of_the_task(table, since=since, marked=marked(folder), sessions=sessions or set(), left=left)

        found = own(set())
        if turn or not found:  # it takes longer to find these
            alone = {pid for pid in working_in(folder) if pid in table and table[pid].parent <= 1}
            alone = {pid for pid in alone if Path(table[pid].program).name.lower() not in HOLD_TERMINALS}
            found = own(alone - started_elsewhere(folder) if alone else alone)
        if not found:
            break
        for pid in found:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
                ended.add(pid)
        time.sleep(0.05)
    return len(ended)


def _ourselves(table: Mapping[int, Process]) -> set[int]:
    """This process and those it was started by: never ended, wherever they were started."""
    found: set[int] = set()
    pid = os.getpid()
    while pid > 0 and pid not in found:
        found.add(pid)
        pid = table[pid].parent if pid in table else 0
    return found


_INSTANCE = re.compile(r"(?P<pid>[0-9]{1,10})-[0-9a-f]{8}")


def _began(instance: Path) -> Moment:
    """When the process that had this folder began; without its note, when the folder was made as far as can be told."""
    try:
        wall, *steady = (float(part) for part in (instance / BEGAN_NAME).read_text()[:80].split())
        return Moment(wall, *steady[:1])
    except (OSError, ValueError):
        info = instance.stat()
        return Moment(min(info.st_ctime, info.st_mtime, getattr(info, "st_birthtime", info.st_ctime)))


HELD_NAME = "in-use"


def hold(instance: Path) -> int | None:
    """Lock this process's folder. The system lets go of it when the process ends, however it ends. None where it
    cannot be locked (a network drive): then the process's number has to do."""
    new = instance / f"{HELD_NAME}.new"  # nobody sees the file before it is locked
    fd = os.open(new, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        new.rename(instance / HELD_NAME)
    except OSError:
        os.close(fd)
        new.unlink(missing_ok=True)
        return None
    return fd


def in_use(instance: Path, pid: int) -> bool:
    """Whether the process that made this folder still runs. Its number alone does not say: a container that was
    killed starts again with the same few numbers, and its folder stayed for as long as another program had that one."""
    if pid == os.getpid():
        return False
    try:
        fd = os.open(instance / HELD_NAME, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return _alive(pid)
    except OSError:
        return True  # it cannot be told: left alone
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # someone else's process: alive
    return True


def _remove_folder(base: Path, folder: Path) -> None:
    """Delete a sandbox folder, only ever one directly under ``base`` (never follow a link out of it)."""
    resolved_base = base.resolve()
    if folder.is_symlink() or folder.resolve().parent != resolved_base:
        log.error("sandbox_folder_not_removed", folder=str(folder))
        return
    shutil.rmtree(folder, ignore_errors=True)


__all__ = ["PROBE_TIMEOUT_S", "PROVIDER_NAME", "AgentUser", "ProcessSandboxProvider", "free_port"]

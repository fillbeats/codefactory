"""``ProcessSandboxProvider``: a sandbox that is a folder and an agent-server process on this computer (D-44).

A machine in host mode runs each task this way: no container, the agent's commands run as the machine's own user in
``<base>/<sandbox id>/workspace`` (the repository in ``workspace/project``, the same layout as a container's
``/workspace``). Inside the Code Factory machine image the container itself is the isolation; on a bare computer the
user chose to let the agent work directly on it (``codefactory up --mode host`` asks first).

What it still keeps: the agent-server listens on 127.0.0.1 only, on a port picked per sandbox, and accepts only the
sandbox's session key (it gets the key's hash, never the key). The process gets a small, fixed environment, not the
machine's: nothing in the user's shell (tokens, cloud keys) is passed on unless named in ``pass_env``. Every
sandbox is a process group of its own; ``destroy`` ends the whole group and deletes the folder.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import shutil
import signal
import socket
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
from codefactory.sandbox.base import SandboxInfo
from codefactory.sandbox.docker_provider import DEFAULT_ENV, PROBE_TIMEOUT_S, Probe, http_status, session_key_hash

log = get_logger(__name__)

PROVIDER_NAME = "process"
BIND_HOST = "127.0.0.1"
STOP_GRACE_S = 5.0
READY_POLL_S = 0.2
LOG_NAME = "agent-server.log"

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
    "CARGO_HOME",
    "RUSTUP_HOME",
    "PYENV_ROOT",
    "VIRTUAL_ENV",
    "LD_PRELOAD",
    "PLAYWRIGHT_BROWSERS_PATH",
    "CODEX_HOME",
)
"""Variables of the machine's own environment a host sandbox gets. Anything else (API keys, cloud credentials,
GitHub tokens in the user's shell) stays out."""


def free_port(host: str = BIND_HOST) -> int:
    """A port nothing listens on right now (another process could still take it before the agent-server does; then
    ``wait_ready`` fails and the task reports it)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


@dataclass(frozen=True, slots=True)
class AgentUser:
    """The unprivileged user host-mode sandboxes run as, when the machine's own process is privileged (the Code
    Factory machine image runs ``codefactory`` as root so that the agent, as this user, can read neither the
    machine's key nor that process's memory or environment)."""

    uid: int
    gid: int
    home: str


@dataclass(slots=True)
class _Running:
    handle: SandboxHandle
    folder: Path
    process: asyncio.subprocess.Process
    owner: str
    task_id: str
    labels: dict[str, str] = field(default_factory=lambda: {})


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
        run_as: AgentUser | None = None,
    ) -> None:
        """``command``: how to start an agent-server (``--host``/``--port`` are added). Default: this Python's
        ``-m openhands.agent_server``, which the ``codefactory`` package installs."""
        self._base = base_dir
        self._command = list(command) if command else [sys.executable, "-m", "openhands.agent_server"]
        self._pass_env = tuple(pass_env)
        self._probe = probe
        self._environ = os.environ if environ is None else environ
        self._run_as = run_as
        # One folder per process: a process that died (killed, power cut) leaves its tasks' folders behind, and the
        # next one removes them (they can hold a task's staged login or secrets for its checks).
        self._instance = self._base / f"{os.getpid()}-{secrets.token_hex(4)}"
        self._swept = False
        self._running: dict[str, _Running] = {}

    # ------------------------------------------------------------------------------------------------ protocol

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        sandbox_id = f"proc-{secrets.token_hex(6)}"
        self._prepare()
        folder = self._instance / sandbox_id
        root = folder / "workspace"
        (root / "project").mkdir(parents=True, mode=0o700)
        os.chmod(folder, 0o700)
        if self._run_as is not None:
            for path in (folder, root, root / "project"):
                os.chown(path, self._run_as.uid, self._run_as.gid)
        port = free_port()
        session_key = secrets.token_urlsafe(32)
        env = self._env(spec, folder, session_key)
        log_file = (folder / LOG_NAME).open("ab")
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
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,  # its own process group: destroy ends everything it started
                **self._identity(),
            )
        except OSError as error:
            shutil.rmtree(folder, ignore_errors=True)
            raise SandboxError("sandbox_create_failed", f"Could not start the agent-server: {error}") from error
        finally:
            log_file.close()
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
        self._running[sandbox_id] = _Running(handle, folder, process, owner, task_id, dict(spec.labels))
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
        running = self._running.pop(sandbox_id, None)
        if running is None:
            return
        await _stop_group(running.process)
        await asyncio.to_thread(_remove_folder, self._instance, running.folder)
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
        path = running.folder / LOG_NAME
        try:
            lines = (await asyncio.to_thread(path.read_text, "utf-8", "replace")).splitlines()
        except OSError:
            return ""
        return redact_text("\n".join(lines[-tail:]))

    async def live_url(self, sandbox_id: str) -> str | None:
        """None: a machine's app is not shared through Code Factory's live links (the user opens it on the machine)."""
        return None

    async def close(self) -> None:
        """Destroy every sandbox this provider still has (the machine is shutting down)."""
        for sandbox_id in list(self._running):
            await self.destroy(sandbox_id)

    # ------------------------------------------------------------------------------------------------ helpers

    def _prepare(self) -> None:
        """Create this process's folder, after removing what processes that are gone left behind."""
        if self._swept:
            return
        self._base.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.sweep_stale()
        self._instance.mkdir(mode=0o700)
        if self._run_as is not None:
            os.chown(self._instance, self._run_as.uid, self._run_as.gid)
        self._swept = True

    def sweep_stale(self) -> list[str]:
        """Remove the folders of processes that are no longer running (and of an older layout). Returns their names."""
        removed: list[str] = []
        if not self._base.is_dir():
            return removed
        for child in self._base.iterdir():
            if child == self._instance or child.is_symlink() or not child.is_dir():
                continue
            match = _INSTANCE.fullmatch(child.name)
            stale = child.name.startswith("proc-") or (
                match is not None and (int(match["pid"]) == os.getpid() or not _alive(int(match["pid"])))
            )
            if stale:
                _remove_folder(self._base, child)
                removed.append(child.name)
        if removed:
            log.info("sandbox_folders_swept", count=len(removed))
        return removed

    def _identity(self) -> dict[str, Any]:
        if self._run_as is None:
            return {}
        return {"user": self._run_as.uid, "group": self._run_as.gid, "extra_groups": []}

    def _env(self, spec: SandboxSpec, folder: Path, session_key: str) -> dict[str, str]:
        env = {name: self._environ[name] for name in self._pass_env if self._environ.get(name)}
        if self._run_as is not None:
            env |= {"HOME": self._run_as.home, "USER": "agent", "LOGNAME": "agent"}
        env |= DEFAULT_ENV
        env |= {k: v for k, v in spec.env.items() if not k.startswith(("SESSION_API_KEY", "OH_SESSION_API_KEY"))}
        env |= {
            "OH_SESSION_API_KEY_HASHES_0": session_key_hash(session_key),
            "OH_CONVERSATION_WORKTREE_ROOT": str(folder / "worktrees"),
            "OPENHANDS_SUPPRESS_BANNER": "1",
            "PYTHONUNBUFFERED": "1",
            "CF_SANDBOX_ROOT": str(folder / "workspace"),
            # cf-preview and cf-live (the Code Factory image's tools) keep their files under this task's root.
            "CF_PREVIEWS_DIR": str(folder / "workspace" / ".cf-previews"),
            "CF_LIVE_DIR": str(folder / "workspace" / ".cf-live"),
        }
        return env

    async def _fail(self, handle: SandboxHandle, reason: str) -> None:
        tail = await self.logs(handle.id, tail=30)
        await self.destroy(handle.id)
        detail = f" Last output:\n{tail}" if tail.strip() else ""
        raise SandboxError("sandbox_not_ready", f"{reason}{detail}")


async def _stop_group(process: asyncio.subprocess.Process) -> None:
    """SIGTERM the process group, then SIGKILL whatever is left after ``STOP_GRACE_S``."""
    if process.returncode is not None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)  # children may outlive the server
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=STOP_GRACE_S)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=STOP_GRACE_S)


_INSTANCE = re.compile(r"(?P<pid>[0-9]{1,10})-[0-9a-f]{8}")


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

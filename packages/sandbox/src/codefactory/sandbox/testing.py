"""Test helpers for other packages. Not for production code.

- ``FakeSandboxProvider``: an in-memory ``SandboxProvider`` for unit tests (no Docker).
- ``AgentServerFiles``: file and command access to a *real* sandbox over the agent-server's HTTP API, for docker
  tests that must not depend on ``codefactory.agent``. It has the same shape as ``codefactory.repo.SandboxFiles``.
"""

from __future__ import annotations

import asyncio
import builtins
import itertools
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from pydantic import SecretStr

from codefactory.contracts import SandboxHandle, SandboxSpec
from codefactory.core import Clock, CodeFactoryError, SandboxError, SystemClock
from codefactory.sandbox.base import (
    LABEL_CREATED_AT,
    LABEL_EXPIRES_AT,
    LABEL_MANAGED,
    LABEL_OWNER,
    LABEL_TASK_ID,
    DiskUse,
    SandboxInfo,
    StoppedBy,
)

# ----------------------------------------------------------------------------------------------------------------------
# FakeSandboxProvider
# ----------------------------------------------------------------------------------------------------------------------


@dataclass
class FakeSandboxProvider:
    """An in-memory ``SandboxProvider``. Records every call so tests can assert on clean-up.

    Set ``fail_create`` or ``fail_ready`` to an error to make that step raise it. A failing ``wait_ready`` destroys
    the sandbox first, as the Docker driver does.
    """

    clock: Clock = field(default_factory=SystemClock)
    fail_create: CodeFactoryError | None = None
    fail_ready: CodeFactoryError | None = None
    ready_delay_s: float = 0.0
    log_text: str = "fake agent-server log\n"
    disk: dict[str, DiskUse] = field(default_factory=dict[str, DiskUse])
    """What ``disk_used`` answers, by sandbox id."""
    stopped: dict[str, StoppedBy] = field(default_factory=dict[str, StoppedBy])
    """What ``stopped_by`` answers, by sandbox id."""
    dropped_caches: list[str] = field(default_factory=list[str])
    version: str = "fake-docker"
    images: dict[str, dict[str, str]] = field(default_factory=dict)
    name: str = "fake"

    specs: dict[str, SandboxSpec] = field(default_factory=dict, init=False)
    sandboxes: dict[str, SandboxInfo] = field(default_factory=dict, init=False)
    created: list[str] = field(default_factory=list, init=False)
    destroyed: list[str] = field(default_factory=list, init=False)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1), init=False, repr=False)

    @property
    def active(self) -> list[str]:
        """Ids of sandboxes that exist now."""
        return list(self.sandboxes)

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        if self.fail_create is not None:
            raise self.fail_create
        number = next(self._ids)
        sandbox_id = f"fake-{number}"
        now = self.clock.now()
        expires = now + timedelta(seconds=spec.ttl_seconds)
        url = f"http://127.0.0.1:{50000 + number}"
        labels = {
            **spec.labels,
            LABEL_MANAGED: "true",
            LABEL_OWNER: owner,
            LABEL_TASK_ID: task_id,
            LABEL_CREATED_AT: now.isoformat(),
            LABEL_EXPIRES_AT: expires.isoformat(),
        }
        self.specs[sandbox_id] = spec
        self.sandboxes[sandbox_id] = SandboxInfo(
            id=sandbox_id,
            provider=self.name,
            status="running",
            image=spec.image,
            owner=owner,
            task_id=task_id,
            url=url,
            created_at=now,
            expires_at=expires,
            labels=labels,
        )
        self.created.append(sandbox_id)
        return SandboxHandle(
            id=sandbox_id,
            provider=self.name,
            url=url,
            session_key=SecretStr(f"fake-session-key-{number}"),
            created_at=now,
            expires_at=expires,
        )

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        if handle.id not in self.sandboxes:
            raise SandboxError("sandbox_not_ready", "The sandbox stopped before the agent-server was ready.")
        if self.ready_delay_s:
            await asyncio.sleep(self.ready_delay_s)
        if self.fail_ready is not None:
            await self.destroy(handle.id)
            raise self.fail_ready

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)
        self.sandboxes.pop(sandbox_id, None)

    async def list(self, *, owner: str | None = None) -> list[SandboxInfo]:
        return [info for info in self.sandboxes.values() if owner is None or info.owner == owner]

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        if sandbox_id not in self.sandboxes:
            raise SandboxError("sandbox_not_found", "That sandbox does not exist (any more).")
        return "\n".join(self.log_text.splitlines()[-tail:]) + "\n"

    async def live_url(self, sandbox_id: str) -> str | None:
        return f"http://127.0.0.1:59{len(sandbox_id) % 100:03d}" if sandbox_id in self.sandboxes else None

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None:
        return self.disk.get(sandbox_id) if sandbox_id in self.sandboxes else None

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None:
        if sandbox_id not in self.sandboxes:
            return "gone"
        return self.stopped.get(sandbox_id)

    async def drop_cache(self, volume: str) -> bool:
        self.dropped_caches.append(volume)
        return True

    async def drop_old_caches(self) -> builtins.list[str]:
        return []

    async def docker_version(self) -> str:
        return self.version

    async def image_labels(self, image: str) -> dict[str, str] | None:
        return self.images.get(image)


# ----------------------------------------------------------------------------------------------------------------------
# AgentServerFiles
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CommandOutput:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


class AgentServerFiles:
    """Upload files and run commands in a sandbox through the agent-server's REST API (for docker tests)."""

    def __init__(self, handle: SandboxHandle, *, workdir: str = "/workspace/project") -> None:
        self._url = handle.url.rstrip("/")
        self._key: SecretStr = handle.session_key
        self._workdir = workdir

    @property
    def workdir(self) -> str:
        return self._workdir

    def _request(self, path: str, *, body: bytes, content_type: str, timeout_s: float) -> bytes:
        request = urllib.request.Request(  # noqa: S310 - the sandbox's own http://127.0.0.1 URL
            f"{self._url}{path}",
            data=body,
            method="POST",
            headers={"Content-Type": content_type, "X-Session-API-Key": self._key.get_secret_value()},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310 - see above
                return bytes(response.read())
        except urllib.error.HTTPError as error:
            raise SandboxError("agent_server_error", f"The agent-server answered {error.code} to {path}.") from None

    async def upload(self, source: Path | bytes, destination: str) -> None:
        data = source if isinstance(source, bytes) else await asyncio.to_thread(source.read_bytes)
        boundary = uuid.uuid4().hex
        body = b"".join(
            [
                f"--{boundary}\r\n".encode(),
                b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
                b"Content-Type: application/octet-stream\r\n\r\n",
                data,
                f"\r\n--{boundary}--\r\n".encode(),
            ]
        )
        query = urllib.parse.urlencode({"path": destination})
        await asyncio.to_thread(
            self._request,
            f"/api/file/upload?{query}",
            body=body,
            content_type=f"multipart/form-data; boundary={boundary}",
            timeout_s=120,
        )

    async def execute(self, command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandOutput:
        payload = json.dumps({"command": command, "cwd": cwd or self._workdir, "timeout": int(timeout_s)}).encode()
        raw = await asyncio.to_thread(
            self._request,
            "/api/bash/execute_bash_command",
            body=payload,
            content_type="application/json",
            timeout_s=timeout_s + 30,
        )
        result = json.loads(raw)
        exit_code = result.get("exit_code")
        return CommandOutput(
            exit_code=exit_code if isinstance(exit_code, int) and exit_code >= 0 else None,
            stdout=str(result.get("stdout") or ""),
            stderr=str(result.get("stderr") or ""),
            timed_out=not isinstance(exit_code, int) or exit_code < 0,
        )

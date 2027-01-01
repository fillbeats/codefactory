"""What a task run on the machine gets from Code Factory, through the gateway connection (D-44).

Each is bound to one task: the gateway answers only for the task it sent this machine, and decides itself what to
give (a read-only GitHub token for that task's repository, a model token for that task's profile and budget).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlunsplit

from pydantic import SecretStr

from codefactory.contracts import AgentProfile, ModelRef, TaskEvent
from codefactory.contracts.machines import ARTIFACT_CHUNK_BYTES, Events
from codefactory.core import ConfigError, RepoError, get_logger, split_url, storable_text
from codefactory.core.text import parse_time
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
from codefactory.repo import GitToken
from codefactory.runner import ArtifactStore, ProfileStore

log = get_logger(__name__)

LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
SAVED_WORK_MAX_BYTES = 8 * 1024 * 1024
"""An earlier attempt's saved work: the runner saves at most 5 MB of a change."""


class RemoteBroker:
    """A ``GitTokenProvider`` for one task: the gateway asks Superfill's broker for it."""

    def __init__(self, connection: GatewayConnection, task_id: str) -> None:
        self._connection = connection
        self._task_id = task_id

    async def repo_token(
        self, *, user_id: str, connection_id: str, repository: str, access: Literal["pull", "push"]
    ) -> GitToken:
        try:
            data = await self._connection.call("github_token", {"task_id": self._task_id})
        except CallFailed as error:
            raise RepoError(error.code if error.code.isidentifier() else "broker_rejected", error.message) from None
        except ConnectError as error:
            raise RepoError("broker_unavailable", error.message, retryable=True) from None
        try:
            return GitToken(token=SecretStr(str(data["token"])), expires_at=parse_time(str(data["expires_at"])))
        except (KeyError, ValueError):
            raise RepoError("broker_unavailable", "Code Factory sent an unexpected answer.", retryable=True) from None


@dataclass(frozen=True, slots=True)
class _Endpoint:
    base_url: str
    api_key: SecretStr


class RemoteModelAccess:
    """A ``ModelAccess`` for one task: a per-task token for Code Factory's model proxy, behind the gateway."""

    def __init__(self, connection: GatewayConnection, task_id: str, *, docker_sandbox: bool, hint: str = "") -> None:
        self._connection = connection
        self._task_id = task_id
        self._docker = docker_sandbox
        self._hint = hint

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> _Endpoint:
        if task_id != self._task_id:
            raise ConfigError("wrong_task", "This model access belongs to another task.")
        try:
            data = await self._connection.call("model_grant", {"task_id": task_id})
        except (CallFailed, ConnectError) as error:
            raise ConfigError(
                "model_unavailable", f"Code Factory's model is not available: {error}{self._hint}"
            ) from None
        try:
            base_url, api_key = str(data["base_url"]), SecretStr(str(data["api_key"]))
        except KeyError:
            base_url, api_key = "", SecretStr("")
        if not split_url(base_url).hostname:
            raise ConfigError("model_unavailable", "Code Factory gave no usable address for the model.")
        return _Endpoint(base_url=sandbox_side_url(base_url) if self._docker else base_url, api_key=api_key)

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        try:
            await self._connection.call("model_revoke", {"task_id": task_id}, wait_s=15)
        except (CallFailed, ConnectError) as error:
            log.info("model_revoke_not_sent", reason=str(error))  # the gateway revokes it when the task ends


def sandbox_side_url(url: str) -> str:
    """A gateway on this computer, as a Docker sandbox on this computer reaches it (``host.docker.internal``)."""
    parts = split_url(url)
    if (parts.hostname or "") not in LOOPBACK:
        return url
    netloc = "host.docker.internal" + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


class GatewaySink:
    """An ``EventSink`` that sends each event to Code Factory, which stores it for the user to follow."""

    def __init__(self, connection: GatewayConnection, run_id: str) -> None:
        self._connection = connection
        self._run_id = run_id

    async def emit(self, event: TaskEvent) -> None:
        """Every event is sent, one that cannot be written as JSON without what is in it: Code Factory takes them only
        without gaps in their numbers, and would end the connection, with every task on it."""
        message = Events(task_id=event.task_id, run_id=self._run_id, events=[event])
        try:
            message.model_dump_json()
        except ValueError:
            shown = event.model_copy(
                update={"summary": storable_text(event.summary)[:1000], "data": {"truncated": True}}
            )
            message = Events(task_id=event.task_id, run_id=self._run_id, events=[shown])
        await self._connection.send(message)

    async def raw(self, task_id: str, record: dict[str, Any]) -> None:
        return None  # raw agent records stay on this machine (runs/<task>/raw-events.jsonl)

    async def close(self) -> None:
        return None


class FixedProfiles(ProfileStore):
    """The one profile the gateway sent with the task, whatever name the runner asks for."""

    def __init__(self, profile: AgentProfile) -> None:
        self._profile = profile

    def names(self) -> list[str]:
        return [self._profile.name]

    def get(self, name: str) -> AgentProfile:
        return self._profile

    def list(self) -> list[AgentProfile]:
        return [self._profile]

    def all(self) -> list[AgentProfile]:
        return [self._profile]


class RemoteReadArtifacts:
    """This machine's artifact store, except that an earlier attempt's saved work (resume) is read from Code Factory:
    that attempt may have run anywhere."""

    def __init__(self, local: ArtifactStore, connection: GatewayConnection, task_id: str) -> None:
        self._local = local
        self._connection = connection
        self._task_id = task_id

    def location(self, task_id: str) -> str:
        return self._local.location(task_id)

    async def write_text(self, task_id: str, name: str, text: str) -> None:
        await self._local.write_text(task_id, name, text)

    async def write_json(self, task_id: str, name: str, value: dict[str, Any]) -> None:
        await self._local.write_json(task_id, name, value)

    async def append_jsonl(self, task_id: str, name: str, record: dict[str, Any]) -> None:
        await self._local.append_jsonl(task_id, name, record)

    async def write_bytes(self, task_id: str, name: str, data: bytes) -> None:
        await self._local.write_bytes(task_id, name, data)

    async def read_bytes(self, task_id: str, name: str) -> bytes:
        if task_id == self._task_id:
            return await self._local.read_bytes(task_id, name)
        chunks: list[bytes] = []
        offset = 0
        while True:
            try:
                data = await self._connection.call("artifact_get", {"task_id": task_id, "name": name, "offset": offset})
            except CallFailed as error:
                raise FileNotFoundError(f"{task_id}/{name}: {error.message}") from None
            chunk = base64.b64decode(str(data["data"]))
            chunks.append(chunk)
            offset += len(chunk)
            if offset > SAVED_WORK_MAX_BYTES:
                raise FileNotFoundError(f"{task_id}/{name}: larger than any that is saved")
            if data.get("eof") or not chunk:
                return b"".join(chunks)

    async def delete(self, task_id: str, name: str) -> None:
        await self._local.delete(task_id, name)


async def upload(connection: GatewayConnection, task_id: str, name: str, data: bytes) -> None:
    """Send one artifact in chunks; the gateway keeps it only once the last chunk arrived."""
    offset = 0
    while True:
        chunk = data[offset : offset + ARTIFACT_CHUNK_BYTES]
        final = offset + len(chunk) >= len(data)
        await connection.call(
            "artifact_put",
            {
                "task_id": task_id,
                "name": name,
                "offset": offset,
                "data": base64.b64encode(chunk).decode(),
                "final": final,
            },
        )
        offset += len(chunk)
        if final:
            return

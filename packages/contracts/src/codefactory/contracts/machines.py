"""Machines: the user's own computers (or containers) that run their Code Factory tasks (1.10.0, D-44).

A machine is registered by ``codefactory login`` on it: an OAuth device-style flow in Superfill, which then calls
Code Factory's ``register_machine`` tool with the machine's Ed25519 public key. The private key never leaves the
machine; nothing secret is ever issued for it. The machine then connects to Code Factory's machine gateway over a
WebSocket and proves it holds the key by signing a one-time challenge (``auth_message``).

This module holds the machine record and every message of the WebSocket protocol, so the gateway (``codefactory.
worker.machines``) and the ``codefactory`` command (``codefactory.machine``) cannot drift. It imports nothing except
Pydantic, the standard library and the other contracts.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from codefactory.contracts.models import AgentProfile, ErrorInfo, RunResult, TaskEvent, TaskSpec

PROTOCOL_VERSION = 1
"""The WebSocket protocol's version. A machine announces it in ``auth``; the gateway refuses others."""

AUTH_CONTEXT = "codefactory-machine-auth/1"
"""Domain separation for the challenge signature: a signature made for anything else never verifies here."""

CONNECT_PATH = "/v1/machines/connect"
"""The gateway's WebSocket path."""

MAX_MESSAGE_BYTES = 2 * 1024 * 1024
"""Largest WebSocket message either side accepts. Artifacts travel in chunks well below it."""

ARTIFACT_CHUNK_BYTES = 512 * 1024
"""Raw bytes per ``artifact_put`` / ``artifact_get`` chunk (base64 makes the message about a third larger)."""

MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
"""Largest single artifact a machine may upload (the delivery bundle is the big one)."""

MAX_EVENTS_PER_MESSAGE = 200

MACHINE_NAME_MAX = 64
PLATFORM_MAX = 64
MAX_SLOTS = 8

PUBLIC_KEY_PATTERN = r"^[A-Za-z0-9_-]{43}$"
"""An Ed25519 public key: its 32 raw bytes in base64url without padding."""

MACHINE_ID_PATTERN = r"^[A-Za-z0-9-]{1,64}$"
MACHINE_OWNER_PREFIX = "machine-"
"""How the owner label of a machine's sandboxes begins, on whatever computer they run (``sandbox_owner``)."""
TASK_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9-]{0,99}$"
"""A task id as it travels between gateway and machine: it names folders on the machine, so nothing path-like."""
GIT_URL_PATTERN = r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._/-]*)?$"  # no user, no query
RUN_ID_PATTERN = r"^[0-9a-f]{16}$"
"""One start of a task. A task can start again on the same connection while its earlier run is still stopping: what
the earlier one still reports must not count for the new one."""
ARTIFACT_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9][A-Za-z0-9._-]{0,99}){0,2}$"
"""An artifact path a machine may name: up to three plain segments (``previews/home.png``). ``..`` is refused by
``artifact_name`` (the regex engine has no look-ahead)."""


def artifact_name(value: str) -> str:
    """Check an artifact path beyond its pattern: no ``..`` anywhere."""
    if ".." in value:
        raise ValueError("artifact names cannot contain '..'")
    return value


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

MachineMode = Literal["docker", "host"]
"""docker: each task in a sandbox container on the machine. host: each task in a work folder, run directly by the
machine's own user (inside the Code Factory machine image that is the container itself)."""


def public_key_bytes(public_key: str) -> bytes:
    """The raw 32 bytes of a base64url public key. Raises ``ValueError`` when it is not one."""
    if not re.fullmatch(PUBLIC_KEY_PATTERN, public_key):
        raise ValueError("public_key must be 43 base64url characters")
    try:
        raw = base64.urlsafe_b64decode(public_key + "=")
    except (binascii.Error, ValueError) as error:
        raise ValueError("public_key is not base64url") from error
    if len(raw) != 32:
        raise ValueError("public_key must decode to 32 bytes")
    return raw


def fingerprint(public_key: str) -> str:
    """``SHA256:<base64, no padding>`` of the raw key, as OpenSSH shows keys. Superfill and the command line show the
    same string, so the user can compare what they approve with what their terminal printed."""
    digest = hashlib.sha256(public_key_bytes(public_key)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def clean_label(value: str) -> str:
    """A machine name or platform as stored: control characters removed, spaces trimmed."""
    return _CONTROL.sub("", value).strip()


def sandbox_owner(machine_id: str) -> str:
    """The owner label of this machine's sandboxes. By id: two logins on one computer often have the same name (the
    host's), and must not remove each other's running tasks. A Code Factory worker on the same computer knows by it
    that the sandbox is not its own."""
    return f"{MACHINE_OWNER_PREFIX}{machine_id}"


def auth_message(*, server_url: str, machine_id: str, nonce: str) -> bytes:
    """What a machine signs to connect. Binding the gateway's public URL stops a malicious server from relaying a
    real gateway's challenge; binding the machine id stops a signature from being used for another machine."""
    return f"{AUTH_CONTEXT}\n{server_url}\n{machine_id}\n{nonce}".encode()


# ---------------------------------------------------------------------------------------------------------------
# The machine record
# ---------------------------------------------------------------------------------------------------------------


class Machine(BaseModel):
    """One registered machine, as the store keeps it."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str = Field(pattern=MACHINE_ID_PATTERN)
    owner: str = Field(min_length=1, max_length=100, description="Superfill user id.")
    name: str = Field(min_length=1, max_length=MACHINE_NAME_MAX)
    platform: str = Field(max_length=PLATFORM_MAX)
    public_key: str = Field(pattern=PUBLIC_KEY_PATTERN)
    fingerprint: str
    created_at: AwareDatetime
    last_seen_at: AwareDatetime | None = None
    revoked_at: AwareDatetime | None = None
    mode: MachineMode | None = Field(default=None, description="How it last said it runs tasks.")
    version: str | None = Field(default=None, max_length=40, description="Its codefactory version, last connect.")
    slots: int | None = Field(default=None, ge=1, le=MAX_SLOTS, description="Tasks at once, last connect.")

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None


# ---------------------------------------------------------------------------------------------------------------
# WebSocket messages
# ---------------------------------------------------------------------------------------------------------------


class _Msg(BaseModel):
    """Unknown fields are refused, so the gateway takes nothing it does not know from a machine. A machine reads the
    gateway's messages with ``extra="ignore"``: a newer server may add optional fields. A field an older machine must
    not ignore needs a new ``PROTOCOL_VERSION``."""

    model_config = ConfigDict(frozen=True, extra="forbid")


# Gateway → machine ------------------------------------------------------------------------------------------------


class Challenge(_Msg):
    type: Literal["challenge"] = "challenge"
    nonce: str = Field(min_length=32, max_length=100)
    server_url: str = Field(max_length=300, description="The gateway's public URL, which the signature binds.")
    protocol: int = PROTOCOL_VERSION


class Welcome(_Msg):
    type: Literal["welcome"] = "welcome"
    machine_id: str
    name: str
    heartbeat_s: float = Field(gt=0)
    server_version: str = Field(max_length=40)
    sandbox_image: str = Field(max_length=300, description="The image docker-mode machines create sandboxes from.")
    git_url: str = Field(
        default="https://github.com",
        max_length=300,
        pattern=GIT_URL_PATTERN,
        description="Where repositories are cloned from: the machine sends its repository tokens to this host only.",
    )


class RunJob(_Msg):
    """Run one task. Everything the machine needs comes with it: it never reads profiles or secrets of its own. The
    user's workspace secrets are not among it: checks get those only where the network is an allow-list."""

    type: Literal["run"] = "run"
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    run_id: str = Field(pattern=RUN_ID_PATTERN)
    first_seq: int = Field(ge=1, description="Number the task's next event must carry.")
    spec: TaskSpec
    profile: AgentProfile = Field(description="The task's agent profile, as the server resolved it.")
    keep_app_s: int = Field(
        default=0,
        ge=0,
        le=86_400,
        description="How long to keep a web app the agent left running, for a browser on the machine (1.11.0). 0: not.",
    )

    @model_validator(mode="after")
    def _only_what_a_machine_runs(self) -> RunJob:
        """A machine runs GitHub tasks only, cloned there with a token for that repository. A local path or a hidden
        checks folder would name files on the user's computer for the agent to read and send back."""
        if self.spec.id != self.task_id:
            raise ValueError("the spec belongs to another task")
        if self.spec.repo.kind != "github":
            raise ValueError("a machine runs GitHub repositories only")
        if self.spec.hidden_checks_dir is not None:
            raise ValueError("hidden checks are not sent to machines")
        return self


class CancelJob(_Msg):
    type: Literal["cancel"] = "cancel"
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    run_id: str = Field(pattern=RUN_ID_PATTERN)


class Reply(_Msg):
    type: Literal["reply"] = "reply"
    id: int
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error: ErrorInfo | None = None


class Bye(_Msg):
    """Sent right before the gateway closes the connection on purpose."""

    type: Literal["bye"] = "bye"
    code: Literal[
        "revoked",
        "replaced",
        "shutdown",
        "protocol_error",
        "auth_failed",
        "too_many_connections",
        "already_connected",
    ]
    message: str = Field(max_length=300)


class Ping(_Msg):
    """Is the machine still there? Asked when the same machine connects again; it answers with ``Pong``."""

    type: Literal["ping"] = "ping"


ServerMessage = Annotated[Challenge | Welcome | RunJob | CancelJob | Reply | Ping | Bye, Field(discriminator="type")]


# Machine → gateway ------------------------------------------------------------------------------------------------


class Auth(_Msg):
    type: Literal["auth"] = "auth"
    machine_id: str = Field(pattern=MACHINE_ID_PATTERN)
    signature: str = Field(min_length=80, max_length=100, description="base64url Ed25519 signature of auth_message.")
    protocol: int = PROTOCOL_VERSION
    role: Literal["runner", "client"] = Field(
        description="runner: takes tasks (codefactory up / run). client: commands only (tasks, logs, approve)."
    )
    version: str = Field(max_length=40)
    platform: str = Field(max_length=PLATFORM_MAX)
    mode: MachineMode | None = None
    slots: int | None = Field(default=None, ge=1, le=MAX_SLOTS)
    only_task: str | None = Field(
        default=None,
        pattern=TASK_ID_PATTERN,
        description="runner: take only this task (codefactory run --id), then stop.",
    )

    @field_validator("platform")
    @classmethod
    def _clean(cls, value: str) -> str:
        return clean_label(value)


class Events(_Msg):
    type: Literal["events"] = "events"
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    run_id: str = Field(pattern=RUN_ID_PATTERN)
    events: list[TaskEvent] = Field(max_length=MAX_EVENTS_PER_MESSAGE)


class Finished(_Msg):
    type: Literal["finished"] = "finished"
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    run_id: str = Field(pattern=RUN_ID_PATTERN)
    result: RunResult


class Call(_Msg):
    """A request the gateway answers with a ``Reply`` of the same id."""

    type: Literal["call"] = "call"
    id: int = Field(ge=0)
    method: Literal[
        "github_token",
        "model_grant",
        "model_revoke",
        "artifact_put",
        "artifact_get",
        "whoami",
        "tasks_list",
        "task_get",
        "task_approve",
        "task_cancel",
        "task_take",
        "apps_running",
        "revoke_self",
    ]
    params: dict[str, Any] = Field(default_factory=dict)


class Pong(_Msg):
    type: Literal["pong"] = "pong"


MachineMessage = Annotated[Auth | Events | Finished | Call | Pong, Field(discriminator="type")]


# Call parameters --------------------------------------------------------------------------------------------------


class TaskParams(_Msg):
    task_id: str = Field(pattern=TASK_ID_PATTERN)


class TaskApprove(TaskParams):
    keys_shown: bool = Field(
        default=False,
        description="The user has seen where the change seems to hold a key or a password (1.12.0). Without it such a "
        "change is not approved: pushed, it is no secret any more.",
    )


class ArtifactPut(_Msg):
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    name: Annotated[str, AfterValidator(artifact_name)] = Field(pattern=ARTIFACT_NAME_PATTERN)
    offset: int = Field(ge=0, le=MAX_ARTIFACT_BYTES)
    data: str = Field(max_length=(ARTIFACT_CHUNK_BYTES * 4) // 3 + 8, description="base64 of this chunk.")
    final: bool = False


class ArtifactGet(_Msg):
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    name: Annotated[str, AfterValidator(artifact_name)] = Field(pattern=ARTIFACT_NAME_PATTERN)
    offset: int = Field(default=0, ge=0, le=MAX_ARTIFACT_BYTES)


class TasksList(_Msg):
    limit: int = Field(default=10, ge=1, le=50)
    repository: str | None = Field(default=None, max_length=200)


class TaskGet(_Msg):
    task_id: str = Field(pattern=TASK_ID_PATTERN)
    after_seq: int = Field(default=0, ge=0, le=2_147_483_647)


class AppsRunning(_Msg):
    """The tasks whose web apps this machine still runs (1.11.0, D-59). The links of its other tasks open nothing."""

    task_ids: list[Annotated[str, Field(pattern=TASK_ID_PATTERN)]] = Field(max_length=50)

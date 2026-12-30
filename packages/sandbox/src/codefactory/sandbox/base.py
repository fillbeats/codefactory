"""The ``SandboxProvider`` protocol and the records every driver shares (brief §4.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from codefactory.contracts import SandboxHandle, SandboxSpec

# Labels on every Code Factory sandbox. ``list``, ``destroy`` and the reaper find sandboxes by these, never by name.
LABEL_MANAGED = "codefactory.managed"
LABEL_OWNER = "codefactory.owner"
LABEL_TASK_ID = "codefactory.task_id"
LABEL_CREATED_AT = "codefactory.created_at"
LABEL_EXPIRES_AT = "codefactory.expires_at"
RESERVED_LABELS = frozenset({LABEL_MANAGED, LABEL_OWNER, LABEL_TASK_ID, LABEL_CREATED_AT, LABEL_EXPIRES_AT})


@dataclass(frozen=True, slots=True)
class SandboxInfo:
    """One Code Factory sandbox as a provider sees it, for listing and clean-up. Holds no secrets."""

    id: str
    provider: str
    status: str
    """Provider-specific state, e.g. Docker's ``running``, ``exited``, ``created``."""
    image: str
    owner: str | None
    task_id: str | None
    url: str | None
    """Base URL of the agent-server when it is reachable, else None."""
    created_at: datetime | None
    expires_at: datetime | None
    labels: dict[str, str]

    def is_expired(self, now: datetime) -> bool:
        """True when the sandbox has an expiry time and it has passed."""
        return self.expires_at is not None and self.expires_at <= now


@dataclass(frozen=True, slots=True)
class DiskUse:
    """Bytes a sandbox has on the host's disk (D-46)."""

    written: int
    """In its own files."""
    cache: int | None = None
    """In its package cache, which outlives it. None when not measured: it takes longer."""

    @property
    def total(self) -> int:
        return self.written + (self.cache or 0)


StoppedBy = Literal["disk", "memory", "other", "gone"]
"""What ended a sandbox that Code Factory did not end (D-49): its disk limit, its memory limit, or something else (the
server it ran on, a person, a command in it that ended its agent-server). ``gone``: this provider does not have it, or
no longer; another worker's host may."""


class SandboxProvider(Protocol):
    """Creates, checks, lists and destroys sandboxes. Every method is async (D-7)."""

    name: str

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        """Start a sandbox. It may not be ready yet: call ``wait_ready``."""
        ...

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        """Return when the agent-server answers. On timeout, destroy the sandbox and raise ``SandboxError``."""
        ...

    async def destroy(self, sandbox_id: str) -> None:
        """Remove the sandbox. Idempotent: a missing sandbox is not an error."""
        ...

    async def list(self, *, owner: str | None = None) -> list[SandboxInfo]:
        """Code Factory sandboxes, optionally only one owner's."""
        ...

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        """The last ``tail`` lines of the sandbox's output, redacted."""
        ...

    async def live_url(self, sandbox_id: str) -> str | None:
        """Where this host reaches the sandbox's live port (``LIVE_PORT``, served by ``cf-live``), e.g.
        ``http://127.0.0.1:55012``; None when the provider cannot reach it (1.9.0)."""
        ...

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None:
        """What the sandbox has written to disk (D-46). None when it is gone, or when something else keeps it to its
        limit (Kubernetes), or when it is not measured this time (a task running directly on the user's machine)."""
        ...

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None:
        """What ended the sandbox, or None while it runs (D-49)."""
        ...

    async def drop_cache(self, volume: str) -> bool:
        """Remove a package cache (``SandboxSpec.cache_volume``); the next sandbox gets a new one. False when it is
        in use or there is none."""
        ...

    async def drop_old_caches(self) -> list[str]:
        """Remove package caches made too long ago (the reaper calls it now and then). Returns what it removed."""
        ...

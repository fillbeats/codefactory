"""What the worker needs from the rest of Code Factory. Real implementations are wired in ``composition.py``."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol

from codefactory.contracts import DeliveryResult, RunResult, TaskEventKind, TaskRecord, TaskSpec
from codefactory.runner import EventSink


class TaskRun(Protocol):
    """One configured ``TaskRunner`` (its sinks are fixed at construction)."""

    async def run(
        self, spec: TaskSpec, *, cancel: asyncio.Event, first_seq: int, check_env: Mapping[str, str]
    ) -> RunResult: ...


class TaskNotStarted(Exception):
    """The runner could not take the task just now, and nothing of it ran (a machine still busy stopping another):
    it goes back to the queue for ``retry_in_s``, and the start does not count."""

    def __init__(self, reason: str, *, retry_in_s: float) -> None:
        super().__init__(reason)
        self.retry_in_s = retry_in_s


RunnerFactory = Callable[[Sequence[EventSink]], TaskRun]
"""Builds a runner that reports to the given sinks (one per job: the sinks carry the task's store writer)."""

Emit = Callable[[TaskEventKind, str, Mapping[str, Any]], Awaitable[None]]
"""Writes one event for the task being worked on."""


class Deliverer(Protocol):
    """Pushes an approved change and, for ``pull_request`` delivery, opens the pull request (D-15).

    Raises ``CodeFactoryError``; ``retryable`` ones (GitHub or the broker briefly unavailable) are retried."""

    async def deliver(self, record: TaskRecord, *, emit: Emit) -> DeliveryResult: ...

    async def discard(self, record: TaskRecord) -> None:
        """Drop what is kept for a delivery that will never happen (the bundle artifact)."""
        ...


class SandboxInfoLike(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def task_id(self) -> str | None: ...

    @property
    def owner(self) -> str | None: ...

    def is_expired(self, now: datetime) -> bool: ...


class DiskUseLike(Protocol):
    @property
    def total(self) -> int: ...


class SandboxSweeper(Protocol):
    """The part of ``codefactory.sandbox.SandboxProvider`` the reaper uses."""

    async def list(self, *, owner: str | None = None) -> Sequence[SandboxInfoLike]: ...

    async def destroy(self, sandbox_id: str) -> None: ...

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUseLike | None: ...

    async def stopped_by(self, sandbox_id: str) -> str | None: ...

    async def drop_old_caches(self) -> Sequence[str]: ...

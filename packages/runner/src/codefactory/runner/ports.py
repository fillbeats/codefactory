"""What the runner needs from the sandbox and repo packages (brief §4.2, §4.3).

The repo side is WS-2's ``codefactory.repo`` protocol, used as is: the runner hands ``RepoSource.materialize`` its
``AgentWorkspace``, which is structurally a ``SandboxFiles``.

The sandbox side is a narrower view of ``codefactory.sandbox.SandboxProvider``: only the calls the runner makes (it
never lists sandboxes). ``DockerSandboxProvider`` and ``codefactory.sandbox.testing.FakeSandboxProvider`` satisfy
it without inheriting anything; ``tests/test_ports_conformance.py`` checks that.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from pydantic import SecretStr

from codefactory.agent import ModelEndpoint
from codefactory.contracts import ModelRef, RepoSourceSpec, SandboxHandle, SandboxSpec
from codefactory.repo import RepoBaseline, RepoSource
from codefactory.sandbox.base import DiskUse, StoppedBy

__all__ = ["ModelAccess", "ModelEndpoint", "RepoBaseline", "RepoSource", "RepoSourceFactory", "SandboxProvider"]


class SandboxProvider(Protocol):
    name: str

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle: ...

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None: ...

    async def destroy(self, sandbox_id: str) -> None:
        """Idempotent; a missing sandbox is not an error."""
        ...

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str: ...

    async def live_url(self, sandbox_id: str) -> str | None: ...

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None: ...

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None: ...

    async def drop_cache(self, volume: str) -> bool: ...


RepoSourceFactory = Callable[[RepoSourceSpec], RepoSource]


class ModelAccess(Protocol):
    """Per-task model credentials (step 5, D-16): the sandbox gets a token for the model proxy, never the real key.

    ``codefactory.modelproxy.ModelProxy`` satisfies it. The runner grants right before opening the agent and always
    revokes in its clean-up, whatever happened.
    """

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> ModelEndpoint:
        """A token that may call only ``model.model`` for this task, up to ``budget_usd`` (None: no ceiling)."""
        ...

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        """End the task's token (only that token when ``api_key`` is given). Idempotent."""
        ...

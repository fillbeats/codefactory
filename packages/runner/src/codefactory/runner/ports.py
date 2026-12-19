"""What the runner needs from the sandbox and repo packages (brief §4.2, §4.3).

The repo side is WS-2's ``codefactory.repo`` protocol, used as is: the runner hands ``RepoSource.materialize`` its
``AgentWorkspace``, which is structurally a ``SandboxFiles``.

The sandbox side is a narrower view of ``codefactory.sandbox.SandboxProvider``: only the four calls the runner makes
(it never lists sandboxes). ``DockerSandboxProvider`` and ``codefactory.sandbox.testing.FakeSandboxProvider`` satisfy
it without inheriting anything; ``tests/test_ports_conformance.py`` checks that.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from codefactory.contracts import RepoSourceSpec, SandboxHandle, SandboxSpec
from codefactory.repo import RepoBaseline, RepoSource

__all__ = ["RepoBaseline", "RepoSource", "RepoSourceFactory", "SandboxProvider"]


class SandboxProvider(Protocol):
    name: str

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle: ...

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None: ...

    async def destroy(self, sandbox_id: str) -> None:
        """Idempotent; a missing sandbox is not an error."""
        ...

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str: ...


RepoSourceFactory = Callable[[RepoSourceSpec], RepoSource]

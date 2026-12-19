"""What the runner needs from the sandbox and repo packages (brief §4.2, §4.3).

WS-2 owns ``codefactory.sandbox.SandboxProvider`` and ``codefactory.repo.RepoSource``. Until their M3b/M4 land, the
runner states the shapes it relies on here, as structural protocols. WS-2's classes satisfy them without inheriting
anything; ``tests/test_ports_conformance.py`` will assert that once they exist. Keep these exactly the brief's
signatures (minus anything the runner does not call).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from codefactory.agent import AgentWorkspace
from codefactory.contracts import RepoSourceSpec, SandboxHandle, SandboxSpec


class SandboxProvider(Protocol):
    name: str

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle: ...

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None: ...

    async def destroy(self, sandbox_id: str) -> None:
        """Idempotent; a missing sandbox is not an error."""
        ...

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str: ...


class RepoBaselineLike(Protocol):
    """What ``RepoSource.materialize`` returns (WS-2's ``RepoBaseline``): the runner needs the workdir and baseline."""

    @property
    def workdir(self) -> str: ...

    @property
    def baseline_sha(self) -> str: ...


class RepoSource(Protocol):
    async def materialize(self, target: AgentWorkspace, *, workdir: str) -> RepoBaselineLike: ...


RepoSourceFactory = Callable[[RepoSourceSpec], RepoSource]


@dataclass(frozen=True, slots=True)
class RepoBaseline:
    """A plain ``RepoBaselineLike`` (used by the runner's own tests and fakes)."""

    workdir: str
    baseline_sha: str
    had_git: bool = False

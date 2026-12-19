"""What the CLI needs from the other packages, as small structural interfaces.

The CLI is the composition root: it depends on these shapes, and ``services.py`` connects them to the real classes
in ``codefactory.runner`` (WS-3), ``codefactory.sandbox`` (WS-2) and ``codefactory.agent`` (WS-3). Tests use the fakes
in ``codefactory.cli.testing``. The expected real names and shapes are listed in docs/handoffs/ws-1.md (WS1-R2, R3).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pydantic import SecretStr

from codefactory.contracts import AgentProfile, RunResult, TaskSpec


class ProfileSource(Protocol):
    """``codefactory.runner.ProfileStore``: loads and validates profiles/*.yaml."""

    def get(self, name: str) -> AgentProfile:
        """The named profile. Unknown name → ``ConfigError`` listing the available ones."""
        ...

    def list(self) -> list[AgentProfile]: ...


class Runner(Protocol):
    """``codefactory.runner.TaskRunner``."""

    async def run(self, spec: TaskSpec, *, cancel: asyncio.Event | None = None) -> RunResult: ...


@dataclass(frozen=True, slots=True)
class RunnerOptions:
    """How the CLI wants a runner built."""

    console: bool
    """Stream events to the terminal (off for ``--json`` and for ``cf eval``)."""
    keep_sandbox: bool = False
    """Debug only: leave the sandbox running after the task."""


class SandboxRecord(Protocol):
    """One Code Factory sandbox, as ``codefactory.sandbox.SandboxInfo`` describes it."""

    @property
    def id(self) -> str: ...
    @property
    def task_id(self) -> str | None: ...
    @property
    def owner(self) -> str | None: ...
    @property
    def status(self) -> str: ...
    @property
    def expires_at(self) -> datetime | None: ...


class SandboxAdmin(Protocol):
    """The part of ``SandboxProvider`` that ``cf sandbox`` and Ctrl-C clean-up use."""

    async def list(self, *, owner: str | None = None) -> Sequence[SandboxRecord]: ...

    async def destroy(self, sandbox_id: str) -> None:
        """Idempotent; a missing sandbox is not an error."""
        ...


class Diagnostics(Protocol):
    """Docker facts for ``cf doctor``. Only ``codefactory.sandbox`` may talk to Docker."""

    async def docker_version(self) -> str:
        """The Docker server version. Raises ``SandboxError(code="docker_unavailable")`` when unreachable."""
        ...

    async def image_labels(self, image: str) -> dict[str, str] | None:
        """The image's labels, or None when the image is not present locally."""
        ...


class ToolCallResult(Protocol):
    """``codefactory.agent.toolcheck.ToolCallCheck``."""

    @property
    def ok(self) -> bool: ...
    @property
    def detail(self) -> str: ...
    @property
    def seconds(self) -> float: ...


class ToolCallChecker(Protocol):
    """``codefactory.agent.toolcheck.check_tool_calling``. Synchronous; the CLI runs it in a thread."""

    def __call__(self, *, base_url: str, api_key: SecretStr, model: str) -> ToolCallResult: ...


class Services(Protocol):
    """Everything the commands use. Each accessor raises ``ConfigError`` when its component is not available, so one
    missing piece only breaks the commands that need it."""

    def profiles(self) -> ProfileSource: ...
    def runner(self, options: RunnerOptions) -> Runner: ...
    def sandboxes(self) -> SandboxAdmin: ...
    def diagnostics(self) -> Diagnostics: ...
    def tool_checker(self) -> ToolCallChecker: ...

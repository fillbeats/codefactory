"""Public types of the agent adapter. Nothing here mentions OpenHands, so the runner and tests depend only on this."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import SecretStr

from codefactory.contracts import AgentProfile, ErrorInfo, Limits, SandboxHandle, TaskEventKind


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """One thing the agent did, in Code Factory's vocabulary (D-4).

    ``kind`` is None for records that are kept only as raw artifacts (state updates, the system prompt). The runner
    turns events with a kind into ``TaskEvent``s (it owns ``seq``), and writes ``raw`` to the raw-events artifact.
    """

    at: datetime
    kind: TaskEventKind | None
    summary: str
    data: dict[str, Any] = field(default_factory=lambda: {})
    raw: dict[str, Any] | None = None


class OutcomeKind(StrEnum):
    """How an agent run ended."""

    finished = "finished"  # the agent called its finish tool
    budget_exceeded = "budget_exceeded"  # the agent-server stopped it at max_budget_usd
    max_iterations = "max_iterations"  # the agent-server stopped it at max_iterations
    cancelled = "cancelled"  # cancel() was called (by the user, a timeout or shutdown)
    stuck = "stuck"  # the agent-server detected a loop
    error = "error"  # anything else: model, server or connection failure


@dataclass(frozen=True, slots=True)
class AgentOutcome:
    """The result of one agent run. Metrics are None when the agent-server did not report them; never invented."""

    kind: OutcomeKind
    summary: str | None
    error: ErrorInfo | None
    model: str
    iterations: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: float | None = None
    # The step limit was reached and the agent finished only in the wrap-up run ("stop now and report"). For a
    # question the wrap-up answer is the result; for a change the work is unfinished (the runner decides).
    wrapped_up: bool = False

    @property
    def agent_finished(self) -> bool:
        return self.kind is OutcomeKind.finished


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Result of a shell command run inside the sandbox."""

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    cut: bool = False
    """The output was larger than what is kept of it: the middle of ``stdout`` or ``stderr`` is left out."""


class AgentWorkspace(Protocol):
    """File and command access to the sandbox, through the agent-server. The runner adapts it for repo and checks."""

    @property
    def workdir(self) -> str: ...

    async def upload(self, source: Path | bytes, destination: str) -> None:
        """Copy a local file (or bytes) to an absolute path in the sandbox."""
        ...

    async def execute(self, command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandResult:
        """Run a shell command. ``cwd`` defaults to ``workdir``."""
        ...

    async def download(self, path: str) -> bytes:
        """Read a file at an absolute path in the sandbox."""
        ...

    def disconnect(self) -> None:
        """The sandbox is gone: from now on every request, the session's too, fails at once instead of being tried
        again. Idempotent."""
        ...


class AgentSession(Protocol):
    """One agent run in one sandbox. ``start`` once, consume ``events`` while awaiting ``wait``, then ``close``."""

    async def start(self, *, prompt: str, wrap_up: str | None = None, require_finish: bool = False) -> None:
        """Start the run. ``wrap_up``: when the step limit is reached, this message is sent and the agent gets a
        few more steps to finish (answer tasks: "answer now with what you have read"). ``require_finish`` (change
        tasks): a run that ends on a plain reply, without the finish tool, gets one reminder to continue or finish."""
        ...

    def events(self) -> AsyncIterator[AgentEvent]:
        """Normalized events in order. Ends after the run ends (or the session closes)."""
        ...

    async def wait(self) -> AgentOutcome: ...

    async def cancel(self) -> None:
        """Stop the agent now, including any running command. Idempotent; safe before start and after the end."""
        ...

    async def close(self) -> None:
        """Release everything. Idempotent. Never leaves a thread running."""
        ...


@dataclass(frozen=True, slots=True)
class OpenedAgent:
    """What ``AgentEngine.open`` returns: a session not yet started, and the sandbox's workspace."""

    session: AgentSession
    workspace: AgentWorkspace


class ModelEndpoint(Protocol):
    """Where the agent's model calls go instead of the profile's endpoint: the model proxy's URL and a per-task token
    (step 5, D-16). ``codefactory.modelproxy.Grant`` has this shape."""

    @property
    def base_url(self) -> str: ...

    @property
    def api_key(self) -> SecretStr: ...


class AgentEngine(Protocol):
    """Connects to the agent-server in a sandbox and prepares a session for one task."""

    async def open(
        self,
        *,
        sandbox: SandboxHandle,
        profile: AgentProfile,
        limits: Limits,
        task_id: str,
        workdir: str,
        model_endpoint: ModelEndpoint | None = None,
    ) -> OpenedAgent:
        """``model_endpoint``, when given, replaces the profile's model URL and key (the model proxy)."""
        ...


def as_count(value: object) -> int | None:
    """A count the sandbox reported, or None when it is none (what runs in a sandbox can report anything)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
        return None
    return value

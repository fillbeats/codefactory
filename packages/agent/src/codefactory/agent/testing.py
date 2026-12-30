"""Test doubles for code that uses an ``AgentEngine``: no OpenHands, no Docker, no model.

``ScriptedAgentEngine`` replays a fixed list of events and an outcome. ``LocalAgentWorkspace`` runs commands on the
host inside a temporary directory, so code that diffs or runs checks through the workspace is exercised for real.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from codefactory.agent.types import (
    AgentEvent,
    AgentOutcome,
    AgentWorkspace,
    CommandResult,
    ModelEndpoint,
    OpenedAgent,
    OutcomeKind,
)
from codefactory.contracts import AgentProfile, ErrorInfo, Limits, SandboxHandle

SERVER_READS_BYTES = 8192


def as_the_server_reads(output: bytes | None) -> str:
    """What the agent-server makes of a command's output: it decodes every piece it reads by itself, so a letter that
    takes several bytes and lies across two pieces is lost (``exact.read_exactly`` is for output that must be right)."""
    data = output or b""
    pieces = (data[at : at + SERVER_READS_BYTES] for at in range(0, len(data), SERVER_READS_BYTES))
    return "".join(piece.decode("utf-8", errors="replace") for piece in pieces)


class LocalAgentWorkspace:
    """``AgentWorkspace`` on the host. Sandbox paths under ``sandbox_root`` map into ``root``.

    For tests only: commands run on the host with ``/bin/sh``, the shell the agent-server uses, and absolute sandbox
    paths inside commands are rewritten by plain text replacement of ``sandbox_root``.
    """

    def __init__(self, root: Path, *, workdir: str = "/workspace/project", sandbox_root: str = "/workspace") -> None:
        self.root = root
        self._workdir = workdir
        self._sandbox_root = sandbox_root.rstrip("/")
        self.local_path(workdir).mkdir(parents=True, exist_ok=True)
        self.commands: list[str] = []
        self.disconnected = False

    @property
    def workdir(self) -> str:
        return self._workdir

    def local_path(self, sandbox_path: str) -> Path:
        rel = sandbox_path.removeprefix(self._sandbox_root).lstrip("/")
        return self.root / rel

    def _rewrite(self, command: str) -> str:
        return command.replace(self._sandbox_root, str(self.root))

    async def upload(self, source: Path | bytes, destination: str) -> None:
        """Like ``download``: paths under ``sandbox_root`` map into ``root``; others are the host's own paths, where
        commands (rewritten only for ``sandbox_root``) look for them."""
        target = self.local_path(destination) if destination.startswith(self._sandbox_root + "/") else Path(destination)

        def write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source if isinstance(source, bytes) else source.read_bytes())

        await asyncio.to_thread(write)

    async def download(self, path: str) -> bytes:
        """Paths under ``sandbox_root`` map into ``root``; others are read where commands would have written them
        (commands are only rewritten for ``sandbox_root``, so e.g. ``/tmp/x`` in a command is the host's)."""
        local = self.local_path(path) if path.startswith(self._sandbox_root + "/") else Path(path)
        return await asyncio.to_thread(local.read_bytes)

    def disconnect(self) -> None:
        self.disconnected = True

    async def execute(self, command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandResult:
        self.commands.append(command)
        local_cwd = self.local_path(cwd or self._workdir)

        def run() -> CommandResult:
            try:
                p = subprocess.run(  # noqa: S603 - test double, runs test-authored commands
                    ["/bin/sh", "-c", self._rewrite(command)],
                    cwd=local_cwd,
                    capture_output=True,
                    timeout=timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired as e:
                return CommandResult(exit_code=None, stdout=as_the_server_reads(e.stdout), stderr="", timed_out=True)
            return CommandResult(
                exit_code=p.returncode, stdout=as_the_server_reads(p.stdout), stderr=as_the_server_reads(p.stderr)
            )

        return await asyncio.to_thread(run)


@dataclass
class Script:
    """What a scripted agent does: optional workspace changes, events, then an outcome (or an exception)."""

    events: Sequence[AgentEvent] = ()
    outcome_kind: OutcomeKind = OutcomeKind.finished
    summary: str | None = "Done."
    error: ErrorInfo | None = None
    # Runs after start(), before the events: e.g. write files in the workspace like an agent would.
    act: Callable[[AgentWorkspace], Awaitable[None]] | None = None
    # Seconds between events, to make timeouts and cancellation testable.
    delay_s: float = 0.0
    # Never finish on its own (until cancelled).
    hang: bool = False
    start_error: Exception | None = None
    cost_usd: float | None = 0.01
    prompt_tokens: int | None = 1000
    completion_tokens: int | None = 100
    # Finished only in the step-limit wrap-up run (AgentOutcome.wrapped_up).
    wrapped_up: bool = False


@dataclass
class ScriptedSession:
    script: Script
    workspace: AgentWorkspace
    model: str
    prompts: list[str] = field(default_factory=lambda: [])
    wrap_ups: list[str | None] = field(default_factory=lambda: [])
    require_finish: list[bool] = field(default_factory=lambda: [])
    cancelled: bool = False
    closed: bool = False
    _queue: asyncio.Queue[AgentEvent | None] = field(default_factory=lambda: asyncio.Queue())
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _emitted: int = 0

    async def start(self, *, prompt: str, wrap_up: str | None = None, require_finish: bool = False) -> None:
        if self.script.start_error is not None:
            raise self.script.start_error
        self.prompts.append(prompt)
        self.wrap_ups.append(wrap_up)
        self.require_finish.append(require_finish)
        self._task = asyncio.create_task(self._play())

    async def _play(self) -> None:
        try:
            if self.script.act is not None:
                await self.script.act(self.workspace)
            for ev in self.script.events:
                if self._stop.is_set():
                    return
                if self.script.delay_s:
                    try:
                        await asyncio.wait_for(self._stop.wait(), self.script.delay_s)
                        return
                    except TimeoutError:
                        pass
                self._queue.put_nowait(ev)
                self._emitted += 1
            if self.script.hang:
                await self._stop.wait()
        finally:
            self._queue.put_nowait(None)

    def events(self) -> AsyncIterator[AgentEvent]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[AgentEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def wait(self) -> AgentOutcome:
        if self._task is not None:
            await asyncio.shield(self._task)
        if self.cancelled:
            return AgentOutcome(
                kind=OutcomeKind.cancelled,
                summary=None,
                error=ErrorInfo(code="cancelled", message="The agent was stopped."),
                model=self.model,
                iterations=self._emitted,
            )
        s = self.script
        return AgentOutcome(
            kind=s.outcome_kind,
            summary=s.summary,
            error=s.error,
            model=self.model,
            iterations=self._emitted,
            prompt_tokens=s.prompt_tokens,
            completion_tokens=s.completion_tokens,
            cost_usd=s.cost_usd,
            wrapped_up=s.wrapped_up,
        )

    async def cancel(self) -> None:
        self.cancelled = True
        self._stop.set()

    async def close(self) -> None:
        self.closed = True
        self._stop.set()
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)


class ScriptedAgentEngine:
    """``AgentEngine`` that hands out ``ScriptedSession``s over a ``LocalAgentWorkspace`` (or a given workspace)."""

    def __init__(self, script: Script, *, workspace_factory: Callable[[str], AgentWorkspace]) -> None:
        self.script = script
        self._workspace_factory = workspace_factory
        self.sessions: list[ScriptedSession] = []
        self.open_error: Exception | None = None
        self.model_endpoints: list[ModelEndpoint | None] = []  # what each open() was given
        self.limits: list[Limits] = []  # the limits each open() was given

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
        self.model_endpoints.append(model_endpoint)
        self.limits.append(limits)
        if self.open_error is not None:
            raise self.open_error
        workspace = self._workspace_factory(workdir)
        session = ScriptedSession(script=self.script, workspace=workspace, model=profile.model.model)
        self.sessions.append(session)
        return OpenedAgent(session=session, workspace=workspace)

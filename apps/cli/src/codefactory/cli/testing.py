"""Fakes for the CLI's ports. Used by the CLI's tests, and by ``CF_CLI_SERVICES`` for subprocess tests.

Not for production use.
"""

from __future__ import annotations

import asyncio
import io
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import SecretStr

from codefactory.cli.output import Output
from codefactory.cli.ports import Runner, RunnerOptions, SandboxAdmin
from codefactory.contracts import (
    AgentProfile,
    CheckResult,
    DiffStats,
    ErrorInfo,
    ModelRef,
    RunMetrics,
    RunResult,
    TaskSpec,
    TaskStatus,
)
from codefactory.core import ConfigError, SandboxError, Settings

FAKE_MODEL = "fake/code-model"


def make_result(
    spec: TaskSpec, status: TaskStatus = TaskStatus.succeeded, *, artifacts: str = "", **changes: object
) -> RunResult:
    values: dict[str, object] = {
        "task_id": spec.id,
        "status": status,
        "agent_finished": status is TaskStatus.succeeded,
        "summary": "Did the thing.",
        "diff_stats": DiffStats(files_changed=1, insertions=3, deletions=1, files=["src/app.js"]),
        "checks": [CheckResult(command=c, exit_code=0, duration_s=0.5, output_tail="ok") for c in spec.checks],
        "metrics": RunMetrics(
            duration_s=4.0,
            agent_duration_s=3.0,
            iterations=5,
            prompt_tokens=1000,
            completion_tokens=100,
            cost_usd=0.002,
            model=FAKE_MODEL,
        ),
        "error": None if status is TaskStatus.succeeded else ErrorInfo(code=status.value, message=status.value),
        "artifacts_path": artifacts,
    }
    values.update(changes)
    return RunResult.model_validate(values)


class FakeProfiles:
    def __init__(self, profiles: Sequence[AgentProfile] | None = None) -> None:
        self._profiles = {
            p.name: p for p in (profiles or [AgentProfile(name="default", model=ModelRef(model=FAKE_MODEL))])
        }

    def get(self, name: str) -> AgentProfile:
        if name not in self._profiles:
            raise ConfigError(
                "unknown_profile", f"Unknown profile {name!r}. Available: {', '.join(sorted(self._profiles))}."
            )
        return self._profiles[name]

    def list(self) -> list[AgentProfile]:
        return list(self._profiles.values())


@dataclass
class FakeSandbox:
    id: str
    task_id: str | None
    owner: str | None = "cli"
    status: str = "running"
    expires_at: datetime | None = None


class FakeSandboxes:
    def __init__(self, sandboxes: Sequence[FakeSandbox] = ()) -> None:
        self.sandboxes: dict[str, FakeSandbox] = {s.id: s for s in sandboxes}
        self.destroyed: list[str] = []

    async def list(self, *, owner: str | None = None) -> list[FakeSandbox]:
        return [s for s in self.sandboxes.values() if owner is None or s.owner == owner]

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)
        self.sandboxes.pop(sandbox_id, None)


Behaviour = Callable[[TaskSpec, asyncio.Event], "asyncio.Future[RunResult] | RunResult"]


class FakeRunner:
    """Creates a fake sandbox for each task, then returns ``result_for(spec)``.

    With ``hang=True`` it waits for the cancel event and returns ``cancelled``; with ``ignore_cancel=True`` as well,
    it never returns on its own (to exercise the second Ctrl-C).
    """

    def __init__(
        self,
        sandboxes: FakeSandboxes,
        *,
        result_for: Callable[[TaskSpec], RunResult] | None = None,
        hang: bool = False,
        ignore_cancel: bool = False,
        delay_s: float = 0.0,
    ) -> None:
        self.sandboxes = sandboxes
        self.result_for = result_for or make_result
        self.hang, self.ignore_cancel, self.delay_s = hang, ignore_cancel, delay_s
        self.specs: list[TaskSpec] = []
        self.started = asyncio.Event()

    async def run(self, spec: TaskSpec, *, cancel: asyncio.Event | None = None) -> RunResult:
        self.specs.append(spec)
        sandbox = FakeSandbox(id=f"sb-{len(self.specs)}-{spec.id[-6:]}", task_id=spec.id)
        self.sandboxes.sandboxes[sandbox.id] = sandbox
        self.started.set()
        cancel = cancel or asyncio.Event()
        try:
            if self.hang:
                if self.ignore_cancel:
                    await asyncio.Event().wait()
                await cancel.wait()
                return replace_status(self.result_for(spec), TaskStatus.cancelled)
            await asyncio.sleep(self.delay_s)
            if cancel.is_set():
                return replace_status(self.result_for(spec), TaskStatus.cancelled)
            return self.result_for(spec)
        finally:
            if not self.ignore_cancel:  # a well-behaved runner always destroys its sandbox
                await self.sandboxes.destroy(sandbox.id)


def replace_status(result: RunResult, status: TaskStatus) -> RunResult:
    return result.model_copy(
        update={"status": status, "agent_finished": False, "error": ErrorInfo(code=status.value, message=status.value)}
    )


class FakeDiagnostics:
    def __init__(self, *, docker: str | None = "29.0.0", labels: dict[str, str] | None = None) -> None:
        self.docker, self.labels = docker, labels

    async def docker_version(self) -> str:
        if self.docker is None:
            raise SandboxError("docker_unavailable", "Docker is not reachable.")
        return self.docker

    async def image_labels(self, image: str) -> dict[str, str] | None:
        return self.labels


@dataclass(frozen=True)
class FakeToolCall:
    ok: bool = True
    detail: str = 'native tool call returned: get_weather({"city": "Chennai"})'
    seconds: float = 0.4


@dataclass
class FakeToolChecker:
    result: FakeToolCall = field(default_factory=FakeToolCall)
    calls: list[str] = field(default_factory=lambda: [])

    def __call__(self, *, base_url: str, api_key: SecretStr, model: str) -> FakeToolCall:
        self.calls.append(model)
        return self.result


@dataclass
class FakeServices:
    profiles_: FakeProfiles = field(default_factory=FakeProfiles)
    sandboxes_: FakeSandboxes = field(default_factory=FakeSandboxes)
    diagnostics_: FakeDiagnostics | None = field(default_factory=FakeDiagnostics)
    tool_checker_: FakeToolChecker | None = field(default_factory=FakeToolChecker)
    runner_: Runner | None = None
    runner_options: list[RunnerOptions] = field(default_factory=lambda: [])

    def profiles(self) -> FakeProfiles:
        return self.profiles_

    def runner(self, options: RunnerOptions) -> Runner:
        self.runner_options.append(options)
        if self.runner_ is None:
            self.runner_ = FakeRunner(self.sandboxes_)
        return self.runner_

    def sandboxes(self) -> SandboxAdmin:
        return self.sandboxes_

    def diagnostics(self) -> FakeDiagnostics:
        if self.diagnostics_ is None:
            raise ConfigError("component_missing", "Checking Docker needs codefactory.sandbox (WS-2 M3b).")
        return self.diagnostics_

    def tool_checker(self) -> FakeToolChecker:
        if self.tool_checker_ is None:
            raise ConfigError("component_missing", "The tool-call check needs codefactory.agent (WS-3 M5b).")
        return self.tool_checker_


def services_from_env(settings: Settings) -> FakeServices:
    """Factory for ``CF_CLI_SERVICES=codefactory.cli.testing:services_from_env``.

    ``CF_FAKE_RUN`` picks the runner: ``ok`` (default), ``hang`` (waits for cancel), ``stuck`` (ignores cancel and
    never destroys its sandbox). ``CF_FAKE_STATE`` names a file where the fake sandboxes are recorded on exit.
    """
    mode = os.environ.get("CF_FAKE_RUN", "ok")
    sandboxes = (
        _RecordingSandboxes(Path(os.environ["CF_FAKE_STATE"])) if "CF_FAKE_STATE" in os.environ else FakeSandboxes()
    )
    runner = FakeRunner(sandboxes, hang=mode in ("hang", "stuck"), ignore_cancel=mode == "stuck")
    return FakeServices(sandboxes_=sandboxes, runner_=runner)


class _RecordingSandboxes(FakeSandboxes):
    """Writes ``created`` and ``destroyed`` lines to a file, so a parent process can see what happened."""

    def __init__(self, state: Path) -> None:
        super().__init__()
        self._state = state

    def _record(self, line: str) -> None:
        with self._state.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    async def list(self, *, owner: str | None = None) -> list[FakeSandbox]:
        for sandbox in self.sandboxes.values():
            self._record(f"listed {sandbox.id}")
        return await super().list(owner=owner)

    async def destroy(self, sandbox_id: str) -> None:
        self._record(f"destroyed {sandbox_id}")
        await super().destroy(sandbox_id)


def expires(minutes: float) -> datetime:
    return datetime.now(UTC) + timedelta(minutes=minutes)


class Captured:
    """An ``Output`` that writes to buffers, without colour."""

    def __init__(self) -> None:
        self.out_buffer, self.err_buffer = io.StringIO(), io.StringIO()
        self.output = Output(self.out_buffer, self.err_buffer, colour=False)

    @property
    def out(self) -> str:
        return self.out_buffer.getvalue()

    @property
    def err(self) -> str:
        return self.err_buffer.getvalue()

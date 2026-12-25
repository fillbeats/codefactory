from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from codefactory.contracts import (
    Delivery,
    DeliveryResult,
    DiffStats,
    ErrorInfo,
    GitHubRepoSource,
    LiveApp,
    RunMetrics,
    RunResult,
    TaskEvent,
    TaskEventKind,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from codefactory.core import RepoError
from codefactory.runner import EventSink
from codefactory.worker.ports import Emit

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def github_spec(task_id: str, *, mode: str = "pull_request", approval: bool = True) -> TaskSpec:
    return TaskSpec.model_validate(
        {
            "id": task_id,
            "prompt": "Add dark mode",
            "repo": GitHubRepoSource(repository="acme/web", user_id="u1", connection_id="c1").model_dump(),
            "delivery": Delivery.model_validate({"mode": mode, "require_approval": approval}).model_dump(),
            "checks": ["npm test"],
        }
    )


def delivery_for(task_id: str) -> DeliveryResult:
    return DeliveryResult(
        branch=f"codefactory/dark-mode-{task_id[:8]}",
        base_branch="main",
        base_sha="a" * 40,
        commit_sha="b" * 40,
        bundle_artifact="delivery.bundle",
    )


def run_result(task_id: str, status: TaskStatus, *, delivery: DeliveryResult | None = None) -> RunResult:
    error = None if status is TaskStatus.succeeded else ErrorInfo(code=status.value, message=f"{status.value}.")
    return RunResult(
        task_id=task_id,
        status=status,
        agent_finished=status is TaskStatus.succeeded,
        summary="Added a dark mode toggle.",
        diff_stats=DiffStats(files_changed=2, insertions=30, deletions=4, files=["a.css", "b.tsx"]),
        checks=[],
        metrics=RunMetrics(
            duration_s=1,
            agent_duration_s=1,
            iterations=3,
            prompt_tokens=10,
            completion_tokens=5,
            cost_usd=0.01,
            model="m",
        ),
        error=error,
        artifacts_path="/tmp/x",  # noqa: S108
        delivery=delivery,
    )


@dataclass
class FakeRunner:
    """Emits running statuses through the sinks like the TaskRunner, then returns ``outcome``.

    ``block`` makes it wait for the cancel event (and then return ``cancelled``)."""

    sinks: Sequence[EventSink]
    outcome: TaskStatus = TaskStatus.succeeded
    with_delivery: bool = True
    block: bool = False
    live: LiveApp | None = None  # the app the agent left running (1.9.0)
    gate: asyncio.Event | None = None  # when given, the run ends (normally) only once it is set
    calls: list[dict[str, object]] = field(default_factory=lambda: [])
    started: asyncio.Event = field(default_factory=asyncio.Event)

    async def run(
        self, spec: TaskSpec, *, cancel: asyncio.Event, first_seq: int, check_env: Mapping[str, str]
    ) -> RunResult:
        self.calls.append({"spec": spec, "first_seq": first_seq, "check_env": dict(check_env)})
        seq = first_seq
        for status in (TaskStatus.provisioning, TaskStatus.running_agent):
            for sink in self.sinks:
                await sink.emit(
                    TaskEvent(
                        task_id=spec.id,
                        seq=seq,
                        at=NOW,
                        kind=TaskEventKind.status,
                        summary=status.value,
                        data={"status": status.value},
                    )
                )
            seq += 1
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.block:
            await cancel.wait()
            return run_result(spec.id, TaskStatus.cancelled).model_copy(update={"live": self.live})
        delivery = delivery_for(spec.id) if self.with_delivery and self.outcome is TaskStatus.succeeded else None
        result = run_result(spec.id, self.outcome, delivery=delivery if spec.delivery.mode != "none" else None)
        return result.model_copy(update={"live": self.live})


@dataclass
class RunnerFactory:
    outcome: TaskStatus = TaskStatus.succeeded
    with_delivery: bool = True
    block: bool = False
    live: LiveApp | None = None
    gate: asyncio.Event | None = None
    made: list[FakeRunner] = field(default_factory=lambda: [])

    def __call__(self, sinks: Sequence[EventSink]) -> FakeRunner:
        runner = FakeRunner(sinks, self.outcome, self.with_delivery, self.block, self.live, self.gate)
        self.made.append(runner)
        return runner


@dataclass
class FakeDeliverer:
    fail_with: list[Exception] = field(default_factory=lambda: [])
    delivered: list[str] = field(default_factory=lambda: [])
    discarded: list[str] = field(default_factory=lambda: [])

    async def deliver(self, record: TaskRecord, *, emit: Emit) -> DeliveryResult:
        if self.fail_with:
            raise self.fail_with.pop(0)
        assert record.delivery is not None
        await emit(TaskEventKind.status, "pushed", {"stage": "pushed"})
        self.delivered.append(record.id)
        pr = "https://github.com/acme/web/pull/7" if record.spec.delivery.mode == "pull_request" else None
        return record.delivery.model_copy(update={"pushed": True, "pr_url": pr, "pr_number": 7 if pr else None})

    async def discard(self, record: TaskRecord) -> None:
        self.discarded.append(record.id)


def unavailable() -> RepoError:
    return RepoError("broker_unavailable", "Superfill is not answering.", retryable=True)

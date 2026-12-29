"""OpenHandsSession: the thread ↔ asyncio bridge, outcome classification, cancel and close.

The SDK's Conversation is replaced by a fake that replays events recorded from the real agent-server, from its own
thread, through the session's real callback, exactly as the SDK's WebSocket thread does.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.workspace.remote.base import RemoteWorkspace

import codefactory.agent.openhands_engine as engine_mod
from codefactory.agent.bounded import bound_client
from codefactory.agent.openhands_engine import OpenHandsSession
from codefactory.agent.types import AgentEvent, OutcomeKind
from codefactory.contracts import Limits, TaskEventKind
from codefactory.core.testing import FakeClock

SAMPLES = Path(__file__).parent / "samples"


def _dumper(record: dict[str, Any]) -> Callable[..., dict[str, Any]]:
    def model_dump(self: object, mode: str = "json") -> dict[str, Any]:
        return dict(record)

    return model_dump


def sdk_events(name: str) -> list[object]:
    """Recorded records turned back into objects with the SDK's class name and model_dump()."""
    out: list[object] = []
    for line in (SAMPLES / f"{name}.jsonl").read_text().splitlines():
        record: dict[str, Any] = json.loads(line)
        cls = record.pop("_class")
        out.append(type(cls, (), {"model_dump": _dumper(record)})())
    return out


class FakeConversation:
    mode = "finish"
    last: FakeConversation | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.callback = kwargs["callbacks"][0]
        self.messages: list[str] = []
        self.interrupted = threading.Event()
        self.closed = False
        self.run_thread: str | None = None
        self.state = SimpleNamespace(execution_status="idle")
        metrics = SimpleNamespace(
            accumulated_token_usage=SimpleNamespace(prompt_tokens=4000, completion_tokens=400), accumulated_cost=0.0048
        )
        self.conversation_stats = SimpleNamespace(get_combined_metrics=lambda: metrics)
        FakeConversation.last = self

    def send_message(self, message: str) -> None:
        self.messages.append(message)

    def replay(self, name: str) -> None:
        for ev in sdk_events(name):
            self.callback(ev)

    def run(self, blocking: bool = True, timeout: float = 0) -> None:
        self.run_thread = threading.current_thread().name
        mode = FakeConversation.mode
        if mode == "finish":
            self.replay("basic")
            self.state.execution_status = "finished"
        elif mode in ("budget", "iterations"):
            self.replay(mode)
            self.state.execution_status = "error"
            code = "MaxBudgetReached" if mode == "budget" else "MaxIterationsReached"
            ce = ConversationErrorEvent(source="environment", code=code, detail=f"{code} detail")
            raise ConversationRunError(uuid.uuid4(), RuntimeError(code), conversation_error=ce)
        elif mode == "hang":
            self.interrupted.wait(30)
            self.replay("interrupt")
            self.state.execution_status = "paused"
        elif mode == "crash":
            raise RuntimeError("websocket exploded")
        elif mode == "unresponsive":
            time.sleep(5)

    def interrupt(self) -> None:
        self.interrupted.set()

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> OpenHandsSession:
    monkeypatch.setattr(engine_mod, "Conversation", FakeConversation)
    limits = Limits(max_iterations=7, max_budget_usd=1.5, max_wall_seconds=60)
    workspace = bound_client(RemoteWorkspace(host="http://127.0.0.1:9", api_key="k", working_dir="/w"))
    return OpenHandsSession(workspace=workspace, agent=object(), limits=limits, model="m", clock=FakeClock())  # type: ignore[arg-type]


async def collect(s: OpenHandsSession) -> list[AgentEvent]:
    return [ev async for ev in s.events()]


async def test_finished_run(session: OpenHandsSession) -> None:
    FakeConversation.mode = "finish"
    await session.start(prompt="do it")
    events, outcome = await asyncio.gather(collect(session), session.wait())
    await session.close()

    conv = FakeConversation.last
    assert conv is not None
    assert conv.messages == ["do it"]
    assert conv.kwargs["max_iteration_per_run"] == 7
    assert conv.kwargs["max_budget_per_run"] == 1.5
    assert conv.kwargs["visualizer"] is None
    assert conv.run_thread == "codefactory-agent-run"
    assert conv.closed

    assert outcome.kind is OutcomeKind.finished
    assert outcome.agent_finished
    assert outcome.summary == "Added HELLO.md with a greeting. Verified with git status."
    assert (outcome.iterations, outcome.prompt_tokens, outcome.completion_tokens, outcome.cost_usd) == (
        3,
        4000,
        400,
        0.0048,
    )
    assert outcome.error is None

    mapped = [e.kind for e in events if e.kind is not None]
    assert mapped.count(TaskEventKind.command) == 2
    assert all(e.raw is not None for e in events if e.kind is None)  # raw-only records still travel
    assert sum(1 for e in events if e.raw is not None) == 17  # one raw record per SDK event, none lost


@pytest.mark.parametrize(
    ("mode", "kind"), [("budget", OutcomeKind.budget_exceeded), ("iterations", OutcomeKind.max_iterations)]
)
async def test_run_limits(session: OpenHandsSession, mode: str, kind: OutcomeKind) -> None:
    FakeConversation.mode = mode
    await session.start(prompt="x")
    _, outcome = await asyncio.gather(collect(session), session.wait())
    await session.close()
    assert outcome.kind is kind
    assert outcome.error is not None and outcome.error.code == kind.value
    assert not outcome.agent_finished


async def test_cancel_interrupts_and_returns_cancelled(session: OpenHandsSession) -> None:
    FakeConversation.mode = "hang"
    await session.start(prompt="x")
    events_task = asyncio.create_task(collect(session))
    await asyncio.sleep(0.2)
    started = time.monotonic()
    await session.cancel()
    outcome = await asyncio.wait_for(session.wait(), 5)
    assert time.monotonic() - started < 3
    assert outcome.kind is OutcomeKind.cancelled
    await session.cancel()  # idempotent
    await session.close()
    events = await asyncio.wait_for(events_task, 5)
    assert any(e.kind is TaskEventKind.error for e in events)


async def test_crash_is_an_error_outcome(session: OpenHandsSession) -> None:
    FakeConversation.mode = "crash"
    await session.start(prompt="x")
    _, outcome = await asyncio.gather(collect(session), session.wait())
    await session.close()
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and "RuntimeError" in outcome.error.message
    assert "exploded" not in outcome.error.message  # exception text is not passed through


async def test_close_never_hangs_on_an_unresponsive_run(
    session: OpenHandsSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine_mod, "CLOSE_JOIN_SECONDS", 0.2)
    FakeConversation.mode = "unresponsive"
    await session.start(prompt="x")
    events_task = asyncio.create_task(collect(session))
    await asyncio.wait_for(session.close(), 3)
    outcome = await asyncio.wait_for(session.wait(), 3)
    assert outcome.kind is OutcomeKind.cancelled  # cancel was requested by close()
    await asyncio.wait_for(events_task, 3)
    client = session._workspace.client  # pyright: ignore[reportPrivateUsage]
    assert client.get("/api/conversations/1").status_code == 410, "the SDK's thread would ask it until the time limit"


async def test_start_twice_is_refused(session: OpenHandsSession) -> None:
    FakeConversation.mode = "finish"
    await session.start(prompt="x")
    with pytest.raises(Exception, match="only be started once"):
        await session.start(prompt="y")
    await asyncio.gather(collect(session), session.wait())
    await session.close()


async def test_cancel_and_close_before_start_are_safe(session: OpenHandsSession) -> None:
    await session.cancel()
    await session.close()
    assert [e async for e in session.events()] == []


async def test_a_sandbox_that_reports_without_end_is_stopped(
    session: OpenHandsSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent can take the agent-server's place in its sandbox and send events for ever."""
    monkeypatch.setattr(engine_mod, "MAX_SDK_EVENTS", 50)
    monkeypatch.setattr(engine_mod, "CLOSE_JOIN_SECONDS", 0.5)

    def flood(self: FakeConversation, blocking: bool = True, timeout: float = 0) -> None:
        while not self.interrupted.is_set():
            self.replay("basic")

    monkeypatch.setattr(FakeConversation, "run", flood)
    await session.start(prompt="x")
    events, outcome = await asyncio.wait_for(asyncio.gather(collect(session), session.wait()), 10)
    await session.close()
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == "event_flood"
    assert sum(1 for e in events if e.raw is not None) == 50

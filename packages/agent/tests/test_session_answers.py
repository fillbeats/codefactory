"""OpenHandsSession for answers and model errors: a plain final reply is the answer, the step limit gets one short
wrap-up run, and model/gateway failures become clear errors.

The SDK's Conversation is replaced by a scripted fake that calls the session's real callback from its own thread.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.event.conversation_error import ConversationErrorEvent

import codefactory.agent.openhands_engine as engine_mod
from codefactory.agent.openhands_engine import (
    CHECK_RESULTS,
    CHECK_STEPS,
    MAX_ACTIONS_PER_RESPONSE,
    NO_FINISH,
    NO_FINISH_MIN_STEPS,
    ONE_STEP_AT_A_TIME,
    WRAP_UP_STEPS,
    OpenHandsSession,
)
from codefactory.agent.types import AgentEvent, AgentOutcome, OutcomeKind
from codefactory.contracts import Limits
from codefactory.core.testing import FakeClock


def record(cls: str, **fields: Any) -> object:
    data = dict(fields)

    def model_dump(self: object, mode: str = "json") -> dict[str, Any]:
        return dict(data)

    return type(cls, (), {"model_dump": model_dump})()


def agent_message(text: str) -> object:
    return record("MessageEvent", source="agent", llm_message={"content": [{"type": "text", "text": text}]})


def user_message(text: str) -> object:
    return record("MessageEvent", source="user", llm_message={"content": [{"type": "text", "text": text}]})


def step(command: str = "ls", response: str | None = None) -> object:
    extra = {"llm_response_id": response} if response else {}
    return record("ActionEvent", source="agent", tool_name="terminal", action={"command": command}, thought=[], **extra)


def finish(message: str, response: str | None = None) -> object:
    extra = {"llm_response_id": response} if response else {}
    return record("ActionEvent", source="agent", tool_name="finish", action={"message": message}, thought=[], **extra)


def run_error(code: str, detail: str = "") -> ConversationRunError:
    ce = ConversationErrorEvent(source="environment", code=code, detail=detail or code)
    return ConversationRunError(uuid.uuid4(), RuntimeError(code), conversation_error=ce)


# One run: the records it emits, then how it ends: "finished", "paused" or an exception to raise.
Run = tuple[list[object], "str | ConversationRunError"]


class ScriptedConversation:
    runs: ClassVar[list[Run]] = []
    last: ClassVar[ScriptedConversation | None] = None

    def __init__(self, **kwargs: Any) -> None:
        self.callback: Callable[[object], None] = kwargs["callbacks"][0]
        self.messages: list[str] = []
        self.calls: list[str] = []  # set_title and send_message, in order
        self.title: str | None = None
        self.interrupted = threading.Event()
        self.state = SimpleNamespace(execution_status="idle")
        metrics = SimpleNamespace(
            accumulated_token_usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10), accumulated_cost=0.0
        )
        self.conversation_stats = SimpleNamespace(get_combined_metrics=lambda: metrics)
        self._runs = list(ScriptedConversation.runs)
        self.run_count = 0
        ScriptedConversation.last = self

    def send_message(self, message: str) -> None:
        self.messages.append(message)
        self.calls.append("send_message")

    def set_title(self, title: str) -> None:
        self.title = title
        self.calls.append("set_title")

    def run(self, blocking: bool = True, timeout: float = 0) -> None:
        self.run_count += 1
        self.interrupted.clear()  # like the SDK: an interrupt stops the run it happened in
        records, end = self._runs.pop(0)
        for r in records:
            if self.interrupted.is_set():
                self.state.execution_status = "paused"
                return
            self.callback(r)
        if self.interrupted.wait(0.3 if end == "hang" else 0):
            self.state.execution_status = "paused"
            return
        if isinstance(end, ConversationRunError):
            self.state.execution_status = "error"
            raise end
        self.state.execution_status = end

    def interrupt(self) -> None:
        self.interrupted.set()

    def close(self) -> None:
        pass


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> OpenHandsSession:
    monkeypatch.setattr(engine_mod, "Conversation", ScriptedConversation)
    limits = Limits(max_iterations=5, max_budget_usd=1.0, max_wall_seconds=60)
    fake: Any = object()  # the scripted Conversation never touches the workspace or the agent
    return OpenHandsSession(workspace=fake, agent=fake, limits=limits, model="m", clock=FakeClock(), title="T 1")


async def collect(s: OpenHandsSession) -> list[AgentEvent]:
    return [ev async for ev in s.events()]


async def play(
    session: OpenHandsSession, runs: list[Run], *, wrap_up: str | None = None, require_finish: bool = False
) -> AgentOutcome:
    ScriptedConversation.runs = runs
    await session.start(prompt="Summarize the repository.", wrap_up=wrap_up, require_finish=require_finish)
    _, outcome = await asyncio.gather(collect(session), session.wait())
    await session.close()
    return outcome


async def test_a_plain_final_reply_is_the_answer(session: OpenHandsSession) -> None:
    # Seen with a real model: it answered in a message instead of calling finish, and the answer was lost.
    records = [step(), agent_message("Let me look."), step(), agent_message("## Summary\nA.")]
    outcome = await play(session, [(records, "finished")])
    assert outcome.kind is OutcomeKind.finished
    assert outcome.summary == "## Summary\nA."


async def test_finish_message_wins_over_an_earlier_reply(session: OpenHandsSession) -> None:
    outcome = await play(session, [([agent_message("thinking"), step(), finish("The answer.")], "finished")])
    assert outcome.summary == "The answer."


async def test_an_empty_finish_falls_back_to_the_last_reply(session: OpenHandsSession) -> None:
    outcome = await play(session, [([agent_message("## Summary"), finish("  ")], "finished")])
    assert outcome.summary == "## Summary"


async def test_user_messages_are_never_the_answer(session: OpenHandsSession) -> None:
    outcome = await play(session, [([user_message("Summarize."), step()], "finished")])
    assert outcome.summary is None


async def test_reply_is_redacted(session: OpenHandsSession) -> None:
    outcome = await play(session, [([agent_message("token ghp_" + "a" * 36 + " found")], "finished")])
    assert outcome.summary is not None and "ghp_" + "a" * 36 not in outcome.summary


async def test_step_limit_gets_a_wrap_up_run_that_answers(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step(), step(), step()], run_error("MaxIterationsReached")),
        ([finish("Best answer from what I read.")], "finished"),
    ]
    outcome = await play(session, runs, wrap_up="Answer now.")
    conv = ScriptedConversation.last
    assert conv is not None and conv.messages == ["Summarize the repository.", "Answer now."]
    assert outcome.kind is OutcomeKind.finished
    assert outcome.summary == "Best answer from what I read."
    assert outcome.wrapped_up, "the runner must know the finish came from the wrap-up"


async def test_a_normal_finish_is_not_a_wrap_up(session: OpenHandsSession) -> None:
    outcome = await play(session, [([finish("Done.")], "finished")], wrap_up="Answer now.")
    assert outcome.kind is OutcomeKind.finished and not outcome.wrapped_up


async def test_without_wrap_up_the_step_limit_stands(session: OpenHandsSession) -> None:
    outcome = await play(session, [([step()], run_error("MaxIterationsReached"))])
    conv = ScriptedConversation.last
    assert conv is not None and conv.run_count == 1
    assert outcome.kind is OutcomeKind.max_iterations


async def test_a_wrap_up_that_keeps_exploring_is_interrupted(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step()], run_error("MaxIterationsReached")),
        ([step() for _ in range(WRAP_UP_STEPS + 3)], "hang"),
    ]
    outcome = await asyncio.wait_for(play(session, runs, wrap_up="Answer now."), 10)
    conv = ScriptedConversation.last
    assert conv is not None and conv.interrupted.is_set()
    assert outcome.kind is OutcomeKind.max_iterations  # the wrap-up gave nothing: the step limit stands
    assert outcome.error is not None and outcome.error.code == "max_iterations"


async def test_a_failed_wrap_up_keeps_the_step_limit(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step()], run_error("MaxIterationsReached")),
        ([], run_error("LLMRateLimitError", "Model token has reached its token limit")),
    ]
    outcome = await play(session, runs, wrap_up="Answer now.")
    assert outcome.kind is OutcomeKind.max_iterations


async def test_budget_limit_gets_no_wrap_up(session: OpenHandsSession) -> None:
    outcome = await play(session, [([step()], run_error("MaxBudgetReached"))], wrap_up="Answer now.")
    conv = ScriptedConversation.last
    assert conv is not None and conv.run_count == 1
    assert outcome.kind is OutcomeKind.budget_exceeded


@pytest.mark.parametrize(
    ("code", "detail", "expected"),
    [
        (
            "LLMRateLimitError",
            "litellm.RateLimitError: Model token 'code factory' has reached its token limit (1,000,000 tokens). Spent",
            "model_quota_exceeded",
        ),
        ("LLMRateLimitError", "Too many requests, slow down", "model_rate_limited"),
        ("LLMAuthenticationError", "401 invalid key", "model_auth_failed"),
        ("LLMServiceUnavailableError", "503", "model_unavailable"),
        ("LLMTimeoutError", "timeout", "model_unavailable"),
        ("LLMContextWindowExceedError", "too long", "context_too_long"),
    ],
)
async def test_model_errors_are_clear(session: OpenHandsSession, code: str, detail: str, expected: str) -> None:
    outcome = await play(session, [([step()], run_error(code, detail))])
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == expected
    assert "litellm" not in outcome.error.message and "1,000,000" not in outcome.error.message


async def test_quota_message_says_what_to_do(session: OpenHandsSession) -> None:
    outcome = await play(session, [([], run_error("LLMRateLimitError", "token limit reached; spent 1,020,977"))])
    assert outcome.error is not None and "raise" in outcome.error.message.lower()


async def test_other_errors_keep_the_generic_message(session: OpenHandsSession) -> None:
    outcome = await play(session, [([], run_error("SomethingElse", "odd"))])
    assert outcome.error is not None and outcome.error.code == "agent_error"


async def test_the_conversation_gets_a_title_before_the_first_message(session: OpenHandsSession) -> None:
    # Harness eval F7: without a title the agent-server spends a model call per task generating one.
    await play(session, [([finish("Done.")], "finished")])
    conv = ScriptedConversation.last
    assert conv is not None and conv.title == "T 1"
    assert conv.calls[:2] == ["set_title", "send_message"]


# --- A finish written before the results of the same step were seen (harness eval, after-fixes run P2) -------------


async def test_a_finish_in_the_same_response_as_other_actions_gets_a_check_run(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step("create lib/a.ts", "r1"), step("npm test", "r1"), finish("All tests pass.", "r1")], "finished"),
        ([step("mkdir -p lib", "r2"), finish("Created lib/ first; tests pass now.", "r3")], "finished"),
    ]
    outcome = await play(session, runs)
    conv = ScriptedConversation.last
    assert conv is not None and conv.messages[-1] == CHECK_RESULTS and conv.run_count == 2
    assert outcome.kind is OutcomeKind.finished
    assert outcome.summary == "Created lib/ first; tests pass now."


async def test_a_finish_on_its_own_is_taken_as_it_is(session: OpenHandsSession) -> None:
    outcome = await play(session, [([step("npm test", "r1"), finish("Done.", "r2")], "finished")])
    conv = ScriptedConversation.last
    assert conv is not None and conv.run_count == 1 and CHECK_RESULTS not in conv.messages
    assert outcome.kind is OutcomeKind.finished and outcome.summary == "Done."


async def test_a_check_run_that_never_confirms_is_unverified_not_finished(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step("x", "r1"), finish("All good.", "r1")], "finished"),
        ([step(f"look {i}", f"s{i}") for i in range(CHECK_STEPS + 3)], "hang"),
    ]
    outcome = await asyncio.wait_for(play(session, runs), 10)
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == "unverified_finish"


# --- One model response with far too many actions (harness eval: the same command 146 times) ----------------------


def runaway(response: str) -> list[object]:
    return [step("ls", response) for _ in range(MAX_ACTIONS_PER_RESPONSE + 30)]


async def test_a_runaway_response_is_stopped_and_the_agent_continues_one_step_at_a_time(
    session: OpenHandsSession,
) -> None:
    runs: list[Run] = [(runaway("r1"), "hang"), ([step("ls", "r2"), finish("Done.", "r3")], "finished")]
    outcome = await asyncio.wait_for(play(session, runs), 10)
    conv = ScriptedConversation.last
    assert conv is not None and ONE_STEP_AT_A_TIME in conv.messages and conv.run_count == 2
    assert outcome.kind is OutcomeKind.finished and outcome.summary == "Done."
    assert outcome.iterations is not None and outcome.iterations < MAX_ACTIONS_PER_RESPONSE + 5


async def test_a_second_runaway_ends_the_run(session: OpenHandsSession) -> None:
    runs: list[Run] = [(runaway("r1"), "hang"), (runaway("r2"), "hang")]
    outcome = await asyncio.wait_for(play(session, runs), 10)
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == "runaway_actions"


# --- A change task that ends on a plain reply, without the finish tool (review finding) ----------------------------


async def test_a_change_task_that_stops_on_a_plain_reply_is_reminded_and_continues(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step("edit src/pricing.js", "r1"), agent_message("Now I'll update the tests.")], "finished"),
        (
            [step("edit tests/pricing.test.js", "r2"), step("npm test", "r3"), finish("Added codes and tests.", "r4")],
            "finished",
        ),
    ]
    outcome = await play(session, runs, require_finish=True)
    conv = ScriptedConversation.last
    assert conv is not None and conv.messages[-1] == NO_FINISH and conv.run_count == 2
    assert outcome.kind is OutcomeKind.finished
    assert outcome.summary == "Added codes and tests."


async def test_after_one_reminder_a_plain_reply_is_taken_at_its_word(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step("edit", "r1"), agent_message("Done: added the endpoint.")], "finished"),
        ([agent_message("It is done; nothing else to change.")], "finished"),
    ]
    outcome = await play(session, runs, require_finish=True)
    conv = ScriptedConversation.last
    assert conv is not None and conv.run_count == 2 and conv.messages.count(NO_FINISH) == 1
    assert outcome.kind is OutcomeKind.finished
    assert outcome.summary == "It is done; nothing else to change."


async def test_a_finish_tool_needs_no_reminder(session: OpenHandsSession) -> None:
    outcome = await play(session, [([step("edit", "r1"), finish("Done.", "r2")], "finished")], require_finish=True)
    conv = ScriptedConversation.last
    assert conv is not None and conv.run_count == 1 and NO_FINISH not in conv.messages
    assert outcome.kind is OutcomeKind.finished


async def test_a_question_is_never_reminded(session: OpenHandsSession) -> None:
    outcome = await play(session, [([agent_message("## Overview")], "finished")])
    conv = ScriptedConversation.last
    assert conv is not None and conv.run_count == 1 and NO_FINISH not in conv.messages
    assert outcome.summary == "## Overview"


async def test_a_reminder_run_that_runs_out_of_steps_is_the_step_limit(session: OpenHandsSession) -> None:
    runs: list[Run] = [
        ([step("edit", "r1"), agent_message("Next I will run the tests.")], "finished"),
        ([step(f"work {i}", f"s{i}") for i in range(NO_FINISH_MIN_STEPS + 5)], "hang"),
    ]
    outcome = await asyncio.wait_for(play(session, runs, require_finish=True), 10)
    assert outcome.kind is OutcomeKind.max_iterations

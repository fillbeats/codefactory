from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from codefactory.acpmodel import Bridge, BridgeError, PromptOutcome, acp_model, create_app
from codefactory.acpmodel.client import AcpError, ReplyLimits, StalledError

TOOLS = [
    {"type": "function", "function": {"name": "terminal", "description": "Run", "parameters": {"type": "object"}}},
    {"type": "function", "function": {"name": "finish", "description": "Done", "parameters": {"type": "object"}}},
]


def call(name: str, args: dict[str, Any]) -> str:
    return f"<tool_call>{json.dumps({'name': name, 'arguments': args})}</tool_call>"


class FakeBackend:
    def __init__(self, replies: list[str] | Callable[[str, str], str]) -> None:
        self.replies = replies
        self.sessions: list[dict[str, Any]] = []
        self.prompts: list[tuple[str, str]] = []
        self.blocks: list[list[dict[str, Any]]] = []
        self.accepts_images = True
        self.closed: list[str] = []
        self.limits: list[ReplyLimits | None] = []
        self.fail_with: BaseException | None = None

    async def new_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
        session_id = f"s{len(self.sessions) + 1}"
        self.sessions.append({"id": session_id, "system": system_prompt, "model": model})
        return session_id

    async def prompt(
        self, session_id: str, text: Any, *, timeout_s: float, limits: ReplyLimits | None = None
    ) -> PromptOutcome:
        if not isinstance(text, str):  # content blocks: the text, with each image as <image:mime>
            self.blocks.append(text)
            text = "".join(b["text"] if b["type"] == "text" else f"<image:{b['mimeType']}>" for b in text)
        self.prompts.append((session_id, text))
        self.limits.append(limits)
        if self.fail_with is not None:
            raise self.fail_with
        reply = self.replies(session_id, text) if callable(self.replies) else self.replies.pop(0)
        return PromptOutcome(
            text=reply, stop_reason="end_turn", input_tokens=1, output_tokens=2, cached_read_tokens=3, cost_usd=0.5
        )

    async def close_session(self, session_id: str) -> None:
        self.closed.append(session_id)


def body(messages: list[dict[str, Any]], model: str = "acp-opus") -> dict[str, Any]:
    return {"model": model, "messages": messages, "tools": TOOLS}


START = [{"role": "system", "content": "You are an agent."}, {"role": "user", "content": "Fix it."}]


async def test_the_first_step_opens_a_session_and_later_steps_send_only_new_messages() -> None:
    backend = FakeBackend([f"Look.{call('terminal', {'command': 'ls'})}", f"Done.{call('finish', {'message': 'ok'})}"])
    bridge = Bridge(backend)
    first = await bridge.complete(body(START), tags="codefactory,task-t1,profile-x")
    reply = first["choices"][0]["message"]
    assert first["choices"][0]["finish_reason"] == "tool_calls"
    assert reply["tool_calls"][0]["function"]["name"] == "terminal"
    assert backend.sessions[0]["model"] == "opus"
    assert "You are an agent." in backend.sessions[0]["system"]
    assert backend.prompts[0][1] == "[user]\nFix it."

    # The agent echoes the reply (with its own ids) and adds the tool result.
    echoed = {**reply, "tool_calls": [{**reply["tool_calls"][0], "id": "renamed"}]}
    history = [*START, echoed, {"role": "tool", "tool_call_id": "renamed", "name": "terminal", "content": "a.txt"}]
    second = await bridge.complete(body(history), tags="task-t1")
    assert second["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "finish"
    assert len(backend.sessions) == 1
    assert backend.prompts[1] == ("s1", "[tool_result id=renamed name=terminal]\na.txt")
    stats = bridge.stats["t1"]
    assert (stats.requests, stats.new_sessions, stats.continued, stats.tool_calls) == (2, 1, 1, 2)
    assert stats.cost_usd == 1.0
    assert second["usage"] == {
        "prompt_tokens": 4,
        "completion_tokens": 2,
        "total_tokens": 6,
        "prompt_tokens_details": {"cached_tokens": 3},
        "cost": 0.5,  # what the ACP agent reported: the SDK's budget limit reads it
    }


async def test_a_rewritten_history_starts_a_new_session_with_the_whole_transcript() -> None:
    backend = FakeBackend(lambda _s, _t: call("terminal", {"command": "ls"}))
    bridge = Bridge(backend)
    reply = (await bridge.complete(body(START)))["choices"][0]["message"]
    condensed = [START[0], {"role": "user", "content": "Summary of earlier steps."}, reply]
    condensed.append({"role": "tool", "tool_call_id": "x", "name": "terminal", "content": "out"})
    await bridge.complete(body(condensed))
    assert len(backend.sessions) == 2
    assert backend.prompts[1][1].startswith("[user]\nSummary of earlier steps.\n\n[assistant]\n<tool_call>")


async def test_a_session_is_not_shared_by_two_models() -> None:
    backend = FakeBackend(lambda _s, _t: "ok")
    bridge = Bridge(backend)
    reply = (await bridge.complete(body(START)))["choices"][0]["message"]
    await bridge.complete(body([*START, reply, {"role": "user", "content": "more"}], model="acp-sonnet"))
    assert [s["model"] for s in backend.sessions] == ["opus", "sonnet"]


async def test_an_unusable_reply_is_corrected_in_the_same_session() -> None:
    backend = FakeBackend(["<tool_call>{oops}</tool_call>", call("finish", {"message": "ok"})])
    bridge = Bridge(backend)
    result = await bridge.complete(body(START), tags="task-t2")
    assert result["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "finish"
    assert backend.prompts[1][0] == "s1" and backend.prompts[1][1].startswith("[harness]")
    assert bridge.stats["t2"].corrections == 1
    assert bridge.stats["t2"].unusable_replies == 0


async def test_corrections_are_bounded_and_the_last_text_is_returned() -> None:
    backend = FakeBackend(lambda _s, _t: '<tool_call>{"name": "nope"}</tool_call>')
    bridge = Bridge(backend)
    result = await bridge.complete(body(START), tags="task-t3")
    assert len(backend.prompts) == 3
    assert result["choices"][0]["finish_reason"] == "stop"
    assert bridge.stats["t3"].unusable_replies == 1


async def test_a_failed_prompt_closes_its_session_and_maps_to_an_http_error() -> None:
    backend = FakeBackend([])
    backend.fail_with = AcpError("gone")
    bridge = Bridge(backend)
    with pytest.raises(BridgeError) as raised:
        await bridge.complete(body(START))
    assert raised.value.status == 502
    assert backend.closed == ["s1", "s2"], "asked once more in a fresh session, which failed too"
    assert bridge.stats["untagged"].retries == 1
    backend.fail_with = TimeoutError()
    with pytest.raises(BridgeError) as timed_out:
        await bridge.complete(body(START))
    assert timed_out.value.status == 504


async def test_old_sessions_are_closed_past_the_limit() -> None:
    backend = FakeBackend(lambda _s, _t: "ok")
    bridge = Bridge(backend, max_sessions=1)
    await bridge.complete(body([*START[:1], {"role": "user", "content": "one"}]))
    await bridge.complete(body([*START[:1], {"role": "user", "content": "two"}]))
    import asyncio

    await asyncio.sleep(0)
    assert backend.closed == ["s1"]


async def test_transcripts_are_written_per_task(tmp_path: Path) -> None:
    backend = FakeBackend(lambda _s, _t: call("terminal", {"command": "ls"}))
    bridge = Bridge(backend, transcripts=tmp_path)
    await bridge.complete(body(START), tags="task-abc")
    record = json.loads((tmp_path / "abc.jsonl").read_text().splitlines()[0])
    assert record["mode"] == "new" and record["tool_calls"] == ["terminal"]


def test_model_names() -> None:
    assert acp_model("openai/acp-opus") == "opus"
    assert acp_model("acp-default") is None
    assert acp_model("acp-claude-opus-5-5") == "claude-opus-5-5"


async def test_http_surface_needs_the_key_and_streams() -> None:
    backend = FakeBackend(lambda _s, _t: f"Hi.{call('terminal', {'command': 'ls'})}")
    app = create_app(Bridge(backend), api_key="k1")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        assert (await client.post("/v1/chat/completions", json=body(START))).status_code == 401
        auth = {"Authorization": "Bearer k1", "X-Vizhi-Tags": "task-h1"}
        plain = await client.post("/v1/chat/completions", json=body(START), headers=auth)
        assert plain.status_code == 200 and plain.json()["object"] == "chat.completion"
        streamed = await client.post("/v1/chat/completions", json={**body(START), "stream": True}, headers=auth)
        events = [line[6:] for line in streamed.text.splitlines() if line.startswith("data: ")]
        assert events[-1] == "[DONE]"
        first = json.loads(events[0])
        assert first["choices"][0]["delta"]["tool_calls"][0]["index"] == 0
        assert json.loads(events[1])["usage"]["completion_tokens"] == 2
        assert (await client.post("/v1/chat/completions", content=b"[]", headers=auth)).status_code == 400
        models = await client.get("/v1/models", headers=auth)
        assert "acp-opus" in [m["id"] for m in models.json()["data"]]
        stats = await client.get("/stats", headers=auth)
        assert stats.json()["h1"]["requests"] == 2


async def test_every_reply_is_limited_and_repeated_calls_run_once() -> None:
    # Harness eval: one reply repeated the same command 146 times (42k tokens, 269 s), and all of them ran.
    same = call("terminal", {"command": "ls"})
    backend = FakeBackend([same * 146])
    bridge = Bridge(backend)
    result = await bridge.complete(body(START), tags="task-run")
    assert [c["function"]["name"] for c in result["choices"][0]["message"]["tool_calls"]] == ["terminal"]
    assert backend.limits == [ReplyLimits()]


async def test_the_model_hears_which_calls_did_not_run() -> None:
    """Review finding: capped calls and a finish next to other calls were dropped silently. The model's own session
    still held its reply, so it believed all 11 files existed, or that it had already finished."""
    many = "".join(call("terminal", {"command": f"touch f{i}"}) for i in range(11))
    backend = FakeBackend(
        [many, f"Checked.{call('terminal', {'command': 'ls'})}{call('finish', {'message': 'ok'})}", "x"]
    )
    bridge = Bridge(backend)
    first = (await bridge.complete(body(START), tags="task-n"))["choices"][0]["message"]
    assert len(first["tool_calls"]) == 8
    results = [
        {"role": "tool", "tool_call_id": c["id"], "name": "terminal", "content": ""} for c in first["tool_calls"]
    ]
    history = [*START, first, *results]
    second = (await bridge.complete(body(history), tags="task-n"))["choices"][0]["message"]
    prompt = backend.prompts[1][1]
    assert prompt.startswith("[harness]\n- Only the first 8 calls of your last reply ran; these did NOT run:")
    assert "touch f8" in prompt and "touch f10" in prompt and "touch f7" not in prompt
    assert [c["function"]["name"] for c in second["tool_calls"]] == ["terminal"]  # the finish was dropped
    third_history = [
        *history,
        second,
        {"role": "tool", "tool_call_id": second["tool_calls"][0]["id"], "name": "terminal", "content": "f0"},
    ]
    await bridge.complete(body(third_history), tags="task-n")
    assert "Your finish call did NOT run" in backend.prompts[2][1]
    assert "Only the first 8" not in backend.prompts[2][1]  # each note is told once
    assert bridge.stats["n"].calls_not_run == 2


async def test_a_reply_that_ran_as_written_carries_no_note() -> None:
    backend = FakeBackend([call("terminal", {"command": "ls"}), call("finish", {"message": "ok"})])
    bridge = Bridge(backend)
    first = (await bridge.complete(body(START)))["choices"][0]["message"]
    history = [
        *START,
        first,
        {"role": "tool", "tool_call_id": first["tool_calls"][0]["id"], "name": "terminal", "content": "a"},
    ]
    await bridge.complete(body(history))
    assert "[harness]" not in backend.prompts[1][1]


async def test_a_usage_limit_is_a_429_with_the_wait_and_other_failures_a_502() -> None:
    backend = FakeBackend(["unused"])
    backend.fail_with = AcpError("Free usage limit reached.", -32603, status=429, retry_after_s=4003.0)
    bridge = Bridge(backend)
    with pytest.raises(BridgeError) as limited:
        await bridge.complete(body(START))
    assert limited.value.status == 429 and limited.value.code == "rate_limited"
    assert "about 67 min" in str(limited.value)
    backend.fail_with = AcpError("the ACP agent started a tool call of its own (read); refused")
    with pytest.raises(BridgeError) as broken:
        await bridge.complete(body(START))
    assert broken.value.status == 502


async def test_the_http_429_says_when_to_retry() -> None:
    """OpenCode's free limit: the wait was only in the message text ("Try again in about 75 min"), so neither the
    SDK's retry nor `cf doctor` could read it. Retry-After is the standard place."""
    backend = FakeBackend(["unused"])
    backend.fail_with = AcpError("Free usage limit reached.", -32603, status=429, retry_after_s=4003.2)
    app = create_app(Bridge(backend), api_key="k1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        limited = await client.post("/v1/chat/completions", json=body(START), headers={"Authorization": "Bearer k1"})
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "4004"
        assert limited.json()["error"]["code"] == "rate_limited"
        backend.fail_with = AcpError("Free usage limit reached.", -32603, status=429)  # no wait known
        unknown = await client.post("/v1/chat/completions", json=body(START), headers={"Authorization": "Bearer k1"})
        assert unknown.status_code == 429 and "retry-after" not in unknown.headers


async def test_an_unknown_model_is_reported_not_crashed() -> None:
    class NoSuchModel(FakeBackend):
        async def new_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
            raise AcpError("OpenCode has no model 'opus'; available: opencode/big-pickle")

    with pytest.raises(BridgeError) as caught:
        await Bridge(NoSuchModel([])).complete(body(START, model="acp-opus"))
    assert caught.value.status == 502 and "no model 'opus'" in str(caught.value)


async def test_a_screenshot_in_a_tool_result_reaches_the_model_as_an_image() -> None:
    backend = FakeBackend([call("terminal", {"command": "cf-preview http://localhost:3000"}), "Looks fine."])
    bridge = Bridge(backend)
    first = (await bridge.complete(body(START)))["choices"][0]["message"]
    shot = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/4AAQ"}}
    result = {
        "role": "tool",
        "tool_call_id": first["tool_calls"][0]["id"],
        "name": "terminal",
        "content": [{"type": "text", "text": "home-desktop.jpg"}, shot],
    }
    await bridge.complete(body([*START, first, result]))
    assert backend.blocks[-1][-1] == {"type": "image", "mimeType": "image/jpeg", "data": "/9j/4AAQ"}
    assert "/9j/4AAQ" not in backend.prompts[-1][1]  # the transcript text never holds image data


async def test_a_tool_of_the_agents_own_is_answered_with_a_correction() -> None:
    """Codex starts its own apply_patch now and then: the client cancels it, the bridge asks for the call as text."""
    backend = FakeBackend(["unused"])
    replies = [("I'll edit it.", "apply_patch"), (call("terminal", {"command": "ls"}), None)]

    async def prompt(
        session_id: str, text: Any, *, timeout_s: float, limits: ReplyLimits | None = None
    ) -> PromptOutcome:
        backend.prompts.append((session_id, text if isinstance(text, str) else "<blocks>"))
        reply, tool = replies.pop(0)
        return PromptOutcome(text=reply, stop_reason="cancelled" if tool else "end_turn", tool_attempt=tool)

    backend.prompt = prompt  # type: ignore[method-assign]
    bridge = Bridge(backend)
    message = (await bridge.complete(body(START, model="gpt-6-luna"), tags="task-t1"))["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["name"] == "terminal"
    assert "tool of your own (apply_patch)" in backend.prompts[1][1]
    assert bridge.stats["t1"].own_tools == 1 and bridge.stats["t1"].corrections == 1


async def test_an_agent_that_keeps_using_its_own_tool_fails_the_request() -> None:
    backend = FakeBackend(["unused"])

    async def prompt(
        session_id: str, text: Any, *, timeout_s: float, limits: ReplyLimits | None = None
    ) -> PromptOutcome:
        return PromptOutcome(text="", stop_reason="cancelled", tool_attempt="apply_patch")

    backend.prompt = prompt  # type: ignore[method-assign]
    with pytest.raises(BridgeError) as caught:
        await Bridge(backend).complete(body(START))
    assert caught.value.status == 502 and "apply_patch" in str(caught.value)
    assert backend.closed  # the session is not kept


async def test_a_codex_reply_saying_a_listed_tool_is_unavailable_is_asked_again_with_an_example() -> None:
    """Codex's model knows only its own function tools: it answered "the terminal tool isn't available" now and then,
    and made the call once shown how to write it."""
    backend = FakeBackend(
        ["I couldn’t run `ls`: the terminal tool isn’t available in this session.", call("terminal", {"command": "ls"})]
    )
    backend.kind = "codex"  # type: ignore[attr-defined]
    message = (await Bridge(backend).complete(body(START)))["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["name"] == "terminal"
    assert '"name": "terminal"' in backend.prompts[1][1] and "harness tools" in backend.prompts[1][1]
    again = FakeBackend(["I couldn’t run the terminal command in this interface.", call("terminal", {"command": "ls"})])
    again.kind = "codex"  # type: ignore[attr-defined]
    assert (await Bridge(again).complete(body(START)))["choices"][0]["message"]["tool_calls"]


async def test_claude_saying_it_cannot_use_a_tool_is_its_answer() -> None:
    backend = FakeBackend(["I can't use the terminal tool for that: it needs your password."])
    message = (await Bridge(backend).complete(body(START)))["choices"][0]["message"]
    assert "password" in message["content"] and len(backend.prompts) == 1


@pytest.mark.parametrize(
    "failure", [AcpError("Query closed before response received"), StalledError("no reply for 120 s")]
)
async def test_a_failed_reply_is_asked_again_in_a_fresh_session_with_the_whole_history(failure: Exception) -> None:
    """The agent's query closed (502) or hung: instead of failing the agent's step, a new session gets the history."""
    backend = FakeBackend(lambda _s, _t: call("terminal", {"command": "ls"}))
    bridge = Bridge(backend)
    first = (await bridge.complete(body(START)))["choices"][0]["message"]  # s1, remembered
    call_id = first["tool_calls"][0]["id"]
    history = [*START, first, {"role": "tool", "tool_call_id": call_id, "name": "terminal", "content": "file.txt"}]
    real = backend.prompt
    failed: list[str] = []

    async def flaky(session_id: str, text: Any, **kw: Any) -> PromptOutcome:
        if not failed:
            failed.append(session_id)
            raise failure
        return await real(session_id, text, **kw)

    backend.prompt = flaky  # type: ignore[method-assign]
    reply = await bridge.complete(body(history))
    assert reply["choices"][0]["message"]["tool_calls"], "the step got its answer"
    assert failed == ["s1"] and "s1" in backend.closed
    assert backend.prompts[-1][0] == "s2" and "Fix it." in backend.prompts[-1][1], "the fresh session got it all"
    assert bridge.stats["untagged"].retries == 1


@pytest.mark.parametrize(
    "text",
    [
        "I couldn't start the preview because this session does not expose the repository terminal or the `cf-live` / "
        "`cf-preview` tools required by the task.",
        "Please run this task in a session where those tools are available.",
        "I have no terminal access here, so I can't install anything.",
        "This environment doesn't provide a shell.",
    ],
)
def test_more_ways_of_saying_the_tools_are_missing_are_caught(text: str) -> None:
    """A run_app task on Codex answered with no tool call at all, in words the check did not know."""
    from codefactory.acpmodel.bridge import denied_tools_errors
    from codefactory.acpmodel.protocol import ParsedReply

    assert denied_tools_errors(ParsedReply(content=text), TOOLS)


def test_a_normal_answer_is_not_taken_for_a_missing_tool() -> None:
    from codefactory.acpmodel.bridge import denied_tools_errors
    from codefactory.acpmodel.protocol import ParsedReply

    for text in ("The app runs on port 3000; open /login.", "The README does not mention tests, so I added none."):
        assert denied_tools_errors(ParsedReply(content=text), TOOLS) == []


class BigBackend(FakeBackend):
    """Replies whose context is ``context`` tokens; /compact is answered like Claude Code does (end_turn)."""

    def __init__(self, context: int, *, fail_compact: bool = False) -> None:
        super().__init__(lambda _s, _t: call("terminal", {"command": "ls"}))
        self.context = context
        self.fail_compact = fail_compact

    async def prompt(
        self, session_id: str, text: Any, *, timeout_s: float, limits: ReplyLimits | None = None
    ) -> PromptOutcome:
        if text == "/compact":
            self.prompts.append((session_id, text))
            if self.fail_compact:
                raise AcpError("compaction failed")
            return PromptOutcome(text="", stop_reason="end_turn", cached_read_tokens=self.context, cost_usd=0.2)
        out = await super().prompt(session_id, text, timeout_s=timeout_s, limits=limits)
        return PromptOutcome(
            text=out.text, stop_reason="end_turn", cached_read_tokens=self.context, output_tokens=10, cost_usd=0.5
        )


def next_step(messages: list[dict[str, Any]], reply: dict[str, Any], n: int) -> list[dict[str, Any]]:
    message = reply["choices"][0]["message"]
    call_id = message["tool_calls"][0]["id"]
    return [*messages, message, {"role": "tool", "tool_call_id": call_id, "name": "terminal", "content": f"out {n}"}]


async def test_a_large_session_is_compacted_in_the_background_and_its_cost_is_counted() -> None:
    """D-43: phases re-read 180–205k tokens every step; past compact_at the session is compacted (/compact) while the
    agent's command runs, and the next step continues the same, now small, session."""
    backend = BigBackend(context=150_000)
    bridge = Bridge(backend, compact_at_tokens=110_000)
    first = await bridge.complete(body(START))
    await asyncio.sleep(0)
    assert backend.prompts[-1] == ("s1", "/compact")
    second = await bridge.complete(body(next_step(START, first, 1)))
    assert [p[0] for p in backend.prompts] == ["s1", "s1", "s1"], "the same session goes on"
    assert second["usage"]["cost"] == pytest.approx(0.7), "the compaction's cost is counted with the next reply"
    assert bridge.stats["untagged"].compactions == 2


async def test_small_sessions_and_other_agents_are_not_compacted() -> None:
    backend = BigBackend(context=20_000)
    await Bridge(backend, compact_at_tokens=110_000).complete(body(START))
    big = BigBackend(context=200_000)
    big.kind = "codex"  # type: ignore[attr-defined]
    await Bridge(big, compact_at_tokens=110_000).complete(body(START))
    off = BigBackend(context=200_000)
    await Bridge(off, compact_at_tokens=0).complete(body(START))
    await asyncio.sleep(0)
    assert all(p[1] != "/compact" for b in (backend, big, off) for p in b.prompts)


async def test_a_failed_compaction_falls_back_to_a_new_session() -> None:
    backend = BigBackend(context=150_000, fail_compact=True)
    bridge = Bridge(backend, compact_at_tokens=110_000)
    first = await bridge.complete(body(START))
    reply = await bridge.complete(body(next_step(START, first, 1)))
    assert reply["choices"][0]["message"]["tool_calls"]
    assert "s1" in backend.closed and backend.prompts[-1][0] == "s2"


def superfill_turns(new_memory: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Turn 1 as the model saw it (text, a tool call, its result, then the answer), and turn 2 as Superfill rebuilds
    it from what it stored: a new system message (another recalled memory), no tool messages, and the turn's text as
    one assistant message."""
    system1 = "You are Superfill.\nThe current date is 25 December 2026.\nMemory: likes short answers."
    turn1 = [{"role": "system", "content": system1}, {"role": "user", "content": "what repos do i have"}]
    system2 = system1 + f"\nMemory: {new_memory}"
    turn2 = [
        {"role": "system", "content": system2},
        {"role": "user", "content": "what repos do i have"},
        {"role": "assistant", "content": "Checking your repositories.\n\nYou have **3** repositories."},
        {"role": "user", "content": "what is in vedo"},
    ]
    return turn1, turn2


async def test_a_chats_next_turn_continues_its_session_with_only_the_new_message() -> None:
    """81 of 109 Superfill chat calls replayed the whole conversation into a new session (about $9 of cache writes a
    day): its system message changed every turn and it stores no tool messages. The turn now continues."""
    replies = [
        "Checking your repositories.\n" + call("terminal", {"command": "gh repo list"}),
        "You have **3** repositories.",
        "vedo is a Next.js app.",
    ]
    backend = FakeBackend(replies)
    bridge = Bridge(backend)
    turn1, turn2 = superfill_turns("works on the vedo app")
    first = await bridge.complete(body(turn1), conversation="chat-1")
    await bridge.complete(body(next_step(turn1, first, 1)), conversation="chat-1")
    third = await bridge.complete(body(turn2), conversation="chat-1")

    assert third["choices"][0]["message"]["content"] == "vedo is a Next.js app."
    assert [p[0] for p in backend.prompts] == ["s1", "s1", "s1"] and len(backend.sessions) == 1
    sent = backend.prompts[-1][1]
    assert "what is in vedo" in sent and "what repos do i have" not in sent, "only the new message"
    assert "[context update" in sent and "works on the vedo app" in sent and "25 December" not in sent
    assert bridge.stats["untagged"].chat_continued == 1


@pytest.mark.parametrize(("mine", "theirs"), [("chat-a", "chat-b"), (None, None), ("chat-a", None)])
async def test_two_people_who_say_the_same_never_share_a_session(mine: str | None, theirs: str | None) -> None:
    """A session holds its first system message: the first person's memories. The second person's turn, equal in
    every visible word, must not continue there."""
    backend = FakeBackend(["Hello!", "Hello!", "They like tea."])
    bridge = Bridge(backend)

    def chat(memory: str, *more: dict[str, Any]) -> dict[str, Any]:
        return body([{"role": "system", "content": f"Memory: {memory}"}, {"role": "user", "content": "hi"}, *more])

    await bridge.complete(chat("Ann's salary is 90k"), conversation=mine)
    await bridge.complete(chat("Bob likes tea"), conversation=theirs)
    again = [{"role": "assistant", "content": "Hello!"}, {"role": "user", "content": "what do you know about me?"}]
    await bridge.complete(chat("Bob likes tea and cake", *again), conversation=theirs)
    anns = backend.prompts[0][0]
    assert backend.prompts[-1][0] != anns
    assert not any("90k" in s["system"] for s in backend.sessions if s["id"] == backend.prompts[-1][0])


async def test_a_task_never_continues_another_tasks_session() -> None:
    backend = FakeBackend(["Done.", "Done."])
    bridge = Bridge(backend)
    first = await bridge.complete(body(START), tags="codefactory,task-1")
    more = [*START, first["choices"][0]["message"], {"role": "user", "content": "And now?"}]
    await bridge.complete(body(more), tags="codefactory,task-2")
    assert [p[0] for p in backend.prompts] == ["s1", "s2"]


async def test_a_chat_turn_with_a_large_system_change_or_another_model_starts_fresh() -> None:
    backend = FakeBackend(["Hello.", "Hi again."])
    bridge = Bridge(backend)
    turn1, _ = superfill_turns("x")
    await bridge.complete(body(turn1), conversation="chat-1")
    huge = [{"role": "system", "content": "\n".join(f"fact {i} " + "x" * 80 for i in range(200))},
            turn1[1], {"role": "assistant", "content": "Hello."}, {"role": "user", "content": "and now?"}]  # fmt: skip
    await bridge.complete(body(huge), conversation="chat-1")
    assert len(backend.sessions) == 2, "too much changed to send as a note"

    other = FakeBackend(["Hello.", "Hi again."])
    bridge = Bridge(other)
    await bridge.complete(body(turn1, model="acp-sonnet"), conversation="chat-1")
    nxt = [turn1[0], turn1[1], {"role": "assistant", "content": "Hello."}, {"role": "user", "content": "and now?"}]
    await bridge.complete(body(nxt, model="acp-opus"), conversation="chat-1")
    assert len(other.sessions) == 2, "a session belongs to one model"


async def test_a_usage_limit_notice_is_a_429_not_an_answer() -> None:
    """Antigravity answered "⚠ Individual quota reached" as its reply; two tasks then "finished without changing
    anything". The notice is now the model's usage limit (429, with when it resets)."""
    backend = FakeBackend(
        ["⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 157h1m50s."]
    )
    with pytest.raises(BridgeError) as limited:
        await Bridge(backend).complete(body(START))
    assert limited.value.status == 429 and limited.value.code == "rate_limited"
    assert limited.value.retry_after_s == 157 * 3600 + 60 + 50
    assert "157 h" in str(limited.value) and "another model" in str(limited.value)


async def test_an_answer_about_limits_is_still_an_answer() -> None:
    long_answer = "The API has a rate limit reached only under load; " + "details " * 80
    for text in ("We should add a usage limit to the API.", long_answer):
        reply = await Bridge(FakeBackend([text])).complete(body(START))
        assert reply["choices"][0]["message"]["content"] == text.strip()


def refusing() -> FakeBackend:
    backend = FakeBackend([])
    said = "API Error: Opus's safeguards flagged this message (https://www.anthropic.com/legal/aup)."

    async def refuse(session_id: str, text: Any, **_: Any) -> PromptOutcome:
        backend.prompts.append((session_id, str(text)))
        return PromptOutcome(text=said, stop_reason="refusal")

    backend.prompt = refuse  # type: ignore[method-assign]
    return backend


async def test_a_refusal_is_an_error_and_not_the_models_answer() -> None:
    """The agent's notice about a refusal came through as the reply: the task then ended well, with an "API Error" as
    its summary. It is not asked again, and its session is not used any more."""
    backend = refusing()
    with pytest.raises(BridgeError) as caught:
        await Bridge(backend).complete(body(START))
    assert (caught.value.status, caught.value.code) == (400, "content_policy_violation")
    assert len(backend.prompts) == 1 and backend.closed == ["s1"]


def test_the_agents_client_knows_the_bridges_refusal() -> None:
    """Over real HTTP with the client the agent uses: it must arrive as a refusal (``model_refused`` in the task), not
    as a broken gateway, and must not be tried again."""
    import socket
    import threading

    import uvicorn
    from openhands.sdk.llm import Message, TextContent
    from openhands.sdk.llm.exceptions import LLMContentPolicyViolationError
    from pydantic import SecretStr

    from codefactory.agent.llm import build_llm
    from codefactory.contracts import AgentProfile, ModelRef

    backend = refusing()
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = uvicorn.Server(
        # Its own log settings would stay for every test after this one.
        uvicorn.Config(create_app(Bridge(backend), api_key="k1"), host="127.0.0.1", port=port, log_config=None)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            assert thread.is_alive()
        profile = AgentProfile(name="p", model=ModelRef(model="acp-opus"))
        llm = build_llm(profile, task_id="t", base_url=f"http://127.0.0.1:{port}", api_key=SecretStr("k1"))
        with pytest.raises(LLMContentPolicyViolationError):
            llm.completion([Message(role="user", content=[TextContent(text="hi")])])  # pyright: ignore[reportUnknownMemberType]
    finally:
        server.should_exit = True
        thread.join(10)
    assert len(backend.prompts) == 1


async def test_the_model_stops_when_the_caller_hangs_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task cancelled while the model thought left it thinking, at the expense of the login behind the bridge."""
    from codefactory.acpmodel import app as app_module

    monkeypatch.setattr(app_module, "HUNG_UP_CHECK_S", 0.02)
    backend = FakeBackend([])
    stopped = asyncio.Event()

    async def think(session_id: str, text: Any, **_: Any) -> PromptOutcome:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.set()
            raise
        raise AssertionError

    backend.prompt = think  # type: ignore[method-assign]
    raw = json.dumps(body(START)).encode()
    inbox = [{"type": "http.request", "body": raw, "more_body": False}]
    sent: list[Any] = []
    gone = asyncio.Event()

    async def receive() -> Any:
        if inbox:
            return inbox.pop(0)
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer k1")],
    }
    asyncio.get_running_loop().call_later(0.1, gone.set)
    await asyncio.wait_for(create_app(Bridge(backend), api_key="k1")(scope, receive, send), 5)
    assert stopped.is_set() and backend.closed == ["s1"]
    assert sent[0]["status"] == 499

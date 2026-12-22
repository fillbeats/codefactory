from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from codefactory.acpmodel import Bridge, BridgeError, PromptOutcome, acp_model, create_app
from codefactory.acpmodel.client import AcpError, ReplyLimits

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
    assert backend.closed == ["s1"]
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

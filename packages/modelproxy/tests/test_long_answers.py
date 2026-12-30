"""Answers the model needs long for. A user's machine calls the model over the internet, where a connection that says
nothing for a minute is often broken off."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from codefactory.contracts import AgentProfile, ModelRef
from codefactory.modelproxy import ModelGrants, ModelProxyApp, ModelProxyServer, Upstream
from codefactory.modelproxy import app as app_module

KEY = "vizhi-real-key-for-tests-7c1d"
MODEL = ModelRef(model="qwen-coder", input_cost_per_mtok=1.0, output_cost_per_mtok=2.0)
ANSWER: dict[str, Any] = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "qwen-coder",
    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
    "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
}
Answer = Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]


class World:
    def __init__(self, answer: Answer) -> None:
        self.grants = ModelGrants(
            public_base_url="http://proxy", upstream_for=lambda _: Upstream("https://vizhi.example", SecretStr(KEY))
        )
        self.app = ModelProxyApp(self.grants, transport=httpx.MockTransport(answer))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app.asgi), base_url="http://proxy")
        self.token = self.grants.grant(task_id="t", owner="u", model=MODEL, budget_usd=1.0).api_key.get_secret_value()

    async def chat(self) -> httpx.Response:
        body = {"model": MODEL.model, "messages": [{"role": "user", "content": "x"}]}
        headers = {"Authorization": f"Bearer {self.token}"}
        return await self.client.post("/v1/chat/completions", json=body, headers=headers)

    def spent(self) -> float:
        state = self.grants.get("t")
        assert state is not None
        return state.spent_usd


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[[Answer], World]]:
    monkeypatch.setattr(app_module, "KEEP_ALIVE_S", 0.05)
    monkeypatch.setattr(app_module, "OVER_CHECK_S", 0.02)
    made: list[World] = []

    def make(answer: Answer) -> World:
        made.append(World(answer))
        return made[-1]

    yield make
    for each in made:
        await each.client.aclose()
        await each.app.aclose()


def after(seconds: float, status: int = 200, body: dict[str, Any] | None = None) -> Answer:
    async def answer(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(seconds)
        return httpx.Response(status, json=ANSWER if body is None else body)

    return answer


async def test_a_long_answer_says_something_until_it_is_there(world: Callable[[Answer], World]) -> None:
    rig = world(after(0.3))
    response = await rig.chat()
    assert response.status_code == 200 and response.headers["content-type"] == "application/json"
    assert response.content.startswith(b"   ") and response.json() == ANSWER
    assert response.headers["x-accel-buffering"] == "no"
    assert rig.spent() == pytest.approx(0.002)
    assert (await rig.chat()).status_code == 200, "its slot is free again"


async def test_a_quick_answer_and_a_quick_error_keep_their_status(world: Callable[[Answer], World]) -> None:
    assert (await world(after(0)).chat()).content.startswith(b"{")
    error = await world(after(0, 429, {"error": {"message": "slow down", "code": "rate_limited"}})).chat()
    assert error.status_code == 429 and error.json()["error"]["code"] == "rate_limited"


async def test_an_error_after_a_long_wait_says_its_status_in_the_body(world: Callable[[Answer], World]) -> None:
    told = {"error": {"message": f"key {KEY} is over its limit", "type": "rate_limited", "code": "rate_limited"}}
    response = await world(after(0.2, 429, told)).chat()
    assert response.status_code == 200
    error = response.json()["error"]
    assert error == {"message": "key [REDACTED] is over its limit", "type": "rate_limited", "code": 429}


@pytest.mark.parametrize("body", ["[1]", '{"error": "no"}', "<html>", ""])
async def test_an_odd_late_error_is_still_one(world: Callable[[Answer], World], body: str) -> None:
    async def answer(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return httpx.Response(503, text=body)

    error = (await world(answer).chat()).json()["error"]
    assert error["code"] == 503 and error["message"]


async def test_a_model_that_does_not_answer_in_time_is_not_an_unreachable_one(
    world: Callable[[Answer], World],
) -> None:
    async def answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    response = await world(answer).chat()
    assert response.status_code == 504 and "in time" in response.json()["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
async def test_the_model_stops_when_the_task_ends(world: Callable[[Answer], World], stream: bool) -> None:
    """A cancelled task left the model at work to the end of its answer, up to ten minutes, for nobody."""
    stopped = asyncio.Event()

    async def answer(_: httpx.Request) -> httpx.Response:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return httpx.Response(200, json=ANSWER)

    rig = world(answer)
    body: dict[str, Any] = {"model": MODEL.model, "messages": [], "stream": stream}
    calling = asyncio.create_task(
        rig.client.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {rig.token}"})
    )
    await asyncio.sleep(0.02)
    rig.grants.revoke("t")
    response = await asyncio.wait_for(calling, 5)
    assert stopped.is_set() and "error" in response.json()


async def test_a_caller_that_hangs_up_still_pays(world: Callable[[Answer], World]) -> None:
    """Else a sandbox could have any number of answers made, and hang up just before each is there."""
    rig = world(after(0.2))
    calling = asyncio.create_task(rig.chat())
    await asyncio.sleep(0.1)
    calling.cancel()
    await asyncio.wait({calling})
    assert rig.spent() == 0
    await asyncio.sleep(0.3)
    assert rig.spent() == pytest.approx(0.002)


async def test_the_agents_client_reads_a_long_answer_and_a_late_error(world: Callable[[Answer], World]) -> None:
    """Over real HTTP, with the client the agent uses."""
    from openhands.sdk.llm import Message, TextContent
    from openhands.sdk.llm.exceptions import LLMTimeoutError

    from codefactory.agent.llm import build_llm

    answers = [after(0.2), after(0.2, 504, {"error": {"message": "not in time", "type": "x", "code": "x"}})]

    async def answer(request: httpx.Request) -> httpx.Response:
        return await answers.pop(0)(request)

    rig = world(answer)
    server = ModelProxyServer(rig.app, host="127.0.0.1", port=0)
    await server.start()
    try:
        profile = AgentProfile(name="p", model=MODEL)
        url = f"http://127.0.0.1:{server.port}"
        llm = build_llm(profile, task_id="t", base_url=url, api_key=SecretStr(rig.token))
        llm = llm.model_copy(update={"num_retries": 0})
        ask = [Message(role="user", content=[TextContent(text="hi")])]
        said = await asyncio.to_thread(llm.completion, ask)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        assert json.loads(said.message.model_dump_json())["content"][0]["text"] == "hi"
        with pytest.raises(LLMTimeoutError):
            await asyncio.to_thread(llm.completion, ask)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    finally:
        await server.stop()

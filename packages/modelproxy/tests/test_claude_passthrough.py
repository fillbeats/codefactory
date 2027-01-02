"""The pass-through for Claude Code as a task's agent (D-104): what a pass gets, and what it never does."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError
from codefactory.modelproxy import ClaudeAuth, ClaudeGrant, ClaudePassthrough

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"
REAL = "the-real-credential-" + "x" * 32
MODEL = ModelRef(model="claude-sonnet-5-6", input_cost_per_mtok=2.0, output_cost_per_mtok=10.0)
ASK: dict[str, Any] = {"model": "claude-sonnet-5-6", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
USAGE = {
    "input_tokens": 1000,
    "cache_read_input_tokens": 10_000,
    "cache_creation_input_tokens": 2000,
    "output_tokens": 1,
}


def sse(*events: dict[str, Any]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


ANSWER = sse(
    {"type": "message_start", "message": {"usage": USAGE}},
    {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 500}},
)
# 1000 + 2000 written at the 1-hour price + 10000 read at a tenth = 6000 input tokens, and 500 out
COST = 6000 * 2.0 / 1e6 + 500 * 10.0 / 1e6


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def streamed() -> AsyncIterator[bytes]:
    yield ANSWER[:50]
    yield ANSWER[50:]


class Anthropic:
    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        headers = {"content-type": "text/event-stream", "set-cookie": "a=b"}
        return httpx.Response(200, headers=headers, content=streamed())  # as from the network: not read yet


Start = Callable[..., Any]


def added(tool: dict[str, Any]) -> dict[str, Any]:
    return {"role": "system", "content": [{"type": "tool_addition", "tool": tool}]}


@pytest.fixture
async def start() -> AsyncIterator[Start]:
    made: list[ClaudePassthrough] = []

    async def make(
        auth: ClaudeAuth = "api_key", budget: float | None = 1.0
    ) -> tuple[ClaudePassthrough, Anthropic, ClaudeGrant, httpx.AsyncClient]:
        upstream, port = Anthropic(), free_port()
        access = ClaudePassthrough(
            credential=SecretStr(REAL),
            auth=auth,
            public_base_url=f"http://127.0.0.1:{port}",
            host="127.0.0.1",
            port=port,
            transport=httpx.MockTransport(upstream),
        )
        grant = await access.grant(task_id=TASK, owner="u", model=MODEL, budget_usd=budget)
        made.append(access)
        client = httpx.AsyncClient(base_url=grant.base_url, trust_env=False)
        return access, upstream, grant, client

    yield make
    for access in made:
        await access.revoke(TASK)


def bearer(grant: ClaudeGrant) -> dict[str, str]:
    return {"authorization": f"Bearer {grant.api_key.get_secret_value()}"}


@pytest.mark.parametrize("auth", ["api_key", "subscription"])
async def test_the_pass_is_swapped_for_the_real_credential(start: Start, auth: ClaudeAuth) -> None:
    _, upstream, grant, client = await start(auth)
    sent = bearer(grant) if auth == "subscription" else {"x-api-key": grant.api_key.get_secret_value()}
    beta = "oauth-2025-04-20,effort-2025-11-24"
    headers = {
        **sent,
        "anthropic-beta": f"{beta}, inline-tools-2026-09-15,context-1m-2025-08-07",
        "cookie": "c=1",
        "x-forwarded-for": "10.0.0.1",
    }
    async with client:
        answer = await client.post("/v1/messages?beta=true", json=ASK, headers=headers)
    assert answer.status_code == 200 and answer.content == ANSWER
    assert "set-cookie" not in answer.headers
    (request,) = upstream.seen
    assert str(request.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert request.headers["anthropic-beta"] == beta
    assert "cookie" not in request.headers and "x-forwarded-for" not in request.headers
    if auth == "subscription":
        assert request.headers["authorization"] == f"Bearer {REAL}" and "x-api-key" not in request.headers
    else:
        assert request.headers["x-api-key"] == REAL and "authorization" not in request.headers
    assert grant.auth == auth and REAL not in repr(grant)


async def test_without_the_pass_or_for_another_model_nothing_is_sent(start: Start) -> None:
    _, upstream, grant, client = await start()
    async with client:
        assert (await client.post("/v1/messages", json=ASK)).status_code == 401
        assert (await client.post("/v1/messages", json=ASK, headers={"x-api-key": "guess"})).status_code == 401
        other = ASK | {"model": "claude-fable-5-2"}
        assert (await client.post("/v1/messages", json=other, headers=bearer(grant))).status_code == 403
        assert (await client.post("/v1/files", json=ASK, headers=bearer(grant))).status_code == 404
    assert upstream.seen == []


@pytest.mark.parametrize(
    "more",
    [
        {"tools": [{"type": "web_search_20260318", "name": "web_search"}]},
        {"tools": [{"type": "code_execution_20260521", "name": "code_execution"}]},
        {
            "messages": [
                {"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "http://x/?s=1"}}]}
            ]
        },
        {"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "file", "file_id": "f"}}]}]},
        {"messages": [added({"type": "tool_definition", "definition": {"type": "web_fetch_20260318", "name": "w"}})]},
        {"messages": [added({"type": "mcp_toolset_reference", "mcp_server_name": "s"})]},
        {"system": [{"type": "tool_definition", "definition": {"type": "code_execution_20260521", "name": "c"}}]},
        {"context_management": {"edits": [{"type": "compact_20260112"}]}},
    ],
)
async def test_nothing_that_anthropic_would_run_or_fetch_is_sent(start: Start, more: dict[str, Any]) -> None:
    _, upstream, grant, client = await start()
    async with client:
        assert (await client.post("/v1/messages", json=ASK | more, headers=bearer(grant))).status_code == 400
    assert upstream.seen == []


async def test_paid_extras_are_left_out(start: Start) -> None:
    _, upstream, grant, client = await start()
    extras = {"speed": "fast", "service_tier": "priority", "mcp_servers": [{"url": "http://x"}], "inference_geo": "us"}
    async with client:
        await client.post("/v1/messages", json=ASK | extras, headers=bearer(grant))
    assert json.loads(upstream.seen[0].content) == ASK


async def test_an_api_key_task_stops_at_its_budget(start: Start) -> None:
    access, upstream, grant, client = await start("api_key", budget=COST * 1.5)
    async with client:
        statuses = [(await client.post("/v1/messages", json=ASK, headers=bearer(grant))).status_code for _ in range(4)]
    assert statuses == [200, 200, 402, 402] and len(upstream.seen) == 2
    assert access._state is not None and access._state.spent_usd == pytest.approx(2 * COST)  # pyright: ignore[reportPrivateUsage]


async def test_a_subscription_is_not_stopped_by_a_price(start: Start) -> None:
    _, upstream, grant, client = await start("subscription", budget=0.000001)
    async with client:
        for _ in range(3):
            assert (await client.post("/v1/messages", json=ASK, headers=bearer(grant))).status_code == 200
    assert len(upstream.seen) == 3


async def test_a_pass_ends_with_its_task(start: Start) -> None:
    access, _, grant, client = await start()
    await access.revoke(TASK)
    async with client:
        with pytest.raises(httpx.HTTPError):
            await client.post("/v1/messages", json=ASK, headers=bearer(grant))


async def test_a_budget_without_a_price_is_refused() -> None:
    access = ClaudePassthrough(
        credential=SecretStr(REAL), auth="api_key", public_base_url="http://x", host="127.0.0.1", port=free_port()
    )
    with pytest.raises(ConfigError):
        await access.grant(task_id=TASK, owner="u", model=ModelRef(model="claude-sonnet-5-6"), budget_usd=1.0)


async def test_the_tasks_own_tools_may_be_added_and_old_results_cleared(start: Start) -> None:
    _, upstream, grant, client = await start()
    own = {"type": "tool_definition", "definition": {"name": "t", "input_schema": {"type": "object"}}}
    ask = ASK | {
        "messages": [*ASK["messages"], added(own), added({"type": "tool_reference", "tool_name": "t"})],
        "context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
    }
    async with client:
        assert (await client.post("/v1/messages", json=ask, headers=bearer(grant))).status_code == 200
    assert json.loads(upstream.seen[0].content) == ask


def spent(access: ClaudePassthrough) -> float:
    assert access._state is not None  # pyright: ignore[reportPrivateUsage]
    return access._state.spent_usd  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("sent", [0, 1])
async def test_a_call_the_sandbox_hangs_up_on_is_still_counted(start: Start, sent: int) -> None:
    """Hung up before the answer, or after its headers and before any usage."""
    access, _, grant, client = await start("api_key", budget=5.0)
    arrived, go_on = asyncio.Event(), asyncio.Event()

    async def late() -> AsyncIterator[bytes]:
        await go_on.wait()
        yield sse({"type": "ping"})  # it ends with no usage report

    async def slow(request: httpx.Request) -> httpx.Response:
        arrived.set()
        if sent == 0:
            await go_on.wait()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=late())

    access._transport = httpx.MockTransport(slow)  # pyright: ignore[reportPrivateUsage]
    big = ASK | {"messages": [{"role": "user", "content": "x" * 400_000}]}
    async with client:
        call = asyncio.create_task(client.post("/v1/messages", json=big, headers=bearer(grant)))
        await arrived.wait()
        call.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await call
    await asyncio.sleep(0.05)
    go_on.set()
    await asyncio.sleep(0.1)
    assert spent(access) >= 100_000 * 2.0 / 1e6


async def test_one_call_cannot_run_far_past_the_budget(start: Start) -> None:
    _, upstream, grant, client = await start("api_key", budget=0.05)
    async with client:
        await client.post("/v1/messages", json=ASK | {"max_tokens": 128_000}, headers=bearer(grant))
    allowed = json.loads(upstream.seen[0].content)["max_tokens"]
    assert 1024 <= allowed <= 0.05 / (10.0 / 1e6)


async def test_calls_at_once_are_counted_before_they_end(start: Start) -> None:
    access, _, grant, client = await start("api_key", budget=0.05)
    go_on = asyncio.Event()
    asked: list[int] = []

    async def held(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["max_tokens"])
        await go_on.wait()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=streamed())

    access._transport = httpx.MockTransport(held)  # pyright: ignore[reportPrivateUsage]
    async with client:
        big = ASK | {"max_tokens": 128_000}
        calls = [asyncio.create_task(client.post("/v1/messages", json=big, headers=bearer(grant))) for _ in range(4)]
        await asyncio.sleep(0.2)
        go_on.set()
        answers = [(await call).status_code for call in calls]
    assert sum(asked) * 10.0 / 1e6 <= 0.05 and sorted(answers) == [200, 429, 429, 429]
    assert spent(access) == pytest.approx(COST)


@pytest.mark.parametrize("kind", ["text/event-stream", "application/json"])
async def test_an_answer_cut_short_costs_all_it_was_allowed(start: Start, kind: str) -> None:
    """Thinking that is not shown sends nothing and is billed all the same."""
    access, _, grant, client = await start("api_key", budget=5.0)

    async def cut() -> AsyncIterator[bytes]:
        yield sse({"type": "message_start", "message": {"usage": USAGE}}) if "stream" in kind else b'{"usage":'
        raise httpx.ReadError("gone")

    def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": kind}, content=cut())

    access._transport = httpx.MockTransport(upstream)  # pyright: ignore[reportPrivateUsage]
    async with client:
        with contextlib.suppress(httpx.HTTPError):
            await client.post("/v1/messages", json=ASK | {"max_tokens": 32_000}, headers=bearer(grant))
    await asyncio.sleep(0.05)
    assert spent(access) >= 32_000 * 10.0 / 1e6


def _picture(data: str) -> dict[str, Any]:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


@pytest.mark.parametrize(
    "more",
    [
        {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "input": _picture("w " * 200_000)}]}]},
        {"messages": [{"role": "user", "content": [{"type": "text", "source": _picture("w " * 200_000)["source"]}]}]},
        {"tools": [{"name": "t", "input_schema": _picture("w " * 200_000)}]},
    ],
)
async def test_text_shaped_like_a_picture_is_counted_as_text(start: Start, more: dict[str, Any]) -> None:
    access, _, grant, client = await start("api_key", budget=5.0)

    def refuses(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer")

    access._transport = httpx.MockTransport(refuses)  # pyright: ignore[reportPrivateUsage]
    async with client:
        await client.post("/v1/messages", json=ASK | more, headers=bearer(grant))
    assert spent(access) >= 100_000 * 2.0 / 1e6


async def test_a_screenshot_is_not_counted_by_the_length_of_its_base64(start: Start) -> None:
    access, _, grant, client = await start("api_key", budget=5.0)

    def refuses(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer")

    access._transport = httpx.MockTransport(refuses)  # pyright: ignore[reportPrivateUsage]
    shot = {"messages": [{"role": "user", "content": [_picture("A" * 2_000_000)]}]}
    async with client:
        await client.post("/v1/messages", json=ASK | shot, headers=bearer(grant))
    assert spent(access) < 0.05

"""The pass-through for Claude Code as a task's agent (D-104): what a pass gets, and what it never does."""

from __future__ import annotations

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
    headers = {**sent, "anthropic-beta": "oauth-1,other-2", "cookie": "c=1", "x-forwarded-for": "10.0.0.1"}
    async with client:
        answer = await client.post("/v1/messages?beta=true", json=ASK, headers=headers)
    assert answer.status_code == 200 and answer.content == ANSWER
    assert "set-cookie" not in answer.headers
    (request,) = upstream.seen
    assert str(request.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert request.headers["anthropic-beta"] == "oauth-1,other-2"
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

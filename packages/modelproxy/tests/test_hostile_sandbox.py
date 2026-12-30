"""What a sandbox may try with its token: another model, a higher price, calls nobody pays, the time of all tasks."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx
import pytest
import uvicorn
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from structlog.testing import capture_logs

from codefactory.contracts import ModelRef
from codefactory.modelproxy import ModelGrants, ModelProxyApp, Upstream
from codefactory.modelproxy.app import MAX_REFUSALS
from codefactory.modelproxy.grants import GrantState
from codefactory.modelproxy.request import MAX_PARTS, for_provider, least_tokens, too_many_parts
from codefactory.modelproxy.server import ModelProxyServer

KEY = "provider-key-0123456789"
PRICED = ModelRef(model="cheap", input_cost_per_mtok=1.0, output_cost_per_mtok=10.0, max_output_tokens=1000)
UNPRICED = ModelRef(model="cheap")
FUNCTION: dict[str, Any] = {"type": "function", "function": {"name": "run", "parameters": {}}}


def test_only_fields_that_cannot_change_who_answers_and_at_what_price_go_on() -> None:
    honest = {
        "model": "cheap",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [FUNCTION],
        "tool_choice": "auto",
        "temperature": 0,
        "reasoning_effort": "high",
        "max_completion_tokens": 900,
    }
    hostile = {
        "models": ["dear"], "fallbacks": ["dear"], "provider": {"order": ["x"]}, "route": "fallback",
        "api_base": "http://evil", "api_key": "x", "service_tier": "priority", "n": 100, "user": "somebody else",
        "metadata": {"a": 1}, "web_search_options": {}, "plugins": [{"id": "web"}], "store": True, "mock_response": "x",
    }  # fmt: skip
    body, left_out = for_provider({**honest, **hostile}, PRICED)
    assert body == honest
    assert left_out == list(hostile)[:10]


def test_tools_that_run_at_the_provider_are_left_out() -> None:
    servers = [{"type": "web_search"}, {"type": "mcp", "server_url": "http://evil"}, "x", None]
    body, left_out = for_provider({"model": "cheap", "tools": [FUNCTION, *servers], "tool_choice": "auto"}, PRICED)
    assert body == {"model": "cheap", "tools": [FUNCTION], "tool_choice": "auto"}
    assert left_out == ["tools of the provider"]
    body, _ = for_provider({"model": "cheap", "tools": servers, "tool_choice": {"type": "mcp"}}, PRICED)
    assert body == {"model": "cheap"}


@pytest.mark.parametrize("tools", ["web_search", {"0": {"type": "web_search"}}, None, 5])
def test_tools_that_are_no_list_are_left_out(tools: Any) -> None:
    assert for_provider({"model": "cheap", "tools": tools}, PRICED)[0] == {"model": "cheap"}


def test_the_least_a_call_costs() -> None:
    text = {"role": "user", "content": [{"type": "text", "text": "x" * 8000}]}
    picture = {"role": "user", "content": [{"image_url": {"url": "data:image/png;base64," + "A" * 10**6}}]}
    assert 1000 <= least_tokens({"messages": [text]}) < 1020
    assert 1000 <= least_tokens({"messages": [text, picture]}) < 1020
    assert least_tokens({"messages": [1] * 1000}) == 250
    assert least_tokens({"messages": "x" * 80}) == 10
    assert least_tokens({}) == 0


@pytest.mark.parametrize(
    "hidden",
    cast(
        list[Any],
        [
            {"tool_choice": ["x" * 80_000] * 40},
            {"response_format": {"type": "json_schema", "json_schema": {"schema": {"description": "x" * 3_200_000}}}},
            {
                "tools": [
                    {"type": "function", "function": {"name": "f", "parameters": {"properties": {"x" * 3_200_000: {}}}}}
                ]
            },
            {"messages": [{"role": "user", "content": "data:" + "x" * 3_200_000}]},
            {"messages": [{"role": "user", "content": "அ" * 1_100_000}]},
            {"messages": [{"role": "user", "content": ""}] * 100_000},
        ],
    ),
    ids=["other-field", "answer-schema", "parameter-names", "no-picture", "tamil", "empty-messages"],
)
def test_nothing_that_costs_goes_uncounted(hidden: dict[str, Any]) -> None:
    """Fuzzing: only the texts in messages and tools were counted, so a task with 0.20 USD left made a call of 4 USD."""
    assert least_tokens({"model": "m", **hidden}) > 370_000


def test_what_does_not_go_on_is_not_counted() -> None:
    assert least_tokens({"metadata": "x" * 80_000}) == 0


def test_an_answer_is_never_longer_than_the_profile_allows() -> None:
    body, _ = for_provider({"model": "cheap", "max_tokens": 10**9, "max_completion_tokens": 5}, PRICED)
    assert body == {"model": "cheap", "max_tokens": 1000, "max_completion_tokens": 5}
    body, _ = for_provider({"model": "cheap", "max_tokens": 10**9}, UNPRICED)
    assert body["max_tokens"] == 10**9


def test_the_usage_is_always_asked_for() -> None:
    for options in ({"include_usage": False}, None, "x"):
        body, _ = for_provider({"model": "cheap", "stream": True, "stream_options": options}, PRICED)
        assert body["stream_options"] == {"include_usage": True}
    body, _ = for_provider({"model": "cheap", "stream_options": {"include_usage": True}}, PRICED)
    assert body == {"model": "cheap"}


def test_a_long_text_has_few_parts() -> None:
    code = "const a = [1, 2, { b: 3 }];\n" * 250_000  # 7 MB
    assert not too_many_parts(json.dumps({"messages": [{"content": code[:4_000_000]}]}).encode())
    assert too_many_parts(b"[" + b"[]," * MAX_PARTS + b"[]]")


# ------------------------------------------------------------------------------------- with real connections

Answer = Callable[[dict[str, Any]], Awaitable[Response]]


def event(content: str = "", **more: Any) -> bytes:
    return b"data: " + json.dumps({"choices": [{"delta": {"content": content}}], **more}).encode() + b"\n\n"


@asynccontextmanager
async def rig(
    answer: Answer, model: ModelRef = PRICED, *, budget: float | None = 5.0, key: str = KEY
) -> AsyncGenerator[tuple[httpx.AsyncClient, GrantState, list[dict[str, Any]]]]:
    """A provider and the proxy, both real servers; a client with a granted token."""
    got: list[dict[str, Any]] = []

    async def chat(request: Request) -> Response:
        got.append(await request.json())
        return await answer(got[-1])

    provider = uvicorn.Server(
        uvicorn.Config(
            Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"]), Route("/v1/models", echo)]),
            port=0,
            log_config=None,
        )
    )
    running = asyncio.create_task(provider.serve())
    while not provider.started:  # noqa: ASYNC110 - uvicorn has no event for it
        await asyncio.sleep(0.01)
    port = provider.servers[0].sockets[0].getsockname()[1]
    grants = ModelGrants(
        public_base_url="http://proxy", upstream_for=lambda _: Upstream(f"http://127.0.0.1:{port}", SecretStr(key))
    )
    grant = grants.grant(task_id="t", owner="o", model=model, budget_usd=budget)
    app = ModelProxyApp(grants)
    server = ModelProxyServer(app, host="127.0.0.1", port=0)
    await server.start()
    state = grants.get("t")
    assert state is not None
    headers = {"Authorization": f"Bearer {grant.api_key.get_secret_value()}"}
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}", headers=headers, timeout=20) as client:
            yield client, state, got
    finally:
        await server.stop()
        await app.aclose()
        provider.should_exit = True
        await running


async def echo(request: Request) -> Response:
    """A provider that repeats what it was sent, the key included."""
    return JSONResponse({"error": dict(request.headers)}, status_code=401)


async def until(true: Callable[[], bool], within: float = 5) -> None:
    async with asyncio.timeout(within):
        while not true():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def hang_up(client: httpx.AsyncClient, after: float, body: dict[str, Any]) -> None:
    async def call() -> None:
        async with client.stream("POST", "/v1/chat/completions", json=body) as response:
            async for _ in response.aiter_bytes():
                pass

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(call(), after)


def slowly(pieces: int, last: bytes) -> Answer:
    async def answer(_: dict[str, Any]) -> Response:
        async def out() -> AsyncGenerator[bytes]:
            for _ in range(pieces):
                yield event("word " * 100)
                await asyncio.sleep(0.05)
            yield last

        return StreamingResponse(out(), media_type="text/event-stream")

    return answer


ASK: dict[str, Any] = {"model": "cheap", "stream": True, "messages": [{"role": "user", "content": "x" * 40_000}]}


@pytest.mark.parametrize("after", [0.01, 0.2])
async def test_who_hangs_up_pays_what_was_sent_and_said(after: float) -> None:
    last = event(usage={"prompt_tokens": 10_000, "completion_tokens": 9_000})
    async with rig(slowly(20, last)) as (client, state, got):
        while not got:  # on a busy computer the first 10 ms can end before anything was asked
            await hang_up(client, after, ASK)
        # One of several can still be on its way: the count is of all that arrived.
        await until(lambda: not state._in_flight and state.calls >= len(got))  # pyright: ignore[reportPrivateUsage]
        assert state.spent_usd >= 0.01 * len(got)  # the 40,000 characters each asked with


async def test_who_hangs_up_does_not_escape_a_cost_that_comes_at_the_end() -> None:
    last = event(usage={"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.75})
    async with rig(slowly(10, last), UNPRICED) as (client, state, _):
        for _ in range(3):
            await hang_up(client, 0.1, ASK)
        assert state.spent_usd == 0
        await until(lambda: state.calls == 3)
        assert state.spent_usd == pytest.approx(2.25)
        assert not state._in_flight  # pyright: ignore[reportPrivateUsage]


async def test_reading_on_ends_with_the_grant() -> None:
    async with rig(slowly(1000, b""), UNPRICED) as (client, state, _):
        await hang_up(client, 0.1, ASK)
        assert state.calls == 0
        state.revoked = True
        await until(lambda: state.calls == 1, 1)


async def test_calls_of_a_sandbox_that_hangs_up_are_still_limited() -> None:
    async with rig(slowly(40, b""), UNPRICED) as (client, _, got):
        await asyncio.gather(*(hang_up(client, 0.1, ASK) for _ in range(3)))
        assert (await client.post("/v1/chat/completions", json=ASK)).status_code == 429
        assert len(got) == 3


async def test_a_call_that_costs_more_than_is_left_is_not_made() -> None:
    last = event(usage={"prompt_tokens": 1, "completion_tokens": 1})
    async with rig(slowly(10, last), budget=0.1) as (client, _, got):
        large = {**ASK, "messages": [{"role": "user", "content": "x" * 1_000_000}]}  # at least 0.125 USD
        assert (await client.post("/v1/chat/completions", json=large)).status_code == 402
        half = {**ASK, "messages": [{"role": "user", "content": "x" * 500_000}]}
        first = asyncio.create_task(client.post("/v1/chat/completions", json=half))
        await until(lambda: len(got) == 1)
        assert (await client.post("/v1/chat/completions", json=half)).status_code == 402  # with the first, too much
        assert (await first).status_code == 200
        assert len(got) == 1


async def test_an_answer_that_breaks_off_says_so() -> None:
    async def answer(_: dict[str, Any]) -> Response:
        async def out() -> AsyncGenerator[bytes]:
            yield event("half an ans")
            await asyncio.sleep(0.1)
            raise RuntimeError

        return StreamingResponse(out(), media_type="text/event-stream")

    async with rig(answer) as (client, state, _):
        response = await client.post("/v1/chat/completions", json=ASK)
        assert response.status_code == 200
        assert "half an ans" in response.text
        assert json.loads(response.text.strip().rsplit("data: ", 1)[1])["error"]["code"] == "upstream_broke_off"
        assert state.calls == 1
        assert state.spent_usd > 0.01


async def test_wrong_requests_are_not_read_for_long() -> None:
    async def never(_: dict[str, Any]) -> Response:
        raise AssertionError

    async with rig(never) as (client, _, got):
        parts = b'{"model":"other","messages":[' + b"[]," * 2_000_000 + b"[]]}"
        slowest = 0.0

        async def watch() -> None:
            nonlocal slowest
            while True:
                began = time.monotonic()
                await asyncio.sleep(0.005)
                slowest = max(slowest, time.monotonic() - began)

        watching = asyncio.create_task(watch())
        codes = [
            response.status_code
            for _ in range(MAX_REFUSALS // 4 + 2)
            for response in await asyncio.gather(
                *(client.post("/v1/chat/completions", content=parts) for _ in range(4))
            )
        ]
        watching.cancel()
        assert codes[0] == 413
        assert codes[-4:] == [429] * 4
        assert slowest < 0.5
        assert not got


async def test_requests_the_provider_finds_wrong_count_too() -> None:
    async def wrong(_: dict[str, Any]) -> Response:
        return JSONResponse({"error": "no"}, status_code=400)

    async with rig(wrong) as (client, _, got):
        codes = [
            (await client.post("/v1/chat/completions", json={"model": "cheap"})).status_code
            for _ in range(MAX_REFUSALS + 5)
        ]
        assert codes == [400] * MAX_REFUSALS + [429] * 5
        assert len(got) == MAX_REFUSALS


async def test_a_provider_that_repeats_its_key_does_not_give_it_to_the_sandbox() -> None:
    async def wrong(_: dict[str, Any]) -> Response:
        return JSONResponse({"error": f"Incorrect API key provided: {KEY}"}, status_code=401)

    async with rig(wrong) as (client, _, _got):
        for response in (await client.get("/v1/models"), await client.post("/v1/chat/completions", json=ASK)):
            assert response.status_code == 401
            assert KEY not in response.text
            assert "[REDACTED]" in response.text


async def test_a_short_key_is_taken_out_of_an_error_and_the_error_stays_readable() -> None:
    said = "x: Incorrect API key provided: x. This model's maximum context is 8 tokens; x-api-key: x"

    async def wrong(_: dict[str, Any]) -> Response:
        return JSONResponse({"error": said}, status_code=401)

    async with rig(wrong, key="x") as (client, _, _got):
        told = (await client.post("/v1/chat/completions", json=ASK)).json()["error"]
        assert "provided: [REDACTED]. This model's maximum context" in told and told.endswith("key: [REDACTED]")
        listing = (await client.get("/v1/models")).json()["error"]  # the headers it was sent
        assert listing["authorization"] == "Bearer [REDACTED]"
    async with rig(wrong, key="dev-key-7") as (client, _, _got):
        assert (await client.post("/v1/chat/completions", json=ASK)).json()["error"] == said


@pytest.mark.parametrize("key", ["x", "none", "EMPTY"])
async def test_what_the_model_writes_is_not_changed_by_a_key_that_is_none(key: str) -> None:
    """A model server on one's own computer takes any key. "x" was taken out of every answer: index.html was written
    as inde[REDACTED].html."""
    said = "write_file index.html: none of them is EMPTY"

    async def answer(_: dict[str, Any]) -> Response:
        return JSONResponse({"choices": [{"message": {"content": said}}]})

    async with rig(answer, key=key) as (client, _, _got):
        response = await client.post("/v1/chat/completions", json=ASK)
        assert response.json()["choices"][0]["message"]["content"] == said


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 10**400, "completion_tokens": 1},
        {"prompt_tokens": -5, "completion_tokens": 1},
        {"prompt_tokens": 5},
        {"prompt_tokens": "5", "completion_tokens": 1},
        "x",
    ],
)
async def test_a_usage_nobody_can_believe_is_estimated(usage: Any) -> None:
    async def answer(_: dict[str, Any]) -> Response:
        return Response(json.dumps({"choices": [], "usage": usage}), media_type="application/json")

    async with rig(answer) as (client, state, _):
        assert (await client.post("/v1/chat/completions", json={**ASK, "stream": False})).status_code == 200
        assert 0.01 <= state.spent_usd < 0.02


async def test_odd_headers_are_no_server_error() -> None:
    async def answer(body: dict[str, Any]) -> Response:
        return JSONResponse({"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    async with rig(answer) as (client, _, _got):
        for name in ("Accept", "X-Vizhi-Tags"):
            odd = ("\xff\xfe, " + "a," * 500).encode("latin-1")
            response = await client.post(
                "/v1/chat/completions",
                json={"model": "cheap"},
                headers={name.encode(): odd},
            )
            assert response.status_code == 200


async def test_the_log_names_what_was_left_out_once() -> None:
    async def answer(_: dict[str, Any]) -> Response:
        return JSONResponse({"choices": []})

    with capture_logs() as logs:
        async with rig(answer) as (client, _, _got):
            for _ in range(3):
                await client.post("/v1/chat/completions", json={"model": "cheap", "models": ["dear"], "x" * 500: 1})
    told = [line["fields"] for line in logs if line["event"] == "model_proxy_fields_left_out"]
    assert told == [["models", "x" * 40]]


async def test_half_an_emoji_does_not_end_the_task() -> None:
    """The provider reads what comes as UTF-8 and refuses the rest, as the real ones do."""

    async def answer(_: dict[str, Any]) -> Response:
        return JSONResponse({"choices": []})

    async with rig(answer) as (client, _, got):
        cut = b'{"model": "cheap", "messages": [{"role": "tool", "content": "done \\ud83d"}]}'
        assert (await client.post("/v1/chat/completions", content=cut)).status_code == 200
        assert got[0]["messages"][0]["content"] == "done \ufffd"


async def test_a_provider_that_breaks_off_as_the_caller_hangs_up_leaves_no_loose_end() -> None:
    """Fuzzing: asyncio reported a failure "never retrieved", with a traceback in the log for what was no fault."""
    broken = asyncio.Event()

    class Breaking:
        async def aiter_bytes(self) -> AsyncGenerator[bytes]:
            yield event("a")
            await broken.wait()
            raise httpx.RemoteProtocolError("peer closed connection")

        async def aclose(self) -> None:
            return None

    reported: list[Any] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: reported.append(context))
    grants = ModelGrants(public_base_url="http://proxy", upstream_for=lambda _: Upstream("http://x", SecretStr(KEY)))
    grants.grant(task_id="t", owner="o", model=PRICED, budget_usd=5.0)
    state = grants.get("t")
    assert state is not None
    app = ModelProxyApp(grants)
    answer = app._relay(state, cast(httpx.Response, Breaking()), sent=1)  # pyright: ignore[reportPrivateUsage]
    await anext(answer)
    waiting = asyncio.ensure_future(anext(answer))
    await asyncio.sleep(0.02)
    waiting.cancel()
    broken.set()
    await asyncio.wait({waiting})
    await asyncio.sleep(0.02)
    await app.aclose()
    gc.collect()
    await asyncio.sleep(0)
    assert reported == []

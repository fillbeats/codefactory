"""The model proxy against a fake upstream (httpx MockTransport): auth, pinning, budget, size cap, streaming."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError
from codefactory.modelproxy import (
    TOKEN_PREFIX,
    ModelGrants,
    ModelProxy,
    ModelProxyApp,
    Upstream,
    parse_bind,
    upstream_from_env,
)

UPSTREAM_KEY = "vizhi-real-key-for-tests-7c1d"
MODEL = ModelRef(model="qwen-coder", input_cost_per_mtok=1.0, output_cost_per_mtok=2.0)


def upstream_for(model: ModelRef) -> Upstream:
    return Upstream(base_url="https://vizhi.example", api_key=SecretStr(UPSTREAM_KEY))


@dataclass
class FakeUpstream:
    """Records what reached "Vizhi" and answers with ``reply``."""

    reply: Callable[[httpx.Request], httpx.Response]
    requests: list[httpx.Request] = field(default_factory=lambda: [])

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply(request)

    def body(self, n: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[n].content)


def fixed(status: int, payload: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    return reply


def completion(prompt: int = 1000, completion_tokens: int = 500) -> Callable[[httpx.Request], httpx.Response]:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
                "usage": {"prompt_tokens": prompt, "completion_tokens": completion_tokens},
            },
        )

    return reply


@dataclass
class Rig:
    grants: ModelGrants
    app: ModelProxyApp
    upstream: FakeUpstream
    client: httpx.AsyncClient

    def grant(self, *, budget: float | None = 1.0, task_id: str = "task-1", model: ModelRef = MODEL) -> str:
        granted = self.grants.grant(task_id=task_id, owner="user-9", model=model, budget_usd=budget)
        return granted.api_key.get_secret_value()

    async def chat(
        self, token: str, body: dict[str, Any] | None = None, *, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        payload = body if body is not None else {"model": MODEL.model, "messages": [{"role": "user", "content": "x"}]}
        return await self.client.post(
            "/v1/chat/completions", json=payload, headers={"Authorization": f"Bearer {token}", **(headers or {})}
        )


@pytest.fixture
async def make_rig() -> AsyncIterator[Callable[..., Rig]]:
    rigs: list[Rig] = []

    def make(reply: Callable[[httpx.Request], httpx.Response] | None = None, *, max_bytes: int = 1 << 20) -> Rig:
        upstream = FakeUpstream(reply or completion())
        grants = ModelGrants(public_base_url="http://host.docker.internal:8790", upstream_for=upstream_for)
        app = ModelProxyApp(grants, transport=httpx.MockTransport(upstream.handler), max_request_bytes=max_bytes)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app.asgi), base_url="http://proxy")
        rig = Rig(grants=grants, app=app, upstream=upstream, client=client)
        rigs.append(rig)
        return rig

    yield make
    for rig in rigs:
        await rig.client.aclose()
        await rig.app.aclose()


# ------------------------------------------------------------------------------------------------ grants


def test_grant_shape_and_tokens_are_random() -> None:
    grants = ModelGrants(public_base_url="http://proxy:8790/", upstream_for=upstream_for)
    a = grants.grant(task_id="a", owner="u", model=MODEL, budget_usd=1.0)
    b = grants.grant(task_id="b", owner="u", model=MODEL, budget_usd=1.0)
    assert a.base_url == "http://proxy:8790/v1"
    assert a.model == "qwen-coder"
    token = a.api_key.get_secret_value()
    assert token.startswith(TOKEN_PREFIX) and len(token) > 40
    assert token != b.api_key.get_secret_value()
    assert token not in repr(a)
    state = grants.authenticate(token)
    assert state is not None and state.task_id == "a"
    assert grants.authenticate(token[:-1] + ("A" if token[-1] != "A" else "B")) is None
    assert grants.authenticate("") is None


def test_regrant_revokes_the_old_token() -> None:
    grants = ModelGrants(public_base_url="http://proxy", upstream_for=upstream_for)
    old = grants.grant(task_id="a", owner="u", model=MODEL, budget_usd=None).api_key.get_secret_value()
    new = grants.grant(task_id="a", owner="u", model=MODEL, budget_usd=None).api_key.get_secret_value()
    assert grants.authenticate(old) is None
    assert grants.authenticate(new) is not None
    assert len(grants) == 1
    grants.revoke("a")
    grants.revoke("a")  # idempotent
    assert grants.authenticate(new) is None and len(grants) == 0


def test_upstream_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("CF_VIZHI_BASE_URL", raising=False)
    monkeypatch.delenv("CF_VIZHI_API_KEY", raising=False)
    with pytest.raises(ConfigError) as info:
        upstream_from_env(MODEL)
    assert info.value.code == "model_not_configured"
    monkeypatch.setenv("CF_VIZHI_BASE_URL", "https://vizhi.example")
    monkeypatch.setenv("CF_VIZHI_API_KEY", "k-123")
    found = upstream_from_env(MODEL)
    assert found.v1_url("chat/completions") == "https://vizhi.example/v1/chat/completions"
    assert Upstream("https://x/v1/", SecretStr("k")).v1_url("models") == "https://x/v1/models"


def test_parse_bind() -> None:
    assert parse_bind("0.0.0.0:8790") == ("0.0.0.0", 8790)  # noqa: S104 - parsing only
    assert parse_bind("[::1]:9000") == ("::1", 9000)
    with pytest.raises(ConfigError):
        parse_bind("8790")


# ------------------------------------------------------------------------------------------------ forwarding


async def test_forwards_with_the_real_key_and_charges_usage(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    token = rig.grant()
    response = await rig.chat(token, headers={"X-Vizhi-Tags": "codefactory,task-other,owner-evil,profile-default"})
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hi"

    sent = rig.upstream.requests[0]
    assert str(sent.url) == "https://vizhi.example/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {UPSTREAM_KEY}"
    assert token not in str(sent.headers) and token not in sent.content.decode()
    # the proxy's own task and owner tags; spoofed ones dropped; harmless ones kept
    assert sent.headers["x-vizhi-tags"] == "codefactory,task-task-1,owner-user-9,profile-default"
    assert rig.upstream.body()["model"] == "qwen-coder"

    state = rig.grants.get("task-1")
    assert state is not None
    assert state.spent_usd == pytest.approx(1000 * 1.0 / 1e6 + 500 * 2.0 / 1e6)
    assert state.calls == 1


async def test_only_chosen_headers_reach_upstream(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    token = rig.grant()
    await rig.chat(token, headers={"X-Forwarded-For": "1.2.3.4", "Cookie": "a=b", "X-Session-API-Key": "s"})
    names = {k.lower() for k in rig.upstream.requests[0].headers}
    assert not names & {"x-forwarded-for", "cookie", "x-session-api-key"}


@pytest.mark.parametrize("header", [None, "Bearer nope", "Bearer sk-cf-unknown-token-0123456789", "Basic abc"])
async def test_unknown_or_missing_token_is_401(make_rig: Callable[..., Rig], header: str | None) -> None:
    rig = make_rig()
    rig.grant()
    headers = {"Authorization": header} if header else {}
    response = await rig.client.post("/v1/chat/completions", json={"model": MODEL.model}, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"
    assert rig.upstream.requests == []


async def test_revoked_token_is_401(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    token = rig.grant()
    assert (await rig.chat(token)).status_code == 200
    rig.grants.revoke("task-1")
    response = await rig.chat(token)
    assert response.status_code == 401
    assert len(rig.upstream.requests) == 1


async def test_wrong_model_is_refused(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    token = rig.grant()
    response = await rig.chat(token, {"model": "gpt-expensive", "messages": []})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"
    assert rig.upstream.requests == []


async def test_budget_is_enforced(make_rig: Callable[..., Rig]) -> None:
    # each call costs 0.6 USD (100k input × 1 + 250k output × 2 per million)
    rig = make_rig(completion(prompt=100_000, completion_tokens=250_000))
    token = rig.grant(budget=1.0)
    assert (await rig.chat(token)).status_code == 200
    assert (await rig.chat(token)).status_code == 200  # 0.6 spent < 1.0: allowed, ends at 1.2
    refused = await rig.chat(token)
    assert refused.status_code == 402
    assert refused.json()["error"]["code"] == "budget_exceeded"
    assert len(rig.upstream.requests) == 2


async def test_no_budget_means_no_ceiling(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(completion(prompt=10_000_000, completion_tokens=0))
    token = rig.grant(budget=None)
    for _ in range(3):
        assert (await rig.chat(token)).status_code == 200


async def test_request_size_cap(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(max_bytes=2000)
    token = rig.grant()
    big = {"model": MODEL.model, "messages": [{"role": "user", "content": "x" * 5000}]}
    response = await rig.chat(token, big)
    assert response.status_code == 413
    assert rig.upstream.requests == []


async def test_invalid_json_is_400(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    token = rig.grant()
    deep = b'{"model": "x", "messages": ' + b"[" * 300_000
    for content in (b"{not json", b"[1, 2]", deep, b"[" * 5_000 + b"]" * 5_000, b"9" * 5_000):
        response = await rig.client.post(
            "/v1/chat/completions", content=content, headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 400


async def test_upstream_errors_pass_through_uncharged(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(fixed(429, {"error": {"message": "slow down"}}))
    token = rig.grant()
    response = await rig.chat(token)
    assert response.status_code == 429
    assert response.json()["error"]["message"] == "slow down"
    state = rig.grants.get("task-1")
    assert state is not None and state.spent_usd == 0


async def test_unreachable_upstream_is_502(make_rig: Callable[..., Rig]) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    rig = make_rig(fail)
    token = rig.grant()
    response = await rig.chat(token)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"


async def test_models_lists_only_the_granted_model(make_rig: Callable[..., Rig]) -> None:
    listing: dict[str, Any] = {
        "object": "list",
        "data": [{"id": "qwen-coder", "object": "model"}, {"id": "other", "object": "model"}],
    }
    rig = make_rig(fixed(200, listing))
    token = rig.grant()
    response = await rig.client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert [m["id"] for m in response.json()["data"]] == ["qwen-coder"]
    assert str(rig.upstream.requests[0].url) == "https://vizhi.example/v1/models"
    assert (await rig.client.get("/v1/models")).status_code == 401


async def test_healthz_needs_no_token(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    response = await rig.client.get("/healthz")
    assert response.status_code == 200 and response.text == "ok"


# ------------------------------------------------------------------------------------------------ streaming

SSE_CHUNKS = [
    b'data: {"choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n',
    b"\n",
    b'data: {"choices":[],"usage":{"prompt_tokens":2000,"completion_tokens":1000}}\n\ndata: [DONE]\n\n',
]


def sse(chunks: list[bytes]) -> Callable[[httpx.Request], httpx.Response]:
    def reply(request: httpx.Request) -> httpx.Response:
        async def body() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    return reply


async def test_streaming_passes_through_and_charges_usage(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(sse(SSE_CHUNKS))
    token = rig.grant()
    body: dict[str, Any] = {"model": MODEL.model, "messages": [], "stream": True, "stream_options": {"foo": 1}}
    async with rig.client.stream(
        "POST", "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {token}"}
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        received = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert received == b"".join(SSE_CHUNKS)  # byte for byte
    assert rig.upstream.body()["stream_options"] == {"foo": 1, "include_usage": True}
    state = rig.grants.get("task-1")
    assert state is not None
    assert state.spent_usd == pytest.approx(2000 * 1.0 / 1e6 + 1000 * 2.0 / 1e6)


async def test_streaming_without_usage_charges_an_estimate(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(sse([*SSE_CHUNKS[:3], b"data: [DONE]\n\n"]))
    token = rig.grant()
    response = await rig.chat(token, {"model": MODEL.model, "messages": [], "stream": True})
    assert response.status_code == 200
    state = rig.grants.get("task-1")
    assert state is not None and state.calls == 1 and state.spent_usd > 0


async def test_streaming_upstream_error_is_returned_whole(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(fixed(400, {"error": {"message": "bad tools"}}))
    token = rig.grant()
    response = await rig.chat(token, {"model": MODEL.model, "messages": [], "stream": True})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "bad tools"


async def test_revoking_mid_stream_cuts_it(make_rig: Callable[..., Rig]) -> None:
    grants_holder: list[ModelGrants] = []

    def reply(request: httpx.Request) -> httpx.Response:
        async def body() -> AsyncIterator[bytes]:
            yield SSE_CHUNKS[0]
            grants_holder[0].revoke("task-1")
            yield SSE_CHUNKS[1]
            yield SSE_CHUNKS[3]

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    rig = make_rig(reply)
    grants_holder.append(rig.grants)
    token = rig.grant()
    response = await rig.chat(token, {"model": MODEL.model, "messages": [], "stream": True})
    assert response.content == SSE_CHUNKS[0]


# ------------------------------------------------------------------------------------------------ no secrets


async def test_logs_never_carry_keys_tokens_or_bodies(
    make_rig: Callable[..., Rig], capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    rig = make_rig()
    # structlog may be configured (and cached) by other tests to print instead: look at both channels
    with capture_logs() as logs:
        token = rig.grant()
        await rig.chat(token, {"model": MODEL.model, "messages": [{"role": "user", "content": "SECRET-PROMPT"}]})
        await rig.chat(token, {"model": "wrong", "messages": []})
        await rig.chat("sk-cf-guess-000000000000000000")
        rig.grants.revoke("task-1")
    out = capsys.readouterr()
    text = json.dumps(logs, default=str) + out.out + out.err + caplog.text
    assert "model_proxy_call" in text and "model_grant_revoked" in text
    for secret in (token, UPSTREAM_KEY, "SECRET-PROMPT", "sk-cf-guess"):
        assert secret not in text


# ------------------------------------------------------------------------------------------------ server


async def test_model_proxy_serves_in_process_and_stops_after_last_revoke() -> None:
    upstream = FakeUpstream(completion())
    proxy = ModelProxy(
        public_base_url="http://127.0.0.1:0",
        host="127.0.0.1",
        port=0,
        upstream_for=upstream_for,
        transport=httpx.MockTransport(upstream.handler),
    )
    try:
        granted = await proxy.grant(task_id="t", owner="u", model=MODEL, budget_usd=1.0)
        assert proxy.server.running
        url = f"http://127.0.0.1:{proxy.server.port}/v1/chat/completions"
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                json={"model": MODEL.model, "messages": []},
                headers={"Authorization": f"Bearer {granted.api_key.get_secret_value()}"},
            )
        assert response.status_code == 200
        assert len(upstream.requests) == 1
        await proxy.revoke("t")
        assert not proxy.server.running
    finally:
        await proxy.close()


async def test_model_proxy_started_explicitly_keeps_running() -> None:
    proxy = ModelProxy(public_base_url="http://x", host="127.0.0.1", port=0, upstream_for=upstream_for)
    async with proxy:
        await proxy.grant(task_id="t", owner="u", model=MODEL, budget_usd=None)
        await proxy.revoke("t")
        assert proxy.server.running
    assert not proxy.server.running


async def test_failed_grant_resolution_starts_nothing() -> None:
    def missing(model: ModelRef) -> Upstream:
        raise ConfigError("model_not_configured", "nope")

    proxy = ModelProxy(public_base_url="http://x", host="127.0.0.1", port=0, upstream_for=missing)
    with pytest.raises(ConfigError):
        await proxy.grant(task_id="t", owner="u", model=MODEL, budget_usd=None)
    assert not proxy.server.running and len(proxy.grants) == 0
    await proxy.close()


async def test_an_unpriced_model_is_charged_what_the_endpoint_reports(make_rig: Callable[..., Rig]) -> None:
    # Harness eval F5: the ACP bridge reports usage.cost; without profile prices the budget used to read $0.
    def reply(request: httpx.Request) -> httpx.Response:
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.6}
        return httpx.Response(
            200, json={"id": "c", "choices": [{"index": 0, "message": {"content": "hi"}}], "usage": usage}
        )

    rig = make_rig(reply)
    token = rig.grant(budget=1.0, model=ModelRef(model=MODEL.model))  # no prices
    assert (await rig.chat(token)).status_code == 200
    assert (await rig.chat(token)).status_code == 200  # 0.6 spent < 1.0
    assert (await rig.chat(token)).status_code == 402
    assert len(rig.upstream.requests) == 2


async def test_profile_prices_win_over_a_reported_cost(make_rig: Callable[..., Rig]) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "cost": 99.0}
        return httpx.Response(
            200, json={"id": "c", "choices": [{"index": 0, "message": {"content": "hi"}}], "usage": usage}
        )

    rig = make_rig(reply)
    token = rig.grant(budget=10.0)  # MODEL: $1 per million input tokens
    for _ in range(3):
        assert (await rig.chat(token)).status_code == 200  # 3 × $1, never the reported $99


def test_a_sandbox_facing_upstream_is_reached_on_loopback(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CF_ACP_BRIDGE_URL", "http://host.docker.internal:8791")
    monkeypatch.setenv("CF_ACP_BRIDGE_KEY", "k")
    ref = ModelRef(model="acp-opus", base_url_env="CF_ACP_BRIDGE_URL", api_key_env="CF_ACP_BRIDGE_KEY")
    assert upstream_from_env(ref).base_url == "http://127.0.0.1:8791"

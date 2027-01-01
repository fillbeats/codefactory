"""A pass-through for Claude Code as a task's whole agent (D-104): Anthropic's Messages API, for one task.

The sandbox's Claude Code is given a pass that is good for this task only, as its API key or as its subscription token.
It sends its requests here as it would to Anthropic; this swaps the pass for the real credential and forwards them to
``api.anthropic.com``. The real credential never enters the sandbox.

Whoever holds the pass (the task's code can read it) gets no more than this: the task's one model, until the task ends,
within the budget for an API key; nothing Anthropic charges extra for; and no request that makes Anthropic fetch an
address, which would lead around the sandbox's network rules.
"""

from __future__ import annotations

import asyncio
import hmac
import secrets
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, Literal, cast

import httpx
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError, get_logger
from codefactory.core.text import json_bytes, parse_json
from codefactory.modelproxy.grants import TOKEN_PREFIX, Grant, GrantState
from codefactory.modelproxy.server import ModelProxyServer
from codefactory.modelproxy.upstream import Upstream

log = get_logger(__name__)

ANTHROPIC_URL = "https://api.anthropic.com"

ClaudeAuth = Literal["api_key", "subscription"]

MAX_BODY_BYTES = 32 * 1024 * 1024
"""Anthropic's own limit on a request."""
MAX_CALLS = 2000
"""Of one task. A subscription has no price to stop at; a task's own steps are far fewer than this."""
MAX_IN_FLIGHT = 4
READ_TIMEOUT_S = 840.0

# Of the request's body: what cannot change who answers, at what price, or what Anthropic reaches out to.
_FIELDS = frozenset(
    {
        "model",
        "messages",
        "system",
        "tools",
        "tool_choice",
        "max_tokens",
        "stream",
        "thinking",
        "output_config",
        "context_management",
        "metadata",
        "stop_sequences",
        "temperature",
        "top_p",
        "top_k",
    }
)
_HEADERS = ("accept", "content-type", "anthropic-version", "anthropic-beta", "user-agent", "x-app")
_HEADER_PREFIXES = ("x-claude-code-", "x-stainless-", "anthropic-dangerous-")
_ANSWER_HEADERS = ("content-type", "retry-after", "request-id")
_ANSWER_PREFIXES = ("anthropic-ratelimit-",)


@dataclass(frozen=True, slots=True)
class ClaudeGrant(Grant):
    """``auth``: which of Claude Code's two settings the pass goes in, so it behaves as it will be billed."""

    auth: ClaudeAuth = "api_key"


def _error(status: int, message: str, kind: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": kind, "message": message}}, status_code=status)


def refused_part(value: object, depth: int = 0) -> bool:
    """Whether something in the messages has Anthropic fetch or look up what the request itself does not hold."""
    if depth > 64:
        return True
    if isinstance(value, list):
        return any(refused_part(item, depth + 1) for item in cast(list[object], value))
    if not isinstance(value, dict):
        return False
    block = cast(dict[str, Any], value)
    source = block.get("source")
    if isinstance(source, dict) and cast(dict[str, Any], source).get("type") in ("url", "file"):
        return True
    if block.get("type") == "tool_use":  # its input is the model's own data, whatever its keys are called
        return False
    return any(refused_part(item, depth + 1) for item in block.values())


def outgoing(body: dict[str, Any]) -> dict[str, Any] | str:
    """The body to forward, or why not."""
    sent = {key: value for key, value in body.items() if key in _FIELDS}
    tools = sent.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            return "tools must be a list."
        for tool in cast(list[object], tools):
            # Anthropic's own tools (web search, code execution, ...) run on its side and cost extra.
            if not isinstance(tool, dict) or cast(dict[str, Any], tool).get("type") not in (None, "custom"):
                return "Only tools that run in the task's sandbox are allowed."
    if refused_part(sent.get("messages")) or refused_part(sent.get("system")):
        return "Files and images must be in the request itself, not at an address."
    return sent


class _Usage:
    """What a streamed or whole answer used, in input tokens at the full price and output tokens."""

    def __init__(self) -> None:
        self.input = 0.0
        self.output = 0
        self.written = 0
        self._buffer = b""

    def feed(self, chunk: bytes) -> None:
        self.written += len(chunk)
        *lines, self._buffer = (self._buffer + chunk).split(b"\n")
        if len(self._buffer) > MAX_BODY_BYTES:
            self._buffer = b""
        for line in lines:
            if line.startswith(b"data:"):
                self.take(line[5:].strip())

    def take(self, data: bytes) -> None:
        try:
            event = parse_json(data)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        event = cast(dict[str, Any], event)
        message = event.get("message")
        holder = cast(dict[str, Any], message) if isinstance(message, dict) else event
        usage = holder.get("usage")
        if not isinstance(usage, dict):
            return
        usage = cast(dict[str, Any], usage)
        if "input_tokens" in usage:
            # Cached text has its own prices: writing it 1.25x (5 minutes) or 2x (1 hour), reading it 0.1x.
            written = _count(usage.get("cache_creation_input_tokens"))
            split = usage.get("cache_creation")
            short = _count(cast(dict[str, Any], split).get("ephemeral_5m_input_tokens")) if split else 0
            self.input = (
                _count(usage.get("input_tokens"))
                + min(short, written) * 1.25
                + (written - min(short, written)) * 2.0
                + _count(usage.get("cache_read_input_tokens")) * 0.1
            )
        self.output = max(self.output, _count(usage.get("output_tokens")))  # the stream reports a running total


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10**9 else 0


class ClaudePassthrough:
    """A ``ModelAccess`` for the one task it is made for, and its own listener."""

    def __init__(
        self,
        *,
        credential: SecretStr,
        auth: ClaudeAuth,
        public_base_url: str,
        host: str,
        port: int,
        upstream_url: str = ANTHROPIC_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credential = credential
        self._auth: ClaudeAuth = auth
        self._public_base_url = public_base_url.rstrip("/")
        self._upstream_url = upstream_url.rstrip("/")
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._state: GrantState | None = None
        self.asgi = Starlette(
            routes=[
                Route("/", self._hello, methods=["GET", "HEAD"]),
                Route("/v1/messages", self._messages, methods=["POST"]),
                Route("/v1/messages/count_tokens", self._count_tokens, methods=["POST"]),
            ]
        )
        self.server = ModelProxyServer(self, host=host, port=port)

    # --------------------------------------------------------------------------------- ModelAccess (runner port)

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> ClaudeGrant:
        if self._state is not None and self._state.task_id != task_id:
            raise ConfigError("wrong_task", "This model access belongs to another task.")
        if self._auth == "subscription":
            budget_usd = None  # the plan pays; a price would stop tasks for money nobody is charged
        elif budget_usd is not None and (model.input_cost_per_mtok is None or model.output_cost_per_mtok is None):
            raise ConfigError("claude_price_unknown", "This profile has no model price, so its budget cannot hold.")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._state = GrantState(
            task_id=task_id,
            owner=owner,
            model=model,
            budget_usd=budget_usd,
            upstream=Upstream(base_url=self._upstream_url, api_key=self._credential),
            token=SecretStr(token),
        )
        try:
            await self.server.start()
        except BaseException:
            await self.revoke(task_id)
            raise
        return ClaudeGrant(
            task_id=task_id,
            model=model.model,
            base_url=self._public_base_url,
            api_key=SecretStr(token),
            auth=self._auth,
        )

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        state = self._state
        if state is not None:
            if state.task_id != task_id:
                return
            state.revoked = True
            log.info("claude_grant_revoked", task_id=task_id, calls=state.calls, spent_usd=round(state.spent_usd, 6))
        self._state = None
        await self.server.stop()
        http, self._http = self._http, None
        if http is not None:
            await http.aclose()

    # --------------------------------------------------------------------------------- requests

    def _live(self, request: Request) -> GrantState | None:
        state = self._state
        if state is None or state.revoked:
            return None
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        given = bearer.strip() if scheme.lower() == "bearer" else request.headers.get("x-api-key", "")
        expected = state.token.get_secret_value().encode()
        return state if hmac.compare_digest(given.encode(), expected) else None

    async def _hello(self, request: Request) -> Response:
        return Response(status_code=200)

    async def _body(self, request: Request, state: GrantState) -> dict[str, Any] | Response:
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY_BYTES:
                return _error(413, "The request is too large.")
        try:
            body = parse_json(bytes(raw))
        except ValueError:
            return _error(400, "The request is not JSON.")
        if not isinstance(body, dict):
            return _error(400, "The request is not a JSON object.")
        body = cast(dict[str, Any], body)
        if body.get("model") != state.model.model:
            return _error(403, f"This task may use {state.model.model} only.", "permission_error")
        sent = outgoing(body)
        return _error(400, sent) if isinstance(sent, str) else sent

    def _headers(self, request: Request) -> dict[str, str]:
        headers = {
            name: value
            for name, value in request.headers.items()
            if name in _HEADERS or name.startswith(_HEADER_PREFIXES)
        }
        secret = self._credential.get_secret_value()
        if self._auth == "subscription":
            headers["authorization"] = f"Bearer {secret}"
        else:
            headers["x-api-key"] = secret
        headers["accept-encoding"] = "identity"  # the usage report is read on its way through
        return headers

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(READ_TIMEOUT_S, connect=20.0),
                follow_redirects=False,  # the credential goes to Anthropic and nowhere it points to
            )
        return self._http

    async def _count_tokens(self, request: Request) -> Response:
        state = self._live(request)
        if state is None:
            return _error(401, "This pass is not valid.", "authentication_error")
        body = await self._body(request, state)
        if isinstance(body, Response):
            return body
        try:
            answer = await self._client().post(
                f"{self._upstream_url}/v1/messages/count_tokens",
                content=json_bytes(body),
                headers=self._headers(request),
            )
        except httpx.HTTPError:
            return _error(502, "Anthropic could not be reached.", "api_error")
        return Response(answer.content, status_code=answer.status_code, media_type="application/json")

    async def _messages(self, request: Request) -> Response:
        state = self._live(request)
        if state is None:
            return _error(401, "This pass is not valid.", "authentication_error")
        body = await self._body(request, state)
        if isinstance(body, Response):
            return body
        content = json_bytes(body)
        # The least it can cost: its text read from the cache. Spending is known only when a call has ended.
        least = state.cost(len(content) // 4, 0) * 0.1
        if state.calls >= MAX_CALLS or state.over_budget() or not state.affords(least):
            return _error(402, "The task's model budget is used up.", "billing_error")
        ticket = state.enter(limit=MAX_IN_FLIGHT, max_age_s=READ_TIMEOUT_S, now=_now(), least_usd=least)
        if ticket is None:
            return _error(429, "Too many requests at once for this task.", "rate_limit_error")
        url = f"{self._upstream_url}/v1/messages"
        if request.query_params.get("beta") == "true":
            url += "?beta=true"
        try:
            client = self._client()
            answer = await client.send(
                client.build_request("POST", url, content=content, headers=self._headers(request)), stream=True
            )
        except httpx.HTTPError:
            state.leave(ticket)
            return _error(502, "Anthropic could not be reached.", "api_error")
        except BaseException:
            state.leave(ticket)
            raise
        headers = {
            name: value
            for name, value in answer.headers.items()
            if name in _ANSWER_HEADERS or name.startswith(_ANSWER_PREFIXES)
        }
        return StreamingResponse(self._relay(answer, state, ticket), status_code=answer.status_code, headers=headers)

    async def _relay(self, answer: httpx.Response, state: GrantState, ticket: int) -> AsyncGenerator[bytes]:
        usage = _Usage()
        streamed = answer.headers.get("content-type", "").startswith("text/event-stream")
        whole = bytearray()
        try:
            async for chunk in answer.aiter_raw():
                if streamed:
                    usage.feed(chunk)
                else:
                    usage.written += len(chunk)
                    whole += chunk
                yield chunk
        finally:
            if not streamed and answer.is_success:
                usage.take(bytes(whole))
            # A stream the sandbox left early reports no output: what came through stands for it.
            output = usage.output or (usage.written // 4 if answer.is_success else 0)
            state.charge(round(usage.input), output)
            state.leave(ticket)
            await answer.aclose()


def _now() -> float:
    return asyncio.get_running_loop().time()


__all__ = ["ANTHROPIC_URL", "ClaudeAuth", "ClaudeGrant", "ClaudePassthrough", "outgoing", "refused_part"]

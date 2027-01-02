"""A pass-through for Claude Code as a task's whole agent (D-104): Anthropic's Messages API, for one task.

The sandbox's Claude Code is given a pass that is good for this task only, as its API key or as its subscription token.
It sends its requests here as it would to Anthropic; this swaps the pass for the real credential and forwards them to
``api.anthropic.com``. The real credential never enters the sandbox.

Whoever holds the pass (the task's code can read it) gets no more than this: the task's one model, until the task ends,
within the budget for an API key; nothing Anthropic charges extra for; and no request that makes Anthropic fetch an
address, which would lead around the sandbox's network rules.

The budget holds because each call is counted before it is sent, at the most it can cost, and corrected when its usage
is known. A call whose end is never seen (the sandbox hung up) stays counted.
"""

from __future__ import annotations

import asyncio
import hmac
import re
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
OUTPUT_CAP = 32_000
"""Of one call of a task with a budget: Claude Code asks for 128,000, and each call is counted at what it may use."""
MIN_OUTPUT = 1024
"""Less than this is not worth a call: the budget is used up."""
_IMAGE_CHARS = 20_000  # the most a picture costs, as text: the length of its base64 says nothing about it

# Of the ``anthropic-beta`` values, those Claude Code sends (2.1.358, recorded). Others can switch on what costs extra,
# runs on Anthropic's side or is billed where it is not reported.
_BETAS = re.compile(
    r"(?:claude-code|oauth|interleaved-thinking|context-management|per-turn-control|mid-conversation-tool-changes"
    r"|thinking-token-count|advanced-tool-use|effort|thinking-display-updates|extended-cache-ttl|prompt-caching"
    r"|prompt-caching-scope|fine-grained-tool-streaming|token-efficient-tools)-(?:\d{8}|\d{4}-\d{2}-\d{2})"
)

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


def _own_tool(tool: object) -> bool:
    """Whether a tool runs where the request came from. Anthropic's own (web search, code execution, ...) run on its
    side and cost extra."""
    return isinstance(tool, dict) and cast(dict[str, Any], tool).get("type") in (None, "custom")


def _own_addition(tool: object) -> bool:
    """A tool added in the middle of a conversation: one already listed, or a new one of the task's own."""
    if not isinstance(tool, dict):
        return False
    added = cast(dict[str, Any], tool)
    if added.get("type") == "tool_reference":
        return True
    return added.get("type") == "tool_definition" and _own_tool(added.get("definition"))


def refused_part(value: object, depth: int = 0) -> bool:
    """Whether something in the messages has Anthropic fetch, look up or run what the request itself does not hold."""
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
    kind = block.get("type")
    if kind == "tool_addition" and not _own_addition(block.get("tool")):
        return True
    if kind == "tool_definition" and not _own_tool(block.get("definition")):
        return True
    # A tool call's input is the model's own data, whatever its keys are called.
    return any(
        refused_part(item, depth + 1) for key, item in block.items() if not (kind == "tool_use" and key == "input")
    )


def _only_clears(management: object) -> bool:
    """Clearing old results is free. Compaction is a second model call, reported apart from the usage counted here."""
    if management is None:
        return True
    if not isinstance(management, dict):
        return False
    edits = cast(dict[str, Any], management).get("edits", [])
    return isinstance(edits, list) and all(
        isinstance(edit, dict) and str(cast(dict[str, Any], edit).get("type", "")).startswith("clear_")
        for edit in cast(list[object], edits)
    )


def outgoing(body: dict[str, Any]) -> dict[str, Any] | str:
    """The body to forward, or why not."""
    sent = {key: value for key, value in body.items() if key in _FIELDS}
    tools = sent.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            return "tools must be a list."
        if not all(_own_tool(tool) for tool in cast(list[object], tools)):
            return "Only tools that run in the task's sandbox are allowed."
    if refused_part(sent.get("messages")) or refused_part(sent.get("system")):
        return "Only the task's own tools, and files and images that are in the request itself, are allowed."
    if not _only_clears(sent.get("context_management")):
        return "Compaction by Anthropic is not available to a task."
    return sent


def _chars(value: object, *, pictures: bool = True) -> int:
    """The length of a request as text. Only a real image block counts as a picture: what the sandbox writes freely (a
    tool call's input, a tool's schema) is read by the model word for word, whatever it is shaped like."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_chars(item, pictures=pictures) for item in cast(list[object], value))
    if not isinstance(value, dict):
        return 4
    block = cast(dict[str, Any], value)
    kind = block.get("type")
    source = block.get("source")
    if (
        pictures
        and kind == "image"
        and isinstance(source, dict)
        and cast(dict[str, Any], source).get("type") == "base64"
    ):
        return _IMAGE_CHARS + _chars({key: item for key, item in block.items() if key != "source"}, pictures=False)
    return sum(
        len(key) + _chars(item, pictures=pictures and not (kind == "tool_use" and key == "input"))
        for key, item in block.items()
    )


def _input_estimate(body: dict[str, Any]) -> int:
    """About how many tokens a request is, all at the full price."""
    return sum(_chars(item, pictures=key in ("messages", "system")) for key, item in body.items()) // 4


class _Usage:
    """What a streamed or whole answer used, in input tokens at the full price and output tokens."""

    def __init__(self) -> None:
        self.input = 0.0
        self.output = 0
        self.complete = False  # the last usage report of a stream came
        self._buffer = b""

    def feed(self, chunk: bytes) -> None:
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
        self.complete = self.complete or event.get("type") == "message_delta"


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
        if "anthropic-beta" in headers:
            known = (value.strip() for value in headers["anthropic-beta"].split(","))
            headers["anthropic-beta"] = ",".join(value for value in known if _BETAS.fullmatch(value))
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
        estimate = _input_estimate(body)
        limit = body.get("max_tokens")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            return _error(400, "max_tokens must be a positive number.")
        used_up = _error(402, "The task's model budget is used up.", "billing_error")
        # With calls under way, what they were counted at and do not use is free again when they end.
        wait = _error(429, "Wait for the task's other calls to end.", "rate_limit_error")
        if state.calls >= MAX_CALLS:
            return used_up
        if state.over_budget():
            return wait if state.busy() else used_up
        if state.budget_usd is not None:
            out_price = state.cost(0, 1_000_000) / 1_000_000
            left = state.budget_usd - state.spent_usd - state.cost(estimate, 0)
            affordable = int(left / out_price) if out_price else (OUTPUT_CAP if left >= 0 else 0)
            allowed = min(limit, OUTPUT_CAP, affordable)
            if allowed < min(limit, MIN_OUTPUT):
                return wait if state.busy() else used_up
            body["max_tokens"] = limit = allowed
        ticket = state.enter(limit=MAX_IN_FLIGHT, max_age_s=READ_TIMEOUT_S, now=_now())
        if ticket is None:
            return _error(429, "Too many requests at once for this task.", "rate_limit_error")
        url = f"{self._upstream_url}/v1/messages"
        if request.query_params.get("beta") == "true":
            url += "?beta=true"
        reserved = state.cost(estimate, limit)
        state.spent_usd += reserved  # no await since the check above
        state.calls += 1
        try:
            client = self._client()
            answer = await client.send(
                client.build_request("POST", url, content=json_bytes(body), headers=self._headers(request)),
                stream=True,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            state.spent_usd -= reserved  # it never got there
            state.leave(ticket)
            return _error(502, "Anthropic could not be reached.", "api_error")
        except httpx.HTTPError:
            state.leave(ticket)  # it may have been read and answered: it stays counted
            return _error(502, "Anthropic could not be reached.", "api_error")
        except BaseException:
            state.leave(ticket)
            raise
        headers = {
            name: value
            for name, value in answer.headers.items()
            if name in _ANSWER_HEADERS or name.startswith(_ANSWER_PREFIXES)
        }
        relayed = self._relay(answer, state, ticket, reserved=reserved)
        return StreamingResponse(relayed, status_code=answer.status_code, headers=headers)

    async def _relay(
        self,
        answer: httpx.Response,
        state: GrantState,
        ticket: int,
        *,
        reserved: float,
    ) -> AsyncGenerator[bytes]:
        usage = _Usage()
        streamed = answer.headers.get("content-type", "").startswith("text/event-stream")
        whole = bytearray()
        ended = False
        try:
            async for chunk in answer.aiter_raw():
                if streamed:
                    usage.feed(chunk)
                else:
                    whole += chunk
                yield chunk
            ended = True
        finally:
            actual = 0.0  # Anthropic charges nothing for a refusal or an error
            if answer.is_success:
                if not streamed:
                    usage.take(bytes(whole))
                    usage.complete = ended and usage.input > 0
                actual = state.cost(round(usage.input), usage.output)
                if not usage.complete:  # cut short: what was not reported may still be billed (thinking sends nothing)
                    actual = max(reserved, actual)
            state.spent_usd += actual - reserved
            state.leave(ticket)
            await answer.aclose()


def _now() -> float:
    return asyncio.get_running_loop().time()


__all__ = ["ANTHROPIC_URL", "ClaudeAuth", "ClaudeGrant", "ClaudePassthrough", "outgoing", "refused_part"]

"""The proxy's HTTP surface: OpenAI-compatible ``POST /v1/chat/completions`` and ``GET /v1/models`` (brief 02 WS-P 1).

Every request needs a live grant token (``Authorization: Bearer sk-cf-…``). The proxy then

- refuses a body over ``max_request_bytes`` (413), one that is not a JSON object (400), a model other than the granted
  one (403) and a task whose spend reached its budget (402: OpenAI clients do not retry it);
- forwards with the real key and only the headers it chose (content type, accept, ``X-Vizhi-Tags`` with task and
  owner), nothing else from the sandbox;
- streams server-sent events through unchanged, asking upstream for a final usage chunk
  (``stream_options.include_usage``), and charges ``usage × the profile's prices`` to the grant when the call ends.
  Without a usage report it charges an estimate (4 bytes per token).

It never logs bodies, tokens or keys; log lines carry task id, model, status, token counts and cost only.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, cast

import httpx
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from codefactory.core import get_logger
from codefactory.core.text import parse_json
from codefactory.modelproxy.grants import GrantState, ModelGrants

log = get_logger(__name__)

DEFAULT_MAX_REQUEST_BYTES = 8 * 1024 * 1024
UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)
BYTES_PER_TOKEN = 4  # the estimate used only when upstream reports no usage
MAX_SSE_LINE = 1024 * 1024
MAX_CLIENT_TAGS = 10
MAX_CALLS_IN_FLIGHT = 3
"""Calls one task's token may have in flight: an agent makes one at a time (sub-agents a few); more would let
parallel calls run past the budget, which is checked before each call."""
SLOT_MAX_AGE_S = 900.0
"""A slot whose call end was never seen is freed after this (longer than any upstream read)."""
_CLIENT_TAG = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_RESERVED_TAG_PREFIXES = ("task-", "owner-")


class _TooLarge(Exception):
    pass


def _error(status: int, code: str, message: str) -> JSONResponse:
    """An OpenAI-shaped error body, so the agent's client reports it sensibly."""
    return JSONResponse({"error": {"message": message, "type": code, "code": code}}, status_code=status)


def _bearer(request: Request) -> str:
    value = request.headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def merged_tags(state: GrantState, client_value: str | None) -> str:
    """The proxy's own tags first; harmless client tags (e.g. ``profile-default``) after. A sandbox cannot set or
    spoof ``task-``/``owner-`` tags."""
    tags = list(state.tags)
    for raw in (client_value or "").split(","):
        tag = raw.strip()
        if len(tags) >= len(state.tags) + MAX_CLIENT_TAGS:
            break
        if _CLIENT_TAG.match(tag) and not tag.startswith(_RESERVED_TAG_PREFIXES) and tag not in tags:
            tags.append(tag)
    return ",".join(tags)


Usage = tuple[int, int, float | None]


def _usage(payload: object) -> Usage | None:
    """``(prompt_tokens, completion_tokens, reported cost or None)`` from a completion or chunk, when it reports
    usage."""
    if not isinstance(payload, dict):
        return None
    usage = cast(dict[str, Any], payload).get("usage")
    if not isinstance(usage, dict):
        return None
    fields = cast(dict[str, Any], usage)
    prompt, completion = fields.get("prompt_tokens"), fields.get("completion_tokens")
    if not isinstance(prompt, int) or not isinstance(completion, int):
        return None
    cost = fields.get("cost")
    reported = float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None
    return prompt, completion, reported


class _SseUsage:
    """Finds the usage report in a server-sent event stream without changing the stream."""

    def __init__(self) -> None:
        self._buffer = b""
        self.usage: Usage | None = None
        self.bytes_seen = 0

    def feed(self, chunk: bytes) -> None:
        self.bytes_seen += len(chunk)
        self._buffer += chunk
        *lines, self._buffer = self._buffer.split(b"\n")
        if len(self._buffer) > MAX_SSE_LINE:  # a line this long carries no usage report we can use
            self._buffer = b""
        for line in lines:
            self._line(line.strip())

    def _line(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if not data or data == b"[DONE]":
            return
        try:
            found = _usage(parse_json(data))
        except ValueError:
            return
        if found is not None:
            self.usage = found


class ModelProxyApp:
    """The ASGI app plus its upstream HTTP client. ``asgi`` is what a server runs; ``aclose`` releases the client."""

    def __init__(
        self,
        grants: ModelGrants,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
        max_in_flight: int = MAX_CALLS_IN_FLIGHT,
    ) -> None:
        self.grants = grants
        self.max_request_bytes = max_request_bytes
        self.max_in_flight = max_in_flight
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self.asgi = Starlette(
            routes=[
                Route("/healthz", self._healthz, methods=["GET"]),
                Route("/v1/models", self._models, methods=["GET"]),
                Route("/v1/chat/completions", self._chat, methods=["POST"]),
            ],
            lifespan=self._lifespan,
        )

    @contextlib.asynccontextmanager
    async def _lifespan(self, app: Starlette) -> AsyncGenerator[None]:
        yield
        await self.aclose()

    async def aclose(self) -> None:
        """Close the upstream client. Safe to call more than once; the app makes a new client if used again."""
        http, self._http = self._http, None
        if http is not None:
            await http.aclose()

    @property
    def _client(self) -> httpx.AsyncClient:
        """The upstream client, made on first use (again after ``aclose``). ``trust_env=False``: the worker's own
        proxy settings never apply to calls that carry the real key. It remembers no cookies: all tasks share it, and
        nothing a provider sets for one of them may go out with another's calls."""
        if self._http is None:
            forgetful = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))
            self._http = httpx.AsyncClient(
                transport=self._transport, timeout=UPSTREAM_TIMEOUT, trust_env=False, cookies=forgetful
            )
        return self._http

    # ---------------------------------------------------------------------------------------------- helpers

    def _authenticate(self, request: Request) -> GrantState | None:
        state = self.grants.authenticate(_bearer(request))
        if state is None:
            log.warning("model_proxy_denied", reason="invalid_token", path=request.url.path)
        return state

    def _upstream_headers(self, state: GrantState, request: Request) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {state.upstream.api_key.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": request.headers.get("accept", "application/json"),
            "Accept-Encoding": "identity",
            "X-Vizhi-Tags": merged_tags(state, request.headers.get("x-vizhi-tags")),
        }

    async def _read_body(self, request: Request) -> bytes:
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdecimal() and int(declared) > self.max_request_bytes:
            raise _TooLarge
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > self.max_request_bytes:
                raise _TooLarge
        return bytes(body)

    def _charge(self, state: GrantState, usage: Usage | None, *, sent: int, received: int) -> None:
        estimated = usage is None
        prompt, completion, reported = usage or (sent // BYTES_PER_TOKEN, received // BYTES_PER_TOKEN, None)
        cost = state.charge(prompt, completion, reported)
        log.info(
            "model_proxy_call",
            task_id=state.task_id,
            model=state.model.model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            estimated=estimated,
            cost_usd=round(cost, 6),
            spent_usd=round(state.spent_usd, 6),
        )

    # ---------------------------------------------------------------------------------------------- routes

    async def _healthz(self, request: Request) -> Response:
        return PlainTextResponse("ok")

    async def _models(self, request: Request) -> Response:
        state = self._authenticate(request)
        if state is None:
            return _error(401, "invalid_token", "Invalid or revoked model token.")
        try:
            upstream = await self._client.get(
                state.upstream.v1_url("models"), headers=self._upstream_headers(state, request)
            )
        except httpx.HTTPError:
            log.warning("model_proxy_upstream_failed", task_id=state.task_id, path="models")
            return _error(502, "upstream_unavailable", "The model service could not be reached.")
        if upstream.status_code != 200:
            return Response(upstream.content, status_code=upstream.status_code, media_type="application/json")
        try:
            listing: object = upstream.json()
        except ValueError:
            return _error(502, "upstream_invalid", "The model service sent an invalid model list.")
        data = cast(dict[str, Any], listing).get("data") if isinstance(listing, dict) else None
        entries: list[object] = cast(list[object], data) if isinstance(data, list) else []
        granted: list[dict[str, Any]] = []
        for entry in entries:
            if isinstance(entry, dict) and cast(dict[str, Any], entry).get("id") == state.model.model:
                granted.append(cast(dict[str, Any], entry))
        return JSONResponse({"object": "list", "data": granted})

    async def _chat(self, request: Request) -> Response:
        state = self._authenticate(request)
        if state is None:
            return _error(401, "invalid_token", "Invalid or revoked model token.")
        try:
            raw = await self._read_body(request)
        except _TooLarge:
            log.warning("model_proxy_denied", reason="too_large", task_id=state.task_id)
            return _error(413, "request_too_large", f"Requests are limited to {self.max_request_bytes} bytes.")
        except ClientDisconnect:
            return Response(status_code=499)
        try:
            parsed: object = parse_json(raw)
        except ValueError:
            return _error(400, "invalid_json", "The request body is not valid JSON.")
        if not isinstance(parsed, dict):
            return _error(400, "invalid_json", "The request body must be a JSON object.")
        body = cast(dict[str, Any], parsed)
        if body.get("model") != state.model.model:
            log.warning("model_proxy_denied", reason="model_not_allowed", task_id=state.task_id)
            return _error(403, "model_not_allowed", f"This task may only use the model {state.model.model!r}.")
        if state.over_budget():
            log.warning("model_proxy_denied", reason="budget_exceeded", task_id=state.task_id)
            return _error(402, "budget_exceeded", "This task has used its whole model budget.")

        ticket = state.enter(limit=self.max_in_flight, max_age_s=SLOT_MAX_AGE_S, now=time.monotonic())
        if ticket is None:
            log.warning("model_proxy_denied", reason="too_many_in_flight", task_id=state.task_id)
            return _error(429, "too_many_requests", "Too many model calls at once for this task.")
        try:
            response = await self._forward(state, request, body, ticket)
        except BaseException:
            state.leave(ticket)
            raise
        if not isinstance(response, StreamingResponse):
            state.leave(ticket)
        return response

    async def _forward(self, state: GrantState, request: Request, body: dict[str, Any], ticket: int) -> Response:
        """Send the call upstream. A streamed answer frees its slot when the stream ends (``_relay``)."""
        stream = body.get("stream") is True
        if stream:
            options = body.get("stream_options")
            body["stream_options"] = {**(cast(dict[str, Any], options) if isinstance(options, dict) else {})}
            body["stream_options"]["include_usage"] = True
        content = json.dumps(body).encode()
        upstream_request = self._client.build_request(
            "POST",
            state.upstream.v1_url("chat/completions"),
            headers=self._upstream_headers(state, request),
            content=content,
        )
        try:
            upstream = await self._client.send(upstream_request, stream=stream)
        except httpx.HTTPError:
            log.warning("model_proxy_upstream_failed", task_id=state.task_id, path="chat/completions")
            return _error(502, "upstream_unavailable", "The model service could not be reached.")

        media_type = upstream.headers.get("content-type", "application/json")
        if not stream or upstream.status_code >= 400:
            try:
                data = await upstream.aread()
            finally:
                await upstream.aclose()
            if upstream.status_code < 400:
                usage: Usage | None = None
                with contextlib.suppress(ValueError):
                    usage = _usage(parse_json(data))
                self._charge(state, usage, sent=len(content), received=len(data))
            else:
                log.warning("model_proxy_upstream_status", task_id=state.task_id, status=upstream.status_code)
            return Response(data, status_code=upstream.status_code, media_type=media_type)

        return StreamingResponse(
            self._relay(state, upstream, sent=len(content), ticket=ticket),
            status_code=upstream.status_code,
            media_type=media_type,
        )

    async def _relay(
        self, state: GrantState, upstream: httpx.Response, *, sent: int, ticket: int | None = None
    ) -> AsyncIterator[bytes]:
        scanner = _SseUsage()
        try:
            async for chunk in upstream.aiter_bytes():
                if state.revoked:  # the task ended while the model was still answering
                    log.warning("model_proxy_stream_cut", task_id=state.task_id, reason="revoked")
                    break
                scanner.feed(chunk)
                yield chunk
        finally:
            if ticket is not None:
                state.leave(ticket)
            await upstream.aclose()
            self._charge(state, scanner.usage, sent=sent, received=scanner.bytes_seen)

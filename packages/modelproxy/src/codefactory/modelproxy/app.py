"""The proxy's HTTP surface: OpenAI-compatible ``POST /v1/chat/completions`` and ``GET /v1/models`` (brief 02 WS-P 1).

Every request needs a live grant token (``Authorization: Bearer sk-cf-…``). The proxy then

- refuses a body over ``max_request_bytes`` (413), one that is not a JSON object (400), a model other than the granted
  one (403) and a task whose spend reached its budget (402: OpenAI clients do not retry it); after ``MAX_REFUSALS`` of
  these in a minute it does not read the task's requests for the rest of it (429);
- forwards with the real key, only the headers it chose (content type, accept, ``X-Vizhi-Tags`` with task and owner)
  and only the fields of the body that cannot change who answers and at what price (``request.py``);
- streams server-sent events through unchanged, asking upstream for a final usage chunk
  (``stream_options.include_usage``), and charges ``usage × the profile's prices`` to the grant when the call ends.
  Without a usage report it charges an estimate (4 bytes per token). When only the provider knows the price, it reads
  on after the sandbox hung up, for the report.

It never logs bodies, tokens or keys; log lines carry task id, model, status, token counts and cost only.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, cast

import httpx
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from codefactory.core import get_logger
from codefactory.core.text import json_bytes, parse_json
from codefactory.modelproxy.grants import GrantState, ModelGrants
from codefactory.modelproxy.request import for_provider, least_tokens, too_many_parts

log = get_logger(__name__)

DEFAULT_MAX_REQUEST_BYTES = 8 * 1024 * 1024
# An answer that is not streamed sends nothing until it is whole. Longer than a model endpoint needs for one (the bridge
# gives up after 600 s), shorter than the agent's own client waits (MODEL_CALL_TIMEOUT_S, 870 s).
UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=840.0, write=60.0, pool=10.0)
BYTES_PER_TOKEN = 4  # the estimate used only when upstream reports no usage
MAX_SSE_LINE = 1024 * 1024
MAX_CLIENT_TAGS = 10
MAX_CALLS_IN_FLIGHT = 3
"""Calls one task's token may have in flight: an agent makes one at a time (sub-agents a few); more would let
parallel calls run past the budget, which is checked before each call."""
SLOT_MAX_AGE_S = 900.0
"""A slot whose call end was never seen is freed after this (longer than any upstream read)."""
MAX_REFUSALS = 30
"""Requests of one task that were wrong, in a minute. Reading one takes time from all tasks of the worker."""
KEEP_ALIVE_S = 25.0
"""An answer that is not streamed says nothing until the model is done, and what stands between a user's machine and the
gateway (a load balancer, a home router) breaks off connections that say nothing, often after a minute. So a blank goes
out this often, which JSON allows in front of a value."""
OVER_CHECK_S = 1.0
"""How often a waiting call looks whether its task has ended: then nobody needs the answer, and the model stops."""
READ_ON_S = 60.0
MAX_REPORTED = 10**9
"""Tokens or dollars of one call that are believed."""
_BROKE_OFF = (
    b'\n\ndata: {"error": {"message": "The model service broke off its answer.", "type": "upstream_broke_off", '
    b'"code": "upstream_broke_off"}}\n\n'
)
_AT_ONCE = {"X-Accel-Buffering": "no"}  # nginx would keep the blanks back until it has a page of them
_ACCEPT = ("application/json", "text/event-stream", "*/*")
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
    if not (0 <= prompt <= MAX_REPORTED and 0 <= completion <= MAX_REPORTED):
        return None
    cost = fields.get("cost")
    believed = isinstance(cost, int | float) and not isinstance(cost, bool) and 0 <= cost <= MAX_REPORTED
    return prompt, completion, float(cast(float, cost)) if believed else None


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


KEY_MIN = 16
"""Shorter ones may be no key at all: "none", "EMPTY", "x", for a model server on one's own computer."""


async def _ended(work: asyncio.Future[Any]) -> None:
    """``work``, stopped when it still runs. How it ended is looked at: nobody else does any more, and asyncio reports
    a failure that nobody saw."""
    if not work.done():
        work.cancel()
        await asyncio.wait({work})
    if not work.cancelled():
        work.exception()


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
        self._unfinished: set[asyncio.Task[Any]] = set()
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
        for task in list(self._unfinished):
            task.cancel()
        await asyncio.gather(*self._unfinished, return_exceptions=True)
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
            "Accept": accept if (accept := request.headers.get("accept")) in _ACCEPT else _ACCEPT[0],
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

    def _refuse(self, state: GrantState, status: int, code: str, message: str) -> Response:
        state.refused(time.monotonic())
        log.warning("model_proxy_denied", reason=code, task_id=state.task_id)
        return _error(status, code, message)

    def _without_key(self, state: GrantState, data: bytes, *, error: bool) -> bytes:
        """Providers repeat the key they were given in some errors, and a test endpoint all headers. A short one also
        stands in the code that the model writes, where taking it out would change the code: it is taken out of errors
        only, and there as a word of its own ("maximum context" stays readable with the key "x")."""
        key = state.upstream.api_key.get_secret_value().encode()
        if len(key) >= KEY_MIN:
            return data.replace(key, b"[REDACTED]")
        if not key or not error:
            return data
        return re.sub(rb"(?<![A-Za-z0-9])" + re.escape(key) + rb"(?![A-Za-z0-9])", b"[REDACTED]", data)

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
            data = self._without_key(state, upstream.content, error=True)
            return Response(data, status_code=upstream.status_code, media_type="application/json")
        try:
            listing: object = parse_json(upstream.content)
        except ValueError:
            return _error(502, "upstream_invalid", "The model service sent an invalid model list.")
        found = cast(dict[str, Any], listing).get("data") if isinstance(listing, dict) else None
        entries: list[object] = cast(list[object], found) if isinstance(found, list) else []
        granted: list[dict[str, Any]] = []
        for entry in entries:
            if isinstance(entry, dict) and cast(dict[str, Any], entry).get("id") == state.model.model:
                granted.append(cast(dict[str, Any], entry))
        return JSONResponse({"object": "list", "data": granted})

    async def _chat(self, request: Request) -> Response:
        state = self._authenticate(request)
        if state is None:
            return _error(401, "invalid_token", "Invalid or revoked model token.")
        if state.refusals(time.monotonic()) >= MAX_REFUSALS:
            return _error(429, "too_many_wrong_requests", "Too many wrong requests. Wait a minute.")
        if state.over_budget():
            return self._refuse(state, 402, "budget_exceeded", "This task has used its whole model budget.")
        try:
            raw = await self._read_body(request)
        except _TooLarge:
            message = f"Requests are limited to {self.max_request_bytes} bytes."
            return self._refuse(state, 413, "request_too_large", message)
        except ClientDisconnect:
            return Response(status_code=499)
        if state.refusals(time.monotonic()) >= MAX_REFUSALS:  # others were refused while this one arrived
            return _error(429, "too_many_wrong_requests", "Too many wrong requests. Wait a minute.")
        if too_many_parts(raw):
            return self._refuse(state, 413, "request_too_large", "The request has too many parts.")
        try:
            parsed: object = parse_json(raw)
        except ValueError:
            return self._refuse(state, 400, "invalid_json", "The request body is not valid JSON.")
        if not isinstance(parsed, dict):
            return self._refuse(state, 400, "invalid_json", "The request body must be a JSON object.")
        body = cast(dict[str, Any], parsed)
        if body.get("model") != state.model.model:
            message = f"This task may only use the model {state.model.model!r}."
            return self._refuse(state, 403, "model_not_allowed", message)
        if state.over_budget():  # another call ended while this one arrived
            return self._refuse(state, 402, "budget_exceeded", "This task has used its whole model budget.")

        least = state.cost(least_tokens(body), 0)
        if not state.affords(least):
            return self._refuse(state, 402, "budget_exceeded", "This call costs more than what is left of the budget.")

        ticket = state.enter(limit=self.max_in_flight, max_age_s=SLOT_MAX_AGE_S, now=time.monotonic(), least_usd=least)
        if ticket is None:
            log.warning("model_proxy_denied", reason="too_many_in_flight", task_id=state.task_id)
            return _error(429, "too_many_requests", "Too many model calls at once for this task.")
        if body.get("stream") is not True:
            return await self._whole(state, request, body, ticket)
        try:
            response = await self._forward(state, request, body, ticket)
        except BaseException:
            state.leave(ticket)
            raise
        if not isinstance(response, StreamingResponse):
            state.leave(ticket)
        return response

    async def _whole(self, state: GrantState, request: Request, body: dict[str, Any], ticket: int) -> Response:
        """An answer in one piece. Making it goes on when the caller hangs up: it costs money, and only its end says
        how much."""
        making = asyncio.create_task(self._forward(state, request, body, ticket))
        self._unfinished.add(making)

        def made(task: asyncio.Task[Response]) -> None:
            state.leave(ticket)
            self._unfinished.discard(task)
            if not task.cancelled() and (error := task.exception()) is not None:  # the caller may have hung up
                log.error("model_proxy_failed", task_id=state.task_id, error=type(error).__name__, exc_info=error)

        making.add_done_callback(made)
        await asyncio.wait({making}, timeout=KEEP_ALIVE_S)
        if making.done():
            return making.result()
        return StreamingResponse(self._kept_alive(state, making), media_type="application/json", headers=_AT_ONCE)

    async def _kept_alive(self, state: GrantState, making: asyncio.Task[Response]) -> AsyncIterator[bytes]:
        while not making.done():
            yield b" "
            await asyncio.wait({making}, timeout=KEEP_ALIVE_S)
        try:
            response = making.result()
        except Exception:  # logged when it happened
            response = _error(500, "internal_error", "Internal server error.")
        if response.status_code < 400:
            yield bytes(response.body)
            return
        # The status went out long ago. Clients read an error in the body too, with its status as the code.
        kind, message = "upstream_error", "The model service answered with an error."
        with contextlib.suppress(ValueError):
            said: Any = parse_json(bytes(response.body))
            if isinstance(said, dict) and isinstance(error := cast(dict[str, Any], said).get("error"), dict):
                told = cast(dict[str, Any], error)
                kind, message = str(told.get("type") or kind), str(told.get("message") or message)
        yield json_bytes({"error": {"message": message, "type": kind, "code": response.status_code}})

    async def _send(self, state: GrantState, request: httpx.Request, *, stream: bool) -> httpx.Response | None:
        """The model service's answer; None when the task ended meanwhile (the model then stops too)."""
        sending = asyncio.ensure_future(self._client.send(request, stream=stream))
        try:
            while not sending.done():
                if state.revoked:
                    return None
                await asyncio.wait({sending}, timeout=OVER_CHECK_S)
            return sending.result()
        finally:
            await _ended(sending)

    async def _forward(self, state: GrantState, request: Request, body: dict[str, Any], ticket: int) -> Response:
        """Send the call upstream. A streamed answer frees its slot when the stream ends (``_relay``)."""
        stream = body.get("stream") is True
        body, left_out = for_provider(body, state.model)
        if unknown := [name for name in left_out if state.first_time(name)]:
            log.warning("model_proxy_fields_left_out", task_id=state.task_id, fields=unknown)
        content = json_bytes(body)
        upstream_request = self._client.build_request(
            "POST",
            state.upstream.v1_url("chat/completions"),
            headers=self._upstream_headers(state, request),
            content=content,
        )
        try:
            upstream = await self._send(state, upstream_request, stream=stream)
        except httpx.ReadTimeout:
            log.warning("model_proxy_upstream_slow", task_id=state.task_id, path="chat/completions")
            return _error(504, "upstream_timeout", "The model did not answer in time.")
        except httpx.HTTPError:
            log.warning("model_proxy_upstream_failed", task_id=state.task_id, path="chat/completions")
            return _error(502, "upstream_unavailable", "The model service could not be reached.")
        if upstream is None:
            log.info("model_proxy_call_cut", task_id=state.task_id, reason="revoked")
            return _error(401, "invalid_token", "Invalid or revoked model token.")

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
                if upstream.status_code in (400, 404, 413, 422):  # the request was wrong, and is free
                    state.refused(time.monotonic())
            data = self._without_key(state, data, error=upstream.status_code >= 400)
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
        chunks = upstream.aiter_bytes()
        reading: asyncio.Task[bytes | None] | None = None
        complete = False

        def account() -> None:
            if ticket is not None:
                state.leave(ticket)
            self._charge(state, scanner.usage, sent=sent, received=scanner.bytes_seen)

        async def close(last: asyncio.Task[bytes | None] | None) -> None:
            if last is not None:
                await _ended(last)
            await upstream.aclose()

        async def read_on(last: asyncio.Task[bytes | None] | None) -> None:
            """Only the provider knows what this call costs, and says it at the end."""
            try:
                with contextlib.suppress(httpx.HTTPError, httpx.StreamError, TimeoutError):
                    async with asyncio.timeout(READ_ON_S):
                        chunk = await last if last is not None else await anext(chunks, None)
                        while chunk is not None and not state.revoked:
                            scanner.feed(chunk)
                            if scanner.usage is not None:
                                break
                            chunk = await anext(chunks, None)
            finally:
                account()
                await close(last)

        try:
            while True:
                reading = asyncio.ensure_future(anext(chunks, None))
                chunk = await asyncio.shield(reading)
                reading = None
                if chunk is None:
                    complete = True
                    break
                if state.revoked:  # the task ended while the model was still answering
                    log.warning("model_proxy_stream_cut", task_id=state.task_id, reason="revoked")
                    break
                scanner.feed(chunk)
                yield chunk
        except httpx.HTTPError as error:
            reading, complete = None, True
            log.warning("model_proxy_upstream_broke_off", task_id=state.task_id, error=type(error).__name__)
            yield _BROKE_OFF  # said in the stream: its status went out long ago, and just ending looks like an answer
        finally:
            # The sandbox may have hung up: then this runs cancelled, and the first `await` would be the end of it.
            unknown_cost = scanner.usage is None and not state.priced and state.budget_usd is not None
            if unknown_cost and not complete and not state.revoked:
                self._afterwards(read_on(reading))
            else:
                account()
                self._afterwards(close(reading))

    def _afterwards(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._unfinished.add(task)
        task.add_done_callback(self._unfinished.discard)

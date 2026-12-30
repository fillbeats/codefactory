"""The bridge's HTTP surface: OpenAI-compatible ``POST /v1/chat/completions``, ``GET /v1/models`` and ``GET /stats``.

Every request needs ``Authorization: Bearer <key>`` (the key the bridge was started with). Streaming requests get
the whole reply as one server-sent event chunk, then a usage chunk and ``[DONE]``.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import time
from collections.abc import AsyncIterator, Coroutine
from typing import Any, cast

from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from codefactory.acpmodel.bridge import MODEL_ALIASES, REFUSED, Bridge, BridgeError
from codefactory.core import get_logger
from codefactory.core.text import json_bytes, parse_json

log = get_logger(__name__)

MAX_REQUEST_BYTES = 16 * 1024 * 1024
HUNG_UP_CHECK_S = 1.0


def _error(status: int, code: str, message: str, *, retry_after_s: float | None = None) -> JSONResponse:
    headers = {"Retry-After": str(math.ceil(retry_after_s))} if retry_after_s else None
    kind = "invalid_request_error" if code == REFUSED else code  # the pair that clients take for a refusal
    return JSONResponse(
        {"error": {"message": message, "type": kind, "code": code}}, status_code=status, headers=headers
    )


def _authorized(request: Request, key: str) -> bool:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), key.encode())


def _chunks(completion: dict[str, Any]) -> AsyncIterator[bytes]:
    async def gen() -> AsyncIterator[bytes]:
        choice = cast(dict[str, Any], completion["choices"][0])
        message = cast(dict[str, Any], choice["message"])
        delta: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
        if message.get("tool_calls"):
            delta["tool_calls"] = [
                {**call, "index": i} for i, call in enumerate(cast(list[dict[str, Any]], message["tool_calls"]))
            ]
        base = {k: completion[k] for k in ("id", "created", "model")} | {"object": "chat.completion.chunk"}
        first = base | {"choices": [{"index": 0, "delta": delta, "finish_reason": choice["finish_reason"]}]}
        yield f"data: {json.dumps(first)}\n\n".encode()
        yield f"data: {json.dumps(base | {'choices': [], 'usage': completion['usage']})}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return gen()


async def _unless_hung_up(request: Request, work: Coroutine[Any, Any, dict[str, Any]]) -> dict[str, Any]:
    """The reply; ``ClientDisconnect`` when the caller hung up meanwhile (a cancelled task, a closed chat). The model is
    stopped then: it would go on for minutes, at the expense of the login behind this bridge."""
    making = asyncio.create_task(work)
    try:
        while not making.done():
            await asyncio.wait({making}, timeout=HUNG_UP_CHECK_S)
            if not making.done() and await request.is_disconnected():
                raise ClientDisconnect
        return making.result()
    finally:
        if not making.done():
            making.cancel()
            await asyncio.wait({making})


def create_app(bridge: Bridge, *, api_key: str) -> Starlette:
    if not api_key:
        raise ValueError("the bridge needs an API key")

    async def completions(request: Request) -> Response:
        if not _authorized(request, api_key):
            return _error(401, "unauthorized", "A valid bearer key is required.")
        raw = bytearray()
        try:
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > MAX_REQUEST_BYTES:
                    return _error(413, "too_large", "The request is too large.")
        except ClientDisconnect:
            return Response(status_code=499)
        try:
            body = parse_json(json_bytes(parse_json(bytes(raw))) if b"\\ud" in raw.lower() else bytes(raw))
        except ValueError:
            return _error(400, "invalid_json", "The body is not JSON.")
        if not isinstance(body, dict):
            return _error(400, "invalid_request", "The body must be a JSON object.")
        payload = cast(dict[str, Any], body)
        started = time.monotonic()
        try:
            completion = await _unless_hung_up(
                request,
                bridge.complete(
                    payload,
                    tags=request.headers.get("x-vizhi-tags"),
                    conversation=request.headers.get("x-vizhi-conversation-id"),
                ),
            )
        except ClientDisconnect:
            log.info("acp completion stopped: nobody waits for it", seconds=round(time.monotonic() - started, 2))
            return Response(status_code=499)
        except BridgeError as error:
            log.warning("acp completion failed", code=error.code, status=error.status, reason=str(error)[:300])
            return _error(error.status, error.code, str(error), retry_after_s=error.retry_after_s)
        log.info(
            "acp completion",
            model=payload.get("model"),
            tool_calls=len(completion["choices"][0]["message"].get("tool_calls") or []),
            seconds=round(time.monotonic() - started, 2),
            **{k: completion["usage"][k] for k in ("prompt_tokens", "completion_tokens")},
        )
        if payload.get("stream"):
            return StreamingResponse(_chunks(completion), media_type="text/event-stream")
        return JSONResponse(completion)

    async def models(request: Request) -> Response:
        if not _authorized(request, api_key):
            return _error(401, "unauthorized", "A valid bearer key is required.")
        names = ["acp-default", *MODEL_ALIASES]
        return JSONResponse(
            {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "acp"} for n in names]}
        )

    async def stats(request: Request) -> Response:
        if not _authorized(request, api_key):
            return _error(401, "unauthorized", "A valid bearer key is required.")
        return JSONResponse({task: s.as_dict() for task, s in bridge.stats.items()})

    return Starlette(
        routes=[
            Route("/v1/chat/completions", completions, methods=["POST"]),
            Route("/chat/completions", completions, methods=["POST"]),
            Route("/v1/models", models, methods=["GET"]),
            Route("/stats", stats, methods=["GET"]),
        ]
    )

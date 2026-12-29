"""``/v1``: tasks, events and a resumable event stream for Superfill's server (signed, see ``signing.py``).

Every route answers only the signed user's own tasks; another user's task is a 404, like a task that does not exist.

``GET /v1/tasks/{id}/stream`` is Server-Sent Events. Each event is a ``TaskEvent`` as JSON with ``id: <seq>``, so a
reconnecting ``EventSource`` resumes with ``Last-Event-ID`` (or ``?after=<seq>``). The stream polls the store, sends
a ``: keepalive`` comment when idle, and ends with ``event: end`` (data: the final status) once the task is terminal
and every event was sent. It also ends after ``stream_max_s``; clients reconnect and resume.
"""

# No ``from __future__ import annotations`` here: FastAPI must evaluate ``Depends(signed_user)``, a closure.

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from codefactory.api.signing import USER_HEADER, SignatureError, request_message, verify
from codefactory.contracts import REPOSITORY_PATTERN, TaskRecord
from codefactory.contracts.tools import SIGNATURE_HEADER, TIMESTAMP_HEADER
from codefactory.core import Clock, get_logger
from codefactory.store import TaskStore

_log = get_logger("codefactory.api.v1")


BATCH = 50
"""Events a stream reads at once: each can be 32 KB, and every open stream holds a batch."""


@dataclass(frozen=True, slots=True)
class StreamSettings:
    poll_s: float = 1.0
    heartbeat_s: float = 15.0
    max_s: float = 3600.0


def request_target(request: Request) -> str:
    """The path and query exactly as sent (what the signature covers)."""
    raw: Any = request.scope.get("raw_path")
    path = raw.decode("latin-1") if isinstance(raw, bytes) else request.url.path
    query: Any = request.scope.get("query_string", b"")
    query_text = query.decode("latin-1") if isinstance(query, bytes) else ""
    return f"{path}?{query_text}" if query_text else path


def _sse(*, data: str, event: str | None = None, event_id: int | None = None) -> str:
    lines = [f"event: {event}"] if event else []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"data: {data}")
    return "\n".join(lines) + "\n\n"


def _resume_from(last_event_id: str | None, after: int) -> int:
    text = (last_event_id or "").strip()
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 10 else after


def v1_router(*, store: TaskStore, secret: str, clock: Clock, stream: StreamSettings) -> APIRouter:
    async def signed_user(request: Request) -> str:
        user_id = request.headers.get(USER_HEADER, "")
        try:
            if not user_id or len(user_id) > 100:
                raise SignatureError("missing_user")
            verify(
                secret,
                timestamp=request.headers.get(TIMESTAMP_HEADER),
                signature=request.headers.get(SIGNATURE_HEADER),
                message=request_message(request.method, request_target(request), user_id),
                now=clock.now().timestamp(),
            )
        except SignatureError as error:
            _log.warning("v1.unauthorized", path=request.url.path[:200], reason=error.reason)
            raise HTTPException(status_code=401, detail="invalid signature") from None
        return user_id

    router = APIRouter(prefix="/v1")

    async def own_task(task_id: str, user_id: str) -> TaskRecord:
        record = await store.get_task(task_id)
        if record is None or record.owner != user_id:
            raise HTTPException(status_code=404, detail="task not found")
        return record

    @router.get("/tasks")
    async def list_tasks(  # pyright: ignore[reportUnusedFunction]
        user_id: Annotated[str, Depends(signed_user)],
        repository: Annotated[str | None, Query(pattern=REPOSITORY_PATTERN)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> dict[str, Any]:
        records = await store.list_tasks(owner=user_id, repository=repository, limit=limit)
        return {"tasks": [record.model_dump(mode="json") for record in records]}

    @router.get("/tasks/{task_id}")
    async def get_task(task_id: str, user_id: Annotated[str, Depends(signed_user)]) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return (await own_task(task_id, user_id)).model_dump(mode="json")

    @router.get("/tasks/{task_id}/events")
    async def list_events(  # pyright: ignore[reportUnusedFunction]
        task_id: str,
        user_id: Annotated[str, Depends(signed_user)],
        after: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 500,
    ) -> dict[str, Any]:
        record = await own_task(task_id, user_id)
        events = await store.list_events(task_id, after_seq=after, limit=limit)
        return {
            "task_id": task_id,
            "status": record.status.value,
            "last_event_seq": record.last_event_seq,
            "events": [event.model_dump(mode="json") for event in events],
        }

    @router.get("/tasks/{task_id}/stream", response_model=None)
    async def stream_events(  # pyright: ignore[reportUnusedFunction]
        task_id: str,
        request: Request,
        user_id: Annotated[str, Depends(signed_user)],
        after: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    ) -> StreamingResponse:
        await own_task(task_id, user_id)
        cursor = _resume_from(request.headers.get("last-event-id"), after)

        async def events() -> AsyncIterator[str]:
            nonlocal cursor
            started = idle_since = clock.monotonic()
            while True:
                batch = await store.list_events(task_id, after_seq=cursor, limit=BATCH)
                for event in batch:
                    cursor = event.seq
                    yield _sse(data=json.dumps(event.model_dump(mode="json")), event_id=event.seq)
                if batch:
                    idle_since = clock.monotonic()
                    continue
                record = await store.get_task(task_id)
                if record is None or record.status.is_terminal:
                    # Events are written before the final status: one more read catches the last of them.
                    while batch := await store.list_events(task_id, after_seq=cursor, limit=BATCH):
                        for event in batch:
                            cursor = event.seq
                            yield _sse(data=json.dumps(event.model_dump(mode="json")), event_id=event.seq)
                    final = record.status.value if record else "unknown"
                    yield _sse(event="end", data=json.dumps({"status": final, "last_event_seq": cursor}))
                    return
                now = clock.monotonic()
                if now - started >= stream.max_s:
                    return
                if now - idle_since >= stream.heartbeat_s:
                    idle_since = now
                    yield ": keepalive\n\n"
                await asyncio.sleep(stream.poll_s)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router

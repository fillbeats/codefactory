"""``/healthz`` (process up), ``/readyz`` (store reachable) and ``/metrics`` (Prometheus text). No auth: serve them
on the private network only; they reveal counts, never task content."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse, PlainTextResponse

from codefactory.contracts import TaskStatus
from codefactory.core import get_logger
from codefactory.store import TaskCounts, TaskStore

READY_TIMEOUT_S = 5.0
_log = get_logger("codefactory.api.ops")


def render_metrics(*, pending_jobs: int, tasks_by_status: dict[TaskStatus, int] | None) -> str:
    lines = [
        "# HELP codefactory_jobs_pending Jobs waiting to be claimed by a worker.",
        "# TYPE codefactory_jobs_pending gauge",
        f"codefactory_jobs_pending {pending_jobs}",
    ]
    if tasks_by_status is not None:
        lines += [
            "# HELP codefactory_tasks Tasks by status.",
            "# TYPE codefactory_tasks gauge",
            *(f'codefactory_tasks{{status="{s.value}"}} {tasks_by_status.get(s, 0)}' for s in TaskStatus),
        ]
    return "\n".join(lines) + "\n"


def ops_router(*, store: TaskStore) -> APIRouter:
    router = APIRouter()

    @router.get("/healthz")
    async def healthz() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"status": "ok"}

    @router.get("/readyz", response_model=None)
    async def readyz() -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        try:
            await asyncio.wait_for(store.pending_jobs(), timeout=READY_TIMEOUT_S)
        except Exception as error:  # any failure means "not ready"; the type is enough for the log
            _log.warning("readyz.store_unreachable", error=type(error).__name__)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @router.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        counts = await store.count_tasks_by_status() if isinstance(store, TaskCounts) else None
        body = render_metrics(pending_jobs=await store.pending_jobs(), tasks_by_status=counts)
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4; charset=utf-8")

    return router

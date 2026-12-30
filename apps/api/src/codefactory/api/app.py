"""``create_app(settings, store)``: the Code Factory HTTP API (D-14). It only stores and enqueues (never runs work).

The caller owns the store: ``create_app`` never closes it (``python -m codefactory.api`` does, on shutdown).
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

from codefactory.api.ops import ops_router
from codefactory.api.tools import ArtifactFiles, tools_router
from codefactory.api.v1 import StreamSettings, v1_router
from codefactory.contracts import CONTRACT_VERSION
from codefactory.core import Clock, ConfigError, Settings, SystemClock, get_logger
from codefactory.core.user_settings import profile_facts
from codefactory.store import TaskStore

_log = get_logger("codefactory.api")


def create_app(
    settings: Settings,
    store: TaskStore,
    *,
    clock: Clock | None = None,
    stream: StreamSettings | None = None,
) -> FastAPI:
    """Build the app. Needs ``settings.superfill_secret`` (``CF_SUPERFILL_SECRET``); raises ``ConfigError`` without."""
    if settings.superfill_secret is None or not settings.superfill_secret.get_secret_value():
        raise ConfigError("superfill_secret_missing", "Set CF_SUPERFILL_SECRET (Superfill's CODE_FACTORY_SECRET).")
    secret = settings.superfill_secret.get_secret_value()
    if not settings.cloud_tasks and not settings.machine_public_url:
        raise ConfigError(
            "nothing_runs_tasks",
            "With CF_CLOUD_TASKS=false only users' own computers run tasks: set CF_MACHINE_PUBLIC_URL.",
        )
    used_clock: Clock = clock or SystemClock()
    offered = profile_facts(settings)
    if offered.default != settings.default_profile:
        _log.warning(
            "default_profile_not_usable",
            wanted=settings.default_profile[:100],
            used=offered.default or "none",
            help="CF_DEFAULT_PROFILE must name a profile in CF_PROFILES_DIR with a real model (and be in "
            "CF_USER_PROFILES, when that is set). Until then tasks run with the one named here as used.",
        )

    app = FastAPI(title="Code Factory", version=CONTRACT_VERSION, docs_url=None, redoc_url=None)
    app.include_router(ops_router(store=store))
    app.include_router(
        tools_router(
            store=store,
            secret=secret,
            git_url=settings.github_git_url,
            clock=used_clock,
            profile=settings.default_profile,
            artifacts=ArtifactFiles(settings.artifacts_dir),
            live_url_template=settings.live_url_template,
            settings=settings,
        )
    )
    app.include_router(v1_router(store=store, secret=secret, clock=used_clock, stream=stream or StreamSettings()))

    @app.middleware("http")
    async def access_log(  # pyright: ignore[reportUnusedFunction]
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        started = time.monotonic()
        response = await call_next(request)
        if request.url.path not in ("/healthz", "/readyz", "/metrics"):
            _log.info(
                "http.request",
                method=request.method,
                path=request.url.path[:200],
                status=response.status_code,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
            )
        return response

    return app

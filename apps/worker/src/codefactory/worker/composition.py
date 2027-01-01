"""The worker's composition root: real store, sandboxes, runner, delivery, model proxy, vault and reaper."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import timedelta

from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError, Settings, get_logger, split_url
from codefactory.modelproxy import ModelProxy, UserKey
from codefactory.repo import SuperfillBroker
from codefactory.repo.github_api import GitHubApi
from codefactory.runner import EventSink, JsonlSink, LocalArtifactStore, ProfileStore, TaskRunner
from codefactory.runner.composition import build_engine, default_repo_sources
from codefactory.runner.safety import pool_spec
from codefactory.sandbox.factory import sandbox_provider_from_settings
from codefactory.sandbox.host import proxy_bind
from codefactory.sandbox.warm_pool import WarmPoolProvider
from codefactory.store import PostgresTaskStore, TaskStore, async_database_url
from codefactory.store.user_tokens import UserTokens, tokens_from_settings
from codefactory.store.vault import Vault
from codefactory.worker.delivery import GitHubDeliverer
from codefactory.worker.ports import TaskRun
from codefactory.worker.reaper import Reaper
from codefactory.worker.worker import Worker, WorkerConfig

_log = get_logger("codefactory.worker.composition")


@dataclass(frozen=True, slots=True)
class WorkerRuntime:
    store: TaskStore
    worker: Worker
    reaper: Reaper


def default_worker_id() -> str:
    return os.environ.get("CF_WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"


def _proxy_hosts(settings: Settings) -> dict[str, str] | None:
    if settings.model_proxy and split_url(settings.model_proxy_url).hostname == "host.docker.internal":
        return {"host.docker.internal": "host-gateway"}
    return None


def own_key_lookup(settings: Settings, store: TaskStore) -> UserKey | None:
    """How the model proxy finds the key a task's user saved for its model (D-101); None: users have none here.

    A worker that runs no task (D-85) needs neither key: its machine gateway has them. Coolify hands it the public one
    anyway, which is not a mistake in the set-up."""
    if not settings.cloud_tasks:
        return None
    tokens: UserTokens | None = tokens_from_settings(settings, store)
    if tokens is None:
        return None
    if not settings.model_proxy:
        raise ConfigError(
            "user_tokens_need_the_proxy",
            "Users' own Vizhi tokens (CF_USER_TOKENS_KEY) need CF_MODEL_PROXY=true: without it a sandbox calls the "
            "model with the server's key.",
        )

    async def own_key(task_id: str, model: ModelRef) -> SecretStr | None:
        record = await store.get_task(task_id)
        if record is None:
            raise ConfigError("task_unknown", "The task no longer exists.")
        return await tokens.for_model(record.owner, model)

    return own_key


@contextlib.asynccontextmanager
async def build_worker(
    settings: Settings, *, worker_id: str | None = None, store: TaskStore | None = None
) -> AsyncGenerator[WorkerRuntime]:
    """Everything a worker process needs, started; stops and closes it all on exit."""
    worker_id = worker_id or default_worker_id()
    if store is None:
        if settings.database_url is None:
            raise ConfigError("database_not_configured", "Set CF_DATABASE_URL to the Code Factory Postgres database.")
        store = PostgresTaskStore.connect(async_database_url(settings.database_url.get_secret_value()))
    if settings.superfill_url is None or settings.internal_service_token is None:
        raise ConfigError(
            "broker_not_configured",
            "Set CF_SUPERFILL_URL and CF_INTERNAL_SERVICE_TOKEN: the worker gets GitHub tokens from Superfill.",
        )

    own_key = own_key_lookup(settings, store)

    async with contextlib.AsyncExitStack() as stack:
        stack.push_async_callback(store.close)
        proxy: ModelProxy | None = None
        if settings.model_proxy and settings.cloud_tasks:  # machines have one of their own, in their gateway
            proxy = ModelProxy.from_settings(
                settings, bind=await asyncio.to_thread(proxy_bind, settings), user_key=own_key
            )
            await proxy.start()
            stack.push_async_callback(proxy.close)
        profiles = ProfileStore(settings.profiles_dir)
        sandboxes = sandbox_provider_from_settings(
            settings,
            extra_hosts=_proxy_hosts(settings),
            pool=pool_spec(settings, profiles.get(settings.default_profile))
            if settings.warm_pool_size and settings.cloud_tasks
            else None,
        )
        if isinstance(sandboxes, WarmPoolProvider):
            await sandboxes.start()
            stack.push_async_callback(sandboxes.close)

        artifacts = LocalArtifactStore(settings.artifacts_dir)
        repo_sources = default_repo_sources(settings)
        engine = build_engine(settings)  # the same engines as `cf run`: beats, or a native CLI (D-42)

        no_live = settings.live_off_reason()
        if not settings.cloud_tasks:
            _log.info(
                "no_cloud_tasks", note="Only users' own computers run tasks; this worker pushes what they approve."
            )
        elif no_live is not None:
            _log.warning("live.off", reason=no_live)
        elif settings.live_shares_a_site():
            _log.warning(
                "live.shares_a_site",
                note="Live apps are code agents wrote, and they are served below Superfill's own domain: give them a "
                "domain of their own (CF_LIVE_URL_TEMPLATE), so that no app can act on a user's Superfill session.",
            )

        def runner_factory(sinks: Sequence[EventSink]) -> TaskRun:
            return TaskRunner(
                sandboxes=sandboxes,
                engine=engine,
                repo_sources=repo_sources,
                profiles=profiles,
                sinks=[*sinks, JsonlSink(artifacts)],
                artifacts=artifacts,
                settings=settings,
                owner=worker_id,
                model_access=proxy,
                keep_live=no_live is None,
            )

        deliverer = GitHubDeliverer(
            tokens=SuperfillBroker.from_settings(settings),
            github=GitHubApi(base_url=settings.github_api_url),
            artifacts=artifacts,
            git_url=settings.github_git_url,
        )
        vault = Vault(settings.vault_key) if settings.vault_key is not None else None
        config = WorkerConfig(
            worker_id=worker_id,
            slots=settings.worker_slots,
            # None at once is none at all: only pushes are taken, and Docker is never asked for anything (D-85).
            per_user_running=settings.per_user_running if settings.cloud_tasks else 0,
            live_idle_s=settings.live_idle_s,
            live_max_s=settings.live_max_s,
            live_per_user=settings.live_per_user,
        )
        worker = Worker(store=store, runner_factory=runner_factory, deliverer=deliverer, config=config, vault=vault)
        reaper = Reaper(
            store=store,
            sandboxes=sandboxes if settings.cloud_tasks else None,
            deliverer=deliverer,
            approval_ttl=timedelta(hours=settings.approval_ttl_hours),
            max_run_attempts=config.max_run_attempts,
            max_deliver_attempts=config.max_deliver_attempts,
            artifacts_root=settings.artifacts_dir,
            disk_limit_mb=settings.sandbox_disk_mb,
        )
        yield WorkerRuntime(store=store, worker=worker, reaper=reaper)

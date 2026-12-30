"""Building the machine gateway from settings (D-44)."""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import AsyncGenerator
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from codefactory.contracts.machines import GIT_URL_PATTERN
from codefactory.core import ConfigError, Settings, SystemClock, get_logger
from codefactory.modelproxy.app import ModelProxyApp
from codefactory.modelproxy.grants import ModelGrants
from codefactory.repo import SuperfillBroker
from codefactory.runner import LocalArtifactStore, ProfileStore
from codefactory.store import PostgresTaskStore, TaskStore, async_database_url
from codefactory.store.user_tokens import tokens_from_settings
from codefactory.worker.machines.app import Gateway
from codefactory.worker.machines.deps import GatewayDeps

log = get_logger(__name__)

UPLOADS_DIRNAME = ".machine-uploads"
ABANDONED_AFTER_S = 3600.0
"""An unfinished upload nothing was added to for this long belongs to a gateway that is gone (they end with their
connection otherwise). Another gateway may be uploading into the same folder right now."""


def drop_abandoned_uploads(folder: Path, *, now: float | None = None) -> int:
    """Remove what a gateway that was killed left of its unfinished uploads. Returns how many."""
    moment = time.time() if now is None else now
    dropped = 0
    for path in folder.glob("*.part"):
        with contextlib.suppress(OSError):
            if moment - path.lstat().st_mtime > ABANDONED_AFTER_S:
                path.unlink()
                dropped += 1
    return dropped


def server_version() -> str:
    try:
        return version("codefactory-worker")
    except PackageNotFoundError:
        return "0+unknown"


def unpublished_image(settings: Settings) -> str | None:
    """The image machines are told to run tasks in, when it can only be on this computer and machines are others
    (https; plain http is for this one): each of them would download it, and cannot."""
    image = settings.machine_sandbox_image or settings.sandbox_image
    elsewhere = (settings.machine_public_url or "").startswith("https://")
    return image if elsewhere and image.endswith(":local") else None


@contextlib.asynccontextmanager
async def build_gateway(settings: Settings, *, store: TaskStore | None = None) -> AsyncGenerator[Gateway]:
    """The gateway with its store, broker, profiles, artifacts and model proxy; closes the store on exit."""
    if settings.machine_public_url is None:
        raise ConfigError(
            "machines_not_configured", "Set CF_MACHINE_PUBLIC_URL to the address machines reach the gateway at."
        )
    if re.fullmatch(GIT_URL_PATTERN, settings.github_git_url) is None:
        raise ConfigError("bad_git_url", "CF_GITHUB_GIT_URL must be an https address for machines to clone from it.")
    if store is None:
        if settings.database_url is None:
            raise ConfigError("database_not_configured", "Set CF_DATABASE_URL to the Code Factory Postgres database.")
        store = PostgresTaskStore.connect(async_database_url(settings.database_url.get_secret_value()))
    if (image := unpublished_image(settings)) is not None:
        log.warning(
            "machine_sandbox_image_not_published",
            image=image,
            hint="Machines in Docker mode cannot download it. Push it and set CF_MACHINE_SANDBOX_IMAGE.",
        )
    public_url = settings.machine_public_url.rstrip("/")
    grants = ModelGrants(public_base_url=f"{public_url}/model")
    deps = GatewayDeps(
        settings=settings,
        store=store,
        profiles=ProfileStore(settings.profiles_dir),
        artifacts=LocalArtifactStore(settings.artifacts_dir),
        uploads_dir=settings.artifacts_dir / UPLOADS_DIRNAME,
        broker=SuperfillBroker.from_settings(settings),
        grants=grants,
        clock=SystemClock(),
        public_url=public_url,
        server_version=server_version(),
        user_tokens=tokens_from_settings(settings, store),
    )
    if dropped := drop_abandoned_uploads(deps.uploads_dir):
        log.info("machine_uploads_dropped", count=dropped)
    try:
        yield Gateway(deps, model_app=ModelProxyApp(grants))
    finally:
        grants.revoke_all()
        await store.close()

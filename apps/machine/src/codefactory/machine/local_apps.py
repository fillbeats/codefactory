"""Web apps that finished tasks left running on this computer, for its own browser (D-59).

A task's agent can share the app it built (``cf-live``). On Code Factory's workers it gets a link through the live
gateway. Here nothing goes through Code Factory: the task's sandbox stays up, its app port is published on 127.0.0.1
only, and the link is ``http://app-<random>.localhost:<port>/``. Browsers take every name below ``localhost`` for this
computer, and give each its own cookies, so an app never sees those of the user's other local apps.

An app ends when its time is over, when newer ones push it out, when its sandbox ends or fills the disk, and with the
``codefactory`` command. One that was killed cannot clean up: the next start removes what it left.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from codefactory.contracts import LiveApp, LocalApp
from codefactory.core import Clock, SystemClock, get_logger
from codefactory.runner import SandboxProvider

log = get_logger(__name__)

APPS_MAX = 2
"""Each holds a sandbox's memory: more than these are not kept, whatever the server says."""
KEEP_MAX_S = 12 * 3600
CHECK_EVERY_S = 15.0


@dataclass(slots=True)
class _Kept:
    app: LocalApp
    sandbox_id: str


class LocalApps:
    def __init__(
        self,
        sandboxes: Callable[[], SandboxProvider],
        *,
        disk_limit: int,
        say: Callable[[str], None] = lambda _text: None,
        clock: Clock | None = None,
        check_every_s: float = CHECK_EVERY_S,
    ) -> None:
        """``sandboxes`` makes a provider of its own: the executor's is closed with each connection to Code Factory,
        and an app outlives those. ``say`` tells the user what started and what stopped."""
        self._make = sandboxes
        self._sandboxes: SandboxProvider | None = None
        self._disk_limit = disk_limit
        self._say = say
        self._clock = clock or SystemClock()
        self._check_every_s = check_every_s
        self._kept: dict[str, _Kept] = {}  # by task, oldest first
        self._watcher: asyncio.Task[None] | None = None
        self.none_running = asyncio.Event()
        self.none_running.set()

    @property
    def running(self) -> list[LocalApp]:
        return [kept.app for kept in self._kept.values()]

    async def keep(self, task_id: str, live: LiveApp, *, seconds: float) -> LocalApp | None:
        """The app of a task that just ended; its sandbox is this object's from now on. None when it cannot be
        opened from here: then its sandbox is removed."""
        port = _local_port(live.upstream_url)
        if port is None:
            await self._destroy(live.sandbox_id)
            return None
        await self.stop(task_id)
        while len(self._kept) >= APPS_MAX:
            await self.stop(next(iter(self._kept)), why="a newer app took its place")
        app = LocalApp(
            port=live.port,
            title=live.title,
            url=f"http://app-{secrets.token_hex(8)}.localhost:{port}/",
            ends_at=self._clock.now() + timedelta(seconds=min(seconds, KEEP_MAX_S)),
        )
        self._kept[task_id] = _Kept(app=app, sandbox_id=live.sandbox_id)
        self.none_running.clear()
        if self._watcher is None or self._watcher.done():
            self._watcher = asyncio.create_task(self._watch(), name="codefactory-local-apps")
        log.info("local_app_kept", task_id=task_id, port=port)
        self._say(f'"{app.title}" is running on this computer: {app.url} (until {_clock_time(app.ends_at)}).')
        return app

    async def stop(self, task_id: str, *, why: str | None = None) -> None:
        kept = self._kept.pop(task_id, None)
        if kept is None:
            return
        try:
            await self._destroy(kept.sandbox_id)
        finally:
            if not self._kept:
                self.none_running.set()
        log.info("local_app_stopped", task_id=task_id, why=why)
        if why is not None:
            self._say(f'"{kept.app.title}" was stopped: {why}.')

    async def stop_all(self) -> None:
        if self._watcher is not None:
            self._watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watcher
            self._watcher = None
        for task_id in list(self._kept):
            await self.stop(task_id)
        close = getattr(self._sandboxes, "close", None)
        self._sandboxes = None
        if close is not None:
            with contextlib.suppress(Exception):
                await close()

    async def _watch(self) -> None:
        while self._kept:
            await asyncio.sleep(self._check_every_s)
            for task_id, kept in list(self._kept.items()):
                try:
                    why = await self._over(kept)
                except Exception as error:  # Docker is restarting, say: asked again next time
                    log.warning("local_app_not_checked", error=type(error).__name__)
                    continue
                if why is not None:
                    await self.stop(task_id, why=why)

    async def _over(self, kept: _Kept) -> str | None:
        if self._clock.now() >= kept.app.ends_at:
            return "its time is over"
        provider = self._provider()
        ended = await provider.stopped_by(kept.sandbox_id)
        if ended is not None:
            return "it used too much memory" if ended == "memory" else "its sandbox ended"
        used = await provider.disk_used(kept.sandbox_id)
        if used is not None and used.total > self._disk_limit:
            return "it filled its disk"
        return None

    def _provider(self) -> SandboxProvider:
        if self._sandboxes is None:
            self._sandboxes = self._make()
        return self._sandboxes

    async def _destroy(self, sandbox_id: str) -> None:
        try:
            await self._provider().destroy(sandbox_id)
        except Exception as error:  # the next start of codefactory removes it
            log.warning("local_app_not_removed", sandbox_id=sandbox_id[:12], error=type(error).__name__)


def _local_port(upstream_url: str) -> int | None:
    """The port on this computer's loopback address; None for any other address."""
    url = urlsplit(upstream_url)
    return url.port if url.hostname == "127.0.0.1" else None


def _clock_time(when: datetime) -> str:
    return when.astimezone().strftime("%H:%M")


__all__ = ["LocalApps"]

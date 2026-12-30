"""Web apps that finished tasks left running on this computer, for its own browser (D-59), and the sandboxes of tasks
that ended without being removed.

A task's agent can share the app it built (``cf-live``). On Code Factory's workers it gets a link through the live
gateway. Here nothing goes through Code Factory: the task's sandbox stays up, its app port is published on 127.0.0.1
only, and the link is ``http://app-<random>.localhost:<port>/``. Browsers take every name below ``localhost`` for this
computer, and give each its own cookies, so an app never sees those of the user's other local apps.

An app ends when its time is over, when newer ones push it out, when its sandbox ends or fills the disk, and with the
``codefactory`` command. One that was killed cannot clean up: the next start removes what it left.

Nothing else on this computer removes sandboxes (Code Factory's workers have a reaper). So whatever a task of this
process leaves behind once it is over and that is not a kept app goes from here: Docker did not answer when the task
removed it, say, or its clean-up was cut short.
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
from codefactory.sandbox.base import SandboxProvider

log = get_logger(__name__)

APPS_MAX = 2
"""Each holds a sandbox's memory: more than these are not kept, whatever the server says."""
KEEP_MAX_S = 12 * 3600
CHECK_EVERY_S = 15.0
LEFT_BEHIND = timedelta(minutes=10)
"""How long after a task's end its sandbox may still appear (Docker was making it when the task was stopped)."""
STOP_WAIT_S = 60.0


@dataclass(slots=True)
class _Kept:
    app: LocalApp
    sandbox_id: str


class LocalApps:
    def __init__(
        self,
        sandboxes: Callable[[], SandboxProvider],
        *,
        owner: str,
        disk_limit: int,
        keeps: bool = True,
        say: Callable[[str], None] = lambda _text: None,
        clock: Clock | None = None,
        check_every_s: float = CHECK_EVERY_S,
        no_room: Callable[[], object | None] = lambda: None,
    ) -> None:
        """``sandboxes`` makes a provider of its own: the executor's is closed with each connection to Code Factory,
        and an app outlives those. ``owner``: whose sandboxes these are (``sandbox_owner``). ``keeps`` False: apps end
        with their task, and this only removes what tasks leave behind. ``say`` tells the user what started and what
        stopped. ``no_room``: something, when this computer's disk is almost full."""
        self._no_room = no_room
        self.keeps = keeps
        self._make = sandboxes
        self._sandboxes: SandboxProvider | None = None
        self._owner = owner
        self._disk_limit = disk_limit
        self._say = say
        self._clock = clock or SystemClock()
        self._check_every_s = check_every_s
        self._kept: dict[str, _Kept] = {}  # by task, oldest first
        self._busy: set[str] = set()  # tasks that run now
        self._ended: dict[str, datetime] = {}  # tasks that ran in this process, and when they ended
        self._watcher: asyncio.Task[None] | None = None
        self._look_now = asyncio.Event()
        self._changed = asyncio.Event()
        self.none_running = asyncio.Event()
        self.none_running.set()

    @property
    def running(self) -> list[LocalApp]:
        return [kept.app for kept in self._kept.values()]

    @property
    def tasks(self) -> list[str]:
        """The tasks whose apps are running."""
        return list(self._kept)

    async def changed(self, *, wait_s: float) -> None:
        """Returns when an app started or stopped, or after ``wait_s``. For one listener at a time."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._changed.wait(), wait_s)
        self._changed.clear()

    def begins(self, task_id: str) -> None:
        """A task runs from now on: its sandboxes are its own business."""
        self._busy.add(task_id)
        self._ended.pop(task_id, None)
        self._watch_on()

    def ended(self, task_id: str) -> None:
        """A task is over: a sandbox it still has, and that is no kept app, goes."""
        self._busy.discard(task_id)
        self._ended[task_id] = self._clock.now()
        self._look_now.set()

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
        self._changed.set()
        self._watch_on()
        log.info("local_app_kept", task_id=task_id, port=port)
        self._say(f'"{app.title}" is running on this computer: {app.url} (until {_clock_time(app.ends_at)}).')
        return app

    async def stop(self, task_id: str, *, why: str | None = None) -> None:
        kept = self._kept.pop(task_id, None)
        if kept is None:
            return
        self._ended.setdefault(task_id, self._clock.now())  # should its sandbox not go now, it is looked for later
        self._changed.set()
        try:
            await self._destroy(kept.sandbox_id)
        finally:
            if not self._kept:
                self.none_running.set()
        log.info("local_app_stopped", task_id=task_id, why=why)
        if why is not None:
            self._say(f'"{kept.app.title}" was stopped: {why}.')

    async def stop_all(self) -> None:
        """The command ends: every app goes, and what tasks left behind."""
        if self._watcher is not None:
            self._watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watcher
            self._watcher = None
        for task_id in list(self._busy):  # one whose clean-up hangs
            self.ended(task_id)
        for task_id in list(self._kept):
            await self.stop(task_id)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(STOP_WAIT_S):
                await self._tidy()
        close = getattr(self._sandboxes, "close", None)
        self._sandboxes = None
        if close is not None:
            with contextlib.suppress(Exception):
                await close()

    def _watch_on(self) -> None:
        if self._watcher is None or self._watcher.done():
            self._watcher = asyncio.create_task(self._watch(), name="codefactory-local-apps")

    async def _watch(self) -> None:
        while self._kept or self._busy or self._ended:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._look_now.wait(), self._check_every_s)
            self._look_now.clear()
            for task_id, kept in list(self._kept.items()):
                try:
                    why = await self._over(kept)
                except Exception as error:  # Docker is restarting, say: asked again next time
                    log.warning("local_app_not_checked", error=type(error).__name__)
                    continue
                if why is not None and self._kept.get(task_id) is kept:  # not the newer app of a task that ran again
                    await self.stop(task_id, why=why)
            await self._tidy()

    async def _over(self, kept: _Kept) -> str | None:
        if self._clock.now() >= kept.app.ends_at:
            return "its time is over"
        if await asyncio.to_thread(self._no_room) is not None:
            return "this computer's disk is almost full"
        provider = self._provider()
        ended = await provider.stopped_by(kept.sandbox_id)
        if ended is not None:
            return "it used too much memory" if ended == "memory" else "its sandbox ended"
        used = await provider.disk_used(kept.sandbox_id)
        if used is not None and used.total > self._disk_limit:
            return "it filled its disk"
        return None

    async def _tidy(self) -> None:
        """Remove the sandboxes of tasks that ran in this process and are over. Those of other processes are left
        alone: another ``codefactory`` for this machine may have taken over, and run the very same task again."""
        if not self._ended:
            return
        now = self._clock.now()
        try:
            found = await self._provider().list(owner=self._owner)
        except Exception as error:
            log.warning("sandboxes_not_listed", error=type(error).__name__)
            return
        left: set[str] = set()
        for info in found:
            ended = self._ended.get(info.task_id or "")
            if ended is None or info.task_id in self._busy or info.id in {k.sandbox_id for k in self._kept.values()}:
                continue
            if info.created_at is not None and info.created_at > ended:
                continue
            log.warning("sandbox_left_behind", sandbox_id=info.id[:12], task_id=info.task_id)
            if not await self._destroy(info.id):
                left.add(info.task_id or "")
        for task_id, ended in list(self._ended.items()):
            if task_id not in left and task_id not in self._kept and now - ended > LEFT_BEHIND:
                self._ended.pop(task_id, None)

    def _provider(self) -> SandboxProvider:
        if self._sandboxes is None:
            self._sandboxes = self._make()
        return self._sandboxes

    async def _destroy(self, sandbox_id: str) -> bool:
        try:
            await self._provider().destroy(sandbox_id)
        except Exception as error:  # tried again by ``_tidy``, and by the next start of codefactory
            log.warning("local_app_not_removed", sandbox_id=sandbox_id[:12], error=type(error).__name__)
            return False
        return True


def _local_port(upstream_url: str) -> int | None:
    """The port on this computer's loopback address; None for any other address."""
    url = urlsplit(upstream_url)
    return url.port if url.hostname == "127.0.0.1" else None


def _clock_time(when: datetime) -> str:
    return when.astimezone().strftime("%H:%M")


__all__ = ["LocalApps"]

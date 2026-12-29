"""``WarmPoolProvider``: keeps ready sandboxes waiting so a task skips the start-up (brief 02 §3 WS-K, D-6 "Costs").

It wraps any ``SandboxProvider``. A background task keeps ``size`` sandboxes created from one generic ``spec`` and
already through ``wait_ready``. ``create`` hands one over when the requested spec matches (image, CPU, memory, pids,
network and env: none of these can change once a sandbox runs) and its remaining lifetime covers the requested TTL;
otherwise it delegates to the inner provider. Every hand-over wakes the filler, which tops the pool up.

Pooled sandboxes carry the owner label ``pool`` (``POOL_OWNER``) and a ``pool-…`` task id. On hand-over:

- providers that implement ``SupportsRelabel`` (Kubernetes) get their labels rewritten to the real owner and task;
- others (Docker cannot change a container's labels) are tracked in memory: ``list`` reports the real owner and task.

``close`` (or leaving ``async with``) destroys every sandbox still in the pool; handed-over ones belong to their task.
A pool that dies without ``close`` leaves sandboxes labelled ``pool`` that expire like any other (reaper).
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import dataclasses
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import TracebackType
from typing import Protocol, Self, runtime_checkable

from codefactory.contracts import SandboxHandle, SandboxSpec
from codefactory.core import Clock, SandboxError, SystemClock, get_logger
from codefactory.sandbox.base import LABEL_OWNER, LABEL_TASK_ID, DiskUse, SandboxInfo, SandboxProvider, StoppedBy

log = get_logger(__name__)

POOL_OWNER = "pool"
POOL_TASK_PREFIX = "pool-"
DEFAULT_POOL_IMAGE = "codefactory-sandbox:local"
DEFAULT_POOL_TTL_S = 4 * 3600


@runtime_checkable
class SupportsRelabel(Protocol):
    """A provider that can change a running sandbox's owner, task and expiry labels."""

    async def relabel(
        self, sandbox_id: str, *, owner: str, task_id: str, expires_at: datetime, labels: Mapping[str, str]
    ) -> None: ...


def spec_matches(pooled: SandboxSpec, requested: SandboxSpec) -> bool:
    """True when a sandbox made from ``pooled`` can serve ``requested``. TTL and labels are checked or applied apart."""
    return (
        pooled.image == requested.image
        and pooled.cpus == requested.cpus
        and pooled.memory_mb == requested.memory_mb
        and pooled.pids_limit == requested.pids_limit
        and pooled.disk_mb == requested.disk_mb
        and pooled.network == requested.network
        and pooled.env == requested.env
        and pooled.cache_volume == requested.cache_volume
    )


@dataclass(frozen=True, slots=True)
class _Claim:
    owner: str
    task_id: str
    labels: dict[str, str]


class WarmPoolProvider:
    """A ``SandboxProvider`` that serves matching requests from a pool of ready sandboxes."""

    def __init__(
        self,
        inner: SandboxProvider,
        size: int,
        *,
        spec: SandboxSpec | None = None,
        clock: Clock | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        ready_timeout_s: float = 180,
        claim_check_timeout_s: float = 10,
        min_remaining_s: float = 2 * 3600,
        retry_max_s: float = 60,
        idle_check_s: float = 30,
    ) -> None:
        """``spec`` is the generic spec pooled sandboxes are made from (default: the local image, 4 h TTL).
        ``min_remaining_s``: pooled sandboxes with less lifetime left are replaced. ``idle_check_s``: how often a
        full pool checks for such sandboxes."""
        if size < 0:
            raise ValueError("size must be >= 0")
        self._inner = inner
        self.name: str = inner.name
        self._size = size
        self.spec = spec or SandboxSpec(image=DEFAULT_POOL_IMAGE, ttl_seconds=DEFAULT_POOL_TTL_S)
        self._clock: Clock = clock or SystemClock()
        self._sleep = sleep
        self._ready_timeout_s = ready_timeout_s
        self._claim_check_timeout_s = claim_check_timeout_s
        self._min_remaining = timedelta(seconds=min_remaining_s)
        self._retry_max_s = retry_max_s
        self._idle_check_s = idle_check_s
        self._ready: deque[SandboxHandle] = deque()
        self._claims: dict[str, _Claim] = {}
        self._wake = asyncio.Event()
        self._added = asyncio.Event()
        self._filler: asyncio.Task[None] | None = None
        self._background: set[asyncio.Task[None]] = set()
        self._closing = False

    @property
    def size(self) -> int:
        return self._size

    @property
    def ready_ids(self) -> list[str]:
        """Ids of the sandboxes waiting in the pool now."""
        return [handle.id for handle in self._ready]

    # ------------------------------------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Start filling the pool in the background. Idempotent; a pool of size 0 does nothing."""
        if self._size == 0 or self._filler is not None:
            return
        self._closing = False
        self._filler = asyncio.create_task(self._fill_loop(), name="codefactory-warm-pool")

    async def close(self) -> None:
        """Stop filling and destroy every sandbox still waiting in the pool."""
        self._closing = True
        filler, self._filler = self._filler, None
        if filler is not None:
            filler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await filler
        pooled = list(self._ready)
        self._ready.clear()
        await asyncio.gather(*(self._destroy_quietly(handle.id) for handle in pooled))
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.close()

    async def wait_filled(self, *, timeout_s: float = 300) -> None:
        """Wait until the pool holds ``size`` sandboxes (tests, warm-up at start)."""
        async with asyncio.timeout(timeout_s):
            while len(self._ready) < self._size:
                self._added.clear()
                await self._added.wait()

    async def _fill_loop(self) -> None:
        backoff = 1.0
        while not self._closing:
            self._prune()
            if len(self._ready) >= self._size:
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._idle_check_s)
                continue
            try:
                await self._add_one()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as error:  # the filler must survive any failure and retry
                code = getattr(error, "code", type(error).__name__)
                log.warning("warm_pool_fill_failed", code=code, retry_in_s=backoff)
                await self._sleep(backoff)
                backoff = min(backoff * 2, self._retry_max_s)

    async def _add_one(self) -> None:
        task_id = f"{POOL_TASK_PREFIX}{uuid.uuid4().hex[:12]}"
        handle = await self._inner.create(self.spec, owner=POOL_OWNER, task_id=task_id)
        try:
            await self._inner.wait_ready(handle, timeout_s=self._ready_timeout_s)
        except SandboxError:
            raise  # wait_ready destroys a sandbox that does not become ready
        except BaseException:
            self._destroy_in_background(handle.id)
            raise
        if self._closing:
            await self._destroy_quietly(handle.id)
            return
        self._ready.append(handle)
        self._added.set()
        log.info("warm_pool_added", sandbox_id=handle.id[:12], ready=len(self._ready), size=self._size)

    def _remaining(self, handle: SandboxHandle) -> timedelta:
        return handle.expires_at - self._clock.now()

    def _prune(self) -> None:
        """Replace pooled sandboxes that would expire too soon to be useful."""
        keep: deque[SandboxHandle] = deque()
        for handle in self._ready:
            if self._remaining(handle) < self._min_remaining:
                log.info("warm_pool_expired", sandbox_id=handle.id[:12])
                self._destroy_in_background(handle.id)
            else:
                keep.append(handle)
        self._ready = keep

    async def _destroy_quietly(self, sandbox_id: str) -> None:
        try:
            await self._inner.destroy(sandbox_id)
        except SandboxError as error:
            log.warning("warm_pool_destroy_failed", sandbox_id=sandbox_id[:12], code=error.code)

    def _destroy_in_background(self, sandbox_id: str) -> None:
        task = asyncio.ensure_future(self._destroy_quietly(sandbox_id))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # ------------------------------------------------------------------------------------------------ provider

    def matches(self, spec: SandboxSpec) -> bool:
        return self._size > 0 and spec_matches(self.spec, spec)

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        if self.matches(spec):
            while self._ready:
                pooled = self._ready.popleft()
                self._wake.set()
                handle = await self._claim(pooled, spec, owner=owner, task_id=task_id)
                if handle is not None:
                    log.info("warm_pool_handed_over", sandbox_id=handle.id[:12], ready=len(self._ready))
                    return handle
            log.info("warm_pool_empty")
        return await self._inner.create(spec, owner=owner, task_id=task_id)

    async def _claim(
        self, pooled: SandboxHandle, spec: SandboxSpec, *, owner: str, task_id: str
    ) -> SandboxHandle | None:
        """Check a pooled sandbox and give it to the task, or discard it (None)."""
        if self._remaining(pooled) < timedelta(seconds=spec.ttl_seconds):
            self._destroy_in_background(pooled.id)
            return None
        try:
            await self._inner.wait_ready(pooled, timeout_s=self._claim_check_timeout_s)
            if isinstance(self._inner, SupportsRelabel):
                expires_at = self._clock.now() + timedelta(seconds=spec.ttl_seconds)
                await self._inner.relabel(
                    pooled.id, owner=owner, task_id=task_id, expires_at=expires_at, labels=spec.labels
                )
                return pooled.model_copy(update={"expires_at": expires_at})
        except SandboxError as error:
            log.warning("warm_pool_discarded", sandbox_id=pooled.id[:12], code=error.code)
            self._destroy_in_background(pooled.id)
            return None
        except BaseException:
            self._destroy_in_background(pooled.id)  # cancelled mid-claim: half-labelled, do not reuse
            raise
        self._claims[pooled.id] = _Claim(owner=owner, task_id=task_id, labels=dict(spec.labels))
        return pooled

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        await self._inner.wait_ready(handle, timeout_s=timeout_s)

    async def destroy(self, sandbox_id: str) -> None:
        self._claims.pop(sandbox_id, None)
        self._ready = deque(handle for handle in self._ready if handle.id != sandbox_id)
        await self._inner.destroy(sandbox_id)

    async def list(self, *, owner: str | None = None) -> list[SandboxInfo]:
        if not self._claims:
            return await self._inner.list(owner=owner)
        infos = [self._as_claimed(info) for info in await self._inner.list()]
        present = {info.id for info in infos}
        for stale in set(self._claims) - present:
            del self._claims[stale]
        return [info for info in infos if owner is None or info.owner == owner]

    def _as_claimed(self, info: SandboxInfo) -> SandboxInfo:
        claim = self._claims.get(info.id)
        if claim is None:
            return info
        labels = {**info.labels, **claim.labels, LABEL_OWNER: claim.owner, LABEL_TASK_ID: claim.task_id}
        return dataclasses.replace(info, owner=claim.owner, task_id=claim.task_id, labels=labels)

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        return await self._inner.logs(sandbox_id, tail=tail)

    async def live_url(self, sandbox_id: str) -> str | None:
        return await self._inner.live_url(sandbox_id)

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None:
        return await self._inner.disk_used(sandbox_id, with_cache=with_cache)

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None:
        return await self._inner.stopped_by(sandbox_id)

    async def drop_cache(self, volume: str) -> bool:
        return await self._inner.drop_cache(volume)

    async def drop_old_caches(self) -> builtins.list[str]:
        return await self._inner.drop_old_caches()

"""The reaper (ARCHITECTURE.md §2, component 14): cleans up after crashes and forgotten tasks.

Each sweep:
- destroys sandboxes past their expiry (found by labels, so sandboxes of crashed workers are found too);
- stops live apps that wrote more to disk than a sandbox may (a running task's are watched by its runner, D-46);
- removes package caches made too long ago, once an hour;
- retries or fails jobs whose worker died (lease ran out);
- cancels tasks that waited for approval longer than ``approval_ttl`` and drops their bundles;
- deletes delivery bundles of tasks that are finished (for example cancelled while waiting for approval). One whose task
  is not in the database is kept as long as an approval may take: the database can be the wrong one, or restored from a
  backup, and the bundle is the only copy of a change that somebody still wants to approve.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from codefactory.contracts import ErrorInfo, TaskEventKind, TaskStatus
from codefactory.contracts.machines import MACHINE_OWNER_PREFIX
from codefactory.core import Clock, SystemClock, get_logger
from codefactory.store import MACHINE_MAX_ATTEMPTS, MACHINE_REVOKED, RUN_STATUSES, TaskStore
from codefactory.worker.events import TaskEvents
from codefactory.worker.ports import Deliverer, SandboxInfoLike, SandboxSweeper
from codefactory.worker.worker import approve_if_nobody_is_asked

log = get_logger(__name__)

CACHES_CHECK_EVERY = timedelta(hours=1)
ABANDONED_AFTER = timedelta(minutes=2)
"""How long after its last change of status a task's sandbox may still be needed: its run is being wound up."""
REQUEUE_AFTER_S = 20.0
"""Until a job of a worker that is gone starts again: what is left of its sandbox is removed meanwhile."""
SECOND_LOOK_S = 5.0
"""Between finding a job whose worker says nothing and taking it away."""
LEFT_BY_A_MACHINE = timedelta(hours=12)
"""A user's machine on the same computer (``codefactory up`` beside a worker) keeps an app past its sandbox's expiry
and removes it itself. What is still there this long after it was left behind for good."""
IN_A_SANDBOX = frozenset(
    {TaskStatus.provisioning, TaskStatus.preparing_repo, TaskStatus.running_agent, TaskStatus.checking}
)


@dataclass(slots=True)
class SweepReport:
    sandboxes_destroyed: list[str] = field(default_factory=lambda: [])
    jobs_requeued: list[str] = field(default_factory=lambda: [])
    tasks_failed: list[str] = field(default_factory=lambda: [])
    approvals_expired: list[str] = field(default_factory=lambda: [])
    bundles_deleted: list[str] = field(default_factory=lambda: [])
    live_stopped: list[str] = field(default_factory=lambda: [])  # task ids whose live app was stopped (1.9.0)


class Reaper:
    def __init__(
        self,
        *,
        store: TaskStore,
        sandboxes: SandboxSweeper | None,
        deliverer: Deliverer | None,
        approval_ttl: timedelta,
        max_run_attempts: int = 2,
        max_deliver_attempts: int = 5,
        clock: Clock | None = None,
        artifacts_root: Path | None = None,
        bundle_name: str = "delivery.bundle",
        disk_limit_mb: int = 20480,
    ) -> None:
        self._store = store
        self._sandboxes = sandboxes
        self._deliverer = deliverer
        self._approval_ttl = approval_ttl
        self._max = {"run": max_run_attempts, "deliver": max_deliver_attempts}
        self._clock = clock or SystemClock()
        self._artifacts_root = artifacts_root
        self._bundle_name = bundle_name
        self._disk_limit = disk_limit_mb * 1024 * 1024
        self._caches_checked: datetime | None = None

    async def run_forever(self, stop: asyncio.Event, *, interval_s: float = 60.0) -> None:
        while not stop.is_set():
            try:
                await self.sweep()
            except Exception:
                log.exception("reaper_sweep_failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval_s)

    async def sweep(self) -> SweepReport:
        report = SweepReport()
        # Each step on its own: one that fails (Docker hiccups, say) no longer skips the others for this sweep.
        steps = (
            self._live_apps,
            self._sandboxes_past_expiry,
            self._orphaned_jobs,
            self._tasks_of_removed_machines,
            self._abandoned_sandboxes,
            self._stale_approvals,
            self._finished_bundles,
            self._old_caches,
        )
        for step in steps:
            try:
                await step(report)
            except Exception:
                log.exception("reaper_step_failed", step=step.__name__)
        if (
            report.sandboxes_destroyed
            or report.jobs_requeued
            or report.tasks_failed
            or report.approvals_expired
            or report.live_stopped
        ):
            log.info(
                "reaper_swept",
                live=len(report.live_stopped),
                sandboxes=len(report.sandboxes_destroyed),
                requeued=len(report.jobs_requeued),
                failed=len(report.tasks_failed),
                approvals=len(report.approvals_expired),
            )
        return report

    async def _live_apps(self, report: SweepReport) -> None:
        """Stop live apps (1.9.0) that were not used for a while, reached their end, were pushed out by the user's
        newer ones, or whose task was cancelled: remove the sandbox, then mark the app stopped (the link answers
        "stopped"). A sandbox that cannot be removed now goes at its TTL."""
        now = self._clock.now()
        for record in await self._store.list_live_tasks():
            live = record.live
            if live is None:
                continue
            wanted = live.active(now) and record.status is not TaskStatus.cancelled
            if wanted and not await self._has_ended(live.app.sandbox_id):
                continue
            if self._sandboxes is not None:
                try:
                    await self._sandboxes.destroy(live.app.sandbox_id)
                except Exception as error:
                    log.warning("live_destroy_failed", sandbox_id=live.app.sandbox_id[:12], error=type(error).__name__)
            await self._store.set_live(record.id, live.model_copy(update={"stopped_at": now}))
            report.live_stopped.append(record.id)

    async def _has_ended(self, sandbox_id: str) -> bool:
        """The app's sandbox stopped (its server restarted, it used too much memory), or wrote more than it may. One
        that is not here may run on another worker's host: that one's reaper looks after it."""
        if self._sandboxes is None:
            return False
        try:
            stopped = await self._sandboxes.stopped_by(sandbox_id)
            if stopped is not None and stopped != "gone":
                log.warning("live_sandbox_stopped", sandbox_id=sandbox_id[:12], by=stopped)
                return True
            used = await self._sandboxes.disk_used(sandbox_id)
        except Exception as error:
            log.warning("sandbox_limits_unknown", sandbox_id=sandbox_id[:12], error=type(error).__name__)
            return False
        if used is None or used.total <= self._disk_limit:
            return False
        log.warning("live_disk_limit", sandbox_id=sandbox_id[:12], written_mb=used.total // (1024 * 1024))
        return True

    async def _old_caches(self, report: SweepReport) -> None:
        now = self._clock.now()
        if self._sandboxes is None or (
            self._caches_checked is not None and now - self._caches_checked < CACHES_CHECK_EVERY
        ):
            return
        self._caches_checked = now
        dropped = await self._sandboxes.drop_old_caches()
        if dropped:
            log.info("package_caches_dropped", count=len(dropped))

    async def _sandboxes_past_expiry(self, report: SweepReport) -> None:
        if self._sandboxes is None:
            return
        now = self._clock.now()
        for info in await self._sandboxes.list():
            if info.is_expired(now - LEFT_BY_A_MACHINE if _of_a_machine(info) else now):
                await self._remove(info.id, report)

    async def _abandoned_sandboxes(self, report: SweepReport) -> None:
        """A worker that was killed left its sandbox behind, which would hold its memory until its time is over: more
        than an hour. One whose task is not running goes now. A task nobody here knows (``cf run``) is left alone."""
        if self._sandboxes is None:
            return
        for info in await self._sandboxes.list():
            if _of_a_machine(info):
                continue
            record = await self._store.get_task(info.task_id) if info.task_id else None
            if record is None or record.status in IN_A_SANDBOX:
                continue
            if self._clock.now() - record.updated_at < ABANDONED_AFTER:
                continue
            if record.live is not None and record.live.app.sandbox_id == info.id and record.live.stopped_at is None:
                continue  # its app is up; ``_live_apps`` ends it
            await self._remove(info.id, report)

    async def _remove(self, sandbox_id: str, report: SweepReport) -> None:
        if self._sandboxes is None:
            return
        try:
            await self._sandboxes.destroy(sandbox_id)
            report.sandboxes_destroyed.append(sandbox_id)
        except Exception as error:
            log.warning("reaper_destroy_failed", sandbox_id=sandbox_id[:12], error=type(error).__name__)

    async def _remove_sandboxes_of(self, task_id: str, report: SweepReport) -> None:
        """Those of an attempt that ended with its worker, before the next one starts: both may not fit."""
        if self._sandboxes is None:
            return
        try:
            left = [info.id for info in await self._sandboxes.list() if info.task_id == task_id]
        except Exception as error:
            log.warning("reaper_list_failed", error=type(error).__name__)
            return
        for sandbox_id in left:
            await self._remove(sandbox_id, report)

    async def _orphaned_jobs(self, report: SweepReport) -> None:
        if not await self._store.expired_jobs():
            return
        # Perhaps the database was away, not the workers: they renew what they have within two seconds of its return.
        await asyncio.sleep(SECOND_LOOK_S)
        for job in await self._store.expired_jobs():
            events = TaskEvents(self._store, job.task_id, self._clock)
            record = await self._store.get_task(job.task_id)
            if (
                record is None
                or record.status.is_terminal
                or (job.kind == "run" and record.status not in RUN_STATUSES)  # it ran, and its worker could not say so
            ):
                if record is not None:
                    await approve_if_nobody_is_asked(self._store, record)
                await self._store.drop_job(job.id)
                continue
            if not await self._store.requeue_job(job.id, retry_in_s=REQUEUE_AFTER_S):
                continue  # its worker is back: the database was away, not the worker
            # More tries for one that no worker began: it went out with an answer of the database that never came.
            more = job.kind == "run" and (job.machine_id is not None or record.status is TaskStatus.queued)
            limit = MACHINE_MAX_ATTEMPTS if more else self._max[job.kind]
            again = job.attempts < limit
            if again and job.kind == "run":
                # At once: Docker takes its time below, and the next attempt may have begun, or ended, by then.
                await self._store.update_task(job.task_id, status=TaskStatus.queued, clear_error=True)
            if job.kind == "run":
                await self._remove_sandboxes_of(job.task_id, report)
            if again:
                await events.emit(TaskEventKind.status, "The worker stopped responding; trying again", {"retry": True})
                report.jobs_requeued.append(job.task_id)
            else:
                error = ErrorInfo(code="worker_lost", message="The task was interrupted too many times.")
                await self._store.update_task(job.task_id, status=TaskStatus.failed, error=error)
                await self._store.drop_job(job.id)
                await events.status(TaskStatus.failed, error.message, code=error.code)
                report.tasks_failed.append(job.task_id)

    async def _tasks_of_removed_machines(self, report: SweepReport) -> None:
        """A task that came back to the queue after its machine was removed waits for a computer that never comes."""
        for task_id in await self._store.fail_jobs_of_removed_machines():
            await TaskEvents(self._store, task_id, self._clock).status(
                TaskStatus.failed, MACHINE_REVOKED.message, code=MACHINE_REVOKED.code
            )
            report.tasks_failed.append(task_id)

    async def _stale_approvals(self, report: SweepReport) -> None:
        older_than = self._clock.now() - self._approval_ttl
        for record in await self._store.stale_approvals(older_than=older_than):
            updated = await self._store.request_cancel(record.id)
            if updated.status is not TaskStatus.cancelled:
                continue
            await TaskEvents(self._store, record.id, self._clock).status(
                TaskStatus.cancelled, "Nobody approved the change in time; it was not pushed"
            )
            if self._deliverer is not None:
                with contextlib.suppress(Exception):
                    await self._deliverer.discard(record)
            report.approvals_expired.append(record.id)

    async def _finished_bundles(self, report: SweepReport) -> None:
        if self._artifacts_root is None:
            return
        root = self._artifacts_root
        bundles = await asyncio.to_thread(lambda: sorted(root.glob(f"*/{self._bundle_name}")))
        for bundle in bundles:
            record = await self._store.get_task(bundle.parent.name)
            with contextlib.suppress(OSError):
                if record is None:
                    written = datetime.fromtimestamp((await asyncio.to_thread(bundle.stat)).st_mtime, UTC)
                    done_with = self._clock.now() - written > self._approval_ttl
                else:
                    done_with = record.status.is_terminal
                if done_with:
                    await asyncio.to_thread(bundle.unlink)
                    report.bundles_deleted.append(bundle.parent.name)
        if report.bundles_deleted:
            log.info("bundles_deleted", task_ids=report.bundles_deleted)


def _of_a_machine(info: SandboxInfoLike) -> bool:
    """A sandbox of a user's machine that runs on this computer too: its ``codefactory`` command looks after it."""
    return (info.owner or "").startswith(MACHINE_OWNER_PREFIX)

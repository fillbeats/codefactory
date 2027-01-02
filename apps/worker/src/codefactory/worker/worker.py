"""The worker: claims jobs from the store and carries each task through its lifecycle (ARCHITECTURE.md §4).

One worker runs up to ``slots`` jobs at once. Per job it holds a lease and renews it; a worker that loses its lease
stops touching that task (another worker or the reaper owns it now). A ``run`` job runs the ``TaskRunner``; a
``deliver`` job pushes the approved change. On shutdown, running jobs are stopped and handed back to the queue, so a
deploy never turns a user's task into ``cancelled``.

A database that is away for a while ends no task (D-68): what a run or a push came to is written down when it is back.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from codefactory.contracts import ErrorInfo, LiveApp, LiveState, RunResult, TaskEventKind, TaskRecord, TaskStatus
from codefactory.core import Clock, CodeFactoryError, SystemClock, get_logger, log_context, user_settings
from codefactory.runner.results import fit_result
from codefactory.store import MACHINE_MAX_ATTEMPTS, RUN_STATUSES, Job, TaskStore, unreachable
from codefactory.store.vault import Vault
from codefactory.worker.events import StoreEventSink, TaskEvents
from codefactory.worker.ports import Deliverer, RunnerFactory, TaskNotStarted

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    worker_id: str
    slots: int = 2
    per_user_running: int = 1
    lease_s: float = 60.0
    poll_s: float = 2.0
    cancel_poll_s: float = 2.0
    max_run_attempts: int = 2
    max_deliver_attempts: int = 5
    deliver_retry_s: float = 30.0
    live_idle_s: float = 1800.0  # Settings.live_idle_s (1.9.0)
    live_max_s: float = 3 * 3600.0  # Settings.live_max_s
    live_per_user: int = 2  # Settings.live_per_user
    machine_id: str | None = None
    """D-44: this worker runs one machine's jobs (the machine gateway, one per connected machine); None: the cloud's."""
    only_task: str | None = None
    """With ``machine_id``: take only this task's job (``codefactory run --id``)."""
    wait_for_store_s: float = 600.0
    """How long the outcome of a run or a push is held for a database that is away; ``STOPPING_WAIT_S`` when this
    worker is told to stop meanwhile."""


STOPPING_WAIT_S = 10.0
STORE_TRIES = 5
"""How many starts of a job in this worker may end because the database went away, before that is the task's error."""


class _LeaseLost(Exception):
    pass


async def approve_if_nobody_is_asked(store: TaskStore, record: TaskRecord) -> None:
    """A run writes down its change first and approves it second, when the task is to push without asking. Whoever
    finds the first without the second does the second: nobody else would."""
    if record.status is TaskStatus.awaiting_approval and not record.spec.delivery.require_approval:
        await store.approve(record.id)


def _listed(names: Sequence[str], most: int = 5) -> str:
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


async def _wait(event: asyncio.Event) -> None:
    await event.wait()


class Worker:
    def __init__(
        self,
        *,
        store: TaskStore,
        runner_factory: RunnerFactory,
        deliverer: Deliverer,
        config: WorkerConfig,
        vault: Vault | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._store = store
        self._runner_factory = runner_factory
        self._deliverer = deliverer
        self._config = config
        self._vault = vault
        self._clock = clock or SystemClock()
        self._shutdown = asyncio.Event()
        self._given_back: Counter[str] = Counter()  # jobs, because the database went away before they ran
        # Who has each job now. A lease is this worker's, not a handler's: when the answer to "I give it back" is lost,
        # this worker may take the job again while the handler before still tries.
        self._held: dict[str, Job] = {}
        self._begun: dict[str, Job] = {}  # jobs whose agent or push has started: from then on nothing is done twice
        # Whether being stopped mid-task counts as one of a task's starts: a machine that went away does, a planned
        # restart (a deploy of this worker or of the gateway) does not.
        self.count_interrupted = config.machine_id is not None

    # ------------------------------------------------------------------------------------------------ loop

    async def run_forever(self, stop: asyncio.Event, finish: asyncio.Event | None = None) -> None:
        """Claim and run jobs until ``stop`` is set, then hand running jobs back and return.

        ``finish`` (a restart that loses nothing): claim no new job, let the running ones end as they would, then
        return. Their tasks are never put back in the queue. ``stop`` still wins at any time."""
        running: set[asyncio.Task[None]] = set()
        log.info("worker_started", worker_id=self._config.worker_id, slots=self._config.slots)
        announced = False
        try:
            while not stop.is_set():
                if finish is not None and finish.is_set():
                    if not running:
                        log.info("worker_finished", worker_id=self._config.worker_id)
                        break
                    if not announced:
                        log.info("worker_finishing", running=len(running), worker_id=self._config.worker_id)
                        announced = True
                    stopping = asyncio.create_task(_wait(stop))
                    await asyncio.wait(
                        {stopping, *running}, timeout=self._config.poll_s, return_when=asyncio.FIRST_COMPLETED
                    )
                    stopping.cancel()
                    continue
                job = None
                if len(running) < self._config.slots:
                    try:
                        job = await self._claim()
                    except Exception as error:  # the database is briefly unreachable: keep the worker alive
                        log.warning("claim_failed", error=type(error).__name__)
                if job is not None:
                    log.info("job_claimed", task_id=job.task_id, job_kind=job.kind, attempt=job.attempts)
                    task = asyncio.create_task(self.handle(job), name=f"cf-job-{job.id}")
                    running.add(task)
                    task.add_done_callback(running.discard)
                    continue
                stopping: asyncio.Task[None] = asyncio.create_task(_wait(stop))
                await asyncio.wait(  # whichever comes first: stop, a finished job (frees a slot), the poll interval
                    {stopping, *running}, timeout=self._config.poll_s, return_when=asyncio.FIRST_COMPLETED
                )
                stopping.cancel()
        finally:
            self._shutdown.set()
            if running:
                log.info("worker_stopping", running=len(running))
                await asyncio.gather(*running, return_exceptions=True)
            log.info("worker_stopped", worker_id=self._config.worker_id)

    async def drain(self, *, max_jobs: int = 100) -> int:
        """Run jobs one at a time until none is claimable (tests, ``cf worker --once``). Returns how many ran."""
        count = 0
        while count < max_jobs:
            job = await self._claim()
            if job is None:
                return count
            await self.handle(job)
            count += 1
        return count

    async def _claim(self) -> Job | None:
        return await self._store.claim_job(
            worker_id=self._config.worker_id,
            lease_s=self._config.lease_s,
            per_user_running=self._config.per_user_running,
            machine_id=self._config.machine_id,
            task_id=self._config.only_task,
        )

    async def handle(self, job: Job) -> None:
        """Work on one claimed job, renewing its lease. Never raises (errors end up on the task)."""
        lost = asyncio.Event()
        self._held[job.id] = job
        renew = asyncio.create_task(self._renew(job, lost))
        with log_context(task_id=job.task_id):
            try:
                if job.kind == "run":
                    await self._run_job(job, lost)
                else:
                    await self._deliver_job(job)
            except _LeaseLost:
                log.warning("lease_lost")
            except Exception as error:
                if not self._has(self._begun, job) and unreachable(error) and self._given_back[job.id] < STORE_TRIES:
                    # Before the run or the push: nothing happened yet. (After it, ``_written`` waits, and an error of
                    # the same kind need not be the database's: a full disk is an ``OSError`` too.)
                    self._given_back[job.id] += 1
                    log.warning("job_given_back", reason="database_unreachable", error=type(error).__name__)
                    with contextlib.suppress(Exception):  # then the reaper does it once the lease has run out
                        await self._written(
                            job,
                            lambda: self._store.release_job(
                                job.id,
                                worker_id=self._config.worker_id,
                                retry_in_s=self._config.poll_s,
                                counted=False,
                            ),
                        )
                    return
                log.exception("job_crashed")
                if not self._has(self._held, job):
                    return
                with contextlib.suppress(Exception):
                    await self._fail(
                        job.task_id, ErrorInfo(code="internal_error", message="Code Factory hit an error.")
                    )
                    await self._store.complete_job(job.id, worker_id=self._config.worker_id)
            finally:
                for jobs in (self._begun, self._held):
                    if self._has(jobs, job):
                        del jobs[job.id]
                renew.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await renew

    @staticmethod
    def _has(jobs: Mapping[str, Job], job: Job) -> bool:
        return jobs.get(job.id) is job  # this start of it, and not another one of the same job

    async def _written[T](self, job: Job, write: Callable[[], Awaitable[T]]) -> T:
        """``write``, and again for as long as the database is away: the run or the push it tells of is done, and paid
        for. ``write`` may have been carried out although it failed, so it must be right a second time."""
        since, wait = time.monotonic(), 0.1
        while True:
            try:
                return await write()
            except Exception as error:
                limit = STOPPING_WAIT_S if self._shutdown.is_set() else self._config.wait_for_store_s
                if not unreachable(error) or time.monotonic() - since > limit:
                    raise
                log.warning("store_unreachable", error=type(error).__name__, waited_s=round(time.monotonic() - since))
            await asyncio.sleep(wait)
            wait = min(wait * 2, 5.0)
            try:
                ours = await self._store.renew_lease(
                    job.id, worker_id=self._config.worker_id, lease_s=self._config.lease_s
                )
            except Exception:  # noqa: S112 - still away: ``write`` says so
                continue
            if not ours or not self._has(self._held, job):
                raise _LeaseLost  # somebody else has the task now

    async def _renew(self, job: Job, lost: asyncio.Event) -> None:
        interval = max(self._config.lease_s / 3, 0.05)
        failed = False
        while True:
            await asyncio.sleep(min(interval, 2.0) if failed else interval)  # before the reaper finds it expired
            try:
                ok = await self._store.renew_lease(
                    job.id, worker_id=self._config.worker_id, lease_s=self._config.lease_s
                )
            except Exception as error:
                log.warning("lease_renew_failed", error=type(error).__name__)
                failed = True
                continue
            failed = False
            if not ok or not self._has(self._held, job):
                lost.set()
                return

    # ------------------------------------------------------------------------------------------------ run jobs

    async def _run_job(self, job: Job, lost: asyncio.Event) -> None:
        record = await self._store.get_task(job.task_id)
        if record is None:
            await self._store.drop_job(job.id)
            return
        events = TaskEvents(self._store, record.id, self._clock)
        if record.status not in RUN_STATUSES:  # it ran, and its worker could not say so
            await approve_if_nobody_is_asked(self._store, record)
            await self._complete(job)
            return
        if job.machine_id is not None and job.attempts > MACHINE_MAX_ATTEMPTS:
            # Each of the earlier starts ended with the machine gone (it slept, lost its network, or this very task
            # took it down): stop here instead of running, and paying for, the task again and again.
            await self._fail(
                record.id,
                ErrorInfo(
                    code="machine_lost_repeatedly",
                    message=f"The machine went away {MACHINE_MAX_ATTEMPTS} times while running this task. Check that "
                    "it has enough memory and stays online, then run the task again (or in the cloud).",
                ),
            )
            await self._complete(job)
            return
        if record.cancel_requested:
            await self._store.update_task(
                record.id,
                status=TaskStatus.cancelled,
                error=ErrorInfo(code="cancelled", message="The task was stopped."),
            )
            await events.status(TaskStatus.cancelled, "Cancelled before it started")
            await self._complete(job)
            return

        check_env, withheld = await self._check_env(record)
        if withheld is not None and record.spec.checks:
            # Said before the run: a check that needs one of them fails, and its own message will not say why.
            await events.emit(TaskEventKind.status, withheld, {"stage": "secrets_withheld"})
            record = await self._store.get_task(record.id) or record  # the run's events are numbered after this one
        cancel = asyncio.Event()
        user_cancel = asyncio.Event()
        watcher = asyncio.create_task(self._watch(record.id, cancel, user_cancel, lost))
        runner = self._runner_factory([StoreEventSink(self._store)])
        self._begun[job.id] = job
        try:
            result = fit_result(
                await runner.run(record.spec, cancel=cancel, first_seq=record.last_event_seq + 1, check_env=check_env)
            )
        except TaskNotStarted as busy:
            log.info("task_not_started", task_id=record.id, reason=str(busy), retry_in_s=busy.retry_in_s)
            await self._give_back(job, retry_in_s=busy.retry_in_s, counted=False)
            return
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher

        if result.live is not None:
            # Recorded whatever happens next, so its sandbox is always removed: at once (by the reaper) when the run
            # was cut short, else when it has not been used for a while.
            cut_short = lost.is_set() or self._shutdown.is_set() or user_cancel.is_set()
            await self._keep_live(job, record, result.live, expire_now=cut_short)
        if lost.is_set():
            raise _LeaseLost
        if self._shutdown.is_set() and not user_cancel.is_set() and result.status is TaskStatus.cancelled:
            # A deploy stopped it, not the user: put it back in the queue as it was.
            why = "The connection to the machine ended" if self.count_interrupted else "Code Factory is restarting"
            await events.emit(
                TaskEventKind.status,
                f"{why}; the task starts again and continues from the work done so far",
                {"status": "queued"},
            )
            await self._give_back(job, counted=self.count_interrupted)
            return
        await self._written(job, lambda: self._still_ours(job))
        await self._written(job, lambda: self._finish_run(record, result, events))
        await self._written(job, lambda: self._complete(job))

    async def _still_ours(self, job: Job) -> None:
        """Before the outcome is written: while the database was away for longer than the lease, the reaper may have
        put the task back in the queue. Written then, the outcome was shown to the user and replaced by the next run's.
        From here on the job is this worker's for one more lease."""
        ours = await self._store.renew_lease(job.id, worker_id=self._config.worker_id, lease_s=self._config.lease_s)
        if not ours or not self._has(self._held, job):
            raise _LeaseLost

    async def _give_back(self, job: Job, *, retry_in_s: float = 0, counted: bool = True) -> None:
        async def write() -> None:
            await self._store.update_task(job.task_id, status=TaskStatus.queued, clear_error=True)
            await self._store.release_job(
                job.id, worker_id=self._config.worker_id, retry_in_s=retry_in_s, counted=counted
            )

        await self._written(job, write)

    async def _keep_live(self, job: Job, record: TaskRecord, app: LiveApp, *, expire_now: bool) -> None:
        """Give the app the agent left running a link of its own (1.9.0). The user's oldest live apps beyond
        ``live_per_user`` expire now; the reaper removes their sandboxes."""
        now = self._clock.now()
        ends = now + timedelta(seconds=self._config.live_max_s)
        idle_s = self._config.live_idle_s
        try:
            # The user's settings (D-38): live apps off means the sandbox goes at once; else their idle time.
            stored, _ = await self._store.get_user_settings(record.owner)
            enabled, idle_s = user_settings.live_choice(stored, default_idle_s=self._config.live_idle_s)
            expire_now = expire_now or not enabled
        except Exception as error:
            log.warning("user_settings_not_read", task_id=record.id, error=type(error).__name__)
        live = LiveState(
            token=secrets.token_hex(16),
            app=app,
            started_at=now,
            expires_at=now if expire_now else min(now + timedelta(seconds=idle_s), ends),
            ends_at=ends,
        )
        try:
            await self._written(job, lambda: self._store.set_live(record.id, live))
            if expire_now:
                return
            others = [
                t
                for t in await self._store.list_live_tasks()
                if t.owner == record.owner and t.id != record.id and t.live is not None and t.live.active(now)
            ]
            others.sort(key=lambda t: t.live.started_at if t.live else now)
            for older in others[: max(0, len(others) - (self._config.live_per_user - 1))]:
                if older.live is not None:
                    await self._store.set_live(older.id, older.live.model_copy(update={"expires_at": now}))
        except _LeaseLost:
            raise
        except Exception as error:
            # The task's outcome matters more than its live app; the reaper removes the sandbox at its TTL.
            log.warning("live_app_not_recorded", task_id=record.id, error=type(error).__name__)

    async def _watch(
        self, task_id: str, cancel: asyncio.Event, user_cancel: asyncio.Event, lost: asyncio.Event
    ) -> None:
        """Turn a user's cancel request, a lost lease or a shutdown into the runner's cancel event."""
        while not cancel.is_set():
            if lost.is_set() or self._shutdown.is_set():
                cancel.set()
                return
            try:
                record = await self._store.get_task(task_id)
            except Exception as error:
                log.warning("cancel_poll_failed", error=type(error).__name__)
                record = None
            if record is not None and (record.cancel_requested or record.status.is_terminal):
                user_cancel.set()  # cancelled by the user (a queued task is cancelled at once, without the flag)
                cancel.set()
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._shutdown.wait(), timeout=self._config.cancel_poll_s)

    async def _finish_run(self, record: TaskRecord, result: RunResult, events: TaskEvents) -> None:
        delivery = result.delivery
        wants_delivery = record.spec.delivery.mode != "none"
        latest = await self._store.get_task(record.id)
        if latest is not None and latest.status is TaskStatus.pushing:
            return  # written down before, by a try whose answer never came
        if latest is not None and latest.status.is_terminal:
            # Cancelled (or finished elsewhere) while running: keep that outcome, store only the run's result.
            await self._store.update_task(record.id, result=result)
            return
        if latest is not None and latest.cancel_requested:
            # Cancelled in the run's last moments: never go on to approval or (auto-)push.
            await self._store.update_task(
                record.id,
                status=TaskStatus.cancelled,
                result=result,
                error=ErrorInfo(code="cancelled", message="The task was stopped."),
            )
            await events.status(TaskStatus.cancelled, "Cancelled; nothing was pushed")
            if delivery is not None:
                await self._discard(latest.model_copy(update={"delivery": delivery}))
            return
        if result.status is TaskStatus.succeeded and wants_delivery and delivery is not None:
            await self._store.update_task(
                record.id, status=TaskStatus.awaiting_approval, result=result, delivery=delivery, clear_error=True
            )
            if record.spec.delivery.require_approval:
                await events.status(
                    TaskStatus.awaiting_approval,
                    f"Ready on {delivery.branch}; waiting for approval to push",
                    branch=delivery.branch,
                )
            else:
                await self._store.approve(record.id)
                await events.status(TaskStatus.pushing, f"Pushing {delivery.branch}", branch=delivery.branch)
            return
        if result.status is TaskStatus.succeeded and wants_delivery:
            # Succeeded with nothing to deliver should not happen (no change is a failure); never claim a push.
            error = ErrorInfo(code="delivery_missing", message="The change could not be prepared for pushing.")
            await self._store.update_task(record.id, status=TaskStatus.failed, result=result, error=error)
            await events.status(TaskStatus.failed, error.message)
            return
        await self._store.update_task(record.id, status=result.status, result=result, error=result.error)

    async def _check_env(self, record: TaskRecord) -> tuple[Mapping[str, str], str | None]:
        """The repository's workspace secrets for its checks, or none and what to tell the user about it."""
        repo = record.spec.repo
        if repo.kind != "github":
            return {}, None
        if record.spec.delivery.public_note is not None and record.spec.delivery.mode == "none":
            # Such checks may run a script a model wrote to demonstrate a flaw: it is given no stored secrets.
            return {}, None
        try:
            if self._vault is not None:
                return await self._vault.env_for(self._store, owner=record.owner, repository=repo.repository), None
            names = await self._store.list_secret_names(owner=record.owner, repository=repo.repository)
        except CodeFactoryError as error:
            log.warning("vault_unavailable", code=error.code)
            return {}, "The checks run without the repository's workspace secrets: they could not be read."
        if not names:
            return {}, None
        if self._config.machine_id is not None:
            return {}, (
                f"The checks run without the repository's workspace secrets ({_listed(names)}): they never go to a "
                "user's computer. If a check needs one, run the task in the cloud."
            )
        log.warning("vault_key_missing", secrets=len(names))
        return (
            {},
            f"The checks run without the repository's workspace secrets ({_listed(names)}): CF_VAULT_KEY is unset.",
        )

    # ------------------------------------------------------------------------------------------------ deliver jobs

    async def _deliver_job(self, job: Job) -> None:
        record = await self._store.get_task(job.task_id)
        if record is None:
            await self._store.drop_job(job.id)
            return
        if record.status is not TaskStatus.pushing:
            await self._complete(job)  # cancelled or already done meanwhile
            return
        events = TaskEvents(self._store, record.id, self._clock)
        if record.delivery is None:
            await self._fail(record.id, ErrorInfo(code="delivery_missing", message="There is no change to push."))
            await self._complete(job)
            return
        if record.cancel_requested:  # also between retries: a cancel always wins over a push not yet made
            await self._store.update_task(
                record.id,
                status=TaskStatus.cancelled,
                error=ErrorInfo(code="cancelled", message="The task was stopped before anything was pushed."),
            )
            await events.status(TaskStatus.cancelled, "Cancelled; nothing was pushed")
            await self._discard(record)
            await self._complete(job)
            return
        await events.status(TaskStatus.pushing, f"Pushing {record.delivery.branch}", branch=record.delivery.branch)
        self._begun[job.id] = job
        try:
            delivery = await self._deliverer.deliver(record, emit=events.emit)
        except CodeFactoryError as error:
            if error.retryable and job.attempts < self._config.max_deliver_attempts:
                wait = self._config.deliver_retry_s * job.attempts
                await events.emit(
                    TaskEventKind.error, f"{error.message} Retrying in {wait:.0f} s.", {"code": error.code}
                )
                await self._written(
                    job,
                    lambda: self._store.release_job(job.id, worker_id=self._config.worker_id, retry_in_s=wait),
                )
                return
            why = error.to_info()
            await self._written(job, lambda: self._fail(record.id, why))
            await self._discard(record)
            await self._written(job, lambda: self._complete(job))
            return
        await self._written(
            job,
            lambda: self._store.update_task(
                record.id, status=TaskStatus.succeeded, delivery=delivery, clear_error=True
            ),
        )
        await self._discard(record)
        where = delivery.pr_url or delivery.branch
        await events.status(TaskStatus.succeeded, f"Delivered: {where}", branch=delivery.branch, pr_url=delivery.pr_url)
        await self._written(job, lambda: self._complete(job))

    # ------------------------------------------------------------------------------------------------ helpers

    async def _discard(self, record: TaskRecord) -> None:
        """Drop the kept bundle once a delivery can no longer happen or has happened (review finding 6)."""
        try:
            await self._deliverer.discard(record)
        except Exception as error:
            log.warning("bundle_discard_failed", error=type(error).__name__)

    async def _complete(self, job: Job) -> None:
        self._given_back.pop(job.id, None)
        await self._store.complete_job(job.id, worker_id=self._config.worker_id)

    async def _fail(self, task_id: str, error: ErrorInfo) -> None:
        await self._store.update_task(task_id, status=TaskStatus.failed, error=error)
        await TaskEvents(self._store, task_id, self._clock).status(TaskStatus.failed, error.message, code=error.code)

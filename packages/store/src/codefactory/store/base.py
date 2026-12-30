"""The ``TaskStore`` protocol: tasks, their events, the job queue and workspace secrets (step 3, brief 02 §3).

One protocol, two implementations: ``MemoryTaskStore`` (tests, ``cf`` without a database) and ``PostgresTaskStore``.
The API uses the task and event methods; the worker uses everything. Every method is async (D-7).

Rules every implementation keeps:

- ``create_task`` stores the task as ``queued`` and enqueues its ``run`` job in one transaction. It is idempotent on
  ``(owner, call_id)``: Superfill retrying the same tool call gets the same task back.
- Only the worker moves a task out of ``queued``; ``request_cancel`` and ``approve`` are the API's only writes after
  creation.
- ``append_events`` is idempotent on ``(task_id, seq)`` and keeps ``TaskRecord.last_event_seq`` at the highest seq.
- A job is claimed with a lease. A worker renews the lease while it works; a job whose lease ran out is offered to
  ``expired_jobs`` so another worker can fail or retry its task (crash recovery).
- ``claim_job`` is fair: oldest first, but it skips ``run`` jobs whose owner already has ``per_user_running`` tasks
  in a running status (provisioning … checking, pushing). In Postgres it uses ``FOR UPDATE SKIP LOCKED``.
- Secrets arrive and leave encrypted (the worker encrypts with ``Settings.vault_key``); the store never sees plain
  text.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

from codefactory.contracts import (
    DeliveryResult,
    ErrorInfo,
    LiveState,
    RunResult,
    TaskEvent,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import Machine


@dataclass(frozen=True, slots=True)
class LiveLink:
    """A live app and whose it is: all the live gateway gets to know of a task (D-51)."""

    task_id: str
    owner: str
    live: LiveState


JobKind = Literal["run", "deliver"]
"""run: provision, run the agent, check, commit (TaskRunner). deliver: push the approved bundle and open the PR."""

RUNNING_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.provisioning,
        TaskStatus.preparing_repo,
        TaskStatus.running_agent,
        TaskStatus.checking,
        TaskStatus.pushing,
    }
)
"""Statuses that count against ``per_user_running``."""

RUN_STATUSES: frozenset[TaskStatus] = (RUNNING_STATUSES - {TaskStatus.pushing}) | {TaskStatus.queued}
"""Statuses of a task whose ``run`` job has not ended."""


MACHINE_MAX_ATTEMPTS = 5
"""Times a machine may start one task. More than a worker gets: a laptop that sleeps or loses its network puts its task
back each time. Not without end: a task that takes the machine down would run (and pay for its model) forever."""


@dataclass(frozen=True, slots=True)
class Job:
    """One unit of work for a worker."""

    id: str
    task_id: str
    owner: str
    kind: JobKind
    attempts: int
    """How many times it has been claimed, this claim included."""
    lease_until: datetime
    machine_id: str | None = None
    """The user's machine it runs on (D-44); None: Code Factory's own workers."""


class TaskStore(Protocol):
    # ------------------------------------------------------------------------------------------------ tasks

    async def create_task(
        self, spec: TaskSpec, *, owner: str, title: str, chat_id: str | None = None, call_id: str | None = None
    ) -> TaskRecord:
        """Store a new ``queued`` task and enqueue its ``run`` job. Same ``(owner, call_id)`` → the same task."""
        ...

    async def get_task(self, task_id: str) -> TaskRecord | None: ...

    async def list_tasks(self, *, owner: str, repository: str | None = None, limit: int = 20) -> list[TaskRecord]:
        """The owner's tasks, newest first; ``repository`` (owner/name) filters GitHub tasks."""
        ...

    async def update_task(
        self,
        task_id: str,
        *,
        status: TaskStatus | None = None,
        result: RunResult | None = None,
        delivery: DeliveryResult | None = None,
        error: ErrorInfo | None = None,
        clear_error: bool = False,
    ) -> TaskRecord:
        """Change the given fields. Sets ``started_at`` on the first move out of ``queued`` and ``finished_at`` when the
        status becomes terminal. A terminal status never changes again (the other fields still do), so a late write
        from a worker cannot revive a cancelled task. Raises ``KeyError`` for an unknown task."""
        ...

    async def set_live(self, task_id: str, live: LiveState) -> TaskRecord:
        """Record the task's live app (1.9.0): a new one, one used again (later ``expires_at``) or one stopped. Never
        changes ``updated_at``: being used is not a status change. Raises ``KeyError`` for an unknown task."""
        ...

    async def live_link(self, token: str) -> LiveLink | None:
        """The live app with this token (stopped or not), for the live gateway."""
        ...

    async def keep_live(self, token: str, until: datetime) -> bool:
        """The app is being used: move its ``expires_at`` forward to ``until``, in one step. Never back, and never for
        one the worker stopped meanwhile; False then."""
        ...

    async def list_live_tasks(self) -> list[TaskRecord]:
        """Tasks with a live app that has not been stopped (expired ones included: the worker stops them)."""
        ...

    async def get_user_settings(self, owner: str) -> tuple[dict[str, Any], datetime | None]:
        """The values the user saved (D-38) and when; ``({}, None)`` if they never saved. Not checked here: the
        fields in ``codefactory.core.user_settings`` decide what is valid."""
        ...

    async def put_user_settings(self, owner: str, values: dict[str, Any]) -> datetime:
        """Replace the user's saved values; returns when."""
        ...

    async def request_cancel(self, task_id: str) -> TaskRecord:
        """Ask for a cancel. A ``queued`` or ``awaiting_approval`` task becomes ``cancelled`` at once (its pending jobs
        are dropped); a running one gets ``cancel_requested`` for its worker to act on. Terminal tasks are unchanged."""
        ...

    async def approve(self, task_id: str) -> TaskRecord:
        """``awaiting_approval`` → ``pushing``, enqueueing a ``deliver`` job. Any other status: unchanged (the caller
        reports why). Approving twice enqueues once."""
        ...

    # ------------------------------------------------------------------------------------------------ events

    async def append_events(self, task_id: str, events: Sequence[TaskEvent]) -> None:
        """Store events; a ``(task_id, seq)`` already stored is ignored."""
        ...

    async def list_events(
        self, task_id: str, *, after_seq: int = 0, limit: int = 500, with_data: bool = True
    ) -> list[TaskEvent]:
        """Events with ``seq > after_seq``, in order. ``with_data`` False leaves their details out, which can be 32 KB
        each: for whoever shows one line for each."""
        ...

    # ------------------------------------------------------------------------------------------------ queue

    async def claim_job(
        self,
        *,
        worker_id: str,
        lease_s: float,
        per_user_running: int,
        machine_id: str | None = None,
        task_id: str | None = None,
    ) -> Job | None:
        """The next job this worker may take, leased to it, or None. ``task_id``: only that task's job.

        ``machine_id`` None (Code Factory's workers): only jobs no machine is meant for, and ``per_user_running``
        counts only tasks on Code Factory's workers. A machine id (the machine gateway, for that machine): only that
        machine's jobs, without the per-user limit (the machine's own slots limit it)."""
        ...

    async def renew_lease(self, job_id: str, *, worker_id: str, lease_s: float) -> bool:
        """Extend the lease, also one that ran out while nobody could reach the database: as long as nobody else took
        the job, its work goes on. False when it is no longer this worker's (lease lost): stop working on it."""
        ...

    async def complete_job(self, job_id: str, *, worker_id: str) -> None:
        """The job is done (whatever the task's outcome). Removes it from the queue."""
        ...

    async def release_job(self, job_id: str, *, worker_id: str, retry_in_s: float = 0, counted: bool = True) -> None:
        """Give the job back, available again after ``retry_in_s`` (graceful shutdown, retryable errors).
        ``counted`` False: this start does not count as an attempt (a planned restart, a machine that was busy)."""
        ...

    async def expired_jobs(self, *, limit: int = 50) -> list[Job]:
        """Jobs whose lease ran out (their worker died). The caller fails or re-enqueues them."""
        ...

    async def requeue_job(self, job_id: str, *, retry_in_s: float = 0) -> bool:
        """Make an expired job claimable again. False: it is not expired any more, its worker is back."""
        ...

    async def drop_job(self, job_id: str) -> None:
        """Remove a job without running it."""
        ...

    async def pending_jobs(self) -> int:
        """Jobs waiting for Code Factory's workers (for autoscaling and ``/metrics``); a machine's are left out."""
        ...

    async def count_tasks_by_status(self) -> dict[TaskStatus, int]:
        """Number of tasks per status, for ``/metrics``; statuses without tasks are left out."""
        ...

    # ------------------------------------------------------------------------------------------------ approvals

    async def stale_approvals(self, *, older_than: datetime, limit: int = 50) -> list[TaskRecord]:
        """Tasks in ``awaiting_approval`` whose last update is older than ``older_than``."""
        ...

    # ------------------------------------------------------------------------------------------------ secrets

    async def put_secret(self, *, owner: str, repository: str, name: str, ciphertext: bytes) -> None:
        """Create or replace one workspace secret (a workspace is ``(owner, repository)``)."""
        ...

    async def delete_secret(self, *, owner: str, repository: str, name: str) -> bool: ...

    async def list_secret_names(self, *, owner: str, repository: str) -> list[str]: ...

    async def get_secrets(self, *, owner: str, repository: str) -> dict[str, bytes]:
        """Every secret of the workspace, still encrypted."""
        ...

    # ------------------------------------------------------------------------------------------------ machines (D-44)

    async def take_task(self, task_id: str, *, owner: str, machine_id: str) -> TaskRecord:
        """Route ``owner``'s queued task to this machine (``codefactory run --id``). Raises ``KeyError`` for an
        unknown task or another owner's, and ``ValueError`` (message safe to show) when it cannot be taken: not
        queued any more, already being started, or meant for another machine."""
        ...

    async def create_machine(self, machine: Machine) -> Machine:
        """Store a new machine. Raises ``ValueError`` when its public key is already registered."""
        ...

    async def get_machine(self, machine_id: str) -> Machine | None: ...

    async def list_machines(self, *, owner: str) -> list[Machine]:
        """The owner's machines that are not revoked, newest first."""
        ...

    async def touch_machine(
        self, machine_id: str, *, platform: str, mode: str | None, version: str | None, slots: int | None
    ) -> None:
        """Record that the machine is connected now, and how it said it runs tasks."""
        ...

    async def end_local_apps(self, machine_id: str, *, except_for: Collection[str], before: datetime) -> int:
        """Forget the links to web apps on this machine (``RunResult.local_app``) that no longer run: those of its
        tasks last changed before ``before``, but for ``except_for``. Returns how many."""
        ...

    async def revoke_machine(self, machine_id: str, *, owner: str) -> Machine | None:
        """Revoke the owner's machine (None when it is not theirs). Its tasks no worker holds yet fail at once (their
        jobs are dropped); the gateway ends the ones it is running. Revoking twice changes nothing."""
        ...

    async def fail_jobs_of_removed_machines(self) -> list[str]:
        """What ``revoke_machine`` does to waiting tasks, for those that began to wait after it: given back by a run
        that was going on, or created or taken in the same moment. Nobody else would ever start them. Returns them."""
        ...

    async def release_machine_jobs(self, machine_id: str) -> list[str]:
        """Give back the run jobs this machine still holds from a connection that is gone (the gateway crashed, so
        nobody released them): claimable again now, their tasks ``queued``. A task whose run had already ended (it
        waits for approval, is being pushed or is over) keeps its status; only its leftover job goes. Only the
        gateway calls it, when the machine connects and has no other connection. Returns the tasks given back."""
        ...

    async def watch_revocations(self, on_revoked: Callable[[str], None], stop: asyncio.Event) -> None:
        """Call ``on_revoked(machine_id)`` as soon as any process revokes a machine, until ``stop`` is set (the machine
        gateway cuts it off at once instead of at its next heartbeat). Best effort: never raises."""
        ...

    # ------------------------------------------------------------------------------------------------ lifecycle

    async def close(self) -> None: ...

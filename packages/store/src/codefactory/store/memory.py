"""``MemoryTaskStore``: the ``TaskStore`` in one process's memory (tests, ``cf`` without a database).

It follows the same rules as Postgres (see ``base.py``); the shared contract tests run against both. Everything
happens under one ``asyncio.Lock``, so every method is atomic like a database transaction.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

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
from codefactory.core import Clock, SystemClock, new_id
from codefactory.store.base import RUNNING_STATUSES, Job, JobKind
from codefactory.store.common import CANCEL_AT_ONCE, CANCELLED_BY_USER, repository_of


@dataclass(slots=True)
class _TaskRow:
    record: TaskRecord
    repository: str | None
    chat_id: str | None
    call_id: str | None


@dataclass(frozen=True, slots=True)
class _JobRow:
    id: str
    task_id: str
    owner: str
    kind: JobKind
    attempts: int
    created_at: datetime
    available_at: datetime
    worker_id: str | None = None
    lease_until: datetime | None = None

    def to_job(self) -> Job:
        if self.lease_until is None:
            raise RuntimeError("only a claimed job has a lease")
        return Job(
            id=self.id,
            task_id=self.task_id,
            owner=self.owner,
            kind=self.kind,
            attempts=self.attempts,
            lease_until=self.lease_until,
        )


class MemoryTaskStore:
    """A ``TaskStore`` that keeps everything in dictionaries. Lost when the process ends."""

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or SystemClock()
        self._lock = asyncio.Lock()
        self._tasks: dict[str, _TaskRow] = {}
        self._by_call: dict[tuple[str, str], str] = {}
        self._events: dict[str, dict[int, TaskEvent]] = {}
        self._jobs: dict[str, _JobRow] = {}
        self._secrets: dict[tuple[str, str], dict[str, bytes]] = {}
        self._user_settings: dict[str, tuple[dict[str, Any], datetime]] = {}

    # ------------------------------------------------------------------------------------------------ tasks

    async def create_task(
        self, spec: TaskSpec, *, owner: str, title: str, chat_id: str | None = None, call_id: str | None = None
    ) -> TaskRecord:
        async with self._lock:
            if call_id is not None and (existing := self._by_call.get((owner, call_id))) is not None:
                return self._tasks[existing].record
            if spec.id in self._tasks:
                raise ValueError("a task with this id already exists")
            now = self._clock.now()
            record = TaskRecord(
                id=spec.id,
                owner=owner,
                title=title,
                status=TaskStatus.queued,
                spec=spec,
                created_at=now,
                updated_at=now,
            )
            self._tasks[spec.id] = _TaskRow(record, repository_of(spec), chat_id, call_id)
            if call_id is not None:
                self._by_call[(owner, call_id)] = spec.id
            self._enqueue(spec.id, owner, "run", now)
            return record

    async def get_task(self, task_id: str) -> TaskRecord | None:
        async with self._lock:
            row = self._tasks.get(task_id)
            return row.record if row else None

    async def list_tasks(self, *, owner: str, repository: str | None = None, limit: int = 20) -> list[TaskRecord]:
        async with self._lock:
            rows = [
                row
                for row in self._tasks.values()
                if row.record.owner == owner and (repository is None or row.repository == repository)
            ]
        rows.sort(key=lambda row: (row.record.created_at, row.record.id), reverse=True)
        return [row.record for row in rows[: max(limit, 0)]]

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
        async with self._lock:
            row = self._row(task_id)
            now = self._clock.now()
            old = row.record
            changes: dict[str, object] = {"updated_at": now}
            if old.status.is_terminal:
                status = None  # a finished task stays finished (cancel races); other fields may still be recorded
            if status is not None:
                changes["status"] = status
                if status is not TaskStatus.queued and old.started_at is None:
                    changes["started_at"] = now
                if status.is_terminal and old.finished_at is None:
                    changes["finished_at"] = now
            if result is not None:
                changes["result"] = result
            if delivery is not None:
                changes["delivery"] = delivery
            if clear_error:
                changes["error"] = None
            if error is not None:
                changes["error"] = error
            row.record = old.model_copy(update=changes)
            return row.record

    async def set_live(self, task_id: str, live: LiveState) -> TaskRecord:
        async with self._lock:
            row = self._row(task_id)
            row.record = row.record.model_copy(update={"live": live})
            return row.record

    async def get_task_by_live_token(self, token: str) -> TaskRecord | None:
        async with self._lock:
            found = (r.record for r in self._tasks.values() if r.record.live and r.record.live.token == token)
            return next(found, None)

    async def list_live_tasks(self) -> list[TaskRecord]:
        async with self._lock:
            return [r.record for r in self._tasks.values() if r.record.live and r.record.live.stopped_at is None]

    async def get_user_settings(self, owner: str) -> tuple[dict[str, Any], datetime | None]:
        async with self._lock:
            saved = self._user_settings.get(owner)
            return (copy.deepcopy(saved[0]), saved[1]) if saved else ({}, None)

    async def put_user_settings(self, owner: str, values: dict[str, Any]) -> datetime:
        async with self._lock:
            now = self._clock.now()
            self._user_settings[owner] = (copy.deepcopy(values), now)
            return now

    async def request_cancel(self, task_id: str) -> TaskRecord:
        async with self._lock:
            row = self._row(task_id)
            old = row.record
            now = self._clock.now()
            if old.status in CANCEL_AT_ONCE:
                row.record = old.model_copy(
                    update={
                        "status": TaskStatus.cancelled,
                        "error": CANCELLED_BY_USER,
                        "updated_at": now,
                        "finished_at": old.finished_at or now,
                    }
                )
                for job in [j for j in self._jobs.values() if j.task_id == task_id and j.worker_id is None]:
                    del self._jobs[job.id]
            elif not old.status.is_terminal and not old.cancel_requested:
                row.record = old.model_copy(update={"cancel_requested": True, "updated_at": now})
            return row.record

    async def approve(self, task_id: str) -> TaskRecord:
        async with self._lock:
            row = self._row(task_id)
            if row.record.status is not TaskStatus.awaiting_approval:
                return row.record
            now = self._clock.now()
            row.record = row.record.model_copy(update={"status": TaskStatus.pushing, "updated_at": now})
            self._enqueue(task_id, row.record.owner, "deliver", now)
            return row.record

    # ------------------------------------------------------------------------------------------------ events

    async def append_events(self, task_id: str, events: Sequence[TaskEvent]) -> None:
        async with self._lock:
            row = self._row(task_id)
            stored = self._events.setdefault(task_id, {})
            for event in events:
                if event.task_id != task_id:
                    raise ValueError("event belongs to another task")
                stored.setdefault(event.seq, event)
            if events:
                highest = max(max(event.seq for event in events), row.record.last_event_seq)
                row.record = row.record.model_copy(update={"last_event_seq": highest})

    async def list_events(self, task_id: str, *, after_seq: int = 0, limit: int = 500) -> list[TaskEvent]:
        async with self._lock:
            stored = self._events.get(task_id, {})
            seqs = sorted(seq for seq in stored if seq > after_seq)[: max(limit, 0)]
            return [stored[seq] for seq in seqs]

    # ------------------------------------------------------------------------------------------------ queue

    async def claim_job(self, *, worker_id: str, lease_s: float, per_user_running: int) -> Job | None:
        async with self._lock:
            now = self._clock.now()
            waiting = sorted(
                (j for j in self._jobs.values() if j.worker_id is None and j.available_at <= now),
                key=lambda j: (j.created_at, j.id),
            )
            for job in waiting:
                if job.kind == "run" and self._running_count(job.owner) >= per_user_running:
                    continue
                claimed = replace(
                    job, worker_id=worker_id, lease_until=now + timedelta(seconds=lease_s), attempts=job.attempts + 1
                )
                self._jobs[job.id] = claimed
                return claimed.to_job()
            return None

    async def renew_lease(self, job_id: str, *, worker_id: str, lease_s: float) -> bool:
        async with self._lock:
            now = self._clock.now()
            job = self._jobs.get(job_id)
            if job is None or job.worker_id != worker_id or job.lease_until is None or job.lease_until <= now:
                return False
            self._jobs[job_id] = replace(job, lease_until=now + timedelta(seconds=lease_s))
            return True

    async def complete_job(self, job_id: str, *, worker_id: str) -> None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job.worker_id == worker_id:
                del self._jobs[job_id]

    async def release_job(self, job_id: str, *, worker_id: str, retry_in_s: float = 0) -> None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job.worker_id == worker_id:
                self._jobs[job_id] = self._unclaimed(job, retry_in_s)

    async def expired_jobs(self, *, limit: int = 50) -> list[Job]:
        async with self._lock:
            now = self._clock.now()
            expired = sorted(
                (j for j in self._jobs.values() if j.worker_id is not None and j.lease_until and j.lease_until <= now),
                key=lambda j: (j.lease_until, j.id),
            )
            return [j.to_job() for j in expired[: max(limit, 0)]]

    async def requeue_job(self, job_id: str, *, retry_in_s: float = 0) -> None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                self._jobs[job_id] = self._unclaimed(job, retry_in_s)

    async def drop_job(self, job_id: str) -> None:
        async with self._lock:
            self._jobs.pop(job_id, None)

    async def pending_jobs(self) -> int:
        async with self._lock:
            return sum(1 for j in self._jobs.values() if j.worker_id is None)

    # ------------------------------------------------------------------------------------------------ approvals

    async def stale_approvals(self, *, older_than: datetime, limit: int = 50) -> list[TaskRecord]:
        async with self._lock:
            stale = sorted(
                (
                    row.record
                    for row in self._tasks.values()
                    if row.record.status is TaskStatus.awaiting_approval and row.record.updated_at < older_than
                ),
                key=lambda r: (r.updated_at, r.id),
            )
            return stale[: max(limit, 0)]

    # ------------------------------------------------------------------------------------------------ secrets

    async def put_secret(self, *, owner: str, repository: str, name: str, ciphertext: bytes) -> None:
        async with self._lock:
            self._secrets.setdefault((owner, repository), {})[name] = bytes(ciphertext)

    async def delete_secret(self, *, owner: str, repository: str, name: str) -> bool:
        async with self._lock:
            return self._secrets.get((owner, repository), {}).pop(name, None) is not None

    async def list_secret_names(self, *, owner: str, repository: str) -> list[str]:
        async with self._lock:
            return sorted(self._secrets.get((owner, repository), {}))

    async def get_secrets(self, *, owner: str, repository: str) -> dict[str, bytes]:
        async with self._lock:
            return dict(self._secrets.get((owner, repository), {}))

    # ------------------------------------------------------------------------------------------------ extras

    async def count_tasks_by_status(self) -> dict[TaskStatus, int]:
        async with self._lock:
            counts: dict[TaskStatus, int] = {}
            for row in self._tasks.values():
                counts[row.record.status] = counts.get(row.record.status, 0) + 1
            return counts

    async def close(self) -> None:
        return None

    # ------------------------------------------------------------------------------------------------ helpers

    def _row(self, task_id: str) -> _TaskRow:
        row = self._tasks.get(task_id)
        if row is None:
            raise KeyError(task_id)
        return row

    def _enqueue(self, task_id: str, owner: str, kind: JobKind, now: datetime) -> None:
        job_id = new_id()
        self._jobs[job_id] = _JobRow(
            id=job_id, task_id=task_id, owner=owner, kind=kind, attempts=0, created_at=now, available_at=now
        )

    def _unclaimed(self, job: _JobRow, retry_in_s: float) -> _JobRow:
        available = self._clock.now() + timedelta(seconds=max(retry_in_s, 0))
        return replace(job, worker_id=None, lease_until=None, available_at=available)

    def _running_count(self, owner: str) -> int:
        """Tasks of ``owner`` in a running status, or whose job a worker holds (claimed, status not yet moved)."""
        held = {j.task_id for j in self._jobs.values() if j.worker_id is not None and j.owner == owner}
        return sum(
            1
            for row in self._tasks.values()
            if row.record.owner == owner and (row.record.status in RUNNING_STATUSES or row.record.id in held)
        )

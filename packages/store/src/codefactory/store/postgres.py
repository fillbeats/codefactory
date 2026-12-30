"""``PostgresTaskStore``: the ``TaskStore`` on Postgres with SQLAlchemy 2.0 Core (async, asyncpg). Queue: D-13.

Times come from the store's ``Clock`` (the process clock), not the database's ``now()``, so the memory and Postgres
stores behave the same under the shared tests. Workers and the API should run with synchronized clocks (NTP); leases
are tens of seconds, so small skew does not matter.

Run the migrations first: ``uv run python -m codefactory.store.migrate``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import (
    DateTime,
    RowMapping,
    Select,
    Text,
    and_,
    case,
    delete,
    exists,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.sql import ColumnElement

from codefactory.contracts import (
    DeliveryResult,
    ErrorInfo,
    LiveState,
    RunResult,
    TaskEvent,
    TaskEventKind,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import Machine
from codefactory.core import Clock, SystemClock, get_logger, new_id
from codefactory.store.base import RUN_STATUSES, RUNNING_STATUSES, Job, JobKind, LiveLink
from codefactory.store.common import (
    CANCEL_AT_ONCE,
    CANCELLED_BY_USER,
    LAST_SEQ,
    MACHINE_REVOKED,
    TAKE_NOT_QUEUED,
    TAKE_OTHER_MACHINE,
    TAKE_REMOVED,
    TAKE_STARTING,
    repository_of,
)
from codefactory.store.schema import jobs, machines, task_events, tasks, user_settings, workspace_secrets

log = get_logger(__name__)
_RUNNING = [status.value for status in RUNNING_STATUSES]
_TERMINAL = [status for status in TaskStatus if status.is_terminal]
_CLAIM_CANDIDATES = 10
REVOKED_CHANNEL = "codefactory_machine_revoked"
"""How many candidates one ``claim_job`` call tries before giving up (each one lost to a fairness race)."""


_AWAY = ("08", "57", "53")
"""The first two characters of Postgres' error codes for: the connection broke, the server is stopping or starting, it
has no connection (or memory, or disk) left."""


_READ_ONLY = "25006"
"""The server just became a standby, or is not the main one yet: a failover."""
ANSWER_WITHIN_S = 60.0
"""A network that drops everything without a word is noticed after this, not when TCP gives up."""


def unreachable(error: BaseException) -> bool:
    """The database is away for now, and what was asked of it may work in a moment. Not: what was asked is wrong.
    Only for an error that came from the store: any ``OSError`` counts."""
    if isinstance(error, OSError | PoolTimeout):
        return True
    if isinstance(error, DBAPIError) and (error.connection_invalidated or isinstance(error, OperationalError)):
        return True
    said = getattr(error, "orig", None) or error  # asyncpg's own error, while it connects, or inside SQLAlchemy's
    state = str(getattr(said, "sqlstate", None) or "")
    return state[:2] in _AWAY or state == _READ_ONLY


def async_database_url(url: str) -> str:
    """Accept ``postgres://`` and ``postgresql://`` URLs too; the store always talks through asyncpg."""
    for prefix in ("postgresql+asyncpg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+asyncpg://" + url[len(prefix) :]
    raise ValueError("the database URL must be a postgresql:// URL")


def _record(row: RowMapping) -> TaskRecord:
    return TaskRecord.model_validate(
        {
            "id": row["id"],
            "owner": row["owner"],
            "title": row["title"],
            "status": row["status"],
            "spec": row["spec"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "result": row["result"],
            "delivery": row["delivery"],
            "error": row["error"],
            "cancel_requested": row["cancel_requested"],
            "last_event_seq": row["last_event_seq"],
            "live": row["live"],
            "machine_id": row["machine_id"],
        }
    )


def _machine(row: RowMapping) -> Machine:
    return Machine.model_validate(dict(row))


def _job(row: RowMapping) -> Job:
    return Job(
        id=row["id"],
        task_id=row["task_id"],
        owner=row["owner"],
        kind=row["kind"],
        attempts=row["attempts"],
        lease_until=row["lease_until"],
        machine_id=row["machine_id"],
    )


def _json(model: RunResult | DeliveryResult | ErrorInfo | TaskSpec | LiveState) -> dict[str, Any]:
    return model.model_dump(mode="json")


def _running_count(owner: Any) -> Select[Any]:
    """Tasks of ``owner`` on Code Factory's workers in a running status, or whose job a worker holds (claimed, status
    not yet moved). Tasks on the user's machines use none of Code Factory's capacity (D-44)."""
    held_jobs = jobs.alias("held_jobs")
    held = exists().where(held_jobs.c.task_id == tasks.c.id, held_jobs.c.worker_id.is_not(None))
    busy = or_(tasks.c.status.in_(_RUNNING), held)
    return select(func.count()).select_from(tasks).where(tasks.c.owner == owner, tasks.c.machine_id.is_(None), busy)


class PostgresTaskStore:
    """A ``TaskStore`` on Postgres. Build it with ``PostgresTaskStore.connect(url)`` or from an existing engine."""

    def __init__(self, engine: AsyncEngine, *, clock: Clock | None = None) -> None:
        self._engine = engine
        self._clock: Clock = clock or SystemClock()

    @classmethod
    def connect(cls, database_url: str, *, clock: Clock | None = None, pool_size: int = 5) -> PostgresTaskStore:
        engine = create_async_engine(
            async_database_url(database_url),
            pool_size=pool_size,
            pool_pre_ping=True,
            hide_parameters=True,  # an error's text goes to the log: the statement, never what users wrote
            connect_args={"command_timeout": ANSWER_WITHIN_S},
        )
        return cls(engine, clock=clock)

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    # ------------------------------------------------------------------------------------------------ tasks

    async def create_task(
        self, spec: TaskSpec, *, owner: str, title: str, chat_id: str | None = None, call_id: str | None = None
    ) -> TaskRecord:
        now = self._clock.now()
        values = {
            "id": spec.id,
            "owner": owner,
            "title": title,
            "status": TaskStatus.queued.value,
            "repository": repository_of(spec),
            "chat_id": chat_id,
            "call_id": call_id,
            "spec": _json(spec),
            "cancel_requested": False,
            "last_event_seq": 0,
            "created_at": now,
            "updated_at": now,
            "machine_id": spec.runs_on,
        }
        statement = (
            pg_insert(tasks)
            .values(values)
            .on_conflict_do_nothing(index_elements=[tasks.c.owner, tasks.c.call_id])
            .returning(*tasks.c)
        )
        try:
            async with self._engine.begin() as conn:
                inserted = (await conn.execute(statement)).mappings().first()
                if inserted is not None:
                    await self._enqueue(conn, spec.id, owner, "run", now, machine_id=spec.runs_on)
                    return _record(inserted)
                existing = (
                    (await conn.execute(select(tasks).where(tasks.c.owner == owner, tasks.c.call_id == call_id)))
                    .mappings()
                    .one()
                )
                return _record(existing)
        except IntegrityError as error:
            raise ValueError("a task with this id already exists") from error

    async def get_task(self, task_id: str) -> TaskRecord | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(select(tasks).where(tasks.c.id == task_id))).mappings().first()
            return _record(row) if row else None

    async def list_tasks(self, *, owner: str, repository: str | None = None, limit: int = 20) -> list[TaskRecord]:
        query = select(tasks).where(tasks.c.owner == owner)
        if repository is not None:
            query = query.where(tasks.c.repository == repository)
        query = query.order_by(tasks.c.created_at.desc(), tasks.c.id.desc()).limit(max(limit, 0))
        async with self._engine.connect() as conn:
            return [_record(row) for row in (await conn.execute(query)).mappings()]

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
        now = self._clock.now()
        values: dict[str, Any] = {"updated_at": now}
        terminal = [s.value for s in TaskStatus if s.is_terminal]
        if status is not None:
            # A finished task stays finished (cancel races): the status columns only move while not terminal.
            values["status"] = case((tasks.c.status.in_(terminal), tasks.c.status), else_=status.value)
            if status is not TaskStatus.queued:
                values["started_at"] = func.coalesce(tasks.c.started_at, now)
            if status.is_terminal:
                values["finished_at"] = case(
                    (tasks.c.status.in_(terminal), tasks.c.finished_at), else_=func.coalesce(tasks.c.finished_at, now)
                )
        if result is not None:
            values["result"] = _json(result)
        if delivery is not None:
            values["delivery"] = _json(delivery)
        if clear_error:
            values["error"] = None
        if error is not None:
            values["error"] = _json(error)
        async with self._engine.begin() as conn:
            row = (
                (await conn.execute(update(tasks).where(tasks.c.id == task_id).values(values).returning(*tasks.c)))
                .mappings()
                .first()
            )
        if row is None:
            raise KeyError(task_id)
        return _record(row)

    async def set_live(self, task_id: str, live: LiveState) -> TaskRecord:
        values = {"live": _json(live), "live_token": live.token}
        async with self._engine.begin() as conn:
            row = (
                (await conn.execute(update(tasks).where(tasks.c.id == task_id).values(values).returning(*tasks.c)))
                .mappings()
                .first()
            )
        if row is None:
            raise KeyError(task_id)
        return _record(row)

    # The live gateway may have a database account that can do only these two and read settings (D-51,
    # ``live_role.py``): what they read and write is granted there, column by column.

    async def live_link(self, token: str) -> LiveLink | None:
        query = select(tasks.c.id, tasks.c.owner, tasks.c.live).where(tasks.c.live_token == token)
        async with self._engine.connect() as conn:
            row = (await conn.execute(query)).mappings().first()
        if row is None or row["live"] is None:
            return None
        return LiveLink(task_id=row["id"], owner=row["owner"], live=LiveState.model_validate(row["live"]))

    async def keep_live(self, token: str, until: datetime) -> bool:
        live = tasks.c.live
        moved = update(tasks).where(
            tasks.c.live_token == token,
            live["stopped_at"].astext.is_(None),
            sql_cast(live["expires_at"].astext, DateTime(timezone=True)) < until,
        )
        value = until.astimezone(UTC).isoformat().replace("+00:00", "Z")
        moved = moved.values(
            live=live.concat(func.jsonb_build_object(sql_cast("expires_at", Text), sql_cast(value, Text)))
        )
        async with self._engine.begin() as conn:
            return bool((await conn.execute(moved)).rowcount)

    async def list_live_tasks(self) -> list[TaskRecord]:
        query = select(tasks).where(tasks.c.live_token.is_not(None), tasks.c.live["stopped_at"].astext.is_(None))
        async with self._engine.connect() as conn:
            return [_record(row) for row in (await conn.execute(query)).mappings()]

    async def get_user_settings(self, owner: str) -> tuple[dict[str, Any], datetime | None]:
        async with self._engine.connect() as conn:
            row = (await conn.execute(select(user_settings).where(user_settings.c.owner == owner))).mappings().first()
        return (dict(row["values"]), row["updated_at"]) if row else ({}, None)

    async def put_user_settings(self, owner: str, values: dict[str, Any]) -> datetime:
        now = self._clock.now()
        statement = pg_insert(user_settings).values(owner=owner, values=values, updated_at=now)
        statement = statement.on_conflict_do_update(
            index_elements=[user_settings.c.owner], set_={"values": values, "updated_at": now}
        )
        async with self._engine.begin() as conn:
            await conn.execute(statement)
        return now

    async def request_cancel(self, task_id: str) -> TaskRecord:
        now = self._clock.now()
        at_once = [status.value for status in CANCEL_AT_ONCE]
        terminal = [status.value for status in TaskStatus if status.is_terminal]
        async with self._engine.begin() as conn:
            cancelled = (
                (
                    await conn.execute(
                        update(tasks)
                        .where(tasks.c.id == task_id, tasks.c.status.in_(at_once))
                        .values(
                            status=TaskStatus.cancelled.value,
                            error=_json(CANCELLED_BY_USER),
                            updated_at=now,
                            finished_at=func.coalesce(tasks.c.finished_at, now),
                        )
                        .returning(*tasks.c)
                    )
                )
                .mappings()
                .first()
            )
            if cancelled is not None:
                await conn.execute(delete(jobs).where(jobs.c.task_id == task_id, jobs.c.worker_id.is_(None)))
                return _record(cancelled)
            flagged = (
                (
                    await conn.execute(
                        update(tasks)
                        .where(
                            tasks.c.id == task_id,
                            tasks.c.status.not_in(terminal),
                            tasks.c.cancel_requested.is_(False),
                        )
                        .values(cancel_requested=True, updated_at=now)
                        .returning(*tasks.c)
                    )
                )
                .mappings()
                .first()
            )
            if flagged is not None:
                return _record(flagged)
            row = (await conn.execute(select(tasks).where(tasks.c.id == task_id))).mappings().first()
        if row is None:
            raise KeyError(task_id)
        return _record(row)

    async def approve(self, task_id: str) -> TaskRecord:
        now = self._clock.now()
        async with self._engine.begin() as conn:
            approved = (
                (
                    await conn.execute(
                        update(tasks)
                        .where(tasks.c.id == task_id, tasks.c.status == TaskStatus.awaiting_approval.value)
                        .values(status=TaskStatus.pushing.value, updated_at=now)
                        .returning(*tasks.c)
                    )
                )
                .mappings()
                .first()
            )
            if approved is not None:
                await self._enqueue(conn, task_id, approved["owner"], "deliver", now)
                return _record(approved)
            row = (await conn.execute(select(tasks).where(tasks.c.id == task_id))).mappings().first()
        if row is None:
            raise KeyError(task_id)
        return _record(row)

    # ------------------------------------------------------------------------------------------------ events

    async def append_events(self, task_id: str, events: Sequence[TaskEvent]) -> None:
        if any(event.task_id != task_id for event in events):
            raise ValueError("event belongs to another task")
        async with self._engine.begin() as conn:
            found = (await conn.execute(select(tasks.c.id).where(tasks.c.id == task_id).with_for_update())).first()
            if found is None:
                raise KeyError(task_id)
            if not events:
                return
            rows = [
                {
                    "task_id": task_id,
                    "seq": event.seq,
                    "at": event.at,
                    "kind": event.kind.value,
                    "summary": event.summary,
                    "data": event.model_dump(mode="json")["data"],
                }
                for event in events
            ]
            await conn.execute(pg_insert(task_events).values(rows).on_conflict_do_nothing())
            highest = max(event.seq for event in events)
            await conn.execute(
                update(tasks)
                .where(tasks.c.id == task_id)
                .values(last_event_seq=func.greatest(tasks.c.last_event_seq, highest))
            )

    async def list_events(
        self, task_id: str, *, after_seq: int = 0, limit: int = 500, with_data: bool = True
    ) -> list[TaskEvent]:
        columns = [c for c in task_events.c if with_data or c.name != "data"]
        query = (
            select(*columns)
            .where(task_events.c.task_id == task_id, task_events.c.seq > min(after_seq, LAST_SEQ))
            .order_by(task_events.c.seq)
            .limit(max(limit, 0))
        )
        async with self._engine.connect() as conn:
            return [
                TaskEvent(
                    task_id=row["task_id"],
                    seq=row["seq"],
                    at=row["at"],
                    kind=TaskEventKind(row["kind"]) if row["kind"] in TaskEventKind else TaskEventKind.other,
                    summary=row["summary"],
                    data=row["data"] if with_data else {},
                )
                for row in (await conn.execute(query)).mappings()
            ]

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
        """Oldest claimable job first, ``FOR UPDATE SKIP LOCKED`` so workers never wait on each other.

        Fairness under concurrency: after locking a ``run`` candidate, take a transaction-level advisory lock on its
        owner and count again. Two workers claiming for the same owner at once are serialized there, and the second
        sees the first one's committed claim, so ``per_user_running`` holds even with many workers.
        """
        skipped: list[str] = []
        for _ in range(_CLAIM_CANDIDATES):
            now = self._clock.now()
            async with self._engine.begin() as conn:
                fair = (
                    or_(jobs.c.kind == "deliver", _running_count(jobs.c.owner).scalar_subquery() < per_user_running)
                    if machine_id is None
                    else jobs.c.machine_id == machine_id
                )
                candidate_query = (
                    select(jobs)
                    .where(
                        jobs.c.worker_id.is_(None),
                        jobs.c.available_at <= now,
                        jobs.c.machine_id.is_(None) if machine_id is None else jobs.c.machine_id == machine_id,
                        fair,
                    )
                    .order_by(jobs.c.created_at, jobs.c.id)
                    .limit(1)
                    .with_for_update(skip_locked=True, of=jobs)
                )
                if skipped:
                    candidate_query = candidate_query.where(jobs.c.id.not_in(skipped))
                if task_id is not None:
                    candidate_query = candidate_query.where(jobs.c.task_id == task_id)
                candidate = (await conn.execute(candidate_query)).mappings().first()
                if candidate is None:
                    return None
                if candidate["kind"] == "run" and machine_id is None:
                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:owner, 0))"), {"owner": candidate["owner"]}
                    )
                    running = int((await conn.execute(_running_count(candidate["owner"]))).scalar_one())
                    if running >= per_user_running:
                        skipped.append(candidate["id"])
                        continue
                claimed = (
                    (
                        await conn.execute(
                            update(jobs)
                            .where(jobs.c.id == candidate["id"])
                            .values(
                                worker_id=worker_id,
                                lease_until=now + timedelta(seconds=lease_s),
                                attempts=jobs.c.attempts + 1,
                            )
                            .returning(*jobs.c)
                        )
                    )
                    .mappings()
                    .one()
                )
                return _job(claimed)
        return None

    async def renew_lease(self, job_id: str, *, worker_id: str, lease_s: float) -> bool:
        now = self._clock.now()
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(jobs)
                .where(jobs.c.id == job_id, jobs.c.worker_id == worker_id)
                .values(lease_until=now + timedelta(seconds=lease_s))
                .returning(jobs.c.id)
            )
            return result.first() is not None

    async def complete_job(self, job_id: str, *, worker_id: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(delete(jobs).where(jobs.c.id == job_id, jobs.c.worker_id == worker_id))

    async def release_job(self, job_id: str, *, worker_id: str, retry_in_s: float = 0, counted: bool = True) -> None:
        values = self._unclaimed(retry_in_s)
        if not counted:
            values["attempts"] = func.greatest(jobs.c.attempts - 1, 0)
        async with self._engine.begin() as conn:
            await conn.execute(update(jobs).where(jobs.c.id == job_id, jobs.c.worker_id == worker_id).values(values))

    async def expired_jobs(self, *, limit: int = 50) -> list[Job]:
        now = self._clock.now()
        query = (
            select(jobs)
            .where(jobs.c.worker_id.is_not(None), jobs.c.lease_until <= now)
            .order_by(jobs.c.lease_until, jobs.c.id)
            .limit(max(limit, 0))
        )
        async with self._engine.connect() as conn:
            return [_job(row) for row in (await conn.execute(query)).mappings()]

    async def requeue_job(self, job_id: str, *, retry_in_s: float = 0) -> bool:
        expired = and_(jobs.c.id == job_id, jobs.c.lease_until <= self._clock.now())
        async with self._engine.begin() as conn:
            requeued = await conn.execute(
                update(jobs).where(expired).values(self._unclaimed(retry_in_s)).returning(jobs.c.id)
            )
            return requeued.first() is not None

    async def drop_job(self, job_id: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(delete(jobs).where(jobs.c.id == job_id))

    async def pending_jobs(self) -> int:
        async with self._engine.connect() as conn:
            query = (
                select(func.count()).select_from(jobs).where(jobs.c.worker_id.is_(None), jobs.c.machine_id.is_(None))
            )
            return (await conn.execute(query)).scalar_one()

    # ------------------------------------------------------------------------------------------------ approvals

    async def stale_approvals(self, *, older_than: datetime, limit: int = 50) -> list[TaskRecord]:
        query = (
            select(tasks)
            .where(tasks.c.status == TaskStatus.awaiting_approval.value, tasks.c.updated_at < older_than)
            .order_by(tasks.c.updated_at, tasks.c.id)
            .limit(max(limit, 0))
        )
        async with self._engine.connect() as conn:
            return [_record(row) for row in (await conn.execute(query)).mappings()]

    # ------------------------------------------------------------------------------------------------ secrets

    async def put_secret(self, *, owner: str, repository: str, name: str, ciphertext: bytes) -> None:
        now = self._clock.now()
        statement = pg_insert(workspace_secrets).values(
            owner=owner, repository=repository, name=name, ciphertext=bytes(ciphertext), updated_at=now
        )
        statement = statement.on_conflict_do_update(
            index_elements=[workspace_secrets.c.owner, workspace_secrets.c.repository, workspace_secrets.c.name],
            set_={"ciphertext": statement.excluded.ciphertext, "updated_at": statement.excluded.updated_at},
        )
        async with self._engine.begin() as conn:
            await conn.execute(statement)

    async def delete_secret(self, *, owner: str, repository: str, name: str) -> bool:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                delete(workspace_secrets)
                .where(self._workspace(owner, repository), workspace_secrets.c.name == name)
                .returning(workspace_secrets.c.name)
            )
            return result.first() is not None

    async def list_secret_names(self, *, owner: str, repository: str) -> list[str]:
        query = (
            select(workspace_secrets.c.name)
            .where(self._workspace(owner, repository))
            .order_by(workspace_secrets.c.name)
        )
        async with self._engine.connect() as conn:
            return [cast(str, name) for name in (await conn.execute(query)).scalars()]

    async def get_secrets(self, *, owner: str, repository: str) -> dict[str, bytes]:
        query = select(workspace_secrets.c.name, workspace_secrets.c.ciphertext).where(
            self._workspace(owner, repository)
        )
        async with self._engine.connect() as conn:
            return {row["name"]: bytes(row["ciphertext"]) for row in (await conn.execute(query)).mappings()}

    # ------------------------------------------------------------------------------------------------ extras

    async def count_tasks_by_status(self) -> dict[TaskStatus, int]:
        query = select(tasks.c.status, func.count()).group_by(tasks.c.status)
        async with self._engine.connect() as conn:
            return {
                TaskStatus(status): int(count)
                for status, count in (await conn.execute(query)).all()
                if status in TaskStatus
            }

    async def ping(self) -> None:
        """Raise when the database cannot be reached."""
        async with self._engine.connect() as conn:
            await conn.execute(select(1))

    # ------------------------------------------------------------------------------------------------ machines

    async def take_task(self, task_id: str, *, owner: str, machine_id: str) -> TaskRecord:
        now = self._clock.now()
        async with self._engine.begin() as conn:
            # The machine first, as revoke_machine does: the other way round the two could wait for each other.
            machine = select(machines.c.revoked_at).where(machines.c.id == machine_id).with_for_update(read=True)
            removed = (await conn.execute(machine)).scalar() is not None
            row = (await conn.execute(select(tasks).where(tasks.c.id == task_id).with_for_update())).mappings().first()
            if row is None or row["owner"] != owner:
                raise KeyError(task_id)
            if removed:
                raise ValueError(TAKE_REMOVED)
            if row["status"] != TaskStatus.queued.value or row["cancel_requested"]:
                raise ValueError(TAKE_NOT_QUEUED)
            if row["machine_id"] not in (None, machine_id):
                raise ValueError(TAKE_OTHER_MACHINE)
            job = (
                (
                    await conn.execute(
                        select(jobs).where(jobs.c.task_id == task_id, jobs.c.kind == "run").with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if job is None:
                raise ValueError(TAKE_NOT_QUEUED)
            if job["worker_id"] is not None:
                raise ValueError(TAKE_STARTING)
            await conn.execute(
                update(jobs).where(jobs.c.id == job["id"]).values(machine_id=machine_id, available_at=now)
            )
            taken = (
                (
                    await conn.execute(
                        update(tasks).where(tasks.c.id == task_id).values(machine_id=machine_id).returning(*tasks.c)
                    )
                )
                .mappings()
                .one()
            )
            return _record(taken)

    async def create_machine(self, machine: Machine) -> Machine:
        values = machine.model_dump()
        try:
            async with self._engine.begin() as conn:
                await conn.execute(insert(machines).values(values))
        except IntegrityError as error:
            raise ValueError("this key is already registered") from error
        return machine

    async def get_machine(self, machine_id: str) -> Machine | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(select(machines).where(machines.c.id == machine_id))).mappings().first()
            return _machine(row) if row else None

    async def list_machines(self, *, owner: str) -> list[Machine]:
        query = (
            select(machines)
            .where(machines.c.owner == owner, machines.c.revoked_at.is_(None))
            .order_by(machines.c.created_at.desc(), machines.c.id.desc())
        )
        async with self._engine.connect() as conn:
            return [_machine(row) for row in (await conn.execute(query)).mappings()]

    async def touch_machine(
        self, machine_id: str, *, platform: str, mode: str | None, version: str | None, slots: int | None
    ) -> None:
        changes: dict[str, Any] = {"last_seen_at": self._clock.now(), "mode": mode, "version": version, "slots": slots}
        if platform:
            changes["platform"] = platform
        async with self._engine.begin() as conn:
            await conn.execute(update(machines).where(machines.c.id == machine_id).values(changes))

    async def end_local_apps(self, machine_id: str, *, except_for: Collection[str], before: datetime) -> int:
        # By owner first: that is what tasks are indexed by.
        owner = select(machines.c.owner).where(machines.c.id == machine_id).scalar_subquery()
        gone = (
            tasks.c.owner == owner,
            tasks.c.machine_id == machine_id,
            tasks.c.id.not_in(list(except_for)),
            tasks.c.updated_at < before,
            func.jsonb_typeof(tasks.c.result["local_app"]) == "object",
        )
        without = func.jsonb_set(tasks.c.result, text("'{local_app}'"), text("'null'::jsonb"))
        async with self._engine.begin() as conn:
            return (await conn.execute(update(tasks).where(*gone).values(result=without))).rowcount

    async def revoke_machine(self, machine_id: str, *, owner: str) -> Machine | None:
        now = self._clock.now()
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        select(machines).where(machines.c.id == machine_id, machines.c.owner == owner).with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if row["revoked_at"] is not None:
                return _machine(row)
            revoked = (
                (
                    await conn.execute(
                        update(machines)
                        .where(machines.c.id == machine_id)
                        .values(revoked_at=now)
                        .returning(*machines.c)
                    )
                )
                .mappings()
                .one()
            )
            await self._fail_waiting_on(conn, jobs.c.machine_id == machine_id)
            # Delivered when this transaction commits, to every process listening (the machine gateway).
            await conn.execute(text("SELECT pg_notify(:channel, :id)"), {"channel": REVOKED_CHANNEL, "id": machine_id})
            return _machine(revoked)

    async def fail_jobs_of_removed_machines(self) -> list[str]:
        removed = select(machines.c.id).where(machines.c.revoked_at.is_not(None))
        async with self._engine.begin() as conn:
            return await self._fail_waiting_on(conn, jobs.c.machine_id.in_(removed))

    async def _fail_waiting_on(self, conn: AsyncConnection, machine: ColumnElement[bool]) -> list[str]:
        """Drops the jobs nobody holds and fails their tasks. Returns the tasks it failed."""
        now = self._clock.now()
        dropped = delete(jobs).where(machine, jobs.c.worker_id.is_(None)).returning(jobs.c.task_id)
        waiting = list((await conn.execute(dropped)).scalars())
        if not waiting:
            return []
        failed = (
            update(tasks)
            .where(tasks.c.id.in_(waiting), tasks.c.status.not_in([s.value for s in _TERMINAL]))
            .values(
                status=TaskStatus.failed.value,
                error=_json(MACHINE_REVOKED),
                updated_at=now,
                finished_at=func.coalesce(tasks.c.finished_at, now),
            )
            .returning(tasks.c.id)
        )
        return list((await conn.execute(failed)).scalars())

    async def release_machine_jobs(self, machine_id: str) -> list[str]:
        running = [status.value for status in RUN_STATUSES]
        held = and_(jobs.c.machine_id == machine_id, jobs.c.worker_id.is_not(None), jobs.c.kind == "run")
        async with self._engine.begin() as conn:
            unfinished = select(tasks.c.id).where(tasks.c.id == jobs.c.task_id, tasks.c.status.in_(running))
            released = list(
                (
                    await conn.execute(
                        update(jobs)
                        .where(held, exists(unfinished))
                        .values(self._unclaimed(0))
                        .returning(jobs.c.task_id)
                    )
                ).scalars()
            )
            await conn.execute(delete(jobs).where(held))  # what is left: the run was over, only its job was not gone
            if released:
                await conn.execute(
                    update(tasks)
                    .where(tasks.c.id.in_(released), tasks.c.status.in_(running))
                    .values(status=TaskStatus.queued.value, updated_at=self._clock.now())
                )
            return released

    async def watch_revocations(self, on_revoked: Callable[[str], None], stop: asyncio.Event) -> None:
        """LISTEN on a connection of its own, reconnecting after a failure, until ``stop``."""

        def deliver(_connection: object, _pid: int, _channel: str, payload: str) -> None:
            on_revoked(payload)

        while not stop.is_set():
            try:
                async with self._engine.connect() as conn:
                    raw = (await conn.get_raw_connection()).driver_connection
                    if raw is None:
                        return
                    await raw.add_listener(REVOKED_CHANNEL, deliver)
                    try:
                        while not stop.is_set() and not raw.is_closed():
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(stop.wait(), timeout=5)
                    finally:
                        with contextlib.suppress(Exception):
                            await raw.remove_listener(REVOKED_CHANNEL, deliver)
            except Exception as error:  # the database went away: listen again shortly
                log.warning("revocation_watch_failed", error=type(error).__name__)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=5)

    async def close(self) -> None:
        await self._engine.dispose()

    # ------------------------------------------------------------------------------------------------ helpers

    @staticmethod
    async def _enqueue(
        conn: AsyncConnection,
        task_id: str,
        owner: str,
        kind: JobKind,
        now: datetime,
        *,
        machine_id: str | None = None,
    ) -> None:
        await conn.execute(
            insert(jobs).values(
                id=new_id(),
                task_id=task_id,
                owner=owner,
                kind=kind,
                attempts=0,
                created_at=now,
                available_at=now,
                worker_id=None,
                lease_until=None,
                machine_id=machine_id,
            )
        )

    def _unclaimed(self, retry_in_s: float) -> dict[str, Any]:
        available = self._clock.now() + timedelta(seconds=max(retry_in_s, 0))
        return {"worker_id": None, "lease_until": None, "available_at": available}

    @staticmethod
    def _workspace(owner: str, repository: str) -> Any:
        return and_(workspace_secrets.c.owner == owner, workspace_secrets.c.repository == repository)

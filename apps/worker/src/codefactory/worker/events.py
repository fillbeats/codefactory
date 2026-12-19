"""Writing task events to the store: the runner's sink, and the worker's own events."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from codefactory.contracts import TaskEvent, TaskEventKind, TaskStatus
from codefactory.core import Clock, get_logger, redact_record
from codefactory.store import RUNNING_STATUSES, TaskStore

log = get_logger(__name__)


class StoreEventSink:
    """An ``EventSink`` that stores every event and mirrors the runner's running statuses onto the task.

    Terminal statuses from the runner are not mirrored: the worker decides the task's final status (a successful run
    that delivers goes to ``awaiting_approval``, not ``succeeded``)."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store

    async def emit(self, event: TaskEvent) -> None:
        await self._store.append_events(event.task_id, [event])
        if event.kind is TaskEventKind.status:
            raw = event.data.get("status")
            if isinstance(raw, str) and raw in TaskStatus.__members__:
                status = TaskStatus(raw)
                if status in RUNNING_STATUSES:
                    current = await self._store.get_task(event.task_id)
                    # A cancel can land while the run starts; never bring a finished task back to life.
                    if current is not None and not current.status.is_terminal:
                        await self._store.update_task(event.task_id, status=status)

    async def raw(self, task_id: str, record: dict[str, Any]) -> None:
        return None  # raw agent events stay in the artifacts (JsonlSink), not in the database

    async def close(self) -> None:
        return None


class TaskEvents:
    """The worker's own events for one task, numbered after the newest stored event."""

    def __init__(self, store: TaskStore, task_id: str, clock: Clock) -> None:
        self._store = store
        self._task_id = task_id
        self._clock = clock

    async def emit(self, kind: TaskEventKind, summary: str, data: Mapping[str, Any] | None = None) -> None:
        try:
            record = await self._store.get_task(self._task_id)
            seq = (record.last_event_seq if record else 0) + 1
            event = TaskEvent(
                task_id=self._task_id,
                seq=seq,
                at=self._clock.now(),
                kind=kind,
                summary=summary,
                data=redact_record(dict(data or {})),
            )
            await self._store.append_events(self._task_id, [event])
        except Exception as error:  # an event is never worth failing a task over
            log.warning("worker_event_failed", task_id=self._task_id, error=type(error).__name__)

    async def status(self, status: TaskStatus, summary: str, **data: Any) -> None:
        await self.emit(TaskEventKind.status, summary, {"status": status.value, **data})

"""Rules both stores share, so memory and Postgres cannot drift apart."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from codefactory.contracts import ErrorInfo, TaskSpec, TaskStatus
from codefactory.core import storable_json

LAST_SEQ = 2_147_483_647
"""The largest event number the column holds: asking for the events after a larger one gives none."""

CANCELLED_BY_USER = ErrorInfo(code="cancelled", message="The task was cancelled.")
"""The error a task carries when ``request_cancel`` cancels it directly (queued or awaiting approval)."""

MACHINE_REVOKED = ErrorInfo(
    code="machine_revoked", message="The machine this task was meant to run on was removed. Run the task again."
)
"""The error a waiting task gets when its machine is revoked (D-44)."""

TAKE_REMOVED = "This machine was removed."
TAKE_NOT_QUEUED = "The task is not waiting to start any more."
TAKE_STARTING = "The task is already being started elsewhere."
TAKE_OTHER_MACHINE = "The task is meant for another of your machines."

CANCEL_AT_ONCE: frozenset[TaskStatus] = frozenset({TaskStatus.queued, TaskStatus.awaiting_approval})
"""Statuses ``request_cancel`` turns into ``cancelled`` immediately: no worker is acting on the task."""


def repository_of(spec: TaskSpec) -> str | None:
    """``owner/name`` for a GitHub task, else None. Stored next to the task so ``list_tasks`` can filter on it."""
    return spec.repo.repository if spec.repo.kind == "github" else None


def storable[M: BaseModel](model: M) -> M:
    """``model`` as it comes back from Postgres (the memory store keeps this, so both behave the same)."""
    return type(model).model_validate(storable_json(model.model_dump(mode="json")))


@runtime_checkable
class TaskCounts(Protocol):
    """An extra both stores offer next to ``TaskStore`` (for ``/metrics``). Not part of the protocol yet."""

    async def count_tasks_by_status(self) -> dict[TaskStatus, int]:
        """Number of tasks per status; statuses without tasks are left out."""
        ...

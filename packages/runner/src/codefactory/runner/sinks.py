"""Event sinks: where a run's events go while it runs (brief §4.6). Postgres + Redis come in step 3."""

from __future__ import annotations

import sys
from typing import Any, Protocol, TextIO

from codefactory.contracts import TaskEvent, TaskEventKind
from codefactory.core import printable
from codefactory.runner.artifacts import ArtifactStore


class EventSink(Protocol):
    async def emit(self, event: TaskEvent) -> None: ...

    async def raw(self, task_id: str, record: dict[str, Any]) -> None:
        """A raw agent record (already redacted by the agent adapter, redacted again by stores)."""
        ...

    async def close(self) -> None: ...


class JsonlSink:
    """``events.jsonl`` and ``raw-events.jsonl`` in the task's artifact directory."""

    def __init__(self, artifacts: ArtifactStore) -> None:
        self._artifacts = artifacts

    async def emit(self, event: TaskEvent) -> None:
        await self._artifacts.append_jsonl(event.task_id, "events.jsonl", event.model_dump(mode="json"))

    async def raw(self, task_id: str, record: dict[str, Any]) -> None:
        await self._artifacts.append_jsonl(task_id, "raw-events.jsonl", record)

    async def close(self) -> None:
        return None


_COLOURS = {
    TaskEventKind.status: "\x1b[1;36m",
    TaskEventKind.agent_message: "\x1b[0m",
    TaskEventKind.plan: "\x1b[35m",
    TaskEventKind.command: "\x1b[33m",
    TaskEventKind.command_output: "\x1b[2m",
    TaskEventKind.file_edit: "\x1b[32m",
    TaskEventKind.check: "\x1b[34m",
    TaskEventKind.error: "\x1b[31m",
    TaskEventKind.metric: "\x1b[2m",
    TaskEventKind.other: "\x1b[2m",
}
_LABELS = {
    TaskEventKind.status: "●",
    TaskEventKind.agent_message: "agent",
    TaskEventKind.plan: "plan",
    TaskEventKind.command: "$",
    TaskEventKind.command_output: "→",
    TaskEventKind.file_edit: "edit",
    TaskEventKind.check: "check",
    TaskEventKind.error: "error",
    TaskEventKind.metric: "metric",
    TaskEventKind.other: "·",
}


class ConsoleSink:
    """One line per event for people watching a run. Hides kind ``other`` unless ``verbose``."""

    def __init__(self, stream: TextIO | None = None, *, colour: bool | None = None, verbose: bool = False) -> None:
        self._stream = stream or sys.stderr
        self._colour = self._stream.isatty() if colour is None else colour
        self._verbose = verbose

    async def emit(self, event: TaskEvent) -> None:
        if event.kind is TaskEventKind.other and not self._verbose:
            return
        label = _LABELS[event.kind]
        time = event.at.astimezone().strftime("%H:%M:%S")  # the reader's own time
        line = f"{time} {label:>6} {printable(event.summary)}"
        if self._colour:
            line = f"{_COLOURS[event.kind]}{line}\x1b[0m"
        self._stream.write(line + "\n")
        self._stream.flush()

    async def raw(self, task_id: str, record: dict[str, Any]) -> None:
        return None

    async def close(self) -> None:
        self._stream.flush()

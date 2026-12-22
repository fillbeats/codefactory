"""``POST /tools/{tool_name}``: Superfill's signed tool calls (``codefactory.contracts.tools``).

Order of checks: body size (413) → signature (401) → tool name (404) → envelope and input (200 ``ToolFailure``) →
the tool. Every tool-level outcome is HTTP 200 with ``ToolSuccess`` or ``ToolFailure``; Superfill shows anything else
as "plugin unavailable". A user only ever sees their own tasks: another user's task id answers ``task_not_found``,
the same as an id that does not exist.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from codefactory.api import cards
from codefactory.api.signing import SignatureError, tool_message, verify
from codefactory.contracts import (
    PREVIEWS_ARTIFACT_DIR,
    Delivery,
    GitHubRepoSource,
    TaskEventKind,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.tools import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    TOOL_INPUTS,
    CreateTaskInput,
    ExplainCodeInput,
    GetPreviewInput,
    GetTaskInput,
    ListTasksInput,
    ResumeTaskInput,
    TaskRefInput,
    ToolFailure,
    ToolRequest,
    ToolSuccess,
)
from codefactory.core import Clock, CodeFactoryError, get_logger, new_id, printable
from codefactory.store import TaskStore

MAX_BODY_BYTES = 256 * 1024
_log = get_logger("codefactory.api.tools")

ToolOutcome = ToolSuccess | ToolFailure


def tool_response(outcome: ToolOutcome) -> JSONResponse:
    """Superfill's schema has optional fields, not nullable ones: leave out every None."""
    return JSONResponse(outcome.model_dump(mode="json", exclude_none=True))


def _not_found() -> ToolFailure:
    return ToolFailure(code="task_not_found", message="There is no task with that id.")


def _finished(record: TaskRecord, verb: str) -> ToolFailure:
    word = cards.STATUS_LABEL[record.status].lower()
    return ToolFailure(code="task_finished", message=f"The task already ended ({word}); there is nothing to {verb}.")


def _input_errors(error: ValidationError) -> str:
    """Which fields are wrong and why, without echoing their values."""
    parts = [f"{'.'.join(str(part) for part in item['loc']) or 'input'}: {item['msg']}" for item in error.errors()[:5]]
    return cards.clip("Invalid input. " + "; ".join(parts), 2000)


# A question already being answered, or answered this recently, is not asked again: the existing task is returned.
# Chat models repeat calls (a retry after "hi", a loop); each new task costs a full agent run.
ANSWER_REUSE_SECONDS = 30 * 60


class PreviewReader(Protocol):
    async def read_bytes(self, task_id: str, name: str) -> bytes: ...


class ArtifactFiles:
    """Reads a run's artifacts from the worker's artifacts folder (``<root>/<task id>/<name>``), the layout the
    runner's LocalArtifactStore writes. The API never imports the runner, so it reads the files itself."""

    def __init__(self, root: Path) -> None:
        self._root = root

    async def read_bytes(self, task_id: str, name: str) -> bytes:
        if not task_id or "/" in task_id or "\\" in task_id or task_id in (".", ".."):
            raise ValueError("invalid task id")
        base = (self._root / task_id).resolve()
        path = (base / name).resolve()
        if not path.is_relative_to(base):
            raise ValueError("artifact name escapes the task directory")
        return await asyncio.to_thread(path.read_bytes)


@dataclass(frozen=True, slots=True)
class ToolContext:
    store: TaskStore
    git_url: str
    profile: str = "default"
    clock: Clock | None = None
    artifacts: PreviewReader | None = None  # where the runs' screenshots are (1.8.0)

    def success(self, record: TaskRecord, summary: str | None = None) -> ToolSuccess:
        return ToolSuccess(
            data=cards.task_data(record, git_url=self.git_url),
            summary=cards.clip(summary or cards.summary(record, git_url=self.git_url), 2000),
            card=cards.card(record, git_url=self.git_url),
        )

    async def own_task(self, task_id: str, user_id: str) -> TaskRecord | None:
        record = await self.store.get_task(task_id)
        return record if record is not None and record.owner == user_id else None


# ---------------------------------------------------------------------------------------------------------------- tools


async def create_task(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, CreateTaskInput):
        raise TypeError("create_task needs CreateTaskInput")
    if not request.connection_id:
        return ToolFailure(code="github_not_connected", message="Connect GitHub in Superfill first, then ask again.")
    spec = TaskSpec(
        id=new_id(),
        prompt=payload.task,
        repo=GitHubRepoSource(
            repository=payload.repository,
            base_branch=payload.base_branch,
            # Work continues on the branch when it exists (a pull request's branch); otherwise it starts from base.
            work_branch=payload.branch,
            user_id=request.user.id,
            connection_id=request.connection_id,
        ),
        delivery=Delivery(mode=payload.deliver, branch=payload.branch, require_approval=payload.require_approval),
        checks=list(payload.checks),
        profile=ctx.profile,
    )
    record = await ctx.store.create_task(
        spec,
        owner=request.user.id,
        title=cards.title_from_task(payload.task),
        chat_id=request.chat_id,
        call_id=request.call_id,
    )
    return ctx.success(record)


async def explain_code(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, ExplainCodeInput):
        raise TypeError("explain_code needs ExplainCodeInput")
    if not request.connection_id:
        return ToolFailure(code="github_not_connected", message="Connect GitHub in Superfill first, then ask again.")
    existing = await _same_question(ctx, request.user.id, payload)
    if existing is not None:
        return ctx.success(existing)
    spec = TaskSpec(
        id=new_id(),
        prompt=payload.question,
        repo=GitHubRepoSource(
            repository=payload.repository,
            base_branch=payload.base_branch,
            user_id=request.user.id,
            connection_id=request.connection_id,
        ),
        expect="answer",  # read-only: nothing is committed, pushed or delivered
        profile=ctx.profile,
    )
    record = await ctx.store.create_task(
        spec,
        owner=request.user.id,
        title=cards.title_from_task(f"Explain {payload.repository}: {payload.question}"),
        chat_id=request.chat_id,
        call_id=request.call_id,
    )
    return ctx.success(record)


def _question_key(text: str) -> str:
    return " ".join(text.lower().split())


async def _same_question(ctx: ToolContext, user_id: str, payload: ExplainCodeInput) -> TaskRecord | None:
    """The user's task for the same question on the same repository and branch that is still running, or that
    succeeded within ANSWER_REUSE_SECONDS; None otherwise (failed or cancelled tasks are asked again)."""
    now = ctx.clock.now() if ctx.clock is not None else None
    key = _question_key(payload.question)
    for record in await ctx.store.list_tasks(owner=user_id, repository=payload.repository, limit=20):
        spec = record.spec
        repo = spec.repo
        if spec.expect != "answer" or _question_key(spec.prompt) != key:
            continue
        if not isinstance(repo, GitHubRepoSource) or repo.base_branch != payload.base_branch:
            continue
        if not record.status.is_terminal:
            return record
        if _answered_recently(record, now):
            return record
    return None


def _answered_recently(record: TaskRecord, now: datetime | None) -> bool:
    finished = record.finished_at
    if record.status is not TaskStatus.succeeded or now is None or finished is None:
        return False
    return (now - finished).total_seconds() <= ANSWER_REUSE_SECONDS


# Steps a follower sees: what the agent said and did. Command output, metrics and raw records are left out.
PROGRESS_KINDS = frozenset(
    {
        TaskEventKind.agent_message,
        TaskEventKind.command,
        TaskEventKind.file_edit,
        TaskEventKind.check,
        TaskEventKind.error,
        TaskEventKind.other,
        TaskEventKind.status,
    }
)
PROGRESS_MAX_STEPS = 30
PROGRESS_STEP_CHARS = 240


async def get_task(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, GetTaskInput):
        raise TypeError("get_task needs GetTaskInput")
    record = await ctx.own_task(payload.task_id, request.user.id)
    if record is None:
        return _not_found()
    outcome = ctx.success(record)
    if payload.after_seq is not None:
        # Superfill follows the task: the steps since the last read, newest last (at most PROGRESS_MAX_STEPS).
        events = await ctx.store.list_events(record.id, after_seq=payload.after_seq, limit=500)
        steps = [
            {"seq": e.seq, "kind": e.kind.value, "text": cards.clip(printable(e.summary), PROGRESS_STEP_CHARS)}
            for e in events
            if e.kind in PROGRESS_KINDS and e.summary.strip()
        ][-PROGRESS_MAX_STEPS:]
        last = max([payload.after_seq, *(e.seq for e in events)])
        data = {**outcome.data, "steps": steps, "last_event_seq": last}
        outcome = outcome.model_copy(update={"data": data})
    return outcome


async def list_tasks(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, ListTasksInput):
        raise TypeError("list_tasks needs ListTasksInput")
    records = await ctx.store.list_tasks(owner=request.user.id, repository=payload.repository, limit=payload.limit)
    return ToolSuccess(
        data={"tasks": [cards.task_data(r, git_url=ctx.git_url) for r in records]},
        summary=cards.list_summary(records, repository_filter=payload.repository),
        card=cards.list_card(records, repository_filter=payload.repository, git_url=ctx.git_url),
    )


async def approve_task(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, TaskRefInput):
        raise TypeError("approve_task needs TaskRefInput")
    record = await ctx.own_task(payload.task_id, request.user.id)
    if record is None:
        return _not_found()
    if record.status is TaskStatus.awaiting_approval:
        record = await ctx.store.approve(record.id)
    if record.status in (TaskStatus.pushing, TaskStatus.succeeded):
        return ctx.success(record)  # approved now, or a retry of an approval that already went through
    if record.status.is_terminal:
        return _finished(record, "approve")
    return ToolFailure(
        code="not_ready",
        message="The task is not ready for approval yet: "
        f"{cards.STATUS_LABEL[record.status].lower()}. Ask again once it is waiting for approval.",
    )


async def cancel_task(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, TaskRefInput):
        raise TypeError("cancel_task needs TaskRefInput")
    record = await ctx.own_task(payload.task_id, request.user.id)
    if record is None:
        return _not_found()
    if record.status is TaskStatus.cancelled:
        return ctx.success(record)  # a retried cancel
    if record.status.is_terminal:
        return _finished(record, "cancel")
    return ctx.success(await ctx.store.request_cancel(record.id))


Handler = Callable[[ToolContext, ToolRequest, BaseModel], Awaitable[ToolOutcome]]


async def resume_task(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    """A new attempt at a coding task that stopped early, starting from the work it saved (contracts 1.6.0)."""
    if not isinstance(payload, ResumeTaskInput):
        raise TypeError("resume_task needs ResumeTaskInput")
    if not request.connection_id:
        return ToolFailure(code="github_not_connected", message="Connect GitHub in Superfill first, then ask again.")
    previous = await ctx.own_task(payload.task_id, request.user.id)
    if previous is None:
        return _not_found()
    if not previous.status.is_terminal:
        return ToolFailure(code="still_running", message="That task is still running; there is nothing to resume yet.")
    if previous.status is TaskStatus.succeeded:
        return ToolFailure(code="already_succeeded", message="That task already finished. Start a new task instead.")
    if previous.spec.expect == "answer":
        return ToolFailure(code="not_resumable", message="Questions are not resumed: ask the question again.")
    if cards.needs_input(previous) is not None:
        return ToolFailure(
            code="needs_input",
            message="That task is waiting for an answer from the user: start it again (create_task) with the answer.",
        )
    repo = previous.spec.repo
    if not isinstance(repo, GitHubRepoSource):
        return ToolFailure(code="not_resumable", message="Only tasks on GitHub repositories can be resumed.")
    # The same retry asked twice (a repeated call, a chat model looping) returns the attempt already running.
    for record in await ctx.store.list_tasks(owner=request.user.id, repository=repo.repository, limit=20):
        if record.spec.resume_from == previous.id and not record.status.is_terminal:
            return ctx.success(record)
    saved = cards.saved_work(previous)
    spec = previous.spec.model_copy(
        update={
            "id": new_id(),
            # The connection used now, never the old one; the rest of the request is the same.
            "repo": repo.model_copy(update={"user_id": request.user.id, "connection_id": request.connection_id}),
            "resume_from": previous.id if saved else None,
        }
    )
    title = f"Resume: {previous.title}" if saved else f"Retry: {previous.title}"
    record = await ctx.store.create_task(
        spec,
        owner=request.user.id,
        title=cards.clip(title, cards.TITLE_MAX),
        chat_id=request.chat_id,
        call_id=request.call_id,
    )
    return ctx.success(record)


PREVIEW_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}


async def get_preview(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    """One screenshot of the user's own task, for Superfill to show (never offered to the model)."""
    if not isinstance(payload, GetPreviewInput):
        raise TypeError("get_preview needs GetPreviewInput")
    record = await ctx.own_task(payload.task_id, request.user.id)
    if record is None:
        return _not_found()
    if payload.name not in cards.previews(record) or ctx.artifacts is None:
        return ToolFailure(code="preview_not_found", message="That task has no such screenshot.")
    try:
        data = await ctx.artifacts.read_bytes(record.id, f"{PREVIEWS_ARTIFACT_DIR}/{payload.name}")
    except (OSError, ValueError):
        return ToolFailure(code="preview_not_found", message="That screenshot is no longer stored.")
    return ToolSuccess(
        data={
            "name": payload.name,
            "mime": PREVIEW_MIME[payload.name.rsplit(".", 1)[1].lower()],
            "base64": base64.b64encode(data).decode("ascii"),
        },
        summary=f"Screenshot {payload.name}.",
    )


HANDLERS: dict[str, Handler] = {
    "create_task": create_task,
    "explain_code": explain_code,
    "get_task": get_task,
    "list_tasks": list_tasks,
    "approve_task": approve_task,
    "cancel_task": cancel_task,
    "resume_task": resume_task,
    "get_preview": get_preview,
}


# ---------------------------------------------------------------------------------------------------------------- route


def tools_router(
    *,
    store: TaskStore,
    secret: str,
    git_url: str,
    clock: Clock,
    profile: str = "default",
    artifacts: PreviewReader | None = None,
) -> APIRouter:
    router = APIRouter()
    ctx = ToolContext(store=store, git_url=git_url, profile=profile, clock=clock, artifacts=artifacts)

    @router.post("/tools/{tool_name}", response_model=None)
    async def call_tool(tool_name: str, request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            return JSONResponse({"detail": "request too large"}, status_code=413)
        received = bytearray()
        async for chunk in request.stream():
            received += chunk
            if len(received) > MAX_BODY_BYTES:
                return JSONResponse({"detail": "request too large"}, status_code=413)
        body = bytes(received)
        try:
            verify(
                secret,
                timestamp=request.headers.get(TIMESTAMP_HEADER),
                signature=request.headers.get(SIGNATURE_HEADER),
                message=tool_message(tool_name, body),
                now=clock.now().timestamp(),
            )
        except SignatureError as error:
            _log.warning("tool.unauthorized", tool=tool_name[:64], reason=error.reason)
            return JSONResponse({"detail": "invalid signature"}, status_code=401)

        handler = HANDLERS.get(tool_name)
        input_model = TOOL_INPUTS.get(tool_name)
        if handler is None or input_model is None:
            return JSONResponse({"detail": "unknown tool"}, status_code=404)
        try:
            call = ToolRequest.model_validate_json(body)
        except ValidationError:
            return tool_response(ToolFailure(code="invalid_request", message="The request is not a valid tool call."))
        try:
            payload = input_model.model_validate(call.input)
        except ValidationError as error:
            return tool_response(ToolFailure(code="invalid_input", message=_input_errors(error)))

        try:
            outcome = await handler(ctx, call, payload)
        except CodeFactoryError as error:
            outcome = ToolFailure(code=error.code, message=cards.clip(error.message, 2000) or "The tool failed.")
        _log.info(
            "tool.call",
            tool=tool_name,
            user_id=call.user.id,
            call_id=call.call_id,
            ok=outcome.ok,
            code=None if isinstance(outcome, ToolSuccess) else outcome.code,
            task_id=outcome.data.get("task_id") if isinstance(outcome, ToolSuccess) else None,
        )
        return tool_response(outcome)

    return router

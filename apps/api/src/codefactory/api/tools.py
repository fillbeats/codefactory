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
from typing import Any, Protocol

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from codefactory.api import cards
from codefactory.api import machines as machine_tools
from codefactory.api.signing import SignatureError, tool_message, verify
from codefactory.contracts import (
    PREVIEWS_ARTIFACT_DIR,
    Delivery,
    GitHubRepoSource,
    LimitOverrides,
    TaskEventKind,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import Machine
from codefactory.contracts.tools import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    TOOL_INPUTS,
    CreateTaskInput,
    ExplainCodeInput,
    GetPreviewInput,
    GetSettingsInput,
    GetTaskInput,
    ListMachinesInput,
    ListTasksInput,
    RegisterMachineInput,
    ResumeTaskInput,
    RevokeMachineInput,
    RunAppInput,
    SaveSettingsInput,
    SettingsField,
    SettingsForm,
    TaskCard,
    TaskRefInput,
    ToolFailure,
    ToolRequest,
    ToolSuccess,
)
from codefactory.core import (
    Clock,
    CodeFactoryError,
    Settings,
    SystemClock,
    get_logger,
    new_id,
    printable,
    user_settings,
)
from codefactory.store import TaskStore
from codefactory.store.user_tokens import VIZHI_TOKEN, TokenSealer, sealer_from_settings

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


TOKEN_NAMES = {user_settings.VIZHI_TOKEN_FIELD: VIZHI_TOKEN}
"""Settings that are tokens, and the names they are kept under."""


@dataclass(frozen=True, slots=True)
class ToolContext:
    store: TaskStore
    git_url: str
    profile: str = "default"
    clock: Clock | None = None
    artifacts: PreviewReader | None = None  # where the runs' screenshots are (1.8.0)
    live_url_template: str | None = None  # Settings.live_url_template: the links of live apps (1.9.0)
    settings: Settings | None = None  # for each user's settings (D-38); None: no per-user settings (tests)
    sealer: TokenSealer | None = None  # saves users' own Vizhi tokens (D-101); None: this server keeps none

    async def settings_fields(self, user_id: str) -> list[SettingsField]:
        """The user's settings form on this server (read each time: profiles can change without a restart; the
        "Run tasks on" choice lists the user's own machines, D-44)."""
        if self.settings is None:
            return []
        machines: list[tuple[str, str]] = []
        if machine_tools.enabled(self.settings):
            machines = [(m.id, m.name) for m in await self.store.list_machines(owner=user_id)]
        saved = await self.sealer.saved(self.store, owner=user_id) if self.sealer is not None else None
        return user_settings.settings_fields(
            self.settings,
            user_settings.profile_facts(self.settings),
            machines=machines,
            tokens=None if saved is None else {f: saved[name] for f, name in TOKEN_NAMES.items() if name in saved},
        )

    async def preferences(self, user_id: str) -> user_settings.UserSettings | None:
        """The user's settings in force, or None when this server has none configured."""
        fields = await self.settings_fields(user_id)
        if not fields:
            return None
        stored, _ = await self.store.get_user_settings(user_id)
        return user_settings.typed(user_settings.resolve(fields, stored))

    async def task_options(self, user_id: str) -> tuple[str, LimitOverrides]:
        """The profile and the limits a new task of this user gets (D-38)."""
        prefs = await self.preferences(user_id)
        if prefs is None:
            return self.profile, LimitOverrides()
        limits = LimitOverrides(max_budget_usd=prefs.max_budget_usd, max_wall_seconds=prefs.max_minutes * 60)
        return prefs.profile or self.profile, limits

    def now(self) -> datetime:
        return (self.clock or SystemClock()).now()

    async def respond(self, record: TaskRecord, summary: str | None = None) -> ToolSuccess:
        """``success`` with the name of the machine the task runs on (D-44)."""
        found = await self.store.get_machine(record.machine_id) if record.machine_id is not None else None
        return self.success(record, summary, runs_on=found)

    def success(self, record: TaskRecord, summary: str | None = None, *, runs_on: Machine | None = None) -> ToolSuccess:
        now = (self.clock or SystemClock()).now()
        machine = runs_on.name if runs_on is not None else None
        live = cards.live_card(record, template=self.live_url_template, now=now)
        if runs_on is not None and self.settings is not None:
            online = machine_tools.is_online(runs_on, settings=self.settings, now=now)
            live = cards.local_app_card(record, machine=runs_on.name, now=now) if online else None
        text = summary or cards.summary(record, git_url=self.git_url)
        if machine is not None and record.status is TaskStatus.queued and not record.cancel_requested:
            text = (
                f'"{cards.clip(record.title, 120)}" waits for the machine "{machine}": it starts as soon as that '
                "computer runs codefactory up."
            )
        if live is not None and live.machine is not None:
            text += f' The app is running on the user\'s computer "{live.machine}": {live.url} opens only there.'
        elif live is not None:
            text += f" The app is running live at {live.url} (it stops after a while unused)."
        card = cards.card(record, git_url=self.git_url, live=live)
        label = self.agent_label(record.spec.profile)
        if isinstance(card, TaskCard) and label:
            card = card.model_copy(update={"agent": label})
        if isinstance(card, TaskCard) and machine is not None:
            update: dict[str, Any] = {"machine": machine[:64]}
            if record.status is TaskStatus.queued and not record.cancel_requested:
                update["detail"] = (
                    f'Waiting for "{machine[:64]}". Start it there with: codefactory up '
                    f"(or run just this task: codefactory run --id {record.id})"
                )
            card = card.model_copy(update=update)
        return ToolSuccess(
            data=cards.task_data(record, git_url=self.git_url, live=live),
            summary=cards.clip(text, 2000),
            card=card,
        )

    def agent_label(self, profile: str) -> str | None:
        """What the plugin page calls a profile (its label), for the task card; None without per-user settings."""
        if self.settings is None:
            return None
        try:
            return user_settings.profile_facts(self.settings).labels.get(profile, profile)[:100]
        except Exception:
            return profile

    async def own_task(self, task_id: str, user_id: str) -> TaskRecord | None:
        record = await self.store.get_task(task_id)
        return record if record is not None and record.owner == user_id else None


# ---------------------------------------------------------------------------------------------------------------- tools


async def create_task(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, CreateTaskInput):
        raise TypeError("create_task needs CreateTaskInput")
    if not request.connection_id:
        return ToolFailure(code="github_not_connected", message="Connect GitHub in Superfill first, then ask again.")
    profile, limits = await ctx.task_options(request.user.id)
    prefs = await ctx.preferences(request.user.id)
    machine, refused = await machine_tools.choose_machine(
        ctx.store, ctx.settings, owner=request.user.id, asked=payload.machine, prefs=prefs, now=ctx.now()
    )
    if refused is not None:
        return refused

    # The user's settings replace the built-in defaults; a value the model chose (not the default) wins. Superfill
    # sends every default, so "chosen" means: set and different from the default.
    def chosen(name: str, default: object) -> bool:
        return name in payload.model_fields_set and getattr(payload, name) != default

    require_approval = payload.require_approval
    deliver = payload.deliver
    checks = list(payload.checks)
    if prefs is not None:
        require_approval = payload.require_approval if chosen("require_approval", True) else prefs.require_approval
        if not chosen("deliver", "pull_request"):
            deliver = "branch" if prefs.deliver == "branch" else "pull_request"
        checks = checks or list(prefs.default_checks)
    if payload.public_note is not None:
        # The words of such a task are not for publishing, so a person sees the change before it leaves.
        require_approval = True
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
        delivery=Delivery(
            mode="none" if deliver == "nothing" else deliver,
            branch=payload.branch,
            require_approval=require_approval,
            public_note=payload.public_note,
        ),
        checks=checks,
        profile=profile,
        limits=limits,
        runs_on=machine.id if machine is not None else None,
    )
    record = await ctx.store.create_task(
        spec,
        owner=request.user.id,
        title=cards.title_from_task(payload.task),
        chat_id=request.chat_id,
        call_id=request.call_id,
    )
    return await ctx.respond(record)


async def explain_code(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, ExplainCodeInput):
        raise TypeError("explain_code needs ExplainCodeInput")
    if not request.connection_id:
        return ToolFailure(code="github_not_connected", message="Connect GitHub in Superfill first, then ask again.")
    existing = await _same_question(ctx, request.user.id, payload)
    if existing is not None:
        return await ctx.respond(existing)
    profile, limits = await ctx.task_options(request.user.id)
    machine, refused = await machine_tools.choose_machine(
        ctx.store,
        ctx.settings,
        owner=request.user.id,
        asked=payload.machine,
        prefs=await ctx.preferences(request.user.id),
        now=ctx.now(),
    )
    if refused is not None:
        return refused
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
        profile=profile,
        limits=limits,
        runs_on=machine.id if machine is not None else None,
    )
    record = await ctx.store.create_task(
        spec,
        owner=request.user.id,
        title=cards.title_from_task(f"Explain {payload.repository}: {payload.question}"),
        chat_id=request.chat_id,
        call_id=request.call_id,
    )
    return await ctx.respond(record)


RUN_APP_PROMPT = """Start the app in this repository so the user can open and use it live, like a preview deployment.
Do not change, commit or push anything.
{instructions}
Find out how it runs (README, package.json scripts, the folder it lives in), install its dependencies, and start it
with `cf-live` so it keeps running after you finish. Prefer a development server or a local production start as the
README describes. If it needs settings that are not in the repository (API keys, a database URL), give it safe local
values only in the command's environment, never in files, and say which parts will not work without the real ones.
Use cf-live's form `cf-live <port> --cwd <folder> -- <start command>`; the app may listen on localhost. An Expo app
runs on the web with `cf-live 8081 --cwd <folder> -- npx expo start --web --port 8081` (Expo's `--host` takes only
lan, tunnel or localhost, never an address such as 0.0.0.0; leave it out).
Check it with `cf-preview` and fix how you start it until the main page loads.

Your final message is for the user: what is running, what to open first (pages, demo logins from the README), and
anything that does not work."""


async def run_app(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    """Start a branch's app with a live link (1.9.0): a question task (nothing changes or is delivered) whose agent
    leaves the app running with cf-live; the worker keeps its sandbox and the card shows the link."""
    if not isinstance(payload, RunAppInput):
        raise TypeError("run_app needs RunAppInput")
    machine, refused = await machine_tools.choose_machine(
        ctx.store,
        ctx.settings,
        owner=request.user.id,
        asked=payload.machine,
        prefs=await ctx.preferences(request.user.id),
        now=ctx.now(),
    )
    if refused is not None:
        return refused
    if machine is not None and (why_not := machine_tools.no_apps(machine, settings=ctx.settings)) is not None:
        if payload.machine is not None or machine_tools.only_machines(ctx.settings):
            return why_not
        machine = None
    if machine is None and ctx.settings is not None and (off := ctx.settings.live_off_reason()) is not None:
        return ToolFailure(code="live_apps_off", message=off)
    if not request.connection_id:
        return ToolFailure(code="github_not_connected", message="Connect GitHub in Superfill first, then ask again.")
    told = f"\nThe user says: {printable(payload.instructions).strip()}\n" if payload.instructions else ""
    profile, limits = await ctx.task_options(request.user.id)
    spec = TaskSpec(
        id=new_id(),
        prompt=RUN_APP_PROMPT.format(instructions=told),
        repo=GitHubRepoSource(
            repository=payload.repository,
            base_branch=payload.branch,
            user_id=request.user.id,
            connection_id=request.connection_id,
        ),
        expect="answer",  # nothing is committed, pushed or delivered; the live app and the notes are the result
        profile=profile,
        limits=limits,
        runs_on=machine.id if machine is not None else None,
    )
    where = f"{payload.repository} ({payload.branch})" if payload.branch else payload.repository
    record = await ctx.store.create_task(
        spec,
        owner=request.user.id,
        title=cards.title_from_task(f"Run {where} live"),
        chat_id=request.chat_id,
        call_id=request.call_id,
    )
    return await ctx.respond(record)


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
    outcome = await ctx.respond(record)
    if payload.after_seq is not None:
        # Superfill follows the task: the steps since the last read, newest last (at most PROGRESS_MAX_STEPS).
        events = await ctx.store.list_events(record.id, after_seq=payload.after_seq, limit=500, with_data=False)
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
        return await ctx.respond(record)  # approved now, or a retry of an approval that already went through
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
        return await ctx.respond(record)  # a retried cancel
    if record.status.is_terminal:
        return _finished(record, "cancel")
    return await ctx.respond(await ctx.store.request_cancel(record.id))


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
            return await ctx.respond(record)
    saved = cards.saved_work(previous)
    # The user's profile, budget and time as they are now: raising the budget on the plugin page is how a task that
    # ran out of budget gets enough to finish, and switching the model there is how it goes on with another model
    # (the saved work is a patch, which any model can continue from). Without per-user settings: the same profile.
    profile, limits = await ctx.task_options(request.user.id)
    # The same machine when it is still the user's, else where their tasks run now (D-44).
    machine, refused = await machine_tools.choose_machine(
        ctx.store,
        ctx.settings,
        owner=request.user.id,
        asked=None,
        prefs=await ctx.preferences(request.user.id),
        now=ctx.now(),
    )
    if previous.spec.runs_on is not None:
        kept = await ctx.store.get_machine(previous.spec.runs_on)
        if kept is not None and not kept.revoked and kept.owner == request.user.id:
            machine, refused = kept, None
    if refused is not None:
        return refused
    spec = previous.spec.model_copy(
        update={
            "runs_on": machine.id if machine is not None else None,
            "id": new_id(),
            "profile": profile if ctx.settings is not None else previous.spec.profile,
            # The connection used now, never the old one; the rest of the request is the same.
            "repo": repo.model_copy(update={"user_id": request.user.id, "connection_id": request.connection_id}),
            "resume_from": previous.id if saved else None,
            "limits": limits if ctx.settings is not None else previous.spec.limits,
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
    return await ctx.respond(record)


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


async def get_settings(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    """The user's settings form (D-38), for Superfill's plugin page (never offered to the model)."""
    if not isinstance(payload, GetSettingsInput):
        raise TypeError("get_settings needs GetSettingsInput")
    fields = await ctx.settings_fields(request.user.id)
    stored, updated = await ctx.store.get_user_settings(request.user.id)
    return _settings_success(fields, stored, updated, "Your Code Factory settings.")


async def save_settings(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    """Change some of the user's settings: every value checked against its field, nothing saved if one is wrong."""
    if not isinstance(payload, SaveSettingsInput):
        raise TypeError("save_settings needs SaveSettingsInput")
    fields = await ctx.settings_fields(request.user.id)
    stored, _ = await ctx.store.get_user_settings(request.user.id)
    try:
        plain, tokens = user_settings.split_tokens(fields, payload.values)
        values = user_settings.apply_changes(fields, stored, plain)
    except user_settings.SettingsError as error:
        return ToolFailure(code="invalid_settings", message=cards.clip(printable(str(error)), 2000))
    if tokens and ctx.sealer is not None:
        for field, token in tokens.items():
            if token is None:
                await ctx.sealer.remove(ctx.store, owner=request.user.id, name=TOKEN_NAMES[field])
            else:
                await ctx.sealer.put(ctx.store, owner=request.user.id, name=TOKEN_NAMES[field], value=token)
        fields = await ctx.settings_fields(request.user.id)  # how the new one ends
    updated = await ctx.store.put_user_settings(request.user.id, values)
    return _settings_success(fields, values, updated, "Settings saved.")


def _settings_success(
    fields: list[SettingsField], stored: dict[str, Any], updated: datetime | None, summary: str
) -> ToolSuccess:
    form = SettingsForm(
        fields=fields,
        values=user_settings.resolve(fields, stored),
        updated_at=updated.isoformat() if updated else None,
    )
    return ToolSuccess(data=form.model_dump(mode="json"), summary=summary)


async def register_machine(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, RegisterMachineInput):
        raise TypeError("register_machine needs RegisterMachineInput")
    return await machine_tools.register_machine(
        ctx.store, ctx.settings, request, payload, now=(ctx.clock or SystemClock()).now()
    )


async def list_machines(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, ListMachinesInput):
        raise TypeError("list_machines needs ListMachinesInput")
    return await machine_tools.list_machines(
        ctx.store, ctx.settings, request, payload, now=(ctx.clock or SystemClock()).now()
    )


async def revoke_machine(ctx: ToolContext, request: ToolRequest, payload: BaseModel) -> ToolOutcome:
    if not isinstance(payload, RevokeMachineInput):
        raise TypeError("revoke_machine needs RevokeMachineInput")
    return await machine_tools.revoke_machine(
        ctx.store, ctx.settings, request, payload, now=(ctx.clock or SystemClock()).now()
    )


HANDLERS: dict[str, Handler] = {
    "create_task": create_task,
    "explain_code": explain_code,
    "run_app": run_app,
    "get_task": get_task,
    "list_tasks": list_tasks,
    "approve_task": approve_task,
    "cancel_task": cancel_task,
    "resume_task": resume_task,
    "get_preview": get_preview,
    "get_settings": get_settings,
    "save_settings": save_settings,
    "register_machine": register_machine,
    "list_machines": list_machines,
    "revoke_machine": revoke_machine,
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
    live_url_template: str | None = None,
    settings: Settings | None = None,
) -> APIRouter:
    router = APIRouter()
    ctx = ToolContext(
        store=store,
        git_url=git_url,
        profile=profile,
        clock=clock,
        artifacts=artifacts,
        live_url_template=live_url_template,
        settings=settings,
        sealer=sealer_from_settings(settings) if settings is not None else None,
    )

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

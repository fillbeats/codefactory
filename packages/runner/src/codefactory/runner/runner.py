"""TaskRunner: one task from provisioning to a RunResult (brief §4.6, ARCHITECTURE §4).

Guarantees, on every path (success, failure, limits, cancel, an exception, or the asyncio task itself being
cancelled): the agent session is closed, the sandbox is destroyed (unless ``keep_sandbox``), ``result.json`` is
written, and event ``seq`` numbers start at ``first_seq`` (1 by default) with no gaps.

Delivery (step 2, D-15): when ``spec.delivery.mode`` is not ``none``, the agent's change is committed on a branch inside
the sandbox right after the diff, and bundled to the ``delivery.bundle`` artifact once the run has succeeded. Pushing
happens later, outside the runner (``codefactory.repo.push_bundle``).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import itertools
import posixpath
import re
import shlex
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeVar, cast

from codefactory.agent import (
    ANSWER_WRAP_UP,
    CHANGE_WRAP_UP,
    KEPT,
    PROGRAMS,
    TOOLS,
    AgentEngine,
    AgentEvent,
    AgentOutcome,
    AgentSession,
    AgentWorkspace,
    OpenedAgent,
    OutcomeKind,
    render_task_prompt,
)
from codefactory.contracts import (
    HIDDEN_CHECKS_DIRNAME,
    PREVIEWS_ARTIFACT_DIR,
    PREVIEWS_DIR,
    PREVIEWS_MAX,
    AgentProfile,
    CheckResult,
    DeliveryResult,
    DiffStats,
    ErrorInfo,
    GitHubRepoSource,
    Limits,
    LiveApp,
    RunMetrics,
    RunResult,
    SandboxHandle,
    SandboxSpec,
    TaskEvent,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)
from codefactory.core import (
    REDACTED,
    Clock,
    CodeFactoryError,
    RepoError,
    SandboxError,
    Settings,
    SystemClock,
    get_logger,
    log_context,
    mask_keys,
    printable,
    redact_patch,
    redact_record,
    storable_json,
    storable_text,
)
from codefactory.core.event_limits import MAX_EVENTS_PER_RUN, MAX_RAW_BYTES_PER_RUN, fit_event_data, json_size
from codefactory.core.text import parse_json
from codefactory.repo import (
    RepoBaseline,
    bundle_change,
    commit_change,
    default_branch,
    default_commit_message,
    merged_parent,
)
from codefactory.runner.artifacts import ArtifactStore
from codefactory.runner.keys_in_change import find_keys
from codefactory.runner.ports import ModelAccess, ModelEndpoint, RepoSourceFactory, SandboxProvider
from codefactory.runner.profiles import ProfileStore
from codefactory.runner.safety import keeps_package_caches, sandbox_spec_for
from codefactory.runner.sinks import EventSink
from codefactory.runner.workspace_ops import (
    apply_previous_work,
    collect_diff,
    exclude_build_output,
    missing_parts,
    read_hidden_checks,
    remove_check_env,
    run_check,
    stage_check_files,
    write_check_env,
)
from codefactory.sandbox.base import StoppedBy

log = get_logger(__name__)

WORKDIR = "/workspace/project"
"""The repository in a container sandbox. A sandbox with another root (a machine's host mode, D-44) has
``<root>/project``: use ``workdir_for(handle)``."""
# After cancel(), how long the agent gets to report its outcome before the runner stops waiting.
CANCEL_GRACE_S = 30.0
# After the run, how long to wait for the last events to be forwarded.
EVENT_DRAIN_S = 10.0
SANDBOX_LOG_TAIL = 500
MIB = 1024 * 1024
DISK_CHECK_S = 15.0
ROOM_CHECK_S = 0.25  # it costs nothing, and a disk is filled in seconds
# When a run failed, how often it is asked whether its sandbox ended: Kubernetes notes it a second or two later.
EXPLAIN_AFTER_S = (0.0, 1.0, 2.0)
STOPPED_EVENTS = {
    "computer_disk_full": ("This computer's disk is almost full; stopping the agent", "disk_limit"),
    "sandbox_disk_limit": ("Disk limit reached; stopping the agent", "disk_limit"),
    "sandbox_memory_limit": ("Memory limit reached; the sandbox is gone", "memory_limit"),
    "sandbox_stopped": ("The sandbox has stopped", "sandbox_stopped"),
}
DISK_CACHE_EVERY = 4
BUNDLE_ARTIFACT = "delivery.bundle"
PREVIEW_MAX_BYTES = 3 * 1024 * 1024
# cf-live --ensure may start the app again (a build can take a while); its own wait is 180 s.
LIVE_ENSURE_TIMEOUT_S = 210
LIVE_STATE_NAME = ".cf-live/state.json"  # cf-live records the app it shares here, under the sandbox root
PREVIEWS_NAME = posixpath.basename(PREVIEWS_DIR)  # cf-preview's screenshots, under the sandbox root
STOPPED_EARLY = (
    "An earlier attempt at this task stopped before it finished (for example at a usage, time or step limit, or "
    "because the branch moved)."
)
INTERRUPTED = (
    "An earlier attempt at this task was interrupted from outside (the computer it ran on restarted or lost its "
    "connection), not because of anything in the work."
)
DIFF_ARTIFACT = "diff.patch"  # the agent's change, saved even when a run stops early (resume_from reads it)

T = TypeVar("T")

_LIMIT_STATUS = {
    OutcomeKind.budget_exceeded: TaskStatus.budget_exceeded,
    OutcomeKind.cancelled: TaskStatus.cancelled,
}


def workdir_for(handle: SandboxHandle) -> str:
    """Where the repository is in this sandbox: ``<root>/project``."""
    return f"{handle.root.rstrip('/')}/project"


def _root_of(ws: AgentWorkspace) -> str:
    """The sandbox root of a workspace opened on ``workdir_for``: the repository's parent folder."""
    return posixpath.dirname(ws.workdir.rstrip("/")) or "/"


class _Cancelled(Exception):
    """The caller set the cancel event before the agent started."""


EMPTY_NOTE = (
    "The repository is empty: what you write is its beginning. Give it a README that says what it is and how to run "
    "it, and a .gitignore for what its tools produce."
)


def continuing_note(branch: str, base_branch: str | None = None) -> str:
    """Told to the agent when the work continues on an existing branch (contracts 1.7.0), with how to merge its base
    when that was fetched too."""
    note = (
        f"The repository is checked out on the existing branch {branch}, which already holds earlier work (for "
        "example an open pull request). Build on it: read what is there first, keep what works, and make only the "
        "change this task asks for (a fix, review feedback, a follow-up). Do not start over or undo earlier work "
        "unless the task says so."
    )
    if base_branch is None:
        return note
    base = f"origin/{base_branch}"
    return (
        f"{note}\n\nThe branch it merges into, {base_branch}, is here too as `{base}` (you cannot fetch: there is no "
        f"access to GitHub, and you need none). To bring its changes in, for example to resolve the pull request's "
        f"merge conflicts, run `git merge --no-commit {base}`, resolve every conflict so both sides' work is kept, "
        f"and `git add` the result. Do not commit the merge: Code Factory records it as a merge commit with {base} "
        "as its second parent, which is what resolves the conflicts on GitHub. Never rebuild the other branch's work "
        "by hand instead of merging it."
    )


@dataclass
class _RunState:
    """Everything known about the run so far; read by the finally block whatever happened."""

    profile: AgentProfile | None = None
    handle: SandboxHandle | None = None
    opened: OpenedAgent | None = None
    outcome: AgentOutcome | None = None
    timed_out: bool = False
    cancelled: bool = False
    agent_started_at: float | None = None
    agent_ended_at: float | None = None
    diff_stats: DiffStats | None = None
    checks: list[CheckResult] | None = None
    error: ErrorInfo | None = None
    checks_must_pass: bool = True
    commit: DeliveryResult | None = None
    """The committed change (``pushed=False``), set right after the diff when delivery was asked for."""
    delivery: DeliveryResult | None = None
    previews: list[str] = dataclasses.field(default_factory=lambda: [])  # screenshot artifact names (1.8.0)
    live: LiveApp | None = None  # the app the agent shared with cf-live; its sandbox is kept (1.9.0)
    """Set once the bundle is saved, only for a run that succeeded."""
    model_granted: bool = False  # a model grant may exist; clean-up revokes it
    model_endpoint: ModelEndpoint | None = None
    expects_answer: bool = False  # TaskSpec.expect == "answer": the final message is the result, no change needed
    resume_note: str = ""  # told to the agent when an earlier attempt's work was applied (TaskSpec.resume_from)
    limit_watch: asyncio.Task[None] | None = None
    limits: SandboxSpec | None = None
    stopped: ErrorInfo | None = None  # the sandbox is gone: over a limit (D-46), or ended by something else (D-49)
    is_stopped: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    cache_bytes: int = 0  # its package cache, when last measured


async def to_its_end(work: Awaitable[object]) -> None:
    """Wait until ``work`` (a clean-up) is done, also when this task is cancelled meanwhile; the cancellation comes
    after it. ``asyncio.shield`` alone only lets it go on: a worker that ends does not wait for that, and the sandbox
    stayed. Whoever cancels a second time does not want to wait."""
    task = asyncio.ensure_future(work)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            await asyncio.shield(task)
        raise


class _Emitter:
    """Assigns gapless ``seq`` numbers and fans events out to the sinks. A failing sink never fails the run."""

    def __init__(self, task_id: str, sinks: Sequence[EventSink], clock: Clock, first_seq: int = 1) -> None:
        self.task_id = task_id
        self._sinks = sinks
        self._clock = clock
        self._seq = first_seq - 1
        self._lock = asyncio.Lock()
        self._from_agent = 0
        self._raw_bytes = 0

    async def emit(
        self, kind: TaskEventKind, summary: str, data: Mapping[str, Any] | None = None, at: datetime | None = None
    ) -> None:
        async with self._lock:
            self._seq += 1
            event = TaskEvent(
                task_id=self.task_id,
                seq=self._seq,
                at=at or self._clock.now(),
                kind=kind,
                # What a sandbox says can hold half an emoji: such a text can neither be sent nor stored.
                summary=storable_text(summary),
                data=storable_json(fit_event_data(redact_record(dict(data or {})))),
            )
            for sink in self._sinks:
                try:
                    await sink.emit(event)
                except Exception as e:
                    log.warning("sink_emit_failed", sink=type(sink).__name__, error=type(e).__name__)

    async def step(self, ev: AgentEvent) -> None:
        """One step the agent's sandbox reported: kept up to the limits of a run. Code Factory's own events (the
        status, the checks, the result) go through ``emit`` and are always kept."""
        if ev.raw is not None:
            await self.raw(ev.raw)
        if ev.kind is None:
            return
        self._from_agent += 1
        if self._from_agent <= MAX_EVENTS_PER_RUN:
            await self.emit(ev.kind, ev.summary, ev.data, at=ev.at)
        elif self._from_agent == MAX_EVENTS_PER_RUN + 1:
            log.warning("agent_events_capped", task_id=self.task_id, limit=MAX_EVENTS_PER_RUN)
            await self.emit(TaskEventKind.other, "Too many steps to show: the rest is not recorded.")

    async def raw(self, record: dict[str, Any]) -> None:
        if self._raw_bytes > MAX_RAW_BYTES_PER_RUN:
            return
        self._raw_bytes += json_size(record)
        if self._raw_bytes > MAX_RAW_BYTES_PER_RUN:
            log.warning("raw_events_capped", task_id=self.task_id, limit=MAX_RAW_BYTES_PER_RUN)
            return
        for sink in self._sinks:
            try:
                await sink.raw(self.task_id, record)
            except Exception as e:
                log.warning("sink_raw_failed", sink=type(sink).__name__, error=type(e).__name__)

    async def status(self, status: TaskStatus, summary: str) -> None:
        await self.emit(TaskEventKind.status, summary, {"status": status.value})


class TaskRunner:
    def __init__(
        self,
        *,
        sandboxes: SandboxProvider,
        engine: AgentEngine,
        repo_sources: RepoSourceFactory,
        profiles: ProfileStore,
        sinks: Sequence[EventSink],
        artifacts: ArtifactStore,
        settings: Settings,
        clock: Clock | None = None,
        owner: str = "local",
        keep_sandbox: bool = False,
        model_access: ModelAccess | None = None,
        keep_live: bool = False,
        disk_check_s: float = DISK_CHECK_S,
        explain_after_s: Sequence[float] = EXPLAIN_AFTER_S,
        sandbox_env: Mapping[str, str] | None = None,
        no_room: Callable[[], ErrorInfo | None] | None = None,
        room_check_s: float = ROOM_CHECK_S,
    ) -> None:
        """``model_access`` (step 5): when given, the agent gets a per-task model-proxy token instead of the profile's
        key (D-16). ``sandbox_env``: more variables for the sandbox, which the agent can read (a user's own machine,
        ``--pass-env``). ``no_room`` says why the task must stop when the disk under it is almost full, whoever fills
        it (a user's own computer has other work to do); asked every ``room_check_s``."""
        self._no_room = no_room
        self._room_check_s = room_check_s
        self._sandbox_env = dict(sandbox_env or {})
        self._sandboxes = sandboxes
        self._engine = engine
        self._repo_sources = repo_sources
        self._profiles = profiles
        self._sinks = sinks
        self._artifacts = artifacts
        self._settings = settings
        self._clock = clock or SystemClock()
        self._owner = owner
        self._keep_sandbox = keep_sandbox
        # 1.9.0: keep the sandbox of a succeeded task whose agent shared a running app (cf-live). Only for a caller
        # that also stops it later (the worker); `cf run` and the evals destroy every sandbox as before.
        self._keep_live = keep_live
        self._model_access = model_access
        self._disk_check_s = disk_check_s
        self._explain_after_s = explain_after_s

    async def run(
        self,
        spec: TaskSpec,
        *,
        cancel: asyncio.Event | None = None,
        check_files: Mapping[str, str | bytes] | None = None,
        keep_sandbox: bool | None = None,
        first_seq: int = 1,
        check_env: Mapping[str, str] | None = None,
    ) -> RunResult:
        """Run one task. Never raises for task failures; they are in the result. Re-raises asyncio cancellation.

        ``check_files`` and ``spec.hidden_checks_dir`` are staged into the workdir after the diff, before the checks.
        ``keep_sandbox`` (debug only) defaults to the runner's setting. ``first_seq`` is the ``seq`` of the first event,
        so a retried run continues the task's numbering.
        """
        if first_seq < 1:
            raise ValueError("first_seq starts at 1")
        cancel = cancel or asyncio.Event()
        keep_sandbox = self._keep_sandbox if keep_sandbox is None else keep_sandbox
        started = self._clock.monotonic()
        emitter = _Emitter(spec.id, self._sinks, self._clock, first_seq)
        state = _RunState(
            checks_must_pass=spec.delivery.mode == "none" or spec.delivery.require_checks_pass,
            expects_answer=spec.expect == "answer",
        )
        files: dict[str, str | bytes] = dict(check_files or {})
        with log_context(task_id=spec.id):
            try:
                await self._keep(spec.id, "task.json", spec.model_dump(mode="json"))
                await self._execute(spec, state, emitter, cancel, files, dict(check_env or {}), first_seq)
            except _Cancelled:
                state.cancelled = True
            except CodeFactoryError as e:
                state.error = e.to_info()
                log.warning("task_failed", code=e.code)
            except asyncio.CancelledError:
                state.cancelled = True
                state.live = None  # nobody will know of it
                await to_its_end(self._cleanup(spec, state, emitter, keep_sandbox))
                raise
            except Exception:
                log.exception("task_crashed")
                state.error = ErrorInfo(code="internal_error", message="Something went wrong inside Code Factory.")
            try:
                await to_its_end(self._cleanup(spec, state, emitter, keep_sandbox))
                result = self._result(spec, state, started)
                await emitter.status(result.status, _final_summary(result))
                await self._keep(spec.id, "result.json", result.model_dump(mode="json"))
            except asyncio.CancelledError:
                if state.live is not None:  # kept for a user who will never hear of it: the task runs again
                    await to_its_end(self._sandboxes.destroy(state.live.sandbox_id))
                raise
            return result

    async def _keep(self, task_id: str, name: str, value: dict[str, Any] | str) -> None:
        """A record beside the work (the task, a check's output, the result, which is also returned): without it the
        work is no worse, so a full disk does not lose what was finished."""
        try:
            if isinstance(value, str):
                await self._artifacts.write_text(task_id, name, value)
            else:
                await self._artifacts.write_json(task_id, name, value)
        except Exception as e:
            log.error("artifact_not_written", artifact=name, error=type(e).__name__)

    # ----------------------------------------------------------------------------------------------- stages

    async def _execute(
        self,
        spec: TaskSpec,
        state: _RunState,
        emitter: _Emitter,
        cancel: asyncio.Event,
        check_files: Mapping[str, str | bytes],
        check_env: Mapping[str, str],
        first_seq: int,
    ) -> None:
        await emitter.status(TaskStatus.provisioning, "Starting a sandbox")
        state.profile = profile = self._profiles.get(spec.profile)
        limits = profile.limits.with_overrides(spec.limits)
        # Every step re-sends the history, so the step limit bounds cost; a question needs far fewer than a change.
        settings = self._settings
        if profile.engine == "native":
            cap = (
                settings.native_answer_max_iterations
                if spec.expect == "answer"
                else settings.native_change_max_iterations
            )
        else:
            cap = settings.answer_max_iterations if spec.expect == "answer" else settings.change_max_iterations
        if limits.max_iterations > cap:
            limits = limits.model_copy(update={"max_iterations": cap})
        sandbox_spec = sandbox_spec_for(
            settings,
            profile,
            ttl_seconds=limits.max_wall_seconds + 1800,
            cache_volume=cache_volume_for(spec) if keeps_package_caches(settings) else None,
        )
        if self._sandbox_env:
            sandbox_spec = sandbox_spec.model_copy(update={"env": {**self._sandbox_env, **sandbox_spec.env}})
        # Not raced against cancel: an interrupted create could leave a container nobody knows about.
        state.handle = await self._sandboxes.create(sandbox_spec, owner=self._owner, task_id=spec.id)
        state.limits = sandbox_spec
        state.limit_watch = asyncio.create_task(self._watch_limits(spec.id, state, state.handle, sandbox_spec))
        workdir = workdir_for(state.handle)
        with log_context(task_id=spec.id, sandbox_id=state.handle.id):
            await self._unless_cancelled(self._sandboxes.wait_ready(state.handle), cancel)

            await emitter.status(TaskStatus.preparing_repo, "Copying the repository in")
            endpoint: ModelEndpoint | None = None
            # Codex as the agent (D-42) talks to its own service with its login: no model proxy grant. Claude Code as
            # the agent (D-104) gets one, for the pass-through that holds the credential.
            grants = profile.engine == "beats" or (profile.native is not None and profile.native.cli == "claude")
            if self._model_access is not None and grants:
                state.model_granted = True  # set first: a grant interrupted half-way is still revoked
                endpoint = await self._model_access.grant(
                    task_id=spec.id, owner=self._owner, model=profile.model, budget_usd=limits.max_budget_usd
                )
                state.model_endpoint = endpoint
            state.opened = await self._engine.open(
                sandbox=state.handle,
                profile=profile,
                limits=limits,
                task_id=spec.id,
                workdir=workdir,
                model_endpoint=endpoint,
            )
            baseline = await self._unless_cancelled(
                self._repo_sources(spec.repo).materialize(state.opened.workspace, workdir=workdir), cancel
            )
            await exclude_build_output(state.opened.workspace)
            if not state.expects_answer:
                state.resume_note = await self._earlier_work(spec, state.opened.workspace, emitter, first_seq)
            if baseline.empty:
                await emitter.emit(
                    TaskEventKind.status,
                    f"The repository is empty: this task begins it, on {baseline.branch}",
                    {"stage": "empty_repository", "branch": baseline.branch},
                )
                state.resume_note = "\n\n".join(p for p in (state.resume_note, EMPTY_NOTE) if p)
            else:
                missing = await missing_parts(state.opened.workspace)
                state.resume_note = "\n\n".join(p for p in (state.resume_note, *missing) if p)
            work_branch = getattr(spec.repo, "work_branch", None)
            if work_branch and baseline.branch == work_branch:
                await emitter.emit(
                    TaskEventKind.status,
                    f"Continuing on the existing branch {work_branch}",
                    {"stage": "continuing", "branch": work_branch, "commit": baseline.baseline_sha},
                )
                note = continuing_note(work_branch, baseline.base_branch)
                state.resume_note = "\n\n".join(p for p in (state.resume_note, note) if p)

            await emitter.status(TaskStatus.running_agent, f"Agent working ({profile.model.model})")
            await self._run_agent(spec, state, emitter, cancel, limits, profile)
            # The agent is done: its model token ends now, before the checks run (agent-written code runs there).
            await self._revoke_model(spec, state)
            state.previews = await self._collect_previews(spec, state.opened.workspace)
            if not state.previews:
                # It can take minutes. Whoever stops the task waits for its change to be saved, which comes next.
                with contextlib.suppress(_Cancelled):
                    if await self._unless_cancelled(self._screenshot_live_app(state.opened.workspace, emitter), cancel):
                        state.previews = await self._collect_previews(spec, state.opened.workspace)
            if state.expects_answer:
                # A question: the answer is the result. No change is collected, checked or delivered. An app the agent
                # was asked to run (run_app, 1.9.0) stays running for the user like a change task's.
                if (
                    self._keep_live
                    and state.outcome is not None
                    and state.outcome.agent_finished
                    and not state.cancelled
                    and (state.outcome.summary or "").strip()
                ):
                    state.live = await self._find_live(state, state.opened.workspace, emitter)
                return

            ws = state.opened.workspace
            await emitter.emit(TaskEventKind.status, "Collecting changes", {"stage": "collecting"})
            diff = await collect_diff(ws, baseline.baseline_sha)
            # The agent's code, stored so it can be applied again (resume): only token-shaped values in added lines
            # are replaced, so the patch still applies.
            masked = await asyncio.to_thread(redact_patch, diff.patch)
            await self._artifacts.write_bytes(spec.id, DIFF_ARTIFACT, masked.encode("utf-8"))
            found = await find_keys(ws, baseline.baseline_sha, diff.tree, diff.stats.files, request=spec.prompt)
            keys = found.places
            state.diff_stats = diff.stats.model_copy(update={"keys": keys, "keys_unsearched": not found.complete})
            await emitter.emit(
                TaskEventKind.metric,
                _diff_summary(diff.stats, diff.truncated),
                {
                    "files_changed": diff.stats.files_changed,
                    "insertions": diff.stats.insertions,
                    "deletions": diff.stats.deletions,
                    "truncated": diff.truncated,
                },
            )
            if keys:
                await emitter.emit(
                    TaskEventKind.status,
                    f"The change seems to contain a key or password: {', '.join(keys[:5])}",
                    {"stage": "keys_in_change", "places": keys},
                )
            if not found.complete:
                await emitter.emit(
                    TaskEventKind.status,
                    "Not all of the change could be searched for keys and passwords",
                    {"stage": "keys_unsearched"},
                )

            # A question for the user (QUESTION:) is not a finished change: nothing is committed or checked.
            finished = (
                state.outcome is not None
                and state.outcome.agent_finished
                and not state.cancelled
                and question_for_user(state.outcome) is None
            )
            if finished and spec.delivery.mode != "none" and diff.stats.files_changed > 0:
                # Exactly the tree the diff was taken of; the checks run after this and must not add to it.
                await emitter.emit(TaskEventKind.status, "Committing the change", {"stage": "committing"})
                state.commit = await self._commit(spec, baseline, ws, diff.tree)

            if finished:
                await emitter.status(TaskStatus.checking, f"Running {len(spec.checks)} check(s)")
                files = dict(check_files)
                if spec.hidden_checks_dir:
                    files |= await asyncio.to_thread(read_hidden_checks, spec.hidden_checks_dir)
                await stage_check_files(ws, files)
                state.checks = []
                if check_env and self._settings.sandbox_network != "allowlist":
                    # Checks run code the agent wrote; with an open network it could send secrets anywhere.
                    await emitter.emit(
                        TaskEventKind.status,
                        "Workspace secrets were not given to the checks: they need CF_SANDBOX_NETWORK=allowlist",
                        {"stage": "secrets_withheld", "names": sorted(check_env)},
                    )
                    check_env = {}
                env_file = await write_check_env(ws, check_env) if check_env and spec.checks else None
                secrets = tuple(check_env.values())
                try:
                    await self._run_checks(spec, state, emitter, cancel, ws, env_file, secrets)
                finally:
                    if env_file is not None:
                        await remove_check_env(ws, env_file)

            if state.commit is not None and self._verdict(state)[0] is TaskStatus.succeeded:
                bundle = await bundle_change(
                    ws,
                    workdir=workdir,
                    base_sha=state.commit.base_sha,
                    branch=state.commit.branch,
                    expected_sha=state.commit.commit_sha,  # the checks may not alter what the user approves
                )
                await self._artifacts.write_bytes(spec.id, BUNDLE_ARTIFACT, bundle)
                state.delivery = state.commit
                await emitter.emit(
                    TaskEventKind.status,
                    f"Change committed on {state.commit.branch}",
                    {"stage": "committed", "branch": state.commit.branch, "commit": state.commit.commit_sha},
                )

            # After the checks (a build can upset a running dev server; --ensure starts it again).
            if self._keep_live and self._verdict(state)[0] is TaskStatus.succeeded:
                state.live = await self._find_live(state, ws, emitter)

    async def _earlier_work(self, spec: TaskSpec, ws: AgentWorkspace, emitter: _Emitter, first_seq: int) -> str:
        """What was done before: by this very task, when it started already and was interrupted (its worker restarted,
        the computer it ran on lost its connection), else by the attempt it is to resume. The interrupted start's work
        contains the resumed one's."""
        if first_seq > 1 and (patch := await self._saved_work(spec.id)):
            note = await self._resume(spec.id, patch, ws, emitter, INTERRUPTED)
            if note:
                return note
        if spec.resume_from:
            return await self._resume(
                spec.resume_from, await self._saved_work(spec.resume_from), ws, emitter, STOPPED_EARLY
            )
        return ""

    async def _saved_work(self, task_id: str) -> str:
        try:
            return (await self._artifacts.read_bytes(task_id, DIFF_ARTIFACT)).decode("utf-8")
        except Exception:
            return ""

    async def _resume(self, previous: str, patch: str, ws: AgentWorkspace, emitter: _Emitter, why: str) -> str:
        """Puts an earlier attempt's saved work into the fresh checkout; returns what to tell the agent ("" when the
        task starts fresh because there was nothing usable)."""
        await emitter.emit(TaskEventKind.status, "Restoring the earlier attempt's work", {"stage": "resuming"})
        applied = await apply_previous_work(ws, patch) if patch else None
        if applied is None or not applied.files:
            await emitter.emit(
                TaskEventKind.status,
                "The earlier attempt's work could not be restored; starting fresh",
                {"stage": "resume_skipped"},
            )
            return ""
        shown = ", ".join(applied.files[:30]) + (
            f" and {len(applied.files) - 30} more" if len(applied.files) > 30 else ""
        )
        conflicts = (
            f"; {len(applied.conflicts)} file(s) changed on the branch since, to merge" if applied.conflicts else ""
        )
        await emitter.emit(
            TaskEventKind.status,
            f"Continuing from the earlier attempt: {len(applied.files)} file(s) already done{conflicts}",
            {
                "stage": "resumed",
                "files": applied.files[:200],
                "three_way": applied.three_way,
                "conflicts": applied.conflicts[:200],
            },
        )
        note = (
            f"{why} Its work is already in the working tree: {shown}. Do not start over: first "
            "check what is there and whether it works, then finish what is missing, fix what is broken, and verify."
        )
        if applied.conflicts:
            listed = ", ".join(applied.conflicts[:30]) + (" and more" if len(applied.conflicts) > 30 else "")
            note += (
                f"\n\nThe branch changed since that attempt, on some of the same lines. These files still have git "
                f"conflict markers (<<<<<<<, =======, >>>>>>>) to resolve first: {listed}. In each, keep both sides' "
                "intent: the branch's newer changes (for example a rename) and the earlier attempt's work. Remove "
                "every marker, then make sure the build passes."
            )
        failed = await self._failed_checks(previous)
        return f"{note}\n\n{failed}" if failed else note

    async def _failed_checks(self, previous: str) -> str:
        """The earlier attempt's failed checks with their output, when that is why it failed (review finding: a
        resumed task was never told which check failed, so it tended to fail the same way)."""
        try:
            earlier = RunResult.model_validate_json(await self._artifacts.read_bytes(previous, "result.json"))
        except Exception:
            return ""
        if earlier.error is None or earlier.error.code != "checks_failed":
            return ""
        parts = [
            f"- `{c.command}` ({'timed out' if c.timed_out else f'exit {c.exit_code}'}):\n"
            f"```\n{c.output_tail[-FAILED_CHECK_TAIL_CHARS:].strip()}\n```"
            for c in earlier.checks
            if not c.passed and HIDDEN_CHECKS_DIRNAME not in c.command
        ]
        if not parts:
            return ""
        return "It failed because these checks failed after it finished. Make them pass:\n" + "\n".join(parts)

    async def _collect_previews(self, spec: TaskSpec, ws: AgentWorkspace) -> list[str]:
        """The screenshots the agent took last of the UI it built (cf-preview), kept with the task so the user sees
        them. Never fails the run: previews are a view of the work, not part of it."""
        try:
            # Chosen in the sandbox: only regular files (not a symlink out of the folder, not a directory) within the
            # size limit, newest first, so nothing big is ever copied out.
            previews_dir = f"{_root_of(ws)}/{PREVIEWS_NAME}"
            listed = await ws.execute(
                f"cd {shlex.quote(previews_dir)} 2>/dev/null && ls -1t "
                "| grep -E '^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\\.(jpg|jpeg|png)$' "
                f'| while IFS= read -r n; do [ -f "$n" ] && [ ! -L "$n" ] '
                f'&& [ "$(wc -c < "$n")" -le {PREVIEW_MAX_BYTES} ] && echo "$n"; done | head -n {PREVIEWS_MAX}',
                timeout_s=30,
            )
            names = [n.strip() for n in listed.stdout.splitlines() if n.strip()]
        except Exception as error:
            log.warning("previews_not_collected", error=type(error).__name__)
            return []
        kept: list[str] = []
        for name in names:
            try:  # one file going wrong costs that file, not the others
                data = await ws.download(f"{previews_dir}/{name}")
                if not data or len(data) > PREVIEW_MAX_BYTES or not data.startswith((b"\xff\xd8", b"\x89PNG")):
                    continue
                await self._artifacts.write_bytes(spec.id, f"{PREVIEWS_ARTIFACT_DIR}/{name}", data)
                kept.append(name)
            except Exception as error:
                log.warning("preview_not_collected", error=type(error).__name__)
        return sorted(kept)

    async def _screenshot_live_app(self, ws: AgentWorkspace, emitter: _Emitter) -> bool:
        """The agent left an app running (cf-live) but took no screenshots of it (Codex often did not): Code Factory
        takes them itself, so the user sees the result with the task. True when it did. Never fails the run."""
        try:
            state_file = shlex.quote(f"{_root_of(ws)}/{LIVE_STATE_NAME}")
            out = await ws.execute(
                f"test -f {state_file} && command -v cf-live >/dev/null 2>&1 && cf-live --ensure --json",
                timeout_s=LIVE_ENSURE_TIMEOUT_S,
            )
            line = next((ln for ln in reversed(out.stdout.splitlines()) if ln.startswith("{")), "")
            report = cast(dict[str, Any], parse_json(line)) if line else {}
            port = report.get("port")
            if report.get("ok") is not True or not isinstance(port, int) or not 0 < port < 65536:
                return False
            shot = await ws.execute(f"cf-preview http://localhost:{port} --name app", timeout_s=180)
        except Exception as error:
            log.warning("auto_preview_failed", error=type(error).__name__)
            return False
        if shot.timed_out:
            return False
        await emitter.emit(
            TaskEventKind.status,
            "Took screenshots of the running app (the agent took none)",
            {"stage": "auto_previews", "port": port},
        )
        return True

    async def _find_live(self, state: _RunState, ws: AgentWorkspace, emitter: _Emitter) -> LiveApp | None:
        """The web app the agent shared with ``cf-live``, running (started again if it stopped when the agent's
        terminal closed or a check rebuilt it), and where this host reaches it. Never fails the run: a live app is a
        way to look at the work, not part of it."""
        handle = state.handle
        if handle is None:
            return None
        try:
            out = await ws.execute(
                "command -v cf-live >/dev/null 2>&1 && cf-live --ensure --json", timeout_s=LIVE_ENSURE_TIMEOUT_S
            )
            line = next((ln for ln in reversed(out.stdout.splitlines()) if ln.startswith("{")), "")
            report = cast(dict[str, Any], parse_json(line)) if line else {}
            if report.get("ok") is not True:
                reason = str(report.get("reason") or "")
                if reason and reason != "nothing shared":
                    await emitter.emit(
                        TaskEventKind.status,
                        f"The app the agent shared is not running: {printable(reason)[:200]}",
                        {"stage": "live_failed"},
                    )
                return None
            url = await self._sandboxes.live_url(handle.id)
            if not url:
                return None
            title = " ".join(printable(str(report.get("title") or "")).split())[:80] or "App"
            app = LiveApp(port=int(report["port"]), title=title, sandbox_id=handle.id, upstream_url=url)
        except Exception as error:
            log.warning("live_app_not_found", error=type(error).__name__)
            return None
        await emitter.emit(
            TaskEventKind.status,
            f'"{app.title}" is running for you to open (port {app.port})',
            {"stage": "live", "port": app.port, "title": app.title},
        )
        return app

    async def _commit(self, spec: TaskSpec, baseline: RepoBaseline, ws: AgentWorkspace, tree: str) -> DeliveryResult:
        delivery = spec.delivery
        base_branch = baseline.branch or getattr(spec.repo, "base_branch", None)
        if not base_branch:
            raise RepoError("delivery_failed", "The repository's base branch is not known.")
        said = delivery.public_note or spec.prompt  # what GitHub will see
        branch = delivery.branch or default_branch(said, spec.id)
        # The clone started from this very branch (a pull request's branch the task continues on, or the base branch
        # the user asked to push straight to): the commit goes on top of it (contracts 1.7.0).
        updates_existing = baseline.branch is not None and branch == baseline.branch
        merge_parent = None
        if baseline.base_tip is not None:
            # The agent merged the pull request's base (origin/<base>): the commit keeps it as its second parent.
            merge_parent = await merged_parent(
                ws, workdir=ws.workdir, base_sha=baseline.baseline_sha, merge_from=baseline.base_tip
            )
        commit_sha = await commit_change(
            ws,
            workdir=ws.workdir,
            branch=branch,
            message=mask_keys(delivery.commit_message or "", said_in=spec.prompt)
            or default_commit_message(said, spec.id),
            base_sha=baseline.baseline_sha,
            merge_parent=merge_parent,
            tree=tree,
        )
        return DeliveryResult(
            branch=branch,
            base_branch=base_branch,
            base_sha=baseline.baseline_sha,
            commit_sha=commit_sha,
            bundle_artifact=BUNDLE_ARTIFACT,
            updates_existing=updates_existing,
        )

    async def _run_checks(
        self,
        spec: TaskSpec,
        state: _RunState,
        emitter: _Emitter,
        cancel: asyncio.Event,
        ws: AgentWorkspace,
        env_file: str | None,
        secrets: tuple[str, ...],
    ) -> None:
        checks: list[CheckResult] = state.checks if state.checks is not None else []
        state.checks = checks
        for n, command in enumerate(spec.checks, start=1):
            if cancel.is_set():
                state.cancelled = True
                break
            result, output = await run_check(ws, command, env_file=env_file, secrets=secrets)
            checks.append(result)
            await self._keep(spec.id, f"checks/{n}.log", f"$ {command}\n{output}")
            verdict = "timed out" if result.timed_out else f"exit {result.exit_code}"
            await emitter.emit(
                TaskEventKind.check,
                f"{command} · {verdict}",
                {"command": command, "exit_code": result.exit_code, "passed": result.passed},
            )

    async def _run_agent(
        self,
        spec: TaskSpec,
        state: _RunState,
        emitter: _Emitter,
        cancel: asyncio.Event,
        limits: Limits,
        profile: AgentProfile,
    ) -> None:
        if state.opened is None:
            raise RuntimeError("agent not opened")
        session = state.opened.session
        checks = checks_note(spec.checks) if spec.expect != "answer" else ""
        commands = None if spec.expect == "answer" else await self._commands(state.opened.workspace)
        prompt = render_task_prompt(
            prompt=spec.prompt,
            workdir=state.opened.workspace.workdir,
            prompt_additions="\n\n".join(p for p in (profile.prompt_additions.strip(), checks, state.resume_note) if p),
            expect=spec.expect,
            max_steps=limits.max_iterations,
            commands=commands,
        )
        if cancel.is_set():
            raise _Cancelled
        state.agent_started_at = self._clock.monotonic()
        await session.start(
            prompt=prompt,
            wrap_up=ANSWER_WRAP_UP if spec.expect == "answer" else CHANGE_WRAP_UP,
            require_finish=spec.expect != "answer",
        )
        pump = asyncio.create_task(self._pump(session, emitter))
        waiter = asyncio.create_task(session.wait())
        stop = asyncio.create_task(cancel.wait())
        gone = asyncio.create_task(state.is_stopped.wait())
        try:
            done, _ = await asyncio.wait(
                {waiter, stop, gone}, timeout=limits.max_wall_seconds, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter not in done:
                if gone in done:
                    code = state.stopped.code if state.stopped is not None else ""
                    text, stage = STOPPED_EVENTS.get(code, STOPPED_EVENTS["sandbox_stopped"])
                    await emitter.emit(TaskEventKind.status, text, {"stage": stage})
                elif stop in done:
                    state.cancelled = True
                    await emitter.emit(TaskEventKind.status, "Stopping the agent", {"stage": "cancelling"})
                else:
                    state.timed_out = True
                    await emitter.emit(
                        TaskEventKind.status, "Time limit reached; stopping the agent", {"stage": "timeout"}
                    )
                await session.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(waiter), CANCEL_GRACE_S)
                except TimeoutError:
                    log.warning("agent_did_not_stop_in_time")
            if waiter.done() and not waiter.cancelled():
                state.outcome = unfinished_by_agent(
                    unfinished_at_step_limit(waiter.result(), expects_answer=state.expects_answer),
                    expects_answer=state.expects_answer,
                )
        finally:
            state.agent_ended_at = self._clock.monotonic()
            stop.cancel()
            gone.cancel()
            if not waiter.done():
                # Reached when this task itself is cancelled: stop the agent first, so its event stream ends now
                # instead of after EVENT_DRAIN_S.
                with contextlib.suppress(Exception):
                    await asyncio.shield(session.cancel())
                waiter.cancel()
            try:  # a cancellation that comes now is not ours to swallow
                await asyncio.wait({pump}, timeout=EVENT_DRAIN_S)
            finally:
                pump.cancel()
        if state.stopped is not None:
            raise SandboxError(state.stopped.code, state.stopped.message)  # it is gone: nothing to collect

    async def _commands(self, ws: AgentWorkspace) -> set[str]:
        """What the prompt may tell the agent to use: an image of the user's own, or their computer (a machine in host
        mode), has not all that Code Factory's image has."""
        names = {*TOOLS, *PROGRAMS}
        try:
            found = await ws.execute(
                f'for c in {" ".join(sorted(names))}; do command -v "$c" >/dev/null 2>&1 && echo "$c"; done; true',
                timeout_s=30,
            )
            there = names & set(found.stdout.split()) if found.exit_code == 0 else names
        except Exception as e:  # not worth a task: as in the image
            log.warning("commands_not_listed", error=type(e).__name__)
            there = names
        return there | {KEPT} if self._keep_live else there

    async def _pump(self, session: AgentSession, emitter: _Emitter) -> None:
        try:
            async for ev in session.events():
                await emitter.step(ev)
        except Exception as e:
            log.warning("event_pump_failed", error=type(e).__name__)

    async def _watch_limits(self, task_id: str, state: _RunState, handle: SandboxHandle, limits: SandboxSpec) -> None:
        """Notice a sandbox that is over a limit, or gone, while the agent works. One that has written more than it may
        is removed (D-46): everything it has not finished then fails at once, and the disk is free again for the other
        tasks. Its package cache, which counts, goes too."""
        sandbox_id = handle.id
        for turn in itertools.count():
            stopped = await self._room_runs_out(self._disk_check_s)
            if stopped is None:
                # The cache is measured less often: it takes longer.
                stopped = await self._why_stopped(state, sandbox_id, limits, with_cache=turn % DISK_CACHE_EVERY == 0)
            if stopped is None:
                continue
            log.warning(stopped.code, sandbox_id=sandbox_id[:12])
            state.stopped = stopped
            if state.opened is not None:
                state.opened.workspace.disconnect()  # nothing waits for its answers any more
            state.is_stopped.set()
            await self._keep_log(task_id, handle)
            try:
                await self._sandboxes.destroy(sandbox_id)
            except Exception as e:
                log.error("sandbox_destroy_failed", sandbox_id=sandbox_id, error=type(e).__name__)
                continue
            return

    async def _room_runs_out(self, within_s: float) -> ErrorInfo | None:
        """Wait this long, or until the disk is almost full."""
        if self._no_room is None:
            await asyncio.sleep(within_s)
            return None
        until = time.monotonic() + within_s
        while True:
            if (full := await asyncio.to_thread(self._no_room)) is not None:
                return full
            left = until - time.monotonic()
            if left <= 0:
                return None
            await asyncio.sleep(min(left, self._room_check_s))

    async def _why_stopped(
        self, state: _RunState, sandbox_id: str, limits: SandboxSpec, *, with_cache: bool
    ) -> ErrorInfo | None:
        """Why the sandbox ended or must end; None while all is well, or when it cannot be told now."""
        try:
            by = await self._sandboxes.stopped_by(sandbox_id)
            if by is not None:
                return _stopped_error(by, limits)
            used = await self._sandboxes.disk_used(sandbox_id, with_cache=with_cache)
        except Exception as e:
            log.warning("sandbox_limits_unknown", error=type(e).__name__)
            return None
        if used is None:
            return None  # kept to its limit by something else, which ``stopped_by`` then tells
        if used.cache is not None:
            state.cache_bytes = used.cache
        written = used.written + state.cache_bytes
        return _stopped_error("disk", limits) if written > limits.disk_mb * MIB else None

    async def _explain_failure(self, state: _RunState, sandbox_id: str) -> None:
        """A run that failed because its sandbox ended says so, not that a connection was lost. The watch may not have
        looked since, and the provider may learn of it a moment after the connection broke."""
        if state.limits is None or state.stopped is not None or state.cancelled:
            return
        outcome = state.outcome
        failure = state.error or (outcome.error if outcome is not None else None)
        if failure is None and outcome is not None and all(c.passed for c in state.checks or []):
            return
        # Only a failure that may be a lost connection is worth a second look.
        maybe_lost = (
            state.error is not None or outcome is None or (failure is not None and failure.code == "agent_error")
        )
        for wait_s in self._explain_after_s if maybe_lost else self._explain_after_s[:1]:
            await asyncio.sleep(wait_s)
            try:
                state.stopped = await asyncio.wait_for(
                    self._why_stopped(state, sandbox_id, state.limits, with_cache=True), 30
                )
            except TimeoutError:
                return
            if state.stopped is not None:
                log.warning(state.stopped.code, sandbox_id=sandbox_id[:12])
                return

    async def _unless_cancelled(self, work: Awaitable[T], cancel: asyncio.Event) -> T:
        if cancel.is_set():
            if asyncio.iscoroutine(work):
                work.close()
            raise _Cancelled
        task: asyncio.Future[T] = asyncio.ensure_future(work)
        stop = asyncio.create_task(cancel.wait())
        try:
            done, _ = await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            raise _Cancelled
        finally:
            stop.cancel()

    # ----------------------------------------------------------------------------------------------- cleanup

    async def _revoke_model(self, spec: TaskSpec, state: _RunState) -> None:
        """End this run's model token (only this run's: a newer run of the same task keeps its own). Idempotent."""
        if state.model_granted and self._model_access is not None:
            state.model_granted = False
            key = state.model_endpoint.api_key if state.model_endpoint is not None else None
            try:
                await self._model_access.revoke(spec.id, api_key=key)
            except Exception as e:
                log.error("model_revoke_failed", error=type(e).__name__)

    async def _keep_log(self, task_id: str, handle: SandboxHandle) -> None:
        try:
            text = await self._sandboxes.logs(handle.id, tail=SANDBOX_LOG_TAIL)
            session_key = handle.session_key.get_secret_value()
            if session_key:  # whatever the provider's redaction missed, this sandbox's own key never reaches disk
                text = text.replace(session_key, REDACTED)
            await self._artifacts.write_text(task_id, "sandbox.log", text)
        except Exception as e:
            log.warning("sandbox_logs_failed", error=type(e).__name__)

    async def _cleanup(self, spec: TaskSpec, state: _RunState, emitter: _Emitter, keep_sandbox: bool) -> None:
        """Close the session, keep the sandbox log, destroy the sandbox. Each step is independent of the others."""
        if state.opened is not None:
            try:
                await state.opened.session.close()
            except Exception as e:
                log.warning("session_close_failed", error=type(e).__name__)
        await self._revoke_model(spec, state)
        if state.limit_watch is not None:
            state.limit_watch.cancel()
            await asyncio.wait({state.limit_watch})
        handle, state.handle = state.handle, None  # cleanup runs at most once per sandbox
        if handle is None:
            return
        await self._explain_failure(state, handle.id)
        if state.stopped is None or not state.is_stopped.is_set():  # else the watch kept it, and removed the sandbox
            await self._keep_log(spec.id, handle)
        if keep_sandbox:
            log.warning("sandbox_kept", sandbox_id=handle.id, url=handle.url)
            return
        if state.live is not None and state.live.sandbox_id == handle.id:
            # The agent's app stays up for the user (1.9.0). The model's access is already revoked; whoever keeps the
            # live app (the worker) removes the sandbox when it expires, and the reaper at the sandbox's TTL anyway.
            log.info("sandbox_kept_live", sandbox_id=handle.id[:12], port=state.live.port)
            return
        try:
            await self._sandboxes.destroy(handle.id)
        except Exception as e:
            log.error("sandbox_destroy_failed", sandbox_id=handle.id, error=type(e).__name__)
            await emitter.emit(
                TaskEventKind.error,
                "Could not remove the sandbox; it will be cleaned up later.",
                {"sandbox_id": handle.id},
            )
            return
        cache = cache_volume_for(spec)
        if cache is not None and state.cache_bytes > self._settings.sandbox_disk_mb * MIB // 2:
            # Half the limit of the next task gone before it starts: better one slow install.
            try:
                await self._sandboxes.drop_cache(cache)
            except Exception as e:
                log.warning("package_cache_not_dropped", error=type(e).__name__)

    # ----------------------------------------------------------------------------------------------- result

    def _result(self, spec: TaskSpec, state: _RunState, started: float) -> RunResult:
        status, error = self._verdict(state)
        outcome = state.outcome
        agent_s = 0.0
        if state.agent_started_at is not None:
            agent_s = (state.agent_ended_at or self._clock.monotonic()) - state.agent_started_at
        model = state.profile.model.model if state.profile else (outcome.model if outcome else "unknown")
        metrics = RunMetrics(
            duration_s=round(self._clock.monotonic() - started, 3),
            agent_duration_s=round(agent_s, 3),
            iterations=outcome.iterations if outcome else None,
            prompt_tokens=outcome.prompt_tokens if outcome else None,
            completion_tokens=outcome.completion_tokens if outcome else None,
            cost_usd=outcome.cost_usd if outcome else None,
            model=model,
        )
        return RunResult(
            task_id=spec.id,
            status=status,
            agent_finished=bool(outcome and outcome.agent_finished),
            summary=outcome.summary if outcome else None,
            diff_stats=state.diff_stats,
            checks=state.checks or [],
            metrics=metrics,
            error=error,
            artifacts_path=self._artifacts.location(spec.id),
            delivery=state.delivery if status is TaskStatus.succeeded else None,
            previews=state.previews,
            live=state.live,
        )

    @staticmethod
    def _verdict(state: _RunState) -> tuple[TaskStatus, ErrorInfo | None]:
        if state.cancelled:
            return TaskStatus.cancelled, ErrorInfo(code="cancelled", message="The task was stopped.")
        if state.stopped is not None:  # whatever else then went wrong went wrong because of it
            return TaskStatus.failed, state.stopped
        if state.timed_out:
            return TaskStatus.timed_out, ErrorInfo(code="timed_out", message="The agent ran out of time.")
        if state.error is not None:
            return TaskStatus.failed, state.error
        outcome = state.outcome
        if outcome is None:
            return TaskStatus.failed, ErrorInfo(code="agent_error", message="The agent did not report an outcome.")
        if outcome.kind in _LIMIT_STATUS:
            return _LIMIT_STATUS[outcome.kind], outcome.error
        if not outcome.agent_finished:
            return TaskStatus.failed, outcome.error or ErrorInfo(code="agent_error", message="The agent stopped early.")
        question = None if state.expects_answer else question_for_user(outcome)
        if question is not None:
            # The task needs a fact only the user has (harness eval R1): ask, deliver nothing. Saved work is kept.
            return TaskStatus.failed, ErrorInfo(code=NEEDS_INPUT, message=question[:QUESTION_MAX_CHARS])
        if state.expects_answer:
            # A question about the code: the answer is the result. Any stray edit is ignored and never delivered.
            if not (outcome.summary or "").strip():
                return TaskStatus.failed, ErrorInfo(code="no_answer", message="The agent finished without an answer.")
            return TaskStatus.succeeded, None
        if state.diff_stats is None or state.diff_stats.files_changed == 0:
            return TaskStatus.failed, ErrorInfo(
                code="no_changes", message="The agent finished without changing anything."
            )
        failed = [c for c in state.checks or [] if not c.passed]
        if failed and state.checks_must_pass:
            return TaskStatus.failed, ErrorInfo(
                code="checks_failed", message=f"{len(failed)} check(s) failed: {failed[0].command}"
            )
        return TaskStatus.succeeded, None


def _stopped_error(by: StoppedBy, limits: SandboxSpec) -> ErrorInfo:
    if by == "disk":
        return ErrorInfo(
            code="sandbox_disk_limit",
            message=f"The task wrote more than {_gb(limits.disk_mb)} GB to disk, the most one task may, so it was "
            "stopped. Usually a command writes without end.",
        )
    if by == "memory":
        return ErrorInfo(
            code="sandbox_memory_limit",
            message=f"The task used more than {_gb(limits.memory_mb)} GB of memory, the most one task may, so it was "
            "stopped. Usually a build or a test run needs less at once: fewer workers, or one part at a time.",
        )
    return ErrorInfo(
        code="sandbox_stopped",
        message="The task's sandbox stopped before the work was done: the server it ran on restarted or ran short of "
        "room, or a command in it ended it. Start the task again.",
    )


NEEDS_INPUT = "needs_input"
QUESTION_PREFIX = "QUESTION:"
QUESTION_MAX_CHARS = 1000


def _after_marker(text: str | None, prefix: str) -> str | None:
    """What follows a finish marker such as ``INCOMPLETE:`` at the start of ``text``, else None. Any case, and the
    markdown models put around it (``**INCOMPLETE:**``, `` `INCOMPLETE:` ``, ``## INCOMPLETE:``, ``INCOMPLETE :``)."""
    word = re.escape(prefix.rstrip(":"))
    found = re.match(rf"[\s>#*_`]*{word}[\s*_`]*:[\s*_`]*", text or "", re.IGNORECASE)
    return None if found is None else (text or "")[found.end() :].strip()


def question_for_user(outcome: AgentOutcome) -> str | None:
    """The agent's question when it finished by asking the user (its summary starts with ``QUESTION:``), else None."""
    if not outcome.agent_finished:
        return None
    return _after_marker(outcome.summary, QUESTION_PREFIX) or None


STEP_LIMIT_UNFINISHED = (
    "The step limit was reached before the work was finished. The work so far is saved and can be resumed."
)


def _gb(mb: int) -> str:
    return f"{mb / 1024:.1f}".removesuffix(".0")


def cache_volume_for(spec: TaskSpec) -> str | None:
    """The package cache volume (1.9.0): one per Superfill user and repository, named by a hash of both. Never shared
    between users, nor between one user's repositories: the code of a repository can write to it, and what a hostile
    one left there would be installed in the next. Only GitHub tasks have a user; local runs (`cf run`, the evals)
    get none."""
    if not isinstance(spec.repo, GitHubRepoSource) or not spec.repo.user_id:
        return None
    whose = f"{spec.repo.user_id}\n{spec.repo.repository.lower()}"
    return "cf-cache-" + hashlib.sha256(whose.encode()).hexdigest()[:16]


def unfinished_at_step_limit(outcome: AgentOutcome, *, expects_answer: bool) -> AgentOutcome:
    """A change the agent "finished" only in the step-limit wrap-up is unfinished work: it is not committed, checked
    or delivered, the task fails with ``max_iterations`` (resumable from the saved diff) and the agent's report stays
    the summary. A question's wrap-up answer is a real answer and is kept as it is."""
    if not outcome.wrapped_up or expects_answer or outcome.kind is not OutcomeKind.finished:
        return outcome
    return dataclasses.replace(
        outcome,
        kind=OutcomeKind.max_iterations,
        error=ErrorInfo(code="max_iterations", message=STEP_LIMIT_UNFINISHED),
    )


INCOMPLETE = "incomplete"
INCOMPLETE_PREFIX = "INCOMPLETE:"


def unfinished_by_agent(outcome: AgentOutcome, *, expects_answer: bool) -> AgentOutcome:
    """A change the agent itself reports as not done (its finish message starts with ``INCOMPLETE:``) is handled
    like unfinished work at the step limit: not committed, checked or delivered, failed with ``incomplete``,
    resumable from the saved diff, the agent's report kept as the summary. Harness eval P5: on its last step the agent
    called finish with "npm test fails and npm run build did not run", and the change was offered for push."""
    if expects_answer or outcome.kind is not OutcomeKind.finished:
        return outcome
    reason = _after_marker(outcome.summary, INCOMPLETE_PREFIX)
    if reason is None:
        return outcome
    return dataclasses.replace(
        outcome,
        kind=OutcomeKind.max_iterations,
        summary=reason or (outcome.summary or "").strip(),
        error=ErrorInfo(
            code=INCOMPLETE,
            message="The agent reported the work as not finished. The work so far is saved and can be resumed.",
        ),
    )


FAILED_CHECK_TAIL_CHARS = 1500


def checks_note(checks: Sequence[str]) -> str:
    """Tells the agent the task's checks (review finding: it was never told them, so a check it did not think of
    failed after it finished, with no chance to fix it). Hidden benchmark checks stay hidden."""
    shown = [c for c in checks if HIDDEN_CHECKS_DIRNAME not in c]
    if not shown:
        return ""
    return (
        "These commands must pass. They run in the repository after you finish and the task fails if any of them "
        "fails, so run them yourself before you finish and fix what fails:\n" + "\n".join(f"- `{c}`" for c in shown)
    )


def _diff_summary(stats: DiffStats, truncated: bool) -> str:
    text = f"{stats.files_changed} file(s) changed, +{stats.insertions} -{stats.deletions}"
    return text + " (diff truncated)" if truncated else text


def _final_summary(result: RunResult) -> str:
    if result.status is TaskStatus.succeeded:
        return "Succeeded"
    reason = result.error.message if result.error else result.status.value
    return f"{result.status.value.replace('_', ' ').capitalize()}: {reason}"

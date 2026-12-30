"""The OpenHands adapter: drives the beats agent-server inside a sandbox (D-2).

Threading model (D-7). The SDK is synchronous and delivers events on its own WebSocket thread. Every blocking SDK
call here runs through ``asyncio.to_thread``; the run itself runs on one dedicated thread. Events cross into asyncio
with ``loop.call_soon_threadsafe``. Findings from the M5a spike that shape this file:

- ``RemoteConversation.run()`` returns normally when the conversation is paused, and raises ``ConversationRunError``
  carrying a ``ConversationErrorEvent`` (codes ``MaxBudgetReached``, ``MaxIterationsReached``) for run limits.
- ``pause()`` only takes effect between steps (it waited 53 s for a ``sleep 60``). ``interrupt()`` stops at once and
  kills the running command, so ``cancel()`` uses ``interrupt()``.
- The SDK masks API keys in event dumps; we still pass every raw record through ``redact_record``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import tempfile
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")  # the SDK prints a banner on import otherwise

import httpx
from openhands.sdk import Agent, Conversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.workspace.remote.base import RemoteWorkspace

from codefactory.agent.bounded import bound_client, cut_off, let_go_of_events, run_command
from codefactory.agent.llm import build_agent, build_llm
from codefactory.agent.mapping import agent_reply, finish_message, is_agent_step, map_record, slim_raw
from codefactory.agent.types import (
    AgentEvent,
    AgentOutcome,
    CommandResult,
    ModelEndpoint,
    OpenedAgent,
    OutcomeKind,
    as_count,
)
from codefactory.contracts import AgentProfile, ErrorInfo, Limits, SandboxHandle
from codefactory.core import (
    AgentError,
    Clock,
    ConfigError,
    SystemClock,
    get_logger,
    lookup_env,
    lookup_secret,
    redact_record,
    redact_text,
)
from codefactory.core.event_limits import MAX_EVENTS_PER_RUN

log = get_logger(__name__)


def _quiet_sdk_logging() -> None:
    """The SDK logs every step at INFO through a handler on the root logger, which would interleave with the
    console view. Its own loggers drop to WARNING; ours are untouched. ``LOG_LEVEL=DEBUG`` keeps them verbose."""
    if os.environ.get("LOG_LEVEL", "").upper() == "DEBUG":
        return
    for name in [n for n in logging.root.manager.loggerDict if n == "openhands" or n.startswith("openhands.")]:
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("openhands").setLevel(logging.WARNING)
    # The SDK's setup also sets the root logger and every logger that existed at import to INFO. That turns on
    # SQLAlchemy's statement log (every query, with parameters) and httpx's request log in the worker. Undo it;
    # Code Factory's own logs go through structlog and are unaffected.
    logging.root.setLevel(logging.WARNING)
    for name in ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.engine.Engine", "sqlalchemy.pool", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


_quiet_sdk_logging()

SDK_DIST = "openhands-sdk"
# How long close() waits for the run thread after interrupting it, before giving up on it (it is a daemon thread
# and its own timeout bounds it; the sandbox is destroyed by the runner either way).
CLOSE_JOIN_SECONDS = 15.0
# Extra time the SDK's own blocking wait gets beyond the task's wall limit. The runner enforces the wall limit; this
# only guarantees the run thread ends even if the runner never cancels.
RUN_TIMEOUT_MARGIN_SECONDS = 300.0

_LIMIT_CODES = {
    "MaxBudgetReached": OutcomeKind.budget_exceeded,
    "MaxIterationsReached": OutcomeKind.max_iterations,
}
# Steps the agent gets after the wrap-up message (step limit reached, "answer now"). Past this it is interrupted.
WRAP_UP_STEPS = 3
# A model response that carries more actions than this is a runaway (harness eval: one reply repeated the same
# command 146 times and every copy ran). The agent is stopped, told to take one step at a time, and continues once;
# a second runaway ends the run with runaway_actions.
MAX_ACTIONS_PER_RESPONSE = 20
ONE_STEP_AT_A_TIME = (
    "Your last reply asked for too many commands at once (many of them the same), so they were stopped. Work one "
    "step at a time: run a command, read its result, then decide the next one."
)
# A finish in the same model response as other actions was written before their results were seen (harness eval:
# seven calls ending in finish, two file creations failed, the summary claimed "all tests pass"). The agent gets one
# more run, of at most CHECK_STEPS steps, to look at the results, fix what failed and finish again.
CHECK_STEPS = 15
CHECK_RESULTS = (
    "You called the finish tool in the same step as other commands, so you have not seen their results yet. Read "
    "those results now. If anything failed, fix it and verify. Then call the finish tool again, on its own, with a "
    "summary that matches what actually happened."
)

# A change task whose run ended on a plain reply, without the finish tool (review finding): models stop mid-task
# with "Now I'll update the tests." and no tool call, and the ACP bridge returns a reply it could not use as plain
# text; both used to count as a clean finish. The agent gets one reminder, with the steps it has left (at least
# NO_FINISH_MIN_STEPS); after that a plain reply is taken at its word, as before (some models never call finish).
NO_FINISH_MIN_STEPS = 10
NO_FINISH = (
    "Your last reply had no tool call, so nothing ran and the task is not finished. If the change is complete and "
    "verified, call the finish tool with your summary. If not, continue working on it, one step at a time."
)

# The agent-server is in the sandbox, where the agent can take its place and send events without end. A run that reports
# this many is ended (its sandbox is then destroyed).
MAX_SDK_EVENTS = MAX_EVENTS_PER_RUN

# Model errors the SDK reports (its LLM exception class names), as codes and messages a user can act on.
_MODEL_ERRORS: dict[str, tuple[str, str]] = {
    "LLMAuthenticationError": (
        "model_auth_failed",
        "The model gateway rejected the API key. If you saved your own Vizhi token, check that it still works.",
    ),
    "LLMTimeoutError": ("model_unavailable", "The model did not respond in time. Try again in a few minutes."),
    "LLMServiceUnavailableError": ("model_unavailable", "The model is unavailable right now. Try again later."),
    "LLMNoResponseError": ("model_unavailable", "The model returned an empty response. Try again later."),
    "LLMContextWindowExceedError": (
        "context_too_long",
        "The conversation grew larger than the model can read. Ask a narrower question or use a larger model.",
    ),
    "LLMContentPolicyViolationError": (
        "model_refused",
        "The model declined this task because of its safety rules. Say in the task what the change is for, or leave "
        "out the part it should not do.",
    ),
    "LLMBadRequestError": ("model_bad_request", "The model gateway rejected a request."),
}
# Words in a rate-limit error that mean a spending or token limit, not a short burst limit.
_QUOTA_WORDS = ("token limit", "budget", "quota", "spent", "credit", "limit reached", "has reached")


class OpenHandsEngine:
    """``AgentEngine`` backed by the beats agent-server."""

    def __init__(self, *, allow_version_mismatch: bool = False, clock: Clock | None = None) -> None:
        self._allow_version_mismatch = allow_version_mismatch
        self._clock = clock or SystemClock()

    async def open(
        self,
        *,
        sandbox: SandboxHandle,
        profile: AgentProfile,
        limits: Limits,
        task_id: str,
        workdir: str,
        model_endpoint: ModelEndpoint | None = None,
    ) -> OpenedAgent:
        if profile.engine != "beats":
            # A native profile's model is the CLI's own (D-42): never send it to a model gateway.
            raise ConfigError(
                "wrong_engine", f"Profile {profile.name!r} runs a native CLI; it cannot run on the beats agent."
            )
        # With a model endpoint (the model proxy, step 5) the profile's key is never read here or sent to the sandbox.
        base_url = None if model_endpoint else lookup_env(profile.model.base_url_env)
        api_key = None if model_endpoint else lookup_secret(profile.model.api_key_env)
        if model_endpoint is None and (not base_url or api_key is None):
            raise ConfigError(
                "model_not_configured",
                f"Profile {profile.name!r} needs {profile.model.base_url_env} and {profile.model.api_key_env} "
                "to be set.",
            )
        key = sandbox.session_key.get_secret_value()
        try:
            remote = bound_client(
                await asyncio.to_thread(RemoteWorkspace, host=sandbox.url, api_key=key, working_dir=workdir)
            )
            info: dict[str, Any] = await asyncio.to_thread(remote.get_server_info)
        except Exception as e:
            raise AgentError(
                "agent_server_unreachable", "Could not reach the agent server in the sandbox.", retryable=True
            ) from e
        self._check_version(info)
        llm = build_llm(profile, task_id=task_id, base_url=base_url, api_key=api_key, endpoint=model_endpoint)
        agent = build_agent(profile, llm)
        session = OpenHandsSession(
            workspace=remote,
            agent=agent,
            limits=limits,
            model=profile.model.model,
            clock=self._clock,
            title=conversation_title(task_id),
        )
        return OpenedAgent(session=session, workspace=RemoteAgentWorkspace(remote, workdir))

    def _check_version(self, info: dict[str, Any]) -> None:
        server = str(info.get("version") or "unknown")
        client = package_version(SDK_DIST)
        if server != client:
            if self._allow_version_mismatch:
                log.warning("agent_server_version_mismatch", server=server, sdk=client)
                return
            raise AgentError(
                "version_mismatch",
                f"The sandbox runs agent-server {server} but Code Factory uses SDK {client}. Rebuild the sandbox image "
                "(see sandbox-image/README.md) or set CF_ALLOW_VERSION_MISMATCH=true.",
            )


def conversation_title(task_id: str) -> str:
    return f"Code Factory task {task_id}"[:50]


class RemoteAgentWorkspace:
    """``AgentWorkspace`` over the SDK's ``RemoteWorkspace``."""

    def __init__(self, remote: RemoteWorkspace, workdir: str) -> None:
        self._remote = remote
        self._workdir = workdir

    @property
    def workdir(self) -> str:
        return self._workdir

    async def upload(self, source: Path | bytes, destination: str) -> None:
        failed = AgentError("upload_failed", f"Could not copy a file into the sandbox ({destination}).")
        try:
            result = await asyncio.to_thread(self._remote.file_upload, source, destination)
        except httpx.HTTPError as error:
            raise failed from error
        if not result.success:
            raise failed

    async def download(self, path: str) -> bytes:
        def fetch() -> bytes:
            # The SDK only downloads to a local file: use a private temporary one and always remove it.
            handle, name = tempfile.mkstemp(prefix="cf-download-")
            os.close(handle)
            local = Path(name)
            failed = AgentError("download_failed", f"Could not copy a file out of the sandbox ({path}).")
            try:
                result = self._remote.file_download(path, local)
                if not result.success:
                    raise failed
                return local.read_bytes()
            except httpx.HTTPError as error:  # not reachable, or larger than anything we copy out (bounded.py)
                raise failed from error
            finally:
                local.unlink(missing_ok=True)

        return await asyncio.to_thread(fetch)

    async def execute(self, command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandResult:
        return await asyncio.to_thread(run_command, self._remote, command, cwd or self._workdir, timeout_s)

    def disconnect(self) -> None:
        cut_off(self._remote)


@dataclass(slots=True)
class _RunEnd:
    """What the run thread observed when ``run()`` returned or raised."""

    error_code: str | None = None
    error_detail: str | None = None
    failed: bool = False


class OpenHandsSession:
    """``AgentSession`` for one RemoteConversation. Not reusable: one task, one session."""

    def __init__(
        self,
        *,
        workspace: RemoteWorkspace,
        agent: Agent,
        limits: Limits,
        model: str,
        clock: Clock,
        title: str | None = None,
    ) -> None:
        self._title = title
        self._workspace = workspace
        self._agent = agent
        self._limits = limits
        self._model = model
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        self._done: asyncio.Future[_RunEnd] | None = None
        self._conv: Any = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._finish_summary: str | None = None
        self._last_reply: str | None = None  # the agent's last plain message (some models answer without finish)
        self._iterations = 0
        self._wrap_up: str | None = None
        self._wrap_up_steps: int | None = None  # steps left after the wrap-up message; None when not wrapping up
        self._wrapped_up = False
        self._actions_per_response: dict[str, int] = {}  # agent actions per model response (llm_response_id)
        self._finish_response: str | None = None  # the model response that held the last finish
        self._checking = False  # the extra run after a blind finish is going on
        self._require_finish = False  # change task: a plain reply instead of finish gets one reminder
        self._reminded = False
        self._runaway = False  # a model response exceeded MAX_ACTIONS_PER_RESPONSE; the run was interrupted
        self._cancel_requested = False
        self._closed = False
        self._ended = False  # the end-of-events marker was queued
        self._received = 0  # events from the agent-server, of any kind

    # ------------------------------------------------------------------------------------------- lifecycle

    async def start(self, *, prompt: str, wrap_up: str | None = None, require_finish: bool = False) -> None:
        if self._loop is not None:
            raise AgentError("session_reused", "An agent session can only be started once.")
        self._wrap_up = wrap_up.strip() if wrap_up and wrap_up.strip() else None
        self._require_finish = require_finish
        self._loop = asyncio.get_running_loop()
        self._done = self._loop.create_future()
        try:
            self._conv = await asyncio.to_thread(self._create_conversation, prompt)
        except Exception as e:
            self._end_events()
            raise AgentError("agent_start_failed", "The agent could not start a conversation.", retryable=True) from e
        self._thread = threading.Thread(target=self._run, name="codefactory-agent-run", daemon=True)
        self._thread.start()

    def _create_conversation(self, prompt: str) -> Any:
        conv = Conversation(
            agent=self._agent,
            workspace=self._workspace,
            callbacks=[self._on_sdk_event],
            max_iteration_per_run=self._limits.max_iterations,
            max_budget_per_run=self._limits.max_budget_usd,
            visualizer=None,
        )
        if self._title:
            # The agent-server asks the model for a title on the first message unless the conversation has one: an
            # extra model call per task that nobody reads (harness eval F7). Setting one first skips it.
            try:
                conv.set_title(self._title)
            except Exception as e:
                log.warning("conversation_title_failed", error=type(e).__name__)
        conv.send_message(prompt)
        return conv

    def _run(self) -> None:
        """The run thread. Always resolves ``_done`` and ends the event stream, whatever happens."""
        end = self._run_once()
        if self._take_runaway() and not self._cancel_requested:
            try:
                self._conv.send_message(ONE_STEP_AT_A_TIME)
                end = self._run_once()
            except Exception as e:
                log.warning("agent_runaway_retry_failed", error=type(e).__name__)
            if self._take_runaway() or self._status() == "paused":
                end = _RunEnd(failed=True, error_code="RunawayActions")
        if end.error_code == "MaxIterationsReached" and self._wrap_up is not None and not self._cancel_requested:
            # Step limit reached: one short extra run in which the agent must answer from what it has read. It is
            # interrupted after WRAP_UP_STEPS steps; if it still gives nothing, the step-limit outcome stands.
            try:
                with self._lock:
                    self._wrap_up_steps = WRAP_UP_STEPS
                    self._wrapped_up = True
                self._conv.send_message(self._wrap_up)
                second = self._run_once()
                # A cancel during the wrap-up reports as a cancel; otherwise only a properly finished run replaces the
                # step-limit outcome (an interrupted wrap-up ends "paused").
                if self._cancel_requested or (not second.failed and self._status() == "finished"):
                    end = second
            except Exception as e:
                log.warning("agent_wrap_up_failed", error=type(e).__name__)
        if self._ended_without_finish(end) and not self._cancel_requested:
            end = self._remind_to_finish(end)
        if self._finished_blind(end) and not self._cancel_requested:
            end = self._check_results(end)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._resolve, end)

    def _take_runaway(self) -> bool:
        with self._lock:
            runaway, self._runaway = self._runaway, False
        return runaway

    def _finished_blind(self, end: _RunEnd) -> bool:
        """The run finished with a finish that shared its model response with other actions."""
        with self._lock:
            rid = self._finish_response
            blind = rid is not None and self._actions_per_response.get(rid, 0) > 1
        return blind and not end.failed and self._status() == "finished"

    def _ended_without_finish(self, end: _RunEnd) -> bool:
        """A change task's run ended cleanly on a plain reply: the finish tool was never called."""
        with self._lock:
            pending = self._require_finish and not self._reminded and not self._wrapped_up
            no_finish = self._finish_summary is None
        return pending and no_finish and not end.failed and self._status() == "finished"

    def _remind_to_finish(self, end: _RunEnd) -> _RunEnd:
        """One more run after a plain reply: the agent continues or calls finish. Its steps count against the task's
        limit; running out of them is the step limit, not a finish."""
        try:
            with self._lock:
                self._reminded = True
                self._wrap_up_steps = max(self._limits.max_iterations - self._iterations, NO_FINISH_MIN_STEPS)
            log.info("agent_reminded_to_finish")
            self._conv.send_message(NO_FINISH)
            second = self._run_once()
            with self._lock:
                self._wrap_up_steps = None
            if self._cancel_requested or second.failed or self._status() == "finished":
                return second
            return _RunEnd(failed=True, error_code="MaxIterationsReached")  # interrupted: out of steps
        except Exception as e:
            log.warning("agent_reminder_failed", error=type(e).__name__)
            return end

    def _check_results(self, end: _RunEnd) -> _RunEnd:
        """One more run in which the agent reads the results it finished without. If it does not finish again
        properly, the run is reported as unverified, never as a clean finish."""
        try:
            with self._lock:
                self._checking = True
                self._wrap_up_steps = CHECK_STEPS
                self._finish_response = None
            log.info("agent_blind_finish_rechecked")
            self._conv.send_message(CHECK_RESULTS)
            second = self._run_once()
            if self._cancel_requested or (not second.failed and self._status() == "finished"):
                return second
        except Exception as e:
            log.warning("agent_recheck_failed", error=type(e).__name__)
        return _RunEnd(failed=True, error_code="UnverifiedFinish")

    def _run_once(self) -> _RunEnd:
        end = _RunEnd()
        try:
            self._conv.run(blocking=True, timeout=self._limits.max_wall_seconds + RUN_TIMEOUT_MARGIN_SECONDS)
        except ConversationRunError as e:
            end.failed = True
            ce = getattr(e, "conversation_error", None)
            end.error_code = str(getattr(ce, "code", "") or "") or None
            end.error_detail = str(getattr(ce, "detail", "") or "") or None
        except Exception as e:
            end.failed = True
            end.error_code = type(e).__name__  # never the exception's text: it may hold anything
        return end

    def _resolve(self, end: _RunEnd) -> None:
        if self._done is not None and not self._done.done():
            self._done.set_result(end)
        self._end_events()

    async def wait(self) -> AgentOutcome:
        if self._done is None:
            raise AgentError("session_not_started", "wait() called before start().")
        end = await asyncio.shield(self._done)
        metrics = await asyncio.to_thread(self._metrics)
        status = await asyncio.to_thread(self._status)
        kind, error = self._classify(end, status)
        with self._lock:
            # The finish tool's message is the answer; models that reply in plain text instead are taken at their word.
            summary = self._finish_summary if (self._finish_summary or "").strip() else self._last_reply
            iterations = self._iterations
            wrapped_up = self._wrapped_up and kind is OutcomeKind.finished
        return AgentOutcome(
            kind=kind,
            summary=summary,
            error=error,
            model=self._model,
            iterations=iterations,
            wrapped_up=wrapped_up,
            **metrics,
        )

    async def cancel(self) -> None:
        self._cancel_requested = True
        conv = self._conv
        if conv is None or (self._done is not None and self._done.done()):
            return
        try:
            await asyncio.to_thread(conv.interrupt)
        except Exception as e:
            log.warning("agent_interrupt_failed", error=type(e).__name__)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        thread = self._thread
        if thread is not None and thread.is_alive():
            await self.cancel()
            await asyncio.to_thread(thread.join, CLOSE_JOIN_SECONDS)
            if thread.is_alive():
                # The sandbox does not answer, and the SDK would ask it again until the run's time limit: refuse its
                # next request, which ends the thread. Resolve the outcome now so wait() can never hang on it.
                log.warning("agent_run_thread_still_running")
                cut_off(self._workspace)
                self._resolve(_RunEnd(failed=True, error_code="run_thread_unresponsive"))
        conv = self._conv
        if conv is not None:
            try:
                let_go_of_events(conv)
                await asyncio.to_thread(conv.close)
            except Exception as e:
                log.warning("agent_close_failed", error=type(e).__name__)
        self._end_events()

    # ------------------------------------------------------------------------------------------- events

    def events(self) -> AsyncIterator[AgentEvent]:
        return self._iter_events()

    async def _iter_events(self) -> AsyncIterator[AgentEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    def _on_sdk_event(self, event: object) -> None:
        """SDK callback, on the SDK's thread. Must never raise."""
        self._received += 1
        if self._received > MAX_SDK_EVENTS:
            if self._received == MAX_SDK_EVENTS + 1:
                log.warning("agent_event_flood", limit=MAX_SDK_EVENTS)
                loop = self._loop
                if loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(self._resolve, _RunEnd(failed=True, error_code="EventFlood"))
            return
        try:
            raw: dict[str, Any] = {"_class": type(event).__name__, **event.model_dump(mode="json")}  # type: ignore[attr-defined]
        except Exception:
            raw = {"_class": type(event).__name__, "_dump_failed": True}
        try:
            message = finish_message(raw)
            reply = agent_reply(raw)
            interrupt = False
            with self._lock:
                self._note_action(raw)
                if is_agent_step(raw):
                    self._iterations += 1
                    if self._wrap_up_steps is not None:
                        self._wrap_up_steps -= 1
                        interrupt = self._wrap_up_steps < 0
                if message is not None:
                    self._finish_summary = redact_text(message)
                if reply is not None:
                    self._last_reply = redact_text(reply)
            if interrupt:
                # Never block the SDK's thread: interrupt from a short-lived one.
                threading.Thread(target=self._interrupt_quietly, name="codefactory-wrap-up-stop", daemon=True).start()
            at = _parse_time(raw.get("timestamp")) or self._clock.now()
            stored = redact_record(slim_raw(raw))
            mapped = map_record(raw)
            events = [AgentEvent(at=at, kind=m.kind, summary=m.summary, data=m.data, raw=None) for m in mapped]
            # The raw record travels on the first event, or on its own when the record maps to nothing.
            if events:
                events[0] = AgentEvent(
                    at=at, kind=events[0].kind, summary=events[0].summary, data=events[0].data, raw=stored
                )
            else:
                events = [AgentEvent(at=at, kind=None, summary="", raw=stored)]
        except Exception:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        for ev in events:
            loop.call_soon_threadsafe(self._put, ev)

    def _note_action(self, raw: dict[str, Any]) -> None:
        """Count agent actions per model response; remember which response held the finish. Under the lock."""
        if raw.get("_class") != "ActionEvent" or raw.get("source") != "agent":
            return
        rid = raw.get("llm_response_id")
        if not isinstance(rid, str) or not rid:
            return
        count = self._actions_per_response[rid] = self._actions_per_response.get(rid, 0) + 1
        if raw.get("tool_name") == "finish":
            self._finish_response = rid
        if count == MAX_ACTIONS_PER_RESPONSE + 1:
            self._runaway = True
            # Never block the SDK's thread: interrupt from a short-lived one.
            threading.Thread(target=self._interrupt_quietly, name="codefactory-runaway-stop", daemon=True).start()

    def _interrupt_quietly(self) -> None:
        try:
            self._conv.interrupt()
        except Exception as e:
            log.warning("agent_interrupt_failed", error=type(e).__name__)

    def _put(self, ev: AgentEvent) -> None:
        if not self._ended:
            self._queue.put_nowait(ev)

    def _end_events(self) -> None:
        if not self._ended:
            self._ended = True
            self._queue.put_nowait(None)

    # ------------------------------------------------------------------------------------------- outcome

    def _classify(self, end: _RunEnd, status: str | None) -> tuple[OutcomeKind, ErrorInfo | None]:
        if end.error_code in _LIMIT_CODES:
            kind = _LIMIT_CODES[end.error_code]
            message = (
                "The cost budget for this task was reached."
                if kind is OutcomeKind.budget_exceeded
                else ("The step limit for this task was reached.")
            )
            return kind, ErrorInfo(code=kind.value, message=message)
        if end.error_code == "RunawayActions":
            return OutcomeKind.error, ErrorInfo(
                code="runaway_actions",
                message="The model kept asking for far too many commands at once and was stopped. The work so far is "
                "saved.",
            )
        if end.error_code == "EventFlood":
            return OutcomeKind.error, ErrorInfo(
                code="event_flood",
                message="The sandbox reported far more steps than any task takes and was stopped. The work so far is "
                "saved.",
            )
        if end.error_code == "UnverifiedFinish":
            return OutcomeKind.error, ErrorInfo(
                code="unverified_finish",
                message="The agent finished without looking at the results of its last commands and did not confirm "
                "them when asked. The work so far is saved.",
            )
        if self._cancel_requested and (end.failed or status in ("paused", None)):
            return OutcomeKind.cancelled, ErrorInfo(code="cancelled", message="The agent was stopped.")
        if status == "stuck":
            return OutcomeKind.stuck, ErrorInfo(code="agent_stuck", message="The agent got stuck repeating itself.")
        if not end.failed and status == "finished":
            return OutcomeKind.finished, None
        model_error = _model_error(end.error_code, end.error_detail)
        if model_error is not None:
            return OutcomeKind.error, model_error
        code = end.error_code or (f"status_{status}" if status else "unknown")
        detail = redact_text(end.error_detail or "")[:200]
        message = "The agent stopped with an error." + (f" {detail}" if detail else "")
        return OutcomeKind.error, ErrorInfo(code="agent_error", message=f"{message} ({code})")

    def _status(self) -> str | None:
        try:
            st = self._conv.state.execution_status
            return str(getattr(st, "value", st))
        except Exception:
            return None

    def _metrics(self) -> dict[str, Any]:
        try:
            m = self._conv.conversation_stats.get_combined_metrics()
            usage = m.accumulated_token_usage
            cost = float(m.accumulated_cost)
            return {
                "prompt_tokens": as_count(usage.prompt_tokens) if usage is not None else None,
                "completion_tokens": as_count(usage.completion_tokens) if usage is not None else None,
                "cost_usd": cost if math.isfinite(cost) and cost >= 0 else None,
            }
        except Exception:
            return {"prompt_tokens": None, "completion_tokens": None, "cost_usd": None}


def _model_error(code: str | None, detail: str | None) -> ErrorInfo | None:
    """A model or gateway failure as a clear, actionable error; None when ``code`` is not one."""
    if not code:
        return None
    text = (detail or "").lower()
    if code == "LLMRateLimitError":
        if any(word in text for word in _QUOTA_WORDS):
            return ErrorInfo(
                code="model_quota_exceeded",
                message="The model's usage limit was reached. Pick another model on the plugin page, or run the task "
                "again once the limit resets (or an admin raises it).",
            )
        return ErrorInfo(
            code="model_rate_limited",
            message="The model gateway is rate-limiting requests. Try again in a few minutes.",
        )
    if code in _MODEL_ERRORS:
        error_code, message = _MODEL_ERRORS[code]
        return ErrorInfo(code=error_code, message=message)
    return None


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


__all__ = ["OpenHandsEngine", "OpenHandsSession", "RemoteAgentWorkspace"]

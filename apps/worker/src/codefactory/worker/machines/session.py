"""One machine's connection to the gateway, after it proved its key (D-44).

A ``runner`` connection gets a ``Worker`` of its own that claims only this machine's jobs and runs each through a
``RemoteRunner`` (the machine does the work; leases, cancels, approval and pushing stay here, exactly as for the
cloud). A ``client`` connection only answers commands (``codefactory tasks``, ``logs``, ``approve``).

Every request is checked against the machine's owner and, for a task's credentials, against the jobs this connection
is running: a machine can never get a GitHub token, a model grant or an artifact of a task that is not its own
current one. The connection ends when the machine goes, when it is revoked (checked every ``heartbeat_s``), when the
same machine connects again (the newer one wins) or when it breaks the protocol.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import os
import re
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from codefactory.contracts import (
    PREVIEWS_MAX,
    AgentProfile,
    ErrorInfo,
    RunMetrics,
    RunResult,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import (
    ARTIFACT_CHUNK_BYTES,
    MAX_ARTIFACT_BYTES,
    AppsRunning,
    ArtifactGet,
    ArtifactPut,
    Auth,
    Bye,
    Call,
    CancelJob,
    Events,
    Finished,
    Machine,
    MachineMessage,
    Ping,
    Pong,
    Reply,
    RunJob,
    TaskApprove,
    TaskGet,
    TaskParams,
    TasksList,
)
from codefactory.core import (
    CodeFactoryError,
    get_logger,
    log_context,
    printable,
    redact_record,
    user_settings,
    write_all,
)
from codefactory.core.event_limits import MAX_EVENT_DATA_BYTES, MAX_EVENTS_PER_RUN, fit_event_data, json_size
from codefactory.repo import GitToken
from codefactory.repo.delivery import default_branch
from codefactory.runner import EventSink
from codefactory.worker.machines.deps import (
    BUSY_RETRY_S,
    BYE_WAIT_S,
    CALLS_WAIT_S,
    CANCEL_WAIT_S,
    MAX_BAD_MESSAGES,
    MAX_LARGE_CALLS,
    MAX_PENDING_CALLS,
    MAX_QUEUED_CALLS,
    MAX_UPLOAD_BYTES_PER_TASK,
    MAX_UPLOADS_AT_ONCE,
    MESSAGE_RATE,
    READABLE,
    RUN_GRACE_S,
    RUNNER_EVENTS,
    SEND_WAIT_S,
    SHUTDOWN_WAIT_S,
    START_TIMEOUT_S,
    TOKEN_REUSE_MARGIN_S,
    UPLOAD_MAX_BYTES,
    UPLOADABLE,
    GatewayDeps,
    RateLimit,
)
from codefactory.worker.ports import Emit, TaskNotStarted
from codefactory.worker.worker import Worker, WorkerConfig

log = get_logger(__name__)

_MACHINE_MESSAGE: TypeAdapter[MachineMessage] = TypeAdapter(MachineMessage)
APPS_SETTLE = timedelta(seconds=30)
EVENTS_TURN_S = 0.02
_LARGE_CALLS = frozenset({"artifact_get", "tasks_list", "task_get"})
_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_IMAGE_STARTS = (b"\xff\xd8", b"\x89PNG")
ByeCode = Literal[
    "revoked", "replaced", "shutdown", "protocol_error", "auth_failed", "too_many_connections", "already_connected"
]


class CallError(Exception):
    """A request the gateway refuses; ``code`` and ``message`` go back to the machine."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


MACHINE_NOT_BUSY = ErrorInfo(
    code="machine_bad_result", message="The machine began the task and then said it was too busy for it."
)


def empty_result(task_id: str, status: TaskStatus, error: ErrorInfo | None, artifacts_path: str) -> RunResult:
    """A run the machine never reported on (it went away, or never started it)."""
    return RunResult(
        task_id=task_id,
        status=status,
        agent_finished=False,
        summary=None,
        diff_stats=None,
        checks=[],
        metrics=RunMetrics(
            duration_s=0,
            agent_duration_s=0,
            iterations=None,
            prompt_tokens=None,
            completion_tokens=None,
            cost_usd=None,
            model="",
        ),
        error=error,
        artifacts_path=artifacts_path,
    )


MACHINE_LEFT = ErrorInfo(code="machine_disconnected", message="The machine running the task disconnected.")
MACHINE_REVOKED = ErrorInfo(code="machine_revoked", message="The machine running the task was removed.")


@dataclass(slots=True)
class _Job:
    """One run of a task on this connection."""

    run_id: str
    record: TaskRecord
    profile: AgentProfile
    sinks: Sequence[EventSink]
    next_seq: int
    finished: asyncio.Future[RunResult]
    started: asyncio.Event = field(default_factory=asyncio.Event)
    granted: bool = False
    grant_used: bool = False
    events: int = 0
    uploaded: int = 0
    previews: int = 0
    git_token: GitToken | None = None
    git_asked: bool = False

    @property
    def untouched(self) -> bool:
        """The machine asked for nothing of it and said nothing of it: it cannot have begun."""
        return not (self.grant_used or self.git_asked or self.events or self.uploaded)


@dataclass(slots=True)
class _Upload:
    path: str
    size: int = 0
    writing: bool = False
    """A chunk is being written: the next one may only come once it has been answered."""


@dataclass(slots=True, eq=False)  # one per connection: compared and hashed by identity
class MachineSession:
    ws: WebSocket
    deps: GatewayDeps
    machine: Machine
    auth: Auth
    on_close: Callable[[MachineSession], None] = lambda _s: None
    connection_id: str = field(default_factory=lambda: secrets.token_hex(4))
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    revoked: bool = False
    _pong: asyncio.Event = field(default_factory=asyncio.Event)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _jobs: dict[str, _Job] = field(default_factory=lambda: {})
    _uploads: dict[tuple[str, str], _Upload] = field(default_factory=lambda: {})
    _calls: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(MAX_PENDING_CALLS))
    _large: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(MAX_LARGE_CALLS))
    _tasks: set[asyncio.Task[None]] = field(default_factory=lambda: set())
    _bad: int = 0
    _over: deque[str] = field(default_factory=lambda: deque(maxlen=256))  # runs that ended here
    _worker_ref: Worker | None = None
    _ending: asyncio.Task[None] | None = None
    _gone_task: asyncio.Task[bool] | None = None
    _rate: RateLimit = field(default_factory=lambda: RateLimit(*MESSAGE_RATE))

    # ------------------------------------------------------------------------------------------------ lifecycle

    @property
    def role(self) -> str:
        return self.auth.role

    async def serve(self) -> None:
        """Run the connection until it ends, then stop its work (its running tasks go back to the queue)."""
        stop = asyncio.Event()
        worker_task: asyncio.Task[None] | None = None
        if self.role == "runner":
            worker_task = asyncio.create_task(
                self._worker().run_forever(stop), name=f"machine-worker-{self.machine.id}"
            )
        watchdog = asyncio.create_task(self._watchdog(), name=f"machine-watchdog-{self.machine.id}")
        with log_context(machine_id=self.machine.id):
            log.info(
                "machine_connected",
                role=self.role,
                mode=self.auth.mode,
                slots=self.auth.slots,
                connection=self.connection_id,
            )
            try:
                await self._read()
            finally:
                self.closed.set()
                stop.set()
                watchdog.cancel()
                if self._ending is not None:  # the machine is being told why: the socket goes when this returns
                    await asyncio.wait([self._ending])
                if worker_task is not None:
                    with contextlib.suppress(Exception):
                        await worker_task
                await self._finish_calls()
                self._drop_uploads()
                self.on_close(self)
                log.info("machine_disconnected", revoked=self.revoked)

    async def alive(self, *, within_s: float) -> bool:
        """Whether the machine at the other end still answers."""
        if self.closed.is_set():
            return False
        self._pong.clear()
        try:
            async with asyncio.timeout(within_s):
                await self.send(Ping())
                await _first(self._pong, self.closed)
        except Exception:  # no answer in time, or the socket is broken
            return False
        return self._pong.is_set() and not self.closed.is_set()

    async def close(self, code: ByeCode, message: str) -> None:
        """End the connection, and wait until the machine was told why (``BYE_WAIT_S`` at most)."""
        await asyncio.wait([self.begin_close(code, message)])

    def begin_close(self, code: ByeCode, message: str) -> asyncio.Task[None]:
        """End the connection: from here on nothing the machine says counts. Then it is told why, if it still listens:
        one that does not read would otherwise keep all it may do for as long as it likes, a removed one too."""
        if code == "revoked":
            self.revoked = True
        if code == "shutdown" and self._worker_ref is not None:
            self._worker_ref.count_interrupted = False  # a planned restart is not the machine's failure
        self.closed.set()
        if self._ending is None:
            self._ending = asyncio.create_task(self._hang_up(code, message), name=f"machine-bye-{self.machine.id}")
        return self._ending

    async def _hang_up(self, code: ByeCode, message: str) -> None:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(BYE_WAIT_S), self._send_lock:
                await self.ws.send_text(Bye(code=code, message=message).model_dump_json())
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1):
                if self.ws.application_state is WebSocketState.CONNECTED:
                    await self.ws.close(code=4000 + {"revoked": 403, "replaced": 409, "shutdown": 503}.get(code, 400))

    async def send(self, message: BaseModel) -> None:
        """Give the machine one message. Raises when the connection is over, and ends it when the machine does not
        take the message in ``SEND_WAIT_S``."""
        sending = asyncio.create_task(self._send(message.model_dump_json()))
        try:
            await asyncio.wait([sending, self._gone()], return_when=asyncio.FIRST_COMPLETED)
            if not sending.done():
                raise ConnectionError("the connection is over")
            await sending
        except TimeoutError:
            log.warning("machine_does_not_read", machine_id=self.machine.id)
            await self.close("protocol_error", "The machine does not read what it is sent.")
            raise ConnectionError("the machine does not read") from None
        finally:
            _drop(sending)

    async def _send(self, text: str) -> None:
        async with self._send_lock:
            if self.closed.is_set():
                raise ConnectionError("the connection is over")
            async with asyncio.timeout(SEND_WAIT_S):
                await self.ws.send_text(text)

    def _gone(self) -> asyncio.Task[bool]:
        """Done once the connection is over. One for the whole connection: a new one for every message is a leak of
        waiters on an event that may never come."""
        if self._gone_task is None:
            self._gone_task = asyncio.create_task(self.closed.wait(), name=f"machine-gone-{self.machine.id}")
        return self._gone_task

    def _worker(self) -> Worker:
        settings = self.deps.settings
        slots = min(self.auth.slots or 1, settings.machine_max_slots)
        config = WorkerConfig(
            worker_id=f"machine-{self.machine.id}-{self.connection_id}",
            slots=slots,
            per_user_running=slots,
            poll_s=1.0,
            cancel_poll_s=1.0,
            machine_id=self.machine.id,
            only_task=self.auth.only_task,
        )

        def runner_factory(sinks: Sequence[EventSink]) -> RemoteRunner:
            return RemoteRunner(self, sinks)

        self._worker_ref = Worker(
            store=self.deps.store,
            runner_factory=runner_factory,
            deliverer=_RunOnly(self.deps),
            config=config,
            vault=None,  # workspace secrets never go to a machine: its sandboxes have the open network (D-17)
            clock=self.deps.clock,
        )
        return self._worker_ref

    async def record_here(self) -> None:
        """The machine takes tasks now, and this is how it runs them. Not for a command (``codefactory status``): the
        machine would look online for the next minutes, and tasks sent to it would wait for nobody."""
        if self.role != "runner":
            return
        await self.deps.store.touch_machine(
            self.machine.id,
            platform=self.auth.platform,
            mode=self.auth.mode,
            version=self.auth.version,
            slots=self.auth.slots,
        )

    async def _watchdog(self) -> None:
        """Every heartbeat: still not revoked? Then record that the machine is here."""
        interval = self.deps.settings.machine_heartbeat_s
        while not self.closed.is_set():
            try:
                current = await self.deps.store.get_machine(self.machine.id)
                if current is None or current.revoked:
                    await self.close("revoked", "This machine was removed. Run codefactory login to add it again.")
                    return
                await self.record_here()
            except Exception as error:  # the database is briefly unreachable: try again next beat
                log.warning("machine_watchdog_failed", error=type(error).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.closed.wait(), timeout=interval)

    # ------------------------------------------------------------------------------------------------ reading

    async def _read(self) -> None:
        while not self.closed.is_set():
            receiving = asyncio.create_task(self.ws.receive_text())
            try:
                await asyncio.wait([receiving, self._gone()], return_when=asyncio.FIRST_COMPLETED)
                if self.closed.is_set():
                    return  # also when a message came in the same moment
                text = await receiving
            except (WebSocketDisconnect, RuntimeError, KeyError):
                return
            finally:
                _drop(receiving)
            if not self._rate.allow():
                await self.close("protocol_error", "Too many messages.")
                return
            try:
                message = _MACHINE_MESSAGE.validate_json(text)
            except ValidationError:
                if await self._bad_message("not a valid message"):
                    return
                continue
            if isinstance(message, Auth):
                if await self._bad_message("already authenticated"):
                    return
            elif isinstance(message, Events):
                await self._events(message)
            elif isinstance(message, Finished):
                self._finished(message)
            elif isinstance(message, Pong):
                self._pong.set()
            elif len(self._tasks) >= MAX_QUEUED_CALLS:
                with contextlib.suppress(Exception):
                    await self.send(
                        Reply(
                            id=message.id, ok=False, error=ErrorInfo(code="busy", message="Too many requests at once.")
                        )
                    )
            else:
                self._spawn(partial(self._call, message))

    async def _finish_calls(self) -> None:
        """The connection is over: what is being answered may finish (an approval, a query), what waits is dropped.
        Cancelling them all stopped database queries halfway, and each one cost its database connection."""
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=CALLS_WAIT_S)
        for task in list(self._tasks):
            task.cancel()

    async def _bad_message(self, reason: str) -> bool:
        self._bad += 1
        log.warning("machine_bad_message", reason=reason, count=self._bad)
        if self._bad >= MAX_BAD_MESSAGES:
            await self.close("protocol_error", "Too many invalid messages.")
            return True
        return False

    def _spawn(self, work: Callable[[], Awaitable[None]]) -> None:
        async def guarded() -> None:
            async with self._calls:
                if not self.closed.is_set():
                    await work()

        task = asyncio.create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _events(self, message: Events) -> None:
        if message.run_id in self._over:
            return  # the last words of a run that was given up here
        job = self._jobs.get(message.task_id)
        if job is None or job.run_id != message.run_id:
            await self._bad_message("events for a task it is not running")
            return
        if job.finished.done():
            return  # the task has its outcome: a late "running" would take it back
        spent = 0.0
        for event in message.events:
            if event.task_id != message.task_id or event.seq != job.next_seq:
                # Gapless, as the runner numbers them: a jump would push later server events past the column's range.
                await self._bad_message("event out of order or for another task")
                return
            job.next_seq = event.seq + 1
            job.events += 1
            job.started.set()
            limit = MAX_EVENTS_PER_RUN + RUNNER_EVENTS  # the machine's runner has the same limit for its agent
            if job.events > limit:
                if job.events == limit + 1:
                    log.warning("machine_events_capped", task_id=message.task_id, limit=limit)
                continue
            began = time.perf_counter()
            # Larger than its runner ever sends: looking for secrets in 2 MB takes a second, in which nobody else is
            # answered. It would be cut to a mark afterwards anyway.
            honest = json_size(event.data) <= 2 * MAX_EVENT_DATA_BYTES
            data = fit_event_data(redact_record(dict(event.data))) if honest else {"truncated": True}
            clean = event.model_copy(update={"data": data})
            spent += time.perf_counter() - began
            for sink in job.sinks:
                try:
                    await sink.emit(clean)
                except Exception as error:
                    log.warning("machine_event_not_stored", task_id=message.task_id, error=type(error).__name__)
            if spent > EVENTS_TURN_S:
                await asyncio.sleep(spent)  # as long for everybody else as this machine's events took
                spent = 0.0

    def _finished(self, message: Finished) -> None:
        job = self._jobs.get(message.task_id)
        if job is None or job.run_id != message.run_id or job.finished.done():
            log.warning("machine_finished_unknown_task", task_id=message.task_id)
            return
        job.started.set()
        job.finished.set_result(message.result)

    # ------------------------------------------------------------------------------------------------ calls

    async def _call(self, call: Call) -> None:
        if call.method in _LARGE_CALLS:
            async with self._large:
                await self._reply(call)
        else:
            await self._reply(call)

    async def _reply(self, call: Call) -> None:
        try:
            data = await self._answer(call)
            reply = Reply(id=call.id, ok=True, data=data)
        except CallError as error:
            reply = Reply(id=call.id, ok=False, error=ErrorInfo(code=error.code, message=error.message))
        except ValidationError:
            reply = Reply(id=call.id, ok=False, error=ErrorInfo(code="bad_request", message="Invalid parameters."))
        except CodeFactoryError as error:
            reply = Reply(id=call.id, ok=False, error=error.to_info())
        except Exception:
            log.exception("machine_call_failed", method=call.method)
            reply = Reply(id=call.id, ok=False, error=ErrorInfo(code="internal_error", message="The gateway failed."))
        with contextlib.suppress(Exception):
            await self.send(reply)

    async def _answer(self, call: Call) -> dict[str, Any]:
        handler = _HANDLERS[call.method]
        return await handler(self, call.params)

    def _job(self, params: Mapping[str, Any]) -> _Job:
        job = self._jobs.get(TaskParams.model_validate({"task_id": params.get("task_id")}).task_id)
        if job is None:
            raise CallError("not_running", "This machine is not running that task.")
        return job

    async def _owned(self, task_id: str) -> TaskRecord:
        record = await self.deps.store.get_task(task_id)
        if record is None or record.owner != self.machine.owner:
            raise CallError("not_found", "No such task.")
        return record

    async def _github_token(self, params: Mapping[str, Any]) -> dict[str, Any]:
        job = self._job(params)
        repo = job.record.spec.repo
        if repo.kind != "github":
            raise CallError("not_github", "The task's repository is not on GitHub.")
        # Read access only: the clone happens on the machine, the push after approval happens here. One token per
        # run, handed out again while it lasts: the broker and GitHub's rate limits are shared by every user.
        job.git_asked = True  # before GitHub answers: a machine cannot say "busy" meanwhile and ask again for free
        token = job.git_token
        now = self.deps.clock.now()
        if token is None or (token.expires_at - now).total_seconds() < TOKEN_REUSE_MARGIN_S:
            token = await self.deps.broker.repo_token(
                user_id=repo.user_id, connection_id=repo.connection_id, repository=repo.repository, access="pull"
            )
            job.git_token = token
        return {"token": token.token.get_secret_value(), "expires_at": token.expires_at.isoformat()}

    async def _model_grant(self, params: Mapping[str, Any]) -> dict[str, Any]:
        job = self._job(params)
        if job.profile.engine != "beats":
            raise CallError("no_grant", "This task's agent uses its own login.")
        user_key: SecretStr | None = None
        if self.deps.user_tokens is not None:
            user_key = await self.deps.user_tokens.for_model(job.record.owner, job.profile.model)
            job = self._job(params)  # it may have ended meanwhile; from here on nothing waits
        if job.granted or job.grant_used:
            # Once per run: a new grant would start a new budget (and the run's own token already exists).
            raise CallError("already_granted", "This run already has its model token.")
        limits = job.profile.limits.with_overrides(job.record.spec.limits)
        job.granted = True
        job.grant_used = True
        grant = self.deps.grants.grant(
            task_id=job.record.id,
            owner=job.record.owner,
            model=job.profile.model,
            budget_usd=limits.max_budget_usd,
            user_key=user_key,
        )
        return {"base_url": grant.base_url, "api_key": grant.api_key.get_secret_value(), "model": grant.model}

    async def _model_revoke(self, params: Mapping[str, Any]) -> dict[str, Any]:
        job = self._job(params)
        if job.granted:
            self.deps.grants.revoke(job.record.id)
            job.granted = False
        return {}

    async def _artifact_put(self, params: Mapping[str, Any]) -> dict[str, Any]:
        put = ArtifactPut.model_validate(params)
        job = self._job({"task_id": put.task_id})
        if not UPLOADABLE.fullmatch(put.name):
            raise CallError("artifact_refused", f"{put.name} is not something Code Factory keeps.")
        if put.offset == 0 and put.name.startswith("checks/"):
            number = int(put.name.removeprefix("checks/").removesuffix(".log"))
            if not 1 <= number <= len(job.record.spec.checks):
                raise CallError("artifact_refused", "The task has no such check.")
        if put.offset == 0 and put.name.startswith("previews/"):
            if job.previews >= PREVIEWS_MAX:
                raise CallError("artifact_refused", f"At most {PREVIEWS_MAX} screenshots a task.")
            job.previews += 1
        try:
            chunk = base64.b64decode(put.data, validate=True)
        except (binascii.Error, ValueError):
            raise CallError("bad_request", "The chunk is not base64.") from None
        key = (job.record.id, put.name)
        upload = self._uploads.get(key)
        if put.offset == 0:
            if upload is not None:
                _unlink(upload.path)
                self._uploads.pop(key, None)
            if sum(1 for k in self._uploads if k[0] == job.record.id) >= MAX_UPLOADS_AT_ONCE:
                raise CallError("too_many_uploads", "Finish an upload before starting another.")
            self.deps.uploads_dir.mkdir(parents=True, exist_ok=True)
            upload = _Upload(path=str(self.deps.uploads_dir / f"{secrets.token_hex(12)}.part"))
            _create(upload.path)
            self._uploads[key] = upload
        if upload is None or upload.writing or put.offset != upload.size:
            raise CallError("bad_offset", "The chunk does not continue the upload.")
        if (
            len(chunk) > ARTIFACT_CHUNK_BYTES
            or upload.size + len(chunk) > UPLOAD_MAX_BYTES.get(put.name.split("/")[0], MAX_ARTIFACT_BYTES)
            or job.uploaded + len(chunk) > MAX_UPLOAD_BYTES_PER_TASK
        ):
            _unlink(upload.path)
            self._uploads.pop(key, None)
            raise CallError("too_large", "The artifact is too large.")
        if put.offset == 0 and put.name.startswith("previews/") and not chunk.startswith(_IMAGE_STARTS):
            _unlink(upload.path)
            self._uploads.pop(key, None)
            raise CallError("artifact_refused", f"{put.name} is no screenshot.")
        upload.writing = True
        job.uploaded += len(chunk)
        try:
            await asyncio.to_thread(_append, upload.path, chunk)
        except FileNotFoundError:  # the run ended, or the upload was started again, at this very moment
            raise CallError("bad_offset", "The upload was dropped.") from None
        finally:
            upload.writing = False
        upload.size += len(chunk)
        if self._uploads.get(key) is not upload:
            raise CallError("bad_offset", "The upload was dropped.")
        if put.final:
            self._uploads.pop(key, None)
            await self.deps.artifacts.move_in(job.record.id, put.name, Path(upload.path))
        return {"size": upload.size}

    async def _artifact_get(self, params: Mapping[str, Any]) -> dict[str, Any]:
        get = ArtifactGet.model_validate(params)
        if get.name not in READABLE:
            raise CallError("artifact_refused", f"{get.name} cannot be read back.")
        await self._owned(get.task_id)
        try:
            chunk, size = await self.deps.artifacts.read_part(
                get.task_id, get.name, offset=get.offset, size=ARTIFACT_CHUNK_BYTES
            )
        except (FileNotFoundError, KeyError):
            raise CallError("not_found", "The earlier attempt saved nothing.") from None
        return {
            "data": base64.b64encode(chunk).decode(),
            "size": size,
            "eof": get.offset + len(chunk) >= size,
        }

    async def _whoami(self, _params: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "machine": {
                "id": self.machine.id,
                "name": self.machine.name,
                "platform": self.machine.platform,
                "fingerprint": self.machine.fingerprint,
            },
            "gateway": self.deps.public_url,
        }

    async def _tasks_list(self, params: Mapping[str, Any]) -> dict[str, Any]:
        query = TasksList.model_validate(params)
        records = await self.deps.store.list_tasks(
            owner=self.machine.owner, repository=query.repository, limit=query.limit
        )
        return {"tasks": [task_summary(r) for r in records]}

    async def _task_get(self, params: Mapping[str, Any]) -> dict[str, Any]:
        query = TaskGet.model_validate(params)
        record = await self._owned(query.task_id)
        # Without their details: the command shows a line for each, and 200 with them can be more than one message.
        events = await self.deps.store.list_events(record.id, after_seq=query.after_seq, limit=200, with_data=False)
        return {"task": task_summary(record), "events": [e.model_dump(mode="json") for e in events]}

    async def _task_approve(self, params: Mapping[str, Any]) -> dict[str, Any]:
        asked = TaskApprove.model_validate(params)
        record = await self._owned(asked.task_id)
        if record.status is not TaskStatus.awaiting_approval:
            raise CallError("not_awaiting_approval", f"The task is {record.status.value}, not waiting for approval.")
        stats = record.result.diff_stats if record.result else None
        if stats is not None and (stats.keys or stats.keys_unsearched) and not asked.keys_shown:
            # A command from before 1.12.0 does not ask its user: it says this instead.
            found = f"it seems to contain a key or password: {', '.join(stats.keys[:5])}" if stats.keys else ""
            why = found or "not all of it could be searched for keys and passwords"
            raise CallError("keys_in_change", f"The change was not approved, because {why}. Look at it in Superfill.")
        return {"task": task_summary(await self.deps.store.approve(record.id))}

    async def _task_cancel(self, params: Mapping[str, Any]) -> dict[str, Any]:
        record = await self._owned(TaskParams.model_validate(params).task_id)
        return {"task": task_summary(await self.deps.store.request_cancel(record.id))}

    async def _task_take(self, params: Mapping[str, Any]) -> dict[str, Any]:
        if self.role != "runner":
            raise CallError("not_runner", "Only a machine that runs tasks can take one.")
        task_id = TaskParams.model_validate(params).task_id
        current = await self._owned(task_id)
        if current.machine_id == self.machine.id and not current.status.is_terminal:
            return {"task": task_summary(current)}  # already this machine's (it may be starting right now)
        try:
            record = await self.deps.store.take_task(task_id, owner=self.machine.owner, machine_id=self.machine.id)
        except KeyError:
            raise CallError("not_found", "No such task.") from None
        except ValueError as error:
            raise CallError("not_takeable", str(error)) from None
        return {"task": task_summary(record)}

    async def _apps_running(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Links to apps that are gone leave the task's card. Results of the last moments are left alone: an app that
        started after the machine wrote this list is not on it."""
        if self.role != "runner":
            raise CallError("not_runner", "Only a machine that runs tasks has apps.")
        before = self.deps.clock.now() - APPS_SETTLE
        running = AppsRunning.model_validate(params).task_ids
        ended = await self.deps.store.end_local_apps(self.machine.id, except_for=running, before=before)
        if ended:
            log.info("local_apps_ended", count=ended)
        return {}

    async def _revoke_self(self, _params: Mapping[str, Any]) -> dict[str, Any]:
        await self.deps.store.revoke_machine(self.machine.id, owner=self.machine.owner)
        log.info("machine_logged_out")
        self._spawn(partial(self.close, "revoked", "Logged out."))
        return {}

    # ------------------------------------------------------------------------------------------------ jobs

    async def start_job(
        self, record: TaskRecord, profile: AgentProfile, sinks: Sequence[EventSink], first_seq: int
    ) -> _Job:
        # An earlier attempt's screenshots and check logs go: a task's uploads stay within one attempt's quota
        # however often it is run again.
        for folder in ("previews", "checks"):
            with contextlib.suppress(OSError, ValueError):
                await self.deps.artifacts.clear(record.id, folder)
        job = _Job(
            run_id=secrets.token_hex(8),
            record=record,
            profile=profile,
            sinks=sinks,
            next_seq=first_seq,
            finished=asyncio.get_running_loop().create_future(),
        )
        self._jobs[record.id] = job
        return job

    def end_job(self, job: _Job) -> None:
        task_id = job.record.id
        self._over.append(job.run_id)
        if self._jobs.get(task_id) is not job:
            return  # the task already runs again: its grant and uploads are the new run's
        del self._jobs[task_id]
        if job.granted:
            self.deps.grants.revoke(task_id)
        for key in [k for k in self._uploads if k[0] == task_id]:
            _unlink(self._uploads.pop(key).path)

    def _drop_uploads(self) -> None:
        for upload in self._uploads.values():
            _unlink(upload.path)
        self._uploads.clear()


_Handler = Callable[[MachineSession, Mapping[str, Any]], Awaitable[dict[str, Any]]]
_HANDLERS: dict[str, _Handler] = {
    "github_token": MachineSession._github_token,  # pyright: ignore[reportPrivateUsage]
    "model_grant": MachineSession._model_grant,  # pyright: ignore[reportPrivateUsage]
    "model_revoke": MachineSession._model_revoke,  # pyright: ignore[reportPrivateUsage]
    "artifact_put": MachineSession._artifact_put,  # pyright: ignore[reportPrivateUsage]
    "artifact_get": MachineSession._artifact_get,  # pyright: ignore[reportPrivateUsage]
    "whoami": MachineSession._whoami,  # pyright: ignore[reportPrivateUsage]
    "tasks_list": MachineSession._tasks_list,  # pyright: ignore[reportPrivateUsage]
    "task_get": MachineSession._task_get,  # pyright: ignore[reportPrivateUsage]
    "task_approve": MachineSession._task_approve,  # pyright: ignore[reportPrivateUsage]
    "task_cancel": MachineSession._task_cancel,  # pyright: ignore[reportPrivateUsage]
    "task_take": MachineSession._task_take,  # pyright: ignore[reportPrivateUsage]
    "apps_running": MachineSession._apps_running,  # pyright: ignore[reportPrivateUsage]
    "revoke_self": MachineSession._revoke_self,  # pyright: ignore[reportPrivateUsage]
}


def task_summary(record: TaskRecord) -> dict[str, Any]:
    """What the command line shows of a task. No secrets: the spec's repository, never its connection."""
    spec = record.spec
    stats = record.result.diff_stats if record.result else None
    return {
        "id": record.id,
        "title": record.title,
        "status": record.status.value,
        "repository": spec.repo.repository if spec.repo.kind == "github" else None,
        "machine_id": record.machine_id,
        "created_at": record.created_at.isoformat(),
        "finished_at": record.finished_at.isoformat() if record.finished_at else None,
        "branch": record.delivery.branch if record.delivery else None,
        "pr_url": record.delivery.pr_url if record.delivery else None,
        "summary": record.result.summary if record.result else None,
        "files_changed": len(stats.files) if stats else 0,
        "keys": stats.keys if stats else [],
        "keys_unsearched": stats.keys_unsearched if stats else False,
        "error": record.error.model_dump() if record.error else None,
        "cancel_requested": record.cancel_requested,
    }


def capped_profile(profile: AgentProfile, spec: TaskSpec, settings: Any) -> AgentProfile:
    """The profile with this server's step limits applied, as Code Factory's own runner applies them: a machine's
    settings are not the server's."""
    if profile.engine == "native":
        cap = (
            settings.native_answer_max_iterations if spec.expect == "answer" else settings.native_change_max_iterations
        )
    else:
        cap = settings.answer_max_iterations if spec.expect == "answer" else settings.change_max_iterations
    if profile.limits.max_iterations <= cap:
        return profile
    return profile.model_copy(update={"limits": profile.limits.model_copy(update={"max_iterations": cap})})


class RemoteRunner:
    """A ``TaskRun`` whose work happens on the machine at the other end of ``session``."""

    def __init__(self, session: MachineSession, sinks: Sequence[EventSink]) -> None:
        self._session = session
        self._sinks = sinks

    async def run(
        self, spec: TaskSpec, *, cancel: asyncio.Event, first_seq: int, check_env: Mapping[str, str]
    ) -> RunResult:
        session = self._session
        deps = session.deps
        artifacts_path = deps.artifacts.location(spec.id)
        try:
            record = await deps.store.get_task(spec.id)
        except Exception as error:  # nothing began yet
            raise TaskNotStarted(f"the task was not read ({type(error).__name__})", retry_in_s=BUSY_RETRY_S) from None
        if record is None:
            return empty_result(
                spec.id, TaskStatus.failed, ErrorInfo(code="task_missing", message="Gone."), artifacts_path
            )
        try:
            profile = deps.profiles.get(spec.profile)
        except CodeFactoryError as error:
            return empty_result(spec.id, TaskStatus.failed, error.to_info(), artifacts_path)
        profile = capped_profile(profile, spec, deps.settings)
        deadline = profile.limits.with_overrides(spec.limits).max_wall_seconds + RUN_GRACE_S
        keep_app_s = await self._keep_app_s(record.owner)
        job = await session.start_job(record, profile, self._sinks, first_seq)
        try:
            try:
                await session.send(
                    RunJob(
                        task_id=spec.id,
                        run_id=job.run_id,
                        first_seq=first_seq,
                        spec=spec,
                        profile=profile,
                        keep_app_s=keep_app_s,
                    )
                )
            except Exception as error:  # the connection went at this very moment: the task goes back to the queue
                log.info("machine_send_failed", task_id=spec.id, error=type(error).__name__)
                await session.close("protocol_error", "The connection broke.")
            if await _first(job.started, cancel, session.closed, wait_s=START_TIMEOUT_S) is None:
                # Given a task, a machine reports its first step within seconds. Silence means it lost it (or never
                # took it): end the connection, the task goes back to the queue and starts again on reconnect.
                log.warning("machine_did_not_start", task_id=spec.id)
                await session.close("protocol_error", "The machine did not start a task it was given.")
            first = await _first(job.finished, cancel, session.closed, wait_s=deadline)
            if first in (1, None) and not session.closed.is_set():
                # Cancelled here, or the machine went quiet past the task's time: ask it to stop and report.
                with contextlib.suppress(Exception):
                    await session.send(CancelJob(task_id=spec.id, run_id=job.run_id))
                if await _first(job.finished, session.closed, wait_s=CANCEL_WAIT_S) is None:
                    # It does not stop: the machine still holds the slot, and would turn away every next task. A new
                    # connection makes it stop everything it runs.
                    log.warning("machine_did_not_stop", task_id=spec.id)
                    await session.close("protocol_error", "The machine did not stop a task it was told to stop.")
                    if first == 1:
                        return empty_result(spec.id, TaskStatus.cancelled, MACHINE_LEFT, artifacts_path)
            if first is None and not job.finished.done():
                log.warning("machine_run_unresponsive", task_id=spec.id, after_s=deadline)
                return empty_result(
                    spec.id,
                    TaskStatus.timed_out,
                    ErrorInfo(code="machine_unresponsive", message="The machine did not finish the task in time."),
                    artifacts_path,
                )
            if job.finished.done():
                said = job.finished.result()
                if said.error is not None and said.error.code == "machine_busy":
                    if job.untouched:
                        raise TaskNotStarted("the machine is still busy", retry_in_s=BUSY_RETRY_S)
                    # Being turned away is not counted as a start, and each start has a model budget of its own.
                    log.warning("machine_busy_after_it_began", task_id=spec.id)
                    return empty_result(spec.id, TaskStatus.failed, MACHINE_NOT_BUSY, artifacts_path)
                return await self._accept(spec, job.finished.result(), artifacts_path, keep_app_s=keep_app_s)
            if session.revoked:
                return empty_result(spec.id, TaskStatus.failed, MACHINE_REVOKED, artifacts_path)
            # The connection is gone: the worker is stopping and will put the task back in the queue once it sees
            # this as cancelled. Wait for it to notice first, so the task is never cancelled for good by mistake.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(cancel.wait(), timeout=SHUTDOWN_WAIT_S)
            status = TaskStatus.cancelled if cancel.is_set() else TaskStatus.failed
            return empty_result(spec.id, status, MACHINE_LEFT, artifacts_path)
        except TaskNotStarted:
            raise
        except Exception:
            log.exception("remote_run_failed", task_id=spec.id)
            return empty_result(
                spec.id, TaskStatus.failed, ErrorInfo(code="internal_error", message="Code Factory hit an error."),
                artifacts_path,
            )  # fmt: skip
        finally:
            session.end_job(job)

    async def _keep_app_s(self, owner: str) -> int:
        """How long the machine keeps an app this task leaves running (D-59). Not at all where tasks run without
        Docker (there the app ends with the task), nor when the user turned live apps off."""
        if self._session.auth.mode != "docker":
            return 0
        try:
            stored, _ = await self._session.deps.store.get_user_settings(owner)
            enabled, _ = user_settings.live_choice(stored, default_idle_s=0)
        except Exception as error:
            log.warning("user_settings_not_read", error=type(error).__name__)
            return 0
        return int(min(self._session.deps.settings.live_max_s, 86_400)) if enabled else 0

    async def _accept(
        self, spec: TaskSpec, result: RunResult, artifacts_path: str, *, keep_app_s: int = 0
    ) -> RunResult:
        """The machine's result, made safe to store: its own paths and live apps mean nothing here, and a delivery
        counts only when its bundle actually arrived. An app on the machine itself is only a link for the user's own
        browser there: nothing here ever connects to it. Nothing here asks the database: it may be away just now, and
        the work is done."""
        task_id = spec.id
        if result.task_id != task_id or not result.status.is_terminal:
            return empty_result(
                task_id, TaskStatus.failed, ErrorInfo(code="machine_bad_result", message="The machine's result was "
                "not valid."), artifacts_path,
            )  # fmt: skip
        delivery = result.delivery
        if delivery is not None:
            # The branch a push after approval goes to is the task's, never one the machine names (its default
            # branch, say): Code Factory decides where an approved change lands.
            expected = spec.delivery.branch or default_branch(spec.prompt, spec.id)
            repo = spec.repo
            base = repo.base_branch if repo.kind == "github" and repo.work_branch is None else None
            if delivery.updates_existing and (repo.kind != "github" or repo.work_branch != delivery.branch):
                # Only a task continuing on a branch adds to it; anything else opens its own.
                delivery = delivery.model_copy(update={"updates_existing": False})
            # Nothing is pushed yet, so there is no pull request to name.
            delivery = delivery.model_copy(
                update={"pr_url": None, "pr_number": None, "pr_updated": False, "rebased_onto": None}
            )
            if (
                delivery.bundle_artifact != "delivery.bundle"
                or delivery.pushed
                or not (_SHA.match(delivery.base_sha) and _SHA.match(delivery.commit_sha))
                or len(delivery.base_branch) > 250
                or delivery.branch != expected
                or (base is not None and delivery.base_branch != base)
            ):
                log.warning("machine_delivery_refused", task_id=task_id, branch=delivery.branch, expected=expected)
                delivery = None
            elif not await self._session.deps.artifacts.exists(task_id, delivery.bundle_artifact):
                delivery = None
        artifacts = self._session.deps.artifacts
        previews = [name for name in result.previews if await artifacts.exists(task_id, f"previews/{name}")]
        local_app = result.local_app if keep_app_s and result.status is TaskStatus.succeeded else None
        if local_app is not None:
            latest = self._session.deps.clock.now() + timedelta(seconds=keep_app_s)
            title = " ".join(printable(local_app.title).split())[:80] or "App"
            local_app = local_app.model_copy(update={"title": title, "ends_at": min(local_app.ends_at, latest)})
        return result.model_copy(
            update={
                "live": None,
                "local_app": local_app,
                "artifacts_path": artifacts_path,
                "delivery": delivery,
                "previews": previews,
            }
        )


def _drop(task: asyncio.Task[Any]) -> None:
    """End it; nobody asks for its outcome any more (asyncio would report an error of it as one nobody saw)."""
    task.cancel()
    task.add_done_callback(lambda t: t.cancelled() or t.exception())


async def _first(*waits: asyncio.Future[Any] | asyncio.Event, wait_s: float | None = None) -> int | None:
    """Wait until the first of these is done (a future resolved, an event set); its position, or None on timeout."""
    tasks = [
        asyncio.create_task(item.wait())
        if isinstance(item, asyncio.Event)
        else asyncio.ensure_future(asyncio.shield(item))
        for item in waits
    ]
    try:
        done, _ = await asyncio.wait(tasks, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
    return next((index for index, task in enumerate(tasks) if task in done), None)


class _RunOnly:
    """The deliverer of a machine's worker: it only runs tasks (pushing is Code Factory's), but may drop a bundle."""

    def __init__(self, deps: GatewayDeps) -> None:
        self._deps = deps

    async def deliver(self, record: TaskRecord, *, emit: Emit) -> Any:
        raise CallError("not_supported", "Machines do not push.")

    async def discard(self, record: TaskRecord) -> None:
        if record.delivery is not None:
            await self._deps.artifacts.delete(record.id, record.delivery.bundle_artifact)


def _create(path: str) -> None:
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))


def _append(path: str, chunk: bytes) -> None:
    """Never creates the file: a chunk written after its upload was dropped would leave one nobody removes."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        write_all(fd, chunk)
    finally:
        os.close(fd)


def _unlink(path: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)

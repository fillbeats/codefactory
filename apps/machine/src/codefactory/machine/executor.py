"""Running the tasks Code Factory sends this machine (D-44).

Each task runs through the same ``TaskRunner`` as on Code Factory's own workers, with this machine's sandboxes
(Docker containers, or folders and processes in host mode) and with everything else coming from the gateway: the
GitHub token, the model token, an earlier attempt's work. When the run ends, what Code Factory shows or pushes (the
bundle, screenshots, check logs, the diff) is uploaded, then the result is sent. If the connection drops, every
running task is stopped and its sandbox removed; Code Factory puts the task back in the queue. What the agent had
changed stays here (``keep_unfinished``), and the task continues from it when it starts again (D-81).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import shutil
import stat
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from codefactory.agent import AgentEngine
from codefactory.contracts import PREVIEWS_ARTIFACT_DIR, ErrorInfo, LiveApp, RunMetrics, RunResult, TaskStatus
from codefactory.contracts.machines import TASK_ID_PATTERN, CancelJob, Finished, MachineMode, RunJob, sandbox_owner
from codefactory.core import ConfigError, Settings, get_logger, log_context, printable
from codefactory.machine.claude import (
    ClaudeCode,
    ClaudeCodeAccess,
    ClaudeModelAccess,
    runs_claude_code,
    uses_claude,
)
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
from codefactory.machine.local_apps import LocalApps
from codefactory.machine.remote import (
    FixedProfiles,
    GatewaySink,
    RemoteBroker,
    RemoteModelAccess,
    RemoteReadArtifacts,
    upload,
)
from codefactory.repo import RepoSources
from codefactory.runner import (
    ConsoleSink,
    EventSink,
    JsonlSink,
    LocalArtifactStore,
    RepoSourceFactory,
    SandboxProvider,
    TaskRunner,
)
from codefactory.runner.results import fit_result

log = get_logger(__name__)

DIFF_ARTIFACT = "diff.patch"
TASK_ID = re.compile(TASK_ID_PATTERN)
CHECK_LOGS_DIR = "checks"
CLAUDE_HINT = " To use your own Claude login, start codefactory up with --use-claude-login (Docker mode)."
UNFINISHED_KEEP_S = 7 * 24 * 3600.0
"""How long the change of an interrupted task waits here for its next start. A task that was cancelled meanwhile, or
ran in the cloud instead, never comes back for it."""


@dataclass(slots=True)
class _Running:
    run_id: str
    cancel: asyncio.Event
    task: asyncio.Task[None]
    began: bool = False


class MachineExecutor:
    """Takes ``RunJob``s from one connection and runs them, at most ``slots`` at once (the gateway sends no more)."""

    def __init__(
        self,
        *,
        settings: Settings,
        sandboxes: SandboxProvider,
        engine: AgentEngine,
        mode: MachineMode,
        runs_dir: Path,
        machine_id: str,
        git_url: str = "https://github.com",
        console: bool = False,
        keep_runs: bool = False,
        share_cli_logins: bool = False,
        claude_host: str | None = None,
        claude_code: ClaudeCode | None = None,
        slots: int = 1,
        apps: LocalApps | None = None,
        pass_env: Mapping[str, str] | None = None,
        repo_sources: Callable[[GatewayConnection, str], RepoSourceFactory] | None = None,
        able: Callable[[], Awaitable[object]] | None = None,
        no_room: Callable[[], ErrorInfo | None] | None = None,
    ) -> None:
        """``git_url``: the server's Git host (its welcome message). Only cloned from, never an exception in the
        firewall: a server must not open this computer's own network by naming an address in it.
        ``apps`` keeps the web apps that tasks leave running and removes sandboxes they leave behind (Docker mode
        only); None: apps end with their task.
        ``claude_host``: set when the user lets tasks on a Claude profile use this computer's Claude login (D-102);
        the address their sandboxes reach it at (``claude.bind_host``).
        ``pass_env``: variables of the user's shell that they want tasks to have (``passed_env``).
        ``able`` raises a ``ConfigError`` when this computer cannot run a task now (Docker went away).
        ``no_room`` says why a running task must stop (this computer's disk is almost full: ``room``).
        ``repo_sources`` (tests): where a task's repository comes from, instead of a GitHub clone with a token
        from the gateway."""
        self._settings = settings
        self._git_url = git_url
        self._sandboxes = sandboxes
        self._engine = engine
        self._mode = mode
        self._runs_dir = runs_dir
        self._artifacts = LocalArtifactStore(runs_dir)
        self._owner = sandbox_owner(machine_id)
        self._console = console
        self._keep_runs = keep_runs
        self._repo_sources = repo_sources
        self._able = able
        self._no_room = no_room
        self._share_cli_logins = share_cli_logins
        self._claude_host = claude_host
        self._claude_code = claude_code
        self._pass_env = dict(pass_env or {})
        self._slots = max(1, slots)
        self._apps = apps if mode == "docker" else None
        self._running: dict[str, _Running] = {}
        self._connection: GatewayConnection | None = None
        self._telling: asyncio.Task[None] | None = None
        self.finished: asyncio.Queue[RunResult] = asyncio.Queue()

    def bind(self, connection: GatewayConnection) -> None:
        self._connection = connection
        if self._apps is not None:
            self._telling = asyncio.create_task(tell_apps(connection, self._apps), name="codefactory-tell-apps")

    async def on_unreadable(self, task_id: str, run_id: str) -> None:
        """A task this version cannot read: it ends with "update codefactory" instead of being offered forever."""
        if self._connection is not None:
            result = failed_result(task_id, OUTDATED, "")
            with contextlib.suppress(ConnectError):
                await self._connection.send(Finished(task_id=task_id, run_id=run_id, result=result))

    @property
    def busy(self) -> int:
        return len(self._running)

    async def on_run(self, job: RunJob) -> None:
        if job.task_id in self._running or len(self._running) >= self._slots:
            # Every slot taken (or an earlier run of this very task still stopping). Whatever the gateway says, this
            # computer never runs more at once. Nothing of the task ran: the gateway offers it again later.
            log.warning("task_refused_busy", task_id=job.task_id, slots=self._slots)
            await self._give_back(job)
            return
        cancel = asyncio.Event()
        task = asyncio.create_task(self._run_or_give_back(job, cancel), name=f"codefactory-task-{job.task_id}")
        self._running[job.task_id] = _Running(run_id=job.run_id, cancel=cancel, task=task)
        task.add_done_callback(lambda _t: self._running.pop(job.task_id, None))

    async def on_cancel(self, message: CancelJob) -> None:
        running = self._running.get(message.task_id)
        if running is not None and running.run_id == message.run_id:
            log.info("task_cancel_requested", task_id=message.task_id)
            running.cancel.set()

    async def stop_all(self) -> None:
        """The connection is gone or the machine is stopping: stop every task and wait for their clean-up."""
        if self._telling is not None:
            self._telling.cancel()
        for running in list(self._running.values()):
            running.cancel.set()
        tasks = [r.task for r in self._running.values()]
        if not tasks:
            return
        _, stuck = await asyncio.wait(tasks, timeout=STOP_WAIT_S)
        if stuck:  # a clean-up that hangs must not keep the machine from reconnecting or stopping
            log.error("tasks_did_not_stop", count=len(stuck), after_s=STOP_WAIT_S)
            for task in stuck:
                task.cancel()
            await asyncio.wait(stuck, timeout=30)

    async def _give_back(self, job: RunJob) -> None:
        """Before anything of the task ran: that does not count as one of its attempts."""
        busy = ErrorInfo(code="machine_busy", message="The machine is still busy with other work.")
        result = failed_result(job.task_id, busy, self._artifacts.location(job.task_id))
        if self._connection is not None:
            with contextlib.suppress(ConnectError):
                await self._connection.send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))

    async def _run_or_give_back(self, job: RunJob, cancel: asyncio.Event) -> None:
        """Without Docker each task that comes would fail at once, for as long as it is away. The task goes back
        instead, and the connection ends: ``codefactory up`` connects again when Docker is there."""
        try:
            if self._able is not None:
                await self._able()
        except Exception as error:
            reason = error.message if isinstance(error, ConfigError) else type(error).__name__
            log.warning("task_given_back", task_id=job.task_id, reason=reason)
            await self._give_back(job)
            if self._connection is not None and not any(run.began for run in self._running.values()):
                await self._connection.close()
            return
        if (running := self._running.get(job.task_id)) is not None:
            running.began = True
        await self._run(job, cancel)

    async def _run(self, job: RunJob, cancel: asyncio.Event) -> None:
        """Run the task and always report: a result Code Factory can store, whatever went wrong here (a crash, an
        upload refused). Only a lost connection goes unreported; Code Factory then puts the task back in the queue."""
        connection = self._connection
        if connection is None:
            return
        if self._apps is not None:
            self._apps.begins(job.task_id)
        with log_context(task_id=job.task_id):
            log.info("task_started", profile=job.profile.name, mode=self._mode)
            watcher = asyncio.create_task(_cancel_when_closed(connection, cancel))
            app_told = False  # Code Factory knows of the app the task left running
            told = False  # Code Factory knows how the task ended
            try:
                refusal = refuse(
                    job, share_cli_logins=self._share_cli_logins, claude_code=self._claude_code is not None
                )
                if refusal is not None:
                    result = failed_result(job.task_id, refusal, self._artifacts.location(job.task_id))
                else:
                    try:
                        result = await self._runner(connection, job).run(
                            job.spec, cancel=cancel, first_seq=job.first_seq
                        )
                    except Exception:
                        log.exception("task_crashed_on_machine")
                        result = failed_result(
                            job.task_id,
                            ErrorInfo(code="machine_error", message="The machine hit an error running the task."),
                            self._artifacts.location(job.task_id),
                        )
                if result.live is not None:
                    result = await self._keep_app(job, result, result.live)
                result = fit_result(result)  # it is one message, and Code Factory takes none over 2 MB
                if connection.closed.is_set():
                    log.info("task_stopped_connection_lost")
                    return
                await self._upload(connection, job.task_id, result)
                try:
                    await connection.send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))
                except ConnectError:
                    raise
                except Exception as error:  # it cannot be sent as it is: said so, or the task would never end
                    log.error("task_result_not_sendable", error=type(error).__name__)
                    result = failed_result(job.task_id, UNREPORTABLE, self._artifacts.location(job.task_id))
                    await connection.send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))
                told = True
                app_told = result.local_app is not None
                log.info("task_finished", status=result.status.value)
                await self.finished.put(result)
            except ConnectError as error:
                log.warning("task_not_reported", reason=str(error))
            finally:
                watcher.cancel()
                if self._apps is not None:
                    self._apps.ended(job.task_id)
                    if not app_told:  # nobody has its link; or the task runs again
                        await self._apps.stop(job.task_id)
                if not self._keep_runs:
                    if told:
                        remove_run_folder(self._runs_dir, job.task_id)
                    else:
                        keep_unfinished(self._runs_dir, job.task_id)

    def _runner(self, connection: GatewayConnection, job: RunJob) -> TaskRunner:
        sinks: list[EventSink] = [GatewaySink(connection, job.run_id), JsonlSink(self._artifacts)]
        if self._console:
            sinks.append(ConsoleSink())
        settings = self._settings
        model_access: ClaudeCodeAccess | ClaudeModelAccess | RemoteModelAccess
        if self._claude_code is not None and self._mode == "docker" and runs_claude_code(job.profile):
            model_access = ClaudeCodeAccess(host=self._claude_code.host, credential=self._claude_code.credential)
            allowed = [*settings.sandbox_private_allow, model_access.sandbox_target]
            settings = settings.model_copy(update={"sandbox_private_allow": allowed})  # this task's sandbox only
        elif self._claude_host is not None and self._mode == "docker" and uses_claude(job.profile):
            model_access = ClaudeModelAccess(job.task_id, host=self._claude_host)
            allowed = [*settings.sandbox_private_allow, model_access.sandbox_target]
            settings = settings.model_copy(update={"sandbox_private_allow": allowed})  # this task's sandbox only
        else:
            hint = CLAUDE_HINT if uses_claude(job.profile) else ""
            model_access = RemoteModelAccess(connection, job.task_id, docker_sandbox=self._mode == "docker", hint=hint)
        return TaskRunner(
            sandboxes=self._sandboxes,
            engine=self._engine,
            repo_sources=(
                self._repo_sources(connection, job.task_id)
                if self._repo_sources is not None
                else RepoSources(RemoteBroker(connection, job.task_id), git_url=self._git_url)
            ),
            profiles=FixedProfiles(job.profile),
            sinks=sinks,
            artifacts=RemoteReadArtifacts(self._artifacts, connection, job.task_id),
            settings=settings,
            owner=self._owner,
            model_access=model_access,
            keep_live=self._apps is not None and self._apps.keeps and job.keep_app_s > 0,
            sandbox_env=self._pass_env,
            no_room=self._no_room,
        )

    async def _keep_app(self, job: RunJob, result: RunResult, live: LiveApp) -> RunResult:
        """The app the agent left running, opened on this computer. Code Factory gets its link and nothing else: the
        sandbox and its address mean nothing there."""
        assert self._apps is not None  # noqa: S101 - the runner keeps an app only then
        try:
            app = await self._apps.keep(job.task_id, live, seconds=job.keep_app_s)
        except Exception as error:  # the work is done all the same; ``LocalApps`` removes the sandbox
            log.warning("app_not_kept", error=type(error).__name__)
            app = None
        return result.model_copy(update={"live": None, "local_app": app})

    async def _upload(self, connection: GatewayConnection, task_id: str, result: RunResult) -> None:
        """What Code Factory keeps of the run: the bundle (it pushes it after approval), the screenshots and check
        logs (the user sees them), the diff (to resume the task). Each one that is missing is skipped, and one that is
        refused does not keep the others back. The end is reported all the same: Code Factory drops a delivery whose
        bundle is missing."""
        names: list[str] = []
        if result.delivery is not None:
            names.append(result.delivery.bundle_artifact)
        names.append(DIFF_ARTIFACT)
        names += [f"{PREVIEWS_ARTIFACT_DIR}/{name}" for name in result.previews]
        names += [f"{CHECK_LOGS_DIR}/{n}.log" for n in range(1, len(result.checks) + 1)]
        for name in names:
            try:
                data = await self._artifacts.read_bytes(task_id, name)
            except (FileNotFoundError, OSError):
                continue
            try:
                await upload(connection, task_id, name, data)
            except ConnectError:
                raise
            except Exception as error:
                code = error.code if isinstance(error, CallFailed) else type(error).__name__
                log.warning("task_upload_failed", name=name, code=code, reason=printable(str(error))[:200])
                if code == "timeout":  # it does not answer: each of the others would wait as long
                    return


async def _cancel_when_closed(connection: GatewayConnection, cancel: asyncio.Event) -> None:
    await connection.wait_closed()
    cancel.set()


TELL_APPS_S = 60.0
TELL_APPS_AGAIN = 10
"""So many times longer until it is told again when it did not answer: a server that does not know the question never
does, and one that was only slow must not show a link for ever."""


async def tell_apps(connection: GatewayConnection, apps: LocalApps) -> None:
    """Code Factory shows a link as long as the app behind it runs, and only this computer knows how long that is: it is
    told which ones do when the machine connects, whenever one starts or stops, and every minute. (Another app may get
    the port of one that ended: an old link would then open the wrong one.)"""
    while not connection.closed.is_set():
        pause_s = TELL_APPS_S
        try:
            await connection.call("apps_running", {"task_ids": apps.tasks}, wait_s=TELL_APPS_S)
        except CallFailed as error:
            log.warning("apps_not_told", reason=error.code)
            if error.code == "timeout":
                pause_s *= TELL_APPS_AGAIN
        except ConnectError:
            return
        await apps.changed(wait_s=pause_s)


EXECUTOR_READY_S = 120.0
STOP_WAIT_S = 120.0


class ExecutorSlot:
    """Where the connection hands tasks to the executor. The gateway may send a task the moment the machine is
    connected, before the executor exists (it is built from the welcome message): the task waits for it here instead
    of being lost. One that waits too long is dropped; the gateway sees no start and puts it back in the queue."""

    def __init__(self) -> None:
        self._executor: MachineExecutor | None = None
        self._ready = asyncio.Event()

    def set(self, executor: MachineExecutor) -> None:
        self._executor = executor
        self._ready.set()

    def clear(self) -> None:
        self._executor = None
        self._ready.clear()

    async def on_run(self, job: RunJob) -> None:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=EXECUTOR_READY_S)
        except TimeoutError:
            log.warning("task_dropped_not_ready", task_id=job.task_id)
            return
        if self._executor is not None:
            await self._executor.on_run(job)

    async def on_cancel(self, message: CancelJob) -> None:
        """After its task, which may be waiting here too: a cancel that found no executor would be lost."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout=EXECUTOR_READY_S)
        if self._executor is not None:
            await self._executor.on_cancel(message)

    async def on_unreadable(self, task_id: str, run_id: str) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout=EXECUTOR_READY_S)
        if self._executor is not None:
            await self._executor.on_unreadable(task_id, run_id)


def refuse(job: RunJob, *, share_cli_logins: bool = False, claude_code: bool = False) -> ErrorInfo | None:
    """What this machine never runs, whatever the server says (the message's own checks repeated here: they guard the
    user's files). None: it may run."""
    if not TASK_ID.fullmatch(job.task_id) or job.spec.id != job.task_id:
        return ErrorInfo(code="machine_refused", message="The task's id is not valid.")
    if job.spec.repo.kind != "github" or job.spec.hidden_checks_dir is not None:
        return ErrorInfo(code="machine_refused", message="A machine runs GitHub repositories only.")
    if runs_claude_code(job.profile):
        if not claude_code:
            return ErrorInfo(
                code="claude_not_shared",
                message="This task's agent is Claude Code with your own login or API key. Start codefactory up in "
                "Docker mode with --use-anthropic-key, or with --use-claude-login and CLAUDE_CODE_OAUTH_TOKEN set, or "
                "pick another model.",
            )
    elif job.profile.engine == "native" and not share_cli_logins:
        return ErrorInfo(
            code="cli_login_not_shared",
            message="This task's agent signs in with the machine's own CLI login, which this machine does not share. "
            "Start it with codefactory up --share-cli-logins, or pick another model.",
        )
    return None


UNREPORTABLE = ErrorInfo(
    code="machine_error", message="The task ran, but its result could not be sent to Code Factory."
)
OUTDATED = ErrorInfo(
    code="machine_outdated",
    message="The codefactory command on this machine is too old for this task. Update it with codefactory update, then "
    "start the task again.",
)


def failed_result(task_id: str, error: ErrorInfo, artifacts_path: str) -> RunResult:
    return RunResult(
        task_id=task_id,
        status=TaskStatus.failed,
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


def remove_run_folder(runs_dir: Path, task_id: str) -> None:
    """Delete one task's local artifacts: only a folder directly in ``runs_dir``, never through a link."""
    if not TASK_ID.fullmatch(task_id):
        return
    folder = runs_dir / task_id
    if folder.is_symlink() or folder.resolve().parent != runs_dir.resolve():
        log.error("run_folder_not_removed", task_id=task_id)
        return
    shutil.rmtree(folder, ignore_errors=True)


def keep_unfinished(runs_dir: Path, task_id: str) -> bool:
    """Of an interrupted task only the change its agent had made so far is kept, for its next start; the rest (steps,
    screenshots, logs) is written again then. False: there was none, or it waited too long."""
    folder = runs_dir / task_id
    diff = folder / DIFF_ARTIFACT
    try:
        about = diff.lstat()
        usable = stat.S_ISREG(about.st_mode) and about.st_size > 0 and time.time() - about.st_mtime < UNFINISHED_KEEP_S
    except OSError:
        usable = False
    if not usable or not TASK_ID.fullmatch(task_id) or folder.is_symlink():
        remove_run_folder(runs_dir, task_id)
        return False
    for path in folder.iterdir():
        if path == diff:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                path.unlink()
    return True


def ensure_runs_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


__all__ = [
    "ExecutorSlot",
    "MachineExecutor",
    "ensure_runs_dir",
    "failed_result",
    "keep_unfinished",
    "refuse",
    "remove_run_folder",
]

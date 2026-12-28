"""Running the tasks Code Factory sends this machine (D-44).

Each task runs through the same ``TaskRunner`` as on Code Factory's own workers, with this machine's sandboxes
(Docker containers, or folders and processes in host mode) and with everything else coming from the gateway: the
GitHub token, the model token, an earlier attempt's work. When the run ends, what Code Factory shows or pushes (the
bundle, screenshots, check logs, the diff) is uploaded, then the result is sent. If the connection drops, every
running task is stopped and its sandbox removed; Code Factory puts the task back in the queue.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from codefactory.agent import AgentEngine
from codefactory.contracts import PREVIEWS_ARTIFACT_DIR, RunResult
from codefactory.contracts.machines import Finished, MachineMode, RunJob
from codefactory.core import Settings, get_logger, log_context
from codefactory.machine.connection import CallFailed, ConnectError, GatewayConnection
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

log = get_logger(__name__)

DIFF_ARTIFACT = "diff.patch"
CHECK_LOGS_DIR = "checks"


@dataclass(slots=True)
class _Running:
    cancel: asyncio.Event
    task: asyncio.Task[None]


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
        machine_name: str,
        console: bool = False,
        keep_runs: bool = False,
        repo_sources: Callable[[GatewayConnection, str], RepoSourceFactory] | None = None,
    ) -> None:
        """``repo_sources`` (tests): where a task's repository comes from, instead of a GitHub clone with a token
        from the gateway."""
        self._settings = settings
        self._sandboxes = sandboxes
        self._engine = engine
        self._mode = mode
        self._runs_dir = runs_dir
        self._artifacts = LocalArtifactStore(runs_dir)
        self._owner = f"machine-{machine_name}"
        self._console = console
        self._keep_runs = keep_runs
        self._repo_sources = repo_sources
        self._running: dict[str, _Running] = {}
        self._connection: GatewayConnection | None = None
        self.finished: asyncio.Queue[RunResult] = asyncio.Queue()

    def bind(self, connection: GatewayConnection) -> None:
        self._connection = connection

    @property
    def busy(self) -> int:
        return len(self._running)

    async def on_run(self, job: RunJob) -> None:
        if job.task_id in self._running:
            log.warning("task_already_running", task_id=job.task_id)
            return
        cancel = asyncio.Event()
        task = asyncio.create_task(self._run(job, cancel), name=f"codefactory-task-{job.task_id}")
        self._running[job.task_id] = _Running(cancel=cancel, task=task)
        task.add_done_callback(lambda _t: self._running.pop(job.task_id, None))

    async def on_cancel(self, task_id: str) -> None:
        running = self._running.get(task_id)
        if running is not None:
            log.info("task_cancel_requested", task_id=task_id)
            running.cancel.set()

    async def stop_all(self) -> None:
        """The connection is gone or the machine is stopping: stop every task and wait for their clean-up."""
        for running in list(self._running.values()):
            running.cancel.set()
        tasks = [r.task for r in self._running.values()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, job: RunJob, cancel: asyncio.Event) -> None:
        connection = self._connection
        if connection is None:
            return
        with log_context(task_id=job.task_id):
            log.info("task_started", profile=job.profile.name, mode=self._mode)
            watcher = asyncio.create_task(_cancel_when_closed(connection, cancel))
            try:
                result = await self._runner(connection, job).run(
                    job.spec, cancel=cancel, first_seq=job.first_seq, check_env=job.check_env
                )
                if connection.closed.is_set():
                    log.info("task_stopped_connection_lost")
                    return
                await self._upload(connection, job.task_id, result)
                await connection.send(Finished(task_id=job.task_id, result=result))
                log.info("task_finished", status=result.status.value)
                await self.finished.put(result)
            except (ConnectError, CallFailed) as error:
                log.warning("task_not_reported", reason=str(error))
            except Exception:
                log.exception("task_crashed_on_machine")
            finally:
                watcher.cancel()
                if not self._keep_runs:
                    shutil.rmtree(self._runs_dir / job.task_id, ignore_errors=True)

    def _runner(self, connection: GatewayConnection, job: RunJob) -> TaskRunner:
        sinks: list[EventSink] = [GatewaySink(connection), JsonlSink(self._artifacts)]
        if self._console:
            sinks.append(ConsoleSink())
        return TaskRunner(
            sandboxes=self._sandboxes,
            engine=self._engine,
            repo_sources=(
                self._repo_sources(connection, job.task_id)
                if self._repo_sources is not None
                else RepoSources(RemoteBroker(connection, job.task_id), git_url=self._settings.github_git_url)
            ),
            profiles=FixedProfiles(job.profile),
            sinks=sinks,
            artifacts=RemoteReadArtifacts(self._artifacts, connection, job.task_id),
            settings=self._settings,
            owner=self._owner,
            model_access=RemoteModelAccess(connection, job.task_id, docker_sandbox=self._mode == "docker"),
            keep_live=False,
        )

    async def _upload(self, connection: GatewayConnection, task_id: str, result: RunResult) -> None:
        """What Code Factory keeps of the run: the bundle (it pushes it after approval), the screenshots and check
        logs (the user sees them), the diff (to resume the task). Each one that is missing is skipped."""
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
            await upload(connection, task_id, name, data)


async def _cancel_when_closed(connection: GatewayConnection, cancel: asyncio.Event) -> None:
    await connection.wait_closed()
    cancel.set()


def ensure_runs_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


__all__ = ["MachineExecutor", "ensure_runs_dir"]

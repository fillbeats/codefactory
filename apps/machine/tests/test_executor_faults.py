"""A task on a user's computer whose every call fails once: to its sandbox, to its agent, to Code Factory, and to the
app it leaves running. Code Factory is told of an end once, unless the connection is gone; nothing is left here."""

from __future__ import annotations

import asyncio
import inspect
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest

from codefactory.agent.testing import LocalAgentWorkspace, Script, ScriptedAgentEngine
from codefactory.agent.types import AgentWorkspace
from codefactory.contracts import AgentProfile, Delivery, GitHubRepoSource, ModelRef, TaskSpec, TaskStatus
from codefactory.contracts.machines import CancelJob, Finished, RunJob, sandbox_owner
from codefactory.core import SandboxError, Settings
from codefactory.machine.connection import CallFailed, ConnectError
from codefactory.machine.executor import ExecutorSlot, MachineExecutor
from codefactory.machine.local_apps import LocalApps
from codefactory.repo import RepoBaseline
from codefactory.runner import TaskRunner
from codefactory.sandbox.testing import FakeSandboxProvider

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"
RUN = "0123456789abcdef"
AT_ONCE = 8


@dataclass
class Trap:
    """Counts the calls, and at one of them does something else first."""

    at: int = -1
    then: Callable[[], None] = lambda: None
    calls: list[str] = field(default_factory=list[str])

    def step(self, name: str) -> None:
        self.calls.append(name)
        if len(self.calls) - 1 == self.at:
            self.then()


class Watched:
    def __init__(self, inner: Any, trap: Trap, name: str) -> None:
        self._inner, self._trap, self._name = inner, trap, name

    def __getattr__(self, attr: str) -> Any:
        found = getattr(self._inner, attr)
        if not inspect.iscoroutinefunction(found):
            return found

        async def later(*args: Any, **kwargs: Any) -> Any:
            self._trap.step(f"{self._name}.{attr}")
            return await found(*args, **kwargs)

        return later


class Engine:
    def __init__(self, inner: ScriptedAgentEngine, trap: Trap) -> None:
        self._inner, self._trap = inner, trap

    async def open(self, **kwargs: Any) -> Any:
        self._trap.step("engine.open")
        opened = await self._inner.open(**kwargs)
        return replace(
            opened,
            session=cast(Any, Watched(opened.session, self._trap, "session")),
            workspace=cast(Any, Watched(opened.workspace, self._trap, "workspace")),
        )


class Gateway:
    """The connection to Code Factory."""

    def __init__(self, trap: Trap) -> None:
        self.closed = asyncio.Event()
        self.trap = trap
        self.finished: list[Finished] = []
        self.revoked = 0
        self.apps: list[list[str]] = []

    async def send(self, message: Any) -> None:
        self.trap.step(f"send {type(message).__name__}")
        if self.closed.is_set():
            raise ConnectError("The connection to Code Factory closed.")
        if isinstance(message, Finished):
            self.finished.append(message)

    async def call(self, method: str, params: dict[str, Any], *, wait_s: float = 0) -> dict[str, Any]:
        if method == "apps_running":  # not part of the task: every minute, and whenever an app starts or stops
            self.apps.append(params["task_ids"])
            return {}
        self.trap.step(f"call {method}")
        if self.closed.is_set():
            raise ConnectError("The connection to Code Factory closed.")
        self.revoked += method == "model_revoke"
        return {"base_url": "http://127.0.0.1:8782/m/v1", "api_key": "sk-cf-t"} if method == "model_grant" else {}

    async def wait_closed(self) -> None:
        await self.closed.wait()

    async def close(self) -> None:
        self.closed.set()


class Sandboxes(FakeSandboxProvider):
    async def live_url(self, sandbox_id: str) -> str | None:
        return "http://127.0.0.1:59000"


class Repo:
    async def materialize(self, target: Any, *, workdir: str) -> RepoBaseline:
        await target.upload(b"# fixture\n", f"{workdir}/README.md")
        done = await target.execute(
            "git init -q -b main && git add -A && git -c user.name=cf -c user.email=cf@localhost commit -q -m base "
            "--no-verify && git rev-parse HEAD"
        )
        assert done.exit_code == 0, done.stderr
        return RepoBaseline(workdir=workdir, baseline_sha=done.stdout.split()[-1], had_git=True, branch="main")


async def write_hello(ws: AgentWorkspace) -> None:
    await ws.upload(b"hello\n", f"{ws.workdir}/HELLO.md")


@dataclass
class Machine:
    executor: MachineExecutor
    gateway: Gateway
    sandboxes: Sandboxes
    apps: LocalApps
    runs: Path

    async def run(self, first_seq: int = 1) -> None:
        self.executor.bind(cast(Any, self.gateway))
        await self.executor.on_run(job().model_copy(update={"first_seq": first_seq}))
        async with asyncio.timeout(30):
            while self.executor.busy:  # noqa: ASYNC110
                await asyncio.sleep(0.01)


def job() -> RunJob:
    spec = TaskSpec(
        id=TASK,
        prompt="Add HELLO.md",
        repo=GitHubRepoSource(repository="acme/web", user_id="u", connection_id="c"),
        checks=["test -f HELLO.md"],
        delivery=Delivery(mode="pull_request"),
    )
    profile = AgentProfile(name="p", model=ModelRef(model="m"))
    return RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec, profile=profile, keep_app_s=600)


def machine(root: Path, trap: Trap, act: Callable[[AgentWorkspace], Awaitable[None]] = write_hello) -> Machine:
    sandboxes, gateway = Sandboxes(), Gateway(trap)
    engine = ScriptedAgentEngine(
        Script(act=act, summary="Added HELLO.md"),
        workspace_factory=lambda wd: LocalAgentWorkspace(root / "sandbox", workdir=wd),
    )
    apps = LocalApps(
        lambda: sandboxes, owner=sandbox_owner("m"), disk_limit=1 << 40, no_room=lambda: None, check_every_s=0.05
    )
    executor = MachineExecutor(
        settings=Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        sandboxes=cast(Any, Watched(sandboxes, trap, "sandboxes")),
        engine=cast(Any, Engine(engine, trap)),
        mode="docker",
        runs_dir=root / "runs",
        machine_id="m",
        apps=cast(Any, WatchedApps(apps, trap)),
        repo_sources=lambda _c, _t: lambda _spec: cast(Any, Watched(Repo(), trap, "repo")),
        able=lambda: able(trap),
    )
    return Machine(executor, gateway, sandboxes, apps, root / "runs")


async def able(trap: Trap) -> None:
    trap.step("able")


class WatchedApps(Watched):
    """The apps it keeps; ``changed`` is no step of a task."""

    def __init__(self, inner: LocalApps, trap: Trap) -> None:
        super().__init__(inner, trap, "apps")

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._inner, attr) if attr == "changed" else super().__getattr__(attr)


@pytest.fixture(autouse=True)
def an_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``cf-live`` says that the agent left an app running. A task that failed is not looked at again seconds later."""
    monkeypatch.setitem(cast(Any, TaskRunner.__init__).__kwdefaults__, "explain_after_s", (0.0,))
    tool = tmp_path / "bin" / "cf-live"
    tool.parent.mkdir()
    tool.write_text('#!/bin/bash\necho \'{"ok":true,"port":5173,"title":"Shop"}\'\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:/usr/bin:/bin")


async def calls_of_a_task(root: Path) -> list[str]:
    trap = Trap()
    one = machine(root, trap)
    await one.run()
    (told,) = one.gateway.finished
    assert told.result.status is TaskStatus.succeeded, told.result.error
    assert told.result.local_app is not None and told.result.live is None and told.result.delivery is not None
    assert one.gateway.revoked == 1 and not (one.runs / TASK).exists()
    assert len(one.sandboxes.active) == 1  # the app's
    await one.executor.stop_all()
    await one.apps.stop_all()
    assert not one.sandboxes.active
    return trap.calls


async def each(count: int, run: Callable[[int], Awaitable[None]], calls: list[str]) -> None:
    room = asyncio.Semaphore(AT_ONCE)

    async def one(n: int) -> str | None:
        async with room:
            try:
                await run(n)
            except (Exception, asyncio.CancelledError) as problem:
                return f"call {n} ({calls[n]}): {type(problem).__name__}: {str(problem).splitlines()[:1]}"
            return None

    wrong = [w for w in await asyncio.gather(*(one(n) for n in range(count))) if w is not None]
    assert wrong == [], "\n" + "\n".join(wrong)


@pytest.mark.parametrize(
    "error",
    [
        lambda: RuntimeError("broken"),
        lambda: OSError(28, "No space left on device"),
        lambda: SandboxError("docker_unavailable", "Docker is not reachable."),
        lambda: CallFailed("timeout", "Code Factory did not answer."),
    ],
    ids=["unknown", "disk", "docker", "gateway"],
)
async def test_code_factory_is_told_once_whatever_fails(tmp_path: Path, error: Callable[[], Exception]) -> None:
    calls = await calls_of_a_task(tmp_path / "right")

    async def run(n: int) -> None:
        def fail() -> None:
            raise error()

        one = machine(tmp_path / str(n), Trap(n, fail))
        await one.run()
        assert [m.task_id for m in one.gateway.finished] == [TASK], "told of no end, or of two"
        told = one.gateway.finished[0].result
        assert (told.error is None) == (told.status is TaskStatus.succeeded)
        kept = one.apps.tasks
        assert kept == ([TASK] if told.local_app is not None else []), "an app nobody was told of"
        assert not (one.runs / TASK).exists()
        await one.executor.stop_all()
        await one.apps.stop_all()
        assert not one.sandboxes.active, "a sandbox was left"

    await each(len(calls), run, calls)


async def test_a_connection_that_breaks_at_any_call_leaves_only_the_change_here(tmp_path: Path) -> None:
    calls = await calls_of_a_task(tmp_path / "right")

    async def run(n: int) -> None:
        trap = Trap(n)
        one = machine(tmp_path / str(n), trap)
        trap.then = one.gateway.closed.set
        await one.run()
        assert len(one.gateway.finished) <= 1
        assert not one.apps.tasks, "the task runs again: its app is nobody's"
        left = [path.name for path in (one.runs / TASK).glob("*")]
        assert left == ["diff.patch"] or not (one.runs / TASK).exists(), left
        assert not (left and one.gateway.finished), "it was told of: nobody needs it"
        await one.executor.stop_all()
        await one.apps.stop_all()
        assert not one.sandboxes.active

    await each(len(calls), run, calls)


async def test_a_task_continues_from_what_it_had_done_when_the_connection_broke(tmp_path: Path) -> None:
    """A laptop that slept, or lost its network for a moment, cost the task everything its agent had done."""
    calls = await calls_of_a_task(tmp_path / "right")
    done = [n for n in range(len(calls)) if n > calls.index("session.start") and not calls[n].startswith("apps.")]
    assert len(done) > 10
    continued: list[int] = []

    async def run(n: int) -> None:
        root = tmp_path / str(n)
        trap = Trap(n)
        before = machine(root, trap)
        trap.then = before.gateway.closed.set
        await before.run()
        await before.executor.stop_all()
        await before.apps.stop_all()
        if before.gateway.finished:  # it broke when all was said
            return
        shutil.rmtree(root / "sandbox")
        seen: list[bool] = []

        async def look(ws: AgentWorkspace) -> None:
            seen.append((await ws.execute("test -f HELLO.md")).exit_code == 0)
            await ws.upload(b"more\n", f"{ws.workdir}/MORE.md")

        after = machine(root, Trap(), act=look)
        await after.run(first_seq=20)
        (told,) = after.gateway.finished
        assert told.result.status is TaskStatus.succeeded, told.result.error
        assert not (after.runs / TASK).exists()
        await after.executor.stop_all()
        await after.apps.stop_all()
        assert seen == [True], "the agent began from nothing"
        assert told.result.diff_stats is not None
        assert sorted(told.result.diff_stats.files) == ["HELLO.md", "MORE.md"]
        continued.append(n)

    await each(len(calls), lambda n: run(n) if n in done else asyncio.sleep(0), calls)
    assert len(continued) > 5


async def test_a_task_can_be_cancelled_at_any_call(tmp_path: Path) -> None:
    calls = await calls_of_a_task(tmp_path / "right")

    async def run(n: int) -> None:
        trap = Trap(n)
        one = machine(tmp_path / str(n), trap)
        slot = ExecutorSlot()
        slot.set(one.executor)
        cancels: list[asyncio.Task[None]] = []
        trap.then = lambda: cancels.append(asyncio.create_task(slot.on_cancel(CancelJob(task_id=TASK, run_id=RUN))))
        await one.run()
        (told,) = one.gateway.finished
        assert told.result.status in (TaskStatus.cancelled, TaskStatus.succeeded), told.result.error
        if told.result.status is TaskStatus.cancelled:
            assert told.result.delivery is None and told.result.local_app is None and not one.apps.tasks
        await one.executor.stop_all()
        await one.apps.stop_all()
        assert not one.sandboxes.active

    await each(len(calls), run, calls)


async def test_a_cancel_of_an_earlier_run_does_not_stop_this_one(tmp_path: Path) -> None:
    trap = Trap(3)
    one = machine(tmp_path / "one", trap)
    old = CancelJob(task_id=TASK, run_id="fedcba9876543210")
    kept: list[asyncio.Task[None]] = []
    trap.then = lambda: kept.append(asyncio.create_task(one.executor.on_cancel(old)))
    await one.run()
    assert kept and one.gateway.finished[0].result.status is TaskStatus.succeeded
    await one.apps.stop_all()
    await one.executor.stop_all()


async def test_a_task_of_a_newer_server_ends_with_what_to_do(tmp_path: Path) -> None:
    one = machine(tmp_path / "one", Trap())
    slot = ExecutorSlot()
    asked = asyncio.create_task(slot.on_unreadable(TASK, RUN))
    await asyncio.sleep(0)
    one.executor.bind(cast(Any, one.gateway))
    slot.set(one.executor)
    await asyncio.wait_for(asked, 5)
    (told,) = one.gateway.finished
    assert told.result.error is not None and told.result.error.code == "machine_outdated"
    await one.executor.stop_all()
    await one.apps.stop_all()


@pytest.mark.parametrize("refused", ["delivery.bundle", "diff.patch"])
async def test_one_file_that_is_refused_does_not_keep_the_others_back(tmp_path: Path, refused: str) -> None:
    """The bundle goes first. When it was refused, the diff was not sent either, and "resume" began from nothing."""
    one = machine(tmp_path / "one", Trap())
    sent: list[str] = []
    call = one.gateway.call

    async def picky(method: str, params: dict[str, Any], *, wait_s: float = 0) -> dict[str, Any]:
        if method == "artifact_put":
            sent.append(params["name"])
            if params["name"] == refused:
                raise CallFailed("too_large", "This file is too large.")
        return await call(method, params, wait_s=wait_s)

    one.gateway.call = picky
    await one.run()
    assert {"delivery.bundle", "diff.patch", "checks/1.log"} <= set(sent)
    assert len(one.gateway.finished) == 1
    await one.executor.stop_all()
    await one.apps.stop_all()


async def test_a_server_that_does_not_answer_is_not_waited_for_file_by_file(tmp_path: Path) -> None:
    one = machine(tmp_path / "one", Trap())
    sent: list[str] = []
    call = one.gateway.call

    async def silent(method: str, params: dict[str, Any], *, wait_s: float = 0) -> dict[str, Any]:
        if method == "artifact_put":
            sent.append(params["name"])
            raise CallFailed("timeout", "Code Factory did not answer (artifact_put).")
        return await call(method, params, wait_s=wait_s)

    one.gateway.call = silent
    await one.run()
    assert sent == ["delivery.bundle"] and len(one.gateway.finished) == 1
    await one.executor.stop_all()
    await one.apps.stop_all()


async def test_a_task_this_machine_refuses_is_reported_and_nothing_of_it_runs(tmp_path: Path) -> None:
    trap = Trap()
    one = machine(tmp_path / "one", trap)
    native = AgentProfile.model_validate(
        {"name": "codex-native", "model": {"model": "m"}, "engine": "native", "native": {"cli": "codex"}}
    )
    one.executor.bind(cast(Any, one.gateway))
    await one.executor.on_run(job().model_copy(update={"profile": native}))
    async with asyncio.timeout(10):
        while one.executor.busy:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    (told,) = one.gateway.finished
    assert told.result.error is not None and told.result.error.code == "cli_login_not_shared"
    assert not one.sandboxes.active and not [c for c in trap.calls if c.startswith(("sandboxes", "engine", "repo"))]
    await one.executor.stop_all()
    await one.apps.stop_all()


async def test_a_clean_up_that_hangs_does_not_keep_the_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codefactory.machine.executor.STOP_WAIT_S", 0.2)
    one = machine(tmp_path / "one", Trap())

    class Stuck:
        async def run(self, *_a: Any, **_k: Any) -> Any:
            await asyncio.Event().wait()  # does not look at ``cancel``

    def stuck(_connection: Any, _job: RunJob) -> Any:
        return Stuck()

    monkeypatch.setattr(one.executor, "_runner", stuck)
    one.executor.bind(cast(Any, one.gateway))
    await one.executor.on_run(job())
    await asyncio.sleep(0.05)
    await asyncio.wait_for(one.executor.stop_all(), 5)
    assert one.executor.busy == 0 and not (one.runs / TASK).exists()
    await one.apps.stop_all()


async def test_what_waits_for_an_executor_does_not_wait_for_ever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codefactory.machine.executor.EXECUTOR_READY_S", 0.05)
    slot = ExecutorSlot()
    async with asyncio.timeout(5):
        await slot.on_run(job())
        await slot.on_cancel(CancelJob(task_id=TASK, run_id=RUN))
        await slot.on_unreadable(TASK, RUN)

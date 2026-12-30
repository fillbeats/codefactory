"""Each single call the runner makes (sandbox, repository, agent, model access, artifacts, sinks) fails once, one after
the other; and the task is stopped, or the worker is, at each of them. Whatever it was: the task ends with a result that
says why, no sandbox and no model token is left, and work that was finished is not lost to something beside it."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest

from codefactory.agent.testing import LocalAgentWorkspace, Script, ScriptedAgentEngine
from codefactory.agent.types import AgentEvent
from codefactory.contracts import Delivery, GitHubRepoSource, RunResult, TaskSpec, TaskStatus
from codefactory.core import SandboxError, Settings, new_id
from codefactory.runner import JsonlSink, LocalArtifactStore, ProfileStore, TaskRunner

from .fakes import PROFILE_YAML, FakeRepoSource, FakeSandboxProvider, RecordingSink
from .test_model_access import FakeModelAccess
from .test_runner import AGENT_EVENTS, fake_cf_live, write_hello

AT_ONCE = 8
ERRORS: list[Callable[[], BaseException]] = [
    lambda: RuntimeError("broken sk-cf-secret"),
    lambda: OSError(errno.ENOSPC, os.strerror(errno.ENOSPC)),
    lambda: SandboxError("sandbox_gone", "The sandbox is gone."),
    lambda: TimeoutError(),
    lambda: ValueError("not what it should be"),
]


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
    """Another object, each of whose calls passes the trap first."""

    def __init__(self, inner: Any, trap: Trap, name: str) -> None:
        self._inner, self._trap, self._name = inner, trap, name

    def __getattr__(self, attr: str) -> Any:
        found = getattr(self._inner, attr)
        # Without a call to the outside: what they do cannot fail.
        if not callable(found) or attr in ("location", "disconnect", "local_path"):
            return found
        label = f"{self._name}.{attr}"

        if inspect.iscoroutinefunction(found):

            async def later(*args: Any, **kwargs: Any) -> Any:
                self._trap.step(label)
                return await found(*args, **kwargs)

            return later

        def now(*args: Any, **kwargs: Any) -> Any:
            self._trap.step(label)
            return found(*args, **kwargs)

        return now


class WatchedEngine:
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


@dataclass
class Setup:
    runner: TaskRunner
    trap: Trap
    sandboxes: FakeSandboxProvider
    access: FakeModelAccess
    sink: RecordingSink
    runs: Path

    def clean(self) -> None:
        assert not self.sandboxes.alive, "a sandbox was left"
        given = [c for c in self.access.calls if c[0] == "grant"]
        assert not given or ("revoke", given[0][1]) in self.access.calls, "a model token was left"


def setup(root: Path, trap: Trap, *, keep_live: bool = False) -> Setup:
    (root / "profiles").mkdir(parents=True)
    (root / "profiles" / "test.yaml").write_text(PROFILE_YAML)
    engine = ScriptedAgentEngine(
        Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"),
        workspace_factory=lambda wd: LocalAgentWorkspace(root / "sandbox", workdir=wd),
    )
    sandboxes, access, sink = FakeSandboxProvider(), FakeModelAccess(), RecordingSink()
    artifacts = Watched(LocalArtifactStore(root / "runs"), trap, "artifacts")

    def source(_spec: Any) -> Any:
        trap.step("repo_sources")
        return Watched(FakeRepoSource({"README.md": "# fixture\n"}, branch="main"), trap, "repo")

    runner = TaskRunner(
        sandboxes=cast(Any, Watched(sandboxes, trap, "sandboxes")),
        engine=cast(Any, WatchedEngine(engine, trap)),
        repo_sources=source,
        profiles=cast(Any, Watched(ProfileStore(root / "profiles"), trap, "profiles")),
        sinks=[cast(Any, Watched(sink, trap, "sink")), JsonlSink(cast(Any, artifacts))],
        artifacts=cast(Any, artifacts),
        settings=Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        model_access=cast(Any, Watched(access, trap, "access")),
        explain_after_s=(0.0,),
        keep_live=keep_live,
    )
    return Setup(runner, trap, sandboxes, access, sink, root / "runs")


def spec() -> TaskSpec:
    return TaskSpec(
        id=new_id(),
        prompt="Add HELLO.md",
        repo=GitHubRepoSource(connection_id="c", repository="acme/web", user_id="u"),
        profile="test",
        checks=["test -f HELLO.md"],
        delivery=Delivery(mode="pull_request"),
    )


async def a_run_as_it_should_be(root: Path, *, keep_live: bool = False) -> list[str]:
    one = setup(root, Trap(), keep_live=keep_live)
    result = await one.runner.run(spec())
    assert result.status is TaskStatus.succeeded and result.delivery is not None, result.error
    assert (result.live is not None) is keep_live
    if result.live is None:
        one.clean()
    return one.trap.calls


async def each(count: int, run: Callable[[int], Awaitable[str | None]]) -> None:
    """All of them, some at the same time; what went wrong is told together."""
    room = asyncio.Semaphore(AT_ONCE)

    async def one(n: int) -> str | None:
        async with room:
            return await run(n)

    wrong = [w for w in await asyncio.gather(*(one(n) for n in range(count))) if w is not None]
    assert wrong == [], "\n" + "\n".join(wrong)


# What is beside the work: the task succeeds without it.
BESIDE = ("sink.", "artifacts.append_jsonl", "artifacts.write_text", "artifacts.write_json", "session.close",
          "session.events", "sandboxes.logs", "sandboxes.destroy", "access.revoke")  # fmt: skip


@pytest.mark.parametrize("shift", range(int(os.environ.get("CF_FAULTS_ALL", "0")) or 1))
async def test_an_error_in_any_call_is_a_result_and_leaves_nothing(tmp_path: Path, shift: int) -> None:
    calls = await a_run_as_it_should_be(tmp_path / "right")

    async def run(n: int) -> str | None:
        root, error = tmp_path / str(n), ERRORS[(n + shift) % len(ERRORS)]()
        where = f"call {n} ({calls[n]}, {type(error).__name__})"

        def fail() -> None:
            raise error

        one = setup(root, Trap(n, fail))
        try:
            result = await one.runner.run(spec())
            assert isinstance(result, RunResult)
            assert (result.error is None) == (result.status is TaskStatus.succeeded)
            assert "sk-cf-secret" not in result.model_dump_json()
            if calls[n] != "sandboxes.destroy":
                assert not one.sandboxes.alive, "a sandbox was left"
            if calls[n] != "access.revoke":
                one.sandboxes.destroyed = list(one.sandboxes.created)
                one.clean()
            if calls[n].startswith(BESIDE):
                assert result.status is TaskStatus.succeeded, f"failed: {result.error}"
                assert result.delivery is not None
            if not calls[n].startswith("sink."):
                assert one.sink.events[-1].data.get("status") == result.status.value, "the end was not told"
        except Exception as problem:
            return f"{where}: {type(problem).__name__}: {str(problem).splitlines()[0] if str(problem) else ''}"
        finally:
            shutil.rmtree(root, ignore_errors=True)
        return None

    await each(len(calls), run)


async def test_a_task_can_be_stopped_at_any_call(tmp_path: Path) -> None:
    calls = await a_run_as_it_should_be(tmp_path / "right")

    async def run(n: int) -> str | None:
        root, cancel = tmp_path / str(n), asyncio.Event()
        one = setup(root, Trap(n, cancel.set))
        try:
            result = await one.runner.run(spec(), cancel=cancel)
            assert result.status in (TaskStatus.cancelled, TaskStatus.succeeded), result.error
            assert (result.delivery is None) == (result.status is TaskStatus.cancelled)
            one.clean()
        except Exception as problem:
            return f"call {n} ({calls[n]}): {type(problem).__name__}: {str(problem).splitlines()[0]}"
        finally:
            shutil.rmtree(root, ignore_errors=True)
        return None

    await each(len(calls), run)


@pytest.mark.parametrize("keep_live", [False, True])
async def test_a_worker_that_ends_at_any_call_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep_live: bool
) -> None:
    fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":5173,"title":"Shop"}')
    calls = await a_run_as_it_should_be(tmp_path / "right", keep_live=keep_live)

    async def run(n: int) -> str | None:
        root = tmp_path / str(n)
        running: list[asyncio.Task[RunResult]] = []

        def end() -> None:
            running[0].cancel()

        one = setup(root, Trap(n, end), keep_live=keep_live)
        try:
            running.append(asyncio.create_task(one.runner.run(spec())))
            with contextlib.suppress(asyncio.CancelledError):
                await running[0]
            assert running[0].cancelled(), "went on as if nothing had been said"
            one.clean()
        except Exception as problem:
            return f"call {n} ({calls[n]}): {type(problem).__name__}: {str(problem).splitlines()[0]}"
        finally:
            shutil.rmtree(root, ignore_errors=True)
        return None

    await each(len(calls), run)


def test_the_events_of_the_script_are_events() -> None:
    assert all(isinstance(event, AgentEvent) for event in AGENT_EVENTS)

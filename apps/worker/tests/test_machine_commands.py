"""The ``codefactory`` command as a user types it, against a real gateway in this process: what it says, its exit code,
and what it leaves behind. The agent is a script and the sandbox a folder; the rest is what a user's computer runs."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from codefactory.agent.testing import LocalAgentWorkspace, Script, ScriptedAgentEngine
from codefactory.contracts import DiffStats, TaskStatus
from codefactory.contracts.machines import Machine
from codefactory.core import ConfigError, Settings, new_id
from codefactory.machine import cli
from codefactory.machine.config import MachineHome
from codefactory.machine.connection import CallFailed, GatewayConnection
from codefactory.machine.executor import MachineExecutor
from codefactory.machine.runtime import MachineRuntime
from codefactory.repo import RepoBaseline
from codefactory.runner import RepoSourceFactory
from codefactory.sandbox.testing import FakeSandboxProvider

from .fakes import delivery_for, github_spec, run_result
from .gateway_env import Env, event, eventually, has_status

# pyright: reportPrivateUsage=false

RUN: dict[str, Any] = {"gateway": None, "share": False, "private": False, "passed": {}}


class Laptop:
    """A computer that is logged in, and the commands of its user."""

    def __init__(self, env: Env, machine: Machine, home: MachineHome, folder: Path) -> None:
        self.env, self.machine, self.home, self.folder = env, machine, home, folder
        self.script = Script(act=_hello, summary="Added HELLO.md")
        self.sandboxes = FakeSandboxProvider()
        self.said: list[str] = []

    def told(self) -> list[str]:
        """What the user has read since the last look."""
        said, self.said = self.said, []
        return said

    def runtime(self, **asked: Any) -> MachineRuntime:
        engine = ScriptedAgentEngine(
            self.script,
            workspace_factory=lambda workdir: LocalAgentWorkspace(self.folder / new_id(), workdir=workdir),
        )
        settings = Settings(_env_file=None, artifacts_dir=asked["runs_dir"])  # pyright: ignore[reportCallIssue]
        return MachineRuntime(mode=asked["mode"], settings=settings, sandboxes=self.sandboxes, engine=engine)

    async def task(self, *, title: str = "Dark mode", here: bool = False) -> str:
        spec = github_spec(new_id())
        repo = spec.repo.model_copy(update={"base_branch": "main"})
        spec = spec.model_copy(update={"runs_on": self.machine.id if here else None, "checks": [], "repo": repo})
        return (await self.env.store.create_task(spec, owner="u1", title=title)).id


async def _hello(ws: Any) -> None:
    await ws.upload(b"hello\n", f"{ws.workdir}/HELLO.md")


class SmallRepository:
    async def materialize(self, target: Any, *, workdir: str) -> RepoBaseline:
        await target.upload(b"# fixture\n", f"{workdir}/README.md")
        done = await target.execute(
            "git init -q -b main && git add -A && git -c user.name=cf -c user.email=cf@localhost "
            "commit -q -m base && git rev-parse HEAD"
        )
        return RepoBaseline(workdir=workdir, baseline_sha=done.stdout.strip().splitlines()[-1], had_git=True)


@pytest.fixture
async def laptop(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Laptop]:
    for name in ("CODEFACTORY_GATEWAY", "CODEFACTORY_SERVER", "CODEFACTORY_DEBUG", "CODEFACTORY_AGENT_USERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEFACTORY_HOME", str(tmp_path / "home"))
    config, key, machine = await env.machine()
    home = MachineHome(tmp_path / "home")
    home.save(config, key)
    laptop = Laptop(env, machine, home, tmp_path / "sandboxes")
    monkeypatch.setattr(cli, "build_runtime", laptop.runtime)

    def echo(text: str = "", err: bool = False) -> None:
        laptop.said.extend(text.splitlines())

    def small(_connection: GatewayConnection, _task: str) -> RepoSourceFactory:
        return lambda _repo: SmallRepository()

    monkeypatch.setattr("typer.echo", echo)
    monkeypatch.setattr(cli, "MachineExecutor", partial(MachineExecutor, repo_sources=small))
    yield laptop
    assert not list(home.runs_dir.glob("*")), "a task leaves nothing in the runs folder"


def ctrl_c() -> None:
    os.kill(os.getpid(), signal.SIGINT)


async def test_status_tasks_and_logs(laptop: Laptop) -> None:
    env = laptop.env
    assert await cli._status() == 0
    assert laptop.told()[-1] == "Status:   connected"
    assert await cli._tasks(10) == 0
    assert laptop.told() == ["No tasks yet."]

    first, second = await laptop.task(title="In the \x1b[31mcloud"), await laptop.task(title="Here", here=True)
    foreign = await env.task(owner="u2")
    assert await cli._tasks(10) == 0
    lines = {line.split()[0]: line for line in laptop.told()}
    assert foreign not in lines and "\x1b" not in lines[first]
    assert " cloud " in lines[first] and " this machine " in lines[second] and lines[second].endswith("Here")

    await env.store.append_events(first, [event(first, seq, TaskStatus.running_agent) for seq in range(1, 451)])
    assert await cli._logs(first, follow=False) == 0
    shown = laptop.told()
    assert len(shown) == 451 and shown[-1] == "Status: queued", "all of them, though they come in parts"
    with pytest.raises(CallFailed) as refused:
        await cli._logs(foreign, follow=False)
    assert refused.value.code == "not_found"


@pytest.fixture
def in_india(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


async def test_logs_followed_until_the_task_waits(laptop: Laptop, in_india: None) -> None:
    task_id = await laptop.task()
    following = asyncio.create_task(cli._logs(task_id, follow=True))
    await asyncio.sleep(0.2)
    step = event(task_id, 1, TaskStatus.running_agent)
    step = step.model_copy(update={"at": datetime(2026, 12, 30, 3, 50, tzinfo=UTC)})
    await laptop.env.store.append_events(task_id, [step])
    await laptop.env.store.update_task(task_id, status=TaskStatus.awaiting_approval)
    assert await asyncio.wait_for(following, 20) == 0
    assert laptop.told() == ["09:20:00  status         running_agent", "Status: awaiting_approval"]


async def test_approve_and_cancel(laptop: Laptop) -> None:
    store = laptop.env.store
    task_id, other = await laptop.task(), await laptop.task()
    with pytest.raises(CallFailed) as refused:
        await cli._simple("task_approve", task_id, "Approved; pushing.")
    assert (refused.value.code, str(refused.value)) == (
        "not_awaiting_approval",
        "The task is queued, not waiting for approval.",
    )
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, delivery=delivery_for(task_id))
    assert await cli._simple("task_approve", task_id, "Approved; pushing.") == 0
    assert laptop.told() == ["Approved; pushing. (pushing)"]

    assert await cli._simple("task_cancel", other, "Cancel requested.") == 0
    await eventually(lambda: has_status(laptop.env, other, TaskStatus.cancelled))
    foreign = await laptop.env.task(owner="u2")
    for method in ("task_approve", "task_cancel"):
        with pytest.raises(CallFailed) as refused:
            await cli._simple(method, foreign, "")
        assert refused.value.code == "not_found"


async def with_a_key(laptop: Laptop, *, keys: list[str], unsearched: bool = False) -> str:
    task_id = await laptop.task()
    stats = DiffStats(
        files_changed=1, insertions=1, deletions=0, files=["pay.ts"], keys=keys, keys_unsearched=unsearched
    )
    result = run_result(task_id, TaskStatus.succeeded).model_copy(update={"diff_stats": stats})
    await laptop.env.store.update_task(
        task_id, status=TaskStatus.awaiting_approval, result=result, delivery=delivery_for(task_id)
    )
    return task_id


async def approve(task_id: str, *, yes: bool = False) -> int:
    """As the command does it: first the question, in a thread because it has a loop of its own here."""
    return await (await asyncio.to_thread(cli._approve_after_a_look(task_id, yes)))


async def test_a_key_in_the_change_is_named_before_it_is_approved(
    laptop: Laptop, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The change was pushed, and the command said "Approved": the key was named only in the log and in Superfill."""
    task_id = await with_a_key(laptop, keys=["src/pay.ts:12", "x\x1b[2J.env"])
    asked: list[str] = []

    def answer(text: str, *, default: bool) -> bool:
        asked.append(text)
        return len(asked) == 2 or default

    monkeypatch.setattr("typer.confirm", answer)
    monkeypatch.setattr("sys.stdin", Terminal(terminal=False))
    with pytest.raises(ConfigError, match="--yes"):
        await approve(task_id)
    monkeypatch.setattr("sys.stdin", Terminal(terminal=True))
    with pytest.raises(ConfigError, match="Not approved"):
        await approve(task_id)
    assert asked == ["Push it all the same"], "nobody is asked who cannot answer"
    said = laptop.told()
    assert "  src/pay.ts:12" in said and "\x1b" not in "".join(said)
    assert await has_status(laptop.env, task_id, TaskStatus.awaiting_approval)
    assert await approve(task_id) == 0 and laptop.told()[-1] == "Approved; pushing. (pushing)"

    second = await with_a_key(laptop, keys=[], unsearched=True)
    with pytest.raises(CallFailed, match="not all of it could be searched") as refused:
        await cli._simple("task_approve", second, "")  # as a command from before does it
    assert refused.value.code == "keys_in_change"
    assert await approve(second, yes=True) == 0
    assert "Not all of the change could be searched for keys and passwords." in laptop.told()
    third = await with_a_key(laptop, keys=[])
    assert await approve(third) == 0 and laptop.told() == ["Approved; pushing. (pushing)"], "and nothing else"
    assert len(asked) == 2


class Terminal:
    def __init__(self, *, terminal: bool) -> None:
        self._terminal = terminal

    def isatty(self) -> bool:
        return self._terminal


async def test_run_one_task_here(laptop: Laptop) -> None:
    task_id = await laptop.task(title="Say hello")
    assert await asyncio.wait_for(cli._run_one(task_id, mode="host", **RUN), 60) == 0
    said = laptop.told()
    assert 'Running "Say hello" on laptop (host mode).' in said and said[-1] == "Added HELLO.md"
    await eventually(lambda: has_status(laptop.env, task_id, TaskStatus.awaiting_approval))
    record = await laptop.env.store.get_task(task_id)
    assert record is not None and record.machine_id == laptop.machine.id
    assert not laptop.sandboxes.active, "its sandbox is gone"


async def test_run_says_why_a_task_cannot_be_taken(laptop: Laptop) -> None:
    foreign = await laptop.env.task(owner="u2")
    ended = await laptop.task()
    await laptop.env.store.request_cancel(ended)
    await eventually(lambda: has_status(laptop.env, ended, TaskStatus.cancelled))
    for task_id, code in ((foreign, "not_found"), (ended, "not_takeable")):
        with pytest.raises(CallFailed) as refused:
            await asyncio.wait_for(cli._run_one(task_id, mode="host", **RUN), 30)
        assert refused.value.code == code


async def test_ctrl_c_gives_a_running_task_back(laptop: Laptop) -> None:
    laptop.script = Script(hang=True)
    task_id = await laptop.task()
    running = asyncio.create_task(cli._run_one(task_id, mode="host", **RUN))
    await eventually(lambda: has_status(laptop.env, task_id, TaskStatus.running_agent), within=30)
    ctrl_c()
    assert await asyncio.wait_for(running, 30) == cli.EXIT_INTERRUPTED
    assert laptop.told()[-1] == "Stopped; the task goes back to the queue."
    await eventually(lambda: has_status(laptop.env, task_id, TaskStatus.queued))
    assert not laptop.sandboxes.active


async def test_up_takes_tasks_until_it_is_stopped(laptop: Laptop) -> None:
    first = await laptop.task(here=True)
    working = asyncio.create_task(cli._up("host", slots=2, **RUN))
    await eventually(lambda: has_status(laptop.env, first, TaskStatus.awaiting_approval), within=30)
    second = await laptop.task(here=True)
    await eventually(lambda: has_status(laptop.env, second, TaskStatus.awaiting_approval), within=30)
    ctrl_c()
    assert await asyncio.wait_for(working, 30) == 0
    assert laptop.told()[-1] == "Stopping: running tasks go back to the queue."


async def test_up_ends_when_the_machine_is_removed(laptop: Laptop) -> None:
    working = asyncio.create_task(cli._up("host", slots=1, **RUN))
    # Not only online for the server: removed before the welcome arrived, it ends another way.
    await eventually(lambda: _says(laptop, "Waiting for tasks"))
    await laptop.env.store.revoke_machine(laptop.machine.id, owner="u1")
    assert await asyncio.wait_for(working, 30) == cli.EXIT_CONFIG
    assert "codefactory login" in laptop.told()[-1]


async def _says(laptop: Laptop, words: str) -> bool:
    return any(words in line for line in laptop.said)

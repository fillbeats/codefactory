"""Web apps that finished tasks leave running on the user's computer (D-59)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from codefactory.contracts import AgentProfile, GitHubRepoSource, LiveApp, ModelRef, SandboxSpec, TaskSpec, TaskStatus
from codefactory.contracts.machines import Finished, MachineMode, RunJob
from codefactory.core import Settings
from codefactory.core.testing import FakeClock
from codefactory.machine import local_apps as module
from codefactory.machine.connection import ConnectError, GatewayConnection
from codefactory.machine.executor import MachineExecutor, failed_result
from codefactory.machine.local_apps import LocalApps
from codefactory.sandbox.base import DiskUse
from codefactory.sandbox.testing import FakeSandboxProvider

URL = re.compile(r"http://app-[0-9a-f]{16}\.localhost:50\d\d\d/")


class Computer:
    """A computer with sandboxes, and what codefactory told its user."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.sandboxes = FakeSandboxProvider(clock=self.clock)
        self.said: list[str] = []
        self.apps = LocalApps(
            lambda: self.sandboxes, disk_limit=1000, say=self.said.append, clock=self.clock, check_every_s=0.01
        )

    async def app(self, title: str = "Portfolio") -> LiveApp:
        handle = await self.sandboxes.create(SandboxSpec(image="x"), owner="machine-1", task_id=title)
        return LiveApp(port=5173, title=title, sandbox_id=handle.id, upstream_url=handle.url)

    async def until_gone(self) -> None:
        await asyncio.wait_for(self.apps.none_running.wait(), 5)


@pytest.fixture
async def computer() -> AsyncIterator[Computer]:
    here = Computer()
    yield here
    await here.apps.stop_all()


async def test_an_app_gets_a_name_of_its_own_on_this_computer(computer: Computer) -> None:
    first = await computer.apps.keep("t1", await computer.app("One"), seconds=3600)
    second = await computer.apps.keep("t2", await computer.app("Two"), seconds=3600)
    assert first is not None and second is not None
    assert URL.fullmatch(first.url) and URL.fullmatch(second.url)
    assert first.url.split(":")[1] != second.url.split(":")[1]  # its cookies are its own
    assert first.port == 5173 and (first.ends_at - computer.clock.now()).total_seconds() == 3600
    assert first.url in computer.said[0]
    await computer.apps.stop_all()
    assert computer.sandboxes.active == []


async def test_an_app_that_is_not_on_this_computers_own_address_is_not_opened(computer: Computer) -> None:
    app = await computer.app()
    other = app.model_copy(update={"upstream_url": "http://192.168.1.10:9000"})
    assert await computer.apps.keep("t1", other, seconds=3600) is None
    assert computer.sandboxes.active == [] and computer.apps.running == []


async def test_only_a_few_are_kept_and_never_longer_than_this_computer_allows(computer: Computer) -> None:
    for i in range(4):
        app = await computer.apps.keep(f"t{i}", await computer.app(f"App {i}"), seconds=86_400)
        assert app is not None and (app.ends_at - computer.clock.now()).total_seconds() == module.KEEP_MAX_S
    assert [a.title for a in computer.apps.running] == ["App 2", "App 3"]
    assert len(computer.sandboxes.active) == 2
    assert '"App 0" was stopped: a newer app took its place.' in computer.said


async def test_a_task_that_runs_again_replaces_its_app(computer: Computer) -> None:
    await computer.apps.keep("t1", await computer.app("Old"), seconds=60)
    await computer.apps.keep("t1", await computer.app("New"), seconds=60)
    assert [a.title for a in computer.apps.running] == ["New"] and len(computer.sandboxes.active) == 1


@pytest.mark.parametrize(
    ("what", "said"), [("time", "its time is over"), ("memory", "too much memory"), ("gone", "ended"), ("disk", "disk")]
)
async def test_an_app_ends_by_itself(computer: Computer, what: str, said: str) -> None:
    live = await computer.app()
    await computer.apps.keep("t1", live, seconds=60)
    await asyncio.sleep(0.05)
    assert len(computer.apps.running) == 1
    if what == "time":
        computer.clock.advance(61)
    elif what == "disk":
        computer.sandboxes.disk[live.sandbox_id] = DiskUse(written=900, cache=101)
    else:
        computer.sandboxes.stopped[live.sandbox_id] = cast(Any, what)
    await computer.until_gone()
    assert computer.sandboxes.active == [] and said in computer.said[-1]


async def test_docker_out_of_reach_ends_no_app_and_stops_no_stopping(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("Docker is restarting")

    await computer.apps.keep("t1", await computer.app(), seconds=60)
    monkeypatch.setattr(computer.sandboxes, "stopped_by", broken)
    await asyncio.sleep(0.05)
    assert len(computer.apps.running) == 1
    monkeypatch.setattr(computer.sandboxes, "destroy", broken)
    await computer.apps.stop_all()  # the next start removes what is left
    assert computer.apps.running == []


# ------------------------------------------------------------------------------------------------- with a task


class Connection:
    def __init__(self, *, breaks: bool = False) -> None:
        self.closed = asyncio.Event()
        self.sent: list[Finished] = []
        self.breaks = breaks

    async def send(self, message: Any) -> None:
        if self.breaks:
            raise ConnectError("gone")
        self.sent.append(message)

    async def wait_closed(self) -> None:
        await self.closed.wait()


async def ran(
    computer: Computer, tmp_path: Path, *, mode: MachineMode = "docker", keep_app_s: int = 60, breaks: bool = False
) -> tuple[list[bool], Connection]:
    """A task whose agent leaves an app running. Whether its runner was told to keep one, and what was sent."""
    connection, asked = Connection(breaks=breaks), list[bool]()
    executor = MachineExecutor(
        settings=Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        sandboxes=computer.sandboxes,
        engine=cast(Any, None),
        mode=mode,
        runs_dir=tmp_path,
        machine_id="1",
        apps=computer.apps,
    )
    live = await computer.app()

    class Runner:
        async def run(self, spec: TaskSpec, **_: Any) -> Any:
            result = failed_result(spec.id, cast(Any, None), "/home/me").model_copy(
                update={"status": TaskStatus.succeeded}
            )
            return result.model_copy(update={"live": live}) if asked[0] else result

    make = executor._runner  # pyright: ignore[reportPrivateUsage]

    def runner(link: GatewayConnection, job: RunJob) -> Any:
        asked.append(make(link, job)._keep_live)  # pyright: ignore[reportPrivateUsage]
        return Runner()

    executor._runner = runner  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    executor.bind(cast(GatewayConnection, connection))
    task = "01a2be15-0846-72f1-9734-b0f3bbe01729"
    repo = GitHubRepoSource(repository="acme/web", user_id="u", connection_id="c")
    await executor.on_run(
        RunJob(
            task_id=task,
            run_id="0123456789abcdef",
            first_seq=1,
            spec=TaskSpec(id=task, prompt="x", repo=repo),
            profile=AgentProfile(name="p", model=ModelRef(model="m")),
            keep_app_s=keep_app_s,
        )
    )
    while executor.busy:  # noqa: ASYNC110 - it has no event for this
        await asyncio.sleep(0.01)
    return asked, connection


async def test_code_factory_is_told_the_link_and_not_where_the_app_runs(computer: Computer, tmp_path: Path) -> None:
    asked, connection = await ran(computer, tmp_path)
    assert asked == [True]
    result = connection.sent[0].result
    assert result.live is None and result.local_app is not None
    assert URL.fullmatch(result.local_app.url)
    assert "127.0.0.1" not in result.model_dump_json() and "fake-1" not in result.model_dump_json()
    assert len(computer.apps.running) == 1


@pytest.mark.parametrize("over", [{"mode": "host"}, {"keep_app_s": 0}])
async def test_an_app_ends_with_its_task_without_docker_or_when_nobody_wants_it(
    computer: Computer, tmp_path: Path, over: dict[str, Any]
) -> None:
    asked, connection = await ran(computer, tmp_path, **over)
    assert asked == [False] and connection.sent[0].result.local_app is None and computer.apps.running == []


async def test_an_app_nobody_was_told_of_is_stopped(computer: Computer, tmp_path: Path) -> None:
    """The connection broke with the result: the task goes back to the queue and runs again."""
    await ran(computer, tmp_path, breaks=True)
    assert computer.apps.running == [] and computer.sandboxes.active == []

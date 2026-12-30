"""What a machine refuses from a server, whatever the server is (D-44): a compromised gateway must not reach the
user's files through a task."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from codefactory.contracts import AgentProfile, GitHubRepoSource, LocalRepoSource, ModelRef, TaskSpec
from codefactory.contracts.machines import ArtifactPut, CancelJob, Events, Finished, RunJob, Welcome
from codefactory.core import ConfigError, Settings
from codefactory.machine.executor import (
    UNFINISHED_KEEP_S,
    MachineExecutor,
    keep_unfinished,
    refuse,
    remove_run_folder,
)
from codefactory.machine.runtime import build_runtime, sweep_leftovers
from codefactory.runner.safety import sandbox_network_policy

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"
RUN = "0123456789abcdef"
PROFILE = AgentProfile(name="p", model=ModelRef(model="m"))


def spec(**over: Any) -> TaskSpec:
    base: dict[str, Any] = {
        "id": TASK,
        "prompt": "x",
        "repo": GitHubRepoSource(repository="acme/web", user_id="u", connection_id="c"),
    }
    return TaskSpec.model_validate(base | over)


@pytest.mark.parametrize("task_id", ["../..", "a/b", "..", "", "x" * 101, "a\\\\b", ".hidden"])
def test_path_like_task_ids_never_parse(task_id: str) -> None:
    with pytest.raises(ValidationError):
        CancelJob(task_id=task_id, run_id=RUN)
    with pytest.raises(ValidationError):
        Events(task_id=task_id, run_id=RUN, events=[])
    with pytest.raises(ValidationError):
        ArtifactPut(task_id=task_id, name="diff.patch", offset=0, data="")


def test_a_run_job_must_be_a_github_task_of_its_own_id() -> None:
    RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec(), profile=PROFILE)
    with pytest.raises(ValidationError, match="GitHub"):
        RunJob(
            task_id=TASK,
            run_id=RUN,
            first_seq=1,
            spec=spec(repo=LocalRepoSource(path="/Users/me/.ssh")),
            profile=PROFILE,
        )
    with pytest.raises(ValidationError, match="hidden"):
        RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec(hidden_checks_dir="/Users/me"), profile=PROFILE)
    with pytest.raises(ValidationError, match="another task"):
        RunJob(task_id="other-task", run_id=RUN, first_seq=1, spec=spec(), profile=PROFILE)


def test_the_executor_refuses_the_same_even_if_a_message_skipped_validation() -> None:
    ok = RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec(), profile=PROFILE)
    assert refuse(ok) is None
    local = ok.model_copy(update={"spec": spec(repo=LocalRepoSource(path="/etc"))})
    assert refuse(local) is not None
    hidden = ok.model_copy(update={"spec": spec(hidden_checks_dir="/etc")})
    assert refuse(hidden) is not None
    traversal = ok.model_copy(update={"task_id": "../.."})
    assert refuse(traversal) is not None


def test_only_a_run_folder_inside_runs_is_removed(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    (runs / TASK).mkdir(parents=True)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_text("keep")
    remove_run_folder(runs, "../precious")
    assert (precious / "keep.txt").exists()
    (runs / "linked").symlink_to(precious)
    remove_run_folder(runs, "linked")
    assert (precious / "keep.txt").exists()
    remove_run_folder(runs, TASK)
    assert not (runs / TASK).exists()


async def test_what_the_tasks_of_a_killed_command_wrote_down_is_removed(tmp_path: Path) -> None:
    runtime = build_runtime(
        mode="host",
        sandbox_image="i:1",
        runs_dir=tmp_path / "runs",
        sandboxes_dir=tmp_path / "sandboxes",
        gateway_url="https://machines.example.com",
    )
    (tmp_path / "runs" / TASK).mkdir(parents=True)
    (tmp_path / "runs" / TASK / "raw-events.jsonl").write_text("what the agent saw")
    (tmp_path / "runs" / "notes of the user").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    other = "01a2be15-0000-72f1-9734-b0f3bbe01729"
    (tmp_path / "runs" / other).symlink_to(outside)
    assert await sweep_leftovers(runtime, owner="machine-1", runs_dir=tmp_path / "runs") >= 1
    assert not (tmp_path / "runs" / TASK).exists()
    assert (tmp_path / "runs" / "notes of the user").exists() and outside.exists()


def test_of_an_interrupted_task_only_its_change_waits_here_and_not_for_ever(tmp_path: Path) -> None:
    folder = tmp_path / TASK
    (folder / "checks").mkdir(parents=True)
    (folder / "checks" / "1.log").write_text("output")
    (folder / "raw-events.jsonl").write_text("what the agent saw")
    outside = tmp_path / "outside.txt"
    outside.write_text("the user's")
    (folder / "linked").symlink_to(outside)
    (folder / "diff.patch").write_text("diff --git a/a b/a")
    assert keep_unfinished(tmp_path, TASK)
    assert [path.name for path in folder.iterdir()] == ["diff.patch"] and outside.exists()

    week = time.time() - UNFINISHED_KEEP_S - 60
    os.utime(folder / "diff.patch", (week, week))
    assert not keep_unfinished(tmp_path, TASK) and not folder.exists()

    folder.mkdir()
    (folder / "diff.patch").write_text("")
    assert not keep_unfinished(tmp_path, TASK) and not folder.exists(), "it had changed nothing"
    folder.mkdir()
    (folder / "diff.patch").symlink_to(outside)
    assert not keep_unfinished(tmp_path, TASK) and not folder.exists() and outside.exists()
    assert not keep_unfinished(tmp_path, "../precious")


async def test_a_command_that_starts_again_keeps_the_change_of_an_interrupted_task(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    (runs / TASK).mkdir(parents=True)
    (runs / TASK / "diff.patch").write_text("diff --git a/a b/a")
    runtime = build_runtime(
        mode="host",
        sandbox_image="i:1",
        runs_dir=runs,
        sandboxes_dir=tmp_path / "sandboxes",
        gateway_url="https://machines.example.com",
    )
    assert await sweep_leftovers(runtime, owner="machine-1", runs_dir=runs) == 0
    assert (runs / TASK / "diff.patch").exists()


def test_a_cli_login_is_used_only_when_the_machine_shares_it() -> None:
    from codefactory.contracts import NativeAgent

    native = AgentProfile(name="codex", model=ModelRef(model="gpt"), engine="native", native=NativeAgent(cli="codex"))
    job = RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec(), profile=native)
    refused = refuse(job)
    assert refused is not None and refused.code == "cli_login_not_shared"
    assert refuse(job, share_cli_logins=True) is None


def test_tasks_never_run_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from codefactory.core import ConfigError
    from codefactory.machine import runtime

    monkeypatch.delenv(runtime.AGENT_USERS_ENV, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(ConfigError, match="never run as root"):
        runtime.agent_users()
    monkeypatch.setenv(runtime.AGENT_USERS_ENV, "root")
    with pytest.raises(ConfigError, match="never run as root"):
        runtime.agent_users()
    monkeypatch.setenv(runtime.AGENT_USERS_ENV, "no-such-user-here")
    with pytest.raises(ConfigError, match="no user"):
        runtime.agent_users()
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    with pytest.raises(ConfigError, match="only when codefactory runs as root"):
        runtime.agent_users()
    monkeypatch.delenv(runtime.AGENT_USERS_ENV)
    assert runtime.agent_users() == ()  # a normal user: tasks run as that user


async def test_the_machine_never_runs_more_than_its_slots_whatever_the_server_sends(tmp_path: Path) -> None:
    import asyncio

    from codefactory.core import Settings
    from codefactory.machine.executor import MachineExecutor

    sent: list[Finished] = []
    started = asyncio.Event()

    class Connection:
        closed = asyncio.Event()

        async def send(self, message: Any) -> None:
            sent.append(message)

        async def wait_closed(self) -> None:
            await asyncio.Event().wait()

    class Hanging:
        async def run(self, *_a: Any, **_k: Any) -> Any:
            started.set()
            await asyncio.Event().wait()

    executor = MachineExecutor(
        settings=Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        sandboxes=None,  # pyright: ignore[reportArgumentType]
        engine=None,  # pyright: ignore[reportArgumentType]
        mode="host",
        runs_dir=tmp_path,
        machine_id="m",
        slots=1,
    )
    executor.bind(Connection())  # pyright: ignore[reportArgumentType]
    executor._runner = lambda _c, _j: Hanging()  # type: ignore[method-assign]  # pyright: ignore[reportAttributeAccessIssue]
    first = RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec(), profile=PROFILE)
    other = "01a2be15-0000-72f1-9734-b0f3bbe01729"
    second = RunJob(task_id=other, run_id=RUN, first_seq=1, spec=spec(id=other), profile=PROFILE)
    await executor.on_run(first)
    await asyncio.wait_for(started.wait(), 5)
    await executor.on_run(second)
    assert executor.busy == 1
    assert [(m.task_id, m.result.error.code if m.result.error else None) for m in sent] == [(other, "machine_busy")]
    for running in list(executor._running.values()):  # pyright: ignore[reportPrivateUsage]
        running.task.cancel()
    await asyncio.sleep(0)


@pytest.mark.parametrize("other_runs", [False, True])
async def test_a_task_that_comes_while_docker_is_away_goes_back_to_the_queue(tmp_path: Path, other_runs: bool) -> None:
    """Docker was closed while the command was connected: each task that came failed at once."""
    sent: list[Finished] = []
    docker = [True]

    class Connection:
        closed = asyncio.Event()

        async def send(self, message: Finished) -> None:
            assert not self.closed.is_set()
            sent.append(message)

        async def wait_closed(self) -> None:
            await self.closed.wait()

        async def close(self) -> None:
            self.closed.set()

    class Hanging:
        async def run(self, *_a: Any, cancel: asyncio.Event, **_k: Any) -> Any:
            await cancel.wait()
            raise RuntimeError("stopped")

    async def able() -> None:
        if not docker[0]:
            raise ConfigError("docker_unavailable", "Docker is not reachable.")

    executor = MachineExecutor(
        settings=Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        sandboxes=cast(Any, None),
        engine=cast(Any, None),
        mode="docker",
        runs_dir=tmp_path,
        machine_id="m",
        slots=2,
        able=able,
    )
    connection = Connection()
    executor.bind(cast(Any, connection))
    executor._runner = lambda _c, _j: Hanging()  # type: ignore[method-assign]  # pyright: ignore[reportAttributeAccessIssue]
    if other_runs:
        await executor.on_run(RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec(), profile=PROFILE))
        await asyncio.sleep(0.01)
    docker[0] = False
    other = "01a2be15-0000-72f1-9734-b0f3bbe01729"
    await executor.on_run(RunJob(task_id=other, run_id=RUN, first_seq=1, spec=spec(id=other), profile=PROFILE))
    await asyncio.sleep(0.05)
    assert [(m.task_id, m.result.error.code if m.result.error else None) for m in sent] == [(other, "machine_busy")]
    assert connection.closed.is_set() is not other_runs, "a task that runs is not ended for it"
    await executor.stop_all()
    assert executor.busy == 0


async def test_a_task_sent_before_the_executor_exists_waits_for_it_and_so_does_its_cancel() -> None:
    """The gateway may send a task the moment the machine connects (found by the harness: it was lost)."""
    import asyncio

    from codefactory.machine.executor import ExecutorSlot

    received: list[str] = []

    class Executor:
        async def on_run(self, job: RunJob) -> None:
            received.append(job.task_id)

        async def on_cancel(self, message: CancelJob) -> None:
            received.append(f"cancel {message.run_id}")

    slot = ExecutorSlot()
    job = RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec(), profile=PROFILE)
    waiting = asyncio.create_task(slot.on_run(job))
    cancel = asyncio.create_task(slot.on_cancel(CancelJob(task_id=TASK, run_id=RUN)))
    await asyncio.sleep(0.05)
    assert received == []
    slot.set(Executor())  # pyright: ignore[reportArgumentType]
    await asyncio.wait_for(asyncio.gather(waiting, cancel), 5)
    assert received == [TASK, f"cancel {RUN}"]


def test_the_agent_does_not_start_when_the_private_network_cannot_be_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without NET_ADMIN the rules cannot be set: refuse, and say what to add (D-45)."""
    import subprocess

    from codefactory.core import ConfigError
    from codefactory.machine import runtime

    seen: list[list[str]] = []

    def run(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(args)
        return subprocess.CompletedProcess(args, returncode, "", "iptables: Permission denied")

    monkeypatch.setattr(subprocess, "run", run)
    returncode = 4
    monkeypatch.setattr(runtime, "_private_network_blocked", False)
    with pytest.raises(ConfigError, match="--cap-add NET_ADMIN"):
        runtime.block_private_network(["gw.internal:443"])
    returncode = 0
    runtime.block_private_network(["gw.internal:443"])
    assert seen[-1][-2:] == ["1-4294967294", "gw.internal:443"]  # everyone but root
    runtime.block_private_network(["gw.internal:443"])
    assert len(seen) == 2  # once per process: a reconnect never touches the rules


def test_the_servers_git_host_never_opens_this_computers_network(tmp_path: Path) -> None:
    """A server could name an address in the user's own network as its Git host. The machine clones from there if it
    can, but the firewall keeps that address closed: it is not in the settings the sandbox's rules come from."""
    runtime = build_runtime(
        mode="host",
        sandbox_image="i:1",
        runs_dir=tmp_path / "runs",
        sandboxes_dir=tmp_path / "sandboxes",
        gateway_url="https://machines.example.com",
    )
    executor = MachineExecutor(
        settings=runtime.settings,
        sandboxes=runtime.sandboxes,
        engine=runtime.engine,
        mode="host",
        runs_dir=tmp_path / "runs",
        machine_id="m-1",
        git_url="https://192.168.1.10:8443",
    )
    policy = sandbox_network_policy(executor._settings)  # pyright: ignore[reportPrivateUsage]
    assert policy.private == "blocked" and policy.private_allow == ["machines.example.com:443"]


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com",
        "https://user:pw@github.com",
        "file:///etc",
        "https://h/x?y=1",
        "https://h\n.evil",
        "ssh://h",
    ],
)
def test_a_git_host_is_a_plain_https_address(url: str) -> None:
    with pytest.raises(ValidationError):
        Welcome(machine_id="m", name="n", heartbeat_s=5, server_version="1", sandbox_image="i", git_url=url)

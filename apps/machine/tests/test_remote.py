"""What a machine gets from Code Factory and sends it, when one of them is not as expected (D-61)."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from codefactory.contracts import (
    AgentProfile,
    DiffStats,
    GitHubRepoSource,
    ModelRef,
    RunResult,
    TaskEvent,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import MAX_MESSAGE_BYTES, Events, Finished, RunJob
from codefactory.core import ConfigError, RepoError, Settings
from codefactory.machine.connection import GatewayConnection
from codefactory.machine.executor import UNREPORTABLE, MachineExecutor, failed_result
from codefactory.machine.remote import (
    SAVED_WORK_MAX_BYTES,
    GatewaySink,
    RemoteBroker,
    RemoteModelAccess,
    RemoteReadArtifacts,
)
from codefactory.runner import LocalArtifactStore

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"
RUN = "0123456789abcdef"
HALF_AN_EMOJI = "\ud83d"


class Connection:
    """Sends as the real one does: as JSON."""

    def __init__(self, answers: list[dict[str, Any]] | None = None) -> None:
        self.closed = asyncio.Event()
        self.sent: list[Any] = []
        self.answers = answers or []
        self.asked = 0

    async def send(self, message: Any) -> None:
        assert len(message.model_dump_json().encode()) <= MAX_MESSAGE_BYTES
        self.sent.append(message)

    async def call(self, method: str, params: dict[str, Any], *, wait_s: float = 0) -> dict[str, Any]:
        self.asked += 1
        return self.answers[min(self.asked, len(self.answers)) - 1] if self.answers else {}

    async def wait_closed(self) -> None:
        await self.closed.wait()

    @property
    def real(self) -> GatewayConnection:
        return cast(GatewayConnection, self)


def event(seq: int, summary: str, **data: Any) -> TaskEvent:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    return TaskEvent.model_construct(task_id=TASK, seq=seq, at=at, kind=TaskEventKind.other, summary=summary, data=data)


async def test_an_event_that_cannot_be_sent_leaves_no_gap() -> None:
    """Code Factory ends a connection whose events skip a number: every task of the machine started again."""
    connection = Connection()
    sink = GatewaySink(connection.real, RUN)
    await sink.emit(event(1, "fine"))
    await sink.emit(event(2, "half " + HALF_AN_EMOJI, text=HALF_AN_EMOJI))
    await sink.emit(event(3, "fine"))
    sent = [e for message in connection.sent for e in cast(Events, message).events]
    assert [e.seq for e in sent] == [1, 2, 3]
    assert sent[1].summary.startswith("half ") and sent[1].data == {"truncated": True}


async def test_saved_work_that_never_ends_is_not_kept(tmp_path: Path) -> None:
    connection = Connection([{"data": base64.b64encode(b"x" * 700_000).decode(), "eof": False}])
    artifacts = RemoteReadArtifacts(LocalArtifactStore(tmp_path), connection.real, TASK)
    with pytest.raises(FileNotFoundError, match="larger than any"):
        await artifacts.read_bytes("an-earlier-one", "diff.patch")
    assert connection.asked == SAVED_WORK_MAX_BYTES // 700_000 + 1


@pytest.mark.parametrize(
    "answer",
    [{}, {"api_key": "k"}, {"base_url": "http://[broken", "api_key": "k"}, {"base_url": "http://127.0.0.1:8782/m/v1"}],
)
async def test_a_model_address_that_is_none_is_said_in_words(answer: dict[str, Any]) -> None:
    access = RemoteModelAccess(Connection([answer]).real, TASK, docker_sandbox=True)
    with pytest.raises(ConfigError, match="no usable address"):
        await access.grant(task_id=TASK, owner="u", model=ModelRef(model="m"), budget_usd=1)


@pytest.mark.parametrize(
    "answer",
    [{}, {"token": "x"}, {"token": "x", "expires_at": "soon"}, {"token": "x", "expires_at": "2026-12-30T10:00:00"}],
)
async def test_a_token_answer_that_is_none_is_an_error_that_is_tried_again(answer: dict[str, Any]) -> None:
    """It was a ``KeyError``, or a time without a zone that failed later, when the token's age was looked at."""
    broker = RemoteBroker(Connection([answer]).real, TASK)
    with pytest.raises(RepoError) as raised:
        await broker.repo_token(user_id="u", connection_id="c", repository="acme/web", access="pull")
    assert (raised.value.code, raised.value.retryable) == ("broker_unavailable", True)


# ------------------------------------------------------------------------------------------------------- results


async def report_of(tmp_path: Path, result: RunResult) -> RunResult:
    """What Code Factory is told when a task ends with ``result``."""
    connection = Connection()
    executor = MachineExecutor(
        settings=Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        sandboxes=cast(Any, None),
        engine=cast(Any, None),
        mode="host",
        runs_dir=tmp_path,
        machine_id="m",
    )

    class Runner:
        async def run(self, *_: Any, **__: Any) -> RunResult:
            return result

    executor._runner = lambda _c, _j: Runner()  # type: ignore[method-assign]  # pyright: ignore[reportAttributeAccessIssue]
    executor.bind(connection.real)
    repo = GitHubRepoSource(repository="acme/web", user_id="u", connection_id="c")
    spec = TaskSpec(id=TASK, prompt="x", repo=repo)
    profile = AgentProfile(name="p", model=ModelRef(model="m"))
    await executor.on_run(RunJob(task_id=TASK, run_id=RUN, first_seq=1, spec=spec, profile=profile))
    told = await asyncio.wait_for(executor.finished.get(), 5)
    finished = [m for m in connection.sent if isinstance(m, Finished)]
    assert len(finished) == 1 and finished[0].result == told
    return told


def done(**over: Any) -> RunResult:
    ended = failed_result(TASK, UNREPORTABLE, "")
    return ended.model_copy(update={"status": TaskStatus.succeeded, "error": None} | over)


async def test_a_result_with_a_broken_character_arrives(tmp_path: Path) -> None:
    told = await report_of(tmp_path, done(summary="Added the page " + HALF_AN_EMOJI))
    assert told.status is TaskStatus.succeeded and (told.summary or "").startswith("Added the page")


async def test_a_change_of_too_many_files_is_reported_once_as_that(tmp_path: Path) -> None:
    """It was one message of more than 2 MB, which never arrived: the task ran five times, at full cost each time."""
    files = [f"src/generated/{'x' * 80}/{i}.ts" for i in range(30_000)]
    told = await report_of(
        tmp_path, done(diff_stats=DiffStats(files_changed=len(files), files=files, insertions=1, deletions=0))
    )
    assert told.status is TaskStatus.failed and told.error is not None and told.error.code == "change_too_large"


async def test_a_result_that_cannot_be_sent_ends_the_task_all_the_same(tmp_path: Path) -> None:
    files = ["src/" + HALF_AN_EMOJI]
    broken = DiffStats.model_construct(files_changed=1, files=files, insertions=1, deletions=0)
    told = await report_of(tmp_path, done(diff_stats=broken))
    assert told.status is TaskStatus.failed
    assert told.error == UNREPORTABLE

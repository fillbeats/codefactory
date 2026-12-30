"""The database goes away (it restarts, the network breaks) at every moment of a task's life. A task may take longer
then; it never gets lost, never ends as failed for that, and what the agent did is never done, or paid for, twice."""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast

import pytest

from codefactory.contracts import DeliveryResult, RunResult, TaskEvent, TaskRecord, TaskStatus
from codefactory.core import RepoError
from codefactory.core.testing import FakeClock
from codefactory.runner import EventSink
from codefactory.store import MemoryTaskStore, TaskStore
from codefactory.worker.ports import Emit, TaskNotStarted
from codefactory.worker.reaper import Reaper, SweepReport
from codefactory.worker.worker import Worker, WorkerConfig

from .fakes import NOW, FakeDeliverer, FakeRunner, RunnerFactory, delivery_for, github_spec, run_result


class Faulty:
    """A store whose calls fail when ``breaks`` says so: before they are carried out, or after (the answer is lost)."""

    def __init__(self, store: MemoryTaskStore, breaks: Callable[[str], str | None]) -> None:
        self._store = store
        self.breaks = breaks

    def __getattr__(self, name: str) -> Any:
        call = getattr(self._store, name)

        async def faulty(*args: Any, **kwargs: Any) -> Any:
            how = self.breaks(name)
            if how == "before":
                raise ConnectionRefusedError("the database is away")
            answer = await call(*args, **kwargs)
            if how == "after":
                raise ConnectionError("connection lost")
            return answer

        return faulty


def never(_name: str) -> str | None:
    return None


def always(_name: str) -> str | None:
    return "before"


@dataclass
class Runners(RunnerFactory):
    """As the real runner: an event that cannot be stored does not end a run."""

    def __call__(self, sinks: Sequence[EventSink]) -> FakeRunner:
        return super().__call__([Tolerant(sink) for sink in sinks])


class Tolerant:
    def __init__(self, sink: EventSink) -> None:
        self._sink = sink

    async def emit(self, event: TaskEvent) -> None:
        with contextlib.suppress(ConnectionError):
            await self._sink.emit(event)

    async def raw(self, task_id: str, record: dict[str, Any]) -> None:
        return None

    async def close(self) -> None:
        return None


def rig(
    *, factory: RunnerFactory | None = None, lease_s: float = 60, slots: int = 2
) -> tuple[Worker, Faulty, MemoryTaskStore, RunnerFactory, FakeDeliverer]:
    memory = MemoryTaskStore()
    faulty = Faulty(memory, never)
    factory, deliverer = factory or Runners(), FakeDeliverer()
    config = WorkerConfig(
        worker_id="w1", lease_s=lease_s, poll_s=0.02, cancel_poll_s=0.02, deliver_retry_s=0.02, slots=slots,
        per_user_running=slots,
    )  # fmt: skip
    worker = Worker(store=cast(TaskStore, faulty), runner_factory=factory, deliverer=deliverer, config=config)
    return worker, faulty, memory, factory, deliverer


async def until(check: Callable[[], bool] | Callable[[], Any], *, within: float = 20) -> None:
    async with asyncio.timeout(within):
        while not (await got if asyncio.iscoroutine(got := check()) else got):  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def has(store: MemoryTaskStore, task_id: str, status: TaskStatus) -> bool:
    record = await store.get_task(task_id)
    return record is not None and record.status is status


CALLS_OF_A_RUN = ["get_task", "update_task", "approve", "complete_job", "append_events", "get_user_settings"]


@pytest.mark.parametrize("how", ["before", "after"])
@pytest.mark.parametrize("name", CALLS_OF_A_RUN)
async def test_the_outcome_of_a_run_waits_for_the_database(name: str, how: str) -> None:
    gate = asyncio.Event()
    worker, faulty, memory, factory, deliverer = rig(factory=Runners(gate=gate))
    await memory.create_task(github_spec("t", mode="branch", approval=False), owner="u1", title="t")
    running = asyncio.create_task(worker.drain())
    await until(lambda: bool(factory.made) and factory.made[0].started.is_set())
    left = [3]

    def breaks(called: str) -> str | None:
        if called != name or not left[0]:
            return None
        left[0] -= 1
        return how

    faulty.breaks = breaks
    gate.set()
    assert await asyncio.wait_for(running, 20) == 2, "one run and one push"
    record = await memory.get_task("t")
    assert record is not None and record.status is TaskStatus.succeeded and record.error is None
    assert record.result is not None and record.delivery is not None and record.delivery.pushed
    assert len(factory.made) == 1 and deliverer.delivered == ["t"]
    assert not await memory.expired_jobs() and not await memory.pending_jobs()


async def test_a_pushed_change_is_never_called_failed() -> None:
    worker, faulty, memory, _, deliverer = rig()
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    await worker.drain()
    await memory.approve("t")
    left = [4]

    def breaks(name: str) -> str | None:
        if not deliverer.delivered or name not in ("update_task", "complete_job") or not left[0]:
            return None
        left[0] -= 1
        return "before"

    faulty.breaks = breaks
    await worker.drain()
    record = await memory.get_task("t")
    assert record is not None and record.status is TaskStatus.succeeded and deliverer.delivered == ["t"]
    assert record.delivery is not None and record.delivery.pr_url


async def test_a_task_the_database_left_before_it_ran_starts_again_and_not_for_ever() -> None:
    worker, faulty, memory, factory, _ = rig()
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    left = [3]

    def breaks(name: str) -> str | None:
        if name != "list_secret_names" or not left[0]:
            return None
        left[0] -= 1
        return "before"

    faulty.breaks = breaks
    async with asyncio.timeout(20):
        while not factory.made:
            await worker.drain()
            await asyncio.sleep(0.02)
    assert await has(memory, "t", TaskStatus.awaiting_approval)

    await memory.create_task(github_spec("t2"), owner="u1", title="t")

    def without_secrets(name: str) -> str | None:
        return "before" if name == "list_secret_names" else None

    faulty.breaks = without_secrets
    async with asyncio.timeout(20):
        while not await has(memory, "t2", TaskStatus.failed):
            await worker.drain()
            await asyncio.sleep(0.02)
    assert len(factory.made) == 1


async def test_an_outage_longer_than_the_lease_loses_nothing() -> None:
    """The run goes on meanwhile. When the database is back the job is still this worker's, although its lease ran
    out: nobody else could take it."""
    gate = asyncio.Event()
    worker, faulty, memory, factory, _ = rig(factory=Runners(gate=gate), lease_s=0.3)
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    stop = asyncio.Event()
    working = asyncio.create_task(worker.run_forever(stop))
    await until(lambda: bool(factory.made) and factory.made[0].started.is_set())
    faulty.breaks = always
    await asyncio.sleep(0.5)
    gate.set()
    await asyncio.sleep(0.5)
    assert len(await memory.expired_jobs()) == 1
    faulty.breaks = never
    await until(lambda: has(memory, "t", TaskStatus.awaiting_approval))
    await until(lambda: _no_jobs(memory))
    stop.set()
    await asyncio.wait_for(working, 10)
    assert len(factory.made) == 1


async def _no_jobs(store: MemoryTaskStore) -> bool:
    return not store._jobs  # pyright: ignore[reportPrivateUsage]


async def test_a_job_that_went_to_somebody_else_meanwhile_is_left_to_them() -> None:
    gate = asyncio.Event()
    worker, faulty, memory, factory, _ = rig(factory=Runners(gate=gate), lease_s=0.2)
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    running = asyncio.create_task(worker.drain(max_jobs=1))
    await until(lambda: bool(factory.made) and factory.made[0].started.is_set())
    faulty.breaks = always
    gate.set()
    await asyncio.sleep(0.4)
    job = (await memory.expired_jobs())[0]
    assert await memory.requeue_job(job.id)  # as the reaper of another worker does
    await memory.update_task("t", status=TaskStatus.queued)
    taken = await memory.claim_job(worker_id="w2", lease_s=60, per_user_running=1)
    assert taken is not None
    await memory.update_task("t", status=TaskStatus.provisioning)
    faulty.breaks = never
    assert await asyncio.wait_for(running, 20) == 1
    record = await memory.get_task("t")
    assert record is not None and record.status is TaskStatus.provisioning and record.result is None
    assert await memory.renew_lease(taken.id, worker_id="w2", lease_s=60)


async def test_a_worker_that_is_told_to_stop_does_not_wait_for_long(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codefactory.worker.worker.STOPPING_WAIT_S", 0.3)
    worker, faulty, memory, factory, _ = rig(factory=Runners(block=True))
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    stop = asyncio.Event()
    working = asyncio.create_task(worker.run_forever(stop))
    await until(lambda: bool(factory.made) and factory.made[0].started.is_set())
    faulty.breaks = always
    stop.set()
    await asyncio.wait_for(working, 5)


@pytest.mark.parametrize("status", [TaskStatus.awaiting_approval, TaskStatus.pushing])
async def test_a_finished_run_whose_job_was_left_behind_is_not_run_again(status: TaskStatus) -> None:
    """Its worker wrote the outcome down and died before it could take the job out of the queue."""
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    await store.create_task(github_spec("t"), owner="u1", title="t")
    assert await store.claim_job(worker_id="gone", lease_s=60, per_user_running=1)
    await store.update_task("t", status=TaskStatus.awaiting_approval, delivery=delivery_for("t"))
    if status is TaskStatus.pushing:
        await store.approve("t")
    clock.advance(120)
    reaper = Reaper(store=store, sandboxes=None, deliverer=None, approval_ttl=timedelta(days=3), clock=clock)
    report = await reaper.sweep()
    assert report.jobs_requeued == [] and await store.expired_jobs() == []
    assert await has(store, "t", status)
    assert await store.pending_jobs() == (1 if status is TaskStatus.pushing else 0), "the push still happens"


@pytest.mark.parametrize("finder", ["reaper", "worker"])
async def test_a_change_to_push_without_asking_is_pushed_although_its_worker_died_before_it_could(finder: str) -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    await store.create_task(github_spec("t", mode="branch", approval=False), owner="u1", title="t")
    job = await store.claim_job(worker_id="gone", lease_s=60, per_user_running=1)
    assert job is not None
    delivery = delivery_for("t")
    await store.update_task("t", status=TaskStatus.awaiting_approval, delivery=delivery)
    clock.advance(120)
    deliverer = FakeDeliverer()
    if finder == "reaper":
        await Reaper(store=store, sandboxes=None, deliverer=None, approval_ttl=timedelta(days=3), clock=clock).sweep()
    else:
        assert await store.requeue_job(job.id)
    config = WorkerConfig(worker_id="w2")
    worker = Worker(store=store, runner_factory=RunnerFactory(), deliverer=deliverer, config=config, clock=clock)
    await worker.drain()
    assert await has(store, "t", TaskStatus.succeeded) and deliverer.delivered == ["t"]


async def test_a_job_whose_worker_never_heard_of_it_is_not_the_tasks_fault() -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    await store.create_task(github_spec("t"), owner="u1", title="t")
    reaper = Reaper(store=store, sandboxes=None, deliverer=None, approval_ttl=timedelta(days=3), clock=clock)
    for tries in range(1, 6):
        assert await store.claim_job(worker_id="w", lease_s=60, per_user_running=1)
        clock.advance(61)
        report = await reaper.sweep()
        assert report.jobs_requeued == (["t"] if tries < 5 else []), "and not for ever"
        clock.advance(30)
    assert await has(store, "t", TaskStatus.failed)


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"), TimeoutError(), ConnectionError("docker")])
async def test_an_error_of_the_run_that_looks_like_the_databases_does_not_run_it_again(error: Exception) -> None:
    """The worker's disk was full when a finished run was written down: the agent ran six times, each one paid for."""
    worker, _, memory, factory, _ = rig()

    class Failing(FakeRunner):
        async def run(self, *args: Any, **kwargs: Any) -> Any:
            await super().run(*args, **kwargs)
            raise error

    made: list[Failing] = []

    def make(sinks: Sequence[EventSink]) -> FakeRunner:
        made.append(Failing(sinks))
        return made[-1]

    worker._runner_factory = make  # pyright: ignore[reportPrivateUsage]
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    for _ in range(10):
        await worker.drain()
        await asyncio.sleep(0.02)
    assert len(made) == 1 and factory.made == []
    record = await memory.get_task("t")
    assert record is not None and record.status is TaskStatus.failed
    assert record.error is not None and record.error.code == "internal_error"


async def test_an_error_of_the_push_does_not_push_again() -> None:
    worker, _, memory, _, deliverer = rig()
    tries: list[str] = []

    async def deliver(record: TaskRecord, *, emit: Emit) -> DeliveryResult:
        tries.append(record.id)
        raise OSError(28, "No space left on device")

    deliverer.deliver = deliver  # type: ignore[method-assign]
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    await worker.drain()
    await memory.approve("t")
    for _ in range(5):
        await worker.drain()
        await asyncio.sleep(0.02)
    assert tries == ["t"] and await has(memory, "t", TaskStatus.failed)


@pytest.mark.parametrize("looks_again", [True, False])
async def test_a_run_that_ends_just_after_an_outage_is_never_shown_and_then_replaced(
    looks_again: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outage was longer than the lease, and the reaper looked before the worker had renewed it."""
    monkeypatch.setattr("codefactory.worker.reaper.SECOND_LOOK_S", 1.5 if looks_again else 0.0)
    monkeypatch.setattr("codefactory.worker.reaper.REQUEUE_AFTER_S", 0.3)
    gate = asyncio.Event()
    worker, faulty, memory, factory, _ = rig(factory=Runners(gate=gate), lease_s=1.5)
    await memory.create_task(github_spec("t"), owner="u1", title="t")
    written: list[str] = []
    update = memory.update_task

    async def updated(task_id: str, **values: Any) -> TaskRecord:
        written.append(getattr(values.get("status"), "value", ""))
        return await update(task_id, **values)

    monkeypatch.setattr(memory, "update_task", updated)

    class Slow:
        async def list(self) -> list[Any]:
            await asyncio.sleep(0.5)  # Docker takes its time
            return []

    reaper = Reaper(store=memory, sandboxes=cast(Any, Slow()), deliverer=None, approval_ttl=timedelta(days=3))
    stop = asyncio.Event()
    working = asyncio.create_task(worker.run_forever(stop))
    await until(lambda: bool(factory.made) and factory.made[0].started.is_set())
    faulty.breaks = always
    await asyncio.sleep(1.7)
    faulty.breaks = never
    sweeping = asyncio.create_task(reaper._orphaned_jobs(SweepReport()))  # pyright: ignore[reportPrivateUsage]
    await asyncio.sleep(0.1)
    gate.set()
    await sweeping
    await until(lambda: has(memory, "t", TaskStatus.awaiting_approval))
    await until(lambda: _no_jobs(memory))
    stop.set()
    await asyncio.wait_for(working, 10)
    assert written.count("awaiting_approval") == 1, written
    if looks_again:
        assert len(factory.made) == 1, "the worker was only slow to say that it is there"


class SecondTry:
    """Its first start or push does not happen, the second one takes its time."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.tries = 0

    def __call__(self, sinks: Sequence[EventSink]) -> Any:
        return self

    async def run(self, spec: Any, **_: Any) -> RunResult:
        self.tries += 1
        if self.tries == 1:
            raise TaskNotStarted("the machine is busy", retry_in_s=0)
        await self.gate.wait()
        return run_result(spec.id, TaskStatus.succeeded, delivery=delivery_for(spec.id))

    async def deliver(self, record: TaskRecord, *, emit: Emit) -> DeliveryResult:
        self.tries += 1
        if self.tries == 1:
            raise RepoError("push_failed", "GitHub is not answering.", retryable=True)
        await self.gate.wait()
        assert record.delivery is not None
        return record.delivery.model_copy(update={"pushed": True})

    async def discard(self, record: TaskRecord) -> None:
        return None


@pytest.mark.parametrize("reading_fails", [False, True])
@pytest.mark.parametrize("kind", ["run", "deliver"])
async def test_a_job_taken_again_is_not_the_earlier_handlers_any_more(kind: str, reading_fails: bool) -> None:
    """The answer to "I give it back" got lost: this worker took the job again, and the one who had given it back went
    on trying. The lease was the same worker's, so it gave back the job that was running now, which ran once more. And
    an error before that second start was taken for one after it, and ended the task."""
    second = SecondTry()
    worker, faulty, memory, _, _ = rig(factory=cast(Any, second) if kind == "run" else None, slots=3)
    await memory.create_task(github_spec("t", mode="branch", approval=False), owner="u1", title="t")
    if kind == "deliver":
        worker._deliverer = cast(Any, second)  # pyright: ignore[reportPrivateUsage]
    lost: list[str] = []

    def breaks(name: str) -> str | None:
        if name == "release_job" and not lost:
            lost.append(name)
            return "after"
        if reading_fails and name == "get_task" and lost == ["release_job"]:
            lost.append(name)
            return "before"
        return None

    faulty.breaks = breaks
    stop = asyncio.Event()
    working = asyncio.create_task(worker.run_forever(stop))
    await until(lambda: second.tries == 2)
    await asyncio.sleep(0.5)  # the first handler tries again after 0.1 s
    assert second.tries == 2 and await memory.pending_jobs() == 0
    second.gate.set()
    await until(lambda: has(memory, "t", TaskStatus.succeeded))
    await until(lambda: _no_jobs(memory))
    stop.set()
    await asyncio.wait_for(working, 10)
    assert second.tries == 2


class Deliverer(FakeDeliverer):
    """Pushes one of three only at the second try."""

    def __init__(self) -> None:
        super().__init__()
        self.tried: set[str] = set()

    async def deliver(self, record: TaskRecord, *, emit: Emit) -> DeliveryResult:
        if record.id not in self.tried and int(record.id[1:]) % 3 == 0:
            self.tried.add(record.id)
            raise RepoError("push_failed", "GitHub is not answering.", retryable=True)
        return await super().deliver(record, emit=emit)


@pytest.mark.parametrize("seed", range(6))
async def test_a_database_that_fails_at_random(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """24 tasks, and for three seconds a database that goes and comes back, and loses an answer now and then, with a
    reaper that looks in between."""
    monkeypatch.setattr("codefactory.worker.reaper.REQUEUE_AFTER_S", 0.3)
    monkeypatch.setattr("codefactory.worker.reaper.SECOND_LOOK_S", 0.6)  # as much of the lease as really, or more
    chance = random.Random(seed)  # noqa: S311
    away = [chance.random() < 0.5 for _ in range(40)]
    began = time.monotonic()

    def breaks(_name: str) -> str | None:
        moment = int((time.monotonic() - began) / 0.08)
        if moment < len(away) and away[moment]:
            return "before"
        return "after" if chance.random() < 0.03 else None

    worker, faulty, memory, factory, _ = rig(lease_s=1.0, slots=6)
    worker._deliverer = deliverer = Deliverer()  # pyright: ignore[reportPrivateUsage]
    ids = [f"t{n}" for n in range(24)]
    for n, task_id in enumerate(ids):
        await memory.create_task(github_spec(task_id, mode="branch", approval=False), owner=f"u{n % 5}", title="t")
    faulty.breaks = breaks
    reaper = Reaper(
        store=cast(TaskStore, faulty), sandboxes=None, deliverer=None, approval_ttl=timedelta(days=3)
    )  # fmt: skip
    stop = asyncio.Event()
    loops = [
        asyncio.create_task(worker.run_forever(stop)),
        asyncio.create_task(reaper.run_forever(stop, interval_s=0.2)),
    ]

    async def ended() -> bool:
        records = [await memory.get_task(task_id) for task_id in ids]
        return all(record is not None and record.status.is_terminal for record in records)

    await asyncio.sleep(3.2)
    faulty.breaks = never
    try:
        await until(ended, within=30)
        await until(lambda: _no_jobs(memory), within=30)
    except TimeoutError:
        left = [r.id + " " + r.status.value for r in [await memory.get_task(i) for i in ids] if r and not r.finished_at]
        raise AssertionError((left, memory._jobs)) from None  # pyright: ignore[reportPrivateUsage]
    stop.set()
    await asyncio.wait_for(asyncio.gather(*loops), 10)
    for task_id in ids:
        record = await memory.get_task(task_id)
        assert record is not None and record.status is TaskStatus.succeeded, (task_id, record and record.error)
        assert record.delivery is not None and record.delivery.pushed and record.result is not None
    runs = [str(call["spec"].id) for made in factory.made for call in cast(list[dict[str, Any]], made.calls)]
    assert sorted(runs) == sorted(ids), "no run is paid for twice"
    assert set(deliverer.delivered) == set(ids)

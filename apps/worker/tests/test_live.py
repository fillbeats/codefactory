"""Live apps (contracts 1.9.0): the worker gives the app the agent left running a link; the reaper stops it."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta

from codefactory.contracts import LIVE_TOKEN_PATTERN, LiveApp, LiveState, SandboxSpec, TaskStatus
from codefactory.core.testing import FakeClock
from codefactory.sandbox.base import DiskUse
from codefactory.sandbox.testing import FakeSandboxProvider
from codefactory.store import LiveLink, MemoryTaskStore
from codefactory.worker.reaper import Reaper
from codefactory.worker.worker import Worker, WorkerConfig

from .fakes import NOW, FakeDeliverer, RunnerFactory, github_spec


def app(sandbox_id: str = "sbx-1") -> LiveApp:
    return LiveApp(port=5173, title="Portfolio", sandbox_id=sandbox_id, upstream_url="http://127.0.0.1:55012")


def worker_rig(factory: RunnerFactory, *, per_user: int = 2) -> tuple[Worker, MemoryTaskStore, FakeClock]:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    config = WorkerConfig(
        worker_id="w1", poll_s=0.01, cancel_poll_s=0.01, live_idle_s=1800, live_max_s=3 * 3600, live_per_user=per_user
    )
    worker = Worker(store=store, runner_factory=factory, deliverer=FakeDeliverer(), config=config, clock=clock)
    return worker, store, clock


def reaper(store: MemoryTaskStore, clock: FakeClock, sandboxes: FakeSandboxProvider) -> Reaper:
    return Reaper(store=store, sandboxes=sandboxes, deliverer=None, approval_ttl=timedelta(hours=72), clock=clock)


async def test_a_run_with_a_live_app_gets_a_secret_link_that_lives_while_used() -> None:
    worker, store, _ = worker_rig(RunnerFactory(live=app()))
    await store.create_task(github_spec("t-live"), owner="u1", title="t")
    await worker.drain()
    record = await store.get_task("t-live")
    assert record is not None and record.status is TaskStatus.awaiting_approval  # the task goes on as before
    live = record.live
    assert live is not None and live.app == app()
    assert re.fullmatch(LIVE_TOKEN_PATTERN, live.token)
    assert live.expires_at == NOW + timedelta(minutes=30) and live.ends_at == NOW + timedelta(hours=3)
    assert live.active(NOW) and live.stopped_at is None
    assert (await store.live_link(live.token)) == LiveLink(task_id=record.id, owner=record.owner, live=live)


async def test_every_link_is_different() -> None:
    worker, store, _ = worker_rig(RunnerFactory(live=app()), per_user=5)
    for i in range(3):
        await store.create_task(github_spec(f"t-{i}"), owner="u1", title="t")
    await worker.drain()
    tokens = {(await store.get_task(f"t-{i}")).live.token for i in range(3)}  # type: ignore[union-attr]
    assert len(tokens) == 3


async def test_a_users_third_live_app_expires_their_oldest() -> None:
    worker, store, clock = worker_rig(RunnerFactory(live=app()), per_user=2)
    for i in range(3):
        await store.create_task(github_spec(f"t-{i}"), owner="u1", title="t")
        await worker.drain()
        clock.advance(60)
    lives = [(await store.get_task(f"t-{i}")).live for i in range(3)]  # type: ignore[union-attr]
    now = clock.now()
    assert [lv is not None and lv.active(now) for lv in lives] == [False, True, True]
    # Another user's apps are not touched.
    await store.create_task(github_spec("t-other"), owner="u2", title="t")
    await worker.drain()
    assert (await store.get_task("t-2")).live.active(clock.now())  # type: ignore[union-attr]


async def test_a_run_cut_short_records_its_app_already_expired() -> None:
    factory = RunnerFactory(block=True, live=app())
    worker, store, clock = worker_rig(factory)
    await store.create_task(github_spec("t-cancel"), owner="u1", title="t")
    job = asyncio.create_task(worker.drain())
    async with asyncio.timeout(5):
        while not factory.made:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        await factory.made[0].started.wait()
    await store.request_cancel("t-cancel")
    await asyncio.wait_for(job, 5)
    record = await store.get_task("t-cancel")
    assert record is not None and record.live is not None and not record.live.active(clock.now())


async def test_the_reaper_stops_expired_and_cancelled_live_apps_and_removes_their_sandboxes() -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    sandboxes = FakeSandboxProvider(clock=clock)
    boxes = [await sandboxes.create(SandboxSpec(image="i"), owner="w1", task_id=f"t-{i}") for i in range(3)]
    for i in range(3):
        await store.create_task(github_spec(f"t-{i}"), owner="u1", title="t")
    # t-0 used recently, t-1 idle too long, t-2 active but its task was cancelled.

    def state(box_id: str, *, idle: timedelta) -> LiveState:
        return LiveState(
            token=box_id.replace("-", "").ljust(24, "0"),
            app=app(box_id),
            started_at=NOW,
            expires_at=NOW + idle,
            ends_at=NOW + timedelta(hours=3),
        )

    await store.set_live("t-0", state(boxes[0].id, idle=timedelta(minutes=30)))
    await store.set_live("t-1", state(boxes[1].id, idle=timedelta(minutes=5)))
    await store.set_live("t-2", state(boxes[2].id, idle=timedelta(minutes=30)))
    await store.request_cancel("t-2")
    clock.advance(600)
    report = await reaper(store, clock, sandboxes).sweep()
    assert sorted(report.live_stopped) == ["t-1", "t-2"]
    assert sorted(sandboxes.destroyed) == sorted([boxes[1].id, boxes[2].id])
    assert (await store.get_task("t-1")).live.stopped_at == clock.now()  # type: ignore[union-attr]
    assert (await store.get_task("t-0")).live.stopped_at is None  # type: ignore[union-attr]
    assert await store.list_live_tasks() == [await store.get_task("t-0")]
    # A second sweep does nothing more.
    assert (await reaper(store, clock, sandboxes).sweep()).live_stopped == []


async def test_a_user_who_turned_live_apps_off_gets_none_kept() -> None:
    """D-38: live apps off on the plugin page: recorded already expired, so the reaper removes the sandbox."""
    worker, store, clock = worker_rig(RunnerFactory(live=app()))
    await store.put_user_settings("u1", {"live_enabled": False})
    await store.create_task(github_spec("t-off"), owner="u1", title="t")
    await worker.drain()
    record = await store.get_task("t-off")
    assert record is not None and record.live is not None and not record.live.active(clock.now())


async def test_a_live_app_stops_after_the_users_own_idle_time() -> None:
    worker, store, _ = worker_rig(RunnerFactory(live=app()))
    await store.put_user_settings("u1", {"live_idle_minutes": 10})
    await store.create_task(github_spec("t-idle"), owner="u1", title="t")
    await worker.drain()
    record = await store.get_task("t-idle")
    assert record is not None and record.live is not None
    assert record.live.expires_at == NOW + timedelta(minutes=10)


async def test_the_reaper_stops_a_live_app_that_filled_its_disk() -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    sandboxes = FakeSandboxProvider(clock=clock)
    for i in range(3):
        box = await sandboxes.create(SandboxSpec(image="i"), owner="w1", task_id=f"t-{i}")
        await store.create_task(github_spec(f"t-{i}"), owner="u1", title="t")
        await store.set_live(
            f"t-{i}",
            LiveState(
                token=box.id.replace("-", "").ljust(24, "0"),
                app=app(box.id),
                started_at=NOW,
                expires_at=NOW + timedelta(hours=1),
                ends_at=NOW + timedelta(hours=3),
            ),
        )
        sandboxes.disk[box.id] = DiskUse(written=i * 9 * 1024**3, cache=3 * 1024**3)
    report = await reaper(store, clock, sandboxes).sweep()  # 3, 12 and 21 GB; 20 is the limit
    assert report.live_stopped == ["t-2"]
    assert sandboxes.destroyed == ["fake-3"]


async def test_the_reaper_ends_a_live_app_whose_sandbox_stopped_but_not_another_hosts() -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    sandboxes = FakeSandboxProvider(clock=clock)
    ids = {"t-runs": "", "t-memory": "", "t-elsewhere": "another-hosts-sandbox"}
    for task, there in ids.items():
        box = there or (await sandboxes.create(SandboxSpec(image="i"), owner="w1", task_id=task)).id
        ids[task] = box
        await store.create_task(github_spec(task), owner="u1", title="t")
        await store.set_live(
            task,
            LiveState(
                token=box.replace("-", "").ljust(24, "0"),
                app=app(box),
                started_at=NOW,
                expires_at=NOW + timedelta(hours=1),
                ends_at=NOW + timedelta(hours=3),
            ),
        )
    sandboxes.stopped[ids["t-memory"]] = "memory"
    report = await reaper(store, clock, sandboxes).sweep()
    assert report.live_stopped == ["t-memory"]
    assert sandboxes.destroyed == [ids["t-memory"]]


async def test_the_reaper_looks_for_old_package_caches_once_an_hour() -> None:
    clock = FakeClock(NOW)
    asked: list[object] = []

    class Sandboxes(FakeSandboxProvider):
        async def drop_old_caches(self) -> list[str]:
            asked.append(clock.now())
            return ["cf-cache-0123456789abcdef"]

    keeper = reaper(MemoryTaskStore(clock=clock), clock, Sandboxes(clock=clock))
    for _ in range(3):
        await keeper.sweep()
        clock.advance(1799)
    assert len(asked) == 1
    clock.advance(10)
    await keeper.sweep()
    assert len(asked) == 2

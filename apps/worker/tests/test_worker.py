from __future__ import annotations

import asyncio

import pytest

from codefactory.contracts import TaskStatus
from codefactory.core import RepoError
from codefactory.core.testing import FakeClock
from codefactory.store import MemoryTaskStore
from codefactory.worker.worker import Worker, WorkerConfig

from .fakes import NOW, FakeDeliverer, RunnerFactory, github_spec, unavailable


def rig(
    *, factory: RunnerFactory | None = None, deliverer: FakeDeliverer | None = None, lease_s: float = 60.0
) -> tuple[Worker, MemoryTaskStore, RunnerFactory, FakeDeliverer, FakeClock]:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    factory = factory or RunnerFactory()
    deliverer = deliverer or FakeDeliverer()
    config = WorkerConfig(worker_id="w1", lease_s=lease_s, poll_s=0.01, cancel_poll_s=0.01, deliver_retry_s=5)
    worker = Worker(store=store, runner_factory=factory, deliverer=deliverer, config=config, clock=clock)
    return worker, store, factory, deliverer, clock


async def started(factory: RunnerFactory) -> None:
    """Wait until the first runner is running (it signals with an event once it exists)."""
    async with asyncio.timeout(5):
        while not factory.made:  # noqa: ASYNC110 - the runner (and its event) does not exist yet
            await asyncio.sleep(0.01)
        await factory.made[0].started.wait()


async def statuses(store: MemoryTaskStore, task_id: str) -> list[str]:
    return [str(e.data["status"]) for e in await store.list_events(task_id) if "status" in e.data]


async def test_approval_flow_from_queued_to_pull_request() -> None:
    worker, store, _, deliverer, _ = rig()
    await store.create_task(github_spec("t-approve"), owner="u1", title="Add dark mode", call_id="call-1")

    assert await worker.drain() == 1
    record = await store.get_task("t-approve")
    assert record is not None and record.status is TaskStatus.awaiting_approval
    assert record.delivery is not None and not record.delivery.pushed
    assert deliverer.delivered == []

    await store.approve("t-approve")
    assert await worker.drain() == 1
    record = await store.get_task("t-approve")
    assert record is not None and record.status is TaskStatus.succeeded
    assert record.delivery is not None and record.delivery.pr_url == "https://github.com/acme/web/pull/7"
    assert record.finished_at is not None
    seqs = [e.seq for e in await store.list_events("t-approve")]
    assert seqs == list(range(1, len(seqs) + 1)), "runner and worker events share one gapless sequence"
    assert await statuses(store, "t-approve") == [
        "provisioning",
        "running_agent",
        "awaiting_approval",
        "pushing",
        "succeeded",
    ]


async def test_without_approval_it_pushes_straight_away() -> None:
    worker, store, _, deliverer, _ = rig()
    await store.create_task(github_spec("t-auto", mode="branch", approval=False), owner="u1", title="t")
    assert await worker.drain() == 2  # the run job, then the deliver job it enqueued
    record = await store.get_task("t-auto")
    assert record is not None and record.status is TaskStatus.succeeded
    assert record.delivery is not None and record.delivery.pushed and record.delivery.pr_url is None
    assert deliverer.delivered == ["t-auto"]


async def test_failed_run_is_recorded_and_nothing_is_delivered() -> None:
    worker, store, _, deliverer, _ = rig(factory=RunnerFactory(outcome=TaskStatus.failed))
    await store.create_task(github_spec("t-fail"), owner="u1", title="t")
    await worker.drain()
    record = await store.get_task("t-fail")
    assert record is not None and record.status is TaskStatus.failed
    assert record.error is not None and record.result is not None
    assert deliverer.delivered == []


async def test_user_cancel_while_running() -> None:
    factory = RunnerFactory(block=True)
    worker, store, _, _, _ = rig(factory=factory)
    await store.create_task(github_spec("t-cancel"), owner="u1", title="t")
    job = asyncio.create_task(worker.drain())
    await started(factory)
    await store.request_cancel("t-cancel")
    await asyncio.wait_for(job, 5)
    record = await store.get_task("t-cancel")
    assert record is not None and record.status is TaskStatus.cancelled


async def test_cancel_after_claim_but_before_start_is_not_overwritten() -> None:
    """A queued task is cancelled at once by the store; a worker that already claimed it must not revive it."""
    worker, store, factory, _, _ = rig()
    await store.create_task(github_spec("t-race"), owner="u1", title="t")
    job = await store.claim_job(worker_id="w1", lease_s=60, per_user_running=1)
    assert job is not None
    await store.request_cancel("t-race")  # still "queued" in the store: cancelled immediately
    await worker.handle(job)
    record = await store.get_task("t-race")
    assert record is not None and record.status is TaskStatus.cancelled
    assert factory.made == [], "the runner never started"


async def test_shutdown_puts_a_running_task_back_in_the_queue() -> None:
    factory = RunnerFactory(block=True)
    worker, store, _, _, _ = rig(factory=factory)
    await store.create_task(github_spec("t-deploy"), owner="u1", title="t")
    stop = asyncio.Event()
    loop = asyncio.create_task(worker.run_forever(stop))
    await started(factory)
    stop.set()
    await asyncio.wait_for(loop, 5)
    record = await store.get_task("t-deploy")
    assert record is not None and record.status is TaskStatus.queued and record.error is None
    assert await store.pending_jobs() == 1, "the job is claimable again"


async def test_retryable_delivery_errors_are_retried_then_succeed() -> None:
    deliverer = FakeDeliverer(fail_with=[unavailable()])
    worker, store, _, _, clock = rig(deliverer=deliverer)
    await store.create_task(github_spec("t-retry", approval=False), owner="u1", title="t")
    assert await worker.drain() == 2  # run, then a deliver attempt that is released for later
    record = await store.get_task("t-retry")
    assert record is not None and record.status is TaskStatus.pushing
    clock.advance(10)
    assert await worker.drain() == 1
    record = await store.get_task("t-retry")
    assert record is not None and record.status is TaskStatus.succeeded


async def test_permanent_delivery_errors_fail_the_task() -> None:
    deliverer = FakeDeliverer(fail_with=[RepoError("branch_exists", "That branch already exists on GitHub.")])
    worker, store, _, _, _ = rig(deliverer=deliverer)
    await store.create_task(github_spec("t-perm", approval=False), owner="u1", title="t")
    await worker.drain()
    record = await store.get_task("t-perm")
    assert record is not None and record.status is TaskStatus.failed
    assert record.error is not None and record.error.code == "branch_exists"
    assert record.delivery is not None, "the prepared change is kept on the record"


async def test_vault_secrets_reach_the_runner(tmp_path: object) -> None:
    from pydantic import SecretStr

    from codefactory.store.vault import Vault

    worker, store, factory, _, _ = rig()
    vault = Vault(SecretStr(Vault.generate_key()))
    await vault.put(store, owner="u1", repository="acme/web", name="NPM_TOKEN", value="npm-fake-value")
    worker._vault = vault  # pyright: ignore[reportPrivateUsage]
    await store.create_task(github_spec("t-vault"), owner="u1", title="t")
    await worker.drain()
    assert factory.made[0].calls[0]["check_env"] == {"NPM_TOKEN": "npm-fake-value"}


async def test_checks_that_run_without_the_workspace_secrets_say_so() -> None:
    """The check then fails with a message of its own ("401 from the registry"), which says nothing about why."""
    from pydantic import SecretStr

    from codefactory.store.vault import Vault

    worker, store, factory, _, _ = rig()
    vault = Vault(SecretStr(Vault.generate_key()))
    for n in range(7):
        await vault.put(store, owner="u1", repository="acme/web", name=f"TOKEN_{n}", value="npm-fake-value")
    await store.create_task(github_spec("t-no-key"), owner="u1", title="t")
    await worker.drain()
    worker._vault = Vault(SecretStr(Vault.generate_key()))  # pyright: ignore[reportPrivateUsage] - not the one used
    await store.create_task(github_spec("t-other-key"), owner="u1", title="t")
    await worker.drain()
    await store.create_task(github_spec("t-other-user"), owner="u2", title="t")
    await worker.drain()

    async def told(task_id: str) -> list[str]:
        return [e.summary for e in await store.list_events(task_id) if e.data.get("stage") == "secrets_withheld"]

    (no_key,) = await told("t-no-key")
    assert "TOKEN_0" in no_key and "and 2 more" in no_key and "CF_VAULT_KEY" in no_key
    (other_key,) = await told("t-other-key")
    assert "could not be read" in other_key
    assert await told("t-other-user") == [], "nothing is said about secrets that are not the user's"
    assert [r.calls[0]["check_env"] for r in factory.made] == [{}, {}, {}]
    seqs = [e.seq for e in await store.list_events("t-no-key")]
    assert seqs == sorted(set(seqs)), "the run's events come after it"


@pytest.mark.parametrize(("mode", "given"), [("none", {}), ("pull_request", {"NPM_TOKEN": "npm-fake-value"})])
async def test_only_a_private_task_that_pushes_nothing_runs_without_secrets(mode: str, given: dict[str, str]) -> None:
    from pydantic import SecretStr

    from codefactory.store.vault import Vault

    worker, store, factory, _, _ = rig()
    vault = Vault(SecretStr(Vault.generate_key()))
    await vault.put(store, owner="u1", repository="acme/web", name="NPM_TOKEN", value="npm-fake-value")
    worker._vault = vault  # pyright: ignore[reportPrivateUsage]
    spec = github_spec("t-private")
    delivery = spec.delivery.model_copy(update={"public_note": "Security hardening", "mode": mode})
    spec = spec.model_copy(update={"delivery": delivery})
    await store.create_task(spec, owner="u1", title="t")
    await worker.drain()
    assert factory.made[0].calls[0]["check_env"] == given


@pytest.mark.parametrize("lease_s", [0.06])
async def test_lost_lease_leaves_the_task_alone(lease_s: float) -> None:
    factory = RunnerFactory(block=True)
    worker, store, _, _, clock = rig(factory=factory, lease_s=lease_s)
    await store.create_task(github_spec("t-lease"), owner="u1", title="t")
    job = await store.claim_job(worker_id="w1", lease_s=lease_s, per_user_running=1)
    assert job is not None
    clock.advance(3600)  # the lease runs out before the first renewal, and the reaper gives the job to somebody else
    assert await store.requeue_job(job.id)
    await asyncio.wait_for(worker.handle(job), 5)
    record = await store.get_task("t-lease")
    assert record is not None and record.status is TaskStatus.running_agent, "not touched after the lease was lost"


async def test_a_cancel_between_delivery_retries_wins_and_nothing_is_pushed() -> None:
    deliverer = FakeDeliverer(fail_with=[unavailable()])
    worker, store, _, _, clock = rig(deliverer=deliverer)
    await store.create_task(github_spec("t-stop", approval=False), owner="u1", title="t")
    await worker.drain()  # run + a deliver attempt released for a retry
    await store.request_cancel("t-stop")  # pushing: only the flag is set
    clock.advance(10)
    await worker.drain()
    record = await store.get_task("t-stop")
    assert record is not None and record.status is TaskStatus.cancelled
    assert deliverer.delivered == [] and deliverer.discarded == ["t-stop"]


async def test_bundles_are_dropped_after_delivery() -> None:
    worker, store, _, deliverer, _ = rig()
    await store.create_task(github_spec("t-drop", approval=False), owner="u1", title="t")
    await worker.drain()
    assert deliverer.delivered == ["t-drop"] and deliverer.discarded == ["t-drop"]


async def test_finishing_lets_running_tasks_end_and_starts_no_new_one() -> None:
    """A restart (first SIGTERM) must never put a running task back in the queue: on 2026-12-25 a restart sent
    DemoCrm Phase 3 back to the queue, and it started over."""
    gate = asyncio.Event()
    factory = RunnerFactory(gate=gate)
    worker, store, _, _, _ = rig(factory=factory)
    await store.create_task(github_spec("t-running"), owner="u1", title="t")
    stop, finish = asyncio.Event(), asyncio.Event()
    loop = asyncio.create_task(worker.run_forever(stop, finish))
    await started(factory)
    await store.create_task(github_spec("t-queued"), owner="u2", title="t")
    finish.set()
    await asyncio.sleep(0.1)
    assert not loop.done()  # still waiting for the running task
    gate.set()
    await asyncio.wait_for(loop, 5)
    running = await store.get_task("t-running")
    assert running is not None and running.status is TaskStatus.awaiting_approval  # ended as it would, not requeued
    assert "queued" not in await statuses(store, "t-running")
    queued = await store.get_task("t-queued")
    assert queued is not None and queued.status is TaskStatus.queued  # left for the next worker
    assert len(factory.made) == 1


async def test_stop_still_wins_while_finishing() -> None:
    gate = asyncio.Event()
    factory = RunnerFactory(gate=gate, block=True)
    worker, store, _, _, _ = rig(factory=factory)
    await store.create_task(github_spec("t-run"), owner="u1", title="t")
    stop, finish = asyncio.Event(), asyncio.Event()
    loop = asyncio.create_task(worker.run_forever(stop, finish))
    await started(factory)
    finish.set()
    await asyncio.sleep(0.05)
    gate.set()  # the run now waits for its cancel event (block=True), as a long agent run would
    stop.set()  # the second signal
    await asyncio.wait_for(loop, 5)
    record = await store.get_task("t-run")
    assert record is not None and record.status is TaskStatus.queued  # handed back, as before

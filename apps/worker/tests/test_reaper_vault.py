from __future__ import annotations

import os
import time
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from codefactory.contracts import LiveApp, LiveState, SandboxSpec, TaskStatus
from codefactory.contracts.machines import sandbox_owner
from codefactory.core import ConfigError
from codefactory.core.testing import FakeClock
from codefactory.sandbox.testing import FakeSandboxProvider
from codefactory.store import MemoryTaskStore
from codefactory.store.vault import Vault
from codefactory.worker.reaper import Reaper

from .fakes import NOW, FakeDeliverer, delivery_for, github_spec, run_result


def reaper(store: MemoryTaskStore, clock: FakeClock, sandboxes: FakeSandboxProvider | None = None) -> Reaper:
    return Reaper(
        store=store,
        sandboxes=sandboxes,
        deliverer=FakeDeliverer(),
        approval_ttl=timedelta(hours=72),
        max_run_attempts=2,
        clock=clock,
    )


async def test_expired_sandboxes_are_destroyed_and_live_ones_kept() -> None:
    clock = FakeClock(NOW)
    sandboxes = FakeSandboxProvider(clock=clock)
    old = await sandboxes.create(SandboxSpec(image="i", ttl_seconds=60), owner="w1", task_id="a")
    clock.advance(120)
    new = await sandboxes.create(SandboxSpec(image="i", ttl_seconds=3600), owner="w1", task_id="b")
    report = await reaper(MemoryTaskStore(clock=clock), clock, sandboxes).sweep()
    assert report.sandboxes_destroyed == [old.id]
    assert new.id not in sandboxes.destroyed


async def test_a_failing_step_does_not_skip_the_rest_of_the_sweep() -> None:
    """Docker answered one listing with 404 (a container removed mid-list): the whole sweep failed, so orphaned jobs
    were not retried that round. Each step now runs on its own."""
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    await store.create_task(github_spec("t-dead"), owner="u1", title="t")
    sandboxes = FakeSandboxProvider(clock=clock)

    async def broken_list(*, owner: str | None = None) -> list[object]:
        raise RuntimeError("404 Client Error: Not Found")

    sandboxes.list = broken_list  # type: ignore[method-assign]
    job = await store.claim_job(worker_id="gone", lease_s=30, per_user_running=1)
    assert job is not None
    await store.update_task("t-dead", status=TaskStatus.running_agent)
    clock.advance(60)
    report = await reaper(store, clock, sandboxes).sweep()
    assert report.jobs_requeued == ["t-dead"]


async def test_a_dead_workers_sandbox_goes_before_its_task_is_tried_again() -> None:
    """evals/deployments K13: it held its memory until its time was over, and the next attempt may not fit beside it."""
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    sandboxes = FakeSandboxProvider(clock=clock)
    await store.create_task(github_spec("t-dead"), owner="u1", title="t")
    await store.claim_job(worker_id="gone", lease_s=30, per_user_running=1)
    await store.update_task("t-dead", status=TaskStatus.running_agent)
    left = await sandboxes.create(SandboxSpec(image="i"), owner="gone", task_id="t-dead")
    other = await sandboxes.create(SandboxSpec(image="i"), owner="w2", task_id="t-other")
    clock.advance(20)
    assert (await reaper(store, clock, sandboxes).sweep()).sandboxes_destroyed == [], "its worker may still live"
    clock.advance(40)
    report = await reaper(store, clock, sandboxes).sweep()
    assert report.jobs_requeued == ["t-dead"]
    assert sandboxes.destroyed == [left.id]
    assert other.id in sandboxes.sandboxes


async def test_a_sandbox_goes_when_its_task_is_over_but_not_one_that_is_used_or_unknown() -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    sandboxes = FakeSandboxProvider(clock=clock)
    boxes: dict[str, str] = {}
    for task in ("t-over", "t-runs", "t-live", "cf-run-by-hand"):
        boxes[task] = (await sandboxes.create(SandboxSpec(image="i"), owner="w1", task_id=task)).id
        if task != "cf-run-by-hand":
            await store.create_task(github_spec(task), owner="u1", title="t")
    await store.update_task("t-over", status=TaskStatus.failed)
    await store.update_task("t-runs", status=TaskStatus.running_agent)
    await store.update_task("t-live", status=TaskStatus.succeeded)
    await store.set_live(
        "t-live",
        LiveState(
            token="t" * 24,
            app=LiveApp(sandbox_id=boxes["t-live"], port=3000, title="App", upstream_url="http://127.0.0.1:5"),
            started_at=NOW,
            expires_at=NOW + timedelta(hours=1),
            ends_at=NOW + timedelta(hours=3),
        ),
    )
    clock.advance(60)
    await reaper(store, clock, sandboxes).sweep()
    assert sandboxes.destroyed == [], "the run is being wound up"
    clock.advance(120)
    await reaper(store, clock, sandboxes).sweep()
    assert sandboxes.destroyed == [boxes["t-over"]]


async def test_a_worker_leaves_the_sandboxes_of_a_machine_on_the_same_computer_alone() -> None:
    """``codefactory up`` beside a worker: the app it keeps for its user after the task was removed two minutes later,
    and one kept past its sandbox's expiry would have been as well."""
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    sandboxes = FakeSandboxProvider(clock=clock)
    await store.create_task(github_spec("t-app"), owner="u1", title="t")
    await store.update_task("t-app", status=TaskStatus.succeeded)
    kept = await sandboxes.create(SandboxSpec(image="i", ttl_seconds=3600), owner=sandbox_owner("m-1"), task_id="t-app")
    for hours in (0.1, 1, 11):
        clock.advance(hours * 3600)
        await reaper(store, clock, sandboxes).sweep()
    assert sandboxes.destroyed == []
    clock.advance(2 * 3600)  # nobody looks after it any more
    assert (await reaper(store, clock, sandboxes).sweep()).sandboxes_destroyed == [kept.id]


async def test_a_dead_workers_job_is_retried_then_failed() -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    await store.create_task(github_spec("t-dead"), owner="u1", title="t")
    the_reaper = reaper(store, clock)

    for attempt in (1, 2):
        job = await store.claim_job(worker_id="gone", lease_s=30, per_user_running=1)
        assert job is not None and job.attempts == attempt
        await store.update_task("t-dead", status=TaskStatus.running_agent)
        clock.advance(60)
        report = await the_reaper.sweep()
        if attempt == 1:
            assert report.jobs_requeued == ["t-dead"]
            record = await store.get_task("t-dead")
            assert record is not None and record.status is TaskStatus.queued
            clock.advance(25)
        else:
            assert report.tasks_failed == ["t-dead"]
    record = await store.get_task("t-dead")
    assert record is not None and record.status is TaskStatus.failed
    assert record.error is not None and record.error.code == "worker_lost"


async def test_unapproved_changes_expire_and_their_bundle_is_dropped() -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    await store.create_task(github_spec("t-stale"), owner="u1", title="t")
    delivery = delivery_for("t-stale")
    await store.update_task(
        "t-stale",
        status=TaskStatus.awaiting_approval,
        result=run_result("t-stale", TaskStatus.succeeded, delivery=delivery),
        delivery=delivery,
    )
    job = await store.claim_job(worker_id="w", lease_s=30, per_user_running=1)
    if job is not None:
        await store.complete_job(job.id, worker_id="w")
    the_reaper = reaper(store, clock)
    assert (await the_reaper.sweep()).approvals_expired == []
    clock.advance(73 * 3600)
    report = await the_reaper.sweep()
    assert report.approvals_expired == ["t-stale"]
    record = await store.get_task("t-stale")
    assert record is not None and record.status is TaskStatus.cancelled


def test_vault_round_trip_and_wrong_key() -> None:
    vault = Vault(SecretStr(Vault.generate_key()))
    token = vault.encrypt("value-1")
    assert b"value-1" not in token
    assert vault.decrypt(token) == "value-1"
    other = Vault(SecretStr(Vault.generate_key()))
    with pytest.raises(ConfigError, match="decrypted"):
        other.decrypt(token)
    with pytest.raises(ConfigError):
        Vault(SecretStr("not-a-key"))


@pytest.mark.parametrize("name", ["lower", "PATH", "CF_VIZHI_API_KEY", "SESSION_API_KEY", "1ABC", "A-B", "OH_X"])
async def test_vault_refuses_unsafe_names(name: str) -> None:
    vault = Vault(SecretStr(Vault.generate_key()))
    with pytest.raises(ConfigError):
        await vault.put(MemoryTaskStore(), owner="u", repository="a/b", name=name, value="v")


async def test_vault_stores_only_ciphertext() -> None:
    store = MemoryTaskStore()
    vault = Vault(SecretStr(Vault.generate_key()))
    await vault.put(store, owner="u", repository="a/b", name="DB_URL", value="postgres://fake")
    raw = await store.get_secrets(owner="u", repository="a/b")
    assert b"postgres://fake" not in raw["DB_URL"]
    assert await vault.env_for(store, owner="u", repository="a/b") == {"DB_URL": "postgres://fake"}


async def test_bundles_of_finished_tasks_are_deleted(tmp_path: Path) -> None:
    clock = FakeClock(NOW)
    store = MemoryTaskStore(clock=clock)
    for task_id in ("t-live", "t-done"):
        await store.create_task(github_spec(task_id), owner="u1", title="t")
        (tmp_path / task_id).mkdir()
        (tmp_path / task_id / "delivery.bundle").write_bytes(b"bundle")
    await store.update_task("t-live", status=TaskStatus.awaiting_approval)
    await store.request_cancel("t-done")  # queued: cancelled at once, its bundle is now useless
    swept = Reaper(
        store=store,
        sandboxes=None,
        deliverer=None,
        approval_ttl=timedelta(hours=72),
        clock=clock,
        artifacts_root=tmp_path,
    )
    report = await swept.sweep()
    assert report.bundles_deleted == ["t-done"]
    assert (tmp_path / "t-live" / "delivery.bundle").exists()
    assert not (tmp_path / "t-done" / "delivery.bundle").exists()


async def test_a_bundle_whose_task_is_unknown_is_kept_as_long_as_an_approval_may_take(tmp_path: Path) -> None:
    """A worker on the wrong database, or on one restored from a backup, knows none of the changes that wait."""
    store = MemoryTaskStore()
    bundle = tmp_path / "t-unknown" / "delivery.bundle"
    bundle.parent.mkdir()
    bundle.write_bytes(b"bundle")

    def reaper() -> Reaper:
        ttl = timedelta(hours=72)
        return Reaper(store=store, sandboxes=None, deliverer=None, approval_ttl=ttl, artifacts_root=tmp_path)

    assert (await reaper().sweep()).bundles_deleted == []
    assert bundle.exists()

    old = time.time() - timedelta(hours=73).total_seconds()
    os.utime(bundle, (old, old))
    assert (await reaper().sweep()).bundles_deleted == ["t-unknown"]
    assert not bundle.exists()

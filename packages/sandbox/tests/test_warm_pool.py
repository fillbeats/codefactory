"""WarmPoolProvider over FakeSandboxProvider: hand-over, refill, matching, labels, expiry, failures, shutdown."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from codefactory.contracts import NetworkPolicy, SandboxSpec
from codefactory.core import SandboxError, Settings
from codefactory.core.testing import FakeClock
from codefactory.sandbox import LABEL_OWNER, LABEL_TASK_ID, SandboxProvider
from codefactory.sandbox.docker_provider import DockerSandboxProvider
from codefactory.sandbox.factory import sandbox_provider_from_settings
from codefactory.sandbox.kubernetes import KubernetesSandboxProvider
from codefactory.sandbox.testing import FakeSandboxProvider
from codefactory.sandbox.warm_pool import POOL_OWNER, SupportsRelabel, WarmPoolProvider, spec_matches

START = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
IMAGE = "codefactory-sandbox:local"
POOL_SPEC = SandboxSpec(image=IMAGE, ttl_seconds=4 * 3600)


@dataclass
class RelabelingFake(FakeSandboxProvider):
    relabels: list[tuple[str, str, str, datetime, dict[str, str]]] = field(default_factory=list, init=False)

    async def relabel(
        self, sandbox_id: str, *, owner: str, task_id: str, expires_at: datetime, labels: Mapping[str, str]
    ) -> None:
        self.relabels.append((sandbox_id, owner, task_id, expires_at, dict(labels)))


def task_spec(**changes: object) -> SandboxSpec:
    return SandboxSpec.model_validate({"image": IMAGE, "ttl_seconds": 3600, **changes})


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0)


def make_pool(inner: FakeSandboxProvider, size: int = 2, **kwargs: object) -> WarmPoolProvider:
    return WarmPoolProvider(
        inner,
        size,
        spec=POOL_SPEC,
        clock=inner.clock,
        sleep=no_sleep,
        idle_check_s=0.01,
        **kwargs,  # type: ignore[arg-type]
    )


def test_pool_satisfies_the_protocol() -> None:
    pool: SandboxProvider = WarmPoolProvider(FakeSandboxProvider(), 1)
    assert pool.name == "fake"
    assert isinstance(RelabelingFake(), SupportsRelabel)
    assert not isinstance(FakeSandboxProvider(), SupportsRelabel)


def test_spec_matching() -> None:
    assert spec_matches(POOL_SPEC, task_spec(labels={"codefactory.profile": "x"}, ttl_seconds=999))
    assert not spec_matches(POOL_SPEC, task_spec(image="other:1"))
    assert not spec_matches(POOL_SPEC, task_spec(cpus=4))
    assert not spec_matches(POOL_SPEC, task_spec(memory_mb=8192))
    assert not spec_matches(POOL_SPEC, task_spec(env={"A": "1"}))
    assert not spec_matches(POOL_SPEC, task_spec(network={"mode": "allowlist"}))
    # A pooled sandbox has no user's package cache: it never serves a task that has one.
    assert not spec_matches(POOL_SPEC, task_spec(cache_volume="cf-cache-0123456789abcdef"))


async def test_hands_over_a_ready_sandbox_and_refills() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START))
    async with make_pool(inner) as pool:
        await pool.wait_filled(timeout_s=2)
        pooled = pool.ready_ids
        assert len(pooled) == 2
        assert all(inner.sandboxes[sandbox_id].owner == POOL_OWNER for sandbox_id in pooled)

        handle = await pool.create(task_spec(), owner="alice", task_id="task-1")
        assert handle.id == pooled[0]
        await pool.wait_ready(handle)
        await pool.wait_filled(timeout_s=2)
        assert len(inner.created) == 3
        assert handle.id not in pool.ready_ids


async def test_non_matching_specs_go_to_the_inner_provider() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START))
    async with make_pool(inner, size=1) as pool:
        await pool.wait_filled(timeout_s=2)
        pooled = pool.ready_ids
        handle = await pool.create(task_spec(image="other:1"), owner="alice", task_id="task-1")
        assert handle.id not in pooled
        assert pool.ready_ids == pooled
        assert inner.sandboxes[handle.id].owner == "alice"


async def test_claims_are_tracked_in_memory_when_labels_cannot_change() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START))
    async with make_pool(inner, size=1) as pool:
        await pool.wait_filled(timeout_s=2)
        handle = await pool.create(task_spec(labels={"codefactory.profile": "default"}), owner="alice", task_id="t-1")
        await pool.wait_filled(timeout_s=2)

        (mine,) = await pool.list(owner="alice")
        assert mine.id == handle.id
        assert mine.task_id == "t-1"
        assert mine.labels[LABEL_OWNER] == "alice"
        assert mine.labels[LABEL_TASK_ID] == "t-1"
        assert mine.labels["codefactory.profile"] == "default"
        pool_owned = await pool.list(owner=POOL_OWNER)
        assert [info.id for info in pool_owned] == pool.ready_ids

        await pool.destroy(handle.id)
        assert await pool.list(owner="alice") == []
        assert handle.id in inner.destroyed


async def test_relabeling_providers_get_relabeled() -> None:
    inner = RelabelingFake(clock=FakeClock(START))
    async with make_pool(inner, size=1) as pool:
        await pool.wait_filled(timeout_s=2)
        handle = await pool.create(task_spec(labels={"k": "v"}, ttl_seconds=1800), owner="alice", task_id="t-1")
        expected_expiry = START + timedelta(seconds=1800)
        assert inner.relabels == [(handle.id, "alice", "t-1", expected_expiry, {"k": "v"})]
        assert handle.expires_at == expected_expiry


async def test_close_destroys_only_unclaimed_sandboxes() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START))
    pool = make_pool(inner, size=2)
    await pool.start()
    await pool.wait_filled(timeout_s=2)
    handle = await pool.create(task_spec(), owner="alice", task_id="t-1")
    await pool.wait_filled(timeout_s=2)
    await pool.close()
    assert inner.active == [handle.id]
    assert pool.ready_ids == []


async def test_dead_pooled_sandbox_is_skipped() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START))
    async with make_pool(inner, size=2) as pool:
        await pool.wait_filled(timeout_s=2)
        first, second = pool.ready_ids
        del inner.sandboxes[first]  # died while waiting in the pool
        handle = await pool.create(task_spec(), owner="alice", task_id="t-1")
        assert handle.id == second


async def test_pooled_sandbox_with_too_little_lifetime_left_is_not_handed_over() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START))
    async with make_pool(inner, size=1) as pool:
        await pool.wait_filled(timeout_s=2)
        pooled = pool.ready_ids[0]
        handle = await pool.create(task_spec(ttl_seconds=5 * 3600), owner="alice", task_id="t-1")
        assert handle.id != pooled
        await asyncio.sleep(0.05)
        assert pooled not in inner.active


async def test_expiring_pooled_sandboxes_are_replaced() -> None:
    clock = FakeClock(START)
    inner = FakeSandboxProvider(clock=clock)
    async with make_pool(inner, size=1, min_remaining_s=3600) as pool:
        await pool.wait_filled(timeout_s=2)
        old = pool.ready_ids[0]
        clock.advance(3.5 * 3600)  # 30 minutes left: below min_remaining
        async with asyncio.timeout(2):
            # Polls state the pool changes in the background.
            while old in inner.active or pool.ready_ids in ([], [old]):  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert old not in inner.active
        assert len(pool.ready_ids) == 1


async def test_fill_failures_are_retried_and_create_still_works() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START), fail_create=SandboxError("docker_unavailable", "down"))
    async with make_pool(inner, size=1) as pool:
        await asyncio.sleep(0.05)
        assert pool.ready_ids == []
        with pytest.raises(SandboxError):
            await pool.create(task_spec(), owner="alice", task_id="t-1")
        inner.fail_create = None
        await pool.wait_filled(timeout_s=2)
        assert len(pool.ready_ids) == 1


async def test_size_zero_is_a_pass_through() -> None:
    inner = FakeSandboxProvider(clock=FakeClock(START))
    async with make_pool(inner, size=0) as pool:
        handle = await pool.create(task_spec(), owner="alice", task_id="t-1")
        assert inner.created == [handle.id]
        assert await pool.logs(handle.id)
        assert [info.id for info in await pool.list(owner="alice")] == [handle.id]
    with pytest.raises(ValueError, match="size"):
        WarmPoolProvider(inner, -1)


def test_provider_from_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # no stray .env
    for name in ("CF_SANDBOX_PROVIDER", "CF_WARM_POOL_SIZE", "CF_SANDBOX_NETWORK", "CF_SANDBOX_IMAGE"):
        monkeypatch.delenv(name, raising=False)
    assert isinstance(sandbox_provider_from_settings(Settings()), DockerSandboxProvider)

    settings = Settings(sandbox_provider="kubernetes", warm_pool_size=3, sandbox_network="allowlist")
    assert isinstance(sandbox_provider_from_settings(settings), KubernetesSandboxProvider), "nothing to keep ready"
    network = NetworkPolicy(mode="allowlist", allow=["pypi.org"])
    pool = SandboxSpec(image="codefactory-sandbox:local", network=network)
    provider = sandbox_provider_from_settings(settings, pool=pool)
    assert isinstance(provider, WarmPoolProvider)
    assert provider.name == "kubernetes"
    assert provider.size == 3
    assert provider.spec.network.mode == "allowlist"
    assert provider.spec.image == "codefactory-sandbox:local"

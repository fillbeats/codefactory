"""FakeSandboxProvider behaves like a provider, so other packages' tests can rely on it."""

from __future__ import annotations

import pytest

from codefactory.contracts import SandboxSpec
from codefactory.core import SandboxError
from codefactory.sandbox import SandboxProvider
from codefactory.sandbox.testing import FakeSandboxProvider


async def test_lifecycle_and_records() -> None:
    fake = FakeSandboxProvider()
    provider: SandboxProvider = fake
    handle = await provider.create(SandboxSpec(image="img"), owner="alice", task_id="t-1")
    await provider.wait_ready(handle)
    assert fake.active == [handle.id]
    assert [i.task_id for i in await provider.list(owner="alice")] == ["t-1"]
    assert await provider.list(owner="bob") == []
    assert "fake" in await provider.logs(handle.id)
    await provider.destroy(handle.id)
    await provider.destroy(handle.id)
    assert fake.active == []
    assert fake.destroyed == [handle.id, handle.id]
    with pytest.raises(SandboxError):
        await provider.logs(handle.id)


async def test_failing_ready_destroys_first() -> None:
    fake = FakeSandboxProvider(fail_ready=SandboxError("sandbox_not_ready", "nope"))
    handle = await fake.create(SandboxSpec(image="img"), owner="a", task_id="t")
    with pytest.raises(SandboxError):
        await fake.wait_ready(handle)
    assert fake.active == []


async def test_failing_create() -> None:
    fake = FakeSandboxProvider(fail_create=SandboxError("docker_unavailable", "no docker"))
    with pytest.raises(SandboxError):
        await fake.create(SandboxSpec(image="img"), owner="a", task_id="t")
    assert fake.created == []

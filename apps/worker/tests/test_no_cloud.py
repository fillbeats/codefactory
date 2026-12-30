"""A worker whose tasks all run on users' own computers (D-85): it pushes what they approve and needs no Docker."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr

from codefactory.contracts import TaskStatus
from codefactory.core import Settings
from codefactory.store import MemoryTaskStore
from codefactory.worker import composition

from .fakes import FakeDeliverer, RunnerFactory, github_spec
from .test_worker import rig


async def test_it_takes_pushes_only_and_asks_docker_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def not_here(*_: object, **__: object) -> None:
        asked.append("something")
        raise AssertionError("Docker or the worker's model proxy was asked for something")

    monkeypatch.setattr("docker.DockerClient", not_here)
    monkeypatch.setattr("docker.from_env", not_here)
    monkeypatch.setattr("codefactory.modelproxy.ModelProxy.from_settings", not_here)
    deliverer = FakeDeliverer()

    def fake_deliverer(**_: object) -> FakeDeliverer:
        return deliverer

    monkeypatch.setattr(composition, "GitHubDeliverer", fake_deliverer)
    # A task that finished on a machine and waits for the user, and one that no machine is meant for.
    ran, store, *_ = rig(factory=RunnerFactory(), deliverer=deliverer)
    await store.create_task(github_spec("t-done"), owner="u1", title="Add dark mode")
    assert await ran.drain() == 1
    await store.create_task(github_spec("t-cloud"), owner="u1", title="Nobody's")
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        cloud_tasks=False,
        model_proxy=True,
        warm_pool_size=2,
        package_cache=False,
        artifacts_dir=tmp_path,
        superfill_url="https://superfill.example",
        internal_service_token=SecretStr("x" * 32),
        machine_public_url="https://machines.example",
    )
    assert isinstance(store, MemoryTaskStore)
    async with composition.build_worker(settings, store=store) as runtime:
        assert await runtime.worker.drain() == 0
        await store.approve("t-done")
        assert await runtime.worker.drain() == 1
        await runtime.reaper.sweep()
    done, waits = await store.get_task("t-done"), await store.get_task("t-cloud")
    assert done is not None and done.status is TaskStatus.succeeded
    assert waits is not None and waits.status is TaskStatus.queued
    assert asked == []

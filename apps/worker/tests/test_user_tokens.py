"""Tasks run with the Vizhi token their user saved (D-101): by the cloud worker, and on the user's own machine."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from codefactory.contracts import ModelRef, TaskStatus
from codefactory.contracts.machines import Finished, RunJob
from codefactory.core import ConfigError, Settings, new_id
from codefactory.machine.connection import CallFailed, GatewayConnection
from codefactory.store import MemoryTaskStore
from codefactory.store.user_tokens import VIZHI_TOKEN, UserTokens, new_keys, sealer_from_settings
from codefactory.worker.composition import own_key_lookup

from .fakes import github_spec, run_result
from .gateway_env import open_env, runner

TOKEN = "vz_live_not-a-real-token-0001-ab12"  # noqa: S105 - made up
SMART = ModelRef(model="vizhi/auto")


def server(**more: Any) -> Settings:
    private, public = new_keys()
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        user_tokens_key=SecretStr(private),
        user_tokens_public_key=public,
        **{"model_proxy": True, **more},
    )


async def save(store: MemoryTaskStore, settings: Settings, owner: str) -> None:
    sealer = sealer_from_settings(settings)
    assert sealer is not None
    await sealer.put(store, owner=owner, name=VIZHI_TOKEN, value=TOKEN)


async def test_the_worker_finds_the_key_of_the_tasks_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_VIZHI_API_KEY", "the-servers-key")
    settings, store = server(), MemoryTaskStore()
    await save(store, settings, "u1")
    own_key = own_key_lookup(settings, store)
    assert own_key is not None
    for owner, wanted in (("u1", TOKEN), ("u2", None)):
        record = await store.create_task(github_spec(new_id()), owner=owner, title="t")
        key = await own_key(record.id, SMART)
        assert (key.get_secret_value() if key else None) == wanted
    with pytest.raises(ConfigError):
        await own_key("gone", SMART)


def test_the_worker_does_not_start_where_saved_tokens_would_not_be_used() -> None:
    with pytest.raises(ConfigError) as refused:
        own_key_lookup(server(model_proxy=False), MemoryTaskStore())
    assert refused.value.code == "user_tokens_need_the_proxy"
    assert own_key_lookup(Settings(_env_file=None), MemoryTaskStore()) is None  # pyright: ignore[reportCallIssue]


def test_a_worker_that_runs_no_task_starts_with_only_the_public_key() -> None:
    """Coolify gives every container every variable: the laptops deployment's worker ended again and again."""
    public_only = server(cloud_tasks=False, model_proxy=False).model_copy(update={"user_tokens_key": None})
    assert public_only.user_tokens_public_key
    assert own_key_lookup(public_only, MemoryTaskStore()) is None


@pytest.mark.parametrize("readable", [True, False])
async def test_a_task_on_the_users_machine_uses_it_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    monkeypatch.setenv("CF_VIZHI_BASE_URL", "https://vizhi.example")
    monkeypatch.setenv("CF_VIZHI_API_KEY", "the-servers-key")
    settings, tokens_in = server(), MemoryTaskStore()
    await save(tokens_in, settings if readable else server(), "u1")
    assert settings.user_tokens_key is not None
    async with open_env(tmp_path, user_tokens=UserTokens(tokens_in, settings.user_tokens_key)) as env:
        profile = tmp_path / "profiles" / "default.yaml"
        profile.write_text(
            profile.read_text()
            .replace("CF_TEST_MODEL_URL", "CF_VIZHI_BASE_URL")
            .replace("CF_TEST_MODEL_KEY", "CF_VIZHI_API_KEY")
        )
        config, key, machine = await env.machine()
        task_id = await env.task(runs_on=machine.id)
        seen: dict[str, Any] = {}
        done = asyncio.Event()
        holder: dict[str, GatewayConnection] = {}

        async def on_run(job: RunJob) -> None:
            seen["job"] = job.model_dump_json()
            try:
                seen["grant"] = await holder["c"].call("model_grant", {"task_id": job.task_id})
                state = env.grants.get(task_id)
                assert state is not None
                seen["upstream"] = (state.upstream.base_url, state.upstream.api_key.get_secret_value())
            except CallFailed as error:
                seen["refused"] = error.code
            result = run_result(job.task_id, TaskStatus.failed)
            await holder["c"].send(Finished(task_id=job.task_id, run_id=job.run_id, result=result))
            done.set()

        holder["c"] = runner(config, key, on_run)
        async with holder["c"]:
            await asyncio.wait_for(done.wait(), timeout=20)
        if readable:
            assert seen["upstream"] == ("https://vizhi.example", TOKEN)
            assert TOKEN not in str(seen["grant"]) + seen["job"]  # the machine gets a token for this task only
        else:
            assert seen["refused"] == "vizhi_token_unreadable" and "grant" not in seen
            assert env.grants.get(task_id) is None

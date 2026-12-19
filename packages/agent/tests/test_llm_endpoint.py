"""The model-proxy endpoint override in ``build_llm`` (step 5, D-16)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from pydantic import SecretStr

from codefactory.agent.llm import build_agent, build_llm
from codefactory.contracts import AgentProfile, ModelRef

PROFILE = AgentProfile(name="default", model=ModelRef(model="qwen-coder", input_cost_per_mtok=1.0))


@dataclass(frozen=True)
class Endpoint:
    base_url: str
    api_key: SecretStr


def test_endpoint_replaces_url_and_key() -> None:
    endpoint = Endpoint("http://host.docker.internal:8790/v1", SecretStr("sk-cf-per-task-token-0123456789"))
    llm = build_llm(
        PROFILE, task_id="t1", base_url="https://vizhi.example", api_key=SecretStr("real-key"), endpoint=endpoint
    )
    assert llm.base_url == "http://host.docker.internal:8790/v1"
    assert llm.api_key is not None
    secret = llm.api_key.get_secret_value() if isinstance(llm.api_key, SecretStr) else llm.api_key
    assert secret == endpoint.api_key.get_secret_value()
    assert "real-key" not in llm.model_dump_json()
    assert llm.model == "openai/qwen-coder"
    # the condenser copies the same endpoint
    agent = build_agent(PROFILE, llm)
    assert agent.condenser is not None


def test_endpoint_alone_is_enough() -> None:
    llm = build_llm(PROFILE, task_id="t1", endpoint=Endpoint("http://proxy:8790", SecretStr("k")))
    assert llm.base_url == "http://proxy:8790/v1"


def test_needs_a_url_and_key() -> None:
    with pytest.raises(ValueError, match="endpoint"):
        build_llm(PROFILE, task_id="t1")


async def test_engine_open_with_endpoint_never_reads_the_profile_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    from datetime import UTC, datetime

    from codefactory.agent.openhands_engine import OpenHandsEngine
    from codefactory.contracts import Limits, SandboxHandle
    from codefactory.core import AgentError, ConfigError

    monkeypatch.chdir(str(tmp_path))  # no .env
    monkeypatch.delenv("CF_VIZHI_BASE_URL", raising=False)
    monkeypatch.delenv("CF_VIZHI_API_KEY", raising=False)
    now = datetime.now(UTC)
    handle = SandboxHandle(
        id="x", provider="fake", url="http://127.0.0.1:9", session_key=SecretStr("s"), created_at=now, expires_at=now
    )
    engine = OpenHandsEngine()
    with pytest.raises(ConfigError):
        await engine.open(sandbox=handle, profile=PROFILE, limits=Limits(), task_id="t", workdir="/w")
    # with an endpoint, the missing profile key is not an error; the (absent) server is
    with pytest.raises(AgentError) as info:
        await engine.open(
            sandbox=handle,
            profile=PROFILE,
            limits=Limits(),
            task_id="t",
            workdir="/w",
            model_endpoint=Endpoint("http://proxy:8790/v1", SecretStr("sk-cf-x")),
        )
    assert info.value.code == "agent_server_unreachable"

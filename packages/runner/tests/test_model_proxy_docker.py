"""The runner with the model proxy, end to end: the real agent-server in a sandbox calls the scripted model only
through the in-process ``ModelProxy`` with a per-task token (step 5, D-16). Needs ``sandbox-image/build.sh``.

The scripted model and the proxy both run on the host. The sandbox reaches the proxy at ``host.docker.internal``;
the proxy reaches the scripted model on the host directly with the "real" key, which the sandbox never sees.
"""

from __future__ import annotations

import asyncio
import secrets
import shutil
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from pydantic import SecretStr

from codefactory.agent import mock_model as mock_llm
from codefactory.contracts import LocalRepoSource, ModelRef, TaskSpec, TaskStatus
from codefactory.core import Settings
from codefactory.modelproxy import Grant, GrantState, ModelProxy
from codefactory.repo import repo_source_for
from codefactory.runner import build_task_runner
from codefactory.sandbox import DockerSandboxProvider

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "evals" / "fixtures" / "python-cli"
PROFILE = """\
name: mockpriced
model:
  model: mock-coder
  base_url_env: CF_MOCK_MODEL_URL
  api_key_env: CF_MOCK_MODEL_KEY
  input_cost_per_mtok: 1.0
  output_cost_per_mtok: 2.0
tools: [terminal, file_editor, task_tracker]
condenser: false
limits:
  max_iterations: 20
  max_budget_usd: 1.0
  max_wall_seconds: 300
"""


def free_port(host: str) -> int:
    with socket.socket() as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


@dataclass
class Recorder:
    """The real ``ModelProxy`` as the runner's ``ModelAccess``, keeping each grant's final state for the asserts."""

    proxy: ModelProxy
    granted: list[Grant] = field(default_factory=lambda: [])
    final: list[GrantState] = field(default_factory=lambda: [])

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> Grant:
        found = await self.proxy.grant(task_id=task_id, owner=owner, model=model, budget_usd=budget_usd)
        self.granted.append(found)
        return found

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        state = self.proxy.grants.get(task_id)
        if state is not None:
            self.final.append(state)
        await self.proxy.revoke(task_id, api_key=api_key)


async def test_agent_calls_the_model_only_through_the_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "mockpriced.yaml").write_text(PROFILE)
    owner = f"test-{secrets.token_hex(4)}"
    upstream_key = f"real-upstream-key-{secrets.token_hex(8)}"
    bind_host = "0.0.0.0" if sys.platform == "linux" else "127.0.0.1"  # noqa: S104 - Linux host-gateway, as mock_model
    proxy_port = free_port(bind_host)
    server, model_port = mock_llm.start()
    mock_llm.REQUESTS.clear()
    provider = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    proxy_url = f"http://host.docker.internal:{proxy_port}"  # the only host port the sandbox's firewall opens (D-45)
    proxy = ModelProxy(public_base_url=proxy_url, host=bind_host, port=proxy_port)
    access = Recorder(proxy)
    try:
        # the proxy (on the host) reaches the scripted model directly; the sandbox would need host.docker.internal
        monkeypatch.setenv("CF_MOCK_MODEL_URL", f"http://127.0.0.1:{model_port}")
        monkeypatch.setenv("CF_MOCK_MODEL_KEY", upstream_key)
        settings = Settings(
            artifacts_dir=tmp_path / "runs", profiles_dir=profiles, model_proxy=True, model_proxy_url=proxy_url
        )
        runner = build_task_runner(
            settings, console=False, sandboxes=provider, repo_sources=repo_source_for, owner=owner, model_access=access
        )
        spec = TaskSpec(
            id="basic",  # the scripted model picks its script from task-<id> in X-Vizhi-Tags
            prompt="Add a HELLO.md file with a greeting.",
            repo=LocalRepoSource(path=str(repo)),
            profile="mockpriced",
            checks=["test -f HELLO.md"],
        )
        result = await asyncio.wait_for(runner.run(spec), 300)
    finally:
        server.shutdown()
        await proxy.close()
        await provider.close()

    assert result.status is TaskStatus.succeeded, (result.error, result.checks)
    assert await provider.list(owner=owner) == []

    # one grant, revoked at the end; its spend is the usage the scripted model reported × the profile's prices
    assert len(access.granted) == 1 and len(access.final) == 1
    state = access.final[0]
    assert state.revoked and state.calls >= 3
    assert state.spent_usd == pytest.approx(state.calls * (1000 * 1.0 + 100 * 2.0) / 1e6)
    assert len(proxy.grants) == 0 and not proxy.server.running

    # every model call came through the proxy: only the proxy adds owner-<owner> to X-Vizhi-Tags
    assert mock_llm.REQUESTS
    for request in mock_llm.REQUESTS:
        headers = cast(dict[str, str], request["headers"])
        tags = headers.get("x-vizhi-tags", "").split(",")
        assert f"owner-{owner}" in tags and "task-basic" in tags

    # the sandbox's agent spec carried the per-task token, never the upstream key
    artifacts = tmp_path / "runs" / "basic"
    stored = "".join(p.read_text(errors="replace") for p in artifacts.rglob("*") if p.is_file())
    assert upstream_key not in stored
    assert access.granted[0].api_key.get_secret_value() not in stored

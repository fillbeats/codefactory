"""The runner end to end with the real engine and agent-server image and real git, scripted model (no Vizhi).

Uses a minimal test-only Docker provider until WS-2's DockerSandboxProvider lands (then M7 switches to it).
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from codefactory.agent import mock_model as mock_llm
from codefactory.agent.openhands_engine import OpenHandsEngine
from codefactory.contracts import LocalRepoSource, RepoSourceSpec, SandboxHandle, SandboxSpec, TaskSpec, TaskStatus
from codefactory.core import Settings
from codefactory.runner import JsonlSink, LocalArtifactStore, ProfileStore, TaskRunner

from .fakes import FakeRepoSource, RecordingSink

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[3]


def _image() -> str:
    values = dict(
        line.split("=", 1)
        for line in (ROOT / "sandbox-image" / "VERSION").read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )
    return f"ghcr.io/openhands/agent-server:{values['AGENT_SERVER_VERSION'].strip()}-python"


class TestDockerProvider:
    __test__ = False
    name = "docker-test"

    def __init__(self) -> None:
        import docker

        self.client = docker.from_env()
        self.alive: set[str] = set()

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        key = secrets.token_urlsafe(32)

        def run() -> SandboxHandle:
            c = self.client.containers.run(
                _image(),
                command=["--host", "0.0.0.0", "--port", "8000"],  # noqa: S104 - inside the container
                detach=True,
                environment={"SESSION_API_KEY": key, "OH_ENABLE_VSCODE": "false"},
                ports={"8000/tcp": ("127.0.0.1", 0)},
                mem_limit="4g",
                pids_limit=1024,
                security_opt=["no-new-privileges"],
                cap_drop=["ALL"],
                labels={"codefactory.managed": "true", "codefactory.owner": owner, "codefactory.task_id": task_id},
                extra_hosts={"host.docker.internal": "host-gateway"},
            )
            c.reload()
            port = c.attrs["NetworkSettings"]["Ports"]["8000/tcp"][0]["HostPort"]
            now = datetime.now(UTC)
            return SandboxHandle(
                id=str(c.id),
                provider=self.name,
                url=f"http://127.0.0.1:{port}",
                session_key=SecretStr(key),
                created_at=now,
                expires_at=now + timedelta(hours=1),
            )

        handle = await asyncio.to_thread(run)
        self.alive.add(handle.id)
        return handle

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        deadline = time.monotonic() + timeout_s
        async with httpx.AsyncClient() as client:
            while time.monotonic() < deadline:
                try:
                    if (await client.get(f"{handle.url}/ready", timeout=2)).status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)
        raise TimeoutError("agent-server not ready")

    async def destroy(self, sandbox_id: str) -> None:
        def rm() -> None:
            from docker.errors import NotFound

            with contextlib.suppress(NotFound):
                self.client.containers.get(sandbox_id).remove(force=True)

        await asyncio.to_thread(rm)
        self.alive.discard(sandbox_id)

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        return (await asyncio.to_thread(self.client.containers.get(sandbox_id).logs, tail=tail)).decode(
            errors="replace"
        )


async def test_runner_end_to_end_with_the_real_agent_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server, port = mock_llm.start()
    try:
        monkeypatch.setenv("CF_MOCK_MODEL_URL", f"http://host.docker.internal:{port}")
        monkeypatch.setenv("CF_MOCK_MODEL_KEY", "mock-key")
        provider = TestDockerProvider()
        sink = RecordingSink()
        artifacts = LocalArtifactStore(tmp_path / "runs")

        def repo(spec: RepoSourceSpec) -> FakeRepoSource:
            return FakeRepoSource({"README.md": "# Toy repo\n", "src/app.js": "console.log('hi')\n"})

        runner = TaskRunner(
            sandboxes=provider,
            engine=OpenHandsEngine(),
            repo_sources=repo,
            profiles=ProfileStore(ROOT / "profiles"),
            sinks=[sink, JsonlSink(artifacts)],
            artifacts=artifacts,
            settings=Settings(),
        )
        task_id = "basic"  # the scripted model picks its script from the task id in X-Vizhi-Tags
        spec = TaskSpec(
            id=task_id,
            prompt="Add a HELLO.md file with a greeting.",
            repo=LocalRepoSource(path="/repos/toy"),
            profile="mock",
            checks=["test -f HELLO.md", "grep -q hello HELLO.md"],
        )
        result = await asyncio.wait_for(runner.run(spec), 300)
    finally:
        server.shutdown()

    assert result.status is TaskStatus.succeeded, (result.error, result.checks)
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]
    assert result.metrics.iterations == 3
    assert [c.passed for c in result.checks] == [True, True]
    assert provider.alive == set()
    d = tmp_path / "runs" / task_id
    assert "+hello from the agent" in (d / "diff.patch").read_text()
    assert (d / "raw-events.jsonl").stat().st_size > 0
    assert "SESSION_API_KEY" not in (d / "sandbox.log").read_text()

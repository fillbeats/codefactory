"""The runner end to end with WS-2's DockerSandboxProvider and LocalRepoSource, the real engine and sandbox image,
real git, and the scripted model (no Vizhi). Needs ``sandbox-image/build.sh`` to have been run (M7).

The scripted model runs on the host; the sandbox reaches it at ``host.docker.internal`` (mapped explicitly for Linux).
"""

from __future__ import annotations

import asyncio
import secrets
import shutil
from pathlib import Path

import pytest

from codefactory.agent import mock_model as mock_llm
from codefactory.contracts import LocalRepoSource, TaskSpec, TaskStatus
from codefactory.core import Settings
from codefactory.repo import repo_source_for
from codefactory.runner import build_task_runner
from codefactory.sandbox import DockerSandboxProvider

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "evals" / "fixtures" / "python-cli"


async def test_runner_end_to_end_with_the_real_agent_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)  # no .git: the repo source initialises one in the sandbox
    owner = f"test-{secrets.token_hex(4)}"
    provider = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    server, port = mock_llm.start()
    try:
        monkeypatch.setenv("CF_MOCK_MODEL_URL", f"http://host.docker.internal:{port}")
        monkeypatch.setenv("CF_MOCK_MODEL_KEY", "mock-key")
        settings = Settings(artifacts_dir=tmp_path / "runs", profiles_dir=ROOT / "profiles")
        runner = build_task_runner(
            settings, console=False, sandboxes=provider, repo_sources=repo_source_for, owner=owner
        )
        task_id = "basic"  # the scripted model picks its script from the task id in X-Vizhi-Tags
        spec = TaskSpec(
            id=task_id,
            prompt="Add a HELLO.md file with a greeting.",
            repo=LocalRepoSource(path=str(repo)),
            profile="mock",
            checks=["test -f HELLO.md", "grep -q hello HELLO.md", "test -f ledger/cli.py"],
        )
        result = await asyncio.wait_for(runner.run(spec), 300)
    finally:
        server.shutdown()

    assert result.status is TaskStatus.succeeded, (result.error, result.checks)
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]
    assert result.metrics.iterations == 3
    assert [c.passed for c in result.checks] == [True, True, True]
    assert await provider.list(owner=owner) == []
    d = tmp_path / "runs" / task_id
    assert "+hello from the agent" in (d / "diff.patch").read_text()
    assert (d / "raw-events.jsonl").stat().st_size > 0
    assert not (repo / "HELLO.md").exists()  # the agent worked on a copy inside the sandbox, never on the host

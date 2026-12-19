"""WS-2's real classes satisfy the runner's ports, and the agent's workspace satisfies WS-2's ``SandboxFiles``.

Checked by pyright (strict) at type-check time; the runtime asserts keep the test meaningful when run alone.
"""

from __future__ import annotations

from pathlib import Path

from codefactory.agent import AgentWorkspace
from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.repo import SandboxFiles, repo_source_for
from codefactory.runner.ports import RepoSourceFactory, SandboxProvider
from codefactory.sandbox import DockerSandboxProvider
from codefactory.sandbox import SandboxProvider as FullSandboxProvider
from codefactory.sandbox.testing import FakeSandboxProvider


def test_sandbox_providers_satisfy_the_runner_port() -> None:
    providers: list[SandboxProvider] = [DockerSandboxProvider(), FakeSandboxProvider()]
    full: list[FullSandboxProvider] = [DockerSandboxProvider(), FakeSandboxProvider()]
    assert all(isinstance(p.name, str) for p in providers) and len(full) == 2


def test_repo_source_for_is_the_runner_factory() -> None:
    factory: RepoSourceFactory = repo_source_for
    assert callable(factory)


def test_agent_workspace_is_sandbox_files(tmp_path: Path) -> None:
    def accepts(files: SandboxFiles) -> str:
        return files.workdir

    workspace: AgentWorkspace = LocalAgentWorkspace(tmp_path)
    assert accepts(workspace) == "/workspace/project"

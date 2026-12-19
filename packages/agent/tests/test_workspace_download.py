"""``download`` on the agent's workspaces (step 2: the delivery bundle leaves the sandbox this way)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from codefactory.agent.openhands_engine import RemoteAgentWorkspace
from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.core import AgentError


@dataclass
class _Result:
    success: bool


class FakeRemote:
    def __init__(self, content: bytes | None) -> None:
        self.content = content
        self.destinations: list[Path] = []

    def file_download(self, source_path: str, destination_path: Path) -> _Result:
        self.destinations.append(Path(destination_path))
        if self.content is None:
            return _Result(success=False)
        Path(destination_path).write_bytes(self.content)
        return _Result(success=True)


async def test_remote_download_returns_bytes_and_removes_the_local_copy() -> None:
    remote = FakeRemote(b"# v2 git bundle\n...")
    ws = RemoteAgentWorkspace(cast(Any, remote), "/workspace/project")
    assert await ws.download("/tmp/x.bundle") == b"# v2 git bundle\n..."  # noqa: S108 - a sandbox path
    assert remote.destinations and not remote.destinations[0].exists()


async def test_remote_download_failure() -> None:
    remote = FakeRemote(None)
    ws = RemoteAgentWorkspace(cast(Any, remote), "/workspace/project")
    with pytest.raises(AgentError) as caught:
        await ws.download("/tmp/x.bundle")  # noqa: S108 - a sandbox path
    assert caught.value.code == "download_failed"
    assert not remote.destinations[0].exists()


async def test_local_download_maps_sandbox_paths(tmp_path: Path) -> None:
    ws = LocalAgentWorkspace(tmp_path)
    await ws.upload(b"hello", "/workspace/project/a.txt")
    assert await ws.download("/workspace/project/a.txt") == b"hello"
    outside = tmp_path / "elsewhere.txt"
    made = await ws.execute(f"printf hi > {outside}")
    assert made.exit_code == 0
    assert await ws.download(str(outside)) == b"hi", "non-sandbox paths are read where commands wrote them"

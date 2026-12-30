"""Getting the image that tasks run in onto a user's own computer (D-61)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from codefactory.core import SandboxError
from codefactory.sandbox import images

IMAGE = "registry.example.com/codefactory-sandbox:1"


def layer(name: str, status: str, current: int = 0, total: int = 0) -> dict[str, Any]:
    return {"id": name, "status": status, "progressDetail": {"current": current, "total": total} if total else {}}


class FakeDocker:
    """The three things that are asked of a Docker client."""

    def __init__(self, lines: Iterator[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self.lines, self.error = lines, error
        self.asked: list[tuple[str, str]] = []
        self.api = self
        self.closed = 0

    def pull(self, repository: str, *, tag: str, stream: bool, decode: bool) -> Iterator[dict[str, Any]]:
        assert stream and decode
        self.asked.append((repository, tag))
        if self.error is not None:
            raise self.error
        assert self.lines is not None
        return self.lines

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker(iter([]))
    monkeypatch.setattr(images, "connect", lambda: fake)
    return fake


async def test_progress_is_said_for_all_layers_together(docker: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(images, "TELL_EVERY_S", 0.0)
    docker.lines = iter(
        [
            {"status": "Pulling from codefactory-sandbox", "id": "1"},
            layer("a", "Downloading", 500_000_000, 1_000_000_000),
            layer("b", "Downloading", 250_000_000, 1_000_000_000),
            layer("a", "Download complete"),
            layer("b", "Pull complete"),
            {"status": "Status: Downloaded newer image"},
        ]
    )
    said: list[str] = []
    assert await images.pull_image(IMAGE, say=said.append, stop=asyncio.Event())
    assert docker.asked == [("registry.example.com/codefactory-sandbox", "1")] and docker.closed == 1
    assert said[:3] == ["  0.5 of 1.0 GB", "  0.8 of 2.0 GB", "  1.2 of 2.0 GB"]
    assert said[-1] == "  downloaded; unpacking"


async def test_why_it_cannot_be_had_is_said_in_words(docker: FakeDocker) -> None:
    docker.lines = iter([{"error": "pull access denied\x1b[2J for codefactory-sandbox.", "errorDetail": {}}])
    with pytest.raises(SandboxError) as failed:
        await images.pull_image(IMAGE, say=print, stop=asyncio.Event())
    assert failed.value.code == "image_not_available"
    assert "pull access denied" in failed.value.message and "\x1b" not in failed.value.message
    docker.error = OSError("connection reset")
    with pytest.raises(SandboxError, match="connection reset"):
        await images.pull_image(IMAGE, say=print, stop=asyncio.Event())


async def test_an_image_built_on_the_servers_computer_is_not_looked_for_anywhere(docker: FakeDocker) -> None:
    """A stranger's image of that name on Docker Hub would run in its place."""
    with pytest.raises(SandboxError, match="published nowhere"):
        await images.pull_image("codefactory-sandbox:local", say=print, stop=asyncio.Event())
    assert docker.asked == []


async def test_a_stop_is_not_held_up_by_a_download_that_says_nothing(docker: FakeDocker) -> None:
    silent = threading.Event()

    def lines() -> Iterator[dict[str, Any]]:
        silent.wait(30)
        yield {}

    docker.lines = lines()
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, stop.set)
    assert not await asyncio.wait_for(images.pull_image(IMAGE, say=print, stop=stop), 5)
    silent.set()

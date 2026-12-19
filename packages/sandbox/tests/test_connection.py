"""How DockerSandboxProvider finds the daemon: DOCKER_HOST, the default, then the active Docker context."""

from __future__ import annotations

from typing import cast

import docker
import pytest

from codefactory.core import SandboxError
from codefactory.sandbox.connection import connect


class Client:
    def __init__(self, url: str | None, alive: bool) -> None:
        self.url = url
        self.alive = alive
        self.closed = False

    def ping(self) -> bool:
        if not self.alive:
            raise ConnectionError("refused")
        return True

    def close(self) -> None:
        self.closed = True


class Factory:
    def __init__(self, alive: set[str | None]) -> None:
        self.alive = alive
        self.made: list[Client] = []

    def __call__(self, url: str | None) -> docker.DockerClient:
        client = Client(url, url in self.alive)
        self.made.append(client)
        return cast(docker.DockerClient, client)


CONTEXT = ("desktop-linux", "unix:///Users/me/.docker/run/docker.sock")


def test_docker_host_is_used_alone() -> None:
    factory = Factory({None})
    client = connect(environ={"DOCKER_HOST": "tcp://x:2375"}, factory=factory, context_host=lambda: CONTEXT)
    assert cast(Client, client).url is None  # from_env, which reads DOCKER_HOST
    assert len(factory.made) == 1


def test_docker_host_failure_does_not_fall_back() -> None:
    factory = Factory({CONTEXT[1]})
    with pytest.raises(SandboxError) as caught:
        connect(environ={"DOCKER_HOST": "tcp://x:2375"}, factory=factory, context_host=lambda: CONTEXT)
    assert caught.value.code == "docker_unavailable"
    assert "DOCKER_HOST is set" in caught.value.message


def test_default_first() -> None:
    factory = Factory({None, CONTEXT[1]})
    client = connect(environ={}, factory=factory, context_host=lambda: CONTEXT)
    assert cast(Client, client).url is None


def test_falls_back_to_the_active_context_and_closes_the_failed_client() -> None:
    factory = Factory({CONTEXT[1]})
    client = connect(environ={}, factory=factory, context_host=lambda: CONTEXT)
    assert cast(Client, client).url == CONTEXT[1]
    assert factory.made[0].closed


def test_nothing_answers() -> None:
    with pytest.raises(SandboxError) as caught:
        connect(environ={}, factory=Factory(set()), context_host=lambda: CONTEXT)
    message = caught.value.message
    assert caught.value.code == "docker_unavailable"
    assert "the default socket" in message
    assert "desktop-linux" in message
    assert "Start Docker Desktop" in message


def test_no_context() -> None:
    with pytest.raises(SandboxError, match="tried the default socket\\)"):
        connect(environ={}, factory=Factory(set()), context_host=lambda: None)

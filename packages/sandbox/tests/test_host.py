"""The model proxy listens where sandboxes reach it, and nowhere else (D-50)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from codefactory.core import Settings
from codefactory.sandbox.host import proxy_bind


def docker_with(gateway: str | None, system: str = "Debian GNU/Linux 12") -> Any:
    config = [{"Subnet": "172.17.0.0/16", **({"Gateway": gateway} if gateway else {})}]
    bridge = SimpleNamespace(attrs={"IPAM": {"Config": config}})

    def get(name: str) -> SimpleNamespace:
        assert name == "bridge"
        return bridge

    return SimpleNamespace(info=lambda: {"OperatingSystem": system}, networks=SimpleNamespace(get=get))


def bind(platform: str = "linux", client: Any = None, **settings: Any) -> str:
    given = Settings(_env_file=None, **settings)  # pyright: ignore[reportCallIssue]
    return proxy_bind(given, client=client or docker_with("127.0.0.1"), platform=platform)


def test_on_a_linux_server_it_is_dockers_bridge() -> None:
    assert bind(client=docker_with("127.0.0.1")) == "127.0.0.1:8790"  # an address every test machine has


def test_with_docker_desktop_it_is_this_computer_only() -> None:
    assert bind("darwin") == "127.0.0.1:8790"
    assert bind("win32") == "127.0.0.1:8790"


@pytest.mark.parametrize(
    "client",
    [
        docker_with("203.0.113.77"),  # the worker runs in a container of its own: the address is not here
        docker_with(None),
        docker_with("127.0.0.1", system="Docker Desktop"),  # the name leads out of the virtual machine
        SimpleNamespace(info=lambda: (_ for _ in ()).throw(ConnectionError("no Docker"))),
    ],
)
def test_where_the_address_is_not_known_the_sandboxes_still_reach_it(client: Any) -> None:
    assert bind(client=client) == "0.0.0.0:8790"


def test_on_kubernetes_and_with_an_address_of_your_own_it_is_every_address() -> None:
    assert bind(sandbox_provider="kubernetes") == "0.0.0.0:8790"
    assert bind(model_proxy_url="http://proxy.internal.example:8790") == "0.0.0.0:8790"


def test_your_own_setting_wins() -> None:
    assert bind(model_proxy_bind="10.0.0.5:9999") == "10.0.0.5:9999"

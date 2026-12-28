"""A sandbox reaches the internet, never the private network it runs in (D-45)."""

from __future__ import annotations

import docker.errors
import pytest

from codefactory.contracts import NetworkPolicy, SandboxSpec
from codefactory.core import SandboxError
from codefactory.sandbox import DockerSandboxProvider
from codefactory.sandbox.firewall import BLOCKED_V4, check_targets, firewall_args

from .fake_docker import FakeClient


def provider(client: FakeClient) -> DockerSandboxProvider:
    return DockerSandboxProvider(client_factory=lambda: client, probe=lambda _url: 200)  # pyright: ignore[reportArgumentType]


def test_only_plain_host_and_port_pairs_become_rules() -> None:
    assert check_targets(["host.docker.internal:8790", " host.docker.internal:8790 ", "10.0.0.5:443"]) == (
        "host.docker.internal:8790",
        "10.0.0.5:443",
    )
    for bad in ("nohost", "a:0", "a:70000", "a b:80", "$(id):80", "-x:80", "a:80;rm", "*:80", ":80"):
        with pytest.raises(SandboxError):
            check_targets([bad])


def test_the_rules_name_every_private_range_and_can_be_for_one_user() -> None:
    args = firewall_args(["h:1"], uid=10001)
    assert args[2:] == ["cf-firewall", "10001", "h:1"]
    assert firewall_args([])[3] == "-"
    assert "169.254.0.0/16" in BLOCKED_V4 and all(net in args[1] for net in BLOCKED_V4)


async def test_every_open_sandbox_is_cut_off_before_it_is_used() -> None:
    client = FakeClient()
    policy = NetworkPolicy(private_allow=["host.docker.internal:8790"])
    await provider(client).create(
        SandboxSpec(image="codefactory-sandbox:local", network=policy), owner="o", task_id="t"
    )
    (helper,) = client.containers.firewalls
    assert helper["network_mode"].startswith("container:")
    assert helper["cap_drop"] == ["ALL"] and "NET_ADMIN" in helper["cap_add"]
    assert helper["command"][-1] == "host.docker.internal:8790"


@pytest.mark.parametrize("how", ["docker refuses", "the rules fail"])
async def test_a_sandbox_whose_rules_failed_is_removed_not_used(how: str) -> None:
    client = FakeClient()
    if how == "docker refuses":
        client.containers.firewall_error = docker.errors.APIError("no NET_ADMIN here")
    else:
        client.containers.firewall_exit = 127
    with pytest.raises(SandboxError, match="was not used"):
        await provider(client).create(SandboxSpec(image="codefactory-sandbox:local"), owner="o", task_id="t")
    assert all(c.removed for c in client.containers.by_id.values())


async def test_the_operator_can_turn_it_off() -> None:
    client = FakeClient()
    await provider(client).create(
        SandboxSpec(image="codefactory-sandbox:local", network=NetworkPolicy(private="open")), owner="o", task_id="t"
    )
    assert client.containers.firewalls == []

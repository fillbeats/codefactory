"""The sandbox's firewall on a real network with IPv6 (``make test-docker``): two servers, one on a private and one on a
public-looking address, and a container beside them that gets the rules a sandbox gets."""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass

import docker
import docker.errors
import pytest
from docker.models.containers import Container
from docker.models.networks import Network
from docker.types import IPAMConfig, IPAMPool

from codefactory.sandbox.connection import connect
from codefactory.sandbox.firewall import UNPRIVILEGED, firewall_args

pytestmark = pytest.mark.docker

IMAGE = os.environ.get("CF_SANDBOX_IMAGE", "codefactory-sandbox:local")


@dataclass
class World:
    client: docker.DockerClient
    inside: Container
    private: list[str]  # the server's addresses on the private network
    public: str

    def reaches(self, address: str, *, user: str = "root") -> bool:
        host = f"[{address}]" if ":" in address else address
        ask = ["curl", "-sg", "-o", "/dev/null", "--noproxy", "*", "--max-time", "3", f"http://{host}:8080/"]
        code, _ = self.inside.exec_run(ask, user=user)
        return code == 0

    def protect(self, *, who: str = "-", block: list[str] | None = None) -> None:
        """Sets the rules; ``ContainerError`` when they fail."""
        self.client.containers.run(
            IMAGE,
            firewall_args([], who=who, block=block or []),
            entrypoint="/bin/sh",
            user="0:0",
            cap_drop=["ALL"],
            cap_add=["NET_ADMIN"],
            network_mode=f"container:{self.inside.id}",
            remove=True,
        )


@pytest.fixture
def world() -> Iterator[World]:
    try:
        client = connect()
        client.images.get(IMAGE)
    except (docker.errors.DockerException, OSError) as error:
        pytest.skip(f"Docker or {IMAGE} is not here: {error}")
    name = f"cf-test-v6-{secrets.token_hex(4)}"
    networks: list[Network] = []
    containers: list[Container] = []
    # Networks of this run only. 2001:db8::/32 is for documentation: nobody's, and not private to the rules.
    ranges = [f"fd{secrets.token_hex(1)}:{secrets.token_hex(2)}:cf::/64", f"2001:db8:{secrets.token_hex(2)}:cf::/64"]
    try:
        for i, subnet in enumerate(ranges):
            ipam = IPAMConfig(pool_configs=[IPAMPool(subnet=subnet)])
            networks.append(client.networks.create(f"{name}-{i}", driver="bridge", enable_ipv6=True, ipam=ipam))
        serve = ["-m", "http.server", "--bind", "::", "8080"]
        for role, program, words in (("server", "python3", serve), ("inside", "sleep", ["300"])):
            container = client.containers.run(
                IMAGE,
                words,
                entrypoint=program,
                name=f"{name}-{role}",
                network=networks[0].name,
                detach=True,
                mem_limit="256m",
            )
            containers.append(container)
            networks[1].connect(container)
        server, inside = containers
        server.reload()
        at = server.attrs["NetworkSettings"]["Networks"]
        first, second = (at[network.name] for network in networks)
        v4 = first["IPAddress"]
        found = World(client, inside, [first["GlobalIPv6Address"], v4, f"::ffff:{v4}"], second["GlobalIPv6Address"])
        for _ in range(50):
            if found.reaches(found.public) and found.reaches(found.private[0]):
                break
            time.sleep(0.2)
        yield found
    finally:
        for container in containers:
            container.remove(force=True)
        for network in networks:
            network.remove()


def test_ipv6_is_closed_to_the_private_network_and_open_to_the_rest(world: World) -> None:
    assert all(world.reaches(address) for address in [*world.private, world.public]), "before, everything answers"
    world.protect()
    assert [address for address in world.private if world.reaches(address)] == []
    assert world.reaches(world.public)
    network = world.public.split(":cf:")[0] + ":cf::/64"
    world.protect(block=[network])  # as for the network the computer itself is in
    assert not world.reaches(world.public)


def test_the_rules_can_be_for_the_agents_user_only(world: World) -> None:
    world.protect(who=UNPRIVILEGED)
    assert world.reaches(world.private[0], user="root")
    assert not any(world.reaches(address, user="10001") for address in world.private)
    assert world.reaches(world.public, user="10001")

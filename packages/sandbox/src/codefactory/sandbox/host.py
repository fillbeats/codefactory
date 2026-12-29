"""Where on this host the sandboxes find the model proxy (D-50).

It must listen where sandboxes reach it and nowhere else: it used to listen on every address, so on a server without a
firewall the whole internet reached it, and with a laptop everybody in the same network.
"""

from __future__ import annotations

import socket
import sys
from urllib.parse import urlsplit

import docker

from codefactory.core import Settings, get_logger

log = get_logger(__name__)

PROXY_PORT = 8790
EVERY_ADDRESS = "0.0.0.0"  # noqa: S104
DOCKER_HOST_NAME = "host.docker.internal"


def proxy_bind(settings: Settings, *, client: docker.DockerClient | None = None, platform: str = sys.platform) -> str:
    """``host:port`` for the model proxy. ``CF_MODEL_PROXY_BIND`` wins. Asks Docker, so call it in a thread."""
    if settings.model_proxy_bind:
        return settings.model_proxy_bind
    by_name = urlsplit(settings.model_proxy_url).hostname == DOCKER_HOST_NAME
    if settings.sandbox_provider != "docker" or not by_name:
        # In a pod a NetworkPolicy decides who reaches it. With an address of your own we cannot know which one it is.
        return f"{EVERY_ADDRESS}:{PROXY_PORT}"
    if platform != "linux":
        return f"127.0.0.1:{PROXY_PORT}"  # Docker Desktop leads host.docker.internal to this computer's loopback
    return f"{_bridge_address(client) or EVERY_ADDRESS}:{PROXY_PORT}"


def _bridge_address(client: docker.DockerClient | None) -> str | None:
    """The host's address on Docker's own bridge, which ``host-gateway`` stands for; None when it cannot be used."""
    try:
        docker_client = client or docker.from_env(timeout=20)
        info = docker_client.info()
        if info.get("OperatingSystem") == "Docker Desktop":
            return None  # host.docker.internal is an address outside this virtual machine
        network = docker_client.networks.get("bridge").attrs
        address = str(network["IPAM"]["Config"][0]["Gateway"])
        with socket.socket() as probe:
            probe.bind((address, 0))  # a worker in a container without the host's network does not have it
    except Exception as error:
        log.warning(
            "model_proxy_on_every_address",
            reason=type(error).__name__,
            note=f"Docker's bridge address is not known here. Close port {PROXY_PORT} in the firewall, or set "
            "CF_MODEL_PROXY_BIND.",
        )
        return None
    return address

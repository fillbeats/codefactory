"""The network allow-list against the real Docker daemon (``make test-docker``, through scripts/docker_lock.py).

A sandbox in allowlist mode cannot reach any host directly, reaches an allowed host only through the egress proxy,
and gets 403 (or a refused tunnel) for a host that is not allowed. The "hosts" are two tiny HTTP servers on the
default bridge, allowed by IP. Everything this test creates carries ``codefactory.test=<run id>`` and is removed.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import docker
import docker.errors
import pytest
from docker.models.containers import Container

from codefactory.contracts import NetworkPolicy, SandboxSpec
from codefactory.sandbox import DockerSandboxProvider, EgressManager
from codefactory.sandbox.connection import connect
from codefactory.sandbox.network import EGRESS_IMAGE

pytestmark = pytest.mark.docker

IMAGE = os.environ.get("CF_SANDBOX_IMAGE", "codefactory-sandbox:local")
TARGET_IMAGE = "python:3.12-alpine"
EGRESS_CONTEXT = Path(__file__).resolve().parents[3] / "sandbox-image" / "egress-proxy"
# of this run only: the cleanup removes every container of its owner, so runs side by side need their own
OWNER = f"pytest-docker-{os.getpid()}"


@pytest.fixture
def client() -> docker.DockerClient:
    try:
        found = connect()
    except Exception as error:
        pytest.skip(f"Docker not reachable: {error}")
    for image in (IMAGE, TARGET_IMAGE):
        try:
            found.images.get(image)
        except docker.errors.ImageNotFound:
            pytest.skip(f"{image} is not on this machine")
    found.images.build(path=str(EGRESS_CONTEXT), tag=EGRESS_IMAGE, rm=True)  # same base as TARGET_IMAGE: no pull
    return found


@pytest.fixture
def run_id() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
def targets(client: docker.DockerClient, run_id: str) -> Iterator[dict[str, str]]:
    """Two HTTP servers on the default bridge: name → IP."""
    started: list[Container] = []
    try:
        for name in ("allowed", "denied"):
            started.append(
                client.containers.run(
                    TARGET_IMAGE,
                    ["python", "-m", "http.server", "8080"],
                    name=f"cf-test-target-{name}-{run_id}",
                    detach=True,
                    labels={"codefactory.test": run_id},
                    mem_limit="64m",
                )
            )
        ips: dict[str, str] = {}
        for name, container in zip(("allowed", "denied"), started, strict=True):
            for _ in range(50):
                container.reload()
                ip = container.attrs["NetworkSettings"]["Networks"].get("bridge", {}).get("IPAddress")
                if ip:
                    ips[name] = ip
                    break
                time.sleep(0.1)
        assert set(ips) == {"allowed", "denied"}
        yield ips
    finally:
        for container in started:
            container.remove(force=True)


def sh(container: Container, command: str) -> tuple[int, str]:
    code, output = container.exec_run(["sh", "-c", command])
    assert code is not None and isinstance(output, bytes)
    return code, output.decode(errors="replace").strip()


async def test_allowlist_sandbox_reaches_only_allowed_hosts_through_the_proxy(
    client: docker.DockerClient, run_id: str, targets: dict[str, str]
) -> None:
    egress = EgressManager(
        network=f"cf-test-sandboxes-{run_id}",
        name_prefix=f"cf-test-egress-{run_id}-",
        labels={"codefactory.test": run_id},
    )
    provider = DockerSandboxProvider(egress=egress)
    allowed, denied = targets["allowed"], targets["denied"]
    spec = SandboxSpec(
        image=IMAGE,
        cpus=1,
        memory_mb=1024,
        network=NetworkPolicy(mode="allowlist", allow=[f"{allowed}:8080"]),
        labels={"codefactory.test": run_id},
    )
    handle = None
    try:
        handle = await provider.create(spec, owner=OWNER, task_id=f"net-{run_id}")
        assert handle.url.startswith("http://") and handle.url.endswith(":8000")
        assert not handle.url.startswith("http://127.0.0.1")  # reached over the internal network, nothing published
        sandbox = client.containers.get(handle.id)
        networks = sandbox.attrs["NetworkSettings"]["Networks"]
        assert list(networks) == [egress.network]
        assert client.api.inspect_network(egress.network)["Internal"] is True

        curl = "curl -s -o /dev/null -w '%{http_code}' -m 8"
        # no direct route out: neither to the allowed host nor anywhere else
        code, _ = await asyncio.to_thread(sh, sandbox, f"{curl} --noproxy '*' http://{allowed}:8080/")
        assert code != 0
        code, _ = await asyncio.to_thread(sh, sandbox, f"{curl} --noproxy '*' http://1.1.1.1/")
        assert code != 0
        # through the proxy: the allowed host works, plain HTTP and CONNECT tunnel
        assert await asyncio.to_thread(sh, sandbox, f"{curl} http://{allowed}:8080/") == (0, "200")
        assert await asyncio.to_thread(sh, sandbox, f"{curl} -p http://{allowed}:8080/") == (0, "200")
        # the other host is refused by the proxy
        assert await asyncio.to_thread(sh, sandbox, f"{curl} http://{denied}:8080/") == (0, "403")
        code, _ = await asyncio.to_thread(sh, sandbox, f"{curl} -p http://{denied}:8080/")
        assert code != 0  # tunnel refused
    finally:
        if handle is not None:
            await provider.destroy(handle.id)
        for leftover in await provider.list(owner=OWNER):
            if leftover.labels.get("codefactory.test") == run_id:
                await provider.destroy(leftover.id)
        await asyncio.to_thread(_wait_gone, client, run_id)
        await asyncio.to_thread(egress.teardown, client)
        await provider.close()
    leftovers = client.containers.list(all=True, filters={"label": f"codefactory.test={run_id}"})
    assert [c.name for c in leftovers if not str(c.name).startswith("cf-test-target-")] == []
    assert client.networks.list(names=[egress.network]) == []


def _wait_gone(client: docker.DockerClient, run_id: str) -> None:
    """auto_remove takes a moment; the network can only go once the sandbox is gone."""
    for _ in range(100):
        alive = client.containers.list(
            all=True, filters={"label": [f"codefactory.test={run_id}", "codefactory.managed=true"]}
        )
        if not alive:
            return
        time.sleep(0.1)

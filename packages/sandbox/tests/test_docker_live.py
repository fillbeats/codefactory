"""Brief §6 test 8, against the real Docker daemon and the sandbox image (``make test-docker``)."""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.request
from collections.abc import AsyncIterator

import docker
import docker.errors
import pytest

from codefactory.contracts import SandboxSpec
from codefactory.core import new_id
from codefactory.sandbox import LABEL_MANAGED, LABEL_OWNER, LABEL_TASK_ID, DockerSandboxProvider
from codefactory.sandbox.connection import connect
from codefactory.sandbox.testing import AgentServerFiles

pytestmark = pytest.mark.docker

IMAGE = os.environ.get("CF_SANDBOX_IMAGE", "codefactory-sandbox:local")
OWNER = "pytest-docker"


@pytest.fixture
def client() -> docker.DockerClient:
    try:
        found = connect()
    except Exception as error:
        pytest.skip(f"Docker not reachable: {error}")
    try:
        found.images.get(IMAGE)
    except docker.errors.ImageNotFound:
        pytest.skip(f"{IMAGE} not built (sandbox-image/build.sh)")
    return found


@pytest.fixture
async def provider(client: docker.DockerClient) -> AsyncIterator[DockerSandboxProvider]:
    found = DockerSandboxProvider()
    yield found
    for leftover in await found.list(owner=OWNER):
        await found.destroy(leftover.id)
    await found.close()


async def test_sandbox_lifecycle(provider: DockerSandboxProvider, client: docker.DockerClient) -> None:
    task_id = new_id()
    started = time.monotonic()
    handle = await provider.create(SandboxSpec(image=IMAGE, cpus=1, memory_mb=2048), owner=OWNER, task_id=task_id)
    try:
        await provider.wait_ready(handle, timeout_s=120)
        ready_s = time.monotonic() - started

        # Bound to 127.0.0.1 only, with the hardening from brief §4.2.
        assert handle.url.startswith("http://127.0.0.1:")
        attrs = client.api.inspect_container(handle.id)
        host = attrs["HostConfig"]
        assert host["CapDrop"] == ["ALL"]
        assert host["SecurityOpt"] == ["no-new-privileges"]
        assert host["Memory"] == host["MemorySwap"] == 2048 * 1024 * 1024
        assert host["NanoCpus"] == 1_000_000_000
        assert host["PidsLimit"] == 1024
        assert host["AutoRemove"] is True
        assert all(b["HostIp"] == "127.0.0.1" for b in attrs["NetworkSettings"]["Ports"]["8000/tcp"])
        labels = attrs["Config"]["Labels"]
        assert labels[LABEL_MANAGED] == "true"
        assert labels[LABEL_OWNER] == OWNER
        assert labels[LABEL_TASK_ID] == task_id
        assert not any("SESSION_API_KEY" in arg for arg in [attrs["Path"], *attrs["Args"]])

        def server_info() -> dict[str, object]:
            with urllib.request.urlopen(f"{handle.url}/server_info", timeout=5) as response:  # noqa: S310
                return json.load(response)

        info = await asyncio.to_thread(server_info)
        assert "uptime" in info

        files = AgentServerFiles(handle)
        echoed = await files.execute("echo hello && id -un")
        assert echoed.exit_code == 0
        assert echoed.stdout.split() == ["hello", "openhands"]
        await files.upload(b"uploaded through the agent-server\n", "/workspace/project/notes/hello.txt")
        read = await files.execute("cat notes/hello.txt")
        assert read.stdout.strip() == "uploaded through the agent-server"
        failing = await files.execute("exit 3")
        assert failing.exit_code == 3

        listed = await provider.list(owner=OWNER)
        assert [i.id for i in listed] == [handle.id]
        assert listed[0].url == handle.url
        assert (await provider.logs(handle.id, tail=20)).strip(), "the agent-server writes a log"
        print(f"sandbox ready in {ready_s:.1f}s")
    finally:
        await provider.destroy(handle.id)

    for _ in range(50):
        try:
            client.containers.get(handle.id)
        except docker.errors.NotFound:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("the container still exists after destroy")
    await provider.destroy(handle.id)  # idempotent
    assert await provider.list(owner=OWNER) == []


async def test_missing_image(provider: DockerSandboxProvider) -> None:
    from codefactory.core import SandboxError

    with pytest.raises(SandboxError) as caught:
        await provider.create(SandboxSpec(image="codefactory-sandbox:does-not-exist"), owner=OWNER, task_id="t")
    assert caught.value.code == "image_not_found"


async def test_doctor_helpers(provider: DockerSandboxProvider) -> None:
    assert await provider.docker_version()
    labels = await provider.image_labels(IMAGE)
    assert labels is not None
    assert labels.get("codefactory.agent_server_version")

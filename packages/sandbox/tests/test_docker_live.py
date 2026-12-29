"""Brief §6 test 8, against the real Docker daemon and the sandbox image (``make test-docker``)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
import urllib.request
from collections.abc import AsyncIterator

import docker
import docker.errors
import pytest

from codefactory.contracts import SandboxSpec
from codefactory.core import new_id
from codefactory.sandbox import LABEL_MANAGED, LABEL_OWNER, LABEL_TASK_ID, DockerSandboxProvider
from codefactory.sandbox.base import DiskUse
from codefactory.sandbox.connection import connect
from codefactory.sandbox.testing import AgentServerFiles

pytestmark = pytest.mark.docker

IMAGE = os.environ.get("CF_SANDBOX_IMAGE", "codefactory-sandbox:local")
# of this run only: the cleanup removes every container of its owner, so runs side by side need their own
OWNER = f"pytest-docker-{os.getpid()}"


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


ASAN_PROGRAM = r"""
#include <stdio.h>
#include <stdlib.h>
int main(void) { char *p = malloc(8); p[0] = 'o'; p[1] = 'k'; p[2] = 0; puts(p); free(p); return 0; }
"""

# The agent's terminal as the SDK runs it: a shell in a tmux session whose environment the SDK fills from the
# agent-server's own, LD_PRELOAD included. The tmux server is a daemon, so the shell is not the agent-server's child.
TMUX_PROBE = r"""
echo "shell=${LD_PRELOAD:-none}" > /tmp/probe.out
bash -c 'echo "child=${LD_PRELOAD:-none}"' >> /tmp/probe.out
gcc -fsanitize=address,undefined -g /workspace/project/asan.c -o /tmp/asan-tmux && /tmp/asan-tmux >> /tmp/probe.out 2>&1
echo done >> /tmp/probe.out
"""
IN_TMUX = (
    "tmux -L cf-probe new-session -d -e LD_PRELOAD=/usr/local/lib/codefactory-nodump.so"
    " 'bash /workspace/project/probe.sh'"
    "; for i in $(seq 1 100); do grep -q done /tmp/probe.out 2>/dev/null && break; sleep 0.2; done"
    "; cat /tmp/probe.out; tmux -L cf-probe kill-server 2>/dev/null; true"
)

# Finds the agent-server's processes by name (comm stays readable for a non-dumpable process; tini, whose command line
# also names the server, is not one of them) and tries to read each one's environment: it must be refused.
AGENT_SERVER_ENVIRON = r"""
found=0
for p in /proc/[0-9]*; do
  if [ "$(cat "$p/comm" 2>/dev/null)" = "openhands-agent" ]; then
    found=1
    if cat "$p/environ" > /dev/null 2>&1; then echo "readable ${p#/proc/}"; else echo "protected ${p#/proc/}"; fi
  fi
done
[ $found = 1 ] || echo "no agent-server process"
"""


async def test_agent_commands_run_without_the_preload(provider: DockerSandboxProvider) -> None:
    """The nodump library protects the agent-server only. Commands the agent runs must not inherit LD_PRELOAD:
    AddressSanitizer refuses to start under any preload ("ASan runtime does not come first"), so a C or C++ project's
    sanitizer build failed in every sandbox (coding eval C13). Checked through the agent-server's command endpoint and
    in a tmux session like the agent's terminal. The agent-server must stay non-dumpable."""
    handle = await provider.create(SandboxSpec(image=IMAGE, cpus=1, memory_mb=2048), owner=OWNER, task_id=new_id())
    try:
        await provider.wait_ready(handle, timeout_s=120)
        files = AgentServerFiles(handle)
        preload = await files.execute(
            'echo "preload=${LD_PRELOAD:-none}"; bash -c \'echo "child=${LD_PRELOAD:-none}"\''
        )
        assert preload.stdout.split() == ["preload=none", "child=none"], preload.stdout
        await files.upload(ASAN_PROGRAM.encode(), "/workspace/project/asan.c")
        asan = await files.execute("gcc -fsanitize=address,undefined -g asan.c -o /tmp/asan && /tmp/asan")
        assert asan.exit_code == 0, asan.stdout + asan.stderr
        assert asan.stdout.strip() == "ok"
        await files.upload(TMUX_PROBE.encode(), "/workspace/project/probe.sh")
        in_tmux = await files.execute(IN_TMUX)
        assert in_tmux.stdout.split() == ["shell=none", "child=none", "ok", "done"], in_tmux.stdout
        environ = await files.execute(AGENT_SERVER_ENVIRON)
        lines = environ.stdout.split("\n")
        assert any(line.startswith("protected") for line in lines), environ.stdout
        assert not any(line.startswith("readable") for line in lines), environ.stdout
    finally:
        await provider.destroy(handle.id)


MANY_WORKERS = """
pids=
for i in $(seq 1 20); do
    python3 -c 'import time; b = b"x" * (150 << 20); time.sleep(8)' &
    pids="$pids $!"
done
killed=0
for pid in $pids; do wait $pid || killed=$((killed + 1)); done
echo "killed=$killed server=$(cat /proc/1/oom_score_adj) command=$(cat /proc/self/oom_score_adj)"
"""


async def test_when_memory_runs_out_commands_die_not_the_agent_server(provider: DockerSandboxProvider) -> None:
    """D-49. Twenty workers, each smaller than the agent-server, need twice the memory: the kernel would choose the
    largest process, which is the agent-server, and the task would end with it."""
    handle = await provider.create(SandboxSpec(image=IMAGE, cpus=2, memory_mb=1536), owner=OWNER, task_id=new_id())
    try:
        await provider.wait_ready(handle, timeout_s=120)
        files = AgentServerFiles(handle)
        done = await files.execute(MANY_WORKERS)
        assert done.exit_code == 0, done.stdout + done.stderr
        said = dict(word.split("=") for word in done.stdout.split() if "=" in word)
        assert int(said["killed"]) > 0, "the test must run out of memory"
        assert (said["server"], said["command"]) == ("0", "500")
        assert await provider.stopped_by(handle.id) is None
    finally:
        await provider.destroy(handle.id)


async def test_disk_use_of_a_sandbox_and_its_cache_even_when_it_hides_files(provider: DockerSandboxProvider) -> None:
    """D-46. The cache is measured from outside: closing its folders to everyone hides nothing."""
    volume = f"cf-cache-{secrets.token_hex(8)}"
    handle = await provider.create(
        SandboxSpec(image=IMAGE, cache_volume=volume, disk_mb=1024), owner=OWNER, task_id="t-disk"
    )
    try:
        await provider.wait_ready(handle)
        files = AgentServerFiles(handle)
        before = await provider.disk_used(handle.id)
        assert before is not None and before.cache is not None
        made = await files.execute(
            "fallocate -l 60M /tmp/own && mkdir -p /opt/cf-cache/npm/x && fallocate -l 90M /opt/cf-cache/npm/x/y && "
            "chmod 000 /opt/cf-cache/npm/x /opt/cf-cache/npm"
        )
        assert made.exit_code == 0, made.stderr
        started = time.monotonic()
        used = await provider.disk_used(handle.id)
        print(f"measured in {time.monotonic() - started:.2f}s: {used}")
        assert used is not None and used.cache is not None
        assert 60 <= (used.written - before.written) / 1024**2 < 70
        assert 90 <= (used.cache - before.cache) / 1024**2 < 91
        assert await provider.disk_used(handle.id, with_cache=False) == DiskUse(used.written)
        assert await provider.drop_cache(volume) is False, "in use"
    finally:
        await provider.destroy(handle.id)
    for _ in range(50):
        if await provider.drop_cache(volume):
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("the cache volume could not be removed")
    assert await provider.disk_used(handle.id) is None

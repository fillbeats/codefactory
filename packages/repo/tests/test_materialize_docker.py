"""Brief §6 test 9: copy a fixture into a real sandbox and diff a change against the baseline, without any model.

Uses the agent-server's own HTTP API for files and commands (``codefactory.sandbox.testing.AgentServerFiles``), which
is what the runner's agent workspace talks to as well.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from codefactory.contracts import SandboxSpec
from codefactory.core import SandboxError, new_id
from codefactory.repo import BASELINE_MESSAGE, LocalRepoSource
from codefactory.sandbox import DockerSandboxProvider
from codefactory.sandbox.testing import AgentServerFiles

pytestmark = pytest.mark.docker

IMAGE = os.environ.get("CF_SANDBOX_IMAGE", "codefactory-sandbox:local")
FIXTURE = Path(__file__).resolve().parents[3] / "evals" / "fixtures" / "node-api"
WORKDIR = "/workspace/project"


@pytest.fixture
async def files() -> AsyncIterator[AgentServerFiles]:
    provider = DockerSandboxProvider()
    try:
        labels = await provider.image_labels(IMAGE)
    except SandboxError as error:
        pytest.skip(f"Docker not reachable: {error.message}")
    if labels is None:
        pytest.skip(f"{IMAGE} not built (sandbox-image/build.sh)")
    handle = await provider.create(SandboxSpec(image=IMAGE), owner="pytest-docker", task_id=new_id())
    try:
        await provider.wait_ready(handle)
        yield AgentServerFiles(handle, workdir=WORKDIR)
    finally:
        await provider.destroy(handle.id)
        await provider.close()


async def test_materialize_fixture_and_diff(files: AgentServerFiles) -> None:
    baseline = await LocalRepoSource(FIXTURE).materialize(files, workdir=WORKDIR)
    assert baseline.had_git is False
    assert len(baseline.baseline_sha) == 40

    log = await files.execute("git log --format='%s|%an'")
    assert log.stdout.strip() == f"{BASELINE_MESSAGE}|Code Factory"
    owner = await files.execute("stat -c %U package.json src/server.js && ls /tmp | grep -c cf-repo || true")
    assert owner.stdout.split()[:2] == ["openhands", "openhands"]
    assert owner.stdout.split()[2] == "0", "the uploaded archive is removed"

    tests = await files.execute("npm test", timeout_s=120)
    assert tests.exit_code == 0, tests.stdout[-1000:]

    changed = await files.execute(
        "sed -i 's/todo not found/no such todo/' src/routes/todos.js && echo 'new' > NOTES.md && rm README.md"
    )
    assert changed.exit_code == 0
    stats = await files.execute(f"git add -A && git diff --cached --numstat {baseline.baseline_sha}")
    rows = {line.split("\t")[2]: line.split("\t")[:2] for line in stats.stdout.strip().splitlines()}
    assert set(rows) == {"NOTES.md", "README.md", "src/routes/todos.js"}
    assert rows["NOTES.md"] == ["1", "0"]
    assert rows["src/routes/todos.js"][0] == rows["src/routes/todos.js"][1] != "0"
    patch = await files.execute(f"git diff --cached {baseline.baseline_sha} -- src/routes/todos.js")
    assert "+    if (!todo) throw new HttpError(404, 'no such todo');" in patch.stdout

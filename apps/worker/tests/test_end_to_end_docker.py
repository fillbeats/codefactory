"""The whole product path on one machine, as Superfill drives it (brief 02 §1):

signed ``create_task`` → API stores and enqueues → worker runs the agent in a real sandbox (repo cloned from a local
git daemon standing in for GitHub, scripted model standing in for Vizhi) → task card says "approve" → signed
``approve_task`` → worker pushes the branch from the bundle and opens the pull request (fake GitHub REST API) →
task card shows the pull request.

Only GitHub's HTTP API and the model are fakes; the API, store, worker, runner, sandbox, agent-server, git clone,
commit, bundle and push are the real code paths.
"""

from __future__ import annotations

import json
import secrets
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from pydantic import SecretStr

from codefactory.agent import mock_model as mock_llm
from codefactory.agent.openhands_engine import OpenHandsEngine
from codefactory.api.app import create_app
from codefactory.api.signing import sign, tool_message
from codefactory.contracts.tools import SIGNATURE_HEADER, TIMESTAMP_HEADER
from codefactory.core import Settings
from codefactory.repo import GitToken, RepoSources
from codefactory.repo.github_api import GitHubApi
from codefactory.runner import EventSink, JsonlSink, LocalArtifactStore, ProfileStore, TaskRunner
from codefactory.sandbox import DockerSandboxProvider
from codefactory.store import MemoryTaskStore
from codefactory.worker.delivery import GitHubDeliverer
from codefactory.worker.ports import TaskRun
from codefactory.worker.worker import Worker, WorkerConfig

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "evals" / "fixtures" / "python-cli"
LISTEN = "0.0.0.0" if sys.platform == "linux" else "127.0.0.1"  # noqa: S104 - as in the delivery docker test
SECRET = "e2e-test-secret-not-real"  # noqa: S105


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class Tokens:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def repo_token(
        self, *, user_id: str, connection_id: str, repository: str, access: Literal["pull", "push"]
    ) -> GitToken:
        assert (user_id, connection_id, repository) == ("user-1", "conn-1", "acme/web")
        self.calls.append(access)
        return GitToken(token=SecretStr("fake-installation-token"), expires_at=datetime.now(UTC) + timedelta(hours=1))


@pytest.fixture
def git_root(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    shutil.copytree(FIXTURE, seed)
    git(seed, "init", "-q", "-b", "main")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "Initial commit")
    root = tmp_path / "git"
    (root / "acme").mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(root / "acme" / "web.git"))
    return root


@pytest.fixture
def daemon(git_root: Path) -> Iterator[int]:
    with socket.socket() as s:
        s.bind((LISTEN, 0))
        port = int(s.getsockname()[1])
    process = subprocess.Popen(  # noqa: S603
        [  # noqa: S607
            "git",
            "daemon",
            "--reuseaddr",
            "--export-all",
            "--enable=receive-pack",  # the worker pushes over git:// here; GitHub uses https with a token header
            f"--base-path={git_root}",
            f"--listen={LISTEN}",
            f"--port={port}",
            str(git_root),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                if time.monotonic() > deadline or process.poll() is not None:
                    pytest.fail("git daemon did not start")
                time.sleep(0.1)
        yield port
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def fake_github(requests: list[dict[str, Any]]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].endswith("fake-installation-token")
        body = json.loads(request.content)
        requests.append({"path": request.url.path, **body})
        return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/acme/web/pull/7"})

    return httpx.MockTransport(handle)


async def call_tool(client: httpx.AsyncClient, tool: str, payload: dict[str, Any], call_id: str) -> dict[str, Any]:
    body = json.dumps(
        {"callId": call_id, "user": {"id": "user-1"}, "connectionId": "conn-1", "chatId": "chat-1", "input": payload}
    ).encode()
    ts = int(time.time())
    response = await client.post(
        f"/tools/{tool}",
        content=body,
        headers={
            "content-type": "application/json",
            TIMESTAMP_HEADER: str(ts),
            SIGNATURE_HEADER: sign(SECRET, ts, tool_message(tool, body)),
        },
    )
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    assert data["ok"] is True, data
    return data


async def test_superfill_task_becomes_a_pull_request(
    tmp_path: Path, git_root: Path, daemon: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = git_root / "acme" / "web.git"
    base_sha = git(remote, "rev-parse", "main")
    owner = f"e2e-{secrets.token_hex(4)}"
    store = MemoryTaskStore()
    settings = Settings(
        superfill_secret=SecretStr(SECRET),
        artifacts_dir=tmp_path / "runs",
        profiles_dir=ROOT / "profiles",
        default_profile="mock",
        github_git_url=f"git://host.docker.internal:{daemon}",  # as the sandbox reaches the daemon
    )
    tokens = Tokens()
    pulls: list[dict[str, Any]] = []
    artifacts = LocalArtifactStore(settings.artifacts_dir)
    provider = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    engine = OpenHandsEngine()

    def runner_factory(sinks: Sequence[EventSink]) -> TaskRun:
        return TaskRunner(
            sandboxes=provider,
            engine=engine,
            repo_sources=RepoSources(tokens, git_url=settings.github_git_url),
            profiles=ProfileStore(settings.profiles_dir),
            sinks=[*sinks, JsonlSink(artifacts)],
            artifacts=artifacts,
            settings=settings,
            owner=owner,
        )

    deliverer = GitHubDeliverer(
        tokens=tokens,
        github=GitHubApi(base_url="https://api.github.test", transport=fake_github(pulls)),
        artifacts=artifacts,
        git_url=f"git://127.0.0.1:{daemon}",  # the worker host pushes over loopback
    )
    worker = Worker(
        store=store,
        runner_factory=runner_factory,
        deliverer=deliverer,
        config=WorkerConfig(worker_id=owner, lease_s=120),
    )
    app = create_app(settings, store)

    server, model_port = mock_llm.start()
    try:
        monkeypatch.setenv("CF_MOCK_MODEL_URL", f"http://host.docker.internal:{model_port}")
        monkeypatch.setenv("CF_MOCK_MODEL_KEY", "mock-key")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cf") as client:
            created = await call_tool(
                client,
                "create_task",
                {
                    "repository": "acme/web",
                    "task": "Add a HELLO.md file with a greeting.",
                    "checks": ["grep -q hello HELLO.md"],
                },
                "call-create",
            )
            task_id = created["data"]["task_id"]
            assert created["card"]["kind"] == "task" and created["card"]["status"] == "queued"

            assert await worker.drain() == 1  # the run job: sandbox, clone, agent, commit, checks, bundle
            waiting = await call_tool(client, "get_task", {"task_id": task_id}, "call-get-1")
            assert waiting["card"]["status"] == "running", waiting
            assert "approve" in waiting["card"]["detail"].lower()
            assert git(remote, "for-each-ref", "--format=%(refname:short)", "refs/heads") == "main", (
                "nothing pushed yet"
            )

            approved = await call_tool(client, "approve_task", {"task_id": task_id}, "call-approve")
            assert approved["card"]["status"] == "running"
            assert await worker.drain() == 1  # the deliver job: push the bundle, open the PR

            done = await call_tool(client, "get_task", {"task_id": task_id}, "call-get-2")
    finally:
        server.shutdown()

    assert done["card"]["status"] == "succeeded", done
    assert done["card"]["url"] == "https://github.com/acme/web/pull/7"
    record = await store.get_task(task_id)
    assert record is not None and record.delivery is not None and record.delivery.pushed
    branch = record.delivery.branch
    assert git(remote, "show", f"{branch}:HELLO.md") == "hello from the agent"
    assert git(remote, "rev-parse", f"{branch}~1") == base_sha
    assert git(remote, "rev-parse", "main") == base_sha, "the base branch is never touched"
    assert pulls == [
        {
            "path": "/repos/acme/web/pulls",
            "title": "Add a HELLO.md file with a greeting.",
            "head": branch,
            "base": "main",
            "body": pulls[0]["body"],
            "draft": False,
        }
    ]
    assert "Made by Code Factory" in pulls[0]["body"]
    assert tokens.calls == ["pull", "push"]
    assert await provider.list(owner=owner) == []
    events = await store.list_events(task_id)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    raw = (tmp_path / "runs").rglob("*")
    assert not any("fake-installation-token" in p.read_text(errors="ignore") for p in raw if p.is_file()), (
        "the token never reaches artifacts"
    )

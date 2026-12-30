"""Step 2 end to end without GitHub: clone from a local ``git daemon`` inside a real sandbox, run the scripted model,
commit and bundle the change, then ``push_bundle`` it from the host into the bare repository (brief 02 WS-G.5).

The sandbox reaches the daemon as ``git://host.docker.internal:<port>/``. Docker Desktop (macOS) forwards that name to
the host's loopback, so the daemon listens on 127.0.0.1 there; on Linux ``host-gateway`` is the bridge address, so it
listens on all interfaces (CI only), like the scripted model.
"""

from __future__ import annotations

import asyncio
import secrets
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from pydantic import SecretStr

from codefactory.agent import mock_model as mock_llm
from codefactory.contracts import Delivery, GitHubRepoSource, TaskSpec, TaskStatus
from codefactory.core import Settings
from codefactory.repo import AUTHOR_EMAIL, GitToken, RepoSources, push_bundle
from codefactory.repo.gitutil import FIRST_COMMIT
from codefactory.runner import build_task_runner
from codefactory.sandbox import DockerSandboxProvider

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "evals" / "fixtures" / "python-cli"
LISTEN = "0.0.0.0" if sys.platform == "linux" else "127.0.0.1"  # noqa: S104 - see the module docstring


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class DummyTokens:
    """The daemon needs no authentication; the token still travels the real path (file + askpass, then deleted)."""

    def __init__(self) -> None:
        self.calls = 0

    async def repo_token(
        self, *, user_id: str, connection_id: str, repository: str, access: Literal["pull", "push"]
    ) -> GitToken:
        self.calls += 1
        return GitToken(token=SecretStr("dummy-clone-token"), expires_at=datetime.now(UTC) + timedelta(hours=1))


def free_port() -> int:
    with socket.socket() as s:
        s.bind((LISTEN, 0))
        return int(s.getsockname()[1])


@pytest.fixture
def git_root(tmp_path: Path) -> Path:
    """``<root>/acme/web.git``: the python-cli fixture as a repository with one commit on main."""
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
    port = free_port()
    process = subprocess.Popen(  # noqa: S603
        [  # noqa: S607
            "git",
            "daemon",
            "--reuseaddr",
            "--export-all",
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


@pytest.mark.parametrize("empty", [False, True], ids=["with a commit", "just made"])
async def test_clone_commit_bundle_and_push(
    tmp_path: Path, git_root: Path, daemon: int, monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    remote = git_root / "acme" / "web.git"
    if empty:  # D-75
        shutil.rmtree(remote)
        git(git_root, "init", "-q", "--bare", "-b", "main", str(remote))
    base_sha = FIRST_COMMIT if empty else git(remote, "rev-parse", "main")
    owner = f"test-{secrets.token_hex(4)}"
    provider = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    tokens = DummyTokens()
    server, port = mock_llm.start()
    try:
        monkeypatch.setenv("CF_MOCK_MODEL_URL", f"http://host.docker.internal:{port}")
        monkeypatch.setenv("CF_MOCK_MODEL_KEY", "mock-key")
        settings = Settings(
            artifacts_dir=tmp_path / "runs",
            profiles_dir=ROOT / "profiles",
            github_git_url=f"git://host.docker.internal:{daemon}",
        )
        runner = build_task_runner(
            settings,
            console=False,
            sandboxes=provider,
            repo_sources=RepoSources(tokens, git_url=settings.github_git_url),
            owner=owner,
        )
        spec = TaskSpec(
            id="basic",  # the scripted model picks its script from the task id
            prompt="Add a HELLO.md file with a greeting.",
            repo=GitHubRepoSource(repository="acme/web", user_id="u-1", connection_id="c-1"),
            profile="mock",
            checks=[
                "grep -q hello HELLO.md",
                # D-16: no clone credentials left in the sandbox, none in the remote URL
                'test -z "$(ls -d /tmp/cf-git-* 2>/dev/null)"',
                "git remote get-url origin | grep -qv '@'",
                'test "$(git rev-parse --abbrev-ref HEAD)" != main',
            ],
            delivery=Delivery(mode="pull_request"),
        )
        result = await asyncio.wait_for(runner.run(spec), 300)
    finally:
        server.shutdown()

    assert result.status is TaskStatus.succeeded, (result.error, result.checks)
    assert tokens.calls == 1
    assert [c.passed for c in result.checks] == [True, True, True, True]
    d = result.delivery
    assert d is not None
    assert (d.base_branch, d.base_sha, d.pushed) == ("main", base_sha, False)
    assert d.branch.startswith("codefactory/add-a-hello-md-file")
    assert await provider.list(owner=owner) == []
    bundle = tmp_path / "runs" / "basic" / d.bundle_artifact
    assert bundle.is_file()

    # Later, after approval, without any sandbox: push the bundle into the repository (a path remote here).
    outcome = await push_bundle(
        bundle, repository="acme/web", base_sha=d.base_sha, branch=d.branch, token=None, git_url=str(git_root),
        base_branch=d.base_branch,
    )  # fmt: skip
    assert outcome.commit_sha == d.commit_sha and not outcome.already_there
    assert git(remote, "rev-parse", f"refs/heads/{d.branch}") == d.commit_sha
    assert git(remote, "rev-parse", f"{d.commit_sha}~1") == base_sha
    assert git(remote, "show", f"{d.branch}:HELLO.md") == "hello from the agent"
    assert git(remote, "log", "-1", "--format=%ae", d.branch) == AUTHOR_EMAIL
    assert git(remote, "rev-parse", "main") == base_sha

"""Test doubles for the runner's ports (WS-2 will ship the real provider and repo source, plus their own fakes)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from codefactory.agent.testing import LocalAgentWorkspace, Script, ScriptedAgentEngine
from codefactory.contracts import RepoSourceSpec, SandboxHandle, SandboxSpec, TaskEvent
from codefactory.core import SandboxError, Settings
from codefactory.repo import SandboxFiles
from codefactory.runner import (
    JsonlSink,
    LocalArtifactStore,
    ProfileStore,
    RepoBaseline,
    RepoSourceFactory,
    TaskRunner,
)
from codefactory.sandbox.base import DiskUse, StoppedBy


@dataclass
class FakeSandboxProvider:
    name: str = "fake"
    created: list[str] = field(default_factory=lambda: [])
    destroyed: list[str] = field(default_factory=lambda: [])
    specs: list[SandboxSpec] = field(default_factory=lambda: [])
    fail_create: bool = False
    hang_ready: bool = False
    fail_destroy: bool = False
    disk: list[DiskUse | Exception | None] = field(default_factory=lambda: [])
    """What ``disk_used`` answers, one after the other; the last one again and again. Empty: nothing written."""
    stopped: list[StoppedBy | None] = field(default_factory=lambda: [])
    """What ``stopped_by`` answers, in the same way. Empty: it runs."""
    dropped_caches: list[str] = field(default_factory=lambda: [])

    @property
    def alive(self) -> set[str]:
        return set(self.created) - set(self.destroyed)

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        if self.fail_create:
            raise SandboxError("docker_unavailable", "Docker is not running.")
        sid = f"sbx-{len(self.created) + 1}"
        self.created.append(sid)
        self.specs.append(spec)
        now = datetime.now(UTC)
        return SandboxHandle(
            id=sid,
            provider=self.name,
            url="http://127.0.0.1:1",
            session_key=SecretStr("sess-key"),
            created_at=now,
            expires_at=now + timedelta(seconds=spec.ttl_seconds),
        )

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        if self.hang_ready:
            await asyncio.sleep(3600)

    async def destroy(self, sandbox_id: str) -> None:
        if self.fail_destroy:
            raise SandboxError("destroy_failed", "nope")
        self.destroyed.append(sandbox_id)

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        return f"log of {sandbox_id}\nstarting with session key sess-key"  # the key the fake handle carries

    async def live_url(self, sandbox_id: str) -> str | None:
        return "http://127.0.0.1:59000" if sandbox_id in self.alive else None

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None:
        answer = self.disk.pop(0) if len(self.disk) > 1 else (self.disk[0] if self.disk else DiskUse(0))
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None:
        return self.stopped.pop(0) if len(self.stopped) > 1 else (self.stopped[0] if self.stopped else None)

    async def drop_cache(self, volume: str) -> bool:
        self.dropped_caches.append(volume)
        return True


class FakeRepoSource:
    """Writes fixture files into the workspace and makes the baseline commit, as WS-2's LocalRepoSource does.

    With ``branch`` it behaves like a clone (the baseline knows its branch), as ``GitHubRepoSource`` does.
    """

    def __init__(self, files: Mapping[str, str], *, branch: str | None = None, base_branch: str | None = None) -> None:
        self.files = files
        self.branch = branch
        self.base_branch = base_branch

    async def materialize(self, target: SandboxFiles, *, workdir: str) -> RepoBaseline:
        for rel, text in self.files.items():
            await target.upload(text.encode(), f"{workdir}/{rel}")
        init = f"git init -q -b {self.branch}" if self.branch else "git init -q"
        r = await target.execute(
            f"{init} && git add -A && git -c user.name=cf -c user.email=cf@localhost commit -q --allow-empty "
            "-m 'codefactory: baseline' --no-verify && git rev-parse HEAD"
        )
        assert r.exit_code == 0, r.stderr
        if self.base_branch is None:
            return RepoBaseline(
                workdir=workdir,
                baseline_sha=r.stdout.strip().splitlines()[-1],
                had_git=self.branch is not None,
                branch=self.branch,
            )
        # A pull request's branch and the base it merges into, as GitHubRepoSource fetches it: both grew from the
        # fixture commit; the base added BASE.md, the branch (the baseline) added PR.md.
        c = "git -c user.name=cf -c user.email=cf@localhost"
        r = await target.execute(
            f"git switch -q -c cf-base && echo base > BASE.md && git add -A && {c} commit -q -m base --no-verify && "
            f"git update-ref refs/remotes/origin/{self.base_branch} HEAD && git switch -q {self.branch} && "
            f"git branch -q -D cf-base && echo pr > PR.md && git add -A && {c} commit -q -m pr --no-verify && "
            f"git rev-parse HEAD refs/remotes/origin/{self.base_branch}"
        )
        assert r.exit_code == 0, r.stderr
        head, tip = r.stdout.split()[-2:]
        return RepoBaseline(
            workdir=workdir,
            baseline_sha=head,
            had_git=True,
            branch=self.branch,
            base_branch=self.base_branch,
            base_tip=tip,
        )


@dataclass
class RecordingSink:
    events: list[TaskEvent] = field(default_factory=lambda: [])
    raws: list[dict[str, Any]] = field(default_factory=lambda: [])
    fail: bool = False

    async def emit(self, event: TaskEvent) -> None:
        if self.fail:
            raise RuntimeError("sink broke")
        self.events.append(event)

    async def raw(self, task_id: str, record: dict[str, Any]) -> None:
        self.raws.append(record)

    async def close(self) -> None:
        return None


PROFILE_YAML = """\
name: test
model:
  model: test-model
tools: [terminal, file_editor, task_tracker]
limits:
  max_iterations: 50
  max_budget_usd: 1.0
  max_wall_seconds: 60
"""


@dataclass
class Rig:
    runner: TaskRunner
    sandboxes: FakeSandboxProvider
    engine: ScriptedAgentEngine
    sink: RecordingSink
    artifacts_root: Path
    workspace_root: Path

    def local(self, rel: str = "") -> Path:
        return self.workspace_root / "project" / rel


def make_rig(
    tmp_path: Path,
    script: Script,
    *,
    repo_files: Mapping[str, str] | None = None,
    extra_sinks: list[Any] | None = None,
    branch: str | None = None,
    settings: Settings | None = None,
    keep_live: bool = False,
    base_branch: str | None = None,
    disk_check_s: float = 60.0,
    explain_after_s: tuple[float, ...] = (0.0,),
    repo_sources: RepoSourceFactory | None = None,
) -> Rig:
    profiles = tmp_path / "profiles"
    profiles.mkdir(exist_ok=True)
    (profiles / "test.yaml").write_text(PROFILE_YAML)
    ws_root = tmp_path / "sandbox"
    engine = ScriptedAgentEngine(
        script, workspace_factory=lambda workdir: LocalAgentWorkspace(ws_root, workdir=workdir)
    )
    sandboxes = FakeSandboxProvider()
    sink = RecordingSink()
    files = (
        dict(repo_files) if repo_files is not None else {"README.md": "# fixture\n", "src/app.js": "console.log(1)\n"}
    )

    def repo_factory(spec: RepoSourceSpec) -> FakeRepoSource:
        return FakeRepoSource(files, branch=branch, base_branch=base_branch)

    artifacts = LocalArtifactStore(tmp_path / "runs")
    runner = TaskRunner(
        sandboxes=sandboxes,
        engine=engine,
        repo_sources=repo_sources or repo_factory,
        profiles=ProfileStore(profiles),
        sinks=[sink, JsonlSink(artifacts), *(extra_sinks or [])],
        artifacts=artifacts,
        settings=settings or Settings(),
        keep_live=keep_live,
        disk_check_s=disk_check_s,
        explain_after_s=explain_after_s,
    )
    return Rig(
        runner=runner,
        sandboxes=sandboxes,
        engine=engine,
        sink=sink,
        artifacts_root=tmp_path / "runs",
        workspace_root=ws_root,
    )

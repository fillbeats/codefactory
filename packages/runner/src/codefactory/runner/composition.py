"""The composition root: a ready-to-use TaskRunner from settings (WS1-R2; brief §4.7 via ``cf run`` / ``cf eval``).

Wires WS-2's ``DockerSandboxProvider`` and ``repo_source_for``, the OpenHands engine, profiles, sinks and the local
artifact store. Tests pass their own ``sandboxes`` and ``repo_sources``.
"""

from __future__ import annotations

from codefactory.core import Settings
from codefactory.repo import repo_source_for
from codefactory.runner.artifacts import LocalArtifactStore
from codefactory.runner.ports import RepoSourceFactory, SandboxProvider
from codefactory.runner.profiles import ProfileStore
from codefactory.runner.runner import TaskRunner
from codefactory.runner.sinks import ConsoleSink, EventSink, JsonlSink
from codefactory.sandbox import DockerSandboxProvider


def build_task_runner(
    settings: Settings,
    *,
    console: bool,
    keep_sandbox: bool = False,
    sandboxes: SandboxProvider | None = None,
    repo_sources: RepoSourceFactory | None = None,
    owner: str = "local",
) -> TaskRunner:
    """Wire the Docker provider, the OpenHands engine, repo sources, profiles, sinks and the local artifact store.

    ``console`` adds a ``ConsoleSink`` (off for ``--json`` and ``cf eval``); a ``JsonlSink`` is always there.
    """
    from codefactory.agent.openhands_engine import OpenHandsEngine  # loads the SDK only when a runner is built

    if sandboxes is None:
        sandboxes = DockerSandboxProvider()
    if repo_sources is None:
        repo_sources = repo_source_for
    artifacts = LocalArtifactStore(settings.artifacts_dir)
    sinks: list[EventSink] = [JsonlSink(artifacts)]
    if console:
        sinks.insert(0, ConsoleSink())
    return TaskRunner(
        sandboxes=sandboxes,
        engine=OpenHandsEngine(allow_version_mismatch=settings.allow_version_mismatch),
        repo_sources=repo_sources,
        profiles=ProfileStore(settings.profiles_dir),
        sinks=sinks,
        artifacts=artifacts,
        settings=settings,
        owner=owner,
        keep_sandbox=keep_sandbox,
    )

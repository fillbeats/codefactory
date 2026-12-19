"""The composition root: a ready-to-use TaskRunner from settings (WS1-R2; brief §4.7 via ``cf run`` / ``cf eval``).

The Docker provider (``codefactory.sandbox``) and the repo sources (``codefactory.repo``) are WS-2's. Until their code
is merged they are found by name at call time, so this module imports and type-checks without them, and fails with
a clear ``ConfigError`` naming the missing component. Tests pass their own ``sandboxes`` and ``repo_sources``.
"""

from __future__ import annotations

import importlib
from typing import cast

from codefactory.core import ConfigError, Settings
from codefactory.runner.artifacts import LocalArtifactStore
from codefactory.runner.ports import RepoSourceFactory, SandboxProvider
from codefactory.runner.profiles import ProfileStore
from codefactory.runner.runner import TaskRunner
from codefactory.runner.sinks import ConsoleSink, EventSink, JsonlSink


def _load(module: str, name: str, provided_by: str) -> object:
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as error:
        raise ConfigError(
            "component_missing",
            f"Running tasks needs {module}.{name} ({provided_by}), which is not available in this installation yet.",
        ) from error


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
        provider_cls = _load("codefactory.sandbox", "DockerSandboxProvider", "WS-2 M3b")
        sandboxes = cast(SandboxProvider, cast(type, provider_cls)())
    if repo_sources is None:
        repo_sources = cast(RepoSourceFactory, _load("codefactory.repo", "repo_source_for", "WS-2 M4"))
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

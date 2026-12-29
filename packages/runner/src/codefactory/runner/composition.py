"""The composition root: a ready-to-use TaskRunner from settings (WS1-R2; brief §4.7 via ``cf run`` / ``cf eval``).

Wires WS-2's ``DockerSandboxProvider``, the repo sources (``RepoSources`` with Superfill's broker when
``CF_SUPERFILL_URL`` and ``CF_INTERNAL_SERVICE_TOKEN`` are set, else ``repo_source_for``: local paths only), the
OpenHands engine, profiles, sinks, the local artifact store, and (``CF_MODEL_PROXY=true``, step 5) the in-process
model proxy. Tests pass their own ``sandboxes``, ``repo_sources`` and ``model_access``.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from codefactory.agent import AgentEngine
from codefactory.core import Settings
from codefactory.modelproxy import ModelProxy
from codefactory.repo import RepoSources, SuperfillBroker, repo_source_for
from codefactory.runner.artifacts import LocalArtifactStore
from codefactory.runner.ports import ModelAccess, RepoSourceFactory, SandboxProvider
from codefactory.runner.profiles import ProfileStore
from codefactory.runner.runner import TaskRunner
from codefactory.runner.sinks import ConsoleSink, EventSink, JsonlSink
from codefactory.sandbox import DockerSandboxProvider
from codefactory.sandbox.host import proxy_bind


def build_task_runner(
    settings: Settings,
    *,
    console: bool,
    keep_sandbox: bool = False,
    sandboxes: SandboxProvider | None = None,
    repo_sources: RepoSourceFactory | None = None,
    owner: str = "local",
    model_access: ModelAccess | None = None,
) -> TaskRunner:
    """Wire the Docker provider, the OpenHands engine, repo sources, profiles, sinks and the local artifact store.

    ``console`` adds a ``ConsoleSink`` (off for ``--json`` and ``cf eval``); a ``JsonlSink`` is always there.
    With ``settings.model_proxy`` and no ``model_access`` given, a ``ModelProxy`` from settings is used: it listens on
    ``model_proxy_bind`` while a task holds a grant (a long-running worker passes one it started itself).
    """
    if model_access is None and settings.model_proxy:
        model_access = ModelProxy.from_settings(settings, bind=proxy_bind(settings))
    if sandboxes is None:
        sandboxes = DockerSandboxProvider(extra_hosts=_proxy_hosts(settings))
    if repo_sources is None:
        repo_sources = default_repo_sources(settings)
    artifacts = LocalArtifactStore(settings.artifacts_dir)
    sinks: list[EventSink] = [JsonlSink(artifacts)]
    if console:
        sinks.insert(0, ConsoleSink())
    return TaskRunner(
        sandboxes=sandboxes,
        engine=build_engine(settings),
        repo_sources=repo_sources,
        profiles=ProfileStore(settings.profiles_dir),
        sinks=sinks,
        artifacts=artifacts,
        settings=settings,
        owner=owner,
        keep_sandbox=keep_sandbox,
        model_access=model_access,
    )


def build_engine(settings: Settings) -> AgentEngine:
    """The agent engine every runner uses (``cf run``, ``cf eval`` and the worker): each profile goes to the engine
    it names, Code Factory's beats agent or a native CLI (D-42). Loads the SDK."""
    from codefactory.agent.native import HostCliLogins
    from codefactory.agent.native_engine import NativeEngine, ProfileEngines
    from codefactory.agent.openhands_engine import OpenHandsEngine

    return ProfileEngines(
        beats=OpenHandsEngine(allow_version_mismatch=settings.allow_version_mismatch),
        native=NativeEngine(
            enabled=settings.native_logins,
            logins=HostCliLogins(codex_home=Path(settings.codex_home) if settings.codex_home else None),
        ),
    )


def default_repo_sources(settings: Settings) -> RepoSourceFactory:
    """GitHub and local sources when Superfill's broker is configured; local sources only otherwise."""
    if settings.superfill_url and settings.internal_service_token is not None:
        return RepoSources(SuperfillBroker.from_settings(settings), git_url=settings.github_git_url)
    return repo_source_for


def _proxy_hosts(settings: Settings) -> dict[str, str] | None:
    """With the model proxy on the host as ``host.docker.internal`` (the default), sandboxes need that name; Docker
    Desktop has it, Linux needs the ``host-gateway`` entry. Otherwise sandboxes get no route to the host (WS-2)."""
    if settings.model_proxy and urlsplit(settings.model_proxy_url).hostname == "host.docker.internal":
        return {"host.docker.internal": "host-gateway"}
    return None

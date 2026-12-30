"""Step 5 in the runner: a model grant before the agent opens, always revoked in clean-up; the network policy."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from codefactory.agent import AgentWorkspace
from codefactory.agent.testing import LocalAgentWorkspace, Script, ScriptedAgentEngine
from codefactory.contracts import AgentProfile, LocalRepoSource, ModelRef, RepoSourceSpec, TaskSpec, TaskStatus
from codefactory.core import AgentError, ConfigError, Settings, new_id
from codefactory.modelproxy import ModelProxy
from codefactory.runner import JsonlSink, LocalArtifactStore, ModelAccess, ProfileStore, TaskRunner, build_task_runner
from codefactory.runner.safety import sandbox_network_policy

from .fakes import PROFILE_YAML, FakeRepoSource, FakeSandboxProvider, RecordingSink


@dataclass(frozen=True)
class Endpoint:
    base_url: str
    api_key: SecretStr


@dataclass
class FakeModelAccess:
    calls: list[tuple[str, ...]] = field(default_factory=lambda: [])
    grants: list[dict[str, Any]] = field(default_factory=lambda: [])
    fail_grant: Exception | None = None
    fail_revoke: bool = False

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> Endpoint:
        self.calls.append(("grant", task_id))
        self.grants.append({"task_id": task_id, "owner": owner, "model": model, "budget_usd": budget_usd})
        if self.fail_grant is not None:
            raise self.fail_grant
        return Endpoint("http://proxy:8790/v1", SecretStr(f"sk-cf-token-for-{task_id}"))

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        assert api_key is None or api_key.get_secret_value() == f"sk-cf-token-for-{task_id}", "revokes its own grant"
        self.calls.append(("revoke", task_id))
        if self.fail_revoke:
            raise RuntimeError("proxy gone")


@dataclass
class Rig:
    runner: TaskRunner
    sandboxes: FakeSandboxProvider
    engine: ScriptedAgentEngine
    access: FakeModelAccess


def make(tmp_path: Path, script: Script, *, settings: Settings | None = None, with_access: bool = True) -> Rig:
    profiles = tmp_path / "profiles"
    profiles.mkdir(exist_ok=True)
    (profiles / "test.yaml").write_text(PROFILE_YAML)
    ws_root = tmp_path / "sandbox"
    engine = ScriptedAgentEngine(script, workspace_factory=lambda wd: LocalAgentWorkspace(ws_root, workdir=wd))
    sandboxes = FakeSandboxProvider()
    access = FakeModelAccess()

    def repo_factory(spec: RepoSourceSpec) -> FakeRepoSource:
        return FakeRepoSource({"README.md": "# fixture\n"})

    artifacts = LocalArtifactStore(tmp_path / "runs")
    runner = TaskRunner(
        sandboxes=sandboxes,
        engine=engine,
        repo_sources=repo_factory,
        profiles=ProfileStore(profiles),
        sinks=[RecordingSink(), JsonlSink(artifacts)],
        artifacts=artifacts,
        settings=settings or Settings(),
        owner="user-7",
        model_access=access if with_access else None,
    )
    return Rig(runner=runner, sandboxes=sandboxes, engine=engine, access=access)


def spec(**kw: object) -> TaskSpec:
    base: dict[str, object] = {"id": new_id(), "prompt": "Add HELLO.md", "repo": LocalRepoSource(path="/r")}
    base.update({"profile": "test", **kw})
    return TaskSpec.model_validate(base)


async def write_hello(ws: AgentWorkspace) -> None:
    await ws.upload(b"hello\n", f"{ws.workdir}/HELLO.md")


def test_fake_and_real_access_satisfy_the_port() -> None:
    accesses: list[ModelAccess] = [FakeModelAccess(), ModelProxy(public_base_url="http://x")]
    assert len(accesses) == 2


async def test_grant_before_open_and_revoke_after(tmp_path: Path) -> None:
    rig = make(tmp_path, Script(act=write_hello))
    s = spec()
    result = await rig.runner.run(s)
    assert result.status is TaskStatus.succeeded, result.error
    assert rig.access.calls == [("grant", s.id), ("revoke", s.id)]
    granted = rig.access.grants[0]
    assert granted["owner"] == "user-7"
    assert granted["model"].model == "test-model"
    assert granted["budget_usd"] == 1.0  # the profile's limit
    endpoint = rig.engine.model_endpoints[0]
    assert endpoint is not None and endpoint.base_url == "http://proxy:8790/v1"
    assert endpoint.api_key.get_secret_value() == f"sk-cf-token-for-{s.id}"


async def test_task_budget_override_reaches_the_grant(tmp_path: Path) -> None:
    rig = make(tmp_path, Script(act=write_hello))
    await rig.runner.run(spec(limits={"max_budget_usd": 0.25}))
    assert rig.access.grants[0]["budget_usd"] == 0.25


async def test_without_model_access_the_engine_gets_no_endpoint(tmp_path: Path) -> None:
    rig = make(tmp_path, Script(act=write_hello), with_access=False)
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded
    assert rig.engine.model_endpoints == [None]
    assert rig.access.calls == []


async def test_revoked_when_open_fails(tmp_path: Path) -> None:
    rig = make(tmp_path, Script())
    rig.engine.open_error = AgentError("version_mismatch", "Rebuild the sandbox image.")
    s = spec()
    result = await rig.runner.run(s)
    assert result.error is not None and result.error.code == "version_mismatch"
    assert rig.access.calls == [("grant", s.id), ("revoke", s.id)]
    assert rig.sandboxes.alive == set()


async def test_failed_grant_fails_the_task_and_is_still_revoked(tmp_path: Path) -> None:
    rig = make(tmp_path, Script())
    rig.access.fail_grant = ConfigError("model_not_configured", "Set CF_VIZHI_API_KEY.")
    s = spec()
    result = await rig.runner.run(s)
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "model_not_configured"
    assert rig.access.calls == [("grant", s.id), ("revoke", s.id)]
    assert rig.engine.model_endpoints == []  # never opened
    assert rig.sandboxes.alive == set()


async def test_no_grant_when_the_sandbox_never_started(tmp_path: Path) -> None:
    rig = make(tmp_path, Script())
    rig.sandboxes.fail_create = True
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.failed
    assert rig.access.calls == []


async def test_a_failing_revoke_does_not_fail_the_run(tmp_path: Path) -> None:
    rig = make(tmp_path, Script(act=write_hello))
    rig.access.fail_revoke = True
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded
    assert rig.sandboxes.alive == set()


async def test_revoked_when_the_task_itself_is_cancelled(tmp_path: Path) -> None:
    rig = make(tmp_path, Script(hang=True))
    s = spec()
    task = asyncio.create_task(rig.runner.run(s))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.access.calls == [("grant", s.id), ("revoke", s.id)]


async def test_revoked_after_cancel_event(tmp_path: Path) -> None:
    rig = make(tmp_path, Script(hang=True))
    cancel = asyncio.Event()
    s = spec()
    run = asyncio.create_task(rig.runner.run(s, cancel=cancel))
    await asyncio.sleep(0.3)
    cancel.set()
    result = await run
    assert result.status is TaskStatus.cancelled
    assert rig.access.calls[-1] == ("revoke", s.id)


# ------------------------------------------------------------------------------------------------ network policy


def test_network_policy_open_by_default() -> None:
    assert sandbox_network_policy(Settings()).mode == "open"


def test_network_policy_allowlist_adds_the_model_proxy_host() -> None:
    settings = Settings(
        sandbox_network="allowlist",
        network_allowlist=["github.com", "*.github.com"],
        model_proxy=True,
        model_proxy_url="http://host.docker.internal:8790",
    )
    policy = sandbox_network_policy(settings)
    assert policy.mode == "allowlist"
    assert policy.allow == ["github.com", "*.github.com", "host.docker.internal:8790"], "its port, not all of the host"
    without_proxy = sandbox_network_policy(settings.model_copy(update={"model_proxy": False}))
    assert without_proxy.allow == ["github.com", "*.github.com"]


def test_a_git_server_of_your_own_is_reachable_and_github_needs_no_exception() -> None:
    """Private addresses are blocked (D-45), but not the one the repositories are on."""
    own = Settings(_env_file=None, github_git_url="https://git.corp.internal")  # pyright: ignore[reportCallIssue]
    assert "git.corp.internal:443" in sandbox_network_policy(own).private_allow
    odd_port = own.model_copy(update={"github_git_url": "https://10.0.0.5:8443/scm"})
    assert "10.0.0.5:8443" in sandbox_network_policy(odd_port).private_allow
    listed = own.model_copy(update={"sandbox_network": "allowlist", "network_allowlist": ["pypi.org"]})
    assert sandbox_network_policy(listed).allow == ["pypi.org", "git.corp.internal:443"]

    github = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert not any("github.com" in target for target in sandbox_network_policy(github).private_allow)
    listed = github.model_copy(update={"sandbox_network": "allowlist", "network_allowlist": ["pypi.org"]})
    assert sandbox_network_policy(listed).allow == ["pypi.org"], "the operator's list decides about github.com"


async def test_runner_passes_the_policy_to_the_sandbox(tmp_path: Path) -> None:
    settings = Settings(sandbox_network="allowlist", network_allowlist=["pypi.org"])
    rig = make(tmp_path, Script(act=write_hello), settings=settings, with_access=False)
    await rig.runner.run(spec())
    network = rig.sandboxes.specs[0].network
    assert network.mode == "allowlist" and network.allow == ["pypi.org"]


# ------------------------------------------------------------------------------------------------ composition


def test_composition_wires_the_model_proxy(tmp_path: Path) -> None:
    settings = Settings(artifacts_dir=tmp_path / "runs", model_proxy=True, model_proxy_bind="127.0.0.1:0")
    runner = build_task_runner(settings, console=False, sandboxes=FakeSandboxProvider())
    assert isinstance(vars(runner)["_model_access"], ModelProxy)
    off = build_task_runner(Settings(artifacts_dir=tmp_path / "runs"), console=False, sandboxes=FakeSandboxProvider())
    assert vars(off)["_model_access"] is None


NATIVE_PROFILE_YAML = """\
name: native
model:
  model: gpt-6-luna
engine: native
native:
  cli: codex
limits:
  max_iterations: 50
  max_budget_usd: 1.0
  max_wall_seconds: 60
"""


async def test_a_native_profile_gets_no_model_grant(tmp_path: Path) -> None:
    """D-42: a native CLI talks to its own service with the user's CLI login; no proxy token is made for it."""
    rig = make(tmp_path, Script(act=write_hello))
    (tmp_path / "profiles" / "native.yaml").write_text(NATIVE_PROFILE_YAML)
    result = await rig.runner.run(spec(profile="native"))
    assert result.status is TaskStatus.succeeded, result.error
    assert rig.access.calls == []
    assert rig.engine.model_endpoints == [None]


def test_allowlist_mode_lets_a_native_cli_reach_its_service() -> None:
    settings = Settings(_env_file=None, sandbox_network="allowlist", model_proxy=True)  # type: ignore[call-arg]
    beats = sandbox_network_policy(settings, ProfileStoreLike.beats())
    native = sandbox_network_policy(settings, ProfileStoreLike.native())
    assert "chatgpt.com" not in beats.allow and "host.docker.internal:8790" in beats.allow
    assert {"chatgpt.com", "auth.openai.com"} <= set(native.allow)
    assert sandbox_network_policy(Settings(_env_file=None), ProfileStoreLike.native()).mode == "open"  # type: ignore[call-arg]


class ProfileStoreLike:
    @staticmethod
    def beats() -> AgentProfile:
        return AgentProfile.model_validate({"name": "b", "model": {"model": "m"}})

    @staticmethod
    def native() -> AgentProfile:
        return AgentProfile.model_validate(
            {"name": "n", "model": {"model": "gpt-6-luna"}, "engine": "native", "native": {"cli": "codex"}}
        )


def test_every_runner_routes_native_profiles_to_the_native_engine() -> None:
    """The worker built its own beats engine, so a native Codex task went to the beats agent, which sent the CLI's
    model name to the model gateway ("The model gateway rejected a request"). Both now use build_engine."""
    from codefactory.agent.native_engine import NativeEngine, ProfileEngines
    from codefactory.runner.composition import build_engine

    engine = build_engine(Settings(_env_file=None, native_logins=True))  # type: ignore[call-arg]
    assert isinstance(engine, ProfileEngines)
    assert isinstance(engine._engines["native"], NativeEngine)  # pyright: ignore[reportPrivateUsage]

    import inspect

    from codefactory.worker import composition as worker_composition

    source = inspect.getsource(worker_composition.build_worker)
    assert "build_engine(settings)" in source and "OpenHandsEngine(" not in source


async def test_native_cli_steps_have_their_own_limits(tmp_path: Path) -> None:
    """Codex works in many small commands: a live run stopped after 12 of them at the question limit of 25."""
    rig = make(tmp_path, Script(act=write_hello))
    (tmp_path / "profiles" / "native.yaml").write_text(
        NATIVE_PROFILE_YAML.replace("max_iterations: 50", "max_iterations: 300")
    )
    await rig.runner.run(spec(profile="native", expect="answer", delivery={"mode": "none"}, checks=[]))
    await rig.runner.run(spec(profile="native"))
    settings = Settings()
    assert [lim.max_iterations for lim in rig.engine.limits] == [
        settings.native_answer_max_iterations,
        settings.native_change_max_iterations,
    ]
    assert settings.native_answer_max_iterations > settings.answer_max_iterations


def test_whoever_makes_the_models_answer_gives_up_before_whoever_waits_for_it() -> None:
    """The agent's client gave up after 300 s, the proxy after 600 s and the bridge after 900 s: an answer that took
    long was thrown away while it was still being written, and asked again from the start."""
    import re
    from pathlib import Path

    from codefactory.acpmodel.bridge import PROMPT_TIMEOUT_S
    from codefactory.acpmodel.client import IDLE_TIMEOUT_QUIET_S, IDLE_TIMEOUT_S
    from codefactory.agent.llm import MODEL_CALL_TIMEOUT_S
    from codefactory.modelproxy.app import SLOT_MAX_AGE_S, UPSTREAM_TIMEOUT

    egress = Path(__file__).parents[3] / "sandbox-image/egress-proxy/proxy.py"
    found = re.search(r"^IDLE_TIMEOUT_S = ([\d.]+)", egress.read_text(), re.M)
    assert found and UPSTREAM_TIMEOUT.read
    # A hung try, and the whole second one.
    assert max(IDLE_TIMEOUT_S, IDLE_TIMEOUT_QUIET_S) + PROMPT_TIMEOUT_S <= UPSTREAM_TIMEOUT.read
    assert UPSTREAM_TIMEOUT.read < MODEL_CALL_TIMEOUT_S < min(SLOT_MAX_AGE_S, float(found[1]))

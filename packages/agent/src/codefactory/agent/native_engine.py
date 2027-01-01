"""The native engine (D-42) and the engine that picks beats or native for each profile.

``NativeEngine`` gives a native profile a ``NativeCodexSession`` over the sandbox's agent-server (only its command and
file API: the CLI is the agent). ``ProfileEngines`` is what the runner holds: it sends each profile to its engine.
"""

from __future__ import annotations

import asyncio
import posixpath
from collections.abc import Awaitable, Callable

from codefactory.agent.native import HOME_ROOT, HostCliLogins, NativeCodexSession, NativeLogins
from codefactory.agent.native_claude import NativeClaudeSession, claude_login
from codefactory.agent.types import AgentEngine, AgentWorkspace, ModelEndpoint, OpenedAgent
from codefactory.contracts import AgentProfile, Limits, SandboxHandle
from codefactory.core import AgentError, ConfigError

WorkspaceFactory = Callable[[SandboxHandle, str], Awaitable[AgentWorkspace]]


def login_home_root(sandbox: SandboxHandle) -> str:
    """Where the CLI's login copy goes. A container: memory (``/dev/shm``). A machine's host sandbox (D-44): the
    task's own 0700 ``home`` folder, which ``destroy`` deletes (a Mac has no ``/dev/shm``; the copy is of the machine's
    own login)."""
    if sandbox.provider == "process":
        return f"{posixpath.dirname(sandbox.root.rstrip('/'))}/home"
    return HOME_ROOT


async def remote_workspace(sandbox: SandboxHandle, workdir: str) -> AgentWorkspace:
    """The sandbox's agent-server as a workspace (commands and files)."""
    from openhands.sdk.workspace.remote.base import RemoteWorkspace

    from codefactory.agent.bounded import bound_client
    from codefactory.agent.openhands_engine import RemoteAgentWorkspace

    key = sandbox.session_key.get_secret_value()
    try:
        remote = bound_client(
            await asyncio.to_thread(RemoteWorkspace, host=sandbox.url, api_key=key, working_dir=workdir)
        )
    except Exception as error:
        raise AgentError(
            "agent_server_unreachable", "Could not reach the agent server in the sandbox.", retryable=True
        ) from error
    return RemoteAgentWorkspace(remote, workdir)


class NativeEngine:
    """``AgentEngine`` for ``engine: native`` profiles: the CLI runs in the sandbox with this machine's CLI login.

    ``enabled`` is ``Settings.native_logins``: off, a native profile is refused before anything is copied."""

    def __init__(
        self,
        *,
        enabled: bool,
        logins: NativeLogins | None = None,
        workspaces: WorkspaceFactory = remote_workspace,
        codex: str = "codex",
    ) -> None:
        self._enabled = enabled
        self._logins = logins or HostCliLogins()
        self._workspaces = workspaces
        self._codex = codex

    async def open(
        self,
        *,
        sandbox: SandboxHandle,
        profile: AgentProfile,
        limits: Limits,
        task_id: str,
        workdir: str,
        model_endpoint: ModelEndpoint | None = None,
    ) -> OpenedAgent:
        native = profile.native
        if native is None:
            raise ConfigError("native_profile_invalid", f"Profile {profile.name!r} has no native section.")
        if native.cli == "claude":
            # D-104: no login to copy. Only a user's own computer can run it: its pass-through holds the credential.
            if model_endpoint is None:
                raise ConfigError(
                    "claude_needs_your_computer",
                    f"Profile {profile.name!r} runs Claude Code with your own login or API key, on your own computer: "
                    "start codefactory up with --use-claude-login or --use-anthropic-key.",
                )
            login = claude_login(
                base_url=model_endpoint.base_url,
                pass_token=model_endpoint.api_key.get_secret_value(),
                auth=getattr(model_endpoint, "auth", "api_key"),
                model=profile.model.model,
            )
            workspace = await self._workspaces(sandbox, workdir)
            claude = NativeClaudeSession(
                workspace=workspace,
                login=login,
                model=profile.model.model,
                effort=native.effort,
                limits=limits,
                home_root=login_home_root(sandbox),
            )
            return OpenedAgent(session=claude, workspace=workspace)
        if not self._enabled:
            raise ConfigError(
                "native_logins_off",
                f"Profile {profile.name!r} runs {native.cli} with this server's CLI login, which is switched off "
                "(CF_NATIVE_LOGINS). Pick another profile, or ask the operator to turn it on.",
            )
        login = await self._logins.login(native.cli, needed_s=limits.max_wall_seconds)
        workspace = await self._workspaces(sandbox, workdir)
        session = NativeCodexSession(
            workspace=workspace,
            login=login,
            model=profile.model.model,
            effort=native.effort,
            limits=limits,
            codex=self._codex,
            home_root=login_home_root(sandbox),
        )
        return OpenedAgent(session=session, workspace=workspace)


class ProfileEngines:
    """``AgentEngine`` that sends a profile to the engine it names (``AgentProfile.engine``)."""

    def __init__(self, *, beats: AgentEngine, native: AgentEngine) -> None:
        self._engines: dict[str, AgentEngine] = {"beats": beats, "native": native}

    async def open(
        self,
        *,
        sandbox: SandboxHandle,
        profile: AgentProfile,
        limits: Limits,
        task_id: str,
        workdir: str,
        model_endpoint: ModelEndpoint | None = None,
    ) -> OpenedAgent:
        return await self._engines[profile.engine].open(
            sandbox=sandbox,
            profile=profile,
            limits=limits,
            task_id=task_id,
            workdir=workdir,
            model_endpoint=model_endpoint,
        )

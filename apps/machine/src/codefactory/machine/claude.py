"""Claude, with this computer's own Claude Code login, as the model of the Beats agent (D-102).

For one task on a ``claude-acp`` profile::

    sandbox -> per-task model proxy (this computer) -> ACP bridge (in this process) -> claude-agent-acp (stdio)

The login stays with Claude Code on this computer: the sandbox gets a token that is good for this task's model and
budget only, on the one port its firewall opens for it. The bridge listens nowhere. Claude runs with no tools, no
settings files and no MCP servers (``codefactory.acpmodel.client``), in an empty folder, with few of the user's
environment variables.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import secrets
import shutil
import socket
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import SecretStr

from codefactory.acpmodel import AcpClient, Bridge, create_app
from codefactory.acpmodel.bridge import MODEL_ALIASES
from codefactory.contracts import AgentProfile, ModelRef
from codefactory.core import ConfigError, Settings, get_logger
from codefactory.machine.config import MachineHome
from codefactory.modelproxy import ClaudeAuth, ClaudeGrant, ClaudePassthrough, ModelProxy, Upstream
from codefactory.modelproxy.grants import Grant
from codefactory.sandbox.host import proxy_bind

log = get_logger(__name__)

CLAUDE_KEY_ENV = "CF_ACP_BRIDGE_KEY"
"""What marks a profile as Claude over ACP (``profiles/claude-acp*.yaml``)."""

CLAUDE_MODELS = frozenset({"acp-default", *MODEL_ALIASES})

# Fixed here: a server names the model, never the program. The folder's package-lock.json names every package under it
# at one version with its checksum (D-106); `npx` took whatever npm had that day.
BRIDGE_FILES = Path(__file__).with_name("claude_bridge")
BRIDGE_ENTRY = Path("node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js")
NEEDED_PROGRAMS = ("node", "npm")
INSTALL_TIMEOUT_S = 600.0

# npm, node and Claude Code get these and no others: the user's shell may hold tokens that are none of their business.
AGENT_ENV_KEPT = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "XDG_CONFIG_HOME",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

_BRIDGE_URL = "http://claude.bridge"  # never resolved: requests go to the app in this process
_EVERY_ADDRESS = frozenset({"0.0.0.0", "::", "[::]"})  # noqa: S104 - what is refused


def uses_claude(profile: AgentProfile) -> bool:
    return (
        profile.engine == "beats"
        and profile.model.api_key_env == CLAUDE_KEY_ENV
        and profile.model.model in CLAUDE_MODELS
    )


def agent_environment(base: Mapping[str, str]) -> dict[str, str]:
    return {name: base[name] for name in AGENT_ENV_KEPT if name in base}


CREDENTIAL_ENV: Mapping[ClaudeAuth, str] = {
    "subscription": "CLAUDE_CODE_OAUTH_TOKEN",
    "api_key": "ANTHROPIC_API_KEY",
}


@dataclass(frozen=True, slots=True)
class ClaudeCredential:
    """What Claude Code as the whole agent (D-104) is billed to. It stays in this process."""

    auth: ClaudeAuth
    secret: SecretStr


@dataclass(frozen=True, slots=True)
class ClaudeCode:
    """The user lets tasks run Claude Code on this computer (D-104): billed to ``credential``, its pass-through on
    ``host``."""

    host: str
    credential: ClaudeCredential


def runs_claude_code(profile: AgentProfile) -> bool:
    return profile.engine == "native" and profile.native is not None and profile.native.cli == "claude"


def credential(auth: ClaudeAuth, environ: Mapping[str, str]) -> ClaudeCredential | None:
    value = environ.get(CREDENTIAL_ENV[auth], "").strip()
    return ClaudeCredential(auth=auth, secret=SecretStr(value)) if value else None


class ClaudeCodeAccess:
    """A ``ModelAccess`` for one task run by Claude Code: its own pass-through, gone when it is revoked."""

    def __init__(self, *, host: str, credential: ClaudeCredential) -> None:
        port = _free_port(host)
        self.sandbox_target = f"host.docker.internal:{port}"
        self._passthrough = ClaudePassthrough(
            credential=credential.secret,
            auth=credential.auth,
            public_base_url=f"http://{self.sandbox_target}",
            host=host,
            port=port,
        )

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> ClaudeGrant:
        return await self._passthrough.grant(task_id=task_id, owner=owner, model=model, budget_usd=budget_usd)

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        await self._passthrough.revoke(task_id)


def bind_host(*, needs_node: bool = True) -> str:
    """The address on this computer that a Docker sandbox reaches as ``host.docker.internal``. Never every address:
    others on the network could try the port. Asks Docker, so call it in a thread."""
    if needs_node and any(shutil.which(name) is None for name in NEEDED_PROGRAMS):
        raise ConfigError(
            "claude_needs_node", "Claude on this computer needs Node.js (node and npm). Install it and try again."
        )
    # Only these matter to it; no settings file or variable of the user's decides where this listens.
    asked = Settings.model_construct(
        sandbox_provider="docker", model_proxy_url="http://host.docker.internal:8790", model_proxy_bind=None
    )
    host = proxy_bind(asked).rpartition(":")[0]
    if host in _EVERY_ADDRESS:
        raise ConfigError(
            "claude_no_private_address",
            "Docker's own address on this computer is not known, so the model for Claude would be open to your "
            "network. Claude with your own login is not available here.",
        )
    return host


async def bridge_command(
    root: Path, environ: Mapping[str, str], *, files: Path = BRIDGE_FILES, npm: str = "npm"
) -> tuple[str, ...]:
    """What runs the Claude bridge, installed under ``root`` the first time. ``npm ci`` installs exactly what the lock
    file lists, checks each package against its checksum, and here runs no package's own scripts. A new lock file gets
    a folder of its own; a folder has its name only when the install in it succeeded."""
    manifest, lock = files / "package.json", files / "package-lock.json"
    folder = root / "claude-bridge" / hashlib.sha256(lock.read_bytes()).hexdigest()[:16]
    command = ("node", str(folder / BRIDGE_ENTRY))
    if (folder / BRIDGE_ENTRY).is_file():
        return command
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix="installing-", dir=folder.parent))
    try:
        shutil.copy(manifest, staging)
        shutil.copy(lock, staging)
        try:
            process = await asyncio.create_subprocess_exec(
                npm, "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund",
                cwd=staging,
                env=agent_environment(environ),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            try:
                async with asyncio.timeout(INSTALL_TIMEOUT_S):
                    _, errors = await process.communicate()
            finally:
                if process.returncode is None:  # timed out or cancelled
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
        except (OSError, TimeoutError) as error:
            raise ConfigError("claude_not_installed", "The Claude bridge could not be installed with npm.") from error
        if process.returncode != 0:
            last = errors.decode("utf-8", "replace").strip().splitlines()[-1:]
            raise ConfigError(
                "claude_not_installed", f"npm could not install the Claude bridge: {' '.join(last)[:300]}"
            )
        with contextlib.suppress(OSError):  # another task installed it meanwhile
            staging.rename(folder)  # noqa: ASYNC240 - one local rename
        if not (folder / BRIDGE_ENTRY).is_file():
            raise ConfigError("claude_not_installed", "The installed Claude bridge is not complete.")
        return command
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _free_port(host: str) -> int:
    with socket.socket() as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


class ClaudeModelAccess:
    """A ``ModelAccess`` for one task: its own Claude session and its own proxy, both gone when it is revoked."""

    def __init__(
        self,
        task_id: str,
        *,
        host: str,
        command: Sequence[str] | None = None,
        environ: Callable[[], Mapping[str, str]] = lambda: os.environ,
    ) -> None:
        self._task_id = task_id
        self._host = host
        self._command = None if command is None else list(command)
        self._environ = environ
        self._port = _free_port(host)
        self._proxy: ModelProxy | None = None
        self._client: AcpClient | None = None
        self._folder: tempfile.TemporaryDirectory[str] | None = None

    @property
    def sandbox_target(self) -> str:
        """The one ``host:port`` of this computer that this task's sandbox may reach for its model."""
        return f"host.docker.internal:{self._port}"

    async def grant(self, *, task_id: str, owner: str, model: ModelRef, budget_usd: float | None) -> Grant:
        if task_id != self._task_id:
            raise ConfigError("wrong_task", "This model access belongs to another task.")
        if self._proxy is not None:
            return await self._proxy.grant(task_id=task_id, owner=owner, model=model, budget_usd=budget_usd)
        key = SecretStr(secrets.token_urlsafe(32))  # between the proxy and the bridge, in this process only
        self._folder = tempfile.TemporaryDirectory(prefix="cf-claude-", ignore_cleanup_errors=True)
        try:
            command = self._command or list(await bridge_command(MachineHome.default().root, self._environ()))
        except ConfigError:
            await self.revoke(task_id)
            raise
        self._client = AcpClient(command, env=agent_environment(self._environ()), cwd=self._folder.name, kind="claude")
        app = create_app(Bridge(self._client), api_key=key.get_secret_value())
        upstream = Upstream(base_url=_BRIDGE_URL, api_key=key)
        self._proxy = ModelProxy(
            public_base_url=f"http://{self.sandbox_target}",
            host=self._host,
            port=self._port,
            upstream_for=lambda _model: upstream,
            transport=httpx.ASGITransport(app=app),
        )
        try:
            await self._client.start()
            return await self._proxy.grant(task_id=task_id, owner=owner, model=model, budget_usd=budget_usd)
        except Exception as error:
            await self.revoke(task_id)
            log.warning("claude_not_started", error=type(error).__name__)
            raise ConfigError(
                "claude_unavailable",
                "Claude did not start on this computer. Check that Node.js works and that you are signed in to "
                "Claude Code (run `claude` once).",
            ) from None

    async def revoke(self, task_id: str, *, api_key: SecretStr | None = None) -> None:
        proxy, self._proxy = self._proxy, None
        client, self._client = self._client, None
        folder, self._folder = self._folder, None
        if proxy is not None:
            with contextlib.suppress(Exception):
                await proxy.close()
        if client is not None:
            await client.aclose()  # the agent stops, with whatever reply it was still making
        if folder is not None:
            folder.cleanup()

"""A minimal Agent Client Protocol (ACP) client: JSON-RPC 2.0 over an agent process's stdin/stdout.

It speaks the parts of ACP v1 a "model over ACP" needs: ``initialize``, ``session/new`` (with a system prompt that
replaces the agent's own and no tools of its own), ``session/prompt``, ``session/cancel`` and ``session/close``. It
collects ``agent_message_chunk`` text and ``usage_update`` cost for each prompt, refuses every permission request and
every client-side capability (files, terminals), so the agent can only answer in text.

Four agents are supported (``AgentKind``):

- ``claude``: Claude Code through claude-agent-acp. Its tools, settings files and MCP servers are turned off per
  session (``_meta.claudeCode.options``) and the system prompt is replaced.
- ``opencode``: OpenCode (``opencode acp``), with free models and any provider the user connected. OpenCode runs its
  own tools without asking the client, so it is locked down by the config it is started with (``OPENCODE_LOCKDOWN``:
  every tool, MCP server, skill and plugin denied, no project config, no Claude Code files, a text-only primary
  agent). Its system prompt cannot be replaced over ACP, so it leads the session's first prompt. The model is chosen
  with ``session/set_config_option``.
- ``codex``: OpenAI's Codex CLI through codex-acp (``@agentclientprotocol/codex-acp``), signed in with the user's
  ChatGPT plan or an API key. It runs in a Codex home of its own (``CODEX_HOME``: the user's sign-in linked in, none of
  their AGENTS.md, MCP servers, skills, plugins or history), with every feature that brings a tool turned off
  (``CODEX_LOCKDOWN``) and the read-only mode, so what is left (``apply_patch``) needs a permission this client never
  grants. Sessions are ephemeral (kept out of Codex's history).
- ``antigravity``: Google's Antigravity CLI (``agy acp``), signed in with the user's Google account. It asks before
  every command, edit and read outside its (empty) working folder, and this client refuses; it runs with an app-data
  folder of its own and without default customizations (``ANTIGRAVITY_FLAGS``).

Codex and Antigravity take the system prompt appended to their own (``systemPrompt`` mode ``append``) and the model
with ``session/set_config_option``; ``name[effort]`` also sets the reasoning effort (``gpt-6-luna[high]``).

Whatever the agent, a reply in which it starts a tool call of its own is cancelled and returned with
``tool_attempt`` set: the model must only write text, and the bridge asks it again to write the call as text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from codefactory.core import get_logger
from codefactory.core.text import parse_json

log = get_logger(__name__)

PROTOCOL_VERSION = 1
READ_LIMIT = 64 * 1024 * 1024
REQUEST_TIMEOUT_S = 120.0
IDLE_TIMEOUT_S = 120.0  # Claude: a reply that gives no sign of life for this long has hung (see SIGNS_OF_LIFE)
IDLE_TIMEOUT_QUIET_S = 240.0  # the other agents may say nothing while the model thinks, so they get longer
IDLE_CHECK_S = 5.0


class StalledError(TimeoutError):
    """The agent sent nothing for the reply for too long."""


# Environment the agent process must not inherit: running inside another Claude Code session would make it a nested
# child of that session, and API keys would bypass the agent's own login.
STRIPPED_ENV_PREFIXES = ("CLAUDE", "ANTHROPIC", "CF_")


class AcpError(Exception):
    """The agent answered with an error, or the connection failed. ``code`` is the JSON-RPC code when there is one;
    ``status`` an HTTP-like status the agent reported (OpenCode: 429 when a free model's limit is reached) and
    ``retry_after_s`` when it said how long to wait."""

    def __init__(
        self, message: str, code: int | None = None, *, status: int | None = None, retry_after_s: float | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after_s = retry_after_s


AgentKind = Literal["claude", "opencode", "codex", "antigravity"]
AGENT_LABELS: dict[AgentKind, str] = {
    "claude": "Claude Code",
    "opencode": "OpenCode",
    "codex": "Codex",
    "antigravity": "Antigravity",
}


def agent_kind(command: Sequence[str]) -> AgentKind:
    """Which agent a command starts, from its program or the package it runs (``npx -y <package>``): OpenCode,
    Codex's adapter, Antigravity's CLI, else Claude Code's adapter."""
    names = [os.path.basename(part) for part in command[:4]]
    program = names[0] if names else ""
    if program.startswith("opencode"):
        return "opencode"
    if program in ("agy", "antigravity") or program.startswith("agy-"):
        return "antigravity"
    if any("codex-acp" in name for name in names):
        return "codex"
    return "claude"


# Claude Code replaces ``@/some/path`` in a prompt with that file's content, by itself and without a tool. Prompts here
# carry text from anywhere (a repository's README, a command's output), so that would hand this computer's files to
# whoever wrote the text. Two locks, each enough alone (evals/bridge checks both against the real CLI): attachments
# off, and no path readable.
CLAUDE_SWITCHES = {"CLAUDE_CODE_DISABLE_ATTACHMENTS": "1"}
# Current models leave the text of their thinking out, and the adapter then says nothing until the reply begins: on a
# demanding step (planning a whole project) a working model was taken for a hung one after two minutes, every time.
# These messages of the model's own stream arrive about once a second meanwhile. Only that they came is looked at.
SIGNS_OF_LIFE = [{"type": "stream_event"}, {"type": "system", "subtype": "thinking_tokens"}]
CLAUDE_LOCKDOWN: dict[str, Any] = {
    "permissions": {"deny": ["Read(//**)", "Read(~/**)", "Edit(//**)", "Bash", "WebFetch"]}
}

# The text-only primary agent OpenCode sessions use (selected with the "mode" config option).
OPENCODE_AGENT = "cf-model"
# OpenCode's config for a model endpoint: nothing it can run, read or reach on this machine. ``integration.use`` is
# not denied: OpenCode's free models come through an integration.
OPENCODE_LOCKDOWN: dict[str, Any] = {
    "$schema": "https://opencode.ai/config.json",
    "policies": [
        {"action": action, "resource": "*", "effect": "deny"}
        for action in ("tool.use", "mcp.use", "skill.use", "plugin.use", "websearch.use")
    ],
    "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
    "agents": {
        OPENCODE_AGENT: {
            "mode": "primary",
            "description": "A text-only model endpoint",
            "system": (
                "You are a text-only model endpoint. You have no tools and cannot run, read or fetch anything. "
                "Answer in plain text, following the instructions in the first message exactly."
            ),
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        }
    },
    "default_agent": OPENCODE_AGENT,
    "share": "disabled",
    "snapshots": False,
    "lsp": False,
    "formatter": False,
    "instructions": [],
    "warming": False,
}
_OPENCODE_SWITCHES = {
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",  # never read ~/.claude (CLAUDE.md, skills) into these sessions
    "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
}
# The user's own OpenCode settings stay out (their config could re-enable tools); a Zen/Go API key may come in.
_OPENCODE_KEPT = ("OPENCODE_API_KEY",)

# Codex (codex-acp): every feature that brings a tool, reaches out or reads the user's own setup, off. The shell goes
# with ``shell_tool`` and ``unified_exec``; ``apply_patch`` cannot be turned off, but the read-only mode makes it ask
# for a permission, which this client refuses. Merged into each session's config (codex-acp's CODEX_CONFIG).
CODEX_LOCKDOWN: dict[str, Any] = {
    "features": {
        name: False
        for name in (
            "shell_tool",
            "unified_exec",
            "shell_snapshot",
            "view_image",
            "image_generation",
            "browser_use",
            "browser_use_external",
            "in_app_browser",
            "computer_use",
            "multi_agent",
            "goals",
            "apps",
            "plugins",
            "remote_plugin",
            "hooks",
            "memories",
            "skill_mcp_dependency_install",
            "sleep_tool",
            "tool_suggest",
            "workspace_dependencies",
            "external_agent_memory_import",
        )
    },
    "web_search": "disabled",
    "project_doc_max_bytes": 0,
    "mcp_servers": {},
    "history": {"persistence": "none"},
}
CODEX_MODE = "read-only"
# The user's own Codex settings stay out (CODEX_HOME, a CODEX_CONFIG of theirs); an API key may come in.
_CODEX_KEPT = ("CODEX_API_KEY", "CODEX_PATH")
# Antigravity (agy acp): an app-data folder of its own (its conversations stay out of the user's), no default
# customizations (skills, rules), no telemetry. Added to the command when it does not set them.
ANTIGRAVITY_FLAGS = (
    ("--app-data-dir", "cf-acpmodel"),
    ("--include-default-customizations", "false"),
    ("--disable-telemetry", "true"),
)
ANTIGRAVITY_MODE = "default"  # ask before edits, commands and reads outside the workspace: this client refuses
# The mode each configured agent's sessions use, and the option that holds the reasoning effort.
_CONFIGURED_MODE: dict[AgentKind, str] = {"codex": CODEX_MODE, "antigravity": ANTIGRAVITY_MODE}
# Codex's model uses only its own function tools unless told plainly that the listed tools are not among them: it
# answered "no terminal tool is available" to the bare protocol, and wrote the <tool_call> block once told this.
HARNESS_TOOLS_NOTE = (
    "# The harness tools\n\n"
    "The tools listed in these instructions are not your own function tools. They are harness tools: you call one by "
    "writing a <tool_call> block as text in your reply, and the harness runs it and sends you the result. A listed "
    "tool is always available this way, so never say it is not, and never use a function tool of your own instead."
)
_MODEL_SPEC = re.compile(r"^(?P<model>[^\[\]]+?)(?:\[(?P<effort>[A-Za-z0-9_-]+)\])?$")


def split_model(spec: str) -> tuple[str, str | None]:
    """``gpt-6-luna[high]`` as (``gpt-6-luna``, ``high``); a plain name has no effort."""
    match = _MODEL_SPEC.match(spec.strip())
    if match is None:
        return spec, None
    return match["model"], match["effort"]


def default_codex_home() -> Path:
    """Where the bridge keeps its own Codex home (CF_ACP_CODEX_HOME, else ~/.cache/codefactory/acp-codex-home)."""
    configured = os.environ.get("CF_ACP_CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".cache" / "codefactory" / "acp-codex-home"


def prepare_codex_home(home: Path, source: Mapping[str, str] | None = None) -> Path:
    """The bridge's Codex home: the user's sign-in (``auth.json`` of their CODEX_HOME, else ~/.codex) linked in, so
    a token Codex refreshes is the user's own, and nothing else of theirs. Returns ``home``."""
    env = os.environ if source is None else source
    user_home = Path(env.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    link, auth = home / "auth.json", user_home / "auth.json"
    if auth.resolve() != home.resolve() / "auth.json" and auth.exists():
        if link.is_symlink() and link.resolve() == auth.resolve():
            return home
        if link.is_symlink() or not link.exists():
            link.unlink(missing_ok=True)
            link.symlink_to(auth)
    return home


def with_antigravity_flags(command: Sequence[str]) -> list[str]:
    """``agy acp`` with ANTIGRAVITY_FLAGS the command does not already set."""
    result = list(command)
    for flag, value in ANTIGRAVITY_FLAGS:
        if not any(part == flag or part.startswith(flag + "=") for part in result):
            result.append(f"{flag}={value}")
    return result


@dataclass(slots=True)
class PromptOutcome:
    text: str
    stop_reason: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_read_tokens: int = 0
    cached_write_tokens: int = 0
    cost_usd: float | None = None
    model: str | None = None
    cut_short: bool = False  # the reply ran past its ReplyLimits and was cancelled; ``text`` is its first part
    tool_attempt: str | None = None  # the agent started a tool call of its own (this name): cancelled, not run


@dataclass(slots=True)
class _Collector:
    chunks: list[str] = field(default_factory=lambda: [])
    cost_total: float | None = None
    model: str | None = None
    limits: ReplyLimits | None = None
    chars: int = 0
    closes: int = 0
    opens: int = 0
    tail: str = ""
    invented: bool = False  # the reply began writing a tool result itself (see protocol.INVENTED_RESULT)
    stopped: bool = False  # the reply ran past its limits and was cancelled
    tool_attempt: str | None = None  # the agent started a tool call of its own: the reply was cancelled
    last_update: float = field(default_factory=time.monotonic)  # when the agent last sent anything for this reply


# Opening and closing tags of a tool call in either markup the bridge understands.
_CALL_OPEN = ("<tool_call>", "<invoke")
_CALL_CLOSE = ("</tool_call>", "</invoke>")
# A line that starts a tool result: a reply that writes one is inventing results (coding eval C11), so it is stopped.
_INVENTED_RESULT = "\n[tool_result"


@dataclass(frozen=True, slots=True)
class ReplyLimits:
    """When to cut a reply short (harness eval: one reply repeated the same command 146 times, 42k tokens, 269 s).
    The reply is cancelled once it holds more than ``max_calls`` complete tool calls or ``max_chars`` characters, or
    once it starts writing a tool result itself; the part before is kept."""

    max_calls: int = 8
    max_chars: int = 60_000


def agent_env(
    base: Mapping[str, str] | None = None, kind: AgentKind = "claude", *, codex_home: Path | None = None
) -> dict[str, str]:
    """The agent's environment: no Claude, Anthropic or Code Factory variables, and no claude.ai connectors (they
    would add the user's own MCP tools, and ~17k tokens of their definitions, from the second turn on). For OpenCode:
    none of the user's own OpenCode settings, and the lockdown config. For Codex: the bridge's own Codex home, the
    lockdown config and the read-only mode."""
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if not k.startswith(STRIPPED_ENV_PREFIXES)}
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    if kind == "claude":
        env.update(CLAUDE_SWITCHES)
    elif kind == "opencode":
        env = {k: v for k, v in env.items() if not k.startswith("OPENCODE_") or k in _OPENCODE_KEPT}
        env.update(_OPENCODE_SWITCHES)
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(OPENCODE_LOCKDOWN)
    elif kind == "codex":
        env = {k: v for k, v in env.items() if not k.startswith("CODEX_") or k in _CODEX_KEPT}
        env["CODEX_HOME"] = str(codex_home or default_codex_home())
        env["CODEX_CONFIG"] = json.dumps(CODEX_LOCKDOWN)
        env["INITIAL_AGENT_MODE"] = CODEX_MODE
        env["NO_BROWSER"] = "1"  # never open a browser to sign in from the bridge
        env.pop("APP_SERVER_LOGS", None)
    return env


class AcpClient:
    """One agent process. Safe for concurrent prompts on different sessions."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        kind: AgentKind | None = None,
        codex_home: Path | None = None,
    ) -> None:
        self.kind: AgentKind = kind or agent_kind(command)
        self._command = with_antigravity_flags(command) if self.kind == "antigravity" else list(command)
        self._codex_home = (codex_home or default_codex_home()) if self.kind == "codex" else None
        self._auth_source = dict(os.environ if env is None else env)
        self._env = agent_env(env, self.kind, codex_home=self._codex_home)
        self._first_prompt: dict[str, str] = {}  # OpenCode: the system prompt, sent ahead of a session's first prompt
        self._session_model: dict[str, str] = {}  # Codex, Antigravity: the model each session was set to
        self._first_note: set[str] = set()  # Codex sessions whose first prompt still gets HARNESS_TOOLS_NOTE
        # An empty folder: an agent takes the folder it starts in for its workspace, and may read a workspace without
        # asking. Started from the server's own folder, that would be its code and its .env.
        self._cwd = cwd or tempfile.mkdtemp(prefix="cf-acp-agent-")
        if os.sep in self._command[0]:
            self._command[0] = os.path.abspath(self._command[0])
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._collectors: dict[str, _Collector] = {}
        self.idle_timeout_s = IDLE_TIMEOUT_S if self.kind == "claude" else IDLE_TIMEOUT_QUIET_S
        self._session_cost: dict[str, float] = {}
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self.agent_info: dict[str, Any] = {}
        self.accepts_images = False  # the agent takes image blocks in a prompt (initialize: promptCapabilities.image)

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        async with self._start_lock:
            if self.alive:
                return
            await self._close_process()
            if self._codex_home is not None:
                await asyncio.to_thread(prepare_codex_home, self._codex_home, self._auth_source)
            self._proc = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env,
                cwd=self._cwd,
                limit=READ_LIMIT,
            )
            self._reader = asyncio.create_task(self._read_loop(self._proc))
            self._stderr = asyncio.create_task(self._drain_stderr(self._proc))
            result = await self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                    "clientInfo": {"name": "codefactory-acpmodel", "version": "0.1.0"},
                },
            )
            self.agent_info = cast(dict[str, Any], result.get("agentInfo") or {})
            capabilities = cast(dict[str, Any], result.get("agentCapabilities") or {})
            prompt_caps = cast(dict[str, Any], capabilities.get("promptCapabilities") or {})
            self.accepts_images = bool(prompt_caps.get("image"))
            log.info("acp agent started", agent=self.agent_info.get("name"), version=self.agent_info.get("version"))

    async def aclose(self) -> None:
        async with self._start_lock:
            await self._close_process()

    async def _close_process(self) -> None:
        proc, self._proc = self._proc, None
        for task in (self._reader, self._stderr):
            if task is not None:
                task.cancel()
        self._reader = self._stderr = None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        self._fail_pending(AcpError("the ACP agent process stopped"))
        self._collectors.clear()
        self._session_cost.clear()
        self._session_model.clear()
        self._first_note.clear()

    def _fail_pending(self, error: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise AcpError("the ACP agent process is not running")
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        async with self._write_lock:
            proc.stdin.write(data)
            await proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any], *, timeout_s: float | None = REQUEST_TIMEOUT_S) -> Any:
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout_s)
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        while line := await proc.stderr.readline():
            log.debug("acp agent stderr", line=line.decode(errors="replace").rstrip()[:500])

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stdout is None:
            return
        try:
            while line := await proc.stdout.readline():
                try:
                    message = parse_json(line)
                except ValueError:
                    log.warning("acp agent wrote a line that is not JSON")
                    continue
                if isinstance(message, dict):
                    await self._dispatch(cast(dict[str, Any], message))
        finally:
            self._fail_pending(AcpError("the ACP agent process closed its output"))

    async def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if method is None:
            future = self._pending.get(cast(int, message.get("id")))
            if future is None or future.done():
                return
            if "error" in message:
                error = cast(dict[str, Any], message["error"] or {})
                data = cast(dict[str, Any], error.get("data") if isinstance(error.get("data"), dict) else {})
                status, retry_ms = data.get("status"), data.get("retryAfterMs")
                future.set_exception(
                    AcpError(
                        str(error.get("message", "ACP error")),
                        cast(int | None, error.get("code")),
                        status=status if isinstance(status, int) else None,
                        retry_after_s=retry_ms / 1000 if isinstance(retry_ms, int | float) else None,
                    )
                )
            else:
                future.set_result(message.get("result") or {})
            return
        params = cast(dict[str, Any], message.get("params") or {})
        if method == "session/update":
            self._on_update(params)
        elif method == "_claude/sdkMessage":
            collector = self._collectors.get(str(params.get("sessionId", "")))
            if collector is not None:
                collector.last_update = time.monotonic()
        if "id" in message:  # a request from the agent to us
            await self._answer_agent_request(message["id"], str(method), params)

    async def _answer_agent_request(self, request_id: object, method: str, params: dict[str, Any]) -> None:
        if method == "session/request_permission":
            # This client grants nothing: the model's only actions are the tool calls it writes as text.
            result: dict[str, Any] = {"outcome": {"outcome": "cancelled"}}
            await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})
            log.warning("acp agent asked for a permission; refused", session=params.get("sessionId"))
            return
        await self._send(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"{method} is not supported"}}
        )

    def _on_update(self, params: dict[str, Any]) -> None:
        session_id = str(params.get("sessionId", ""))
        update = cast(dict[str, Any], params.get("update") or {})
        collector = self._collectors.get(session_id)
        if collector is not None:
            collector.last_update = time.monotonic()
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            cost = cast(dict[str, Any], update.get("cost") or {})
            amount = cost.get("amount")
            if isinstance(amount, int | float):
                self._session_cost[session_id] = float(amount)
            meta = cast(dict[str, Any], update.get("_meta") or {})
            if collector is not None and isinstance(meta.get("_claude/model"), str):
                collector.model = cast(str, meta["_claude/model"])
            return
        if collector is None:
            if kind in ("tool_call", "tool_call_update"):
                # No prompt is running, so no reply to fail: stop the tool and say so.
                name = update.get("name") or update.get("title") or update.get("kind") or "a tool"
                asyncio.get_running_loop().create_task(self._cancel_quietly(session_id))
                log.warning("acp agent started a tool call between prompts; cancelled", tool=str(name)[:80])
            return
        if kind in ("tool_call", "tool_call_update") and collector.tool_attempt is None:
            # The model must only write text; an agent that runs a tool of its own is stopped (OpenCode runs tools
            # without asking the client, so this is the last line behind its lockdown config).
            name = update.get("name") or update.get("title") or update.get("kind") or "a tool"
            collector.tool_attempt = str(name)[:80]
            collector.stopped = True
            asyncio.get_running_loop().create_task(self._cancel_quietly(session_id))
            log.warning("acp agent started a tool call of its own; reply cancelled", tool=collector.tool_attempt)
            return
        if kind == "agent_message_chunk":
            content = cast(dict[str, Any], update.get("content") or {})
            if content.get("type") == "text" and not collector.stopped:
                chunk = str(content.get("text", ""))
                collector.chunks.append(chunk)
                if self._past_limits(collector, chunk):
                    collector.stopped = True
                    asyncio.get_running_loop().create_task(self._cancel_quietly(session_id))

    @staticmethod
    def _past_limits(collector: _Collector, chunk: str) -> bool:
        limits = collector.limits
        if limits is None:
            return False
        before = collector.tail if collector.chars else "\n"  # the reply's start counts as a line start
        window = before + chunk
        collector.closes += sum(window.count(t) - before.count(t) for t in _CALL_CLOSE)
        collector.opens += sum(window.count(t) - before.count(t) for t in _CALL_OPEN)
        if collector.opens <= collector.closes and window.count(_INVENTED_RESULT) > before.count(_INVENTED_RESULT):
            collector.invented = True
        collector.tail = window[-16:]
        collector.chars += len(chunk)
        return collector.invented or collector.closes > limits.max_calls or collector.chars > limits.max_chars

    async def _cancel_quietly(self, session_id: str) -> None:
        with contextlib.suppress(AcpError, OSError):
            await self.notify("session/cancel", {"sessionId": session_id})
        log.warning("acp reply cut short: past its limits", session=session_id)

    async def new_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
        await self.start()
        if self.kind == "opencode":
            return await self._new_opencode_session(cwd=cwd, system_prompt=system_prompt, model=model)
        if self.kind in ("codex", "antigravity"):
            return await self._new_configured_session(cwd=cwd, system_prompt=system_prompt, model=model)
        # No tools, no settings files, and only the MCP servers given here (none): the model can act only through
        # the tool calls it writes as text.
        options: dict[str, Any] = {
            "tools": [],
            "settingSources": [],
            "strictMcpConfig": True,
            "settings": CLAUDE_LOCKDOWN,
        }
        if model:
            options["model"] = model
        result = await self.request(
            "session/new",
            {
                "cwd": cwd,
                "mcpServers": [],
                "systemPrompt": {"mode": "override", "content": [{"type": "text", "text": system_prompt}]},
                "_meta": {"claudeCode": {"options": options, "emitRawSDKMessages": SIGNS_OF_LIFE}},
            },
        )
        session_id = str(result["sessionId"])
        self._session_cost[session_id] = 0.0
        return session_id

    async def _new_opencode_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
        result = await self.request("session/new", {"cwd": cwd, "mcpServers": []})
        session_id = str(result["sessionId"])
        wanted = [("mode", None, OPENCODE_AGENT), *([("model", None, model)] if model else [])]
        await self._set_options(session_id, result, wanted)
        self._first_prompt[session_id] = system_prompt
        self._session_cost[session_id] = 0.0
        return session_id

    async def _new_configured_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
        """A Codex or Antigravity session: the system prompt appended to the agent's own, its locked-down mode, and
        the model (``name[effort]`` also sets the reasoning effort)."""
        params: dict[str, Any] = {
            "cwd": cwd,
            "mcpServers": [],
            "systemPrompt": {
                "mode": "append",
                "content": [{"type": "text", "text": f"{HARNESS_TOOLS_NOTE}\n\n{system_prompt}"}],
            },
        }
        if self.kind == "codex":
            params["_meta"] = {"codex": {"ephemeral": True}}  # kept out of Codex's history
        result = await self.request("session/new", params)
        session_id = str(result["sessionId"])
        wanted: list[tuple[str, str | None, str]] = [("mode", None, _CONFIGURED_MODE[self.kind])]
        if model:
            name, effort = split_model(model)
            wanted.append(("model", None, name))
            if effort:
                wanted.append(("", "thought_level", effort))
        await self._set_options(session_id, result, wanted)
        if model:
            self._session_model[session_id] = model
        if self.kind == "codex":
            self._first_note.add(session_id)  # in the developer instructions alone, Codex's model ignored it
        self._session_cost[session_id] = 0.0
        return session_id

    async def _set_options(
        self, session_id: str, result: Mapping[str, Any], wanted: Sequence[tuple[str, str | None, str]]
    ) -> None:
        """Set session config options: (option id, or "" to find it by ``category``; category; value). A value the
        agent does not offer closes the session and fails with what it does offer."""
        found = [
            cast(dict[str, Any], o)
            for o in cast(list[object], result.get("configOptions") or [])
            if isinstance(o, dict)
        ]
        for config_id, category, value in wanted:
            option = next(
                (o for o in found if (o.get("id") == config_id if config_id else o.get("category") == category)), None
            )
            values = [str(v.get("value")) for v in cast(list[dict[str, Any]], (option or {}).get("options") or [])]
            if option is None or value not in values:
                await self.close_session(session_id)
                label = AGENT_LABELS[self.kind]
                what = {"mode": "agent" if self.kind == "opencode" else "mode", "model": "model"}.get(
                    config_id, "reasoning effort"
                )
                raise AcpError(f"{label} has no {what} {value!r}; available: {', '.join(values) or 'none'}")
            if option.get("currentValue") != value:
                await self.request(
                    "session/set_config_option", {"sessionId": session_id, "configId": option.get("id"), "value": value}
                )

    async def prompt(
        self,
        session_id: str,
        text: str | list[dict[str, Any]],
        *,
        timeout_s: float,
        limits: ReplyLimits | None = None,
    ) -> PromptOutcome:
        """One turn. ``text`` is the prompt, or ACP content blocks (text and images)."""
        blocks: list[dict[str, Any]] = [{"type": "text", "text": text}] if isinstance(text, str) else list(text)
        system = self._first_prompt.pop(session_id, None)
        if system:
            head = f"[system]\n{system}\n\n"
            if blocks and blocks[0].get("type") == "text":
                blocks[0] = {**blocks[0], "text": head + str(blocks[0].get("text", ""))}
            else:
                blocks.insert(0, {"type": "text", "text": head})
        if session_id in self._first_note:
            self._first_note.discard(session_id)
            blocks.append({"type": "text", "text": f"\n\n[harness]\n{HARNESS_TOOLS_NOTE}"})
        collector = _Collector(limits=limits)
        self._collectors[session_id] = collector
        cost_before = self._session_cost.get(session_id, 0.0)
        try:
            try:
                result = await self._prompt_watched(session_id, blocks, collector, timeout_s=timeout_s)
            except (TimeoutError, asyncio.CancelledError):  # given up, or nobody waits for it any more
                with contextlib.suppress(AcpError, OSError):
                    await self.notify("session/cancel", {"sessionId": session_id})
                raise
            usage = cast(dict[str, Any], result.get("usage") or {})
            cost_after = self._session_cost.get(session_id)
            return PromptOutcome(
                text="".join(collector.chunks),
                stop_reason=str(result.get("stopReason", "")),
                cut_short=collector.stopped,
                input_tokens=int(usage.get("inputTokens") or 0),
                output_tokens=int(usage.get("outputTokens") or 0),
                cached_read_tokens=int(usage.get("cachedReadTokens") or 0),
                cached_write_tokens=int(usage.get("cachedWriteTokens") or 0),
                cost_usd=(cost_after - cost_before) if cost_after is not None else None,
                model=collector.model or self._session_model.get(session_id),
                tool_attempt=collector.tool_attempt,
            )
        finally:
            self._collectors.pop(session_id, None)

    async def _prompt_watched(
        self, session_id: str, blocks: list[dict[str, Any]], collector: _Collector, *, timeout_s: float
    ) -> Any:
        """``session/prompt``, given up (``StalledError``) when the agent sends nothing for ``idle_timeout_s``: a reply
        that streams nothing for that long has hung (one hung about 3 minutes, three times in a row, before failing)."""
        request = asyncio.ensure_future(
            self.request("session/prompt", {"sessionId": session_id, "prompt": blocks}, timeout_s=timeout_s)
        )
        try:
            while True:
                done, _ = await asyncio.wait({request}, timeout=min(IDLE_CHECK_S, self.idle_timeout_s))
                if done:
                    return request.result()
                if time.monotonic() - collector.last_update > self.idle_timeout_s:
                    raise StalledError(f"no reply for {int(self.idle_timeout_s)} s")
        finally:
            if not request.done():
                request.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await request

    async def close_session(self, session_id: str) -> None:
        self._session_cost.pop(session_id, None)
        self._first_prompt.pop(session_id, None)
        self._session_model.pop(session_id, None)
        self._first_note.discard(session_id)
        if not self.alive:
            return
        try:
            await self.request("session/close", {"sessionId": session_id}, timeout_s=15)
        except (AcpError, TimeoutError) as error:
            log.debug("acp session/close failed", session=session_id, error=str(error))

"""A minimal Agent Client Protocol (ACP) client: JSON-RPC 2.0 over an agent process's stdin/stdout.

It speaks the parts of ACP v1 a "model over ACP" needs: ``initialize``, ``session/new`` (with a system prompt that
replaces the agent's own and no tools of its own), ``session/prompt``, ``session/cancel`` and ``session/close``. It
collects ``agent_message_chunk`` text and ``usage_update`` cost for each prompt, refuses every permission request and
every client-side capability (files, terminals), so the agent can only answer in text.

Two agents are supported (``AgentKind``):

- ``claude``: Claude Code through claude-agent-acp. Its tools, settings files and MCP servers are turned off per
  session (``_meta.claudeCode.options``) and the system prompt is replaced.
- ``opencode``: OpenCode (``opencode acp``), with free models and any provider the user connected. OpenCode runs its
  own tools without asking the client, so it is locked down by the config it is started with (``OPENCODE_LOCKDOWN``:
  every tool, MCP server, skill and plugin denied, no project config, no Claude Code files, a text-only primary
  agent). Its system prompt cannot be replaced over ACP, so it leads the session's first prompt. The model is chosen
  with ``session/set_config_option``.

Whatever the agent, a reply in which it starts a tool call of its own is cancelled and fails: the model must only
write text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from codefactory.core import get_logger

log = get_logger(__name__)

PROTOCOL_VERSION = 1
READ_LIMIT = 64 * 1024 * 1024
REQUEST_TIMEOUT_S = 120.0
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


AgentKind = Literal["claude", "opencode"]


def agent_kind(command: Sequence[str]) -> AgentKind:
    """Which agent a command starts: ``opencode`` when the program is OpenCode, else Claude Code's adapter."""
    program = os.path.basename(command[0]) if command else ""
    return "opencode" if program.startswith("opencode") else "claude"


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


def agent_env(base: Mapping[str, str] | None = None, kind: AgentKind = "claude") -> dict[str, str]:
    """The agent's environment: no Claude, Anthropic or Code Factory variables, and no claude.ai connectors (they
    would add the user's own MCP tools, and ~17k tokens of their definitions, from the second turn on). For OpenCode:
    none of the user's own OpenCode settings, and the lockdown config."""
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if not k.startswith(STRIPPED_ENV_PREFIXES)}
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    if kind == "opencode":
        env = {k: v for k, v in env.items() if not k.startswith("OPENCODE_") or k in _OPENCODE_KEPT}
        env.update(_OPENCODE_SWITCHES)
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(OPENCODE_LOCKDOWN)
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
    ) -> None:
        self._command = list(command)
        self.kind: AgentKind = kind or agent_kind(self._command)
        self._env = agent_env(env, self.kind)
        self._first_prompt: dict[str, str] = {}  # OpenCode: the system prompt, sent ahead of a session's first prompt
        self._cwd = cwd
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._collectors: dict[str, _Collector] = {}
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
                    message = json.loads(line)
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
        # No tools, no settings files, and only the MCP servers given here (none): the model can act only through
        # the tool calls it writes as text.
        options: dict[str, Any] = {"tools": [], "settingSources": [], "strictMcpConfig": True}
        if model:
            options["model"] = model
        result = await self.request(
            "session/new",
            {
                "cwd": cwd,
                "mcpServers": [],
                "systemPrompt": {"mode": "override", "content": [{"type": "text", "text": system_prompt}]},
                "_meta": {"claudeCode": {"options": options}},
            },
        )
        session_id = str(result["sessionId"])
        self._session_cost[session_id] = 0.0
        return session_id

    async def _new_opencode_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
        result = await self.request("session/new", {"cwd": cwd, "mcpServers": []})
        session_id = str(result["sessionId"])
        options = {
            str(o.get("id")): o
            for o in cast(list[object], result.get("configOptions") or [])
            if isinstance(o, dict)
            for o in [cast(dict[str, Any], o)]
        }
        wanted = {"mode": OPENCODE_AGENT, **({"model": model} if model else {})}
        for config_id, value in wanted.items():
            option = options.get(config_id)
            values = [str(v.get("value")) for v in cast(list[dict[str, Any]], (option or {}).get("options") or [])]
            if option is None or value not in values:
                await self.close_session(session_id)
                what = "agent" if config_id == "mode" else "model"
                raise AcpError(f"OpenCode has no {what} {value!r}; available: {', '.join(values) or 'none'}")
            if option.get("currentValue") != value:
                await self.request(
                    "session/set_config_option", {"sessionId": session_id, "configId": config_id, "value": value}
                )
        self._first_prompt[session_id] = system_prompt
        self._session_cost[session_id] = 0.0
        return session_id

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
        collector = _Collector(limits=limits)
        self._collectors[session_id] = collector
        cost_before = self._session_cost.get(session_id, 0.0)
        try:
            try:
                result = await self.request(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": blocks},
                    timeout_s=timeout_s,
                )
            except TimeoutError:
                with contextlib.suppress(AcpError):
                    await self.notify("session/cancel", {"sessionId": session_id})
                raise
            if collector.tool_attempt is not None:
                raise AcpError(f"the ACP agent started a tool call of its own ({collector.tool_attempt}); refused")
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
                model=collector.model,
            )
        finally:
            self._collectors.pop(session_id, None)

    async def close_session(self, session_id: str) -> None:
        self._session_cost.pop(session_id, None)
        self._first_prompt.pop(session_id, None)
        if not self.alive:
            return
        try:
            await self.request("session/close", {"sessionId": session_id}, timeout_s=15)
        except (AcpError, TimeoutError) as error:
            log.debug("acp session/close failed", session=session_id, error=str(error))

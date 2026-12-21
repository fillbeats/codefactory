"""A minimal Agent Client Protocol (ACP) client: JSON-RPC 2.0 over an agent process's stdin/stdout.

It speaks the parts of ACP v1 a "model over ACP" needs: ``initialize``, ``session/new`` (with a system prompt that
replaces the agent's own and no tools of its own), ``session/prompt``, ``session/cancel`` and ``session/close``. It
collects ``agent_message_chunk`` text and ``usage_update`` cost for each prompt, refuses every permission request and
every client-side capability (files, terminals), so the agent can only answer in text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from codefactory.core import get_logger

log = get_logger(__name__)

PROTOCOL_VERSION = 1
READ_LIMIT = 64 * 1024 * 1024
REQUEST_TIMEOUT_S = 120.0
# Environment the agent process must not inherit: running inside another Claude Code session would make it a nested
# child of that session, and API keys would bypass the agent's own login.
STRIPPED_ENV_PREFIXES = ("CLAUDE", "ANTHROPIC", "CF_")


class AcpError(Exception):
    """The agent answered with an error, or the connection failed. ``code`` is the JSON-RPC code when there is one."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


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
    tail: str = ""
    stopped: bool = False  # the reply ran past its limits and was cancelled


# Closing tags of a tool call in either markup the bridge understands.
_CALL_CLOSE = ("</tool_call>", "</invoke>")


@dataclass(frozen=True, slots=True)
class ReplyLimits:
    """When to cut a reply short (harness eval: one reply repeated the same command 146 times, 42k tokens, 269 s).
    The reply is cancelled once it holds more than ``max_calls`` complete tool calls or ``max_chars`` characters; the
    complete part is kept."""

    max_calls: int = 8
    max_chars: int = 60_000


def agent_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The agent's environment: no Claude, Anthropic or Code Factory variables, and no claude.ai connectors (they
    would add the user's own MCP tools, and ~17k tokens of their definitions, from the second turn on)."""
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if not k.startswith(STRIPPED_ENV_PREFIXES)}
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    return env


class AcpClient:
    """One agent process. Safe for concurrent prompts on different sessions."""

    def __init__(self, command: Sequence[str], *, env: Mapping[str, str] | None = None, cwd: str | None = None) -> None:
        self._command = list(command)
        self._env = agent_env(env)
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
                future.set_exception(
                    AcpError(str(error.get("message", "ACP error")), cast(int | None, error.get("code")))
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
        window = collector.tail + chunk
        collector.closes += sum(window.count(t) - collector.tail.count(t) for t in _CALL_CLOSE)
        collector.tail = window[-16:]
        collector.chars += len(chunk)
        return collector.closes > limits.max_calls or collector.chars > limits.max_chars

    async def _cancel_quietly(self, session_id: str) -> None:
        with contextlib.suppress(AcpError, OSError):
            await self.notify("session/cancel", {"sessionId": session_id})
        log.warning("acp reply cut short: past its limits", session=session_id)

    async def new_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
        await self.start()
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

    async def prompt(
        self, session_id: str, text: str, *, timeout_s: float, limits: ReplyLimits | None = None
    ) -> PromptOutcome:
        collector = _Collector(limits=limits)
        self._collectors[session_id] = collector
        cost_before = self._session_cost.get(session_id, 0.0)
        try:
            try:
                result = await self.request(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
                    timeout_s=timeout_s,
                )
            except TimeoutError:
                with contextlib.suppress(AcpError):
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
                model=collector.model,
            )
        finally:
            self._collectors.pop(session_id, None)

    async def close_session(self, session_id: str) -> None:
        self._session_cost.pop(session_id, None)
        if not self.alive:
            return
        try:
            await self.request("session/close", {"sessionId": session_id}, timeout_s=15)
        except (AcpError, TimeoutError) as error:
            log.debug("acp session/close failed", session=session_id, error=str(error))

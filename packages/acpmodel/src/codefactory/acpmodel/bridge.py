"""Chat completions answered by an ACP agent, with one ACP session per conversation.

The coding agent re-sends its whole history on every step. The bridge remembers which ACP session produced each
reply (by a fingerprint of the history up to and including that reply), so the next step sends the session only
the new messages (tool results, user messages). A history that matches no session (the first step, a condensed
history, a different conversation) starts a new session with the whole transcript.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

from codefactory.acpmodel.client import AcpError, PromptOutcome, ReplyLimits
from codefactory.acpmodel.protocol import (
    ParsedReply,
    correction,
    fingerprint,
    harness_note,
    images_of,
    parse_reply,
    plain,
    prompt_blocks,
    render,
    render_all,
    system_prompt,
)
from codefactory.core import get_logger

log = get_logger(__name__)

MAX_SESSIONS = 32
MAX_CORRECTIONS = 2
PROMPT_TIMEOUT_S = 900.0


class AcpBackend(Protocol):
    async def new_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str: ...
    async def prompt(
        self,
        session_id: str,
        text: str | list[dict[str, Any]],
        *,
        timeout_s: float,
        limits: ReplyLimits | None = None,
    ) -> PromptOutcome: ...
    async def close_session(self, session_id: str) -> None: ...


class BridgeError(Exception):
    def __init__(self, status: int, code: str, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after_s = retry_after_s  # a usage limit's wait, when the agent said it (HTTP Retry-After)


@dataclass(slots=True)
class _Session:
    id: str
    model: str | None
    busy: bool = False
    # Notes about the last reply (calls the bridge did not run), told to the model with the next prompt: its own
    # session still holds the reply as it wrote it.
    notes: list[str] = field(default_factory=lambda: [])


@dataclass(slots=True)
class TaskStats:
    """What one task (the ``task-…`` tag) cost through the bridge."""

    requests: int = 0
    new_sessions: int = 0
    continued: int = 0
    corrections: int = 0
    unusable_replies: int = 0
    tool_calls: int = 0
    plain_replies: int = 0
    dropped_tails: int = 0
    cut_short: int = 0
    calls_not_run: int = 0  # replies with calls the bridge dropped (capped, repeated, a finish next to others)
    input_tokens: int = 0
    cached_read_tokens: int = 0
    cached_write_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    models: list[str] = field(default_factory=lambda: [])

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def task_of(tags: str | None) -> str:
    for tag in (tags or "").split(","):
        tag = tag.strip()
        if tag.startswith("task-"):
            return tag.removeprefix("task-")
    return "untagged"


MODEL_ALIASES = {"acp-opus": "opus", "acp-sonnet": "sonnet", "acp-haiku": "haiku", "acp-fable": "fable"}


def acp_model(requested: str) -> str | None:
    """The ACP model value for a requested model name; ``acp-default`` keeps the agent's default."""
    name = requested.removeprefix("openai/")
    if name in MODEL_ALIASES:
        return MODEL_ALIASES[name]
    if name in ("acp-default", ""):
        return None
    return name.removeprefix("acp-")


def _bridge_error(error: AcpError) -> BridgeError:
    """An ACP failure as an HTTP error. A usage limit (OpenCode free models: 429 with a wait) stays a 429, so the
    caller sees a rate limit it can wait out, not a broken model."""
    if error.status == 429:
        wait = f" Try again in about {max(1, round(error.retry_after_s / 60))} min." if error.retry_after_s else ""
        return BridgeError(
            429,
            "rate_limited",
            f"The model's usage limit is reached: {error}.{wait}",
            retry_after_s=error.retry_after_s,
        )
    return BridgeError(502, "acp_error", f"The ACP agent failed: {error}")


class Bridge:
    def __init__(
        self,
        backend: AcpBackend,
        *,
        max_sessions: int = MAX_SESSIONS,
        prompt_timeout_s: float = PROMPT_TIMEOUT_S,
        transcripts: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backend = backend
        self._max_sessions = max_sessions
        self._timeout = prompt_timeout_s
        self._transcripts = transcripts
        self._clock = clock
        self._by_prefix: OrderedDict[str, _Session] = OrderedDict()
        self._lock = asyncio.Lock()
        self._cwd = tempfile.mkdtemp(prefix="cf-acpmodel-")
        self.stats: dict[str, TaskStats] = {}

    async def complete(self, body: dict[str, Any], *, tags: str | None = None) -> dict[str, Any]:
        """An OpenAI ``chat.completion`` for an OpenAI request body."""
        messages = cast(list[dict[str, Any]], body.get("messages") or [])
        tools = cast(list[dict[str, Any]], body.get("tools") or [])
        if not messages:
            raise BridgeError(400, "invalid_request", "messages is empty")
        requested = str(body.get("model", "acp-default"))
        model = acp_model(requested)
        task = task_of(tags)
        stats = self.stats.setdefault(task, TaskStats())
        stats.requests += 1
        started = self._clock()
        functions = [cast(dict[str, Any], t.get("function") or {}) for t in tools if t.get("function")]
        tool_names = {str(f.get("name")) for f in functions}
        schemas = {str(f.get("name")): cast(dict[str, Any], f.get("parameters") or {}) for f in functions}

        session, prompt_text, mode, sent = await self._session_for(messages, tools, model)
        content = prompt_blocks(
            prompt_text, images_of(sent), accepts_images=bool(getattr(self._backend, "accepts_images", False))
        )
        stats.new_sessions += mode == "new"
        stats.continued += mode == "continue"
        outcomes: list[PromptOutcome] = []
        try:
            outcome = await self._prompt(session, content)
            outcomes.append(outcome)
            parsed = parse_reply(outcome.text, tool_names, schemas)
            for _ in range(MAX_CORRECTIONS):
                if not parsed.errors or not tools:
                    break
                stats.corrections += 1
                log.info("acp reply unusable; asking again", task=task, errors=parsed.errors[:3])
                outcome = await self._prompt(session, correction(parsed.errors))
                outcomes.append(outcome)
                parsed = parse_reply(outcome.text, tool_names, schemas)
        except BaseException:
            await self._forget(session)
            raise
        if parsed.errors and not parsed.tool_calls:
            stats.unusable_replies += 1
        reply = self._message(parsed)
        session.notes = list(parsed.notes)
        stats.calls_not_run += len(parsed.notes)
        self._remember(messages, tools, reply, session)

        usage = self._account(stats, outcomes, started)
        stats.tool_calls += len(parsed.tool_calls)
        stats.plain_replies += not parsed.tool_calls
        stats.dropped_tails += bool(parsed.dropped_tail)
        stats.cut_short += sum(o.cut_short for o in outcomes)
        self._record(task, mode, messages, plain(prompt_text), outcomes, parsed)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": requested,
            "choices": [
                {
                    "index": 0,
                    "message": reply,
                    "finish_reason": "tool_calls" if parsed.tool_calls else "stop",
                }
            ],
            "usage": usage,
        }

    @staticmethod
    def _message(parsed: ParsedReply) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": parsed.content or None}
        if parsed.tool_calls:
            message["tool_calls"] = parsed.tool_calls
        elif not parsed.content:
            message["content"] = "(no reply)"
        return message

    async def _session_for(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], model: str | None
    ) -> tuple[_Session, str, str, list[dict[str, Any]]]:
        """The session for this history, the prompt text, ``new`` or ``continue``, and the messages the text holds."""
        prints = fingerprint(messages, tools)
        async with self._lock:
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") != "assistant":
                    continue
                session = self._by_prefix.get(prints[i])
                if session is not None and not session.busy and session.model == model:
                    rest = [m for m in messages[i + 1 :] if m.get("role") not in ("system", "developer")]
                    if not rest:
                        break
                    session.busy = True
                    del self._by_prefix[prints[i]]
                    text = "\n\n".join(p for p in (harness_note(session.notes), *(render(m) for m in rest)) if p)
                    session.notes = []
                    return session, text, "continue", rest
        try:
            session_id = await self._backend.new_session(
                cwd=self._cwd, system_prompt=system_prompt(messages, tools), model=model
            )
        except AcpError as error:
            raise _bridge_error(error) from error
        session = _Session(id=session_id, model=model, busy=True)
        text = render_all(messages) or "[user]\n(continue)"
        return session, text, "new", messages

    async def _prompt(self, session: _Session, text: str | list[dict[str, Any]]) -> PromptOutcome:
        try:
            return await self._backend.prompt(session.id, text, timeout_s=self._timeout, limits=ReplyLimits())
        except TimeoutError as error:
            raise BridgeError(504, "model_timeout", "The ACP agent did not answer in time.") from error
        except AcpError as error:
            raise _bridge_error(error) from error

    def _remember(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], reply: dict[str, Any], session: _Session
    ) -> None:
        key = fingerprint([*messages, reply], tools)[-1]
        session.busy = False
        self._by_prefix[key] = session
        while len(self._by_prefix) > self._max_sessions:
            _, old = self._by_prefix.popitem(last=False)
            if old is not session:
                asyncio.get_running_loop().create_task(self._backend.close_session(old.id))

    async def _forget(self, session: _Session) -> None:
        session.busy = False
        await self._backend.close_session(session.id)

    def _account(self, stats: TaskStats, outcomes: list[PromptOutcome], started: float) -> dict[str, Any]:
        fresh = sum(o.input_tokens for o in outcomes)
        read = sum(o.cached_read_tokens for o in outcomes)
        write = sum(o.cached_write_tokens for o in outcomes)
        out = sum(o.output_tokens for o in outcomes)
        stats.input_tokens += fresh
        stats.cached_read_tokens += read
        stats.cached_write_tokens += write
        stats.output_tokens += out
        stats.cost_usd += sum(o.cost_usd or 0.0 for o in outcomes)
        stats.seconds += self._clock() - started
        for o in outcomes:
            if o.model and o.model not in stats.models:
                stats.models.append(o.model)
        prompt = fresh + read + write
        usage: dict[str, Any] = {
            "prompt_tokens": prompt,
            "completion_tokens": out,
            "total_tokens": prompt + out,
            "prompt_tokens_details": {"cached_tokens": read},
        }
        costs = [o.cost_usd for o in outcomes if o.cost_usd is not None]
        if costs:
            # What the ACP agent reports this reply cost. The OpenHands SDK reads usage.cost when the profile has no
            # prices, so the task's cost and its max_budget_usd work without a price list (harness eval F5).
            usage["cost"] = round(sum(costs), 8)
        return usage

    def _record(
        self,
        task: str,
        mode: str,
        messages: list[dict[str, Any]],
        prompt_text: str,
        outcomes: list[PromptOutcome],
        parsed: ParsedReply,
    ) -> None:
        if self._transcripts is None:
            return
        self._transcripts.mkdir(parents=True, exist_ok=True)
        record = {
            "at": time.time(),
            "mode": mode,
            "history_messages": len(messages),
            "prompt": prompt_text,
            "replies": [o.text for o in outcomes],
            "tool_calls": [c["function"]["name"] for c in parsed.tool_calls],
            "errors": parsed.errors,
            "dropped_tail": parsed.dropped_tail,
            "usage": [
                {
                    "in": o.input_tokens,
                    "read": o.cached_read_tokens,
                    "write": o.cached_write_tokens,
                    "out": o.output_tokens,
                }
                for o in outcomes
            ],
        }
        with (self._transcripts / f"{task}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

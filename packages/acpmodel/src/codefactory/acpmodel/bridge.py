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
import re
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

from codefactory.acpmodel.client import AcpError, PromptOutcome, ReplyLimits, StalledError
from codefactory.acpmodel.protocol import (
    ParsedReply,
    context_update,
    conversation_prints,
    correction,
    fingerprint,
    harness_note,
    images_of,
    own_system,
    parse_reply,
    plain,
    prompt_blocks,
    render,
    render_all,
    request_parts,
    system_prompt,
)
from codefactory.core import get_logger

log = get_logger(__name__)

MAX_SESSIONS = 32
MAX_CORRECTIONS = 2
TOOLED_AGENTS = ("codex", "antigravity")  # agents with function tools of their own, which their models prefer
# One reply. Whoever waits for it waits longer (the model proxy 840 s, the agent's model client 870 s), also when a hung
# reply was asked again: the innermost gives up first, so a reply being written is never thrown away and asked anew.
PROMPT_TIMEOUT_S = 600.0
REFUSED = "content_policy_violation"  # the code clients know a refusal by
# Past this many tokens of context, Claude Code is asked to compact the session (/compact). Every step re-reads the
# whole context: tasks grew to 180–205k tokens, and re-reading was half of what they cost (D-43). Claude Code compacts
# on its own only near its limit.
COMPACT_AT_TOKENS = 110_000
CONTEXT_UPDATE_MAX_CHARS = 8_000  # a larger change of a chat's system message starts a new session instead
RETRYABLE_CODES = ("acp_error", "model_stalled")  # asked once more in a fresh session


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
    # Claude Code compacting the session's context in the background (the agent's command runs meanwhile).
    compacting: asyncio.Task[PromptOutcome] | None = None
    system: str = ""  # the request's own system message the session last saw (a chat's changes are sent as notes)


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
    own_tools: int = 0  # replies in which the agent started a tool of its own (cancelled, not run; asked again)
    retries: int = 0  # replies that failed or stalled and were asked again in a fresh session
    compactions: int = 0  # sessions compacted once their context passed compact_at_tokens
    chat_continued: int = 0  # chat turns continued by conversation (the system message or tool messages differed)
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


def scope_of(tags: str | None, conversation: str | None) -> str:
    """Whose conversation a request belongs to: a chat (``X-Vizhi-Conversation-Id``) or a task (its tag, which the
    model proxy sets). "" when the caller names neither. A session is only ever continued within its scope: it holds
    what its system message said, another person's memories for example."""
    if conversation and conversation.strip():
        return f"chat:{conversation.strip()[:200]}"
    task = task_of(tags)
    return "" if task == "untagged" else f"task:{task}"


MODEL_ALIASES = {"acp-opus": "opus", "acp-sonnet": "sonnet", "acp-haiku": "haiku", "acp-fable": "fable"}


def acp_model(requested: str) -> str | None:
    """The ACP model value for a requested model name; ``acp-default`` keeps the agent's default."""
    name = requested.removeprefix("openai/")
    if name in MODEL_ALIASES:
        return MODEL_ALIASES[name]
    if name in ("acp-default", ""):
        return None
    return name.removeprefix("acp-")


def used_own_tool(outcome: PromptOutcome, parsed: ParsedReply) -> bool:
    """The agent started a tool of its own (Codex's apply_patch, say) and wrote no usable call. Its tool was cancelled
    before it ran; a reply whose text calls are usable still counts."""
    return outcome.tool_attempt is not None and not (parsed.tool_calls and not parsed.errors)


# A reply that says a listed tool cannot be used: Codex's model, which knows only its own function tools, answered
# "the terminal tool isn't available" now and then; asked again with the call written out, it made it.
_TOOLS_DENIED = re.compile(
    r"(?:can.?t|cannot|unable to|couldn.?t|not able to)\b[^.\n]{0,60}\b(?:invoke|call|use|run|access)\b[^.\n]{0,40}"
    r"\b(?:tools?|terminal|commands?)\b|\btools?\b[^.\n]{0,40}\b(?:is|are)?\s*(?:not|n.?t)\s+(?:available|exposed|accessible|enabled)"
    r"|\bno\b[^.\n]{0,30}\btools?\b[^.\n]{0,20}\b(?:available|exposed)"
    # "this session does not expose the repository terminal or the cf-live / cf-preview tools" (a run_app task)
    r"|\b(?:does|do|did)\s*(?:not|n.?t)\s+(?:expose|provide|have|give|offer|include)\b[^.\n]{0,80}"
    r"\b(?:tools?|terminal|shell|commands?|cf-live|cf-preview|cf-attack)\b"
    r"|\b(?:in|from)\s+a\s+(?:session|environment)\s+where\b[^.\n]{0,60}\b(?:tools?|terminal|shell)\b"
    r"|\bno\s+(?:access\s+to\s+(?:a|the)\s+)?(?:terminal|shell)(?:\s+access)?\b",
    re.IGNORECASE,
)


# An agent that hit its plan's limit answers with a notice instead of a reply: Antigravity's "⚠ Individual quota
# reached. … Resets in 157h1m50s." came back as the model's answer, so two tasks "finished without changing anything".
_QUOTA_NOTICE = re.compile(
    r"\b(?:quota|usage limit|rate limit)\s+(?:reached|exceeded|exhausted)|\b(?:reached|exceeded)\s+(?:your|the)\s+"
    r"(?:quota|usage limit)|\busage limit reached\b",
    re.IGNORECASE,
)
_RESETS_IN = re.compile(r"resets? in\s+(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?", re.IGNORECASE)
QUOTA_NOTICE_MAX_CHARS = 400


def quota_notice(parsed: ParsedReply) -> BridgeError | None:
    """A short plain reply that is the agent's usage-limit notice, as the 429 the model's limit should be (with
    Retry-After when the notice says when it resets); None for any other reply."""
    text = (parsed.content or "").strip()
    if parsed.tool_calls or not text or len(text) > QUOTA_NOTICE_MAX_CHARS or not _QUOTA_NOTICE.search(text):
        return None
    wait: float | None = None
    resets = _RESETS_IN.search(text)
    if resets and any(resets.groups()):
        hours, minutes, seconds = (int(g or 0) for g in resets.groups())
        wait = float(hours * 3600 + minutes * 60 + seconds) or None
    when = ""
    if wait:
        when = (
            f" It resets in about {round(wait / 3600)} h."
            if wait >= 3600
            else f" It resets in about {max(1, round(wait / 60))} min."
        )
    return BridgeError(
        429,
        "rate_limited",
        f"The model's usage limit is reached: {' '.join(text.split())[:200]}{when} Pick another model on the plugin "
        "page or try again after it resets.",
        retry_after_s=wait,
    )


def denied_tools_errors(parsed: ParsedReply, tools: list[dict[str, Any]]) -> list[str]:
    """For an agent with tools of its own (Codex, Antigravity): a plain reply that says a listed tool is not
    available, as an error that shows how to call one."""
    if parsed.tool_calls or parsed.errors or not tools or not _TOOLS_DENIED.search(parsed.content or ""):
        return []
    first = cast(dict[str, Any], tools[0].get("function") or {})
    return [
        "You said a tool is not available. The tools listed in your instructions are harness tools, always available: "
        "you call one by writing it as text, for example\n<tool_call>\n"
        + json.dumps({"name": first.get("name", "terminal"), "arguments": {"...": "..."}})
        + "\n</tool_call>\nwith the arguments its parameters need."
    ]


def own_tool_errors(outcome: PromptOutcome, parsed: ParsedReply) -> list[str]:
    """What to tell the model about its reply: the parse errors, or that it must not use a tool of its own."""
    if not used_own_tool(outcome, parsed):
        return parsed.errors
    return [
        f"You started a tool of your own ({outcome.tool_attempt}); it did not run. You have no tools of your own "
        "here: write every tool call as a <tool_call> block in your reply."
    ]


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
        compact_at_tokens: int = COMPACT_AT_TOKENS,
        call_format: str = "json",
    ) -> None:
        self._call_format = call_format
        self._backend = backend
        self._compact_at = compact_at_tokens
        self._max_sessions = max_sessions
        self._timeout = prompt_timeout_s
        self._transcripts = transcripts
        self._clock = clock
        self._by_prefix: OrderedDict[str, _Session] = OrderedDict()
        self._by_conversation: dict[str, _Session] = {}  # a chat's next turn finds its session here (see below)
        self._lock = asyncio.Lock()
        self._cwd = tempfile.mkdtemp(prefix="cf-acpmodel-")
        self.stats: dict[str, TaskStats] = {}

    async def complete(
        self, body: dict[str, Any], *, tags: str | None = None, conversation: str | None = None
    ) -> dict[str, Any]:
        """An OpenAI ``chat.completion`` for an OpenAI request body."""
        try:
            messages, tools = request_parts(body)
        except ValueError as error:
            raise BridgeError(400, "invalid_request", str(error)) from None
        requested = str(body.get("model", "acp-default"))
        model = acp_model(requested)
        task = task_of(tags)
        scope = scope_of(tags, conversation)
        stats = self.stats.setdefault(task, TaskStats())
        stats.requests += 1
        started = self._clock()
        functions = [cast(dict[str, Any], t.get("function") or {}) for t in tools if t.get("function")]
        tool_names = {str(f.get("name")) for f in functions}
        schemas = {str(f.get("name")): cast(dict[str, Any], f.get("parameters") or {}) for f in functions}

        session, prompt_text, mode, sent = await self._session_for(messages, tools, model, scope)
        compacted: list[PromptOutcome] = []
        if session.compacting is not None:
            try:
                compacted.append(await self._compacted(session))
            except Exception as error:  # the compaction failed: a new session gets the whole history instead
                log.warning("acp compaction failed; starting a new session", task=task, error=str(error)[:200])
                await self._forget(session)
                session, prompt_text, mode = await self._new_session(messages, tools, model)
                sent = messages
        content = prompt_blocks(
            prompt_text, images_of(sent), accepts_images=bool(getattr(self._backend, "accepts_images", False))
        )
        stats.new_sessions += mode == "new"
        stats.continued += mode in ("continue", "chat")
        stats.chat_continued += mode == "chat"
        outcomes: list[PromptOutcome] = []
        try:
            try:
                outcome = await self._prompt(session, content)
            except BridgeError as error:
                if error.code not in RETRYABLE_CODES:
                    raise
                # A session that failed (the agent's query closed) or hung: once more, in a fresh session that gets
                # the whole history, instead of failing the agent's step (Phase 5 lost 10 minutes to three).
                log.warning(
                    "acp reply failed; asking again in a fresh session",
                    task=task,
                    code=error.code,
                    reason=str(error)[:300],
                )
                stats.retries += 1
                await self._forget(session)
                session, prompt_text, mode = await self._new_session(messages, tools, model)
                content = prompt_blocks(
                    prompt_text,
                    images_of(messages),
                    accepts_images=bool(getattr(self._backend, "accepts_images", False)),
                )
                outcome = await self._prompt(session, content)
            outcomes.append(outcome)
            parsed = parse_reply(outcome.text, tool_names, schemas)
            errors = own_tool_errors(outcome, parsed) or self._denied(parsed, tools)
            for _ in range(MAX_CORRECTIONS):
                if not errors or not tools:
                    break
                stats.corrections += 1
                log.info("acp reply unusable; asking again", task=task, errors=errors[:3])
                outcome = await self._prompt(session, correction(errors, self._call_format))
                outcomes.append(outcome)
                parsed = parse_reply(outcome.text, tool_names, schemas)
                errors = own_tool_errors(outcome, parsed) or self._denied(parsed, tools)
            limited = quota_notice(parsed)
            if limited is not None:
                raise limited
            stats.own_tools += sum(o.tool_attempt is not None for o in outcomes)
            if used_own_tool(outcome, parsed):
                raise BridgeError(
                    502,
                    "acp_error",
                    f"The ACP agent kept starting a tool of its own ({outcome.tool_attempt}); refused.",
                )
        except BaseException:
            await self._forget(session)
            raise
        if parsed.errors and not parsed.tool_calls:
            stats.unusable_replies += 1
        reply = self._message(parsed)
        session.notes = list(parsed.notes)
        stats.calls_not_run += len(parsed.notes)
        self._remember(messages, tools, reply, session, scope)
        if self._compact_now(outcome):
            stats.compactions += 1
            session.compacting = asyncio.create_task(
                self._backend.prompt(session.id, "/compact", timeout_s=self._timeout, limits=None)
            )

        # The compaction's cost belongs to this task: it is counted with the next reply.
        usage = self._account(stats, [*compacted, *outcomes], started)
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

    def _denied(self, parsed: ParsedReply, tools: list[dict[str, Any]]) -> list[str]:
        if getattr(self._backend, "kind", "claude") not in TOOLED_AGENTS:
            return []
        return denied_tools_errors(parsed, tools)

    @staticmethod
    def _message(parsed: ParsedReply) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": parsed.content or None}
        if parsed.tool_calls:
            message["tool_calls"] = parsed.tool_calls
        elif not parsed.content:
            message["content"] = "(no reply)"
        return message

    async def _session_for(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], model: str | None, scope: str
    ) -> tuple[_Session, str, str, list[dict[str, Any]]]:
        """The session for this history, the prompt text, ``new`` or ``continue``, and the messages the text holds."""
        prints = fingerprint(messages, tools, scope)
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
                    text = "\n\n".join(
                        p
                        for p in (
                            harness_note(session.notes, self._call_format),
                            *(render(m, self._call_format) for m in rest),
                        )
                        if p
                    )
                    session.notes = []
                    self._drop(session)
                    return session, text, "continue", rest
            found = self._by_conversation_turn(messages, tools, model, scope) if scope else None
            if found is not None:
                return found
        session, text, mode = await self._new_session(messages, tools, model)
        return session, text, mode, messages

    def _by_conversation_turn(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], model: str | None, scope: str
    ) -> tuple[_Session, str, str, list[dict[str, Any]]] | None:
        """A chat's next turn (Superfill): the session whose conversation (user messages and the assistant's text)
        this request continues, although its system message or tool messages differ. The session hears the new
        messages, after a note with the system message's new lines. Only within ``scope``: the system message is not
        compared, so without knowing whose chat it is, two people who both said "hi" would share a session. Called
        with the lock held."""
        prints = conversation_prints(messages, tools, scope)
        for i in range(len(messages) - 1, -1, -1):
            key = prints[i]
            if key is None or messages[i].get("role") != "assistant":
                continue
            session = self._by_conversation.get(key)
            if session is None or session.busy or session.model != model:
                return None
            rest = [m for m in messages[i + 1 :] if m.get("role") not in ("system", "developer")]
            if not rest or all(m.get("role") == "assistant" for m in rest):
                return None
            system = own_system(messages)
            note = context_update(session.system, system, max_chars=CONTEXT_UPDATE_MAX_CHARS)
            if note is None:
                return None
            session.busy = True
            session.system = system
            self._drop(session)
            parts = (
                note,
                harness_note(session.notes, self._call_format),
                *(render(m, self._call_format) for m in rest),
            )
            session.notes = []
            return session, "\n\n".join(p for p in parts if p), "chat", rest
        return None

    def _drop(self, session: _Session) -> None:
        """Takes the session out of both indexes (it is busy, or gone)."""
        for index in (self._by_prefix, self._by_conversation):
            for key in [k for k, s in index.items() if s is session]:
                del index[key]

    async def _new_session(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], model: str | None
    ) -> tuple[_Session, str, str]:
        """A new session for the whole history: the session, the prompt text, and ``new``."""
        try:
            session_id = await self._backend.new_session(
                cwd=self._cwd, system_prompt=system_prompt(messages, tools, self._call_format), model=model
            )
        except AcpError as error:
            raise _bridge_error(error) from error
        session = _Session(id=session_id, model=model, busy=True)
        return session, render_all(messages, self._call_format) or "[user]\n(continue)", "new"

    async def _prompt(self, session: _Session, text: str | list[dict[str, Any]]) -> PromptOutcome:
        try:
            outcome = await self._backend.prompt(session.id, text, timeout_s=self._timeout, limits=ReplyLimits())
        except StalledError as error:
            raise BridgeError(504, "model_stalled", f"The ACP agent stopped answering ({error}).") from error
        except TimeoutError as error:
            raise BridgeError(504, "model_timeout", "The ACP agent did not answer in time.") from error
        except AcpError as error:
            raise _bridge_error(error) from error
        if outcome.stop_reason == "refusal":
            # The text is the agent's notice about it ("API Error: ... safeguards flagged this message"), not the
            # model's answer: passed on as one, a task ended well with that as its summary. Never asked again here.
            log.warning("acp model refused", reason=outcome.text.strip()[:300])
            raise BridgeError(400, REFUSED, "The model declined this request because of its safety rules.")
        return outcome

    def _remember(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        reply: dict[str, Any],
        session: _Session,
        scope: str,
    ) -> None:
        key = fingerprint([*messages, reply], tools, scope)[-1]
        session.busy = False
        self._by_prefix[key] = session
        conversation = conversation_prints([*messages, reply], tools, scope)[-1]
        if scope and conversation is not None:
            self._by_conversation[conversation] = session
        session.system = own_system(messages)
        while len(self._by_prefix) > self._max_sessions:
            _, old = self._by_prefix.popitem(last=False)
            for k in [k for k, s in self._by_conversation.items() if s is old]:
                del self._by_conversation[k]
            if old is not session:
                asyncio.get_running_loop().create_task(self._backend.close_session(old.id))

    async def _forget(self, session: _Session) -> None:
        session.busy = False
        self._drop(session)
        if session.compacting is not None and not session.compacting.done():
            session.compacting.cancel()
        session.compacting = None
        await self._backend.close_session(session.id)

    def _compact_now(self, outcome: PromptOutcome) -> bool:
        """Whether the reply's context is large enough to compact (Claude Code only: it has /compact)."""
        if self._compact_at <= 0 or getattr(self._backend, "kind", "claude") != "claude":
            return False
        context = (
            outcome.input_tokens + outcome.cached_read_tokens + outcome.cached_write_tokens + outcome.output_tokens
        )
        return context >= self._compact_at

    async def _compacted(self, session: _Session) -> PromptOutcome:
        """Waits for the session's compaction (usually done while the agent's command ran)."""
        task, session.compacting = session.compacting, None
        if task is None:
            raise RuntimeError("no compaction to wait for")
        outcome = await task
        log.info(
            "acp session compacted",
            context_before=outcome.cached_read_tokens + outcome.cached_write_tokens + outcome.input_tokens,
        )
        return outcome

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

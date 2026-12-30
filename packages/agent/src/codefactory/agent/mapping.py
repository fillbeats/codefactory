"""Map OpenHands SDK events to Code Factory events (D-4).

Pure functions over the SDK event's JSON form (``event.model_dump(mode="json")`` plus ``"_class"``), so they can be
tested on recorded samples without the SDK, and so a change in the SDK's Python classes cannot break the mapping as
long as the JSON shape holds. Nothing here may raise: anything unexpected becomes kind ``other``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from codefactory.contracts import TaskEventKind
from codefactory.core import redact_text

OUTPUT_TAIL_CHARS = 2000
RAW_STRING_MAX_CHARS = 20_000
_REDACT_CHARS = 200_000
"""How much of an output is searched for secrets to show its last lines."""

# Friendly summaries for the agent-server's run-limit and failure codes.
_ERROR_SUMMARIES = {
    "MaxBudgetReached": "Stopped: the cost budget for this task was reached.",
    "MaxIterationsReached": "Stopped: the step limit for this task was reached.",
}


@dataclass(frozen=True, slots=True)
class Mapped:
    """One Code Factory event derived from an SDK event."""

    kind: TaskEventKind
    summary: str
    data: dict[str, Any] = field(default_factory=lambda: {})


def map_record(raw: Mapping[str, Any]) -> list[Mapped]:
    """Map one SDK event record. Returns [] for records kept only as raw artifacts. Never raises."""
    try:
        return _map(raw)
    except Exception:
        return [Mapped(TaskEventKind.other, f"unmapped {_class(raw)}")]


def finish_message(raw: Mapping[str, Any]) -> str | None:
    """The agent's final message if this record is its finish action, else None."""
    try:
        if _class(raw) == "ActionEvent" and raw.get("tool_name") == "finish":
            message = _dict(raw.get("action")).get("message")
            return str(message) if message is not None else ""
    except Exception:
        return None
    return None


def agent_reply(raw: Mapping[str, Any]) -> str | None:
    """The text of a plain message from the agent (a reply without a tool call), else None. Some models end with
    such a reply instead of calling finish; it is then their answer."""
    try:
        if _class(raw) == "MessageEvent" and raw.get("source") == "agent":
            text = _text(_dict(raw.get("llm_message")).get("content"))
            return text if text.strip() else None
    except Exception:
        return None
    return None


def is_agent_step(raw: Mapping[str, Any]) -> bool:
    """True for records that count as one agent step (a tool call the agent made)."""
    return _class(raw) == "ActionEvent" and raw.get("source") == "agent"


def slim_raw(raw: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of ``raw`` small enough to store: full-state snapshots are dropped and long strings cut."""
    out = dict(raw)
    if _class(raw) == "ConversationStateUpdateEvent" and raw.get("key") == "full_state":
        out["value"] = "<omitted: full_state>"
    return _cap_strings(out)


# ------------------------------------------------------------------------------------------------ internals


def _map(raw: Mapping[str, Any]) -> list[Mapped]:
    cls = _class(raw)
    if cls == "ActionEvent":
        return _map_action(raw)
    if cls == "ObservationEvent":
        return _map_observation(raw)
    if cls == "MessageEvent":
        if raw.get("source") == "agent":
            text = _text(_dict(raw.get("llm_message")).get("content"))
            return [Mapped(TaskEventKind.agent_message, _clean(text) or "(empty message)")] if text.strip() else []
        return []
    if cls == "AgentErrorEvent":
        error = _clean(str(raw.get("error", "")))
        data = {"tool": raw.get("tool_name")} if raw.get("tool_name") else {}
        return [Mapped(TaskEventKind.error, error or "The agent hit an error.", data)]
    if cls == "ConversationErrorEvent":
        code = str(raw.get("code", "error"))
        summary = _ERROR_SUMMARIES.get(code) or f"The agent stopped with an error ({code})."
        return [Mapped(TaskEventKind.error, summary, {"code": code})]
    if cls in ("CondensationSummaryEvent", "Condensation"):
        return [Mapped(TaskEventKind.other, "Condensed earlier steps to save context.")]
    if cls in (
        "ConversationStateUpdateEvent",
        "SystemPromptEvent",
        "PauseEvent",
        "InterruptEvent",
        "TokenEvent",
        "StreamingDeltaEvent",
        "LLMCompletionLogEvent",
        "CondensationRequest",
    ):
        return []
    return [Mapped(TaskEventKind.other, cls or "unknown event")]


def _map_action(raw: Mapping[str, Any]) -> list[Mapped]:
    out: list[Mapped] = []
    thought = _text(raw.get("thought"))
    if thought.strip():
        out.append(Mapped(TaskEventKind.agent_message, _clean(thought)))
    tool = str(raw.get("tool_name") or "")
    action = _dict(raw.get("action"))
    ref = {"tool_call_id": raw.get("tool_call_id")}
    if tool == "terminal":
        command = str(action.get("command", ""))
        out.append(
            Mapped(
                TaskEventKind.command, _clean(command) or "(empty command)", {**ref, "command": redact_text(command)}
            )
        )
    elif tool == "file_editor":
        verb = str(action.get("command", ""))
        path = str(action.get("path", ""))
        if verb == "view":
            out.append(Mapped(TaskEventKind.other, _clean(f"viewed {path}"), {**ref, "path": path}))
        else:
            word = {"create": "created", "str_replace": "edited", "insert": "edited", "undo_edit": "undid edit in"}
            out.append(
                Mapped(
                    TaskEventKind.file_edit, _clean(f"{word.get(verb, verb)} {path}"), {**ref, "path": path, "op": verb}
                )
            )
    elif tool == "task_tracker":
        items = action.get("task_list")
        tasks: list[Any] = items if isinstance(items, list) else []  # pyright: ignore[reportUnknownVariableType]
        done = sum(1 for t in tasks if isinstance(t, dict) and t.get("status") == "done")  # pyright: ignore[reportUnknownMemberType]
        if tasks:
            out.append(
                Mapped(
                    TaskEventKind.plan, f"{done} of {len(tasks)} steps done", {**ref, "done": done, "total": len(tasks)}
                )
            )
    elif tool == "finish":
        message = str(action.get("message", ""))
        out.append(Mapped(TaskEventKind.agent_message, _clean(message) or "Finished.", {**ref, "final": True}))
    else:
        out.append(Mapped(TaskEventKind.other, f"used {tool or 'a tool'}", ref))
    return out


def _map_observation(raw: Mapping[str, Any]) -> list[Mapped]:
    tool = str(raw.get("tool_name") or "")
    obs = _dict(raw.get("observation"))
    ref = {"tool_call_id": raw.get("tool_call_id")}
    if tool == "terminal":
        output = _text(obs.get("content"))
        exit_code = obs.get("exit_code")
        timed_out = bool(obs.get("timeout"))
        tail = output_tail(output)
        if timed_out:
            summary = "timed out"
        elif isinstance(exit_code, int):
            summary = f"exit {exit_code}"
        else:
            summary = "finished"
        last = _last_line(output)
        if last:
            summary = f"{summary} · {last}"
        return [
            Mapped(
                TaskEventKind.command_output,
                _clean(summary),
                {**ref, "exit_code": exit_code, "timed_out": timed_out, "output_tail": tail},
            )
        ]
    if obs.get("is_error") and tool != "finish":
        return [
            Mapped(TaskEventKind.error, _clean(_text(obs.get("content"))) or f"{tool} failed", {**ref, "tool": tool})
        ]
    return []


def _class(raw: Mapping[str, Any]) -> str:
    return str(raw.get("_class") or raw.get("kind") or "")


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _text(value: object) -> str:
    """Text from an SDK content value: a string, or a list of {"type": "text", "text": ...} parts."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:  # pyright: ignore[reportUnknownVariableType]
            if isinstance(item, dict) and isinstance(item.get("text"), str):  # pyright: ignore[reportUnknownMemberType]
                parts.append(item["text"])  # pyright: ignore[reportUnknownArgumentType]
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _clean(text: str) -> str:
    """One redacted line. The TaskEvent model itself cuts it to its maximum length."""
    return " ".join(redact_text(text).split())


def output_tail(output: str) -> str:
    """The end of a command's output. Masked first and cut then: the other way round, a secret across the cut was
    shown without its beginning, which nothing recognises."""
    return redact_text(output[-_REDACT_CHARS:])[-OUTPUT_TAIL_CHARS:]


def short_line(line: str) -> str:
    return redact_text(line[:_REDACT_CHARS])[:120]


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        # Skip the agent-server's own footer lines (working directory, interpreter, exit code).
        if stripped and not stripped.startswith(("📁", "🐍", "✅", "❌", "[The command")):
            return short_line(stripped)
    return ""


def _cap_strings(value: Any) -> Any:
    if isinstance(value, str):
        if len(value) <= RAW_STRING_MAX_CHARS:
            return value
        return redact_text(value[:_REDACT_CHARS])[:RAW_STRING_MAX_CHARS] + "…[cut]"
    if isinstance(value, dict):
        return {k: _cap_strings(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list):
        return [_cap_strings(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value

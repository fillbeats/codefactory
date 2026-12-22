"""Between OpenAI chat completions and an ACP agent's plain text.

An ACP agent takes text prompts and answers with text. The coding agent (OpenHands) speaks OpenAI chat completions
with native tool calls. This module renders the agent's system message and tools into an ACP system prompt, renders
history messages into prompt text, and parses the reply's ``<tool_call>`` blocks back into OpenAI tool calls.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

TOOL_CALL = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
# Claude's native function-call markup, which a model sometimes falls back to in long sessions (harness eval: a reply
# of <invoke> blocks was taken as a plain message and the agent "finished" after one step with no change).
INVOKE = re.compile(r'<invoke\s+name="([^"]+)"\s*>(.*?)</invoke>', re.DOTALL)
PARAMETER = re.compile(r'<parameter\s+name="([^"]+)"\s*>(.*?)</parameter>', re.DOTALL)
# Any of these in a reply means the model meant to call a tool; if nothing parses, the reply must be corrected.
CALL_MARKUP = re.compile(r"<tool_call>|<invoke\b|<function_calls>")
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)

PROTOCOL = """\
# How you work here

You are the language model behind a coding agent. You have no tools of your own: the only way to act is to call one
of the tools listed below, and the agent runs it and sends you the result in the next message. Never claim you ran
something you did not.

Reply with a short message, then your tool calls. Write each tool call as one block:

<tool_call>
{"name": "<tool name>", "arguments": {<arguments as JSON, valid against the tool's parameters>}}
</tool_call>

- Put nothing after your last tool call: stop there and wait for the results.
- One tool call per step is best; several blocks run in order.
- Call the finish tool alone, in a reply of its own, only after you have seen the results of your last commands.
- A reply without a tool call ends your turn and goes to the user as your message. Use the finish tool (if listed)
  to end a task.
- Messages you receive are marked [user], [tool_result ...] or [assistant] (your own earlier turns, when replayed).
"""


@dataclass(frozen=True, slots=True)
class ParsedReply:
    """A model reply split into the text for the user and the tool calls (OpenAI shape, ``arguments`` a string)."""

    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=lambda: [])
    errors: list[str] = field(default_factory=lambda: [])
    dropped_tail: str = ""
    # What the bridge did to the reply that the model must hear about (calls it did not run), for the next prompt.
    notes: list[str] = field(default_factory=lambda: [])


# Where an image was in a message's content: the bridge puts the image itself there (``prompt_blocks``) when the agent
# takes images, else a note. A control character, so it never collides with text the model or a tool wrote.
IMAGE_MARK = "\x00image\x00"
MAX_IMAGES_PER_PROMPT = 3  # only the newest screenshots go to the model: every request carries the whole history
_DATA_URL = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$")
# What Claude takes: these four types, at most 5 MB each. Anything else is refused by the API, and a refused image
# stays among the newest in every later prompt, so it is left out here (the model gets "[image omitted]").
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_SIGNATURES: dict[str, Callable[[bytes], bool]] = {
    "image/jpeg": lambda head: head.startswith(b"\xff\xd8\xff"),
    "image/png": lambda head: head.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/gif": lambda head: head.startswith((b"GIF87a", b"GIF89a")),
    "image/webp": lambda head: head[:4] == b"RIFF" and head[8:12] == b"WEBP",
}


def _usable_image(mime: str, data: str) -> bool:
    """An image Claude takes: a supported type whose first bytes say so, at most MAX_IMAGE_BYTES decoded."""
    looks_right = _IMAGE_SIGNATURES.get(mime)
    if looks_right is None or len(data) * 3 // 4 > MAX_IMAGE_BYTES:
        return False
    try:
        head = base64.b64decode(data[: min(16, len(data) - len(data) % 4)], validate=True)
    except (binascii.Error, ValueError):
        return False
    return looks_right(head)


def _text(content: object) -> str:
    """The text of an OpenAI message ``content``: a string, or a list of parts (an image becomes IMAGE_MARK)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in cast(list[object], content):
            if isinstance(part, dict):
                item = cast(dict[str, Any], part)
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif item.get("type") in ("image_url", "image"):
                    parts.append(IMAGE_MARK)
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return str(content)


def _call_parts(call: object) -> tuple[str, str, str]:
    """``(id, name, canonical arguments)`` of an OpenAI tool call."""
    item = cast(dict[str, Any], call) if isinstance(call, dict) else {}
    function = cast(dict[str, Any], item.get("function") or {})
    raw = function.get("arguments", "")
    try:
        args = json.dumps(json.loads(raw) if isinstance(raw, str) else raw, sort_keys=True, ensure_ascii=False)
    except ValueError:
        args = str(raw)
    return str(item.get("id", "")), str(function.get("name", "")), args


def system_prompt(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> str:
    """The ACP session's system prompt: the agent's own system message, then the tools and the reply format."""
    own = "\n\n".join(_text(m.get("content")) for m in messages if m.get("role") in ("system", "developer"))
    listed = [
        {
            "name": cast(dict[str, Any], t.get("function") or {}).get("name"),
            "description": cast(dict[str, Any], t.get("function") or {}).get("description", ""),
            "parameters": cast(dict[str, Any], t.get("function") or {}).get("parameters", {}),
        }
        for t in tools
    ]
    tool_text = (
        "# Tools\n\n" + "\n\n".join(json.dumps(t, ensure_ascii=False) for t in listed)
        if listed
        else "# Tools\n\nNo tools are available in this conversation: answer in plain text, with no tool calls."
    )
    return "\n\n".join(p for p in (own.strip(), tool_text, PROTOCOL if listed else "") if p)


def render(message: dict[str, Any]) -> str:
    """One history message as prompt text."""
    role = message.get("role")
    text = _text(message.get("content")).strip()
    if role == "tool":
        name = message.get("name") or ""
        return f"[tool_result id={message.get('tool_call_id', '')} name={name}]\n{text}"
    if role == "assistant":
        blocks = [text] if text else []
        for call in cast(list[object], message.get("tool_calls") or []):
            _, name, args = _call_parts(call)
            blocks.append(f'<tool_call>\n{{"name": {json.dumps(name)}, "arguments": {args}}}\n</tool_call>')
        return "[assistant]\n" + "\n".join(blocks)
    return f"[{role}]\n{text}"


def images_of(messages: list[dict[str, Any]]) -> list[tuple[str, str] | None]:
    """The images in these messages, in the order their IMAGE_MARKs appear in ``render``: ``(mime type, base64)``, or
    None for one that is not an inline data URL (a remote URL is never fetched) or not one Claude takes (a jpeg,
    png, gif or webp whose bytes match, at most 5 MB)."""
    out: list[tuple[str, str] | None] = []
    for message in messages:
        if message.get("role") in ("system", "developer"):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in cast(list[object], content):
            if not isinstance(part, dict):
                continue
            item = cast(dict[str, Any], part)
            if item.get("type") not in ("image_url", "image"):
                continue
            raw = item.get("image_url")
            url = cast(dict[str, Any], raw).get("url") if isinstance(raw, dict) else raw
            found = _DATA_URL.match(url.strip()) if isinstance(url, str) else None
            data = re.sub(r"\s+", "", found.group(2)) if found else ""
            out.append((found.group(1), data) if found and _usable_image(found.group(1), data) else None)
    return out


def prompt_blocks(
    text: str, images: list[tuple[str, str] | None], *, accepts_images: bool, max_images: int = MAX_IMAGES_PER_PROMPT
) -> list[dict[str, Any]]:
    """ACP prompt content: the text with each IMAGE_MARK replaced by its image (the newest ``max_images`` when the
    agent accepts images) or by a short note."""
    pieces = text.split(IMAGE_MARK)
    if len(pieces) - 1 != len(images):  # should not happen; never send a wrong image
        images = [None] * (len(pieces) - 1)
    keep = {i for i, img in enumerate(images) if img is not None} if accepts_images else set[int]()
    keep = set(sorted(keep)[-max_images:]) if keep and max_images > 0 else set[int]()
    blocks: list[dict[str, Any]] = []
    buffer = pieces[0]
    for i, image in enumerate(images):
        if i in keep and image is not None:
            if buffer.strip():
                blocks.append({"type": "text", "text": buffer})
            blocks.append({"type": "image", "mimeType": image[0], "data": image[1]})
            buffer = ""
        else:
            buffer += (
                "[image omitted: an earlier screenshot]" if image is not None and accepts_images else "[image omitted]"
            )
        buffer += pieces[i + 1]
    if buffer.strip() or not blocks:
        blocks.append({"type": "text", "text": buffer})
    return blocks


def plain(text: str) -> str:
    """Prompt text for logs and transcripts: image marks as a short note."""
    return text.replace(IMAGE_MARK, "[image]")


def render_all(messages: list[dict[str, Any]]) -> str:
    return "\n\n".join(render(m) for m in messages if m.get("role") not in ("system", "developer"))


def fingerprint(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> list[str]:
    """A rolling hash per prefix: ``result[i]`` identifies ``messages[: i + 1]`` (with the tools).

    Tool call ids are left out (the agent may renumber them), so a replayed history matches the turns it came from.
    """
    digest = hashlib.sha256(json.dumps(tools, sort_keys=True, ensure_ascii=False).encode())
    out: list[str] = []
    for message in messages:
        calls = [_call_parts(c)[1:] for c in cast(list[object], message.get("tool_calls") or [])]
        record = [message.get("role"), _text(message.get("content")).strip(), calls]
        if message.get("role") == "tool":
            record.append(message.get("name") or "")
        digest.update(json.dumps(record, ensure_ascii=False).encode())
        out.append(digest.copy().hexdigest())
    return out


def _load_call(raw: str) -> dict[str, Any]:
    body = raw.strip()
    fenced = _FENCE.match(body)
    if fenced:
        body = fenced.group(1)
    # strict=False: control characters (raw newlines, tabs) inside strings are allowed. Models write multi-line
    # shell commands that way; the intent is unambiguous, so asking again would only cost a turn.
    value = json.loads(body, strict=False)
    if not isinstance(value, dict):
        raise ValueError("a tool call must be a JSON object")
    return cast(dict[str, Any], value)


def _typed(value: str, schema: dict[str, Any] | None) -> object:
    """A <parameter> value (always text) as the type the tool's schema asks for; text when unsure."""
    kind = (schema or {}).get("type")
    if kind in (None, "string") or (isinstance(kind, list) and "string" in kind):
        return value
    try:
        return json.loads(value, strict=False)
    except ValueError:
        return value


def _invoke_calls(text: str, schemas: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    for match in INVOKE.finditer(text):
        name = match.group(1)
        props = cast(dict[str, Any], (schemas.get(name) or {}).get("properties") or {})
        args: dict[str, Any] = {}
        for param in PARAMETER.finditer(match.group(2)):
            key, raw = param.group(1), param.group(2)
            raw = raw[1:] if raw.startswith("\n") else raw
            raw = raw[:-1] if raw.endswith("\n") else raw
            args[key] = _typed(raw, cast(dict[str, Any] | None, props.get(key)))
        calls.append((name, args))
    return calls


def _openai_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"call_{uuid.uuid4().hex[:24]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def parse_reply(text: str, tool_names: set[str], schemas: dict[str, dict[str, Any]] | None = None) -> ParsedReply:
    """Split a reply into content and OpenAI tool calls. Problems go to ``errors`` (empty when the reply is usable).

    ``<tool_call>`` JSON blocks are the asked-for format; ``<invoke>``/``<parameter>`` blocks are accepted too
    (``schemas``, the tools' parameter schemas, type their values). A reply that contains call markup but yields no
    call is an error, never a plain message."""
    matches = list(TOOL_CALL.finditer(text))
    if not matches:
        invoked = _invoke_calls(text, schemas or {})
        if invoked:
            first = min(m.start() for m in (INVOKE.search(text), re.search(r"<function_calls>", text)) if m)
            last = max(m.end() for m in INVOKE.finditer(text))
            errors = [
                f"unknown tool {name!r}; the tools are: {', '.join(sorted(tool_names))}"
                for name, _ in invoked
                if name not in tool_names
            ]
            calls = [_openai_call(name, args) for name, args in invoked if name in tool_names]
            tail = re.sub(r"</function_calls>", "", text[last:]).strip()
            return _finish_alone(
                ParsedReply(content=text[:first].strip(), tool_calls=calls, errors=errors, dropped_tail=tail)
            )
        if CALL_MARKUP.search(text):
            return ParsedReply(
                content=text.strip(),
                errors=["the reply has tool-call markup but no complete <tool_call> block with valid JSON"],
            )
        return ParsedReply(content=text.strip())
    content = text[: matches[0].start()].strip()
    calls: list[dict[str, Any]] = []
    errors: list[str] = []
    for match in matches:
        try:
            call = _load_call(match.group(1))
        except ValueError as error:
            errors.append(f"tool call is not valid JSON ({error}): {match.group(1)[:200]}")
            continue
        name = call.get("name")
        args = call.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args, strict=False)
            except ValueError:
                errors.append(f"arguments of {name!r} are not a JSON object")
                continue
        if not isinstance(name, str) or name not in tool_names:
            errors.append(f"unknown tool {name!r}; the tools are: {', '.join(sorted(tool_names))}")
            continue
        if not isinstance(args, dict):
            errors.append(f"arguments of {name!r} must be a JSON object")
            continue
        calls.append(_openai_call(name, cast(dict[str, Any], args)))
    tail = text[matches[-1].end() :].strip()
    return _finish_alone(ParsedReply(content=content, tool_calls=calls, errors=errors, dropped_tail=tail))


FINISH_TOOLS = frozenset({"finish"})
MAX_CALLS_PER_REPLY = 8


def _dedupe_and_cap(parsed: ParsedReply, max_calls: int = MAX_CALLS_PER_REPLY) -> ParsedReply:
    """Identical calls in one reply run once, and at most ``max_calls`` run (harness eval: one reply repeated the same
    command 146 times)."""
    seen: set[tuple[str, str]] = set()
    kept: list[dict[str, Any]] = []
    for call in parsed.tool_calls:
        key = (call["function"]["name"], call["function"]["arguments"])
        if key not in seen:
            seen.add(key)
            kept.append(call)
    if len(kept) == len(parsed.tool_calls) and len(kept) <= max_calls:
        return parsed
    notes = list(parsed.notes)
    repeats = len(parsed.tool_calls) - len(kept)
    if repeats:
        notes.append(f"{repeats} repeated identical call(s) in your last reply ran only once.")
    if len(kept) > max_calls:
        skipped = ", ".join(_describe(c) for c in kept[max_calls:])
        notes.append(
            f"Only the first {max_calls} calls of your last reply ran; these did NOT run: {skipped}. "
            "Run what is still needed, at most a few calls per reply."
        )
    return ParsedReply(
        content=parsed.content,
        tool_calls=kept[:max_calls],
        errors=parsed.errors,
        dropped_tail=parsed.dropped_tail,
        notes=notes,
    )


def _describe(call: dict[str, Any]) -> str:
    """A short name for a call in a note: the tool and its first argument."""
    name = str(call["function"]["name"])
    try:
        args: object = json.loads(call["function"]["arguments"])
    except ValueError:
        return name
    values = list(cast(dict[str, object], args).values()) if isinstance(args, dict) else []
    return f"{name}({str(values[0])[:60]!r})" if values else name


def _finish_alone(parsed: ParsedReply) -> ParsedReply:
    parsed = _dedupe_and_cap(parsed)
    return _drop_blind_finish(parsed)


def _drop_blind_finish(parsed: ParsedReply) -> ParsedReply:
    """A finish next to other calls was written before their results existed: drop it, so the model sees the results
    and finishes in a later reply (harness eval: 6 actions + finish in one reply, two of them failed unseen)."""
    names = [c["function"]["name"] for c in parsed.tool_calls]
    if len(names) < 2 or not FINISH_TOOLS.intersection(names):
        return parsed
    kept = [c for c in parsed.tool_calls if c["function"]["name"] not in FINISH_TOOLS]
    note = (
        "Your finish call did NOT run: it came in the same reply as other calls, before their results existed. "
        "Read the results below; when everything works, call finish again, alone."
    )
    return ParsedReply(
        content=parsed.content,
        tool_calls=kept,
        errors=parsed.errors,
        dropped_tail=parsed.dropped_tail,
        notes=[*parsed.notes, note],
    )


def harness_note(notes: list[str]) -> str:
    """The notes about the model's last reply, as the head of the next prompt in its session."""
    return "[harness]\n" + "\n".join(f"- {n}" for n in notes) if notes else ""


def correction(errors: list[str]) -> str:
    return (
        "[harness]\nYour last reply could not be used:\n- "
        + "\n- ".join(errors)
        + "\nReply again, complete, in the required format: a short message, then <tool_call> blocks with valid JSON."
    )

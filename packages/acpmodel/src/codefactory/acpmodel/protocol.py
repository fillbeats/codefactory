"""Between OpenAI chat completions and an ACP agent's plain text.

An ACP agent takes text prompts and answers with text. The coding agent (OpenHands) speaks OpenAI chat completions
with native tool calls. This module renders the agent's system message and tools into an ACP system prompt, renders
history messages into prompt text, and parses the reply's ``<tool_call>`` blocks back into OpenAI tool calls.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import json
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, cast

from codefactory.core.text import parse_json

# Blocks are found with ``blocks_of``: an opening and the next closing, never a pattern that spans the whole block (it
# would look for the end again from every opening).
TOOL_CALL = (re.compile(r"<tool_call>"), "</tool_call>")
# Claude's native function-call markup, which a model sometimes falls back to in long sessions (harness eval: a reply
# of <invoke> blocks was taken as a plain message and the agent "finished" after one step with no change).
INVOKE = (re.compile(r'<invoke\s+name="([^"]+)"\s*>'), "</invoke>")
PARAMETER = (re.compile(r'<parameter\s+name="([^"]+)"\s*>'), "</parameter>")
_VALUE_END = re.compile(r'</parameter>(?=\s*(?:<parameter\s+name="|</invoke>))')
_NEXT_CALL = re.compile(r'</invoke>\s*<invoke\s+name="')
# Any of these in a reply means the model meant to call a tool; if nothing parses, the reply must be corrected.
CALL_MARKUP = re.compile(r"<tool_call>|<invoke\b|<function_calls>")
_FENCE = "```"
# A line starting like the bridge's own rendering of a tool result. A model never receives one inside its own reply,
# so writing one means it is inventing the results of calls nobody ran (coding eval C11: a whole task simulated in
# one 118 s reply, then "finished" with "18 tests pass"). Everything from there on is fiction.
INVENTED_RESULT = re.compile(r"^[ \t]*\[tool_result\b", re.MULTILINE)
# A tool call written as bare JSON, without the <tool_call> tags: meant as a call, never a message to the user.
_BARE_CALL = re.compile(r'^[ \t]*\{\s*"name"\s*:\s*"([^"]+)"\s*,\s*"arguments"\s*:', re.MULTILINE)
INVENTED_NOTE = (
    "Your last reply went on to write a [tool_result ...] itself. Tool results come only from the agent, after it runs "
    "your calls: everything from that line on was dropped, and no call in it ran."
)

UNCLOSED_NOTE = (
    "A <tool_call> block in your last reply was not closed before the next one began: only the last one of the two ran."
)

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

# The same contract with calls written as <invoke> blocks. A value is plain text there: a shell script or a file does
# not have to be escaped into a JSON string, which is where most refused replies went wrong (D-110).
PROTOCOL_INVOKE = PROTOCOL.replace(
    """<tool_call>
{"name": "<tool name>", "arguments": {<arguments as JSON, valid against the tool's parameters>}}
</tool_call>
""",
    """<invoke name="<tool name>">
<parameter name="<parameter name>">the value</parameter>
</invoke>

- One <parameter> block per argument. Write a text value exactly as it is: no quotes around it, nothing escaped (one
  newline just inside each tag is not part of it). Write numbers, booleans, lists and objects as JSON.
""",
)
CALL_FORMATS = ("json", "invoke")


def default_call_format(agent_kind: str) -> str:
    """Claude writes <invoke> blocks even when asked for JSON (D-110), so it is asked for them. The other agents'
    models have not been tried with it."""
    return "invoke" if agent_kind == "claude" else "json"


@dataclass(frozen=True, slots=True)
class Block:
    """One marked part of a reply: where it is, the name its opening gives, and what is inside."""

    start: int
    end: int
    name: str
    body: str


def blocks_of(text: str, kind: tuple[re.Pattern[str], str]) -> Iterator[Block]:
    """Every complete block of ``kind`` in ``text``, in order; an opening without an end is none."""
    opening, closing = kind
    at = 0
    while (found := opening.search(text, at)) is not None:
        inner_end = text.find(closing, found.end())
        if inner_end < 0:
            return  # nothing after this one has an end either
        at = inner_end + len(closing)
        yield Block(found.start(), at, found.group(1) if opening.groups else "", text[found.end() : inner_end])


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
        args = json.dumps(parse_json(raw) if isinstance(raw, str) else raw, sort_keys=True, ensure_ascii=False)
    except ValueError:
        args = str(raw)
    return str(item.get("id", "")), str(function.get("name", "")), args


def system_prompt(messages: list[dict[str, Any]], tools: list[dict[str, Any]], call_format: str = "json") -> str:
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
    protocol = PROTOCOL_INVOKE if call_format == "invoke" else PROTOCOL
    return "\n\n".join(p for p in (own.strip(), tool_text, protocol if listed else "") if p)


def _written_call(name: str, args: str, call_format: str) -> str:
    """An earlier call as the model is asked to write one (``args``: its arguments as canonical JSON)."""
    if call_format == "invoke":
        try:
            values: object = parse_json(args)
        except ValueError:
            values = None
        if isinstance(values, dict):
            lines = [f'<invoke name="{name}">']
            for key, value in cast(dict[str, object], values).items():
                text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                lines.append(f'<parameter name="{key}">{text}</parameter>')
            return "\n".join([*lines, "</invoke>"])
    return f'<tool_call>\n{{"name": {json.dumps(name)}, "arguments": {args}}}\n</tool_call>'


def render(message: dict[str, Any], call_format: str = "json") -> str:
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
            blocks.append(_written_call(name, args, call_format))
        return "[assistant]\n" + "\n".join(blocks)
    return f"[{role}]\n{text}"


def request_parts(body: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The messages and tools of a request, or ``ValueError`` that says which of them is no message or no tool. What
    comes here was written by an agent in a sandbox, or by code that runs beside it: everything after this may take
    its shape for granted."""
    messages, tools = body.get("messages"), body.get("tools")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages is empty")
    for i, message in enumerate(cast(list[object], messages)):
        if wrong := _wrong_message(message):
            raise ValueError(f"messages[{i}]: {wrong}")
    if tools is None:
        return cast(list[dict[str, Any]], messages), []
    if not isinstance(tools, list):
        raise ValueError("tools is no list")
    for i, tool in enumerate(cast(list[object], tools)):
        if wrong := _wrong_tool(tool):
            raise ValueError(f"tools[{i}]: {wrong}")
    return cast(list[dict[str, Any]], messages), cast(list[dict[str, Any]], tools)


def _wrong_message(message: object) -> str | None:
    if not isinstance(message, dict):
        return "no object"
    item = cast(dict[str, Any], message)
    if not isinstance(item.get("role"), str):
        return "role is no text"
    if not isinstance(item.get("content"), str | list | None):
        return "content is no text and no list"
    if not isinstance(item.get("name"), str | None):
        return "name is no text"
    calls = item.get("tool_calls")
    if not isinstance(calls, list | None):
        return "tool_calls is no list"
    for call in cast(list[object], calls or []):
        function = cast(dict[str, Any], call).get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or not isinstance(cast(dict[str, Any], function).get("name"), str):
            return "a tool call without a function's name"
        if not isinstance(cast(dict[str, Any], function).get("arguments"), str | dict | None):
            return "a tool call whose arguments are no text"
    return None


def _wrong_tool(tool: object) -> str | None:
    function = cast(dict[str, Any], tool).get("function") if isinstance(tool, dict) else None
    if not isinstance(function, dict):
        return "no function"
    item = cast(dict[str, Any], function)
    if not isinstance(item.get("name"), str) or not item["name"]:
        return "a function without a name"
    if not isinstance(item.get("description"), str | None):
        return "description is no text"
    parameters = item.get("parameters")
    if not isinstance(parameters, dict | None):
        return "parameters is no object"
    properties = cast(dict[str, Any], parameters or {}).get("properties")
    if not isinstance(properties, dict | None):
        return "properties is no object"
    if not all(isinstance(value, dict) for value in cast(dict[str, Any], properties or {}).values()):
        return "a property that is no object"
    return None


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


def render_all(messages: list[dict[str, Any]], call_format: str = "json") -> str:
    return "\n\n".join(render(m, call_format) for m in messages if m.get("role") not in ("system", "developer"))


def fingerprint(messages: list[dict[str, Any]], tools: list[dict[str, Any]], scope: str = "") -> list[str]:
    """A rolling hash per prefix: ``result[i]`` identifies ``messages[: i + 1]`` (with the tools), within ``scope``
    (whose conversation it is: two chats that read the same are still two).

    Tool call ids are left out (the agent may renumber them), so a replayed history matches the turns it came from.
    """
    digest = hashlib.sha256(json.dumps([scope, tools], sort_keys=True, ensure_ascii=False).encode())
    out: list[str] = []
    for message in messages:
        calls = [_call_parts(c)[1:] for c in cast(list[object], message.get("tool_calls") or [])]
        record = [message.get("role"), _text(message.get("content")).strip(), calls]
        if message.get("role") == "tool":
            record.append(message.get("name") or "")
        digest.update(json.dumps(record, ensure_ascii=False).encode())
        out.append(digest.copy().hexdigest())
    return out


def conversation_prints(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]], scope: str = ""
) -> list[str | None]:
    """A rolling hash over the conversation alone: each user message, and each turn's assistant text joined (no
    system message, tool calls or tool results; whitespace collapsed). ``result[i]`` identifies the conversation up to
    ``messages[i]``, None for a message that is not part of it.

    A chat app (Superfill) rebuilds every turn from what it stored: its system message changes (the date, recalled
    memories), tool messages are not stored, and a turn's assistant text is stored as one message although the model
    wrote it in parts around its tool calls. ``fingerprint`` never matches the turn before; this does."""
    digest = hashlib.sha256(json.dumps([scope, tools], sort_keys=True, ensure_ascii=False).encode())
    out: list[str | None] = []
    turn: list[str] = []  # the assistant's text so far in this turn

    def commit_turn() -> None:
        if turn:
            digest.update(json.dumps(["assistant", " ".join(" ".join(turn).split())], ensure_ascii=False).encode())
            turn.clear()

    for message in messages:
        role = message.get("role")
        text = _text(message.get("content")).strip()
        if role == "user":
            commit_turn()
            digest.update(json.dumps(["user", " ".join(text.split())], ensure_ascii=False).encode())
            out.append(digest.copy().hexdigest())
        elif role == "assistant" and text:
            turn.append(text)
            pending = digest.copy()
            pending.update(json.dumps(["assistant", " ".join(" ".join(turn).split())], ensure_ascii=False).encode())
            out.append(pending.hexdigest())
        else:
            out.append(None)
    return out


def own_system(messages: list[dict[str, Any]]) -> str:
    """The request's own system message(s)."""
    return "\n\n".join(_text(m.get("content")) for m in messages if m.get("role") in ("system", "developer")).strip()


def context_update(before: str, now: str, *, max_chars: int) -> str | None:
    """What a continued session must hear when the system message changed: its new lines. "" when it did not
    change; None when the change is too large to send as a note (a new session is better then)."""
    if before == now:
        return ""
    old = set(before.splitlines())
    added = [line for line in now.splitlines() if line.strip() and line not in old]
    if not added:
        return ""
    note = "[context update: the system instructions changed; new or changed lines follow]\n" + "\n".join(added)
    return note if len(note) <= max_chars else None


# The format as the model was told it, quoted back in its own words beside the calls it really made: no call.
_PLACEHOLDERS = frozenset({"{...}", '{"name": ..., "arguments": {...}}', '{"name": "<tool name>", "arguments": {...}}'})


def _load_call(raw: str) -> dict[str, Any]:
    body = raw.strip()
    if len(body) >= 2 * len(_FENCE) and body.startswith(_FENCE) and body.endswith(_FENCE):
        body = body[len(_FENCE) : -len(_FENCE)].removeprefix("json").strip()
    # strict=False: control characters (raw newlines, tabs) inside strings are allowed. Models write multi-line
    # shell commands that way; the intent is unambiguous, so asking again would only cost a turn.
    value = parse_json(_without_extra_braces(body), strict=False)
    if not isinstance(value, dict):
        raise ValueError("a tool call must be a JSON object")
    return cast(dict[str, Any], value)


def _without_extra_braces(body: str) -> str:
    """A complete JSON object followed by nothing but one or two closing braces, without them. Claude writes
    ``{"name": "terminal", "command": "…"}}``: the closing brace of an "arguments" object it never opened. The whole
    reply was refused and written again, every call in it."""
    try:
        _, end = json.JSONDecoder(strict=False).raw_decode(body)
    except (ValueError, RecursionError):
        return body  # parse_json says what is wrong
    extra = "".join(body[end:].split())
    return body[:end] if extra in ("}", "}}") else body


def _flat_arguments(call: dict[str, Any], schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """The arguments of a call written beside "name" instead of under "arguments", when they are this tool's: every
    key is one of its parameters and none that it requires is missing. None when that is not certain."""
    if "arguments" in call or schema is None:
        return None
    properties = cast(dict[str, Any], schema.get("properties") or {})
    args = {key: value for key, value in call.items() if key != "name"}
    # A tool may have a parameter called "name": then which "name" is meant is not certain.
    if not args or "name" in properties or not set(args) <= set(properties):
        return None
    return args if set(cast(list[str], schema.get("required") or [])) <= set(args) else None


def _call_after_a_mention(body: str) -> tuple[dict[str, Any], str] | None:
    """The call in a block that begins with a mention of ``<tool_call>`` in the model's own words ("use the
    <tool_call> format; let me redo that"): what follows the last opening inside it, and what came before. None when
    that is no call either."""
    at = body.rfind("<tool_call>")
    if at < 0:
        return None
    try:
        return _load_call(body[at + len("<tool_call>") :]), body[:at]
    except ValueError:
        return None


def _tool_with_command(command: str, schemas: dict[str, dict[str, Any]]) -> str | None:
    """The one tool that has ``command`` among the values of its "command" parameter: Claude calls ``str_replace``,
    which is the file editor's command, as if it were a tool."""
    found: list[str] = []
    for name, schema in schemas.items():
        properties = cast(dict[str, Any], schema.get("properties") or {})
        values = cast(dict[str, Any], properties.get("command") or {}).get("enum")
        if command in cast(list[object], values or []):
            found.append(name)
    return found[0] if len(found) == 1 else None


def _typed(value: str, schema: dict[str, Any] | None) -> object:
    """A <parameter> value (always text) as the type the tool's schema asks for; text when unsure."""
    kind = (schema or {}).get("type")
    if kind is None:  # an optional parameter: {"anyOf": [{"type": "integer"}, {"type": "null"}]}
        options = cast(list[dict[str, Any]], (schema or {}).get("anyOf") or [])
        kinds = [option.get("type") for option in options if option.get("type") != "null"]
        kind = kinds if len(kinds) > 1 else next(iter(kinds), None)
    if kind in (None, "string") or (isinstance(kind, list) and "string" in kind):
        return value
    try:
        return parse_json(value, strict=False)
    except ValueError:
        return value


def _invoke_blocks(text: str) -> Iterator[tuple[Block, list[tuple[str, str]]]]:
    """Every complete ``<invoke>`` block in ``text`` with its parameters. A value is raw text that may itself hold
    ``</parameter>`` or ``</invoke>`` (a file about this very format), so a closing tag ends a value only where the next
    parameter or the end of the call follows it. Reading to the first closing tag cut such a file short and wrote it."""
    at = 0
    while (opening := INVOKE[0].search(text, at)) is not None:
        cursor = opening.end()
        params: list[tuple[str, str]] = []
        while (parameter := PARAMETER[0].match(text, _after_space(text, cursor))) is not None:
            closed = _VALUE_END.search(text, parameter.end())
            if closed is None:
                return
            params.append((parameter.group(1), text[parameter.end() : closed.start()]))
            cursor = closed.end()
        cursor = _after_space(text, cursor)
        if not text.startswith(INVOKE[1], cursor):
            at = opening.end()  # not a call: words between the tags, or no end
            continue
        at = cursor + len(INVOKE[1])
        # A value that holds the end of one call and the start of the next swallowed that next call: refuse both.
        if not any(_NEXT_CALL.search(value) for _, value in params):
            yield Block(opening.start(), at, opening.group(1), text[opening.end() : cursor]), params


def _after_space(text: str, at: int) -> int:
    while at < len(text) and text[at].isspace():
        at += 1
    return at


def _invoke_calls(
    found: list[tuple[Block, list[tuple[str, str]]]], schemas: dict[str, dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    for block, params in found:
        props = cast(dict[str, Any], (schemas.get(block.name) or {}).get("properties") or {})
        args: dict[str, Any] = {}
        for key, raw in params:
            raw = raw[1:] if raw.startswith("\n") else raw
            raw = raw[:-1] if raw.endswith("\n") else raw
            args[key] = _typed(raw, cast(dict[str, Any] | None, props.get(key)))
        calls.append((block.name, args))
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
    call is an error, never a plain message. Anything from an invented ``[tool_result`` line on is dropped unrun."""
    invented = _invented_result(text)
    if invented is not None:
        return _cut_at_invented(text, invented, tool_names, schemas)
    matches = [m for m in blocks_of(text, TOOL_CALL) if m.body.strip() not in _PLACEHOLDERS]
    # The format that opened first wins: a <tool_call> block quoted inside a parameter's value is part of that value.
    found = [(b, ps) for b, ps in _invoke_blocks(text) if not b.name.startswith(("<", "..."))]
    quoting = bool(found and matches) and found[0][0].start < matches[0].start < found[0][0].end
    if not matches or quoting:
        invoked = _invoke_calls(found, schemas or {})
        if invoked:
            wrapper = text.find("<function_calls>")
            first = found[0][0].start if wrapper < 0 else min(found[0][0].start, wrapper)
            last = found[-1][0].end
            errors = [
                f"unknown tool {name!r}; the tools are: {', '.join(sorted(tool_names))}"
                for name, _ in invoked
                if name not in tool_names
            ]
            calls = [_openai_call(name, args) for name, args in invoked if name in tool_names]
            tail = text[last:].replace("</function_calls>", "").strip()
            return _finish_alone(
                ParsedReply(content=text[:first].strip(), tool_calls=calls, errors=errors, dropped_tail=tail)
            )
        if CALL_MARKUP.search(text):
            return ParsedReply(
                content=text.strip(),
                errors=["the reply has tool-call markup but no complete <tool_call> block with valid JSON"],
            )
        bare = next((m for m in _BARE_CALL.finditer(text) if m.group(1) in tool_names), None)
        if bare is not None:
            return ParsedReply(
                content=text[: bare.start()].strip(),
                errors=[f"the {bare.group(1)!r} call has no <tool_call> tags around it, so it was not run"],
            )
        return ParsedReply(content=text.strip())
    content = text[: matches[0].start].strip()
    calls: list[dict[str, Any]] = []
    errors: list[str] = []
    notes: list[str] = []
    for match in matches:
        try:
            call = _load_call(match.body)
        except ValueError as error:
            found = _call_after_a_mention(match.body)
            if found is None:
                errors.append(f"tool call is not valid JSON ({error}): {match.body.strip()[:200]}")
                continue
            call, before = found
            if '"name"' in before:
                notes.append(UNCLOSED_NOTE)
        name = call.get("name")
        if isinstance(name, str) and name not in tool_names:
            args = call.get("arguments")
            if isinstance(args, dict) and cast(dict[str, Any], args).get("command") == name:
                name = _tool_with_command(name, schemas or {}) or name
        flat = _flat_arguments(call, (schemas or {}).get(name)) if isinstance(name, str) else None
        args = flat if flat is not None else call.get("arguments", {})
        if isinstance(args, str):
            try:
                args = parse_json(args, strict=False)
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
    tail = text[matches[-1].end :].strip()
    return _finish_alone(ParsedReply(content=content, tool_calls=calls, errors=errors, dropped_tail=tail, notes=notes))


def _invented_result(text: str) -> int | None:
    """Where the first invented tool result starts, outside any <tool_call> block (a heredoc inside a call may hold
    such a line as data), or None."""
    quoted = [*blocks_of(text, TOOL_CALL), *(block for block, _ in _invoke_blocks(text))]
    blocks = iter(sorted(quoted, key=lambda b: b.start))
    block = next(blocks, None)
    for found in INVENTED_RESULT.finditer(text):
        while block is not None and block.end <= found.start():
            block = next(blocks, None)
        if block is None or found.start() < block.start:
            return found.start()
    return None


def _cut_at_invented(
    text: str, at: int, tool_names: set[str], schemas: dict[str, dict[str, Any]] | None
) -> ParsedReply:
    """The calls before an invented result run (they were written before any fiction), with a note that the rest was
    dropped. Without any, the reply is unusable and the model is asked again."""
    head = parse_reply(text[:at], tool_names, schemas)
    tail = text[at:].strip()
    if head.tool_calls and not head.errors:
        return dataclasses.replace(head, dropped_tail=tail, notes=[*head.notes, INVENTED_NOTE])
    return ParsedReply(
        content=head.content,
        errors=[
            "the reply writes a [tool_result ...] itself: tool results come only from the agent, after it runs your "
            "calls. Make your calls in <tool_call> blocks and stop; the real results come in the next message.",
            *head.errors,
        ],
        dropped_tail=tail,
    )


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
        args: object = parse_json(call["function"]["arguments"])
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


def _in_format(text: str, call_format: str) -> str:
    """The bridge's own words about the format, naming the blocks this session was asked for."""
    return text.replace("<tool_call>", "<invoke>") if call_format == "invoke" else text


def harness_note(notes: list[str], call_format: str = "json") -> str:
    """The notes about the model's last reply, as the head of the next prompt in its session."""
    return _in_format("[harness]\n" + "\n".join(f"- {n}" for n in notes), call_format) if notes else ""


def correction(errors: list[str], call_format: str = "json") -> str:
    wanted = "<invoke> blocks, each closed." if call_format == "invoke" else "<tool_call> blocks with valid JSON."
    return (
        "[harness]\nYour last reply could not be used:\n- "
        + _in_format("\n- ".join(errors), call_format)
        + "\nReply again, complete, in the required format: a short message, then "
        + wanted
    )

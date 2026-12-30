"""Does a model really return native tool calls through Vizhi? Used by ``cf doctor`` (brief §4.7).

The coding agent depends on native tool calling (D-2, tool-router brief §5). A model that answers in prose, or puts a
tool call in its text, cannot drive the agent, so this asks for one trivial tool call and checks the reply's shape.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, cast

import httpx
from pydantic import SecretStr

from codefactory.agent.llm import api_base
from codefactory.core import redact_text
from codefactory.core.text import parse_json

_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}


@dataclass(frozen=True, slots=True)
class ToolCallCheck:
    ok: bool
    detail: str  # one line, safe to print
    seconds: float


def check_tool_calling(
    *,
    base_url: str,
    api_key: SecretStr,
    model: str,
    timeout_s: float = 60.0,
    transport: httpx.BaseTransport | None = None,
) -> ToolCallCheck:
    """Send one tool-call request straight to Vizhi and report whether a well-formed tool call came back."""
    started = time.monotonic()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "What is the weather in Chennai right now? Use the tool."}],
        "tools": [_TOOL],
        "tool_choice": "auto",
        "temperature": 0,
        "max_tokens": 200,
    }
    headers = {"Authorization": f"Bearer {api_key.get_secret_value()}", "X-Vizhi-Tags": "codefactory,doctor"}

    def done(ok: bool, detail: str) -> ToolCallCheck:
        return ToolCallCheck(ok=ok, detail=redact_text(detail)[:300], seconds=round(time.monotonic() - started, 2))

    try:
        with httpx.Client(timeout=timeout_s, transport=transport) as client:
            r = client.post(f"{api_base(base_url)}/chat/completions", json=body, headers=headers)
    except httpx.HTTPError as e:
        return done(False, f"could not reach Vizhi: {type(e).__name__}")
    if r.status_code != 200:
        return done(False, f"Vizhi returned HTTP {r.status_code}: {r.text[:160]}")
    try:
        message = parse_json(r.content)["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        return done(False, "the response was not a chat completion")
    if not isinstance(message, dict):
        return done(False, "the response was not a chat completion")
    reply = cast(dict[str, Any], message)
    calls = reply.get("tool_calls") or []
    if not calls:
        text = str(reply.get("content") or "")
        hint = " (the tool call is in the text, so native tool calling is off)" if "get_weather" in text else ""
        return done(False, f"no tool_calls in the reply{hint}")
    try:
        fn = calls[0]["function"]
        name, written = fn["name"], fn.get("arguments") or "{}"
    except (KeyError, IndexError, TypeError, AttributeError):
        return done(False, "the tool call has another shape than OpenAI's")
    if name != "get_weather":
        return done(False, f"unexpected tool name {name!r}")
    try:
        args = parse_json(written)
    except (ValueError, TypeError):
        return done(False, "tool arguments are not valid JSON")
    if not isinstance(args, dict) or not str(cast(dict[str, Any], args).get("city", "")).strip():
        return done(False, "tool arguments are missing the required field")
    return done(True, f"native tool call returned: get_weather({json.dumps(args)})")

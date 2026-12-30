"""What of a sandbox's request goes on to the provider.

``model`` alone does not decide which model answers and what it costs. Providers and gateways take more: other models to
fall back to (``models``, ``fallbacks``), another provider or address (``provider``, ``api_base``), a dearer class of
service (``service_tier``), a hundred answers instead of one (``n``), tools that run at the provider and are billed on
their own or call any address (``web_search``, ``mcp``). A sandbox runs whatever the agent and the repository's code
make it run, so only the fields known to be harmless go on; the rest is left out, and the log says which.
"""

from __future__ import annotations

from typing import Any, cast

from codefactory.contracts import ModelRef

FIELDS = frozenset(
    {
        "model", "messages", "stream", "stream_options",
        "tools", "tool_choice", "parallel_tool_calls", "response_format",
        "temperature", "top_p", "top_k", "min_p", "frequency_penalty", "presence_penalty", "repetition_penalty",
        "seed", "stop", "max_tokens", "max_completion_tokens",
        "reasoning", "reasoning_effort", "thinking", "enable_thinking", "chat_template_kwargs", "verbosity",
        "prompt_cache_key", "prompt_cache_retention",
    }
)  # fmt: skip
MAX_PARTS = 1_000_000
"""Commas and brackets in a body. Reading it takes the time of all tasks of the worker: 8 MB of ``[],`` took 500 ms. A
real body of that size is long texts, and has a tenth of this."""
_NOTED_NAMES = 10


def too_many_parts(raw: bytes) -> bool:
    return raw.count(b",") + raw.count(b"[") + raw.count(b"{") > MAX_PARTS


def for_provider(body: dict[str, Any], model: ModelRef) -> tuple[dict[str, Any], list[str]]:
    """The body as it goes on, and the names of what was left out (shortened: they are the sandbox's words)."""
    kept = {key: value for key, value in body.items() if key in FIELDS}
    left_out = [key[:40] for key in body if key not in FIELDS][:_NOTED_NAMES]

    if "tools" in body:
        tools = cast(list[object], body["tools"]) if isinstance(body["tools"], list) else [body["tools"]]
        ours = [tool for tool in tools if _is_function(tool)]
        if len(ours) < len(tools):
            left_out.append("tools of the provider")
            kept["tools"] = ours
            if not ours:
                del kept["tools"]
                kept.pop("tool_choice", None)

    options = body.get("stream_options")
    if body.get("stream") is True:
        # Asks for the usage at the end of the stream: that is what the task is charged.
        kept["stream_options"] = {"include_usage": True}
    elif options is not None:
        del kept["stream_options"]

    limit = model.max_output_tokens
    if limit is not None:
        for key in ("max_tokens", "max_completion_tokens"):
            asked = kept.get(key)
            if isinstance(asked, int | float) and asked > limit:
                kept[key] = limit
    return kept, left_out


def least_tokens(body: dict[str, Any]) -> int:
    """Tokens a call has at least: one for eight bytes of what goes on to the provider, half of what text usually has.
    Every field counts, not only the messages (an answer's schema is read by the model too), and names like values: a
    tool's parameters are mostly names. A picture's data does not: it is long, and costs about as much as a page."""
    count = 0
    left: list[tuple[object, bool]] = [(value, False) for key, value in body.items() if key in FIELDS]
    while left:
        value, picture = left.pop()
        if isinstance(value, str):
            count += 3  # its quotes and comma
            if not (picture and value.startswith("data:")):
                count += _bytes(value)
        elif isinstance(value, dict):
            inside = cast(dict[str, object], value)
            count += 3 + sum(3 + _bytes(name) for name in inside)
            left.extend((each, name == "image_url" or (picture and name == "url")) for name, each in inside.items())
        elif isinstance(value, list):
            count += 3
            left.extend((each, False) for each in cast(list[object], value))
        elif value is not None:
            count += 2  # a number and its comma
    return count // 8


def _bytes(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))


def _is_function(tool: object) -> bool:
    return isinstance(tool, dict) and cast(dict[str, Any], tool).get("type") == "function"

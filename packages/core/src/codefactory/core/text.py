"""Making untrusted text safe to print on a terminal, to store, and to read as JSON."""

import json
import math
import unicodedata
from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast


def printable(text: str) -> str:
    """``text`` without control and format characters, except newline and tab.

    Agent output (summaries, diffs, commands, file names) is untrusted: a prompt-injected repository can make it
    contain terminal escape sequences (OSC 52 writes the clipboard, others set titles or links) or bidi overrides
    that disguise text. Apply this to anything the agent produced before it reaches a terminal.
    """
    return "".join(ch for ch in text if ch in "\n\t" or not unicodedata.category(ch).startswith("C"))


MAX_JSON_DEPTH = 200
"""Lists and objects inside each other: more than any real message, and what pydantic allows."""


def parse_json(text: str | bytes, *, strict: bool = True) -> Any:
    """``json.loads`` for text from outside, whose only error is ``ValueError``.

    ``json.loads`` has a second one: a line of 100,000 brackets is a ``RecursionError``, which ended loops that only
    expected text that is no JSON. What is nested less deep than that, but too deep for the code that walks the value
    later, is refused here too."""
    try:
        value = json.loads(text, strict=strict)
    except RecursionError:
        raise ValueError("nested too deep") from None
    level: list[Any] = [value]
    for _ in range(MAX_JSON_DEPTH):
        level = [child for item in level for child in _containers(item)]
        if not level:
            return value
    raise ValueError("nested too deep")


def _containers(value: Any) -> list[Any]:
    """The lists and objects directly inside a list or an object."""
    if isinstance(value, dict):
        value = list(cast(dict[str, Any], value).values())
    if not isinstance(value, list):
        return []
    return [item for item in cast(list[Any], value) if isinstance(item, dict | list)]


def parse_object(text: str | bytes) -> dict[str, Any]:
    """The JSON object another server answered with; empty for anything else it may send (a proxy's error page)."""
    try:
        value = parse_json(text)
    except ValueError:
        return {}
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def parse_time(text: str) -> datetime:
    """A time another server names. Without its zone it is none (``ValueError``): it cannot be compared with ours."""
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise ValueError("no time zone")
    return at


def json_bytes(value: Any) -> bytes:
    """``value`` as JSON any server reads. Half of a surrogate pair becomes ``\ufffd``: a tool that cuts a text in the
    middle of an emoji leaves one, JSON can write it (``"\\ud83d"``), and model providers refuse the whole request
    for it. In a conversation it stays, so every further step of the task would fail."""
    return storable_text(json.dumps(value, ensure_ascii=False)).encode()


def storable_text(text: str) -> str:
    """``text`` as Postgres can store it: a NUL character and half of a surrogate pair become ``\ufffd``.

    Both come from ordinary work (a check that prints a binary file), and Postgres refuses the whole row for one: a
    finished change was lost because its check had printed a zero byte."""
    if "\x00" in text:
        text = text.replace("\x00", "\ufffd")
    try:
        text.encode()
    except UnicodeEncodeError:
        text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


def storable_json(value: Any) -> Any:
    """``value`` (JSON-like) as a Postgres ``jsonb`` can store it: ``storable_text`` for every text and key, and None
    for a number that is not finite (JSON has none)."""
    if isinstance(value, str):
        return storable_text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {
            storable_text(k) if isinstance(k, str) else k: storable_json(v)
            for k, v in cast(Mapping[Any, Any], value).items()
        }
    if isinstance(value, list | tuple):
        return [storable_json(item) for item in cast(list[Any], value)]
    return value

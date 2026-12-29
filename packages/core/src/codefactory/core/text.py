"""Making untrusted text safe to print on a terminal, and to store."""

import math
import unicodedata
from collections.abc import Mapping
from typing import Any, cast


def printable(text: str) -> str:
    """``text`` without control and format characters, except newline and tab.

    Agent output (summaries, diffs, commands, file names) is untrusted: a prompt-injected repository can make it
    contain terminal escape sequences (OSC 52 writes the clipboard, others set titles or links) or bidi overrides
    that disguise text. Apply this to anything the agent produced before it reaches a terminal.
    """
    return "".join(ch for ch in text if ch in "\n\t" or not unicodedata.category(ch).startswith("C"))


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
